# growhelper

华为云开发者成长中心 + 鸿蒙开发实践中心的**每日任务自动完成盒子**。

一个容器跑完全套：有头 Chromium、noVNC 远程桌面、定时任务、网页控制台、告警推送。首次在远程桌面里登录一次，之后每天 `00:10` 自动跑任务、每 5 分钟保活，出问题把告警推到手机。

只对外开**一个端口** `8799`：`/console` 是控制台，`/vnc.html` 是远程桌面，同源同端口。

![控制台](docs/console.png)

---

## 为什么必须跑在容器里

| 约束 | 说明 |
| --- | --- |
| 会话绑客户端 | 登录态 JWT 里带客户端 IP 与设备指纹。从别处搬来的 cookie 约 5 分钟就会被判成「第二个客户端」并掐断。所以登录、保活、跑任务全部在容器内同一个 Chromium 实例里完成，出口 IP 与指纹全程一致（实测连续存活 20 小时以上）。 |
| 不能 headless | `HeadlessChrome` 是明确的风控特征。容器用 Xvfb 提供虚拟显示器，浏览器以**有头模式**运行，再通过 x11vnc + noVNC 让人能远程查看与操作。 |

这也是为什么它不是一个「本地跑的脚本」，而是一个自带浏览器与显示器的容器。

## 快速开始

要求：Docker 20.10+、Linux 主机。容器用 `network_mode: host`（稳定出口 IP，且能直接访问本机的 OneBot 等服务）。

### 方式一：Docker Compose（推荐）

```bash
git clone https://git.enged.top/enged/growhelper.git
cd growhelper

cp .env.example .env        # 至少把 VNC_PASS 改掉
docker compose up -d        # 直接拉取已发布镜像
```

想基于源码自己构建：`docker compose up -d --build`

### 方式二：docker pull + docker run

```bash
docker pull q807738511/growhelper:0.3.3

mkdir -p ~/growhelper/data && cd ~/growhelper

docker run -d --name growhelper \
  --restart unless-stopped \
  --network host \
  --shm-size 1g \
  -e VNC_PASS=changeme \
  -e TZ=Asia/Shanghai \
  -v "$PWD/data:/app/data" \
  q807738511/growhelper:0.3.3
```

镜像标签：`0.3.3` 固定版本，`latest` 跟随最新发布。

## 首次登录（必读流程）

1. 打开 `http://<host>:8799/vnc.html?autoconnect=1&resize=scale`，输入 `VNC_PASS`。
2. 在容器里的浏览器中打开成长中心，输入账号密码登录。
3. 若弹出「二次验证 / 保护账户登录」提示，选择**不保护账户登录**。
4. 控制台状态变成「在线 · <账号>」即完成，之后不再需要人工介入。

登录态会落盘到 `data/cookies.json`，重启或重建容器免登录。

## 访问入口

| 入口 | 地址 |
| --- | --- |
| 控制台 | `http://<host>:8799/console`（`/` 会 302 到这里） |
| 远程桌面 | `http://<host>:8799/vnc.html?autoconnect=1&resize=scale` |

VNC 用的 websockify 只在容器内 `127.0.0.1:8898` 监听，外部一律经 8799 反代（`/vnc.html`、`/app/*` 静态资源、`/websockify` 的 WebSocket 升级请求），不需要再映射第二个端口。

## 控制台

路径 `/console`，米黄色单页，每 15 秒自动刷新，无前端依赖。顶栏固定：左侧 `Growhelper` + 版本号，右侧依次 **概览 / 故障切换 / 日志 / 系统管理**，最右是状态灯与账号（用 `#概览` 这类 hash 可直接进某一页）。

| 页 | 内容 |
| --- | --- |
| 概览 | 4 张 KPI（当前积分 / 任务完成 N/N / 最后保活 / 数据时间）+ 任务表（任务 / 分值 / 周期 / 状态） |
| 故障切换 | 14 项任务逐条列出，「重试」= 只跑这一项（已完成显示为「重跑」，重复跑不重复加分）；「打开页面」= 把该任务页开到容器浏览器里，用远程桌面手动点，页面自己上报 |
| 日志 | 告警 / 报障 + 运行日志，两块各自滚动同屏可见 |
| 系统管理 | 远程桌面、重新登录、立即跑一次；**告警 / 通知推送**配置；模型接入配置 |

