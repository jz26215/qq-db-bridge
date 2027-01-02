#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MuMu 12 + Termux Ubuntu chroot 直连读取器（多模态增强版）：
- 锁定实例 0 动态探测 ADB 端口
- 解析文本、图片文件名 (imageFile) 与分享卡片/普通链接 (urls)
- 支持把 NTQQ 容器内缓存的图片自动拉取到宿主机供模型多模态识图
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_MUMU_MANAGER = r"D:\MUMU模拟器\MuMu Player 12\nx_main\MuMuManager.exe"
DEFAULT_ADB = r"D:\MUMU模拟器\MuMu Player 12\nx_device\12.0\shell\adb.exe"
DEFAULT_ADB_SERIAL = os.environ.get("MUMU_DEFAULT_ADB_SERIAL", "127.0.0.1:16384").strip() or "127.0.0.1:16384"
UBUNTU_ROOTFS = (
    os.environ.get(
        "MUMU_UBUNTU_ROOTFS",
        "/data/data/com.termux/files/usr/var/lib/proot-distro/containers/ubuntu/rootfs",
    ).strip()
    or "/data/data/com.termux/files/usr/var/lib/proot-distro/containers/ubuntu/rootfs"
)
QQ_DATA_ROOT = (
    os.environ.get(
        "QQ_DATA_ROOT",
        "/root/.config/QQ/nt_qq_73ec1e4435db5f7556d854985cf9b38b/nt_data",
    ).strip()
    or "/root/.config/QQ/nt_qq_73ec1e4435db5f7556d854985cf9b38b/nt_data"
)
DAEMON_PORT = int(os.environ.get("QQ_BRIDGE_PORT", "18765"))
DAEMON_URL = f"http://127.0.0.1:{DAEMON_PORT}"

_CACHED_TARGET: tuple[str, str] | None = None
_FORWARD_READY: bool = False
_DAEMON_DOWN_UNTIL: float = 0.0
_TARGET_LOCK = threading.Lock()
_DAEMON_STATE_LOCK = threading.Lock()


