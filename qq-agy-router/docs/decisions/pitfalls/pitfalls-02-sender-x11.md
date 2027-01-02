# 02 · Linux QQ 发送层、X11/openbox 几何与防复读雷点

> 本文件为 `00-雷点与踩坑.md` 按领域物理分片后的详案子库（共 13 条）。改代码前按需只读本域，严禁全仓盲读。

---

## 3. Linux QQ 剪贴板发图失败（`IMG_NOT_PASTED`）
- **现象**：用 `xclip -selection clipboard -t image/jpeg` 贴图，输入框毫无反应；或连续发图时检测脚本误报未粘贴。
- **根因**：
  1. Electron/Linux QQ 在 X11 CLIPBOARD 里只稳定认 **`image/png`**，不认 `image/jpeg`；
  2. `scrot -a` 默认不覆盖已有同名截图文件，导致拿旧截图对比误判。
- **避坑铁律**：宿主机发图前非 `.png` 一律用 Windows `.NET System.Drawing` 自动转临时 PNG；容器内 `qqsend_img.sh` 截图前必须先 `rm -f` 旧临时图。

## 4. 群聊发图点击“发送”按钮失效
- **现象**：私聊发图正常，群聊发图时图片贴进输入框但没发出去。
- **根因**：群聊窗口右侧多了“群公告 + 群成员”侧边栏，把蓝色“发送”按钮从 `x=1115` 挤到了 `x=936`。
- **避坑铁律**：发图收尾**严禁点死坐标 `(1115, 788)`**，统一点击输入框 `(650, 700)` 按 **`Return`** 发送，私聊群聊 100% 通用。

## 7. Xvfb `:98` 无窗口管理器导致二级弹窗（编辑资料/文件选择）不显示
- **现象**：点击 Linux QQ 资料卡里的“编辑资料”，弹窗不出现。
- **根因**：裸 Xvfb 没有窗口管理器，Electron 二级子窗口无法正常映射置顶。
- **避坑铁律**：容器内保持安装轻量 `openbox`，需要操作弹窗时挂载 `openbox &` 到 `:98`。

## 11. 二层任务操作 Linux QQ 界面后，`QQSender._last_chat` 缓存失效导致后续消息发空 `[BARRED]`
- **现象**：二层主模型通过 `xdotool` 去“联系人”页同意好友申请后，Linux QQ 右侧聊天窗变空白或停在其他会话，但 `QQSender` 仍缓存 `_last_chat == "大号"`，后续回复走 `paste-noswitch` 全部粘到空气里，且 `HANDOFF_UNKNOWN` 未清缓存导致永久卡死。
- **根因**：`sender.py` 在 `verify_db` 失败时没有清空 `self._last_chat`，也没有对 `noswitch` 失败做自动重切会话重试。
- **避坑铁律**：`paste-noswitch` 在 **UI 层本身失败**（如 `EMPTY_WHEN_PASTED` 未发出）时自动清 `self._last_chat` 并强制 `switch_chat` 重试一次；若 UI 已返回 `SENT_UI` 但 `verify_db` 回读超时，**仅清空 `self._last_chat = None` 供下次切会话自愈，绝不原地重发**（见第 14 条）。

## 12. 左侧会话列表超过 4 条后，`qqsend.sh` 的 `defocus()` 点到第 5 个会话导致全员发空 `[BARRED]`
- **现象**：新加好友（第 5 条会话）后，所有回复粘贴进输入框后变成红字草稿，紧接着切走窗口导致按回车发不出去。
- **根因**：`qqsend.sh` / `qqsend_img.sh` / `qqsend_file.sh` 的 `defocus()` 原本点的是 `(300, 560)`；原来只有 4 条会话时该处是空白，满 5 条会话后 `(300, 560)` 正好落在了第 5 条聊天项上，粘贴完一去焦点就把当前会话切走了！
- **避坑铁律**：`defocus()` 坐标统一改到右侧聊天标题栏空白处 **`(600, 246)`**（既能彻底失焦消掉输入光标，又无论加多少好友/群都绝不会误点左侧会话）；同时 `qqsend.sh` 必须先 `switch_chat` + 清空输入框后再 `snap /tmp/qqsend_empty.png`，且 `snap()` 必须先 `rm -f "$1"`。

