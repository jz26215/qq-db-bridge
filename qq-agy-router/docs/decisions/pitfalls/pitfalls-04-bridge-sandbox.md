# 04 · 跨会话桥接、物理沙箱安全隔离与群聊/XHigh 加固雷点

> 本文件为 `00-雷点与踩坑.md` 按领域物理分片后的详案子库（共 9 条）。改代码前按需只读本域，严禁全仓盲读。

---

## 20. 群聊未切窗图片不落盘、上下文历史图片丢失及反讽接话翻车 `[BARRED]`
- **现象**：群友先发外卖截图（“白白嫩嫩水煮蛋 ¥8”对比两碗 ¥13.9 粥），几秒后补发文字“感觉不如… / 白白嫩嫩水煮蛋”触发热聊插话，猫娘却未看到前几秒的图片、直接字面附和夸水煮蛋蘸酱油香。
- **根因**：
  1. Linux QQ 停留在私聊窗口时，后台群聊收到的图片不会自动下载到容器 `nt_data/Pic`；
  2. 群聊 `group_contexts/<gid>.json` 原本只存纯文本，不记录 `image_files` / `image_descs`，触发回复时只看最后一条纯文字消息，丢失前几秒的上下文图片；
  3. 群聊识图提示词过于笼统，会漏掉菜单价格/数字反差；且群聊主提示词缺少反讽/玩梗吐槽识别约束与纯文本去 Markdown 加粗护栏。
- **避坑铁律**：
  1. 群聊收消息时 `pull_images=False` 不阻塞主循环，把 `image_files` 存入 `group_contexts`；仅在真正触发回复时由 `_hydrate_context_images` 按需补看当前消息与近 180 秒同话题（或引用 `[图片]` 近 600 秒）最多 2 张未描述图片，容器未落盘时经 `POST /switch` 切入该群窗触发官方客户端自动缓存，识图描述写回上下文复用；
  2. `_describe_group_image_safely` 必须要求读出关键文字、商品价格与反差数字；
  3. `handle_group_message` 提示词明确禁止把反讽/玩梗当真话正面安利，并通过 `_strip_qq_markdown` 剥离成对 `**加粗**`（不伤数学乘号 `80*60`）。

## 24. `agy -p` 在 `allow_tools=False` 时未真正禁用工具与 MCP，且 `--mode plan` 与 `--disable-slash-commands` 冲突失效 `[BARRED]`
- **现象**：群聊/客态子代理虽然传了 `allow_tools=False` 或 `mode_override="plan"`，但实测仍可越界调用 `read_file` 读取主机文件并挂载全局 `local-memory` MCP 记忆库；群聊识图/生图通道还会在 `AGY_SKIP_PERMISSIONS=1` 下附带 `--dangerously-skip-permissions`；此外群友昵称未做围栏清洗可逃逸 `<UNTRUSTED_GROUP_MSG sender="...">`。
- **根因**：① `allow_tools=False` 原本仅省略了 `--dangerously-skip-permissions`，仍以 `--mode auto` 继承全局权限和 MCP；② `agy` 官方 CLI 明确在 `--disable-slash-commands` 下忽略 `--mode plan`。
- **避坑铁律**：
  1. 所有隔离调用（`allow_tools=False` 自动映射 `no_tools`，识图用 `image_read_only`，生图用 `image_gen_only`）必须切换工作目录到独立空沙箱 `state/isolated_sandbox/`，同时叠加 `--sandbox`、`--settings <deny策略>` 与 `.agents/hooks.json` 的 `PreToolUse` 守门脚本（`policy/sandbox_tool_gate.py`）双重硬拦截；
  2. 任何启用 `isolation` 的调用**严禁附带 `--dangerously-skip-permissions`**；
  3. 群友/好友昵称必须过 `sanitize_sender_name` 剥离引号/尖括号/换行，正文围栏清洗必须使用不区分大小写正则。

