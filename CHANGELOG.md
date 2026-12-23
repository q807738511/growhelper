# 变更日志

只记录**影响使用**的变更：新增能力、修掉的问题（带症状与根因）、不兼容改动。日常重构、文案微调不在此列。

- 版本号遵循 `0.x`，`0.1` 阶段接口与行为仍可能调整。
- 镜像标签与本文版本一一对应（`q807738511/growhelper:<version>` 与 `latest` 同 digest）。

---

## [0.4.1] — 2026-12-23

### 修复：平台维护收尾改了接口，概览一度整个显示「汇总失败」

平台 12-20 晚的改版除了下线任务，还顺手改了两处接口，0.4.0 部署后实测撞上：

- **鸿蒙任务接口 404**：`harmonybp.developer.huaweicloud.com/api/growth/tasks` 现在返回 404，
  `refresh_summary()` 原来把成长中心和鸿蒙两边的请求放在同一个 `try`，一边挂了整张表就空，
  概览显示「汇总失败：HTTP 404 …」。现在鸿蒙那半边单独容错：挂了就只显示成长中心的任务，
  `summary.harmony_error` 记原因、`#tmeta` 提示「鸿蒙任务接口不可用（已随平台下线），仅显示成长中心任务」；
  日报里的 `harmony` 字段同样容错为空对象。AuthExpired 仍按原逻辑走「登录态失效」。
- **`/user/info` 不再返回 `domain_name`**：顶栏变成「在线 · 」没名字。`grow_info()` 在缺 `domain_name`
  时退到成长中心页头的 `.my-acct`（账号名），前端在没有用户名时只显示「在线」。

实测（部署后）：`/api/summary` → `points 410`、`tasks` 只剩「每日签到」1 条、`summary.done/total = 1/1`、
`harmony_error` 有值、`user=q807738511`，不再显示汇总失败。

---

## [0.4.0] — 2026-12-23

### 新增：规则切换（每个任务的启用 / 关闭开关）

平台 12-20 晚起下线了除签到外的全部任务，签到也将在 12-25 0 点下线，之后是否恢复未知。
本次为「其他任务重新开放前」的最终版本：控制台 **系统管理 → 规则切换** 里给 13 项任务各加一个
药丸开关，**默认只开「每日签到」，其余 12 项默认关闭**（落 `data/task_switch.json`，0600）。

- **关闭的任务全链路拦住**：`run_daily(scope=daily/weekly)` 逐环节查开关，关闭的直接跳过并记一行
  `⏸ 规则切换已关闭，跳过：…`；周任务/日任务若全部关闭，到点直接记当天/本周已跑完，不起浏览器流程；
  `run_one_task()` 与 `POST /task?tag=` 拒绝已关闭任务；`deferred_check()` 丢弃已关闭任务的补跑。
- **一周期的动作**：`每日浏览一个鸿蒙案例` 与 `每日浏览一个鸿蒙案例（鸿蒙站）`、`Star 一个鸿蒙案例代码仓`
  与 `gitcode-star`、`每周实践一次鸿蒙案例` 与 `cloud-practice` 是同一次动作的两条记录，**任一开启就会执行**。
- **故障切换页**：已关闭的任务显示「已关闭」chip，`重试 / 重跑` 按钮置灰（「打开页面」仍可用，手动点的记账照常）。
- **接口**：`GET /api/rules`（`{items:[{tag,title,points,cycle,mode,hint,enabled}], default_on}`）、
  `POST /api/rules {"tag":"…","enabled":true|false}`（落盘并记日志 `规则切换：<任务> → 开启/关闭`）；
  `/api/actions` 每项多一个 `enabled` 字段。
- **日任务收尾不再误报**：只把「已启用」的任务算进未完成告警，摘要日志改为
  `✅ 已启用的 N 项任务全部完成`，并另记 `规则切换关闭中：N 项`。

---

## [0.3.10] — 2026-12-20

### 修复：维护期停在 `wait_login` 时，公告条与调度快照都拿不到

0.3.9 的公告探测挂在 `keepalive()` 里，而平台维护（接口 502）时主循环会卡在 `wait_login()`
的自愈循环里（FETCH_FAIL 不算掉登录，不重登也不退出），`keepalive()` 根本进不去 ——
结果正是「最该看到维护公告」的时候公告条是空的，`/api/summary` 的 `schedule` 也是 `{}`。

改法：`wait_login()` 每轮先 `refresh_notices()` 并更新 `STATE["schedule"] = sched_state()`；
`main()` 进 `wait_login()` 之前也算一次调度。维护期现在能显示公告、也能看到下次执行时间，
主循环恢复正常后 `keepalive()` 照常刷新。

---

## [0.3.9] — 2026-12-20

### 新增：平台公告探测 + 顶栏滚动公告条

成长中心在维护期会把公告写进前端静态资源（`div.announcement-item / .announcement-rich`），
此时后端接口 `servlet/announcements` 是 502，只看接口会漏。所以 `refresh_notices()` 先读页面 DOM，
再用接口条目补充、去重，最多保留 5 则；`keepalive()` 每轮开头调用（探活失败也能拿到），公告有变化时
写一行 `📢 平台公告：…` 到日志。

控制台在顶栏与概览之间加一条通栏滚动公告（`.ticker`），左侧标签「成长平台公告映射」，正文按
`公告1:[内容]| 公告2:[内容]| …` 拼接、单行跑马灯滚动（时长按字数 16–80 秒自适应，悬停暂停，两端渐隐）；
没有公告时整条隐藏。数据走 `/api/summary` 的 `notices: {at, items, error}`，跟随 15 秒刷新。

### 变更：日任务 / 周任务改为哈希随机时刻执行

保留 `RUN_AT` 环境变量（默认 `00:10`）作为「任务开始运行时刻」，哈希的锚点与窗口边界都由它推导，
不是写死的 00:10:59：

- **锚点** = 当天（周任务为周一）`RUN_AT` 时刻的 `:59` 秒。默认 `RUN_AT=00:10` → `00:10:59`；改成 `06:45` → `06:45:59`。
- **日任务**：每天锚点时刻用 `sha256("daily|<日期>|<SCHED_SEED>")` 在 **锚点+60 秒 ~ 当天 23:51:59**
  里取一个时刻（默认即 **00:11:59–23:51:59**），到点只跑日任务；跑完写 `daily_done.txt`，本日不再跑，
  等次日锚点重算。`RUN_AT` 设得晚于 23:51:59 时窗口收成锚点本身，不越界。
- **周任务**：每周一锚点时刻用 `sha256("weekly|<ISO 周>|<SCHED_SEED>")` 在 **周一锚点+60 秒 ~ 周日 23:51:59**
  里取一个时刻（星期几 + 时分秒一起随机，默认即 **周一 00:11:59–周日 23:51:59**）；跑完写
  `weekly_done.txt`（内容如 `2026-W52`），本周不再跑，等下周一锚点重算。
- 日/周拆开执行：`run_daily(..., scope="all|daily|weekly")`；手动「立即跑一次」仍是 `all`（日+周一次跑完），
  手动重跑单项不受影响。同一天日任务与周任务的随机时刻互不影响，可能落在同一时刻。
- `SCHED_SEED` 是可选盐（默认空），改了就换一套随机序列；`/api/summary` 新增
  `schedule: {daily:{day,anchor,at,done}, weekly:{week,anchor,at,done}, run_at}` 便于核对下次执行时间。

---

## [0.3.8] — 2026-12-14

### 移除：开发者作品展览馆月任务（整条链路下线）

**原因**：平台公告「在开发者作品展览馆中发布作品」任务 **2026-12-25 00:00:00 下线**，之后
发布作品不再发放成长积分；成长计划本身 **2026-12-31 结束**，剩余积分到期作废。这条链路
再也刷不出分，留着只是每天多跑一次 20~40 分钟的 AI Shell 会话，还占体验版核时。

**删掉的东西**（不只是关开关）：

- 任务表项 `publish_work_gallery`（「在开发者作品展览馆中发布作品」+200/月），
  `TASK_META` / `TASK_OPEN` 由 14 项变成 **13 项**；控制台「概览」「故障切换」不再出现这一行。