## 13. Linux QQ 剪贴板 `text/uri-list` 粘贴文件导致进程直接崩溃且误报 `SENT_FILE_UI` `[BARRED]`
- **现象**：发送桌面 `42.5 MB` 压缩包时 `qqsend_file.sh` 返回 `SENT_FILE_UI`，但用户根本没收到，聊天记录也无该文件。
- **根因**：Linux QQ 3.2.35 (Electron 40) 对 X11 剪贴板 `text/uri-list` 执行 `Ctrl+V` 时触发原生崩溃（`NativeCrash`），整屏瞬间变纯黑；旧版 `qqsend_file.sh` 仅靠对比粘贴前后截图（白 vs 黑）即判定“已粘贴”，随后对着黑屏按回车并误报 `SENT_FILE_UI`。
- **避坑铁律**：`qqsend_file.sh` 严禁再用 `text/uri-list` + `Ctrl+V`；统一改走**挂载 `openbox` → 点击工具栏文件夹图标 `(629, 632)` → 等待 `Open Files` 弹窗 → `Ctrl+L` + 剪贴板粘贴完整路径 + `Return` → 点击确认框蓝色 `发送(1)` `(700, 648)` → 校验 `pgrep -x qq` 存活**。

## 14. `SENT_UI` 后数据库回读超时触发 `[sender-self-heal]` 导致群聊/私聊复读 `[BARRED]`
- **现象**：群聊中同一条回复间隔约 8 秒被原样发送两遍，但本地上下文 JSON 只记录了 1 条回复且后台仅 1 个 `main.py` 进程。
- **根因**：
  1. `sender.py` 在 `qqsend.sh` 已返回 `SENT_UI`（粘贴成功且按回车清空输入框）的前提下，若 3.2 秒内 `verify_fn` 未在只读库回读到记录，会触发 `[sender-self-heal]` 强制重切会话**原样重发第二遍**；
  2. 容器内 `/root/qqdb.sh` 原本使用固定临时文件路径 `/tmp/qqdb_stripped.db`，主轮询线程与异步发送回读线程并发读库时会互相 `rm -f` 删掉对方正在读的临时库，放大假阴性；
  3. `_verify_sent_in_db` 原先直接按前 30 字符原文子串匹配，遇换行/空白差异易假阴性且未过滤 `chat_id`。
- **避坑铁律**：
  1. 仅在 `paste-noswitch` **UI 层失败未发出**时才自动重切会话重试；一旦已返回 `SENT_UI`，回读超时只清空 `self._last_chat = None` 并打告警日志，**严禁原地重发**；
  2. `_verify_sent_in_db` 放宽至 `12 × 0.5s`（6 秒），对文本做空白归一化后比对并校验 `chat_id`；
  3. `/root/qqdb.sh` 必须用 PID (`$$`) 隔离临时文件并在 `trap EXIT` 中清理，彻底消除并发读库竞态。

## 21. `qq_bridge_daemon` 假 `STILL_INPUT` 触发 `sender.py` `noswitch` 无条件重试导致间隔 6~7 秒复读 `[BARRED]`
- **现象**：心跳提示、`/stop` 回执及普通回复在私聊中被一模一样地发两遍，两条消息间隔稳定在 6~7 秒；后台仅 1 个 `main.py` 与 1 个 `qq_bridge_daemon` 实例。
- **根因**：
  1. `scripts/qq_bridge_daemon.py` 原先 `REGION = "545,640,780,60"` 顶部切到工具栏图标底边（`y=640`）、右侧跨出 QQ 窗口包含 openbox 焦点边框（`x≈1175`），且拍 `empty_png` 前仅 `_defocus(0.08)`；CPU 繁忙时 Electron 失焦/光标擦除未完成会导致 `empty_png` 带脏像素，随后 `Return` 实际已发完消息、输入框已清空，但 `after_png == empty_png` 14 轮全失败（约 4.5s）并误报 `STILL_INPUT`；
  2. `sender/sender.py` 在 `used_noswitch=True` 收到任何 `not res.get("ok")` 时未区分失败阶段，对**已按回车后**的 `STILL_INPUT` 也执行了 `noswitch=False` 切窗重试（+2s），稳定造成间隔 6~7 秒发两遍；同时读取超时返回 `None` 也会误触发 chroot 降级重发。