## 25. 群聊/客态同步阻塞主循环、`_run_agy_stream` 提前退出/过渡句泄漏及无标签发图误发 `[BARRED]`
- **现象**：① 群聊/客态执行识图、生图或生成文档期间，主轮询冻结导致管理员私聊及 `/stop`、`/status` 无响应；② `_run_agy_stream` 在子进程退出瞬间可能提前 `break` 丢掉最后一行 `result`，且 `agy` 的 `result.response` 会把中间步骤的英文/中文等待过渡句拼进最终回复；③ `_extract_send_images` 默认正则过宽，排障或报告里提到头像/立绘等本地图片路径时会被误发到 QQ。
- **根因**：① `handle_group_message` 直接同步跑在 `run_poll_loop` 主线程中；② `except queue.Empty` 仅凭 `proc.poll() is not None` 跳出循环未等读线程 EOF，且未按 `step_index` 区分中间 `agent_response` 与最终回复；③ `_extract_send_images` 在主通道默认开启无标签路径兜底且未排除 `persona_ref` / `stickers`。
- **避坑铁律**：
  1. 群聊与客态私聊的触发判定及 `handle_group_message` 统一提交至有界线程池（`GROUP_MAX_WORKERS=3`）并按 `scope_id` 串行加锁；`group_contexts` 与 `group_memories` 读写受 `_CTX_LOCK` + 原子替换保护，异步回填图片描述按 `(ts, uin)` 合并防覆盖新消息；
  2. `_run_agy_stream` 必须等待 stdout 读线程 EOF（带 5 秒孙进程占管道强杀兜底）并在退出后排空残余队列，同时按 `step_index` 优先取最后一个非空 `agent_response` 剥离中间过渡句；
  3. `_extract_send_images` 默认 `allow_fallback=False`（主通道严格只认 `[SEND_IMAGE:...]`），仅群聊专用生图通道显式传 `allow_fallback=True` 且排除 `persona_ref` / `stickers` / 内部媒体缓存目录。

## 26. `agy` 残余 `subprocess.run` 挂死、GUI 桥接三缺陷与跨进程抢 X11 焦点 `[BARRED]`
- **现象**：① `agy_router.py` 与 `agy_conv_bridge.py` 仍有两处 `subprocess.run` 调用 `agy`，孙进程占住管道时会导致超时挂死；② `agy_conv_bridge.py` 按编号转发 GUI 未核对前台活跃会话易错发、快回复提前落盘会让阶段 2 干等 180 秒超时、并发键鼠粘贴踩坏剪贴板与焦点；③ 容器内兜底 `qqsend.sh` 残留旧宽区域 `545,640,780,60`，`sender.py` 多处 `subprocess.run` 漏捕超时，且二层独立子进程发文件会与主进程心跳并发抢 X11 焦点。
- **根因**：① 未统一复用 `Popen` + 后台排空管道 + `taskkill /F /T` 进程树强杀；② `_wait_gui_reply` 阶段 2 用 `last_size = tp.stat().st_size` 跳过首轮解析，且缺少跨进程 GUI 锁与目标会话校验；③ `QQSender._lock` 与 `qq_bridge_daemon._x11_lock` 仅进程内有效，且容器 `chroot` 未设 `PATH` 时 `command -v python3` 会找不到 `/usr/bin/python3`。
- **避坑铁律**：
  1. 凡调用 `agy` 的路径一律走 `run_proc_with_tree_kill` / `_run_cmd_tree_kill`（`Popen` + 管道排空 + 超时/残余句柄强杀进程树）；
  2. `agy_conv_bridge.py` 按编号转发 GUI 前必须核对目标是否为最近活跃会话、发送后二次比对 `detected_cid`，阶段 2 必须 `last_size = -1` 强制首轮解析，快照+粘贴+送达检测受 `state/agy_gui_input.lock` 跨进程锁保护；
  3. 宿主机 `QQSender` 统一加 `state/qq_x11_sender.lock` 跨进程文件锁并安全捕获所有 `adb` 超时（chroot 发送超时返回 `CHROOT_TIMEOUT_NO_RETRY` 禁重发）；容器内 `qq_bridge_daemon.py` 与受控 `scripts/qqsend*.sh`（统一收紧 `REGION="550,650,580,50"` + 双帧空基线，且显式使用 `/usr/bin/python3`）共享 `/tmp/qq_x11.lock` 内核 `flock`。