- 控制台「系统管理 → 运行控制」里的**月任务开关**（手动/自动下拉 + 「立即跑一次」+ 说明行），
  以及对应前端脚本 `renderGallery() / loadGallery()`。
- 后端整块展馆逻辑：`gallery_conf() / gallery_conf_save() / _gallery_get() / gallery_me() /
  gallery_my_works() / _gallery_topic() / _gallery_oauth() / gallery_publish_monthly()`，
  以及只为它服务的 AI Shell 助手 `aishell_input() / aishell_text() / aishell_gate() /
  aishell_resume() / aishell_say() / _aishell_frames()` 和会话恢复状态 `gallery_run.json`。
- 接口与入口：`GET/POST /api/gallery`、`POST /say`、`POST /task?tag=publish_work_gallery` 全部移除
  （现在返回 404）。`/page` 域名白名单顺带收回到 `*.huaweicloud.com` 与 `gitcode.com`，
  不再放行 `atomgit.com`（那是授权排查用的，随链路一起走）。
- 日任务主流程里「月任务环节」那一段调用及其告警（`⚠️ 告警[gallery]`）。

**升级提示**：

- 环境变量 `GALLERY_MODE` / `GALLERY_WAIT_MIN` 已失效，写在新 compose 里不会报错但也没作用。
- 老数据目录里的 `gallery_conf.json`、`gallery_run.json`、`alerts.jsonl` 里的 `gallery` 历史告警
  可以留着（不读），也可以直接删。
- 日任务、周任务、云端实践、AI 云原生案例/Issue、鸿蒙站点任务全部不受影响。

---

## [0.3.7] — 2026-12-14

### 修复：月任务在 AI Shell 「输入框 180 秒超时」，永远发不出去

**症状**：0.3.6 上线后手动点「立即跑一次」，日志稳定停在

```
等 AI Shell 输入框 超时（180 秒）
AI Shell 没起来（https://devstation.developer.huaweicloud.com/aidevspace?target=/aishell...）
⚠️ 告警[gallery]：月任务：AI Shell 打不开，请到远程桌面手动发布
```

**根因**：AI Shell 的真输入框不在 devstation 主文档里，而在它挂的**跨源 iframe**
（`https://5173-<id>.workspace.developer.huaweicloud.com/aishell`）里。实测主文档
`iframe=2 / textarea=0 / contenteditable=0`，iframe 内部 `contenteditable=1`，
左下角写着「Enter 发送｜Shift+Enter 换行」。原实现只在主文档里找 `textarea /
[contenteditable]`，必然超时。

**改法**：`aishell_input() / aishell_text()` 改成跨 frame 找 —— 先取
`workspace.developer.huaweicloud.com` 或 URL 含 `/aishell` 的 frame，找不到再退化成全部
frame；读回话也是把各 frame 的 `body.inner_text` 拼起来（AI 的正文在 iframe 里）。
发送仍是「填字 + Enter」，不改交互习惯。

修完后实测：AI 收到指令 → 写作品 → `git init` 提交 → 起 `:8000` → 装 skill、拿 STS、出封面/
简介/详情包、`check-gates --strict` 全过，到「等你 GitCode 授权」这一步约 7 分钟。

### 新增：体验版空间被释放时自动拉起来

体验版容器 3 小时释放，释放后 devstation 只剩「立即开通 / 重新进入」。之前这种情况同样会
卡到超时；现在 `aishell_gate()` 认这几个门槛词并自动点一下，然后继续等输入框（最多约 5 分钟），
仍失败才告警。

### 修复：授权链接的 `code=` 被 `code_challenge=` 骗到，误报「授权已完成」

授权页本身带 `&code_challenge=…`（PKCE），原判定 `"code=" in url` 于是「刚打开授权页」就被当成
「已回跳授权成功」，程序立刻对 AI 说「授权已完成」，AI 随后去建仓，一路 401。现在只认真正的回跳
参数 `[?&]code=<字母数字>`，并额外认页面正文里的「授权成功 / 已授权 / 登录成功」；**没成功就明说
没成功**，请 AI 重新生成一条链接（短链会过期）。

### 修复：`acs.atomgit.com` 短链不认、atomgit 没有 GitCode 账号 SSO

授权短链形如 `https://acs.atomgit.com/s/<id>`，原正则只认 `gitcode.com/oauth/authorize`，现在一并
认。但容器里打开会先跳 `atomgit.com/login` —— 该站只有「小程序 / 短信 / 密码 / 微信扫码」四种登录，
**没有 GitCode 账号 SSO**（`gitcode.com` 登录态不通用），所以这一步躲不过人工：在远程桌面登录
一次 atomgit.com，cookie 落在 `data/box-profile` 之后，后续每次都能自动点授权。
失败时日志带「授权页停在这：URL ｜ 页面正文前 160 字」，一眼区分「登录墙」和「按钮点错」。

### 修复：gallery 站刚打开时 `auth/me` 先 401，被误判「会话失效」

作品展览馆是独立 SSO，SPA 打开瞬间 `auth/me` 仍 401（跳完授权链才 200），原实现只问一次就放弃，
整个月任务被挡在门口（实测 12:33 那次一行日志就结束了）。现在 8 次轮询（每 5 秒，第 4 次前后
reload 一次）。修完实测 `auth/me` 200、`me/works` 取到 2 个已发布作品。

### 新增：月任务会话恢复（重启/补跑不重来）

`data/gallery_run.json`（0600）记日期、目录、阶段、已用过的授权链接；容器重启或补跑时先
`aishell_resume()` 点回上一轮会话接着做，不让 AI 再从头写一遍（一轮 20–40 分钟）。同时修掉一个
让它永远失败的 bug：遍历 frame 的循环在第一个 frame（主文档，0 项）之后无条件 `break`，根本没
检查到 iframe —— 所以之前每次都打「没找到上一轮会话」。实测日志「已切回会话：Canvas呼吸粒子星座单页实现」。

### 新增：AI 5 分钟没动静就催一次（上限 6 次）

催的话术里带「还卡在等授权就重新生成一条链接」，不会替人乱点按钮；催满 6 次仍不动就照旧告警。

### 现状说明（这条月任务该不该开自动）

- 「在开发者作品展览馆中发布作品」**本月已计过账**：`is_finish=true, completed_times=1`，
  周期 `MONTHLY`、`task_limit=1`，任务期到 `2026-12-31 15:59`。本月再发作品不再给 200 分。
- 平台公告：该任务 **2026-12-25 00:00 下线**，之后发布作品不再发放成长积分；开发者成长计划
  `2026-12-31` 结束，剩余积分届时过期。
- 所以月任务保持默认「手动」，功能留作备用；要验完整发布链路，先按上面那条在远程桌面登录一次
  atomgit.com。

### 调试接口（仅 `BOX_DEBUG=1`）

- `POST /say?t=aishell&text=…`：直接对 AI Shell 说一句话，人工接续卡住的会话。
- `POST /page?name=…&url=…`：白名单放宽到 `*.huaweicloud.com` + `atomgit.com` / `gitcode.com`。
- `POST /frames?t=…&n=6000`：frame 文本长度可调（排查跨域 iframe 必须看长文）。
- 默认 `BOX_DEBUG=0`，以上端点一律不响应。

---

## [0.3.6] — 2026-12-14

### 新增：月任务「在开发者作品展览馆中发布作品」（200 分/月），默认手动

成长中心这条任务在页面上是「自己点【去完成】」，没有可直调的接口：作品展览馆的发布接口
（`/open-api-public/v1/gallery/works`）要 STS 临时凭证（账号 AK/SK + 一次性自委托 `SELF_VERIFY`），
网页侧 `open-web-user` 只有只读接口（发作品那几个路径实测 404）。真实链路只有一条：
作品展览馆 `submit-guide` →「立即生成作品」→ devstation 的 **AI Shell**，在对话里装 skill 并让 AI 把作品发出去。

