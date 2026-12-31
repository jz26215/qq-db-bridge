#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
可插拔发送层（提速版）：
- 线程安全锁：确保异步 ack 与最终结果不会在 X11 界面上并发抢焦点
- 连续同一会话自动走 paste-noswitch + enter（省去 3 秒搜索切会话）
- 数据库回读间隔 0.5s（上限 12 次），SENT_UI 后回读超时仅清缓存不重发防复读
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Iterator

from core.proc_utils import acquire_file_lock
from policy import safety_guard
from reader.mumu_reader import (
    DAEMON_URL,
    UBUNTU_ROOTFS,
    discover_adb_target,
    ensure_adb_connected,
    ensure_daemon_forward,
)

STATE_DIR = Path(__file__).resolve().parent.parent / "state"
X11_LOCK_FILE = STATE_DIR / "qq_x11_sender.lock"


@contextmanager
def _acquire_x11_process_lock(timeout_sec: float = 45.0) -> Iterator[bool]:
    """跨进程 X11 文件锁，防止主进程心跳与二层独立子进程发文件/发图并发抢 Linux QQ 焦点。"""
    with acquire_file_lock(X11_LOCK_FILE, timeout_sec=timeout_sec, poll_interval=0.08) as locked:
        yield locked


def _run_subprocess_safe(
    cmd: list[str],
    *,
    timeout: float = 15.0,
) -> tuple[int, str, str, bool]:
    """安全执行 adb / powershell 子进程，用 Popen + 后台排空防孙进程继承管道死锁，返回 (rc, stdout, stderr, timed_out)。"""
    proc: subprocess.Popen | None = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []

        def _drain(stream, bucket: list[bytes]) -> None:
            if stream is None:
                return
            try:
                while True:
                    chunk = stream.read(4096)
                    if not chunk:
                        break
                    bucket.append(chunk)
            except Exception:
                pass
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

        t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
        t_out.start()
        t_err.start()

        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            # 仅杀直接子进程，不误杀全局 adb server 进程树
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
            t_out.join(timeout=1.5)
            t_err.join(timeout=1.5)
            return -1, "", f"命令超时({timeout}s)", True

        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        out_str = b"".join(list(out_chunks)).decode("utf-8", errors="replace")
        err_str = b"".join(list(err_chunks)).decode("utf-8", errors="replace")
        return rc, out_str, err_str, False
    except Exception as exc:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        return -1, "", f"命令异常: {exc}", False


def _sanitize_file_name_and_ext(fp: Path) -> tuple[str, str]:
    """用严格正则白名单清洗待发送文件名与后缀，杜绝反斜杠/引号/shell 元字符注入。"""
    raw_ext = fp.suffix.lower()
    safe_ext = raw_ext if re.fullmatch(r"\.[a-z0-9]{1,12}", raw_ext) else ".bin"
    raw_stem = fp.stem if raw_ext else fp.name
    safe_stem = re.sub(r"[^\w\u4e00-\u9fff.\- ()\[\]（）【】]+", "_", raw_stem)
    safe_stem = re.sub(r"\.{2,}", "_", safe_stem).strip(" ._")[:80] or "file"
    return f"{safe_stem}{safe_ext}", safe_ext


def _convert_image_to_png_if_needed(img: Path, temp_dir: Path) -> tuple[Path | None, str]:
    """
    Electron/Linux QQ 在 X11 CLIPBOARD 仅稳定识别 image/png（避坑铁律 #3）。
    使用 Pillow 校验真实文件头：非真 PNG（含 WebP/JPEG/GIF/伪装 .png）一律转为标准 PNG。
    """
    try:
        from PIL import Image  # type: ignore

        with Image.open(img) as im:
            if img.suffix.lower() == ".png" and (im.format or "").upper() == "PNG":
                return img, ""
            out_png = temp_dir / "out.png"
            converted = im if im.mode in ("RGB", "RGBA") else im.convert("RGBA")
            converted.save(out_png, format="PNG")
            return out_png, ""
    except Exception as exc:
        return None, f"图片转 PNG 失败 ({img.name}): {exc}"


