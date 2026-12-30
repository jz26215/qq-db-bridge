#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
顶级大瓜静默雷达（policy/breaking_news_watcher.py）：
- 平时无事绝对安静，绝不无聊刷屏、绝不半夜打扰（仅在 08:30~23:30 巡逻）；
- 零云端额度消耗、零浏览器抢焦点：
  1. 定期抓取公开高权重 AI/科技信源（Hacker News 高分榜、Google 官方博客 RSS、r/LocalLLaMA 热门）；
  2. 通过 state/breaking_news_seen.json 按条目 ID/URL 永久去重，同一件事绝不复读；
  3. 仅用本地免费 Ollama (qwen3.5:4b) 铁血打分（0~100）：只有 >=90 分的核弹级大瓜
     或用户核心工具（Gemini/Antigravity/Claude/GPT/Ollama/MuMu/QQ）重大异动才主动推送到 QQ 私聊；
  4. 支持 /radar on|off 热开关与 /radar now 手动试扫。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any, Callable

from core.agy_runner import STATE_DIR, as_bool, call_ollama_json
from core.proc_utils import atomic_write_json, env_int, read_json_safe

SEEN_FILE = STATE_DIR / "breaking_news_seen.json"
CONFIG_FILE = STATE_DIR / "router_config.json"

RADAR_INTERVAL_SEC = env_int("RADAR_INTERVAL_SEC", 10800, minimum=600)  # 默认每 3 小时巡逻一次
RADAR_THRESHOLD_SCORE = env_int("RADAR_THRESHOLD_SCORE", 90, minimum=60)
RADAR_DAILY_PUSH_CAP = env_int("RADAR_DAILY_PUSH_CAP", 3, minimum=1)
RADAR_ACTIVE_START_HOUR = 8
RADAR_ACTIVE_START_MIN = 30
RADAR_ACTIVE_END_HOUR = 23
RADAR_ACTIVE_END_MIN = 30

_SEEN_LOCK = threading.RLock()
_SCAN_LOCK = threading.Lock()

_AI_TECH_KW_RE = re.compile(
    r"\b(?:ai|llm|gpt|openai|chatgpt|codex|claude|anthropic|gemini|google\s*ai|deepmind|antigravity|"
    r"deepseek|qwen|ollama|llama|mistral|grok|xai|mcp|agent|model\s*weight|8-k|breach|leak|"
    r"cursor|windsurf|nvidia|cuda|vram|hugging\s*face|open\s*weights|sillytavern)\b",
    flags=re.IGNORECASE,
)

_HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) qq-agy-radar/1.0",
    "Accept": "application/json, application/xml, text/xml, */*",
}


def is_radar_enabled() -> bool:
    if os.environ.get("RADAR_ENABLED", "1").strip() != "1":
        return False
    cfg, ok = read_json_safe(CONFIG_FILE, {}, expected_type=dict)
    if ok and isinstance(cfg, dict) and "breaking_news_radar_enabled" in cfg:
        return as_bool(cfg.get("breaking_news_radar_enabled"), default=True)
    return True


def is_within_active_hours(now_tm: time.struct_time | None = None) -> bool:
    tm = now_tm or time.localtime()
    cur_mins = tm.tm_hour * 60 + tm.tm_min
    start_mins = RADAR_ACTIVE_START_HOUR * 60 + RADAR_ACTIVE_START_MIN
    end_mins = RADAR_ACTIVE_END_HOUR * 60 + RADAR_ACTIVE_END_MIN
    return start_mins <= cur_mins <= end_mins