**做法**：`gallery_publish_monthly()` 走这条对话链路 —— 在 AI Shell 里下一条「单文件 HTML+CSS+JS、
两分钟内能做出来」的生成指令（题目由控制台配的 AI 出，没配就用内置模板，并避开自己已有作品名以防重复检测），
识别到 `localhost:8000` / `README` / `git init` 这类产出信号后自动发装 skill 命令
（`npx skills add … --skill huawei-cloud-publish-work-to-gallery`）和发布指令，遇到 AI 给出的
GitCode 授权链接就自己开新标签页点授权再回话，遇到「请回复序号」自动回 `1`，最后按
`发布成功 / 已发布至` 判定，并回查成长中心任务状态确认到账。

**默认不动手**：`data/gallery_conf.json` 的 `mode` 默认 `manual`，日任务跑到这一步只写一行日志跳过。
控制台「系统管理 → 运行控制」新增**月任务**一行：下拉 `手动（默认）/ 自动` + 「立即跑一次」
（不受开关限制，点一下强制跑一轮）。配置走 `GET/POST /api/gallery`，保存即生效、重启从文件恢复。

### 修复：AI 云原生案例日任务跨周后连续报未完成

**现象**：12-14（周一）的日任务跑完后仍报「体验AI云原生实践案例」未完成；手动点「重试」也是同样结果。
日志里两个不同的失败交替出现：

```
09:27:37 点【开始实践】没开出新标签页：Timeout 25000ms exceeded while waiting for event "page"
09:31:09 补发第 1/2/3 次失败：HTTP 401 {"code":"UNAUTHORIZED","message":"Authentication required"}
09:35:15 补发 3 次全部 HTTP 504 Gateway Time-out
09:40:15 打不开案例详情（按钮没出现）：Page.wait_for_selector: Timeout 40000ms exceeded
```

**根因一：实践中心后端在整段抖动，旧代码一次失败就放弃。** 同一时刻横向比对：鸿蒙实践中心 `200/0.29s`、
hands-on-agent `200/0.68s`、作品展览馆 `200/0.30s`、devstation `200/0.48s`，只有
`aidevbp.developer.huaweicloud.com` 一片 `504`（`GET /api/v1/practices`、`/growth/gitcode/tasks`、
`/binding/status`、`POST /auth/huawei/eui-session` 全 504，`/facets` 却能 200/17s）。**不是 cookie、
不是登录态**（裸 curl 无 cookie 同样 504）。换个出口 IP 打同一 URL 仍是 200/504 交替 → 服务端过载。
旧 `aidev_call()` 只试一次，撞上就整项判死。

**根因二：补发请求不带 Bearer。** `practice-starts` 是靠 `Authorization: Bearer <practicehub.access_token>`
认证的，而这个 token 由 `POST /api/v1/auth/huawei/eui-session` 现取现存 `localStorage`。
它一旦缺失（后端 504 时根本签不出来，实测 `toklen: 0`），页面自己的上报会被静默跳过，补发也跟着 `401`。

**改法**：

- `aidev_call()` 加 `AIDEV_RETRY = (0, 502, 503, 504)` 与 3 次重试（退避 3/6/9 秒），`aidev_json()` 透传次数。
- `aidev_token()` 三级取用：`localStorage` → 落盘 `data/aidev_token.json`（20 小时 TTL，0600）→
  `eui-session` 现签（4 次重试）。拿到就回写 `localStorage`、落盘、写日志；签不出来就用盘上的旧 token。
- `_ps_resend()` 新增 `token` 形参，真正带上 `Authorization: Bearer`；撞 401/403 且本轮还没刷过 token，
  就 `aidev_token(force=True)` 换新立刻重发一次，不再连撞三次 401。
- 案例详情等待改成两轮：第一轮 40 秒 → `page.reload()` → 第二轮 90 秒。两轮都不行不再直接判失败，
  转进补跑队列。
### 修复：容器重启后浏览器起不来（`Missing X server or $DISPLAY`）

`entry.sh` 重启时 `/tmp` 里还留着上一次的 `/tmp/.X99-lock` 与 `/tmp/.X11-unix/X99`：轻则 Xvfb 直接拒绝启动，
重则下面「等 X socket 出现」的循环被老 socket 立刻放行，Chromium 抢在 X 前面启动 → `TargetClosedError:
BrowserType.launch_persistent_context` + 日志里 `Missing X server or $DISPLAY`，容器退出后反复重启失败。
（watchdog 触发自愈重启的路径上正好会撞到。）改法：启动前先清 stale lock/socket，等 `.X11-unix/X99`
变成**socket** 再继续，并校验 `pgrep -x Xvfb`；第一轮没起来就清一次重试，仍失败才带 Xvfb 日志退出。

- 新增 `defer_action(tag, title, minutes, fn, tries)` / `deferred_check()`：动作类失败（区别于「等记账」）
  到点自动重跑，未到账按 `tries` 递减再排 20 分钟，最后一次才推「今天这 N 分可能不到账」的告警。
  日任务跑完后主循环每轮带一次 `deferred_check()`，所以中途抖过去的案例当天还能自己补回来。

## [0.3.5] — 2026-12-08

### 修复：两项「Agent 开发实践中心」周任务连续两周不记账

**现象**：周任务里 `每周 Star 一个 Agent 开发实践中心代码仓`（50 分）与 `每周给 Agent 开发实践中心代码仓提 Issue`（60 分）从 12-07 起每天报未完成。日志里 Star 那一步显示 `已 Star agent-best-practices/xxx（star_count=…），等平台核对`，12 分钟后又变成 `没到账（平台核对有延迟）` —— 星标动作是真的成功了，看起来像平台慢，其实是两个独立故障。

**根因一（Star）**：平台是按「当前绑定的 GitCode 账号」去核对星标的。`GET https://hands-on-agent.developer.huaweicloud.com/api/binding/status` 实测回 `{"binding":null,"bound":false}` —— **绑定被平台侧静默解除了**（页面 `visibilitychange` 会在后台强制复核，GitCode 授权一旦被判失效就自动解绑）。绑定没了，星标再正确也没有账号可核对，所以永远不到账。重新走一次 OAuth 授权后，同一个任务在 1 分钟内就变成 `is_finish=true`、50 分立刻到账。

**根因二（Issue）**：`gitcode()` 的签名是 `gitcode(path, method="GET")`，而提 Issue 的调用是 `gitcode("/repos/<repo>/issues", "POST", {"title":…, "body":…})` —— 三个位置参数，每次都抛 `TypeError: gitcode() takes from 1 to 2 positional arguments but 3 were given`，被 `weekly_agent_tasks()` 的 `except` 吞成一行「每周 Issue 异常」。**这条任务从写出来那天起就没真正执行过一次**，与绑定无关。

**改法**：

- `gitcode(path, method="GET", body=None)`：带 body 时按 JSON 提交并补 `Content-Type`，超时 20 → 25 秒。
- 新增 `hoa_page()` / `hoa_json()` / `hoa_binding()` / `hoa_hw_user()`：在 hands-on-agent 站点内查绑定状态与华为账号信息。
- 新增 `agent_bind_gitcode()`：绑定缺失就**自动重绑** —— 取 `hw_account_name` + `hw_domain_id` 拼出 `/oauth/gitcode/authorize?...`，在容器浏览器里打开，命中 `Authorize` / `同意授权` 就点，绑成功后写日志 `✅ GitCode 已绑定：qq_xxx（时间）`。GitCode 网页登录态本身失效时**不猜密码**，直接报 `需要人工在远程桌面登录 gitcode.com`。
- 两项周任务开头都先 `agent_bind_gitcode()`；失败就推一条告警并退出，不再假装「平台延迟」。
- Star / Issue 完成后如果仍不到账，会再查一次绑定：若绑定又掉了，日志明确写「动作已成功，但绑定掉了，下次跑会自动重绑」，不再误导。
- 新增排查接口 `POST /bind[?force=1]`：直接返回 `{ok, msg, bound, gitcode_username, bound_at}`，`force=1` 强制重绑一次。

### 修复：日任务「体验AI云原生实践案例」遇到瞬时网络错误直接判死

**现象**：12-08 00:11 日志 `打不开案例详情：Page.goto: net::ERR_NETWORK_CHANGED at https://aidevbp.developer.huaweicloud.com/practices`，30 分白丢。`ERR_NETWORK_CHANGED` 是出口链路切换（容器 host 网络 + 代理重连）打出来的瞬时错误，同一秒重试就能过。

