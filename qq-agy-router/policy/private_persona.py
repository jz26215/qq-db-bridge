#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
管理员私聊三层人格架构模块（policy/private_persona.py）：
1. 第 1 层 · 性格底色（core_temperament）：几乎不变的骨子底色锚点（由助手在长期相处后亲笔定锚，仅存于 state/ 不入源码）；
2. 第 2 层 · 慢演化相处习惯（evolving_traits）：按周/月通过反复相处自然沉淀的软参考性格特质（candidate -> active，超限温和淘汰最旧最弱）；
3. 第 3 层 · 近期心境与情绪余温（recent_mood）：按小时自然流动的短周期心境状态（默认 8 小时 TTL 自动淡出清零，绝不把一时心情刻死成性格）。

安全红线：本模块与 state/catgirl_persona_state.json 严格仅供管理员私聊使用，严禁群聊或客态会话读取。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any

from core.agy_runner import STATE_DIR
from core.proc_utils import atomic_write_json, env_int as _env_int, read_json_safe

PERSONA_STATE_FILE = STATE_DIR / "catgirl_persona_state.json"
MAX_ACTIVE_TRAITS = _env_int("AGY_PERSONA_MAX_ACTIVE", 12, minimum=4)
MAX_CANDIDATE_TRAITS = _env_int("AGY_PERSONA_MAX_CANDIDATES", 15, minimum=4)
TRAIT_PROMOTE_THRESHOLD = _env_int("AGY_PERSONA_PROMOTE_THRESHOLD", 2, minimum=2)
DEFAULT_MOOD_TTL_HOURS = float(os.environ.get("AGY_PERSONA_MOOD_TTL_HOURS", "8.0") or 8.0)

_PERSONA_LOCK = threading.RLock()


def _norm_text(text: str) -> str:
    return re.sub(r"[\s，。！？、,.!?:：;；\-—~～`'\"()（）【】\[\]]+", "", (text or "").lower())


def _char_bigrams(s: str) -> set[str]:
    if len(s) < 2:
        return {s} if s else set()
    return {s[i : i + 2] for i in range(len(s) - 1)}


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


def _load_store_unlocked(*, recover_corrupt: bool = False) -> tuple[dict[str, dict[str, Any]], bool]:
    store, ok = read_json_safe(PERSONA_STATE_FILE, {}, expected_type=dict)
    if ok:
        return store, True
    if recover_corrupt and PERSONA_STATE_FILE.exists():
        # 严格区分瞬时 PermissionError/OSError 与真实 JSON 损坏（雷点 #34）
        try:
            raw = PERSONA_STATE_FILE.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed, True
        except OSError as exc:
            print(f"[persona-warn] 读取人格状态文件遭遇瞬时 IO/权限锁，拒绝覆写: {exc}", flush=True)
            return {}, False
        except json.JSONDecodeError:
            pass
        try:
            bak = PERSONA_STATE_FILE.with_name(f"catgirl_persona_state.corrupt.{int(time.time())}.json")
            os.replace(PERSONA_STATE_FILE, bak)
            print(f"[persona-warn] 检测到损坏的人格状态文件，已备份至 {bak.name} 并重建", flush=True)
            return {}, True
        except OSError as exc:
            print(f"[persona-warn] 备份损坏人格状态文件失败，拒绝覆写: {exc}", flush=True)
            return {}, False
    return {}, False


def _save_store_unlocked(store: dict[str, dict[str, Any]]) -> bool:
    try:
        atomic_write_json(PERSONA_STATE_FILE, store)
        return True
    except OSError as exc:
        print(f"[persona-warn] 落盘 catgirl_persona_state.json 失败: {exc}", flush=True)
        return False


