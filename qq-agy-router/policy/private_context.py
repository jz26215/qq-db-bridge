#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
管理员私聊上下文、滚动摘要、Tier-1 持久化连续会话与小本本指令管理模块（从 agy_router.py 拆分独立）：
- 原话底仓（state/sliding_context.json，80 条 / 28000 字）
- 滚动前情概括（state/private_session_summary.json，带 epoch + seq 防 /clear_ctx 诈尸与错删）
- Tier-1 原生连续会话态（state/tier1_sessions.json，带 per-chat 锁、epoch 护栏、精确差集 pending_sync）
- 常驻底卡读取（state/private_profile_card.txt）与小本本记忆加深联动（private_memory_deepener）
- 管理员快捷控制：/ctx、/clear_ctx、/undo、/mem
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

from core.agy_runner import STATE_DIR, as_bool, call_ollama_json
from core.proc_utils import atomic_write_json, env_int as _env_int, read_json_safe, safe_int as _safe_int
from policy import private_memory_deepener as _mem_deepener

CONTEXT_FILE = STATE_DIR / "sliding_context.json"
SUMMARY_FILE = STATE_DIR / "private_session_summary.json"
TIER1_SESSION_FILE = STATE_DIR / "tier1_sessions.json"
PROFILE_CARD_FILE = STATE_DIR / "private_profile_card.txt"

MAX_CONTEXT_TURNS = _env_int("AGY_PRIVATE_MAX_TURNS", 80, minimum=20)
MAX_CONTEXT_CHARS = _env_int("AGY_PRIVATE_MAX_CHARS", 28000, minimum=6000)
SUMMARY_BATCH_MIN = _env_int("AGY_SUMMARY_BATCH_MIN", 6, minimum=2)
MAX_SUMMARY_CHARS = 1200
TIER1_MAX_SESSION_TURNS = _env_int("AGY_TIER1_MAX_SESSION_TURNS", 120, minimum=20)
TIER1_PERSISTENT_ENABLED = as_bool(os.environ.get("AGY_TIER1_PERSISTENT", "1"))

_CONTEXT_LOCK = threading.RLock()
_SUMMARY_INFLIGHT: set[str] = set()
_SUMMARY_INFLIGHT_LOCK = threading.Lock()
_CHAT_SESSION_LOCKS: dict[str, threading.Lock] = {}
_CHAT_SESSION_LOCKS_GUARD = threading.Lock()


def _load_context_store_checked() -> tuple[dict[str, list[dict[str, str]]], bool]:
    with _CONTEXT_LOCK:
        return read_json_safe(CONTEXT_FILE, {}, expected_type=dict)


def _load_context_store() -> dict[str, list[dict[str, str]]]:
    data, _ = _load_context_store_checked()
    return data


def _save_context_store(data: dict[str, list[dict[str, str]]]) -> None:
    with _CONTEXT_LOCK:
        atomic_write_json(CONTEXT_FILE, data)


def _load_summary_store_checked() -> tuple[dict[str, dict[str, Any]], bool]:
    with _CONTEXT_LOCK:
        return read_json_safe(SUMMARY_FILE, {}, expected_type=dict)


def _load_summary_store() -> dict[str, dict[str, Any]]:
    data, _ = _load_summary_store_checked()
    return data


def _save_summary_store(data: dict[str, dict[str, Any]]) -> None:
    with _CONTEXT_LOCK:
        atomic_write_json(SUMMARY_FILE, data)


def _normalize_summary_entry(raw_entry: Any) -> tuple[dict[str, Any], bool]:
    """确保摘要条目具备单调递增 epoch 与每条 pending 的唯一递增 seq，兼容旧盘数据。"""
    entry = dict(raw_entry) if isinstance(raw_entry, dict) else {}
    mutated = False
    epoch = int(entry.get("epoch") or 0)
    next_seq = int(entry.get("next_seq") or 0)
    pending_raw = entry.get("pending")
    pending_list = list(pending_raw) if isinstance(pending_raw, list) else []
    norm_pending: list[dict[str, Any]] = []
    for item in pending_list:
        if not isinstance(item, dict):
            mutated = True
            continue
        it = dict(item)
        seq = it.get("seq")
        if not isinstance(seq, int) or seq <= 0:
            next_seq += 1
            it["seq"] = next_seq
            mutated = True
        elif seq > next_seq:
            next_seq = seq
            mutated = True
        norm_pending.append(it)
    if entry.get("epoch") != epoch or entry.get("next_seq") != next_seq:
        mutated = True
    return {
        "summary": str(entry.get("summary") or ""),
        "updated_at": str(entry.get("updated_at") or ""),
        "epoch": epoch,
        "next_seq": next_seq,
        "pending": norm_pending,
    }, mutated


