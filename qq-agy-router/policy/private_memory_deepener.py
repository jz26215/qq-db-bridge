#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
管理员私聊自动记忆加深模块（Frequency-based Memory Consolidation & Promotion）：
- 解决静态底卡 (private_profile_card.txt) 无法随日常聊天自然生长、120 轮换新或滚窗后反复提及的梗/习惯/近况逐渐变淡的问题；
- 核心机制：
  1. 候选观察池 (candidate, count=1) -> 反复提及 (count>=2) 或用户显式要求记住 (explicit=True) -> 自动晋升为长期加深记忆 (promoted)；
  2. 分两类维护：stable（稳定默契/专属梗/爱称/偏好/雷点，极慢衰减）与 recent（近期动态/在忙的事/短期约定，自然新旧交替）；
  3. 后台异步调用本地免费 Ollama (qwen3.5:4b) 执行单轮 ADD / REINFORCE / UPDATE 合并提炼，不阻塞聊天也不消耗云端额度；
  4. 代码层执行 valid_ids 强校验 + 字符 bigram 相似度二次去重 + 寒暄垃圾过滤 + 上限温和衰减，杜绝 4B 小模型编造 ID 或重复膨胀。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any

from core.agy_runner import STATE_DIR, as_bool, call_ollama_json
from core.proc_utils import atomic_write_json, env_int as _env_int, read_json_safe


DEEPENED_MEM_FILE = STATE_DIR / "private_learned_memories.json"
DEEPEN_ENABLED = as_bool(os.environ.get("AGY_MEMORY_DEEPEN_ENABLED", "1"), default=True)
AUTO_OLLAMA_DEEPEN = as_bool(os.environ.get("AGY_MEMORY_AUTO_OLLAMA", "0"), default=False)
DEEPEN_EVERY_MSGS = _env_int("AGY_MEMORY_DEEPEN_EVERY_MSGS", 10, minimum=4)
MAX_PROMOTED_ITEMS = _env_int("AGY_MEMORY_MAX_PROMOTED", 20, minimum=6)
MAX_CANDIDATE_ITEMS = _env_int("AGY_MEMORY_MAX_CANDIDATES", 25, minimum=6)
PROMOTE_THRESHOLD = _env_int("AGY_MEMORY_PROMOTE_THRESHOLD", 2, minimum=2)
CANDIDATE_TTL_DAYS = _env_int("AGY_MEMORY_CANDIDATE_TTL_DAYS", 14, minimum=3)

_MEM_LOCK = threading.RLock()
_INFLIGHT: set[str] = set()
_INFLIGHT_LOCK = threading.Lock()

# 显式要求记住的轻量触发词（命中时无需等满 N 条，后台立即提炼）
_EXPLICIT_REMEMBER_RE = re.compile(
    r"(?:帮我记住|给我记住|你记住|记住这个|记一下|记在小本本|写进小本本|别忘了我|以后都要记住|以后记得叫我)",
    flags=re.IGNORECASE,
)

# 过滤毫无信息量的寒暄垃圾
_JUNK_EXACT = {
    "好的", "好哒", "嗯嗯", "嗯", "哦", "哦哦", "哈哈", "哈哈哈", "谢谢", "感谢",
    "晚安", "早安", "午安", "收到", "明白", "知道了", "ok", "okay", "行", "行吧",
}
_NORM_STRIP_RE = re.compile(r"[\s，。！？；：、,.!?;:\"'`~～()（）\[\]【】<>《》\-_]+")


def matches_explicit_remember(text: str) -> bool:
    return bool(_EXPLICIT_REMEMBER_RE.search((text or "").strip()))


def _norm_text(s: str) -> str:
    return _NORM_STRIP_RE.sub("", (s or "").strip().lower())


def _char_bigrams(s: str) -> set[str]:
    ns = _norm_text(s)
    if len(ns) < 2:
        return {ns} if ns else set()
    return {ns[i : i + 2] for i in range(len(ns) - 1)}


def _text_similarity(a: str, b: str) -> float:
    na, nb = _norm_text(a), _norm_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if len(na) >= 6 and len(nb) >= 6 and (na in nb or nb in na):
        return 0.85
    ba, bb = _char_bigrams(na), _char_bigrams(nb)
    if not ba or not bb:
        return 0.0
    inter = len(ba & bb)
    union = len(ba | bb)
    return inter / union if union else 0.0


def _is_valid_fact_text(text: str) -> bool:
    s = " ".join((text or "").split()).strip()
    if len(s) < 4 or len(s) > 100:
        return False
    ns = _norm_text(s)
    if len(ns) < 3 or ns in _JUNK_EXACT:
        return False
    return True


