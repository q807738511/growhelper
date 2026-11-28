# growhelper

华为云开发者成长中心（grow）与鸿蒙开发实践中心的**每日任务自动完成盒子**。

一个容器跑完全套：有头 Chromium、noVNC 远程桌面、定时任务、网页控制台、告警推送。
首次在远程桌面里手动登录一次，之后每天 00:10 自动开跑、每 5 分钟保活一次，出问题把告警推到手机。

**只对外开一个端口**（`8799`）：`/console` 是控制台，`/vnc.html` 是远程桌面，两者同源，VNC 的 WebSocket 也走同一个端口，不需要额外端口做转发。

![控制台](docs/console.png)

**为什么不是普通脚本**

- **会话绑客户端**：登录态 JWT 里带客户端 IP 与设备指纹，从别处搬来的 cookie 大约 5 分钟就会被判定为「第二个客户端」并掐断。所以登录、保活、跑任务都在容器内同一个 Chromium 实例里完成，出口 IP 与指纹全程一致（实测连续存活 20 小时以上）。
- **不能 headless**：`HeadlessChrome` 是明确的风控特征。容器用 Xvfb 提供虚拟显示器，浏览器以有头模式运行，再通过 x11vnc + noVNC 让人可以远程查看和操作。

## 安装

要求：Docker 20.10+，Linux 主机。容器使用 `network_mode: host`（稳定出口 IP，并可直接访问本机的 OneBot 等服务）。

### 方式一：Docker Compose（推荐）

```bash
git clone https://git.enged.top/enged/growhelper.git
cd growhelper

cp .env.example .env        # 至少把 VNC_PASS 改掉
docker compose up -d        # 直接拉取已发布镜像
```

想基于源码自己构建：

```bash
docker compose up -d --build
```

### 方式二：docker pull + docker run

```bash
docker pull q807738511/growhelper:0.1.1

mkdir -p ~/growhelper/data && cd ~/growhelper

docker run -d --name growhelper \
  --restart unless-stopped \
  --network host \
  --shm-size 1g \
  -e VNC_PASS=changeme \
  -e TZ=Asia/Shanghai \
  -v "$PWD/data:/app/data" \
  q807738511/growhelper:0.1.1
```

镜像标签：`0.1.1` 固定版本，`latest` 跟随最新发布。

### 入口

| 入口 | 地址 |
| --- | --- |
| 控制台 | `http://<host>:8799/console` |
| 远程桌面（VNC） | `http://<host>:8799/vnc.html?autoconnect=1&resize=scale` |

`/` 会跳到 `/console`。VNC 用的 websockify 只在容器内 `127.0.0.1:8898` 监听，外部一律经 8799 反代（`/vnc.html`、`/app/*` 静态资源、`/websockify` 的 WebSocket 升级请求）。

**首次必须人工登录一次**：打开远程桌面 → 在容器里的浏览器打开站点 → 输入账号密码 → 若弹出「二次验证 / 保护账户登录」提示，选择**不保护账户登录**。看到控制台状态变成「在线 · <账号>」即成功，之后不再需要人工介入。

## 控制台

路径 `/console`，米黄色静态页面，每 15 秒自动刷新，无前端依赖。

- 顶部：状态灯与账号、四个按钮（打开远程桌面 / 重新登录 / 补 Star 任务 / 立即跑一次）
- KPI：当前积分、今日完成 N/N、最后保活时间、数据时间
- 12 行任务表（来源 / 任务 / 分值 / 周期 / 状态）、告警区、运行日志

JSON 端点：`GET /api/summary`、`GET /status`；动作：`POST /run`、`POST /relogin`、`POST /star`、`POST /alert-test`。

## 覆盖任务

共 12 项，分值取自站点任务定义（官方调整时会变）。

