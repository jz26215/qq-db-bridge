#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MuMu Ubuntu 容器内极速桥接守护进程（方案 B：零协议风控 · 事件推送 + 极速 X11 发送）：
- 监听 127.0.0.1:18765（由宿主机通过 adb forward 访问，外部不可达）
- 收信：inotify + stat 双保险监听 nt_msg.db-wal 变更，在 /dev/shm 内存盘剥头解密并唤醒 /wait 长轮询
- 发信：常驻进程内用 xclip(CLIPBOARD) + 链式 xdotool + 动态轮询校验，同会话发信压至 ~0.5~0.8s
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
import fcntl
import json
import os
import select
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

sys.path.insert(0, "/root/qq_tools")
import qq_db_reader6  # type: ignore

HOST = os.environ.get("QQ_BRIDGE_HOST", "127.0.0.1")
PORT = int(os.environ.get("QQ_BRIDGE_PORT", "18765"))
DB_DIR = Path(
    os.environ.get(
        "QQ_DB_DIR",
        "/root/.config/QQ/nt_qq_YOUR_NTQQ_HASH/nt_db",
    )
)
SHM_WORK = Path("/dev/shm/qq_bridge")
X11_FLOCK_PATH = Path("/tmp/qq_x11.lock")
CURRENT_CHAT_FILE = Path("/tmp/qq_current_chat.txt")
DAEMON_LOG_PATH = Path("/tmp/qq_bridge_daemon.log")
DAEMON_LOG_MAX_BYTES = 5 * 1024 * 1024
MAX_HTTP_BODY_BYTES = 10 * 1024 * 1024
HEADER_BYTES = 1024
# 严格限定在输入框纯净白底内部（避开顶部 y=632..642 工具栏图标与右侧 x≈1175 窗口焦点边框）
REGION = "550,650,580,50"
# 切会话校验区域：左侧搜索下拉列表区与右侧当前会话标题区（避开顶部 y=200 标题栏与搜索框光标）
SEARCH_DROP_REGION = "300,275,200,140"
CHAT_TITLE_REGION = "545,230,260,30"
X11_ENV = {
    **os.environ,
    "DISPLAY": os.environ.get("DISPLAY", ":98"),
    "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", "/tmp/xdg"),
    "HOME": "/root",
    "LANG": "C.UTF-8",
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
}


def _as_bool(val: Any, default: bool = False) -> bool:
    """严格解析 JSON 布尔值，防止字符串 'false' / '0' 被 bool() 误判为 True。"""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val == val and val != 0
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "1", "yes", "y", "on"):
            return True
        if s in ("false", "0", "no", "n", "off", ""):
            return False
    return default

# inotify 常量
IN_MODIFY = 0x00000002
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_NONBLOCK = 0x00000800
IN_CLOEXEC = 0x00080000