def discover_adb_target(force_refresh: bool = False) -> tuple[str, str]:
    global _CACHED_TARGET
    with _TARGET_LOCK:
        if _CACHED_TARGET is not None and not force_refresh:
            return _CACHED_TARGET

        adb = os.environ.get("MUMU_ADB", DEFAULT_ADB)
        explicit_serial = os.environ.get("MUMU_ADB_SERIAL", "").strip()
        if explicit_serial:
            _CACHED_TARGET = (adb, explicit_serial)
            return _CACHED_TARGET

        mgr = os.environ.get("MUMU_MANAGER", DEFAULT_MUMU_MANAGER)
        target_idx = os.environ.get("MUMU_INSTANCE_INDEX", "0").strip() or "0"
        allow_fallback = os.environ.get("MUMU_ALLOW_FALLBACK_INSTANCE", "0").strip() == "1"
        if Path(mgr).exists():
            try:
                proc = subprocess.run(
                    [mgr, "info", "-v", "all"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=8,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                info = json.loads(proc.stdout)
                inst = info.get(target_idx) if isinstance(info, dict) else None
                if isinstance(inst, dict) and inst.get("is_android_started") and inst.get("adb_port"):
                    host = inst.get("adb_host_ip") or "127.0.0.1"
                    _CACHED_TARGET = (adb, f"{host}:{inst['adb_port']}")
                    return _CACHED_TARGET
                if allow_fallback and isinstance(info, dict):
                    for _idx, other in info.items():
                        if isinstance(other, dict) and other.get("is_android_started") and other.get("adb_port"):
                            host = other.get("adb_host_ip") or "127.0.0.1"
                            _CACHED_TARGET = (adb, f"{host}:{other['adb_port']}")
                            return _CACHED_TARGET
                else:
                    print(
                        f"[mumu-instance-lock] 目标实例 {target_idx} 未就绪，严格禁止串连其他 MuMu 实例，回退默认端口 {DEFAULT_ADB_SERIAL}",
                        flush=True,
                    )
            except Exception:
                pass
        _CACHED_TARGET = (adb, DEFAULT_ADB_SERIAL)
        return _CACHED_TARGET


def ensure_adb_connected(adb: str, serial: str) -> None:
    try:
        subprocess.run(
            [adb, "connect", serial],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        pass


def ensure_daemon_forward(force: bool = False) -> bool:
    """确保 adb forward tcp:18765 tcp:18765 已建立；线程安全，断连时自动重探测一次。"""
    global _FORWARD_READY, _DAEMON_DOWN_UNTIL
    if os.environ.get("USE_DAEMON_PUSH", "1").strip() == "0":
        return False
    with _DAEMON_STATE_LOCK:
        now = time.monotonic()
        if not force and now < _DAEMON_DOWN_UNTIL:
            return False
        if _FORWARD_READY and not force:
            return True

        for attempt in range(2):
            adb, serial = discover_adb_target(force_refresh=(force or attempt == 1))
            if attempt == 1:
                ensure_adb_connected(adb, serial)
            try:
                proc = subprocess.run(
                    [adb, "-s", serial, "forward", f"tcp:{DAEMON_PORT}", f"tcp:{DAEMON_PORT}"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=6,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if proc.returncode == 0:
                    _FORWARD_READY = True
                    return True
            except subprocess.TimeoutExpired:
                pass

        _FORWARD_READY = False
        _DAEMON_DOWN_UNTIL = time.monotonic() + 10.0
        return False


def _daemon_get_json(path: str, timeout: float = 5.0) -> dict | None:
    global _FORWARD_READY, _DAEMON_DOWN_UNTIL
    if not ensure_daemon_forward():
        return None
    url = f"{DAEMON_URL}{path}"
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, dict) and data.get("ok"):
                    return data
        except Exception:
            if attempt == 0:
                with _DAEMON_STATE_LOCK:
                    _FORWARD_READY = False
                if not ensure_daemon_forward(force=True):
                    break
            else:
                with _DAEMON_STATE_LOCK:
                    _FORWARD_READY = False
                    _DAEMON_DOWN_UNTIL = time.monotonic() + 10.0
    return None


def _normalize_raw_events(raw_list: list[dict]) -> list[dict]:
    events: list[dict] = []
    for raw in raw_list:
        if not isinstance(raw, dict):
            continue
        text = str(raw.get("text") or "").strip()
        reply_text = str(raw.get("reply_text") or "").strip()
        reply_sender_uin = str(raw.get("reply_sender_uin") or "").strip()
        image_file = str(raw.get("image_file") or "").strip()
        raw_img_files = raw.get("image_files") if isinstance(raw.get("image_files"), list) else []
        image_files: list[str] = []
        for f in raw_img_files:
            sf = str(f or "").strip()
            if sf and sf not in image_files:
                image_files.append(sf)
        if image_file and image_file not in image_files:
            image_files.insert(0, image_file)
        if not image_file and image_files:
            image_file = image_files[0]
        video_file = str(raw.get("video_file") or "").strip()
        video_thumb = str(raw.get("video_thumb") or "").strip()
        video_duration = int(raw.get("video_duration") or 0)
        video_size = int(raw.get("video_size") or 0)
        if (image_file or image_files or video_file or video_thumb) and ("/download?appid=" in text or "multimedia.nt.qq.com.cn" in text):
            text = ""
        urls = raw.get("urls") if isinstance(raw.get("urls"), list) else []
        is_self = str(raw.get("direction") or "") == "out"
        at_me = bool(raw.get("at_me", False))
        mention = "none"
        if "@全体成员" in text or "@所有人" in text:
            mention = "all"
        elif at_me:
            mention = "bot"
        elif text.lstrip().startswith("@"):
            mention = "other"

        events.append(
            {
                "kind": str(raw.get("kind") or "c2c"),
                "chatId": str(raw.get("chat_uin") or raw.get("chat_id") or ""),
                "msgId": str(raw.get("msg_id") or ""),
                "senderUin": str(raw.get("sender_uin") or ""),
                "senderName": str(raw.get("sender_name") or ""),
                "text": text,
                "replyText": reply_text,
                "replySenderUin": reply_sender_uin,
                "imageFile": image_file,
                "imageFiles": image_files,
                "videoFile": video_file,
                "videoThumb": video_thumb,
                "videoDuration": video_duration,
                "videoSize": video_size,
                "urls": [str(u) for u in urls if u],
                "ts": int(raw.get("ts") or 0),
                "self": is_self,
                "atMe": mention == "bot",
                "mention": mention,
            }
        )

    events.sort(key=lambda e: (e["ts"], e["msgId"]))
    return events


def wait_window_mumu(since_version: int, timeout: float = 20.0, limit: int = 80) -> tuple[int, list[dict], bool] | None:
    """长轮询等待容器内 inotify WAL 推送；daemon 不可用时返回 None 供上层平滑降级。"""
    t = max(0.05, min(float(timeout), 55.0))
    data = _daemon_get_json(f"/wait?since={int(since_version)}&timeout={t:.2f}&limit={int(limit)}", timeout=t + 5.0)
    if not data:
        return None
    ver = int(data.get("version") or since_version)
    changed = bool(data.get("changed", False))
    raw_msgs = data.get("messages") if isinstance(data.get("messages"), list) else []
    return ver, _normalize_raw_events(raw_msgs), changed


def pull_qq_image(image_file: str, dest_dir: Path, attempts: int = 4) -> Path | None:
    """按 NTQQ 数据库中的图片文件名（如 MD5.jpg）去容器 nt_data/Pic 查找原图/缩略图并拉回宿主机。"""
    if not image_file:
        return None

    stem = Path(image_file).stem.lower()
    if not re.fullmatch(r"[a-z0-9_-]{6,64}", stem):
        return None

    dest_dir.mkdir(parents=True, exist_ok=True)
    # 仅命中完整原图缓存（精确 stem，排除 _thumb 与 _anim_grid）才直接复用，避免 Thumb 永久锁死动图
    for cached in dest_dir.glob(f"{stem}.*"):
        if cached.is_file() and cached.stem.lower() == stem and cached.stat().st_size > 0:
            return cached

    adb, serial = discover_adb_target()

    # 重试给 NTQQ 留 1~3 秒异步下载图片缓存
    tries = max(1, int(attempts))
    remote_found = ""
    fallback_thumb = ""
    for attempt in range(tries):
        find_cmd = (
            f'su -c \'chroot {UBUNTU_ROOTFS} /usr/bin/find {QQ_DATA_ROOT}/Pic {QQ_DATA_ROOT}/Emoji -type f -iname "*{stem}*" 2>/dev/null\''
        )
        try:
            proc = subprocess.run(
                [adb, "-s", serial, "shell", find_cmd],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=12,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            candidates = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("/")]
        except subprocess.TimeoutExpired:
            candidates = []
        if candidates:
            ori = [c for c in candidates if "/Ori/" in c]
            if ori:
                remote_found = ori[0]
                break
            big = [c for c in candidates if "_720" in c]
            fallback_thumb = (big or candidates)[0]
        if attempt < tries - 1:
            time.sleep(1.2)

    is_thumb_fallback = False
    if not remote_found:
        remote_found = fallback_thumb
        is_thumb_fallback = bool(remote_found)

    if not remote_found:
        return None

    ext = Path(remote_found).suffix.lower() or ".jpg"
    local_out = dest_dir / (f"{stem}_thumb{ext}" if is_thumb_fallback else f"{stem}{ext}")
    tmp_local = dest_dir / f".{stem}.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp_tag = f"img_{stem}_{os.getpid()}_{threading.get_ident()}{ext}"
    try:
        pulled = _pull_remote_file(
            adb=adb,
            serial=serial,
            remote_in_chroot=remote_found,
            local_out=tmp_local,
            tmp_tag=tmp_tag,
            timeout_sec=20,
            max_bytes=50 * 1024 * 1024,
        )
        if pulled is not None and tmp_local.exists() and tmp_local.stat().st_size > 0:
            os.replace(tmp_local, local_out)
            return local_out
        return None
    finally:
        try:
            if tmp_local.exists():
                tmp_local.unlink()
        except OSError:
            pass


def _pull_remote_file(
    adb: str,
    serial: str,
    remote_in_chroot: str,
    local_out: Path,
    tmp_tag: str,
    timeout_sec: int = 30,
    max_bytes: int = 100 * 1024 * 1024,
) -> Path | None:
    """安全将 chroot 内 QQ_DATA_ROOT 下的文件经 chroot 内 staging + /data/local/tmp 拉回宿主机，防软链接逃逸与特殊字符误杀。"""
    import base64
    import posixpath

    if not remote_in_chroot or not remote_in_chroot.startswith("/"):
        return None
    if any(ch in remote_in_chroot for ch in ("\x00", "\n", "\r")):
        return None
    norm_remote = posixpath.normpath(remote_in_chroot)
    allowed_prefix = posixpath.normpath(QQ_DATA_ROOT).rstrip("/") + "/"
    if not norm_remote.startswith(allowed_prefix):
        return None

    safe_tag = re.sub(r"[^a-zA-Z0-9_.-]+", "_", tmp_tag)[:64] or "file"
    stage_in_chroot = f"/tmp/agy_stage_{safe_tag}"
    stage_on_android = f"{UBUNTU_ROOTFS}{stage_in_chroot}"
    tmp_remote = f"/data/local/tmp/agy_{safe_tag}"

    payload = base64.b64encode(
        json.dumps(
            {
                "src": norm_remote,
                "root": QQ_DATA_ROOT,
                "dst": stage_in_chroot,
                "max_bytes": int(max_bytes),
            },
            ensure_ascii=False,
        ).encode("utf-8")
    ).decode("ascii")
    stage_py = (
        "import base64,json,os,shutil,sys\n"
        f"q=json.loads(base64.b64decode('{payload}'))\n"
        "src=q['src']; root=os.path.realpath(q['root']); dst=q['dst']\n"
        "if os.path.islink(src): sys.exit(2)\n"
        "real_src=os.path.realpath(src)\n"
        "if not (real_src == root or real_src.startswith(root + os.sep)): sys.exit(3)\n"
        "if not os.path.isfile(real_src): sys.exit(4)\n"
        "sz=os.path.getsize(real_src)\n"
        "if sz <= 0 or sz > int(q['max_bytes']): sys.exit(5)\n"
        "shutil.copyfile(real_src, dst)\n"
    )
    stage_cmd = f"su -c 'chroot {UBUNTU_ROOTFS} /usr/bin/python3 -'"
    mv_cmd = f"su -c 'mv \"{stage_on_android}\" \"{tmp_remote}\" && chmod 644 \"{tmp_remote}\"'"
    try:
        st_proc = subprocess.run(
            [adb, "-s", serial, "shell", stage_cmd],
            input=stage_py,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        if st_proc.returncode != 0:
            return None
        mv_proc = subprocess.run(
            [adb, "-s", serial, "shell", mv_cmd],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if mv_proc.returncode != 0:
            return None
        pull = subprocess.run(
            [adb, "-s", serial, "pull", tmp_remote, str(local_out)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if pull.returncode == 0 and local_out.exists() and local_out.stat().st_size > 0:
            return local_out
        return None
    except subprocess.TimeoutExpired:
        return None
    finally:
        try:
            subprocess.run(
                [adb, "-s", serial, "shell", f"su -c 'rm -f \"{tmp_remote}\" \"{stage_on_android}\"'"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=8,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            pass


def pull_qq_video(
    video_file: str,
    video_thumb: str,
    dest_dir: Path,
    max_video_bytes: int = 100 * 1024 * 1024,
    msg_id: str = "",
) -> dict[str, Any]:
    """
    按 NTQQ 数据库中的视频文件名与缩略图名去容器 nt_data/Video & nt_data/File 查找并拉回宿主机。
    返回 {"video_path": Path | None, "thumb_path": Path | None, "oversize_bytes": int}：
    - 收集全部匹配候选后按 mtime 降序选最新文件，防同名视频“拉旧顶新”；
    - 若命中原视频但体积超限，返回 oversize_bytes 供上层准确提示并停止无谓重试；
    - 宿主机落盘文件名带上 msg_id，防止同名视频文件互相覆盖。
    """
    if not video_file and not video_thumb:
        return {"video_path": None, "thumb_path": None, "oversize_bytes": 0}
    adb, serial = discover_adb_target()
    dest_dir.mkdir(parents=True, exist_ok=True)

    import base64
    import hashlib

    vf_name = Path(video_file).name if video_file else ""
    vf_stem = Path(video_file).stem.lower() if video_file else ""
    vf_ext = Path(video_file).suffix.lower() if video_file else ""
    tf_name = Path(video_thumb).name if video_thumb else ""
    tf_stem = Path(video_thumb).stem.lower() if video_thumb else ""
    tf_ext = Path(video_thumb).suffix.lower() if video_thumb else ""

    query_payload = base64.b64encode(
        json.dumps(
            {
                "roots": [f"{QQ_DATA_ROOT}/Video", f"{QQ_DATA_ROOT}/File"],
                "data_root": QQ_DATA_ROOT,
                "video_file": vf_name,
                "video_stem": vf_stem,
                "video_ext": vf_ext,
                "thumb_file": tf_name,
                "thumb_stem": tf_stem,
                "thumb_ext": tf_ext,
                "max_bytes": int(max_video_bytes),
            },
            ensure_ascii=False,
        ).encode("utf-8")
    ).decode("ascii")

    finder_py = (
        "import base64,json,os,re\n"
        f"q=json.loads(base64.b64decode('{query_payload}'))\n"
        "vexts=('.mp4','.mov','.mkv','.webm','.avi','.m4v')\n"
        "iexts=('.png','.jpg','.jpeg','.webp')\n"
        "md5_re=re.compile(r'^[0-9a-f]{32}$')\n"
        "def _match(fl, target, stem, ext):\n"
        "  if target and fl == target.lower(): return True\n"
        "  if stem and ext:\n"
        "    if re.fullmatch(re.escape(stem)+r'(?:\\(\\d+\\))?'+re.escape(ext), fl): return True\n"
        "  if stem and md5_re.match(stem) and stem in fl: return True\n"
        "  return False\n"
        "real_data=os.path.realpath(q['data_root'])\n"
        "v_cands=[]; t_cands=[]; oversize=0\n"
        "for root in q['roots']:\n"
        "  if not os.path.isdir(root): continue\n"
        "  for dp,_,fns in os.walk(root):\n"
        "    for fn in fns:\n"
        "      fl=fn.lower(); full=os.path.join(dp,fn)\n"
        "      if os.path.islink(full): continue\n"
        "      if fl.endswith(vexts) and _match(fl, q['video_file'], q['video_stem'], q['video_ext']):\n"
        "        try:\n"
        "          rf=os.path.realpath(full)\n"
        "          if not rf.startswith(real_data + os.sep): continue\n"
        "          st=os.stat(rf)\n"
        "          if st.st_size > q['max_bytes']:\n"
        "            if st.st_size > oversize: oversize=st.st_size\n"
        "          elif st.st_size > 0:\n"
        "            v_cands.append((st.st_mtime, full))\n"
        "        except OSError: pass\n"
        "      elif fl.endswith(iexts) and (_match(fl, q['thumb_file'], q['thumb_stem'], q['thumb_ext']) or (q['video_stem'] and md5_re.match(q['video_stem']) and q['video_stem'] in fl)):\n"
        "        try:\n"
        "          rf=os.path.realpath(full)\n"
        "          if not rf.startswith(real_data + os.sep): continue\n"
        "          st=os.stat(rf)\n"
        "          if 0 < st.st_size <= 20*1024*1024:\n"
        "            t_cands.append((st.st_mtime, full))\n"
        "        except OSError: pass\n"
        "v_cands.sort(key=lambda x: x[0], reverse=True)\n"
        "t_cands.sort(key=lambda x: x[0], reverse=True)\n"
        "v_hit=v_cands[0][1] if v_cands else ''\n"
        "t_hit=t_cands[0][1] if t_cands else ''\n"
        "print(json.dumps({'video':v_hit,'thumb':t_hit,'oversize_bytes':oversize},ensure_ascii=False))\n"
    )
    shell_cmd = f"su -c 'chroot {UBUNTU_ROOTFS} /usr/bin/python3 -'"

    remote_video = ""
    remote_thumb = ""
    oversize_bytes = 0
    for attempt in range(3):
        try:
            proc = subprocess.run(
                [adb, "-s", serial, "shell", shell_cmd],
                input=finder_py,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=12,
                check=False,
            )
        except subprocess.TimeoutExpired:
            proc = None
        if proc is not None:
            for ln in reversed(proc.stdout.splitlines()):
                ln = ln.strip()
                if ln.startswith("{"):
                    try:
                        found = json.loads(ln)
                        remote_video = str(found.get("video") or "")
                        remote_thumb = str(found.get("thumb") or "")
                        oversize_bytes = int(found.get("oversize_bytes") or 0)
                    except (json.JSONDecodeError, ValueError, TypeError):
                        pass
                    break
        if remote_video or oversize_bytes > 0:
            break
        # 若已命中缩略图且第 2 轮仍无原视频，说明大概率是未点播小视频，提前结束重试
        if remote_thumb and attempt >= 1:
            break
        if attempt < 2:
            time.sleep(0.8)

    key_seed = video_file or video_thumb
    safe_stem = Path(key_seed).stem.lower()
    if not re.fullmatch(r"[a-z0-9_-]{6,64}", safe_stem):
        safe_stem = "vid_" + hashlib.md5(key_seed.encode("utf-8")).hexdigest()[:12]
    safe_msg = re.sub(r"[^a-zA-Z0-9_-]+", "", str(msg_id or ""))[-12:]
    file_base = f"{safe_stem}_{safe_msg}" if safe_msg else safe_stem

    local_video: Path | None = None
    local_thumb: Path | None = None
    if remote_video:
        v_ext = Path(remote_video).suffix.lower() or ".mp4"
        local_video = _pull_remote_file(
            adb,
            serial,
            remote_video,
            dest_dir / f"{file_base}{v_ext}",
            f"vid_{file_base}{v_ext}",
            timeout_sec=60,
            max_bytes=max_video_bytes,
        )
    if remote_thumb:
        t_ext = Path(remote_thumb).suffix.lower() or ".png"
        local_thumb = _pull_remote_file(
            adb,
            serial,
            remote_thumb,
            dest_dir / f"{file_base}_thumb{t_ext}",
            f"vthumb_{file_base}{t_ext}",
            timeout_sec=15,
            max_bytes=20 * 1024 * 1024,
        )
    return {
        "video_path": local_video,
        "thumb_path": local_thumb,
        "oversize_bytes": oversize_bytes,
    }


def read_window_mumu(limit: int = 80) -> list[dict]:
    # 优先走容器内守护进程内存缓存（~5ms，无 adb/su/chroot 开销）
    data = _daemon_get_json(f"/messages?limit={int(limit)}", timeout=5.0)
    if data and isinstance(data.get("messages"), list):
        return _normalize_raw_events(data["messages"])

    adb, serial = discover_adb_target()

    shell_cmd = (
        f"su -c 'chroot {UBUNTU_ROOTFS} /usr/bin/env PATH=/usr/bin:/bin HOME=/root LANG=C.UTF-8 "
        f"/bin/sh -c \"sh /root/qqdb.sh {int(limit)}\"'"
    )
    try:
        proc = subprocess.run(
            [adb, "-s", serial, "shell", shell_cmd],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        proc = subprocess.CompletedProcess(args=[], returncode=124, stdout="", stderr="adb qqdb.sh timeout")
    if proc.returncode != 0 and not proc.stdout.strip():
        # 仅在断连时重探测并重连一次，避免轮询反复拉起 MuMuManager 与 adb connect
        adb, serial = discover_adb_target(force_refresh=True)
        ensure_adb_connected(adb, serial)
        try:
            proc = subprocess.run(
                [adb, "-s", serial, "shell", shell_cmd],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"mumu qqdb.sh timeout after reconnect: {exc}") from exc
        if proc.returncode != 0 and not proc.stdout.strip():
            raise RuntimeError(f"mumu qqdb.sh failed ({proc.returncode}): {proc.stderr.strip()[:200]}")

    raw_list: list[dict] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            raw_list.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return _normalize_raw_events(raw_list)
