# 功能域行为验收图谱 02 · 跨会话桥接、委派账本与情报推送

> 借鉴 `poteto/verification-skill-example`：改动跨会话桥接或情报雷达时只读本页。

## 1. 核心入口与文件
- 跨会话桥接与账本：`policy/agy_conv_bridge.py`（`send_to_conversation`、`ledger_*`、`_locate_gui_chat_input_uia`）
- 大瓜雷达与日报推送：`policy/breaking_news_watcher.py`（`run_radar_scan`、`check_daily_scout_report_once`、`is_admin_chat_quiet`）
- 入口分发：`main.py`（`_handle_admin_fast_command`、`_submit_conv_job` 串行锁）

## 2. 最小验证 Harness 命令
```powershell
python scripts/verify_invariants.py
python policy/agy_conv_bridge.py list
```

## 3. AI 最常“假装修好”的 5 个坑（验收必盯）
1. **在 QQ `/desktop` 回合内重启路由器**：会直接杀掉正在等当前回复转发回 QQ 的旧 `main.py`，导致回信丢包。
2. **异步子代理提前退出**：`transcript.jsonl` 出现 `invoke_subagent/send_message/run_workflow` 后，必须等 `pending_subagents` 清空且 `SYSTEM_MESSAGE` 唤醒后再返回最终结果，同时检查 `truncated_fields` 从 `transcript_full.jsonl` 补全原文。
3. **125% DPI 坐标偏移**：PowerShell UIA 返回物理像素，Python `SetCursorPos` 用逻辑像素，必须走窗口矩形等比映射。
4. **热聊中强行推送大汇报**：自动日报与后台大瓜雷达必须过 `is_admin_chat_quiet`（默认 60s 安静窗口）；热聊暂缓时**绝不能更新 `daily_scout_report_seen.json` 哈希**。
5. **并发 `/desktop` 自杀串台与在途 `/retry`**：GUI 目标必须经 `conv_target_locks` 全周期串行；无参 `/retry` 必须拒绝在途态且不复活已越过的旧 `failed`。
