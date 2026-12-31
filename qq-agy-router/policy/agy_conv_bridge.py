#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Antigravity 任意会话桥接模块（仅限 QQ 管理员大号使用）：
- 读取能力：直接扫描并解析本地 Antigravity GUI 会话日志（~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl）
  与 CLI 会话（agy conversations list），支持按编号/ID/关键词列出和读取任意会话最新对话。
- 转发能力：
  - CLI 会话：直接调用 agy --resume <id> 原生续接并回传回复；
  - GUI 会话：通过 Windows 键鼠自动化（win32gui + 剪贴板粘贴 + 回车）将指令真实送入 Antigravity 桌面窗口输入框，
    并通过监听 transcript.jsonl 闭环校验送达与等待最终回复后原样转发回 QQ。
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

_BASE_DIR = Path(__file__).resolve().parent.parent
if str(_BASE_DIR) not in sys.path:
    sys.path.insert(0, str(_BASE_DIR))

from core.proc_utils import (
    acquire_file_lock,
    atomic_write_json,
    read_json_safe,
    run_proc_with_tree_kill as _run_cmd_tree_kill,
)

STATE_DIR = _BASE_DIR / "state"
CACHE_FILE = STATE_DIR / "agy_conv_cache.json"
LEDGER_FILE = STATE_DIR / "conv_ledger.json"
GUI_LOCK_FILE = STATE_DIR / "agy_gui_input.lock"
_GUI_INPUT_LOCK = threading.Lock()
_LEDGER_LOCK = threading.RLock()
_CLI_CONV_LOCKS_GUARD = threading.Lock()
_CLI_CONV_LOCKS: dict[str, threading.Lock] = {}
BRAIN_DIR = Path(
    os.environ.get(
        "AGY_BRAIN_DIR",
        str(Path.home() / ".gemini" / "antigravity" / "brain"),
    )
)

_QQ_INTERNAL_PREFIXES = (
    "你现在是两级 QQ 智能体",
    "你现在是三级 QQ 智能体",
    "你现在通过 QQ",
    "你是 QQ 群聊",
    "请只用 read_file 查看这张群聊图片",
    "请只用 read_file 查看",
)

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*)\s*</USER_REQUEST>", re.DOTALL)
_ASYNC_DISPATCH_TOOLS = frozenset({"invoke_subagent", "send_message", "run_workflow"})
_IN_FLIGHT_LEDGER_STATUSES = frozenset({"queued", "sending", "waiting_reply", "waiting_async"})

_LEDGER_MAX_ENTRIES = 20


def _load_ledger_unlocked() -> tuple[dict[str, Any], bool]:
    default_data: dict[str, Any] = {"next_id": 1, "entries": []}
    data, ok_read = read_json_safe(LEDGER_FILE, default_data, expected_type=dict)
    if not isinstance(data, dict):
        return default_data, False
    if not isinstance(data.get("entries"), list):
        data["entries"] = []
    if not isinstance(data.get("next_id"), int) or data["next_id"] < 1:
        max_existing = max(
            (int(e.get("id") or 0) for e in data["entries"] if isinstance(e, dict)),
            default=0,
        )
        data["next_id"] = max_existing + 1
    return data, ok_read


def ledger_create(target: str, message: str, source_cmd: str = "") -> dict[str, Any]:
    """登记一条跨会话委派记录到持久化账本（state/conv_ledger.json），用于状态追踪与 /retry 重发。"""
    now_str = time.strftime("%m-%d %H:%M:%S")
    preview = " ".join((message or "").split())[:64]
    with _LEDGER_LOCK:
        data, ok_read = _load_ledger_unlocked()
        if not ok_read and LEDGER_FILE.exists():
            # 读取异常时不在内存中覆盖磁盘文件，仅返回临时条目供本次流程继续
            return {
                "id": 0,
                "created_at": now_str,
                "updated_at": now_str,
                "source_cmd": source_cmd,
                "target": target,
                "resolved_cid": "",
                "message": message,
                "preview": preview,
                "status": "queued",
                "result_preview": "",
            }
        job_id = int(data["next_id"])
        data["next_id"] = job_id + 1
        entry: dict[str, Any] = {
            "id": job_id,
            "created_at": now_str,
            "updated_at": now_str,
            "source_cmd": (source_cmd or "").strip(),
            "target": (target or "gui").strip(),
            "resolved_cid": "",
            "message": message,
            "preview": preview,
            "status": "queued",
            "result_preview": "",
        }
        entries: list[dict[str, Any]] = data["entries"]
        entries.append(entry)
        if len(entries) > _LEDGER_MAX_ENTRIES:
            data["entries"] = entries[-_LEDGER_MAX_ENTRIES:]
        atomic_write_json(LEDGER_FILE, data)
        return dict(entry)


def ledger_update(job_id: int | None, **fields: Any) -> None:
    """更新指定账本条目的状态、resolved_cid 或结果摘要。"""
    if not job_id or int(job_id) <= 0:
        return
    with _LEDGER_LOCK:
        data, ok_read = _load_ledger_unlocked()
        if not ok_read:
            return
        for entry in reversed(data["entries"]):
            if isinstance(entry, dict) and int(entry.get("id") or 0) == int(job_id):
                for k, v in fields.items():
                    if k == "result_preview":
                        entry[k] = " ".join(str(v or "").split())[:240]
                    elif k in ("status", "resolved_cid"):
                        entry[k] = str(v or "").strip()[:240]
                entry["updated_at"] = time.strftime("%m-%d %H:%M:%S")
                atomic_write_json(LEDGER_FILE, data)
                return


def ledger_recover_orphans() -> int:
    """进程启动时清理上次异常退出遗留在 conv_ledger.json 中的在途僵尸态，统一改标 failed 以便 /retry。"""
    recovered = 0
    now_str = time.strftime("%m-%d %H:%M:%S")
    with _LEDGER_LOCK:
        data, ok_read = _load_ledger_unlocked()
        if not ok_read:
            return 0
        for entry in data["entries"]:
            if isinstance(entry, dict) and str(entry.get("status") or "") in _IN_FLIGHT_LEDGER_STATUSES:
                entry["status"] = "failed"
                entry["updated_at"] = now_str
                if not str(entry.get("result_preview") or "").strip():
                    entry["result_preview"] = "进程重启时该任务未完成，已自动标记失败（可 /retry 重发）"
                recovered += 1
        if recovered > 0:
            atomic_write_json(LEDGER_FILE, data)
    return recovered


def ledger_get_retry_entry(job_id: int | None = None) -> dict[str, Any] | None:
    """
    取出待重试的委派记录：
    - 指定 ID：按 ID 查；若仍在执行中返回带 _in_flight=True 的标记供调用方拦截；
    - 无参：仅检查最新一条（避免跨过已成功任务复活多日前旧 failed，且绝不重复派发正在执行的在途任务）。
    """
    with _LEDGER_LOCK:
        data, _ = _load_ledger_unlocked()
        entries = [e for e in data["entries"] if isinstance(e, dict) and (e.get("message") or "").strip()]
        if not entries:
            return None
        if job_id is not None and int(job_id) > 0:
            for e in reversed(entries):
                if int(e.get("id") or 0) == int(job_id):
                    out = dict(e)
                    if str(out.get("status") or "") in _IN_FLIGHT_LEDGER_STATUSES:
                        out["_in_flight"] = True
                    return out
            return None
        latest = dict(entries[-1])
        st = str(latest.get("status") or "")
        if st in _IN_FLIGHT_LEDGER_STATUSES:
            latest["_in_flight"] = True
            return latest
        if st == "failed":
            return latest
        latest["_not_failed"] = True
        return latest


