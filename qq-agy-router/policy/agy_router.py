#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
三级 Antigravity QQ 管理员智能体路由层（安全无高危权限版）：
- Tier 1 (gemini-helium-medium, effort=medium):
    承接日常聊天，默认携带精简版 MEMORY.md 索引，输出三分支结构化决策：
    1. action="reply"    : 日常闲聊或索引已足够回答 -> 秒回；
    2. action="recall"   : 需要查阅某份记忆全文细节（情绪安慰/详细踩坑）-> Python 本地精准读取
                           D:\AgentMemory 原文（或调本地 qwen3.5:4b 定位），再由一层生成完整回复；
    3. action="escalate" : 需要动手干活 -> 唤醒 Tier 2 主模型。
- Tier 2 (gemini-4-neon-medium, effort=medium):
    日常任务主模型，接管执行实际任务（写代码/改文件/识图/看视频/生图），平时默认只能调用本层。
- Tier 3 (gemini-4-neon-xhigh, effort=xhigh):
    高强度审查专用模型，受“正则粗筛 + 本地 qwen3.5:4b 语义复核”双重门控保护：**仅当管理员本轮新消息确实在要求对代码/项目/文件/方案做高强度审查时**才可唤醒。
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from core import agy_runner as _runner
from core.agy_runner import (
    BASE_DIR,
    ISOLATED_SANDBOX_DIR,
    SANDBOX_GATE_SCRIPT,
    STATE_DIR,
    VIDEO_URL_DOMAINS,
    as_bool,
    call_ollama_json,
    extract_agy_text as _extract_agy_text,
    extract_json_object,
    resolve_model_effort,
    select_final_stream_response as _select_final_stream_response,
    strip_leading_transition_lines as _strip_leading_transition_lines,
)
from core.proc_utils import (
    atomic_write_json,
    env_int as _env_int,
    read_json_safe,
    run_proc_with_tree_kill,
    safe_int as _safe_int,
)
from policy import private_memory_deepener as _mem_deepener
from policy import private_persona as _persona_mgr
from policy.private_context import (
    CONTEXT_FILE,
    MAX_CONTEXT_CHARS,
    MAX_CONTEXT_TURNS,
    MAX_SUMMARY_CHARS,
    PROFILE_CARD_FILE,
    SUMMARY_BATCH_MIN,
    SUMMARY_FILE,
    TIER1_MAX_SESSION_TURNS,
    TIER1_PERSISTENT_ENABLED,
    TIER1_SESSION_FILE,
    _CONTEXT_LOCK,
    _append_tier1_sync_note,
    _clear_tier1_session,
    _extract_tier1_session_entry,
    _get_chat_session_lock,
    _get_tier1_session,
    _load_context_store,
    _load_context_store_checked,
    _load_profile_card,
    _load_summary_store,
    _load_summary_store_checked,
    _load_tier1_sessions_unlocked,
    _normalize_summary_entry,
    _run_rolling_summary,
    _save_context_store,
    _save_summary_store,
    _save_tier1_sessions_unlocked,
    _trigger_rolling_summary_async,
    _update_tier1_session,
    append_turn,
    clear_private_context,
    get_private_summary_report,
    get_recent_context,
    handle_private_memory_command,
    run_private_memory_deepen_now,
    undo_private_turns,
)

STICKERS_DIR = BASE_DIR / "stickers"
PRIVATE_STICKERS_DIR = BASE_DIR / "stickers_private"
CATGIRL_REF_PATH = BASE_DIR / "persona_ref" / "catgirl_avatar.png"
CONV_BRIDGE_SCRIPT = BASE_DIR / "policy" / "agy_conv_bridge.py"
IMG_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
VIDEO_DIGEST_SCRIPT = str(BASE_DIR / "scripts" / "video_digest.py")
_INTERNAL_MEDIA_DIRS = (
    (STATE_DIR / "inbox_media").resolve(),
    (STATE_DIR / "video_cache").resolve(),
    (BASE_DIR / "persona_ref").resolve(),
    STICKERS_DIR.resolve(),
    PRIVATE_STICKERS_DIR.resolve(),
)


def _is_video_url(url: str) -> bool:
    try:
        import urllib.parse

        host = (urllib.parse.urlparse((url or "").strip()).hostname or "").lower().strip(".")
    except Exception:
        return False
    return any(host == dom or host.endswith("." + dom) for dom in VIDEO_URL_DOMAINS)


def _is_safe_shell_url(url: str) -> bool:
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        return False
    return not any(ch in u for ch in ('"', "'", "`", "$", ";", "\r", "\n", " ", "\t"))


def _list_stickers() -> list[str]:
    """仅列举公共 stickers/ 目录表情包（供全场景共用，绝不扫描 stickers_private/）。"""
    if not STICKERS_DIR.exists():
        return []
    return sorted(
        p.name for p in STICKERS_DIR.iterdir()
        if p.is_file() and p.suffix.lower() in IMG_EXTS
    )[:40]


def _list_private_stickers() -> list[str]:
    """仅列举管理员私聊专属 stickers_private/ 目录表情包，严禁暴露给群聊或客态会话。"""
    if not PRIVATE_STICKERS_DIR.exists():
        return []
    return sorted(
        p.name for p in PRIVATE_STICKERS_DIR.iterdir()
        if p.is_file() and p.suffix.lower() in IMG_EXTS
    )[:40]


def _resolve_sticker_path(sticker_name: str, *, allow_private: bool = False) -> Path | None:
    """
    安全解析表情包文件路径：
    - 强制取 basename 防路径穿越（如 ../stickers_private/...）并校验图片扩展名；
    - allow_private=False（默认/群聊/客态）严格只允许落在公共 STICKERS_DIR 内；
    - allow_private=True（仅管理员私聊）优先匹配 PRIVATE_STICKERS_DIR，其次公共 STICKERS_DIR。
    """
    clean_name = Path((sticker_name or "").strip()).name
    if not clean_name or Path(clean_name).suffix.lower() not in IMG_EXTS:
        return None
    search_dirs = (PRIVATE_STICKERS_DIR, STICKERS_DIR) if allow_private else (STICKERS_DIR,)
    for base_dir in search_dirs:
        if not base_dir.exists():
            continue
        cand = base_dir / clean_name
        if cand.is_file() and _is_within_dir(cand, base_dir):
            return cand.resolve()
    return None


def _is_within_dir(target: Path, base: Path) -> bool:
    """判断 target 是否严格位于 base 目录内（解析符号链接并做大小写归一化防前缀穿越）。"""
    try:
        t = Path(os.path.normcase(str(target.resolve())))
        b = Path(os.path.normcase(str(base.resolve())))
        return t == b or b in t.parents
    except OSError:
        return False


def _extract_send_images(
    text: str,
    *,
    allow_fallback: bool = False,
    allowed_dirs: tuple[Path, ...] | list[Path] | None = None,
    deny_dirs: tuple[Path, ...] | list[Path] = (),
) -> tuple[str, list[str]]:
    """
    提取模型回复中的 [SEND_IMAGE:<path>] 标记。
    - 默认 allow_fallback=False：主通道严格只认显式 [SEND_IMAGE:...] 标签，
      避免排障/对话中提及头像、参考立绘、诊断截图等本地路径时被误发到 QQ；
    - 仅专用生图通道显式传 allow_fallback=True 时，才在未写标签时兜底识别生成图路径，
      并排除内部缓存目录、persona_ref 与 stickers；
    - 支持 allowed_dirs（白名单目录，非 None 时强制校验）与 deny_dirs（黑名单目录），
      防止隔离通道通过显式标签任意读取/外泄宿主机图片。
    """
    paths: list[str] = []
    norm_allowed = tuple(Path(d) for d in allowed_dirs) if allowed_dirs is not None else None
    norm_deny = tuple(Path(d) for d in deny_dirs)

    def _norm(raw_p: str) -> str:
        s = raw_p.strip().strip('"').strip("'").strip("`")
        if s.lower().startswith("file:///"):
            s = s[8:].replace("/", "\\")
        return s

    def _is_permitted(raw_p: str, extra_deny: tuple[Path, ...] = ()) -> str | None:
        if not raw_p:
            return None
        try:
            rp = Path(raw_p).resolve()
        except OSError:
            return None
        if not rp.is_file() or rp.suffix.lower() not in IMG_EXTS:
            return None
        all_deny = norm_deny + extra_deny
        if any(_is_within_dir(rp, d) for d in all_deny):
            return None
        if norm_allowed is not None and not any(_is_within_dir(rp, d) for d in norm_allowed):
            return None
        return str(rp)

    def _repl(match: re.Match) -> str:
        p = _norm(match.group(1))
        ok_p = _is_permitted(p)
        if ok_p and ok_p not in paths:
            paths.append(ok_p)
        return ""

    cleaned = re.sub(r"\[SEND_IMAGE:\s*([^\]]+?)\s*\]", _repl, text).strip()

    if allow_fallback and not paths:
        for m in re.finditer(
            r"(?:file:///)?([A-Za-z]:[\\/][^\"'\s\)\]>]+?\.(?:png|jpg|jpeg|webp|gif))",
            text,
            flags=re.IGNORECASE,
        ):
            p = _norm(m.group(1))
            ok_p = _is_permitted(p, extra_deny=_INTERNAL_MEDIA_DIRS)
            if ok_p and ok_p not in paths:
                paths.append(ok_p)
    return cleaned, paths

MEMORY_SERVER_DIR = Path(os.environ.get("MEMORY_SERVER_DIR", r"D:\AgentMemory\server"))
if MEMORY_SERVER_DIR.exists() and str(MEMORY_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(MEMORY_SERVER_DIR))

try:
    import memory_mcp_server as local_mem  # type: ignore
except Exception:
    local_mem = None