## 27. 群聊话题过滤索引错位、单条多图截断、`mumu_reader` 串实例/临时文件残留与状态 JSON 非原子写入 `[BARRED]`
- **现象**：① `handle_group_message` 将含当前消息的 `ctx` 直接交给 `_filter_same_topic_ctx`，若模型未把最后一条选入 `keep_indices`，后续 `_hydrate_context_images` 对 `focused_ctx[:-1]` 切片会把最后一条真实历史消息（常为刚发的图片）误切漏看，反之则会把当前消息重复拼进上文；② `qq_db_reader6.py` 在单条多图消息中只保留首图且硬编码数据库密钥；③ `mumu_reader.py` 在实例 0 未启动时会无条件 fallback 串连到实例 1，且 `pull_qq_image` 在 `/data/local/tmp` 残留临时文件；④ `router_config.json`、`conversation_context.json`、`sensitive_words.txt` 存在非原子 `write_text` 或缺少并发锁风险。
- **根因**：① 未在话题过滤前分离纯历史上文 `hist_ctx` 与当前消息 `cur_entry`；② `extract_urls_and_card` 遇首张图后跳过后续图片；③ `discover_adb_target` 含无条件遍历兜底且 `pull_qq_image` 未复用 `_pull_remote_file`；④ 状态文件直接覆写且 `agy_router` 上下文存取无锁。
- **避坑铁律**：
  1. `handle_group_message` 必须先拆分纯历史上文 `hist_ctx` 与 `cur_entry`，`_filter_same_topic_ctx` 与 `_hydrate_context_images` 仅处理纯历史上文且不再做 `[:-1]` 切片；
  2. `qq_db_reader6.py` 用 `extract_urls_images_and_card` 输出完整 `image_files`（同时保留 `image_file` 向后兼容），贯通 `mumu_reader._normalize_raw_events` 与 `main._merge_batch`；数据库密钥优先读 `QQ_DB_KEY` / `QQ_DB_KEY_FILE` 并转义单引号；
  3. `mumu_reader.discover_adb_target` 默认严格锁定 `MUMU_INSTANCE_INDEX`（仅 `MUMU_ALLOW_FALLBACK_INSTANCE=1` 才允许回退），`pull_qq_image` 统一复用 `_pull_remote_file` 清理双端临时文件并以临时文件 + `os.replace` 原子落盘；
  4. `admin_panel.py`、`agy_router.py`、`safety_guard.py` 所有状态文件写入一律走线程锁 + 同目录临时文件 `os.replace` 原子落盘。

## 32. 隔离生图全脑库白名单外泄面、`custom-cmd` 命令注入、源码硬编码密钥与入站引用/识图盲区 `[BARRED]`
- **现象**：① 群聊/客态生图白名单包含整个 `.gemini/antigravity*/brain` 且未校验文件新鲜度，存在历史私有截图被诱导外泄风险；② `sender.py` `custom-cmd` 在 Windows 上混用 POSIX `shlex.quote` 与 `shell=True` 导致 `cmd.exe` 命令注入；③ `qq_db_reader6.py` 源码明文硬编码 SQLCipher 密钥；④ `group_agent.py` 对 `replyText` 与图片 OCR 描述未做注入/安全审计且未包裹围栏，锁忙或插话过期仍白扣用户冷却。
- **根因**：白名单只校验目录未校验生成时间与 `image-generator` 调用参数；`custom-cmd` 冗余做命令行插值；入站安全与冷却扣减时机错位。
- **避坑铁律**：
  1. 隔离生图仅放行 `mtime/ctime >= t0 - 1.0` 的本次新文件，`_sanitize_visual_prompt` 与 `sandbox_tool_gate.py`（`image_gen_only`）双层拦截非白名单路径、`..`、`~/` 与 `%ENV%`；
  2. `custom-cmd` 严禁 `{text}/{chat}` 拼接，统一通过环境变量 + `shlex.split(..., posix=False)` + `shell=False` 执行；
  3. SQLCipher 密钥严禁写入源码，按 `QQ_DB_KEY` > `QQ_DB_KEY_FILE` > `/root/.qq_db_key (chmod 600)` > `state/qq_db.key`（已加入 `.gitignore`）读取；
  4. `safe_reply` 与 `img_desc` 必须过注入与入站风控，图片描述包裹 `<UNTRUSTED_GROUP_MSG>`；过期插话判断前移，生图/文档冷却仅在真正抢锁启动生成后扣减。

