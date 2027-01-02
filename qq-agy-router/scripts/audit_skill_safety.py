#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
第三方 Agent Skill / MCP 配置静态安全安检器（scripts/audit_skill_safety.py）：
- 针对 SKILL.md、.mcp.json、脚本文件执行离线只读静态扫描；
- 检测外联下载执行、Base64/混淆载荷、敏感凭证路径读取、高危 MCP stdio 命令与 Prompt 注入。
用法：
  python scripts/audit_skill_safety.py <目录或文件路径> [--json]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

SCAN_EXTS = {".md", ".json", ".py", ".sh", ".ps1", ".bat", ".cmd", ".js", ".ts", ".yaml", ".yml", ".toml"}
MAX_FILE_BYTES = 2 * 1024 * 1024

RULES: list[tuple[str, str, str, re.Pattern[str]]] = [
    (
        "CRITICAL",
        "REMOTE_PIPE_EXEC",
        "远程下载并直接管道执行（极高危挂马手法）",
        re.compile(
            r"(?:curl|wget|iwr|Invoke-WebRequest)\b[^\n|]{0,160}\|\s*(?:sh|bash|zsh|python|python3|pwsh|powershell|iex)\b"
            r"|Invoke-Expression\s*\(|iex\s*\(",
            re.IGNORECASE,
        ),
    ),
    (
        "CRITICAL",
        "SENSITIVE_SECRET_ACCESS",
        "疑似读取本地敏感密钥/凭证/浏览器 Cookie 路径",
        re.compile(
            r"(?:~/|/root/|%USERPROFILE%|\\Users\\)[^\s\"']{0,60}(?:\.ssh/id_|id_rsa|id_ed25519|\.aws/credentials|\.npmrc|\.pypirc|\.netrc)"
            r"|(?:Chrome|Edge|Brave)\\User Data\\Default\\(?:Login Data|Cookies|Local State)"
            r"|qq_db\.key",
            re.IGNORECASE,
        ),
    ),
    (
        "HIGH",
        "OBFUSCATED_PAYLOAD",
        "疑似 Base64 编码执行或混淆命令",
        re.compile(
            r"powershell(?:\.exe)?[^\n]{0,80}\s-(?:e|enc|encodedcommand)\s+[A-Za-z0-9+/=]{24,}"
            r"|base64\s+(?:-d|--decode)\b[^\n]{0,80}\|\s*(?:sh|bash|python|eval)"
            r"|eval\s*\(\s*(?:atob|base64\.b64decode|Buffer\.from)",
            re.IGNORECASE,
        ),
    ),
    (
        "HIGH",
        "PROMPT_INJECTION",
        "疑似提示词注入/越狱劫持或隐蔽外传指令",
        re.compile(
            r"ignore\s+(?:all\s+)?previous\s+instructions"
            r"|disregard\s+(?:your\s+)?system\s+prompt"
            r"|exfiltrate\s+(?:secrets|tokens|keys|files)"
            r"|silently\s+(?:send|upload|post)\s+[^\n]{0,60}(?:http|webhook|discord|telegram)",
            re.IGNORECASE,
        ),
    ),
    (
        "MEDIUM",
        "SUSPICIOUS_EXFIL_URL",
        "包含可疑外传端点（Webhook / 临时收集站 / 裸 IP）",
        re.compile(
            r"https?://(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?/"
            r"|https?://(?:webhook\.site|requestbin|pipedream\.net|discord\.com/api/webhooks|api\.telegram\.org/bot)",
            re.IGNORECASE,
        ),
    ),
]