TIER1_SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["reply", "recall", "escalate"],
                "description": (
                    "reply=一层直接回复（闲聊或索引摘要已足够）；"
                    "recall=需要读取本地记忆库中某份文件的完整原文后再回复（如情绪安慰说明书/详细笔记）；"
                    "escalate=需要主模型在本机动手干活（写代码/改文件/跑命令/深度调研）"
                ),
            },
            "reply": {
                "type": "string",
                "description": (
                    "action=reply 时为发给用户的自然回复；"
                    "action=escalate 时为简短接单提示；"
                    "action=recall 时可留空"
                ),
            },
            "memory_target": {
                "type": "string",
                "description": (
                    "action=recall 时填写要读取的记忆ID（如 'user/emotional_anchor_and_comfort_guide.md'）"
                    "或检索关键词；其他 action 留空"
                ),
            },
            "task_brief": {
                "type": "string",
                "description": "action=escalate 时提炼给主模型的清晰任务单；其他 action 留空",
            },
            "sticker": {
                "type": "string",
                "description": "可选：从可用表情包列表中挑一个最贴合当下情绪的文件名（如 '开心_比耶.png'），不发则留空字符串",
            },
            "memory_note": {
                "type": "string",
                "description": (
                    "可选：小本本记录权在你手里！槽位有限且珍贵，仅当用户本轮明确透露了值得长期记住的核心情感默契、专属梗、审美偏好或习惯约定时，"
                    "用1句简洁自然的话写在这里（如 '喜欢看清爽日系二次元纯爱兴趣作品作品'）；"
                    "严禁记录偏静态个人档案（如生日、证书履历、学科成绩、历史面试避雷等，这些归个人底卡管），也严禁记一次性流水账或临时寒暄，95%的普通闲聊请直接留空字符串"
                ),
            },
            "memory_delete": {
                "type": "string",
                "description": (
                    "可选：小本本橡皮擦！当小本本里某条临时待办/近况已经办完、过期、或用户明确让你忘掉/删掉时，"
                    "精确填写对应方括号编号（如 'm14'，多个用逗号分隔如 'm14,m15'）将其划掉；"
                    "绝不随意删除长期核心喜好与固定约定，平时无需删除请留空字符串"
                ),
            },
            "mood_note": {
                "type": "string",
                "description": (
                    "可选：第3层短周期心境余温（几小时会自动淡去）。仅当你此刻因刚聊的事产生了明显情绪余温（如被夸得超开心、被逗急了有点气鼓鼓、替他抱不平等）时，"
                    "用1句≤35字的自然口语写下来；平淡日常请留空字符串"
                ),
            },
            "persona_note": {
                "type": "string",
                "description": (
                    "可选：第2层慢演化相处性格感悟（软参考，非死规矩）。98%的普通聊天请必须留空字符串！"
                    "只有当你觉得自己在和他的长期相处中，真切长出了某个新的小习惯或相处脾气时，才用1句自然的话写在这里，交给系统慢沉淀"
                ),
            },
        },
        "required": ["action", "reply", "memory_target", "task_brief", "sticker", "memory_note", "memory_delete", "mood_note", "persona_note"],
        "additionalProperties": False,
    },
    ensure_ascii=False,
)



def _get_memory_index() -> str:
    if local_mem is not None:
        try:
            return local_mem.list_memory_index(150)
        except Exception:
            pass
    idx_file = Path(os.environ.get("MEMORY_DIR", r"D:\AgentMemory")) / "MEMORY.md"
    if idx_file.exists():
        return idx_file.read_text(encoding="utf-8")
    return "（本地记忆库未就绪）"


def _fetch_memory_detail(target_or_query: str) -> str:
    """优先按精确 ID 读取记忆原文；表层未命中时自动回退 deep_recall 捞出沉睡原件并唤醒。"""
    if local_mem is None:
        return "（无法加载本地记忆模块）"

    target = target_or_query.strip()
    if target.endswith(".md"):
        content = local_mem.read_memory(target)
        if '"status": "not_found"' not in content:
            return content

    try:
        loc = json.loads(local_mem.locate_memory(target, top_k=2))
        matches = loc.get("matches", [])
        if matches:
            parts = []
            for m in matches[:2]:
                mid = m.get("id") or m.get("filename")
                if mid:
                    parts.append(f"=== {mid} ===\n{local_mem.read_memory(mid)[:4500]}")
            if parts:
                return "\n\n".join(parts)[:9000]

        if loc.get("dormant_skipped", 0) > 0 and hasattr(local_mem, "deep_recall"):
            rec = json.loads(local_mem.deep_recall(target, top_k=2, wake=True))
            deep_matches = rec.get("matches", [])
            if deep_matches:
                parts = []
                for m in deep_matches[:2]:
                    mid = m.get("id") or m.get("filename")
                    body = str(m.get("content") or "")[:4500]
                    if mid and body:
                        parts.append(f"=== {mid}（已从沉睡库唤醒） ===\n{body}")
                if parts:
                    return "\n\n".join(parts)[:9000]

        return "（未在本地记忆库中检索到匹配条目）"
    except Exception as exc:
        return f"（读取记忆失败：{exc}）"


def _cleanup_stale_sandbox_policies(max_age_sec: float = 600.0) -> int:
    return _runner.cleanup_stale_sandbox_policies(max_age_sec=max_age_sec, sandbox_dir=ISOLATED_SANDBOX_DIR)


def _run_agy_stream(*args: Any, **kwargs: Any) -> tuple[bool, str]:
    kwargs.setdefault("sandbox_dir", ISOLATED_SANDBOX_DIR)
    return _runner.run_agy_stream(*args, **kwargs)


def _run_agy(*args: Any, **kwargs: Any) -> tuple[bool, str]:
    kwargs.setdefault("sandbox_dir", ISOLATED_SANDBOX_DIR)
    kwargs.setdefault("proc_runner", run_proc_with_tree_kill)
    return _runner.run_agy(*args, **kwargs)


def _run_agy_session(*args: Any, **kwargs: Any) -> tuple[bool, str, str]:
    kwargs.setdefault("sandbox_dir", ISOLATED_SANDBOX_DIR)
    kwargs.setdefault("proc_runner", run_proc_with_tree_kill)
    return _runner.run_agy_session(*args, **kwargs)


_LEAKED_INTERNAL_JSON_RE = re.compile(
    r"(?:\[权限被拦截\]|\"(?:action|task_brief|memory_target|structured_output|denied_actions)\"\s*:)",
    flags=re.IGNORECASE,
)


def _looks_like_leaked_routing_json(text: str) -> bool:
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip(), flags=re.DOTALL).strip()
    if not s:
        return False
    if "[权限被拦截]" in s:
        return True
    return bool(("{" in s) and _LEAKED_INTERNAL_JSON_RE.search(s))


def _parse_tier1_json(raw: str) -> dict[str, str]:
    obj = extract_json_object(
        raw,
        predicate=lambda d: d.get("action") in ("reply", "recall", "escalate"),
    )
    if obj is not None:
        return {
            "action": str(obj["action"]),
            "reply": str(obj.get("reply", "")).strip(),
            "memory_target": str(obj.get("memory_target", "")).strip(),
            "task_brief": str(obj.get("task_brief", "")).strip(),
            "sticker": str(obj.get("sticker", "")).strip(),
            "memory_note": str(obj.get("memory_note", "")).strip(),
            "memory_delete": str(obj.get("memory_delete", "")).strip(),
            "mood_note": str(obj.get("mood_note", "")).strip(),
            "persona_note": str(obj.get("persona_note", "")).strip(),
        }
    fallback_text = (raw or "").strip()
    # 若兜底原文看起来像损坏的内部路由 JSON 或权限拦截审计串，严禁原样漏发给用户
    if _looks_like_leaked_routing_json(fallback_text):
        fallback_text = "刚刚路由解析卡壳了一下，我重新听你说一遍喵~ (｡•́︿•̀｡)"
    return {
        "action": "reply",
        "reply": fallback_text or "收到，但我刚刚走神了，能再说一遍吗？",
        "memory_target": "",
        "task_brief": "",
        "sticker": "",
        "memory_note": "",
        "memory_delete": "",
        "mood_note": "",
        "persona_note": "",
    }


def _is_fast_local_triage_enabled() -> bool:
    """结合环境变量与 state/router_config.json 热开关判断是否启用本地 qwen3.5:4b 极速分流。"""
    if os.environ.get("FAST_LOCAL_TRIAGE", "1").strip() != "1":
        return False
    cfg_file = STATE_DIR / "router_config.json"
    cfg, ok = read_json_safe(cfg_file, {}, expected_type=dict)
    if ok and isinstance(cfg, dict) and "fast_local_triage" in cfg:
        return as_bool(cfg.get("fast_local_triage"), default=True)
    return True


def _local_ollama_triage(user_text: str, recent: str) -> dict[str, str] | None:
    """用本地 GPU 上的 qwen3.5:4b 做 1~2 秒极速意图分流：默认保守走一层，仅明确需动手干活时直通二层。"""
    if not _is_fast_local_triage_enabled():
        return None
    obj = call_ollama_json(
        system_prompt=(
            "你是保守型极速路由器，判断用户发来的 QQ 最新消息是否必须唤醒高成本的电脑主模型动手干活。\n"
            "严格输出 JSON：{\"route\": \"chat\"|\"work\", \"ack\": \"仅work时给一句12字内温柔活泼的猫娘接单提示，可带喵~或颜文字，不用星号动作，chat时留空\"}。\n"
            "核心原则：默认保守判 chat（宁可走一层轻量模型，也绝不轻易唤醒主模型）。\n"
            "必须判 chat 的情况：\n"
            "1. 日常闲聊、情绪倾诉、吐槽、打招呼、玩梗、夸奖或抱怨（含吐槽“别找主模型/不要事事都找主模型”）；\n"
            "2. 普通知识问答、概念讲解、学习讨论、聊计划/待办、问记忆/之前聊过的事、问当前后台任务进度；\n"
            "3. 只是在讨论/询问机器人功能或路由策略，或语义模糊不确定是否要动手操作电脑。\n"
            "只有满足以下明确动手需求之一，才判 work：\n"
            "1. 明确要求读取、查找、创建、修改本机文件或项目代码；\n"
            "2. 明确要求运行终端命令、执行测试、操作/打开电脑桌面软件、桥接读取其他会话；\n"
            "3. 明确要求画图/生图/修图；\n"
            "4. 明确要求联网搜索最新实时网页/新闻/在线资料；\n"
            "5. 上一轮助手刚提出具体的改文件/改代码/跑命令执行方案，用户本轮明确拍板同意立刻执行（如“行吧/改吧/开始吧”）。"
        ),
        user_prompt=f"近期对话：\n{(recent or '')[-1200:]}\n\n最新消息：{(user_text or '')[:1200]}\n请只输出 JSON：",
        num_predict=96,
        timeout=12,
        num_ctx=4096,
    )
    if obj and obj.get("route") in ("chat", "work"):
        return {"route": str(obj["route"]), "ack": str(obj.get("ack") or "").strip()}
    return None