## 39. GUI 桥接把异步子代理过渡回执当成最终回复漏传结果 + `/conv read` 默认 4 轮超长截断 `[BARRED]`
- **现象**：① 在 QQ 发 `/x` 或 `/desktop` 喊桌面端调用浏览器子代理搜索时，桌面端先回一句“已派浏览器去搜”的过渡回执，2 分钟后子代理回来产出真正报告，但 QQ 只收到了过渡回执，最终搜索报告不会自动转回；② 发 `/conv read` 读取桌面会话时，默认吐出最近 4 轮（8 条消息、每条 900 字硬截断），总长度超 QQ 气泡上限被截断，最末尾的新回复反而看不全。
- **根因**：① `_wait_gui_reply_for_conv` 仅检测首个 `PLANNER_RESPONSE (DONE + 无 tool_calls)` 静默 2 秒即退出，未识别本轮 `tool_calls` 中是否派发了 `invoke_subagent` / `send_message` / `run_workflow` 且尚未收到 `SYSTEM_MESSAGE` 回调唤醒；② `read_conversation` 默认 `turns=4` 且单条 900 字硬截断，同时 `main.py` 出站 `_emit` 未做超长文本自动分段。
- **避坑铁律**：
  1. `_inspect_conv_progress_since` 必须追踪 `last_async_dispatch_step`（命中 `invoke_subagent`/`send_message`/`run_workflow`）与 `last_wakeup_step`（`SYSTEM_MESSAGE`）；只要 `last_async_dispatch_step > last_wakeup_step`，过渡回执仅走 `on_progress` 提示、绝不提前退出，待 `SYSTEM_MESSAGE` 唤醒并产出新 `PLANNER_RESPONSE` 后再返回最终结果；
  2. Antigravity 的 `transcript.jsonl`（compact 版）会对超长回复做中间截断并注入 `<truncated N bytes>` + `truncated_fields: ["content"]`；`_wait_gui_reply_for_conv` 与 `read_conversation` 一旦检测到 `truncated_fields` 或截断标记，必须按 `step_index` 从同目录 `transcript_full.jsonl` 精准回读完整原文；
  3. `read_conversation` 默认 `turns=1`（支持 `/conv read` 无参默认读 `gui`），最新一条助手回复放宽至 4800 字不硬腰斩；`main.py` `_emit` 统一通过 `split_for_qq(max_chars=1500, max_chunks=5)` 按段落优雅分段发送。

