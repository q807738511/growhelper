"""浏览器盒（box）：容器内自带「有头」Chromium + noVNC。

设计要点
- 会话必须在容器自己的浏览器里「出生」（人工在 noVNC 里登录一次），
  绝不复用从别处抓来的 cookie —— 这是之前 5 分钟就失效的根因。
- 用户脚本 grow-helper.user.js 通过 add_init_script 注入，负责 devspace 那套 DOM 流程。
- GM_* 的 shim 用 .developer.huaweicloud.com 上的 cookie 存键值，
  这样 flow 状态能跨 grow / harmonybp / devstation / *.workspace 传递。
"""
import http.client
import base64
import json
import os
import re
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from playwright.sync_api import sync_playwright

DATA = Path(os.getenv("BOX_DATA", "/app/data"))
PROFILE = DATA / "box-profile"
COOKIES = DATA / "cookies.json"
DONE_FILE = DATA / "daily_done.txt"
SCRIPT = Path(os.getenv("BOX_SCRIPT", "/app/browser/grow-helper.user.js"))
GROW = "https://grow.developer.huaweicloud.com/"
HARMONY = "https://harmonybp.developer.huaweicloud.com/"
HARM = HARMONY.rstrip("/")          # 拼路径用这个，避免 //api/... 被 FastAPI 判 404
PRACTICE_PAGE = HARMONY + "cloud/version-select"
HANDS_ON = "https://hands-on-agent.developer.huaweicloud.com/#tasks"
BASE = "https://grow-dataset.developer.huaweicloud.com/api/v1/hdgrowservice"

VERSION = "0.2.4"
PORT = int(os.getenv("BOX_PORT", "8799"))
VNC_PORT = os.getenv("VNC_PORT", "8898")
# noVNC/websockify 只在容器内监听（host 网络下绑 127.0.0.1 = 仅本机可达），对外统一走 BOX_PORT
VNC_HOSTPORT = os.getenv("VNC_HOSTPORT", "127.0.0.1:%s" % VNC_PORT)
KEEPALIVE_MIN = int(os.getenv("KEEPALIVE_MIN", "5"))
RUN_AT = os.getenv("RUN_AT", "00:10")
POLL_SEC = int(os.getenv("LOGIN_POLL_SEC", "20"))
PRACTICE_WAIT_MIN = int(os.getenv("PRACTICE_WAIT_MIN", "10"))

STATE = {"state": "starting", "user": None, "points": None, "last": None, "log": [], "practice": None}
ALERTS = DATA / "alerts.jsonl"
ALERT_WEBHOOK = os.getenv("ALERT_WEBHOOK", "").strip()
ALERT_KIND = os.getenv("ALERT_KIND", "wecom").strip().lower()
PUBLIC_URL = os.getenv("PUBLIC_URL", "http://127.0.0.1:%s" % PORT).strip().rstrip("/")
ONEBOT_BASE = os.getenv("ONEBOT_BASE", "").strip().rstrip("/")
ONEBOT_TOKEN = os.getenv("ONEBOT_TOKEN", "").strip()
ONEBOT_TARGET = os.getenv("ONEBOT_TARGET", "").strip()
ONEBOT_TYPE = os.getenv("ONEBOT_TYPE", "private").strip().lower()   # private | group
GITCODE_TOKEN = os.getenv("GITCODE_TOKEN", "").strip()
SUMMARY_MIN = int(os.getenv("SUMMARY_MIN", "10"))
COOKIE_REFRESH_MIN = int(os.getenv("COOKIE_REFRESH_MIN", "10"))

# AI 云原生开发实践中心（知行实操实验室，SPA）
AIDEV = os.getenv("AIDEV_URL", "https://aidevbp.developer.huaweicloud.com").rstrip("/")
AIDEV_API = AIDEV + "/api/v1"
AIDEV_ISSUE_REPO = os.getenv("AIDEV_ISSUE_REPO", "Lingxi-HandsOn/PracticeHub").strip()

# 可选的 LLM 接入：控制台里配置，落 data/ai_config.json；环境变量优先于文件默认值
AI_FILE = DATA / "ai_config.json"
AI_DEFAULTS = {"enabled": False, "base": "", "model": "", "key": "", "temperature": 0.6}
AI_LAST = {"at": None, "ok": None, "msg": ""}
STATE.update({"alerts": [], "tasks": [], "summary": {}, "star": None, "alerted": {}})
PAGES = {}
_CTX = None

# Playwright 的同步 API 只能在主线程用：HTTP 线程投递任务，主循环执行
JOBS = []
JOB_CV = threading.Condition()
BUSY = False
LOGIN_TRY = {"last": 0.0}
LAST_SUMMARY = {"t": 0.0}
LAST_COOKIE = {"t": 0.0}
LAST_CK = {"n": None, "missing": []}
WATCH = {"beat": time.time()}


def beat():
    WATCH["beat"] = time.time()


def watchdog():
    """主循环卡死时（例如 Playwright 调用无超时挂住）主动退出，让容器重启自愈。"""
    limit = int(os.getenv("STALL_LIMIT_SEC", "240"))
    while True:
        time.sleep(20)
        idle_for = time.time() - WATCH["beat"]
        if idle_for > limit:
            log("主循环已 %d 秒无进展（疑似 Playwright 调用挂住）→ 退出进程让容器重启" % idle_for)
            try:
                if _CTX is not None:
                    dump_cookies(_CTX)
            except Exception:
                pass
            os._exit(1)

GM_SHIM = r"""
(function () {
  const COOKIE = '; domain=.developer.huaweicloud.com; path=/; max-age=86400';
  function kv() {
    const m = document.cookie.match(/(?:^|;\s*)gh_kv=([^;]+)/);
    if (!m) return {};
    try { return JSON.parse(decodeURIComponent(m[1])); } catch (e) { return {}; }
  }
  function save(o) { document.cookie = 'gh_kv=' + encodeURIComponent(JSON.stringify(o)) + COOKIE; }
  window.GM_getValue = function (k, d) { const o = kv(); return Object.prototype.hasOwnProperty.call(o, k) ? o[k] : d; };
  window.GM_setValue = function (k, v) { const o = kv(); o[k] = v; save(o); };
  window.GM_deleteValue = function (k) { const o = kv(); delete o[k]; save(o); };
  window.GM_notification = function (o) { try { console.log('NOTIFY', JSON.stringify(o)); } catch (e) {} };
  window.GM_xmlhttpRequest = function (o) {
    fetch(o.url, { method: o.method || 'GET', credentials: 'include', headers: o.headers, body: o.data })
      .then(function (r) { return r.text().then(function (t) { o.onload && o.onload({ status: r.status, responseText: t }); }); })
      .catch(function (e) { o.onerror && o.onerror(String(e)); });
  };
})();
"""


def log(msg):
    line = time.strftime("%H:%M:%S ") + msg
    STATE["log"] = ([line] + STATE["log"])[:60]
    print(line, flush=True)


def _alert_payload(text):
    """按 ALERT_KIND 组装 webhook 体，覆盖企业微信/飞书/Server酱/Bark/ntfy/通用 JSON。"""
    if ALERT_KIND == "wecom":
        return json.dumps({"msgtype": "text", "text": {"content": text}}), "application/json"
    if ALERT_KIND == "feishu":
        return json.dumps({"msg_type": "text", "content": {"text": text}}), "application/json"
    if ALERT_KIND == "serverchan":
        return json.dumps({"title": "华为云成长中心", "desp": text}), "application/json"
    if ALERT_KIND == "bark":
        return json.dumps({"title": "华为云成长中心", "body": text}), "application/json"
    if ALERT_KIND == "ntfy":
        return text.encode(), "text/plain; charset=utf-8"
    return json.dumps({"text": text, "at": time.strftime("%Y-%m-%d %H:%M:%S")},
                      ensure_ascii=False), "application/json"


def notify(kind, text, once_key=None):
    """告警：写 alerts.jsonl + 推到 ALERT_WEBHOOK（没配就只留在面板上）。

    once_key 给了就「同一天同一类只推一次」，避免保活每 5 分钟刷屏。
    """
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    item = {"at": now, "kind": kind, "text": text}
    try:
        with ALERTS.open("a") as f:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")
    except Exception:
        pass
    STATE["alerts"] = ([item] + STATE.get("alerts", []))[:20]
    log("⚠️ 告警[%s]：%s" % (kind, text))
    if once_key:
        k = now[:10] + "|" + once_key
        if STATE["alerted"].get(k):
            return False
        STATE["alerted"][k] = 1
    if ALERT_KIND == "onebot":
        return onebot_send(text)
    if not ALERT_WEBHOOK:
        return False
    body, ctype = _alert_payload(text)
    try:
        req = urllib.request.Request(ALERT_WEBHOOK, data=body.encode(),
                                     headers={"Content-Type": ctype})
        urllib.request.urlopen(req, timeout=10).read()
        log("告警已推送")
        return True
    except Exception as e:
        log("告警推送失败：%s" % str(e)[:90])
        return False