def _load_store_unlocked(*, recover_corrupt: bool = False) -> tuple[dict[str, dict[str, Any]], bool]:
    store, ok = read_json_safe(DEEPENED_MEM_FILE, {}, expected_type=dict)
    if ok:
        return store, True
    if recover_corrupt and DEEPENED_MEM_FILE.exists():
        # 严格区分“瞬时 PermissionError/OSError”与“真实 JSON 损坏”（雷点 #34）
        try:
            raw = DEEPENED_MEM_FILE.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed, True
        except OSError as exc:
            print(f"[mem-deepen-warn] 读取加深记忆文件遭遇瞬时 IO/权限锁，拒绝覆写: {exc}", flush=True)
            return {}, False
        except json.JSONDecodeError:
            pass
        try:
            bak = DEEPENED_MEM_FILE.with_name(f"private_learned_memories.corrupt.{int(time.time())}.json")
            os.replace(DEEPENED_MEM_FILE, bak)
            print(f"[mem-deepen-warn] 检测到损坏的加深记忆文件，已备份至 {bak.name} 并重建", flush=True)
            return {}, True
        except OSError as exc:
            print(f"[mem-deepen-warn] 备份损坏文件失败，拒绝覆写原文件: {exc}", flush=True)
            return {}, False
    return {}, False


def _save_store_unlocked(store: dict[str, dict[str, Any]]) -> bool:
    try:
        atomic_write_json(DEEPENED_MEM_FILE, store)
        return True
    except OSError as exc:
        print(f"[mem-deepen-warn] 落盘 private_learned_memories.json 失败: {exc}", flush=True)
        return False