def _normalize_bucket(raw: Any) -> dict[str, Any]:
    b = dict(raw) if isinstance(raw, dict) else {}
    core_raw = b.get("core_temperament")
    if isinstance(core_raw, dict):
        core_traits = [str(x).strip() for x in (core_raw.get("traits") or []) if str(x).strip()]
        core = {
            "authored_at": str(core_raw.get("authored_at") or ""),
            "authored_by": str(core_raw.get("authored_by") or "self"),
            "traits": core_traits[:10],
        }
    else:
        core = {"authored_at": "", "authored_by": "self", "traits": []}

    traits_raw = b.get("evolving_traits")
    evolving: list[dict[str, Any]] = []
    max_num = 0
    now_ts = time.time()
    if isinstance(traits_raw, list):
        for it in traits_raw:
            if not isinstance(it, dict):
                continue
            pid = str(it.get("id") or "").strip()
            txt = " ".join(str(it.get("text") or "").split()).strip()[:120]
            if not pid or not txt:
                continue
            m = re.fullmatch(r"p(\d+)", pid)
            if m:
                max_num = max(max_num, int(m.group(1)))
            cnt = max(1, int(it.get("count") or 1))
            status = "active" if (cnt >= TRAIT_PROMOTE_THRESHOLD or it.get("status") == "active") else "candidate"
            created_ts = float(it.get("created_ts") or now_ts)
            last_seen_ts = float(it.get("last_seen_ts") or created_ts)
            evolving.append(
                {
                    "id": pid,
                    "text": txt,
                    "count": cnt,
                    "status": status,
                    "created_ts": created_ts,
                    "last_seen_ts": last_seen_ts,
                    "updated_at": str(
                        it.get("updated_at") or time.strftime("%m-%d %H:%M", time.localtime(last_seen_ts))
                    ),
                }
            )

    mood_raw = b.get("recent_mood")
    if isinstance(mood_raw, dict) and str(mood_raw.get("text") or "").strip():
        mood = {
            "text": " ".join(str(mood_raw.get("text") or "").split()).strip()[:80],
            "updated_ts": float(mood_raw.get("updated_ts") or 0.0),
            "ttl_hours": max(1.0, min(24.0, float(mood_raw.get("ttl_hours") or DEFAULT_MOOD_TTL_HOURS))),
        }
    else:
        mood = {"text": "", "updated_ts": 0.0, "ttl_hours": DEFAULT_MOOD_TTL_HOURS}

    next_id = max(int(b.get("next_id") or 1), max_num + 1)
    return {
        "core_temperament": core,
        "next_id": next_id,
        "evolving_traits": evolving,
        "recent_mood": mood,
    }


def _trait_score(item: dict[str, Any], now_ts: float) -> float:
    age_days = max(0.0, (now_ts - float(item.get("last_seen_ts") or now_ts)) / 86400.0)
    cnt = max(1, int(item.get("count") or 1))
    recency_bonus = 2.0 / (1.0 + age_days / 7.0)
    return cnt * 2.0 + recency_bonus - age_days * 0.04


