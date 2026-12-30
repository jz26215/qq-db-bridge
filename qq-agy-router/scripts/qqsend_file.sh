#!/bin/sh
# qqsend_file.sh <file-path> [chat-name-file] [noswitch]
# 通过工具栏文件夹图标 + GTK Open Files 对话框 + 确认框校验发送文件（受 /tmp/qq_x11.lock 跨进程互斥保护）
# （禁止使用 text/uri-list Ctrl+V 粘贴，Linux QQ 3.2.35 Electron 40 会直接 NativeCrash）
set -u

SCRIPT_DIR=$(dirname "$0")
. "$SCRIPT_DIR/qq_x11_common.sh"
qq_x11_acquire_lock 20 "$0" "$@"

FILEPATH=${1:-}
CHAT=${2:-}
NOSWITCH=${3:-no}

[ -f "$FILEPATH" ] || { echo "NO_FILE"; exit 2; }

CONFIRM_REGION="640,625,120,45"
_FILE_UI_CLEANED=0

# 退出及收到 HUP/INT/TERM 时自动关闭残留 Open Files 弹窗、清理临时 openbox 并复原 QQ 主窗几何
cleanup_file_ui() {
  [ "$_FILE_UI_CLEANED" -eq 1 ] && return 0
  _FILE_UI_CLEANED=1
  qq_clip_cleanup
  _DLG=$(xdotool search --onlyvisible --name "Open Files" 2>/dev/null | head -n 1 || true)
  if [ -n "$_DLG" ]; then
    xdotool windowactivate --sync "$_DLG" >/dev/null 2>&1 || true
    xdotool key --clearmodifiers Escape >/dev/null 2>&1 || true
    sleep 0.2
  fi
  pkill -x openbox >/dev/null 2>&1 || true
  sleep 0.25
  _WID=$(qq_find_main_window)
  if [ -n "$_WID" ]; then
    xdotool windowsize "$_WID" 960 640 >/dev/null 2>&1 || true
    xdotool windowmove "$_WID" 220 180 >/dev/null 2>&1 || true
  fi
}
trap cleanup_file_ui EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# 先在无 openbox 的纯净校准态下完成切会话（openbox 接管会加标题栏导致客户端 Y 偏移，严禁在 openbox 运行时 switch_chat）
ensure_qq_window_geometry

WID=$(qq_find_main_window)
if [ -z "$WID" ]; then
  qq_clear_current_chat
  echo "NO_QQ_WINDOW"
  exit 1
fi
xdotool windowactivate --sync "$WID" >/dev/null 2>&1 || true
sleep 0.15

if qq_need_switch_chat "$NOSWITCH" "$CHAT"; then
  switch_chat 0.6 || exit 1
else
  defocus
fi

# 切完会话后再挂载 openbox，否则 GTK Open Files 二级弹窗无法正常显示
if ! pgrep -x openbox >/dev/null 2>&1; then
  nohup openbox </dev/null >/tmp/openbox.log 2>&1 &
  sleep 1.0
fi

WID=$(qq_find_main_window)
if [ -z "$WID" ]; then
  qq_clear_current_chat
  echo "NO_QQ_WINDOW"
  exit 1
fi
# openbox 接管窗口时可能重排坐标并附加标题栏/边框，复位后再读取实际客户端坐标做相对偏移补偿
xdotool windowsize "$WID" 960 640 >/dev/null 2>&1 || true
xdotool windowmove "$WID" 220 180 >/dev/null 2>&1 || true
xdotool windowactivate --sync "$WID" >/dev/null 2>&1 || true
sleep 0.3

_GEO=$(xdotool getwindowgeometry --shell "$WID" 2>/dev/null || true)
_WX=$(printf '%s\n' "$_GEO" | sed -n 's/^X=//p' | head -n 1)
_WY=$(printf '%s\n' "$_GEO" | sed -n 's/^Y=//p' | head -n 1)
case "${_WX:-220}" in ''|*[!0-9-]*) _WX=220 ;; esac
case "${_WY:-180}" in ''|*[!0-9-]*) _WY=180 ;; esac
_DX=$((_WX - 220))
_DY=$((_WY - 180))