def format_ledger_report(limit: int = 6) -> str:
    """渲染最近跨会话委派账本，方便排查卡住/失败原因与一键 /retry。"""
    with _LEDGER_LOCK:
        data, _ = _load_ledger_unlocked()
        entries = [e for e in data["entries"] if isinstance(e, dict)]
    if not entries:
        return "跨会话委派账本目前为空，还没有发过 /desktop、/x 或 /conv send 记录喵~"
    status_map = {
        "queued": "排队中",
        "sending": "发送中",
        "waiting_reply": "等回复",
        "waiting_async": "等子代理",
        "completed": "已完成",
        "retried": "已重试",
        "failed": "失败(可/retry)",
    }
    lines = ["=== AGY 跨会话委派账本（最近记录）===", ""]
    for e in reversed(entries[-max(1, int(limit)) :]):
        st_label = status_map.get(str(e.get("status") or ""), str(e.get("status") or "未知"))
        cid_s = str(e.get("resolved_cid") or "")[:8]
        cid_tag = f" ({cid_s})" if cid_s else ""
        src = str(e.get("source_cmd") or "/conv")
        lines.append(
            f"#{e.get('id')} [{st_label}] {src} -> {e.get('target')}{cid_tag} | {e.get('updated_at') or e.get('created_at')}"
        )
        lines.append(f"   指令：{e.get('preview', '')}")
        rp = str(e.get("result_preview") or "").strip()
        if rp:
            lines.append(f"   结果：{rp[:110]}")
    lines.append("")
    lines.append("发 `/retry` 可一键重发最近失败的指令，或发 `/retry <编号>` 重发指定条目喵~")
    return "\n".join(lines)


def split_for_qq(text: str, max_chars: int = 1500, max_chunks: int = 5) -> list[str]:
    """按段落/换行优雅切分超长消息，避免 QQ 单条气泡过长被客户端截断。"""
    s = (text or "").strip()
    if not s:
        return []
    limit = max(300, int(max_chars))
    if len(s) <= limit:
        return [s]

    chunks: list[str] = []
    rem = s
    while rem and len(chunks) < max_chunks:
        if len(rem) <= limit:
            chunks.append(rem.strip())
            rem = ""
            break
        # 优先在双换行、其次单换行、其次句末标点处切分
        window = rem[:limit]
        cut = window.rfind("\n\n")
        if cut < int(limit * 0.45):
            cut = window.rfind("\n")
        if cut < int(limit * 0.45):
            for sep in ("。", "！", "？", ". ", "；"):
                pos = window.rfind(sep)
                if pos >= int(limit * 0.45):
                    cut = pos + len(sep)
                    break
        if cut < int(limit * 0.35):
            cut = limit
        part = rem[:cut].strip()
        if part:
            chunks.append(part)
        rem = rem[cut:].lstrip()

    if rem and chunks:
        chunks[-1] = chunks[-1] + "\n...（后续内容过长已省略，请到桌面端查看完整原文）"

    if len(chunks) > 1:
        total = len(chunks)
        chunks = [f"{c}\n（{i}/{total}）" for i, c in enumerate(chunks, 1)]
    return chunks


@contextmanager
def _acquire_gui_input_lock(timeout_sec: float = 30.0) -> Iterator[bool]:
    """进程内 + 跨进程文件互斥锁，防止并发键鼠粘贴踩坏剪贴板与前台焦点。"""
    with acquire_file_lock(
        GUI_LOCK_FILE,
        timeout_sec=timeout_sec,
        poll_interval=0.1,
        thread_lock=_GUI_INPUT_LOCK,
    ) as locked:
        yield locked


@contextmanager
def _acquire_cli_conv_lock(conv_id: str, timeout_sec: float = 30.0) -> Iterator[bool]:
    """按 cid 粒度的进程内 + 跨进程互斥锁，防止并发 agy --resume 同一 CLI 会话引发状态踩踏。"""
    safe_cid = re.sub(r"[^a-zA-Z0-9_-]+", "_", (conv_id or "").strip())[:48] or "default"
    with _CLI_CONV_LOCKS_GUARD:
        tlock = _CLI_CONV_LOCKS.setdefault(safe_cid, threading.Lock())
    lock_file = STATE_DIR / f"agy_cli_{safe_cid}.lock"
    with acquire_file_lock(
        lock_file,
        timeout_sec=timeout_sec,
        poll_interval=0.1,
        thread_lock=tlock,
    ) as locked:
        yield locked


def _clean_user_content(raw: str) -> str:
    text = (raw or "").strip()
    m = _USER_REQ_RE.search(text)
    if m:
        return m.group(1).strip()
    return text


def _transcript_path(conv_id: str) -> Path:
    return BRAIN_DIR / conv_id / ".system_generated" / "logs" / "transcript.jsonl"


def _transcript_full_path_from_compact(compact_path: Path) -> Path:
    return compact_path.with_name("transcript_full.jsonl")


def _is_content_truncated(obj: dict[str, Any], content: str) -> bool:
    tf = obj.get("truncated_fields")
    if isinstance(tf, list) and "content" in tf:
        return True
    return "<truncated " in content and " bytes>" in content


def _fetch_full_step_contents(compact_path: Path, step_indices: set[int]) -> dict[int, str]:
    """当 transcript.jsonl 命中 truncated_fields 时，按 step_index 从同目录 transcript_full.jsonl 精准回读完整原文。"""
    if not step_indices:
        return {}
    full_path = _transcript_full_path_from_compact(compact_path)
    if not full_path.exists():
        return {}
    wanted = {int(s) for s in step_indices if isinstance(s, int) and s >= 0}
    if not wanted:
        return {}

    def _extract(lines_iter: Any) -> dict[int, str]:
        found: dict[int, str] = {}
        for ln in lines_iter:
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            si = obj.get("step_index")
            if isinstance(si, int) and si in wanted:
                stype = obj.get("type")
                if stype == "USER_INPUT":
                    raw_c = obj.get("content")
                    if isinstance(raw_c, str) and raw_c.strip():
                        found[si] = _clean_user_content(raw_c)
                elif stype == "PLANNER_RESPONSE" and obj.get("status") == "DONE":
                    raw_c = obj.get("content")
                    if isinstance(raw_c, str) and raw_c.strip():
                        found[si] = raw_c.strip()
        return found

    try:
        st = full_path.stat()
        tail_window = 512 * 1024
        if st.st_size > tail_window:
            with full_path.open("rb") as fb:
                fb.seek(max(0, st.st_size - tail_window))
                tail_bytes = fb.read()
            nl = tail_bytes.find(b"\n")
            if nl >= 0:
                tail_bytes = tail_bytes[nl + 1 :]
            found = _extract(tail_bytes.decode("utf-8", errors="replace").splitlines())
            if wanted.issubset(found.keys()):
                return found
        with full_path.open("r", encoding="utf-8", errors="replace") as f:
            return _extract(f)
    except OSError:
        return {}


_TRANSCRIPT_CACHE_LOCK = threading.Lock()
_TRANSCRIPT_CACHE: dict[tuple[str, int, int, int], tuple[list[dict[str, Any]], int, str]] = {}
_TRANSCRIPT_CACHE_MAX = 64
_TRANSCRIPT_TAIL_THRESHOLD = 256 * 1024
_TRANSCRIPT_HEAD_BYTES = 32 * 1024


def _parse_transcript_lines(lines: list[str]) -> tuple[list[dict[str, Any]], int, str]:
    turns: list[dict[str, Any]] = []
    max_step = -1
    first_user = ""
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        si = obj.get("step_index")
        if isinstance(si, int) and si > max_step:
            max_step = si
        stype = obj.get("type")
        if stype == "USER_INPUT" and obj.get("source") == "USER_EXPLICIT":
            txt = _clean_user_content(str(obj.get("content") or ""))
            if txt:
                if not first_user:
                    first_user = txt
                turns.append(
                    {
                        "role": "user",
                        "text": txt,
                        "step_index": si if isinstance(si, int) else -1,
                        "ts": str(obj.get("created_at") or ""),
                        "truncated": _is_content_truncated(obj, txt),
                    }
                )
        elif (
            stype == "PLANNER_RESPONSE"
            and obj.get("status") == "DONE"
            and isinstance(obj.get("content"), str)
            and obj["content"].strip()
            and not obj.get("tool_calls")
        ):
            asst_txt = obj["content"].strip()
            turns.append(
                {
                    "role": "assistant",
                    "text": asst_txt,
                    "step_index": si if isinstance(si, int) else -1,
                    "ts": str(obj.get("created_at") or ""),
                    "truncated": _is_content_truncated(obj, asst_txt),
                }
            )
    return turns, max_step, first_user


