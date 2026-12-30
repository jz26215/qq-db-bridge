#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
在线视频 & 本地视频多模态消化工具（字幕 + B站弹幕高能点 + 关键帧拼图 + 片段精准截取）：
- digest <url> [--frames N] [--clip START END] [--auto-frames]
    抓取 B站 / YouTube 等在线视频元数据、章节、字幕、B站弹幕（含高能时段统计），
    可选下载轻量画质抽关键帧拼成带时间戳的 storyboard.jpg，或精准截取指定时间段 mp4。
- frames <local_video_path> [--frames N] [--out path]
    对本地视频（如 QQ 收到的 mp4）均匀抽帧并拼成带时间戳水印的 storyboard.jpg。
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Any

try:
    from PIL import Image, ImageDraw  # type: ignore
except ImportError:
    Image = None  # type: ignore
    ImageDraw = None  # type: ignore

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.agy_runner import VIDEO_URL_DOMAINS as ALLOWED_VIDEO_DOMAINS
from core.proc_utils import run_proc_with_tree_kill

CACHE_ROOT = BASE_DIR / "state" / "video_cache"
SHORT_VIDEO_DOMAINS = ("b23.tv", "bili2233.cn", "v.douyin.com", "youtu.be")
MAX_CLIP_DURATION_SEC = 180.0
MAX_DANMAKU_XML_BYTES = 15 * 1024 * 1024

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def find_bin(name: str) -> str | None:
    """定位 yt-dlp / ffmpeg / ffprobe，兼容刚通过 pip/winget 安装但尚未刷新 PATH 的进程。"""
    found = shutil.which(name)
    if found:
        return found

    exe = f"{name}.exe" if os.name == "nt" and not name.lower().endswith(".exe") else name
    candidates: list[Path] = [
        Path(sys.executable).resolve().parent / "Scripts" / exe,
        Path(sys.executable).resolve().parent / exe,
    ]
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidates.append(Path(local_app) / "Microsoft" / "WinGet" / "Links" / exe)
        winget_pkgs = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
        if winget_pkgs.exists() and name.lower() in ("ffmpeg", "ffprobe"):
            for hit in glob.glob(str(winget_pkgs / "*FFmpeg*" / "**" / "bin" / exe), recursive=True):
                candidates.append(Path(hit))
    for p in candidates:
        if p.exists():
            return str(p)
    return None


