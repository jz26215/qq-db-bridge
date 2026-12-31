#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
物理隔离 PPT / Word 文档生成器（policy/doc_builder.py）：
- 专为非管理员白名单客态私聊设计：
  1. 模型调用强制 allow_tools=False（零 shell、零宿主机文件读写、零私人记忆访问）；
  2. 模型只输出严格 JSON 大纲，由本机受信任的 Python 代码（python-pptx / python-docx）渲染成文件；
  3. 主题与生成的全部正文均过 safety_guard 防风控检查；
  4. 输出到 state/generated_docs/，自动清理过旧文件防止占满磁盘。
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor as DocxRGB
from pptx import Presentation
from pptx.dml.color import RGBColor as PptxRGB
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import PP_ALIGN
from pptx.util import Inches as PptxInches, Pt as PptxPt

from core.agy_runner import extract_json_object, resolve_model_effort, run_agy as _run_agy
from policy import safety_guard

DOCS_DIR = Path(__file__).resolve().parent.parent / "state" / "generated_docs"
MAX_KEEP_FILES = 50

PPT_SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "PPT 主标题（不超过25字）"},
            "subtitle": {"type": "string", "description": "副标题或汇报主题说明（不超过40字）"},
            "slides": {
                "type": "array",
                "minItems": 4,
                "maxItems": 12,
                "items": {
                    "type": "object",
                    "properties": {
                        "heading": {"type": "string", "description": "该页标题（不超过20字）"},
                        "bullets": {
                            "type": "array",
                            "minItems": 2,
                            "maxItems": 6,
                            "items": {"type": "string"},
                            "description": "该页要点列表，每条简洁清晰（15~45字）",
                        },
                        "note": {"type": "string", "description": "可选演讲者备注（1~2句）"},
                    },
                    "required": ["heading", "bullets", "note"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["title", "subtitle", "slides"],
        "additionalProperties": False,
    },
    ensure_ascii=False,
)

DOCX_SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "文档主标题"},
            "subtitle": {"type": "string", "description": "文档摘要或副标题"},
            "sections": {
                "type": "array",
                "minItems": 3,
                "maxItems": 10,
                "items": {
                    "type": "object",
                    "properties": {
                        "heading": {"type": "string", "description": "章节标题"},
                        "paragraphs": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "正文段落（每段充实自然）",
                        },
                        "bullets": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "可选要点列表，不需要时留空数组",
                        },
                    },
                    "required": ["heading", "paragraphs", "bullets"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["title", "subtitle", "sections"],
        "additionalProperties": False,
    },
    ensure_ascii=False,
)