def _parse_transcript_turns(path: Path, max_turns: int = 8) -> tuple[list[dict[str, Any]], int, str]:
    """
    解析 transcript.jsonl（带 mtime/size 缓存与超大文件头尾分段快读），返回:
      (turns, max_step_index, first_user_msg)
    """
    if not path.exists():
        return [], -1, ""
    try:
        st = path.stat()
    except OSError:
        return [], -1, ""

    cache_key = (str(path), st.st_mtime_ns, st.st_size, int(max_turns))
    with _TRANSCRIPT_CACHE_LOCK:
        cached = _TRANSCRIPT_CACHE.get(cache_key)
        if cached is not None:
            return [dict(t) for t in cached[0]], cached[1], cached[2]

    turns: list[dict[str, Any]] = []
    max_step = -1
    first_user = ""
    try:
        used_fast_tail = False
        if max_turns > 0 and st.st_size > _TRANSCRIPT_TAIL_THRESHOLD:
            with path.open("rb") as fb:
                head_raw = fb.read(_TRANSCRIPT_HEAD_BYTES).decode("utf-8", errors="replace")
                _, _, head_first = _parse_transcript_lines(head_raw.splitlines())
                fb.seek(max(0, st.st_size - _TRANSCRIPT_TAIL_THRESHOLD))
                tail_bytes = fb.read()
            # 从首个完整换行后开始解码，丢弃可能截断的首行残片
            nl = tail_bytes.find(b"\n")
            if nl >= 0:
                tail_bytes = tail_bytes[nl + 1 :]
            tail_turns, tail_max, tail_first = _parse_transcript_lines(
                tail_bytes.decode("utf-8", errors="replace").splitlines()
            )
            if len(tail_turns) >= max_turns:
                turns = tail_turns[-max_turns:]
                max_step = tail_max
                first_user = head_first or tail_first
                used_fast_tail = True

        if not used_fast_tail:
            with path.open("r", encoding="utf-8", errors="replace") as f:
                full_turns, full_max, full_first = _parse_transcript_lines(f.readlines())
            turns = full_turns[-max_turns:] if max_turns > 0 else full_turns
            max_step = full_max
            first_user = full_first
    except OSError:
        return [], -1, ""

    with _TRANSCRIPT_CACHE_LOCK:
        if len(_TRANSCRIPT_CACHE) >= _TRANSCRIPT_CACHE_MAX:
            _TRANSCRIPT_CACHE.pop(next(iter(_TRANSCRIPT_CACHE)))
        _TRANSCRIPT_CACHE[cache_key] = ([dict(t) for t in turns], max_step, first_user)
    return turns, max_step, first_user


_EXCLUDED_GUI_PROCS = {
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "vivaldi.exe",
    "360chrome.exe",
    "360se.exe",
    "qqbrowser.exe",
    "sogouexplorer.exe",
    "iexplore.exe",
    "windowsterminal.exe",
    "powershell.exe",
    "pwsh.exe",
    "cmd.exe",
    "explorer.exe",
    "code.exe",
}


def _get_process_image_name(pid: int) -> str:
    """零子进程开销读取 Windows 进程可执行文件小写基名，用于防止标题误匹配浏览器。"""
    if os.name != "nt" or pid <= 0:
        return ""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = ctypes.c_ulong(len(buf))
        if ctypes.windll.kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name.lower()
    except Exception:
        pass
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)
    return ""


def _is_antigravity_gui_window(pid: int, title: str, agy_pids: set[int], proc_name: str = "") -> bool:
    """判定窗口是否真正归属 Antigravity 桌面客户端，严格杜绝误激活打开同名网页的浏览器。"""
    pname = (proc_name or "").strip().lower()
    if pname in _EXCLUDED_GUI_PROCS:
        return False
    if agy_pids:
        return pid in agy_pids
    if pname == "antigravity.exe":
        return True
    if "Antigravity" in title and pname and pname not in _EXCLUDED_GUI_PROCS:
        return True
    return False


def get_active_gui_window() -> tuple[int, str, tuple[int, int, int, int]] | None:
    """查找当前运行的 Antigravity 桌面窗口，返回 (hwnd, title, (l, t, r, b))。"""
    try:
        import win32gui  # type: ignore
        import win32process  # type: ignore
    except ImportError:
        return None

    # 直接使用零子进程的 ctypes _get_process_image_name 识别 Antigravity.exe，避免拉起沉重 powershell 子进程
    agy_pids: set[int] = set()

    found: list[tuple[int, int, str, tuple[int, int, int, int]]] = []

    def _cb(hwnd: int, _extra: Any) -> bool:
        if not win32gui.IsWindowVisible(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd) or ""
        if not title.strip():
            return True
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        proc_name = _get_process_image_name(pid)
        if _is_antigravity_gui_window(pid, title, agy_pids, proc_name):
            is_iconic = bool(win32gui.IsIconic(hwnd))
            rect = win32gui.GetWindowRect(hwnd)
            # 放行最小化窗口（Windows 最小化矩形约 160x28），确保后续 SW_RESTORE 能正确唤醒
            if is_iconic or ((rect[2] - rect[0]) >= 400 and (rect[3] - rect[1]) >= 300):
                found.append((1 if is_iconic else 0, hwnd, title, rect))
        return True

    win32gui.EnumWindows(_cb, None)
    if not found:
        return None
    found.sort(key=lambda item: item[0])
    _, hwnd, title, rect = found[0]
    return (hwnd, title, rect)


def _list_gui_conversations(limit: int = 12) -> list[dict[str, Any]]:
    if not BRAIN_DIR.exists():
        return []
    candidates: list[tuple[float, str, Path]] = []
    for sub in BRAIN_DIR.iterdir():
        if not sub.is_dir() or not _UUID_RE.match(sub.name):
            continue
        tp = _transcript_path(sub.name)
        if tp.exists():
            try:
                candidates.append((tp.stat().st_mtime, sub.name, tp))
            except OSError:
                continue
    candidates.sort(key=lambda x: x[0], reverse=True)

    items: list[dict[str, Any]] = []
    for mtime, cid, tp in candidates[: max(limit * 2, 20)]:
        turns, max_step, first_user = _parse_transcript_turns(tp, max_turns=4)
        if not turns:
            continue
        last_user = ""
        for t in reversed(turns):
            if t["role"] == "user":
                last_user = t["text"]
                break
        summary = (first_user or last_user or "(无摘要)").replace("\n", " ")[:42]
        items.append(
            {
                "kind": "GUI",
                "id": cid,
                "mtime": mtime,
                "modified": time.strftime("%m-%d %H:%M", time.localtime(mtime)),
                "title": summary,
                "last_user": last_user.replace("\n", " ")[:40],
                "max_step": max_step,
            }
        )
        if len(items) >= limit:
            break
    return items


def _list_cli_conversations(limit: int = 8) -> list[dict[str, Any]]:
    agy_bin = os.environ.get("AGY_BIN", "agy.exe")
    try:
        rc, raw_out, _raw_err, timed_out = _run_cmd_tree_kill(
            [agy_bin, "conversations", "list", "--sort", "age", "--limit", "0"],
            timeout_sec=12.0,
        )
    except Exception:
        return []
    if timed_out or rc != 0:
        return []

    items: list[dict[str, Any]] = []
    line_re = re.compile(
        r"^([0-9a-f-]{36})\s+\S+\s+\S+\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+(\S+)\s+(.*)$",
        re.IGNORECASE,
    )
    for ln in reversed((raw_out or "").splitlines()):
        m = line_re.match(ln.strip())
        if not m:
            continue
        cid, mod_str, status, title = m.groups()
        title = title.strip()
        if any(title.startswith(pfx) for pfx in _QQ_INTERNAL_PREFIXES):
            continue
        items.append(
            {
                "kind": "CLI",
                "id": cid,
                "mtime": 0.0,
                "modified": mod_str[5:],
                "status": status,
                "title": title[:42],
            }
        )
        if len(items) >= limit:
            break
    return items