def _http_get_text(url: str, timeout: float = 8.0) -> str | None:
    req = urllib.request.Request(url, headers=_HTTP_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(512 * 1024)
            return raw.decode("utf-8", errors="replace")
    except Exception:
        return None


def _fetch_hn_candidates(max_items: int = 8) -> list[dict[str, Any]]:
    raw_ids = _http_get_text("https://hacker-news.firebaseio.com/v0/topstories.json", timeout=8.0)
    if not raw_ids:
        return []
    try:
        ids = json.loads(raw_ids)[:35]
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for item_id in ids:
        if len(out) >= max_items:
            break
        raw_it = _http_get_text(f"https://hacker-news.firebaseio.com/v0/item/{item_id}.json", timeout=5.0)
        if not raw_it:
            continue
        try:
            it = json.loads(raw_it)
        except Exception:
            continue
        if not isinstance(it, dict) or it.get("type") != "story":
            continue
        title = str(it.get("title") or "").strip()
        score = int(it.get("score") or 0)
        if score < 160 or not _AI_TECH_KW_RE.search(title):
            continue
        url = str(it.get("url") or f"https://news.ycombinator.com/item?id={item_id}").strip()
        out.append(
            {
                "id": f"hn:{item_id}",
                "source": "HackerNews",
                "title": title[:160],
                "score": score,
                "url": url,
            }
        )
    return out


def _fetch_google_blog_candidates(max_items: int = 5) -> list[dict[str, Any]]:
    xml_txt = _http_get_text("https://blog.google/rss/", timeout=8.0)
    if not xml_txt:
        return []
    out: list[dict[str, Any]] = []
    try:
        root = ET.fromstring(xml_txt)
        for item in root.findall(".//item")[:20]:
            if len(out) >= max_items:
                break
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            if not title or not _AI_TECH_KW_RE.search(title):
                continue
            out.append(
                {
                    "id": f"gblog:{link or title[:60]}",
                    "source": "GoogleBlog",
                    "title": title[:160],
                    "score": 500,
                    "url": link,
                }
            )
    except Exception:
        return []
    return out


def _fetch_reddit_localllama_candidates(max_items: int = 6) -> list[dict[str, Any]]:
    raw = _http_get_text("https://www.reddit.com/r/LocalLLaMA/hot.json?limit=15", timeout=8.0)
    if not raw:
        return []
    out: list[dict[str, Any]] = []
    try:
        data = json.loads(raw)
        children = data.get("data", {}).get("children", [])
        for ch in children:
            if len(out) >= max_items:
                break
            d = ch.get("data") or {}
            if d.get("stickied"):
                continue
            title = str(d.get("title") or "").strip()
            ups = int(d.get("ups") or 0)
            if ups < 250 or not title:
                continue
            pid = str(d.get("id") or "")
            perm = str(d.get("permalink") or "")
            out.append(
                {
                    "id": f"reddit:{pid}",
                    "source": "r/LocalLLaMA",
                    "title": title[:160],
                    "score": ups,
                    "url": f"https://www.reddit.com{perm}" if perm else "",
                }
            )
    except Exception:
        return []
    return out


def fetch_all_candidates() -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for fn in (_fetch_hn_candidates, _fetch_google_blog_candidates, _fetch_reddit_localllama_candidates):
        try:
            results.extend(fn())
        except Exception:
            continue
    return results


def _load_seen_store() -> tuple[dict[str, Any], bool]:
    with _SEEN_LOCK:
        data, ok = read_json_safe(
            SEEN_FILE,
            {"seen_ids": [], "pushed_today_date": "", "pushed_today_count": 0, "last_scan_at": ""},
            expected_type=dict,
        )
        if not isinstance(data, dict):
            return {"seen_ids": [], "pushed_today_date": "", "pushed_today_count": 0, "last_scan_at": ""}, False
        data.setdefault("seen_ids", [])
        data.setdefault("pushed_today_date", "")
        data.setdefault("pushed_today_count", 0)
        data.setdefault("last_scan_at", "")
        return data, ok


def _save_seen_store(data: dict[str, Any]) -> None:
    with _SEEN_LOCK:
        data["seen_ids"] = list(dict.fromkeys(str(x) for x in data.get("seen_ids", [])))[-300:]
        atomic_write_json(SEEN_FILE, data)


def _evaluate_candidates_with_ollama(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not candidates:
        return None
    valid_ids = {c["id"] for c in candidates}
    lines = [
        f"[{c['id']}] ({c['source']} | 热度:{c['score']}) {c['title']}"
        for c in candidates[:15]
    ]
    obj = call_ollama_json(
        system_prompt=(
            "你是 AI 圈顶级大瓜雷达的铁血审核官。请从以下刚抓到的科技/AI 热门条目中，判断有没有值得立刻主动通知用户的【核弹级大瓜】。\n"
            "严格输出合法 JSON：\n"
            "{\"top_score\": 0到100整数, \"picked_ids\": [\"精确复制方括号内ID\"], \"headline\": \"一句话概括最炸裂的事件\", \"qq_message\": \"仅当 top_score>=90 时写一段 80~180 字、像活人朋友在 QQ 上随手发消息报瓜的中文快报（自然鲜活、严禁AI腔套话、不用Markdown符号），否则留空字符串\"}\n"
            "极其严格的打分红线（宁可漏报，绝不乱推水货）：\n"
            "- 90~100 分（必须立刻报瓜）：① Gemini / Antigravity / Claude / OpenAI(GPT/Codex) / DeepSeek / Qwen / Ollama 出现重大安全泄露/8-K/停服/断崖改规则/免费重置额度；② 旗舰大模型正式发布或核弹级开源权重释出；③ 全网刷屏的行业级史诗大瓜或戏剧性事件；\n"
            "- 60~89 分（不推送）：普通论文、常规小版本更新、一般工具推荐、个人观点吐槽；\n"
            "- 0~59 分（不推送）：普通开发杂谈、水贴、营销广告。\n"
            "picked_ids 必须原样复制方括号里的真实 ID，严禁编造 ID。"
        ),
        user_prompt="【待评估候选条目】\n" + "\n".join(lines) + "\n\n请严格输出 JSON：",
        num_predict=700,
        timeout=35,
        num_ctx=8192,
    )
    if not isinstance(obj, dict):
        return None
    try:
        top_score = int(obj.get("top_score") or 0)
    except (TypeError, ValueError):
        top_score = 0
    raw_picked = obj.get("picked_ids")
    picked_ids = [str(x).strip() for x in raw_picked if str(x).strip() in valid_ids] if isinstance(raw_picked, list) else []
    return {
        "top_score": max(0, min(100, top_score)),
        "picked_ids": picked_ids[:3],
        "headline": str(obj.get("headline") or "").strip()[:120],
        "qq_message": str(obj.get("qq_message") or "").strip()[:500],
    }


def run_radar_scan(*, manual: bool = False, dry_run: bool = False) -> dict[str, Any]:
    """
    执行一次静默大瓜扫描：
    - manual=False（自动定时）：受活跃时段与每日推送上限约束，仅 >=90 分返回 push_text；
    - manual=True（/radar now）：忽略活跃时段，返回详细巡逻报告供管理员查看；
    - dry_run=True（测试用）：不写入 state/breaking_news_seen.json。
    """
    if not _SCAN_LOCK.acquire(blocking=False):
        return {"ok": False, "reason": "scan_already_running"}
    try:
        today_str = time.strftime("%Y-%m-%d")
        now_str = time.strftime("%m-%d %H:%M")
        seen_data, ok_seen = _load_seen_store()
        if not ok_seen:
            return {"ok": False, "reason": "seen_store_read_error"}

        if seen_data.get("pushed_today_date") != today_str:
            seen_data["pushed_today_date"] = today_str
            seen_data["pushed_today_count"] = 0

        if not manual:
            if not is_radar_enabled():
                return {"ok": True, "skipped": "disabled"}
            if not is_within_active_hours():
                return {"ok": True, "skipped": "quiet_hours"}
            if int(seen_data.get("pushed_today_count") or 0) >= RADAR_DAILY_PUSH_CAP:
                return {"ok": True, "skipped": "daily_cap_reached"}

        all_cands = fetch_all_candidates()
        seen_set = set(str(x) for x in seen_data.get("seen_ids", []))
        fresh_cands = [c for c in all_cands if c["id"] not in seen_set]

        if not fresh_cands:
            if not dry_run:
                seen_data["last_scan_at"] = now_str
                _save_seen_store(seen_data)
            return {
                "ok": True,
                "fetched": len(all_cands),
                "fresh": 0,
                "top_score": 0,
                "should_push": False,
                "headline": "",
                "push_text": "",
            }

        eval_res = _evaluate_candidates_with_ollama(fresh_cands)
        if eval_res is None:
            return {"ok": False, "reason": "ollama_eval_failed", "fetched": len(all_cands), "fresh": len(fresh_cands)}

        top_score = int(eval_res["top_score"])
        should_push = bool(top_score >= RADAR_THRESHOLD_SCORE and eval_res["qq_message"])
        picked_urls = [c["url"] for c in fresh_cands if c["id"] in eval_res["picked_ids"] and c.get("url")]

        push_text = ""
        if should_push:
            push_text = f"【大瓜雷达紧急快报 · {top_score}分】\n{eval_res['qq_message']}"
            if picked_urls:
                push_text += "\n原帖：" + picked_urls[0]

        if not dry_run:
            # 无论是否达到推送阈值，已评估过的条目全部入 seen_ids 防止反复重复评估
            seen_data["seen_ids"] = list(seen_data.get("seen_ids", [])) + [c["id"] for c in fresh_cands]
            seen_data["last_scan_at"] = now_str
            if should_push:
                seen_data["pushed_today_count"] = int(seen_data.get("pushed_today_count") or 0) + 1
            _save_seen_store(seen_data)

        return {
            "ok": True,
            "fetched": len(all_cands),
            "fresh": len(fresh_cands),
            "top_score": top_score,
            "should_push": should_push,
            "headline": eval_res["headline"],
            "push_text": push_text,
        }
    finally:
        _SCAN_LOCK.release()


def get_radar_status_report() -> str:
    seen_data, _ = _load_seen_store()
    enabled = is_radar_enabled()
    today_str = time.strftime("%Y-%m-%d")
    pushed_cnt = int(seen_data.get("pushed_today_count") or 0) if seen_data.get("pushed_today_date") == today_str else 0
    return (
        "=== 顶级大瓜静默雷达状态 ===\n"
        f"• 开关状态：{'开启' if enabled else '关闭'}\n"
        f"• 巡逻频率：每 {RADAR_INTERVAL_SEC // 60} 分钟（仅 08:30~23:30 活跃时段，平时无大瓜绝对静音）\n"
        f"• 触发红线：本地 4B 铁血打分 ≥ {RADAR_THRESHOLD_SCORE} 分（今日已推 {pushed_cnt}/{RADAR_DAILY_PUSH_CAP} 次）\n"
        f"• 上次巡逻：{seen_data.get('last_scan_at') or '尚未巡逻'} | 已去重条目：{len(seen_data.get('seen_ids', []))} 条\n"
        "用法：`/radar on` 开启 | `/radar off` 关闭 | `/radar now` 立刻手动巡逻一次"
    )


def start_radar_background_thread(
    on_breaking_news: Callable[[str, str], None],
    *,
    initial_delay_sec: float = 120.0,
) -> threading.Thread:
    """启动后台静默巡逻守护线程；仅当命中 >=90 分顶级大瓜时回调 on_breaking_news(headline, push_text)。"""

    def _loop() -> None:
        time.sleep(max(10.0, initial_delay_sec))
        while True:
            try:
                res = run_radar_scan(manual=False)
                if res.get("ok") and res.get("should_push") and res.get("push_text"):
                    print(
                        f"[radar-hit] score={res.get('top_score')} headline={res.get('headline', '')[:60]}",
                        flush=True,
                    )
                    on_breaking_news(str(res.get("headline") or ""), str(res["push_text"]))
                elif res.get("ok") and not res.get("skipped"):
                    print(
                        f"[radar-quiet] fetched={res.get('fetched')} fresh={res.get('fresh')} top_score={res.get('top_score')}",
                        flush=True,
                    )
            except Exception as exc:
                print(f"[radar-err] {exc}", flush=True)
            time.sleep(RADAR_INTERVAL_SEC)

    t = threading.Thread(target=_loop, name="breaking-news-radar", daemon=True)
    t.start()
    return t