## 40. XHigh 双路深审封堵 9 项高危 P0（`tool_info`、`WinError 206`、多子代理、防复读、置顶校验、路径绕过、瞬时锁清空、JSON/权限外泄、风控拆字）`[BARRED]`
- **核心修复**：
  1. `core/agy_runner.py`：`ToolLoopDetector` 优先读取 `agy.exe` 真实嵌套 `step_update.tool_info`（`name`/`parameters`）且确认有参数后再记去重集；`len(prompt) > 8000` 自动省略 `-p` 改走 `stdin` 管道彻底规避 Windows 32,767 字符上限 (`WinError 206`)；`extract_agy_text` / `extract_json_object` 兼容前缀杂讯信封与嵌套 `structured_output`，`denied_actions` 不再以 `ok=True` 透出；`run_agy_stream` 在 `result_has_error` 时一律判错不吞错；
  2. `policy/agy_conv_bridge.py`：`_inspect_conv_progress_since` 追踪并发子代理 `pending_subagents` UUID 集合与 `ERROR_MESSAGE` 快速失败，并联动 `stat()` 探活在途子代理日志防长耗时 XHigh 300s 误超时；`_send_gui_paste_enter` 强校验 `GetForegroundWindow() == hwnd` 与有效矩形，并通过 Windows UI Automation（`消息输入框` / `Message input` + DPI 窗口矩形等比映射）动态定位真实输入框，彻底解决侧边栏开合导致固定比例坐标点偏；
  3. `sender/sender.py`：daemon HTTP 超时提至 35s，仅 `ConnectionRefusedError` 允许降级 chroot，其余已建连读错一律返回 `HANDOFF_UNKNOWN` 禁复读；
  4. `policy/sandbox_tool_gate.py` & `policy/group_agent.py`：双层封堵 Windows 根相对（`/AgentBridge/...`）、盘符相对（`C:Users\...`）与任意 `\`/`../` 路径绕过，并加顶层 fail-closed 兜底；
  5. `policy/private_context.py` & `policy/private_memory_deepener.py`：`recover_corrupt=True` 严格区分瞬时 `PermissionError` 与真 `JSONDecodeError`，锁冲突拒绝清空；
  6. `policy/safety_guard.py` & `policy/admin_panel.py`：归一化改用 Unicode `L/N` 白名单封杀隐形符/中文符号、`_needs_llm_audit` 双查原文+归一化封杀单空格、`_ollama_safety_audit` 改 800 字头尾保留保护尾部 `[引用]`；管理员默认关闭出站敏感词检测（`guard_admin_outbound=False`）。

## 41. XHigh 双路深审 13 项 P1 全量加固 + 主路由瞬时 `EOF` 自动重试 `[BARRED]`
- **核心修复**：
  1. **出站原子分段防绕过防插队**（`main.py` `_emit` + `sender/sender.py` `send_chunks`）：整段消息先过一次全量 `guard_outbound_text` 与 `sanitize_qq_display_text` 再 `split_for_qq`，由 `send_chunks` 在单次持锁内顺序发出，任一前置分片失败即中止剩余分片；同时 `_run_subprocess_safe` 改走 `Popen` + 后台排空线程防 `adb fork-server` 继承管道死锁；
  2. **跨会话 GUI 串行锁与账本健壮性**（`main.py` + `policy/agy_conv_bridge.py`）：按规范化目标加 `conv_target_locks` 防止并发 `/desktop`/`/x` 串台自杀；`expected_cid` 与 `get_active_gui_window()` 移入跨进程锁内并移除冗余 `powershell` PID 查询；启动调用 `ledger_recover_orphans()` 清理僵尸态，无参 `/retry` 拒绝在途任务且不复活已越过的旧失败；`_USER_REQ_RE` 改贪婪匹配防嵌套 `</USER_REQUEST>` 提前截断，`/desktop` 引用块加 `<UNTRUSTED_QUOTED_TEXT>` 围栏；
  3. **快指令与主循环非阻塞化**（`main.py` + `policy/admin_panel.py`）：快指令统一改用空白正则兼容换行与多空格，缺参管理命令统一回用法提示不漏入云端；先原子落盘快照再执行不可逆快指令；`ready_keys` 加单批异常隔离并将私聊拉图下沉到 worker 线程；
  4. **记忆 `epoch` 墓碑、Ollama 退避、`--effort` 解耦与 `EOF` 静默重试**（`core/agy_runner.py` + `policy/private_context.py` + `policy/private_memory_deepener.py` + `policy/agy_router.py` + `policy/group_agent.py` + `policy/doc_builder.py`）：小本本增 `epoch` 墓碑且 `/mem clear` 保持 `next_id` 单调递增；滚窗与小本本均加按 `chat_id` 退避冷却与缩批，Ollama 判定调用显式限长与 `num_ctx`；统一 `resolve_model_effort` 消除模型后缀与 `--effort` 冲突；`handle_message` 入口无条件读 `initial_epoch` 修复 `AGY_TIER1_PERSISTENT=0` 丢历史与识图期间 `/clear_ctx` 竞态；`run_agy_session` 遇到瞬时网络 `EOF`/连接重置自动延迟 1.2s 静默重试 1 次（兼容 `agy_router.py` 默认 `proc_runner`）；并补齐 `private_context.py` / `private_memory_deepener.py` 自愈分支的 `import json`。