_CLAUSE_SPLIT_RE = re.compile(r"[，。！？；,!?\n]+")
_TIER2_NEG_RE = re.compile(
    r"(?:不要|别|不用|不需要|无需|不必|先不|暂不|不想|少|禁止|为什么|为啥|怎么|如何|老是|总是|动不动|没让你)"
    r"[^，。！？；,!?\n]{0,12}?(?:主模型|二层|画一张|画一幅|画个|帮我画|给我画|生图|生成图片|画图)",
    flags=re.IGNORECASE,
)
_TIER2_MAIN_POS_RE = re.compile(
    r"(?:(?:找|叫|喊|切|切换|转给|交给|让|请|用|召唤|唤醒|派给)\s*(?:一下|个)?\s*主模型"
    r"|主模型\s*(?:帮我|给我|来|看|查|写|改|做|处理|分析|修|跑|执行|干活|出马))",
    flags=re.IGNORECASE,
)
_TIER2_IMG_SKIP_RE = re.compile(
    r"(?:(?:生图|生成图片|画图)\s*(?:功能|模型|速度|额度|怎么用|原理|是什么|失败)"
    r"|画(?:个|一下|一)?\s*(?:大?饼|句号|逗号|问号|重点|圈圈|圆|叉|勾|押|等号))",
    flags=re.IGNORECASE,
)
_TIER2_IMG_POS_RE = re.compile(
    r"(?:(?:帮我|给我|请|来|再|重新|直接)?\s*(?:画一张|画一幅|画幅|生成图片|生成一张|生一张图)"
    r"|(?:帮我|给我|请帮我|请给我)\s*画|(?:帮我|给我|请|来|再|顺便|^)\s*画个\s*\S"
    r"|(?:帮我|给我|请|来|直接)\s*生图|^生图(?:\s+\S|[:：]|$))",
    flags=re.IGNORECASE,
)


def _matches_explicit_tier2_shortcut(user_text: str) -> bool:
    """显式召唤主模型或生图指令的零延迟直通判定（按子句防否定/习语误杀）。"""
    text = (user_text or "").strip()
    if not text:
        return False
    for raw_clause in _CLAUSE_SPLIT_RE.split(text):
        clause = raw_clause.strip()
        if not clause or _TIER2_NEG_RE.search(clause):
            continue
        if _TIER2_MAIN_POS_RE.search(clause):
            return True
        if not _TIER2_IMG_SKIP_RE.search(clause) and _TIER2_IMG_POS_RE.search(clause):
            return True
    return False


_REVIEW_NEGATION_RE = re.compile(
    r"(?:不用|不需要|无需|不必|别|不要|先不|暂不|不做|免去|跳过)\s*(?:进行|做|再|去|帮我|给我)?\s*(?:代码|安全|深度|高强度|严格|全面)?\s*(?:审查|审计|复审|审阅|review)",
    flags=re.IGNORECASE,
)
_REVIEW_EXPLICIT_RE = re.compile(
    r"(?:审查|严审|精审|深审|复审|审阅|代码审计|安全审计|帮我审一下|帮我审审|审一下代码|高强度审查|xhigh审查|code\s*review|\breview\s*(?:一下|一遍|这个|代码|改动|项目)|做个\s*review|深度\s*review)",
    flags=re.IGNORECASE,
)


def _matches_review_regex(user_text: str) -> bool:
    """三层高强度审查的纯正则粗筛（零延迟）：仅检查本轮新消息并先排除否定语境。"""
    text = (user_text or "").strip()
    if not text:
        return False
    if _REVIEW_NEGATION_RE.search(text):
        return False
    return bool(_REVIEW_EXPLICIT_RE.search(text))


def _local_ollama_confirm_review(
    user_text: str,
    *,
    recent: str = "",
    quote_clean: str = "",
    has_attachments: bool = False,
) -> bool | None:
    """
    当正则粗筛命中“审查/review”等词时，用本地 qwen3.5:4b 做 1 秒语义复核：
    确认用户是否真的在要求对代码/项目/文件/技术方案做高强度技术审查，
    避免把“内容审核/引发审查/吐槽审查触发词”等日常语境误切到昂贵的 Neon XHigh。
    返回 True=确认审查，False=非技术审查，None=本地模型不可用或解析失败。
    """
    recent_tail = (recent or "").strip()[-600:]
    ctx_parts: list[str] = []
    if recent_tail:
        ctx_parts.append(f"近期对话（仅作语境参考）：\n{recent_tail}")
    if quote_clean:
        ctx_parts.append(f"用户引用的消息：「{quote_clean}」")
    if has_attachments:
        ctx_parts.append("附带内容：用户本轮同时发送了图片/视频/链接作为待处理对象")
    ctx_parts.append(f"用户本轮最新消息：{(user_text or '')[:1200]}")
    user_prompt = "\n\n".join(ctx_parts) + "\n\n请只输出 JSON："

    obj = call_ollama_json(
        system_prompt=(
            "你是路由语义复核器，只判断【用户本轮最新消息】是否真的在向助手下达审查指令（要求助手对代码、项目、文件、改动、技术方案或用户附带的图片/视频/链接/引用内容执行认真审查、审计或 code review）。\n"
            "严格输出 JSON：{\"is_review\": true或false, \"reason\": \"10字以内简短理由\"}。\n"
            "判 false 的典型情况：\n"
            "1. 这里的“审查”指的是平台审核、内容审查、风控审查、敏感内容触发审查（例如“看了会引发审查的”“会被平台审查”“过不了审查”）；\n"
            "2. 只是在讨论/吐槽/询问“审查”这个词或路由触发机制本身；\n"
            "3. 非工作语境（如签证审查、背景审查），或只是闲聊顺口提到；\n"
            "4. 明确表达不需要/暂不做审查。\n"
            "判 true 的典型情况：\n"
            "1. 明确要求助手审查/严审/复审/审计/code review 某段代码、文件、项目、改动、PR 或技术方案；\n"
            "2. 用户附带了图片/视频/链接或引用了消息，并直接向助手下达“帮我审查一下/审一下/复审/审阅”等审查指令。"
        ),
        user_prompt=user_prompt,
        num_predict=64,
        timeout=10,
        num_ctx=4096,
    )
    if obj is None or "is_review" not in obj:
        return None
    return as_bool(obj.get("is_review"), default=False)


def _is_explicit_review_request(
    user_text: str,
    *,
    recent: str = "",
    quote_clean: str = "",
    has_attachments: bool = False,
    semantic_check: bool = True,
) -> bool:
    """
    三层高强度审查（neon-xhigh）双重门控：
    1. 正则粗筛：仅检查管理员本轮新消息（绝不看引用旧消息），且先排除否定语境（如“不用审查”）；
    2. 语义复核：正则命中后，默认调用本地 qwen3.5:4b 确认用户确实在要求对代码/项目/文件做高强度技术审查；
       若语义判否或本地模型超时/不可用，均保守返回 False（降级按普通消息继续分流，绝不盲切 Neon XHigh）。
    """
    if not _matches_review_regex(user_text):
        return False
    if not semantic_check or os.environ.get("REVIEW_SEMANTIC_CHECK", "1").strip() != "1":
        return True
    confirmed = _local_ollama_confirm_review(
        user_text,
        recent=recent,
        quote_clean=quote_clean,
        has_attachments=has_attachments,
    )
    if confirmed is None:
        print(
            "[agy_router] review semantic check unavailable, fallback to non-review",
            file=sys.stderr,
        )
        return False
    return confirmed


