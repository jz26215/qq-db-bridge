#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
独立子进程语音合成器（由 D:\AgentTools\index-tts\.venv\Scripts\python.exe 执行）：
- 按需加载 IndexTTS-2.5 (BF16, QwenEmo OFF) -> 合成 -> 进程退出立即归还 100% 显存；
- 使用定型的双参考母带（spk_base.wav + emo_tsun.wav / emo_gentle.wav）。
"""

from __future__ import annotations

import argparse
import os
import sys


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--text", required=True)
    parser.add_argument("--spk", required=True)
    parser.add_argument("--emo", required=True)
    parser.add_argument("--alpha", type=float, default=0.65)
    parser.add_argument("--out", required=True)
    parser.add_argument("--indextts-dir", default=r"D:\AgentTools\index-tts")
    args = parser.parse_args()

    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(k, None)
    os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"

    os.chdir(args.indextts_dir)
    if args.indextts_dir not in sys.path:
        sys.path.insert(0, args.indextts_dir)

    from indextts.infer_v2_5 import IndexTTS2

    tts = IndexTTS2(
        cfg_path="checkpoints/config.yaml",
        model_dir="checkpoints",
        use_bf16=True,
        device="cuda:0",
        use_cuda_kernel=False,
        use_qwen_emo=False,
    )
    tts.infer(
        spk_audio_prompt=args.spk,
        text=args.text,
        output_path=args.out,
        lang="zh",
        emo_audio_prompt=args.emo,
        emo_alpha=float(args.alpha),
        verbose=False,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