- **避坑铁律**：
  1. `qq_bridge_daemon.py` 的 `REGION` 收紧至纯净输入框内部 `"550,650,580,50"`，并通过 `_snap_stable_empty()` 连续两帧一致确认失焦重绘稳定后再作为 `empty_png` 基准，同时每次 `/send` 打一行 `[daemon-send]` 日志；
  2. `sender.py` 仅允许对**按回车之前**的失败原因（`EMPTY_WHEN_PASTED`、`SCROT_EMPTY_FAILED`）执行 `noswitch=False` 重试；遇到 `STILL_INPUT`、`DAEMON_TIMEOUT_NO_RETRY` 等已按回车/超时的不确定态时只清空 `self._last_chat = None` 供下条消息切窗自愈，**严禁原地重发或降级重发**。

## 29. Linux QQ 主窗口按 `Escape` 直接隐藏主窗 + `defocus()` 点 `(600, 246)` 误点群名弹资料卡 `[BARRED]`
- **现象**：切换会话时屏幕变纯黑，中央只剩《示例交流群》资料卡，所有后续回复均发不出去。
- **根因**：
  1. Linux QQ（Electron）中 `defocus()` 原先点的 `(600, 246)` 在群聊窗口正好落在群聊名称文字上，点击直接弹出“群资料卡”；
  2. 在 `switch_chat()` 开头发送 `Escape` 键，会触发 Linux QQ 隐藏/最小化主聊天窗口，导致只剩群资料卡悬在黑屏中央。
- **避坑铁律**：
  1. `switch_chat()` **严禁发送 `Escape`** 键；
  2. `defocus()` 坐标统一改到顶部纯蓝窗口标题栏空白处 **`(760, 200)`**（`y=200` 位于签名与天气之间的纯蓝空白带），既彻底失焦消光标，又绝不误点群名弹资料卡或左侧会话列表。

## 30. `qqsend_file.sh` 启动 `openbox` 未清理导致 QQ 窗口漂移/最大化，引发发错会话与全员 `EMPTY_WHEN_PASTED` `[BARRED]`
- **现象**：每当执行发送文件（如发工作总结、发简历）后，Linux QQ 窗口被 `openbox` 偏移至 `(-154, 226)` 或因连续点击标题栏被最大化至 `1400x1000`，导致切会话点偏（甚至把私密文件发错到其他会话），且后续所有消息均报 `EMPTY_WHEN_PASTED` / `STILL_INPUT` 失声。
- **根因**：`scripts/qqsend_file.sh` 为了显示 GTK `Open Files` 弹窗拉起了 `openbox`，但拉起后未校准窗口坐标，且退出后从未关闭 `openbox`；同时 `qq_bridge_daemon.py` 与 `qq_x11_common.sh` 在执行 X11 坐标操作前未校验 QQ 主窗几何位置。
- **避坑铁律**：
  1. `qqsend_file.sh` 必须在拉起 `openbox` 后立刻将 QQ 主窗对齐到 `(220, 180) 960x640`，并通过 `trap cleanup_file_ui EXIT` 在退出时无条件 `pkill -x openbox` 并复原 QQ 主窗几何尺寸；
  2. `qq_bridge_daemon.py`（`_ensure_qq_geometry`）与 `qq_x11_common.sh`（`ensure_qq_window_geometry`）在切会话和发送前自动校验 QQ 主窗几何位置，一旦发现漂移或最大化即自动关 `openbox` 并复位至 `(220, 180) 960x640`。