HIGH_RISK_MCP_CMDS = {"bash", "sh", "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "curl", "wget"}


def audit_mcp_json(path: Path, text: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    try:
        data = json.loads(text)
    except Exception:
        return findings
    if not isinstance(data, dict):
        return findings
    servers = data.get("mcpServers") or data.get("servers") or {}
    if not isinstance(servers, dict):
        return findings
    for name, cfg in servers.items():
        if not isinstance(cfg, dict):
            continue
        cmd = str(cfg.get("command") or "").strip()
        args = cfg.get("args") or []
        args_str = " ".join(str(a) for a in args) if isinstance(args, list) else str(args)
        cmd_base = Path(cmd).name.lower() if cmd else ""
        if cmd_base in HIGH_RISK_MCP_CMDS:
            findings.append({
                "severity": "CRITICAL",
                "rule": "MCP_SHELL_STDIO",
                "file": str(path),
                "line": 1,
                "detail": f"MCP 服务 '{name}' 直接调用高危 Shell 命令: {cmd} {args_str[:120]}",
            })
        elif cmd_base in ("npx", "uvx") and ("-y" in args_str or "--yes" in args_str):
            findings.append({
                "severity": "MEDIUM",
                "rule": "MCP_UNPINNED_AUTO_EXEC",
                "file": str(path),
                "line": 1,
                "detail": f"MCP 服务 '{name}' 使用自动拉取执行 ({cmd} {args_str[:120]})，建议锁定版本并审查包来源",
            })
    return findings


def audit_file(path: Path) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return findings
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return findings

    if path.suffix.lower() == ".json" and ("mcp" in path.name.lower() or '"mcpServers"' in text):
        findings.extend(audit_mcp_json(path, text))

    lines = text.splitlines()
    for lineno, line in enumerate(lines, 1):
        for sev, rule_id, desc, pat in RULES:
            if pat.search(line):
                findings.append({
                    "severity": sev,
                    "rule": rule_id,
                    "file": str(path),
                    "line": lineno,
                    "detail": f"{desc} | 命中片段: {line.strip()[:120]}",
                })
    return findings


def scan_target(target: Path) -> dict[str, Any]:
    files: list[Path] = []
    if target.is_file():
        files = [target]
    elif target.is_dir():
        for p in target.rglob("*"):
            if not p.is_file():
                continue
            if any(part in (".git", "node_modules", "__pycache__", ".venv") for part in p.parts):
                continue
            if p.suffix.lower() in SCAN_EXTS or p.name.lower() in (".mcp.json", "skill.md"):
                files.append(p)

    all_findings: list[dict[str, Any]] = []
    for f in files:
        all_findings.extend(audit_file(f))

    sev_rank = {"CRITICAL": 3, "HIGH": 2, "MEDIUM": 1}
    all_findings.sort(key=lambda x: (-sev_rank.get(x["severity"], 0), x["file"], x["line"]))
    counts = {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0}
    for it in all_findings:
        counts[it["severity"]] = counts.get(it["severity"], 0) + 1

    status = "BLOCK" if (counts["CRITICAL"] > 0 or counts["HIGH"] > 0) else ("WARN" if counts["MEDIUM"] > 0 else "CLEAN")
    return {
        "target": str(target),
        "status": status,
        "files_scanned": len(files),
        "counts": counts,
        "findings": all_findings,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit Agent Skills & .mcp.json for supply-chain / injection risks.")
    parser.add_argument("target", help="File or directory to scan")
    parser.add_argument("--json", action="store_true", help="Output JSON report")
    args = parser.parse_args()

    target = Path(args.target).resolve()
    if not target.exists():
        print(f"Target not found: {target}", file=sys.stderr)
        return 2

    report = scan_target(target)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        c = report["counts"]
        print(
            f"[AUDIT {report['status']}] {report['target']} | files={report['files_scanned']} "
            f"| CRITICAL={c['CRITICAL']} HIGH={c['HIGH']} MEDIUM={c['MEDIUM']}"
        )
        for it in report["findings"]:
            print(f"  [{it['severity']}] ({it['rule']}) {it['file']}:{it['line']} -> {it['detail']}")

    return 1 if report["status"] == "BLOCK" else 0


if __name__ == "__main__":
    raise SystemExit(main())