`故障切换` 的清单由 `TASK_META` 一张表驱动，平台新增任务只需补一行；`打开页面` 只接受白名单里的 14 个 tag，不接受任意 URL。

HTTP 接口：

```bash
GET  /api/summary      # 状态、积分、任务明细、busy、version
GET  /status           # 精简状态
GET  /api/actions      # 故障切换清单（tag / 标题 / auto|manual / 说明 / 分值 / 周期 / done / src）
POST /task?tag=        # 只跑这一项任务（tag 必须在清单里；长流程在跑时拒绝排队）
POST /open?tag=        # 在容器浏览器里打开该任务的页面，供手动操作
POST /run              # 立即跑一次日任务
POST /aidev            # 只跑 AI 云原生两项（`?force=1` 不校验到账；`?case=p_xxx` 指定案例）
GET  /api/aidev        # 技术选型筛选预览：配置、命中列表、上次选中（控制台不展示这块面板，用 API 或 .env 配）
POST /api/aidev        # 保存筛选（{"tech":["devspace","codearts"],"mode":"all","wait_min":20}）
GET  /api/alert        # 当前告警渠道（Token 只返回 has_token，不回显）
POST /api/alert        # 保存告警配置（{"kind":"onebot","base":…,"target":…,"type":"group","token":…}）
POST /api/alert/test   # 按当前配置真发一条测试消息
POST /relogin          # 重新登录
POST /weekly           # 只跑两项每周任务（Agent 实践中心 Star + Issue）
POST /practice         # 只跑云端实践（体验版建项目，约 3–25 分钟）
POST /star             # 补一次鸿蒙案例 Star 任务
GET  /probe?url=       # 调试：新开一个标签页并 dump iframe（需 BOX_DEBUG=1）
GET  /click?t=&sel=    # 调试：在指定标签页按选择器点一下（需 BOX_DEBUG=1）
POST /alert-test       # 旧版测试告警端点（等同 /api/alert/test，会写一条告警记录）
```

## 覆盖任务

共 14 项，分值取自站点任务定义（官方会不定期加任务，控制台按接口返回的清单动态显示）。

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
| 成长中心 | 体验 AI 云原生实践案例 | 30 | 每日 |
| 成长中心 | 给 AI 云原生开发实践中心提 Issue | 60 | 每周 |

发作品、给指定仓提 Issue 这类需要真实内容的项目，程序不代写，仍要人工做。

几个实现上的取舍：

- **体验 AI DevSpace**：记账点是任务页「前往 AI DevSpace 实践」按钮自带的埋点请求，进沙箱本身不记分、还白烧核时。程序只访问任务页并点一下按钮。
- **Star 类任务**：只认「今天新增的 star」。对已经 Star 过的仓再点是空操作，所以每天挑一个没 Star 过的仓；候选仓用完时按「取消再 Star」处理。
- **浏览案例**：前端校验页面可见性与心跳间隔，程序是真的把页面在前台打开 20–30 秒（`document.visibilityState === 'visible'`），不伪造心跳。
- **体验 AI 云原生实践案例**：案例详情页要在前台停留满 30 秒，再点【开始实践】；按钮的埋点请求本身登记 `interaction_id` 与 `dwell_ms`，所以程序是真的打开页面、真的停留、真的点按钮，不伪造时长。选案例前会先按**技术选型**筛选（见下），只做选型匹配、点进去能继续的那批。
- **点完不能马上换页**：该页的 `practice-starts` 上报是「满 30 秒才发」的延迟请求，排队状态存在案例页自己身上 —— 页面被导航走，排队的上报就被丢掉，一次都不发（这就是「点了也不给分」的真正原因）。所以点击后会**原地等上报真的发出去**（`AIDEV_FLUSH_SEC`，默认 180 秒），日志里能看到 `✅ 记账已上报：practice-starts p_xxx（停留 44.9 秒）`。另外页面给请求挂了 10 秒超时，服务端慢一点那条上报会被 abort —— 程序会拿页面自己算出的同一份 `interaction_id`/`dwell_ms` 原样补发（不是伪造停留），仍不行才重载重试、最后才告警。
- **待记账不算失败**：平台按动作异步记账（`practice-starts` 上报后由后台核算），动作成功但当场查不到积分时，会进「待记账」并在保活里复查 60 分钟，到账记 ✅，超时才告警。
- **技术选型筛选**：案例广场里 60 个案例的「实验说明 · 技术选型」段落写法不一，有的只需点【开始实践】就能记账，有的必须进「AI 开发者空间（体验版）」才能继续。程序按 `AIDEV_TECH` 里声明的选型过滤（默认 `devspace,codearts`，即 `华为云 AI 开发者空间（体验版）` + `华为云码道（CodeArts）代码智能体`），命中「开发者空间」的案例会真的点进体验版空间、等码道 WebUI 起来（`AIDEV_WAIT_MIN` 分钟），不再出现「填了按钮没反应 / 点进去继续不下去」。没有命中就不做，也不会偷偷换选型。
- **给 AI 云原生开发实践中心提 Issue**：该站要求先绑定 GitCode（一次性 OAuth），未绑定时不提也不给分；绑定后每周提交一条 Issue，标题≥3 字、正文≥5 字即计入。
- **云端实践**：强制走体验版（免费、秒级、不耗核时）。选不到体验版就硬失败并告警，**不会**悄悄切到按核时计费的持久化版。

