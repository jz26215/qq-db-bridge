# 01 · MuMu / NTQQ 读库、媒体拉取、防抖与进程启停雷点

> 本文件为 `00-雷点与踩坑.md` 按领域物理分片后的详案子库（共 13 条）。改代码前按需只读本域，严禁全仓盲读。

---

## 1. NTQQ 消息解析吞字（只剩半句话）
- **现象**：用户发的长句/语音转文字（如“我现在能直接和你的主模型对话吗”）被截成只剩 `"我现在能"` 或 `"哎，"`。
- **根因**：手机 QQ 富文本/输入法会把一句话拆成多个 protobuf `Elem`，旧版 `qq_db_reader6.py` 用 `text = texts[0]` 直接扔掉了第 2 段之后的全部内容。
- **避坑铁律**：必须拼接全部有效文本段，同时过滤 `nt_\d+`、`u_...` 内部字段以及 `/download?appid=` / `multimedia.nt.qq.com.cn` 下载噪音串。

## 2. 动图/动画表情包识图退化成单帧
- **现象**：发 3.9 MB 动图表情，模型说只能看到定格的第一帧。
- **根因**：NTQQ 收到动图时，**先落盘 `Thumb/..._720.png`（100 KB 单帧缩略图）**，晚 1~2 秒才落盘 `Ori/...png`（3.9 MB 完整多帧 GIF），且经常给 GIF/JPEG 伪装 `.png` 后缀；另外动画表情存在 `nt_data/Emoji/` 而不是 `nt_data/Pic/`。
- **避坑铁律**：
  1. 必须同时搜 `nt_data/Pic` 和 `nt_data/Emoji`；
  2. `pull_qq_image` 搜到 `Thumb` 时**绝不能立刻 `break`**，必须多等 1~3 秒等 `/Ori/` 出现，实在没有才降级用 `Thumb`；
  3. 预处理必须按文件头判断多帧（`Pillow n_frames > 1`）并抽 4 帧拼成 2×2 四宫格 PNG。

## 5. `agy -p` 拉起桌面软件（如网易云音乐）瞬间消失或无窗口
- **现象**：二层 `Start-Process app.exe` 报告进程已启动，但桌面看不到窗口或退出即消失。
- **根因**：`agy -p` 退出时 Windows Job Object 会连带回收子进程；且代理内置无头终端启动的进程继承隐藏窗口属性。
- **避坑铁律**：
  1. 启动桌面软件必须走 `Start-Process explorer.exe -ArgumentList '"<完整exe路径>"'`；
  2. 日常运行 `qq-agy-router` 应双击 `启动QQ猫娘助手.cmd` 跑在正常桌面 PowerShell 窗口中。

## 6. 每 1.5 秒轮询狂起 `MuMuManager.exe` 与 `adb connect` + 双开串实例
- **现象**：后台子进程暴增；双开 MuMu 挂游戏时可能误连到游戏实例 `1`。
- **避坑铁律**：`mumu_reader.py` 必须锁定 `MUMU_INSTANCE_INDEX="0"` 并在内存缓存 `(adb, serial)`，**仅在 `adb shell` 断连报错时才重新探测和重连**。

## 9. Windows MCP stdio 服务调用 `git` 偶发挂死 180 秒
- **现象**：`save_memory` 通过 MCP 调用时卡满 3 分钟超时。
- **避坑铁律**：`memory_mcp_server.py` 里所有 `subprocess.run(["git", ...])` 必须传 `stdin=subprocess.DEVNULL`、`creationflags=CREATE_NO_WINDOW` 和短超时（5 秒）。

## 15. NTQQ 引用消息（`ReplyElement`）被扁平拼接进正文，导致模型误以为用户复读且误判 `@` / 触发词 `[BARRED]`
- **现象**：群聊或私聊中用户“引用回复”某条历史消息时，AI 把被引用的整段旧消息当成了用户刚刚复读说的话；同时被引用内容排在 `@xxx` 前面会导致 `mention="other"` 漏判或引用旧词误触发关键词/注入拦截。
- **根因**：容器内 `/root/qq_tools/qq_db_reader6.py` 原本用 `walk_proto` 扁平遍历 `[40800]` protobuf 里的所有字符串，未区分顶层 `field 40800` 的 `elementType`（`field 45002 == 7` 为 `ReplyElement`，其中 `47403` 是被引用者 UIN、`47423` 是被引用消息预览），直接把引用预览和用户新话拼成了同一段 `text`。
- **避坑铁律**：
  1. `qq_db_reader6.py` 必须按顶层 `field 40800` 拆分 `MsgElement`，将 `45002 == 7` 的引用块单独解析为 `reply_text` 与 `reply_sender_uin`，绝不混入正文 `text`、`image_file` 或 `urls`；
  2. `@` 判定、触发词/关键词直通、注入检测与入站风控**只针对干净的正文 `text`**；引用内容仅作为独立标注的“引用上下文（非用户复读的新话）”区块传给模型。