| 来源 | 任务 | 分值 | 周期 |
| --- | --- | --- | --- |
| 成长中心 | 每日签到 | 10 | 每日 |
| 成长中心 | 体验 AI DevSpace | 30 | 每日 |
| 成长中心 | 每周 Star 一个实践中心代码仓 | 50 | 每周 |
| 成长中心 | 每周给实践中心代码仓提 Issue | 60 | 每周 |
| 成长中心 | Star 开源项目代码仓 | 50 | 一次性 |
| 成长中心 | 在作品展览馆发布作品 | 200 | 每月 |
| 成长中心 | 每日浏览一个鸿蒙案例 | 10 | 每日 |
| 成长中心 | 每周实践一次鸿蒙案例 | 100 | 每周 |
| 成长中心 | Star 一个鸿蒙案例代码仓 | 30 | 每日 |
| 鸿蒙实践中心 | 每日浏览一个案例 | 10 | 每日 |
| 鸿蒙实践中心 | Star 案例代码仓 | 30 | 每日 |
| 鸿蒙实践中心 | 云端实践（体验版） | 100 | 每周 |

几个踩过坑的实现细节：

- **体验 AI DevSpace**：记账点是任务页「前往 AI DevSpace 实践」按钮自带的埋点请求，进沙箱反而记 0 次、还白烧核时。程序只访问任务页并点一下按钮。
- **Star 类任务**：只认「今天新增的 star」，对已经 Star 过的仓再点是空操作，必须每天挑一个没 Star 过的仓。
- **浏览案例**：前端校验页面可见性与心跳间隔，程序是真把页面在前台打开 20–30 秒，不伪造心跳。
- **云端实践**：强制走体验版（免费、秒级、不耗核时）；选不到体验版就直接失败并告警，不会悄悄切到按核时计费的持久化版。

## 配置

全部走环境变量，敏感值放 `.env`（已在 `.gitignore`，建议 `chmod 600`）。

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `VNC_PASS` | `changeme` | 远程桌面密码 |
| `BOX_PORT` | `8799` | 唯一对外端口（控制台 + VNC 都在这） |
| `VNC_PORT` | `8898` | 容器内 websockify 端口，只绑 `127.0.0.1`，不用对外开放 |
| `PUBLIC_URL` | `http://127.0.0.1:8799` | 控制台对外地址，用于告警文案里的链接 |
| `KEEPALIVE_MIN` | `5` | 保活间隔（分钟） |
| `RUN_AT` | `00:10` | 每日任务启动时间 |
| `DO_DEVSPACE` / `DO_STAR` | `1` | 单项任务开关 |
| `ALERT_KIND` | `json` | `onebot` / `wecom` / `feishu` / `serverchan` / `bark` / `ntfy` / `json` |
| `ALERT_WEBHOOK` | 空 | webhook 地址（除 OneBot 外都走它） |
| `ONEBOT_BASE` / `ONEBOT_TOKEN` / `ONEBOT_TARGET` / `ONEBOT_TYPE` | 空 | OneBot v11 HTTP 推送 |
| `GITCODE_TOKEN` | 空 | GitCode 个人访问令牌（Star 任务需要） |

建议把 GitCode 与 GitHub 账号都绑定到成长中心，Star 与 Issue 类任务才走得顺。

`GITCODE_TOKEN` 不建议写进 compose：

```bash
echo -n '<token>' > data/gitcode_token && chmod 600 data/gitcode_token
```

程序优先读环境变量，其次读这个文件。

## 告警

`notify(kind, text, once_key)`，同类告警**每天只推一次**，不会因为每 5 分钟一次保活而刷屏。

| kind | 触发条件 |
| --- | --- |
| `login` | 登录态失效且自动重登未成功，需要人工进远程桌面登录 |
| `daily` | 日任务跑完仍有未完成项（附剩余项与分值） |
| `star` | Star 记账超时 / 缺令牌 / 接口报错 |
| `practice` | 云端实践选不到体验版或点不到「立即进入」 |

已实测的是 OneBot 通道；`wecom` / `feishu` / `serverchan` / `bark` / `ntfy` / `json` 走通用 webhook 报文，配置项齐全但未逐一实测。

OneBot v11 推送（NapCat / Lagrange / SnowLuma 等实现均可）：

```
POST {ONEBOT_BASE}/send_private_msg    # 群聊用 /send_group_msg
Authorization: Bearer {ONEBOT_TOKEN}
{"user_id": 123456, "message": "……"}
```

注意：面板上对外暴露的端口往往是 WebUI（要面板密码），不是 OneBot 接口；OneBot HTTP 通常是容器内的 `3000`，部分实现默认关闭，且要等机器人登录完成后才开始监听。验收别只看返回码，用 `get_group_msg_history` 一类接口回读确认。