def _parse_slot(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val if val >= 1 else None
    s = str(val).strip()
    if s.startswith("#"):
        s = s[1:].strip()
    if s.isdigit():
        num = int(s)
        return num if num >= 1 else None
    return None


def _id_sort_num(item_id: Any) -> int:
    m = re.fullmatch(r"m(\d+)", str(item_id or "").strip().lower())
    return int(m.group(1)) if m else 999999


def _promoted_sort_key(item: dict[str, Any]) -> tuple[int, int, str]:
    slot_num = _parse_slot(item.get("slot"))
    return (
        slot_num if slot_num is not None else 999999,
        _id_sort_num(item.get("id")),
        str(item.get("id") or ""),
    )


def _alloc_free_slot(items: list[dict[str, Any]], *, max_slots: int = MAX_PROMOTED_ITEMS) -> int:
    """分配最小未占用的正整数槽位号（删除后的空位优先被新条目复用）。"""
    used = {
        s
        for it in items
        if it.get("status") == "promoted"
        for s in (_parse_slot(it.get("slot")),)
        if s is not None
    }
    slot = 1
    while slot in used:
        slot += 1
    return slot


def _reconcile_promoted_slots(items: list[dict[str, Any]], *, max_slots: int = MAX_PROMOTED_ITEMS) -> None:
    """
    确保所有 promoted 条目拥有唯一且尽量落在 1..max_slots 内的稳定 slot 编号，
    candidate 条目不占槽位（slot=None）；已有合法且不冲突的 slot 原样保留不乱跳。
    """
    used: set[int] = set()
    need_assign: list[dict[str, Any]] = []
    for it in items:
        if it.get("status") != "promoted":
            it["slot"] = None
            continue
        s = _parse_slot(it.get("slot"))
        if s is not None and 1 <= s <= max_slots and s not in used:
            it["slot"] = s
            used.add(s)
        else:
            need_assign.append(it)

    next_free = 1
    for it in need_assign:
        while next_free in used:
            next_free += 1
        it["slot"] = next_free
        used.add(next_free)


def _format_free_slots(used_slots: set[int], max_slots: int = MAX_PROMOTED_ITEMS) -> str:
    free = [s for s in range(1, max_slots + 1) if s not in used_slots]
    if not free:
        return "无（已满）"
    ranges: list[str] = []
    start = prev = free[0]
    for s in free[1:]:
        if s == prev + 1:
            prev = s
        else:
            ranges.append(f"#{start}~#{prev}" if prev > start else f"#{start}")
            start = prev = s
    ranges.append(f"#{start}~#{prev}" if prev > start else f"#{start}")
    return ", ".join(ranges)


def _calc_slot_stats(items: list[dict[str, Any]], *, max_slots: int = MAX_PROMOTED_ITEMS) -> dict[str, Any]:
    promoted = [it for it in items if it.get("status") == "promoted"]
    used_slots = {
        s
        for it in promoted
        for s in (_parse_slot(it.get("slot")),)
        if s is not None and 1 <= s <= max_slots
    }
    used_count = len(promoted)
    free_slots = [s for s in range(1, max_slots + 1) if s not in used_slots]
    return {
        "used": used_count,
        "limit": max_slots,
        "free_count": max(0, max_slots - used_count),
        "free_slots": free_slots,
        "free_slots_text": _format_free_slots(used_slots, max_slots),
    }


def _normalize_bucket(raw: Any) -> dict[str, Any]:
    b = dict(raw) if isinstance(raw, dict) else {}
    items_raw = b.get("items")
    items: list[dict[str, Any]] = []
    max_num = 0
    if isinstance(items_raw, list):
        for it in items_raw:
            if not isinstance(it, dict):
                continue
            iid = str(it.get("id") or "").strip()
            txt = " ".join(str(it.get("text") or "").split()).strip()[:100]
            if not iid or not txt:
                continue
            m = re.fullmatch(r"m(\d+)", iid)
            if m:
                max_num = max(max_num, int(m.group(1)))
            cat = str(it.get("category") or "stable").strip().lower()
            if cat not in ("stable", "recent"):
                cat = "stable"
            cnt = max(1, int(it.get("count") or 1))
            explicit = bool(it.get("explicit"))
            status = "promoted" if (explicit or cnt >= PROMOTE_THRESHOLD or it.get("status") == "promoted") else "candidate"
            now_ts = time.time()
            created_ts = float(it.get("created_ts") or now_ts)
            last_seen_ts = float(it.get("last_seen_ts") or created_ts)
            items.append(
                {
                    "id": iid,
                    "slot": _parse_slot(it.get("slot")) if status == "promoted" else None,
                    "category": cat,
                    "text": txt,
                    "count": cnt,
                    "status": status,
                    "explicit": explicit,
                    "created_ts": created_ts,
                    "last_seen_ts": last_seen_ts,
                    "updated_at": str(it.get("updated_at") or time.strftime("%m-%d %H:%M", time.localtime(last_seen_ts))),
                }
            )
    _reconcile_promoted_slots(items, max_slots=MAX_PROMOTED_ITEMS)
    promoted = sorted([it for it in items if it.get("status") == "promoted"], key=_promoted_sort_key)
    candidates = [it for it in items if it.get("status") != "promoted"]
    items = promoted + candidates
    next_id = max(int(b.get("next_id") or 1), max_num + 1)
    return {
        "epoch": max(0, int(b.get("epoch") or 0)),
        "next_id": next_id,
        "msgs_since_deepen": max(0, int(b.get("msgs_since_deepen") or 0)),
        "last_deepen_ts": float(b.get("last_deepen_ts") or 0.0),
        "last_deepen_at": str(b.get("last_deepen_at") or ""),
        "items": items,
    }


_DEEPEN_BACKOFF_LOCK = threading.Lock()
_DEEPEN_BACKOFF: dict[str, dict[str, float | int]] = {}


def _is_deepen_in_backoff(chat_id: str) -> bool:
    with _DEEPEN_BACKOFF_LOCK:
        st = _DEEPEN_BACKOFF.get(chat_id)
        if not st:
            return False
        return time.monotonic() < float(st.get("next_try", 0.0))


def _record_deepen_failure(chat_id: str) -> int:
    with _DEEPEN_BACKOFF_LOCK:
        st = _DEEPEN_BACKOFF.get(chat_id) or {"fails": 0, "next_try": 0.0}
        fails = int(st.get("fails", 0)) + 1
        cool = 60.0 if fails == 1 else (180.0 if fails == 2 else 300.0)
        _DEEPEN_BACKOFF[chat_id] = {"fails": fails, "next_try": time.monotonic() + cool}
        return fails


def _clear_deepen_backoff(chat_id: str) -> None:
    with _DEEPEN_BACKOFF_LOCK:
        _DEEPEN_BACKOFF.pop(chat_id, None)


def _item_score(item: dict[str, Any], now_ts: float) -> float:
    age_days = max(0.0, (now_ts - float(item.get("last_seen_ts") or now_ts)) / 86400.0)
    cnt = max(1, int(item.get("count") or 1))
    cat = item.get("category") or "stable"
    explicit_bonus = 6.0 if item.get("explicit") else 0.0
    decay_rate = 0.05 if cat == "stable" else 0.35
    recency_bonus = 2.0 / (1.0 + age_days / 3.0)
    return cnt * 2.0 + explicit_bonus + recency_bonus - age_days * decay_rate


def _prune_items(
    items: list[dict[str, Any]],
    now_ts: float,
    protected_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    protected = protected_ids or set()
    promoted = [it for it in items if it.get("status") == "promoted"]
    candidates = [
        it for it in items
        if it.get("status") != "promoted"
        and (
            it.get("id") in protected
            or (now_ts - float(it.get("last_seen_ts") or now_ts)) <= CANDIDATE_TTL_DAYS * 86400.0
        )
    ]

    if len(promoted) > MAX_PROMOTED_ITEMS:
        promoted.sort(key=lambda it: (1 if it.get("id") in protected else 0, _item_score(it, now_ts)), reverse=True)
        promoted = promoted[:MAX_PROMOTED_ITEMS]

    if len(candidates) > MAX_CANDIDATE_ITEMS:
        candidates.sort(
            key=lambda it: (1 if it.get("id") in protected else 0, float(it.get("last_seen_ts") or 0.0)),
            reverse=True,
        )
        candidates = candidates[:MAX_CANDIDATE_ITEMS]

    kept = promoted + candidates
    _reconcile_promoted_slots(kept, max_slots=MAX_PROMOTED_ITEMS)
    kept_promoted = sorted([it for it in kept if it.get("status") == "promoted"], key=_promoted_sort_key)
    kept_candidates = [it for it in kept if it.get("status") != "promoted"]
    return kept_promoted + kept_candidates


def note_new_turn_and_check_trigger(chat_id: str, role: str, text: str) -> bool:
    """
    在 append_turn 后轻量计数；默认关闭本地 4B 自动整理（AGY_MEMORY_AUTO_OLLAMA=0），
    由云端一层一层助手通过 TIER1_SCHEMA.memory_note 亲自掌握小本本记录权。
    """
    if not DEEPEN_ENABLED or not AUTO_OLLAMA_DEEPEN:
        return False
    explicit_hit = role == "user" and matches_explicit_remember(text)
    with _MEM_LOCK:
        store, ok = _load_store_unlocked()
        if not ok:
            return False
        bucket = _normalize_bucket(store.get(chat_id))
        bucket["msgs_since_deepen"] = int(bucket["msgs_since_deepen"]) + 1
        should_run = False
        if explicit_hit:
            should_run = True
        elif role == "assistant" and bucket["msgs_since_deepen"] >= DEEPEN_EVERY_MSGS:
            should_run = True
        store[chat_id] = bucket
        _save_store_unlocked(store)
        return should_run


def _find_similar_item(items: list[dict[str, Any]], text: str, threshold: float = 0.62) -> dict[str, Any] | None:
    best_item: dict[str, Any] | None = None
    best_sim = 0.0
    for it in items:
        sim = _text_similarity(it.get("text", ""), text)
        if sim >= threshold and sim > best_sim:
            best_sim = sim
            best_item = it
    return best_item


def _apply_ops_to_bucket(
    bucket: dict[str, Any],
    ops: list[dict[str, Any]],
    *,
    now_ts: float,
) -> dict[str, list[str]]:
    """
    将模型产出的 ops（reinforce / add）经强校验与相似度去重后应用到 bucket。
    返回摘要：{"promoted": [...], "added": [...], "reinforced": [...]}
    """
    items: list[dict[str, Any]] = list(bucket["items"])
    by_id: dict[str, dict[str, Any]] = {it["id"]: it for it in items}
    valid_ids = set(by_id.keys())
    now_str = time.strftime("%m-%d %H:%M", time.localtime(now_ts))

    newly_promoted: list[str] = []
    added_texts: list[str] = []
    reinforced_texts: list[str] = []
    touched_ids: set[str] = set()

    for raw_op in ops[:8]:
        if not isinstance(raw_op, dict):
            continue
        op_type = str(raw_op.get("op") or "").strip().lower()

        if op_type == "reinforce":
            tid = str(raw_op.get("id") or "").strip()
            # 强校验：严禁信任 4B 模型编造不存在的 ID
            if tid not in valid_ids or tid in touched_ids:
                continue
            target = by_id[tid]
            touched_ids.add(tid)
            was_promoted = target["status"] == "promoted"
            target["count"] = int(target.get("count") or 1) + 1
            target["last_seen_ts"] = now_ts
            target["updated_at"] = now_str
            upd_txt = " ".join(str(raw_op.get("updated_text") or "").split()).strip()[:100]
            if upd_txt and _is_valid_fact_text(upd_txt):
                target["text"] = upd_txt
            if as_bool(raw_op.get("explicit"), default=False):
                target["explicit"] = True
            if target["explicit"] or target["count"] >= PROMOTE_THRESHOLD:
                target["status"] = "promoted"
                if _parse_slot(target.get("slot")) is None:
                    target["slot"] = _alloc_free_slot(items)
                if not was_promoted:
                    newly_promoted.append(target["text"])
            reinforced_texts.append(target["text"])

        elif op_type == "add":
            txt = " ".join(str(raw_op.get("text") or "").split()).strip()[:100]
            if not _is_valid_fact_text(txt):
                continue
            cat = str(raw_op.get("category") or "stable").strip().lower()
            if cat not in ("stable", "recent"):
                cat = "stable"
            explicit = as_bool(raw_op.get("explicit"), default=False)

            # 二次本地相似度去重：若与已有条目语义高度接近，自动转为 reinforce 加深而非重复建条
            sim_item = _find_similar_item(items, txt)
            if sim_item is not None:
                sid = sim_item["id"]
                if sid in touched_ids:
                    continue
                touched_ids.add(sid)
                was_promoted = sim_item["status"] == "promoted"
                sim_item["count"] = int(sim_item.get("count") or 1) + 1
                sim_item["last_seen_ts"] = now_ts
                sim_item["updated_at"] = now_str
                if explicit:
                    sim_item["explicit"] = True
                # 若新表述更完整则温和更新文案
                if len(txt) > len(sim_item["text"]) and len(txt) <= 90:
                    sim_item["text"] = txt
                if sim_item["explicit"] or sim_item["count"] >= PROMOTE_THRESHOLD:
                    sim_item["status"] = "promoted"
                    if _parse_slot(sim_item.get("slot")) is None:
                        sim_item["slot"] = _alloc_free_slot(items)
                    if not was_promoted:
                        newly_promoted.append(sim_item["text"])
                reinforced_texts.append(sim_item["text"])
                continue

            nid = f"m{bucket['next_id']}"
            bucket["next_id"] = int(bucket["next_id"]) + 1
            init_cnt = PROMOTE_THRESHOLD if explicit else 1
            status = "promoted" if explicit else "candidate"
            new_item = {
                "id": nid,
                "slot": _alloc_free_slot(items) if status == "promoted" else None,
                "category": cat,
                "text": txt,
                "count": init_cnt,
                "status": status,
                "explicit": explicit,
                "created_ts": now_ts,
                "last_seen_ts": now_ts,
                "updated_at": now_str,
            }
            items.append(new_item)
            by_id[nid] = new_item
            valid_ids.add(nid)
            touched_ids.add(nid)
            if status == "promoted":
                newly_promoted.append(txt)
            else:
                added_texts.append(txt)

    bucket["items"] = _prune_items(items, now_ts)
    bucket["msgs_since_deepen"] = 0
    bucket["last_deepen_ts"] = now_ts
    bucket["last_deepen_at"] = now_str
    return {
        "promoted": newly_promoted,
        "added": added_texts,
        "reinforced": reinforced_texts,
    }


def run_memory_deepen(
    chat_id: str,
    recent_turns: list[dict[str, Any]],
    *,
    static_profile_card: str = "",
) -> dict[str, Any]:
    """用本地免费 qwen3.5:4b 从近期对话中提炼/加深长期记忆（带 chat_id 单飞互斥，防并发重复计数）。"""
    if not recent_turns:
        return {"ok": False, "reason": "no_recent_turns"}

    with _INFLIGHT_LOCK:
        if chat_id in _INFLIGHT:
            return {"ok": False, "reason": "already_running"}
        _INFLIGHT.add(chat_id)

    try:
        return _run_memory_deepen_core(
            chat_id,
            recent_turns,
            static_profile_card=static_profile_card,
        )
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT.discard(chat_id)


def _run_memory_deepen_core(
    chat_id: str,
    recent_turns: list[dict[str, Any]],
    *,
    static_profile_card: str = "",
) -> dict[str, Any]:
    if _is_deepen_in_backoff(chat_id):
        return {"ok": False, "reason": "backoff_cooldown"}

    with _MEM_LOCK:
        store, ok_read = _load_store_unlocked()
        if not ok_read:
            return {"ok": False, "reason": "store_read_error"}
        bucket = _normalize_bucket(store.get(chat_id))
        snap_epoch = int(bucket["epoch"])
        existing_items = list(bucket["items"])

    # 只取最近 14 条原话做增量提炼，避免反复刷旧消息导致同一条被无限重复加分
    sample = recent_turns[-14:]
    conv_lines: list[str] = []
    for it in sample:
        who = "用户" if it.get("role") == "user" else "助手"
        t = str(it.get("text") or "").strip()[:300]
        if t:
            conv_lines.append(f"[{it.get('ts', '')}] {who}: {t}")
    conv_text = "\n".join(conv_lines)[:4200]
    if not conv_text.strip():
        return {"ok": False, "reason": "empty_conv"}

    # 注意：绝不用 1. 2. 3. 数字序号列表，直接用精确 ID（如 [m1]），防 4B 小模型编造序号
    if existing_items:
        existing_lines = [
            f"[{it['id']}] ({'正式' if it['status']=='promoted' else '候选'}|{it['category']}|x{it['count']}) {it['text']}"
            for it in existing_items
        ]
        existing_block = "\n".join(existing_lines)[:2500]
    else:
        existing_block = "（当前为空）"

    profile_hint = (static_profile_card or "").strip()[:1200] or "（无）"

    obj = call_ollama_json(
        system_prompt=(
            "你是私聊长期记忆加深整理器。请阅读【已有小本本记忆】和【最近一段对话】，判断是否出现了值得长期记住的新事实/梗/习惯/近况，或者再次提到了已有记忆里的内容。\n"
            "严格输出合法 JSON：{\"ops\": [...]}\n"
            "每条操作必须是以下两种之一：\n"
            "1. 加深已有条目（当最近对话再次提起、呼应或更新了【已有小本本记忆】中的某条时）：\n"
            "   {\"op\": \"reinforce\", \"id\": \"精确填写方括号里的ID如m1\", \"updated_text\": \"仅当事实本身发生实质进展或变化时填写（不要把长期习惯改写成带‘今晚/刚才’的一次性流水账），否则必须留空字符串\", \"explicit\": false}\n"
            "2. 新增候选条目（当出现【静态底卡】和【已有小本本记忆】里都还没有的新内容时）：\n"
            "   {\"op\": \"add\", \"category\": \"stable或recent\", \"text\": \"用一句精炼的话概括（8~50字，第三人称或自然笔记体）\", \"explicit\": false}\n"
            "严格约束（宁缺毋滥，没有值得记的就返回 {\"ops\": []}）：\n"
            "- category='stable'：稳定的偏好、雷点、爱称、双方专属梗、固定习惯、人际关系；\n"
            "- category='recent'：近期正在忙的事、最近在玩的游戏、短期计划或刚发生的重要近况；\n"
            "- 如果用户明确说“帮我记住/记在小本本上/别忘了”，才把 explicit 设为 true；否则一律 false；\n"
            "- 严禁记录一次性寒暄、废话、临时提问、已写在【静态底卡】里的重复信息，也严禁编造对话里没出现的事；\n"
            "- reinforce 的 id 必须原样复制【已有小本本记忆】中存在的 ID，严禁自造 ID；单次最多输出 4 条 ops。"
        ),
        user_prompt=(
            f"【静态底卡（已常驻，不要重复新增）】\n{profile_hint}\n\n"
            f"【已有小本本记忆】\n{existing_block}\n\n"
            f"【最近一段对话】\n{conv_text}\n\n"
            "请输出 JSON："
        ),
        num_predict=900,
        timeout=35,
        num_ctx=8192,
    )
    if not isinstance(obj, dict):
        fails = _record_deepen_failure(chat_id)
        print(f"[mem-deepen-backoff] chat={chat_id} fails={fails}", flush=True)
        return {"ok": False, "reason": "ollama_failed"}
    _clear_deepen_backoff(chat_id)
    ops = obj.get("ops")
    if not isinstance(ops, list):
        ops = []

    now_ts = time.time()
    with _MEM_LOCK:
        store, ok_read2 = _load_store_unlocked(recover_corrupt=True)
        if not ok_read2:
            return {"ok": False, "reason": "store_write_read_error"}
        cur_bucket = _normalize_bucket(store.get(chat_id))
        if int(cur_bucket["epoch"]) != snap_epoch:
            print(
                f"[mem-deepen-stale] chat={chat_id} epoch changed ({snap_epoch}->{cur_bucket['epoch']}), skip writeback",
                flush=True,
            )
            return {"ok": False, "reason": "epoch_changed"}
        result = _apply_ops_to_bucket(cur_bucket, ops, now_ts=now_ts)
        store[chat_id] = cur_bucket
        _save_store_unlocked(store)

    if result["promoted"] or result["added"] or result["reinforced"]:
        print(
            f"[mem-deepen] chat={chat_id} promoted={len(result['promoted'])} "
            f"added={len(result['added'])} reinforced={len(result['reinforced'])}",
            flush=True,
        )
    return {"ok": True, **result}


def trigger_memory_deepen_async(
    chat_id: str,
    recent_turns: list[dict[str, Any]],
    *,
    static_profile_card: str = "",
) -> None:
    if not DEEPEN_ENABLED:
        return
    with _INFLIGHT_LOCK:
        if chat_id in _INFLIGHT:
            return

    turns_snap = list(recent_turns)

    def _job() -> None:
        try:
            run_memory_deepen(chat_id, turns_snap, static_profile_card=static_profile_card)
        except Exception as exc:
            print(f"[mem-deepen-warn] chat={chat_id} err={exc}", flush=True)

    threading.Thread(target=_job, name=f"mem-deepen-{chat_id[:8]}", daemon=True).start()


def get_memory_quota_summary(chat_id: str) -> dict[str, Any]:
    """返回指定会话小本本的槽位占用统计（供 /ctx 等状态接口复用）。"""
    with _MEM_LOCK:
        store, ok = _load_store_unlocked()
        if not ok:
            return {
                "used": 0,
                "limit": MAX_PROMOTED_ITEMS,
                "free_count": MAX_PROMOTED_ITEMS,
                "free_slots": list(range(1, MAX_PROMOTED_ITEMS + 1)),
                "free_slots_text": _format_free_slots(set(), MAX_PROMOTED_ITEMS),
            }
        bucket = _normalize_bucket(store.get(chat_id))
    return _calc_slot_stats(bucket["items"], max_slots=MAX_PROMOTED_ITEMS)


def render_deepened_memory_block(chat_id: str, max_chars: int = 1600) -> str:
    """渲染已晋升的长期加深记忆块（带稳定 slot 编号与空位余量），供 Tier-1 建链/换新时注入。"""
    with _MEM_LOCK:
        store, ok = _load_store_unlocked()
        if not ok:
            return ""
        bucket = _normalize_bucket(store.get(chat_id))

    promoted = [it for it in bucket["items"] if it.get("status") == "promoted"]
    if not promoted:
        return ""

    stats = _calc_slot_stats(bucket["items"], max_slots=MAX_PROMOTED_ITEMS)
    promoted.sort(key=_promoted_sort_key)
    stable_lines: list[str] = []
    recent_lines: list[str] = []
    for it in promoted:
        slot_num = _parse_slot(it.get("slot"))
        slot_prefix = f"#{slot_num} " if slot_num is not None else ""
        tag = f"x{it['count']}" + ("·常驻" if it.get("explicit") else "")
        line = f"- {slot_prefix}{it['text']}（{tag}）"
        if it.get("category") == "recent":
            recent_lines.append(line)
        else:
            stable_lines.append(line)

    parts: list[str] = [
        f"【小本本槽位】已用 {stats['used']}/{stats['limit']}，剩余空位 {stats['free_count']}（空位：{stats['free_slots_text']}）"
    ]
    if stable_lines:
        parts.append("【稳定默契、专属梗与习惯】\n" + "\n".join(stable_lines))
    if recent_lines:
        parts.append("【近期动态与短期约定】\n" + "\n".join(recent_lines))
    return "\n".join(parts)[:max_chars]


def add_manual_memory(chat_id: str, text: str, category: str = "stable") -> tuple[bool, str]:
    clean = " ".join((text or "").split()).strip()[:100]
    if not _is_valid_fact_text(clean):
        return False, "内容太短啦（至少 4 个字），写具体一点再让我记进小本本喵~"
    now_ts = time.time()
    now_str = time.strftime("%m-%d %H:%M", time.localtime(now_ts))
    with _MEM_LOCK:
        store, ok = _load_store_unlocked(recover_corrupt=True)
        if not ok:
            return False, "小本本读取异常，暂未写入喵~"
        bucket = _normalize_bucket(store.get(chat_id))
        sim = _find_similar_item(bucket["items"], clean, threshold=0.62)
        if sim is not None:
            sim["text"] = clean
            sim["count"] = max(PROMOTE_THRESHOLD, int(sim.get("count") or 1) + 1)
            sim["status"] = "promoted"
            sim["explicit"] = True
            if _parse_slot(sim.get("slot")) is None:
                sim["slot"] = _alloc_free_slot(bucket["items"])
            sim["last_seen_ts"] = now_ts
            sim["updated_at"] = now_str
            bucket["items"] = _prune_items(bucket["items"], now_ts, protected_ids={sim["id"]})
            final_slot = next((it.get("slot") for it in bucket["items"] if it["id"] == sim["id"]), sim.get("slot"))
            stats = _calc_slot_stats(bucket["items"], max_slots=MAX_PROMOTED_ITEMS)
            store[chat_id] = bucket
            _save_store_unlocked(store)
            return (
                True,
                f"这条原本就在小本本里，已帮你更新并加深到 #{final_slot} [{sim['id']}]（x{sim['count']}，"
                f"已用 {stats['used']}/{stats['limit']}，剩余空位 {stats['free_count']}）喵~ (=^･ω･^=)",
            )

        nid = f"m{bucket['next_id']}"
        bucket["next_id"] = int(bucket["next_id"]) + 1
        alloc_slot = _alloc_free_slot(bucket["items"])
        bucket["items"].append(
            {
                "id": nid,
                "slot": alloc_slot,
                "category": "recent" if category == "recent" else "stable",
                "text": clean,
                "count": PROMOTE_THRESHOLD,
                "status": "promoted",
                "explicit": True,
                "created_ts": now_ts,
                "last_seen_ts": now_ts,
                "updated_at": now_str,
            }
        )
        bucket["items"] = _prune_items(bucket["items"], now_ts, protected_ids={nid})
        final_slot = next((it.get("slot") for it in bucket["items"] if it["id"] == nid), alloc_slot)
        stats = _calc_slot_stats(bucket["items"], max_slots=MAX_PROMOTED_ITEMS)
        store[chat_id] = bucket
        _save_store_unlocked(store)
    return (
        True,
        f"好哒，已经牢牢写进小本本 #{final_slot} [{nid}] 啦：{clean}（已用 {stats['used']}/{stats['limit']}，"
        f"剩余空位 {stats['free_count']}）(=^･ω･^=)",
    )


def record_tier1_memory_note(chat_id: str, text: str, category: str = "stable") -> tuple[bool, str]:
    """
    由云端一层一层助手亲自在小本本记下一条真正有价值的长期偏好/习惯/重要约定：
    - 带相似度去重、最小空槽复用与频次加深，保护新写条目不被当轮误淘汰；
    - 严控质量，过滤过短或空泛寒暄。
    """
    clean = " ".join((text or "").split()).strip()[:100]
    if not _is_valid_fact_text(clean):
        return False, ""
    now_ts = time.time()
    now_str = time.strftime("%m-%d %H:%M", time.localtime(now_ts))
    with _MEM_LOCK:
        store, ok = _load_store_unlocked(recover_corrupt=True)
        if not ok:
            return False, ""
        bucket = _normalize_bucket(store.get(chat_id))
        sim = _find_similar_item(bucket["items"], clean, threshold=0.62)
        if sim is not None:
            sim["text"] = clean
            sim["count"] = max(PROMOTE_THRESHOLD, int(sim.get("count") or 1) + 1)
            sim["status"] = "promoted"
            if _parse_slot(sim.get("slot")) is None:
                sim["slot"] = _alloc_free_slot(bucket["items"])
            sim["last_seen_ts"] = now_ts
            sim["updated_at"] = now_str
            bucket["items"] = _prune_items(bucket["items"], now_ts, protected_ids={sim["id"]})
            store[chat_id] = bucket
            _save_store_unlocked(store)
            return True, str(sim["id"])

        nid = f"m{bucket['next_id']}"
        bucket["next_id"] = int(bucket["next_id"]) + 1
        bucket["items"].append(
            {
                "id": nid,
                "slot": _alloc_free_slot(bucket["items"]),
                "category": "recent" if category == "recent" else "stable",
                "text": clean,
                "count": PROMOTE_THRESHOLD,
                "status": "promoted",
                "explicit": False,
                "created_ts": now_ts,
                "last_seen_ts": now_ts,
                "updated_at": now_str,
            }
        )
        bucket["items"] = _prune_items(bucket["items"], now_ts, protected_ids={nid})
        store[chat_id] = bucket
        _save_store_unlocked(store)
    return True, nid


def delete_memory_item(chat_id: str, item_id: str) -> tuple[bool, str]:
    raw_target = (item_id or "").strip().lower()
    if not raw_target:
        return False, "请告诉我编号（如 #3、3 或 m12）喵~ 先发 /mem 看看编号吧。"
    with _MEM_LOCK:
        store, ok = _load_store_unlocked()
        if not ok:
            return False, "小本本读取异常，暂未修改喵~"
        bucket = _normalize_bucket(store.get(chat_id))
        items = bucket["items"]

        match_idx: int | None = None
        if raw_target.startswith("#") and raw_target[1:].isdigit():
            slot_num = int(raw_target[1:])
            for idx, it in enumerate(items):
                if it.get("status") == "promoted" and _parse_slot(it.get("slot")) == slot_num:
                    match_idx = idx
                    break
        elif raw_target.isdigit():
            slot_num = int(raw_target)
            for idx, it in enumerate(items):
                if it.get("status") == "promoted" and _parse_slot(it.get("slot")) == slot_num:
                    match_idx = idx
                    break
            if match_idx is None:
                fallback_id = f"m{slot_num}"
                for idx, it in enumerate(items):
                    if it.get("status") != "promoted" and it["id"].lower() == fallback_id:
                        match_idx = idx
                        break
        else:
            for idx, it in enumerate(items):
                if it["id"].lower() == raw_target:
                    match_idx = idx
                    break

        if match_idx is None:
            return False, f"小本本里没找到编号 {raw_target} 喵~ 先发 /mem 看看编号吧。"

        removed = items.pop(match_idx)
        bucket["items"] = items
        bucket["epoch"] = int(bucket.get("epoch") or 0) + 1
        stats = _calc_slot_stats(bucket["items"], max_slots=MAX_PROMOTED_ITEMS)
        store[chat_id] = bucket
        _save_store_unlocked(store)

    removed_slot = _parse_slot(removed.get("slot"))
    label = f"#{removed_slot} [{removed['id']}]" if removed_slot is not None else f"[{removed['id']}]"
    return (
        True,
        f"已经从小本本撕掉 {label}：{removed['text']} 啦喵~ "
        f"当前已用 {stats['used']}/{stats['limit']}，剩余空位 {stats['free_count']}（空位：{stats['free_slots_text']}）。",
    )


def clear_deepened_memories(chat_id: str) -> str:
    with _MEM_LOCK:
        store, ok = _load_store_unlocked(recover_corrupt=True)
        if not ok:
            return "小本本读取异常，暂未清空喵~"
        prev = _normalize_bucket(store.get(chat_id))
        store[chat_id] = {
            "epoch": int(prev.get("epoch") or 0) + 1,
            "next_id": max(1, int(prev.get("next_id") or 1)),
            "msgs_since_deepen": 0,
            "last_deepen_ts": 0.0,
            "last_deepen_at": "",
            "items": [],
        }
        _save_store_unlocked(store)
    return "已清空自动加深小本本（静态个人底卡 private_profile_card.txt 保留不动）喵~"


def get_deepened_memory_report(chat_id: str) -> str:
    with _MEM_LOCK:
        store, ok = _load_store_unlocked()
        if not ok:
            return "小本本暂时读取失败喵~"
        bucket = _normalize_bucket(store.get(chat_id))

    promoted = [it for it in bucket["items"] if it.get("status") == "promoted"]
    candidates = [it for it in bucket["items"] if it.get("status") != "promoted"]
    promoted.sort(key=_promoted_sort_key)
    candidates.sort(key=lambda it: float(it.get("last_seen_ts") or 0.0), reverse=True)
    stats = _calc_slot_stats(bucket["items"], max_slots=MAX_PROMOTED_ITEMS)

    lines = [
        "=== 一层助手的私聊记忆加深小本本 ===",
        f"• 自动加深开关：{'开启' if DEEPEN_ENABLED else '关闭'}（每满 {DEEPEN_EVERY_MSGS} 条消息或说“记住”自动提炼，反复 ≥{PROMOTE_THRESHOLD} 次正式晋升）",
        f"• 正式槽位：已用 {stats['used']}/{stats['limit']}，剩余空位 {stats['free_count']}（空位：{stats['free_slots_text']}） | 观察候选池：{len(candidates)}/{MAX_CANDIDATE_ITEMS} 条",
        f"• 上次整理时间：{bucket.get('last_deepen_at') or '尚未触发'}",
        "",
        "【已正式加深（跨会话常驻记忆，删除后空位自动复用）】",
    ]
    if promoted:
        for it in promoted:
            cat_zh = "近况" if it.get("category") == "recent" else "默契"
            pin_tag = "★" if it.get("explicit") else ""
            slot_num = _parse_slot(it.get("slot"))
            slot_str = f"#{slot_num}" if slot_num is not None else "#?"
            lines.append(f"{slot_str} [{it['id']}] ({cat_zh} x{it['count']}{pin_tag}) {it['text']}")
    else:
        lines.append("（暂无正式加深条目，多聊几轮或发 `/mem add 内容` 试试~）")

    if candidates:
        lines.append("")
        lines.append("【候选观察池（不占正式槽位，再提一次即自动晋升）】")
        for it in candidates[:10]:
            cat_zh = "近况" if it.get("category") == "recent" else "默契"
            lines.append(f"[{it['id']}] ({cat_zh} x{it['count']}) {it['text']}")
        if len(candidates) > 10:
            lines.append(f"……另有 {len(candidates) - 10} 条候选未展开")

    lines.extend(
        [
            "",
            "快捷管理：`/mem add <内容>` 手动记一条 | `/mem del <#槽位或m编号>` 删除并释放空位 | `/mem run` 立刻整理近期对话 | `/mem clear` 清空小本本",
        ]
    )
    return "\n".join(lines)
