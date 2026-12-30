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
    run_proc_with_tree_kill as _run_cmd_tree_kill,
)

STATE_DIR = _BASE_DIR / "state"
CACHE_FILE = STATE_DIR / "agy_conv_cache.json"
GUI_LOCK_FILE = STATE_DIR / "agy_gui_input.lock"
_GUI_INPUT_LOCK = threading.Lock()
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
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)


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
                    }
                )
        elif (
            stype == "PLANNER_RESPONSE"
            and obj.get("status") == "DONE"
            and isinstance(obj.get("content"), str)
            and obj["content"].strip()
            and not obj.get("tool_calls")
        ):
            turns.append(
                {
                    "role": "assistant",
                    "text": obj["content"].strip(),
                    "step_index": si if isinstance(si, int) else -1,
                    "ts": str(obj.get("created_at") or ""),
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

    # 找出名为 Antigravity 的进程 PID 集合
    agy_pids: set[int] = set()
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "(Get-Process -Name 'Antigravity' -ErrorAction SilentlyContinue).Id"],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for ln in (proc.stdout or "").splitlines():
            ln = ln.strip()
            if ln.isdigit():
                agy_pids.add(int(ln))
    except Exception:
        pass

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
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return data["items"]
    except Exception:
        pass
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


def read_conversation(target: str, turns: int = 4) -> str:
    """读取指定 AGY 会话的最近若干轮对话与最新回复。"""
    turns = max(1, min(12, int(turns)))
    if target.strip().lower() == "gui":
        gui_items = _list_gui_conversations(limit=1)
        if not gui_items:
            return "未找到任何本地 AGY GUI 会话记录喵~"
        item = gui_items[0]
    else:
        item = resolve_conversation(target)
        if item is None:
            return f"没找到匹配的 AGY 会话「{target}」，先发 `/conv list` 看下编号吧喵~"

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

    lines = [
        f"=== AGY 会话记录 [{item['kind']}] {cid[:8]} ===",
        f"摘要：{item.get('title', '')}",
        "",
    ]
    for t in parsed[-(turns * 2):]:
        who = "你" if t["role"] == "user" else "AGY"
        body = t["text"]
        if len(body) > 900:
            body = body[:900] + "\n...（已截断）"
        lines.append(f"【{who}】{body}")
        lines.append("")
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


def _send_gui_paste_enter(hwnd: int, rect: tuple[int, int, int, int], text: str) -> tuple[bool, str]:
    """激活 Antigravity 桌面窗口，点击底部输入框，剪贴板粘贴指令并回车发送。"""
    try:
        import win32api  # type: ignore
        import win32con  # type: ignore
        import win32gui  # type: ignore
    except ImportError:
        return False, "本机缺少 pywin32 (win32gui/win32api)，无法执行键鼠控制"

    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            time.sleep(0.25)

        # Windows 规避 SetForegroundWindow 焦点限制的标准做法：附着前台线程输入队列
        fg_hwnd = win32gui.GetForegroundWindow()
        cur_tid = win32api.GetCurrentThreadId()
        fg_tid = ctypes.windll.user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(ctypes.windll.user32.AttachThreadInput(fg_tid, cur_tid, True))
        try:
            win32gui.BringWindowToTop(hwnd)
            win32gui.SetForegroundWindow(hwnd)
        finally:
            if attached:
                ctypes.windll.user32.AttachThreadInput(fg_tid, cur_tid, False)
        time.sleep(0.25)

        # 重新取窗口实时矩形（防止刚从最小化恢复）
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        w = max(1, r - l)
        h = max(1, b - t)
        x_ratio = float(os.environ.get("AGY_GUI_INPUT_X_RATIO", "0.52"))
        y_offset = int(os.environ.get("AGY_GUI_INPUT_Y_OFFSET", "95"))
        click_x = l + int(w * x_ratio)
        click_y = max(t + 100, b - y_offset)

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

        return True, f"已向 AGY 窗口点击 ({click_x}, {click_y}) 粘贴并回车发送"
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
    detect_timeout_sec: float = 12.0,
) -> tuple[bool, str, int, str]:
    """阶段 1：在 detect_timeout_sec 秒内仅从新增字节行确认哪条会话落盘了新的 USER_INPUT。"""
    start = time.time()
    probe_snippet = sent_text.strip()[:24]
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
                if not probe_snippet or probe_snippet in t["text"]:
                    return True, cid, int(t["step_index"]), ""
        time.sleep(0.5)
    return (
        False,
        "",
        -1,
        "已执行键鼠粘贴回车，但 12 秒内未在任何 AGY 会话日志里检测到新消息落盘。"
        "可能原因：AGY 窗口输入框焦点偏移（可微调环境变量 AGY_GUI_INPUT_X_RATIO / AGY_GUI_INPUT_Y_OFFSET）或当前窗口未处于对话页。",
    )


