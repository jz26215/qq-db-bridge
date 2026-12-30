# ADR-010 · 管理员私聊自动记忆加深与动态小本本（Frequency-based Promotion）

- **日期**：2026-12-29
- **背景**：静态个人底卡（`state/private_profile_card.txt`）仅靠手动维护，聊天中自然形成的新梗、爱称、习惯与近期动态在滚窗或 120 轮会话换新后容易逐渐变淡。
- **决策**：
  1. 新增 `policy/private_memory_deepener.py`，持久化至 `state/private_learned_memories.json`（按 `chat_id` 分桶，不覆写静态底卡防自主篡改）。
  2. 实现“候选观察池（`count=1`）→ 反复提及（`count>=2`）或用户显式要求记住（`explicit=True`）→ 正式晋升（`promoted`）”机制；区分 `stable`（极慢衰减）与 `recent`（自然新旧交替），上限 `20` 条正式 + `25` 条候选，防止 Prompt 膨胀。
  3. 后台异步调用本地免费 `qwen3.5:4b`（每满 `10` 条消息或命中“帮我记住/记在小本本”即触发，带 `chat_id` 单飞互斥防并发重复计数），代码层执行 `valid_ids` 强校验、字符 bigram 相似度二次去重与寒暄垃圾过滤。
  4. `policy/agy_router.py` 在 Tier-1 建链与 120 轮换新时自动注入已晋升小本本；`main.py` 接入零防抖 `/mem`、`/mem add`、`/mem del`、`/mem run`（后台异步不阻塞主循环）、`/mem clear` 快捷管理指令。
- **验证**：`py_compile` 4 文件全过；单元测试覆盖寒暄过滤、幻觉 ID 拦截、相似度去重晋升与指令链路；真实本地 Ollama 两轮冒烟验证第 1 轮入候选（8.48s）、第 2 轮热缓存自动晋升（1.39s）。