def _format_turns_lines(items: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for item in items:
        who = "用户" if item.get("role") == "user" else "助手"
        lines.append(f"[{item.get('ts', '')}] {who}: {item.get('text', '')}")
    return "\n".join(lines)


_SUMMARY_BACKOFF_LOCK = threading.Lock()
_SUMMARY_BACKOFF: dict[str, dict[str, float | int]] = {}


def _is_summary_in_backoff(chat_id: str) -> bool:
    with _SUMMARY_BACKOFF_LOCK:
        st = _SUMMARY_BACKOFF.get(chat_id)
        if not st:
            return False
        return time.monotonic() < float(st.get("next_try", 0.0))


def _record_summary_failure(chat_id: str) -> int:
    with _SUMMARY_BACKOFF_LOCK:
        st = _SUMMARY_BACKOFF.get(chat_id) or {"fails": 0, "next_try": 0.0}
        fails = int(st.get("fails", 0)) + 1
        cool = 60.0 if fails == 1 else (180.0 if fails == 2 else 300.0)
        _SUMMARY_BACKOFF[chat_id] = {"fails": fails, "next_try": time.monotonic() + cool}
        return fails


def _get_summary_fail_count(chat_id: str) -> int:
    with _SUMMARY_BACKOFF_LOCK:
        st = _SUMMARY_BACKOFF.get(chat_id)
        return int(st.get("fails", 0)) if st else 0


def _clear_summary_backoff(chat_id: str) -> None:
    with _SUMMARY_BACKOFF_LOCK:
        _SUMMARY_BACKOFF.pop(chat_id, None)


def _run_rolling_summary(chat_id: str) -> bool:
    """用本地免费 qwen3.5:4b 将滚出滑窗的旧对话浓缩进实时前情概括（带 epoch + seq 防 /clear_ctx 诈尸与错删，失败带退避与折半缩批）。"""
    if _is_summary_in_backoff(chat_id):
        return False
    with _CONTEXT_LOCK:
        sstore, ok_read = _load_summary_store_checked()
        if not ok_read:
            return False
        entry, mutated = _normalize_summary_entry(sstore.get(chat_id))
        if mutated and chat_id in sstore:
            sstore[chat_id] = entry
            _save_summary_store(sstore)
        snap_epoch = int(entry["epoch"])
        pending = list(entry["pending"])
        old_summary = str(entry["summary"]).strip()

    if not pending:
        return False

    prev_fails = _get_summary_fail_count(chat_id)
    batch_limit = 8 if prev_fails >= 1 else 16
    text_limit = 2400 if prev_fails >= 1 else 4200
    batch = pending[:batch_limit]
    max_consumed_seq = max(int(it.get("seq") or 0) for it in batch)
    batch_text = _format_turns_lines(batch)[:text_limit]
    obj = call_ollama_json(
        system_prompt=(
            "你是私聊对话的实时记忆概括器。请将【已有前情概括】与【新滚出的早期对话】合并成一份连贯、高保真的结构化前情概括。\n"
            "要求：\n"
            "1. 严格输出单行合法 JSON：{\"summary\": \"...\"}\n"
            "2. 用简体中文写，严格控制在 300~550 字以内，保留鲜活细节、别写成干巴巴的公文腔；\n"
            "3. 按三小节组织：①近期生活事实与状态（如考试/作息/住处/健康等）②双方爱称、梗与约定 ③尚未聊完的话题或待办；\n"
            "4. 淘汰无意义的寒暄废话和已过期的临时过渡句；绝不编造原文没有的事实。"
        ),
        user_prompt=(
            f"【已有前情概括】\n{old_summary or '（暂无）'}\n\n"
            f"【新滚出的早期对话（共 {len(batch)} 条）】\n{batch_text}\n\n"
            "请输出更新后的 JSON："
        ),
        num_predict=1200,
        timeout=35,
        num_ctx=8192,
    )
    new_summary = str((obj or {}).get("summary") or "").strip()
    if not new_summary:
        fails = _record_summary_failure(chat_id)
        print(f"[rolling-summary-backoff] chat={chat_id} fails={fails} batch={len(batch)}", flush=True)
        return False
    _clear_summary_backoff(chat_id)

    with _CONTEXT_LOCK:
        sstore, ok_read2 = _load_summary_store_checked()
        if not ok_read2:
            return False
        cur, _ = _normalize_summary_entry(sstore.get(chat_id))
        cur_epoch = int(cur["epoch"])
        if cur_epoch != snap_epoch:
            print(
                f"[rolling-summary-stale] chat={chat_id} epoch changed ({snap_epoch}->{cur_epoch}), skip writeback",
                flush=True,
            )
            return False
        remaining = [it for it in cur["pending"] if int(it.get("seq") or 0) > max_consumed_seq]
        sstore[chat_id] = {
            "summary": new_summary[:MAX_SUMMARY_CHARS],
            "updated_at": time.strftime("%m-%d %H:%M:%S"),
            "epoch": cur_epoch,
            "next_seq": int(cur["next_seq"]),
            "pending": remaining,
        }
        _save_summary_store(sstore)
    return True


def _trigger_rolling_summary_async(chat_id: str) -> None:
    if os.environ.get("ROLLING_SUMMARY_ENABLED", "1").strip() != "1":
        return
    if _is_summary_in_backoff(chat_id):
        return
    with _SUMMARY_INFLIGHT_LOCK:
        if chat_id in _SUMMARY_INFLIGHT:
            return
        _SUMMARY_INFLIGHT.add(chat_id)

    def _job() -> None:
        try:
            _run_rolling_summary(chat_id)
        except Exception as exc:
            print(f"[rolling-summary-warn] chat={chat_id} err={exc}", flush=True)
        finally:
            with _SUMMARY_INFLIGHT_LOCK:
                _SUMMARY_INFLIGHT.discard(chat_id)

    threading.Thread(target=_job, name=f"summary-{chat_id[:8]}", daemon=True).start()


def _load_profile_card() -> str:
    """读取管理员私聊常驻《个人近况底卡》（类似 Letta/MemGPT Core Memory）。"""
    if not PROFILE_CARD_FILE.exists():
        return ""
    try:
        return PROFILE_CARD_FILE.read_text(encoding="utf-8", errors="ignore").strip()[:2000]
    except OSError:
        return ""


def append_turn(chat_id: str, role: str, text: str) -> list[dict[str, str]]:
    need_summarize = False
    with _CONTEXT_LOCK:
        store, ok_ctx = _load_context_store_checked()
        if not ok_ctx:
            return []
        history = list(store.get(chat_id, []))
        history.append({"role": role, "text": text[:1500], "ts": time.strftime("%m-%d %H:%M:%S")})
        if len(history) > MAX_CONTEXT_TURNS:
            evicted = history[:-MAX_CONTEXT_TURNS]
            history = history[-MAX_CONTEXT_TURNS:]
            sstore, ok_sum = _load_summary_store_checked()
            if ok_sum:
                entry, _ = _normalize_summary_entry(sstore.get(chat_id))
                next_seq = int(entry["next_seq"])
                pending = list(entry["pending"])
                for ev_item in evicted:
                    next_seq += 1
                    tagged = dict(ev_item)
                    tagged["seq"] = next_seq
                    pending.append(tagged)
                entry["next_seq"] = next_seq
                entry["pending"] = pending[-30:]
                sstore[chat_id] = entry
                _save_summary_store(sstore)
                if len(entry["pending"]) >= SUMMARY_BATCH_MIN:
                    need_summarize = True
        store[chat_id] = history
        _save_context_store(store)
        out = list(history)
    if need_summarize:
        _trigger_rolling_summary_async(chat_id)
    if _mem_deepener.note_new_turn_and_check_trigger(chat_id, role, text):
        _mem_deepener.trigger_memory_deepen_async(
            chat_id,
            out,
            static_profile_card=_load_profile_card(),
        )
    return out


def get_recent_context(
    chat_id: str,
    max_turns: int | None = None,
    max_chars: int = MAX_CONTEXT_CHARS,
    include_summary: bool = True,
) -> str:
    limit = MAX_CONTEXT_TURNS if max_turns is None else max(1, int(max_turns))
    with _CONTEXT_LOCK:
        store = _load_context_store()
        history = store.get(chat_id, [])
        sentry = _load_summary_store().get(chat_id) if include_summary else None

    summary_block = ""
    if include_summary and isinstance(sentry, dict):
        s_txt = str(sentry.get("summary") or "").strip()
        s_ts = str(sentry.get("updated_at") or "").strip()
        pending = list(sentry.get("pending") or [])
        parts: list[str] = []
        if s_txt:
            ts_tag = f"（更新于 {s_ts}）" if s_ts else ""
            parts.append(f"【早期对话实时概括{ts_tag}】\n{s_txt}")
        if pending:
            bridge = _format_turns_lines(pending[-6:])
            parts.append(f"【刚滚出滑窗的衔接对话】\n{bridge[:1800]}")
        if parts:
            summary_block = "\n\n".join(parts) + "\n\n【最近原话对话】\n"

    if not history and not summary_block:
        return "（无近期对话）"

    budget = max(1200, max_chars - len(summary_block))
    picked: list[str] = []
    total_chars = 0
    for item in reversed(history[-limit:]):
        who = "用户" if item.get("role") == "user" else "助手"
        line = f"[{item.get('ts', '')}] {who}: {item.get('text', '')}"
        if picked and total_chars + len(line) + 1 > budget:
            break
        picked.append(line)
        total_chars += len(line) + 1
    picked.reverse()
    recent_str = "\n".join(picked) if picked else "（无）"
    return f"{summary_block}{recent_str}"


def _get_chat_session_lock(chat_id: str) -> threading.Lock:
    """每个管理员 chat_id 独享一把串行锁，防止并发 --resume 覆盖 turns/cid。"""
    with _CHAT_SESSION_LOCKS_GUARD:
        lk = _CHAT_SESSION_LOCKS.get(chat_id)
        if lk is None:
            lk = threading.Lock()
            _CHAT_SESSION_LOCKS[chat_id] = lk
        return lk


def _normalize_pending_sync(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for x in raw:
        s = str(x).strip()
        if s:
            out.append(s)
    return out[-8:]


def _load_tier1_sessions_unlocked(*, recover_corrupt: bool = False) -> tuple[dict[str, dict[str, Any]], bool]:
    """调用方必须已持有 _CONTEXT_LOCK。仅确认 JSON 真损坏时才备份并自愈，严禁因瞬时 PermissionError 清空会话（雷点 #34）。"""
    store, ok = read_json_safe(TIER1_SESSION_FILE, {}, expected_type=dict)
    if ok:
        return store, True
    if recover_corrupt and TIER1_SESSION_FILE.exists():
        # 严格区分“瞬时权限锁/IO 失败”与“真实 JSON 语法/根类型损坏”
        try:
            raw = TIER1_SESSION_FILE.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed, True
        except OSError as exc:
            print(f"[tier1-session-warn] 读取 tier1_sessions.json 遭遇瞬时 IO/权限锁，拒绝覆写: {exc}", flush=True)
            return {}, False
        except json.JSONDecodeError:
            pass
        try:
            bak = TIER1_SESSION_FILE.with_name(f"tier1_sessions.corrupt.{int(time.time())}.json")
            os.replace(TIER1_SESSION_FILE, bak)
            print(f"[tier1-session-warn] 检测到损坏的会话文件，已备份至 {bak.name} 并重建", flush=True)
            return {}, True
        except OSError as exc:
            print(f"[tier1-session-warn] 备份损坏会话文件失败，拒绝覆写原文件: {exc}", flush=True)
            return {}, False
    print("[tier1-session-warn] 读取 tier1_sessions.json 失败，本轮跳过持久化写入", flush=True)
    return {}, False


def _save_tier1_sessions_unlocked(data: dict[str, dict[str, Any]]) -> bool:
    """调用方必须已持有 _CONTEXT_LOCK。捕获 OSError 防止中断已生成的回复。"""
    try:
        atomic_write_json(TIER1_SESSION_FILE, data)
        return True
    except OSError as exc:
        print(f"[tier1-session-warn] 落盘 tier1_sessions.json 失败（已忽略，不影响回复）: {exc}", flush=True)
        return False


def _extract_tier1_session_entry(store: dict[str, Any], chat_id: str) -> dict[str, Any]:
    raw = store.get(chat_id)
    if not isinstance(raw, dict):
        return {"conversation_id": "", "turns": 0, "model": "", "effort": "", "epoch": 0, "pending_sync": []}
    return {
        "conversation_id": str(raw.get("conversation_id") or "").strip(),
        "turns": max(0, _safe_int(raw.get("turns"), 0)),
        "model": str(raw.get("model") or "").strip(),
        "effort": str(raw.get("effort") or "").strip(),
        "epoch": max(0, _safe_int(raw.get("epoch"), 0)),
        "created_at": str(raw.get("created_at") or ""),
        "updated_at": str(raw.get("updated_at") or ""),
        "pending_sync": _normalize_pending_sync(raw.get("pending_sync")),
    }


def _get_tier1_session(chat_id: str) -> dict[str, Any]:
    with _CONTEXT_LOCK:
        store, _ = _load_tier1_sessions_unlocked()
        return _extract_tier1_session_entry(store, chat_id)


def _update_tier1_session(
    chat_id: str,
    *,
    conversation_id: str,
    turns: int,
    model: str,
    effort: str = "",
    expected_epoch: int | None = None,
    consumed_sync: list[str] | None = None,
) -> bool:
    """原子更新一层会话态：校验 epoch 防清库僵尸复活，按精确差集移除已消费的 pending_sync。"""
    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
    with _CONTEXT_LOCK:
        store, ok = _load_tier1_sessions_unlocked(recover_corrupt=True)
        if not ok:
            return False
        prev = _extract_tier1_session_entry(store, chat_id)
        cur_epoch = prev["epoch"]
        if expected_epoch is not None and cur_epoch != expected_epoch:
            print(
                f"[tier1-session-stale] chat={chat_id} epoch changed ({expected_epoch}->{cur_epoch}), skip writeback",
                flush=True,
            )
            return False
        prev_cid = prev["conversation_id"]
        created_at = prev.get("created_at") or now_str if prev_cid == conversation_id else now_str
        cur_sync = list(prev["pending_sync"])
        if consumed_sync:
            rem_counts: dict[str, int] = {}
            for item in consumed_sync:
                rem_counts[item] = rem_counts.get(item, 0) + 1
            kept: list[str] = []
            for item in cur_sync:
                if rem_counts.get(item, 0) > 0:
                    rem_counts[item] -= 1
                else:
                    kept.append(item)
            cur_sync = kept
        store[chat_id] = {
            "conversation_id": conversation_id,
            "turns": max(0, _safe_int(turns, 0)),
            "model": model,
            "effort": (effort or "").strip(),
            "epoch": cur_epoch,
            "created_at": created_at,
            "updated_at": now_str,
            "pending_sync": cur_sync[-8:],
        }
        return _save_tier1_sessions_unlocked(store)


def _clear_tier1_session(chat_id: str, *, bump_epoch: bool = False) -> None:
    with _CONTEXT_LOCK:
        store, ok = _load_tier1_sessions_unlocked(recover_corrupt=True)
        if not ok:
            return
        prev = _extract_tier1_session_entry(store, chat_id)
        next_epoch = prev["epoch"] + (1 if bump_epoch else 0)
        if bump_epoch:
            store[chat_id] = {
                "conversation_id": "",
                "turns": 0,
                "model": "",
                "effort": "",
                "epoch": next_epoch,
                "created_at": "",
                "updated_at": "",
                "pending_sync": [],
            }
            _save_tier1_sessions_unlocked(store)
        elif chat_id in store:
            store[chat_id] = {
                "conversation_id": "",
                "turns": 0,
                "model": "",
                "epoch": next_epoch,
                "created_at": "",
                "updated_at": "",
                "pending_sync": prev["pending_sync"][-8:],
            }
            _save_tier1_sessions_unlocked(store)


def _append_tier1_sync_note(chat_id: str, user_text: str, assistant_reply: str) -> None:
    """当某轮由二层/三层处理或无状态降级回复用户后，记录简短同步便签供一层下次 --resume 时知情。"""
    if not TIER1_PERSISTENT_ENABLED:
        return
    u = (user_text or "").strip().replace("\n", " ")[:240]
    a = (assistant_reply or "").strip().replace("\n", " ")[:400]
    if not u and not a:
        return
    ts = time.strftime("%m-%d %H:%M")
    note = f"[{ts}] 用户: {u} | 我(二层): {a}"
    with _CONTEXT_LOCK:
        store, ok = _load_tier1_sessions_unlocked()
        if not ok:
            return
        prev = _extract_tier1_session_entry(store, chat_id)
        if not prev["conversation_id"]:
            return
        notes = list(prev["pending_sync"])
        notes.append(note)
        prev["pending_sync"] = notes[-8:]
        store[chat_id] = prev
        _save_tier1_sessions_unlocked(store)


def get_private_summary_report(chat_id: str) -> str:
    with _CONTEXT_LOCK:
        history = _load_context_store().get(chat_id, [])
        sentry = _load_summary_store().get(chat_id) or {}
        t1_store, _ = _load_tier1_sessions_unlocked()
        t1_sess = _extract_tier1_session_entry(t1_store, chat_id)
    s_txt = str(sentry.get("summary") or "").strip()
    s_ts = str(sentry.get("updated_at") or "尚未生成").strip()
    pending_cnt = len(sentry.get("pending") or [])
    cid = t1_sess.get("conversation_id") or ""
    sess_line = (
        f"• 一层原生连续会话：已激活 ({cid[:8]}… | {t1_sess.get('turns', 0)}/{TIER1_MAX_SESSION_TURNS} 轮，满轮自动无感换新)"
        if (TIER1_PERSISTENT_ENABLED and cid)
        else f"• 一层原生连续会话：{'待首条消息建链' if TIER1_PERSISTENT_ENABLED else '已关闭'}"
    )
    quota = _mem_deepener.get_memory_quota_summary(chat_id)
    return (
        f"=== 大号私聊实时上下文状态 ===\n"
        f"{sess_line}\n"
        f"• 最近原话底仓：{len(history)}/{MAX_CONTEXT_TURNS} 条\n"
        f"• 自动加深小本本：已用 {quota['used']}/{quota['limit']}，剩余空位 {quota['free_count']}（空位：{quota['free_slots_text']}，发 /mem 查看与管理）\n"
        f"• 待浓缩衔接条数：{pending_cnt} 条（满 {SUMMARY_BATCH_MIN} 条自动由本地 qwen3.5:4b 浓缩）\n"
        f"• 实时概括更新时间：{s_ts}\n\n"
        f"【当前实时前情概括】\n{s_txt or '（当前对话尚未超过滑窗，全部都在原话记忆里，暂无需浓缩）'}"
    )


def run_private_memory_deepen_now(chat_id: str) -> str:
    """立即对大号近期原话执行一次记忆加深提炼，返回可读汇报（建议在后台线程调用）。"""
    with _CONTEXT_LOCK:
        history = list(_load_context_store().get(chat_id, []))
    if not history:
        return "最近还没有私聊原话记录可以整理喵~"
    res = _mem_deepener.run_memory_deepen(
        chat_id,
        history,
        static_profile_card=_load_profile_card(),
    )
    if not res.get("ok"):
        return f"小本本整理暂时没跑通（原因：{res.get('reason', 'unknown')}），稍后再试试喵~"
    promoted = res.get("promoted") or []
    added = res.get("added") or []
    reinforced = res.get("reinforced") or []
    if not promoted and not added and not reinforced:
        return "翻了一遍最近聊天，没有需要新加或加深的新条目，小本本已经很齐啦喵~ (=^･ω･^=)"
    parts = ["小本本整理完毕喵~ (=^･ω･^=)"]
    if promoted:
        parts.append("• 新晋升为长期记忆：\n  - " + "\n  - ".join(promoted))
    if reinforced:
        parts.append("• 加深印象（计数 +1）：\n  - " + "\n  - ".join(reinforced))
    if added:
        parts.append("• 新增至候选观察池：\n  - " + "\n  - ".join(added))
    parts.append("发 `/mem` 可随时查看完整小本本。")
    return "\n".join(parts)


def handle_private_memory_command(chat_id: str, text: str) -> str | None:
    """处理 /mem 系列同步快捷指令（/mem run 由 main.py 异步派发以避免阻塞主循环）。"""
    raw = (text or "").strip()
    low = raw.lower()
    if low in ("/mem", "/小本本", "/加深记忆"):
        return _mem_deepener.get_deepened_memory_report(chat_id)
    if low in ("/mem clear", "/小本本 清空"):
        return _mem_deepener.clear_deepened_memories(chat_id)
    if low.startswith("/mem add ") or low.startswith("/小本本 加 "):
        content = raw.split(None, 2)[2].strip() if len(raw.split(None, 2)) >= 3 else ""
        ok, msg = _mem_deepener.add_manual_memory(chat_id, content)
        if ok and content:
            _append_tier1_sync_note(chat_id, f"[手动记入小本本] {content}", "已牢牢记在小本本里啦")
        return msg
    if low.startswith("/mem del ") or low.startswith("/小本本 删 "):
        target = raw.split(None, 2)[2].strip() if len(raw.split(None, 2)) >= 3 else ""
        ok, msg = _mem_deepener.delete_memory_item(chat_id, target)
        if ok and target:
            _append_tier1_sync_note(chat_id, f"[从小本本删除记忆 {target}]", "已按你的要求忘掉这条")
        return msg
    if low.startswith("/mem "):
        return "用法：`/mem` 查看小本本 | `/mem add <内容>` 手动记一条 | `/mem del <编号>` 删除 | `/mem run` 立刻整理 | `/mem clear` 清空"
    return None


def clear_private_context(chat_id: str) -> str:
    with _CONTEXT_LOCK:
        store, ok_ctx = _load_context_store_checked()
        if ok_ctx:
            store.pop(chat_id, None)
            _save_context_store(store)
        sstore, ok_sum = _load_summary_store_checked()
        if ok_sum:
            cur, _ = _normalize_summary_entry(sstore.get(chat_id))
            sstore[chat_id] = {
                "summary": "",
                "updated_at": "",
                "epoch": int(cur["epoch"]) + 1,
                "next_seq": int(cur["next_seq"]),
                "pending": [],
            }
            _save_summary_store(sstore)
        _clear_tier1_session(chat_id, bump_epoch=True)
    return "已清空大号私聊的连续会话、实时前情概括与近期滑窗，现在是全新话题啦喵~ (=^･ω･^=)"


def undo_private_turns(chat_id: str, rounds: int = 1) -> str:
    """
    撤回最近 N 轮（默认 1 轮，即最近一次用户+助手双方对话）：
    1. 从 sliding_context.json 末尾精确弹出最近 N 轮消息；
    2. 同步重置 tier1_sessions.json 的 conversation_id 并递增 epoch，
       让下一条消息自动用裁剪后的干净历史无感开启新会话，彻底抹除服务端上下文中误触红线/跑偏的那一轮污染，
       同时 100% 保留此前全部聊天记忆、静态底卡与小本本。
    """
    n_rounds = max(1, min(10, int(rounds or 1)))
    removed: list[dict[str, str]] = []
    with _CONTEXT_LOCK:
        store, ok_ctx = _load_context_store_checked()
        if not ok_ctx:
            return "上下文文件读取异常，暂时无法撤回喵~"
        history = list(store.get(chat_id, []))
        if not history:
            _clear_tier1_session(chat_id, bump_epoch=True)
            return "当前滑窗里已经没有可撤回的对话记录啦喵~"

        for _ in range(n_rounds):
            if not history:
                break
            last = history.pop()
            removed.append(last)
            if last.get("role") == "assistant" and history and history[-1].get("role") == "user":
                removed.append(history.pop())

        store[chat_id] = history
        _save_context_store(store)
        _clear_tier1_session(chat_id, bump_epoch=True)
        remain_cnt = len(history)

    removed.reverse()
    preview_lines: list[str] = []
    for it in removed[-4:]:
        who = "你" if it.get("role") == "user" else "我"
        snippet = " ".join(str(it.get("text") or "").split())[:36]
        if len(str(it.get("text") or "")) > 36:
            snippet += "…"
        preview_lines.append(f"• {who}：{snippet}")
    preview_block = "\n".join(preview_lines)
    return (
        f"已撤回最近 {len(removed)} 条对话记录，并重置了远端连续会话防污染（下条消息会自动带着之前剩下的 {remain_cnt} 条干净记录无缝续聊，底卡和小本本全都在）喵~ (=^･ω･^=)\n\n"
        f"【已抹除的内容】\n{preview_block}"
    )


def get_last_assistant_reply(chat_id: str) -> str:
    """获取私聊滑窗中一层助手最近一条有效回复文本（供 /voice 无参朗读使用）。"""
    with _CONTEXT_LOCK:
        store, ok_ctx = _load_context_store_checked()
        if not ok_ctx:
            return ""
        history = store.get(chat_id, [])
        for it in reversed(history):
            if it.get("role") == "assistant":
                txt = str(it.get("text") or "").strip()
                if txt:
                    return txt
    return ""
