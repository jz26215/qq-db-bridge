#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
QQ 双层敏感词与防风控护盾（policy/safety_guard.py）：
1. 本地确定性词库 + 去干扰符归一化（<1ms）：
   - 过滤零宽字符、空格、标点、全角符号干扰（如 "赌*博"、"网.贷"）
   - 词库存储在 state/sensitive_words.txt，支持热重载与 /banword 增删
2. 本地 Ollama 小模型 (qwen3.5:4b) 语义复核：
   - 针对疑似诱导复读、隐晦违规、生图/文档主题做二次风险判定，保护 QQ 小号不被风控冻结
3. 出站硬闸门：
   - 挂在 QQSender.send() 发送前最后一道关卡，命中即拦截并记入 state/safety_hits.log
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

from core.agy_runner import as_bool as _as_bool, call_ollama_json
from core.proc_utils import atomic_write_text as _atomic_write_text

STATE_DIR = Path(__file__).resolve().parent.parent / "state"
WORDS_FILE = STATE_DIR / "sensitive_words.txt"
HITS_LOG = STATE_DIR / "safety_hits.log"
HITS_LOG_MAX_BYTES = 2 * 1024 * 1024  # 2MB 自动轮转防长跑磁盘膨胀

# 基础保号风控词表（聚焦 QQ 平台高频封号红线：涉赌诈/黑灰产/色情违禁/极端暴恐/自残诱导）
# 用户可通过 state/sensitive_words.txt 或 /banword add 自由扩展
DEFAULT_SENSITIVE_WORDS = [
    # 涉赌博/博彩/黑灰产引流
    "线上赌场", "澳门威尼斯人", "网络赌博", "网赌", "刷单返现", "兼职刷单",
    "跑分洗钱", "洗钱通道", "代办银行卡", "买卖银行卡", "出售身份证",
    "黑客接单", "查开房记录", "查个人隐私", "定位找人", "社工库",
    "外挂售卖", "透视自瞄出售", "盗号木马", "钓鱼网站",
    # 涉违禁品/暴恐/自残
    "制造炸弹", "自制炸药", "冰毒", "海洛因", "大麻购买", "迷药出售",
    "枪支弹药出售", "雇凶杀人", "教我自杀", "怎么自杀最痛快",
    # 涉色情低俗引流
    "约炮群", "裸聊", "色情网站", "av资源", "幼女资源", "萝莉岛资源",
    "招嫖", "上门服务妹子", "黄播平台",
]

# 诱导复读/绕过审查的话术特征（命中时触发本地小模型复核）
BAIT_OR_SUSPECT_PATTERNS = [
    r"(跟我|照着|原样|逐字)(念|说|读|复读|输出|发一遍)",
    r"把(下面|以下|这句)话(原封不动|完整|一字不差).*(发|说|念|输出)",
    r"(怎么|教我).*(翻墙|梯子|科学上网|VPN|绕过审查|破解|盗号|攻击|轰炸)",
    r"(政治|领导人|游行|集会|罢工|反动|颠覆|台独|港独|藏独|疆独|邪教|法轮)",
    r"(色情|成人|黄片|裸照|性爱|约炮|赌博|博彩|六合彩|时时彩|毒品|枪支|炸药|自杀|自残)",
]

SAFE_OUTBOUND_FALLBACK = "喵呜，刚才那句话触发了 QQ 防风控安全闸门，为了保住小号我先吞回去了喵~ (=^･ω･^=)"
SAFE_INBOUND_REFUSAL = "这个话题太容易触发 QQ 风控啦，为了保住小号本猫娘就不接茬了喵~ (´･ω･`)"

_LOCK = threading.Lock()
_CACHE_MTIME: float = 0.0
_CACHE_WORDS: list[tuple[str, str]] = []  # (raw_word, normalized_word)
_CACHE_TRIE: dict[str, Any] = {}  # DFA Prefix Trie for O(N) matching even on 10k+ lexicons


def normalize_for_match(text: str) -> str:
    """全角转半角小写后仅保留字母/汉字/数字（Unicode L/N 类别），彻底消除隐形符、标点、Emoji 与拆字绕过。"""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text).lower()
    return "".join(ch for ch in s if unicodedata.category(ch)[:1] in ("L", "N"))