**改法**：新增 `goto_retry()`，只对瞬时网络错误（`ERR_NETWORK_CHANGED` / `ERR_NET_*` / `ERR_CONNECTION_*` / `ERR_HTTP2_*` / `ERR_TIMED_OUT` 等）重试 3 次、间隔 6 秒；其它错误（含页面被关）不重试、直接抛。案例详情页改用 `goto_retry()`，失败后进「待确认复查」队列。

### 修复：watchdog 触发时自身报错、且不告诉你在哪一步卡住

**现象**：`04:49:12 主循环已 252 秒无进展 → 退出进程` 紧跟一行 `cookie 落盘失败：Cannot switch to a different thread`。

**根因**：watchdog 跑在独立线程里，却调用了 `dump_cookies(_CTX)` —— Playwright 同步 API 不允许跨线程，greenlet 直接抛错。cookie 本来每 5 分钟落盘一次，这一步既没意义又刷错误日志。

**改法**：watchdog 不再碰 Playwright，直接 `os._exit(1)`；新增 `mark(step)`，保活各阶段（探活 / 任务列表 / 鸿蒙任务 / 汇总面板 / cookie 续期 / cookie 落盘 / 待确认复查）与长流程都打点，卡死时日志变成 `主循环已 N 秒无进展（卡在：cookie 落盘）`，下次能直接定位。

### 变更：探活日志不再每失败一次就报「掉登录」

`probe_alive()` 原来每次瞬时 401 都打一行 `探活 1/3 仍未登录`，日志看着像天天掉线，其实下一轮就恢复了（实测 04:55、06:55、08:56 那几次都是这种）。现在只在**全部尝试都失败**时打一行 `探活 3 次均失败：…`，真正的掉登录仍照旧进入自愈流程。

## [0.3.4] — 2026-12-05

### 新增：控制台改成顶栏 + 四页，加「故障切换」和「系统管理」

**现象**：控制台还是「顶部一排按钮 + 一大张表」的样式。任务失败时唯一能做的动作是「立即跑一次」整轮重跑 —— 长流程要等十几分钟，改一个配置（比如换告警群号）还得ssh进去改 `.env` 再重建容器。

**改法**：

- **布局**：侧栏去掉，改吸顶顶栏 —— 左侧 `Growhelper` + 版本号，向右依次 **概览 / 故障切换 / 日志 / 系统管理**，最右是状态灯与账号。顶栏内层与主内容同宽同内边距（`max-width:1080px`），品牌左边缘和卡片左边缘对齐。
- **概览**：任务表去掉「来源」列，只留 任务 / 分值 / 周期 / 状态；「今日完成」改「任务完成」（表里混了 DAILY / WEEKLY / MONTHLY / LIMIT，写「今日」口径不对）。
- **故障切换**（新）：14 项任务逐条列出，按「成长中心 11 项 / 鸿蒙实践 3 项」分组。每行两个动作 ——「重试」只跑这一项（`POST /task?tag=`），已完成显示「重跑」（重复跑不会重复加分）；「打开页面」把该任务页开到容器浏览器（`POST /open?tag=`），配远程桌面手动点，页面自己会上报。`Star Grape`、`发布作品` 平台没有接口路径，只给「打开页面」并标「手动」—— 不伪造自动完成。
- **日志**：告警 / 报障与运行日志从首页搬进来，两块各自独立滚动，同屏可见。
- **系统管理**（新）：远程桌面、重新登录、立即跑一次三个按钮从顶栏收进来；模型接入整块搬进来。

### 新增：控制台里配告警 / 通知推送

**背景**：以前只能改 `.env` 里的 `ALERT_KIND` / `ONEBOT_*` / `ALERT_WEBHOOK` 再重启，控制台没有配置入口。

- 「系统管理」新增「告警 / 通知推送」：渠道（OneBot / 企业微信 / 飞书 / Server酱 / Bark / ntfy / 通用 Webhook / 不推送）、接口地址、Access Token、目标 + 群/私聊、Webhook。选 OneBot 只显示 OneBot 字段，选 webhook 类只显示 Webhook 字段，选「不推送」两个都藏起来。
- 保存落 `data/alert_config.json`（权限 600），**立刻生效、不用重启**，且**覆盖环境变量**；`ALERT_*` / `ONEBOT_*` 退化成初始默认值。
- 「发送测试消息」按当前已保存配置真发一条（`POST /api/alert/test`），配不全直接回 `还没配全`，不假装成功。
- Token 只回 `has_token`，不回显；输入框留空表示不改，`clear_token=1` 才清空。
- 新增接口：`GET /api/alert`、`POST /api/alert`、`POST /api/alert/test`。
- 顺手把推送逻辑抽成 `alert_push()`：`notify()`（写 `alerts.jsonl` + 推）和「测试推送」（只推不写）共用同一条链路。

### 变更：页面与代码分离

控制台 HTML 从 `box.py` 内联字符串抽成 `app/console.html`，启动时读；读取失败兜底一段说明页 —— 镜像漏拷也不至于整个进程起不来。页面从 8.2KB 涨到 22KB，内联进 Python 后既没法 lint，diff 也全是噪音。

### 文档：README 重写 + 开源前凭据清洗

- README 整篇重写：定位、两条硬约束（会话绑客户端 / 不能 headless）、两种安装方式、首次登录五步、两个入口、告警 kind 表、OneBot 配置、FAQ、免责声明。
- 新增「数据目录与安全」段：列出 `data/` 下四类凭据文件，说明镜像内 `/app/data` 为空、仓库与文档内不含账号与令牌。
- `.gitignore` 显式列出 `alert_config.json` / `ai_config.json` / `cookies.json` / `gitcode_token`，防止有人把配置拷到仓库根目录后误提交。
- 变更日志里的账号名替换为 `<账号>`；全仓与 git 历史重扫，无令牌、内网 IP、QQ 号残留。
- 安装方式一改为自包含 compose（不再 `git clone`）：一个 `docker-compose.yml` + `docker compose up -d` 即可，只需改 `VNC_PASS`。告警与模型接入直接在控制台配，写进 `data/*.json`，重建容器自动恢复。
- 仓库里的 `docker-compose.yml` 换成同一份精简版（只有 `BOX_PORT` / `VNC_PASS`）；原来那份全量 env + `build:` 的保留为 `docker-compose.build.yml`，供自建镜像使用。

## [0.3.3] — 2026-12-05

### 修复：`体验AI云原生实践案例` 点了「开始实践」却不到账

**现象**：0.3.2 上线后仍然每天报「日任务跑完，仍未完成：体验AI云原生实践案例（30 分）」。日志里是 `点【开始实践】没开出新标签页：Timeout 25000ms exceeded while waiting for event "page"`，随后直接判失败、马上去跑下一项任务。

**根因**（把案例页的打包代码翻出来才看清楚的）：2 个独立的坑，叠在一起就是「点了也不给分」。

1. **记账是「延迟上报」。** 案例页用 `de(interaction_id, practice_id)` 记账：停留时长 < 30 秒就不立刻发请求，而是排一个 `setTimeout` 到满 30 秒再发 `POST /api/v1/analytics/practice-starts`。而这个排队表活在**案例页自己的组件里** —— 只要页面被导航走（组件卸载），排队的上报被 `clear()` 丢掉，一次都不发。旧流程点完按钮就立刻切去跑「提 Issue」等下一项，正好把这条上报掐掉。
2. **入口失败被当成整体失败。** 案例页的「开始实践」在需要开发者空间的案例上是 `window.open(devstation…)`，被弹窗拦截或点了没反应时旧代码 `return False`，连「查一下积分、稍后再对账」都不做 —— 但其实点击那一刻记账已经排上了。

**修法**：

