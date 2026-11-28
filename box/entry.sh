#!/bin/bash
set -e

export DISPLAY=:99
SCREEN="${SCREEN:-1600x1000x24}"
RFB="${VNC_RFB_PORT:-5911}"

mkdir -p /root/.vnc /app/data
echo "[entry] Xvfb $SCREEN"
Xvfb :99 -screen 0 "$SCREEN" -nolisten tcp >/tmp/xvfb.log 2>&1 &
for i in $(seq 1 30); do
  [ -e /tmp/.X11-unix/X99 ] && break
  sleep 0.3
done

echo "[entry] x11vnc 127.0.0.1:$RFB（外部只能走 noVNC）"
x11vnc -storepasswd "${VNC_PASS:-growhelper}" /root/.vnc/passwd >/dev/null 2>&1
x11vnc -display :99 -forever -shared -repeat -nolookup -rfbauth /root/.vnc/passwd \
       -rfbport "$RFB" -localhost -noxdamage -o /tmp/x11vnc.log &
sleep 1

if grep -q "could not obtain listening port" /tmp/x11vnc.log 2>/dev/null; then
  echo "[entry] 致命：x11vnc 端口 $RFB 被占用，换个 VNC_RFB_PORT 再启动" >&2
  exit 1
fi

echo "[entry] noVNC 内部 127.0.0.1:${VNC_PORT:-8898}（对外统一由 ${BOX_PORT:-8799} 反代 /vnc.html）"
websockify --web=/usr/share/novnc "127.0.0.1:${VNC_PORT:-8898}" "localhost:$RFB" >/tmp/websockify.log 2>&1 &

echo "[entry] 启动 box 主循环"
exec python -m app.box