class BridgeState:
    def __init__(self) -> None:
        self._db_lock = threading.Lock()
        self._x11_lock = threading.Lock()
        self._cond = threading.Condition()
        self._boot_ver = int(time.time() * 1000)
        self.version = 0
        self.last_sig: tuple[int, int, int, int] = (0, 0, 0, 0)
        self.base_limit = 80
        self.cached_limit = self.base_limit
        self.cached_messages: list[dict[str, Any]] = []
        self.last_read_ms = 0.0
        self.watcher_mode = "init"
        self._defocus_toggle = 0
        self._last_defocus_ts = 0.0
        SHM_WORK.mkdir(parents=True, exist_ok=True)

    def _db_signature(self) -> tuple[int, int, int, int]:
        db_f = DB_DIR / "nt_msg.db"
        wal_f = DB_DIR / "nt_msg.db-wal"
        s1 = db_f.stat() if db_f.exists() else None
        s2 = wal_f.stat() if wal_f.exists() else None
        return (
            s1.st_mtime_ns if s1 else 0,
            s1.st_size if s1 else 0,
            s2.st_mtime_ns if s2 else 0,
            s2.st_size if s2 else 0,
        )

    def _read_db_uncached(self, limit: int) -> list[dict[str, Any]]:
        t0 = time.monotonic()
        tid = threading.get_ident()
        wdir = SHM_WORK / f"db_{tid}"
        db_err_cls = getattr(getattr(qq_db_reader6, "sqlcipher3", None), "DatabaseError", Exception)

        for attempt in range(2):
            if wdir.exists():
                shutil.rmtree(wdir, ignore_errors=True)
            wdir.mkdir(parents=True, exist_ok=True)
            conn = None
            try:
                src_db = DB_DIR / "nt_msg.db"
                dst_db = wdir / "stripped.db"
                with open(src_db, "rb") as src, open(dst_db, "wb") as dst:
                    src.seek(HEADER_BYTES)
                    shutil.copyfileobj(src, dst, 256 * 1024)
                for suffix in ("-wal", "-shm"):
                    sf = DB_DIR / f"nt_msg.db{suffix}"
                    if sf.exists():
                        shutil.copyfile(sf, wdir / f"stripped.db{suffix}")

                conn = qq_db_reader6.open_db(str(dst_db))
                at_me_ids = qq_db_reader6.load_at_me_ids(conn)
                msgs: list[dict[str, Any]] = []
                msgs += qq_db_reader6.rows_to_messages(conn, "c2c_msg_table", "c2c", limit, at_me_ids=at_me_ids)
                msgs += qq_db_reader6.rows_to_messages(conn, "group_msg_table", "group", limit, at_me_ids=at_me_ids)
                msgs.sort(key=lambda m: (m.get("ts") or 0, str(m.get("msg_id") or "")))
                self.last_read_ms = round((time.monotonic() - t0) * 1000, 1)
                return msgs
            except db_err_cls as exc:
                if attempt == 0:
                    # 复制活动中的 WAL 时若恰逢半帧写/checkpoint，50ms 后重试一次自愈
                    time.sleep(0.05)
                    continue
                raise exc
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                shutil.rmtree(wdir, ignore_errors=True)
        return []

    @staticmethod
    def _slice_messages_by_limit(msgs: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
        """按请求 limit 分别保留最新 limit 条 c2c 与最新 limit 条 group，保持原有时间升序。"""
        limit = max(1, int(limit))
        c2c_cnt = 0
        grp_cnt = 0
        picked: list[dict[str, Any]] = []
        for m in reversed(msgs):
            kind = m.get("kind")
            if kind == "group":
                if grp_cnt >= limit:
                    continue
                grp_cnt += 1
                picked.append(m)
            else:
                if c2c_cnt >= limit:
                    continue
                c2c_cnt += 1
                picked.append(m)
        picked.reverse()
        return picked

    def refresh_if_needed(self, limit: int = 80, force: bool = False) -> tuple[int, list[dict[str, Any]], bool]:
        limit = max(20, min(int(limit), 200))
        with self._db_lock:
            sig = self._db_signature()
            need_reload = force or (sig != self.last_sig) or (limit > self.cached_limit) or (self.version == 0)
            if not need_reload:
                return self.version, self._slice_messages_by_limit(self.cached_messages, limit), False
            fetch_limit = max(limit, self.base_limit)
            msgs = self._read_db_uncached(fetch_limit)
            changed = (sig != self.last_sig) or (self.version == 0)
            self.last_sig = sig
            # 常驻缓存恒定按 base_limit 裁剪保存，防止单次大 limit 请求永久放大后续轮询开销与快照基线
            self.cached_limit = self.base_limit
            self.cached_messages = self._slice_messages_by_limit(msgs, self.base_limit)
            if changed:
                with self._cond:
                    self.version = max(self.version + 1, self._boot_ver)
                    self._cond.notify_all()
            return self.version, self._slice_messages_by_limit(msgs, limit), changed

    def wait_for_update(self, since: int, timeout: float = 25.0, limit: int = 80) -> dict[str, Any]:
        # 先检查一次当前是否有未读版本（包含 since==0 首次建基线，避免 limit>80 时重复读库两次）
        ver, msgs, _ = self.refresh_if_needed(limit=limit)
        if ver != since and (since != 0 or ver != 0):
            return {"ok": True, "version": ver, "changed": True, "read_ms": self.last_read_ms, "messages": msgs}

        deadline = time.monotonic() + max(0.05, min(timeout, 60.0))
        with self._cond:
            while self.version == since:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cond.wait(timeout=rem)
            cur_ver = self.version

        # 若版本发生变化，返回按本次 limit 裁剪的最新消息
        if cur_ver != since and int(limit) > self.base_limit:
            cur_ver, msgs, _ = self.refresh_if_needed(limit=limit)
            read_ms = self.last_read_ms
        else:
            with self._db_lock:
                msgs = self._slice_messages_by_limit(self.cached_messages, limit)
                read_ms = self.last_read_ms
        return {
            "ok": True,
            "version": cur_ver,
            "changed": cur_ver != since,
            "read_ms": read_ms,
            "messages": msgs,
        }

    def start_watcher(self) -> None:
        t = threading.Thread(target=self._watch_loop, name="wal-watcher", daemon=True)
        t.start()

    def _rotate_daemon_log_if_needed(self) -> None:
        """当 /tmp/qq_bridge_daemon.log 达到 5MB 时就地轮转备份并截断，防止容器内长跑撑爆 /tmp。"""
        try:
            if not DAEMON_LOG_PATH.exists():
                return
            st_log = DAEMON_LOG_PATH.stat()
            if st_log.st_size < DAEMON_LOG_MAX_BYTES:
                return
            sys.stdout.flush()
            sys.stderr.flush()
            shutil.copyfile(DAEMON_LOG_PATH, DAEMON_LOG_PATH.with_suffix(".log.1"))
            truncated_fd = False
            for fd in (1, 2):
                try:
                    st_fd = os.fstat(fd)
                    if st_fd.st_ino == st_log.st_ino and st_fd.st_dev == st_log.st_dev:
                        os.ftruncate(fd, 0)
                        os.lseek(fd, 0, os.SEEK_SET)
                        truncated_fd = True
                except OSError:
                    pass
            if not truncated_fd:
                with open(DAEMON_LOG_PATH, "r+b") as f:
                    f.truncate(0)
        except Exception:
            pass

    def _watch_loop(self) -> None:
        # 初始加载一次
        try:
            self.refresh_if_needed(limit=80, force=True)
        except Exception as exc:
            print(f"[daemon] 初始读库失败: {exc}", flush=True)

        last_log_check = time.monotonic()

        inotify_fd = -1
        try:
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            inotify_fd = libc.inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
            if inotify_fd >= 0:
                mask = IN_MODIFY | IN_CLOSE_WRITE | IN_MOVED_TO | IN_CREATE
                wd = libc.inotify_add_watch(inotify_fd, os.fsencode(str(DB_DIR)), mask)
                if wd < 0:
                    os.close(inotify_fd)
                    inotify_fd = -1
        except Exception:
            inotify_fd = -1

        if inotify_fd >= 0:
            self.watcher_mode = "inotify"
            print(f"[daemon] WAL 监听已启动 (mode=inotify, dir={DB_DIR})", flush=True)
            while True:
                try:
                    if time.monotonic() - last_log_check >= 300.0:
                        self._rotate_daemon_log_if_needed()
                        last_log_check = time.monotonic()
                    rlist, _, _ = select.select([inotify_fd], [], [], 0.5)
                    relevant = False
                    if rlist:
                        try:
                            raw = os.read(inotify_fd, 8192)
                        except BlockingIOError:
                            raw = b""
                        pos = 0
                        while pos + 16 <= len(raw):
                            _wd, _mask, _cookie, name_len = struct.unpack_from("iIII", raw, pos)
                            pos += 16
                            name = raw[pos : pos + name_len].rstrip(b"\x00").decode("utf-8", "ignore")
                            pos += name_len
                            if name.startswith("nt_msg.db"):
                                relevant = True
                    if relevant:
                        # 50ms 微合并，避免单条消息连续多帧写入触发重复剥头
                        time.sleep(0.05)
                        self.refresh_if_needed(limit=self.cached_limit)
                    else:
                        # 每 0.5s 极轻量 stat 兜底防漏事件（<0.05ms）
                        if self._db_signature() != self.last_sig:
                            self.refresh_if_needed(limit=self.cached_limit)
                except Exception as exc:
                    print(f"[daemon] inotify 循环异常: {exc}", flush=True)
                    time.sleep(0.3)
        else:
            self.watcher_mode = "stat"
            print(f"[daemon] WAL 监听已启动 (mode=stat-150ms, dir={DB_DIR})", flush=True)
            while True:
                try:
                    if time.monotonic() - last_log_check >= 300.0:
                        self._rotate_daemon_log_if_needed()
                        last_log_check = time.monotonic()
                    if self._db_signature() != self.last_sig:
                        time.sleep(0.05)
                        self.refresh_if_needed(limit=self.cached_limit)
                except Exception as exc:
                    print(f"[daemon] stat 循环异常: {exc}", flush=True)
                time.sleep(0.15)

    # === 极速 X11 发送（常驻进程 + CLIPBOARD + 链式 xdotool + 动态轮询校验） ===

    def _run_xdo(self, args: list[str], timeout: float = 5.0) -> None:
        subprocess.run(
            ["xdotool", *args],
            env=X11_ENV,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )

    def _set_clipboard(self, text: str) -> None:
        # 重定向 stdout/stderr 到 DEVNULL，避免 xclip fork 后台持锁阻塞 communicate()
        p = subprocess.Popen(
            ["xclip", "-selection", "clipboard", "-i"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=X11_ENV,
        )
        try:
            assert p.stdin is not None
            p.stdin.write(text.encode("utf-8"))
            p.stdin.close()
            p.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                p.kill()
            except Exception:
                pass
            try:
                p.wait(timeout=1.0)
            except Exception:
                pass
            raise

    def _get_current_chat(self) -> str:
        """读取容器内跨进程单一权威会话状态（仅在持有 /tmp/qq_x11.lock 时调用）。"""
        try:
            if CURRENT_CHAT_FILE.exists():
                return CURRENT_CHAT_FILE.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            pass
        return ""

    def _set_current_chat(self, chat_name: str) -> None:
        clean = (chat_name or "").strip()
        if not clean:
            self._clear_current_chat()
            return
        try:
            tmp = CURRENT_CHAT_FILE.with_suffix(".tmp")
            tmp.write_text(clean + "\n", encoding="utf-8")
            os.replace(tmp, CURRENT_CHAT_FILE)
        except OSError:
            pass

    def _clear_current_chat(self) -> None:
        try:
            CURRENT_CHAT_FILE.unlink(missing_ok=True)
        except OSError:
            pass

    def _defocus(self, wait_sec: float = 0.07) -> None:
        # 点顶部纯蓝标题栏空白处 (760,200) / (800,200) 交替点击：既彻底失焦且绝不误点群名或左侧会话，
        # 又避免连续点击同一像素落入 Electron/Openbox 双击最大化阈值（间距 40px 远超双击判定半径）
        now = time.monotonic()
        if now - self._last_defocus_ts < 0.45:
            self._defocus_toggle ^= 1
        x = "760" if self._defocus_toggle == 0 else "800"
        self._run_xdo(["mousemove", x, "200", "click", "1"])
        self._last_defocus_ts = time.monotonic()
        if wait_sec > 0:
            time.sleep(wait_sec)

    def _snap_bytes(self, name: str, region: str = REGION) -> bytes:
        p = SHM_WORK / name
        if p.exists():
            p.unlink()
        subprocess.run(
            ["scrot", "-a", region, str(p)],
            env=X11_ENV,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
            check=False,
        )
        return p.read_bytes() if p.exists() else b""

    def _abort_search_bar(self) -> None:
        """安全清空并退出搜索框（严禁按 Escape，防止 Linux QQ 隐藏主窗）。"""
        self._run_xdo(
            [
                "mousemove", "386", "246", "click", "1",
                "sleep", "0.08",
                "key", "--clearmodifiers", "ctrl+a",
                "key", "--clearmodifiers", "BackSpace",
            ]
        )
        self._defocus(0.10)

    def _switch_chat(self, chat_name: str, prev_chat: str = "") -> tuple[bool, str]:
        """切会话并校验搜索下拉弹出、回车收起与（跨会话时）右侧标题变化，防盲搜发错会话。"""
        if not chat_name:
            return False, "EMPTY_CHAT"

        self._defocus(0.08)
        title_before = self._snap_bytes("sw_title_before.png", region=CHAT_TITLE_REGION)
        list_before = self._snap_bytes("sw_list_before.png", region=SEARCH_DROP_REGION)

        self._set_clipboard(chat_name)
        self._run_xdo(
            [
                "mousemove", "386", "246", "click", "1",
                "sleep", "0.22",
                "key", "--clearmodifiers", "ctrl+a",
                "key", "--clearmodifiers", "BackSpace",
                "key", "--clearmodifiers", "ctrl+v",
            ]
        )

        # 动态等待搜索下拉区发生变化（证明关键词已粘入搜索框并弹出候选列表）
        drop_during = b""
        search_opened = False
        for _ in range(10):
            time.sleep(0.10)
            drop_during = self._snap_bytes("sw_drop_during.png", region=SEARCH_DROP_REGION)
            if list_before and drop_during and drop_during != list_before:
                search_opened = True
                break
        if list_before and not search_opened:
            self._abort_search_bar()
            print(f"[daemon-switch] ok=False reason=SWITCH_CHAT_FAILED(search_not_opened) chat={chat_name}", flush=True)
            return False, "SWITCH_CHAT_FAILED"

        # 留出少量渲染余量确保首条候选高亮后再按 Return
        time.sleep(0.25)
        self._run_xdo(["key", "--clearmodifiers", "Return"])

        # 动态轮询确认搜索下拉已收起（若 0 结果/未命中，回车不会关闭搜索下拉）
        closed = False
        for _ in range(10):
            time.sleep(0.12)
            drop_after = self._snap_bytes("sw_drop_after.png", region=SEARCH_DROP_REGION)
            if drop_during and drop_after and drop_after != drop_during:
                closed = True
                break
        if drop_during and not closed:
            self._abort_search_bar()
            print(f"[daemon-switch] ok=False reason=SWITCH_CHAT_FAILED(search_not_closed) chat={chat_name}", flush=True)
            return False, "SWITCH_CHAT_FAILED"

        time.sleep(0.25)
        self._defocus(0.08)

        # 若明确从已知会话 A 切往不同会话 B，二次校验右侧标题区确实发生变化
        if prev_chat and prev_chat != chat_name and title_before:
            changed_title = False
            for _ in range(4):
                title_after = self._snap_bytes("sw_title_after.png", region=CHAT_TITLE_REGION)
                if title_after and title_after != title_before:
                    changed_title = True
                    break
                time.sleep(0.15)
            if not changed_title:
                print(
                    f"[daemon-switch] ok=False reason=SWITCH_CHAT_FAILED(title_unchanged) prev={prev_chat} chat={chat_name}",
                    flush=True,
                )
                return False, "SWITCH_CHAT_FAILED"

        return True, ""

    @contextmanager
    def _x11_cross_proc_lock(self, timeout_sec: float = 30.0) -> Iterator[bool]:
        """容器内跨进程 X11 互斥锁，与 qqsend*.sh 共享 /tmp/qq_x11.lock，杜绝外部脚本与守护进程并发抢焦点。"""
        fh = None
        locked = False
        deadline = time.monotonic() + max(1.0, float(timeout_sec))
        try:
            fh = open(X11_FLOCK_PATH, "a+b")
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
            yield locked
        finally:
            if locked and fh is not None:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass

    def _find_main_qq_window(self) -> tuple[str, dict[str, int]] | tuple[None, dict[str, int]]:
        """遍历全部可见 QQ 窗口，优先按面积挑选 >=700x450 的真正主窗，避免误选小弹窗/资料卡/确认框。"""
        r_wid = subprocess.run(
            ["xdotool", "search", "--onlyvisible", "--class", "qq"],
            env=X11_ENV,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        wids = [line.strip() for line in (r_wid.stdout or "").splitlines() if line.strip()]
        if not wids:
            return None, {}

        best_primary: tuple[int, str, dict[str, int]] | None = None
        best_fallback: tuple[int, str, dict[str, int]] | None = None
        for wid in wids:
            r_geo = subprocess.run(
                ["xdotool", "getwindowgeometry", "--shell", wid],
                env=X11_ENV,
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            geo: dict[str, int] = {}
            for line in (r_geo.stdout or "").splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip()
                    if k in ("X", "Y", "WIDTH", "HEIGHT"):
                        try:
                            geo[k] = int(v)
                        except ValueError:
                            pass
            w = geo.get("WIDTH", 0)
            h = geo.get("HEIGHT", 0)
            area = w * h
            if w >= 700 and h >= 450:
                if best_primary is None or area > best_primary[0]:
                    best_primary = (area, wid, geo)
            elif w >= 400 and h >= 300:
                if best_fallback is None or area > best_fallback[0]:
                    best_fallback = (area, wid, geo)

        chosen = best_primary or best_fallback
        if chosen is None:
            return None, {}
        return chosen[1], chosen[2]

    def _ensure_qq_geometry(self) -> bool:
        """
        在持锁状态下：
        1. 无条件清理任何残留 openbox（仅 qqsend_file.sh 持锁期间才允许 openbox 存在），根治双击标题栏最大化；
        2. 按面积 >=700x450 定位 QQ 主窗并校验坐标 (220,180) 960x640，偏移时自动复位并清空会话缓存。
        返回 True 表示本次发生了 openbox 清理或窗口复位。
        """
        repaired = False
        try:
            r_ob = subprocess.run(
                ["pgrep", "-x", "openbox"],
                env=X11_ENV,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
            )
            if r_ob.returncode == 0:
                subprocess.run(
                    ["pkill", "-x", "openbox"],
                    env=X11_ENV,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2.0,
                    check=False,
                )
                time.sleep(0.25)
                repaired = True
                print("[daemon-win-fix] 发现残留 openbox，已无条件清理", flush=True)

            # 清理误触回车弹出的“综合搜索”独立二级窗口（它会死死盖在主窗中央导致搜索框失灵）
            r_search = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--name", "综合搜索"],
                env=X11_ENV,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2.0,
                check=False,
            )
            search_wids = [w.strip() for w in (r_search.stdout or "").splitlines() if w.strip().isdigit()]
            if search_wids:
                for swid in search_wids:
                    self._run_xdo(["windowclose", swid], timeout=2.0)
                time.sleep(0.2)
                repaired = True
                print(f"[daemon-win-fix] 发现遮挡主窗的综合搜索弹窗({','.join(search_wids)})，已自动关闭", flush=True)

            wid, geo = self._find_main_qq_window()
            if not wid:
                return repaired
            if (
                geo.get("X") != 220
                or geo.get("Y") != 180
                or geo.get("WIDTH") != 960
                or geo.get("HEIGHT") != 640
            ):
                self._run_xdo(["windowsize", wid, "960", "640"])
                self._run_xdo(["windowmove", wid, "220", "180"])
                time.sleep(0.2)
                self._clear_current_chat()
                repaired = True
                print(
                    f"[daemon-win-fix] 已自动校准 QQ 主窗({wid}): {geo.get('X')},{geo.get('Y')} {geo.get('WIDTH')}x{geo.get('HEIGHT')} -> 220,180 960x640",
                    flush=True,
                )
        except Exception as exc:
            print(f"[daemon-win-fix] 校准异常: {exc}", flush=True)
        return repaired

    def switch_chat_only(self, chat_name: str) -> dict[str, Any]:
        """仅切到目标会话窗口（用于触发 NTQQ 官方客户端自动缓存该群/会话的近期图片）。"""
        if not chat_name:
            return {"ok": False, "reason": "EMPTY_CHAT"}
        t0 = time.monotonic()
        with self._x11_lock:
            with self._x11_cross_proc_lock(timeout_sec=25.0) as locked:
                if not locked:
                    return {"ok": False, "reason": "X11_LOCK_TIMEOUT"}
                try:
                    self._ensure_qq_geometry()
                    prev_chat = self._get_current_chat()
                    if prev_chat == chat_name:
                        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
                        return {"ok": True, "chat": chat_name, "already_active": True, "elapsed_ms": elapsed_ms}
                    self._clear_current_chat()
                    ok_sw, sw_reason = self._switch_chat(chat_name, prev_chat=prev_chat)
                    elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
                    if not ok_sw:
                        return {"ok": False, "reason": sw_reason or "SWITCH_CHAT_FAILED", "elapsed_ms": elapsed_ms}
                    self._set_current_chat(chat_name)
                    return {"ok": True, "chat": chat_name, "elapsed_ms": elapsed_ms}
                except Exception as exc:
                    self._clear_current_chat()
                    elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
                    return {"ok": False, "reason": f"DAEMON_SWITCH_ERR: {exc}", "elapsed_ms": elapsed_ms}

    def _snap_stable_empty(self) -> bytes:
        """单次失焦后等待输入框重绘稳定（绝不在紧循环里连击标题栏，消除双击最大化隐患）。"""
        self._defocus(0.14)
        prev = self._snap_bytes("send_empty.png")
        for _ in range(4):
            if not prev:
                time.sleep(0.08)
                prev = self._snap_bytes("send_empty.png")
                continue
            time.sleep(0.08)
            cur = self._snap_bytes("send_empty_chk.png")
            if cur and cur == prev:
                return cur
            prev = cur or prev
        return prev

    def send_text(self, text: str, chat_name: str = "", noswitch: bool = True) -> dict[str, Any]:
        if not text:
            return {"ok": False, "state": "ABORTED", "reason": "EMPTY_TEXT"}

        t0 = time.monotonic()
        with self._x11_lock:
            with self._x11_cross_proc_lock(timeout_sec=25.0) as locked:
                if not locked:
                    return {"ok": False, "state": "ABORTED", "reason": "X11_LOCK_TIMEOUT"}
                return self._send_text_locked(text=text, chat_name=chat_name, noswitch=noswitch, t0=t0)

    def _send_text_locked(self, text: str, chat_name: str, noswitch: bool, t0: float) -> dict[str, Any]:
        try:
            self._ensure_qq_geometry()
            cur_chat = self._get_current_chat()
            # 仅当容器内单一权威状态 /tmp/qq_current_chat.txt 与目标一致且调用方允许 noswitch 时才免切窗
            need_switch = bool(chat_name) and ((not noswitch) or (cur_chat != chat_name))
            effective_noswitch = not need_switch
            if need_switch:
                self._clear_current_chat()
                ok_sw, sw_reason = self._switch_chat(chat_name, prev_chat=cur_chat)
                if not ok_sw:
                    elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
                    return {
                        "ok": False,
                        "state": "ABORTED",
                        "reason": sw_reason or "SWITCH_CHAT_FAILED",
                        "elapsed_ms": elapsed_ms,
                    }
                self._set_current_chat(chat_name)

            # 1) 聚焦输入框并清空，拍稳定的空白基准图
            self._run_xdo(
                [
                    "mousemove", "560", "668", "click", "1",
                    "sleep", "0.05",
                    "key", "--clearmodifiers", "ctrl+a",
                    "key", "--clearmodifiers", "BackSpace",
                ]
            )
            empty_png = self._snap_stable_empty()
            if not empty_png:
                self._clear_current_chat()
                return {"ok": False, "state": "ABORTED", "reason": "SCROT_EMPTY_FAILED"}

            # 2) 写剪贴板并聚焦 Ctrl+V 粘贴
            self._set_clipboard(text)
            self._run_xdo(
                [
                    "mousemove", "560", "668", "click", "1",
                    "sleep", "0.04",
                    "key", "--clearmodifiers", "ctrl+v",
                ]
            )

            # 3) 粘贴后单次失焦并轮询截屏确认已粘贴（绝不在紧循环连击标题栏）
            time.sleep(0.08)
            self._defocus(0.08)
            pasted = False
            for _ in range(10):
                cur_png = self._snap_bytes("send_pasted.png")
                if cur_png and cur_png != empty_png:
                    pasted = True
                    break
                time.sleep(0.08)

            if not pasted:
                self._clear_current_chat()
                elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
                print(
                    f"[daemon-send] ok=False reason=EMPTY_WHEN_PASTED noswitch={effective_noswitch} "
                    f"elapsed_ms={elapsed_ms} chat={chat_name}",
                    flush=True,
                )
                return {
                    "ok": False,
                    "state": "ABORTED",
                    "reason": "EMPTY_WHEN_PASTED",
                    "elapsed_ms": elapsed_ms,
                }

            # 4) 聚焦输入框并按 Return 发送
            self._run_xdo(
                [
                    "mousemove", "560", "668", "click", "1",
                    "sleep", "0.04",
                    "key", "--clearmodifiers", "Return",
                ]
            )

            # 5) 回车后单次失焦并轮询确认输入框已清空（绝不在紧循环连击标题栏）
            time.sleep(0.10)
            self._defocus(0.08)
            sent = False
            after_png = b""
            for _ in range(14):
                after_png = self._snap_bytes("send_after.png")
                if after_png and after_png == empty_png:
                    sent = True
                    break
                time.sleep(0.09)

            elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
            if sent:
                if chat_name:
                    self._set_current_chat(chat_name)
                print(
                    f"[daemon-send] ok=True ui=SENT_UI noswitch={effective_noswitch} "
                    f"elapsed_ms={elapsed_ms} chat={chat_name}",
                    flush=True,
                )
                return {
                    "ok": True,
                    "ui": "SENT_UI",
                    "mode": "mumu-daemon",
                    "noswitch": effective_noswitch,
                    "elapsed_ms": elapsed_ms,
                }
            self._clear_current_chat()
            try:
                (SHM_WORK / "last_still_input_empty.png").write_bytes(empty_png)
                if after_png:
                    (SHM_WORK / "last_still_input_after.png").write_bytes(after_png)
            except Exception:
                pass
            print(
                f"[daemon-send] ok=False reason=STILL_INPUT noswitch={effective_noswitch} "
                f"elapsed_ms={elapsed_ms} empty_len={len(empty_png)} after_len={len(after_png)} chat={chat_name}",
                flush=True,
            )
            return {
                "ok": False,
                "state": "ABORTED",
                "reason": "STILL_INPUT",
                "elapsed_ms": elapsed_ms,
            }
        except Exception as exc:
            self._clear_current_chat()
            elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
            print(
                f"[daemon-send] ok=False reason=DAEMON_SEND_ERR noswitch={noswitch} "
                f"elapsed_ms={elapsed_ms} err={exc} chat={chat_name}",
                flush=True,
            )
            return {
                "ok": False,
                "state": "ABORTED",
                "reason": f"DAEMON_SEND_ERR: {exc}",
                "elapsed_ms": elapsed_ms,
            }


STATE = BridgeState()


class BridgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        # 静默常规访问日志，避免刷爆容器日志
        return

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "pid": os.getpid(),
                    "version": STATE.version,
                    "watcher": STATE.watcher_mode,
                    "read_ms": STATE.last_read_ms,
                    "msg_count": len(STATE.cached_messages),
                },
            )
            return

        if parsed.path == "/messages":
            try:
                limit = int((qs.get("limit") or ["80"])[0])
            except (ValueError, TypeError):
                self._send_json(400, {"ok": False, "error": "invalid_limit"})
                return
            force = (qs.get("force") or ["0"])[0] == "1"
            try:
                ver, msgs, _ = STATE.refresh_if_needed(limit=limit, force=force)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "version": ver,
                        "read_ms": STATE.last_read_ms,
                        "messages": msgs,
                    },
                )
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/wait":
            try:
                since = int((qs.get("since") or ["0"])[0])
                timeout = float((qs.get("timeout") or ["25"])[0])
                limit = int((qs.get("limit") or ["80"])[0])
            except (ValueError, TypeError):
                self._send_json(400, {"ok": False, "error": "invalid_query_param"})
                return
            try:
                res = STATE.wait_for_update(since=since, timeout=timeout, limit=limit)
                self._send_json(200, res)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        self._send_json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except (ValueError, TypeError):
            self._send_json(400, {"ok": False, "error": "invalid_content_length"})
            return
        if length < 0 or length > MAX_HTTP_BODY_BYTES:
            self._send_json(400, {"ok": False, "error": "content_length_out_of_range"})
            return
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_json(400, {"ok": False, "error": "invalid_json"})
            return

        if parsed.path == "/send":
            text = str(body.get("text") or "")
            chat = str(body.get("chat") or "")
            noswitch = _as_bool(body.get("noswitch"), default=True)
            res = STATE.send_text(text=text, chat_name=chat, noswitch=noswitch)
            self._send_json(200 if res.get("ok") else 500, res)
            return

        if parsed.path == "/switch":
            chat = str(body.get("chat") or "")
            res = STATE.switch_chat_only(chat_name=chat)
            self._send_json(200 if res.get("ok") else 500, res)
            return

        self._send_json(404, {"ok": False, "error": "not_found"})


def main() -> int:
    try:
        Path("/tmp/qq_bridge_daemon.pid").write_text(str(os.getpid()), encoding="utf-8")
    except Exception:
        pass
    STATE.start_watcher()
    server = ThreadingHTTPServer((HOST, PORT), BridgeHandler)
    server.daemon_threads = True
    print(f"[daemon] qq_bridge_daemon listening on http://{HOST}:{PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
