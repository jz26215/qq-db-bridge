#!/system/bin/sh
R=/data/data/com.termux/files/usr/var/lib/proot-distro/containers/ubuntu/rootfs
mountpoint -q "$R/proc" || mount -t proc proc "$R/proc"
mountpoint -q "$R/dev" || mount -o bind /dev "$R/dev"
mountpoint -q "$R/sys" || mount -t sysfs sysfs "$R/sys"
mountpoint -q "$R/dev/pts" || mount -t devpts devpts "$R/dev/pts"
mkdir -p "$R/dev/shm" "$R/tmp/xdg"
mountpoint -q "$R/dev/shm" || mount -t tmpfs tmpfs "$R/dev/shm"
chmod 1777 "$R/dev/shm"
[ -s "$R/etc/resolv.conf" ] || printf "nameserver 223.5.5.5\nnameserver 114.114.114.114\n" > "$R/etc/resolv.conf"

chroot "$R" /usr/bin/env \
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
  DISPLAY=:98 XDG_RUNTIME_DIR=/tmp/xdg HOME=/root \
  /bin/sh -c '
    if [ "$(ps ax | grep -c "[Q]Q/qq")" -ge 3 ]; then
      pkill -x openbox >/dev/null 2>&1 || true
      echo "QQ_ALREADY_RUNNING"
    else
      if ! xdpyinfo >/dev/null 2>&1; then
        rm -f /tmp/.X98-lock
        nohup Xvfb :98 -screen 0 1400x1000x24 >/tmp/xvfb98.log 2>&1 &
        sleep 3
      fi
      nohup /opt/QQ/qq --no-sandbox --disable-gpu >/tmp/qq98.log 2>&1 &
      sleep 18
      echo "QQ_STARTED_PROCS=$(ps ax | grep -c "[Q]Q/qq")"
    fi
    if [ -f /root/qq_tools/qq_bridge_daemon.py ]; then
      DPID=$(cat /tmp/qq_bridge_daemon.pid 2>/dev/null || true)
      if [ -n "$DPID" ] && kill -0 "$DPID" 2>/dev/null && [ ! /root/qq_tools/qq_bridge_daemon.py -nt /tmp/qq_bridge_daemon.pid ] && [ ! /root/qq_tools/qq_db_reader6.py -nt /tmp/qq_bridge_daemon.pid ]; then
        echo "DAEMON_ALREADY_RUNNING=$DPID"
      else
        if [ -n "$DPID" ]; then kill "$DPID" 2>/dev/null || true; sleep 0.4; fi
        rm -rf /root/qq_tools/__pycache__
        nohup /usr/bin/env LANG=C.UTF-8 /usr/bin/python3 /root/qq_tools/qq_bridge_daemon.py >/tmp/qq_bridge_daemon.log 2>&1 &
        sleep 1
        echo "DAEMON_STARTED=$(cat /tmp/qq_bridge_daemon.pid 2>/dev/null || echo pending)"
      fi
    fi
  '
