#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""序列差分（LCS）与快照管理（继承自 qq-db-bridge）。"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from core.proc_utils import atomic_write_text


def key_of(ev: dict) -> str:
    return json.dumps(
        [
            2,
            ev.get("kind", "text"),
            "me" if ev.get("self") else "them",
            ev.get("senderUin") or "",
            ev.get("text") or "",
            ev.get("msgId") or "",
        ],
        ensure_ascii=False,
    )


def load_snapshot(path: Path) -> list[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_snapshot(path: Path, keys: list[str], max_len: int = 200) -> None:
    eff_max = max(max_len, len(keys)) if max_len <= 0 else max_len
    atomic_write_text(path, json.dumps(keys[-eff_max:], ensure_ascii=False))


def merge_snapshot_keys(prev_keys: list[str], cur_keys: list[str], max_len: int = 200) -> list[str]:
    """将旧快照尾部未出现在当前窗口的 key 保留在前方，再拼接当前窗口，动态扩容防止大窗口截断破基线。"""
    eff_max = max(int(max_len), len(cur_keys) + 60)
    if not prev_keys:
        return list(cur_keys)[-eff_max:]
    cur_set = set(cur_keys)
    tail_prev = [k for k in prev_keys if k not in cur_set]
    merged = tail_prev + list(cur_keys)
    return merged[-eff_max:]


def diff_events(prev_keys: list[str], events: list[dict]) -> dict:
    cur_keys = [key_of(ev) for ev in events]
    if not cur_keys:
        return {"ambiguous": False, "initial": False, "empty": True, "fresh": []}
    if not prev_keys:
        # 首次启动只建立基线，避免把历史消息全量重放给 Agent
        return {"ambiguous": False, "initial": True, "empty": False, "fresh": []}

    prev_set = set(prev_keys)
    first_cur: int | None = None
    for idx, k in enumerate(cur_keys):
        if k in prev_set:
            first_cur = idx
            break

    if first_cur is None:
        # 新旧窗口完全无交集（如瞬间刷屏超过窗口大小），fail-closed 不重放但调用方须重建基线
        return {"ambiguous": True, "initial": False, "empty": False, "fresh": []}

    anchor_key = cur_keys[first_cur]
    first_prev = prev_keys.index(anchor_key)
    prev_counts = Counter(prev_keys[first_prev:])

    fresh: list[dict] = []
    for idx in range(first_cur, len(cur_keys)):
        k = cur_keys[idx]
        if prev_counts[k] > 0:
            prev_counts[k] -= 1
        else:
            fresh.append(events[idx])

    return {
        "ambiguous": False,
        "initial": False,
        "empty": False,
        "fresh": fresh,
    }