def _cleanup_remote_tmps(adb: str, serial: str, paths: list[str]) -> None:
    """尽力清理 Android /data/local/tmp/agy_send_* 及容器内临时文件，避免大文件残留。"""
    allowed_prefixes = (
        "/data/local/tmp/agy_send_",
        f"{UBUNTU_ROOTFS}/tmp/agy_",
    )
    safe_paths: list[str] = []
    for p in paths:
        if not p or any(ch in p for ch in ("'", '"', "`", "$", ";", "\n", "\r", "\\")):
            continue
        if p.startswith(allowed_prefixes):
            safe_paths.append(f'"{p}"')
    if not safe_paths:
        return
    _run_subprocess_safe(
        [adb, "-s", serial, "shell", f"su -c 'rm -f {' '.join(safe_paths)}'"],
        timeout=8.0,
    )


_PROTECTED_SPAN_RE = re.compile(
    r"```[\s\S]*?```|`[^`\n]+`|https?://[^\s<>\"']+",
    flags=re.IGNORECASE,
)


def sanitize_qq_display_text(text: str) -> str:
    r"""
    出站纯文本温和精准清洗（消除 QQ 气泡里的 Markdown/LaTeX 噪音符号，同时保护技术代码与公式）：
    - 完整保护围栏代码块（```...```）、行内反引号（`...`）与 URL 链接内的原始符号；
    - 仅在普通正文段中剥离：行首 Markdown 标题 `# `、行首 `* ` 列表（转 `• `）、
      成对 `**加粗**`、成对 `*斜体/动作*`、成对 `$$...$$`/`$公式$` 以及弯单引号 `‘`/`’`；
    - 完整保留数学乘号 `80*60`、`*args`/`**kwargs`、PowerShell `$env:PATH`、金额 `$100` 与正则 `.*`。
    """
    if not text:
        return text
    stashed: list[str] = []

    def _stash(m: re.Match[str]) -> str:
        stashed.append(m.group(0))
        return f"\x00SPAN{len(stashed) - 1}\x00"

    cleaned = _PROTECTED_SPAN_RE.sub(_stash, text)
    # 行首 Markdown 标题前缀与无序列表 `* `
    cleaned = re.sub(r"(?m)^[ \t]{0,3}#{1,6}[ \t]+", "", cleaned)
    cleaned = re.sub(r"(?m)^(\s*)\*\s+", r"\1• ", cleaned)
    # 成对 **加粗**（右边界排除 [A-Za-z0-9_]，保护 **kwargs 与 **extra 同行出现）
    cleaned = re.sub(r"\*\*(?=\S)([^\*\n]*?\S)\*\*(?![A-Za-z0-9_])", r"\1", cleaned)
    # 成对 *斜体/动作*（左右边界排除标识符、小数点、反斜杠，保护 80*60、*args、.*）
    cleaned = re.sub(r"(?<![A-Za-z0-9_.\\*])\*(?=\S)([^\*\n]*?\S)\*(?![A-Za-z0-9_*])", r"\1", cleaned)
    # 成对 LaTeX $$...$$ 与 $...$（左右边界排除标识符与数字，保护 $env:PATH、$100-$200 与正则 ^foo$）
    cleaned = re.sub(r"\$\$(?=\S)([^$\n]*?\S)\$\$", r"\1", cleaned)
    cleaned = re.sub(
        r"(?<![A-Za-z0-9_\\$])\$(?=\S)(?!['\".,;)\]}])([^$\n]*?\S)\$(?![0-9A-Za-z_$])",
        r"\1",
        cleaned,
    )
    # 弯单引号
    cleaned = re.sub(r"[‘’]+", "", cleaned)

    for idx, orig in enumerate(stashed):
        cleaned = cleaned.replace(f"\x00SPAN{idx}\x00", orig)
    return cleaned.strip()