## 稳定性设计

- **会话落盘**：登录成功与每次保活后把 cookie 写入 `data/cookies.json`，重启或重建容器免登录。
- **掉登录判定要连续确认**：单次 401 常常是网关抖动或 cookie 轮换竞态（实测 2026-11-28 11:50 那次，进后台看会话其实好好的）。现在探活会重新导航后重试 3 次，只有连续 3 轮都失败、且自动重登也没成功才推告警；恢复时日志会写「登录态自愈…未做任何登录动作」。
- **三层自愈**：登录态失效 → 先复核会话是否真的没了（有效就跳过），再自动重登（20 分钟节流，整体 150 秒预算）；浏览器或标签页死亡 → 落盘 cookie 后进程退出，交给 `restart: unless-stopped` 拉起；主循环 240 秒无心跳 → 同样自我重启。
- **日任务幂等**：完成日期写 `data/daily_done.txt`，重复触发不会重复跑。
- **单线程约束**：Playwright 同步 API 只能在主线程使用，HTTP 线程只投递队列、绝不碰浏览器对象。
- **状态读写不使用 `page.evaluate`**：切换执行上下文时会永久挂住，改用 Playwright 的 cookie API；页面交互一律 `wait_for_selector` + `locator.click`。

## 目录

```
app/box.py                 主程序：主循环 / 保活 / 日任务 / 控制台 HTTP / 告警
box/entry.sh               容器入口：Xvfb → x11vnc → websockify(noVNC) → python -m app.box
Dockerfile                 基于 playwright noble 镜像，自带 Chromium
docker-compose.yml         host 网络 + data 卷 + 环境变量
tools/grow-helper.user.js  可选：Tampermonkey 脚本（在自己浏览器里用时走这条路）
data/                      运行期数据（cookie / 报告 / 告警 / 日任务标记），不进仓库
```

## FAQ

**控制台显示「需要人工登录」**
打开远程桌面手动登录一次。若自动重登一直失败，通常是站点要求短信 / 扫码 / 滑块，只能人工处理。

**Star 任务一直未完成**
检查 `GITCODE_TOKEN` 是否有效（`GET https://api.gitcode.com/api/v5/repos/{owner}/{repo}` 返回 200）。另外 GitCode 的仓库路径里不能把 `/` 做 URL 编码，编码了会 404。

**云端实践报「选不到体验版」**
体验版名额与时间窗有限，程序按要求硬失败并告警。过一段时间再跑，或在控制台点「立即跑一次」。

**容器重建后要重新登录**
看日志有没有 `已从 cookies.json 恢复 N 个 cookie`；没有就检查 `data/` 是否挂载、是否可写。

**会不会被判成机器人**
浏览器是有头模式、真实 UA、真实交互，节奏也按人的方式。但这毕竟是自动化操作账号，风险自负，见免责声明。

## 免责声明

仅供个人学习与自用。使用即表示你了解：自动化操作第三方平台可能违反其用户协议，账号风险由使用者承担；本项目不提供绕过验证码或风控的能力，也不做批量伪造交互。请勿用于商业用途或代他人刷分。

## 变更

**0.1.1**

- 单端口：`/console` 控制台 + `/vnc.html` 远程桌面同源同端口（8799），VNC 的 WebSocket 也经同一端口反代；容器内 websockify 改为只监听 `127.0.0.1:8898`，不再对外开第二个端口
- 修登录态误报：探活改为「重新导航后连续重试」，401 会带响应体进日志；连续 3 轮失败或重登失败才告警
- 自动重登前先复核会话，仍有效就直接跳过（不再折腾登录页）；重登整体 150 秒预算，避免卡住主循环
- `RUN_AT` 默认值统一为 `00:10`；镜像补上 `tools/` 到 `/app/browser`（用户脚本注入不再报缺失）

**0.1.0**

- 首个版本：容器内有头 Chromium + noVNC、12 项任务自动化、5 分钟保活、每日 00:10 调度
- 米黄色网页控制台（积分 / 任务表 / 告警 / 日志 + 四个操作按钮）
- 告警推送：OneBot / 企业微信 / 飞书 / Server酱 / Bark / ntfy / 通用 JSON
- 登录态落盘、三层自愈、日任务幂等
