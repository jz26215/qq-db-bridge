# ADR-011 · 主体架构瘦身、模块拆分与历史遗留清理

- **日期**：2026-12-30
- **背景**：项目历经多轮快速迭代后，`policy/agy_router.py` 膨胀至 2,057 行（`handle_message` 单函数 563 行），同时残留早期未使用的 `reader/read_messages.py`、`sender.py` `custom-cmd` 模式、零调用包装函数与重复工具函数。
- **决策**：
  1. 拆分独立模块 `policy/private_context.py`，接管私聊原话底仓、滚动摘要、`tier1_sessions` 持久会话态及 `/ctx`、`/clear_ctx`、`/undo`、`/mem` 指令，并在 `policy/agy_router.py` 保持全部名称兼容重导出。
  2. 瘦身 `policy/agy_router.py`（2,057 → ~1,415 行）：删除零调用死代码（`_ensure_isolated_sandbox_hooks`、`_build_isolation_context`），将 `_load_persona_skill` 迁至唯一使用方 `policy/group_agent.py`，收口冗余多层直通正则，并将 `handle_message` 中的图片/视频/链接 brief 构造拆分为独立静态方法。
  3. 移除历史废弃路径：删除不再使用的 `reader/read_messages.py` 及其在 `main.py` 中的旧分支，移除 `sender/sender.py` 中的 `custom-cmd` 遗留模式（仅保留 `mumu-chroot` 与 `dry-run`）。
  4. 公共小工具 `env_int`、`safe_int` 统一收口至 `core/proc_utils.py`。
  5. 全部 38 条既定防线（跨进程 X11 锁、防复读、双层物理沙箱、进程树强杀、原子落盘等）完整保留不动。
- **验证**：全项目 Python 文件 `py_compile` 零报错；回归单测覆盖模块导入兼容、直通正则正反例、`/undo`、`/ctx`、`/mem`、`/triage` 与 `dry-run` 发送；单实例重启后 `main.py` 与 MuMu 桥接 `/health` HTTP 200 正常。
