# ADR-013 · 跨会话委派账本、`/retry` 重试、一层助手知情同步与流式死循环熔断

- **日期**：2026-12-31
- **状态**：Accepted & Verified（已通过独立只读子智能体找茬验收并修复全部 4 项 P0 + 5 项 P1）

## 背景
1. `/desktop`、`/x`、`/conv send` 原走管理员零防抖快捷通道，既无持久化委派状态账本，也未同步写入一层助手一层上下文，导致排障时询问一层助手“刚才那条卡住没”她一无所知；
2. 偶发 GUI 焦点偏移导致“未检测到落盘”时，用户只能重新打字或复制长提示词；
3. 二层/三层流式调用缺少重复工具死循环熔断，一旦模型陷入死循环容易白烧额度。

## 决策与实现
1. **持久化委派账本（`policy/agy_conv_bridge.py` -> `state/conv_ledger.json`）**：
   - 借鉴 `pizza-agent/pizza` 的 `tell-ledger.json`：保留最近 20 条跨会话委派记录，全程追踪 `queued -> sending -> waiting_reply / waiting_async -> completed / failed / retried`（含 CLI 路径与前置拦截分支全闭环）；
   - 新增 `/conv status`（`/conv 账本`）查看最近任务状态；
   - `_detect_gui_delivery` 放宽至 16s 并对探测片段做空白归一化防换行误判，同时在 `_inspect_conv_progress_since` 中收窄 `max_step` 防止 `CHECKPOINT` 元事件阻塞收尾。
2. **一键重试 `/retry`（`main.py` & `policy/admin_panel.py`）**：
   - 支持 `/retry`（优先重发最近一条 `failed`，若无则取最新一条；重发后将原失败条目置为 `retried` 防反复复活）及 `/retry <正整数编号>`（严格拦截非法参数，绝不静默重发）。
3. **一层助手知情同步（`main.py`）**：
   - `_dispatch_gui_or_conv` 在任务发出时及任务完成/失败/异常时，自动将精简摘要写入 `append_turn` 与 `_append_tier1_sync_note`，让一层助手对跨会话传话进度与失败原因完全知情。
4. **流式工具死循环哈希熔断（`core/agy_runner.py`）**：
   - 新增 `ToolLoopDetector(max_consecutive=6)`（可由 `AGY_MAX_IDENTICAL_TOOL_ROUNDS` 调节），统一 `[tool_name, args_str]` SHA-1 签名并对 `step_index` 与 `call_id` 协同去重；连续 6 轮不同调用执行完全相同参数即强杀进程树并提示用户。