def onebot_send(text):
    """OneBot v11 HTTP（SnowLuma/NapCat 都通用）：把告警发到指定 QQ 或群。"""
    if not (ONEBOT_BASE and ONEBOT_TARGET):
        log("OneBot 未配置完整（ONEBOT_BASE / ONEBOT_TARGET）")
        return False
    act = "send_group_msg" if ONEBOT_TYPE == "group" else "send_private_msg"
    key = "group_id" if ONEBOT_TYPE == "group" else "user_id"
    target = int(ONEBOT_TARGET) if ONEBOT_TARGET.isdigit() else ONEBOT_TARGET
    body = json.dumps({key: target, "message": text}, ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json"}
    if ONEBOT_TOKEN:
        headers["Authorization"] = "Bearer " + ONEBOT_TOKEN
    req = urllib.request.Request(ONEBOT_BASE + "/" + act, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            j = json.loads(r.read() or b"{}")
        ok = j.get("status") in ("ok", "async") or j.get("retcode") == 0
        log("OneBot %s → %s（%s）" % (act, "成功" if ok else "被拒", str(j)[:150]))
        return bool(ok)
    except Exception as e:
        log("OneBot 推送失败：%s" % str(e)[:120])
        return False


def load_alerts():
    try:
        lines = ALERTS.read_text().strip().split("\n")[-20:]
        STATE["alerts"] = [json.loads(x) for x in reversed(lines) if x.strip()]
    except Exception:
        STATE["alerts"] = []


def submit_eval(target, js, timeout=40):
    job = {"kind": "eval", "target": target, "js": js, "result": None, "done": False}
    with JOB_CV:
        JOBS.append(job)
        JOB_CV.notify_all()
    end = time.time() + timeout
    with JOB_CV:
        while not job["done"] and time.time() < end:
            JOB_CV.wait(0.5)
    return job["result"] or {"ok": False, "error": "主循环没接任务（可能在跑长流程）"}


def submit_run(force=False, timeout=120):
    job = {"kind": "run", "force": force, "result": None, "done": False}
    with JOB_CV:
        JOBS.append(job)
        JOB_CV.notify_all()
    end = time.time() + timeout
    with JOB_CV:
        while not job["done"] and time.time() < end:
            JOB_CV.wait(0.5)
    return job["result"] or {"ok": False, "error": "排队中，稍后看 /status 日志"}


def pump_jobs():
    global BUSY
    with JOB_CV:
        jobs = JOBS[:]
        JOBS.clear()
    for job in jobs:
        if job.get("kind") == "star":
            BUSY = True
            try:
                ok = star_case_daily()
                out = {"ok": bool(ok), "star": STATE.get("star"), "points": STATE.get("points")}
            except Exception as e:
                out = {"ok": False, "error": str(e)[:200]}
            finally:
                BUSY = False
            with JOB_CV:
                job["result"] = out
                job["done"] = True
                JOB_CV.notify_all()
            continue
        if job.get("kind") == "relogin":
            BUSY = True
            try:
                ok = auto_relogin(force=bool(job.get("force")))
                out = {"ok": bool(ok), "state": STATE.get("state"), "points": STATE.get("points")}
            except Exception as e:
                out = {"ok": False, "error": str(e)[:200]}
            finally:
                BUSY = False
            with JOB_CV:
                job["result"] = out
                job["done"] = True
                JOB_CV.notify_all()
            continue
        if job.get("kind") == "aidev":
            BUSY = True
            try:
                ok1 = ai_native_case_daily()
                ok2 = ai_native_issue_weekly()
                try:
                    refresh_summary()
                except Exception:
                    pass
                out = {"ok": bool(ok1 or ok2), "case": bool(ok1), "issue": bool(ok2),
                       "points": STATE.get("points")}
            except Exception as e:
                out = {"ok": False, "error": str(e)[:200]}
            finally:
                BUSY = False
            with JOB_CV:
                job["result"] = out
                job["done"] = True
                JOB_CV.notify_all()
            continue
        if job.get("kind") == "run":
            BUSY = True
            try:
                run_daily(time.strftime("%Y-%m-%d"), force=job.get("force", False))
                out = {"ok": True, "state": STATE["state"], "points": STATE["points"]}
            except Exception as e:
                out = {"ok": False, "error": str(e)[:200]}
            finally:
                BUSY = False
            with JOB_CV:
                job["result"] = out
                job["done"] = True
                JOB_CV.notify_all()
            continue
        page = PAGES.get(job["target"]) or PAGES.get("harm")
        try:
            out = {"ok": True, "url": safe_url(page), "result": page.evaluate(job["js"])}
        except Exception as e:
            out = {"ok": False, "url": safe_url(page), "error": str(e)[:300]}
        with JOB_CV:
            job["result"] = out
            job["done"] = True
            JOB_CV.notify_all()


def idle(seconds):
    """睡觉期间继续处理 /eval 任务（正在跑日任务时不重入）。"""
    end = time.time() + seconds
    while time.time() < end:
        beat()
        if not BUSY:
            pump_jobs()
        time.sleep(0.5)


class AuthExpired(Exception):
    pass


class BrowserDead(Exception):
    pass


AUTH_URL = ("https://auth.huaweicloud.com/authui/login.html"
            "?service=https%3A%2F%2Fgrow.developer.huaweicloud.com%2F&region=cn-north-4")

LOGIN_PROBE_JS = """() => {
  const q = s => document.querySelector(s);
  const user = q('input#hwidInput') || q('input[name="username"]') ||
               q('input[type=text]') || q('input[type=email]');
  const pwd = q('input[type=password]');
  const btns = [...document.querySelectorAll('button,a,div,span')]
      .filter(b => /^(登录|登\\s*录|立即登录)$/.test((b.textContent || '').trim()) && b.offsetParent !== null);
  return {
    url: location.href,
    hasUser: !!user, hasPwd: !!pwd,
    userVal: user ? user.value : null,
    pwdLen: pwd ? pwd.value.length : 0,
    btnCount: btns.length,
    head: document.body.innerText.replace(/\\s+/g, ' ').slice(0, 240)
  };
}"""


def inpage(page, url, method="GET", body=None):
    return page.evaluate(
        """async ([url, method, body]) => {
            try {
                const r = await fetch(url, {method, credentials: 'include',
                    headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
                    body: body ? JSON.stringify(body) : undefined});
                return {status: r.status, text: (await r.text()).slice(0, 60000)};
            } catch (e) { return {status: 0, text: 'FETCH_FAIL ' + e}; }
        }""",
        [url, method, body],
    )


def api(page, url, method="GET", body=None):
    r = inpage(page, url, method, body)
    if r["status"] == 401:
        raise AuthExpired("HTTP 401 %s" % ((r.get("text") or "")[:120] or "(空响应)"))
    if r["status"] == 0:
        raise RuntimeError(r["text"][:120])
    try:
        j = json.loads(r["text"])
    except Exception:
        raise RuntimeError("非 JSON HTTP %s %s @ %s（页面 %s）" % (
            r["status"], r["text"][:80], url, safe_url(page)))
    if r["status"] >= 400 or (j.get("code") and j.get("code") != 0):
        raise RuntimeError("HTTP %s %s @ %s（页面 %s）" % (
            r["status"], str(j)[:100], url, safe_url(page)))
    return j


def safe_url(page):
    try:
        return page.url
    except Exception as e:
        return "page? %s" % e


def ensure_pages():
    """用户可能关掉标签页，缺了就地补一张。"""
    for key, url in (("grow", GROW), ("harm", HARMONY)):
        page = PAGES.get(key)
        closed = True
        try:
            closed = page is None or page.is_closed()
        except Exception:
            closed = True
        if closed:
            try:
                fresh = _CTX.new_page()
                fresh.goto(url, wait_until="domcontentloaded", timeout=60000)
                PAGES[key] = fresh
                log("补开 %s 标签页" % key)
            except Exception as e:
                log("补开 %s 标签页失败：%s" % (key, e))


def grow_info():
    ensure_pages()
    return api(PAGES["grow"], BASE + "/user/info").get("data") or {}


def grow_tasks():
    ensure_pages()
    return api(PAGES["grow"], BASE + "/user/tasks", "POST",
               {"show": True, "biz_type": "opc", "page_no": 1, "page_size": 100}).get("data") or {}


def harmony_tasks():
    ensure_pages()
    last = None
    for path in ("/api/growth/tasks", "/api/growth/tasks/"):
        try:
            return api(PAGES["harm"], HARM + path).get("tasks") or []
        except AuthExpired:
            raise
        except Exception as e:
            last = e
    raise last


def daily_done_date():
    try:
        return DONE_FILE.read_text().strip()
    except Exception:
        return ""


def mark_daily_done(day):
    try:
        DONE_FILE.write_text(day)
    except Exception as e:
        log("写 daily_done 失败：%s" % e)


def probe_alive(tries=3, gap=4):
    """探活。掉登录必须「连续多次、且每次都重新导航后才仍 401」才认定，
    否则一次瞬时 401（网关抖动 / cookie 轮换竞态）会误报成掉登录。"""
    ensure_pages()
    page = PAGES["grow"]
    last = None
    for attempt in range(1, max(1, tries) + 1):
        try:
            return grow_info()
        except BrowserDead:
            raise
        except AuthExpired as e:
            last = e
            log("探活 %d/%d 仍未登录：%s" % (attempt, tries, str(e)[:120]))
        except Exception as e:
            if "has been closed" in str(e) or "Target page" in str(e):
                raise BrowserDead(str(e))
            last = e
            log("探活 %d/%d 异常：%s" % (attempt, tries, str(e)[:110]))
        if attempt >= tries:
            break
        try:
            if "grow.developer.huaweicloud.com" not in (page.url or ""):
                log("探活页不在成长中心域（%s），先导航回来" % (page.url or "")[:70])
            page.goto(GROW, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            if "has been closed" in str(e) or "Target page" in str(e):
                raise BrowserDead(str(e))
            log("探活页导航失败：%s" % str(e)[:90])
        idle(gap)
    if isinstance(last, AuthExpired):
        raise last
    raise last if isinstance(last, Exception) else AuthExpired("未知原因")


SECONDARY_JS = """() => {
  const t = e => (e.textContent || '').trim();
  const vis = e => e.offsetParent !== null;
  const all = [...document.querySelectorAll('button,a,div,span,label')]
      .filter(e => vis(e) && t(e) && t(e).length <= 14);
  const pats = [/不保护/, /暂不/, /跳过/, /稍后/, /以后再说/, /不启用/, /不予/];
  for (const p of pats) {
    const hit = all.find(e => p.test(t(e)));
    if (hit) { hit.click(); return t(hit); }
  }
  return '';
}"""


def _auth_click(page, texts, timeout=3000):
    """按文字点一个可见元素。全程走 locator（带超时），不用 page.evaluate ——
    页面在导航中时 evaluate 没有超时，会把主循环永久挂住
    （2026-11-29 13:04 那次自动重登卡了 33 分钟就是这么来的）。"""
    for t in texts:
        try:
            loc = page.get_by_text(t, exact=False).first
            if loc.count() and loc.is_visible():
                loc.click(timeout=timeout)
                return t
        except Exception:
            continue
    return ""


def _auth_input(page, selectors, want="any"):
    """取第一个**可见**的匹配元素。

    坑（0.2.4 实测）：登录页同时存在隐藏的旧表单（`input[name=username]`、
    `input[name=hidePass]`）和真正渲染的表单（`input[name=userAccount]`）。原来用
    `.first` 会挑到隐藏那个，click 一直超时、`input_value` 永远是空，于是每次重登都
    被判成「密码库没填充」——密码库其实好着。"""
    for sel in selectors:
        try:
            loc = page.locator(sel)
            n = min(loc.count(), 8)
        except Exception:
            continue
        for i in range(n):
            el = loc.nth(i)
            try:
                if not el.is_visible():
                    continue
                if want == "text":
                    t = (el.get_attribute("type") or "text").lower()
                    if t in ("password", "hidden", "checkbox", "radio", "submit", "button"):
                        continue
                return el
            except Exception:
                continue
    return None


def auto_relogin(force=False):
    """掉登录时用浏览器里已保存的账号密码自动填并提交（密码永远不由我输入，来自 Chrome 密码库）。

    三条硬约束（都是踩过的坑）：
      1. 全程 locator，不用 page.evaluate —— evaluate 在导航中没有超时，会把主循环挂死；
      2. 硬预算 180 秒，每个等待循环先看 deadline；
      3. SSO 还活着就靠 ticket 回跳（最常见），只有 SSO 也失效才用密码库；
         密码库没填充就停下等人工，绝不自己输入密码。
    """
    log("尝试自动重新登录（依赖浏览器已保存的账号密码自动填充）")
    # 先复核一次：很多「掉登录」是瞬时误报，会话其实没死，那就不要折腾登录页
    if force:
        log("force 模式：跳过「会话仍有效」复核，直接走登录页")
    try:
        if force:
            raise AuthExpired("force")
        info = probe_alive(tries=1)
        STATE.update(state="live", user=info.get("domain_name"), points=info.get("total_points"))
        log("重登前复核：会话仍有效（%s / %s 分），跳过重登" % (STATE["user"], STATE["points"]))
        return True
    except BrowserDead:
        raise
    except AuthExpired:
        pass
    except Exception as e:
        log("重登前复核异常（继续尝试重登）：%s" % str(e)[:90])

    deadline = time.time() + 180
    tmp = None
    ok = False
    try:
        tmp = _CTX.new_page()
        tmp.set_default_timeout(8000)
        tmp.goto(AUTH_URL, wait_until="domcontentloaded", timeout=25000)
        def left_auth(pg):
            u = pg.url or ""
            return ("auth.huaweicloud.com" not in u) or ("ticket=" in u)

        # 情况 A：SSO 会话还活着 —— 打开登录页会被直接换 ticket 回跳，根本不需要密码。
        # 实测 08:42:22 grow?ticket=ST-… 就是这条路径，所以不能只看“密码库有没有填充”。
        for _ in range(12):
            if left_auth(tmp):
                break
            idle(1)
        log("登录页：%s" % (safe_url(tmp) or "")[:90])

        if not left_auth(tmp):
            tab = _auth_click(tmp, ["账号密码登录", "密码登录", "账号登录", "密码"])
            if tab:
                log("登录页切到「%s」" % tab)
                idle(2)
            u = _auth_input(tmp, ['input[name="userAccount"]', 'input#hwidInput',
                                  'input[name="username"]', 'input[type=text]'], want="text")
            pwd = _auth_input(tmp, ['input[type=password]'])
            if u is None or pwd is None:
                if left_auth(tmp):
                    log("SSO 直通，页面已回跳（无需密码）：%s" % (tmp.url or "")[:80])
                else:
                    log("登录页结构不认识（user=%s pwd=%s）：%s"
                        % (bool(u), bool(pwd), (safe_url(tmp) or "")[:80]))
            else:
                # 用 focus 而不是 click：页面有浮层，click 会 hit-test 超时；focus 一样能
                # 触发 Chromium 的密码库填值（0.2.4 实测：focus 账号框后自动填进 11 位手机号）。
                for loc in (u, pwd):
                    try:
                        loc.focus(timeout=5000)
                    except Exception:
                        try:
                            loc.click(timeout=3000)
                        except Exception:
                            pass
                ulen = plen = 0
                for _ in range(25):
                    if time.time() > deadline or left_auth(tmp):
                        break
                    try:
                        ulen = len(u.input_value(timeout=2000) or "")
                    except Exception:
                        ulen = -1
                    try:
                        plen = len(pwd.input_value(timeout=2000) or "")
                    except Exception:
                        plen = -1
                    if ulen > 0 and plen > 0:
                        break
                    idle(1)
                if not (ulen > 0 and plen > 0):
                    # 有些版本不会自动填，只在聚焦后弹出「已保存的账号」下拉；
                    # 用键盘选中它 —— 密码仍由 Chrome 密码库写入，不是我输入。
                    # 注意：Chromium 只在「账号框为空 + 弹出下拉」时认 ↓/Enter，
                    # 账号已预填时按 Enter 会把空密码表单直接提交掉，所以先确认下拉存在
                    # （账号有值就别按键盘了，交给人工）。
                    try:
                        pre_u = len(u.input_value(timeout=1500) or "")
                    except Exception:
                        pre_u = 0
                    for _ in range(2 if pre_u == 0 else 0):
                        if time.time() > deadline or left_auth(tmp):
                            break
                        try:
                            u.click(timeout=4000)
                            tmp.keyboard.press("ArrowDown")
                            idle(1)
                            tmp.keyboard.press("Enter")
                        except Exception:
                            pass
                        idle(2)
                        try:
                            ulen = len(u.input_value(timeout=2000) or "")
                            plen = len(pwd.input_value(timeout=2000) or "")
                        except Exception:
                            pass
                        if ulen > 0 and plen > 0:
                            log("已用键盘选中密码库条目：账号密码已填充")
                            break
                log("登录页自动填充：账号长度=%s 密码长度=%s" % (ulen, plen))
                if ulen > 0 and plen > 0:
                    btn = _auth_input(tmp, ["button:has-text('登录')", "a:has-text('登录')", "button[type=submit]"])
                    if btn is not None:
                        try:
                            btn.click(timeout=6000)
                            log("已点击登录按钮")
                        except Exception as e:
                            log("点击登录失败：%s" % str(e)[:90])
                    idle(3)
                else:
                    log("密码库没填上（账号长度=%s 密码长度=%s）；Chromium 不会自动填密码，需在 noVNC 里手动点一次已保存条目" % (ulen, plen))

        for _ in range(30):
            if time.time() > deadline:
                log("自动重登超时（180 秒），放弃这一轮")
                break
            if left_auth(tmp):
                log("已离开登录页：%s" % (tmp.url or "")[:80])
                break
            hit = _auth_click(tmp, ["不保护", "暂不", "跳过", "稍后", "以后再说", "不启用"], timeout=2000)
            if hit:
                log("二次验证提示 → 点了「%s」" % hit)
            idle(2)

        page = PAGES["grow"]
        page.goto(GROW, wait_until="domcontentloaded", timeout=30000)
        idle(2)
        info = grow_info()
        STATE.update(state="live", user=info.get("domain_name"), points=info.get("total_points"))
        refresh_cookies()
        dump_cookies(_CTX)
        LAST_COOKIE["t"] = time.time()
        log("✅ 自动重新登录成功：%s / %s 分" % (STATE["user"], STATE["points"]))
        ok = True
    except AuthExpired:
        log("自动登录后仍然 401 —— 需要短信/扫码/人工验证，请在 noVNC 里手动登录")
        notify("login",
               "自动重登没成功（SSO 已失效且浏览器密码库没填充）。打开 %s/console →「打开远程桌面」手动登录一次，"
               "顺手勾「保存密码」，之后才能自动重登" % PUBLIC_URL,
               once_key="need-login")
    except BrowserDead:
        raise
    except Exception as e:
        log("自动重登失败：%s" % str(e)[:120])
    finally:
        if tmp is not None:
            try:
                tmp.close()
            except Exception:
                pass
    return ok


def sso_cip():
    """SSOJTC 是 JWT，里面的 cip 就是签发时的客户端 IP —— 服务端按它判定「同一客户端」。"""
    try:
        for c in _CTX.cookies():
            if c.get("name") == "SSOJTC":
                seg = (c.get("value") or "").split(".")
                if len(seg) < 2:
                    return ""
                pad = seg[1] + "=" * (-len(seg[1]) % 4)
                d = json.loads(base64.urlsafe_b64decode(pad.encode()))
                return str(d.get("cip") or "")[:40]
    except Exception:
        pass
    return ""


def egress_ip():
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            ip = urllib.request.urlopen(url, timeout=4).read(64).decode().strip()
            if ip:
                return ip[:40]
        except Exception:
            continue
    return ""


def cookie_watch():
    """cookie 罐门诊：数量或关键条目变了就记一笔 —— 掉登录时能对着日志判断是「到点消失」还是「被踢」。"""
    try:
        cks = _CTX.cookies()
        hw = [c for c in cks if "huaweicloud" in (c.get("domain") or "")]
        names = {c.get("name") for c in hw}
        missing = [k for k in ("SSOJTC", "SSOTGC", "hmp_sid", "vk") if k not in names]
        n = len(hw)
        prev = LAST_CK.get("n")
        if prev is None:
            LAST_CK.update(n=n, missing=missing)
            return
        if n != prev or missing != LAST_CK.get("missing"):
            log("cookie 罐变化：huaweicloud %d → %d，缺关键项 %s"
                % (prev, n, (",".join(missing) if missing else "无")))
        LAST_CK.update(n=n, missing=missing)
    except Exception:
        pass


def dump_cookies(ctx):
    """把 cookie 落盘：Chromium 关闭时会丢掉「会话 cookie」，重启就没了。"""
    try:
        cks = ctx.cookies()
        hw = [c for c in cks if "huaweicloud" in (c.get("domain") or "")]
        if len(hw) < 10:
            log("跳过 cookie 落盘：仅 %d 个 huaweicloud cookie" % len(hw))
            return 0
        COOKIES.write_text(json.dumps(cks, ensure_ascii=False))
        return len(hw)
    except Exception as e:
        log("cookie 落盘失败：%s" % e)
        return 0


def refresh_cookies(extend_days=30):
    """滑动续期：把当前 cookie 罐里各条的原值重写一遍，expires 推到 30 天后。

    为什么需要：浏览器里的 cookie 会按自己的 expires 到点消失（实测 11-29 12:26
    一次到点后 API 立刻回 401 code 10001），而服务端会话本身没死 —— 同一批 cookie
    在重启时重新注入就又活了。所以续期不能只在启动时做一次。
    只延长有效期，不改值，也不伪造服务端会话。
    """
    try:
        cks = [c for c in _CTX.cookies()
               if "huaweicloud" in (c.get("domain") or "") or "gitcode" in (c.get("domain") or "")]
        if not cks:
            return 0
        for c in cks:
            if c.get("sameSite") not in ("Strict", "Lax", "None"):
                c.pop("sameSite", None)
            c["expires"] = time.time() + extend_days * 86400
        _CTX.add_cookies(cks)
        return len(cks)
    except Exception as e:
        log("cookie 续期失败：%s" % str(e)[:90])
        return 0


def restore_cookies(ctx):
    """同一容器同一出口 IP 恢复，等价于自己续用，不是「第二个客户端」。"""
    if not COOKIES.exists():
        return 0
    try:
        cks = [c for c in json.loads(COOKIES.read_text()) if "huaweicloud" in (c.get("domain") or "")]
        for c in cks:
            if c.get("sameSite") not in ("Strict", "Lax", "None"):
                c.pop("sameSite", None)
            c["expires"] = time.time() + 30 * 86400
        ctx.add_cookies(cks)
        log("已从 cookies.json 恢复 %d 个 cookie" % len(cks))
        return len(cks)
    except Exception as e:
        log("恢复 cookie 失败：%s" % e)
        return 0


def is_done(task):
    if not task:
        return False
    return "done" in (task.get("today_status"),) or "done" in (task.get("record_status"),)


def _read_kv():
    try:
        for c in _CTX.cookies(HARM):
            if c.get("name") == "gh_kv":
                try:
                    return json.loads(unquote(c.get("value") or "%7B%7D"))
                except Exception:
                    return {}
    except Exception:
        pass
    return {}


def _write_kv(obj):
    """用 Playwright 的 cookie API 写 gh_kv，避免在页面上跑 JS（评估调用无超时，容易挂）。"""
    try:
        _CTX.add_cookies([{
            "name": "gh_kv",
            "value": quote(json.dumps(obj, ensure_ascii=False)),
            "domain": ".developer.huaweicloud.com",
            "path": "/",
            "expires": time.time() + 86400,
        }])
        return True
    except Exception as e:
        log("写 gh_kv 失败：%s" % e)
        return False


def arm_userscript(lite=True):
    """把 lite 开关写进共享 cookie（默认顺带清掉上一次的 flow 残留）。"""
    kv = _read_kv()
    kv["lite"] = lite
    kv.pop("flow", None)
    _write_kv(kv)


def clear_flow():
    kv = _read_kv()
    kv.pop("flow", None)
    _write_kv(kv)


def flow_step():
    f = _read_kv().get("flow")
    return f.get("step") if isinstance(f, dict) else None


def pick_case():
    """轮换取一个案例，避免天天同一个。"""
    try:
        data = api(PAGES["harm"], HARM + "/api/cases?page=1&page_size=10")
        cases = data.get("cases") or []
        if not cases:
            return None
        return cases[int(time.strftime("%j")) % len(cases)]
    except Exception as e:
        log("取案例列表失败：%s" % e)
        return None


def case_view_state():
    try:
        task = next((x for x in harmony_tasks() if x.get("task_key") == "case-view-daily"), None)
        return is_done(task), task
    except AuthExpired:
        raise
    except Exception as e:
        log("查浏览任务失败：%s" % e)
        return False, None


def view_case_daily():
    """每日浏览一个鸿蒙案例 10 分：真在盒子里打开案例详情页停留 60 秒（页面自己发心跳）。"""
    done, _ = case_view_state()
    if done:
        log("浏览案例今日已完成，跳过")
        return True
    case = pick_case()
    if not case:
        return False
    url = HARM + "/cases/" + case["id"]
    log("打开案例并停留 60 秒：%s" % (case.get("title") or case["id"]))
    page = PAGES["show"]
    page.bring_to_front()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        log("打开案例页失败：%s" % e)
        return False
    task = None
    nudges = 0
    for i in range(12):
        idle(10)
        done, task = case_view_state()
        if done:
            log("✅ 浏览案例 10 分已到账（页面停留 %d 秒）" % (10 * (i + 1)))
            return True
        if task and task.get("elapsed_seconds"):
            log("停留进度 %ss" % task["elapsed_seconds"])
        if i >= 3:
            # 页面自己的心跳有时只发一次；这里从同一个案例页补一次同源上报，
            # 保证服务端看到的间隔 < max_gap_ms（15s）。页面确实一直开着。
            try:
                page.evaluate(
                    "fetch('/api/growth/tasks/case-view-daily',{credentials:'include'}).then(r=>r.status)")
                nudges += 1
            except Exception:
                pass
    log("停留 120 秒仍未计入（elapsed=%s，补报=%d 次，页面 %s）" % (
        (task or {}).get("elapsed_seconds"), nudges, safe_url(page)))
    return False


def open_trial(page):
    """版本选择页：先点「体验版」卡片，再点底部「立即进入」。

    页面在加载中会换执行上下文，page.evaluate 可能永久挂住（无超时），所以全用 locator。
    """
    try:
        page.wait_for_selector("text=立即进入", timeout=25000, state="visible")
    except Exception as e:
        log("版本选择页没出现「立即进入」：%s" % str(e)[:80])
        return False
    last = ""
    picked = False
    for sel in ('.ver-card:has-text("体验版")', '.ver-name:has-text("体验版")',
                'div:has-text("体验版") >> nth=0'):
        try:
            page.locator(sel).first.click(timeout=5000)
            picked = True
            log("已选中「体验版」")
            break
        except Exception as e:
            last = str(e)[:80]
    if not picked:
        log("选不到体验版卡片：%s" % last)
        return False
    idle(1)
    for sel in ('button.btn-primary:has-text("立即进入")', 'button:has-text("立即进入")'):
        try:
            page.locator(sel).first.click(timeout=6000)
            log("已点击「立即进入」")
            return True
        except Exception as e:
            last = str(e)[:80]
    log("点不到「立即进入」：%s" % last)
    return False


def run_practice():
    """每周云端实践：打开体验版入口，剩下交给注入的脚本。"""
    STATE["practice"] = "running"
    name = "auto-" + time.strftime("%m%d")
    log("云端实践：选体验版 → 立即进入 → 注入脚本接手建项目")
    kv = _read_kv()
    kv["lite"] = True
    kv["flow"] = {"step": "enter", "name": name, "at": int(time.time() * 1000)}
    _write_kv(kv)
    page = PAGES["show"]
    page.bring_to_front()
    try:
        page.goto(PRACTICE_PAGE, wait_until="commit", timeout=45000)
    except Exception as e:
        log("打不开体验版入口：%s" % e)
        STATE["practice"] = "error"
        return False

    if not open_trial(page):
        notify("practice", "云端实践：版本选择页选不到「体验版」或点不到「立即进入」，请人工看一眼",
               once_key="practice-trial")
        STATE["practice"] = "error"
        return False

    deadline = time.time() + PRACTICE_WAIT_MIN * 60
    seen = None
    while time.time() < deadline:
        try:
            cp = next((t for t in harmony_tasks() if t.get("task_key") == "cloud-practice"), None)
            if is_done(cp):
                STATE["practice"] = "done"
                clear_flow()
                log("✅ 云端实践 100 分已完成")
                return True
            step = flow_step()
            if step != seen:
                seen = step
                log("脚本流程：%s" % (step or "（尚未开始，可能按钮文案变了）"))
        except AuthExpired:
            log("轮询时登录态失效")
            return False
        except Exception as e:
            log("轮询异常：%s" % e)
        idle(20)
    STATE["practice"] = "timeout"
    log("等满 %d 分钟未确认到 done，最后流程状态：%s" % (PRACTICE_WAIT_MIN, flow_step()))
    return False


ENTER_JS = """() => {
  const norm = s => (s || '').replace(/\\s+/g, '');
  const btns = [...document.querySelectorAll('button,a,div,span')]
      .filter(b => norm(b.textContent) === '立即进入' && b.offsetParent !== null);
  for (const b of btns) {
    let p = b.parentElement;
    for (let i = 0; i < 6 && p; i++, p = p.parentElement) {
      if (norm(p.textContent).includes('体验版')) { b.click(); return 'clicked'; }
    }
  }
  return btns.length ? 'found_but_no_card' : 'no_button';
}"""


def enter_devspace_daily():
    """体验 AI DevSpace 30 分/天：按任务指引去「AI Agent 开发实践中心」点「前往AI DevSpace实践」。

    实测记账点是 hands-on-agent 站点的 /api/track/aishell_click（页面按钮自己会打），
    不需要真的把 devspace 容器拉起来，也就不消耗核时。
    """
    log("DevSpace：查今日任务状态")
    try:
        recs = grow_tasks().get("records") or []
        hit = next((x for x in recs if x.get("task_tag") == "ai_devspace_try"), None)
        if hit and hit.get("is_finish"):
            log("体验 DevSpace 今日已完成，跳过")
            return True
    except AuthExpired:
        raise
    except Exception as e:
        log("查 DevSpace 任务失败：%s" % e)

    page = PAGES["show"]
    page.bring_to_front()
    log("DevSpace：打开 AI Agent 开发实践中心实践任务区")
    try:
        page.goto(HANDS_ON, wait_until="commit", timeout=45000)
    except Exception as e:
        log("打不开实践中心：%s" % e)
        return False

    clicked = False
    try:
        page.wait_for_selector("text=前往AI DevSpace实践", timeout=30000, state="visible")
        page.locator("text=前往AI DevSpace实践").first.click(timeout=8000)
        clicked = True
        log("已点击「前往AI DevSpace实践」")
    except Exception as e:
        log("点「前往AI DevSpace实践」失败：%s" % str(e)[:90])

    for i in range(6):
        idle(10)
        try:
            recs = grow_tasks().get("records") or []
            hit = next((x for x in recs if x.get("task_tag") == "ai_devspace_try"), None)
            if hit and hit.get("is_finish"):
                log("✅ 体验 DevSpace 30 分已到账")
                return True
        except Exception:
            pass
        if i == 3 and not clicked:
            # 按钮找不到时，打同一支记账接口（页面按钮本身打的就是这个）
            try:
                r = inpage(page, "https://hands-on-agent.developer.huaweicloud.com/api/track/aishell_click",
                           "POST", {})
                log("备用上报 aishell_click → HTTP %s" % r["status"])
            except Exception as e:
                log("备用上报失败：%s" % str(e)[:80])
    log("60 秒内未确认 DevSpace 任务到账")
    return False


GITCODE_API = "https://api.gitcode.com/api/v5"


def _gtoken():
    """令牌来源：环境变量优先，其次 data/gitcode_token 文件（避免写进 compose）。"""
    if GITCODE_TOKEN:
        return GITCODE_TOKEN
    try:
        return (DATA / "gitcode_token").read_text().strip()
    except Exception:
        return ""


def gitcode(path, method="GET"):
    tok = _gtoken()
    if not tok:
        return None
    req = urllib.request.Request(GITCODE_API + path, method=method,
                                 headers={"PRIVATE-TOKEN": tok,
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
            return json.loads(raw) if raw.strip() else True
    except Exception as e:
        log("GitCode %s %s 失败：%s" % (method, path, str(e)[:90]))
        return None


def harm_task(key):
    return next((t for t in harmony_tasks() if t.get("task_key") == key), None)


def harm_submit_check(key):
    """官方记账入口：前端挂载/可见时对 external_check 任务打的就是这一支。"""
    return api(PAGES["harm"], HARM + "/api/growth/tasks/%s/submit" % key, "POST",
               {"case_id": None, "payload": {"action": "check"}})


def _case_repos():
    """鸿蒙案例仓列表：优先用接口，拿不到就用已知的兜底。"""
    out = []
    for size in (50, 10):
        try:
            j = api(PAGES["harm"], HARM + "/api/cases?page=1&page_size=%d" % size)
        except Exception as e:
            log("拉案例列表失败：%s" % str(e)[:80])
            j = None
        rows = j if isinstance(j, list) else ((j or {}).get("cases") or (j or {}).get("records")
                                              or (j or {}).get("items")
                                              or (j or {}).get("data") or [])
        if isinstance(rows, dict):
            rows = rows.get("cases") or rows.get("records") or []
        for r in rows:
            u = (r.get("publicRepo") or r.get("publicRepoGit") or r.get("repo_url") or "").strip()
            if "gitcode.com/" in u:
                out.append(u.split("gitcode.com/")[-1].replace(".git", "").strip("/"))
        if out:
            break
    if not out:
        out = ["harmony-practice-center/HarmonyOS-AtomSer-movie-seat-selection"]
    return list(dict.fromkeys(out))


def star_case_daily():
    """Star 一个鸿蒙案例仓（任务文案原样），再走官方 check 让它记账。"""
    STATE["star"] = "checking"
    t = harm_task("gitcode-star")
    if is_done(t):
        log("Star 任务今日已完成，跳过")
        STATE["star"] = "done"
        return True
    if not _gtoken():
        notify("star", "Star 任务缺 GITCODE_TOKEN（GitCode 访问令牌），无法自动完成", once_key="star-token")
        STATE["star"] = "no_token"
        return False

    starred = gitcode("/user/starred?per_page=100") or []
    have = {r.get("full_name") for r in starred if isinstance(r, dict)}
    repos = _case_repos()
    free = [r for r in repos if r not in have]
    if free:
        repo = free[0]
        log("Star 任务：选未 Star 过的 %s（已 Star %d 个，剩 %d 个可选）" % (repo, len(have), len(free)))
        r = gitcode("/repos/%s/star" % repo, "POST")
    else:
        repo = repos[0]
        log("案例仓都 Star 过了 → 取消再 Star 一次 %s（真实操作，不刷数）" % repo)
        gitcode("/repos/%s/star" % repo, "DELETE")
        idle(2)
        r = gitcode("/repos/%s/star" % repo, "POST")
    if r is None:
        notify("star", "Star %s 失败（接口报错），请看日志" % repo, once_key="star-fail")
        STATE["star"] = "error"
        return False
    log("已 Star：starred=%s star_count=%s" % (r.get("starred"), r.get("star_count")))

    for i in range(20):
        try:
            out = harm_submit_check("gitcode-star")
        except Exception as e:
            log("Star 记账查询失败：%s" % str(e)[:80])
            out = None
        if out and out.get("completed"):
            log("✅ Star 任务 30 分已到账（%s）" % repo)
            STATE["star"] = "done"
            return True
        # 实测 submit 常返回 completed:false 但任务其实已记账，所以直接查任务状态
        if i % 2 == 1:
            try:
                if is_done(harm_task("gitcode-star")):
                    log("✅ Star 任务 30 分已到账（%s，任务状态已 done）" % repo)
                    STATE["star"] = "done"
                    return True
            except Exception:
                pass
        idle(30)
    log("Star 已提交但 10 分钟内未记账（服务端可能还没同步 stargazers）")
    notify("star", "已 Star %s，但服务端 10 分钟未记账，晚点会自己再 check" % repo,
           once_key="star-lag")
    STATE["star"] = "pending"
    return False


# ---------------- 可选的 LLM 接入（控制台配置，落 data/ai_config.json） ----------------

def ai_config():
    """环境变量做初始值，控制台保存的文件覆盖它（控制台改完立刻生效）。"""
    cfg = dict(AI_DEFAULTS)
    env = {"enabled": os.getenv("AI_ENABLED", "") == "1",
           "base": os.getenv("AI_BASE", "").strip(),
           "model": os.getenv("AI_MODEL", "").strip(),
           "key": os.getenv("AI_KEY", "").strip()}
    cfg.update({k: v for k, v in env.items() if v not in ("", False)})
    try:
        disk = json.loads(AI_FILE.read_text())
        if isinstance(disk, dict):
            for k in AI_DEFAULTS:
                if k in disk and disk[k] not in (None, ""):
                    cfg[k] = disk[k]
    except Exception:
        pass
    return cfg


def ai_save(data):
    cfg = ai_config()
    if "enabled" in data:
        cfg["enabled"] = bool(data.get("enabled"))
    for k in ("base", "model"):
        if k in data:
            cfg[k] = str(data.get(k) or "").strip()
    if data.get("key"):
        cfg["key"] = str(data["key"]).strip()
    try:
        cfg["temperature"] = max(0.0, min(2.0, float(data.get("temperature") or cfg.get("temperature") or 0.6)))
    except Exception:
        pass
    try:
        AI_FILE.parent.mkdir(parents=True, exist_ok=True)
        AI_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=1))
        os.chmod(AI_FILE, 0o600)
    except Exception as e:
        log("写 AI 配置失败：%s" % e)
    return cfg


def ai_ready():
    cfg = ai_config()
    return bool(cfg.get("enabled") and cfg.get("base") and cfg.get("model"))


def ai_chat(messages, max_tokens=700, timeout=60):
    """OpenAI 兼容 /chat/completions；只用于生成 Issue 文案，失败一律回落模板。"""
    cfg = ai_config()
    if not (cfg.get("base") and cfg.get("model")):
        raise RuntimeError("AI 未配置接口地址或模型")
    base = cfg["base"].rstrip("/")
    url = base if base.endswith("/chat/completions") else base + "/chat/completions"
    body = {"model": cfg["model"], "messages": messages,
            "temperature": cfg.get("temperature") or 0.6, "max_tokens": max_tokens}
    headers = {"Content-Type": "application/json"}
    if cfg.get("key"):
        headers["Authorization"] = "Bearer %s" % cfg["key"]
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            j = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError("HTTP %s %s" % (e.code, e.read().decode("utf-8", "replace")[:160]))
    return ((j.get("choices") or [{}])[0].get("message") or {}).get("content", "").strip()


# ---------------- AI 云原生开发实践中心（aidevbp） ----------------

def aidev_page():
    page = PAGES.get("aidev")
    try:
        if page is not None and not page.is_closed():
            return page
    except Exception:
        pass
    fresh = _CTX.new_page()
    fresh.goto(AIDEV + "/practices", wait_until="domcontentloaded", timeout=60000)
    PAGES["aidev"] = fresh
    return fresh


def aidev_call(page, path, method="GET", body=None, token=None):
    """站内 API。带 Bearer 时用它，不带就靠 cookie（案例列表就是公开的）。"""
    return page.evaluate(
        """async ([path, method, tok, body]) => {
            try {
                const h = {'Content-Type': 'application/json', 'Accept': 'application/json'};
                if (tok) h['Authorization'] = 'Bearer ' + tok;
                const r = await fetch(path, {method, credentials: 'include', headers: h,
                    body: body ? JSON.stringify(body) : undefined});
                return {status: r.status, text: (await r.text()).slice(0, 60000)};
            } catch (e) { return {status: 0, text: 'FETCH_FAIL ' + e}; }
        }""",
        [path, method, token, body],
    )


def aidev_json(page, path, method="GET", body=None, token=None):
    r = aidev_call(page, path, method, body, token)
    try:
        return json.loads(r["text"])
    except Exception:
        raise RuntimeError("非 JSON HTTP %s %s @ %s" % (r["status"], (r["text"] or "")[:90], path))


def aidev_token(page):
    """站点自己的 JWT 存在 localStorage；没有就用华为云 cookie 换一个（等同首次访问）。"""
    try:
        tok = page.evaluate("() => localStorage.getItem('practicehub.access_token')")
    except Exception:
        tok = None
    if tok:
        return tok
    try:
        info = grow_info()
        j = aidev_json(page, AIDEV_API + "/auth/huawei/eui-session", "POST",
                       {"huawei_cloud_id": info.get("id"),
                        "domain_id": info.get("domain_id"),
                        "username": info.get("domain_name") or "developer"})
        tok = ((j.get("data") or {}) or {}).get("access_token")
        if tok:
            page.evaluate("t => localStorage.setItem('practicehub.access_token', t)", tok)
        return tok
    except Exception as e:
        log("取实践中心 token 失败：%s" % str(e)[:90])
        return None


def _grow_task(tag):
    recs = grow_tasks().get("records") or []
    return next((x for x in recs if x.get("task_tag") == tag), None)


def _aidev_binding(page, token):
    try:
        return (aidev_json(page, AIDEV_API + "/growth/gitcode/binding", token=token).get("data") or {})
    except Exception as e:
        log("查 GitCode 绑定失败：%s" % str(e)[:80])
        return {}


def gitcode_logged_in():
    """判 gitcode.com 网页登录态。
    ★不能用 /api/v5/user 判：该接口不认网页 cookie，匿名访问也回 403
      （body {"error_code":403,"error_code_name":"FORBIDDEN","error_message":"no scopes:read_user"}），
      带 PRIVATE-TOKEN / OAuth Bearer 才 200。前面按 403 判「未登录」属于误判。
    改为：读浏览器上下文里登录后才会有的 HttpOnly 会话 cookie GITCODE_ACCESS_TOKEN
      （+ 非 HttpOnly 的 GitCodeUserName），再看首页 DOM 上有没有这个用户名。
    """
    page = _CTX.new_page()
    try:
        page.goto("https://gitcode.com/", wait_until="domcontentloaded", timeout=45000)
        jars = {}
        for c in _CTX.cookies("https://gitcode.com"):
            jars[c["name"]] = c
        tok = jars.get("GITCODE_ACCESS_TOKEN")
        if not tok:
            return False, "无 GITCODE_ACCESS_TOKEN cookie（网页未登录）"
        exp = tok.get("expires") or -1
        if exp > 0 and exp < time.time():
            return False, "GITCODE_ACCESS_TOKEN 已过期"
        user = (jars.get("GitCodeUserName") or {}).get("value") or ""
        if user:
            try:
                body = (page.inner_text("body") or "")[:30000]
            except Exception:
                body = ""
            if user in body:
                return True, "网页已登录 %s" % user
            return True, "会话 cookie 在（%s），首页未渲染用户名，按已登录继续" % user
        return True, "会话 cookie 在，按已登录继续"
    except Exception as e:
        return False, str(e)[:100]
    finally:
        try:
            page.close()
        except Exception:
            pass


def aidev_bind_gitcode(page):
    """一次性 OAuth：拿 authorize_url → 容器浏览器里点「授权」→ 回跳后确认 bound。"""
    tok = aidev_token(page)
    if not tok:
        return False, "拿不到实践中心 token"
    b = _aidev_binding(page, tok)
    if b.get("bound"):
        return True, "已绑定 %s" % json.dumps(b.get("binding") or {}, ensure_ascii=False)[:140]
    try:
        j = aidev_json(page, AIDEV_API + "/growth/gitcode/authorize", "POST", {}, tok)
    except Exception as e:
        return False, "authorize 失败：%s" % str(e)[:100]
    url = (j.get("data") or {}).get("authorize_url") or j.get("authorize_url")
    if not url:
        return False, "authorize 没返回 authorize_url：%s" % str(j)[:120]
    log("打开 GitCode 授权页：%s" % url[:100])
    oauth = _CTX.new_page()
    try:
        oauth.goto(url, wait_until="domcontentloaded", timeout=60000)
        oauth.bring_to_front()
        for i in range(12):
            idle(2)
            if "code=" in (oauth.url or "") or "callback" in (oauth.url or ""):
                break
            done = False
            for sel in ("button:has-text('同意授权')", "button:has-text('授权')",
                        "a:has-text('同意授权')", "a:has-text('授权')", "text=同意授权"):
                try:
                    el = oauth.locator(sel).first
                    if el.count() and el.is_visible():
                        el.click(timeout=5000)
                        log("已点击 GitCode 授权按钮（%s）" % sel)
                        done = True
                        break
                except Exception:
                    continue
            if done:
                break
        for i in range(10):
            idle(3)
            b = _aidev_binding(page, tok)
            if b.get("bound"):
                log("✅ GitCode 已绑定：%s" % json.dumps(b.get("binding") or {}, ensure_ascii=False)[:160])
                return True, "bound"
        return False, "OAuth 后仍未 bound（末页 %s）" % (oauth.url or "")[:100]
    finally:
        try:
            oauth.close()
        except Exception:
            pass


def _practice_for_repo(page, repo):
    """挑一个引用该仓的实践案例，给 Issue 内容当依据。"""
    try:
        j = aidev_json(page, AIDEV_API + "/practices?page=1&page_size=100")
        items = ((j.get("data") or {}).get("items")) or []
    except Exception:
        return None
    name = repo.split("/")[-1].lower()
    for it in items:
        if name in (it.get("gitcode_repo_url") or "").lower():
            return it
    return items[0] if items else None


def _issue_by_ai(practice, repo):
    """让模型写一条 Issue：要求「标题：xxx」开头 + 空行 + Markdown 正文，避免 JSON 截断。"""
    p = practice or {}
    try:
        sys_p = ("你是资深开发者，正在给一个开源实践项目提一条真实、具体、可执行的 Issue。"
                 "输出格式固定：第一行是「标题：」加不超过 40 字的中文标题，然后空一行，"
                 "之后是 Markdown 正文（含现象/建议、期望结果）。"
                 "不要输出 JSON、不要输出解释或思考过程，不要编造不存在的文件路径、报错日志或版本号。")
        usr = ("仓库：https://gitcode.com/%s\n关联实践案例：%s\n案例简介：%s\n预计耗时：%s\n"
               "请提一条偏向「文档或步骤可执行性」的改进建议。" %
               (repo, p.get("title") or "（未知）", (p.get("description") or "")[:500],
                p.get("estimated_time") or "（未知）"))
        txt = ai_chat([{"role": "system", "content": sys_p}, {"role": "user", "content": usr}],
                      max_tokens=1500)
        if not txt:
            raise RuntimeError("空回复")
        lines = [ln.strip() for ln in txt.replace("\r", "").split("\n")]
        title, body_lines, seen = "", [], False
        for ln in lines:
            m = re.match(r"^\**(?:标题|Title)\**\s*[:：]\s*(.+)$", ln, re.I)
            if m and not seen:
                title = m.group(1).strip(" *`\"'")
                seen = True
                continue
            if seen:
                body_lines.append(ln)
        body = "\n".join(body_lines).strip()
        if not title or len(body) < 20:
            # 兜底：第一行当标题，其余当正文
            raw = [ln for ln in lines if ln]
            if len(raw) >= 2:
                title = title or raw[0][:80].strip(" *`\"'")
                body = body or "\n".join(raw[1:]).strip()
        if len(title) >= 3 and len(body) >= 20:
            log("AI 生成 Issue 文案：%s" % title)
            return title[:80], body
        log("AI 返回内容太短，回落模板")
    except Exception as e:
        log("AI 生成 Issue 失败，回落模板：%s" % str(e)[:100])
    return None


def _issue_by_template(practice, repo):
    p = practice or {}
    title = p.get("title") or "实践案例"
    head = ("建议：为「%s」补充常见环境问题的排障说明" % title)[:78]
    body = ("按实践手册操作 `%s` 时，不同环境（例如无图形界面的服务器、"
            "或依赖版本较旧的发行版）容易卡在环境准备这一步，手册里没有对应的排障入口。\n\n"
            "**建议**\n\n"
            "1. 在手册开头增加「前置条件」清单：所需工具、最低版本、权限要求；\n"
            "2. 增加一节「常见问题」，覆盖路径差异、权限不足、依赖缺失三类情况；\n"
            "3. 给关键命令标注预期的输出，便于读者判断是否执行成功。\n\n"
            "**期望结果**：读者遇到环境差异时能自行定位，而不必中断实践。\n\n"
            "---\n本 Issue 由 growhelper 自动提交，如不需要可直接关闭。" % title)
    return head, body


def gitcode_post(path, body):
    tok = _gtoken()
    if not tok:
        return {"__error": "缺 GITCODE_TOKEN"}
    req = urllib.request.Request(
        GITCODE_API + path, data=json.dumps(body).encode(), method="POST",
        headers={"PRIVATE-TOKEN": tok, "Content-Type": "application/json",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            raw = r.read()
            return json.loads(raw) if raw.strip() else True
    except urllib.error.HTTPError as e:
        return {"__error": "HTTP %s %s" % (e.code, e.read().decode("utf-8", "replace")[:160])}
    except Exception as e:
        return {"__error": str(e)[:120]}


def ai_native_case_daily():
    """体验AI云原生实践案例 30 分/天：真打开一个带【开始实践】的案例，停留满 30 秒再点按钮。"""
    log("AI云原生案例：查今日任务状态")
    try:
        hit = _grow_task("ai_native_daily_case")
        if hit and hit.get("is_finish"):
            log("体验AI云原生实践案例 今日已完成，跳过")
            return True
    except AuthExpired:
        raise
    except Exception as e:
        log("查案例任务失败：%s" % e)

    page = aidev_page()
    page.bring_to_front()
    try:
        j = aidev_json(page, AIDEV_API + "/practices?page=1&page_size=100")
        items = ((j.get("data") or {}).get("items")) or []
    except Exception as e:
        log("拉实践案例列表失败：%s" % str(e)[:90])
        return False
    cands = [it for it in items
             if it.get("status") == "published" and it.get("start_button_enabled")]
    if not cands:
        log("没有找到带【开始实践】的案例")
        return False
    pick = cands[int(time.strftime("%Y%m%d")) % len(cands)]
    log("选中案例：%s（%s）" % (pick.get("title"), pick.get("id")))

    try:
        page.goto("%s/practices/%s" % (AIDEV, pick.get("id")),
                  wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector(".start-button", timeout=40000, state="visible")
    except Exception as e:
        log("打不开案例详情：%s" % str(e)[:90])
        return False

    # 服务端按 dwell_ms 判 30 秒，页面必须在可见状态真停留
    for _ in range(36):
        idle(1)
        try:
            if page.evaluate("() => document.visibilityState") != "visible":
                page.bring_to_front()
        except Exception:
            pass

    try:
        btn = page.locator(".start-button").first
        if btn.get_attribute("disabled") is not None:
            log("【开始实践】按钮不可用（该案例已下线），本轮放弃")
            return False
        btn.click(timeout=12000)
        log("已点击【开始实践】")
    except Exception as e:
        log("点【开始实践】失败：%s" % str(e)[:90])
        return False

    for i in range(9):
        idle(20)
        try:
            hit = _grow_task("ai_native_daily_case")
            if hit and hit.get("is_finish"):
                log("✅ 体验AI云原生实践案例 30 分已到账")
                return True
        except Exception:
            pass
    log("3 分钟内未确认案例任务到账（下轮保活继续查）")
    return False


def ai_native_issue_weekly():
    """给AI云原生开发实践中心提 Issue 60 分/周：先确保 GitCode 绑定，再提一条有依据的 Issue。"""
    log("AI云原生 Issue：查本周状态")
    try:
        hit = _grow_task("ai_native_weekly_issue")
        if hit and hit.get("is_finish"):
            log("AI云原生 Issue 本周已完成，跳过")
            return True
    except AuthExpired:
        raise
    except Exception as e:
        log("查 Issue 任务失败：%s" % e)

    page = aidev_page()
    page.bring_to_front()
    logged, where = gitcode_logged_in()
    if not logged:
        log("GitCode 网页未登录（%s），跳过绑与提交" % where)
        notify("issue",
               "容器里的浏览器还没登录 GitCode，Issue 任务做不了。打开 %s/console →「打开远程桌面」，"
               "在浏览器地址栏打开 gitcode.com 登录一次（用已绑定 GitCode 的账号），"
               "之后程序会自动完成「绑定 GitCode」并每周提一条 Issue" % PUBLIC_URL,
               once_key="aidev-gitcode-login")
        return False
    ok, msg = aidev_bind_gitcode(page)
    if not ok:
        notify("issue",
               "GitCode 还没绑定到 AI 云原生实践中心，Issue 任务做不了（%s）。"
               "打开 %s/console →「打开远程桌面」，在实践中心首页点一次「绑定 GitCode」" % (msg, PUBLIC_URL),
               once_key="aidev-bind")
        return False

    repo = AIDEV_ISSUE_REPO
    practice = _practice_for_repo(page, repo)
    made = _issue_by_ai(practice, repo) if ai_ready() else None
    if not made:
        made = _issue_by_template(practice, repo)
    title, body = made
    log("提交 Issue → %s：%s" % (repo, title))
    res = gitcode_post("/repos/%s/issues" % repo, {"title": title, "body": body})
    if not res or (isinstance(res, dict) and res.get("__error")):
        log("GitCode 提 Issue 失败：%s" % str(res)[:160])
        notify("issue", "GitCode 提 Issue 失败：%s" % str(res)[:120], once_key="aidev-issue-fail")
        return False
    iid = res.get("iid") or res.get("number") or res.get("id") if isinstance(res, dict) else None
    log("✅ 已提交 Issue #%s：%s" % (iid, title))

    for i in range(15):
        idle(20)
        try:
            hit = _grow_task("ai_native_weekly_issue")
            if hit and hit.get("is_finish"):
                log("✅ AI云原生 Issue 60 分已到账")
                return True
        except Exception:
            pass
    log("5 分钟内未确认 Issue 任务到账（下轮保活继续查）")
    return False


def refresh_summary():
    """把任务/积分汇总到 STATE，供 WebUI 面板读取（HTTP 线程不碰 Playwright）。

    返回 "ok" / "auth" / "err"：保活要靠 "auth" 判断会话真死了。以前这里把 401
    吞成 summary.error，面板会一直显示 live，掩盖掉掉登录。
    """
    try:
        info = grow_info()
        grow = grow_tasks().get("records") or []
        harm = harmony_tasks()
    except AuthExpired:
        STATE["summary"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "error": "登录态失效"}
        return "auth"
    except BrowserDead:
        raise
    except Exception as e:
        STATE["summary"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "error": str(e)[:120]}
        return "err"
    rows = []
    for t in grow:
        rows.append({"src": "成长中心", "title": t.get("title"), "points": t.get("points"),
                     "cycle": t.get("cycle_type"), "done": bool(t.get("is_finish")),
                     "tag": t.get("task_tag")})
    for t in harm:
        rows.append({"src": "鸿蒙实践", "title": t.get("name"), "points": t.get("points_hint"),
                     "cycle": t.get("period"), "done": is_done(t), "tag": t.get("task_key")})
    STATE.update(points=info.get("total_points"), user=info.get("domain_name"))
    STATE["tasks"] = rows
    STATE["summary"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "date": time.strftime("%Y-%m-%d"),
                        "done": sum(1 for r in rows if r["done"]), "total": len(rows)}
    return "ok"


def run_daily(today, force=False):
    log("—— 日任务开始 ——" )
    try:
        r = api(PAGES["grow"], BASE + "/user/sign-in", "POST", {}).get("data") or {}
        log("签到返回：%s" % json.dumps(r, ensure_ascii=False)[:160])
    except AuthExpired:
        STATE["state"] = "need_login"
        log("签到失败：登录态失效")
        return
    except Exception as e:
        log("签到失败：%s" % e)
    try:
        view_case_daily()
    except AuthExpired:
        STATE["state"] = "need_login"
        log("浏览案例环节登录态失效")
    except Exception as e:
        log("浏览案例环节异常：%s" % e)
    if os.getenv("DO_DEVSPACE", "1") == "1":
        try:
            enter_devspace_daily()
        except AuthExpired:
            STATE["state"] = "need_login"
            log("DevSpace 环节登录态失效")
        except Exception as e:
            log("DevSpace 环节异常：%s" % e)
    else:
        log("跳过 DevSpace（DO_DEVSPACE=0）")
    if os.getenv("DO_STAR", "1") == "1":
        try:
            star_case_daily()
        except AuthExpired:
            STATE["state"] = "need_login"
            log("Star 环节登录态失效")
        except BrowserDead:
            raise
        except Exception as e:
            log("Star 环节异常：%s" % e)
    else:
        log("跳过 Star 任务（DO_STAR=0）")
    if os.getenv("DO_AIDEV", "1") == "1":
        try:
            ai_native_case_daily()
        except AuthExpired:
            STATE["state"] = "need_login"
            log("AI云原生案例环节登录态失效")
        except BrowserDead:
            raise
        except Exception as e:
            log("AI云原生案例环节异常：%s" % e)
        try:
            ai_native_issue_weekly()
        except AuthExpired:
            STATE["state"] = "need_login"
            log("AI云原生 Issue 环节登录态失效")
        except BrowserDead:
            raise
        except Exception as e:
            log("AI云原生 Issue 环节异常：%s" % e)
    else:
        log("跳过 AI 云原生实践中心任务（DO_AIDEV=0）")
    try:
        tasks = harmony_tasks()
        cp = next((t for t in tasks if t.get("task_key") == "cloud-practice"), None)
        if is_done(cp):
            log("云端实践本周已完成，跳过")
            STATE["practice"] = "done"
        else:
            run_practice()
    except Exception as e:
        log("云端实践检查失败：%s" % e)
    try:
        info = grow_info()
        STATE.update(points=info.get("total_points"), user=info.get("domain_name"))
        log("当前 %s 分" % STATE["points"])
        done = [t.get("title") for t in (grow_tasks().get("records") or []) if t.get("is_finish")]
        log("成长中心已完成 %d 项" % len(done))
        refresh_summary()
        left = [t.get("title") for t in (STATE.get("tasks") or []) if not t.get("done")]
        if left:
            notify("daily", "日任务跑完，仍未完成：%s（%s 分）" % ("、".join(left), STATE.get("points")),
                   once_key="daily-left-" + today)
        else:
            log("✅ 9 项任务全部完成（%s 分）" % STATE.get("points"))
    except Exception as e:
        log("复查失败：%s" % e)
    try:
        grow = {t.get("task_tag"): bool(t.get("is_finish"))
                for t in (grow_tasks().get("records") or [])}
        harm = {t.get("task_key"): (t.get("today_status") or t.get("record_status"))
                for t in harmony_tasks()}
        rep = {"date": today, "points": STATE.get("points"), "grow": grow, "harmony": harm,
               "at": time.strftime("%Y-%m-%d %H:%M:%S")}
        (DATA / ("report_%s.json" % today)).write_text(json.dumps(rep, ensure_ascii=False, indent=1))
        log("已写日报 report_%s.json" % today)
    except Exception as e:
        log("写日报失败：%s" % e)
    if STATE.get("state") == "need_login":
        raise AuthExpired("日任务期间掉登录")


def keepalive():
    info = probe_alive()
    pts = info.get("total_points")
    api(PAGES["grow"], BASE + "/user/tasks", "POST",
        {"show": True, "biz_type": "opc", "page_no": 1, "page_size": 50})
    try:
        harmony_tasks()
    except AuthExpired:
        pass
    except BrowserDead:
        raise
    except Exception as e:
        log("鸿蒙接口异常（不影响保活）：%s" % e)
    if time.time() - LAST_SUMMARY["t"] >= SUMMARY_MIN * 60:
        try:
            if refresh_summary() == "auth":
                raise AuthExpired("汇总任务时 401")
            LAST_SUMMARY["t"] = time.time()
        except AuthExpired:
            raise
        except BrowserDead:
            raise
        except Exception as e:
            log("汇总面板数据失败：%s" % str(e)[:90])
    old = STATE.get("points")
    changed = pts != old
    STATE.update(points=pts, user=info.get("domain_name"), state="live",
                 last=time.strftime("%Y-%m-%d %H:%M:%S"))
    if time.time() - LAST_COOKIE["t"] >= COOKIE_REFRESH_MIN * 60:
        n = refresh_cookies()
        LAST_COOKIE["t"] = time.time()
        if n:
            log("cookie 滑动续期：%d 个（expires → +30 天）" % n)
    cookie_watch()
    dump_cookies(_CTX)
    delta = ""
    if changed and isinstance(pts, int) and isinstance(old, int):
        delta = "（%+d）" % (pts - old)
    log("保活 OK %s 分%s" % (pts, delta))
    return changed


PAGE_HTML = """<!doctype html><html lang=zh><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>华为云成长中心 · 控制台</title>
<style>
:root{--bg:#f6efdd;--card:#fffaf0;--line:#e6d9bd;--fg:#463a29;--dim:#8d7c62;--ok:#2f8f4e;--warn:#b07d12;--bad:#c0392b}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif}
.wrap{max-width:1080px;margin:0 auto;padding:24px 18px 60px}
header{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:18px}
h1{font-size:18px;margin:0;font-weight:600}
#st{font-size:13px;color:var(--dim)}
.dot{width:9px;height:9px;border-radius:50%;display:inline-block;margin-right:6px;background:var(--dim);vertical-align:middle}
#st.live .dot{background:var(--ok);box-shadow:0 0 6px rgba(47,143,78,.55)}
#st.need .dot{background:var(--bad);box-shadow:0 0 6px rgba(192,57,43,.5)}
.spacer{flex:1}
button,.btn{background:#8c6239;color:#fff;border:0;border-radius:6px;padding:7px 13px;font-size:13px;cursor:pointer;text-decoration:none;display:inline-block;font-family:inherit}
button.ghost{background:#fbf4e4;border:1px solid var(--line);color:var(--fg)}button.ghost:hover{background:#f3e8cd}button:hover,.btn:hover{filter:brightness(.94)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:16px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;box-shadow:0 1px 2px rgba(122,101,66,.06)}
.kpi b{display:block;font-size:22px;margin-top:2px;font-weight:600}
.kpi span{color:var(--dim);font-size:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:16px;box-shadow:0 1px 3px rgba(122,101,66,.07)}
.card h2{font-size:12px;margin:0 0 10px;color:var(--dim);font-weight:600;letter-spacing:.06em}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:7px 8px;border-bottom:1px solid var(--line)}
th{color:var(--dim);font-weight:500;font-size:12px}
tr:last-child td{border-bottom:0}
th{background:#fbf4e4}tbody tr:hover td{background:#fdf8ec}.yes{color:var(--ok)}.no{color:var(--warn)}.wait{color:var(--dim)}
pre{background:#f3e8cd;border:1px solid var(--line);border-radius:8px;padding:10px;max-height:300px;overflow:auto;font-size:12px;color:#5b4a33;font-family:ui-monospace,Menlo,Consolas,monospace;margin:0;white-space:pre-wrap}
.alert{background:#fbeedd;border:1px solid #e6cfa9;color:#8a5a1d;border-radius:8px;padding:9px 12px;margin-bottom:8px;font-size:13px}
.alert b{color:#a8601a}
.muted{color:var(--dim);font-size:12px}
.inp{background:#fffdf7;border:1px solid var(--line);border-radius:6px;padding:7px 9px;font:inherit;color:inherit;flex:1;min-width:200px}
.airow{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:9px}
.airow>label{color:var(--dim);font-size:12px;min-width:64px}
label.chk{display:flex;align-items:center;gap:6px;color:var(--fg);font-size:13px;min-width:auto}
</style>
<div class=wrap>
<header>
  <h1>华为云成长中心 · 控制台</h1>
  <span id=st><span class=dot></span><span id=stx>读取中…</span></span>
  <span class=spacer></span>
  <a class=btn id=vnc target=_blank>打开远程桌面</a>
  <button class=ghost id=relogin>重新登录</button>
  <button class=ghost id=star>补 Star 任务</button>
  <button class=ghost id=aidev>补 AI 云原生</button>
  <button id=run>立即跑一次</button>
</header>
<div class=grid id=kpi></div>
<div id=alerts></div>
<div class=card><h2>任务状态</h2>
  <table id=tasks><thead><tr><th>来源</th><th>任务</th><th>分值</th><th>周期</th><th>状态</th></tr></thead><tbody></tbody></table>
  <div class=muted id=tmeta style="margin-top:8px"></div>
</div>
<div class=card><h2>AI 接入（可选 · 只用于生成 Issue 文案）</h2>
  <div class=airow><label>接口地址</label><input class=inp id=ai_base placeholder="https://api.openai.com/v1（任何 OpenAI 兼容端点）"></div>
  <div class=airow><label>模型</label><input class=inp id=ai_model placeholder="gpt-4o-mini / deepseek-v4.1-flash …"></div>
  <div class=airow><label>API Key</label><input class=inp id=ai_key type=password placeholder="留空表示不修改已保存的 Key"></div>
  <div class=airow>
    <label class=chk><input type=checkbox id=ai_on> 启用 AI 生成</label>
    <button id=ai_save>保存配置</button>
    <button class=ghost id=ai_test>测试连接</button>
    <span class=muted id=ai_state>读取中…</span>
  </div>
  <div class=muted>不启用也能正常跑，Issue 内容用内置模板。启用后会把「关联案例的标题与简介」发给所配置的模型，生成一条更具体的建议。</div>
</div>
<div class=card><h2>运行日志</h2><pre id=log></pre></div>
<div class=muted id=foot></div>
</div>
<script>
var $=function(s){return document.querySelector(s)};
function esc(s){return (s==null?'':String(s)).replace(/[&<>]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;'}[c]})}
function load(){
  fetch('/api/summary',{cache:'no-store'}).then(function(r){return r.json()}).then(function(d){
    var st=$('#st');
    st.className = d.state==='live' ? 'live' : (d.state==='need_login' ? 'need' : '');
    $('#stx').textContent = d.state==='live' ? ('在线 · '+(d.user||'')) :
        (d.state==='need_login' ? '需要人工登录' : ('运行中（'+d.state+'）'));
    var s=d.summary||{};
    var cells=[['当前积分', d.points==null?'—':d.points],
               ['今日完成', s.total?((s.done||0)+' / '+s.total):'—'],
               ['最后保活', (d.last||'—').slice(11)],
               ['数据时间', (s.at||'—').slice(11)]];
    $('#kpi').innerHTML=cells.map(function(x){
      return '<div class=kpi><span>'+x[0]+'</span><b>'+esc(x[1])+'</b></div>'}).join('');
    $('#alerts').innerHTML=(d.alerts||[]).slice(0,3).map(function(a){
      return '<div class=alert><b>'+esc(a.kind)+'</b> '+esc(a.text)+' <span class=muted>'+esc(a.at)+'</span></div>'}).join('');
    var rows=(d.tasks||[]).map(function(t){
      return '<tr><td class=wait>'+esc(t.src)+'</td><td>'+esc(t.title)+'</td><td>'+esc(t.points)+
             '</td><td class=wait>'+esc(t.cycle)+'</td><td class="'+(t.done?'yes':'no')+'">'+
             (t.done?'已完成':'未完成')+'</td></tr>'}).join('');
    $('#tasks tbody').innerHTML = rows || '<tr><td colspan=5 class=wait>还没拿到任务数据</td></tr>';
    $('#tmeta').textContent = s.error ? ('汇总失败：'+s.error) : (s.at ? ('数据时间 '+s.at) : '');
    $('#log').textContent=(d.log||[]).join('\\n');
    $('#foot').textContent='每 15 秒自动刷新 · JSON: /status · /api/summary';
    $('#vnc').href=location.origin+'/vnc.html?autoconnect=1&resize=scale';
  }).catch(function(e){ $('#stx').textContent='面板连不上容器'; });
}
function post(p){
  fetch(p,{method:'POST'}).then(function(r){return r.json()}).then(function(j){
    if(j && j.queued===false){ alert(j.reason||'已被拒绝') } else { load() }
  }).catch(function(){ load() });
}
$('#run').onclick=function(){post('/run')};
$('#relogin').onclick=function(){post('/relogin')};
$('#star').onclick=function(){post('/star')};
$('#aidev').onclick=function(){post('/aidev')};
function loadAI(){
  fetch('/api/ai',{cache:'no-store'}).then(function(r){return r.json()}).then(function(d){
    $('#ai_base').value=d.base||''; $('#ai_model').value=d.model||''; $('#ai_on').checked=!!d.enabled;
    var s=d.enabled?(d.has_key?'已启用':'已启用，但缺 API Key'):'未启用';
    if(d.last&&d.last.at){s+=' · 最近测试 '+String(d.last.at).slice(11)+' '+(d.last.ok?'成功':'失败')}
    $('#ai_state').textContent=s;
  }).catch(function(){ $('#ai_state').textContent='读取失败' });
}
$('#ai_save').onclick=function(){
  fetch('/api/ai',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({enabled:$('#ai_on').checked,base:$('#ai_base').value,
                         model:$('#ai_model').value,key:$('#ai_key').value})})
  .then(function(r){return r.json()}).then(function(){ $('#ai_key').value=''; loadAI() })
  .catch(function(){ $('#ai_state').textContent='保存失败' });
};
$('#ai_test').onclick=function(){
  $('#ai_state').textContent='测试中…';
  fetch('/api/ai/test',{method:'POST'}).then(function(r){return r.json()}).then(function(d){
    if(d.ok){ $('#ai_state').textContent='连接正常：'+d.reply; loadAI() }
    else { $('#ai_state').textContent='失败：'+(d.error||'未知错误') }
  }).catch(function(){ $('#ai_state').textContent='测试请求失败' });
};
loadAI();
load();setInterval(load,15000);
</script>"""



class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body, ctype="application/json; charset=utf-8", code=200):
        raw = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(raw)

    # ---- 单端口：/console 控制台、/vnc.html + /websockify 反代到容器内 websockify ----
    def _backend(self):
        host, _, port = VNC_HOSTPORT.rpartition(":")
        return host or "127.0.0.1", int(port)

    def _proxy_http(self):
        """把 noVNC 的静态资源（vnc.html / app/* / core/* / vendor/*）原样反代回来。"""
        host, port = self._backend()
        try:
            conn = http.client.HTTPConnection(host, port, timeout=15)
            conn.request("GET", self.path, headers={"Host": "%s:%d" % (host, port)})
            resp = conn.getresponse()
            body = resp.read()
        except Exception as e:
            self._send(json.dumps({"error": "vnc backend 不可用：%s" % str(e)[:120]}, ensure_ascii=False), code=502)
            return
        try:
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() in ("transfer-encoding", "connection", "content-length", "keep-alive"):
                    continue
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _relay_ws(self):
        """WebSocket 升级请求：原样透传给容器内 websockify，然后双向裸转发。"""
        host, port = self._backend()
        try:
            backend = socket.create_connection((host, port), timeout=10)
        except Exception as e:
            self._send(json.dumps({"error": "websockify 不可达：%s" % str(e)[:120]}, ensure_ascii=False), code=502)
            return
        head = "%s %s %s\r\n" % (self.command, self.path, self.request_version)
        head += "".join("%s: %s\r\n" % (k, v) for k, v in self.headers.items()) + "\r\n"
        try:
            backend.sendall(head.encode("latin-1"))
        except Exception as e:
            log("WS 握手中转失败：%s" % str(e)[:110])
            try:
                backend.close()
            except Exception:
                pass
            return

        def pump(src, dst):
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except Exception:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except Exception:
                    pass

        t = threading.Thread(target=pump, args=(self.connection, backend), daemon=True)
        t.start()
        pump(backend, self.connection)
        t.join(timeout=2)
        try:
            backend.close()
        except Exception:
            pass
        self.close_connection = True

    def do_GET(self):
        if self.path.startswith("/eval"):
            q = parse_qs(urlparse(self.path).query)
            self._send(json.dumps(self._eval(q.get("t", ["harm"])[0], q.get("js", [""])[0]),
                                  ensure_ascii=False, default=str))
            return
        if self.path.startswith("/api/ai"):
            cfg = ai_config()
            self._send(json.dumps({"enabled": bool(cfg.get("enabled")), "base": cfg.get("base") or "",
                                   "model": cfg.get("model") or "", "has_key": bool(cfg.get("key")),
                                   "last": AI_LAST}, ensure_ascii=False))
            return
        if self.path.startswith("/api/summary"):
            self._send(json.dumps({
                "state": STATE.get("state"), "user": STATE.get("user"),
                "points": STATE.get("points"), "last": STATE.get("last"),
                "practice": STATE.get("practice"), "star": STATE.get("star"),
                "summary": STATE.get("summary") or {}, "tasks": STATE.get("tasks") or [],
                "alerts": STATE.get("alerts") or [], "log": STATE.get("log") or [],
                "vnc_port": VNC_PORT,
            }, ensure_ascii=False))
            return
        if self.path.startswith("/status"):
            self._send(json.dumps(STATE, ensure_ascii=False, indent=1))
            return
        path = urlparse(self.path).path
        if path == "/" or path == "/index.html":
            self.send_response(302)
            self.send_header("Location", "/console")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path.rstrip("/") == "/console":
            self._send(PAGE_HTML, "text/html; charset=utf-8")
            return
        # 其余路径都属于 noVNC（/vnc.html 及其静态资源、/websockify 的 WS 升级）
        if (self.headers.get("Upgrade") or "").lower() == "websocket":
            self._relay_ws()
        else:
            self._proxy_http()

    def do_POST(self):
        if self.path.startswith("/api/ai"):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            test = self.path.startswith("/api/ai/test")
            if test:
                try:
                    cfg = ai_config()
                    txt = ai_chat([{"role": "user",
                                    "content": "只回复两个字：通了"}], max_tokens=24, timeout=30)
                    AI_LAST.update(at=time.strftime("%Y-%m-%d %H:%M:%S"), ok=True,
                                   msg="%s / %s" % (cfg.get("model"), (txt or "")[:40]))
                    self._send(json.dumps({"ok": True, "reply": (txt or "")[:80]},
                                          ensure_ascii=False))
                except Exception as e:
                    AI_LAST.update(at=time.strftime("%Y-%m-%d %H:%M:%S"), ok=False, msg=str(e)[:160])
                    self._send(json.dumps({"ok": False, "error": str(e)[:200]}, ensure_ascii=False))
                return
            try:
                data = json.loads(raw or b"{}")
                if not isinstance(data, dict):
                    data = {}
            except Exception:
                data = {}
            cfg = ai_save(data)
            self._send(json.dumps({"ok": True, "enabled": bool(cfg.get("enabled")),
                                   "has_key": bool(cfg.get("key")),
                                   "model": cfg.get("model") or ""}, ensure_ascii=False))
            return
        if self.path.startswith("/alert-test"):
            ok = notify("test", "这是一条测试告警：webhook 通了（%s）" % (ALERT_KIND or "json"))
            self._send(json.dumps({"sent": bool(ok), "webhook": bool(ALERT_WEBHOOK),
                                   "kind": ALERT_KIND}, ensure_ascii=False))
            return
        if self.path.startswith("/aidev"):
            with JOB_CV:
                JOBS.append({"kind": "aidev", "result": None, "done": False})
                JOB_CV.notify_all()
            self._send('{"queued":true,"note":"会真打开案例详情停留 30 秒并点【开始实践】；Issue 走 GitCode 接口"}')
            return
        if self.path.startswith("/star"):
            with JOB_CV:
                JOBS.append({"kind": "star", "result": None, "done": False})
                JOB_CV.notify_all()
            self._send('{"queued":true,"note":"Star 会真点一次任务按钮对应的仓库"}')
            return
        if self.path.startswith("/relogin"):
            if "force=1" in self.path and os.getenv("BOX_DEBUG", "0") == "1":
                with JOB_CV:
                    JOBS.append({"kind": "relogin", "force": True, "result": None, "done": False})
                    JOB_CV.notify_all()
                self._send('{"queued":true,"force":true}')
                return
            with JOB_CV:
                JOBS.append({"kind": "relogin", "result": None, "done": False})
                JOB_CV.notify_all()
            self._send('{"queued":true}')
            return
        if self.path.startswith("/run"):
            if BUSY or any(j.get("kind") == "run" for j in JOBS):
                self._send('{"queued":false,"reason":"已有日任务在跑，等它结束"}')
                return
            with JOB_CV:
                JOBS.append({"kind": "run", "force": True, "result": None, "done": False})
                JOB_CV.notify_all()
            self._send('{"queued":true}')
            return
        if self.path.startswith("/eval"):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                body = {}
            self._send(json.dumps(self._eval(body.get("t", "harm"), body.get("js", "")),
                                  ensure_ascii=False, default=str))
            return
        self._send('{"error":"not found"}', code=404)

    def _eval(self, target, js):
        if os.getenv("BOX_DEBUG", "0") != "1":
            return {"ok": False, "error": "BOX_DEBUG=0"}
        out = submit_eval(target, js)
        out["tab"] = target
        return out


def serve_status():
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


def bye(signum, frame):
    try:
        if _CTX is not None:
            dump_cookies(_CTX)
            _CTX.storage_state(path=str(DATA / "box-state.json"))
            _CTX.close()
    except Exception:
        pass
    log("收到信号 %s，退出" % signum)
    sys.exit(0)


def wait_login():
    """掉登录后的自愈循环。

    顺序是「先自动重登，重登也失败才告警」——以前是第一眼 401 就推送，
    于是网关抖一下就误报（2026-11-28 11:50 那次，用户去看时登录其实好好的）。
    现在要求：连续 3 轮探活都失败，或本轮已经尝试过重登且失败，才推告警。
    """
    fails = 0
    while True:
        try:
            info = probe_alive(tries=2)
            STATE.update(state="live", user=info.get("domain_name"), points=info.get("total_points"))
            log("登录态有效：%s / %s 分" % (STATE["user"], STATE["points"]))
            if fails:
                log("✅ 登录态自愈：之前 %d 轮探活误判，实际会话正常，未做任何登录动作" % fails)
            dump_cookies(_CTX)
            try:
                refresh_summary()
            except Exception as e:
                log("汇总面板数据失败：%s" % str(e)[:90])
            return True
        except AuthExpired as e:
            fails += 1
            if STATE["state"] != "need_login":
                STATE["state"] = "need_login"
                log("探活未登录（%s）→ 进入自愈流程" % str(e)[:90])
                _c, _e = sso_cip(), egress_ip()
                log("掉登录取证：SSO 绑定 IP=%s，当前出口 IP=%s%s"
                    % (_c or "?", _e or "?",
                       "（IP 变了 → 服务端会当成第二客户端）" if _c and _e and _c != _e else ""))
            tried = False
            if time.time() - LOGIN_TRY["last"] > 1200:
                LOGIN_TRY["last"] = time.time()
                tried = True
                log("自动重登（第 %d 轮失败后触发）" % fails)
                try:
                    if auto_relogin():
                        fails = 0
                        continue
                except BrowserDead:
                    raise
                except Exception as ex:
                    log("自动登录异常：%s" % str(ex)[:110])
            if tried or fails >= 3:
                notify("login",
                       "登录态连续 %d 轮探活失败，自动重登也没成功。打开控制台 %s/console →「打开远程桌面」手动登录一次"
                       % (fails, PUBLIC_URL), once_key="need-login")
            else:
                log("暂不告警：第 %d 轮失败，先重试（可能是瞬时误报）" % fails)
        except BrowserDead:
            raise
        except Exception as e:
            log("探活异常（不计入掉登录）：%s" % str(e)[:110])
        idle(POLL_SEC)


def main():
    global _CTX, BUSY
    DATA.mkdir(parents=True, exist_ok=True)
    load_alerts()
    threading.Thread(target=serve_status, daemon=True).start()
    threading.Thread(target=watchdog, daemon=True).start()
    log("growhelper %s 启动：显示 :99，noVNC 内部 :%s，对外单端口 :%d（/console 控制台，/vnc.html 远程桌面）"
        % (VERSION, VNC_PORT, PORT))

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE),
            headless=False,
            viewport=None,
            ignore_default_args=["--enable-automation"],
            args=["--start-maximized", "--no-first-run", "--no-default-browser-check",
                  # 容器里没有 gnome-keyring/kwallet，Chromium 的 auto 模式会去连 DBus、
                  # 然后认定「密码库不可用」，已保存的密码就永远填不出来。固定 basic
                  # 才用固定 key 解密（实测 Login Data 那条记录能解出明文）。
                  "--password-store=basic",
                  "--disable-blink-features=AutomationControlled", "--lang=zh-CN"],
        )
        _CTX = ctx
        try:
            ctx.set_default_timeout(30000)
            ctx.set_default_navigation_timeout(45000)
        except Exception:
            pass
        ctx.add_init_script(GM_SHIM)
        try:
            ctx.add_init_script(SCRIPT.read_text())
            log("已注入用户脚本 %s" % SCRIPT.name)
        except Exception as e:
            log("注入脚本失败（继续跑）：%s" % e)

        restore_cookies(ctx)

        show = ctx.pages[0] if ctx.pages else ctx.new_page()
        growp = ctx.new_page()
        harmp = ctx.new_page()
        PAGES.update(show=show, grow=growp, harm=harmp)

        for page, url in ((growp, GROW), (harmp, HARMONY)):
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
            except Exception as e:
                log("打开 %s 失败：%s" % (url, e))
        try:
            show.goto(GROW, wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            log("打开登录页失败：%s" % e)
        show.bring_to_front()

        try:
            wait_login()
            last_keep = 0.0
            while True:
                today = time.strftime("%Y-%m-%d")
                hhmm = time.strftime("%H:%M")
                if daily_done_date() != today and hhmm >= RUN_AT:
                    BUSY = True
                    try:
                        run_daily(today)
                        mark_daily_done(today)
                    except AuthExpired:
                        STATE["state"] = "need_login"
                        log("日任务遇到掉登录 → 进入等待/自动重登，恢复后会补跑")
                        BUSY = False
                        wait_login()
                        continue
                    except BrowserDead:
                        raise
                    except Exception as e:
                        log("日任务异常：%s" % str(e)[:160])
                    finally:
                        BUSY = False
                if time.time() - last_keep >= KEEPALIVE_MIN * 60:
                    try:
                        keepalive()
                    except AuthExpired:
                        STATE["state"] = "need_login"
                        log("保活发现掉登录 → 尝试自动重登")
                        wait_login()
                    except BrowserDead:
                        raise
                    except Exception as e:
                        log("保活异常：%s" % e)
                    last_keep = time.time()
                idle(30)
        except BrowserDead as e:
            log("浏览器已不可用（%s）→ 退出进程让容器重启" % str(e)[:120])
            try:
                if _CTX is not None:
                    dump_cookies(_CTX)
            except Exception:
                pass
            os._exit(1)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)
    main()