## 31. 跨进程 `_last_chat` 脱节、120ms 连击标题栏双击最大化与盲搜无校验发错会话 `[BARRED]`
- **现象**：① 二层子进程或其他脚本切换 Linux QQ 会话（或 `switch_chat()` 超时未清缓存）后，主进程仍带 `noswitch=True` 发信，直接将管理员私聊发进群聊/他人会话；② `qq_bridge_daemon.py` 轮询循环以 120~150ms 间隔连击 `(760, 200)` 标题栏，在残留 `openbox` 下触发双击最大化；③ `qqsend_file.sh` 仅设 `EXIT` trap 在 Ubuntu `dash` 下被 `HUP/TERM` 中断时不清理 `openbox`；④ `switch_chat` 搜不到目标仍盲按回车发进旧会话，`xdotool search | head -n 1` 可能误选小弹窗。
- **根因**：会话当前态散落在宿主机进程内存而非容器单源；容器 `noswitch` 路径与 `qq_x11_common.sh` 漏做无条件 `pkill openbox` 与几何校验；shell 脚本沿用易竞态的 `PRIMARY` 选区且缺少切窗/发文件确认框像素闭环校验。
- **避坑铁律**：
  1. 容器内 `/tmp/qq_current_chat.txt` 为唯一权威会话态（受 `/tmp/qq_x11.lock` 保护），`daemon` 与 `qq_x11_common.sh` 仅在权威态匹配目标时才放行 `noswitch`，否则强制重切；`sender.switch_chat()` 请求前先清 `_last_chat`；
  2. `_defocus()` 移出紧轮询循环并采用 `(760,200)/(800,200)` 交替点击；`_ensure_qq_geometry` 与 `ensure_qq_window_geometry` 无条件清理残留 `openbox`（含 `noswitch` 入口）并按面积 `>=700x450` 挑选真正 QQ 主窗；`qqsend_file.sh` 补齐 `HUP/INT/TERM` trap 且容器锁超时（20s）严格小于宿主机 `adb` 超时（45~50s）；
  3. 切会话与发文件确认框均走 `CLIPBOARD+Ctrl+V` 并做搜索下拉弹出/收起、跨会话标题变化与确认框出现/消失像素差分校验，失败即中止返回 `SWITCH_CHAT_FAILED` / `FILE_CONFIRM_*`。

## 35. `qqsend_file.sh` 在 `openbox` 运行态调用 `switch_chat`，标题栏偏移导致向聊天框误发 `"大号"` `[BARRED]`
- **现象**：2026-12-25 00:38 发文件前，QQ 连续两次向管理员私聊直接发出 `"大号"` 两字，直到主进程进度心跳清理窗口后文件才发出。
- **根因**：`qqsend_file.sh` 先启动 `openbox` 再调用 `switch_chat 0.6 keep_openbox`；`openbox` 附加系统标题栏与边框使 Linux QQ 内部客户端坐标下移，`switch_chat` 点击 `(386, 246)` 落空未聚焦搜索框，随后 `Ctrl+V` + `Return` 把剪贴板中的目标会话名 `"大号"` 直接粘贴进了聊天输入框并发送。
- **避坑铁律**：
  1. `switch_chat()` **严禁在 `openbox` 运行态下执行**，必须先由 `ensure_qq_window_geometry` 清掉 `openbox` 并在纯净 `(220,180) 960x640` 坐标下完成切窗；
  2. `qqsend_file.sh` 必须在完成 `switch_chat` 之后再拉起 `openbox`，并读取 `openbox` 接管后的真实客户端坐标 `(WX, WY)` 计算 `(_DX, _DY)` 动态补偿工具栏文件夹图标与确认弹窗坐标。

## 36. 切会话回车误弹“综合搜索”独立二级窗覆盖主窗，导致全部回复卡死 `SWITCH_CHAT_FAILED(search_not_opened)` `[BARRED]`
- **现象**：2026-12-27 19:14 起，机器人已正常生成回复写入上下文，但私聊与群聊全部收不到回复；容器日志连续报 `SWITCH_CHAT_FAILED(search_not_opened)`。
- **根因**：Linux QQ 在搜索框输入群名后若下拉候选尚未高亮即按 `Return`，会弹出独立的 `综合搜索` 二级窗口（`680x720`，位于 `(360,140)`）死死覆盖主窗口中央，导致后续所有点击 `(386, 246)` 落在该弹窗上且无法自动消退。
- **避坑铁律**：`qq_bridge_daemon.py` 的 `_ensure_qq_geometry()` 与 `qq_x11_common.sh` 的 `ensure_qq_window_geometry()` 必须在校准主窗前先扫描 `xdotool search --onlyvisible --name "综合搜索"` 并自动 `windowclose` 关闭遮挡弹窗。