## 16. `qq_db_reader6.py` `is_texty()` 启发式误杀无标点长中文、纯数字、Emoji 及 `\r` 换行，导致消息静默丢弃 `[BARRED]`
- **现象**：用户发送 `"就是我之前跟你说的那个oa新出的skydive"`（23 字无标点中文）、`"1"`、`"111"`、`"0 0"` 或单发 Emoji `"🥺"` 时，`qq_bridge_daemon.py` 解析出的 `text` 均为空字符串 `""`，`main.py` 将其判定为空消息静默跳过，完全不回消息；同时超 2000 字长回复与 `\r` 换行消息也在读库阶段被截杀，且容器 daemon 热重启时 `self.version` 归零会导致宿主机 `/wait?since=...` 卡住。
- **根因**：
  1. `qq_db_reader6.py` 原本对所有 `MsgElement` 统一走 `walk_proto` + `is_texty()` 猜测过滤：Python 中汉字的 `ch.isalnum()` 也为 `True`，`len(s) >= 20 and all(ch.isalnum() or ch in "_-" for ch in s)` 把所有 ≥20 字无标点中文句子当成内部 ID 吞掉；
  2. `has_letter` 强制要求含字母或汉字，吞掉全部纯数字、标点、颜文字与纯 Emoji；`Cc/Cf` 与 `\r`、2000 字符上限进一步误杀多行与长回复；
  3. `qq_bridge_daemon.py` 的 `self.version` 从 `0` 自增，热重启 daemon 后版本号小于宿主机内存缓存的 `since`，使 `while self.version <= since` 无法立刻唤醒。
- **避坑铁律**：
  1. `parse_msg_blob` 对已知结构化 `MsgElement`（`elem_type == 1` 正文直读 `45101`、`elem_type == 2` 图片直读 `45402`、`elem_type == 5` 视频直读 `45402/45422/45410/45405`、`elem_type == 6` 黄豆表情读 `47602`/`47601`、`elem_type == 8` 系统灰条直接忽略）**严禁走 `walk_proto` + `is_texty()` 启发式猜词**；
  2. `is_texty()` 仅作未知元素兜底，其中的 ID/十六进制判断必须限定 `s.isascii()`，放行 `\r` 与 `Cf`，长度上限放宽至 `16000`；
  3. `qq_bridge_daemon.py` 以启动毫秒时间戳 `_boot_ver` 作为版本号下界，`wait_for_update` 用 `!= since` 判定状态变化。

## 17. B站 DASH 无单轨 `best[height<=480]` 与 `adb shell su -c` 嵌套引号失效 `[BARRED]`
- **现象**：① `yt-dlp -f "best[height<=480][ext=mp4]"` 下载 B 站视频静默无文件产出，导致抽帧拼图失败；② `adb shell su -c 'chroot ... python3 -c "..."'` 在单引号内写 `\"` 转义导致容器内 Python 语法/解析失败。
- **根因**：
  1. B 站默认提供音视频分离的 DASH 流（`bv*` + `ba*`），不存在已合并的单轨 `best[height<=480]`；
  2. POSIX 单引号字符串内不解释 `\"` 转义。
- **避坑铁律**：
  1. `video_digest.py` 抽帧只需视频轨，统一使用 `-f "bv*[height<=480][ext=mp4]/bv*[height<=480]/worstvideo/b[height<=480]/worst"` + `-o "preview_low.%(ext)s"`；切片下载使用 `-f "bv*[height<=720]+ba/b[height<=720]/b" --merge-output-format mp4`；
  2. 宿主机向容器执行内联 Python 一律走 `su -c 'chroot ... /usr/bin/python3 -'` + `subprocess.run(..., input=code)`，杜绝引号嵌套与 shell 注入。