FOLDER_X=$((629 + _DX))
FOLDER_Y=$((632 + _DY))
CONFIRM_X=$((700 + _DX))
CONFIRM_Y=$((648 + _DY))
CONFIRM_REGION="$((640 + _DX)),$((625 + _DY)),120,45"

# 拍下点击前的确认按钮区域基准图，用于验证「发送给 xxx」确认框真实出现与点击后关闭
_qq_snap_region "$CONFIRM_REGION" /tmp/qqfile_before_confirm.png

# 点击工具栏文件夹图标（发文件）
xdotool mousemove "$FOLDER_X" "$FOLDER_Y" click 1

# 等待 GTK Open Files 弹窗出现（最多 3 秒）
DLG_WID=""
for _i in 1 2 3 4 5 6; do
  sleep 0.5
  DLG_WID=$(xdotool search --onlyvisible --name "Open Files" 2>/dev/null | head -n 1)
  [ -n "$DLG_WID" ] && break
done

if [ -z "$DLG_WID" ]; then
  qq_clear_current_chat
  echo "FILE_DIALOG_NOT_OPENED"
  exit 1
fi

xdotool windowactivate --sync "$DLG_WID" >/dev/null 2>&1 || true
sleep 0.2

# 用剪贴板粘贴完整路径，避免 xdotool type 丢失中文字符
printf '%s' "$FILEPATH" > /tmp/qqfile_path.txt
qq_clip_set_file /tmp/qqfile_path.txt || { qq_clear_current_chat; echo "CLIPBOARD_FAILED"; exit 1; }
sleep 0.2

xdotool key --clearmodifiers ctrl+l
sleep 0.35
xdotool key --clearmodifiers ctrl+v
sleep 0.35
xdotool key --clearmodifiers Return
sleep 1.2
qq_clip_cleanup

# 若文件选择框仍未关闭，说明路径无效或未选中，安全关闭并报错
if [ -n "$(xdotool search --onlyvisible --name 'Open Files' 2>/dev/null)" ]; then
  xdotool key --clearmodifiers Escape
  sleep 0.3
  qq_clear_current_chat
  echo "FILE_DIALOG_STUCK"
  exit 1
fi

# 等待并校验 Linux QQ「发送给 xxx」确认弹窗出现
_CONFIRM_SHOWN=0
for _i in 1 2 3 4 5; do
  _qq_snap_region "$CONFIRM_REGION" /tmp/qqfile_confirm.png
  if [ -s /tmp/qqfile_before_confirm.png ] && [ -s /tmp/qqfile_confirm.png ] && ! cmp -s /tmp/qqfile_before_confirm.png /tmp/qqfile_confirm.png; then
    _CONFIRM_SHOWN=1
    break
  fi
  sleep 0.4
done
if [ -s /tmp/qqfile_before_confirm.png ] && [ "$_CONFIRM_SHOWN" -ne 1 ]; then
  qq_clear_current_chat
  echo "FILE_CONFIRM_NOT_OPENED"
  exit 1
fi

# 点击 Linux QQ「发送给 xxx」确认弹窗底部的蓝色「发送(1)」按钮
xdotool mousemove "$CONFIRM_X" "$CONFIRM_Y" click 1

# 校验确认弹窗点击后确实关闭（防点歪假阳性）
_CONFIRM_CLOSED=0
for _i in 1 2 3 4 5 6; do
  sleep 0.4
  _qq_snap_region "$CONFIRM_REGION" /tmp/qqfile_after_confirm.png
  if [ -s /tmp/qqfile_confirm.png ] && [ -s /tmp/qqfile_after_confirm.png ] && ! cmp -s /tmp/qqfile_confirm.png /tmp/qqfile_after_confirm.png; then
    _CONFIRM_CLOSED=1
    break
  fi
done
if [ -s /tmp/qqfile_confirm.png ] && [ "$_CONFIRM_CLOSED" -ne 1 ]; then
  qq_clear_current_chat
  echo "FILE_CONFIRM_STUCK"
  exit 1
fi

# 确认 QQ 未崩溃
if ! pgrep -x qq >/dev/null 2>&1; then
  qq_clear_current_chat
  echo "QQ_CRASHED"
  exit 1
fi

defocus
echo "SENT_FILE_UI"
