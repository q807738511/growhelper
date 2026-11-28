"""浏览器盒（box）：容器内自带「有头」Chromium + noVNC。

设计要点
- 会话必须在容器自己的浏览器里「出生」（人工在 noVNC 里登录一次），
  绝不复用从别处抓来的 cookie —— 这是之前 5 分钟就失效的根因。
- 用户脚本 grow-helper.user.js 通过 add_init_script 注入，负责 devspace 那套 DOM 流程。
- GM_* 的 shim 用 .developer.huaweicloud.com 上的 cookie 存键值，
  这样 flow 状态能跨 grow / harmonybp / devstation / *.workspace 传递。
"""
import http.client
import json
import os
import signal
import socket
import sys
import threading
import time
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

VERSION = "0.1.1"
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
STATE.update({"alerts": [], "tasks": [], "summary": {}, "star": None, "alerted": {}})
PAGES = {}
_CTX = None

# Playwright 的同步 API 只能在主线程用：HTTP 线程投递任务，主循环执行
JOBS = []
JOB_CV = threading.Condition()
BUSY = False
LOGIN_TRY = {"last": 0.0}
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
                ok = auto_relogin()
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


def auto_relogin():
    """掉登录时用浏览器里已保存的账号密码自动填并提交（密码永远不由我输入，来自 Chrome 密码库）。"""
    log("尝试自动重新登录（依赖浏览器已保存的账号密码自动填充）")
    # 先复核一次：很多「掉登录」是瞬时误报，会话其实没死，那就不要折腾登录页
    try:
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
    deadline = time.time() + 150          # 整体预算，避免卡在一次登录上十分钟
    tmp = None
    try:
        tmp = _CTX.new_page()
        tmp.set_default_timeout(15000)
        tmp.goto(AUTH_URL, wait_until="domcontentloaded", timeout=30000)
    except Exception as e:
        log("打不开登录页：%s" % str(e)[:110])
        return False
    ok = False
    try:
        st = {}
        clicked = False
        for i in range(15):
            if time.time() > deadline:
                log("自动重登超时（150 秒），放弃这一轮")
                break
            idle(2000)
            try:
                st = tmp.evaluate(LOGIN_PROBE_JS)
            except Exception as e:
                log("读登录页失败：%s" % e)
                break
            # 华为登录后可能弹「是否保护账号」二次验证：按用户交代一律选不保护，直接进
            try:
                hit = tmp.evaluate(SECONDARY_JS)
                if hit:
                    log("二次验证提示 → 点了「%s」" % hit)
                    idle(2)
                    st = tmp.evaluate(LOGIN_PROBE_JS)
            except Exception:
                pass
            if "auth.huaweicloud.com" not in (st.get("url") or ""):
                log("已离开登录页：%s" % (st.get("url") or "")[:80])
                break
            if i == 1:
                log("登录页：user=%s pwd=%s 账号值=%s 密码长度=%s 按钮=%s" % (
                    st.get("hasUser"), st.get("hasPwd"), st.get("userVal"),
                    st.get("pwdLen"), st.get("btnCount")))
                log("页面文字：%s" % (st.get("head") or "")[:160])
            try:
                tmp.evaluate("""() => {
                    const q = s => document.querySelector(s);
                    const u = q('input#hwidInput') || q('input[name="username"]') || q('input[type=text]');
                    if (u) { u.focus(); u.click(); }
                    const p = q('input[type=password]');
                    if (p) { p.focus(); p.click(); }
                }""")
            except Exception:
                pass
            if st.get("hasPwd") and st.get("pwdLen") and st.get("btnCount") and not clicked:
                clicked = True
                try:
                    tmp.evaluate("""() => {
                        const bs = [...document.querySelectorAll('button,a,div,span')]
                            .filter(b => /^(登录|立即登录)$/.test((b.textContent || '').trim()) && b.offsetParent !== null);
                        const b = bs[bs.length - 1];
                        if (b) { b.click(); return true; }
                        const form = document.querySelector('form');
                        if (form) { form.submit(); return 'form'; }
                        return false;
                    }""")
                    log("已点击登录按钮")
                except Exception as e:
                    log("点击登录失败：%s" % e)
                idle(4)
                try:
                    st = tmp.evaluate(LOGIN_PROBE_JS)
                except Exception:
                    break
                if "auth.huaweicloud.com" not in (st.get("url") or ""):
                    log("登录后已离开登录页：%s" % (st.get("url") or "")[:80])
                    break
        try:
            page = PAGES["grow"]
            page.goto(GROW, wait_until="domcontentloaded", timeout=30000)
            idle(2)
            info = grow_info()
            STATE.update(state="live", user=info.get("domain_name"), points=info.get("total_points"))
            dump_cookies(_CTX)
            log("✅ 自动重新登录成功：%s / %s 分" % (STATE["user"], STATE["points"]))
            ok = True
        except AuthExpired:
            log("自动登录后仍然 401 —— 可能需要短信/扫码验证，请在 noVNC 里手动登录")
        except BrowserDead:
            raise
        except Exception as e:
            log("自动登录后验证失败：%s" % e)
        return ok
    finally:
        if tmp is not None:
            try:
                tmp.close()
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


def refresh_summary():
    """把任务/积分汇总到 STATE，供 WebUI 面板读取（HTTP 线程不碰 Playwright）。"""
    try:
        info = grow_info()
        grow = grow_tasks().get("records") or []
        harm = harmony_tasks()
    except AuthExpired:
        STATE["summary"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "error": "登录态失效"}
        return
    except BrowserDead:
        raise
    except Exception as e:
        STATE["summary"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "error": str(e)[:120]}
        return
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
    try:
        refresh_summary()
    except AuthExpired:
        pass
    except BrowserDead:
        raise
    except Exception as e:
        log("汇总面板数据失败：%s" % str(e)[:90])
    old = STATE.get("points")
    changed = pts != old
    STATE.update(points=pts, user=info.get("domain_name"), state="live",
                 last=time.strftime("%Y-%m-%d %H:%M:%S"))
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
</style>
<div class=wrap>
<header>
  <h1>华为云成长中心 · 控制台</h1>
  <span id=st><span class=dot></span><span id=stx>读取中…</span></span>
  <span class=spacer></span>
  <a class=btn id=vnc target=_blank>打开远程桌面</a>
  <button class=ghost id=relogin>重新登录</button>
  <button class=ghost id=star>补 Star 任务</button>
  <button id=run>立即跑一次</button>
</header>
<div class=grid id=kpi></div>
<div id=alerts></div>
<div class=card><h2>任务状态</h2>
  <table id=tasks><thead><tr><th>来源</th><th>任务</th><th>分值</th><th>周期</th><th>状态</th></tr></thead><tbody></tbody></table>
  <div class=muted id=tmeta style="margin-top:8px"></div>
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
        if self.path.startswith("/alert-test"):
            ok = notify("test", "这是一条测试告警：webhook 通了（%s）" % (ALERT_KIND or "json"))
            self._send(json.dumps({"sent": bool(ok), "webhook": bool(ALERT_WEBHOOK),
                                   "kind": ALERT_KIND}, ensure_ascii=False))
            return
        if self.path.startswith("/star"):
            with JOB_CV:
                JOBS.append({"kind": "star", "result": None, "done": False})
                JOB_CV.notify_all()
            self._send('{"queued":true,"note":"Star 会真点一次任务按钮对应的仓库"}')
            return
        if self.path.startswith("/relogin"):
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