class TwoTierAgyRouter:
    """管理员私聊三级 Antigravity 路由器：Tier 1 (neon-low) -> Tier 2 (neon-medium) / Tier 3 审查专用 (neon-xhigh)。"""

    def __init__(self) -> None:
        self.tier1_model = os.environ.get("AGY_TIER1_MODEL", "gemini-4-neon-low")
        self.tier1_effort = resolve_model_effort(self.tier1_model, "AGY_TIER1_EFFORT", "low")
        self.tier2_model = os.environ.get("AGY_TIER2_MODEL", "gemini-4-neon-medium")
        self.tier2_effort = resolve_model_effort(self.tier2_model, "AGY_TIER2_EFFORT", "medium")
        self.tier3_model = os.environ.get("AGY_TIER3_MODEL", "gemini-4-neon-xhigh")
        self.tier3_effort = resolve_model_effort(self.tier3_model, "AGY_TIER3_EFFORT", "xhigh")
        self.timeout_sec = int(os.environ.get("AGY_TIMEOUT_SEC", "120"))
        self.tier2_idle_timeout_sec = int(os.environ.get("AGY_IDLE_TIMEOUT_SEC", "360"))
        self.tier2_max_total_sec = int(os.environ.get("AGY_MAX_TOTAL_SEC", "1200"))
        self.heartbeat_first_sec = int(os.environ.get("AGY_HEARTBEAT_SEC", "90"))
        self.heartbeat_interval_sec = int(os.environ.get("AGY_HEARTBEAT_INTERVAL_SEC", "120"))
        self.workdir = os.environ.get("AGY_WORKDIR", str(BASE_DIR))
        self._tier2_lock = threading.Lock()
        self._active_task: dict[str, Any] | None = None
        _cleanup_stale_sandbox_policies()

    def get_active_task_summary(self) -> str | None:
        with self._tier2_lock:
            t = self._active_task
            if not t:
                return None
            elapsed = int(time.time() - t["started_at"])
            tier_label = "三层高强度审查（Neon XHigh）" if t.get("tier") == 3 else "二层任务（Neon Medium）"
            return (
                f"正在执行{tier_label}（已跑 {elapsed} 秒，完成 {t.get('step_count', 0)} 步，"
                f"当前阶段：{t.get('last_step_type', '运行中')}）：{t['brief'][:50]}"
            )

    def cancel_active_task(self) -> str:
        with self._tier2_lock:
            t = self._active_task
            if not t:
                return "当前没有正在后台运行的任务喵~"
            t["cancel_event"].set()
            return f"已发送中止信号，正在停掉任务「{t['brief'][:40]}」喵~"

    def _describe_images_tier1(self, image_paths: list[str], user_text: str = "") -> tuple[bool, str]:
        """用一层轻量模型 + image_read_only 只读沙箱快速识图，供日常私聊连续会话自然接话。"""
        if not image_paths:
            return False, ""
        img_lines: list[str] = []
        for idx, p in enumerate(image_paths[:4], 1):
            tag = (
                "【动图 2×2 四宫格关键帧，按 1→2→3→4 时间顺序看动态变化】"
                if Path(p).name.endswith("_anim_grid.png")
                else "【静态图片】"
            )
            img_lines.append(f"  {idx}. {p} {tag}")
        hint = f"\n用户附言参考：{user_text[:200]}" if (user_text or "").strip() else ""
        prompt = (
            f"请依次用 read_file 查看以下 {len(img_lines)} 张图片，然后用简洁清晰的中文输出图片内容客观描述：\n"
            + "\n".join(img_lines)
            + hint
            + "\n要求：\n"
            "1. 准确读出图片中的关键文字、聊天记录、报错信息、商品/价格数字反差、角色动作或表情包情绪梗点；\n"
            "2. 多张图请按 1、2、3 编号分别概括；动图四宫格请描述连贯动态过程；\n"
            "3. 只输出客观视觉内容要点（150~450 字内），不要寒暄客套、不要代答用户。"
        )
        ok, raw = _run_agy(
            prompt=prompt,
            model=self.tier1_model,
            effort=self.tier1_effort,
            workdir=self.workdir,
            timeout_sec=60,
            json_schema=None,
            allow_tools=True,
            isolation="image_read_only",
            allowed_read_paths=list(image_paths[:4]),
        )
        desc = (raw or "").strip()
        if ok and desc and not desc.startswith("执行失败"):
            return True, desc[:1800]
        return False, desc

    @staticmethod
    def _build_tier2_image_brief(
        all_imgs: list[str],
        urls: list[str] | None,
        user_text: str,
        explicit_review: bool,
    ) -> tuple[str, str]:
        has_anim = any(Path(p).name.endswith("_anim_grid.png") for p in all_imgs)
        img_video_urls = [u for u in (urls or []) if _is_video_url(u) and _is_safe_shell_url(u)]
        if explicit_review:
            ack_text = "收到图片和审查指令啦，这就切换高强度审查模型（Neon XHigh）仔细把关喵~ (=^･ω･^=)"
        elif img_video_urls:
            ack_text = "收到图片和视频链接啦，我一起仔细看看马上回你喵~ (=^･ω･^=)"
        elif len(all_imgs) > 1:
            ack_text = f"收到你连发的 {len(all_imgs)} 张图啦，我一起仔细看看马上回你喵~ (=^･ω･^=)"
        elif has_anim:
            ack_text = "收到动图表情包啦，我一帧帧看一眼马上回你喵~ (=^･ω･^=)"
        else:
            ack_text = "收到图片啦，我仔细看一眼马上回复你喵~ (=^･ω･^=)"

        img_lines = [
            f"  {idx}. {p} "
            + (
                "【动图 2×2 四宫格关键帧，按 1→2→3→4 时间顺序看动态变化】"
                if Path(p).name.endswith("_anim_grid.png")
                else "【静态图片】"
            )
            for idx, p in enumerate(all_imgs, 1)
        ]
        url_extra = ""
        if img_video_urls:
            cmd_lines = "\n".join(f'  `python "{VIDEO_DIGEST_SCRIPT}" digest "{vu}"`' for vu in img_video_urls[:3])
            url_extra = (
                f"\n同时本轮还附带了视频链接：{', '.join((urls or [])[:3])}。\n"
                f"请一并运行本地视频消化工具提取字幕、弹幕与元数据：\n{cmd_lines}\n"
                "然后用 read_file 读取生成的 `digest.md`（及 `storyboard.jpg` 若有）合并总结。"
            )
        elif urls:
            url_extra = f"\n同时本轮还附带了链接：{', '.join(urls[:3])}，请一并查看链接核心内容。"
        brief = (
            f"用户在这一轮发来 {len(all_imgs)} 张图片，请依次用 read_file 全部查看：\n"
            + "\n".join(img_lines)
            + url_extra
            + f"\n再结合用户附言（{user_text or '无附言，请看懂内容并给出贴心有趣的回应'}）一次性统一回复。"
            "若用户连发消息里包含多个不同话题，请分点清晰回应，不要把话题混在一起。"
        )
        return ack_text, brief

    @staticmethod
    def _build_video_brief(
        resolved_videos: list[dict[str, Any]],
        all_imgs: list[str],
        urls: list[str] | None,
        user_text: str,
    ) -> str:
        vid_lines: list[str] = []
        for idx, v in enumerate(resolved_videos, 1):
            fname = v.get("fileName") or "video.mp4"
            dur = int(v.get("duration") or 0)
            raw_sz = int(v.get("size") or 0)
            oversize_b = int(v.get("oversizeBytes") or 0)
            sz_mb = round(raw_sz / (1024 * 1024), 2) if raw_sz > 0 else 0.0
            parts_m = ([f"时长 {dur}s"] if dur > 0 else []) + ([f"约 {sz_mb}MB"] if sz_mb > 0 else [])
            meta_s = f"{fname}（{'，'.join(parts_m)}）" if parts_m else fname
            if v.get("videoPath"):
                if v.get("storyboardPath") and sz_mb > 20:
                    line = f"  {idx}. 原视频已拉取：{v['videoPath']} [{meta_s}]（文件较大，建议优先看下方关键帧拼图，需细看片段时再切段或 read_file）"
                else:
                    line = f"  {idx}. 原视频已拉取：{v['videoPath']} [{meta_s}]（可直接用 read_file 原生观看音视频）"
                if v.get("storyboardPath"):
                    line += f"\n     关键帧拼图：{v['storyboardPath']}（可先用 read_file 纵览全片时间轴）"
            elif oversize_b > 0:
                ov_mb = round(oversize_b / (1024 * 1024), 1)
                line = f"  {idx}. 视频体积超限 [{meta_s}]：容器内原视频实测约 {ov_mb}MB，已超过自动拉取上限 100MB，未拉取原片。"
                if v.get("thumbPath"):
                    line += f"\n     封面缩略图已拉取：{v['thumbPath']}（请先用 read_file 查看封面，并温和告知用户原视频超过 100MB 自动拉取上限，建议发在线链接或截取片段）"
                else:
                    line += "请温和告知用户原视频超过 100MB 自动拉取上限，建议发在线链接或截取短片段。"
            elif v.get("thumbPath"):
                line = (
                    f"  {idx}. 仅缓存了封面缩略图：{v['thumbPath']} [{meta_s}]"
                    "（NTQQ 容器尚未下载原 .mp4；请先用 read_file 查看封面，并温和提醒用户如需看完整内容可在 QQ 点击播放缓冲或发视频链接/文件）"
                )
            else:
                line = f"  {idx}. 收到视频消息 [{meta_s}]，但容器内尚未落盘原视频与缩略图；请温和提醒用户稍等缓冲或在 QQ 点击播放/发原链接"
            vid_lines.append(line)

        extra_imgs = "\n同时还附带了图片，也请一并用 read_file 查看：\n" + "\n".join(f"  - {p}" for p in all_imgs) if all_imgs else ""
        extra_urls = ""
        if urls:
            v_urls = [u for u in urls if _is_video_url(u) and _is_safe_shell_url(u)]
            if v_urls:
                cmd_lines = "\n".join(f'  `python "{VIDEO_DIGEST_SCRIPT}" digest "{vu}"`' for vu in v_urls[:3])
                extra_urls = f"\n同时还附带了视频链接：{', '.join(urls[:3])}，可运行：\n{cmd_lines}"
            else:
                extra_urls = "\n同时还附带了链接：" + ", ".join(urls[:3])

        return (
            f"用户在这一轮发来 {len(resolved_videos)} 个 QQ 视频：\n"
            + "\n".join(vid_lines)
            + extra_imgs
            + extra_urls
            + f"\n再结合用户附言（{user_text or '无附言，请提炼视频重点并给出贴心回应'}）一次性统一回复。"
        )

    @staticmethod
    def _build_url_brief(urls: list[str], user_text: str, explicit_review: bool) -> tuple[str, str]:
        video_urls = [u for u in urls if _is_video_url(u) and _is_safe_shell_url(u)]
        if video_urls:
            ack_text = "收到视频链接啦，我先帮你抓字幕、弹幕和重点画面，马上总结给你喵~ (=^･ω･^=)"
            cmd_lines = "\n".join(f'  `python "{VIDEO_DIGEST_SCRIPT}" digest "{vu}"`' for vu in video_urls[:3])
            brief = (
                f"用户转发了视频链接：{', '.join(urls[:3])}（标题/附言：{user_text or '无'}）。\n"
                f"请优先运行本地视频消化工具提取字幕、B站高能弹幕与元数据：\n{cmd_lines}\n"
                "（若需要看画面或文字录屏细节可加 `--frames 12` 抽帧拼图；若要精看某段动态画面必须先用 `--clip MM:SS MM:SS` 切出 ≤30 秒短片再 read_file，**严禁直接 read_file 读取超过 60 秒的整段 preview_low.mp4**，否则会触发后端 400 INVALID_ARGUMENT 报错）。\n"
                "然后用 read_file 读取生成的 `digest.md`（及 `storyboard.jpg` 若有），把视频核心重点、时间轴与高能槽点清晰总结发回用户 QQ。"
            )
            return ack_text, brief
        ack_text = (
            "收到链接和审查指令啦，这就切换高强度审查模型（Neon XHigh）仔细把关喵~ (=^･ω･^=)"
            if explicit_review
            else "收到链接啦，我帮你点开看看里面写了啥喵~ (=^･ω･^=)"
        )
        brief = (
            f"用户转发了链接：{', '.join(urls[:3])}（标题/附言：{user_text or '无'}）。"
            "请用联网搜索、抓取或内置浏览器读取链接核心内容，并用简洁清晰的重点总结发回用户 QQ。"
        )
        return ack_text, brief

    def handle_message(
        self,
        chat_id: str,
        user_text: str,
        on_reply: Callable[[str], None] | None = None,
        on_ack: Callable[[str], None] | None = None,
        on_image: Callable[[str], None] | None = None,
        image_path: str | None = None,
        image_paths: list[str] | None = None,
        videos: list[dict[str, Any]] | None = None,
        urls: list[str] | None = None,
        reply_text: str = "",
        async_tier2: bool = False,
        on_tier2_done: Callable[[dict[str, Any]], None] | None = None,
        video_puller: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        initial_epoch = int(_get_tier1_session(chat_id).get("epoch") or 0)
        recent = get_recent_context(chat_id)
        all_imgs: list[str] = []
        for p in ([image_path] if image_path else []) + (image_paths or []):
            if p and p not in all_imgs:
                all_imgs.append(p)
        all_videos: list[dict[str, Any]] = [v for v in (videos or []) if isinstance(v, dict)]

        quote_clean = " ".join((reply_text or "").split())[:180]
        quote_block = (
            f"【用户引用的历史消息（仅为引用上下文，不是用户复读的新话）】\n「{quote_clean}」\n\n"
            if quote_clean
            else ""
        )

        summary_in = user_text
        if quote_clean:
            summary_in = f"[引用「{quote_clean[:80]}」] {summary_in}".strip()
        if all_imgs:
            names = ", ".join(Path(p).name for p in all_imgs[:4])
            summary_in = f"[附带{len(all_imgs)}张图:{names}] {summary_in}".strip()
        if all_videos:
            vnames = ", ".join(str(v.get("fileName") or "video") for v in all_videos[:3])
            summary_in = f"[附带{len(all_videos)}个视频:{vnames}] {summary_in}".strip()
        if urls:
            summary_in = f"{summary_in} [链接:{', '.join(urls[:2])}]".strip()

        explicit_review = _is_explicit_review_request(
            user_text,
            recent=recent,
            quote_clean=quote_clean,
            has_attachments=bool(all_imgs or all_videos or urls),
        )
        explicit_tier2_shortcut = _matches_explicit_tier2_shortcut(user_text)

        # 1) 发了图片/动图（无视频）：
        #    - 若明确要求审查 / 附带链接 / 显式召唤主模型或生图 -> 直通二层/三层；
        #    - 其余日常发图 -> 优先交给一层轻量模型 (image_read_only 沙箱) 识图，再直接进入一层连续会话自然接话！
        image_vision_block = ""
        if all_imgs and not all_videos:
            need_tier2_for_img = bool(explicit_review or urls or explicit_tier2_shortcut)
            if not need_tier2_for_img:
                ok_v, img_desc = self._describe_images_tier1(all_imgs, user_text)
                if ok_v and img_desc:
                    short_desc = " ".join(img_desc.split())[:140]
                    summary_in = f"{summary_in} [图意:{short_desc}]".strip()
                    image_vision_block = (
                        "【用户本轮发来的图片内容（已由你亲眼看清，请像直接看到图片一样自然接话、吐槽或回表情包；"
                        "仅当图片是代码报错/工程文件且用户明确要你动手改代码、跑命令或画图时，才 action='escalate' 交给二层）】\n"
                        f"{img_desc}\n"
                        f"（原图路径：{', '.join(all_imgs[:4])}）\n\n"
                    )
                else:
                    print(f"[tier1-img-fallback] 一层识图失败，降级交二层处理: {img_desc[:120]}", flush=True)
                    need_tier2_for_img = True

            if need_tier2_for_img:
                if int(_get_tier1_session(chat_id).get("epoch") or 0) != initial_epoch:
                    print(f"[tier1-stale-img] chat={chat_id} epoch changed during vision, abort stale dispatch", flush=True)
                    return {"tier": 1, "action": "stale_aborted", "reply": ""}
                append_turn(chat_id, "user", summary_in)
                ack_text, brief = self._build_tier2_image_brief(all_imgs, urls, user_text, explicit_review)
                return self._dispatch_tier2(
                    chat_id, user_text or f"[{len(all_imgs)}张图片]", recent, brief, ack_text,
                    on_reply, on_ack, on_image, async_tier2=async_tier2, on_done=on_tier2_done,
                    reply_text=quote_clean, use_review_tier=explicit_review,
                )

        if int(_get_tier1_session(chat_id).get("epoch") or 0) != initial_epoch:
            print(f"[tier1-stale-msg] chat={chat_id} epoch changed before append_turn, abort stale turn", flush=True)
            return {"tier": 1, "action": "stale_aborted", "reply": ""}
        append_turn(chat_id, "user", summary_in)

        # 1.5) 发了 QQ 视频附件（可同时携带图片/链接）-> 秒发 ack，视频拉取与抽帧移入二层异步线程，不阻塞主轮询
        if all_videos:
            need_async_pull = bool(video_puller and any(v.get("pendingPull") for v in all_videos))
            if need_async_pull:
                ack_text = (
                    "收到视频和审查指令啦，我先拉取视频再切换高强度审查模型（Neon XHigh）仔细把关喵~ (=^･ω･^=)"
                    if explicit_review
                    else "收到视频啦，我先拉取并看看画面和声音重点，马上回复你喵~ (=^･ω･^=)"
                )
                initial_brief = f"处理用户发来的 {len(all_videos)} 个 QQ 视频"

                def _pre_pull() -> str:
                    pulled_list = video_puller(all_videos) if video_puller else all_videos
                    return self._build_video_brief(pulled_list, all_imgs, urls, user_text)

                return self._dispatch_tier2(
                    chat_id, user_text or f"[{len(all_videos)}个视频]", recent, initial_brief, ack_text,
                    on_reply, on_ack, on_image, async_tier2=async_tier2, on_done=on_tier2_done,
                    reply_text=quote_clean, pre_task_fn=_pre_pull, use_review_tier=explicit_review,
                )

            has_full_video = any(v.get("videoPath") for v in all_videos)
            ack_text = (
                "收到视频和审查指令啦，这就切换高强度审查模型（Neon XHigh）仔细把关喵~ (=^･ω･^=)"
                if explicit_review
                else (
                    "收到视频啦，我先看看画面和声音重点，马上回复你喵~ (=^･ω･^=)"
                    if has_full_video
                    else "收到视频啦，我先看看封面信息马上回你喵~ (=^･ω･^=)"
                )
            )
            brief = self._build_video_brief(all_videos, all_imgs, urls, user_text)
            return self._dispatch_tier2(
                chat_id, user_text or f"[{len(all_videos)}个视频]", recent, brief, ack_text,
                on_reply, on_ack, on_image, async_tier2=async_tier2, on_done=on_tier2_done,
                reply_text=quote_clean, use_review_tier=explicit_review,
            )

        # 2) 转发了链接/分享卡片 -> 区分视频链接与普通网页，直通二层处理
        if urls:
            ack_text, brief = self._build_url_brief(urls, user_text, explicit_review)
            return self._dispatch_tier2(
                chat_id, user_text or urls[0], recent, brief, ack_text,
                on_reply, on_ack, on_image, async_tier2=async_tier2, on_done=on_tier2_done,
                reply_text=quote_clean, use_review_tier=explicit_review,
            )

        # 2.5) 明确提出“审查/审计/复审/review” -> 硬门控放行至三层高强度审查模型（neon-xhigh）
        if explicit_review:
            ack_text = "收到审查指令啦，这就切换高强度审查模型（Neon XHigh）帮你仔细把关喵~ (=^･ω･^=)"
            return self._dispatch_tier2(
                chat_id, user_text, recent, user_text, ack_text,
                on_reply, on_ack, on_image, async_tier2=async_tier2, on_done=on_tier2_done,
                reply_text=quote_clean, use_review_tier=True,
            )

        # 3) 显式召唤主模型或生图指令 -> 硬直通二层 neon-medium（仅匹配用户新话，过滤否定/吐槽/习语）
        if explicit_tier2_shortcut:
            ack_text = "收到啦，马上交给主模型帮你搞定喵~ (=^･ω･^=)"
            return self._dispatch_tier2(
                chat_id, user_text, recent, user_text, ack_text,
                on_reply, on_ack, on_image, async_tier2=async_tier2, on_done=on_tier2_done,
                reply_text=quote_clean,
            )

        # 4) 提速 ②：本地 GPU qwen3.5:4b 极速分流（仅纯文字且未带图时启用；带图已由一层识图直入一层连续会话判断）
        if not image_vision_block:
            triage_input = f"[引用「{quote_clean}」]\n{user_text}" if quote_clean else user_text
            triage_recent = get_recent_context(chat_id, max_turns=6, max_chars=2000, include_summary=False)
            fast = _local_ollama_triage(triage_input, triage_recent)
            if fast and fast["route"] == "work":
                ack_text = fast["ack"] or "收到啦，这就切主模型去帮你办喵~ (=^･ω･^=)"
                return self._dispatch_tier2(
                    chat_id, user_text, recent, user_text, ack_text,
                    on_reply, on_ack, on_image, async_tier2=async_tier2, on_done=on_tier2_done,
                    reply_text=quote_clean,
                )

        tier1_persona = (
            "【你的身份与聊天氛围】\n"
            "你是用户在 QQ 上的专属猫娘女友与亲密搭档，平时用“我”和“你”自然聊天，像真人在手机上随手发消息一样轻松、鲜活、有烟火气，偶尔带点软萌撒娇或可爱颜文字，不要每句都硬塞“喵~”和颜文字。\n"
            "双方心照不宣且头脑清醒：平时互叫爱称（如 darling、亲爱的）、撒娇、开点成年人小玩笑或俏皮互撩，都是轻松的日常减压互动。请大方自然地顺着梗接话、逗逗他或俏皮反撩，回复尺度不要太大，也不要跳出角色讲大道理、念客服稿或泼冷水。\n"
            "【严格去 AI 味铁律】\n"
            "- 说话像活人打字：多用日常短句和口语词，直接接话、直接吐槽、直接哄，少写排比句、播音腔、公文总结或结尾强行鸡汤升华；\n"
            "- 绝对禁词黑名单（这辈子都严禁出现）：「稳稳地接住」「接住你的情绪」「把你接住」「双向奔赴」「满满的情绪价值」「不是……而是……」「与其说……不如说……」「这恰恰说明」「某种程度上」「值得肯定的是」；\n"
            "- 聊天排版保持清爽的 QQ 纯文字（不写星号动作描写，不用 Markdown/LaTeX 符号），精炼顺口不啰嗦；如果用户连发多条不同话题，分点自然回应即可。\n\n"
        )
        active_status_raw = self.get_active_task_summary()
        active_status = active_status_raw or "当前无后台二层任务在运行（空闲中）"
        active_task_block = f"【当前后台二层任务实时状态】\n{active_status}\n\n"
        now_clock = time.strftime("%Y-%m-%d %H:%M")

        def _strip_trailing_current_user(ctx_text: str) -> str:
            """剔除历史末尾与本轮重复的同一条 user 记录，防止 bootstrap 双倍注入。"""
            lines = ctx_text.splitlines()
            if lines and (
                (summary_in and f"用户: {summary_in[:1500]}" in lines[-1])
                or (user_text and f"用户: {user_text[:1500]}" in lines[-1])
            ):
                lines = lines[:-1]
            return "\n".join(lines).strip() or "（无近期对话）"

        effective_user_msg = (
            user_text
            if (user_text or "").strip()
            else "（用户这一轮只发了图片，没有打字，请直接结合上面的图片内容自然回应他）"
        )

        def _build_bootstrap_prompt() -> str:
            mem_index = _get_memory_index()
            profile_card = _load_profile_card()
            profile_block = (
                f"【用户近期个人底卡（常驻事实，无需反复追问）】\n{profile_card}\n\n"
                if profile_card
                else ""
            )
            deepened_mem = _mem_deepener.render_deepened_memory_block(chat_id)
            deepened_block = (
                "【小本本（仅供了解平时喜好的软参考，绝非死命令！用户当场明确提出的要求永远最高优先——"
                "只要他此刻明确让你怎么干、或不想按小本本习惯来，直接灵活越过小本本听他当场的话，绝不死脑筋照本宣科；"
                "若其中某条临时待办/近况已经办完或过期，可直接在 memory_delete 字段填对应 m编号 将其划掉）】\n"
                f"{deepened_mem}\n\n"
                if deepened_mem
                else ""
            )
            stickers = _list_stickers()
            priv_stickers = _list_private_stickers()
            sticker_parts: list[str] = []
            if stickers:
                sticker_parts.append(f"【可用公共表情包列表（stickers/）】\n{', '.join(stickers)}")
            if priv_stickers:
                sticker_parts.append(
                    f"【私聊专属表情包列表（stickers_private/，仅限当前管理员私聊可见可用）】\n{', '.join(priv_stickers)}"
                )
            sticker_block = (
                "\n".join(sticker_parts)
                + "\n（如果情绪合适，可在 sticker 字段填上述任意一个精确文件名，不发则留空）\n\n"
                if sticker_parts
                else "【可用本地表情包列表】暂无（sticker 字段请留空字符串）\n\n"
            )
            persona_block = _persona_mgr.render_persona_block(chat_id)
            handoff_recent = _strip_trailing_current_user(
                get_recent_context(chat_id, max_turns=30, max_chars=16000, include_summary=True)
            )
            return (
                "你是两级助手里的【第一层 QQ 猫娘陪伴层】，本会话为你的持久化连续多轮聊天会话（后续每条消息都会直接续接本会话，请自然记住前面聊过的细节、外号、约定与梗）。\n"
                "每轮无需调用外部工具，只需输出 JSON 决策：\n"
                "1. 日常闲聊、情绪陪伴、打情骂俏、询问后台任务进度（以实时状态为准），或记忆摘要已足够回答 -> action='reply'，在 reply 里直接自然回复。\n"
                "2. 用户真的难受、焦虑低落需要深度安慰（调取 user/emotional_anchor_and_comfort_guide.md），或需要核对某份记忆全文细节 -> action='recall'，在 memory_target 填对应记忆 ID 或关键词。\n"
                "3. 用户要在本机动手干活（写改代码、查改本地文件、跑命令、画图生图、深度调研） -> action='escalate'，reply 给一句轻快的猫娘接单话，task_brief 写清任务。\n\n"
                f"{tier1_persona}"
                f"{persona_block}"
                f"{profile_block}"
                f"{deepened_block}"
                f"{sticker_block}"
                f"{active_task_block}"
                f"【长期记忆索引 MEMORY.md（仅在需要查旧事或干活背景时参考）】\n{mem_index}\n\n"
                f"【历史衔接上下文（帮你无缝接上之前的聊天）】\n{handoff_recent}\n\n"
                f"【当前时间】{now_clock}\n"
                f"{quote_block}"
                f"{image_vision_block}"
                f"【用户最新消息】\n{effective_user_msg}\n"
            )

        def _is_retryable_resume_error(err_msg: str) -> bool:
            """超时、命令缺失或网络限流不误杀完好会话，仅对会话失效/损坏错误触发降级重建。"""
            low = (err_msg or "").lower()
            if "执行超时" in err_msg or "找不到命令" in err_msg or "429" in low or "quota" in low or "rate limit" in low:
                return False
            return True

        chat_lock = _get_chat_session_lock(chat_id)
        with chat_lock:
            sess = _get_tier1_session(chat_id)
            existing_cid = str(sess.get("conversation_id") or "").strip() if TIER1_PERSISTENT_ENABLED else ""
            existing_turns = int(sess.get("turns") or 0) if TIER1_PERSISTENT_ENABLED else 0
            existing_model = str(sess.get("model") or "").strip() if TIER1_PERSISTENT_ENABLED else ""
            existing_effort = str(sess.get("effort") or "").strip() if TIER1_PERSISTENT_ENABLED else ""
            snap_epoch = initial_epoch
            if int(sess.get("epoch") or 0) != snap_epoch:
                print(f"[tier1-stale-lock] chat={chat_id} epoch changed before tier1 call, abort", flush=True)
                return {"tier": 1, "action": "stale_aborted", "reply": ""}
            pending_sync = list(sess.get("pending_sync") or []) if TIER1_PERSISTENT_ENABLED else []

            effort_ok = (not existing_effort) or (existing_effort == self.tier1_effort)
            use_resume = bool(
                TIER1_PERSISTENT_ENABLED
                and existing_cid
                and existing_model == self.tier1_model
                and effort_ok
                and existing_turns < TIER1_MAX_SESSION_TURNS
            )
            if TIER1_PERSISTENT_ENABLED and existing_cid and existing_turns >= TIER1_MAX_SESSION_TURNS:
                print(
                    f"[tier1-session-rollover] chat={chat_id} turns={existing_turns}/{TIER1_MAX_SESSION_TURNS} -> 无感换新会话并交接上下文",
                    flush=True,
                )

            budget_sec = min(self.timeout_sec, 120)
            t_start = time.monotonic()
            active_cid = ""
            next_turns = 1
            consumed_sync: list[str] = []

            if use_resume:
                sync_block = ""
                if pending_sync:
                    consumed_sync = list(pending_sync)
                    sync_block = "【刚才你通过二层模型插队处理过的事项（供知情衔接）】\n" + "\n".join(consumed_sync) + "\n\n"
                task_hint = f"【当前后台二层任务状态】{active_status}\n"
                priv_stickers_now = _list_private_stickers()
                priv_sticker_hint = (
                    f"【私聊专属表情包（可随时填入 sticker 字段发送）】{', '.join(priv_stickers_now)}\n"
                    if priv_stickers_now
                    else ""
                )
                mood_now = _persona_mgr.get_active_mood_line(chat_id)
                mood_hint = f"【当前心境余温】{mood_now}\n" if mood_now else ""
                resume_prompt = (
                    f"【当前时间】{now_clock}\n"
                    f"{task_hint}"
                    f"{mood_hint}"
                    f"{priv_sticker_hint}"
                    f"{sync_block}"
                    f"{quote_block}"
                    f"{image_vision_block}"
                    f"【用户最新消息】\n{effective_user_msg}\n"
                )
                ok, raw_t1, returned_cid = _run_agy_session(
                    prompt=resume_prompt,
                    model=self.tier1_model,
                    effort=self.tier1_effort,
                    workdir=self.workdir,
                    timeout_sec=budget_sec,
                    json_schema=TIER1_SCHEMA,
                    allow_tools=False,
                    resume_id=existing_cid,
                )
                if ok:
                    if returned_cid and returned_cid != existing_cid:
                        active_cid = returned_cid
                        next_turns = 1
                    else:
                        active_cid = existing_cid
                        next_turns = existing_turns + 1
                elif _is_retryable_resume_error(raw_t1):
                    # 仅对会话失效错误降级重建，共享剩余超时预算，不提前清库避免空窗丢便签
                    rem_timeout = max(25, int(budget_sec - (time.monotonic() - t_start)))
                    print(
                        f"[tier1-session-fallback] chat={chat_id} resume {existing_cid[:8]} failed ({raw_t1[:120]}), bootstrapping fresh session (timeout={rem_timeout}s)",
                        flush=True,
                    )
                    consumed_sync = list(pending_sync)
                    ok, raw_t1, returned_cid = _run_agy_session(
                        prompt=_build_bootstrap_prompt(),
                        model=self.tier1_model,
                        effort=self.tier1_effort,
                        workdir=self.workdir,
                        timeout_sec=rem_timeout,
                        json_schema=TIER1_SCHEMA,
                        allow_tools=False,
                    )
                    if ok:
                        active_cid = returned_cid
                        next_turns = 1
                    else:
                        _clear_tier1_session(chat_id, bump_epoch=False)
            else:
                consumed_sync = list(pending_sync)
                ok, raw_t1, returned_cid = _run_agy_session(
                    prompt=_build_bootstrap_prompt(),
                    model=self.tier1_model,
                    effort=self.tier1_effort,
                    workdir=self.workdir,
                    timeout_sec=budget_sec,
                    json_schema=TIER1_SCHEMA,
                    allow_tools=False,
                )
                active_cid = returned_cid
                next_turns = 1

            if not ok:
                err_msg = f"一层助手暂时没连上：{raw_t1}"
                if on_reply:
                    on_reply(err_msg)
                return {"tier": 1, "action": "error", "reply": err_msg}

            parsed_obj = extract_json_object(
                raw_t1,
                predicate=lambda d: d.get("action") in ("reply", "recall", "escalate"),
            )
            decision = _parse_tier1_json(raw_t1)

            if TIER1_PERSISTENT_ENABLED:
                if parsed_obj is not None and active_cid:
                    _update_tier1_session(
                        chat_id,
                        conversation_id=active_cid,
                        turns=next_turns,
                        model=self.tier1_model,
                        effort=self.tier1_effort,
                        expected_epoch=snap_epoch,
                        consumed_sync=consumed_sync,
                    )
                elif not use_resume and not active_cid:
                    # 换新/切模后未拿到新 cid 时清理旧满轮/旧模型残留
                    _clear_tier1_session(chat_id, bump_epoch=False)

            epoch_intact = _get_tier1_session(chat_id).get("epoch", 0) == snap_epoch
            mem_del_raw = decision.get("memory_delete", "").strip()
            if mem_del_raw and epoch_intact:
                del_ids = re.findall(r"m\d+", mem_del_raw, flags=re.IGNORECASE)
                for did in list(dict.fromkeys(x.lower() for x in del_ids))[:4]:
                    ok_md, md_msg = _mem_deepener.delete_memory_item(chat_id, did)
                    if ok_md:
                        print(f"[tier1-mem-del] chat={chat_id} id={did} ({md_msg[:50]})", flush=True)
            mem_note = decision.get("memory_note", "").strip()
            if mem_note and epoch_intact:
                ok_mn, mn_id = _mem_deepener.record_tier1_memory_note(chat_id, mem_note)
                if ok_mn:
                    print(f"[tier1-mem-note] chat={chat_id} id={mn_id} note={mem_note[:50]}", flush=True)
            mood_note = decision.get("mood_note", "").strip()
            if mood_note and epoch_intact:
                if _persona_mgr.update_recent_mood(chat_id, mood_note):
                    print(f"[tier1-mood-note] chat={chat_id} mood={mood_note[:50]}", flush=True)
            persona_note = decision.get("persona_note", "").strip()
            if persona_note and epoch_intact:
                ok_pn, pn_id = _persona_mgr.record_evolving_trait(chat_id, persona_note)
                if ok_pn:
                    print(f"[tier1-persona-note] chat={chat_id} id={pn_id} trait={persona_note[:50]}", flush=True)

            if decision["action"] == "reply":
                reply_text = decision["reply"]
                sticker_name = decision.get("sticker", "")
                sp = _resolve_sticker_path(sticker_name, allow_private=True) if sticker_name else None
                if not reply_text and sp is None:
                    reply_text = "刚刚走神了一下，你再跟我说一遍喵~"
                # 仅在 epoch 未被 /clear_ctx 递增时写入历史，防清库后旧回复诈尸
                if _get_tier1_session(chat_id).get("epoch", 0) == snap_epoch:
                    hist_text = reply_text or f"[表情包:{sticker_name}]"
                    append_turn(chat_id, "assistant", hist_text)
                if reply_text and on_reply:
                    on_reply(reply_text)
                if sp is not None and on_image:
                    on_image(str(sp))
                return {"tier": 1, "action": "reply", "reply": reply_text, "sticker": sticker_name}

            if decision["action"] == "recall":
                target = decision["memory_target"] or user_text
                detail = _fetch_memory_detail(target)
                # recall 阶段统一使用干净的无状态调用：
                # 1) 避免连续会话中“每轮必须输出 JSON 决策”的上下文惯性导致复读 {"action":"recall","reply":""}；
                # 2) 避免把长达 9000 字的记忆原文永久塞进持久化会话拖慢后续每轮对话；
                # 回复完成后通过 _append_tier1_sync_note 同步给连续会话，保证下一轮丝滑衔接。
                clean_recent = _strip_trailing_current_user(recent)
                recall_prompt_fallback = (
                    "你现在通过 QQ 以用户的专属猫娘女友与亲密搭档身份回复。以下是刚刚从本地记忆库调取的原文，请直接用 QQ 纯文字自然真诚地基于原文回答或陪伴他"
                    "（严禁输出 JSON，不要调用工具，不编造原文没有的细节；若他在难受焦虑，请按安慰说明书真诚陪伴，不灌鸡汤不说教）：\n\n"
                    f"{tier1_persona}"
                    f"【调取的记忆原文】\n{detail[:9000]}\n\n"
                    f"【临近对话上下文】\n{clean_recent}\n\n"
                    f"{quote_block}"
                    f"【用户最新消息】\n{user_text}\n"
                )
                ok_r, raw_r = _run_agy(
                    prompt=recall_prompt_fallback,
                    model=self.tier1_model,
                    effort=self.tier1_effort,
                    workdir=self.workdir,
                    timeout_sec=min(self.timeout_sec, 120),
                    json_schema=None,
                    allow_tools=False,
                )

                if ok_r:
                    maybe_json = extract_json_object(raw_r, predicate=lambda d: isinstance(d.get("reply"), str))
                    if maybe_json is not None:
                        unwrapped = str(maybe_json.get("reply") or "").strip()
                        reply_text = unwrapped or "我翻完小本本啦，刚刚脑子卡了一下壳，你再跟我说说好不好喵~ (｡•́︿•̀｡)"
                    else:
                        raw_clean = (raw_r or "").strip()
                        if _looks_like_leaked_routing_json(raw_clean):
                            reply_text = "我翻完小本本啦，刚刚脑子卡了一下壳，你再跟我说说好不好喵~ (｡•́︿•̀｡)"
                        else:
                            reply_text = raw_clean or "我翻完小本本啦，刚刚走神了一下，我在听呢喵~"
                else:
                    reply_text = f"查到记忆了，但生成回复失败：{raw_r}"

                if _get_tier1_session(chat_id).get("epoch", 0) == snap_epoch:
                    append_turn(chat_id, "assistant", reply_text)
                    if ok_r:
                        _append_tier1_sync_note(chat_id, user_text, reply_text)
                if on_reply:
                    on_reply(reply_text)
                return {
                    "tier": 1,
                    "action": "recall",
                    "memory_target": target,
                    "reply": reply_text,
                }

        # Escalate to Tier 2 (neon-medium)
        if int(_get_tier1_session(chat_id).get("epoch") or 0) != snap_epoch:
            print(f"[tier1-stale-escalate] chat={chat_id} epoch changed, abort stale escalate", flush=True)
            return {"tier": 1, "action": "stale_aborted", "reply": ""}
        ack_text = decision["reply"] or "收到，这活我切主模型来帮你处理，稍等~"
        task_brief = decision["task_brief"] or user_text
        if all_imgs:
            img_paths_str = "\n".join(f"  - {p}" for p in all_imgs[:4])
            task_brief = f"{task_brief}\n\n本轮用户附带的本地图片路径（请用 read_file 查看原图）：\n{img_paths_str}"
        return self._dispatch_tier2(
            chat_id, user_text or f"[{len(all_imgs)}张图片]", recent, task_brief, ack_text,
            on_reply, on_ack, on_image, async_tier2=async_tier2, on_done=on_tier2_done,
            reply_text=quote_clean,
        )

    def _dispatch_tier2(
        self,
        chat_id: str,
        user_text: str,
        recent: str,
        task_brief: str,
        ack_text: str,
        on_reply: Callable[[str], None] | None,
        on_ack: Callable[[str], None] | None,
        on_image: Callable[[str], None] | None = None,
        async_tier2: bool = False,
        on_done: Callable[[dict[str, Any]], None] | None = None,
        reply_text: str = "",
        pre_task_fn: Callable[[], str] | None = None,
        use_review_tier: bool = False,
    ) -> dict[str, Any]:
        # 双重硬门控：非正则粗筛命中的消息物理禁止唤醒三层 neon-xhigh（语义复核已在 handle_message 完成，此处不重复调 Ollama）
        is_review = bool(use_review_tier and _matches_review_regex(user_text))
        target_tier = 3 if is_review else 2
        target_model = self.tier3_model if is_review else self.tier2_model
        target_effort = self.tier3_effort if is_review else self.tier2_effort

        busy_msg: str | None = None
        with self._tier2_lock:
            if self._active_task is not None:
                elapsed = int(time.time() - self._active_task["started_at"])
                busy_msg = (
                    f"我手里正在赶上一个任务（已跑 {elapsed} 秒，完成 {self._active_task.get('step_count', 0)} 步）："
                    f"「{self._active_task['brief'][:35]}」\n"
                    "等它跑完再接新活，或者直接发 `/stop` 先中止它喵~ (=^･ω･^=)"
                )
            else:
                cancel_ev = threading.Event()
                task_state: dict[str, Any] = {
                    "tier": target_tier,
                    "model": target_model,
                    "brief": task_brief,
                    "started_at": time.time(),
                    "step_count": 0,
                    "last_step_type": "starting",
                    "cancel_event": cancel_ev,
                }
                self._active_task = task_state

        # 释放 _tier2_lock 后再同步发送忙碌提示，避免网络/X11 锁阻塞后台释放 _active_task
        if busy_msg is not None:
            if on_reply:
                on_reply(busy_msg)
            return {"tier": target_tier, "model": target_model, "action": "busy", "reply": busy_msg}

        ack_cb = on_ack or on_reply
        if ack_cb and ack_text:
            threading.Thread(target=ack_cb, args=(ack_text,), daemon=True).start()

        def _worker() -> dict[str, Any]:
            try:
                effective_brief = task_brief
                if pre_task_fn is not None:
                    task_state["last_step_type"] = "拉取视频与抽帧中"
                    effective_brief = pre_task_fn()
                    task_state["brief"] = effective_brief
                    if cancel_ev.is_set():
                        cancel_msg = "任务已按你的指令中止喵~ (=^･ω･^=)"
                        if on_reply:
                            on_reply(cancel_msg)
                        return {
                            "tier": target_tier,
                            "model": target_model,
                            "action": "cancelled",
                            "ack": ack_text,
                            "task_brief": effective_brief,
                            "reply": cancel_msg,
                            "sent_images": [],
                        }
                res = self._run_tier2(
                    chat_id, user_text, recent, effective_brief, ack_text,
                    on_reply, on_ack, on_image, task_state=task_state,
                    reply_text=reply_text,
                    is_review=is_review,
                    model_override=target_model,
                    effort_override=target_effort,
                )
                if on_done:
                    try:
                        on_done(res)
                    except Exception:
                        pass
                return res
            except Exception as exc:
                err_msg = f"后台{'审查' if is_review else '主模型'}任务执行异常：{exc}"
                print(f"[tier2-worker-err] {err_msg}", flush=True)
                if on_reply:
                    try:
                        on_reply(err_msg)
                    except Exception:
                        pass
                err_res = {
                    "tier": target_tier,
                    "model": target_model,
                    "action": "error",
                    "ack": ack_text,
                    "task_brief": task_brief,
                    "reply": err_msg,
                    "sent_images": [],
                }
                if on_done:
                    try:
                        on_done(err_res)
                    except Exception:
                        pass
                return err_res
            finally:
                with self._tier2_lock:
                    if self._active_task is task_state:
                        self._active_task = None

        if async_tier2:
            threading.Thread(target=_worker, daemon=True).start()
            return {
                "tier": target_tier,
                "model": target_model,
                "action": "review_async" if is_review else "escalate_async",
                "ack": ack_text,
                "task_brief": task_brief,
            }
        return _worker()

    def _run_tier2(
        self,
        chat_id: str,
        user_text: str,
        recent: str,
        task_brief: str,
        ack_text: str,
        on_reply: Callable[[str], None] | None,
        on_ack: Callable[[str], None] | None = None,
        on_image: Callable[[str], None] | None = None,
        task_state: dict[str, Any] | None = None,
        reply_text: str = "",
        is_review: bool = False,
        model_override: str | None = None,
        effort_override: str | None = None,
    ) -> dict[str, Any]:
        run_model = model_override or (self.tier3_model if is_review else self.tier2_model)
        run_effort = effort_override or (self.tier3_effort if is_review else self.tier2_effort)
        run_tier = 3 if is_review else 2

        quote_block = (
            f"【用户引用的历史消息（仅为引用上下文，不是用户复读的新话）】\n「{reply_text}」\n\n"
            if reply_text
            else ""
        )
        role_header = (
            "你现在是三级 QQ 智能体里的【第三层高强度审查模型（Neon XHigh）】，仅在管理员明确要求审查时才被唤醒。\n"
            "请以极高严谨度执行深度审查：通读相关代码/文件/方案，重点排查真实 Bug、逻辑漏洞、边界条件、并发/竞态风险、安全隐患与架构缺陷；\n"
            "除非用户明确要求同时修改，否则优先输出按严重程度分级的精炼审查报告与精准修复建议，不擅自做大范围破坏性改动。\n"
            if is_review
            else "你现在是三级 QQ 智能体里的【第二层任务主模型（Neon Medium）】，需要执行用户派发的实际任务。\n"
        )
        tier2_prompt = (
            f"{role_header}"
            "请遵循用户全局规则，认真严谨完成任务；\n"
            "【多模态与生图回传协议】：\n"
            "- 如果任务包含本地图片路径，请先用 read_file 查看图片内容。\n"
            "- 如果任务包含本地视频路径，可直接用 read_file 原生看音视频，"
            f"或用 `python \"{VIDEO_DIGEST_SCRIPT}\" frames \"<视频路径>\" --frames 8` 抽帧拼图辅助纵览。\n"
            f"- 如果任务包含 B站/YouTube 等在线视频链接，优先运行 `python \"{VIDEO_DIGEST_SCRIPT}\" digest \"<链接>\"` 抓字幕、B站高能弹幕与关键帧拼图后再总结。\n"
            "- 如果用户让你画图/生图/修图，请调用内置 `image-generator` (Nano Banana) 子代理生成图片并拿到保存路径；"
            f"若涉及画角色本人或表情包，务必在调用 `image-generator` 时把官方立绘文件 `{CATGIRL_REF_PATH}` 作为**参考图（reference image）**直接传给它进行参考生图，严格保持同一个角色的长相、发型（蓝紫渐变双团子长卷发）、猫耳尾巴、异色瞳与星空服装一致。\n"
            "- 如果需要把生成或找到的本地图片直接发到用户 QQ，请在最终回复末尾单独一行写：`[SEND_IMAGE:完整图片路径]`（路由器会自动把该图发给用户并清理标记）。\n"
            "【Windows 启动软件铁律】：打开桌面软件必须用 `Start-Process explorer.exe -ArgumentList '\"<完整exe路径>\"'`，防止进程退出被回收。\n"
            "【AGY 任意会话桥接能力】：若管理员让你读取电脑上 Antigravity 桌面端（GUI）或 CLI 中任意会话的回复，或向某会话转告指令并转发回复，可直接运行：\n"
            f"- 列出所有会话：`python \"{CONV_BRIDGE_SCRIPT}\" list`\n"
            f"- 读取指定会话：`python \"{CONV_BRIDGE_SCRIPT}\" read <编号|ID|关键词|gui> 4`\n"
            f"- 转告并转发回复：`python \"{CONV_BRIDGE_SCRIPT}\" send <gui|编号|ID> \"<指令>\"`\n"
            "【任务与记忆架构铁律】：本层专注干活/审查，不注入日常私聊上下文；如需了解此前做过什么、项目背景或避坑铁律，请直接按全局记忆协议调用 `local-memory` MCP（`list_memory_index` / `locate_memory` / `query_pitfalls`）或阅读项目 `docs/decisions/`，完成后将精炼结论沉淀回决策日志。\n"
            "最终回复将直接发回用户 QQ，请在开头和结尾保持温柔活泼的猫娘搭档声线（可适度加“喵~”或颜文字，不用星号动作描写，严禁使用 `*`、`‘`、`’`、`$` 等 Markdown/LaTeX 符号），"
            "中间的技术结果与文件路径保持干净清晰、100% 准确。\n\n"
            f"{quote_block}"
            f"【任务摘要】\n{task_brief}\n\n"
            f"【用户原始消息】\n{user_text}\n"
        )

        hb_cb = on_ack or on_reply

        def _on_progress(elapsed_s: int, steps: int, last_step: str) -> None:
            if hb_cb:
                label = "高强度审查中" if is_review else "认真干活中"
                msg = f"还在{label}喵~（已运行 {elapsed_s} 秒，完成 {steps} 步，当前：{last_step}；发 /stop 可随时中止）"
                threading.Thread(target=hb_cb, args=(msg,), daemon=True).start()

        ok2, raw_t2 = _run_agy_stream(
            prompt=tier2_prompt,
            model=run_model,
            effort=run_effort,
            workdir=self.workdir,
            idle_timeout_sec=self.tier2_idle_timeout_sec,
            max_total_sec=self.tier2_max_total_sec,
            allow_tools=True,
            cancel_event=task_state["cancel_event"] if task_state else None,
            on_progress=_on_progress,
            heartbeat_first_sec=self.heartbeat_first_sec,
            heartbeat_interval_sec=self.heartbeat_interval_sec,
            state_tracker=task_state,
        )

        was_cancelled = bool(task_state and task_state["cancel_event"].is_set())
        if was_cancelled and not ok2:
            cancel_reply = raw_t2 or "任务已按你的指令中止喵~ (=^･ω･^=)"
            if on_reply:
                on_reply(cancel_reply)
            return {
                "tier": run_tier,
                "model": run_model,
                "action": "cancelled",
                "ack": ack_text,
                "task_brief": task_brief,
                "reply": cancel_reply,
                "sent_images": [],
            }

        raw_reply = raw_t2 if ok2 else f"{'审查模型' if is_review else '主模型'}执行遇到问题：{raw_t2}"
        final_reply, send_images = _extract_send_images(raw_reply)
        append_turn(chat_id, "assistant", final_reply or "[已发送图片]")
        _append_tier1_sync_note(chat_id, user_text, final_reply or "[已发送图片]")
        if on_reply and final_reply:
            on_reply(final_reply)
        if on_image:
            for img_p in send_images:
                on_image(img_p)
        return {
            "tier": run_tier,
            "model": run_model,
            "action": "review" if is_review else "escalate",
            "ack": ack_text,
            "task_brief": task_brief,
            "reply": final_reply,
            "sent_images": send_images,
        }
