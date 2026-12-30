#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
多模态图片预处理（支持动图 GIF / 动图 WebP / APNG）：
- 自动按真实文件头识别（无视 QQ 伪装的 .png 后缀）
- 若为多帧动图（n_frames > 1），均匀抽取 4 帧（开头 → 1/3 → 2/3 → 结尾）拼成 2×2 四宫格静态 PNG
  供模型一次看懂整段动作和笑点；静态图直接原样返回。
"""

from __future__ import annotations

from pathlib import Path

try:
    from PIL import Image, ImageDraw  # type: ignore
except ImportError:
    Image = None  # type: ignore
    ImageDraw = None  # type: ignore


def prepare_media_for_vision(image_path: Path) -> tuple[Path, bool]:
    """
    返回 (供模型读取的图片路径, 是否为动图四宫格)。
    """
    if Image is None or not image_path.exists():
        return image_path, False

    try:
        with Image.open(image_path) as im:
            n_frames = int(getattr(im, "n_frames", 1))
            if n_frames <= 1:
                return image_path, False

            # 均匀抽 4 帧：0, 1/3, 2/3, last
            indices = [
                0,
                max(0, min(n_frames - 1, n_frames // 3)),
                max(0, min(n_frames - 1, (2 * n_frames) // 3)),
                n_frames - 1,
            ]
            frames = []
            max_cell = 440
            for idx in indices:
                im.seek(idx)
                fr = im.convert("RGBA")
                # 透明背景铺白底，防止黑底看不清表情包文字
                bg = Image.new("RGBA", fr.size, (255, 255, 255, 255))
                bg.paste(fr, (0, 0), fr)
                rgb = bg.convert("RGB")
                rgb.thumbnail((max_cell, max_cell))
                frames.append(rgb)

            cell_w = max(f.width for f in frames)
            cell_h = max(f.height for f in frames)
            pad = 8
            grid_w = cell_w * 2 + pad * 3
            grid_h = cell_h * 2 + pad * 3
            canvas = Image.new("RGB", (grid_w, grid_h), (242, 242, 245))
            draw = ImageDraw.Draw(canvas) if ImageDraw is not None else None

            positions = [
                (pad, pad),
                (pad * 2 + cell_w, pad),
                (pad, pad * 2 + cell_h),
                (pad * 2 + cell_w, pad * 2 + cell_h),
            ]
            for num, (fr, (px, py)) in enumerate(zip(frames, positions), 1):
                ox = px + (cell_w - fr.width) // 2
                oy = py + (cell_h - fr.height) // 2
                canvas.paste(fr, (ox, oy))
                if draw is not None:
                    draw.rectangle([px + 2, py + 2, px + 26, py + 22], fill=(40, 40, 48))
                    draw.text((px + 9, py + 5), str(num), fill=(255, 255, 255))

            out_path = image_path.with_name(f"{image_path.stem}_anim_grid.png")
            canvas.save(out_path, format="PNG")
            return out_path, True
    except Exception:
        return image_path, False


def prepare_video_for_vision(video_path: Path, max_frames: int = 8) -> Path | None:
    """对本地视频均匀抽取关键帧并拼成带时间戳水印的联系表拼图，便于模型快速纵览。"""
    if not video_path.exists():
        return None
    try:
        import sys

        root_dir = str(Path(__file__).resolve().parent.parent)
        if root_dir not in sys.path:
            sys.path.insert(0, root_dir)
        from scripts.video_digest import extract_storyboard

        out_path = video_path.with_name(f"{video_path.stem}_storyboard.jpg")
        return extract_storyboard(video_path, out_path, max_frames=max_frames)
    except Exception as exc:
        print(f"[video-prep-err] 视频抽帧失败 ({video_path.name}): {exc}", flush=True)
        return None
