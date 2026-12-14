#!/bin/bash
set -e

export DISPLAY=:99
SCREEN="${SCREEN:-1600x1000x24}"
RFB="${VNC_RFB_PORT:-5911}"

mkdir -p /root/.vnc /app/data
# 重启容器时 /tmp 还留着上一次的 X socket 与 lock：不清掉要么 Xvfb 起不来，
# 要么下面那个等待循环被老 socket 立刻放行 → chrome 抢在 X 前面启动，报 Missing X server。
# 重启场景里旧进程一定已经退出，先清干净再起。
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 2>/dev/null || true
echo "[entry] Xvfb $SCREEN"
Xvfb :99 -screen 0 "$SCREEN" -nolisten tcp >/tmp/xvfb.log 2>&1 &
for i in $(seq 1 40); do
  [ -S /tmp/.X11-unix/X99 ] && break
  sleep 0.3
done
if ! pgrep -x Xvfb >/dev/null; then
  echo "[entry] Xvfb 第一轮没起来（$(tail -2 /tmp/xvfb.log 2>/dev/null)），清 lock 后重试"
  rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 2>/dev/null || true
  Xvfb :99 -screen 0 "$SCREEN" -nolisten tcp >>/tmp/xvfb.log 2>&1 &
  for i in $(seq 1 40); do
    [ -S /tmp/.X11-unix/X99 ] && break
    sleep 0.3
  done
fi
if ! pgrep -x Xvfb >/dev/null; then
  echo "[entry] 致命：Xvfb 起不来：$(tail -3 /tmp/xvfb.log 2>/dev/null)" >&2
  exit 1
fi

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