def _safe_filename(title: str, ext: str) -> Path:
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    # 清理旧文件，保留最近 MAX_KEEP_FILES 个
    existing = sorted(DOCS_DIR.glob("*.*"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in existing[MAX_KEEP_FILES:]:
        try:
            old.unlink()
        except Exception:
            pass
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f\s]+', "_", title.strip())[:28].strip("._") or "document"
    ts = time.strftime("%m%d_%H%M%S")
    return DOCS_DIR / f"{stem}_{ts}.{ext}"


def _render_pptx(data: dict[str, Any], out_path: Path) -> Path:
    prs = Presentation()
    prs.slide_width = PptxInches(13.333)
    prs.slide_height = PptxInches(7.5)
    blank_layout = prs.slide_layouts[6]

    navy = PptxRGB(0x1B, 0x26, 0x3B)
    indigo = PptxRGB(0x41, 0x5A, 0x77)
    accent = PptxRGB(0x3A, 0x86, 0xFF)
    bg_light = PptxRGB(0xF8, 0xFA, 0xFC)
    text_dark = PptxRGB(0x1E, 0x29, 0x3B)
    text_muted = PptxRGB(0x64, 0x74, 0x8B)
    white = PptxRGB(0xFF, 0xFF, 0xFF)

    # 1. 封面页
    cover = prs.slides.add_slide(blank_layout)
    bg = cover.background
    bg.fill.solid()
    bg.fill.fore_color.rgb = navy

    bar = cover.shapes.add_shape(MSO_SHAPE.RECTANGLE, PptxInches(0.9), PptxInches(2.1), PptxInches(0.14), PptxInches(2.6))
    bar.fill.solid()
    bar.fill.fore_color.rgb = accent
    bar.line.fill.background()

    tb_title = cover.shapes.add_textbox(PptxInches(1.3), PptxInches(2.05), PptxInches(10.8), PptxInches(1.6))
    tf = tb_title.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    p.text = str(data.get("title") or "演示文稿")
    p.font.name = "Microsoft YaHei"
    p.font.size = PptxPt(40)
    p.font.bold = True
    p.font.color.rgb = white

    tb_sub = cover.shapes.add_textbox(PptxInches(1.3), PptxInches(3.7), PptxInches(10.5), PptxInches(1.0))
    tf2 = tb_sub.text_frame
    tf2.word_wrap = True
    p2 = tf2.paragraphs[0]
    p2.text = str(data.get("subtitle") or "")
    p2.font.name = "Microsoft YaHei"
    p2.font.size = PptxPt(20)
    p2.font.color.rgb = PptxRGB(0xCB, 0xD5, 0xE1)

    tb_foot = cover.shapes.add_textbox(PptxInches(1.3), PptxInches(6.4), PptxInches(6.0), PptxInches(0.5))
    pf = tb_foot.text_frame.paragraphs[0]
    pf.text = time.strftime("%Y-%m-%d")
    pf.font.name = "Microsoft YaHei"
    pf.font.size = PptxPt(13)
    pf.font.color.rgb = text_muted

    # 2. 内容页
    slides = data.get("slides") or []
    total = len(slides)
    for idx, sl in enumerate(slides, 1):
        slide = prs.slides.add_slide(blank_layout)
        slide.background.fill.solid()
        slide.background.fill.fore_color.rgb = bg_light

        # 顶部标题条
        top_bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, PptxInches(0), PptxInches(0), PptxInches(13.333), PptxInches(1.15))
        top_bar.fill.solid()
        top_bar.fill.fore_color.rgb = navy
        top_bar.line.fill.background()

        h_box = slide.shapes.add_textbox(PptxInches(0.8), PptxInches(0.25), PptxInches(11.0), PptxInches(0.7))
        htf = h_box.text_frame
        htf.word_wrap = True
        hp = htf.paragraphs[0]
        hp.text = f"{idx:02d}  {sl.get('heading', '')}"
        hp.font.name = "Microsoft YaHei"
        hp.font.size = PptxPt(26)
        hp.font.bold = True
        hp.font.color.rgb = white

        # 正文卡片
        card = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, PptxInches(0.8), PptxInches(1.55), PptxInches(11.73), PptxInches(5.15))
        card.fill.solid()
        card.fill.fore_color.rgb = white
        card.line.color.rgb = PptxRGB(0xE2, 0xE8, 0xF0)

        body_box = slide.shapes.add_textbox(PptxInches(1.2), PptxInches(1.85), PptxInches(10.95), PptxInches(4.6))
        btf = body_box.text_frame
        btf.word_wrap = True
        bullets = sl.get("bullets") or []
        for b_i, b_text in enumerate(bullets[:6]):
            bp = btf.paragraphs[0] if b_i == 0 else btf.add_paragraph()
            bp.text = f"▸  {str(b_text).strip()}"
            bp.font.name = "Microsoft YaHei"
            bp.font.size = PptxPt(19 if len(bullets) <= 4 else 16)
            bp.font.color.rgb = text_dark
            bp.space_after = PptxPt(14)

        # 页码
        pg_box = slide.shapes.add_textbox(PptxInches(11.5), PptxInches(6.9), PptxInches(1.2), PptxInches(0.4))
        pgp = pg_box.text_frame.paragraphs[0]
        pgp.text = f"{idx} / {total}"
        pgp.alignment = PP_ALIGN.RIGHT
        pgp.font.name = "Microsoft YaHei"
        pgp.font.size = PptxPt(12)
        pgp.font.color.rgb = indigo

        note = str(sl.get("note") or "").strip()
        if note:
            slide.notes_slide.notes_text_frame.text = note

    prs.save(str(out_path))
    return out_path


def _set_docx_cjk_font(run, font_name: str = "Microsoft YaHei") -> None:
    run.font.name = font_name
    rPr = run._element.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = rPr.makeelement(qn("w:rFonts"))
        rPr.append(rFonts)
    rFonts.set(qn("w:eastAsia"), font_name)