def fmt_ts(sec: float) -> str:
    sec_i = max(0, int(round(sec)))
    h, rem = divmod(sec_i, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or isinstance(val, bool):
            return default
        s = str(val).strip()
        if not s or s.upper() == "N/A":
            return default
        f = float(s)
        return f if f == f else default  # exclude NaN
    except (ValueError, TypeError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or isinstance(val, bool):
            return default
        s = str(val).strip()
        if not s or s.upper() == "N/A":
            return default
        return int(float(s))
    except (ValueError, TypeError):
        return default


def _parse_ts_to_sec(ts_str: str) -> float | None:
    s = (ts_str or "").strip()
    if not re.fullmatch(r"\d{1,4}(:\d{2}){0,2}(\.\d{1,3})?", s):
        return None
    parts = s.split(":")
    try:
        if len(parts) == 1:
            return float(parts[0])
        if len(parts) == 2:
            m, sec = int(parts[0]), float(parts[1])
            if sec >= 60:
                return None
            return m * 60 + sec
        if len(parts) == 3:
            h, m, sec = int(parts[0]), int(parts[1]), float(parts[2])
            if m >= 60 or sec >= 60:
                return None
            return h * 3600 + m * 60 + sec
    except ValueError:
        return None
    return None


def _host_matches_domains(host: str, domains: tuple[str, ...]) -> bool:
    h = (host or "").lower().strip(".")
    return any(h == dom or h.endswith("." + dom) for dom in domains)


def _check_public_host(host: str) -> None:
    h = (host or "").lower().strip(".")
    if not h or h in ("localhost", "localhost.localdomain") or h.endswith((".local", ".internal", ".lan")):
        raise ValueError(f"禁止访问本机/内网地址: {host!r}")
    # 先拦截字面量 IP（含标准 IPv4/IPv6）
    try:
        ip_lit = ipaddress.ip_address(h)
        if (
            ip_lit.is_private
            or ip_lit.is_loopback
            or ip_lit.is_link_local
            or ip_lit.is_reserved
            or ip_lit.is_multicast
            or ip_lit.is_unspecified
        ):
            raise ValueError(f"禁止访问私网/回环 IP: {host!r}")
    except ValueError as exc:
        if "禁止访问" in str(exc):
            raise
    # 统一通过 DNS/系统解析校验全部目标 IP（可拦截十进制/十六进制 IP 与 DNS 重绑定内网域名）
    try:
        infos = socket.getaddrinfo(h, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"无法解析目标主机: {host!r} ({exc})") from exc
    if not infos:
        raise ValueError(f"目标主机无有效解析记录: {host!r}")
    for info in infos:
        ip_str = info[4][0]
        # 去掉 IPv6 scope id（如 fe80::1%12）
        if "%" in ip_str:
            ip_str = ip_str.split("%", 1)[0]
        ip = ipaddress.ip_address(ip_str)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise ValueError(f"目标主机 {host!r} 解析到私网/回环 IP: {ip_str}")


def _resolve_safe_redirect(url: str, max_hops: int = 5) -> str:
    """安全跟随短链重定向，每一跳都校验公网 IP，防止 302 跳转至本机/内网服务。"""
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    cur = url
    for _ in range(max_hops):
        parsed = urllib.parse.urlparse(cur)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"重定向目标协议非法: {cur!r}")
        _check_public_host(parsed.hostname or "")
        req = urllib.request.Request(cur, method="HEAD", headers={"User-Agent": USER_AGENT})
        try:
            with opener.open(req, timeout=8) as resp:
                loc = resp.headers.get("Location")
                if not loc:
                    return cur
                cur = urllib.parse.urljoin(cur, loc.strip())
        except urllib.error.HTTPError as err:
            if err.code in (301, 302, 303, 307, 308):
                loc = err.headers.get("Location")
                if not loc:
                    return cur
                cur = urllib.parse.urljoin(cur, loc.strip())
                continue
            return cur
        except Exception:
            return cur
    return cur


def _validate_http_url(url: str, require_video_domain: bool = True) -> str:
    u = (url or "").strip()
    parsed = urllib.parse.urlparse(u)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"仅支持 http/https 链接: {u!r}")
    host = (parsed.hostname or "").lower().strip(".")
    if require_video_domain and not _host_matches_domains(host, ALLOWED_VIDEO_DOMAINS):
        raise ValueError(f"仅支持受信任的视频站点域名: {host!r}")
    _check_public_host(host)

    # 短链先安全解析落地 URL，防止 302 跳转内网或非视频域
    if _host_matches_domains(host, SHORT_VIDEO_DOMAINS):
        resolved = _resolve_safe_redirect(u)
        r_parsed = urllib.parse.urlparse(resolved)
        if r_parsed.scheme not in ("http", "https") or not r_parsed.netloc:
            raise ValueError(f"短链落地协议非法: {resolved!r}")
        r_host = (r_parsed.hostname or "").lower().strip(".")
        _check_public_host(r_host)
        if require_video_domain and not _host_matches_domains(r_host, ALLOWED_VIDEO_DOMAINS):
            raise ValueError(f"短链落地域名不在允许的视频白名单内: {r_host!r}")
        return resolved
    return u


