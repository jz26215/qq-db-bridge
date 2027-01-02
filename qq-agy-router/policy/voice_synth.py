#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一层助手本地语音合成模块（policy/voice_synth.py）：
- 复用 D:\\AgentTools\\index-tts (IndexTTS-2.5 BF16) 按需子进程合成，用完立刻释放 100% 显存；
- 使用定型的双参考母带（assets/catgirl_voice/spk_base.wav + emo_tsun.wav / emo_gentle.wav）；
- 自动清洗文本中的 URL/Markdown/颜文字，并经 F 档零炸麦母带滤镜转轻量 128k MP3（便于 QQ 秒播）。
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from pathlib import Path

from core.agy_runner import STATE_DIR

ROUTER_ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = ROUTER_ROOT / "assets" / "catgirl_voice"
WORKER_SCRIPT = ROUTER_ROOT / "scripts" / "catgirl_tts_worker.py"
VOICE_OUT_DIR = STATE_DIR / "voice_out"

INDEXTTS_DIR = Path(os.environ.get("INDEXTTS_DIR", r"D:\AgentTools\index-tts"))
INDEXTTS_PY = INDEXTTS_DIR / ".venv" / "Scripts" / "python.exe"

_VOICE_LOCK = threading.Lock()
_MAX_VOICE_CHARS = 160
_MAX_KEEP_FILES = 20

# F 档零炸麦纯净母带滤镜（留 5dB 余量 + 轻微鼻音/毛刺柔化 + 柔和动态平衡，严控峰值 <= -2dB）
_MASTER_FILTER = (
    "aresample=24000,volume=-5dB,highpass=f=70,"
    "equalizer=f=900:t=q:w=1.5:g=-1.5,"
    "equalizer=f=2800:t=q:w=1.4:g=-2.0,"
    "equalizer=f=6500:t=q:w=1.4:g=-1.5,"
    "dynaudnorm=f=150:g=15:p=0.78:m=3.0"
)

_URL_RE = re.compile(r"https?://\S+", flags=re.IGNORECASE)
_KAOMOJI_RE = re.compile(r"\([=^・･ω▽∀｀´><*｡ﾟoO0T_\-\s\\/|~～]{2,}\)")
_MD_RE = re.compile(r"[`*_#>~]+")


def clean_text_for_tts(raw_text: str, max_chars: int = _MAX_VOICE_CHARS) -> str:
    """清洗待朗读文本：剥离 URL、Markdown 符号、颜文字与多余换行，控制合理长度。"""
    s = str(raw_text or "").strip()
    s = _URL_RE.sub("", s)
    s = _KAOMOJI_RE.sub("", s)
    s = _MD_RE.sub("", s)
    s = re.sub(r"[\r\n]+", "，", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" ，,。")
    if len(s) > max_chars:
        s = s[:max_chars].rstrip("，,、 ") + "。"
    return s


def _cleanup_old_outputs() -> None:
    try:
        files = sorted(VOICE_OUT_DIR.glob("catgirl_*.mp3"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[_MAX_KEEP_FILES:]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def synthesize_catgirl_voice(
    text: str,
    *,
    mood: str = "tsun",
    timeout_sec: int = 120,
) -> tuple[bool, str]:
    """
    合成一层助手语音 MP3，返回 (ok, mp3_path_or_error_msg)。
    mood: "tsun"（傲娇/俏皮，默认）或 "gentle"（温柔/安慰/撒娇）。
    """
    clean = clean_text_for_tts(text)
    if not clean or len(clean) < 2:
        return False, "没有可朗读的有效文字内容"

    if not INDEXTTS_PY.exists():
        return False, f"未找到 IndexTTS 虚拟环境: {INDEXTTS_PY}"
    spk_wav = ASSETS_DIR / "spk_base.wav"
    if not spk_wav.exists():
        return False, f"未找到一层助手音色母带: {spk_wav}"

    is_gentle = str(mood or "").strip().lower() in ("gentle", "soft", "温柔", "安慰", "撒娇")
    emo_wav = ASSETS_DIR / ("emo_gentle.wav" if is_gentle else "emo_tsun.wav")
    if not emo_wav.exists():
        emo_wav = spk_wav
    emo_alpha = 0.50 if is_gentle else 0.65

    VOICE_OUT_DIR.mkdir(parents=True, exist_ok=True)
    ts_tag = time.strftime("%Y%m%d_%H%M%S")
    raw_wav = VOICE_OUT_DIR / f"_tmp_{ts_tag}.wav"
    out_mp3 = VOICE_OUT_DIR / f"catgirl_{ts_tag}.mp3"

    run_kwargs: dict = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    with _VOICE_LOCK:
        try:
            cmd = [
                str(INDEXTTS_PY),
                str(WORKER_SCRIPT),
                "--text",
                clean,
                "--spk",
                str(spk_wav),
                "--emo",
                str(emo_wav),
                "--alpha",
                str(emo_alpha),
                "--out",
                str(raw_wav),
                "--indextts-dir",
                str(INDEXTTS_DIR),
            ]
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, timeout=max(30, int(timeout_sec)), **run_kwargs)
            if proc.returncode != 0 or not raw_wav.exists():
                err = (proc.stderr or proc.stdout or "").strip()[-240:]
                return False, f"语音合成失败 (code={proc.returncode}): {err}"

            # F 档零炸麦母带滤镜 + 128kbps MP3 封装
            ff_cmd = [
                "ffmpeg",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(raw_wav),
                "-af",
                _MASTER_FILTER,
                "-codec:a",
                "libmp3lame",
                "-b:a",
                "128k",
                str(out_mp3),
            ]
            ff_proc = subprocess.run(ff_cmd, stdin=subprocess.DEVNULL, timeout=30, **run_kwargs)
            if ff_proc.returncode != 0 or not out_mp3.exists():
                err = (ff_proc.stderr or "").strip()[-200:]
                return False, f"音频转码 MP3 失败: {err}"

            _cleanup_old_outputs()
            return True, str(out_mp3)
        except subprocess.TimeoutExpired:
            return False, f"语音合成超时（>{timeout_sec}s）"
        except Exception as exc:
            return False, f"语音合成异常: {exc}"
        finally:
            try:
                if raw_wav.exists():
                    raw_wav.unlink()
            except OSError:
                pass
