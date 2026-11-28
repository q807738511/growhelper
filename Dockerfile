# growhelper —— 容器内自带「有头 Chromium + noVNC」
# 基础镜像自带 Chromium 与 playwright 依赖，避免自己编译
FROM mcr.microsoft.com/playwright/python:v1.49.0-noble

ENV DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:99 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

RUN apt-get update \
 && apt-get install -y --no-install-recommends x11vnc xvfb websockify ca-certificates curl tzdata \
 && rm -rf /var/lib/apt/lists/*

# noVNC 静态前端（apt 源里没有）
RUN curl -fsSL https://codeload.github.com/novnc/noVNC/tar.gz/refs/tags/v1.5.0 -o /tmp/novnc.tgz \
 && mkdir -p /usr/share/novnc \
 && tar -xzf /tmp/novnc.tgz -C /usr/share/novnc --strip-components=1 \
 && rm -f /tmp/novnc.tgz \
 && test -f /usr/share/novnc/vnc.html

# wheelhouse/ 里放离线 wheel 就走离线安装，否则联网装（两者等价）
COPY wheelhouse /tmp/wheels
RUN if ls /tmp/wheels/*.whl >/dev/null 2>&1; then \
      pip install --no-index --find-links=/tmp/wheels playwright==1.49.0 requests==2.32.3; \
    else \
      pip install playwright==1.49.0 requests==2.32.3; \
    fi

WORKDIR /app
COPY app /app/app
# 可选的用户脚本：容器内注入用（缺失也能跑，只是少了 devspace 的 DOM 流程）
COPY tools /app/browser
COPY box/entry.sh /entry.sh
RUN chmod +x /entry.sh && mkdir -p /app/data

EXPOSE 8799
ENTRYPOINT ["/entry.sh"]