- 新增 `_ps_arm()` / `_ps_read()` / `_ps_wait()`：在案例页里挂一个只读观测钩子，记录页面自己发的 `practice-starts` 请求与状态码；点击后**原地等上报真的发出去**（`AIDEV_FLUSH_SEC`，默认 180 秒），不再马上换页。日志会打 `✅ 记账已上报：practice-starts p_xxx（停留 44.9 秒）`。
- 停留时长从 32 秒提到 40 秒，保证点击那一刻已经满足 `dwell_ms >= 30000`，走立即上报分支。
- **上报本身会失败**：页面用的是 `AbortSignal.timeout(10000)`，服务端慢一点就直接 abort（实测同一条 `practice-starts` 一次 200、一次 rejected）。现在抓到的载荷（`interaction_id` / `dwell_ms` 都是页面自己算的）原样补发，最多 3 次；补发是重发页面那条记录，不伪造停留。
- 等不到上报时重载案例页重试一次（骨架屏/弹层吞点击的情况）；仍没有才告警。
- `_case_devspace()` 拿不到新标签页时不再直接判失败：自己开一页 `devstation…/aidevspace?utm_source=aidevbp` 兜底进环境；记账是否上报与「环境是否起来」分开判定。
- 新增 `AIDEV_FLUSH_SEC`（默认 180）。

**实测（12-05）**：手动点 `p_62ca17c8` 的 `.start-button` → `practice-starts` 返回 200、`dwell_ms=44909`；约 2 分钟后成长中心 `体验AI云原生实践案例` 变 `is_finish=true / completed_times=1`，积分 160 → 190（+30）。

### 变更：控制台不再展示「AI 案例技术选型筛选」卡片

按需求把这块面板从 WebUI 移除了（页面更干净）。筛选能力没有删：`AIDEV_TECH` / `AIDEV_TECH_MODE` / `AIDEV_WAIT_MIN` 环境变量、`GET|POST /api/aidev`、`POST /aidev?list=1`、`POST /aidev?force=1&case=p_xxx` 都还在，用 curl 或 .env 配置即可。

## [0.3.2] — 2026-12-04

### 新增：AI 云原生案例按「技术选型」筛选

**现象**：`体验 AI 云原生实践案例`（30 分/天）在部分案例上做不下去 —— 案例页点了【开始实践】没有任何反应，或者弹不出可操作的环境，只能人工介入。

**根因**：案例广场的 60 个案例不是同一套流程。看接口字段就能分开：

| 字段 | 值 | 含义 |
| --- | --- | --- |
| `start_button_enabled` | true（39 个） | 案例页只有 `button.start-button`，点一下即记账 |
| `devspace_button_enabled` | true（18 个） | 案例页只有 `button.devspace-button`，点了是**新开标签页**进 `devstation.developer.huaweicloud.com/aidevspace`，要等体验版容器开机的码道 WebUI |

旧代码只挑 `start_button_enabled` 的案例，且只认 `.start-button`。一旦命中以开发者空间为主的案例，`.start-button` 永远等不到，`wait_for_selector` 40 秒超时后判失败 —— 表现就是「点进去继续不下去」。这也是为什么之前偶发失败、重跑又好了。

**修法**：

1. 新增选型解析 `_aidev_techs()`：先扫 `cloud_services` / `tags` / `title+description`，再（默认开启）解析「实验说明」里 `## 技术选型` 段落的原文 —— 平台自己的判断依据是这段文字，云服务标签只是概括，命名也不统一（`AI 开发者空间` / `AI DevSpace` / `华为云AI开发者空间` / `华为云AI开发者空间（AI DevSpace）` 混用）。解析结果缓存 7 天（`data/aidev_techs.json`）。
2. 新增筛选 `AIDEV_TECH`（默认 `devspace,codearts`，对应 `华为云 AI 开发者空间（体验版）` 与 `华为云码道（CodeArts）代码智能体`）+ `AIDEV_TECH_MODE`（`all`/`any`/`off`）。选不出命中项时**不做也不换选型**，推一条告警。
3. 命中「开发者空间」的案例走新流程 `_case_devspace()`：停留 30 秒 → `expect_page` 抓新标签页 → 点「同意 / 确定 / 我已知晓 / 立即体验」→ 轮询 `workspace.developer.huaweicloud.com` / `codearts` frame 直到有正文（`AIDEV_WAIT_MIN`，默认 20 分钟），等待期间每 5 分钟保活一次。
4. 只需要点按钮的案例仍走 `_case_start()`，选择器补 `devspace-button` 兜底与 `disabled` 判断。
5. 案例轮换：`data/aidev_case.json` 记最近 7 次用过的案例，同一案例短期内不重复；`devspace` 案例优先级更高（正是「选型不匹配就做不下去」的那批）。
6. 新增 `GET/POST /api/aidev`（选型预览 / 保存筛选）、`POST /aidev?list=1`（只分类不做任务）、`POST /aidev?force=1&case=p_xxx`（强制/指定案例）、`GET /probe?url=` 与 `GET /click?t=&sel=`（调试取证）；控制台新增「AI 案例技术选型筛选」卡片，可勾选选型、改匹配方式与等待上限，并列出每个案例的选型与跳过原因。
7. **「待记账」机制（修告警噪音）**：12-02 / 12-03 / 12-04 的日报都有「日任务跑完，仍未完成：体验AI云原生实践案例」，但任务当天晚些时候自己变成了已完成 —— 平台是按动作异步记账，`practice-starts` 上报后要等后台核算，日任务跑完那一刻查不到不等于失败。现在动作成功但 4 分钟内没查到积分时，记入 `PENDING` 并在保活里复查 60 分钟：到账就记一行 ✅（含耗时），超时仍未到账才告警；日任务汇总不再把它算进「仍未完成」，控制台任务表显示「待记账」。

## [0.3.1] — 2026-12-01

### 症状

云端实践一直停在「WebUI 就绪」这一步（旧版日志是 `脚本流程：workspace`），等 10 分钟超时，连带 `每周实践一次鸿蒙案例`(100) 一起丢。

### 根因（逐个排除后剩下的三个）

1. **临时凭据弹窗没人点。** 点「立即进入」后 devstation 会弹「同意」确认，旧版靠注入脚本连点；0.2.9 把流程收回到 Python 后没人点，工作台就不加载 → WebUI iframe 永远不出现。
2. **等 iframe 的时间不够。** 体验版容器是**每次进入都新建**的，实测开机 + 装 WebUI 从 20 秒到 20 分钟不等；旧逻辑 3 分钟就放弃。
3. **等待期间没有保活。** 这段最长 25 分钟，主循环被占住，保活停摆，会话容易被判空闲。

### 修法

- `_ws_frame()` 等待期间每次循环点一遍「同意 / 确定 / 我已知晓」，并每 5 分钟调一次 `keepalive()`。
- 等 iframe 上限提到 25 分钟（`PRACTICE_FRAME_MIN`），就绪条件放宽成「frame 里有『新建项目』或『项目管理』」，不再要求 URL 里必须有 `/project`。
- `practice_create_project()` 按实测 DOM 填三个框：`input[placeholder='请输入项目名称']`、`input[placeholder^='如 my-app']`（本地工作目录）、`input[placeholder^='https://gitcode.com']`（Git 仓库地址 HTTPS），再点「创建」，并回读列表确认项目出现。
- 案例仓按周轮换（`data/practice.json` 记用过的仓），因为同一案例 30 天内重复实践不给分。

### 验证（2026-12-01 13:06）

```
13:06:11 已点击「立即进入」
13:06:31 WebUI 就绪：https://18000-….workspace.developer.huaweicloud.com/project
13:06:31 已点「新建项目」
13:06:33 表单：请输入项目名称=True 如 my-app=True https://gitc=True
13:06:34 已点「创建」
13:06:39 项目已出现在列表
13:06:39 ✅ 云端实践 100 分已完成（案例仓 harmony-practice-center/word-check-in）
```

之后积分 1480 → 1580，成长中心 13/14 完成，只剩 `在开发者作品展览馆中发布作品`（MONTHLY，需要真发一个作品，属人工项）。

## [0.2.7] — 2026-12-01

### 症状

- 三项周任务一直不动：`每周Star一个Agent开发实践中心代码仓`(50)、`每周给Agent开发实践中心代码仓提 Issue`(60)、`每周实践一次鸿蒙案例`(100)。
- 掉登录后自动重登「填好了账号密码却从不点登录」，看起来像没触发。
- 云端实践每次卡在 `脚本流程：workspace`，10 分钟超时后连带丢掉「每周实践一次鸿蒙案例」。