def _render_docx(data: dict[str, Any], out_path: Path) -> Path:
    doc = Document()
    for section in doc.sections:
        section.top_margin = Inches(0.9)
        section.bottom_margin = Inches(0.9)
        section.left_margin = Inches(1.0)
        section.right_margin = Inches(1.0)

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Microsoft YaHei"
    normal_style.font.size = Pt(11)
    normal_style.element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")

    # 标题
    p_title = doc.add_paragraph()
    p_title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_title.paragraph_format.space_after = Pt(6)
    rt = p_title.add_run(str(data.get("title") or "文档"))
    rt.bold = True
    rt.font.size = Pt(20)
    rt.font.color.rgb = DocxRGB(0x1B, 0x26, 0x3B)
    _set_docx_cjk_font(rt)

    subtitle = str(data.get("subtitle") or "").strip()
    if subtitle:
        p_sub = doc.add_paragraph()
        p_sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p_sub.paragraph_format.space_after = Pt(14)
        rs = p_sub.add_run(subtitle)
        rs.font.size = Pt(11)
        rs.font.color.rgb = DocxRGB(0x64, 0x74, 0x8B)
        _set_docx_cjk_font(rs)

    for idx, sec in enumerate(data.get("sections") or [], 1):
        h = doc.add_heading(level=1)
        rh = h.add_run(f"{idx}. {sec.get('heading', '')}")
        rh.font.size = Pt(14)
        rh.font.color.rgb = DocxRGB(0x1B, 0x26, 0x3B)
        _set_docx_cjk_font(rh)

        for para in sec.get("paragraphs") or []:
            p = doc.add_paragraph()
            p.paragraph_format.line_spacing = 1.4
            p.paragraph_format.space_after = Pt(6)
            r = p.add_run(str(para).strip())
            r.font.size = Pt(11)
            _set_docx_cjk_font(r)

        for b in sec.get("bullets") or []:
            bp = doc.add_paragraph(style="List Bullet")
            bp.paragraph_format.space_after = Pt(4)
            rb = bp.add_run(str(b).strip())
            rb.font.size = Pt(10.5)
            _set_docx_cjk_font(rb)

    doc.save(str(out_path))
    return out_path


def generate_sandboxed_document(
    doc_type: str,
    topic_request: str,
    workdir: str,
) -> tuple[Path | None, str]:
    """
    安全生成 PPTX 或 DOCX 文件。
    返回 (file_path, error_or_summary_msg)。
    """
    dtype = doc_type.strip().lower()
    if dtype not in ("pptx", "docx"):
        return None, "暂只支持制作 PPT（pptx）和 Word 文档（docx）喵~"

    safe_req = topic_request.strip()[:400]
    if not safe_req:
        return None, "没有拿到明确的文档主题，请告诉我你想做什么主题的文档/PPT 喵~"

    # 1. 入站风控审核（含本地小模型复核）
    ok_safe, reason = safety_guard.check_inbound_safety(safe_req, target=f"doc_{dtype}", use_llm=True, force_llm=True)
    if not ok_safe:
        return None, f"这个主题触发了 QQ 安全风控（{reason}），本猫娘不能帮你做这份文档喵~"

    model = os.environ.get("AGY_DOC_MODEL", "gemini-4-neon-medium")
    effort = resolve_model_effort(model, "AGY_DOC_EFFORT", "")
    schema = PPT_SCHEMA if dtype == "pptx" else DOCX_SCHEMA
    kind_cn = "演示文稿 PPT（6~9页左右，逻辑清晰、重点突出）" if dtype == "pptx" else "结构清晰的 Word 文档（包含完整分节正文与要点）"

    prompt = (
        f"你是一个严谨、专业的中文文档大纲生成助手。请根据用户需求，生成一份{kind_cn}的结构化 JSON 内容。\n"
        "安全铁律：\n"
        "1. 绝对禁止生成任何涉政敏感、违法违规、色情赌博、暴力恐怖或攻击性内容；\n"
        "2. 内容必须充实、准确、可直接用于学习/汇报/工作参考，不要敷衍占位符；\n"
        "3. 严格遵守输出 JSON Schema，不要附加多余解释。\n\n"
        f"【用户需求】\n{safe_req}\n"
    )

    # 2. 物理隔离调用：allow_tools=False，模型零本机工具权限
    ok, raw = _run_agy(
        prompt=prompt,
        model=model,
        effort=effort,
        workdir=workdir,
        timeout_sec=120,
        json_schema=schema,
        allow_tools=False,
    )
    if not ok:
        return None, f"文档大纲生成失败：{raw[:120]}"

    data = extract_json_object(raw, predicate=lambda d: "title" in d)
    if data is None:
        return None, "解析文档结构失败：模型未返回有效的 JSON 大纲"

    # 3. 出站内容敏感词二次校验
    full_text = json.dumps(data, ensure_ascii=False)
    hit = safety_guard.match_local_banword(full_text)
    if hit:
        return None, "生成的文档内容触发了 QQ 敏感词安全拦截，已中止导出喵~"

    # 4. 本地 Python 渲染
    title = str(data.get("title") or ("演示文稿" if dtype == "pptx" else "文档"))
    out_path = _safe_filename(title, dtype)
    try:
        if dtype == "pptx":
            _render_pptx(data, out_path)
            pages = len(data.get("slides") or []) + 1
            return out_path, f"《{title}》PPT 已做好（共 {pages} 页，含封面与演讲备注）喵~"
        else:
            _render_docx(data, out_path)
            secs = len(data.get("sections") or [])
            return out_path, f"《{title}》Word 文档已做好（共 {secs} 个章节）喵~"
    except Exception as exc:
        return None, f"本地渲染文档出错：{exc}"