## 18. Windows `subprocess.run(capture_output=True, timeout=...)` 杀不死孙进程 `ffmpeg.exe` 导致管道死锁 `[BARRED]`
- **现象**：`yt-dlp` 拉起孙进程 `ffmpeg.exe` 触达超时时，直接子进程 `yt-dlp.exe` 被杀，但孙进程仍占用继承的 stdout/stderr 管道写端，导致 `subprocess.run` 死锁挂死、抛不出 `TimeoutExpired`。
- **避坑铁律**：凡是可能派生孙进程（如 `yt-dlp`、`agy`）的外部命令，一律用 `subprocess.Popen` 并在超时后执行 `taskkill /F /T /PID <pid>` 按进程树彻底强杀再回收流。

## 19. 容器内 `qq_db_reader6.py` 漏同步且不触发 `qq_bridge_daemon.py` 热重载 `[BARRED]`
- **现象**：宿主机修改 `scripts/qq_db_reader6.py` 后，容器实机仍在跑旧版；即使手动推入容器，常驻内存的 `qq_bridge_daemon.py` 也因只检查自身 mtime 而不会重载。
- **避坑铁律**：`start_qq_agent.ps1` 必须同时推送 `qq_bridge_daemon.py` 与 `qq_db_reader6.py`；`start_linux_qq.sh` 必须同时校验两者 `-nt /tmp/qq_bridge_daemon.pid` 联动重启守护进程。

## 22. `main.py` 漏导入 `threading` 且单条异常阻断快照更新，导致 `/conv send` 必崩并无限刷屏 `[BARRED]`
- **现象**：管理员发送 `/conv send ...` 时先发出回执，紧接着抛出 `NameError: name 'threading' is not defined`，异常跳出主循环跳过 `save_snapshot`，下一轮把同一条指令再次当新消息，形成无限回执死循环。
- **根因**：`main.py` 未导入 `threading`，且 `diff_res["fresh"]` 循环缺少单条异常隔离，任意单条处理异常都会阻断快照落盘。
- **避坑铁律**：`main.py` 显式导入 `threading` 并补齐 `/conv 发 ` 别名；`fresh` 循环内每条事件必须独立 `try/except` 隔离，后台线程内同样捕获异常，确保单条失败绝不阻断快照推进。

## 23. `diff_poll.py` 窗口溢出 `ambiguous` 不重建基线导致永久失聪 + LCS 尾部切片吞掉乱序消息 `[BARRED]`
- **现象**：① 群聊瞬间刷屏超 80 条导致新旧窗口无交集时，`main.py` 跳过保存快照，此后每轮永远 `ambiguous` 永久失聪；② 同秒或跨表乱序使新消息落在旧最后一条消息之前时，`events[last_cur + 1:]` 直接将其永久吞掉。
- **根因**：`ambiguous` 分支未重建基线快照；LCS 仅按最后公共锚点向后切片，无法检出插入在已有消息中间的新事件。
- **避坑铁律**：`diff_events` 改用首公共锚点 + `Counter` 集合差分检出所有未见新消息；`ambiguous=True` 时 fail-closed 不重放但**必须立即把当前窗口写入新基线快照**；空事件不覆盖快照；`save_snapshot` 使用同目录临时文件 + `os.replace` 原子落盘，并合并保留最近 200 条历史 key 防边界抖动重放。

## 42. `start_qq_agent.ps1` 清理旧进程漏排除 `$myParentPid` 引发“弑父自杀”导致后台重启静默失败 `[BARRED]`
- **现象**：通过 `run_command` 或延迟脚本调用 `start_qq_agent.ps1` 重启路由器时，命令静默异常退出（`code -1`）且旧 `main.py` 未被真正重启。
- **根因**：`start_qq_agent.ps1` 第 16 行清理旧进程时仅排除了 `$_.ProcessId -ne $PID`，漏排除了 `$_.ProcessId -ne $myParentPid`；从父 PowerShell 命令行拉起它时，父进程命令行同样匹配 `start_qq_agent\.ps1`，导致脚本一启动就把父进程砍死并连带自杀。
- **避坑铁律**：`start_qq_agent.ps1` 清理旧进程必须同时排除 `$PID` 与 `$myParentPid`；通过 `run_command` 拉起持久路由器时使用 `IsDaemon=true`，并在拉起后核验新 `main.py` 的 `ProcessId` 与 `CreationDate` 确认真实生效。