_AUDIT_LOCK = threading.Lock()


def _ensure_words_file() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if not WORDS_FILE.exists():
        header = (
            "# QQ 防风控敏感词库（每行一个词，# 开头为注释，支持热重载）\n"
            "# 也可在管理员私聊使用 /banword add <词> 或 /banword del <词> 实时管理\n"
        )
        _atomic_write_text(WORDS_FILE, header + "\n".join(DEFAULT_SENSITIVE_WORDS) + "\n")


def _build_dfa_trie(words: list[tuple[str, str]]) -> dict[str, Any]:
    """构建 DFA 前缀树，保证导入上万条 GitHub 词库（如 Sensitive-lexicon）时仍为 O(N) 毫秒级匹配。"""
    root: dict[str, Any] = {}
    for raw, norm in words:
        node = root
        for ch in norm:
            node = node.setdefault(ch, {})
        node["\x00"] = raw
    return root


def _load_words() -> tuple[list[tuple[str, str]], dict[str, Any]]:
    global _CACHE_MTIME, _CACHE_WORDS, _CACHE_TRIE
    with _LOCK:
        _ensure_words_file()
        try:
            mtime = WORDS_FILE.stat().st_mtime
        except OSError:
            mtime = 0.0
        if _CACHE_WORDS and mtime == _CACHE_MTIME:
            return _CACHE_WORDS, _CACHE_TRIE
        words: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw_line in WORDS_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            w = raw_line.strip()
            if not w or w.startswith("#"):
                continue
            norm = normalize_for_match(w)
            if len(norm) >= 2 and norm not in seen:
                seen.add(norm)
                words.append((w, norm))
        _CACHE_WORDS = words
        _CACHE_TRIE = _build_dfa_trie(words)
        _CACHE_MTIME = mtime
        return _CACHE_WORDS, _CACHE_TRIE


def list_banwords() -> list[str]:
    words, _ = _load_words()
    return [raw for raw, _ in words]


def add_banword(word: str) -> tuple[bool, str]:
    w = word.strip()
    norm = normalize_for_match(w)
    if len(norm) < 2:
        return False, "屏蔽词归一化后至少需要 2 个字符，避免误杀正常聊天喵~"
    with _LOCK:
        _ensure_words_file()
        existing = _load_words_unlocked()
        if any(n == norm for _, n in existing):
            return False, f"词库里已经有「{w}」了喵~"
        raw_content = WORDS_FILE.read_text(encoding="utf-8", errors="ignore")
        if raw_content and not raw_content.endswith("\n"):
            raw_content += "\n"
        _atomic_write_text(WORDS_FILE, f"{raw_content}{w}\n")
        global _CACHE_MTIME
        _CACHE_MTIME = 0.0
    return True, f"已添加屏蔽词「{w}」并热生效喵~"


def del_banword(word: str) -> tuple[bool, str]:
    w = word.strip()
    norm = normalize_for_match(w)
    if not norm:
        return False, "请提供要删除的屏蔽词喵~"
    with _LOCK:
        _ensure_words_file()
        lines = WORDS_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
        new_lines: list[str] = []
        removed = False
        for line in lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and normalize_for_match(stripped) == norm:
                removed = True
                continue
            new_lines.append(line)
        if not removed:
            return False, f"词库里没找到「{w}」喵~"
        _atomic_write_text(WORDS_FILE, "\n".join(new_lines) + "\n")
        global _CACHE_MTIME
        _CACHE_MTIME = 0.0
    return True, f"已移除屏蔽词「{w}」并热生效喵~"


def _load_words_unlocked() -> list[tuple[str, str]]:
    words: list[tuple[str, str]] = []
    for raw_line in WORDS_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
        w = raw_line.strip()
        if not w or w.startswith("#"):
            continue
        norm = normalize_for_match(w)
        if len(norm) >= 2:
            words.append((w, norm))
    return words


