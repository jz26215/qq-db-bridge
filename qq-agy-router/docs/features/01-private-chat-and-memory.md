# 功能域行为验收图谱 01 · 管理员私聊、记忆与专属表情包

> 借鉴 `poteto/verification-skill-example`：改动本域代码前后，只需读本页（< 40 行）而非整仓文档。

## 1. 核心入口与文件
- 三级路由：`policy/agy_router.py`（`TwoTierAgyRouter.handle_message`）
- 上下文与连续会话：`policy/private_context.py`（`sliding_context.json`、`tier1_sessions.json`、`private_session_summary.json`）
- 小本本：`policy/private_memory_deepener.py`（`private_learned_memories.json`，默认 `AGY_MEMORY_AUTO_OLLAMA=0`，由 Tier-1 `memory_note` 掌握写入权）
- 执行底座：`core/agy_runner.py`（`run_agy_session`、`resolve_model_effort`、瞬时 `EOF` 重试）

## 2. 最小验证 Harness 命令
```powershell
python scripts/verify_invariants.py
python main.py --test-admin "/status"
```

## 3. AI 最常“假装修好”的 5 个坑（验收必盯）
1. **漏掉 `import json` 或只测 happy path**：`recover_corrupt=True` 仅在文件损坏进入 `except json.JSONDecodeError` 时才执行，必须用损坏 JSON 实测。
2. **默认 `proc_runner` 屏蔽重试**：`agy_router.py` 显式传 `proc_runner=run_proc_with_tree_kill`，修改 `run_agy_session` 重试逻辑必须测试该路径。
3. **`AGY_TIER1_PERSISTENT=0` 导致 `snap_epoch=0 != disk_epoch`**：`handle_message` 入口必须无条件读磁盘 `initial_epoch`。
4. **小本本 `/mem clear` 重置 `next_id=1`**：必须递增 `epoch` 且保留单调递增 `next_id`，防止后台滞后线程覆写新条目。
5. **私聊表情包越权**：`stickers_private/` 仅 `allow_private=True` 路径可见，严禁任何群聊/客态路径扫描或引用。
