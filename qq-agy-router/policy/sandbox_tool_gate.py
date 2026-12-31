#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Antigravity CLI PreToolUse 硬隔离守门员（policy/sandbox_tool_gate.py）：
挂载于 state/isolated_sandbox/.agents/hooks.json，按环境变量 QQ_SANDBOX_POLICY
对群聊/客态/无工具子代理执行 fail-closed 工具级硬拦截：
- no_tools       : 物理拦截 100% 所有工具（含 read_file/run_command/mcp/subagent/search_web 等）
- image_read_only: 仅放行 read_file / view_file 且目标路径必须精确命中 QQ_SANDBOX_ALLOWED_READ
- image_gen_only : 仅放行 invoke_subagent(TypeName="image-generator") 及只读参考图 QQ_SANDBOX_ALLOWED_READ
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path


_FORBIDDEN_PROMPT_PATH_RE = re.compile(
    r"\\"
    r"|~[\\/]"
    r"|\.\.[\\/]|[\\/]\.\.(?:[\\/]|$)"
    r"|(?<![A-Za-z0-9_])[A-Za-z]:[^\s\"'`\)\]>]*(?:[\\/]|\.[A-Za-z0-9]{2,5}\b)"
    r"|(?:^|[\s\"'`(=:,：\[（])/(?!\s)[^\s\"'`\)\]>]+(?:[\\/][^\s\"'`\)\]>]*|\.[A-Za-z0-9]{2,5}\b)"
    r"|%[A-Za-z_][A-Za-z0-9_]*%"
    r"|\$(?:HOME|USERPROFILE|env:)"
    r"|file:///",
    flags=re.IGNORECASE,
)
_WIN_OR_FILE_URI_RE = re.compile(
    r"(?:file:///([A-Za-z]:[\\/][^\"'`\s\)\]>，。；！？、]+)|([A-Za-z]:[\\/][^\"'`\s\)\]>，。；！？、]+))",
    flags=re.IGNORECASE,
)


def _iter_strings(obj) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, list):
        for it in obj:
            out.extend(_iter_strings(it))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in ("typename", "type_name", "role", "model"):
                continue
            out.extend(_iter_strings(v))
    return out


def _find_disallowed_prompt_path(args: dict, allowed: set[str]) -> str | None:
    """检查 image-generator 参数（含 Prompt）是否夹带非白名单本地路径、根相对/盘符相对路径或环境变量路径。"""
    for txt in _iter_strings(args):
        if not txt:
            continue
        allowed_spans: list[tuple[int, int]] = []
        for m in _WIN_OR_FILE_URI_RE.finditer(txt):
            raw_p = (m.group(1) or m.group(2) or "").strip()
            raw_p = raw_p.rstrip("`'\",;)]}。，；！？、")
            if raw_p and _norm_path(raw_p) not in allowed:
                return raw_p
            if raw_p:
                allowed_spans.append((m.start(), m.end()))
        # 将已精确通过白名单校验的绝对路径从副本中抹除后，再对剩余文本施加无条件严格路径拦截
        masked_txt = txt
        for s_idx, e_idx in reversed(allowed_spans):
            masked_txt = masked_txt[:s_idx] + " " + masked_txt[e_idx:]
        m_forb = _FORBIDDEN_PROMPT_PATH_RE.search(masked_txt)
        if m_forb:
            return m_forb.group(0).strip()
    return None


def _deny(reason: str) -> None:
    print(json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False))
    sys.exit(0)


def _allow() -> None:
    print(json.dumps({"decision": "allow"}, ensure_ascii=False))
    sys.exit(0)


def _norm_path(raw: str) -> str:
    try:
        return os.path.normcase(str(Path(raw).resolve()))
    except Exception:
        return ""


def _allowed_read_set() -> set[str]:
    raw = os.environ.get("QQ_SANDBOX_ALLOWED_READ", "").strip()
    if not raw:
        return set()
    try:
        items = json.loads(raw)
        if isinstance(items, list):
            return {p for p in (_norm_path(str(x)) for x in items if x) if p}
    except Exception:
        pass
    p = _norm_path(raw)
    return {p} if p else set()


def main() -> None:
    policy = os.environ.get("QQ_SANDBOX_POLICY", "no_tools").strip().lower()
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except Exception:
        _deny("Sandbox gate: malformed hook payload.")
        return
    if not isinstance(payload, dict):
        _deny("Sandbox gate: non-object hook payload.")
        return

    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        tool_call = {}
    tool_name = str(tool_call.get("name") or "").strip().lower()
    args = tool_call.get("args") or {}
    if not isinstance(args, dict):
        args = {}

    # agy --json-schema 通过内置纯数据终结工具 `finish` 提交 structured_output（无任何 IO/命令/网络权限）
    if tool_name == "finish":
        _allow()
        return

    if policy == "no_tools":
        _deny(f"Isolated no_tools sandbox: tool '{tool_name}' is physically disabled.")
        return

    if policy == "image_read_only":
        if tool_name in ("read_file", "view_file"):
            target = str(args.get("Path") or args.get("path") or args.get("AbsolutePath") or "").strip()
            allowed = _allowed_read_set()
            if target and _norm_path(target) in allowed:
                _allow()
                return
            _deny(f"Isolated image_read_only sandbox: path '{target}' is not in allowlist.")
            return
        _deny(f"Isolated image_read_only sandbox: tool '{tool_name}' is denied.")
        return

    if policy == "image_gen_only":
        if tool_name == "invoke_subagent":
            tname = str(args.get("TypeName") or args.get("type_name") or "").strip().lower()
            if tname != "image-generator":
                _deny(f"Isolated image_gen_only sandbox: subagent '{tname}' is denied (only image-generator allowed).")
                return
            ws = str(args.get("Workspace") or args.get("workspace") or "").strip().lower()
            if ws and ws != "inherit":
                _deny(f"Isolated image_gen_only sandbox: workspace '{ws}' is denied.")
                return
            allowed = _allowed_read_set()
            bad_path = _find_disallowed_prompt_path(args, allowed)
            if bad_path:
                _deny(
                    f"Isolated image_gen_only sandbox: non-allowlisted local path '{bad_path}' in image-generator args is denied."
                )
                return
            _allow()
            return
        if tool_name in ("read_file", "view_file"):
            target = str(args.get("Path") or args.get("path") or args.get("AbsolutePath") or "").strip()
            allowed = _allowed_read_set()
            if target and _norm_path(target) in allowed:
                _allow()
                return
            _deny(f"Isolated image_gen_only sandbox: reading '{target}' is denied.")
            return
        _deny(f"Isolated image_gen_only sandbox: tool '{tool_name}' is denied.")
        return

    _deny(f"Isolated sandbox: unknown policy '{policy}', defaulting to deny.")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        _deny(f"Sandbox gate fail-closed on unexpected error: {exc}")