## 配置

全部走环境变量，敏感值放 `.env`（已在 `.gitignore`，建议 `chmod 600`）。

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `VNC_PASS` | `changeme` | 远程桌面密码 |
| `BOX_PORT` | `8799` | 唯一对外端口（控制台 + VNC） |
| `VNC_PORT` | `8898` | 容器内 websockify 端口，只绑 `127.0.0.1`，无需对外开放 |
| `PUBLIC_URL` | `http://127.0.0.1:8799` | 控制台对外地址，用于告警文案里的链接 |
| `KEEPALIVE_MIN` | `5` | 保活间隔（分钟） |
| `RUN_AT` | `00:10` | 每日任务启动时间 |
| `PRACTICE_WAIT_MIN` | `10` | 云端实践等结果的超时（分钟） |
| `SUMMARY_MIN` | `10` | 刷新任务摘要的间隔（分钟） |
| `COOKIE_REFRESH_MIN` | `10` | cookie 滑动续期间隔（分钟），到点把华为/GitCode cookie 的有效期推到 30 天后；下限受 `KEEPALIVE_MIN` 约束 |
| `DO_DEVSPACE` / `DO_STAR` | `1` | 单项任务开关 |
| `BOX_DEBUG` | `0` | 打开 `/eval` 与调试端点 |
| `DO_AIDEV` | `1` | 是否做 AI 云原生实践中心的两项任务 |
| `AIDEV_ISSUE_REPO` | `Lingxi-HandsOn/PracticeHub` | 提 Issue 的目标仓 |
| `AIDEV_TECH` | `devspace,codearts` | 案例技术选型筛选，逗号分隔，可选 `devspace`（AI 开发者空间体验版）/ `codearts`（码道 CodeArts 代码智能体）/ `aishell`（AI Shell） |
| `AIDEV_TECH_MODE` | `all` | `all` 要求全部命中，`any` 命中其一即可，`off` 不筛选 |
| `AIDEV_TECH_DEEP` | `1` | 是否解析「实验说明 · 技术选型」段落（比云服务标签准，结果缓存 7 天） |
| `AIDEV_WAIT_MIN` | `20` | 等体验版空间码道 WebUI 的上限（分钟） |
| `AIDEV_FLUSH_SEC` | `180` | 点【开始实践】后原地等 `practice-starts` 上报的最长秒数（页面是延迟上报，提前换页会丢） |
| `AIDEV_SPACE` | `devstation…/aidevspace?utm_source=aidevbp` | 弹窗被拦时兜底打开的 AI 开发者空间地址 |
| `ALERT_KIND` | `json` | `onebot` / `wecom` / `feishu` / `serverchan` / `bark` / `ntfy` / `json` / `off`（也可在控制台「系统管理」里配） |
| `ALERT_WEBHOOK` | 空 | webhook 地址（除 OneBot 外都走它） |
| `ONEBOT_BASE` / `ONEBOT_TOKEN` / `ONEBOT_TARGET` / `ONEBOT_TYPE` | 空 | OneBot v11 HTTP 推送（也可在控制台「系统管理」里配） |
| `GITCODE_TOKEN` | 空 | GitCode 个人访问令牌（Star / Issue 任务需要） |
| `AI_ENABLED` / `AI_BASE` / `AI_MODEL` / `AI_KEY` | 空 | 可选 LLM 接入（OpenAI 兼容），一般直接在控制台配 |