def _run_cmd(cmd: list[str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    rc, out, err, timed_out = run_proc_with_tree_kill(cmd, timeout_sec=timeout)
    if timed_out:
        return subprocess.CompletedProcess(cmd, 124, "", f"command timed out after {timeout}s")
    return subprocess.CompletedProcess(cmd, rc, out, err)


def cleanup_cache_dir(
    root: Path,
    max_age_days: int = 7,
    max_total_bytes: int = 2 * 1024 * 1024 * 1024,
    keep_path: Path | None = None,
) -> None:
    """按 TTL 与容量上限自动淘汰旧缓存，防止 video_cache / inbox_media 无限增长。"""
    if not root.exists():
        return
    try:
        now = time.time()
        cutoff = now - max_age_days * 86400
        keep_resolved = keep_path.resolve() if keep_path else None
        entries: list[tuple[float, int, Path]] = []
        for child in root.iterdir():
            try:
                if keep_resolved and child.resolve() == keep_resolved:
                    continue
                if child.is_dir():
                    sz = 0
                    latest_m = child.stat().st_mtime
                    for f in child.rglob("*"):
                        if f.is_file():
                            st = f.stat()
                            sz += st.st_size
                            if st.st_mtime > latest_m:
                                latest_m = st.st_mtime
                    entries.append((latest_m, sz, child))
                elif child.is_file():
                    st = child.stat()
                    entries.append((st.st_mtime, st.st_size, child))
            except OSError:
                continue

        # 先删过期项
        survivors: list[tuple[float, int, Path]] = []
        for mtime, sz, path in entries:
            if mtime < cutoff:
                try:
                    if path.is_dir():
                        shutil.rmtree(path, ignore_errors=True)
                    else:
                        path.unlink(missing_ok=True)
                except OSError:
                    pass
            else:
                survivors.append((mtime, sz, path))

        # 再按总容量 LRU 淘汰最旧项
        total_sz = sum(sz for _, sz, _ in survivors)
        if total_sz > max_total_bytes:
            survivors.sort(key=lambda x: x[0])
            for _, sz, path in survivors:
                if total_sz <= max_total_bytes:
                    break
                try:
                    if path.is_dir():
                        shutil.rmtree(path, ignore_errors=True)
                    else:
                        path.unlink(missing_ok=True)
                    total_sz -= sz
                except OSError:
                    pass
    except Exception:
        pass


def probe_video_info(video_path: Path) -> dict[str, Any]:
    ffprobe = find_bin("ffprobe")
    if not ffprobe or not video_path.exists():
        return {}
    proc = _run_cmd(
        [
            ffprobe,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(video_path),
        ],
        timeout=20,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return {}
    try:
        data = json.loads(proc.stdout)
        fmt = data.get("format") or {}
        duration = _safe_float(fmt.get("duration"), 0.0)
        width = height = 0
        for st in data.get("streams") or []:
            if st.get("codec_type") == "video":
                width = _safe_int(st.get("width"), 0)
                height = _safe_int(st.get("height"), 0)
                if duration <= 0.0:
                    duration = _safe_float(st.get("duration"), 0.0)
                break
        return {
            "duration": duration,
            "width": width,
            "height": height,
            "size_bytes": _safe_int(fmt.get("size"), video_path.stat().st_size),
        }
    except Exception:
        return {}


def extract_storyboard(
    video_path: Path,
    out_path: Path,
    max_frames: int = 8,
    timestamps: list[float] | None = None,
    fallback_duration: float = 0.0,
) -> Path | None:
    """使用 ffmpeg 抽帧并用 Pillow 拼成带时间戳水印的联系表拼图。"""
    ffmpeg = find_bin("ffmpeg")
    if not ffmpeg or Image is None or not video_path.exists():
        return None

    info = probe_video_info(video_path)
    duration = _safe_float(info.get("duration"), 0.0)
    if duration <= 0.0 and fallback_duration > 0.0:
        duration = float(fallback_duration)
    max_frames = max(1, min(int(max_frames), 16))

    if timestamps:
        max_ts = max(0.0, duration - 0.5) if duration > 0.5 else None
        clamped = [
            min(max_ts, max(0.0, float(t))) if max_ts is not None else max(0.0, float(t))
            for t in timestamps
        ]
        sample_ts = sorted({round(t, 2) for t in clamped})[:max_frames]
    elif duration > 1.5:
        start_t = duration * 0.04
        end_t = duration * 0.96
        if max_frames == 1:
            sample_ts = [duration * 0.5]
        else:
            step = (end_t - start_t) / (max_frames - 1)
            sample_ts = [start_t + i * step for i in range(max_frames)]
    else:
        sample_ts = [0.0]

    frames: list[tuple[float, Any]] = []
    with tempfile.TemporaryDirectory(prefix="vframes_") as tmp:
        tmp_dir = Path(tmp)
        for idx, ts in enumerate(sample_ts):
            frame_file = tmp_dir / f"f_{idx:02d}.jpg"
            proc = _run_cmd(
                [
                    ffmpeg,
                    "-y",
                    "-ss",
                    f"{ts:.2f}",
                    "-i",
                    str(video_path.resolve()),
                    "-frames:v",
                    "1",
                    "-q:v",
                    "3",
                    str(frame_file),
                ],
                timeout=30,
            )
            if proc.returncode == 0 and frame_file.exists() and frame_file.stat().st_size > 0:
                try:
                    with Image.open(frame_file) as im:
                        rgb = im.convert("RGB")
                        rgb.thumbnail((480, 360))
                        frames.append((ts, rgb.copy()))
                except Exception:
                    pass

    if not frames:
        return None

    cols = 2 if len(frames) <= 4 else 4 if len(frames) >= 8 else 3
    rows = (len(frames) + cols - 1) // cols
    cell_w = max(im.width for _, im in frames)
    cell_h = max(im.height for _, im in frames)
    pad = 8
    canvas = Image.new("RGB", (cols * cell_w + (cols + 1) * pad, rows * cell_h + (rows + 1) * pad), (24, 24, 28))
    draw = ImageDraw.Draw(canvas) if ImageDraw is not None else None

    for idx, (ts, im) in enumerate(frames):
        r, c = divmod(idx, cols)
        px = pad + c * (cell_w + pad)
        py = pad + r * (cell_h + pad)
        ox = px + (cell_w - im.width) // 2
        oy = py + (cell_h - im.height) // 2
        canvas.paste(im, (ox, oy))
        if draw is not None:
            label = f"#{idx + 1} {fmt_ts(ts)}"
            box_w = 10 + len(label) * 7
            draw.rectangle([px + 4, py + 4, px + 4 + box_w, py + 24], fill=(0, 0, 0))
            draw.text((px + 9, py + 8), label, fill=(255, 255, 255))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="JPEG", quality=88)
    return out_path


def _parse_vtt_or_srt(path: Path) -> list[tuple[float, str]]:
    """解析 VTT / SRT 字幕并去除重复滚动行，返回 [(start_sec, text), ...]。"""
    raw = path.read_text(encoding="utf-8", errors="replace")
    lines = raw.splitlines()
    entries: list[tuple[float, str]] = []
    time_re = re.compile(
        r"(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d+):)?(\d{2}):(\d{2})[.,](\d{3})"
    )
    cur_start: float | None = None
    cur_buf: list[str] = []

    def _flush() -> None:
        nonlocal cur_start, cur_buf
        if cur_start is not None and cur_buf:
            text = " ".join(cur_buf)
            # 仅清理已知 VTT/SRT 标签与内联时间戳，避免误删编程教学字幕中的 < / > 比较符号
            text = re.sub(
                r"</?(?:c|i|b|u|v|ruby|rt|lang|font)(?:[\s.>][^>]*)?>|<\d{2}:\d{2}:\d{2}\.\d{3}>",
                "",
                text,
                flags=re.IGNORECASE,
            )
            text = re.sub(r"\s+", " ", text).strip()
            if text:
                if not entries or entries[-1][1] != text:
                    # 去掉 YouTube 自动字幕中“上一句完整前缀 + 新词”的滚动冗余（限定 5 秒内）
                    if (
                        entries
                        and (cur_start - entries[-1][0]) <= 5.0
                        and text.startswith(entries[-1][1])
                        and len(text) > len(entries[-1][1])
                    ):
                        entries[-1] = (entries[-1][0], text)
                    else:
                        entries.append((cur_start, text))
        cur_start = None
        cur_buf = []

    for ln in lines:
        s = ln.strip()
        m = time_re.search(s)
        if m:
            _flush()
            h = int(m.group(1) or 0)
            mi = int(m.group(2))
            se = int(m.group(3))
            ms = int(m.group(4))
            cur_start = h * 3600 + mi * 60 + se + ms / 1000.0
            continue
        if not s:
            _flush()
            continue
        if s.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")) or (cur_start is None and s.isdigit()):
            continue
        if cur_start is not None:
            cur_buf.append(s)
    _flush()
    return entries


def _format_transcript(entries: list[tuple[float, str]], bucket_sec: int = 20) -> str:
    if not entries:
        return ""
    blocks: list[str] = []
    cur_bucket_start = entries[0][0]
    cur_texts: list[str] = []
    for ts, txt in entries:
        if ts - cur_bucket_start >= bucket_sec and cur_texts:
            blocks.append(f"[{fmt_ts(cur_bucket_start)}] {' '.join(cur_texts)}")
            cur_bucket_start = ts
            cur_texts = [txt]
        else:
            cur_texts.append(txt)
    if cur_texts:
        blocks.append(f"[{fmt_ts(cur_bucket_start)}] {' '.join(cur_texts)}")
    return "\n".join(blocks)


def _fetch_bilibili_danmaku_xml(url: str, meta: dict[str, Any], sub_dir: Path) -> bytes | None:
    """优先使用 yt-dlp 下载的 danmaku.xml，否则通过 B站公开接口按 cid 拉取。"""
    for f in sub_dir.glob("*danmaku*.xml"):
        if f.exists():
            try:
                sz = f.stat().st_size
                if 0 < sz <= MAX_DANMAKU_XML_BYTES:
                    return f.read_bytes()
            except OSError:
                continue

    host = (urllib.parse.urlparse(url).hostname or "").lower().strip(".")
    if not _host_matches_domains(host, ("bilibili.com", "b23.tv", "bili2233.cn")):
        return None

    cid = None
    # 尝试从 yt-dlp 元数据中找 bvid，并兼容分 P 参数 (?p=N)
    bvid = None
    for cand in (url, meta.get("webpage_url") or "", str(meta.get("id") or "")):
        m = re.search(r"(BV[0-9A-Za-z]{10})", cand)
        if m:
            bvid = m.group(1)
            break

    page_num = 1
    # 优先从原始 url 提取 ?p=，其次 meta.webpage_url，最后兜底 meta.id (_pN) / playlist_index
    for cand_url in (url, str(meta.get("webpage_url") or "")):
        if not cand_url:
            continue
        try:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(cand_url).query)
            if qs.get("p") and qs["p"][0].isdigit():
                page_num = max(1, int(qs["p"][0]))
                break
        except Exception:
            continue
    if page_num == 1:
        m_p = re.search(r"_p(\d+)\b", str(meta.get("id") or ""))
        if m_p:
            page_num = max(1, int(m_p.group(1)))
        elif isinstance(meta.get("playlist_index"), int) and meta["playlist_index"] > 1:
            page_num = int(meta["playlist_index"])

    if bvid:
        try:
            req = urllib.request.Request(
                f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}",
                headers={"User-Agent": USER_AGENT, "Referer": "https://www.bilibili.com/"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                j = json.loads(resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace"))
            data = j.get("data") or {}
            pages = data.get("pages") or []
            if page_num > 1 and isinstance(pages, list) and page_num <= len(pages):
                cid = pages[page_num - 1].get("cid")
            if not cid:
                cid = data.get("cid")
        except Exception:
            cid = None

    try:
        cid_int = int(cid) if cid is not None else 0
    except (ValueError, TypeError):
        cid_int = 0
    if cid_int <= 0:
        return None

    try:
        req = urllib.request.Request(
            f"https://comment.bilibili.com/{cid_int}.xml",
            headers={"User-Agent": USER_AGENT, "Referer": "https://www.bilibili.com/"},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            raw = resp.read(10 * 1024 * 1024)
        if raw.startswith(b"<?xml") or b"<i>" in raw[:128]:
            return raw
        for wbits in (zlib.MAX_WBITS | 32, -zlib.MAX_WBITS, zlib.MAX_WBITS):
            try:
                return zlib.decompressobj(wbits).decompress(raw, 20 * 1024 * 1024)
            except Exception:
                continue
        return raw
    except Exception:
        return None


def parse_danmaku_xml(xml_bytes: bytes, duration: float = 0.0) -> dict[str, Any]:
    """解析 B站弹幕 XML，统计高能时段并提炼去重代表弹幕。"""
    if not xml_bytes or len(xml_bytes) > 20 * 1024 * 1024:
        return {"total": 0, "hotspots": [], "samples": []}
    upper_bytes = xml_bytes.upper()
    if b"<!DOCTYPE" in upper_bytes or b"<!ENTITY" in upper_bytes:
        return {"total": 0, "hotspots": [], "samples": []}
    try:
        root = ET.fromstring(xml_bytes.decode("utf-8", errors="replace"))
    except Exception:
        return {"total": 0, "hotspots": [], "samples": []}

    items: list[tuple[float, str]] = []
    for d in root.findall("d"):
        p_attr = d.attrib.get("p", "")
        txt = (d.text or "").strip()
        if not txt or not p_attr:
            continue
        try:
            sec = float(p_attr.split(",")[0])
        except ValueError:
            continue
        items.append((sec, txt))

    if not items:
        return {"total": 0, "hotspots": [], "samples": []}

    items.sort(key=lambda x: x[0])
    max_sec = max(duration, items[-1][0], 1.0)
    bucket_sec = 15 if max_sec <= 600 else 30

    buckets: dict[int, list[str]] = {}
    for sec, txt in items:
        b = int(sec // bucket_sec)
        buckets.setdefault(b, []).append(txt)

    # 选出弹幕密度最高的 Top 5 高能时段
    ranked = sorted(buckets.items(), key=lambda kv: len(kv[1]), reverse=True)[:5]
    hotspots: list[dict[str, Any]] = []
    for b_idx, txts in sorted(ranked, key=lambda kv: kv[0]):
        start_s = b_idx * bucket_sec
        end_s = start_s + bucket_sec
        # 去重挑 5 条有信息量的代表弹幕
        uniq: list[str] = []
        seen: set[str] = set()
        for t in txts:
            norm = re.sub(r"\s+", "", t).lower()
            if norm not in seen and len(t) >= 2:
                seen.add(norm)
                uniq.append(t)
            if len(uniq) >= 5:
                break
        hotspots.append(
            {
                "start_sec": start_s,
                "range": f"{fmt_ts(start_s)}-{fmt_ts(end_s)}",
                "count": len(txts),
                "top_comments": uniq,
            }
        )

    # 按时间均匀采样去重精选弹幕（上限 160 条，避免刷屏撑爆上下文）
    dedup: list[tuple[float, str]] = []
    last_norm = ""
    for sec, txt in items:
        norm = re.sub(r"[^\w\u4e00-\u9fff]+", "", txt).lower()
        if not norm or norm == last_norm:
            continue
        last_norm = norm
        dedup.append((sec, txt))

    max_samples = 160
    if len(dedup) > max_samples:
        step = len(dedup) / max_samples
        sampled = [dedup[int(i * step)] for i in range(max_samples)]
    else:
        sampled = dedup

    return {
        "total": len(items),
        "hotspots": hotspots,
        "samples": [f"[{fmt_ts(s)}] {t}" for s, t in sampled],
    }


def digest_online_video(
    url: str,
    frames: int = 0,
    auto_frames: bool = True,
    clip: tuple[str, str] | None = None,
) -> dict[str, Any]:
    url = _validate_http_url(url)
    yt_dlp = find_bin("yt-dlp")
    if not yt_dlp:
        return {"ok": False, "error": "未找到 yt-dlp，请先执行 pip install -U yt-dlp"}

    url_hash = hashlib.md5(url.encode("utf-8")).hexdigest()[:12]
    out_dir = CACHE_ROOT / url_hash
    out_dir.mkdir(parents=True, exist_ok=True)
    cleanup_cache_dir(CACHE_ROOT, keep_path=out_dir)

    # 1) 拉取元数据（不下载视频）
    meta_proc = _run_cmd(
        [yt_dlp, "--dump-single-json", "--no-playlist", "--no-warnings", url],
        timeout=60,
    )
    meta: dict[str, Any] = {}
    if meta_proc.returncode == 0 and meta_proc.stdout.strip():
        try:
            meta = json.loads(meta_proc.stdout)
        except json.JSONDecodeError:
            meta = {}

    title = str(meta.get("title") or "")
    uploader = str(meta.get("uploader") or meta.get("channel") or "")
    duration = _safe_float(meta.get("duration"), 0.0)
    description = str(meta.get("description") or "").strip()
    chapters = [
        {"start": fmt_ts(_safe_float(c.get("start_time"), 0.0)), "title": str(c.get("title") or "")}
        for c in (meta.get("chapters") or [])
        if isinstance(c, dict)
    ]

    # 2) 下载字幕与 B站弹幕（纯文本，极快）
    sub_dir = out_dir / "subs"
    sub_dir.mkdir(exist_ok=True)
    _run_cmd(
        [
            yt_dlp,
            "--skip-download",
            "--no-playlist",
            "--no-warnings",
            "--write-subs",
            "--write-auto-subs",
            "--sub-langs",
            "zh-Hans,zh-CN,zh-Hant,zh,ai-zh,danmaku,en",
            "--sub-format",
            "vtt/srt/best",
            "-o",
            str(sub_dir / "sub.%(ext)s"),
            url,
        ],
        timeout=60,
    )

    # 优先选中文人工字幕 > 中文自动字幕 > 英文字幕
    sub_files = sorted(
        [p for p in sub_dir.iterdir() if p.is_file() and p.suffix.lower() in (".vtt", ".srt")],
        key=lambda p: (
            0 if any(k in p.name.lower() for k in ("zh-hans", "zh-cn", ".zh.", "zh-hant")) else
            1 if "ai-zh" in p.name.lower() else 2,
            p.name,
        ),
    )
    transcript_text = ""
    transcript_path: Path | None = None
    if sub_files:
        entries = _parse_vtt_or_srt(sub_files[0])
        transcript_text = _format_transcript(entries)
        if transcript_text:
            transcript_path = out_dir / "transcript.txt"
            transcript_path.write_text(transcript_text, encoding="utf-8")

    # 3) 解析 B站弹幕
    danmaku_info: dict[str, Any] = {"total": 0, "hotspots": [], "samples": []}
    danmaku_path: Path | None = None
    dm_xml = _fetch_bilibili_danmaku_xml(url, meta, sub_dir)
    if dm_xml:
        danmaku_info = parse_danmaku_xml(dm_xml, duration=duration)
        if danmaku_info["samples"]:
            danmaku_path = out_dir / "danmaku.txt"
            danmaku_path.write_text("\n".join(danmaku_info["samples"]), encoding="utf-8")

    # 4) 按需抽帧（显式要求 --frames N，或无字幕且开启 --auto-frames 时默认抽 8 帧）
    need_frames = frames if frames > 0 else (8 if (auto_frames and not transcript_text) else 0)
    storyboard_path: Path | None = None
    storyboard_error = ""
    ffmpeg = find_bin("ffmpeg")
    if need_frames > 0 and ffmpeg:
        existing_previews = [
            p for p in out_dir.glob("preview_low.*")
            if p.is_file() and not p.name.endswith(".part") and p.stat().st_size > 0
        ]
        low_video = existing_previews[0] if existing_previews else None
        if low_video is None:
            # 抽帧只需要视频轨：兼容 B站/YouTube DASH 分离流（bv*）与单轨流（b）
            dl_cmd = [
                yt_dlp,
                "--no-playlist",
                "--no-warnings",
                "--max-filesize",
                "150M",
                "-f",
                "bv*[height<=480][ext=mp4]/bv*[height<=480]/worstvideo/b[height<=480]/worst",
                "-o",
                str(out_dir / "preview_low.%(ext)s"),
                "--ffmpeg-location",
                str(Path(ffmpeg).parent),
                url,
            ]
            dl_proc = _run_cmd(dl_cmd, timeout=180)
            existing_previews = [
                p for p in out_dir.glob("preview_low.*")
                if p.is_file() and not p.name.endswith(".part") and p.stat().st_size > 0
            ]
            low_video = existing_previews[0] if existing_previews else None
            if low_video is None:
                err_tail = (dl_proc.stderr or dl_proc.stdout or "").strip()
                if "max-filesize" in err_tail.lower() or "larger than max-filesize" in err_tail.lower():
                    storyboard_error = "视频体积超过 150MB 抽帧下载上限，已跳过整轨抽帧（可用 --clip 截取指定片段）"
                else:
                    storyboard_error = (err_tail[-200:] if err_tail else f"轻量预览流下载失败 (code={dl_proc.returncode})")
        if low_video is not None and low_video.exists() and low_video.stat().st_size > 0:
            # 若有高能弹幕点，结合均匀点一起采样
            ts_points: list[float] | None = None
            if danmaku_info["hotspots"] and duration > 10:
                hot_ts = [min(duration - 1.0, float(h["start_sec"]) + 5.0) for h in danmaku_info["hotspots"]]
                remain = max(0, need_frames - len(hot_ts))
                if remain > 0:
                    step = (duration * 0.9) / max(1, remain)
                    uni_ts = [duration * 0.05 + i * step for i in range(remain)]
                    ts_points = sorted(hot_ts + uni_ts)[:need_frames]
                else:
                    ts_points = sorted(hot_ts)[:need_frames]
            storyboard_path = extract_storyboard(
                low_video,
                out_dir / "storyboard.jpg",
                max_frames=need_frames,
                timestamps=ts_points,
                fallback_duration=duration,
            )
            if storyboard_path is None and not storyboard_error:
                storyboard_error = "ffmpeg 抽帧或拼图失败"

    # 5) 按需精准截取片段（供主模型直接 read_file 原生看音视频）
    clip_path: Path | None = None
    clip_error = ""
    if clip and ffmpeg:
        start_s, end_s = clip[0].strip(), clip[1].strip()
        start_sec = _parse_ts_to_sec(start_s)
        end_sec = _parse_ts_to_sec(end_s)
        if start_sec is None or end_sec is None:
            clip_error = f"无效的切片时间格式: start={start_s!r}, end={end_s!r}（请用 MM:SS 或 HH:MM:SS）"
        elif end_sec <= start_sec:
            clip_error = f"切片结束时间必须大于开始时间: start={start_s}, end={end_s}"
        elif (end_sec - start_sec) > MAX_CLIP_DURATION_SEC:
            clip_error = f"单次切片跨度不能超过 {int(MAX_CLIP_DURATION_SEC)} 秒（当前 {int(end_sec - start_sec)} 秒）"
        else:
            safe_tag = re.sub(r"[^0-9A-Za-z_-]+", "_", f"{start_s}_{end_s}")
            target_clip = out_dir / f"clip_{safe_tag}.mp4"
            clip_cmd = [
                yt_dlp,
                "--no-playlist",
                "--no-warnings",
                "--force-overwrites",
                "--download-sections",
                f"*{start_s}-{end_s}",
                "--force-keyframes-at-cuts",
                "-f",
                "bv*[height<=720]+ba/b[height<=720]/b",
                "--merge-output-format",
                "mp4",
                "--ffmpeg-location",
                str(Path(ffmpeg).parent),
                "-o",
                str(target_clip),
                url,
            ]
            clip_proc = _run_cmd(clip_cmd, timeout=180)
            if target_clip.exists() and target_clip.stat().st_size > 0:
                clip_path = target_clip
            else:
                err_tail = (clip_proc.stderr or clip_proc.stdout or "").strip()
                clip_error = err_tail[-200:] if err_tail else f"切片下载失败 (code={clip_proc.returncode})"

    if meta_proc.returncode != 0 and not transcript_text and not danmaku_info["total"] and not storyboard_path and not clip_path:
        err_msg = (meta_proc.stderr or meta_proc.stdout or "无法解析该视频链接").strip()[:240]
        return {"ok": False, "url": url, "error": err_msg}

    # 6) 生成汇总 digest.md，方便模型一次性 read_file
    md_lines = [
        f"# 视频摘要档案：{title or url}",
        f"- **链接**：{url}",
        f"- **作者/UP主**：{uploader or '未知'}",
        f"- **时长**：{fmt_ts(duration) if duration else '未知'}",
        f"- **字幕**：{'已提取 (' + str(len(transcript_text)) + ' 字)' if transcript_text else '无可用字幕'}",
        f"- **弹幕**：{danmaku_info['total']} 条" if danmaku_info["total"] else "- **弹幕**：无",
    ]
    if storyboard_path:
        md_lines.append(f"- **关键帧拼图**：`{storyboard_path}`")
    elif storyboard_error:
        md_lines.append(f"- **关键帧拼图失败原因**：{storyboard_error}")
    if clip_path:
        md_lines.append(f"- **截取片段**：`{clip_path}`")
    elif clip_error:
        md_lines.append(f"- **切片失败原因**：{clip_error}")
    if description:
        md_lines.extend(["", "## 视频简介", description[:1200]])
    if chapters:
        md_lines.extend(["", "## 章节时间轴"])
        for ch in chapters[:30]:
            md_lines.append(f"- `[{ch['start']}]` {ch['title']}")
    if danmaku_info["hotspots"]:
        md_lines.extend(["", "## 高能弹幕时段（Top 5）"])
        for h in danmaku_info["hotspots"]:
            md_lines.append(f"- **`{h['range']}`**（{h['count']} 条弹幕）：{' / '.join(h['top_comments'])}")
    if transcript_text:
        md_lines.extend(["", "## 字幕全文（前 8000 字）", transcript_text[:8000]])
    elif danmaku_info["samples"]:
        md_lines.extend(["", "## 时间线精选弹幕", "\n".join(danmaku_info["samples"][:80])])

    digest_md = out_dir / "digest.md"
    digest_md.write_text("\n".join(md_lines), encoding="utf-8")

    return {
        "ok": True,
        "url": url,
        "title": title,
        "uploader": uploader,
        "duration": duration,
        "duration_str": fmt_ts(duration) if duration else "",
        "has_transcript": bool(transcript_text),
        "transcript_chars": len(transcript_text),
        "transcript_path": str(transcript_path) if transcript_path else "",
        "danmaku_total": danmaku_info["total"],
        "danmaku_hotspots": danmaku_info["hotspots"],
        "danmaku_path": str(danmaku_path) if danmaku_path else "",
        "storyboard_path": str(storyboard_path) if storyboard_path else "",
        "storyboard_error": storyboard_error,
        "clip_path": str(clip_path) if clip_path else "",
        "clip_error": clip_error,
        "digest_md": str(digest_md),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="在线/本地视频多模态消化工具（字幕+弹幕+抽帧+切片）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_dig = sub.add_parser("digest", help="解析在线视频链接（B站/YouTube等）")
    p_dig.add_argument("url", help="视频链接")
    p_dig.add_argument("--frames", type=int, default=0, help="强制抽帧数量（如 8）")
    p_dig.add_argument("--no-auto-frames", action="store_true", help="无字幕时不自动下载抽帧")
    p_dig.add_argument("--clip", nargs=2, metavar=("START", "END"), help="精准截取片段，如 01:20 02:00")

    p_fr = sub.add_parser("frames", help="对本地视频抽取关键帧拼图")
    p_fr.add_argument("video", help="本地视频路径")
    p_fr.add_argument("--frames", type=int, default=8, help="抽帧数量（默认 8）")
    p_fr.add_argument("--out", type=str, default="", help="输出拼图路径")

    args = ap.parse_args()
    if args.cmd == "digest":
        try:
            res = digest_online_video(
                args.url,
                frames=args.frames,
                auto_frames=not args.no_auto_frames,
                clip=tuple(args.clip) if args.clip else None,
            )
        except ValueError as exc:
            res = {"ok": False, "url": args.url, "error": str(exc)}
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "frames":
        vp = Path(args.video)
        if not vp.exists():
            print(json.dumps({"ok": False, "error": f"文件不存在: {vp}"}, ensure_ascii=False))
            return 1
        out_p = Path(args.out) if args.out else vp.with_name(f"{vp.stem}_storyboard.jpg")
        info = probe_video_info(vp)
        sb = extract_storyboard(vp, out_p, max_frames=args.frames)
        res = {
            "ok": sb is not None,
            "video": str(vp),
            "storyboard_path": str(sb) if sb else "",
            "info": info,
        }
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
