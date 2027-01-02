# 功能域行为验收图谱 03 · 群聊物理沙箱、风控护盾与发送层

> 借鉴 `poteto/verification-skill-example`：改动群聊、安全隔离或 QQ 发送层时只读本页。

## 1. 核心入口与文件
- 群聊/客态隔离：`policy/group_agent.py`、`policy/doc_builder.py`
- 工具守门与沙箱：`policy/sandbox_tool_gate.py`、`core/agy_runner.py`
- 出入站风控：`policy/safety_guard.py`
- 发送层与防复读：`sender/sender.py`（`send_chunks`、`_send_one_mumu_locked`、`_run_subprocess_safe`）

## 2. 最小验证 Harness 命令
```powershell
python scripts/verify_invariants.py
python main.py --test-admin "/banword list"
```

## 3. AI 最常“假装修好”的 5 个坑（验收必盯）
1. **误杀内置 `finish` 工具**：`sandbox_tool_gate.py` 必须精准放行 `tool_name == "finish"`，否则 `--json-schema` 会吐出多份重复 JSON 原文。
2. **先分段再做风控/清洗**：跨 1500 字边界的敏感词会被拆裂绕过，跨边界 ```` ``` ```` 代码块会被剥离 `#` 注释；必须先整段清洗风控再 `split_for_qq` + `send_chunks` 单锁顺序发出。
3. **`SENT_UI` / `STILL_INPUT` 后盲目重发**：仅按回车前的 `EMPTY_WHEN_PASTED` / `SCROT_EMPTY_FAILED` 允许切窗重试，已按回车或读超时一律禁重发防复读。
4. **Windows 路径绕过**：`image_gen_only` 与 `_sanitize_visual_prompt` 必须拦截 `/AgentBridge/...`（根相对）、`C:Users\...`（盘符相对）和 `../`。
5. **管理员出站风控误开**：默认 `guard_admin_outbound=false`（仅保护群聊与客态私聊），除非用户显式 `/banword admin on`。
