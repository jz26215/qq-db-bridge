#!/bin/sh
# qq_x11_common.sh: 容器内 Linux QQ X11 公共工具库（供 qqsend.sh / qqsend_img.sh / qqsend_file.sh 共享）
# 提供：跨进程 /tmp/qq_x11.lock 互斥锁、单一权威会话状态 /tmp/qq_current_chat.txt、
# 按面积选主窗与 openbox 清理校准、CLIPBOARD+Ctrl+V 粘贴、防双击 defocus() 与带结果校验的 switch_chat()

QQ_CURRENT_CHAT_FILE="/tmp/qq_current_chat.txt"
QQ_SEARCH_DROP_REGION="300,275,200,140"
QQ_CHAT_TITLE_REGION="545,230,260,30"
_QQ_DEFOCUS_TOGGLE=0

qq_x11_acquire_lock() {
  _LOCK_TIMEOUT=${1:-20}
  shift
  if [ "${_QQ_X11_LOCKED:-0}" != "1" ] && [ -x /usr/bin/python3 ]; then
    exec /usr/bin/python3 -c '
import fcntl, os, subprocess, sys, time
fh = open("/tmp/qq_x11.lock", "a+b")
deadline = time.monotonic() + float(sys.argv[1])
while True:
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except OSError:
        if time.monotonic() >= deadline:
            sys.stderr.write("X11_LOCK_TIMEOUT\n")
            sys.exit(3)
        time.sleep(0.05)
env = os.environ.copy()
env["_QQ_X11_LOCKED"] = "1"
sys.exit(subprocess.call(["/bin/sh", sys.argv[2], *sys.argv[3:]], env=env))
' "$_LOCK_TIMEOUT" "$@"
  fi
}

qq_get_current_chat() {
  if [ -f "$QQ_CURRENT_CHAT_FILE" ]; then
    tr -d '\r\n' < "$QQ_CURRENT_CHAT_FILE" 2>/dev/null || true
  fi
}

qq_set_current_chat() {
  _CNAME=$(printf '%s' "${1:-}" | tr -d '\r\n')
  if [ -n "$_CNAME" ]; then
    printf '%s\n' "$_CNAME" > "${QQ_CURRENT_CHAT_FILE}.tmp" && mv -f "${QQ_CURRENT_CHAT_FILE}.tmp" "$QQ_CURRENT_CHAT_FILE"
  else
    rm -f "$QQ_CURRENT_CHAT_FILE"
  fi
}

qq_clear_current_chat() {
  rm -f "$QQ_CURRENT_CHAT_FILE"
}

# 判定本次是否必须切会话：只要外部请求切窗或容器内权威状态 /tmp/qq_current_chat.txt 与目标不一致，就强制切窗
qq_need_switch_chat() {
  _NS_FLAG=${1:-no}
  _CHAT_FILE=${2:-}
  [ -n "$_CHAT_FILE" ] && [ -f "$_CHAT_FILE" ] || return 1
  _WANT=$(tr -d '\r\n' < "$_CHAT_FILE" 2>/dev/null || true)
  [ -n "$_WANT" ] || return 1
  if [ "$_NS_FLAG" != "noswitch" ]; then
    return 0
  fi
  _CUR=$(qq_get_current_chat)
  [ "$_CUR" = "$_WANT" ] && return 1
  return 0
}