上面 `ALERT_*` / `ONEBOT_*` / `AI_*` 只是**初始默认值**：在控制台保存过之后，以 `data/alert_config.json`（权限 600）和 `data/ai_config.json`（权限 600）为准，改完立刻生效、不用重启容器。
| `SCREEN` / `TZ` | `:99` / `Asia/Shanghai` | 虚拟显示器号 / 时区 |

`GITCODE_TOKEN` 不建议写进 compose，落文件更安全：

```bash
echo -n '<token>' > data/gitcode_token && chmod 600 data/gitcode_token
```

程序优先读环境变量，其次读这个文件。建议把 GitCode 与 GitHub 账号都绑定到成长中心，Star 与 Issue 类任务才走得顺。

## 告警

**在控制台「系统管理 → 告警 / 通知推送」里配**：选渠道（OneBot / 企业微信 / 飞书 / Server酱 / Bark / ntfy / 通用 Webhook / 不推送），填地址与目标，点「发送测试消息」确认到手机，再点「保存配置」。保存写 `data/alert_config.json`（权限 600），**立刻生效、不用重启**，且优先于环境变量；不配也不影响跑任务，告警只留在「日志」页。

`notify(kind, text, once_key)`，同类告警**每天只推一次**，不会因为每 5 分钟一次保活而刷屏。

| kind | 触发条件 |
| --- | --- |
| `login` | 连续多轮探活都未登录、且自动重登未成功，需要人工进远程桌面登录 |
| `daily` | 日任务跑完仍有未完成项（附剩余项与分值） |
| `star` | Star 记账超时 / 缺令牌 / 接口报错 |
| `practice` | 云端实践选不到体验版或点不到「立即进入」 |

已实测的是 OneBot 通道；`wecom` / `feishu` / `serverchan` / `bark` / `ntfy` / `json` 走通用 webhook 报文，配置项齐全但未逐一实测。

OneBot v11 推送（NapCat / Lagrange / SnowLuma 等实现均可）：

```
POST {ONEBOT_BASE}/send_private_msg     # 群聊用 /send_group_msg
Authorization: Bearer <token>
{"user_id": 123456, "message": "……"}
```

三个容易踩的点：

1. 面板上对外暴露的端口往往是 **WebUI**（要面板密码），不是 OneBot 接口；OneBot HTTP 常在容器内 `3000`。
2. 多数实现的 HTTP 服务**默认关闭**，要在配置里显式启用再重启。
3. 机器人重启后要等它登录完成才开始监听（实测约 5 分钟）；验收别只看返回码，用 `get_group_msg_history` 一类接口回读确认消息真的发出去了。

## AI 接入（可选）

「系统管理」页里有「模型接入」卡片，四个字段：接口地址、模型、API Key、是否启用。

- 只接受 **OpenAI 兼容**的 `/chat/completions`（官方、各类中转、本地 vLLM / Ollama 网关都行）；地址填到 `/v1` 即可，程序自己补 `/chat/completions`。
- 保存后写 `data/ai_config.json`（权限 600），**控制台保存的值优先于环境变量**；API Key 留空表示不修改已保存的 Key。
- 「测试连接」会发一条极短的请求，结果与时间会显示在卡片上。
- 它**只影响 Issue 文案**：启用时把关联案例的标题与简介发给模型，让它写一条具体的改进建议；不启用或调用失败就用内置模板。
- 两项任务的判定（停留 30 秒 / 标题正文长度）与 AI 无关，接不接都能完成；接 AI 只是让 Issue 内容不至于太空泛。

## 稳定性设计

