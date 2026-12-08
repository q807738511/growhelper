# Growhelper

一个每日任务自动完成的盒子。

容器内自带 **有头 Chromium + noVNC 远程桌面**、定时任务、网页控制台和告警推送（OneBot v11）。首次打开需要在 VNC 远程桌面里手动登录一次，用浏览器的记住密码功能；之后登录态落盘并自动续期，不再需要人工介入。

默认每天 `00:10` 自动跑任务（可用 `RUN_AT` 环境变量改时间），每 5 分钟保活一次；出问题或者跑完的状态会通过 OneBot v11 推送到通知平台。

## 相关约束

- **会话绑客户端**：登录态 JWT 里带客户端 IP 与设备指纹。从别处搬来的 cookie 约 5 分钟就会被判成「第二个客户端」并掐断。所以登录、保活、跑任务全部在容器内同一个 Chromium 实例里完成，出口 IP 与指纹全程一致（实测连续存活 20 小时以上）。
- **不能 headless**：`HeadlessChrome` 是明确的风控特征。容器用 Xvfb 提供虚拟显示器，浏览器以**有头模式**运行，再通过 x11vnc + noVNC 让人能远程查看与操作。

## 快速开始

### 方式一：Docker Compose（推荐）

不用克隆仓库，一个文件就能起：

```bash
mkdir -p ~/growhelper && cd ~/growhelper

cat > docker-compose.yml <<'EOF'
services:
  growhelper:
    image: q807738511/growhelper:latest
    container_name: growhelper
    restart: unless-stopped
    network_mode: host      # 出口 IP 稳定 + 可直连同机 OneBot
    shm_size: "1gb"         # Chromium 需要
    environment:
      BOX_PORT: "8799"      # 控制台 / VNC 对外端口
      VNC_PASS: "changeme"  # 远程桌面密码，务必改掉
    volumes:
      - ./data:/app/data    # 登录态 / 配置 / 日志
EOF

# 改掉远程桌面密码
sed -i 's/VNC_PASS: "changeme"/VNC_PASS: "换成你的密码"/' docker-compose.yml

docker compose up -d
```

只有 `VNC_PASS` 一个必填项。`BOX_PORT` 写了就是显式声明控制台端口（默认也是 8799），改它就和 `http://<host>:<端口>/console` 对上。

其余参数（跑任务的时间、AI 案例选型、告警渠道、模型接入）都有代码默认值，或者直接在控制台的「系统管理」页里配，保存后写进 `data/`，重建容器也不丢。

### 方式二：docker pull + docker run

```bash
docker pull q807738511/growhelper:latest

mkdir -p ~/growhelper/data && cd ~/growhelper

docker run -d --name growhelper \
  --restart unless-stopped \
  --network host \
  --shm-size 1g \
  -e VNC_PASS=changeme \
  -e TZ=Asia/Shanghai \
  -v "$PWD/data:/app/data" \
  q807738511/growhelper:latest
```

## 首次登录

1. 打开 `http://<host>:8799/vnc.html?autoconnect=1&resize=scale`，密码 `changeme`
2. 在容器里的浏览器中打开成长中心，输入账号密码登录
3. 若弹出「二次验证 / 保护账户登录」提示，选择「不保护账户登录」
4. 控制台状态变成「在线 · <账号>」即完成，之后不再需要人工介入
5. 如需接入通知，在控制台「系统管理 → 告警 / 通知推送」里填 OneBot v11 的连接信息

登录态会落盘到 `data/cookies.json`，重启或重建容器免登录。

## 访问入口

| 入口 | 地址 |
| --- | --- |
| 控制台 | `http://<host>:8799/console` |
| 远程 VNC 桌面 | `http://<host>:8799/vnc.html?autoconnect=1&resize=scale` |

## 告警相关

`notify(kind, text, once_key)`，同类告警**每天只推一次**，不会因为每 5 分钟一次保活而刷屏。

| kind | 触发条件 |
| --- | --- |
| `login` | 连续多轮探活都未登录、且自动重登未成功，需要人工进远程桌面登录 |
| `daily` | 日任务跑完仍有未完成项（附剩余项与分值） |
| `star` | Star 记账超时 / 缺令牌 / 接口报错 |
| `practice` | 云端实践选不到体验版或点不到「立即进入」 |

## OneBot v11 推送配置

新版本可以直接在控制台的「系统管理 → 告警 / 通知推送」里图形化配置（渠道、接口地址、Token、目标、群聊/私聊），保存即生效，不用重建容器。

也可以直接用环境变量传入（控制台保存的值优先，写在 `data/alert_config.json` 里的会覆盖环境变量）：

```bash
ALERT_KIND=onebot
ONEBOT_BASE=http://127.0.0.1:3000
ONEBOT_TOKEN=<你的 OneBot access token>
ONEBOT_TARGET=<QQ 号或群号>
ONEBOT_TYPE=private        # 群聊用 group
```

协议（NapCat / Lagrange / SnowLuma 等实现均可）：

```bash
POST {ONEBOT_BASE}/send_private_msg     # 群聊用 /send_group_msg
Authorization: Bearer <token>
{"user_id": 123456, "message": "……"}
```

## FAQ

1. **控制台显示「需要人工登录」**：打开远程桌面手动登录一次。若自动重登反复失败，通常是站点要求短信 / 扫码 / 滑块，只能人工处理。
2. **注意需要绑定 GitCode 和 GitHub**，否则 Star / Issue 类任务不会记账。
3. **VNC 打开是黑屏 / 一直断线**：先在容器内确认 `Xvfb :99`、`x11vnc 127.0.0.1:5911`、`websockify 127.0.0.1:8898` 三个进程都在；再确认访问的是 `8799` 而不是 `8898`。
4. **会不会被判成机器人**：浏览器有头、真实 UA、真实交互，节奏按人的方式。但这毕竟是自动化操作账号，风险自负，见免责声明。
5. **同一台机器跑第二个实例**：默认端口是固定的，会互相抢占。加 `BOX_PORT`、`VNC_PORT`、`VNC_RFB_PORT` 三个环境变量错开（例如 `8800 / 8900 / 5912`），否则启动时报 `x11vnc 端口 5911 被占用`。


## 免责声明

仅供个人学习与使用；自动化操作第三方平台可能违反其用户协议，账号风险由使用者承担；本项目不提供绕过验证码或风控的能力，也不做批量伪造交互。请勿用于商业用途或代他人刷分。
