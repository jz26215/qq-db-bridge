#!/bin/sh
# qqsend_img.sh <img-file> [mime] [chat-name-file] [noswitch]
# 通过 X11 CLIPBOARD 粘贴图片到 Linux QQ 输入框并回车发送（受 /tmp/qq_x11.lock 跨进程互斥保护）
set -u

SCRIPT_DIR=$(dirname "$0")
. "$SCRIPT_DIR/qq_x11_common.sh"
qq_x11_acquire_lock 20 "$0" "$@"

IMG=${1:-}
MIME=${2:-image/png}
CHAT=${3:-}
NOSWITCH=${4:-no}

[ -f "$IMG" ] || { echo "NO_IMG_FILE"; exit 2; }

REGION="545,655,200,110"
snap() { rm -f "$1"; scrot -a "$REGION" "$1" >/dev/null 2>&1; }

# 含 noswitch 路径在内一律先清理残留 openbox 并校准 QQ 主窗几何
ensure_qq_window_geometry
if qq_need_switch_chat "$NOSWITCH" "$CHAT"; then
  switch_chat 0.6 || exit 1
else
  defocus
fi

xdotool mousemove 650 700 click 1
sleep 0.2
xdotool key --clearmodifiers ctrl+a
xdotool key --clearmodifiers BackSpace
sleep 0.2
defocus
snap /tmp/qqimg_empty.png

pkill -x xclip >/dev/null 2>&1 || true
xclip -selection clipboard -t "$MIME" -i "$IMG" </dev/null >/dev/null 2>&1
sleep 0.25
xdotool mousemove 650 700 click 1
sleep 0.15
xdotool key --clearmodifiers ctrl+v
sleep 1.0

defocus
snap /tmp/qqimg_pasted.png
if cmp -s /tmp/qqimg_empty.png /tmp/qqimg_pasted.png; then
  qq_clip_cleanup
  qq_clear_current_chat
  echo "IMG_NOT_PASTED"
  exit 1
fi

# 点回输入框并按回车发送（私聊与群聊通用，不受群右侧成员栏位置影响）
xdotool mousemove 650 700 click 1
sleep 0.2
xdotool key --clearmodifiers Return
sleep 1.0
qq_clip_cleanup
defocus
echo "SENT_IMG_UI"