class QQSender:
    def __init__(self) -> None:
        self.mode = os.environ.get("SENDER_MODE", "dry-run").strip().lower()
        self.verify_db = os.environ.get("SENDER_VERIFY_DB", "1").strip() == "1"
        self.async_verify = os.environ.get("SENDER_ASYNC_VERIFY", "1").strip() == "1"
        self.default_chat = os.environ.get("QQ_DEFAULT_CHAT_NAME", "大号").strip()
        self._lock = threading.Lock()
        self._last_chat: str | None = None

    def _send_mumu_daemon(self, text: str, target_chat: str, noswitch: bool) -> dict | None:
        """走容器常驻守护进程极速 X11 发送（省去 adb/su/chroot 与冗余 sleep）；守护进程不可达时返回 None 降级。"""
        if not ensure_daemon_forward():
            return None
        payload = json.dumps(
            {"text": text, "chat": target_chat, "noswitch": bool(noswitch)},
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{DAEMON_URL}/send",
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=35.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                data = json.loads(exc.read().decode("utf-8"))
            except Exception:
                # 收到 HTTP 错误说明请求已到达 daemon，禁止返回 None 触发 chroot 降级复读
                self._last_chat = None
                return {
                    "ok": False,
                    "state": "HANDOFF_UNKNOWN",
                    "reason": f"DAEMON_HTTP_{exc.code}_READ_ERR_NO_RETRY",
                }
        except (TimeoutError, socket.timeout):
            # 请求已发给守护进程但读取超时：可能已按回车发出，严禁返回 None 触发 chroot 降级重发导致复读
            self._last_chat = None
            return {
                "ok": False,
                "state": "HANDOFF_UNKNOWN",
                "reason": "DAEMON_TIMEOUT_NO_RETRY",
            }
        except urllib.error.URLError as exc:
            reason_obj = getattr(exc, "reason", None)
            if isinstance(reason_obj, ConnectionRefusedError):
                # 确认端口拒绝连接（请求未送达 daemon），允许无缝降级回 _send_mumu_chroot
                return None
            self._last_chat = None
            return {
                "ok": False,
                "state": "HANDOFF_UNKNOWN",
                "reason": "DAEMON_URL_ERR_NO_RETRY",
            }
        except Exception:
            # 读响应阶段发生连接重置/IncompleteRead/JSON 异常时可能已按回车发出，严禁降级复读
            self._last_chat = None
            return {
                "ok": False,
                "state": "HANDOFF_UNKNOWN",
                "reason": "DAEMON_READ_ERR_NO_RETRY",
            }

        if isinstance(data, dict) and data.get("ok") and data.get("ui") == "SENT_UI":
            self._last_chat = target_chat
            return data
        self._last_chat = None
        if isinstance(data, dict):
            return data
        return {"ok": False, "state": "ABORTED", "reason": "daemon 返回格式异常"}

    def switch_chat(self, chat_name: str) -> bool:
        """按需将 Linux QQ 切到指定会话窗口（触发 NTQQ 自动缓存群聊图片，并同步容器内单一权威状态）。"""
        target = (chat_name or "").strip()
        if not target or self.mode != "mumu-chroot":
            return False
        with self._lock:
            with _acquire_x11_process_lock(timeout_sec=30.0) as locked:
                if not locked:
                    return False
                if not ensure_daemon_forward():
                    return False
                # 请求发出前先清空本地进程缓存，避免 /switch 超时或中途异常时留下陈旧 _last_chat 导致后续私聊发错群
                self._last_chat = None
                payload = json.dumps({"chat": target}, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(
                    f"{DAEMON_URL}/switch",
                    data=payload,
                    headers={"Content-Type": "application/json; charset=utf-8"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=15.0) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    if isinstance(data, dict) and data.get("ok"):
                        self._last_chat = target
                        return True
                    print(f"[sender-switch-fail] target={target} resp={data}", flush=True)
                except Exception as exc:
                    self._last_chat = None
                    print(f"[sender-switch-err] target={target} err={exc}", flush=True)
                return False

    def _send_mumu_chroot(self, text: str, target_chat: str) -> dict:
        adb, serial = discover_adb_target()

        with tempfile.TemporaryDirectory(prefix="qqsend-") as td:
            local_txt = Path(td) / "msg.txt"
            local_chat = Path(td) / "chat.txt"
            local_txt.write_text(text, encoding="utf-8", newline="\n")
            local_chat.write_text(target_chat, encoding="utf-8", newline="\n")

            rc1, _, err1, _ = _run_subprocess_safe(
                [adb, "-s", serial, "push", str(local_txt), "/data/local/tmp/agy_send_msg.txt"],
                timeout=15.0,
            )
            rc2, _, err2, _ = _run_subprocess_safe(
                [adb, "-s", serial, "push", str(local_chat), "/data/local/tmp/agy_send_chat.txt"],
                timeout=15.0,
            )
            if rc1 != 0 or rc2 != 0:
                adb, serial = discover_adb_target(force_refresh=True)
                ensure_adb_connected(adb, serial)
                rc1, _, err1, _ = _run_subprocess_safe(
                    [adb, "-s", serial, "push", str(local_txt), "/data/local/tmp/agy_send_msg.txt"],
                    timeout=15.0,
                )
                rc2, _, err2, _ = _run_subprocess_safe(
                    [adb, "-s", serial, "push", str(local_chat), "/data/local/tmp/agy_send_chat.txt"],
                    timeout=15.0,
                )
            if rc1 != 0 or rc2 != 0:
                return {
                    "ok": False,
                    "state": "ABORTED",
                    "reason": f"adb push 失败: {err1 or err2}",
                }

        # 同一会话免切窗口，但始终传入 /tmp/agy_send_chat.txt 供容器对照 /tmp/qq_current_chat.txt 校验，跨进程漂移时自动切窗
        if self._last_chat == target_chat:
            send_cmd = "/bin/sh /root/qq_tools/qqsend.sh send-noswitch /tmp/agy_send_msg.txt /tmp/agy_send_chat.txt"
        else:
            send_cmd = "/bin/sh /root/qq_tools/qqsend.sh send /tmp/agy_send_msg.txt /tmp/agy_send_chat.txt"

        shell_cmd = (
            f"su -c '"
            f"cp /data/local/tmp/agy_send_msg.txt {UBUNTU_ROOTFS}/tmp/agy_send_msg.txt; "
            f"cp /data/local/tmp/agy_send_chat.txt {UBUNTU_ROOTFS}/tmp/agy_send_chat.txt; "
            f"chroot {UBUNTU_ROOTFS} /usr/bin/env "
            f"PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin "
            f"DISPLAY=:98 XDG_RUNTIME_DIR=/tmp/xdg HOME=/root LANG=C.UTF-8 "
            f"/bin/sh -c \"{send_cmd}\"'"
        )
        rc, out_raw, err_raw, timed_out = _run_subprocess_safe(
            [adb, "-s", serial, "shell", shell_cmd],
            timeout=45.0,
        )
        if timed_out:
            self._last_chat = None
            return {
                "ok": False,
                "state": "HANDOFF_UNKNOWN",
                "reason": "CHROOT_TIMEOUT_NO_RETRY",
            }
        out = out_raw.strip()
        if rc != 0 or "SENT_UI" not in out:
            # 失败时重置 last_chat，下次强制重切窗口自愈
            self._last_chat = None
            return {
                "ok": False,
                "state": "ABORTED",
                "reason": f"qqsend.sh 未返回 SENT_UI (rc={rc}): {out} {err_raw[:150]}",
            }
        self._last_chat = target_chat
        return {"ok": True, "ui": "SENT_UI", "mode": "mumu-chroot"}

    def _send_one_mumu_locked(self, text: str, target_chat: str) -> dict:
        """在已持有 self._lock 与跨进程 X11 锁的前提下发送单段文本。"""
        used_noswitch = self._last_chat == target_chat
        res = self._send_mumu_daemon(text, target_chat, noswitch=used_noswitch)
        # 仅在“按回车之前”的前置 UI 失败（如 EMPTY_WHEN_PASTED / SCROT_EMPTY_FAILED）才允许清缓存切会话重试；
        # 一旦返回 STILL_INPUT / DAEMON_TIMEOUT_NO_RETRY 等已按回车后的不确定态，严禁原地重发防复读！
        safe_retry_reasons = {"EMPTY_WHEN_PASTED", "SCROT_EMPTY_FAILED"}
        if res is not None and not res.get("ok") and used_noswitch:
            reason = str(res.get("reason") or "")
            if reason in safe_retry_reasons:
                self._last_chat = None
                used_noswitch = False
                res = self._send_mumu_daemon(text, target_chat, noswitch=False)
            else:
                self._last_chat = None
                print(
                    f"[sender-no-retry] daemon 返回 {reason}（可能已按回车，防复读跳过重发） -> {target_chat}",
                    flush=True,
                )
        if res is None:
            # 守护进程不可达，自动平滑降级回传统 adb chroot 路径；同样严格走白名单重试防复读
            res = self._send_mumu_chroot(text, target_chat)
            if not res.get("ok") and used_noswitch:
                reason = str(res.get("reason") or "")
                if any(tok in reason for tok in safe_retry_reasons):
                    self._last_chat = None
                    used_noswitch = False
                    res = self._send_mumu_chroot(text, target_chat)
                else:
                    self._last_chat = None
                    print(
                        f"[sender-no-retry] chroot 返回 {reason}（非明确前置失败，防复读跳过重发） -> {target_chat}",
                        flush=True,
                    )
        return res

    def send_chunks(
        self,
        chunks: list[str],
        chat_name: str = "",
        verify_fn: Callable[[str], bool] | None = None,
        skip_verify: bool = False,
        guard_outbound: bool = True,
        already_sanitized: bool = False,
        delay_sec: float = 0.55,
    ) -> list[dict]:
        """原子分段发送：在单次持锁内顺序发出全部分片，防止群聊/心跳插队，遇前置失败立即中止剩余分片。"""
        target_chat = chat_name or self.default_chat
        prepared: list[str] = []
        for raw_c in chunks:
            c = raw_c
            if not already_sanitized:
                c, was_blocked = safety_guard.guard_outbound_text(
                    c, target=target_chat, enabled=guard_outbound
                )
                if was_blocked:
                    print(f"[safety-outbound-blocked] target={target_chat}", flush=True)
                c = sanitize_qq_display_text(c)
            else:
                c = (c or "").strip()
            if c:
                prepared.append(c)
        if not prepared:
            return [{"ok": False, "state": "ABORTED", "reason": "EMPTY_AFTER_SANITIZE"}]

        results: list[dict] = []
        with self._lock:
            if self.mode == "dry-run":
                for c in prepared:
                    print(f"\n[QQ-SEND dry-run -> {target_chat or 'default'}]\n{c}\n", flush=True)
                    results.append({"ok": True, "verified": False, "mode": "dry-run"})
                return results
            if self.mode != "mumu-chroot":
                return [
                    {
                        "ok": False,
                        "state": "ABORTED",
                        "reason": f"未知 SENDER_MODE={self.mode}（仅支持 mumu-chroot / dry-run）",
                    }
                ]

            with _acquire_x11_process_lock(timeout_sec=45.0) as locked:
                if not locked:
                    return [
                        {
                            "ok": False,
                            "state": "ABORTED",
                            "reason": "等待跨进程 X11 发送锁超时（另一个进程正在操作 QQ 窗口）",
                        }
                    ]
                for idx, c in enumerate(prepared):
                    res = self._send_one_mumu_locked(c, target_chat)
                    results.append(res)
                    if not res.get("ok"):
                        # 任一前置分片发送失败立刻中止后续分片，防残缺续发
                        break
                    if idx + 1 < len(prepared) and delay_sec > 0:
                        time.sleep(delay_sec)

            # 仅对最后成功发出的分片做异步/同步回读校验
            if results and results[-1].get("ok") and self.verify_db and not skip_verify and verify_fn is not None:
                last_text = prepared[len(results) - 1]
                if self.async_verify:
                    def _bg_verify(expected_chat: str = target_chat, expected_text: str = last_text) -> None:
                        for _ in range(12):
                            time.sleep(0.5)
                            if verify_fn(expected_text):
                                return
                        with self._lock:
                            if self._last_chat == expected_chat:
                                self._last_chat = None

                    threading.Thread(target=_bg_verify, daemon=True).start()
                    results[-1] = {**results[-1], "verified": "async"}
                else:
                    verified = False
                    for _ in range(12):
                        time.sleep(0.5)
                        if verify_fn(last_text):
                            verified = True
                            break
                    if not verified:
                        self._last_chat = None
                    results[-1] = {**results[-1], "verified": verified}

        return results

    def send(
        self,
        text: str,
        chat_name: str = "",
        verify_fn: Callable[[str], bool] | None = None,
        skip_verify: bool = False,
        guard_outbound: bool = True,
        already_sanitized: bool = False,
    ) -> dict:
        target_chat = chat_name or self.default_chat
        if not already_sanitized:
            text, was_blocked = safety_guard.guard_outbound_text(
                text, target=target_chat, enabled=guard_outbound
            )
            if was_blocked:
                print(f"[safety-outbound-blocked] target={target_chat}", flush=True)
            text = sanitize_qq_display_text(text)
        else:
            text = (text or "").strip()
        if not text:
            return {"ok": False, "state": "ABORTED", "reason": "EMPTY_AFTER_SANITIZE"}
        with self._lock:
            if self.mode == "dry-run":
                print(f"\n[QQ-SEND dry-run -> {target_chat or 'default'}]\n{text}\n", flush=True)
                return {"ok": True, "verified": False, "mode": "dry-run"}

            if self.mode == "mumu-chroot":
                with _acquire_x11_process_lock(timeout_sec=45.0) as locked:
                    if not locked:
                        return {
                            "ok": False,
                            "state": "ABORTED",
                            "reason": "等待跨进程 X11 发送锁超时（另一个进程正在操作 QQ 窗口）",
                        }
                    res = self._send_one_mumu_locked(text, target_chat)
                    if not res.get("ok"):
                        return res
            else:
                return {"ok": False, "state": "ABORTED", "reason": f"未知 SENDER_MODE={self.mode}（仅支持 mumu-chroot / dry-run）"}

            if self.verify_db and not skip_verify and verify_fn is not None:
                if self.async_verify:
                    # SENT_UI 已确认输入框粘贴并回车清空；后台异步回读验证，不阻塞主循环收下一条消息
                    def _bg_verify(expected_chat: str = target_chat, expected_text: str = text) -> None:
                        for _ in range(12):
                            time.sleep(0.5)
                            if verify_fn(expected_text):
                                return
                        with self._lock:
                            if self._last_chat == expected_chat:
                                self._last_chat = None
                        print(
                            f"[sender-verify-timeout] SENT_UI 已完成但 6s 内未在只读库回读到记录，已重置会话缓存且不重发 -> {expected_chat}",
                            flush=True,
                        )

                    threading.Thread(target=_bg_verify, name="sender-verify", daemon=True).start()
                    return {
                        "ok": True,
                        "verified": "async",
                        "mode": res.get("mode", self.mode) if self.mode == "mumu-chroot" else self.mode,
                        **({"elapsed_ms": res["elapsed_ms"]} if self.mode == "mumu-chroot" and "elapsed_ms" in res else {}),
                    }

                for _ in range(12):
                    time.sleep(0.5)
                    if verify_fn(text):
                        return {"ok": True, "verified": True, "mode": self.mode}
                # UI 已返回 SENT_UI（输入框已粘贴并回车清空），此时回读超时大概率是 NTQQ 落盘/WAL 延迟；
                # 只清空 _last_chat 以便下一条消息强制重切会话自愈，绝不原地重发第二遍导致复读社死！
                self._last_chat = None
                print(
                    f"[sender-verify-timeout] SENT_UI 已完成但未在窗口内回读入库，已重置会话缓存且不再重发 -> {target_chat}",
                    flush=True,
                )
                return {
                    "ok": False,
                    "verified": False,
                    "state": "HANDOFF_UNKNOWN",
                    "reason": "发送动作已执行(SENT_UI)，但 6 秒内未在只读数据库回读到该条发出记录（已防复读跳过重发）",
                    "mode": self.mode,
                }

            return {
                "ok": True,
                "verified": False,
                "mode": res.get("mode", self.mode) if self.mode == "mumu-chroot" else self.mode,
                **({"elapsed_ms": res["elapsed_ms"]} if self.mode == "mumu-chroot" and "elapsed_ms" in res else {}),
            }

    def send_image(self, image_path: str | Path, chat_name: str = "") -> dict:
        """通过 X11 剪贴板粘贴发送本地图片或表情包到 Linux QQ。"""
        img = Path(image_path)
        if not img.exists():
            return {"ok": False, "state": "ABORTED", "reason": f"图片不存在: {img}"}

        target_chat = chat_name or self.default_chat
        with self._lock:
            if self.mode == "dry-run":
                print(f"\n[QQ-SEND-IMG dry-run -> {target_chat}] {img}\n", flush=True)
                return {"ok": True, "mode": "dry-run", "path": str(img)}

            if self.mode != "mumu-chroot":
                return {"ok": False, "state": "ABORTED", "reason": f"当前模式 {self.mode} 暂不支持发图"}

            with _acquire_x11_process_lock(timeout_sec=45.0) as locked:
                if not locked:
                    return {
                        "ok": False,
                        "state": "ABORTED",
                        "reason": "等待跨进程 X11 发送锁超时（另一个进程正在操作 QQ 窗口）",
                    }
                adb, serial = discover_adb_target()

                mime = "image/png"
                remote_tmp_img = "/data/local/tmp/agy_send_img.png"
                container_img = "/tmp/agy_send_img.png"
                pushed = False

                with tempfile.TemporaryDirectory(prefix="qqimg-") as td:
                    send_path, conv_err = _convert_image_to_png_if_needed(img, Path(td))
                    if send_path is None:
                        return {"ok": False, "state": "ABORTED", "reason": conv_err}

                    local_chat = Path(td) / "chat.txt"
                    local_chat.write_text(target_chat, encoding="utf-8", newline="\n")
                    rc1, _, err1, _ = _run_subprocess_safe(
                        [adb, "-s", serial, "push", str(send_path), remote_tmp_img],
                        timeout=20.0,
                    )
                    rc2, _, err2, _ = _run_subprocess_safe(
                        [adb, "-s", serial, "push", str(local_chat), "/data/local/tmp/agy_send_chat.txt"],
                        timeout=15.0,
                    )
                    if rc1 != 0 or rc2 != 0:
                        adb, serial = discover_adb_target(force_refresh=True)
                        ensure_adb_connected(adb, serial)
                        rc1, _, err1, _ = _run_subprocess_safe(
                            [adb, "-s", serial, "push", str(send_path), remote_tmp_img],
                            timeout=20.0,
                        )
                        rc2, _, err2, _ = _run_subprocess_safe(
                            [adb, "-s", serial, "push", str(local_chat), "/data/local/tmp/agy_send_chat.txt"],
                            timeout=15.0,
                        )
                    pushed = True
                    if rc1 != 0 or rc2 != 0:
                        _cleanup_remote_tmps(adb, serial, [remote_tmp_img, "/data/local/tmp/agy_send_chat.txt"])
                        return {"ok": False, "state": "ABORTED", "reason": f"adb push 图片失败: {err1 or err2}"}

                noswitch_flag = "noswitch" if self._last_chat == target_chat else "switch"
                shell_cmd = (
                    f"su -c '"
                    f"cp \"{remote_tmp_img}\" \"{UBUNTU_ROOTFS}{container_img}\"; "
                    f"cp /data/local/tmp/agy_send_chat.txt {UBUNTU_ROOTFS}/tmp/agy_send_chat.txt; "
                    f"chroot {UBUNTU_ROOTFS} /usr/bin/env "
                    f"PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin "
                    f"DISPLAY=:98 XDG_RUNTIME_DIR=/tmp/xdg HOME=/root LANG=C.UTF-8 "
                    f"/bin/sh /root/qq_tools/qqsend_img.sh \"{container_img}\" \"{mime}\" /tmp/agy_send_chat.txt \"{noswitch_flag}\"'"
                )
                timed_out = False
                try:
                    rc, out_raw, err_raw, timed_out = _run_subprocess_safe(
                        [adb, "-s", serial, "shell", shell_cmd],
                        timeout=45.0,
                    )
                finally:
                    if pushed:
                        cleanup_targets = [remote_tmp_img, "/data/local/tmp/agy_send_chat.txt"]
                        if not timed_out:
                            cleanup_targets.append(f"{UBUNTU_ROOTFS}{container_img}")
                        _cleanup_remote_tmps(adb, serial, cleanup_targets)
                if timed_out:
                    self._last_chat = None
                    return {
                        "ok": False,
                        "state": "HANDOFF_UNKNOWN",
                        "reason": "qqsend_img.sh 执行超时（45s）",
                    }
                out = out_raw.strip()
                if rc != 0 or "SENT_IMG_UI" not in out:
                    self._last_chat = None
                    return {
                        "ok": False,
                        "state": "ABORTED",
                        "reason": f"qqsend_img.sh 未返回 SENT_IMG_UI (rc={rc}): {out} {err_raw[:150]}",
                    }
                self._last_chat = target_chat
                return {"ok": True, "ui": "SENT_IMG_UI", "mode": "mumu-chroot", "path": str(img)}

    def send_file(self, file_path: str | Path, chat_name: str = "") -> dict:
        """通过工具栏文件夹图标 + GTK Open Files 对话框将本地文件（如 PPTX/DOCX）发送到 Linux QQ。"""
        fp = Path(file_path)
        if not fp.exists():
            return {"ok": False, "state": "ABORTED", "reason": f"文件不存在: {fp}"}

        target_chat = chat_name or self.default_chat
        with self._lock:
            if self.mode == "dry-run":
                print(f"\n[QQ-SEND-FILE dry-run -> {target_chat}] {fp}\n", flush=True)
                return {"ok": True, "mode": "dry-run", "path": str(fp)}

            if self.mode != "mumu-chroot":
                return {"ok": False, "state": "ABORTED", "reason": f"当前模式 {self.mode} 暂不支持发文件"}

            with _acquire_x11_process_lock(timeout_sec=45.0) as locked:
                if not locked:
                    return {
                        "ok": False,
                        "state": "ABORTED",
                        "reason": "等待跨进程 X11 发送锁超时（另一个进程正在操作 QQ 窗口）",
                    }
                adb, serial = discover_adb_target()

                # 用严格正则白名单清洗文件名与后缀，既保留直观中文名又杜绝反斜杠/shell 注入；
                # 每次发文件放进独立时间戳子目录，并延迟清理 >10 分钟旧文件，防止连续发大文件时误删前序异步上传
                safe_name, safe_ext = _sanitize_file_name_and_ext(fp)
                remote_tmp = f"/data/local/tmp/agy_send_file{safe_ext}"
                container_base = "/tmp/agy_files"
                batch_sub = f"{int(time.time())}_{os.getpid()}_{threading.get_ident()}"
                container_dir = f"{container_base}/{batch_sub}"
                container_file = f"{container_dir}/{safe_name}"

                with tempfile.TemporaryDirectory(prefix="qqfile-") as td:
                    local_chat = Path(td) / "chat.txt"
                    local_chat.write_text(target_chat, encoding="utf-8", newline="\n")
                    rc1, _, err1, _ = _run_subprocess_safe(
                        [adb, "-s", serial, "push", str(fp), remote_tmp],
                        timeout=30.0,
                    )
                    rc2, _, err2, _ = _run_subprocess_safe(
                        [adb, "-s", serial, "push", str(local_chat), "/data/local/tmp/agy_send_chat.txt"],
                        timeout=15.0,
                    )
                    if rc1 != 0 or rc2 != 0:
                        adb, serial = discover_adb_target(force_refresh=True)
                        ensure_adb_connected(adb, serial)
                        rc1, _, err1, _ = _run_subprocess_safe(
                            [adb, "-s", serial, "push", str(fp), remote_tmp],
                            timeout=30.0,
                        )
                        rc2, _, err2, _ = _run_subprocess_safe(
                            [adb, "-s", serial, "push", str(local_chat), "/data/local/tmp/agy_send_chat.txt"],
                            timeout=15.0,
                        )
                    if rc1 != 0 or rc2 != 0:
                        _cleanup_remote_tmps(adb, serial, [remote_tmp, "/data/local/tmp/agy_send_chat.txt"])
                        return {"ok": False, "state": "ABORTED", "reason": f"adb push 文件失败: {err1 or err2}"}

                noswitch_flag = "noswitch" if self._last_chat == target_chat else "switch"
                shell_cmd = (
                    f"su -c '"
                    f"mkdir -p \"{UBUNTU_ROOTFS}{container_dir}\"; "
                    f"cp \"{remote_tmp}\" \"{UBUNTU_ROOTFS}{container_file}\"; "
                    f"cp /data/local/tmp/agy_send_chat.txt {UBUNTU_ROOTFS}/tmp/agy_send_chat.txt; "
                    f"chroot {UBUNTU_ROOTFS} /usr/bin/env "
                    f"PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin "
                    f"DISPLAY=:98 XDG_RUNTIME_DIR=/tmp/xdg HOME=/root LANG=C.UTF-8 "
                    f"/bin/sh -c \"find {container_base} -type f -mmin +10 -delete 2>/dev/null || true; "
                    f"find {container_base} -mindepth 1 -type d -empty -mmin +10 -delete 2>/dev/null || true; "
                    f"/bin/sh /root/qq_tools/qqsend_file.sh \\\"{container_file}\\\" /tmp/agy_send_chat.txt \\\"{noswitch_flag}\\\"\"'"
                )
                timed_out = False
                try:
                    rc, out_raw, err_raw, timed_out = _run_subprocess_safe(
                        [adb, "-s", serial, "shell", shell_cmd],
                        timeout=50.0,
                    )
                finally:
                    # 及时清理 Android 端临时推送文件；容器内副本需保留给 Linux QQ 异步上传，待下次发文件时由 rm -f 覆写清理
                    _cleanup_remote_tmps(adb, serial, [remote_tmp, "/data/local/tmp/agy_send_chat.txt"])
                if timed_out:
                    self._last_chat = None
                    return {
                        "ok": False,
                        "state": "HANDOFF_UNKNOWN",
                        "reason": "qqsend_file.sh 执行超时（50s）",
                    }
                out = out_raw.strip()
                if rc != 0 or "SENT_FILE_UI" not in out:
                    self._last_chat = None
                    return {
                        "ok": False,
                        "state": "ABORTED",
                        "reason": f"qqsend_file.sh 未返回 SENT_FILE_UI (rc={rc}): {out} {err_raw[:150]}",
                    }
                self._last_chat = target_chat
                return {"ok": True, "ui": "SENT_FILE_UI", "mode": "mumu-chroot", "path": str(fp)}