def _save_cache(items: list[dict[str, Any]]) -> None:
    atomic_write_json(CACHE_FILE, {"updated_at": time.time(), "items": items})


def _load_cache() -> list[dict[str, Any]]:
    data, ok = read_json_safe(CACHE_FILE, {}, expected_type=dict)
    if ok and isinstance(data, dict) and isinstance(data.get("items"), list):
        return data["items"]
    return []


def list_conversations(gui_limit: int = 10, cli_limit: int = 6) -> tuple[list[dict[str, Any]], str]:
    """列出最近活跃的 GUI + CLI 会话并落盘编号缓存，返回 (items, formatted_text)。"""
    gui_items = _list_gui_conversations(limit=gui_limit)
    cli_items = _list_cli_conversations(limit=cli_limit)
    seen: set[str] = set()
    merged: list[dict[str, Any]] = []
    for it in gui_items + cli_items:
        if it["id"] not in seen:
            seen.add(it["id"])
            merged.append(it)
    _save_cache(merged)

    win = get_active_gui_window()
    win_banner = f"当前桌面窗口：{win[1]}" if win else "当前桌面窗口：未检测到运行中的 Antigravity 窗口"

    lines = [
        "=== Antigravity 活跃会话列表 ===",
        win_banner,
        "",
    ]
    if not merged:
        lines.append("（暂未扫描到可用会话）")
    else:
        for idx, it in enumerate(merged, 1):
            lines.append(
                f"{idx}. [{it['kind']}] {it['title']}\n"
                f"   ID: {it['id'][:8]}... | 更新: {it['modified']}"
            )
    lines.extend(
        [
            "",
            "用法：",
            "• /conv read <编号|ID|关键词> [轮数] — 读取该会话最近回复",
            "• /conv send gui <指令> — 直接键鼠发给当前前台 AGY 窗口并转发回复",
            "• /conv send <编号|ID> <指令> — CLI 原生续接 / GUI 键鼠发给前台窗口并回读",
        ]
    )
    return merged, "\n".join(lines)


def resolve_conversation(target: str) -> dict[str, Any] | None:
    """将编号、UUID(前缀)或标题关键词解析为会话条目。"""
    key = (target or "").strip()
    if not key:
        return None
    items = _load_cache()
    if not items:
        items, _ = list_conversations()

    if key.isdigit():
        idx = int(key) - 1
        if 0 <= idx < len(items):
            return items[idx]

    low = key.lower()
    # 精确/前缀匹配 ID
    for it in items:
        if it["id"].lower().startswith(low):
            return it
    # 若直接传入完整 UUID 且在 brain 目录存在
    if _UUID_RE.match(key) and _transcript_path(key).exists():
        return {"kind": "GUI", "id": key, "title": key[:8]}
    # 关键词模糊匹配标题或最近问题
    for it in items:
        if low in str(it.get("title", "")).lower() or low in str(it.get("last_user", "")).lower():
            return it
    return None


def read_conversation(target: str = "gui", turns: int = 1) -> str:
    """读取指定 AGY 会话的最近若干轮对话（默认仅最新 1 轮，优先完整保留最新一条 AGY 回复防截断）。"""
    turns = max(1, min(12, int(turns)))
    t_clean = (target or "").strip() or "gui"
    if t_clean.lower() in ("gui", "window", "current", "桌面", "当前"):
        gui_items = _list_gui_conversations(limit=1)
        if not gui_items:
            return "未找到任何本地 AGY GUI 会话记录喵~"
        item = gui_items[0]
    else:
        item = resolve_conversation(t_clean)
        if item is None:
            return f"没找到匹配的 AGY 会话「{t_clean}」，先发 `/conv list` 看下编号吧喵~"

    cid = item["id"]
    tp = _transcript_path(cid)
    if not tp.exists():
        return (
            f"[{item['kind']}] 会话 {cid[:8]}（{item.get('title', '')}）暂无本地 transcript.jsonl；\n"
            "如果是 CLI 会话，可直接用 `/conv send <编号> <指令>` 向它发消息并获取回复。"
        )

    parsed, _max_step, _first = _parse_transcript_turns(tp, max_turns=turns * 2)
    if not parsed:
        return f"会话 {cid[:8]} 暂时没有可展示的用户/助手消息喵~"

    selected = parsed[-(turns * 2) :]
    trunc_steps = {
        int(t["step_index"])
        for t in selected
        if t.get("truncated") and isinstance(t.get("step_index"), int) and t["step_index"] >= 0
    }
    if trunc_steps:
        full_map = _fetch_full_step_contents(tp, trunc_steps)
        for t in selected:
            si = t.get("step_index")
            if isinstance(si, int) and si in full_map:
                t["text"] = full_map[si]
                t["truncated"] = False

    last_asst_idx = -1
    for i in range(len(selected) - 1, -1, -1):
        if selected[i]["role"] == "assistant":
            last_asst_idx = i
            break

    lines = [
        f"=== AGY 会话最新 {turns} 轮 [{item['kind']}] {cid[:8]} ===",
        "",
    ]
    for i, t in enumerate(selected):
        is_user = t["role"] == "user"
        who = "你" if is_user else "AGY"
        body = t["text"]
        if i == last_asst_idx:
            max_len = 4800 if turns == 1 else 2400
        elif is_user:
            max_len = 240 if turns == 1 else 160
        else:
            max_len = 320
        if len(body) > max_len:
            body = body[:max_len].rstrip() + "\n...（该条已精简，完整内容见桌面端）"
        lines.append(f"【{who}】{body}")
        lines.append("")

    if turns == 1:
        lines.append("（默认仅展示最新 1 轮防刷屏截断；翻更多请发 `/conv read gui 3`）")
    return "\n".join(lines).strip()


def _clipboard_get() -> str | None:
    try:
        import win32clipboard  # type: ignore
        import win32con  # type: ignore

        win32clipboard.OpenClipboard()
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                return str(win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT))
            return None
        finally:
            win32clipboard.CloseClipboard()
    except Exception:
        return None


def _clipboard_set(text: str) -> bool:
    try:
        import win32clipboard  # type: ignore
        import win32con  # type: ignore

        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
            return True
        finally:
            win32clipboard.CloseClipboard()
    except Exception:
        return False