# 按面积挑选真正 QQ 主窗（优先 >=700x450 最大窗，兜底 >=400x300），防止误选小弹窗/资料卡/确认框
qq_find_main_window() {
  _BEST_P_WID=""
  _BEST_P_AREA=0
  _BEST_F_WID=""
  _BEST_F_AREA=0
  for _W in $(xdotool search --onlyvisible --class qq 2>/dev/null || true); do
    _G=$(xdotool getwindowgeometry --shell "$_W" 2>/dev/null || true)
    _WW=$(printf '%s\n' "$_G" | sed -n 's/^WIDTH=//p' | head -n 1)
    _WH=$(printf '%s\n' "$_G" | sed -n 's/^HEIGHT=//p' | head -n 1)
    case "${_WW:-0}" in ''|*[!0-9]*) _WW=0 ;; esac
    case "${_WH:-0}" in ''|*[!0-9]*) _WH=0 ;; esac
    _AREA=$((_WW * _WH))
    if [ "$_WW" -ge 700 ] && [ "$_WH" -ge 450 ]; then
      if [ "$_AREA" -gt "$_BEST_P_AREA" ]; then
        _BEST_P_AREA=$_AREA
        _BEST_P_WID=$_W
      fi
    elif [ "$_WW" -ge 400 ] && [ "$_WH" -ge 300 ]; then
      if [ "$_AREA" -gt "$_BEST_F_AREA" ]; then
        _BEST_F_AREA=$_AREA
        _BEST_F_WID=$_W
      fi
    fi
  done
  if [ -n "$_BEST_P_WID" ]; then
    printf '%s\n' "$_BEST_P_WID"
  elif [ -n "$_BEST_F_WID" ]; then
    printf '%s\n' "$_BEST_F_WID"
  fi
}

# 校验并校准 QQ 主窗至 (220,180) 960x640；默认无条件清理残留 openbox（仅 qqsend_file.sh 传 keep_openbox 时保留）
ensure_qq_window_geometry() {
  _KEEP_OB=${1:-0}
  if [ "$_KEEP_OB" != "keep_openbox" ] && pgrep -x openbox >/dev/null 2>&1; then
    pkill -x openbox >/dev/null 2>&1 || true
    sleep 0.25
  fi
  for _SW in $(xdotool search --onlyvisible --name "综合搜索" 2>/dev/null || true); do
    xdotool windowclose "$_SW" >/dev/null 2>&1 || true
    sleep 0.2
  done
  _WID=$(qq_find_main_window)
  [ -n "$_WID" ] || return 0
  _GEO=$(xdotool getwindowgeometry --shell "$_WID" 2>/dev/null || true)
  _X=$(printf '%s\n' "$_GEO" | sed -n 's/^X=//p' | head -n 1)
  _Y=$(printf '%s\n' "$_GEO" | sed -n 's/^Y=//p' | head -n 1)
  _W=$(printf '%s\n' "$_GEO" | sed -n 's/^WIDTH=//p' | head -n 1)
  _H=$(printf '%s\n' "$_GEO" | sed -n 's/^HEIGHT=//p' | head -n 1)
  if [ "$_X" != "220" ] || [ "$_Y" != "180" ] || [ "$_W" != "960" ] || [ "$_H" != "640" ]; then
    xdotool windowsize "$_WID" 960 640 >/dev/null 2>&1 || true
    xdotool windowmove "$_WID" 220 180 >/dev/null 2>&1 || true
    sleep 0.25
    if [ "$_KEEP_OB" != "keep_openbox" ]; then
      qq_clear_current_chat
    fi
  fi
}

# 点顶部纯蓝标题栏空白处 (760,200)/(800,200) 交替点击：彻底失焦且避免连击同一像素触发双击最大化
defocus() {
  if [ "$_QQ_DEFOCUS_TOGGLE" -eq 0 ]; then
    _DX=760
    _QQ_DEFOCUS_TOGGLE=1
  else
    _DX=800
    _QQ_DEFOCUS_TOGGLE=0
  fi
  xdotool mousemove "$_DX" 200 click 1
  sleep 0.20
}

# 统一通过 CLIPBOARD 写入文本并回收旧 xclip 进程（替代脆弱的 PRIMARY + 中键粘贴）
qq_clip_set_file() {
  _SRC_FILE=${1:-}
  [ -f "$_SRC_FILE" ] || return 1
  pkill -x xclip >/dev/null 2>&1 || true
  xclip -selection clipboard -i < "$_SRC_FILE" >/dev/null 2>&1
}

qq_clip_cleanup() {
  pkill -x xclip >/dev/null 2>&1 || true
}

_qq_snap_region() {
  rm -f "$2"
  scrot -a "$1" "$2" >/dev/null 2>&1
}

_qq_abort_search_bar() {
  # 严禁发送 Escape（Linux QQ 主窗按 Escape 会隐藏），用 Ctrl+A+BackSpace+defocus 退出搜索
  xdotool mousemove 386 246 click 1
  sleep 0.1
  xdotool key --clearmodifiers ctrl+a
  xdotool key --clearmodifiers BackSpace
  defocus
}

