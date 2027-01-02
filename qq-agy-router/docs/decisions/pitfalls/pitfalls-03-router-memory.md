# 03 · 三级路由、Ollama 滚窗摘要、上下文与记忆库雷点

> 本文件为 `00-雷点与踩坑.md` 按领域物理分片后的详案子库（共 7 条）。改代码前按需只读本域，严禁全仓盲读。

---

## 8. 笔记本 8 GB 显存满载导致桌面掉帧
- **现象**：双开 MuMu 挂游戏 + 本地 `qwen3.5:4b` 常驻 30 分钟时，RTX 4060 显存冲到 7.0/8.0 GB 导致桌面卡顿掉帧。
- **避坑铁律**：Ollama `keep_alive` 统一设为 `5m`（连聊热缓存，停聊 5 分钟自动释放 3.1 GB 显存）。

## 10. `agy -p --json-schema` 的 `enum` 包含空字符串 `""` 导致静默返回空内容 `[BARRED]`
- **现象**：非管理员客态私聊收到消息并写入 `router_config.json`（`msg_count` 增加），但 `reply_count` 始终为 0，对方收不到回复。
- **根因**：`GUEST_PRIVATE_SCHEMA` 里给 `doc_type` 写了 `"enum": ["", "pptx", "docx"]`，Gemini 结构化输出校验不接受 `enum` 中出现空字符串 `""`，导致 `agy -p` 退出码为 0 但 stdout 为空字符串。
- **避坑铁律**：任何 `--json-schema` 的 `enum` 严禁包含 `""`；需要“可选留空”的字段直接用 `"type": "string"` + `description` 约束，并在调用侧对空 stdout 打印 `[group-agy-empty]` 告警日志。

## 28. `sandbox_tool_gate.py` 误杀 `agy --json-schema` 内置 `finish` 工具导致多份 JSON 原文泄漏 `[BARRED]`
- **现象**：一层猫娘助手开启 `isolation="no_tools"` 后，回复给用户的 QQ 消息变成 4~6 份重复的原始 JSON 决策对象拼接在一起（且每轮耗时飙升至 40+ 秒、`num_turns=4`），并污染 `state/sliding_context.json`。
- **根因**：
  1. `agy -p --json-schema` 内部通过纯数据终结工具 `finish` 提交 `structured_output`；`policy/sandbox_tool_gate.py` 在 `no_tools` 策略下将 `finish` 一并 `deny`，导致模型无法提交结构化输出、连续 4 轮重试把多份 JSON 文本拼进 `response` 且顶层缺失 `structured_output`；
  2. `_parse_tier1_json` 与 `group_agent.py` / `doc_builder.py` 的 JSON 解析遇到多对象拼接时 `json.loads` 报 `Extra data`、贪婪正则 `r"\{.*\}"` 跨对象匹配同样失败，直接把原始 JSON 串当成 `reply` 发给了用户。
- **避坑铁律**：
  1. `policy/sandbox_tool_gate.py` 必须精准放行 `tool_name == "finish"`（仅纯数据终结工具，不放宽任何文件/命令/网络/MCP/子代理权限），并移除 `--settings` 中无效的 `unsandboxed(*)` 规则；
  2. 所有 `--json-schema` 返回解析（`agy_router.py` / `group_agent.py` / `doc_builder.py`）统一走 `extract_json_object`（基于 `json.JSONDecoder().raw_decode` 逐对象扫描），并在最终兜底阶段拦截疑似损坏的内部路由 JSON，严禁原样外泄给用户。

## 33. 出站全删 `*`/`$` 毁坏代码公式、`run_agy_stream` 非零退出吞错与滚窗摘要 `/clear_ctx` 诈尸竞态 `[BARRED]`
- **现象**：① `sanitize_qq_display_text` 全局删除 `*` 与 `$`，把 `80*60` 毁成 `8060`、破坏 `*args`/`$env:PATH`/`.*`；② `run_agy_stream` 在 `returncode != 0` 且未收到 `result` 事件时，把中间流式过渡句当成功回复发出；③ 后台滚窗摘要调用 Ollama 期间若执行 `/clear_ctx`，异步回写会把旧摘要重新写回，且定长切片 `cur_pending[len(batch):]` 在 `pending[-30:]` 截断滑移时会错删未摘要条目。
- **根因**：文本清洗未隔离代码块/反引号及数学/变量上下文；流式运行器未校验 `got_result_event`/`result_has_error`；滚窗摘要缺版本代际与条目序号。
- **避坑铁律**：
  1. `sanitize_qq_display_text` 保护代码块、反引号与 URL，正文仅温和剥离成对 Markdown/LaTeX 标记与弯单引号；
  2. `run_agy_stream` 显式追踪 `got_result_event` 与 `result_has_error`，非零退出未获正常 `result` 一律判错；
  3. 滚窗摘要维护单调递增 `epoch`（`/clear_ctx` 写墓碑递增）与每条 `pending` 唯一递增 `seq`，回写前校验 `epoch` 未变并按 `seq > max_consumed_seq` 过滤。

