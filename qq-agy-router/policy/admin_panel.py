#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
大号管理员控制面板与热更新配置管理器（state/router_config.json）：
- 仅大号白名单（ADMIN_UINS，默认 1321953490）可在私聊中查询状态面板、开关群聊、单独调节每个群/私聊的回复与生图频率。
- 所有改动即时落盘并生效，无需重启进程。
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from core.proc_utils import atomic_write_json, read_json_safe
from policy import agy_conv_bridge, safety_guard
from reader.mumu_reader import discover_adb_target

STATE_DIR = Path(__file__).resolve().parent.parent / "state"
CONFIG_FILE = STATE_DIR / "router_config.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "global_group_enabled": True,
    "guard_admin_outbound": False,
    "fast_local_triage": True,
    "breaking_news_radar_enabled": True,
    "groups": {
        "100000001": {
            "name": "示例交流群",
            "enabled": True,
            "reply_cooldown_sec": 5,
            "chime_cooldown_sec": 70,
            "img_cooldown_sec": 60,
            "msg_count": 0,
            "reply_count": 0,
            "img_count": 0,
            "last_active": "",
        }
    },
    "private_chats": {
        "1321953490": {
            "name": "大号(管理员)",
            "enabled": True,
            "is_admin": True,
            "reply_cooldown_sec": 0,
            "img_cooldown_sec": 0,
            "msg_count": 0,
            "reply_count": 0,
            "img_count": 0,
            "last_active": "",
        }
    },
}


class RouterConfigManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.start_ts = time.time()
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with self._lock:
            if not CONFIG_FILE.exists():
                self._save_unlocked(DEFAULT_CONFIG)

    def _load_unlocked_checked(self) -> tuple[dict[str, Any], bool]:
        data, ok_read = read_json_safe(CONFIG_FILE, DEFAULT_CONFIG, expected_type=dict)
        if not isinstance(data, dict):
            return json.loads(json.dumps(DEFAULT_CONFIG)), False
        data.setdefault("global_group_enabled", True)
        data.setdefault("guard_admin_outbound", False)
        data.setdefault("fast_local_triage", True)
        data.setdefault("breaking_news_radar_enabled", True)
        data.setdefault("groups", {})
        data.setdefault("private_chats", {})
        return data, ok_read

    def _load_unlocked(self) -> dict[str, Any]:
        data, _ = self._load_unlocked_checked()
        return data

    def _save_unlocked(self, data: dict[str, Any]) -> None:
        atomic_write_json(CONFIG_FILE, data)

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            return self._load_unlocked()

    def is_group_allowed(self, group_id: str) -> bool:
        cfg = self.get_config()
        if not cfg.get("global_group_enabled", True):
            return False
        g = cfg.get("groups", {}).get(str(group_id))
        return bool(g and g.get("enabled", False))

    def get_group_cfg(self, group_id: str) -> dict[str, Any] | None:
        return self.get_config().get("groups", {}).get(str(group_id))

    def is_guest_private_allowed(self, uin: str) -> bool:
        p = self.get_config().get("private_chats", {}).get(str(uin))
        return bool(p and not p.get("is_admin") and p.get("enabled", False))

    def get_private_cfg(self, uin: str) -> dict[str, Any] | None:
        return self.get_config().get("private_chats", {}).get(str(uin))

    def should_guard_admin_outbound(self) -> bool:
        return bool(self.get_config().get("guard_admin_outbound", False))

    def is_fast_local_triage_enabled(self) -> bool:
        return bool(self.get_config().get("fast_local_triage", True))

    def is_radar_enabled(self) -> bool:
        return bool(self.get_config().get("breaking_news_radar_enabled", True))

    def record_activity(self, kind: str, chat_id: str, replied: bool = False, sent_img: bool = False) -> None:
        with self._lock:
            cfg, ok_read = self._load_unlocked_checked()
            if not ok_read:
                return
            bucket = "groups" if kind == "group" else "private_chats"
            item = cfg.setdefault(bucket, {}).get(str(chat_id))
            if item is None:
                return
            item["msg_count"] = int(item.get("msg_count", 0)) + 1
            if replied:
                item["reply_count"] = int(item.get("reply_count", 0)) + 1
            if sent_img:
                item["img_count"] = int(item.get("img_count", 0)) + 1
            item["last_active"] = time.strftime("%m-%d %H:%M:%S")
            self._save_unlocked(cfg)

    def _get_gpu_summary(self) -> str:
        try:
            proc = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=utilization.gpu,memory.used,memory.total",
                    "--format=csv,noheader",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except Exception:
            pass
        return "未知"

    def render_status_panel(self) -> str:
        cfg = self.get_config()
        uptime_min = int((time.time() - self.start_ts) / 60)
        _adb, serial = discover_adb_target()
        gpu = self._get_gpu_summary()
        g_global = "开启" if cfg.get("global_group_enabled", True) else "全局静音"
        triage_st = "开启 (qwen3.5:4b)" if cfg.get("fast_local_triage", True) else "关闭 (直走云端一层)"
        radar_st = "开启 (≥90分报瓜)" if cfg.get("breaking_news_radar_enabled", True) else "关闭"

        lines = [
            "=== QQ 猫娘智能体状态面板 ===",
            f"运行状态：在线（已运行 {uptime_min} 分钟）",
            f"MuMu ADB：{serial} | GPU：{gpu}",
            f"群聊总开关：{g_global} | 本地分流：{triage_st} | 大瓜雷达：{radar_st}",
            "",
            "【私聊通道】",
        ]
        for cid, info in cfg.get("private_chats", {}).items():
            st = "开启" if info.get("enabled", True) else "静音"
            role = "管理员(全权限)" if info.get("is_admin") else "隔离客态"
            lines.append(
                f"- {info.get('name', cid)} ({cid}) [{st} | {role}] "
                f"回复CD:{info.get('reply_cooldown_sec', 0)}s 生图CD:{info.get('img_cooldown_sec', 0)}s "
                f"统计:收{info.get('msg_count', 0)}/回{info.get('reply_count', 0)}/图{info.get('img_count', 0)}"
            )

        lines.append("")
        lines.append("【群聊通道（物理隔离 · 禁控电脑 · 独立记忆）】")
        groups = cfg.get("groups", {})
        if not groups:
            lines.append("- （暂无接入群聊）")
        else:
            for gid, info in groups.items():
                st = "开启" if info.get("enabled", False) else "静音"
                lines.append(
                    f"- {info.get('name', gid)} ({gid}) [{st}] "
                    f"回复CD:{info.get('reply_cooldown_sec', 5)}s "
                    f"插话CD:{info.get('chime_cooldown_sec', 70)}s "
                    f"生图CD:{info.get('img_cooldown_sec', 60)}s "
                    f"统计:收{info.get('msg_count', 0)}/回{info.get('reply_count', 0)}/图{info.get('img_count', 0)}"
                )

        lines.extend(
            [
                "",
                "【管理员快捷指令】",
                "/status — 查看本面板",
                "/group on|off [群号] — 开关全局或指定群",
                "/group add <群号> <群名> — 新增接入群",
                "/friend add <QQ号> <好友名> — 新增隔离私聊好友",
                "/rate <ID|all> reply|chime|img <秒数> — 调频率",
                "/help — 查看完整指令表",
            ]
        )
        return "\n".join(lines)

    def render_help_table(self) -> str:
        return "\n".join(
            [
                "=== QQ 猫娘管理员指令表（仅大号私聊生效）===",
                "",
                "【1. 状态与帮助】",
                "• /status（或 /面板、状态面板）",
                "  作用：查看在线时长、ADB 端口、GPU 显存、所有群/私聊开关与统计",
                "• /help（或 /指令、指令表）",
                "  作用：查看本完整指令表",
                "",
                "【2. 群聊总控与白名单】",
                "• /group on / /group off",
                "  作用：一键开启 / 全局静音所有群聊",
                "• /group on <群号> / /group off <群号>",
                "  作用：单独开启 / 静音指定群（示例：/group off 100000001）",
                "• /group add <群号> <群名>",
                "  作用：新增接入白名单群（示例：/group add 123456 测试群）",
                "• /group del <群号>",
                "  作用：从白名单移除指定群",
                "",
                "【3. 好友客态私聊白名单（物理隔离 · 禁控电脑 · 独立记忆）】",
                "• /friend add <QQ号> <QQ昵称或备注名>",
                "  作用：允许该好友私聊小号（示例：/friend add 987654321 小明）",
                "  注意：名字填小号搜索框能搜到的备注/昵称或QQ号",
                "• /friend del <QQ号>",
                "  作用：移除该好友的私聊白名单",
                "",
                "【4. 独立调频（热生效，无需重启）】",
                "• /rate <群号|all> reply <秒数>",
                "  作用：调普通群友单人回复冷却（示例：/rate 100000001 reply 10）",
                "• /rate <群号|all> chime <秒数>",
                "  作用：调热门/情绪自动插话间隔（示例：/rate 100000001 chime 90）",
                "• /rate <群号|all> img <秒数>",
                "  作用：调普通群友单人生图冷却（示例：/rate 100000001 img 120）",
                "• /rate <私聊ID> reply|img|doc <秒数>",
                "  作用：调指定私聊通道的回复/生图/文档PPT生成冷却",
                "",
                "【5. 单会话开关】",
                "• /chat on <群号或QQ号> / /chat off <群号或QQ号>",
                "  作用：开启或静音指定群/好友私聊会话",
                "",
                "【6. QQ 防风控敏感词护盾与任务控制】",
                "• /banword list — 查看当前屏蔽词数量与大号出站保护状态",
                "• /banword add <词> / /banword del <词> — 热增删敏感词",
                "• /banword admin on|off — 开关管理员私聊出站敏感词保护",
                "• /triage on|off（或 /分流 开|关）— 热开关本地 qwen3.5:4b 极速分流（关闭后直走云端一层，省显存）",
                "• /stop（或 /cancel）— 立即中止当前正在后台运行的二层/三层任务",
                "• /ctx（或 /上下文）— 查看大号私聊实时记忆概括与滑窗状态",
                "• /undo [轮数]（或 /撤回）— 撤回最近 N 轮双方对话并无感重建干净会话（防误触污染，保留之前全部记忆）",
                "• /clear_ctx（或 /新话题）— 清空大号私聊实时概括与滑窗，开启全新话题",
                "• /mem（或 /小本本）— 查看/管理自动加深的小本本记忆（支持 /mem add / del / run / clear）",
                "",
                "【7. AGY 桌面/CLI 任意会话桥接与 X 吃瓜情报官】",
                "• /desktop <一句话>（或 /zg、@桌面端主会话）— 一键秒传给桌面端主会话并转发回复（支持引用任意 QQ 消息直接零复制转发）",
                "• /x [关键词]（或 /吃瓜、/情报）— 让桌面端主会话用已登录 X 浏览器按防营销号打分制刷一轮热瓜与高赞 AI 玩法并推回 QQ",
                "• /radar [on|off|now]（或 /大瓜雷达）— 静默大瓜雷达：白天定时免费巡逻，仅 ≥90 分核弹级大瓜主动发 QQ",
                "• /conv list（或 /conv）— 列出电脑上最近活跃的 AGY [GUI] 桌面会话与 [CLI] 会话",
                "• /conv status（或 /conv 账本）— 查看最近跨会话传话委派账本与状态",
                "• /retry [编号]（或 /重试）— 一键重发最近一次失败（或指定编号）的跨会话传话",
                "• /conv read [编号|ID|关键词|gui] [轮数] — 读取指定 AGY 会话最新回复（省略参数默认读桌面最新 1 轮，超长自动分段）",
                "• /conv send <gui|编号|ID> <指令> — 向指定 AGY 会话转告指令（GUI 走键鼠自动输入并盯日志回读，CLI 原生续接）并转发回复",
                "",
                "（说明：所有修改即时落盘热生效；大号 1321953490 默认豁免所有冷却限流；非管理员白名单私聊支持隔离生成 PPT/Word 文档）",
            ]
        )

    def handle_admin_command(self, text: str) -> str | None:
        """若文本是管理员指令，执行并返回回复；否则返回 None 交由正常路由。"""
        raw = text.strip()
        low = raw.lower()

        if low in ("/help", "/指令", "指令表"):
            return self.render_help_table()

        if low in ("/status", "/面板", "状态面板"):
            return self.render_status_panel()

        if not raw.startswith("/"):
            return None

        parts = raw.split()
        cmd = parts[0].lower()

        if cmd == "/group":
            if len(parts) < 2:
                return "用法：/group on|off [群号] 或 /group add <群号> <群名> 或 /group del <群号>"
            sub = parts[1].lower()
            with self._lock:
                cfg, ok_read = self._load_unlocked_checked()
                if not ok_read:
                    return "配置文件 router_config.json 读取异常，已拒绝覆写以防配置丢失，请先检查文件喵~"
                groups = cfg.setdefault("groups", {})

                if sub in ("on", "off"):
                    val = sub == "on"
                    if len(parts) == 2:
                        cfg["global_group_enabled"] = val
                        self._save_unlocked(cfg)
                        return f"已{'开启' if val else '全局静音'}所有群聊通道喵~ (=^･ω･^=)"
                    gid = parts[2].strip()
                    if gid not in groups:
                        return f"群 {gid} 还没在列表里，先用 `/group add {gid} 群名` 添加喵~"
                    groups[gid]["enabled"] = val
                    self._save_unlocked(cfg)
                    return f"群 {groups[gid].get('name', gid)} ({gid}) 已{'开启' if val else '静音'}喵~"

                if sub == "add" and len(parts) >= 3:
                    gid = parts[2].strip()
                    gname = " ".join(parts[3:]).strip() or gid
                    existing = groups.get(gid)
                    if isinstance(existing, dict):
                        existing["name"] = gname
                        existing["enabled"] = True
                        existing.setdefault("reply_cooldown_sec", 5)
                        existing.setdefault("chime_cooldown_sec", 45)
                        existing.setdefault("img_cooldown_sec", 60)
                        existing.setdefault("msg_count", 0)
                        existing.setdefault("reply_count", 0)
                        existing.setdefault("img_count", 0)
                        existing.setdefault("last_active", "")
                        self._save_unlocked(cfg)
                        return f"群 {gid} 已存在，已更新群名为「{gname}」并开启（历史统计与冷却配置已保留）喵~"
                    groups[gid] = {
                        "name": gname,
                        "enabled": True,
                        "reply_cooldown_sec": 5,
                        "chime_cooldown_sec": 45,
                        "img_cooldown_sec": 60,
                        "msg_count": 0,
                        "reply_count": 0,
                        "img_count": 0,
                        "last_active": "",
                    }
                    self._save_unlocked(cfg)
                    return f"已接入群聊：{gname} ({gid})，隔离记忆与防注入保护已同步开启喵~"

                if sub == "del" and len(parts) >= 3:
                    gid = parts[2].strip()
                    if gid in groups:
                        old_name = groups[gid].get("name", gid)
                        del groups[gid]
                        self._save_unlocked(cfg)
                        return f"已移除群聊：{old_name} ({gid})。"
                    return f"列表里没有群 {gid}。"

            return "用法：/group on|off [群号] 或 /group add <群号> <群名> 或 /group del <群号>"

        if cmd == "/rate":
            if len(parts) < 4:
                return "用法：/rate <群号|QQ号|all> <reply|chime|img|doc> <秒数>"
            target = parts[1].strip()
            metric = parts[2].lower()
            try:
                sec = max(0, int(parts[3]))
            except ValueError:
                return "秒数必须是整数，例如 `/rate 100000001 img 90`"

            field_map = {
                "reply": "reply_cooldown_sec",
                "chime": "chime_cooldown_sec",
                "img": "img_cooldown_sec",
                "doc": "doc_cooldown_sec",
            }
            if metric not in field_map:
                return "频率类型只支持 reply（回复CD）、chime（自动插话CD）、img（生图CD）、doc（私聊文档PPT生成CD）。"
            field = field_map[metric]

            with self._lock:
                cfg, ok_read = self._load_unlocked_checked()
                if not ok_read:
                    return "配置文件 router_config.json 读取异常，已拒绝覆写以防配置丢失，请先检查文件喵~"
                groups = cfg.setdefault("groups", {})
                privs = cfg.setdefault("private_chats", {})
                if target == "all":
                    for g in groups.values():
                        g[field] = sec
                    self._save_unlocked(cfg)
                    return f"已将所有群聊的 {metric} 冷却调整为 {sec} 秒喵~"
                if target in groups:
                    groups[target][field] = sec
                    self._save_unlocked(cfg)
                    return f"已将群 {groups[target].get('name', target)} ({target}) 的 {metric} 冷却调整为 {sec} 秒喵~"
                if target in privs:
                    if field == "chime_cooldown_sec":
                        return "私聊不支持 chime 参数，可用 reply、img 或 doc。"
                    privs[target][field] = sec
                    self._save_unlocked(cfg)
                    return f"已将私聊 {target} 的 {metric} 冷却调整为 {sec} 秒喵~"
            return f"未找到群或私聊 ID：{target}"

        if cmd == "/friend":
            if len(parts) < 3:
                return "用法：/friend add <QQ号> <好友名> 或 /friend del <QQ号>"
            sub = parts[1].lower()
            fuin = parts[2].strip()
            with self._lock:
                cfg, ok_read = self._load_unlocked_checked()
                if not ok_read:
                    return "配置文件 router_config.json 读取异常，已拒绝覆写以防配置丢失，请先检查文件喵~"
                privs = cfg.setdefault("private_chats", {})
                if sub == "add":
                    fname = " ".join(parts[3:]).strip() or fuin
                    if privs.get(fuin, {}).get("is_admin"):
                        return f"{fuin} 已经是管理员大号啦喵~"
                    existing = privs.get(fuin)
                    if isinstance(existing, dict):
                        existing["name"] = fname
                        existing["enabled"] = True
                        existing.setdefault("is_admin", False)
                        existing.setdefault("allow_doc", True)
                        existing.setdefault("reply_cooldown_sec", 3)
                        existing.setdefault("img_cooldown_sec", 60)
                        existing.setdefault("doc_cooldown_sec", 90)
                        existing.setdefault("msg_count", 0)
                        existing.setdefault("reply_count", 0)
                        existing.setdefault("img_count", 0)
                        existing.setdefault("last_active", "")
                        self._save_unlocked(cfg)
                        return f"客态好友 {fuin} 已存在，已更新备注名为「{fname}」并开启（历史统计与冷却配置已保留）喵~"
                    privs[fuin] = {
                        "name": fname,
                        "enabled": True,
                        "is_admin": False,
                        "allow_doc": True,
                        "reply_cooldown_sec": 3,
                        "img_cooldown_sec": 60,
                        "doc_cooldown_sec": 90,
                        "msg_count": 0,
                        "reply_count": 0,
                        "img_count": 0,
                        "last_active": "",
                    }
                    self._save_unlocked(cfg)
                    return f"已添加隔离客态私聊好友：{fname} ({fuin})（禁控电脑、禁读私人记忆、独立记忆、PPT/文档制作已开启）喵~"
                if sub == "del":
                    if privs.get(fuin, {}).get("is_admin"):
                        return "安全拦截：不能移除管理员大号！"
                    if fuin in privs:
                        old_name = privs[fuin].get("name", fuin)
                        del privs[fuin]
                        self._save_unlocked(cfg)
                        return f"已移除客态私聊好友：{old_name} ({fuin})。"
                    return f"客态私聊列表里没有 {fuin}。"
            return "用法：/friend add <QQ号> <好友名> 或 /friend del <QQ号>"

        if cmd == "/chat":
            if len(parts) < 3:
                return "用法：/chat on|off <群号或QQ号>"
            sub = parts[1].lower()
            cid = parts[2].strip()
            if sub in ("on", "off"):
                val = sub == "on"
                with self._lock:
                    cfg, ok_read = self._load_unlocked_checked()
                    if not ok_read:
                        return "配置文件 router_config.json 读取异常，已拒绝覆写以防配置丢失，请先检查文件喵~"
                    for bucket in ("groups", "private_chats"):
                        if cid in cfg.get(bucket, {}):
                            if not val and bucket == "private_chats" and cfg[bucket][cid].get("is_admin"):
                                return "安全拦截：不能静音管理员大号喵~"
                            cfg[bucket][cid]["enabled"] = val
                            self._save_unlocked(cfg)
                            return f"会话 {cid} 已{'开启' if val else '静音'}。"
                return f"未找到会话 ID：{cid}"
            return "用法：/chat on|off <群号或QQ号>"

        if cmd == "/banword":
            if len(parts) < 2:
                return "用法：/banword list | /banword add <词> | /banword del <词> | /banword admin on|off"
            sub = parts[1].lower()
            if sub == "list":
                words = safety_guard.list_banwords()
                admin_g = "开启" if self.should_guard_admin_outbound() else "关闭"
                sample = "、".join(words[:12]) + ("..." if len(words) > 12 else "")
                return (
                    f"【QQ 防风控敏感词护盾】\n"
                    f"- 词库总数：{len(words)} 条（支持去符号防拆字 + 本地小模型诱导复核）\n"
                    f"- 管理员私聊出站保护：{admin_g}\n"
                    f"- 词库路径：state/sensitive_words.txt\n"
                    f"- 部分示例：{sample}"
                )
            if sub == "add" and len(parts) >= 3:
                word = " ".join(parts[2:]).strip()
                _ok, msg = safety_guard.add_banword(word)
                return msg
            if sub == "del" and len(parts) >= 3:
                word = " ".join(parts[2:]).strip()
                _ok, msg = safety_guard.del_banword(word)
                return msg
            if sub == "admin" and len(parts) >= 3 and parts[2].lower() in ("on", "off"):
                val = parts[2].lower() == "on"
                with self._lock:
                    cfg, ok_read = self._load_unlocked_checked()
                    if not ok_read:
                        return "配置文件 router_config.json 读取异常，已拒绝覆写以防配置丢失，请先检查文件喵~"
                    cfg["guard_admin_outbound"] = val
                    self._save_unlocked(cfg)
                return f"已{'开启' if val else '关闭'}管理员私聊出站敏感词保护喵~"
            return "用法：/banword list | /banword add <词> | /banword del <词> | /banword admin on|off"

        if cmd in ("/triage", "/分流", "/本地分流"):
            if len(parts) == 1 or parts[1].lower() in ("status", "状态"):
                cur = self.is_fast_local_triage_enabled()
                return (
                    f"当前本地小模型分流（qwen3.5:4b）：{'开启' if cur else '关闭（直走云端一层判断）'}\n"
                    "用法：`/triage on` 开启 | `/triage off` 关闭（也支持 `/分流 开` / `/分流 关`）"
                )
            sub = parts[1].lower()
            if sub in ("on", "1", "true", "开", "开启"):
                val = True
            elif sub in ("off", "0", "false", "关", "关闭"):
                val = False
            else:
                return "用法：`/triage on` 开启 | `/triage off` 关闭（或 `/分流 开` / `/分流 关`）"
            with self._lock:
                cfg, ok_read = self._load_unlocked_checked()
                if not ok_read:
                    return "配置文件 router_config.json 读取异常，已拒绝覆写以防配置丢失，请先检查文件喵~"
                cfg["fast_local_triage"] = val
                self._save_unlocked(cfg)
            if val:
                return "已开启本地小模型（qwen3.5:4b）极速分流，立即热生效喵~ (=^･ω･^=)"
            return "已关闭本地小模型分流，后续大号私聊将直接由云端一层模型统一判断（省显存、不误切），立即热生效喵~ (=^･ω･^=)"

        if cmd in ("/radar", "/大瓜雷达", "/雷达"):
            if len(parts) >= 2:
                sub = parts[1].lower()
                if sub in ("on", "1", "true", "开", "开启"):
                    val = True
                elif sub in ("off", "0", "false", "关", "关闭"):
                    val = False
                elif sub in ("now", "status", "扫", "状态"):
                    return None
                else:
                    return "用法：/radar [status|now|on|off]（支持 `/大瓜雷达 扫` / `/大瓜雷达 开` / `/大瓜雷达 关`）"
                with self._lock:
                    cfg, ok_read = self._load_unlocked_checked()
                    if not ok_read:
                        return "配置文件 router_config.json 读取异常，已拒绝覆写以防配置丢失，请先检查文件喵~"
                    cfg["breaking_news_radar_enabled"] = val
                    self._save_unlocked(cfg)
                if val:
                    return "已开启顶级大瓜静默雷达（白天定时零额度巡逻，仅 ≥90 分核弹级大瓜主动发 QQ，平时绝对安静）喵~"
                return "已关闭顶级大瓜静默雷达喵~"
            return None

        if cmd == "/conv":
            if len(parts) == 1 or parts[1].lower() in ("list", "ls", "列表"):
                _, text_out = agy_conv_bridge.list_conversations()
                return text_out
            sub = parts[1].lower()
            if sub in ("status", "ledger", "账本", "状态"):
                return agy_conv_bridge.format_ledger_report()
            if sub in ("read", "cat", "show", "读", "查看"):
                target = parts[2] if len(parts) >= 3 else "gui"
                turns = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 1
                return agy_conv_bridge.read_conversation(target, turns=turns)
            if sub in ("send", "say", "发", "转告"):
                return "用法：/conv send <gui|编号|ID> <要转告的指令>"
            return "用法：/conv list | /conv status | /conv read [编号|ID|关键词|gui] [轮数] | /conv send <gui|编号|ID> <指令> | /retry [编号]"

        return None