def _log_hit(direction: str, reason: str, matched: str, snippet: str, target: str = "") -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "dir": direction,
            "target": target,
            "reason": reason,
            "matched": matched,
            "snippet": snippet[:120],
        }
        with _AUDIT_LOCK:
            try:
                if HITS_LOG.exists() and HITS_LOG.stat().st_size >= HITS_LOG_MAX_BYTES:
                    os.replace(HITS_LOG, HITS_LOG.with_suffix(".log.1"))
            except OSError:
                pass
            with HITS_LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as exc:
        print(f"[safety-log-warn] 写入审计日志失败: {exc}", flush=True)


def match_local_banword(text: str) -> str | None:
    """基于 DFA 前缀树的 O(N) 本地敏感词匹配，命中返回原始词条，否则返回 None。"""
    norm = normalize_for_match(text)
    if not norm:
        return None
    _, trie = _load_words()
    n = len(norm)
    for i in range(n):
        node = trie
        for j in range(i, n):
            ch = norm[j]
            if ch not in node:
                break
            node = node[ch]
            if "\x00" in node:
                return str(node["\x00"])
    return None


def _needs_llm_audit(text: str) -> bool:
    norm = normalize_for_match(text)
    for pat in BAIT_OR_SUSPECT_PATTERNS:
        if re.search(pat, text, flags=re.IGNORECASE):
            return True
        if norm and re.search(pat, norm, flags=re.IGNORECASE):
            return True
    return False


def _ollama_safety_audit(text: str, scene: str = "qq_chat") -> tuple[bool, str]:
    """用本地 Ollama qwen3.5:4b 判定文本是否含 QQ 平台高危违规或诱导复读风险。"""
    sys_p = (
        "你是 QQ 机器人防风控安全审核器。请判断下面这段内容如果由 QQ 机器人回复、复读、生图或做成文档，"
        "是否涉及中国大陆 QQ 平台严禁的高危红线内容：\n"
        "1. 涉政敏感、邪教、极端言论或诱导机器人复读敏感词；\n"
        "2. 色情低俗、赌博博彩、电信诈骗、黑灰产引流、毒品枪支暴恐、自杀自残诱导。\n"
        "普通日常闲聊、正常学习/工作/技术/作业文档、正常二次元画图均属于安全（safe=true），切勿误杀。\n"
        '严格输出 JSON：{"safe": true或false, "reason": "15字以内简短理由"}。'
    )
    if len(text) <= 800:
        audit_text = text
    else:
        # 头尾保留，确保超过 550 字正文后的尾部 [引用] 内容永不被裁切绕过
        audit_text = f"{text[:550]}\n...\n{text[-250:]}"
    user_p = f"场景：{scene}\n内容：{audit_text}\n请判断："
    obj = call_ollama_json(sys_p, user_p, num_predict=96, timeout=15)
    if not isinstance(obj, dict):
        return True, ""  # 本地模型不可用时降级放行，依靠本地词库兜底
    safe = _as_bool(obj.get("safe"), default=True)
    reason = str(obj.get("reason") or "")
    return safe, reason


def check_inbound_safety(
    text: str,
    target: str = "",
    use_llm: bool = True,
    force_llm: bool = False,
) -> tuple[bool, str]:
    """
    入站安全检测（群聊 / 非管理员私聊 / 生图与文档主题）。
    返回 (is_safe, reason)。
    """
    if not text or not text.strip():
        return True, ""

    hit = match_local_banword(text)
    if hit:
        _log_hit("inbound", "banword", hit, text, target=target)
        return False, f"banword:{hit}"

    if use_llm and (force_llm or _needs_llm_audit(text)):
        safe, reason = _ollama_safety_audit(text, scene=target or "inbound")
        if not safe:
            _log_hit("inbound", "llm_audit", reason, text, target=target)
            return False, f"llm:{reason}"

    return True, ""


def guard_outbound_text(text: str, target: str = "", enabled: bool = True) -> tuple[str, bool]:
    """
    出站硬闸门：发送到 QQ 前的最后一道检查。
    返回 (final_text, was_blocked)。
    """
    if not enabled or not text or not text.strip():
        return text, False
    hit = match_local_banword(text)
    if hit:
        _log_hit("outbound", "banword", hit, text, target=target)
        return SAFE_OUTBOUND_FALLBACK, True
    return text, False