def _wait_gui_reply_for_conv(
    detected_cid: str,
    user_step_idx: int,
    idle_timeout_sec: int = 180,
    max_total_sec: int = 600,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[bool, str, str]:
    """
    阶段 2：持续等待已确认送达的会话产出最终 PLANNER_RESPONSE (DONE + content + 无 tool_calls)。
    注意：last_size 初始化为 -1，确保首轮立即解析，彻底修复快回复在阶段 1 提前落盘时干等 180 秒超时的缺陷。
    """
    start = time.time()
    tp = _transcript_path(detected_cid)
    last_size = -1
    last_activity = start
    next_hb = start + 90.0
    candidate_reply: tuple[int, str, float] | None = None

    while True:
        now = time.time()
        if now - start >= max_total_sec:
            return False, detected_cid, f"等待 AGY 窗口（{detected_cid[:8]}）回复超过 {max_total_sec} 秒总上限。"
        if now - last_activity >= idle_timeout_sec:
            return False, detected_cid, f"AGY 窗口（{detected_cid[:8]}）连续 {idle_timeout_sec} 秒无新进展，已停止等待。"

        if on_progress and now >= next_hb:
            try:
                on_progress(
                    f"AGY 桌面会话（{detected_cid[:8]}）还在处理你的指令喵~（已等待 {int(now - start)} 秒）"
                )
            except Exception:
                pass
            next_hb = now + 120.0

        cur_size = tp.stat().st_size if tp.exists() else 0
        if cur_size != last_size:
            last_size = cur_size
            last_activity = now
            turns, max_step, _first = _parse_transcript_turns(tp, max_turns=8)
            latest_asst = None
            for t in reversed(turns):
                if t["role"] == "assistant" and t["step_index"] > user_step_idx:
                    latest_asst = t
                    break
            if latest_asst is not None and latest_asst["step_index"] >= max_step:
                candidate_reply = (latest_asst["step_index"], latest_asst["text"], now)
            else:
                candidate_reply = None

        # 确认最终回复落盘后静默 2 秒无后续工具调用，即判定本轮结束
        if candidate_reply is not None and (now - candidate_reply[2]) >= 2.0:
            return True, detected_cid, candidate_reply[1]

        time.sleep(0.8)


def send_to_conversation(
    target: str,
    message: str,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[bool, str]:
    """
    向指定 AGY 会话转告指令并拿回回复：
    - target == "gui" 或解析为 GUI 会话：激活桌面 Antigravity 窗口，键鼠粘贴回车发送，并监听 transcript.jsonl 转发回复；
    - 解析为 CLI 会话：直接 agy --resume <id> 原生续接并转发回复。
    """
    msg = (message or "").strip()
    if not msg:
        return False, "要转告的指令不能为空喵~"

    t_clean = (target or "").strip()
    is_gui_direct = t_clean.lower() in ("gui", "window", "current", "桌面", "当前")
    item = None if is_gui_direct else resolve_conversation(t_clean)

    if not is_gui_direct and item is None:
        return False, f"没找到匹配的 AGY 会话「{t_clean}」，先发 `/conv list` 查看编号，或直接发 `/conv send gui <指令>` 发给当前桌面窗口喵~"

    # 1) CLI 会话：原生 agy --resume 续接
    if item is not None and item.get("kind") == "CLI":
        cid = item["id"]
        agy_bin = os.environ.get("AGY_BIN", "agy.exe")
        model = os.environ.get("AGY_TIER2_MODEL", "gemini-4-neon-medium")
        effort = os.environ.get("AGY_TIER2_EFFORT", "medium")
        workdir = os.environ.get("AGY_WORKDIR", str(Path(__file__).resolve().parent.parent))
        cmd = [
            agy_bin,
            "--model",
            model,
            "--effort",
            effort,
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
        if os.environ.get("AGY_SKIP_PERMISSIONS", "0").strip() == "1":
            cmd.insert(1, "--dangerously-skip-permissions")
        with _acquire_cli_conv_lock(cid, timeout_sec=30.0) as locked:
            if not locked:
                return False, f"CLI 会话 {cid[:8]} 当前正在处理另一条转发指令，等待超时，请稍后再试喵~"
            try:
                rc, raw_out, raw_err, timed_out = _run_cmd_tree_kill(
                    cmd,
                    cwd=workdir,
                    timeout_sec=300.0,
                )
            except Exception as exc:
                return False, f"调用 CLI 会话异常: {exc}"

        if timed_out:
            return False, f"CLI 会话 {cid[:8]} 执行超时（超过 300 秒），已强杀进程树"

        raw = (raw_out or "").strip()
        try:
            obj = json.loads(raw)
            reply = str(obj.get("response") or "").strip()
            if reply:
                return True, f"【来自 AGY CLI 会话 {cid[:8]}】\n{reply}"
        except Exception:
            pass
        if rc != 0:
            return False, f"CLI 会话返回错误 (code={rc}): {(raw_err or raw)[:300]}"
        return True, f"【来自 AGY CLI 会话 {cid[:8]}】\n{raw or '（空回复）'}"

    # 2) GUI 会话：按编号转发前先核对最近活跃会话防错发；键鼠操作与送达检测受跨进程互斥锁保护
    expected_cid = str(item.get("id") or "") if (not is_gui_direct and item is not None) else ""
    if expected_cid:
        latest_gui = _list_gui_conversations(limit=1)
        if latest_gui and latest_gui[0]["id"] != expected_cid:
            top = latest_gui[0]
            return (
                False,
                f"为防止错发，已拦截本次 GUI 转发：目标会话 {expected_cid[:8]}（{item.get('title', '')[:24]}）"
                f"不是当前最近活跃的桌面会话（当前最近活跃：{top['id'][:8]}｜{top.get('title', '')[:24]}）。\n"
                "桌面 GUI 窗口无法通过键鼠自动切换后台会话；请先在 Antigravity 桌面端切到目标会话，"
                "或直接发送 `/conv send gui <指令>` 发给当前前台窗口喵~",
            )

    win = get_active_gui_window()
    if win is None:
        return False, "电脑上当前没有检测到正在运行的 Antigravity 桌面窗口喵~"
    hwnd, win_title, rect = win

    with _acquire_gui_input_lock(timeout_sec=30.0) as acquired:
        if not acquired:
            return False, "当前正有另一条 GUI 转发在操作桌面窗口与剪贴板，等待超时，请稍后再试喵~"
        before_snap = _snapshot_brain_transcripts()
        ok_send, detail = _send_gui_paste_enter(hwnd, rect, msg)
        if not ok_send:
            return False, detail
        ok_det, cid, user_step_idx, det_err = _detect_gui_delivery(
            before_snap=before_snap,
            sent_text=msg,
        )
        if not ok_det:
            return False, det_err

    ok_wait, cid, reply = _wait_gui_reply_for_conv(
        detected_cid=cid,
        user_step_idx=user_step_idx,
        on_progress=on_progress,
    )
    if not ok_wait:
        return False, reply

    mismatch_note = ""
    if expected_cid and cid != expected_cid:
        mismatch_note = f"⚠️ 注意：前台窗口实际会话为 {cid[:8]}（与指定 {expected_cid[:8]} 不同）\n"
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
        if len(argv) < 3:
            print("missing target")
            return 1
        turns = int(argv[3]) if len(argv) >= 4 and argv[3].isdigit() else 4
        print(read_conversation(argv[2], turns=turns))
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