### 根因

1. **前两项周任务根本没有代码路径。** 它们属于另一个站点 `hands-on-agent.developer.huaweicloud.com`（AI Agent 开发实践中心），任务定义里 `url` 就写着那个站；`run_daily()` 里只有 aidevbp 的两项，所以永远不可能自动完成。真实动作是「去 GitCode 的 `agent-best-practices` 组 star 一个仓 / 提一个 Issue」，平台服务端异步核对（实测 star 后约 5 分钟到账、issue 约 10 分钟）。
2. **登录按钮不是 `<button>`。** 真实 DOM：`div.hwid-login-btn-wrap > div.hwid-btn.hwid-btn-primary > span「登录」`；旧代码只找 `button:has-text('登录')`，一个都匹配不到，于是填完密码就停在原地。
3. **登录成功的判定太急。** 日志实测：登录页已经回跳到成长中心，紧接着的 `grow_info()` 仍返回 401，20 秒后才正常 —— 业务域会话有传播延迟，旧代码一次 401 就判失败并告警。
4. **云端实践靠注入脚本在页面里 `setTimeout` 等 WebUI。** 鸿蒙实践中心 WebUI 是跨域 iframe（`18000-xxx.workspace.developer.huaweicloud.com/project`），脚本只等 30 秒就放弃，之后流程状态永远停在 `workspace`。

### 修法

- 新增 `agent_star_weekly()` / `agent_issue_weekly()`：走 GitCode API 在 `agent-best-practices` 组里 star 未 star 过的仓、提一条真实建议 Issue（标题≥3字、正文≥5字），然后轮询成长中心任务状态等平台核对（star 12 分钟、issue 15 分钟）。1 小时内不重复提 Issue，避免刷贴。日任务里自动执行，也可 `POST /weekly` 手动触发。
- 登录按钮改为依次尝试 `div.hwid-btn-primary` → `.hwid-login-btn-wrap` → `button`，全落空才报「找不到登录按钮」。
- 登录成功后 `grow_info()` 重试 6 轮（间隔 5 秒）再判失败，并把「重登结束页 URL + 文本」打进日志。
- 云端实践改成 Python 侧直接操作 iframe：`_ws_frame()` 轮询等 WebUI 就绪（3 分钟），再在 frame 里点「新建项目」、填名称/目录/案例仓、点「创建」。案例仓按周轮换（同一案例 30 天内不给分），记录在 `data/practice.json`。
- 新增调试端点 `POST /practice`（重跑云端实践）、`POST /frames?t=show&click=新建项目`（dump iframe 树与文本，`BOX_DEBUG=1` 才开）。

### 验证

