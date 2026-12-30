#!/bin/sh
# qqsend.sh <mode> <text-file> [chat-name-file]
# 兜底文本发送脚本：与 qq_bridge_daemon.py 共享 /tmp/qq_x11.lock 与 /tmp/qq_current_chat.txt，
# 统一使用 CLIPBOARD+Ctrl+V、入口窗口几何校准（含 noswitch）与稳定双帧空基线
set -u

SCRIPT_DIR=$(dirname "$0")
. "$SCRIPT_DIR/qq_x11_common.sh"
qq_x11_acquire_lock 20 "$0" "$@"

MODE=${1:-send}
TXT=${2:-}
CHAT=${3:-}
[ -f "$TXT" ] || { echo "NO_TEXT_FILE"; exit 2; }

# 严格限定在输入框纯净白底内部（避开顶部 y=632..642 工具栏图标与右侧 x≈1175 窗口焦点边框）
REGION="550,650,580,50"
snap() { rm -f "$1"; scrot -a "$REGION" "$1" >/dev/null 2>&1; }

snap_stable_empty() {
  defocus
  snap /tmp/qqsend_empty.png
  for _i in 1 2 3 4; do
    sleep 0.08
    snap /tmp/qqsend_empty_chk.png
    if [ -s /tmp/qqsend_empty.png ] && cmp -s /tmp/qqsend_empty.png /tmp/qqsend_empty_chk.png; then
      return 0
    fi
    cp -f /tmp/qqsend_empty_chk.png /tmp/qqsend_empty.png 2>/dev/null || true
  done
  [ -s /tmp/qqsend_empty.png ]
}

do_paste() {
  SWITCH=${1:-yes}
  # 含 noswitch 在内一律先清理残留 openbox 并校准 QQ 主窗几何
  ensure_qq_window_geometry
  _NS_FLAG="switch"
  [ "$SWITCH" = "no" ] && _NS_FLAG="noswitch"
  if qq_need_switch_chat "$_NS_FLAG" "$CHAT"; then
    switch_chat 0.6 || return 1
  else
    defocus
  fi

  xdotool mousemove 560 668 click 1
  sleep 0.15
  xdotool key --clearmodifiers ctrl+a
  xdotool key --clearmodifiers BackSpace
  sleep 0.12
  snap_stable_empty || { qq_clear_current_chat; echo "SCROT_EMPTY_FAILED"; return 1; }

  qq_clip_set_file "$TXT" || { qq_clear_current_chat; echo "CLIPBOARD_FAILED"; return 1; }
  xdotool mousemove 560 668 click 1
  sleep 0.08
  xdotool key --clearmodifiers ctrl+v
  sleep 0.35
  defocus
  qq_clip_cleanup
  snap /tmp/qqsend_pasted.png
  if cmp -s /tmp/qqsend_empty.png /tmp/qqsend_pasted.png; then
    qq_clear_current_chat
    echo "EMPTY_WHEN_PASTED"
    return 1
  fi
  echo "PASTED"
  return 0
}

do_enter() {
  xdotool mousemove 560 668 click 1
  sleep 0.15
  xdotool key --clearmodifiers Return
  sleep 0.8
  defocus
  snap /tmp/qqsend_after.png
  if cmp -s /tmp/qqsend_empty.png /tmp/qqsend_after.png; then
    echo "SENT_UI"
  else
    qq_clear_current_chat
    echo "STILL_INPUT"
  fi
}

do_send_atomic() {
  SWITCH=${1:-yes}
  OUT=$(do_paste "$SWITCH")
  RC=$?
  if [ "$RC" -ne 0 ]; then
    echo "${OUT:-EMPTY_WHEN_PASTED}"
    exit 1
  fi
  do_enter
}

case "$MODE" in
  paste) do_paste yes ;;
  paste-noswitch) do_paste no ;;
  enter) do_enter ;;
  send) do_send_atomic yes ;;
  send-noswitch) do_send_atomic no ;;
  *) echo "BAD_MODE"; exit 2 ;;
esac