def _locate_gui_chat_input_uia(
    hwnd: int,
    win_rect: tuple[int, int, int, int],
) -> tuple[int, int] | None:
    """
    通过 Windows UI Automation 在 Antigravity 窗口内动态定位真实「消息输入框」控件，
    彻底解决左侧/右侧/浏览器侧边栏突然打开导致固定比例坐标点偏的问题。
    """
    if os.name != "nt" or hwnd <= 0:
        return None
    ps_script = (
        "Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes; "
        f"$root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]::new({int(hwnd)})); "
        "if (-not $root) { exit 0 }; "
        "$wr = $root.Current.BoundingRectangle; "
        "$c1 = New-Object System.Windows.Automation.PropertyCondition("
        "[System.Windows.Automation.AutomationElement]::NameProperty, '消息输入框'); "
        "$c2 = New-Object System.Windows.Automation.PropertyCondition("
        "[System.Windows.Automation.AutomationElement]::NameProperty, 'Message input'); "
        "$or = New-Object System.Windows.Automation.OrCondition($c1, $c2); "
        "$el = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $or); "
        "if ($el) { "
        "$r = $el.Current.BoundingRectangle; "
        "if (-not [double]::IsInfinity($r.Left) -and -not [double]::IsInfinity($wr.Left) -and $r.Width -gt 40 -and $r.Height -gt 12 -and $wr.Width -gt 100 -and $wr.Height -gt 100) { "
        "try { $el.SetFocus() } catch {}; "
        "Write-Output ('{0},{1},{2},{3},{4},{5},{6},{7}' -f [int]$wr.Left,[int]$wr.Top,[int]$wr.Right,[int]$wr.Bottom,[int]$r.Left,[int]$r.Top,[int]$r.Right,[int]$r.Bottom) "
        "} }"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4.0,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = (proc.stdout or "").strip()
        parts = [p.strip() for p in out.splitlines()[-1].split(",")] if out else []
        if len(parts) == 8 and all(p.lstrip("-").isdigit() for p in parts):
            rl, rt, rr, rb, el_l, el_t, el_r, el_b = (int(p) for p in parts)
            wl, wt, wr, wb = win_rect
            if el_r > el_l + 40 and el_b > el_t + 12 and rr > rl + 100 and rb > rt + 100:
                # 消除 Windows DPI 缩放差异：按 UIA 窗口矩形到 win32gui 窗口矩形等比映射至 SetCursorPos 坐标系
                sx = (wr - wl) / float(rr - rl)
                sy = (wb - wt) / float(rb - rt)
                py_l = wl + int((el_l - rl) * sx)
                py_t = wt + int((el_t - rt) * sy)
                py_r = wl + int((el_r - rl) * sx)
                py_b = wt + int((el_b - rt) * sy)
                if py_r > py_l + 30 and py_b > py_t + 10 and py_l >= wl - 20 and py_r <= wr + 20 and py_t >= wt and py_b <= wb + 20:
                    # 点输入框左偏中位置，避开中右侧可能出现的悬浮快捷按钮
                    click_x = py_l + min(max(36, int((py_r - py_l) * 0.25)), 150)
                    click_y = (py_t + py_b) // 2
                    return (click_x, click_y)
    except Exception:
        pass
    return None


def _is_workstation_locked() -> bool:
    """检测 Windows 当前是否处于锁屏/安全桌面（Winlogon），避免无谓操作并给出明确提示。"""
    if os.name != "nt":
        return False
    try:
        DESKTOP_SWITCHDESKTOP = 0x0100
        hdesk = ctypes.windll.user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
        if not hdesk:
            return True
        ctypes.windll.user32.CloseDesktop(hdesk)
        return False
    except Exception:
        return False


def _wake_display_if_needed() -> None:
    """纯熄屏（显示器休眠但未锁屏）时，用 SC_MONITORPOWER(-1) + SetThreadExecutionState + 20px 鼠标移动强制点亮屏幕。"""
    if os.name != "nt":
        return
    try:
        ES_SYSTEM_REQUIRED = 0x00000001
        ES_DISPLAY_REQUIRED = 0x00000002
        HWND_BROADCAST = 0xFFFF
        WM_SYSCOMMAND = 0x0112
        SC_MONITORPOWER = 0xF170
        SMTO_ABORTIFHUNG = 0x0002
        ctypes.windll.kernel32.SetThreadExecutionState(ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)
        ctypes.windll.user32.SendMessageTimeoutW(
            HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, -1, SMTO_ABORTIFHUNG, 1000, None
        )
        MOUSEEVENTF_MOVE = 0x0001
        ctypes.windll.user32.mouse_event(MOUSEEVENTF_MOVE, 20, 0, 0, 0)
        time.sleep(0.08)
        ctypes.windll.user32.mouse_event(MOUSEEVENTF_MOVE, -20, 0, 0, 0)
        time.sleep(0.8)
    except Exception:
        pass


def _send_gui_paste_enter(hwnd: int, rect: tuple[int, int, int, int], text: str) -> tuple[bool, str]:
    """激活 Antigravity 桌面窗口，点击底部输入框，剪贴板粘贴指令并回车发送。"""
    try:
        import win32api  # type: ignore
        import win32con  # type: ignore
        import win32gui  # type: ignore
    except ImportError:
        return False, "本机缺少 pywin32 (win32gui/win32api)，无法执行键鼠控制"

    try:
        if _is_workstation_locked():
            return (
                False,
                "电脑当前处于锁屏状态，Windows 系统限制无法在锁屏界面操作桌面输入框；解锁后发 `/retry` 即可一键重发喵~",
            )
        _wake_display_if_needed()
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            time.sleep(0.3)

        # Windows 熄屏唤醒后 fg_hwnd 可能为空，直接调 win32gui.SetForegroundWindow 会抛 (0, 'SetForegroundWindow')；
        # 发送无副作用的 Alt 轻击 + AttachThreadInput + ctypes SetForegroundWindow 可稳定置顶且不炸异常
        VK_MENU = 0x12
        KEYEVENTF_KEYUP = 0x0002
        focused = False
        l = t = r = b = 0
        for _attempt in range(3):
            fg_hwnd = win32gui.GetForegroundWindow()
            cur_tid = win32api.GetCurrentThreadId()
            fg_tid = ctypes.windll.user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
            attached = False
            if fg_tid and fg_tid != cur_tid:
                attached = bool(ctypes.windll.user32.AttachThreadInput(fg_tid, cur_tid, True))
            try:
                win32api.keybd_event(VK_MENU, 0, 0, 0)
                time.sleep(0.02)
                win32api.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
                time.sleep(0.03)
                ctypes.windll.user32.BringWindowToTop(hwnd)
                ctypes.windll.user32.ShowWindow(hwnd, win32con.SW_SHOW)
                ctypes.windll.user32.SetForegroundWindow(hwnd)
            finally:
                if attached:
                    ctypes.windll.user32.AttachThreadInput(fg_tid, cur_tid, False)
            time.sleep(0.25)

            # 强校验窗口是否真正脱离最小化并成功置顶，防止锁屏/UAC/切窗时盲目向无关窗口 Ctrl+V + Return
            for _ in range(5):
                if not win32gui.IsIconic(hwnd) and win32gui.GetForegroundWindow() == hwnd:
                    l, t, r, b = win32gui.GetWindowRect(hwnd)
                    if (r - l) >= 400 and (b - t) >= 300 and l > -10000 and t > -10000:
                        focused = True
                        break
                time.sleep(0.08)
            if focused:
                break
        if not focused:
            cur_fg = win32gui.GetForegroundWindow()
            cur_fg_title = (win32gui.GetWindowText(cur_fg) or "")[:40] if cur_fg else "NONE"
            cur_fg_proc = ""
            if cur_fg:
                try:
                    import win32process  # type: ignore

                    _, fpid = win32process.GetWindowThreadProcessId(cur_fg)
                    cur_fg_proc = _get_process_image_name(fpid)
                except Exception:
                    pass
            return (
                False,
                f"无法将 Antigravity 桌面窗口置顶激活（当前前台={cur_fg_proc or 'none'}「{cur_fg_title}」，"
                f"目标最小化={bool(win32gui.IsIconic(hwnd))}），已中止粘贴防误发喵~",
            )

        w = max(1, r - l)
        h = max(1, b - t)
        uia_pt = _locate_gui_chat_input_uia(hwnd, (l, t, r, b))
        if uia_pt is not None:
            click_x, click_y = uia_pt
            locate_mode = "UIA"
        else:
            x_ratio = float(os.environ.get("AGY_GUI_INPUT_X_RATIO", "0.52"))
            y_offset = int(os.environ.get("AGY_GUI_INPUT_Y_OFFSET", "95"))
            click_x = l + int(w * x_ratio)
            click_y = max(t + 100, b - y_offset)
            locate_mode = "ratio"

        old_clip = _clipboard_get()
        if not _clipboard_set(text):
            return False, "写入 Windows 剪贴板失败"

        try:
            win32api.SetCursorPos((click_x, click_y))
            time.sleep(0.08)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
            time.sleep(0.04)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            time.sleep(0.15)

            # Ctrl+V 粘贴
            VK_CONTROL = 0x11
            VK_V = 0x56
            VK_RETURN = 0x0D
            KEYEVENTF_KEYUP = 0x0002
            win32api.keybd_event(VK_CONTROL, 0, 0, 0)
            time.sleep(0.03)
            win32api.keybd_event(VK_V, 0, 0, 0)
            time.sleep(0.03)
            win32api.keybd_event(VK_V, 0, KEYEVENTF_KEYUP, 0)
            time.sleep(0.03)
            win32api.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
            time.sleep(0.18)

            # Enter 发送
            win32api.keybd_event(VK_RETURN, 0, 0, 0)
            time.sleep(0.04)
            win32api.keybd_event(VK_RETURN, 0, KEYEVENTF_KEYUP, 0)
        finally:
            time.sleep(0.2)
            if old_clip is not None:
                _clipboard_set(old_clip)

        return True, f"已向 AGY 窗口点击 ({click_x}, {click_y}) [{locate_mode}] 粘贴并回车发送"
    except Exception as exc:
        return False, f"键鼠控制发送异常: {exc}"


def _snapshot_brain_transcripts() -> dict[str, tuple[float, int]]:
    """记录所有 GUI 会话 transcript.jsonl 的 (mtime, size) 快照，用于精确识别哪条会话收到了刚发出的消息。"""
    snap: dict[str, tuple[float, int]] = {}
    if not BRAIN_DIR.exists():
        return snap
    for sub in BRAIN_DIR.iterdir():
        if not sub.is_dir() or not _UUID_RE.match(sub.name):
            continue
        tp = _transcript_path(sub.name)
        if tp.exists():
            try:
                st = tp.stat()
                snap[sub.name] = (st.st_mtime, st.st_size)
            except OSError:
                continue
    return snap


def _parse_new_user_inputs_since(path: Path, offset: int) -> list[dict[str, Any]]:
    """仅解析 transcript.jsonl 在字节偏移 offset 之后新追加的 USER_INPUT，防重复短词误匹配历史旧轮次。"""
    if not path.exists():
        return []
    new_inputs: list[dict[str, Any]] = []
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            end_pos = f.tell()
            start_pos = offset if 0 < offset <= end_pos else 0
            if offset > 0 and start_pos == end_pos:
                return []
            f.seek(start_pos)
            raw_bytes = f.read()
    except OSError:
        return []

    for ln in raw_bytes.decode("utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "USER_INPUT" and obj.get("source") == "USER_EXPLICIT":
            txt = _clean_user_content(str(obj.get("content") or ""))
            if txt:
                si = obj.get("step_index")
                new_inputs.append(
                    {
                        "role": "user",
                        "text": txt,
                        "step_index": si if isinstance(si, int) else -1,
                        "ts": str(obj.get("created_at") or ""),
                    }
                )
    return new_inputs


def _detect_gui_delivery(
    before_snap: dict[str, tuple[float, int]],
    sent_text: str,
    detect_timeout_sec: float = 16.0,
) -> tuple[bool, str, int, str]:
    """阶段 1：在 detect_timeout_sec 秒内仅从新增字节行确认哪条会话落盘了新的 USER_INPUT（空白归一化防换行误判）。"""
    start = time.time()
    norm_probe = "".join((sent_text or "").split())[:24]
    while time.time() - start < detect_timeout_sec:
        now_snap = _snapshot_brain_transcripts()
        for cid, (_mt, sz) in now_snap.items():
            old = before_snap.get(cid)
            if old is not None and sz <= old[1]:
                continue
            start_off = old[1] if old is not None else 0
            tp = _transcript_path(cid)
            new_turns = _parse_new_user_inputs_since(tp, start_off)
            for t in reversed(new_turns):
                norm_txt = "".join((t["text"] or "").split())
                if not norm_probe or norm_probe in norm_txt:
                    return True, cid, int(t["step_index"]), ""
        time.sleep(0.5)
    return (
        False,
        "",
        -1,
        f"已执行键鼠粘贴回车，但 {int(detect_timeout_sec)} 秒内未在任何 AGY 会话日志里检测到新消息落盘。\n"
        "可能原因：AGY 窗口输入框焦点偏移（可微调环境变量 AGY_GUI_INPUT_X_RATIO / AGY_GUI_INPUT_Y_OFFSET）或当前窗口未处于对话页。\n"
        "👉 直接发 `/retry`（或 `/重试`）即可一键重发上一条指令，不用重新打字喵~",
    )


_SUBAGENT_CONV_ID_RE = re.compile(
    r'"conversationId"\s*:\s*"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"'
    r'|Message sent to "([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"',
    re.IGNORECASE,
)
_SYS_MSG_SENDER_RE = re.compile(
    r"\bsender=([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b",
    re.IGNORECASE,
)


def _inspect_conv_progress_since(path: Path, user_step_idx: int) -> dict[str, Any]:
    """
    检查 transcript.jsonl 中 step_index > user_step_idx（截至下一条 USER_EXPLICIT 之前）的真实执行进度：
    - 追踪并发派发的子代理 UUID 集合 pending_subagents，精准判定多路子代理是否全部回调；
    - 识别 ERROR_MESSAGE 快速失败，避免死等 180~600s；
    - 区分“派发子代理后的过渡回执”与“子代理回报唤醒后的最终回复”。
    """
    res: dict[str, Any] = {
        "max_step": user_step_idx,
        "next_user_step": -1,
        "last_async_dispatch_step": -1,
        "last_wakeup_step": -1,
        "pending_subagents": [],
        "last_error_step": -1,
        "last_error_text": "",
        "assistant_replies": [],  # list[tuple[int, str, bool]]
    }
    if not path.exists():
        return res

    def _scan_lines(lines: list[str]) -> tuple[bool, dict[str, Any]]:
        found_anchor = user_step_idx < 0
        pending_ids: set[str] = set()
        saw_any_uuid = False
        out: dict[str, Any] = {
            "max_step": user_step_idx,
            "next_user_step": -1,
            "last_async_dispatch_step": -1,
            "last_wakeup_step": -1,
            "pending_subagents": [],
            "last_error_step": -1,
            "last_error_text": "",
            "assistant_replies": [],
        }
        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            si = obj.get("step_index")
            if not isinstance(si, int):
                continue
            if si <= user_step_idx:
                if si == user_step_idx:
                    found_anchor = True
                continue

            stype = obj.get("type")
            # 一旦用户在桌面端发了下一条显式消息，停止扫描后续轮次防串台
            if stype == "USER_INPUT" and obj.get("source") == "USER_EXPLICIT":
                out["next_user_step"] = si
                break

            # 仅对真实工作步骤推进 max_step，避免 CHECKPOINT 等终态元事件阻塞收尾
            if stype == "SYSTEM_MESSAGE":
                content_s = str(obj.get("content") or "")
                m_sender = _SYS_MSG_SENDER_RE.search(content_s)
                if m_sender:
                    sender_uuid = m_sender.group(1).lower()
                    pending_ids.discard(sender_uuid)
                    if si > out["max_step"]:
                        out["max_step"] = si
                    out["last_wakeup_step"] = si
                elif "sender=system" not in content_s.lower():
                    if si > out["max_step"]:
                        out["max_step"] = si
                    out["last_wakeup_step"] = si
            elif stype == "GENERIC":
                if si > out["max_step"]:
                    out["max_step"] = si
                content_s = str(obj.get("content") or "")
                for m_cid in _SUBAGENT_CONV_ID_RE.finditer(content_s):
                    sub_uuid = (m_cid.group(1) or m_cid.group(2) or "").lower()
                    if sub_uuid:
                        pending_ids.add(sub_uuid)
                        saw_any_uuid = True
            elif stype == "ERROR_MESSAGE":
                if si > out["max_step"]:
                    out["max_step"] = si
                out["last_error_step"] = si
                out["last_error_text"] = " ".join(str(obj.get("content") or "").split())[:220]
            elif stype == "PLANNER_RESPONSE":
                tcalls = obj.get("tool_calls")
                if isinstance(tcalls, list) and tcalls:
                    if si > out["max_step"]:
                        out["max_step"] = si
                    for tc in tcalls:
                        if isinstance(tc, dict) and str(tc.get("name") or "").strip() in _ASYNC_DISPATCH_TOOLS:
                            if si > out["last_async_dispatch_step"]:
                                out["last_async_dispatch_step"] = si
                elif (
                    obj.get("status") == "DONE"
                    and isinstance(obj.get("content"), str)
                    and obj["content"].strip()
                ):
                    if si > out["max_step"]:
                        out["max_step"] = si
                    asst_txt = obj["content"].strip()
                    out["assistant_replies"].append((si, asst_txt, _is_content_truncated(obj, asst_txt)))
        out["pending_subagents"] = sorted(pending_ids)
        out["saw_subagent_uuid"] = saw_any_uuid
        return found_anchor, out

    try:
        st = path.stat()
        if st.st_size > _TRANSCRIPT_TAIL_THRESHOLD:
            with path.open("rb") as fb:
                fb.seek(max(0, st.st_size - _TRANSCRIPT_TAIL_THRESHOLD))
                tail_bytes = fb.read()
            nl = tail_bytes.find(b"\n")
            if nl >= 0:
                tail_bytes = tail_bytes[nl + 1 :]
            found_anchor, out = _scan_lines(tail_bytes.decode("utf-8", errors="replace").splitlines())
            if found_anchor:
                return out
        with path.open("r", encoding="utf-8", errors="replace") as f:
            _found, out = _scan_lines(f.readlines())
        return out
    except OSError:
        return res


def _wait_gui_reply_for_conv(
    detected_cid: str,
    user_step_idx: int,
    idle_timeout_sec: int = 180,
    max_total_sec: int = 600,
    on_progress: Callable[[str], None] | None = None,
    ledger_id: int | None = None,
) -> tuple[bool, str, str]:
    """
    阶段 2：持续等待已确认送达的会话产出最终 PLANNER_RESPONSE (DONE + content + 无 tool_calls)。
    - last_size 初始化为 -1，确保首轮立即解析（快回复不干等超时）；
    - 自动识别异步子代理/工作流派发（invoke_subagent / send_message / run_workflow）：
      遇到派发后的过渡回执时不提前结束，而是继续盯日志直到 SYSTEM_MESSAGE 唤醒并产出最终回复。
    """
    start = time.time()
    tp = _transcript_path(detected_cid)
    last_size = -1
    last_activity = start
    next_hb = start + 90.0
    candidate_reply: tuple[int, str, bool, float] | None = None
    last_interim_reply: tuple[int, str, bool] | None = None
    pending_error: tuple[int, str, float] | None = None
    sent_interim_step = -1
    waiting_async = False
    active_subagents: list[str] = []
    last_sub_total_size = -1
    last_ledger_status = "waiting_reply"

    def _materialize_reply(step_idx: int, text_val: str, is_trunc: bool) -> str:
        if is_trunc and step_idx >= 0:
            full_map = _fetch_full_step_contents(tp, {step_idx})
            if step_idx in full_map:
                return full_map[step_idx]
        return text_val

    def _measure_subagents_size(sub_ids: list[str]) -> int:
        total = 0
        for sid in sub_ids:
            stp = _transcript_path(sid)
            try:
                if stp.exists():
                    total += stp.stat().st_size
            except OSError:
                pass
        return total

    while True:
        now = time.time()
        effective_idle = max(idle_timeout_sec, 300) if waiting_async else idle_timeout_sec
        effective_max_total = max(max_total_sec, 1200) if waiting_async else max_total_sec
        if now - start >= effective_max_total:
            if last_interim_reply is not None and last_interim_reply[0] != sent_interim_step:
                body = _materialize_reply(*last_interim_reply)
                return (
                    False,
                    detected_cid,
                    f"{body}\n\n（注：后台子代理超过 {effective_max_total} 秒未回传最终结果，可发 `/conv read gui` 查看进展或 `/retry` 重发）",
                )
            return (
                False,
                detected_cid,
                f"等待 AGY 窗口（{detected_cid[:8]}）最终回复超过 {effective_max_total} 秒总上限（可发 `/conv read gui` 查看最新进展）。",
            )
        if now - last_activity >= effective_idle:
            if last_interim_reply is not None and last_interim_reply[0] != sent_interim_step:
                body = _materialize_reply(*last_interim_reply)
                return (
                    False,
                    detected_cid,
                    f"{body}\n\n（注：后台子代理连续 {effective_idle} 秒无新进展，可发 `/conv read gui` 查看或 `/retry` 重发）",
                )
            return (
                False,
                detected_cid,
                f"AGY 窗口（{detected_cid[:8]}）及子代理连续 {effective_idle} 秒无新进展，已停止等待（可发 `/conv read gui` 查看）。",
            )

        if on_progress and now >= next_hb:
            try:
                status_hint = (
                    f"后台 {len(active_subagents)} 个子代理仍在运行中"
                    if (waiting_async and active_subagents)
                    else ("后台子代理仍在执行中" if waiting_async else "还在处理你的指令")
                )
                on_progress(
                    f"AGY 桌面会话（{detected_cid[:8]}）{status_hint}喵~（已等待 {int(now - start)} 秒）"
                )
            except Exception:
                pass
            next_hb = now + 120.0

        # 异步等待期间联动探活所有在途子代理的 transcript.jsonl，只要子代理还在干活就刷新活跃时间，绝不误判卡死
        if waiting_async and active_subagents:
            sub_sz = _measure_subagents_size(active_subagents)
            if sub_sz != last_sub_total_size:
                last_sub_total_size = sub_sz
                last_activity = now

        cur_size = tp.stat().st_size if tp.exists() else 0
        if cur_size != last_size:
            last_size = cur_size
            last_activity = now
            prog = _inspect_conv_progress_since(tp, user_step_idx)
            replies: list[tuple[int, str, bool]] = prog["assistant_replies"]
            last_async = int(prog["last_async_dispatch_step"])
            last_wakeup = int(prog["last_wakeup_step"])
            next_user = int(prog["next_user_step"])
            max_step = int(prog["max_step"])
            pending_subs: list[str] = list(prog.get("pending_subagents") or [])
            active_subagents = pending_subs
            saw_uuid = bool(prog.get("saw_subagent_uuid"))
            last_err_step = int(prog.get("last_error_step", -1))
            last_err_text = str(prog.get("last_error_text") or "")

            # 如果用户在桌面端手动发了下一条新消息，立刻用本轮已有回复收尾防串轮
            if next_user > user_step_idx:
                if replies:
                    return True, detected_cid, _materialize_reply(*replies[-1])
                return False, detected_cid, f"检测到你在桌面端已发起新对话（step {next_user}），已停止等待上一条指令。"

            # 若最新工作步骤停在 ERROR_MESSAGE，静默 4 秒无重试即快速失败，不死等 180s
            if last_err_step >= max_step and last_err_step > user_step_idx:
                pending_error = (last_err_step, last_err_text, now)
            else:
                pending_error = None

            if saw_uuid:
                waiting_async = bool(pending_subs)
            else:
                waiting_async = last_async > last_wakeup
            desired_st = "waiting_async" if waiting_async else "waiting_reply"
            if desired_st != last_ledger_status:
                last_ledger_status = desired_st
                ledger_update(ledger_id, status=desired_st)
            latest_asst = replies[-1] if replies else None

            if waiting_async:
                # 已派发异步子代理且仍有未回报的子代理：过渡回执只作进度提示，绝不提前结束等待！
                candidate_reply = None
                if latest_asst is not None and latest_asst[0] > last_async:
                    last_interim_reply = latest_asst
                    if on_progress and latest_asst[0] != sent_interim_step:
                        sent_interim_step = latest_asst[0]
                        try:
                            on_progress(f"【桌面端进度】{_materialize_reply(*latest_asst)}")
                        except Exception:
                            pass
            else:
                # 无挂起异步子代理，或所有子代理均已通过 SYSTEM_MESSAGE 唤醒并产出新的最终回复
                if (
                    latest_asst is not None
                    and latest_asst[0] >= max_step
                    and (last_wakeup < 0 or latest_asst[0] > last_wakeup)
                ):
                    candidate_reply = (latest_asst[0], latest_asst[1], latest_asst[2], now)
                else:
                    candidate_reply = None

        if pending_error is not None and (now - pending_error[2]) >= 4.0:
            err_msg = pending_error[1] or "桌面端会话发生异常错误"
            return (
                False,
                detected_cid,
                f"AGY 桌面会话（{detected_cid[:8]}）执行出错：{err_msg}\n👉 可发 `/retry` 重试喵~",
            )

        # 确认最终回复落盘后静默 2 秒无后续工具调用，即判定本轮结束
        if candidate_reply is not None and (now - candidate_reply[3]) >= 2.0:
            return True, detected_cid, _materialize_reply(candidate_reply[0], candidate_reply[1], candidate_reply[2])

        time.sleep(0.8)


def send_to_conversation(
    target: str,
    message: str,
    on_progress: Callable[[str], None] | None = None,
    ledger_id: int | None = None,
) -> tuple[bool, str]:
    """
    向指定 AGY 会话转告指令并拿回回复：
    - target == "gui" 或解析为 GUI 会话：激活桌面 Antigravity 窗口，键鼠粘贴回车发送，并监听 transcript.jsonl 转发回复；
    - 解析为 CLI 会话：直接 agy --resume <id> 原生续接并转发回复。
    """
    def _fail(msg_err: str, cid_val: str = "") -> tuple[bool, str]:
        ledger_update(ledger_id, status="failed", resolved_cid=cid_val, result_preview=msg_err)
        return False, msg_err

    msg = (message or "").strip()
    if not msg:
        return _fail("要转告的指令不能为空喵~")

    t_clean = (target or "").strip()
    is_gui_direct = t_clean.lower() in ("gui", "window", "current", "桌面", "当前")
    item = None if is_gui_direct else resolve_conversation(t_clean)

    if not is_gui_direct and item is None:
        return _fail(
            f"没找到匹配的 AGY 会话「{t_clean}」，先发 `/conv list` 查看编号，或直接发 `/conv send gui <指令>` 发给当前桌面窗口喵~"
        )

    # 1) CLI 会话：原生 agy --resume 续接
    if item is not None and item.get("kind") == "CLI":
        cid = item["id"]
        ledger_update(ledger_id, status="sending", resolved_cid=cid)
        from core import agy_runner as _agy_runner

        agy_bin = os.environ.get("AGY_BIN", "agy.exe")
        model = os.environ.get("AGY_TIER2_MODEL", "gemini-4-neon-medium")
        effort = _agy_runner.resolve_model_effort(model, "AGY_TIER2_EFFORT", "medium")
        workdir = os.environ.get("AGY_WORKDIR", str(Path(__file__).resolve().parent.parent))
        cmd = [
            agy_bin,
            "--model",
            model,
            "--resume",
            cid,
            "--mode",
            "auto",
            "--disable-slash-commands",
            "--output-format",
            "json",
            "-p",
            msg,
        ]
        if effort:
            cmd[3:3] = ["--effort", effort]
        if os.environ.get("AGY_SKIP_PERMISSIONS", "0").strip() == "1":
            cmd.insert(1, "--dangerously-skip-permissions")
        with _acquire_cli_conv_lock(cid, timeout_sec=30.0) as locked:
            if not locked:
                return _fail(f"CLI 会话 {cid[:8]} 当前正在处理另一条转发指令，等待超时，请稍后再试喵~", cid)
            try:
                rc, raw_out, raw_err, timed_out = _run_cmd_tree_kill(
                    cmd,
                    cwd=workdir,
                    timeout_sec=300.0,
                )
            except Exception as exc:
                return _fail(f"调用 CLI 会话异常: {exc}", cid)

        if timed_out:
            return _fail(f"CLI 会话 {cid[:8]} 执行超时（超过 300 秒），已强杀进程树", cid)

        raw = (raw_out or "").strip()
        from core import agy_runner as _agy_runner

        env_obj = _agy_runner._parse_agy_json_envelope(raw)
        if env_obj is not None and _agy_runner._envelope_has_error(env_obj):
            err_detail = str(
                env_obj.get("error") or env_obj.get("message") or env_obj.get("response") or raw
            ).strip()[:300]
            return _fail(f"CLI 会话返回错误 (code={rc}): {err_detail}", cid)
        if rc != 0:
            return _fail(f"CLI 会话返回错误 (code={rc}): {(raw_err or raw)[:300]}", cid)
        reply = _agy_runner.extract_agy_text(raw).strip()
        if not reply:
            return _fail(f"CLI 会话 {cid[:8]} 未返回有效回复", cid)
        ledger_update(ledger_id, status="completed", resolved_cid=cid, result_preview=reply[:180])
        return True, f"【来自 AGY CLI 会话 {cid[:8]}】\n{reply}"

    # 2) GUI 会话：expected_cid 复核与窗口获取统一置于跨进程互斥锁内，消除 TOCTOU
    expected_cid = str(item.get("id") or "") if (not is_gui_direct and item is not None) else ""
    ledger_update(ledger_id, status="sending")
    with _acquire_gui_input_lock(timeout_sec=30.0) as acquired:
        if not acquired:
            msg_err = "当前正有另一条 GUI 转发在操作桌面窗口与剪贴板，等待超时，请稍后再试喵~"
            ledger_update(ledger_id, status="failed", result_preview=msg_err)
            return False, msg_err
        if expected_cid:
            latest_gui = _list_gui_conversations(limit=1)
            if latest_gui and latest_gui[0]["id"] != expected_cid:
                top = latest_gui[0]
                return _fail(
                    f"为防止错发，已拦截本次 GUI 转发：目标会话 {expected_cid[:8]}（{item.get('title', '')[:24]}）"
                    f"不是当前最近活跃的桌面会话（当前最近活跃：{top['id'][:8]}｜{top.get('title', '')[:24]}）。\n"
                    "桌面 GUI 窗口无法通过键鼠自动切换后台会话；请先在 Antigravity 桌面端切到目标会话，"
                    "或直接发送 `/conv send gui <指令>` 发给当前前台窗口喵~",
                    expected_cid,
                )
        win = get_active_gui_window()
        if win is None:
            msg_err = "电脑上当前没有检测到正在运行的 Antigravity 桌面窗口喵~"
            ledger_update(ledger_id, status="failed", result_preview=msg_err)
            return False, msg_err
        hwnd, win_title, rect = win
        before_snap = _snapshot_brain_transcripts()
        ok_send, detail = _send_gui_paste_enter(hwnd, rect, msg)
        if not ok_send:
            ledger_update(ledger_id, status="failed", result_preview=detail)
            return False, detail
        ok_det, cid, user_step_idx, det_err = _detect_gui_delivery(
            before_snap=before_snap,
            sent_text=msg,
        )
        if not ok_det:
            ledger_update(ledger_id, status="failed", result_preview=det_err)
            return False, det_err

    ledger_update(ledger_id, status="waiting_reply", resolved_cid=cid)
    ok_wait, cid, reply = _wait_gui_reply_for_conv(
        detected_cid=cid,
        user_step_idx=user_step_idx,
        on_progress=on_progress,
        ledger_id=ledger_id,
    )
    if not ok_wait:
        ledger_update(ledger_id, status="failed", resolved_cid=cid, result_preview=reply)
        return False, reply

    mismatch_note = ""
    if expected_cid and cid != expected_cid:
        mismatch_note = f"⚠️ 注意：前台窗口实际会话为 {cid[:8]}（与指定 {expected_cid[:8]} 不同）\n"
    ledger_update(ledger_id, status="completed", resolved_cid=cid, result_preview=reply[:180])
    return True, f"【来自 AGY 桌面会话 {cid[:8]}｜{win_title[:28]}】\n{mismatch_note}{reply}"


def _cli_main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] in ("-h", "--help"):
        print("Usage: python agy_conv_bridge.py [list | read <target> [turns] | send <target|gui> <message>]")
        return 0
    sub = argv[1].lower()
    if sub == "list":
        _, text = list_conversations()
        print(text)
        return 0
    if sub == "read":
        target = argv[2] if len(argv) >= 3 else "gui"
        turns = int(argv[3]) if len(argv) >= 4 and argv[3].isdigit() else 1
        print(read_conversation(target, turns=turns))
        return 0
    if sub == "send":
        if len(argv) < 4:
            print("missing target or message")
            return 1
        ok, reply = send_to_conversation(argv[2], " ".join(argv[3:]))
        print(reply)
        return 0 if ok else 1
    print(f"unknown subcommand: {sub}")
    return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main(sys.argv))
