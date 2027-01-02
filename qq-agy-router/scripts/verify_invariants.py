#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
硬性架构不变量与静态防雷门控脚本（借鉴 poteto 软件工厂“用会报错的脚本替代厚重软文档”原则）：
一键校验 qq-agy-router 全仓的语法、漏 import、Windows 子进程防挂死、JSON Schema 空枚举、
私聊表情包物理隔离、沙箱 finish 放行、密钥防硬编码等核心工程铁律。
任何违规项均以非零退出码硬拦截。
"""

from __future__ import annotations

import ast
import py_compile
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LINUX_ONLY_SCRIPTS = {"qq_bridge_daemon.py", "qq_db_reader6.py"}
STDLIB_WATCH = {
    "json",
    "os",
    "re",
    "sys",
    "time",
    "threading",
    "subprocess",
    "hashlib",
    "tempfile",
    "shutil",
    "urllib",
    "socket",
    "queue",
}


def iter_python_files() -> list[Path]:
    files: list[Path] = []
    for sub in (".", "core", "policy", "reader", "sender", "scripts"):
        base = ROOT / sub if sub != "." else ROOT
        if not base.exists():
            continue
        for p in base.glob("*.py"):
            if p.is_file():
                files.append(p)
    return sorted(set(files))


def check_file_ast(path: Path, errors: list[str]) -> None:
    rel = path.relative_to(ROOT).as_posix()
    try:
        py_compile.compile(str(path), doraise=True)
    except py_compile.PyCompileError as exc:
        errors.append(f"[SYNTAX] {rel}: {exc}")
        return

    src = path.read_text(encoding="utf-8", errors="replace")
    tree = ast.parse(src, filename=rel)

    # 1. 收集文件内所有已导入/定义的名字（含顶层与函数内局部导入）
    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_names.add((alias.asname or alias.name.split(".")[0]))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imported_names.add(alias.asname or alias.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            imported_names.add(node.name)
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    imported_names.add(tgt.id)
        elif isinstance(node, ast.arg):
            imported_names.add(node.arg)

    # 检查是否引用了未导入的标准库模块属性（如 json.loads / json.JSONDecodeError）
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            mod = node.value.id
            if mod in STDLIB_WATCH and mod not in imported_names:
                errors.append(
                    f"[MISSING_IMPORT] {rel}:{node.lineno} 引用了 `{mod}.{node.attr}` 但未导入 `{mod}`"
                )

    # 2. Windows 宿主机脚本中 subprocess.run 必须显式传 stdin=（防止 MCP/stdio 句柄继承挂死）
    if path.name not in LINUX_ONLY_SCRIPTS:
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "subprocess"
                and node.func.attr == "run"
            ):
                kw_names = {kw.arg for kw in node.keywords if kw.arg}
                if "stdin" not in kw_names and "input" not in kw_names:
                    errors.append(
                        f"[WIN_SUBPROC_STDIN] {rel}:{node.lineno} subprocess.run 漏传 stdin=subprocess.DEVNULL（或 input=）"
                    )

    # 3. 严禁 --json-schema 的 enum 列表包含空字符串 ""（雷点 #10）
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if (
                    isinstance(k, ast.Constant)
                    and k.value == "enum"
                    and isinstance(v, (ast.List, ast.Tuple))
                ):
                    for elt in v.elts:
                        if isinstance(elt, ast.Constant) and elt.value == "":
                            errors.append(
                                f"[EMPTY_ENUM] {rel}:{elt.lineno} JSON Schema enum 包含空字符串 ''（违反雷点 #10）"
                            )


def check_domain_invariants(errors: list[str]) -> None:
    # 4. 私聊专属表情包与私聊三层人格物理隔离：群聊/客态模块严禁 allow_private=True 或读取 private_persona
    for rel in ("policy/group_agent.py", "policy/doc_builder.py"):
        p = ROOT / rel
        if not p.exists():
            continue
        txt = p.read_text(encoding="utf-8", errors="replace")
        if re.search(r"allow_private\s*=\s*True", txt):
            errors.append(f"[PRIVACY_ISOLATION] {rel} 禁止使用 allow_private=True 放行私聊专属表情包")
        if "private_persona" in txt or "catgirl_persona_state" in txt:
            errors.append(f"[PRIVACY_ISOLATION] {rel} 禁止引用管理员私聊专属三层人格模块/状态文件")

    # 5. 沙箱守门脚本必须保留 finish 放行与顶层 fail-closed（雷点 #28 / #40）
    gate = ROOT / "policy/sandbox_tool_gate.py"
    if gate.exists():
        gtxt = gate.read_text(encoding="utf-8", errors="replace")
        if '"finish"' not in gtxt and "'finish'" not in gtxt:
            errors.append("[SANDBOX_GATE] policy/sandbox_tool_gate.py 缺失内置 finish 工具放行（违反雷点 #28）")
        if "except Exception" not in gtxt:
            errors.append("[SANDBOX_GATE] policy/sandbox_tool_gate.py 缺失顶层 fail-closed 异常兜底")

    # 6. 严禁源码明文硬编码 SQLCipher 密钥（雷点 #32）
    reader6 = ROOT / "scripts/qq_db_reader6.py"
    if reader6.exists():
        rtxt = reader6.read_text(encoding="utf-8", errors="replace")
        if re.search(r"""DEFAULT_KEY\s*=\s*["'][A-Za-z0-9!@#$%^&*_\-]{12,}["']""", rtxt):
            errors.append("[SECRET_HARDCODE] scripts/qq_db_reader6.py 疑似硬编码 SQLCipher 数据库密钥（违反雷点 #32）")

    # 7. 主链路 EOF 静默重试与热聊静音锁契约存在性校验
    runner_p = ROOT / "core/agy_runner.py"
    if runner_p.exists():
        rtxt = runner_p.read_text(encoding="utf-8", errors="replace")
        if "proc_runner is run_proc_with_tree_kill" not in rtxt:
            errors.append("[EOF_RETRY] core/agy_runner.py 主链路 proc_runner EOF 重试契约缺失")

    radar_p = ROOT / "policy/breaking_news_watcher.py"
    if radar_p.exists():
        btxt = radar_p.read_text(encoding="utf-8", errors="replace")
        if "def is_admin_chat_quiet(" not in btxt:
            errors.append("[QUIET_LOCK] policy/breaking_news_watcher.py 缺失热聊静音锁 is_admin_chat_quiet")

    # 8. 雷点文档防膨胀硬门控：单份雷点文件严禁超过 20 KB，防止再次滚回 50 KB 大泥球浪费上下文
    dec_dir = ROOT / "docs/decisions"
    if dec_dir.exists():
        for md in dec_dir.rglob("*.md"):
            fn = md.name.lower()
            if "雷点" in md.name or "踩坑" in md.name or "pitfall" in fn:
                sz_kb = md.stat().st_size / 1024.0
                if sz_kb > 20.0:
                    errors.append(
                        f"[PITFALL_BLOAT] {md.relative_to(ROOT).as_posix()} 体积达 {sz_kb:.1f} KB (>20 KB)，请按功能域继续拆分"
                    )


def main() -> int:
    errors: list[str] = []
    files = iter_python_files()
    for fp in files:
        check_file_ast(fp, errors)
    check_domain_invariants(errors)

    if errors:
        print(f"INVARIANT_CHECK_FAILED ({len(errors)} issues across {len(files)} files):")
        for e in errors:
            print("  -", e)
        return 1

    print(f"ALL_INVARIANTS_PASSED ({len(files)} python files checked, 0 violations)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