# 切换至 CHAT 文件指定的目标会话并校验搜索下拉弹出/收起及跨会话标题变化；失败返回非 0 并打印 SWITCH_CHAT_FAILED
# 严禁在 openbox 运行态下执行切窗（标题栏会导致搜索框坐标偏移并误将目标名粘贴进聊天输入框）
switch_chat() {
  _AFTER_ENTER_SLEEP=${1:-0.6}
  [ -n "${CHAT:-}" ] && [ -f "$CHAT" ] || return 0
  _TARGET_CHAT=$(tr -d '\r\n' < "$CHAT" 2>/dev/null || true)
  [ -n "$_TARGET_CHAT" ] || return 0

  ensure_qq_window_geometry
  _PREV_CHAT=$(qq_get_current_chat)
  qq_clear_current_chat

  defocus
  _qq_snap_region "$QQ_CHAT_TITLE_REGION" /tmp/qqsw_title_before.png
  _qq_snap_region "$QQ_SEARCH_DROP_REGION" /tmp/qqsw_list_before.png

  pkill -x xclip >/dev/null 2>&1 || true
  printf '%s' "$_TARGET_CHAT" | xclip -selection clipboard -i >/dev/null 2>&1 || { echo "SWITCH_CHAT_FAILED"; return 1; }
  xdotool mousemove 386 246 click 1
  sleep 0.22
  xdotool key --clearmodifiers ctrl+a
  xdotool key --clearmodifiers BackSpace
  xdotool key --clearmodifiers ctrl+v

  _OPENED=0
  for _i in 1 2 3 4 5 6 7 8 9 10; do
    sleep 0.12
    _qq_snap_region "$QQ_SEARCH_DROP_REGION" /tmp/qqsw_drop_during.png
    if [ -s /tmp/qqsw_list_before.png ] && [ -s /tmp/qqsw_drop_during.png ] && ! cmp -s /tmp/qqsw_list_before.png /tmp/qqsw_drop_during.png; then
      _OPENED=1
      break
    fi
  done
  qq_clip_cleanup
  if [ -s /tmp/qqsw_list_before.png ] && [ "$_OPENED" -ne 1 ]; then
    _qq_abort_search_bar
    echo "SWITCH_CHAT_FAILED"
    return 1
  fi

  sleep 0.25
  xdotool key --clearmodifiers Return

  _CLOSED=0
  for _i in 1 2 3 4 5 6 7 8 9 10; do
    sleep 0.12
    _qq_snap_region "$QQ_SEARCH_DROP_REGION" /tmp/qqsw_drop_after.png
    if [ -s /tmp/qqsw_drop_during.png ] && [ -s /tmp/qqsw_drop_after.png ] && ! cmp -s /tmp/qqsw_drop_during.png /tmp/qqsw_drop_after.png; then
      _CLOSED=1
      break
    fi
  done
  if [ -s /tmp/qqsw_drop_during.png ] && [ "$_CLOSED" -ne 1 ]; then
    _qq_abort_search_bar
    echo "SWITCH_CHAT_FAILED"
    return 1
  fi

  sleep "$_AFTER_ENTER_SLEEP"
  defocus

  if [ -n "$_PREV_CHAT" ] && [ "$_PREV_CHAT" != "$_TARGET_CHAT" ] && [ -s /tmp/qqsw_title_before.png ]; then
    _TITLE_CHANGED=0
    for _i in 1 2 3 4; do
      _qq_snap_region "$QQ_CHAT_TITLE_REGION" /tmp/qqsw_title_after.png
      if [ -s /tmp/qqsw_title_after.png ] && ! cmp -s /tmp/qqsw_title_before.png /tmp/qqsw_title_after.png; then
        _TITLE_CHANGED=1
        break
      fi
      sleep 0.15
    done
    if [ "$_TITLE_CHANGED" -ne 1 ]; then
      echo "SWITCH_CHAT_FAILED"
      return 1
    fi
  fi

  qq_set_current_chat "$_TARGET_CHAT"
  return 0
}