- **会话落盘**：登录成功与每次保活后把 cookie 写入 `data/cookies.json`，重启免登录；快照里 huaweicloud 域名的 cookie 少于 10 个时跳过不写，防止坏快照覆盖好快照。
- **掉登录要连续确认**：单次 401 常是网关抖动或 cookie 轮换竞态。探活会重新导航后重试 3 次，连续失败且自动重登也没成功才推告警；恢复时日志记「登录态自愈…未做任何登录动作」。
- **三层自愈**：登录态失效 → 先复核会话是否真没了（有效就跳过），再自动重登（有节流，整体 150 秒预算）；浏览器或标签页死亡 → 落盘 cookie 后进程退出，交给 `restart: unless-stopped` 拉起；主循环 240 秒无心跳 → 同样自我重启。
- **日任务幂等**：完成日期写 `data/daily_done.txt`，重复触发不会重跑。
- **单线程约束**：Playwright 同步 API 只能在主线程用，HTTP 线程只投递队列、绝不碰浏览器对象。
- **状态读写不用 `page.evaluate`**：切换执行上下文时会永久挂住，改用 Playwright 的 cookie API；页面交互一律 `wait_for_selector` + `locator.click`。

## 目录

```
app/box.py                 主程序：主循环 / 保活 / 日任务 / 控制台 HTTP / 单端口反代 / 告警
box/entry.sh               容器入口：Xvfb → x11vnc → websockify(noVNC) → python -m app.box
Dockerfile                 基于 playwright noble 镜像，自带 Chromium
docker-compose.yml         host 网络 + data 卷 + 环境变量
tools/grow-helper.user.js  可选：Tampermonkey 脚本（在自己浏览器里用时走这条路）
docs/console.png           README 用的控制台截图
data/                      运行期数据（cookie / 报告 / 告警 / 日任务标记），不进仓库
```

## FAQ

**控制台显示「需要人工登录」**
打开远程桌面手动登录一次。若自动重登反复失败，通常是站点要求短信 / 扫码 / 滑块，只能人工处理。

**Star 任务一直未完成**
检查 `GITCODE_TOKEN` 是否有效（`GET https://api.gitcode.com/api/v5/repos/{owner}/{repo}` 返回 200）。另外 GitCode 的仓库路径里不能把 `/` 做 URL 编码，编码了会 404。

**「体验 AI 云原生实践案例」「给 AI 云原生开发实践中心提 Issue」一直未完成**
先看日志有没有 `GitCode 还没绑定到 AI 云原生实践中心`：该站要求一次性 OAuth 绑定，没有绑定则 Issue 提了也不发分。打开远程桌面 → 实践中心首页 → 点「绑定 GitCode」授权一次即可。案例那项若提示「没有找到带【开始实践】的案例」，说明当期没有实操案例，隔天会自动换一个。

**云端实践报「选不到体验版」**
体验版名额与时间窗有限，程序按要求硬失败并告警。过一段时间再跑，或在控制台点「立即跑一次」。

**容器重建后要重新登录**
看日志有没有 `已从 cookies.json 恢复 N 个 cookie`；没有就检查 `data/` 是否挂载、是否可写。

**VNC 打开是黑屏 / 一直断线**
先在容器内确认 `Xvfb :99`、`x11vnc 127.0.0.1:5911`、`websockify 127.0.0.1:8898` 三个进程都在；再确认访问的是 `8799` 而不是 `8898`。

**会不会被判成机器人**
浏览器有头、真实 UA、真实交互，节奏按人的方式。但这毕竟是自动化操作账号，风险自负，见免责声明。

## 免责声明

仅供个人学习与自用。使用即表示你了解：自动化操作第三方平台可能违反其用户协议，账号风险由使用者承担；本项目不提供绕过验证码或风控的能力，也不做批量伪造交互。请勿用于商业用途或代他人刷分。

## 版本与变更

当前版本 `0.3.3`。每个版本改了什么、修的问题是什么原因，见 [CHANGELOG.md](CHANGELOG.md)。

镜像：[`q807738511/growhelper`](https://hub.docker.com/r/q807738511/growhelper) · 源码：[Gitea](https://git.enged.top/enged/growhelper) · 许可证：[MIT](LICENSE)