- `star_practice_repo`：真实 star `agent-best-practices/Usage-of-DeepSeek-Harness-Plugins`（194→195），约 5 分钟后任务 `is_finish=true`，+50 分。
- `issue_feedback_practice_repo`：真实提 [issues/140](https://gitcode.com/agent-best-practices/pptx-optimizer/issues/140)，约 10 分钟后 `is_finish=true`，+60 分；积分 1370 → 1480。
- `POST /weekly` 复跑：两条都输出「本周已完成，跳过」。
- 重登：`11:02` 填写成功（账号 11 位、密码 10 位）→ 点 `div.hwid-btn-primary` → 回跳成长中心 → `登录态有效 1480 分`。

## [0.2.4] — 2026-11-30

### 症状

- 保存过密码，掉登录后自动重登却永远说「密码库没自动填充」，只能人工去 noVNC 里点一次。
- 掉登录的原因只能靠猜：日志里既没有 cookie 罐的变化，也没有会话绑定 IP 的对比。

### 根因

1. **Chromium 在容器里把密码库判成「不可用」。** 容器没有 gnome-keyring / kwallet，Chromium 默认的 auto 模式会去连 DBus，失败后就不再用已保存的密码。实测 `Login Data` 里那条记录用 Linux basic 模式的固定 key（`peanuts` / `saltysalt`，AES-128-CBC）能直接解出 10 字符明文——**密码本身没问题，是浏览器没用这个库**。
2. **自动填充有时只弹下拉、不直接写值。** 聚焦后 Chrome 弹出「已保存的账号」气泡，程序只轮询 `input_value()`，拿到空就放弃，于是判成失败。
3. **选择器挑到隐藏的旧表单。** 登录页同时有隐藏的 `input[name=username]` / `input[name=hidePass]` 和真正渲染的 `input[name=userAccount]` / `input[type=password]`；`.first` 取到隐藏那个，`click` 一直 hit-test 超时、`input_value` 恒为空，于是每轮都判成「密码库没填充」。
4. **续期间隔 30 分钟太松。** 实际下限是 `KEEPALIVE_MIN`（5 分钟）才会检查，最坏情况下 cookie 有 30 分钟窗口没被推到未来。
5. **没有留证据。** 掉登录到底是「cookie 到点消失」还是「服务端把会话踢了」（换 IP / 别处登录），日志里看不出来。

### 修法

- 启动参数加 `--password-store=basic`，让 Chromium 用固定 key 读同一个库（与保存时一致）。
- `_auth_input()` 只取**可见**元素，并优先 `input[name="userAccount"]`；触发填充改用 `locator.focus()`（有浮层时 `click` 会超时，`focus` 一样能触发密码库）。
- 账号框为空且弹出下拉时，按 `↓` + `Enter` 选中密码库条目再复查；账号已预填时不再按 Enter（否则会把空密码表单直接提交）。**密码始终由 Chrome 写入，程序不代为输入。**
- `COOKIE_REFRESH_MIN` 默认 30 → 10 分钟（下限仍是保活的 5 分钟）。
- 新增 `cookie_watch()`：huaweicloud cookie 数量或关键项（`SSOJTC` / `SSOTGC` / `hmp_sid` / `vk`）变化时记一条 `cookie 罐变化：…`。
- 新增掉登录取证：首次探活 401 时打印 `SSO 绑定 IP`（解 `SSOJTC` 里的 `cip`）与当前出口 IP，并直接标注是否 IP 变更。

### 验证

- 隔离容器（profile 副本 + 删掉 `SSOJTC`/`SSOTGC`，模拟 SSO 已死）打开登录页：`focus()` 账号框后**自动填进 11 位手机号**，证明 `--password-store=basic` 后密码库可用；密码框 Chromium 不自动填（安全设计），只能人工点一次条目或靠 SSO 回跳。
- `Login Data` 解密：`v10` 密文 → `peanuts` 密钥 → 10 字符明文（可解）。
- `POST /relogin?force=1`：16 秒完成，SSO ticket 直通回跳，`✅ 自动重新登录成功：1260 分`，无假告警。
- 续期递归实测（临时把 `KEEPALIVE_MIN`/`COOKIE_REFRESH_MIN` 都设 1）：`09:01:44 / 09:02:45 / 09:03:46 / 09:04:47` 每分钟一条 `cookie 滑动续期：125 个`。
- 启动：`登录态有效 1260 分` → `cookie 滑动续期：125 个` → `保活 OK 1260 分`。

## [0.2.3] — 2026-11-30

### 修复

- **会话「死」在浏览器侧：cookie 到点消失，重启注入同一批 cookie 立刻恢复。**
  - 证据：11-29 12:26 起 API 一直回 `401 {"code":10001,"message":"未登录或登录已过期"}`；12:26 前最后一次保活正常。0.2.2 重启容器后，用**同一份** `cookies.json` 注入，08:23:43 立刻 `登录态有效 <账号> / 1090 分` 并跑完当天任务。服务端会话没死，是浏览器 cookie 罐里那条到点了。
  - 根因：续期（`expires = now + 30 天`）只在 `restore_cookies()` 启动时做一次；运行中浏览器按自己的 `expires` 把 cookie 丢掉，之后每一轮探活都是 401。
  - 修法：新增 `refresh_cookies()` 与 `COOKIE_REFRESH_MIN`（默认 30 分钟）。保活成功后，若到点就把当前 cookie 罐里华为/GitCode 的 cookie **原值重写一遍**、`expires` 推到 30 天后。只延长有效期，不改值，不动服务端会话。

### 说明

- 这样「保活」才真的保住：探活（5 分钟）负责发现掉登录，滑动续期（30 分钟）负责不让它掉。两者都在 `keepalive()` 里，日志分别打 `保活 OK …` 与 `cookie 滑动续期：N 个`。
- **自动重登的第一顺位不是密码，而是 SSO ticket。** 实测：SSO 会话还活着时，打开登录页会被直接换成 `grow…?ticket=ST-…` 回跳，根本不出现密码框。原来的实现只看「密码库有没有填充」，于是这种成功的情况被误判为失败并推了假告警。现在判定顺序改成：先等回跳（12 秒）→ 还在登录页才切「密码登录」并等自动填充 → 最后统一用真实 `grow → /user/info` 判断成败。
- 容器里的 Chrome **从密码库读不到已存密码**（Linux 无 keyring，实测 `input_value` 拿到空值）。所以 SSO 也失效时需要人工登录一次；控制台告警会明说这一点。
- 若哪天服务端真的结束了会话、SSO 也失效，仍会走 `auto_relogin()` 并告警；那条路径已改成 locator + 180 秒硬预算（实测整轮 16 秒走完），不会再把主循环挂死。

## [0.2.2] — 2026-11-30

### 修复

- **自动重登会卡死主循环，一晚上 20 小时空转。**
  - 症状：11-29 12:26 会话过期后，日志每 33 分钟才有一条 `自动重登超时（150 秒），放弃这一轮`，中间没有任何进展；`/eval` 一直返回 `主循环没接任务`；`state=need_login` 持续 20 小时，11-30 的日任务全部没跑。
  - 根因：`auto_relogin()` 用 `page.evaluate()` 读登录页状态。Playwright 的 `evaluate` **没有超时**，页面正在导航时它会永远挂着，`set_default_timeout` 也管不到它；150 秒预算只写在循环条件里，挂住时根本走不到判断。另外它从未真正点开「账号密码登录」tab，也没等 Chrome 密码库填充。
  - 修法：重写 `auto_relogin()` ——
    - 全程改用 locator（`count/is_visible/click/input_value` 都带超时），不再用 `evaluate`；
    - 先切「账号密码登录」tab，再点用户名/密码框触发 Chrome 自动填充，轮询 `input_value()` 直到两个字段都有值（最多 25 秒）；
    - 密码库没自动填充就**停下等人工**，绝不自己输入密码，并推送一条说明「顺手勾选保存密码」的告警；
    - 点「登录」后轮询离开 `auth.huaweicloud.com`，途中按 `不保护/暂不/跳过/稍后` 收拾二次验证提示；
    - 每步先看 180 秒 deadline。
- **汇总接口的 401 被吞掉，面板会一直显示 live。** `refresh_summary()` 以前把 `AuthExpired` 写成 `summary.error` 就 `return`，保活看不到，于是「会话已死」和「面板在线」可以同时成立。现在返回 `"ok"/"auth"/"err"`，`keepalive()` 收到 `"auth"` 直接抛 `AuthExpired` 进入自愈流程。

### 变更

- `SUMMARY_MIN` 现在真的生效了（以前只定义没使用，实际每 5 分钟跟着保活刷一次）。面板任务/积分按 `SUMMARY_MIN`（默认 10 分钟）刷新，保活仍是 5 分钟一次。

### 说明

- 登录态判定逻辑本身没有改，实测符合设计：连续 3 次探活（每次都重新导航）都 401 才算掉登录；`FETCH_FAIL` 之类的网络错误只算异常，不会误判成掉登录；告警第 3 轮才发，且 `once_key` 同一天只推一次。
- ~~华为云会话有服务端固定寿命（约 48 小时）~~ —— **这句结论已被 0.2.3 推翻**：重启容器注入同一份 `cookies.json` 就能立刻恢复，说明会话没死，是浏览器侧 cookie 到点消失。真正的做法是运行中滑动续期，而不是定期重登。

## [0.2.1] — 2026-11-29

### 修复

- **GitCode 已登录却被判「网页未登录」，Issue 任务永远跳过。**
  - 症状：在远程桌面里登录 gitcode.com 之后重跑，日志仍是 `GitCode 网页未登录（api/v5/user HTTP 403），跳过绑与提交`，并推 `issue` 告警；实际提交 Issue 与到账都正常，说明人已经登录了。
  - 根因：`gitcode_logged_in()` 拿 `/api/v5/user` 当登录探针。这个接口**不认网页 cookie**，匿名访问同样回 403，body 是 `{"error_code":403,"error_code_name":"FORBIDDEN","error_message":"no scopes:read_user"}`；只有 `PRIVATE-TOKEN` 或 OAuth `Bearer` 才 200。所以「403」被翻译成了「没登录」，绑定与提交整段被跳过。
  - 修法：改读浏览器上下文里**登录后才会写入**的 HttpOnly 会话 cookie `GITCODE_ACCESS_TOKEN`（`_CTX.cookies("https://gitcode.com")`，JS 读不到，Playwright 能读），校验未过期，再用非 HttpOnly 的 `GitCodeUserName` 与首页 DOM 交叉确认。失败信息也改成说清缺哪个 cookie。
  - 实测：修复后 `POST /aidev` → `11:33:14 AI 生成 Issue 文案` → `11:33:23 ✅ 已提交 Issue #720` → `11:33:43 ✅ AI云原生 Issue 60 分已到账`，积分 1030 → 1090，14/14。

### 说明

- 绑定成功后不必再手点授权：`_aidev_binding` 先查 `bound`，已绑定直接进入提交。

## [0.2.0] — 2026-11-29

### 新增

- **AI 云原生实践中心两项任务**（成长中心 11-27 新上，之前一直显示未完成）：
  - `体验AI云原生实践案例`（30/日）：打开带【开始实践】的案例详情页，前台可见停留满 30 秒后点击按钮。服务端按按钮埋点里的 `dwell_ms` 判定，所以是真停留、真点击。
  - `给AI云原生开发实践中心提 Issue`（60/周）：先确认 GitCode OAuth 绑定，再往 `Lingxi-HandsOn/PracticeHub` 提交一条 Issue（标题≥3 字、正文≥5 字即计入）。
  - 控制台顶部新增「补 AI 云原生」按钮，`POST /aidev` 只跑这两项，不必等整轮日任务。
- **控制台「AI 接入」卡片（可选）**：接口地址 / 模型 / API Key / 启用开关 + 「保存配置」「测试连接」。
  - 只接受 OpenAI 兼容 `/chat/completions`；地址填到 `/v1`，程序自动补路径。
  - 配置落 `data/ai_config.json`（0600），控制台保存值优先于 `AI_BASE` / `AI_MODEL` / `AI_KEY` 环境变量；Key 留空表示不覆盖。
  - 新增 `GET /api/ai`、`POST /api/ai`、`POST /api/ai/test`。
- 环境变量 `DO_AIDEV`（默认 `1`）可整体关掉这两项；`AIDEV_ISSUE_REPO` 可改提 Issue 的仓。

### 变更

- AI 只用于**生成 Issue 文案**：启用时把关联案例的标题与简介发给模型，让它写具体的改进建议；未启用或调用失败自动回落内置模板。任务判定与 AI 无关。

### 说明

- GitCode 绑定是**一次性人工动作**：未绑定时程序会推送 `issue` 告警并跳过，不会去伪造绑定。绑定后每周自动提。
- Issue 内容会注明「由 growhelper 自动提交」，不做冒充人工的表述。

## [0.1.1] — 2026-11-28

镜像 digest：`sha256:4acf376dfd8f01e1602753f0463dd992a3668748b5c0cd03b9290a318ba60d8a`

### 新增

- **单端口访问**：控制台与远程桌面合并到 `8799` 一个端口。
  - `/console` 渲染控制台；`/` 302 到 `/console`。
  - `/vnc.html` 与 `/app/*` 等 noVNC 静态资源由内置反向代理转发到容器内 websockify。
  - `/websockify` 的 WebSocket 升级请求走裸 TCP 双向转发，VNC 画面与鼠标键盘都经同一端口。
  - 容器内 websockify 改为只监听 `127.0.0.1:8898`，`EXPOSE` 只剩 `8799`。**不再需要映射第二个端口。**
- `PUBLIC_URL` 环境变量：控制台与告警文案里的自助链接不再写死地址。

### 修复

#### 1. `login` 告警误报（会话其实正常）

**症状**：2026-11-28 11:50:56 收到「登录态失效且自动重登没成功」的推送，但登录后台与控制台查看时账号状态正常；同一时间段共出现两次，10:50 那次自行恢复了。

**实测时间线**：

```
11:45:50  保活 OK 920 分
11:50:53  保活发现掉登录 → 尝试自动重登      ← 单次 HTTP 401 就判定
11:50:56  ⚠️ 告警[login] 已推送              ← 告警早于任何一次真正的重登尝试
11:50:56  尝试自动重新登录
12:07:59  尝试自动重新登录                   ← 同一动作卡了 17 分钟
```

**根因**：

1. `api()` 只要看到 HTTP 401 就抛 `AuthExpired`，而网关抖动、cookie 轮换竞态都会偶发一次 401；
2. `wait_login()` 在第一次 401 就 `notify()`，没有任何复核；
3. `auto_relogin()` 没有时间预算，`goto(AUTH_URL)` 可能挂十几分钟，主循环被阻塞，`/api/summary` 一直停在 `need_login`；
4. `AuthExpired` 不带响应体，日志里只有 `401`，事后无法区分真失效与抖动。

**修法**：

- `probe_alive(tries=3)`：每次失败先重新导航回站点再重试，只有连续失败才认定掉登录；`AuthExpired` 消息带上响应体（`HTTP 401 {"code":10001,"message":"未登录或登录已过期"}`）。
- `wait_login()`：先尝试重登，只有「本轮重登过且失败」或「连续多轮探活失败」才推告警；自愈时日志写「登录态自愈…未做任何登录动作」。
- `auto_relogin()`：入口先复核会话，仍有效就直接返回（不再打开登录页）；整体 150 秒 deadline、默认超时降到 15 秒。

**验证**：注入一次性 401（让 `/user/info` 返回一次 401），下一个保活周期日志为
`探活 1/3 仍未登录 → 保活 OK 920 分`，状态保持 `live`，未推告警。

#### 2. 用户脚本注入失败（`/app/browser/grow-helper.user.js` 不存在）

**症状**：容器启动日志 `注入脚本失败：[Errno 2] No such file or directory: '/app/browser/grow-helper.user.js'`，页面上的辅助脚本未生效。

**根因**：`Dockerfile` 漏了 `COPY tools /app/browser`，源码目录里有脚本但镜像里没有。

**修法**：补上该层拷贝；重建后日志恢复为 `已注入用户脚本 grow-helper.user.js`。

### 变更

- `RUN_AT` 默认值统一为 `00:10`（代码、compose、README 三处此前不一致，代码里曾残留 `08:05`）。
- 控制台「打开远程桌面」按钮改用当前页面的 origin 拼 `/vnc.html`，不再依赖写死的主机地址。
- 镜像入口 `entry.sh` 的 websockify 参数由 `0.0.0.0:8898` 改为 `127.0.0.1:8898`。
- README 与变更日志拆分为两个文件（本文件只留版本历史）。

### 升级注意

- 旧部署如果额外映射过 `8898`，换成 0.1.1 后可以删掉该端口映射，只留 `8799`。
- 数据卷（`data/`）格式未变，直接换镜像即可，cookie 继续复用。
- 若之前 `RUN_AT` 依赖默认值是 `08:05`，现在需要显式设置该变量。

---

## [0.1.0] — 2026-11-27

首个可运行版本。

### 新增

- 容器内自带 Xvfb + x11vnc + noVNC + 有头 Chromium，会话在容器自己的浏览器里出生，出口 IP 与设备指纹保持一致（实测连续存活 20 小时以上）。
- 12 项任务自动化：每日签到、体验 AI DevSpace、两个平台各 3 个浏览 / 实践 / Star 任务、每周 Star 与 Issue、云端实践（体验版）。
- 每日 `00:10` 自动跑任务，5 分钟一次保活，`data/daily_done.txt` 保证日任务幂等。
- 米黄色网页控制台：状态与账号、4 个 KPI、12 行任务表、告警区、运行日志，四个操作按钮（打开远程桌面 / 重新登录 / 补 Star / 立即跑一次），15 秒自刷新。
- 告警通道：OneBot v11（实测）、企业微信 / 飞书 / Server酱 / Bark / ntfy / 通用 JSON（走 webhook，未逐一实测）；同类告警每天最多一次。
- 登录态落盘（`data/cookies.json`）与启动恢复；快照内 huaweicloud cookie 少于 10 个时跳过写入，避免坏快照覆盖。
- 三层自愈：登录态失效先复核再重登；浏览器死亡后退出交给 `restart: unless-stopped`；主循环 240 秒无心跳自我重启。
- 云端实践强制体验版；选不到时硬失败并告警，不会切到按核时计费的持久化版。
- 附带 Tampermonkey 脚本 `tools/grow-helper.user.js`，供只在自己浏览器里用时选择。

---

## 已知限制（截至 0.3.4）

这些是代码里已实现但**尚未在真实故障中观测**的路径，出问题时优先看日志而不是假定它们一定生效：

- **真实掉登录后的自动重登**：只验证了「会话仍有效 → 跳过重登」这一支。Chrome 密码库自动填充 + 「不保护账户登录」提示的点击，在会话真正失效时未观测成功。
- **看门狗自愈**：`BrowserDead` / 心跳超时自杀后由容器重启拉起，未做 `pkill chrome` 实测。
- **AI 云原生 Issue 的到账判定**：全链路已跑通（提交 #720 后 20 秒到账 60 分），但只观测了一次，长期是否每次都即时发分未验证。
- **除 OneBot 外的告警通道**：报文已按各家文档实现，未逐一对接验证。
- **案例仓用尽后的降级**：候选仓全部 Star 过后按「取消再 Star」处理，是否会触发风控未验证。

## 版本对照

| 版本 | 日期 | 关键变化 |
| --- | --- | --- |
| 0.3.1 | 2026-12-01 | 云端实践跑通（点临时凭据同意 + 等 iframe 25 分钟 + Python 直接建项目），13/14 完成 |
| 0.3.3 | 2026-12-05 | 修案例点击后记账被丢弃（延迟上报 + 提前换页），点击后原地等 `practice-starts` 上报；控制台移除选型面板 |
| 0.3.2 | 2026-12-04 | 案例按「技术选型」筛选（开发者空间体验版 / 码道 CodeArts），补 18 个只能进空间的案例流程 |
| 0.2.7 | 2026-12-01 | 补上 Agent 实践中心两项周任务（star / issue）；修登录按钮不点击与登录成功误判；云端实践改 Python 直接操作 iframe |
| 0.2.4 | 2026-11-30 | `--password-store=basic` 让保存的密码真能自动填充；`cookie 罐`变化与 SSO 绑定 IP 取证；续期默认 10 分钟 |
| 0.2.3 | 2026-11-30 | cookie 滑动续期（`COOKIE_REFRESH_MIN`），修「浏览器侧 cookie 到点消失被当成服务端掉登录」 |
| 0.2.2 | 2026-11-30 | 重写自动重登（不再用 evaluate 卡死主循环）；汇总 401 不再被吞；`SUMMARY_MIN` 生效 |
| 0.2.1 | 2026-11-29 | 修 GitCode 登录态误判（`/api/v5/user` 匿名也 403）；Issue 全链路到账验证 |
| 0.2.0 | 2026-11-29 | AI 云原生两项任务（案例点击 + GitCode Issue）；控制台 AI 接入配置 |
| 0.1.1 | 2026-11-28 | 单端口（`/console` + `/vnc.html`）；修登录态误报与主循环卡死；镜像补 `tools/` |
| 0.1.0 | 2026-11-27 | 首个版本：有头 Chromium + noVNC、12 项任务、控制台、告警、三层自愈 |