# ADR-009 · 管理员私聊一层原生连续会话与分层超级记忆（方案 C）

- **日期**：2026-12-29
- **背景**：管理员私聊原为每次无状态 `agy -p` 拼接 `20` 条原话滑窗 + `4B` 小模型压缩，日常高频闲聊 10 轮即失忆，细节与梗被压成公文腔。
- **决策**：
  1. `core/agy_runner.py` 新增 `build_agy_command(..., resume_id=...)` 与 `run_agy_session(...) -> (ok, text, conversation_id)`，向后完全兼容既有 `run_agy`。
  2. `policy/agy_router.py` 为管理员私聊启用原生持久化 `--resume` 连续会话（落盘 `state/tier1_sessions.json`），首次建链注入人设、常驻《个人近况底卡》（`state/private_profile_card.txt`）、`MEMORY.md` 与最近 30 条原话+结构化摘要；后续续聊仅发轻量消息流吃满服务端 Prompt Cache。
  3. 满 `120` 轮（`AGY_TIER1_MAX_SESSION_TURNS`）自动无感换新会话并带最新底卡+结构化摘要+30 条原话无缝接棒；若 `--resume` 失效则自动清理并降级重建新会话。
  4. 底层原话滑窗扩容至 `80` 条 / `28000` 字，摘要扩容至 `1200` 字三段式结构化概括；二层回复后写 `pending_sync` 便签在下轮自动同步给一层；`recall` 走干净无状态调用防 JSON 惯性泄漏并同步便签；`/undo [N]`（`/撤回`）精确弹出最近 N 轮原话并递增 `epoch` 重置远端 `cid` 防上下文污染；`/clear_ctx` 同步清空连续会话；`/ctx` 展示当前会话轮数。
  5. 日常私聊发图（非审查/非视频链接/非显式召唤主模型或生图）改由一层 `gemini-helium-medium` 走 `image_read_only` 只读沙箱识图后直接注入连续会话接话并附带 `[图意:...]` 入底仓，仅需动手干活时由一层按需 `escalate` 携带原图路径升级二层，省二层额度且记忆连贯。
- **验证**：`py_compile` 通过；两轮真实 `TwoTierAgyRouter.handle_message` 端到端冒烟验证同 `cid` 续聊精准复述暗号、`/ctx` 报告与 `/clear_ctx` 清理全部通过。