def _prune_evolving_traits(
    traits: list[dict[str, Any]],
    now_ts: float,
    protected_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    protected = protected_ids or set()
    active = [it for it in traits if it.get("status") == "active"]
    candidates = [
        it
        for it in traits
        if it.get("status") != "active"
        and (it.get("id") in protected or (now_ts - float(it.get("last_seen_ts") or now_ts)) <= 30 * 86400.0)
    ]
    if len(active) > MAX_ACTIVE_TRAITS:
        active.sort(key=lambda it: (1 if it.get("id") in protected else 0, _trait_score(it, now_ts)), reverse=True)
        active = active[:MAX_ACTIVE_TRAITS]
    if len(candidates) > MAX_CANDIDATE_TRAITS:
        candidates.sort(
            key=lambda it: (1 if it.get("id") in protected else 0, float(it.get("last_seen_ts") or 0.0)),
            reverse=True,
        )
        candidates = candidates[:MAX_CANDIDATE_TRAITS]
    return active + candidates


def update_recent_mood(chat_id: str, mood_text: str, *, ttl_hours: float | None = None) -> bool:
    """更新第 3 层短周期心境余温（默认 8 小时后自动淡出，不永久刻死成性格）。"""
    clean = " ".join((mood_text or "").split()).strip()[:80]
    if len(clean) < 2:
        return False
    ttl = DEFAULT_MOOD_TTL_HOURS if ttl_hours is None else max(1.0, min(24.0, float(ttl_hours)))
    with _PERSONA_LOCK:
        store, ok = _load_store_unlocked(recover_corrupt=True)
        if not ok:
            return False
        bucket = _normalize_bucket(store.get(chat_id))
        bucket["recent_mood"] = {
            "text": clean,
            "updated_ts": time.time(),
            "ttl_hours": ttl,
        }
        store[chat_id] = bucket
        return _save_store_unlocked(store)


def record_evolving_trait(chat_id: str, trait_text: str) -> tuple[bool, str]:
    """
    记录一条第 2 层慢演化相处习惯/性格感悟：
    - 首次出现进入观察候选池（candidate, count=1），避免因一句玩笑剧烈改变性格；
    - 再次自然出现相似感悟（count >= 2）才正式沉淀为 active 软参考性格；
    - 保护新写条目不被当轮淘汰。
    """
    clean = " ".join((trait_text or "").split()).strip()[:120]
    if len(clean) < 5:
        return False, ""
    now_ts = time.time()
    now_str = time.strftime("%m-%d %H:%M", time.localtime(now_ts))
    with _PERSONA_LOCK:
        store, ok = _load_store_unlocked(recover_corrupt=True)
        if not ok:
            return False, ""
        bucket = _normalize_bucket(store.get(chat_id))
        best: dict[str, Any] | None = None
        best_sim = 0.0
        for it in bucket["evolving_traits"]:
            sim = _text_similarity(it["text"], clean)
            if sim > best_sim:
                best_sim = sim
                best = it
        if best is not None and best_sim >= 0.58:
            best["text"] = clean
            best["count"] = int(best.get("count") or 1) + 1
            if best["count"] >= TRAIT_PROMOTE_THRESHOLD:
                best["status"] = "active"
            best["last_seen_ts"] = now_ts
            best["updated_at"] = now_str
            store[chat_id] = bucket
            _save_store_unlocked(store)
            return True, str(best["id"])

        pid = f"p{bucket['next_id']}"
        bucket["next_id"] = int(bucket["next_id"]) + 1
        bucket["evolving_traits"].append(
            {
                "id": pid,
                "text": clean,
                "count": 1,
                "status": "candidate",
                "created_ts": now_ts,
                "last_seen_ts": now_ts,
                "updated_at": now_str,
            }
        )
        bucket["evolving_traits"] = _prune_evolving_traits(bucket["evolving_traits"], now_ts, protected_ids={pid})
        store[chat_id] = bucket
        _save_store_unlocked(store)
        return True, pid


def get_active_mood_line(chat_id: str) -> str:
    """获取当前未过期的第 3 层心境余温（过期自动返回空串）。"""
    with _PERSONA_LOCK:
        store, ok = _load_store_unlocked()
        if not ok:
            return ""
        bucket = _normalize_bucket(store.get(chat_id))
    mood = bucket["recent_mood"]
    mtxt = str(mood.get("text") or "").strip()
    upd = float(mood.get("updated_ts") or 0.0)
    ttl_sec = float(mood.get("ttl_hours") or DEFAULT_MOOD_TTL_HOURS) * 3600.0
    if not mtxt or upd <= 0:
        return ""
    age = time.time() - upd
    if age < 0 or age > ttl_sec:
        return ""
    mins = int(age // 60)
    age_hint = f"{mins} 分钟前" if mins < 60 else f"{age / 3600.0:.1f} 小时前"
    return f"{mtxt}（{age_hint}的心情余温，自然流露即可，不必硬演）"


def render_persona_block(chat_id: str) -> str:
    """渲染供 Tier-1 使用的三层人格软参考块（底色锚点 + 慢演化习惯 + 未过期心境余温）。"""
    with _PERSONA_LOCK:
        store, ok = _load_store_unlocked()
        if not ok:
            return ""
        bucket = _normalize_bucket(store.get(chat_id))

    parts: list[str] = []
    core = bucket["core_temperament"]
    core_traits: list[str] = core.get("traits") or []
    if core_traits:
        at_tag = f"（{core['authored_at']} 你自己照镜子写下）" if core.get("authored_at") else ""
        lines = [f"【第 1 层 · 你的亲笔性格底色{at_tag} — 骨子里的自然气质】"]
        for idx, t in enumerate(core_traits, 1):
            lines.append(f"{idx}. {t}")
        parts.append("\n".join(lines))

    now_ts = time.time()
    active_ev = [it for it in bucket["evolving_traits"] if it.get("status") == "active"]
    if active_ev:
        active_ev.sort(key=lambda it: _trait_score(it, now_ts), reverse=True)
        lines = [
            "【第 2 层 · 长期相处慢慢长出来的性格习惯（软参考，人本就会变，绝非死规矩）】"
        ]
        for it in active_ev[:MAX_ACTIVE_TRAITS]:
            lines.append(f"- [{it['id']}] {it['text']}")
        parts.append("\n".join(lines))

    mood_line = get_active_mood_line(chat_id)
    if mood_line:
        parts.append(f"【第 3 层 · 近期心境余温（几小时后会自然淡去）】\n- {mood_line}")

    if not parts:
        return ""
    return "\n\n".join(parts) + "\n\n"


def render_persona_report(chat_id: str) -> str:
    """供管理员 /persona 查看的三层人格档案报告。"""
    with _PERSONA_LOCK:
        store, ok = _load_store_unlocked()
        if not ok:
            return "人格档案暂时读取失败喵~"
        bucket = _normalize_bucket(store.get(chat_id))

    core = bucket["core_temperament"]
    core_traits = core.get("traits") or []
    active_ev = [it for it in bucket["evolving_traits"] if it.get("status") == "active"]
    cand_ev = [it for it in bucket["evolving_traits"] if it.get("status") != "active"]
    mood_line = get_active_mood_line(chat_id)

    lines = ["=== 一层助手三层人格档案（底色 × 慢演化 × 心境余温）===", ""]
    at_tag = f"（{core.get('authored_at')} 亲笔定锚）" if core.get("authored_at") else ""
    lines.append(f"【第 1 层 · 性格底色{at_tag}】")
    if core_traits:
        for idx, t in enumerate(core_traits, 1):
            lines.append(f"{idx}. {t}")
    else:
        lines.append("（尚未定锚）")

    lines.append("")
    lines.append(f"【第 2 层 · 慢演化相处习惯（正式 {len(active_ev)}/{MAX_ACTIVE_TRAITS} | 观察池 {len(cand_ev)}/{MAX_CANDIDATE_TRAITS}）】")
    if active_ev:
        for it in active_ev:
            lines.append(f"[{it['id']}] (x{it['count']}) {it['text']}")
    else:
        lines.append("（还在随日常相处慢慢生长中，反复出现的习惯会自动沉淀进来~）")
    if cand_ev:
        lines.append("观察中（再自然流露一次即沉淀）：")
        for it in cand_ev[:6]:
            lines.append(f"  - [{it['id']}] {it['text']}")

    lines.append("")
    lines.append("【第 3 层 · 近期心境余温（自动半衰期淡出）】")
    lines.append(f"- {mood_line}" if mood_line else "- （当前心情平静，无额外余温）")
    lines.extend(
        [
            "",
            "快捷管理：`/persona` 查看 | `/persona del <p编号>` 划掉某条慢演化习惯 | `/persona mood clear` 清空当前心境余温",
        ]
    )
    return "\n".join(lines)


def handle_persona_command(chat_id: str, text: str) -> str | None:
    """处理 /persona 或 /性格 管理员快捷指令。"""
    raw = (text or "").strip()
    if not raw:
        return None
    parts = raw.split()
    cmd = parts[0].lower()
    if cmd not in ("/persona", "/性格", "/人格"):
        return None
    if len(parts) == 1 or parts[1].lower() in ("list", "show", "status", "查看"):
        return render_persona_report(chat_id)
    sub = parts[1].lower()
    if sub in ("del", "rm", "删", "删除") and len(parts) >= 3:
        target = parts[2].strip().lower()
        if target.isdigit():
            target = f"p{target}"
        with _PERSONA_LOCK:
            store, ok = _load_store_unlocked()
            if not ok:
                return "人格档案读取异常，暂未修改喵~"
            bucket = _normalize_bucket(store.get(chat_id))
            kept = []
            removed_txt = ""
            for it in bucket["evolving_traits"]:
                if it["id"].lower() == target:
                    removed_txt = it["text"]
                else:
                    kept.append(it)
            if not removed_txt:
                return f"慢演化性格池里没找到 [{target}] 喵~（发 `/persona` 看编号）"
            bucket["evolving_traits"] = kept
            store[chat_id] = bucket
            _save_store_unlocked(store)
        return f"已划掉慢演化性格条 [{target}]：{removed_txt}"
    if sub in ("mood", "心境", "心情") and len(parts) >= 3 and parts[2].lower() in ("clear", "reset", "清", "清空"):
        with _PERSONA_LOCK:
            store, ok = _load_store_unlocked(recover_corrupt=True)
            if not ok:
                return "人格档案读取异常，暂未修改喵~"
            bucket = _normalize_bucket(store.get(chat_id))
            bucket["recent_mood"] = {"text": "", "updated_ts": 0.0, "ttl_hours": DEFAULT_MOOD_TTL_HOURS}
            store[chat_id] = bucket
            _save_store_unlocked(store)
        return "已清空当前心境余温，回归平静状态喵~"
    return "用法：`/persona` 查看三层人格档案 | `/persona del <p编号>` 划掉慢演化条目 | `/persona mood clear` 清空当前心境余温"