## 34. Windows 瞬时 `PermissionError` 覆写配置/上下文、最小化窗口漏检与主循环阻塞 `[BARRED]`
- **现象**：① Windows 并发读或杀软瞬时 `PermissionError` 会让状态读取回退默认值并被后续写入永久覆写；② `agy_conv_bridge.get_active_gui_window()` 按矩形 `>=400x300` 过滤掉了 `160x28` 的最小化窗口，导致 `SW_RESTORE` 成为死代码；③ 多管理员硬编码发 `"大号"`、`/ctx` 与主路由上下文键潜在不一致，且管理员 Tier-1 同步跑在主轮询线程会卡死 `/stop`。
- **根因**：原子写与 JSON 读缺少 Windows 短退避重试且未区分 `FileNotFoundError` 与读取异常；未放行 `IsIconic(hwnd)`；主线程直接执行慢速 Tier-1。
- **避坑铁律**：
  1. `core/proc_utils.py` 统一提供 5 次短退避重试的 `atomic_write_text` 与 `read_json_safe`；仅 `FileNotFoundError` 允许初始化默认值，其余读取失败一律拒绝覆写原文件；
  2. `get_active_gui_window()` 放行 `win32gui.IsIconic(hwnd)`，CLI `--resume` 加按 `cid` 粒度的跨进程锁，`/conv send` 纳入受控有界线程池与 `/status`；
  3. 管理员目标会话名按 `router_config.json`（兼容剥离 `(管理员)` 后缀）解析，上下文键统一为 `sender_uin`，管理员 Tier-1 走单线程串行 worker 保序且不阻塞 `/stop` 与群聊。

## 37. 滚窗摘要 `num_predict=600` + 默认 `num_ctx=4096` 截断长 JSON，触发 `Unterminated string` 死循环 `[BARRED]`
- **现象**：本地 Ollama 运行正常（61 tok/s），但 QQ 路由持续打印 `[ollama-warn] 调用本地模型 qwen3.5:4b 失败（已降级）: Unterminated string starting at: line 1 column 13 (char 12)`，滚窗摘要反复失败重试。
- **根因**：`_run_rolling_summary` 输入约 `3454` token，未指定 `num_ctx` 时 Ollama 默认 `4096` 上下文，且 `num_predict=600` 对 400~750 字中文 JSON 偏紧，生成到第 600 token 即被硬截断导致 `{"summary": "...` 字符串未闭合；因 `pending` 未被消费，每条新消息都会反复触发同样截断。
- **避坑铁律**：`call_ollama_json` 支持可选 `num_ctx` 参数；`_run_rolling_summary` 统一传 `num_ctx=8192`、`num_predict=1200`、`timeout=35`，并将摘要目标收紧至 `300~550` 字，杜绝截断死循环。

## 38. `recall` 阶段复用 `--resume` 连续会话导致复读 `{"action":"recall","reply":""}` 并原样泄漏给用户 `[BARRED]`
- **现象**：管理员触发 `action="recall"` 调取记忆原文时，QQ 直接收到原始路由 JSON `{"action": "recall", "memory_target": "...", "reply": "", ...}`。
- **根因**：① `recall` 复用带 `TIER1_SCHEMA` 历史惯性的 `active_cid`，模型无视“不要输出 JSON”指令再次输出 `{"action":"recall","reply":""}`；② 解包逻辑 `maybe_json["reply"].strip() if ... else raw_r` 在 `reply` 为空字符串时直接回退输出 `raw_r` 原始 JSON；③ 把 9000 字记忆原文塞进 `active_cid` 也会永久污染后续连续会话。
- **避坑铁律**：`recall` 阶段一律使用干净的无状态 `_run_agy` 生成自然纯文本回复，再通过 `_append_tier1_sync_note` 把精炼摘要同步回连续会话；且无论返回何种格式，严禁在 `reply` 为空时将 `raw_r` 原始路由 JSON 外泄给用户。

## 43. 后台大瓜雷达与 AI 日报热聊暂缓期每 60s 重复刷屏且无进度倒计时 `[BARRED]`
- **现象**：用户停聊超过 60 秒后，控制台仍每 60 秒不断打印 `[radar-defer] 管理员私聊正在热聊中，暂缓本次后台大瓜巡逻推送（60s 后重试）`，让用户误以为 AI 日报卡死在 60s 重复尝试推送。
- **根因**：
  1. `CHAT_QUIET_WINDOW_SEC` 默认安静门槛为 **300 秒（5 分钟）**，60s 仅是重试轮询间隔，但日志既未说明需满 300s 也未区分大瓜雷达与 AI 日报，导致 5 分钟内连刷 5 次。
  2. `start_radar_background_thread` 进入静音锁前未先校验开关/活跃时段/今日上限，且固定 `sleep(60.0)` 会在仅剩几秒时白等一分钟。
  3. `main.py` 的 `_on_daily_scout_report` 在消息发出后若后置 `append_turn` 等写盘抛异常，会阻断 `daily_scout_report_seen.json` 哈希落盘引发重复推送。
- **修复与避坑铁律**：新增 `get_admin_chat_quiet_status()` 返回精确已安静/剩余秒数；大瓜雷达先判开关/活跃时段/日上限再查静音锁，同轮安静等待期按 `ctx_mtime` 去重仅打印 1 次带倒计时的日志并按 `min(60, remaining+1)` 动态等待；`_on_daily_scout_report` 与 `_on_breaking_news_push` 的后置上下文写盘必须独立 `try/except` 兜底，防止已发出后阻断去重哈希落盘。2027-01-01 进一步将 `CHAT_QUIET_WINDOW_SEC` 默认值由 300s 下调为 60s（改用 `env_int(..., 60, minimum=0)` 防非法环境变量崩溃），并在 `/radar` 状态面板显式展示静音锁秒数。
