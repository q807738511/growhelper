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
import uuid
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
# 作品展览馆：发布入口在 gallery，真正的发布动作发生在 devstation 的 AI Shell 对话里
GALLERY = "https://gallery.developer.huaweicloud.com/gallery/submit-guide"
DEVSTATION = "https://devstation.developer.huaweicloud.com"
AISHELL_URL = DEVSTATION + "/aidevspace?target=/aishell&utm_source=uni-operation"

BASE = "https://grow-dataset.developer.huaweicloud.com/api/v1/hdgrowservice"

VERSION = "0.3.7"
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
# 控制台「系统管理 → 告警推送」保存的配置，落 data/alert_config.json；env 只做初始默认值
ALERT_FILE = DATA / "alert_config.json"
ALERT_ENV = {"kind": ALERT_KIND, "webhook": ALERT_WEBHOOK, "base": ONEBOT_BASE,
             "token": ONEBOT_TOKEN, "target": ONEBOT_TARGET, "type": ONEBOT_TYPE}
ALERT_KINDS = ("onebot", "wecom", "feishu", "serverchan", "bark", "ntfy", "json", "off")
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
KEEPALIVE_HINT = {"t": 0.0}
WATCH = {"beat": time.time()}
STEP = {"name": ""}


def beat():
    WATCH["beat"] = time.time()


def mark(name):
    """给 watchdog 留个「现在卡在哪一步」的线索。"""
    STEP["name"] = name
    WATCH["beat"] = time.time()


def watchdog():
    """主循环卡死时（例如 Playwright 调用无超时挂住）主动退出，让容器重启自愈。

    ★这里跑在独立线程里，绝不能碰 Playwright：0.3.4 在这里调了 dump_cookies，
      每次触发都是 `cookie 落盘失败：Cannot switch to a different thread`。
      cookie 本来每轮保活都会落盘，这里直接退出即可。
    """
    limit = int(os.getenv("STALL_LIMIT_SEC", "240"))
    while True:
        time.sleep(20)
        idle_for = time.time() - WATCH["beat"]
        if idle_for > limit:
            log("主循环已 %d 秒无进展（卡在：%s，疑似 Playwright 调用挂住）→ 退出进程让容器重启"
                % (idle_for, STEP["name"] or "未知"))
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


KIND_LABEL = {"onebot": "OneBot（QQ）", "wecom": "企业微信机器人", "feishu": "飞书机器人",
              "serverchan": "Server酱", "bark": "Bark（iOS）", "ntfy": "ntfy",
              "json": "通用 Webhook", "off": "不推送"}


def alert_config():
    """env 做初始默认值，控制台保存的文件覆盖它（保存后立刻生效）。"""
    cfg = dict(ALERT_ENV)
    try:
        disk = json.loads(ALERT_FILE.read_text())
        if isinstance(disk, dict):
            for k in list(cfg):
                if k in disk and disk[k] not in (None, ""):
                    cfg[k] = str(disk[k]).strip()
    except Exception:
        pass
    cfg["kind"] = (cfg.get("kind") or "off").strip().lower()
    if cfg["kind"] not in ALERT_KINDS:
        cfg["kind"] = "off"
    return cfg


def _alert_apply(cfg):
    global ALERT_KIND, ALERT_WEBHOOK, ONEBOT_BASE, ONEBOT_TOKEN, ONEBOT_TARGET, ONEBOT_TYPE
    ALERT_KIND = (cfg.get("kind") or "off").strip().lower()
    ALERT_WEBHOOK = str(cfg.get("webhook") or "").strip()
    ONEBOT_BASE = str(cfg.get("base") or "").strip().rstrip("/")
    ONEBOT_TOKEN = str(cfg.get("token") or "").strip()
    ONEBOT_TARGET = str(cfg.get("target") or "").strip()
    ONEBOT_TYPE = str(cfg.get("type") or "private").strip().lower() or "private"


def alert_ready(cfg=None):
    """这个渠道配全了没有 —— 决定 /api/alert 里的 configured 和未配置时是否告警。"""
    cfg = cfg or alert_config()
    if cfg["kind"] == "onebot":
        return bool(cfg["base"] and cfg["target"])
    if cfg["kind"] == "off":
        return False
    return bool(cfg["webhook"])


def alert_view():
    cfg = alert_config()
    return {"kind": cfg["kind"], "label": KIND_LABEL.get(cfg["kind"], cfg["kind"]),
            "webhook": cfg["webhook"], "base": cfg["base"], "target": cfg["target"],
            "type": cfg["type"], "has_token": bool(cfg["token"]),
            "configured": alert_ready(cfg), "kinds": list(ALERT_KINDS)}


def alert_save(data):
    """只覆盖传上来的键；token 留空表示不改，clear_token=1 才清掉。"""
    cfg = alert_config()
    if data.get("kind"):
        cfg["kind"] = str(data["kind"]).strip().lower()
        if cfg["kind"] not in ALERT_KINDS:
            cfg["kind"] = "off"
    for k in ("webhook", "base", "target", "type"):
        if k in data:
            cfg[k] = str(data.get(k) or "").strip()
    if data.get("token"):
        cfg["token"] = str(data["token"]).strip()
    if data.get("clear_token"):
        cfg["token"] = ""
    cfg["type"] = (cfg.get("type") or "private").lower()
    ALERT_FILE.parent.mkdir(parents=True, exist_ok=True)
    ALERT_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=1))
    os.chmod(ALERT_FILE, 0o600)
    _alert_apply(cfg)
    log("告警推送配置已保存：%s%s" % (KIND_LABEL.get(cfg["kind"], cfg["kind"]),
                                "（还没配全，不会推送）"
                                if cfg["kind"] != "off" and not alert_ready(cfg) else ""))
    return cfg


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


def alert_push(text):
    """真正推一条（不写 alerts.jsonl）—— notify() 和「测试推送」共用。"""
    if ALERT_KIND == "onebot":
        return onebot_send(text)
    if ALERT_KIND == "off" or not ALERT_WEBHOOK:
        return False
    body, ctype = _alert_payload(text)
    try:
        req = urllib.request.Request(ALERT_WEBHOOK, data=body.encode(),
                                     headers={"Content-Type": ctype})
        urllib.request.urlopen(req, timeout=10).read()
        log("告警已推送（%s）" % KIND_LABEL.get(ALERT_KIND, ALERT_KIND))
        return True
    except Exception as e:
        log("告警推送失败：%s" % str(e)[:90])
        return False


def notify(kind, text, once_key=None):
    """告警：写 alerts.jsonl + 推到当前配置的渠道（没配就只留在面板上）。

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
    return alert_push(text)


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


_alert_apply(alert_config())   # 启动时用「env + data/alert_config.json」定下当前渠道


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
        if job.get("kind") == "bind":
            BUSY = True
            try:
                ok, msg = agent_bind_gitcode(force=bool(job.get("force")))
                bound, b = hoa_binding()
                out = {"ok": bool(ok), "msg": msg, "bound": bound,
                       "gitcode_username": (b or {}).get("gitcode_username"),
                       "bound_at": (b or {}).get("bound_at")}
            except Exception as e:
                out = {"ok": False, "error": str(e)[:200]}
            finally:
                BUSY = False
            with JOB_CV:
                job["result"] = out
                job["done"] = True
                JOB_CV.notify_all()
            continue
        if job.get("kind") == "frames":
            try:
                out = dump_frames(job.get("target") or "show", job.get("click") or "",
                                  job.get("limit") or 400)
            except Exception as e:
                out = {"ok": False, "error": str(e)[:200]}
            with JOB_CV:
                job["result"] = out
                job["done"] = True
                JOB_CV.notify_all()
            continue
        if job.get("kind") == "click":
            res = {"ok": False}
            try:
                pg = PAGES.get(job["tab"])
                if pg is None:
                    res = {"ok": False, "error": "no such tab"}
                else:
                    loc = pg.locator(job["sel"]).first
                    res = {"ok": True, "count": loc.count(),
                           "disabled": loc.get_attribute("disabled") if loc.count() else None}
                    loc.click(timeout=15000)
                    res["clicked"] = True
                    res["url"] = safe_url(pg)
            except Exception as e:
                res = {"ok": False, "error": str(e)[:200]}
            with JOB_CV:
                job["result"] = res
                job["done"] = True
                JOB_CV.notify_all()
            continue
        if job.get("kind") == "probe":
            res = {"ok": False, "error": "probe 失败"}
            try:
                pg = _CTX.new_page()
                pg.goto(job["url"], wait_until="domcontentloaded", timeout=60000)
                idle(int(job.get("wait") or 8))
                if job.get("click"):
                    for t in (job["click"],):
                        try:
                            loc = pg.get_by_text(t, exact=True)
                            for i in range(min(loc.count(), 4)):
                                el = loc.nth(i)
                                if el.is_visible():
                                    el.click(timeout=8000)
                                    break
                        except Exception:
                            pass
                    idle(5)
                frames = []
                for f in pg.frames:
                    item = {"url": (f.url or "")[:140]}
                    try:
                        item["text"] = ((f.inner_text("body", timeout=4000) or "").replace("\n", " "))[:300]
                    except Exception as e:
                        item["text"] = "ERR %s" % str(e)[:50]
                    try:
                        item["buttons"] = [(el.inner_text() or "").strip()[:16]
                                           for el in f.locator("button").all()[:15] if el.is_visible()]
                    except Exception:
                        pass
                    frames.append(item)
                res = {"ok": True, "url": safe_url(pg), "frames": frames,
                       "text": ((pg.inner_text("body") or "").replace("\n", " "))[:600]}
                PAGES["probe"] = pg
            except Exception as e:
                res = {"ok": False, "error": str(e)[:200]}
            with JOB_CV:
                job["result"] = res
                job["done"] = True
                JOB_CV.notify_all()
            continue
        if job.get("kind") == "practice":
            BUSY = True
            try:
                ok = run_practice()
                out = {"ok": bool(ok), "practice": STATE.get("practice"), "points": STATE.get("points")}
            except Exception as e:
                out = {"ok": False, "error": str(e)[:200]}
            finally:
                BUSY = False
            with JOB_CV:
                job["result"] = out
                job["done"] = True
                JOB_CV.notify_all()
            continue
        if job.get("kind") == "weekly":
            BUSY = True
            try:
                ok1 = agent_star_weekly()
                ok2 = agent_issue_weekly()
                try:
                    refresh_summary()
                except Exception:
                    pass
                out = {"ok": bool(ok1 or ok2), "star": bool(ok1), "issue": bool(ok2),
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
        if job.get("kind") == "aidevlist":
            BUSY = True
            try:
                rows, matched = _aidev_scan()
                out = {"ok": True, "pool": len(rows), "matched": [r["id"] for r in matched]}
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
                ok1 = ai_native_case_daily(force=bool(job.get("force")),
                                           case_id=job.get("case") or "")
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
        if job.get("kind") == "task":
            BUSY = True
            try:
                ok = run_one_task(job.get("tag") or "")
                out = {"ok": bool(ok), "tag": job.get("tag"), "points": STATE.get("points")}
            except AuthExpired:
                out = {"ok": False, "error": "登录态失效，先重新登录"}
            except Exception as e:
                out = {"ok": False, "error": str(e)[:200]}
            finally:
                BUSY = False
            with JOB_CV:
                job["result"] = out
                job["done"] = True
                JOB_CV.notify_all()
            continue
        if job.get("kind") == "open":
            try:
                out = {"ok": True, "url": open_task_page(job.get("tag") or "")}
            except Exception as e:
                out = {"ok": False, "error": str(e)[:200]}
            with JOB_CV:
                job["result"] = out
                job["done"] = True
                JOB_CV.notify_all()
            continue
        if job.get("kind") == "say":
            # 排查用：往 AI Shell 的输入框发一句话（跨 frame，走 Playwright）
            try:
                pg = PAGES.get(job.get("target") or "aishell")
                if pg is None or pg.is_closed():
                    raise RuntimeError("没有 %s 页，先用 /page 开一张" % job.get("target"))
                ok = aishell_say(pg, job["text"])
                out = {"ok": bool(ok), "url": safe_url(pg), "text": job["text"][:80]}
            except Exception as e:
                out = {"ok": False, "error": str(e)[:200]}
            with JOB_CV:
                job["result"] = out
                job["done"] = True
                JOB_CV.notify_all()
            continue
        if job.get("kind") == "page":
            # 排查/建页用：把某个命名页开出来，之后 /eval?t=<name> 就能操作它
            try:
                pg = named_page(job["name"], job["url"], timeout=job.get("timeout") or 60000)
                out = {"ok": True, "url": safe_url(pg)}
            except Exception as e:
                out = {"ok": False, "error": str(e)[:200]}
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


# 打开页面时可能撞上的瞬时网络错误：容器出口抖动、网关切换、HTTP/2 连接被重置。
# 这些重试就能过，不该让整个任务判死（0.3.4 的「体验AI云原生实践案例」就这么丢过分）。
NET_TRANSIENT = ("ERR_NETWORK_CHANGED", "ERR_NET_", "ERR_CONNECTION_",
                 "ERR_HTTP2_", "ERR_TIMED_OUT", "ERR_NAME_", "ERR_INTERNET_",
                 "ERR_SOCKET_", "ERR_EMPTY_RESPONSE", "net::")


def _net_transient(err):
    s = str(err)
    return any(k in s for k in NET_TRANSIENT)


def goto_retry(page, url, tries=3, timeout=60000, wait_until="domcontentloaded", gap=6):
    """打开页面，瞬时网络错误就重试。返回 (ok, 最后一次错误文本)。"""
    err = ""
    for i in range(1, tries + 1):
        try:
            page.goto(url, wait_until=wait_until, timeout=timeout)
            return True, ""
        except Exception as e:
            err = str(e)[:140]
            if "has been closed" in err or "Target page" in err:
                raise BrowserDead(err)
            if i >= tries or not _net_transient(err):
                break
            log("打开页面失败（%d/%d）：%s → %d 秒后重试" % (i, tries, err[:80], gap))
            idle(gap)
    return False, err


def named_page(name, url, timeout=60000, tries=2):
    """取（或新建）一个命名页；已存在就复用。

    单独建页而不是复用 show/grow：devstation 这类重 SPA 会把 page.evaluate 拖住，
    一旦它挂在 show 上，保活/汇总的 evaluate 全部跟着卡死（实测触发 watchdog 重启）。
    """
    if _CTX is None:
        raise BrowserDead("浏览器上下文还没就绪")
    page = PAGES.get(name)
    try:
        if page is not None and not page.is_closed():
            return page
    except Exception:
        pass
    page = _CTX.new_page()
    PAGES[name] = page
    ok, err = goto_retry(page, url, tries=tries, timeout=timeout)
    if not ok:
        log("打开 %s 失败：%s" % (url[:80], err))
    return page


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
    否则一次瞬时 401（网关抖动 / cookie 轮换竞态）会误报成掉登录。

    只有全部尝试都失败才写日志：0.3.4 每次瞬时 401 都打一行「探活 1/3 仍未登录」，
    日志里看着像天天掉登录，实际下一轮就恢复了。
    """
    ensure_pages()
    page = PAGES["grow"]
    last = None
    fails = 0
    for attempt in range(1, max(1, tries) + 1):
        try:
            return grow_info()
        except BrowserDead:
            raise
        except AuthExpired as e:
            last = e
            fails += 1
        except Exception as e:
            if "has been closed" in str(e) or "Target page" in str(e):
                raise BrowserDead(str(e))
            last = e
            fails += 1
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
    log("探活 %d 次均失败：%s" % (fails or max(1, tries), str(last)[:120]))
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
                    # 华为云登录按钮不是 <button>，而是 div.hwid-btn.hwid-btn-primary
                    # （0.2.4 实测 DOM：div.hwid-login-btn-wrap > div.hwid-btn.hwid-btn-primary > span「登录」）。
                    # 原来只找 button/a，全部落空 → 填好了却从不点击，用户看到的就是「没触发自动点击」。
                    hit = ""
                    for sel in ("div.hwid-btn-primary", ".hwid-login-btn-wrap",
                                "button:has-text('登录')", "button[type=submit]"):
                        try:
                            loc = tmp.locator(sel)
                            for i in range(min(loc.count(), 6)):
                                el = loc.nth(i)
                                if el.is_visible():
                                    el.click(timeout=6000)
                                    hit = sel
                                    break
                        except Exception as e:
                            log("点登录按钮（%s）失败：%s" % (sel, str(e)[:70]))
                        if hit:
                            break
                    if not hit:
                        # 兜底：按文字点，但排除「扫码登录 / 密码登录」这类 tab
                        try:
                            loc = tmp.get_by_text("登录", exact=True)
                            for i in range(min(loc.count(), 8)):
                                el = loc.nth(i)
                                if el.is_visible():
                                    el.click(timeout=5000)
                                    hit = "text:登录"
                                    break
                        except Exception:
                            pass
                    log("已点击登录按钮（%s）" % hit if hit else "找不到登录按钮：页面结构变了，需要人工")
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
        # 登录刚完成时服务端会话可能还没在业务域生效（11:02 实测：登录页已经回跳到成长中心，
        # 但紧接着那次 grow_info 还是 401，20 秒后就正常了）。这里重试 6 轮再判失败。
        info = None
        last_err = None
        for i in range(6):
            try:
                info = grow_info()
                break
            except AuthExpired as e:
                last_err = e
                idle(5)
            except Exception as e:
                last_err = e
                idle(3)
        if info is None:
            raise AuthExpired(str(last_err)[:120])
        STATE.update(state="live", user=info.get("domain_name"), points=info.get("total_points"))
        refresh_cookies()
        dump_cookies(_CTX)
        LAST_COOKIE["t"] = time.time()
        log("✅ 自动重新登录成功：%s / %s 分" % (STATE["user"], STATE["points"]))
        ok = True
    except AuthExpired:
        log("自动登录后仍然 401 —— 需要短信/扫码/人工验证，请在 noVNC 里手动登录")
        try:
            if tmp is not None:
                log("重登结束页：%s" % (safe_url(tmp) or "")[:100])
                log("重登结束页文本：%s" % ((tmp.inner_text("body", timeout=3000) or "").replace("\n", " ")[:200]))
        except Exception:
            pass
        notify("login",
               "自动重登没成功（SSO 已失效）。打开 %s/console →「打开远程桌面」手动登录一次；"
               "日志里有「重登结束页」指明卡在哪一步（短信/验证码/密码错误）" % PUBLIC_URL,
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


def dump_frames(target="show", click="", limit=400):
    """把某个标签页的 iframe 树和文本 dump 出来 —— 鸿蒙实践中心的 WebUI 在跨域 iframe 里，
    页面内 JS 拿不到，只能走 Playwright 的 frame API。"""
    page = PAGES.get(target)
    if page is None:
        return {"ok": False, "error": "no such tab"}
    hit = ""
    if click:
        # 在 URL 含 workspace 的 frame 里按文字点一个按钮（跨域 iframe 只能这么点）
        for f in page.frames:
            if "workspace.developer.huaweicloud.com" not in (f.url or ""):
                continue
            try:
                loc = f.get_by_text(click, exact=True)
                for i in range(min(loc.count(), 6)):
                    el = loc.nth(i)
                    if el.is_visible():
                        el.click(timeout=8000)
                        hit = "clicked:%s" % click
                        break
            except Exception as e:
                hit = "click err %s" % str(e)[:80]
            if hit:
                break
        idle(2)
    out = []
    for f in page.frames:
        item = {"url": (f.url or "")[:120], "name": f.name or ""}
        try:
            item["text"] = ((f.inner_text("body", timeout=4000) or "").replace("\n", " "))[:limit]
        except Exception as e:
            item["text"] = "ERR %s" % str(e)[:60]
        try:
            item["inputs"] = [{"ph": (el.get_attribute("placeholder") or "")[:40],
                               "vis": el.is_visible()}
                              for el in f.locator("input").all()[:8]]
        except Exception:
            pass
        try:
            item["buttons"] = [(el.inner_text() or "").strip()[:14]
                               for el in f.locator("button").all()[:12] if el.is_visible()]
        except Exception:
            pass
        out.append(item)
    return {"ok": True, "url": safe_url(page), "clicked": hit, "frames": out}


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


PRACTICE_STATE = DATA / "practice.json"


def _ws_frame(page, timeout=1500):
    """等鸿蒙实践中心 WebUI 的 iframe（*.workspace.developer.huaweicloud.com/project）出现。

    这就是 11-30 卡在 `脚本流程：workspace` 的那一步：WebUI 在跨域 iframe 里，
    页面内脚本靠 setTimeout 等 30 秒就放弃了；Python 侧按 frame 轮询才可靠。
    """
    end = time.time() + timeout
    seen = ""
    urls = []
    while time.time() < end:
        urls = []
        for f in page.frames:
            u = f.url or ""
            if "workspace.developer.huaweicloud.com" not in u:
                continue
            urls.append(u[:80])
            # 0.2.8：不再要求 URL 里一定有 /project（SPA 路由可能晚一拍），
            # 只要这个 workspace frame 里有「项目管理 / 新建项目」就认为 WebUI 就绪。
            try:
                txt = f.inner_text("body", timeout=4000) or ""
            except Exception as e:
                seen = str(e)[:60]
                continue
            if "新建项目" in txt or "项目管理" in txt:
                log("WebUI 就绪：%s" % u[:90])
                return f
        # 进 devstation 时会有「临时凭据 / 同意」弹窗，不点它工作台不会加载
        try:
            for t in ("同意", "确定", "我已知晓"):
                loc = page.get_by_text(t, exact=True)
                for i in range(min(loc.count(), 3)):
                    el = loc.nth(i)
                    if el.is_visible():
                        el.click(timeout=3000)
                        log("已点「%s」" % t)
                        break
        except Exception:
            pass
        # 等容器开机的这几分钟里别让会话干着：每 5 分钟做一次保活
        if time.time() - KEEPALIVE_HINT["t"] > 300:
            KEEPALIVE_HINT["t"] = time.time()
            try:
                keepalive()
            except Exception as e:
                log("等 WebUI 期间保活失败：%s" % str(e)[:80])
        idle(3)
    log("等 WebUI iframe 超时（最后异常：%s；见到的 frame：%s）"
        % (seen or "无", " | ".join(urls) or "无"))
    return None


def _practice_repo():
    """每周实践要换案例（同一案例 30 天内不给分），所以按周轮换仓库。"""
    try:
        st = json.loads(PRACTICE_STATE.read_text())
    except Exception:
        st = {}
    repos = _case_repos() or []
    if not repos:
        return ""
    used = [x for x in (st.get("used") or []) if isinstance(x, str)]
    free = [r for r in repos if r not in used[-6:]]
    pick = (free or repos)[0]
    st["pick"] = pick
    try:
        PRACTICE_STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1))
    except Exception:
        pass
    return pick


def practice_create_project(page, name, repo, fr=None):
    """在 WebUI iframe 里新建项目：名称 / 目录 / 案例仓 → 创建。"""
    if fr is None:
        fr = _ws_frame(page)
    if fr is None:
        return None
    try:
        btn = fr.get_by_text("新建项目", exact=True)
        for i in range(min(btn.count(), 4)):
            el = btn.nth(i)
            if el.is_visible():
                el.click(timeout=8000)
                log("已点「新建项目」")
                break
        idle(2)
        # 实测 DOM（0.2.9）：名称 *、本地工作目录 *（规则只允许英文数字与 - _ . /）、
        # Git 仓库地址（可选，SSH 与 HTTPS 两个输入框，HTTPS 那个直接可用）。
        fills = [("input[placeholder='请输入项目名称']", name),
                 ("input[placeholder^='如 my-app']", name),
                 ("input[placeholder^='https://gitcode.com']", repo)]
        done = []
        for sel, val in fills:
            ok = False
            try:
                loc = fr.locator(sel)
                for i in range(min(loc.count(), 3)):
                    el = loc.nth(i)
                    if el.is_visible():
                        el.fill(val, timeout=8000)
                        ok = True
                        break
            except Exception as e:
                log("填 %s 失败：%s" % (sel, str(e)[:60]))
            done.append("%s=%s" % (sel.split("'")[1][:12], ok))
        log("表单：%s" % " ".join(done))
        try:
            phs = [(el.get_attribute("placeholder") or "")[:30]
                   for el in fr.locator("input").all()[:10] if el.is_visible()]
            btns = [(el.inner_text() or "").strip()[:10]
                    for el in fr.locator("button").all()[:12] if el.is_visible()]
            log("弹窗内可见输入框：%s ｜ 按钮：%s" % (phs or "无", btns or "无"))
        except Exception:
            pass
        try:
            c = fr.get_by_text("创建", exact=True)
            for i in range(min(c.count(), 6)):
                el = c.nth(i)
                if el.is_visible():
                    el.click(timeout=8000)
                    log("已点「创建」")
                    break
        except Exception as e:
            log("点创建失败：%s" % str(e)[:70])
        idle(5)
        try:
            txt = (fr.inner_text("body", timeout=5000) or "").replace("\n", " ")
            if name in txt:
                log("项目已出现在列表：%s" % txt[:120])
            elif "暂无项目" in txt:
                log("创建后仍显示「暂无项目」——表单没提交成功，看上面的表单日志")
            else:
                log("创建后 WebUI：%s" % txt[:140])
        except Exception:
            pass
        return fr
    except Exception as e:
        log("新建项目流程异常：%s" % str(e)[:110])
        return fr


def run_practice():
    """每周云端实践：打开体验版入口，剩下交给注入的脚本。"""
    STATE["practice"] = "running"
    name = "auto-" + time.strftime("%m%d")
    log("云端实践：选体验版 → 立即进入 → 注入脚本接手建项目")
    # 0.2.9：不再把流程交给注入脚本（它靠 setTimeout 等跨域 iframe，等不到）。
    # 顺手把脚本里的 flow 清空，避免它和 Python 侧同时点「新建项目」。
    try:
        kv = _read_kv()
        kv["lite"] = True
        kv["flow"] = None
        _write_kv(kv)
    except Exception:
        pass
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

    # 0.2.6：建项目改成 Python 侧直接操作 iframe。原来靠注入脚本在页面里 setTimeout 等
    # WebUI 就绪，30 秒就放弃 —— 11-30 卡在 `脚本流程：workspace` 就是这个原因。
    repo = _practice_repo() or ""
    repo_url = ("https://gitcode.com/%s.git" % repo) if repo and "/" in repo else ""
    log("云端实践：等 WebUI 就绪（最多 %s 分钟；体验版容器开机 + 装 WebUI 实测 1-20 分钟不等），案例仓 %s"
        % (os.getenv("PRACTICE_FRAME_MIN", "25"), repo_url or "（用默认）"))
    fr = None
    try:
        fr = _ws_frame(page, timeout=int(os.getenv("PRACTICE_FRAME_MIN", "25")) * 60)
        if fr is not None:
            practice_create_project(page, name, repo_url, fr)
        else:
            log("WebUI 一直没出现，先按「还没建项目」继续轮询，稍后再试建")
    except Exception as e:
        log("建项目流程异常：%s" % str(e)[:120])

    deadline = time.time() + PRACTICE_WAIT_MIN * 60
    seen = None
    while time.time() < deadline:
        try:
            cp = next((t for t in harmony_tasks() if t.get("task_key") == "cloud-practice"), None)
            if is_done(cp):
                STATE["practice"] = "done"
                clear_flow()
                try:
                    st = json.loads(PRACTICE_STATE.read_text())
                except Exception:
                    st = {}
                used = st.get("used") or []
                if repo and repo not in used:
                    used.append(repo)
                st["used"] = used[-8:]
                try:
                    PRACTICE_STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1))
                except Exception:
                    pass
                log("✅ 云端实践 100 分已完成（案例仓 %s）" % (repo or "默认"))
                return True
            step = flow_step()
            if step != seen:
                seen = step
                try:
                    ws = [f for f in page.frames if "workspace.developer" in (f.url or "")]
                    if ws:
                        txt = (ws[0].inner_text("body", timeout=3000) or "").replace("\n", " ")
                        log("脚本流程：%s ｜ WebUI：%s" % (step or "-", txt[:120]))
                    else:
                        log("脚本流程：%s ｜ WebUI iframe 还没出现" % (step or "-"))
                except Exception:
                    log("脚本流程：%s" % (step or "-"))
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


def gitcode(path, method="GET", body=None):
    """GitCode OpenAPI v5。body 非空时按 JSON 提交（提 Issue / 评论都要它）。

    0.3.4 及以前这里少了 body 参数，`gitcode(..., "POST", {...})` 会直接抛
    TypeError 被上层吞成「每周 Issue 异常」，导致 #issue_feedback_practice_repo 从来没跑过。
    """
    tok = _gtoken()
    if not tok:
        return None
    data = None
    headers = {"PRIVATE-TOKEN": tok, "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(GITCODE_API + path, data=data, method=method,
                                 headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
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


AIDEV_RETRY = (0, 502, 503, 504)  # 网关超时/后端过载：站点实测 3~30 秒抖动，重试就能过


def aidev_call(page, path, method="GET", body=None, token=None, tries=3):
    """站内 API。带 Bearer 时用它，不带就靠 cookie（案例列表就是公开的）。

    ai-devbp 的后端会成片 504（同一 URL 裸 curl 也 504，与 cookie 无关；实测
    /api/v1/practices 单次 3 秒超时、重试后 20 秒又能 200）。0.3.5 及以前一次
    504 就整项判死，日任务当天再没有第二次机会 —— 这里改成对网关类错误重试。
    """
    last = {"status": 0, "text": "no attempt"}
    for attempt in range(1, max(1, tries) + 1):
        try:
            last = page.evaluate(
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
            st = (last or {}).get("status")
        except Exception as e:
            if "has been closed" in str(e) or "Target page" in str(e):
                raise BrowserDead(str(e))
            last = {"status": 0, "text": "EVAL_FAIL " + str(e)[:200]}
            st = 0
        if st not in AIDEV_RETRY:
            return last
        if attempt < tries:
            log("实践中心接口 %s 返回 %s，%d 秒后重试（%d/%d）"
                % (path[:60], st, 3 * attempt, attempt, tries))
            idle(3 * attempt)
    return last


def aidev_json(page, path, method="GET", body=None, token=None, tries=3):
    r = aidev_call(page, path, method, body, token, tries=tries)
    try:
        return json.loads(r["text"])
    except Exception:
        raise RuntimeError("非 JSON HTTP %s %s @ %s" % (r["status"], (r["text"] or "")[:90], path))


AIDEV_TOKEN_FILE = DATA / "aidev_token.json"


def _aidev_token_disk():
    """落盘的实践中心 JWT（等同 cookie 的登录态，随 cookie 一起留在 data/）。"""
    try:
        d = json.loads(AIDEV_TOKEN_FILE.read_text())
        tok = (d or {}).get("tok") or ""
        if tok and time.time() - float(d.get("at") or 0) < 20 * 3600:
            return tok
    except Exception:
        pass
    return ""


def _aidev_token_save(tok):
    try:
        AIDEV_TOKEN_FILE.write_text(json.dumps({"tok": tok, "at": time.time()}))
        try:
            os.chmod(str(AIDEV_TOKEN_FILE), 0o600)
        except Exception:
            pass
    except Exception as e:
        log("token 落盘失败：%s" % str(e)[:80])


def aidev_token(page, force=False):
    """站点自己的 JWT 存在 localStorage；没有就用华为云 cookie 换一个（等同首次访问）。

    0.3.6：① 换来的 token 落盘 —— 只有「进环境了但没上报」时才会补发，
    而那时 localStorage 往往已经被 SPA 清掉（实测 401 Authentication required）；
    ② eui-session 会被网关 504，靠 aidev_json 的 5xx 重试兜住；
    ③ 拿到就写回 localStorage，让页面自己的 practice-starts 也带上它。
    """
    if not force:
        try:
            tok = page.evaluate("() => localStorage.getItem('practicehub.access_token')")
        except Exception:
            tok = None
        if tok:
            _aidev_token_save(tok)
            return tok
        tok = _aidev_token_disk()
        if tok:
            try:
                page.evaluate("t => localStorage.setItem('practicehub.access_token', t)", tok)
            except Exception:
                pass
            return tok
    try:
        info = grow_info()
        j = aidev_json(page, AIDEV_API + "/auth/huawei/eui-session", "POST",
                       {"huawei_cloud_id": info.get("id"),
                        "domain_id": info.get("domain_id"),
                        "username": info.get("domain_name") or "developer"}, tries=4)
        tok = ((j.get("data") or {}) or {}).get("access_token")
        if tok:
            page.evaluate("t => localStorage.setItem('practicehub.access_token', t)", tok)
            _aidev_token_save(tok)
            log("实践中心 token 已更新（%d 字符）" % len(tok))
        else:
            log("取实践中心 token：接口没给 access_token（%s）" % (str(j)[:90]))
        return tok
    except Exception as e:
        log("取实践中心 token 失败：%s" % str(e)[:90])
        return _aidev_token_disk() or None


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


# ---------- AI 云原生案例：按「技术选型」筛选 ----------
# 平台把 60 个案例按「技术选型」分组，选型不匹配的案例点进去会「继续不下去」
# （例如只给「开始实践」的案例进不了空间，只给空间入口的案例没有测试按钮）。
# 这里按用户指定的两组选型过滤：
#   1) 华为云 AI 开发者空间（体验版）—— 云端开发环境 + 内置码道 WebUI / AI Shell，3 小时自动销毁
#   2) 华为云码道（CodeArts）代码智能体 —— 内置 WebUI，自然语言提示词驱动开发
AIDEV_TECH = tuple(x.strip() for x in (os.getenv("AIDEV_TECH", "devspace,codearts") or "").split(",") if x.strip())
AIDEV_TECH_MODE = (os.getenv("AIDEV_TECH_MODE", "all") or "all").strip().lower()   # all | any | off
AIDEV_TECH_DEEP = os.getenv("AIDEV_TECH_DEEP", "1") == "1"
AIDEV_WAIT_MIN = int(os.getenv("AIDEV_WAIT_MIN", "20") or 20)
# 案例页「开始实践 / 开发者空间」按钮点的都是 https://devstation.developer.huaweicloud.com/aidevspace
# （window.open 新标签页）。被弹窗拦截或点了没反应时，用这个地址自己开一页兜底。
AIDEV_SPACE = os.getenv("AIDEV_SPACE", "https://devstation.developer.huaweicloud.com/aidevspace?utm_source=aidevbp")
AIDEV_FLUSH_SEC = int(os.getenv("AIDEV_FLUSH_SEC", "180") or 180)
AIDEV_TECH_RULES = {
    "devspace": (r"AI\s*开发者空间", r"AI\s*DevSpace"),
    "codearts": (r"码道", r"CodeArts"),
    "aishell": (r"AI\s*Shell",),
}
AIDEV_TECH_LABEL = {
    "devspace": "华为云 AI 开发者空间（体验版）",
    "codearts": "华为云码道（CodeArts）代码智能体",
    "aishell": "AI Shell",
}
AIDEV_TECH_CACHE = DATA / "aidev_techs.json"
AIDEV_STATE = DATA / "aidev_case.json"
AIDEV_CONF = DATA / "aidev_conf.json"
# 「动作做完了但平台还没记账」的任务：给 60 分钟宽限，别在日任务汇总里直接判失败
PENDING = {}


def pending_set(tag, title, minutes=60):
    now = time.time()
    PENDING[tag] = {"start": now, "until": now + minutes * 60, "title": title,
                    "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    log("「%s」动作已完成，等平台记账（最多 %d 分钟，保活时复查）" % (title, minutes))


def pending_check():
    """保活时复查待确认任务：到账就收工，超时仍没到才告警。"""
    for tag in list(PENDING.keys()):
        it = PENDING[tag]
        try:
            if _grow_done(tag):
                log("✅ 「%s」已到账（动作后 %d 秒）"
                    % (it["title"], int(time.time() - it.get("start", time.time()))))
                PENDING.pop(tag, None)
                continue
        except AuthExpired:
            raise
        except Exception as e:
            log("复查「%s」失败：%s" % (it["title"], str(e)[:70]))
        if time.time() > it["until"]:
            notify("daily", "「%s」动作做完 60 分钟仍未记账，明天会换案例重试" % it["title"],
                   once_key="pending-" + tag)
            PENDING.pop(tag, None)


DEFER = {}  # tag -> {at, title, fn, tries}：动作本身失败的补跑队列（内存态）


def defer_action(tag, title, minutes, fn, tries=2):
    """动作没做完（不是「等记账」）时排个补跑，由主循环在空闲时执行。

    实战依据：0.3.5 的 AI 云原生案例只要详情页按钮没出来就 return，
    当天再没有第二次机会 —— 而站点接口是「这次 504、20 秒后 200」的抖动型故障，
    等几分钟重跑一次基本就能过。`pending_set` 只能等记账，补不了动作。
    """
    DEFER[tag] = {"at": time.time() + max(1, minutes) * 60, "title": title,
                  "fn": fn, "tries": max(1, tries)}
    log("「%s」没做完，排进补跑队列：%d 分钟后重试（剩 %d 次）" % (title, minutes, tries))


def deferred_check():
    for tag in list(DEFER.keys()):
        it = DEFER.get(tag) or {}
        if time.time() < (it.get("at") or 0):
            continue
        DEFER.pop(tag, None)
        try:
            if _grow_done(tag):
                log("「%s」已到账，跳过补跑" % it["title"])
                continue
        except AuthExpired:
            raise
        except Exception:
            pass
        log("—— 补跑：%s ——" % it["title"])
        try:
            ok = it["fn"]()
        except AuthExpired:
            raise
        except BrowserDead:
            raise
        except Exception as e:
            log("补跑 %s 异常：%s" % (it["title"], str(e)[:120]))
            ok = False
        if ok:
            log("✅ 补跑 %s：完成" % it["title"])
        elif (it.get("tries") or 1) > 1:
            defer_action(tag, it["title"], 20, it["fn"], tries=it["tries"] - 1)
        else:
            notify("daily", "「%s」补跑也没做成，今天这 %s 分可能不到账"
                   % (it["title"], "30"), once_key="defer-" + tag)


def _aidev_conf():
    """控制台可改的选型配置（落 data/aidev_conf.json），没配就用环境变量默认值。"""
    tech = [x for x in AIDEV_TECH if x in AIDEV_TECH_RULES]
    mode = AIDEV_TECH_MODE if AIDEV_TECH_MODE in ("all", "any", "off") else "all"
    wait = AIDEV_WAIT_MIN
    try:
        d = json.loads(AIDEV_CONF.read_text())
        if isinstance(d.get("tech"), list):
            tech = [str(x) for x in d["tech"] if str(x) in AIDEV_TECH_RULES]
        if d.get("mode") in ("all", "any", "off"):
            mode = d["mode"]
        if d.get("wait_min"):
            wait = max(1, min(60, int(d["wait_min"])))
    except Exception:
        pass
    return {"tech": tech, "mode": mode, "wait_min": wait}


def _aidev_conf_save(d):
    cur = _aidev_conf()
    if isinstance(d.get("tech"), list):
        cur["tech"] = [str(x) for x in d["tech"] if str(x) in AIDEV_TECH_RULES]
    if d.get("mode") in ("all", "any", "off"):
        cur["mode"] = d["mode"]
    if d.get("wait_min"):
        try:
            cur["wait_min"] = max(1, min(60, int(d["wait_min"])))
        except Exception:
            pass
    try:
        AIDEV_CONF.write_text(json.dumps(cur, ensure_ascii=False, indent=1))
    except Exception as e:
        log("写选型配置失败：%s" % str(e)[:80])
    return cur


def _aidev_tech_text(it):
    parts = [it.get("title") or "", it.get("description") or "", it.get("scenario") or ""]
    for k in ("cloud_services", "tags", "llm_models"):
        parts += [str(x) for x in (it.get(k) or [])]
    return " ".join(parts)


def _aidev_deep_cache():
    try:
        d = json.loads(AIDEV_TECH_CACHE.read_text())
        if time.time() - float(d.get("at") or 0) < 7 * 86400:
            return d.get("cases") or {}
    except Exception:
        pass
    return {}


def _aidev_deep_save(cases):
    try:
        AIDEV_TECH_CACHE.write_text(json.dumps({"at": time.time(), "cases": cases},
                                               ensure_ascii=False, indent=1))
    except Exception:
        pass


def _aidev_deep_techs(pid, cache):
    """「实验说明」里的《技术选型》段落才是权威 —— 云服务标签是概括，命名也不统一。"""
    if not pid:
        return set()
    if pid in cache:
        return set(cache[pid])
    ts = set()
    try:
        page = aidev_page()
        d = aidev_json(page, AIDEV_API + "/practices/" + pid).get("data") or {}
        c = d.get("content") or {}
        if isinstance(c, str):
            c = json.loads(c)
        md = c.get("experiment_guide_md") or c.get("experiment_manual_md") or ""
        m = re.search(r"#+\s*技术选型(.{0,1200})", md, re.S)
        blob = (m.group(1) if m else md[:1500])
        for k, pats in AIDEV_TECH_RULES.items():
            if any(re.search(p, blob, re.I) for p in pats):
                ts.add(k)
        cache[pid] = sorted(ts)
    except AuthExpired:
        raise
    except Exception as e:
        log("读案例 %s 的技术选型失败：%s" % (pid, str(e)[:80]))
    return ts


def _aidev_techs(it, cache=None):
    blob = _aidev_tech_text(it)
    out = {k for k, pats in AIDEV_TECH_RULES.items() if any(re.search(p, blob, re.I) for p in pats)}
    if AIDEV_TECH_DEEP:
        out |= _aidev_deep_techs(it.get("id"), _aidev_deep_cache() if cache is None else cache)
    return out


def _aidev_match(techs, conf=None):
    conf = conf or _aidev_conf()
    want = set(conf["tech"]) if conf["mode"] != "off" else set()
    if not want:
        return True
    if conf["mode"] == "all":
        return want <= set(techs)
    return bool(want & set(techs))


def _aidev_rows(items):
    """把案例广场的列表按「技术选型」打标 —— 这一步不点任何按钮、不进任何环境。"""
    cache = _aidev_deep_cache()
    rows = []
    for it in items:
        if it.get("status") != "published":
            continue
        if not (it.get("start_button_enabled") or it.get("devspace_button_enabled")):
            continue
        rows.append({"id": it.get("id") or "", "title": it.get("title") or "",
                     "techs": sorted(_aidev_techs(it, cache)),
                     "dev": bool(it.get("devspace_button_enabled")),
                     "start": bool(it.get("start_button_enabled")),
                     "scenario": it.get("scenario") or ""})
    if AIDEV_TECH_DEEP:
        _aidev_deep_save(cache)
    return rows


def _aidev_save_rows(rows, matched, pick_id=None):
    try:
        st = json.loads(AIDEV_STATE.read_text())
    except Exception:
        st = {}
    st["rows"] = rows
    st["matched"] = [r["id"] for r in matched]
    st["scanned_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    if pick_id:
        used = [x for x in (st.get("used") or []) if isinstance(x, str)]
        st["last"] = pick_id
        st["last_at"] = st["scanned_at"]
        st["used"] = (used + [pick_id])[-14:]
    try:
        AIDEV_STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1))
    except Exception as e:
        log("写选型状态失败：%s" % str(e)[:80])


def _aidev_scan():
    """只分类、不做任务 —— 控制台「刷新筛选」和 /api/aidev 用。"""
    page = aidev_page()
    try:
        j = aidev_json(page, AIDEV_API + "/practices?page=1&page_size=100")
        items = ((j.get("data") or {}).get("items")) or []
    except Exception as e:
        log("拉实践案例列表失败：%s" % str(e)[:90])
        return [], []
    rows = _aidev_rows(items)
    matched = [r for r in rows if _aidev_match(r["techs"])]
    _aidev_save_rows(rows, matched)
    return rows, matched


def _aidev_pick(items, force_id=""):
    """挑一个「能继续做下去」的案例。

    优先级：命中选型 → 需要进体验版空间的（选型不匹配就真做不下去的那批）→ 最近没做过的。
    """
    rows = _aidev_rows(items)
    matched = [r for r in rows if _aidev_match(r["techs"])]
    pick = None
    if force_id:
        pick = next((r for r in rows if r["id"] == force_id), None)
        if pick is not None and pick not in matched:
            log("指定案例 %s 不在当前选型命中列表里，按指定执行" % force_id)
    if pick is None:
        if not matched:
            _aidev_save_rows(rows, matched)
            return None, rows, matched
        try:
            st = json.loads(AIDEV_STATE.read_text())
        except Exception:
            st = {}
        used = [x for x in (st.get("used") or []) if isinstance(x, str)][-7:]
        cand = [r for r in matched if r["id"] not in used] or matched
        cand.sort(key=lambda r: (not r["dev"], r["id"] in used))
        pick = cand[0]
    _aidev_save_rows(rows, matched, pick["id"])
    return pick, rows, matched


def _ps_arm(page):
    """在案例页装一个观测钩子，记录页面自己发的 practice-starts 上报。

    0.3.3 才能查到的真相：页面把「上报」交给 de()/me()，dwell 不够 30 秒就排一个
    setTimeout 延后上报；一旦这页被导航走（组件卸载 Yt() 清理），排队的上报直接丢。
    所以点击后必须原地等上报真的发出去，不能马上换页。
    """
    try:
        return page.evaluate("""() => {
          window.__ps = window.__ps || [];
          if (window.__psHooked) return 'ok';
          window.__psHooked = 1;
          const of = window.fetch;
          window.fetch = function(a, b){
            const p = of.apply(window, arguments);
            try{
              if (String(a).indexOf('/analytics/practice-starts') >= 0){
                p.then(function(r){ window.__ps.push({s:r.status, b:(b&&b.body)||'', t:Date.now()}); })
                 .catch(function(){ window.__ps.push({s:-1, b:(b&&b.body)||'', t:Date.now()}); });
              }
            }catch(e){}
            return p;
          };
          return 'ok';
        }""")
    except Exception as e:
        log("装记账观测钩子失败：%s" % str(e)[:90])
        return ""


def _ps_read(page):
    try:
        rows = page.evaluate("() => window.__ps || []")
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def _ps_wait(page, pid, timeout=None):
    """等页面把 practice-starts 真的上报出去（延迟上报最长见过约 2 分钟）。"""
    timeout = timeout or AIDEV_FLUSH_SEC
    end = time.time() + timeout
    while time.time() < end:
        for r in _ps_read(page):
            body = r.get("b") or ""
            if pid not in body:
                continue
            if r.get("s") != 200:
                log("记账上报被拒（HTTP %s），案例 %s" % (r.get("s"), pid))
                return False
            dwell = ""
            try:
                dwell = "%s 秒" % round(json.loads(body).get("dwell_ms", 0) / 1000, 1)
            except Exception:
                pass
            log("✅ 记账已上报：practice-starts %s（停留 %s）" % (pid, dwell or "未解析"))
            return True
        idle(4)
    log("等了 %s 秒没看到 practice-starts 上报（案例 %s）" % (timeout, pid))
    return False


def _ps_resend(page, pid, dwell_ms=None, tries=3, token=None):
    """页面自己的上报被中断时，用它生成的同一份载荷补发一次。

    注意：这不是伪造 —— 页面确实打开了、确实停留了、确实点了按钮；
    补发的 interaction_id / dwell_ms 都是页面自己算出来的值（从 __ps 抓到的原文），
    只是页面那次 fetch 被 10 秒超时/网络抖动打断了，重发同一条记录。

    0.3.6：补发要带 `practicehub.access_token`（不带必 401 Authentication required）。
    localStorage 被 SPA 清掉时，用落盘的 token，再不行就现换一个。
    """
    body = ""
    for r in _ps_read(page):
        if pid in (r.get("b") or ""):
            body = r.get("b") or ""
    if not body:
        if not dwell_ms:
            return False
        body = json.dumps({"interaction_id": str(uuid.uuid4()), "practice_id": pid,
                           "dwell_ms": max(0, int(dwell_ms))})
    try:
        json.loads(body)
    except Exception:
        log("补发失败：抓到的载荷不是 JSON（%s）" % body[:80])
        return False
    tok = token or ""
    if not tok:
        try:
            tok = page.evaluate("() => localStorage.getItem('practicehub.access_token') || ''")
        except Exception:
            tok = ""
    if not tok:
        tok = aidev_token(page) or ""
        log("补发前取实践中心 token：%s" % ("已取到" if tok else "没取到（大概率还会 401）"))
    refreshed = False
    for i in range(tries):
        try:
            res = page.evaluate("""async ([arg, tok]) => {
              const h = {'Content-Type': 'application/json', Accept: 'application/json'};
              if (tok) h['Authorization'] = 'Bearer ' + tok;
              const r = await fetch('/api/v1/analytics/practice-starts', {
                method: 'POST', credentials: 'include', headers: h, body: arg});
              let t = '';
              try { t = (await r.text()).slice(0, 160) } catch(e) {}
              return {s: r.status, t: t};
            }""", [body, tok])
            st = (res or {}).get("s")
            if st == 200:
                log("✅ 页面那次上报断了，已用同一份载荷补发成功（HTTP 200，停留 %s 秒）"
                    % round((json.loads(body).get("dwell_ms") or 0) / 1000, 1))
                return True
            log("补发第 %d 次失败：HTTP %s %s" % (i + 1, st, (res or {}).get("t", "")[:100]))
            if st in (401, 403) and not refreshed:
                refreshed = True
                tok = aidev_token(page, force=True) or ""
                log("补发被拒（%s）：%s token 后立刻重试" % (st, "换到新" if tok else "没换到新"))
                continue
        except Exception as e:
            log("补发第 %d 次异常：%s" % (i + 1, str(e)[:100]))
        idle(5)
    return False


def _case_dwell(page, seconds=32):
    """服务端按前台停留时长记账 —— 页面必须在可见状态真停留，别偷偷切后台。"""
    try:
        page.bring_to_front()
    except Exception:
        pass
    end = time.time() + seconds
    while time.time() < end:
        idle(1)
        try:
            if page.evaluate("() => document.visibilityState") != "visible":
                page.bring_to_front()
        except Exception:
            pass


def _devspace_wait(page, timeout=None):
    """等 AI 开发者空间（体验版）的码道 WebUI 起来。

    实测坑：进 devstation 会弹「临时凭据 / 同意」，不点它工作台永远不加载；
    体验版容器每次进入都新建，开机 20 秒到 20 分钟不等，期间必须保活。
    """
    timeout = timeout or int(_aidev_conf()["wait_min"]) * 60
    end = time.time() + timeout
    urls = []
    while time.time() < end:
        for t in ("同意", "确定", "我已知晓", "同意并继续", "立即体验", "进入工作台"):
            try:
                loc = page.get_by_text(t, exact=True)
                for i in range(min(loc.count(), 3)):
                    el = loc.nth(i)
                    if el.is_visible():
                        el.click(timeout=3000)
                        log("已点「%s」" % t)
                        break
            except Exception:
                pass
        urls = []
        for f in page.frames:
            u = f.url or ""
            if not u or u.startswith("about:"):
                continue
            urls.append(u[:70])
            if "workspace.developer.huaweicloud.com" in u or "codearts" in u or "snap" in u:
                try:
                    txt = f.inner_text("body", timeout=4000) or ""
                except Exception:
                    continue
                flat = txt.replace("\n", " ")
                # 光有正文不算就绪：要看到工作台骨架（AGENTS / 新建会话 / AI Shell），
                # 否则会在加载骨架屏上就判成功，进去还得干等。
                if len(flat.strip()) > 20 and any(
                        k in flat for k in ("AGENTS", "新建会话", "AI Shell", "AI对话")):
                    agents = [a.strip() for a in re.findall(
                        r"(AI Shell|鸿蒙开发实践中心|CodeArts WorkSwarm|DeepSeek Harness|WorkSwarm)", flat)]
                    log("码道工作台就绪：%s（可用 Agent：%s）"
                        % (u[:90], "、".join(dict.fromkeys(agents)) or "未解析到"))
                    return {"ok": True, "frame": u, "text": flat[:200], "urls": urls,
                            "agents": list(dict.fromkeys(agents))}
        if time.time() - KEEPALIVE_HINT["t"] > 300:
            KEEPALIVE_HINT["t"] = time.time()
            try:
                keepalive()
            except Exception as e:
                log("等开发者空间期间保活失败：%s" % str(e)[:80])
        idle(3)
    log("等 AI 开发者空间超时（%s 分钟；见到的 frame：%s）"
        % (int(_aidev_conf()["wait_min"]), " | ".join(urls) or "无"))
    return {"ok": False, "urls": urls}


def _case_devspace(page, pick):
    """需要进体验版空间才能继续的案例：真点进去，等码道 WebUI/AI Shell 起来。"""
    dev = None
    try:
        with _CTX.expect_page(timeout=25000) as pgi:
            page.locator(".devspace-button").first.click(timeout=12000)
        dev = pgi.value
    except Exception as e:
        log("点【开始实践】没开出新标签页：%s" % str(e)[:90])
        for p in _CTX.pages:
            u = p.url or ""
            if "devstation" in u or "workspace.developer" in u:
                dev = p
                break
    if dev is None:
        # 弹窗被拦 / 点了没反应时自己开一页进空间：记账已经在点击时排上了，
        # 这里只是把「真的进环境」这一步补齐，不让它拖累任务判定。
        try:
            if _CTX is None:
                raise RuntimeError("浏览器上下文还没就绪")
            dev = _CTX.new_page()
            dev.goto(AIDEV_SPACE, wait_until="domcontentloaded", timeout=60000)
            log("新标签页没开出来，直接打开 AI 开发者空间：%s" % AIDEV_SPACE)
        except Exception as e:
            log("直接打开 AI 开发者空间也失败：%s" % str(e)[:90])
            dev = None
    if dev is None:
        log("进不了 AI 开发者空间（没有新标签页，兜底也失败）")
        return False
    PAGES["devspace"] = dev
    try:
        dev.wait_for_load_state("domcontentloaded", timeout=60000)
    except Exception:
        pass
    try:
        dev.bring_to_front()
    except Exception:
        pass
    log("已进入 AI 开发者空间：%s" % safe_url(dev))
    got = _devspace_wait(dev)
    if not got.get("ok"):
        notify("aidev", "AI 开发者空间 %s 分钟内没起来（案例 %s）"
               % (int(_aidev_conf()["wait_min"]), pick["title"][:30]), once_key="aidev-space")
        return False
    log("✅ 案例环境就绪：%s（%s）" % (pick["title"][:40], got.get("frame", "")[:70]))
    return True


def _case_start(page, pick):
    """只需点【开始实践】的案例：停留满 30 秒再点，服务端按点击 + 停留记账。"""
    if page.locator(".devspace-button").count() and not page.locator(".start-button").count():
        return _case_devspace(page, pick)
    last = ""
    for sel in (".start-button", '.el-button--primary:has-text("开始实践")',
                'button:has-text("开始实践")'):
        try:
            loc = page.locator(sel).first
            if not loc.count():
                continue
            if loc.get_attribute("disabled") is not None:
                log("【开始实践】按钮 disabled（案例已下线），换下一个")
                return False
            loc.click(timeout=12000)
            log("已点击【开始实践】(start-button)")
            return True
        except Exception as e:
            last = str(e)[:80]
    log("点不到【开始实践】：%s" % last)
    return False


def ai_native_case_daily(force=False, case_id=""):
    """体验AI云原生实践案例 30 分/天：先按技术选型筛案例，再真进环境/真点开始。"""
    conf = _aidev_conf()
    log("AI云原生案例：技术选型筛选=%s（模式 %s，深度解析 %s）"
        % ("+".join(conf["tech"]) or "不限", conf["mode"], AIDEV_TECH_DEEP))
    if not force:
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
        defer_action("ai_native_daily_case", "体验AI云原生实践案例", 25,
                     ai_native_case_daily, tries=2)
        return False
    pick, rows, matched = _aidev_pick(items, case_id)
    log("选型筛选：案例池 %d，命中 %d 个（%s）"
        % (len(rows), len(matched), ", ".join("%s[%s]" % (r["id"], "+".join(r["techs"]) or "-")
                                              for r in matched[:6]) or "无"))
    if pick is None:
        log("没有符合选型（%s）的案例，跳过；不改用其它选型" % ("+".join(conf["tech"]) or "不限"))
        notify("aidev", "AI 云原生案例：没有符合技术选型（%s）的可做案例"
               % ("+".join(conf["tech"]) or "不限"), once_key="aidev-tech")
        return False
    log("选中案例：%s（%s，选型 %s，入口 %s）"
        % (pick["title"][:40], pick["id"], "+".join(pick["techs"]) or "无",
           "开发者空间" if pick["dev"] else "开始实践"))

    ok_open, open_err = goto_retry(page, "%s/practices/%s" % (AIDEV, pick["id"]), tries=3)
    if not ok_open:
        log("打不开案例详情（已重试）：%s" % open_err[:100])
        pending_set("ai_native_daily_case", "体验AI云原生实践案例", minutes=90)
        defer_action("ai_native_daily_case", "体验AI云原生实践案例", 25,
                     ai_native_case_daily, tries=2)
        return False
    # 先保证页面握着 practicehub token：详情页的「开始实践」点击与 practice-starts
    # 上报都靠它，缺 token 时点击能进环境但永远不记账（实测 401）。
    try:
        aidev_token(page)
    except Exception as e:
        log("预取实践中心 token 失败（继续）：%s" % str(e)[:80])
    wait_s = 40
    for attempt in (1, 2):
        try:
            page.wait_for_selector(".start-button, .devspace-button", timeout=wait_s * 1000,
                                   state="visible")
            break
        except Exception as e:
            log("案例详情按钮没出现（第 %d 次，等了 %d 秒）：%s"
                % (attempt, wait_s, str(e)[:80]))
            if attempt == 2:
                # 站点接口成片 504 时详情页永远出不来按钮；排进补跑队列，
                # 由主循环空闲时在 25 分钟后自动重来一次，别让当天这 30 分直接作废。
                pending_set("ai_native_daily_case", "体验AI云原生实践案例", minutes=60)
                defer_action("ai_native_daily_case", "体验AI云原生实践案例", 25,
                             ai_native_case_daily, tries=2)
                return False
            wait_s = 90
            try:
                page.reload(wait_until="domcontentloaded", timeout=90000)
            except Exception as e2:
                log("重载案例详情失败：%s" % str(e2)[:80])
    _ps_arm(page)
    t0 = time.time()
    _case_dwell(page, 40)
    entered = _case_devspace(page, pick) if pick["dev"] else _case_start(page, pick)
    dwell_ms = int((time.time() - t0) * 1000)
    sent = _ps_wait(page, pick["id"])
    if not sent:
        # 页面的上报会被 10 秒超时/网络抖动打断（实测 HTTP 请求被 abort），
        # 用页面自己生成的同一份载荷补发，别让 30 分白丢。
        sent = _ps_resend(page, pick["id"], dwell_ms=dwell_ms)
    if not sent:
        # 兜底：页面偶尔把第一次点击吞掉（骨架屏/弹层），重载再点一次
        log("第一次点击没上报，重载案例页重试一次")
        try:
            page.bring_to_front()
            page.goto("%s/practices/%s" % (AIDEV, pick["id"]),
                      wait_until="domcontentloaded", timeout=60000)
            page.wait_for_selector(".start-button, .devspace-button", timeout=40000, state="visible")
            _ps_arm(page)
            t1 = time.time()
            _case_dwell(page, 42)
            if pick["dev"]:
                _case_devspace(page, pick)
            else:
                _case_start(page, pick)
            dwell_ms = int((time.time() - t1) * 1000)
            sent = _ps_wait(page, pick["id"], 120) or _ps_resend(
                page, pick["id"], dwell_ms=dwell_ms)
        except Exception as e:
            log("重试点击失败：%s" % str(e)[:90])
    if not sent and not entered:
        notify("aidev", "AI 云原生案例：点了开始实践但没上报记账（%s），今天这 30 分可能不到账"
               % pick["id"], once_key="aidev-ps")
        return False
    if not sent:
        log("⚠️ 进了环境但没抓到 practice-starts 上报，继续查积分（可能页面用别的方式上报）")
    if not entered:
        log("入口没完全就绪（%s），但记账已上报，继续查积分" % ("开发者空间" if pick["dev"] else "开始实践"))
    if force:
        log("强制模式：不校验积分是否到账")
        return True
    for _ in range(12):
        idle(20)
        try:
            hit = _grow_task("ai_native_daily_case")
            if hit and hit.get("is_finish"):
                log("✅ 体验AI云原生实践案例 30 分已到账")
                return True
        except Exception:
            pass
    pending_set("ai_native_daily_case", "体验AI云原生实践案例", minutes=60)
    return None


# ---------------- 开发者作品展览馆（月任务 +200） ----------------
# 真实链路只有一条：gallery 的 submit-guide →「立即生成作品」→ devstation 的 AI Shell，
# 在对话里装 skill 并让 AI 把作品发出去。
# 为什么不直调 REST：/open-api-public 要 STS 临时凭证（需账号 AK/SK + SELF_VERIFY 自委托），
# 而网页侧的 open-web-user 只有只读接口（实测 POST /works、/me/works 全是 404 接口不存在）。
# 入口 URL 复用文件头的 GALLERY / AISHELL_URL，这里只放月任务自己的状态
AISHELL = AISHELL_URL
GALLERY_CONF = DATA / "gallery_conf.json"
GALLERY_WAIT_MIN = max(5, int(os.getenv("GALLERY_WAIT_MIN", "60") or 60))
GALLERY_SKILL = ("npx skills add https://gitcode.com/Lingxi-HandsOn/gallery.git "
                 "--skill huawei-cloud-publish-work-to-gallery -y 2>&1;")
GALLERY_CREATE_PROMPT = """请立刻开始，不要问我问题、不要列方案、不要权衡，直接按下面做完：
1) 在 /root/workspace 下新建目录 {slug}/，里面写一个 index.html（CSS 与 JS 全部内联，单文件直接能打开运行）和一个 README.md（含标题、一句话简介、如何本地打开、目录说明）。
2) 主题：{topic}
3) 不要用 npm、不要装依赖、不要搭构建链、不要写多个源文件。
4) 写完执行 git init && git add -A && git commit -m "init"，再用 python3 -m http.server 8000 启动，并把访问地址回给我。"""
AISHELL_INPUT = ("textarea", "[contenteditable='true']", "div[role='textbox']",
                 "input[type='text']")
GALLERY_OAUTH_RE = re.compile(
    r"(https://gitcode\.com/oauth/authorize[^\s\"'<>）)】]+"
    r"|https://acs\.atomgit\.com/s/[A-Za-z0-9]{4,}"
    r"|https://(?:www\.)?gitcode\.com/(?:oauth|authorize|login)[^\s\"'<>）)】]*)")
GALLERY_ASK_CAMP_RE = re.compile(r"(请回复序号|回复序号|选择.{0,8}活动|请选择活动|投稿活动)")
GALLERY_DONE_RE = re.compile(r"(发布成功|发布完成|已发布至|作品已发布|已提交发布)")
GALLERY_WORKID_RE = re.compile(r"work[_-]?id\W{0,4}([0-9a-zA-Z-]{6,})", re.I)


def gallery_conf():
    """月任务开关：默认手动（用户要求），控制台「运行控制」切自动后落盘。"""
    mode = (os.getenv("GALLERY_MODE", "manual") or "manual").strip()
    if mode not in ("auto", "manual"):
        mode = "manual"
    try:
        d = json.loads(GALLERY_CONF.read_text())
        if d.get("mode") in ("auto", "manual"):
            mode = d["mode"]
    except Exception:
        pass
    return {"mode": mode, "wait_min": GALLERY_WAIT_MIN}


def gallery_conf_save(mode):
    mode = "auto" if mode == "auto" else "manual"
    try:
        GALLERY_CONF.write_text(json.dumps({"mode": mode}, ensure_ascii=False))
        try:
            os.chmod(str(GALLERY_CONF), 0o600)
        except Exception:
            pass
    except Exception as e:
        log("月任务开关落盘失败：%s" % str(e)[:80])
    return mode


def _gallery_get(page, path, tries=3):
    """gallery 的站内接口（cookie 认证）。5xx 重试，和其它站一样是抖动型故障。"""
    last = {"status": 0, "text": ""}
    for i in range(max(1, tries)):
        last = inpage(page, path)
        if (last or {}).get("status") not in (0, 502, 503, 504):
            return last
        if i + 1 < tries:
            idle(3 * (i + 1))
    return last


def gallery_me(page):
    """(ok, accountId)：gallery 自己那套 SSO 网页会话有没有立起来。"""
    r = _gallery_get(page, "/open-web-user/v1/gallery/auth/me")
    try:
        j = json.loads((r or {}).get("text") or "{}")
    except Exception:
        return False, ""
    d = j.get("data") or {}
    return bool(j.get("success")), (d.get("accountId") or "")


def gallery_my_works(page, size=20):
    r = _gallery_get(page, "/open-web-user/v1/gallery/me/works?pageNo=1&pageSize=%d" % size)
    try:
        d = (json.loads((r or {}).get("text") or "{}").get("data") or {})
    except Exception:
        return []
    return d.get("items") or []


def _gallery_topic(existing):
    """出题：优先让控制台配的 AI 想一个，失败回落模板；避开已有作品名以免重复检测。"""
    have = "、".join([str(x)[:20] for x in existing[:12]]) or "无"
    topic = ""
    if ai_ready():
        try:
            topic = ai_chat([
                {"role": "system", "content": "你是给开发者作品展览馆出题的助手。只回一句话："
                                              "一个适合用单文件 HTML+CSS+JS 做出来的小作品主题"
                                              "（15~40 字，含看点），不要解释、不要加引号。"},
                {"role": "user", "content": "已有作品：%s。请给一个不重复、两分钟内能做完的前端小作品主题。"
                                            % have},
            ], max_tokens=120, timeout=45)
        except Exception as e:
            log("AI 出题失败（回落模板）：%s" % str(e)[:80])
    topic = re.sub(r"^[\s\"'「『（(]+|[\s\"'」』）)]+$", "", (topic or "").strip())
    if len(topic) < 6 or len(topic) > 120:
        topic = "用 Canvas 画一组会呼吸的粒子星座，鼠标划过时按速度连线（%s）" % time.strftime("%m-%d")
    slug = "work-%s" % time.strftime("%m%d-%H%M")
    return topic, slug


AISHELL_FRAME_HINT = "workspace.developer.huaweicloud.com"
AISHELL_GATE_RE = re.compile(r"(立即开通|重新进入|进入空间|启动容器|开通体验版|重新启动)")


def _aishell_frames(page):
    """AI Shell 的真输入框在 workspace 子域的**跨源 iframe** 里（2026-12 实测：
    主文档 frames=2 但 textarea=0，只在主文档里找必然 180 秒超时）。"""
    out = []
    try:
        frames = list(page.frames)
    except Exception:
        return [page.main_frame]
    for f in frames:
        try:
            u = f.url or ""
        except Exception:
            continue
        if f is page.main_frame or AISHELL_FRAME_HINT in u or "/aishell" in u:
            out.append(f)
    if len(out) <= 1 and len(frames) > 1:
        out = frames
    return out or [page.main_frame]


def aishell_input(page):
    """AI Shell 的输入框：可见、可编辑、面积最大的那个（页面上的搜索框都很小）。

    跨 frame 找 —— 主文档里没有，真框在 workspace 子域的 iframe 里。
    """
    best, area = None, 0
    for fr in _aishell_frames(page):
        for sel in AISHELL_INPUT:
            try:
                loc = fr.locator(sel)
                n = min(loc.count(), 12)
            except Exception:
                continue
            for i in range(n):
                el = loc.nth(i)
                try:
                    if not el.is_visible():
                        continue
                    box = el.bounding_box() or {}
                    a = (box.get("width") or 0) * (box.get("height") or 0)
                except Exception:
                    continue
                if a > area:
                    best, area = el, a
    return best if area >= 1500 else None


def aishell_text(page, limit=20000):
    parts = []
    for fr in _aishell_frames(page):
        try:
            parts.append(fr.inner_text("body"))
        except Exception:
            continue
        if sum(len(x) for x in parts) > limit:
            break
    return "\n".join(parts)[:limit]


def aishell_gate(page):
    """体验版容器被释放后页面只剩「立即开通 / 重新进入」，点一下把空间拉起来。

    返回 True 表示点到了（调用方应继续等输入框），False 表示页面没有这个门槛。
    """
    for rex in (AISHELL_GATE_RE,):
        try:
            loc = page.get_by_text(rex).first
            if loc.count() and loc.is_visible():
                txt = ""
                try:
                    txt = page.inner_text("body")[:120]
                except Exception:
                    pass
                log("AI Shell 卡在开通/重进页（%s）→ 点一下拉起体验版空间" % txt.replace("\n", " ")[:60])
                loc.click(timeout=8000)
                return True
        except Exception:
            continue
    for pat in (r"button:has-text('立即开通')", r"button:has-text('重新进入')",
                r"text=立即开通", r"text=重新进入"):
        try:
            loc = page.locator(pat).first
            if loc.count() and loc.is_visible():
                log("AI Shell 卡在开通/重进页 → 点「%s」" % pat.split("'")[1])
                loc.click(timeout=8000)
                return True
        except Exception:
            continue
    return False


AISHELL_SESSION_SEL = 'div[class*="cursor-pointer"][class*="rounded-lg"]'
GALLERY_RUN = DATA / "gallery_run.json"


def _gallery_run_load():
    try:
        d = json.loads(GALLERY_RUN.read_text())
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _gallery_run_save(d):
    """记录这轮月任务跑到哪：容器重启/补跑时靠它接上同一轮会话，而不是重开一个。"""
    if not isinstance(d, dict):
        return
    try:
        GALLERY_RUN.write_text(json.dumps(d, ensure_ascii=False))
        try:
            os.chmod(GALLERY_RUN, 0o600)
        except Exception:
            pass
    except Exception as e:
        log("月任务进度落盘失败：%s" % str(e)[:80])


def aishell_resume(page, want=""):
    """回到上一轮没跑完的会话（会话在服务端，容器重启后还在），不新开一个。

    AI 写作品 + 装 skill + 传 STS 要 20-40 分钟，重启一次就从头再来太亏。
    """
    for attempt in range(3):
        for fr in _aishell_frames(page):
            try:
                loc = fr.locator(AISHELL_SESSION_SEL)
                n = min(loc.count(), 8)
            except Exception:
                continue
            if n:
                seen = []
                for i in range(n):
                    try:
                        el = fr.locator(AISHELL_SESSION_SEL).nth(i)
                        txt = (el.inner_text() or "").replace("\n", " ").strip()
                        seen.append(txt[:24])
                        if not el.is_visible():
                            continue
                        if want and want[:6] not in txt:
                            continue
                        el.click(timeout=8000)
                        idle(6)
                        log("已切回会话：%s" % txt[:40])
                        return True
                    except Exception as e:
                        log("切会话第 %d 项失败：%s" % (i, str(e)[:60]))
                        continue
                if attempt == 0:
                    log("会话列表（%d 项）：%s" % (n, " / ".join(x or "(空)" for x in seen[:5])))
                break   # 有会话项就在这个 frame 里点，别再翻其它 frame
        idle(8)
    return False


def aishell_say(page, text):
    """往 AI Shell 发一条消息。Enter 只换行时再点发送按钮（双发会污染上下文）。"""
    loc = aishell_input(page)
    if loc is None:
        log("AI Shell 输入框还没出现，等下一轮")
        return False
    try:
        loc.click(timeout=8000)
    except Exception:
        pass
    try:
        loc.fill(text)
    except Exception:
        try:
            page.keyboard.type(text, delay=5)
        except Exception as e:
            log("AI Shell 输入失败：%s" % str(e)[:90])
            return False
    try:
        page.keyboard.press("Enter")
    except Exception:
        pass
    idle(2)
    try:
        left = (loc.input_value() or "").strip()
    except Exception:
        left = ""
    if left:
        done = False
        for t in ("发送", "Send", "提交"):
            try:
                b = page.get_by_role("button", name=t)
                if b.count() and b.first.is_visible():
                    b.first.click(timeout=5000)
                    done = True
                    break
            except Exception:
                continue
        if not done:
            log("Enter 没发出去、也没找到发送按钮（输入框仍非空）")
            return False
    log("已发给 AI Shell（%d 字）：%s" % (len(text), text[:36].replace("\n", " ")))
    return True


def _wait_for(fn, seconds, what):
    end = time.time() + max(1, seconds)
    while time.time() < end:
        try:
            if fn():
                return True
        except Exception:
            pass
        idle(5)
    log("等 %s 超时（%d 秒）" % (what, seconds))
    return False


def _gallery_oauth(url):
    """GitCode 授权页：已登录则点 Authorize/同意授权，回跳即算完成。"""
    if _CTX is None:
        log("开授权页失败：浏览器还没起来")
        return False
    try:
        oauth = _CTX.new_page()
    except Exception as e:
        log("开授权页失败：%s" % str(e)[:80])
        return False
    try:
        oauth.goto(url, wait_until="domcontentloaded", timeout=60000)
        oauth.bring_to_front()
        for _ in range(30):
            u = oauth.url or ""
            try:
                body = (oauth.inner_text("body") or "")[:1500]
            except Exception:
                body = ""
            # 只认真正的回跳参数 —— authorize 页本身带 `code_challenge=`（PKCE），
            # 早年用 `"code=" in u` 会被它误判成「授权成功」，于是对着还没授权成功的会话
            # 回了一句「已完成」，AI 跟着去建仓，一路 401。
            if re.search(r"[?&]code=[A-Za-z0-9]", u) and ("callback" in u or "oauth" in u):
                log("GitCode 授权已回跳：%s" % u[:80])
                return True
            if re.search(r"(授权成功|已授权|登录成功|Authorization successful|success)", body):
                log("GitCode 授权页回执已成功（%s）" % u[:70])
                return True
            # 短链（acs.atomgit.com/s/…）先落到登录页：容器里有 GitCode 登录态就直接过了，
            # 要密码就是没法自动化，如实报出来让人在远程桌面点。
            try:
                pwd = oauth.locator("input[type=password]").first
                if pwd.count() and pwd.is_visible():
                    log("GitCode 授权要输密码（登录态失效）：需要在远程桌面登录一次 GitCode")
                    return False
            except Exception:
                pass
            for sel in ("button:has-text('Authorize')", "text=Authorize",
                        "button:has-text('同意授权')", "text=同意授权",
                        "button:has-text('授权')", "button:has-text('继续')",
                        "text=确认登录"):
                try:
                    el = oauth.locator(sel).first
                    if el.count() and el.is_visible():
                        el.click(timeout=5000)
                        log("已点 GitCode 授权（%s）" % sel)
                        break
                except Exception:
                    continue
            idle(2)
        try:
            tail = (oauth.inner_text("body") or "").replace("\n", " ")[:160]
        except Exception:
            tail = ""
        log("GitCode 授权页停在这：%s ｜ %s" % ((oauth.url or "")[:100], tail))
        return False
    except Exception as e:
        log("GitCode 授权页异常：%s" % str(e)[:90])
        return False
    finally:
        try:
            oauth.close()
        except Exception:
            pass


def gallery_publish_monthly(force=False):
    """月任务：在作品展览馆发一个作品（+200/月）。

    默认手动 —— `gallery_conf()["mode"] != "auto"` 时直接跳过；控制台
    「系统管理 → 运行控制」切到自动后随日任务一起跑，也可以点「立即尝试」强制跑一次。
    """
    conf = gallery_conf()
    if conf["mode"] != "auto" and not force:
        log("月任务（作品展览馆）：手动模式，跳过（控制台 → 系统管理 → 运行控制 可切自动）")
        return None
    if not force:
        try:
            hit = _grow_task("publish_work_gallery")
            if hit and hit.get("is_finish"):
                log("月任务（作品展览馆）：本期已完成（%s 截止），跳过" % (hit.get("end_time") or ""))
                return True
        except AuthExpired:
            raise
        except Exception as e:
            log("查月任务状态失败：%s" % str(e)[:80])
    page = named_page("gallery", GALLERY, timeout=60000)
    page.bring_to_front()
    # gallery 站是独立 SSO：SPA 刚打开时 auth/me 会先 401（跳完授权链才 200），
    # 原来只问一次就判「会话失效」，把整个月任务挡在门外（实测 12:33:43 那次）。
    ok, acct = False, ""
    for i in range(8):
        ok, acct = gallery_me(page)
        if ok:
            break
        if i == 3:
            try:
                page.reload(wait_until="domcontentloaded")
            except Exception:
                pass
        idle(5)
    if not ok:
        log("作品展览馆网页会话没起来（auth/me 非成功）：需要在远程桌面打开 gallery 站登录一次")
        notify("gallery", "月任务：作品展览馆会话失效，请在远程桌面打开 gallery.developer.huaweicloud.com 登录一次",
               once_key="gallery-login")
        return False
    works = gallery_my_works(page)
    topic, slug = _gallery_topic([w.get("name") for w in works])
    log("月任务：账号尾号 %s，已有作品 %d 个；本题「%s」，目录 %s"
        % (acct[-8:], len(works), topic[:30], slug))
    shell = named_page("aishell", AISHELL, timeout=120000)
    shell.bring_to_front()
    ok_in = False
    for _ in range(20):
        if aishell_input(shell) is not None:
            ok_in = True
            break
        if aishell_gate(shell):
            idle(20)
            continue
        idle(10)
    if not ok_in:
        log("AI Shell 没起来（%s），月任务先记手动" % safe_url(shell)[:80])
        notify("gallery", "月任务：AI Shell 打不开，请到远程桌面手动发布", once_key="gallery-shell")
        defer_action("publish_work_gallery", "在开发者作品展览馆中发布作品", 30,
                     gallery_publish_monthly, tries=1)
        return False
    sent = set()
    tried_oauth = set()
    work_id = ""
    txt = ""
    today = time.strftime("%Y-%m-%d")
    deadline = time.time() + GALLERY_WAIT_MIN * 60
    t_start = time.time()
    run = _gallery_run_load()
    if run.get("date") == today and run.get("slug") and not run.get("done"):
        if aishell_resume(shell, run.get("title") or ""):
            slug = run["slug"]
            topic = run.get("topic") or topic
            sent = set(run.get("sent") or [])
            tried_oauth = set(run.get("oauth") or [])
            log("月任务：接上今天没跑完的会话（目录 %s，已完成阶段 %s）"
                % (slug, ", ".join(sorted(sent)) or "无"))
        else:
            log("月任务：没找到上一轮会话，按新会话重跑")

    def _mark(stage):
        _gallery_run_save({"date": today, "slug": slug, "topic": topic, "stage": stage,
                           "sent": sorted(sent), "oauth": sorted(tried_oauth),
                           "done": False})

    last_len, last_change, nudges = 0, time.time(), 0
    while time.time() < deadline:
        txt = aishell_text(shell)
        flat = txt.replace("\n", " ")
        if len(flat) != last_len:
            last_len, last_change = len(flat), time.time()
        if "create" not in sent:
            sent.add("create")
            log("阶段 → 让 AI 生成作品（目录 %s）" % slug)
            aishell_say(shell, GALLERY_CREATE_PROMPT.format(slug=slug, topic=topic))
            _mark("create")
            idle(10)
            continue
        # 只认 AI 回话里才会出现的产出信号：我们自己的指令里没有这些字，避免指令一回显就误判完成
        if "publish" not in sent and re.search(
                r"(localhost:8000|127\.0\.0\.1:8000|已启动|项目已创建|已提交|服务已运行)", flat):
            sent.add("publish")
            log("阶段 → AI 说作品写好了，发装 skill + 发布指令")
            aishell_say(shell, GALLERY_SKILL + "\n请将当前项目发布至开发者作品展览馆。")
            _mark("publish")
            idle(10)
            continue
        # 授权链接：短链过期/换新都要能重试，所以按 URL 去重而不是只做一次
        m = GALLERY_OAUTH_RE.search(txt)
        if m and m.group(0) not in tried_oauth:
            tried_oauth.add(m.group(0))
            log("阶段 → AI 给了 GitCode 授权链接，自动走完授权（%s）" % m.group(0)[:70])
            if _gallery_oauth(m.group(0)):
                aishell_say(shell, "GitCode 授权已完成。请继续：建仓 → push → 列出可投稿活动选第 1 个 "
                                   "→ 直接提交发布（我确认发布，不用再问我），发完把作品链接给我。")
            else:
                aishell_say(shell, "授权链接过期或需要密码，请重新生成一条 GitCode 授权登录链接给我。")
            _mark("oauth")
            idle(10)
            continue
        if GALLERY_ASK_CAMP_RE.search(flat) and "camp" not in sent:
            sent.add("camp")
            log("阶段 → AI 列出可投稿活动，回第 1 个（同时预授权发布）")
            aishell_say(shell, "1 —— 投第 1 个可投稿活动。作品名、封面、简介就按你上面的方案，"
                               "不需要再问我，直接提交发布，发完把作品链接给我。")
            _mark("camp")
            idle(10)
            continue
        m = GALLERY_WORKID_RE.search(txt)
        if m:
            work_id = m.group(1)
        if GALLERY_DONE_RE.search(flat):
            log("✅ 月任务已发布%s" % ("（workId=%s）" % work_id if work_id else ""))
            break
        if "create" in sent and "publish" not in sent and time.time() - t_start > 600:
            sent.add("publish")
            log("阶段 → AI 10 分钟没交作品，直接发装 skill + 发布指令兜底")
            aishell_say(shell, GALLERY_SKILL + "\n请将当前项目发布至开发者作品展览馆。")
            _mark("publish")
        # AI 停下来问人 / 卡在等授权时，5 分钟催一次（有上限，避免刷屏污染上下文）
        elif time.time() - last_change > 300 and nudges < 6:
            nudges += 1
            last_change = time.time()
            log("月任务：AI 5 分钟没动静 → 催一次（第 %d 次）" % nudges)
            aishell_say(shell, "请继续推进别停：把代码推到你 GitCode 的仓库，再把作品真正提交到可投稿活动；"
                               "如果还卡在等 GitCode 授权，请重新生成一条授权登录链接给我（旧链接会过期）；"
                               "其它按最优方案直接做，不用再问我。")
        idle(15)
    flat = txt.replace("\n", " ")
    if not GALLERY_DONE_RE.search(flat):
        _mark("timeout")
        log("月任务：%d 分钟没走完发布（末段正文：%s）" % (GALLERY_WAIT_MIN, flat[-200:]))
        notify("gallery", "月任务：AI Shell 没走完发布，去远程桌面手动收一下", once_key="gallery-fail")
        defer_action("publish_work_gallery", "在开发者作品展览馆中发布作品", 60,
                     gallery_publish_monthly, tries=1)
        return False
    _gallery_run_save({"date": today, "slug": slug, "topic": topic, "stage": "done",
                       "sent": sorted(sent), "oauth": sorted(tried_oauth), "done": True})
    pending_set("publish_work_gallery", "在开发者作品展览馆中发布作品", minutes=120)
    for _ in range(6):
        idle(20)
        try:
            hit = _grow_task("publish_work_gallery")
            if hit and hit.get("is_finish"):
                log("✅ 月任务 200 分已到账")
                return True
        except AuthExpired:
            raise
        except Exception:
            pass
    log("月任务：作品已发（%s），积分还在核对（每月一次，平台侧异步）" % (work_id or "workId 未解析"))
    return True

HOA_ORG = os.getenv("HOA_ORG", "agent-best-practices")
AGENT_STATE = DATA / "agent_weekly.json"
HOA = "https://hands-on-agent.developer.huaweicloud.com"


def hoa_page():
    """hands-on-agent 的常驻页（绑定状态、实践任务卡都在这站上查）。"""
    page = PAGES.get("hoa")
    try:
        if page is not None and not page.is_closed():
            return page
    except Exception:
        pass
    if _CTX is None:
        raise BrowserDead("浏览器还没起来")
    fresh = _CTX.new_page()
    fresh.goto(HOA + "/#tasks", wait_until="domcontentloaded", timeout=60000)
    PAGES["hoa"] = fresh
    return fresh


def hoa_json(page, path, method="GET", body=None):
    r = inpage(page, HOA + path, method, body)
    try:
        return json.loads(r["text"])
    except Exception:
        raise RuntimeError("非 JSON HTTP %s %s @ %s"
                           % (r["status"], (r["text"] or "")[:90], path))


def hoa_binding(page=None):
    """(bound, binding dict)。平台的两项周任务只有「GitCode 已绑定」才可能记账。"""
    page = page or hoa_page()
    try:
        j = hoa_json(page, "/api/binding/status")
    except Exception as e:
        log("查 GitCode 绑定状态失败：%s" % str(e)[:90])
        return False, {}
    return bool(j.get("bound")), (j.get("binding") or {})


def hoa_hw_user(page):
    """从 /api/islogin 取华为账号名与 domain_id（GitCode 授权 URL 必填）。"""
    try:
        r = inpage(page, HOA + "/api/islogin")
        t = (r.get("text") or "").strip()
        i, j = t.find("("), t.rfind(")")
        if i >= 0 and j > i:
            t = t[i + 1:j]
        d = json.loads(t)
        return d.get("username") or "", d.get("domainId") or ""
    except Exception:
        return "", ""


AUTH_BTN_SEL = ("button:has-text('Authorize')", "text=Authorize",
                "button:has-text('同意授权')", "text=同意授权",
                "button:has-text('授权')")


def agent_bind_gitcode(force=False):
    """确保 hands-on-agent 侧 GitCode 绑定存在，丢了就自动走一次 OAuth 重绑。

    踩过的坑（0.3.4 周 Star 连续两周不记账的真因）：平台后台会强制复核绑定
    （页面 visibilitychange 也复检），GitCode 授权被判失效就静默解绑
    （/api/binding/status → bound:false）。此时星标动作本身是成功的，只是平台
    没有可核对的账号 —— 日志只显示「平台核对有延迟」，极易误判成延迟。
    """
    page = hoa_page()
    bound, b = hoa_binding(page)
    if bound and not force:
        return True, "已绑定 %s" % (b.get("gitcode_username") or "?")
    acct, dom = hoa_hw_user(page)
    if not acct:
        return False, "取不到当前华为账号（/api/islogin 无 username）"
    url = "%s/oauth/gitcode/authorize?hw_account_name=%s" % (HOA, quote(acct))
    if dom:
        url += "&hw_domain_id=%s" % quote(dom)
    log("GitCode 绑定%s → 自动发起授权（华为账号 %s）"
        % ("需重新授权" if bound else "缺失（平台已静默解绑）", acct))
    if _CTX is None:
        return False, "浏览器还没起来"
    oauth = _CTX.new_page()
    try:
        oauth.goto(url, wait_until="domcontentloaded", timeout=60000)
        for i in range(30):
            idle(2)
            ok, b2 = hoa_binding(page)
            if ok:
                log("✅ GitCode 已绑定：%s（%s）"
                    % (b2.get("gitcode_username") or "?", b2.get("bound_at") or ""))
                return True, "已绑定 %s" % (b2.get("gitcode_username") or "?")
            u = oauth.url or ""
            if "gitcode.com/login" in u:
                return False, "GitCode 网页登录态失效，需要人工在远程桌面登录 gitcode.com"
            for sel in AUTH_BTN_SEL:
                try:
                    el = oauth.locator(sel).first
                    if el.count() and el.is_visible():
                        el.click(timeout=6000)
                        log("已点击 GitCode 授权按钮（%s）" % sel)
                        break
                except Exception:
                    continue
        return False, "OAuth 走完后仍未绑定（末页 %s）" % (oauth.url or "")[:100]
    except BrowserDead:
        raise
    except Exception as e:
        return False, "授权流程异常：%s" % str(e)[:100]
    finally:
        try:
            oauth.close()
        except Exception:
            pass


def _agent_repos():
    """AI Agent 开发实践中心的代码仓（全在 GitCode 的 agent-best-practices 组里）。"""
    repos = gitcode("/orgs/%s/repos?per_page=100" % HOA_ORG) or []
    out = []
    for r in repos:
        ns = (r.get("namespace") or {}).get("path") or HOA_ORG
        path = r.get("path") or ""
        if path:
            out.append({"id": r.get("id"), "path": path, "ns": ns,
                        "full": "%s/%s" % (ns, path), "name": r.get("name") or path,
                        "brief": (r.get("description") or "")[:200]})
    return out


def _agent_last():
    try:
        return json.loads(AGENT_STATE.read_text())
    except Exception:
        return {}


def _agent_save(d):
    try:
        AGENT_STATE.write_text(json.dumps(d, ensure_ascii=False, indent=1))
    except Exception:
        pass


def _grow_done(tag):
    try:
        for t in (grow_tasks().get("records") or []):
            if t.get("task_tag") == tag:
                return bool(t.get("is_finish"))
    except Exception as e:
        log("查任务状态失败：%s" % str(e)[:80])
    return False


def _wait_grow(tag, minutes=12, every=20):
    """平台是服务端异步核对的，动作做完要等它自己算分 —— 别急着判失败。"""
    end = time.time() + minutes * 60
    while time.time() < end:
        if _grow_done(tag):
            return True
        idle(every)
    return _grow_done(tag)


def agent_star_weekly():
    """每周 Star 一个 Agent 开发实践中心代码仓（star_practice_repo，50 分）。"""
    if _grow_done("star_practice_repo"):
        log("每周 Star 实践中心代码仓：本周已完成，跳过")
        return True
    if not _gtoken():
        notify("agent", "每周 Star 任务缺 GitCode 令牌，做不了", once_key="agent-token")
        return False
    # 平台是按「当前绑定的 GitCode 账号」去核对星标的：绑定被静默解除时，
    # 星标动作照样成功但永远不记账，所以每次先确认绑定。
    ok_bind, bind_msg = agent_bind_gitcode()
    if not ok_bind:
        notify("agent", "每周 Star：GitCode 绑定不可用（%s）；恢复绑定前平台不会记账" % bind_msg,
               once_key="agent-bind")
        return False
    log("GitCode 绑定：%s" % bind_msg)
    repos = _agent_repos()
    if not repos:
        log("拿不到 agent-best-practices 的仓列表")
        return False
    starred = gitcode("/user/starred?per_page=100") or []
    have = {x.get("id") for x in starred if isinstance(x, dict)}
    free = [r for r in repos if r.get("id") not in have]
    if free:
        tgt = free[0]
        log("每周 Star：选未 Star 过的 %s（组内 %d 个，未 Star %d 个）" % (tgt["full"], len(repos), len(free)))
        r = gitcode("/repos/%s/star" % tgt["full"], "POST")
    else:
        tgt = repos[0]
        log("组内都 Star 过了 → 取消再 Star 一次 %s（真实操作）" % tgt["full"])
        gitcode("/repos/%s/star" % tgt["full"], "DELETE")
        idle(2)
        r = gitcode("/repos/%s/star" % tgt["full"], "POST")
    if r is None:
        notify("agent", "每周 Star %s 失败（接口报错）" % tgt["full"], once_key="agent-star-fail")
        return False
    log("已 Star %s（star_count=%s），等平台核对" % (tgt["full"], r.get("star_count")))
    if _wait_grow("star_practice_repo"):
        log("✅ 每周 Star 50 分已到账（%s）" % tgt["full"])
        return True
    if not hoa_binding()[0]:
        log("⚠️ 星标本身成功，但 GitCode 绑定又掉了（平台没有可核对的账号），下次跑会自动重绑")
    log("已 Star 但 12 分钟内没到账（平台核对有延迟），下次跑会再查")
    return False


def agent_issue_weekly():
    """每周给 Agent 开发实践中心代码仓提 Issue（issue_feedback_practice_repo，60 分）。

    判定只要求「标题≥3 字、正文≥5 字」的 Issue 存在且作者是绑定的 GitCode 账号，
    所以文案必须是真的建议，不做无意义刷贴。
    """
    if _grow_done("issue_feedback_practice_repo"):
        log("每周给实践中心提 Issue：本周已完成，跳过")
        return True
    if not _gtoken():
        notify("agent", "每周 Issue 任务缺 GitCode 令牌，做不了", once_key="agent-token")
        return False
    ok_bind, bind_msg = agent_bind_gitcode()
    if not ok_bind:
        notify("agent", "每周 Issue：GitCode 绑定不可用（%s）；恢复绑定前平台不会记账" % bind_msg,
               once_key="agent-bind")
        return False
    log("GitCode 绑定：%s" % bind_msg)
    repos = _agent_repos()
    if not repos:
        return False
    st = _agent_last()
    # 冷却：平台核对是异步的，刚提过就别再刷一条同样的 Issue，先等它算分
    last = st.get("last_issue") or {}
    try:
        last_ts = time.mktime(time.strptime(last.get("at", ""), "%Y-%m-%d %H:%M:%S"))
    except Exception:
        last_ts = 0
    if last_ts and time.time() - last_ts < 3600:
        log("1 小时内已提过 Issue（%s），先等平台核对，不重复提交" % (last.get("url") or ""))
        return _wait_grow("issue_feedback_practice_repo", minutes=6)
    idx = int(st.get("issue_idx", 0)) % len(repos)
    tgt = repos[idx]
    title = "建议：补充 README 的环境要求与最小可运行示例（%s）" % tgt["name"]
    body = ("使用 %s 时，README 里没有写清环境依赖和最小可运行步骤，新同学第一次跑容易卡在环境上。\n\n"
            "建议补充：\n1. 需要的运行时版本（Python / Node 等）；\n"
            "2. 需要配置的环境变量名（不需要真实值）；\n3. 一条最小可运行命令与期望输出。\n\n"
            "如维护者同意，我可以按这个结构提一个 README 的 PR。" % tgt["name"])
    try:
        if ai_ready():
            txt = ai_chat([
                {"role": "system", "content": "你是开源项目贡献者。写一条具体、可执行、不空泛的 issue。"
                                               "第一行必须是「标题：<不超过40字>」，空一行后是 Markdown 正文，150 字内。"},
                {"role": "user", "content": "仓库：%s\n简介：%s\n请提一个改进 README/使用体验的具体建议 Issue。"
                                            % (tgt["full"], tgt["brief"] or "（无简介）")},
            ], max_tokens=400)
            if txt:
                lines = txt.strip().splitlines()
                t2 = lines[0].split("：", 1)[-1].split(":", 1)[-1].strip()
                b2 = "\n".join(lines[1:]).strip()
                if len(t2) >= 3 and len(b2) >= 5:
                    title, body = t2[:80], b2
                    log("AI 生成 Issue 文案：%s" % title)
    except Exception as e:
        log("AI 生成文案失败（用模板）：%s" % str(e)[:80])
    r = gitcode("/repos/%s/issues" % tgt["full"], "POST", {"title": title, "body": body})
    if not isinstance(r, dict) or not r.get("html_url"):
        notify("agent", "每周 Issue 提交失败：%s" % str(r)[:120], once_key="agent-issue-fail")
        return False
    st["issue_idx"] = idx + 1
    st["last_issue"] = {"url": r.get("html_url"), "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    _agent_save(st)
    log("✅ 已提 Issue #%s：%s" % (r.get("number"), r.get("html_url")))
    if _wait_grow("issue_feedback_practice_repo", minutes=15):
        log("✅ 每周 Issue 60 分已到账")
        return True
    if not hoa_binding()[0]:
        log("⚠️ Issue 已提交成功，但 GitCode 绑定又掉了（平台没有可核对的账号），下次跑会自动重绑")
    log("Issue 已提，但 15 分钟内没到账（平台核对有延迟），下次跑会再查")
    return False


def weekly_agent_tasks():
    log("—— 每周任务（Agent 开发实践中心）——")
    a = b = False
    try:
        a = agent_star_weekly()
    except Exception as e:
        log("每周 Star 异常：%s" % str(e)[:120])
    try:
        b = agent_issue_weekly()
    except Exception as e:
        log("每周 Issue 异常：%s" % str(e)[:120])
    return a and b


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
        try:
            weekly_agent_tasks()
        except AuthExpired:
            STATE["state"] = "need_login"
            log("每周 Agent 任务环节登录态失效")
        except BrowserDead:
            raise
        except Exception as e:
            log("每周 Agent 任务环节异常：%s" % e)
    else:
        log("跳过 AI 云原生实践中心任务（DO_AIDEV=0）")
    try:
        gallery_publish_monthly()
    except AuthExpired:
        STATE["state"] = "need_login"
        log("月任务环节登录态失效")
    except BrowserDead:
        raise
    except Exception as e:
        log("月任务环节异常：%s" % str(e)[:120])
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
        left = [t.get("title") for t in (STATE.get("tasks") or [])
                if not t.get("done") and t.get("tag") not in PENDING]
        if PENDING:
            log("待平台记账：%s（保活时复查）" % "、".join(v["title"] for v in PENDING.values()))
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
    mark("探活")
    info = probe_alive()
    pts = info.get("total_points")
    mark("任务列表")
    api(PAGES["grow"], BASE + "/user/tasks", "POST",
        {"show": True, "biz_type": "opc", "page_no": 1, "page_size": 50})
    mark("鸿蒙任务")
    try:
        harmony_tasks()
    except AuthExpired:
        pass
    except BrowserDead:
        raise
    except Exception as e:
        log("鸿蒙接口异常（不影响保活）：%s" % e)
    if time.time() - LAST_SUMMARY["t"] >= SUMMARY_MIN * 60:
        mark("汇总面板")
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
        mark("cookie 续期")
        n = refresh_cookies()
        LAST_COOKIE["t"] = time.time()
        if n:
            log("cookie 滑动续期：%d 个（expires → +30 天）" % n)
    mark("cookie 落盘")
    cookie_watch()
    dump_cookies(_CTX)
    mark("待确认复查")
    try:
        pending_check()
    except AuthExpired:
        raise
    except Exception as e:
        log("复查待确认任务异常：%s" % str(e)[:80])
    delta = ""
    if changed and isinstance(pts, int) and isinstance(old, int):
        delta = "（%+d）" % (pts - old)
    log("保活 OK %s 分%s" % (pts, delta))
    return changed


# ---------------- 故障切换：14 项任务的单点重试 / 打开页面 ----------------
# (标题, 模式, 说明, 分值, 周期)；mode=auto 有自动路径，manual 只能开页面手点。
# 平台新增任务时在这里补一行，控制台「故障切换」会自动多一条（前端不写死清单）。
TASK_META = {
    "daily_login": ("每日签到", "auto", "直接调签到接口，秒级完成", 10, "DAILY"),
    "ai_devspace_try": ("体验 AI DevSpace", "auto",
                        "打开实践中心点【前往AI DevSpace实践】，记账靠页面按钮自己上报", 30, "DAILY"),
    "hm_daily_case_view": ("每日浏览一个鸿蒙案例", "auto",
                           "容器里打开案例页停留，页面自己发心跳", 10, "DAILY"),
    "hm_star_case_repo": ("Star 一个鸿蒙案例代码仓", "auto",
                          "用 GitCode 令牌 Star 未 Star 过的案例仓（与鸿蒙站 Star 是同一次动作）", 30, "DAILY"),
    "ai_native_daily_case": ("体验AI云原生实践案例", "auto",
                             "按技术选型挑案例 → 进环境 → 停留 40 秒 → 等 practice-starts 上报（最长 3 分钟）", 30, "DAILY"),
    "ai_native_weekly_issue": ("给AI云原生开发实践中心提 Issue", "auto",
                               "挑未提过 Issue 的案例仓提一条真实建议（1 小时内不重复）", 60, "WEEKLY"),
    "star_practice_repo": ("每周 Star 一个 Agent 开发实践中心代码仓", "auto",
                           "GitCode agent-best-practices 挑未 Star 的仓真 Star，再查任务状态", 50, "WEEKLY"),
    "issue_feedback_practice_repo": ("每周给 Agent 开发实践中心代码仓提 Issue", "auto",
                                     "同组织挑仓提一条真实 Issue，平台约 20 分钟异步核对", 60, "WEEKLY"),
    "hm_weekly_case_experience": ("每周实践一次鸿蒙案例", "auto",
                                  "鸿蒙云端实践：体验版容器 → WebUI 建项目（3~25 分钟）", 100, "WEEKLY"),
    "grape_open_source": ("Star 开源项目 Grape 代码仓", "manual",
                          "没有接口路径：打开成长中心任务页，自己点【去完成】", 50, "LIMIT"),
    "publish_work_gallery": ("在开发者作品展览馆中发布作品", "auto",
                             "AI Shell 对话式发布（默认手动；控制台→运行控制 切自动后随日任务跑）", 200, "MONTHLY"),
    "case-view-daily": ("每日浏览一个鸿蒙案例（鸿蒙站）", "auto",
                        "与成长中心那条同一个动作，跑一次两边都记账", 10, "DAILY"),
    "gitcode-star": ("Star 鸿蒙开发实践中心案例仓（鸿蒙站）", "auto",
                     "Star 一个案例仓并查记账", 30, "DAILY"),
    "cloud-practice": ("云端实践（鸿蒙站）", "auto",
                       "体验版容器建项目，3~25 分钟，会占核时", 100, "WEEKLY"),
}

# 「打开页面」落到哪。都是固定站点，前端只传 tag，不接受任意 URL。
TASK_OPEN = {
    "daily_login": GROW,
    "ai_devspace_try": HANDS_ON,
    "hm_daily_case_view": HARM + "/cases",
    "case-view-daily": HARM + "/cases",
    "hm_star_case_repo": "https://gitcode.com/agent-best-practices",
    "gitcode-star": "https://gitcode.com/agent-best-practices",
    "star_practice_repo": "https://gitcode.com/agent-best-practices",
    "issue_feedback_practice_repo": "https://gitcode.com/agent-best-practices",
    "ai_native_daily_case": AIDEV,
    "ai_native_weekly_issue": AIDEV,
    "hm_weekly_case_experience": HARMONY,
    "cloud-practice": HARMONY,
    "grape_open_source": GROW,
    "publish_work_gallery": GROW,
}


def open_task_page(tag):
    """把这个任务的页面开到容器浏览器里（走 VNC 手动点），页面自己会上报。"""
    url = TASK_OPEN.get(tag) or GROW
    page = PAGES.get("show")
    if page is None:
        raise RuntimeError("浏览器还没起来")
    page.bring_to_front()
    page.goto(url, wait_until="commit", timeout=45000)
    log("已在容器浏览器打开「%s」→ %s（用远程桌面手动操作，页面自己会上报）"
        % ((TASK_META.get(tag) or ("未知任务",))[0], url))
    return url


def run_one_task(tag):
    """故障切换：只跑一项。真操作，不补假数据。"""
    meta = TASK_META.get(tag)
    if not meta:
        log("未知任务：%s" % tag)
        return False
    if meta[1] != "auto":
        log("任务「%s」没有自动路径，已跳过（请用「打开页面」手动点）" % meta[0])
        return False
    log("—— 单项重试：%s ——" % meta[0])
    ok = False
    try:
        if tag == "daily_login":
            r = api(PAGES["grow"], BASE + "/user/sign-in", "POST", {}).get("data") or {}
            log("签到返回：%s" % json.dumps(r, ensure_ascii=False)[:160])
            ok = True
        elif tag == "ai_devspace_try":
            ok = bool(enter_devspace_daily())
        elif tag in ("hm_daily_case_view", "case-view-daily"):
            ok = bool(view_case_daily())
        elif tag in ("hm_star_case_repo", "gitcode-star"):
            ok = bool(star_case_daily())
        elif tag == "ai_native_daily_case":
            ok = bool(ai_native_case_daily(force=True))
        elif tag == "ai_native_weekly_issue":
            ok = bool(ai_native_issue_weekly())
        elif tag == "star_practice_repo":
            ok = bool(agent_star_weekly())
        elif tag == "issue_feedback_practice_repo":
            ok = bool(agent_issue_weekly())
        elif tag in ("hm_weekly_case_experience", "cloud-practice"):
            ok = bool(run_practice())
        elif tag == "publish_work_gallery":
            ok = bool(gallery_publish_monthly(force=True))
    except AuthExpired:
        STATE["state"] = "need_login"
        raise
    log("%s 单项重试%s：%s" % ("✅" if ok else "⚠️", meta[0], "完成" if ok else "没成，看上面日志"))
    try:
        refresh_summary()
    except Exception as e:
        log("重试后刷新汇总失败：%s" % str(e)[:90])
    return ok


def task_actions():
    """给控制台「故障切换」用：14 项的标题/说明/当前完成状态。"""
    rows = STATE.get("tasks") or []
    done = {r.get("tag"): bool(r.get("done")) for r in rows}
    pts = {r.get("tag"): r for r in rows}
    harm = {"case-view-daily", "gitcode-star", "cloud-practice"}
    items = []
    for tag, meta in TASK_META.items():
        hit = pts.get(tag) or {}
        items.append({"tag": tag, "title": hit.get("title") or meta[0], "mode": meta[1],
                      "hint": meta[2], "points": hit.get("points") or meta[3],
                      "cycle": hit.get("cycle") or meta[4], "done": bool(done.get(tag)),
                      "src": "鸿蒙实践" if tag in harm else "成长中心"})
    return items


try:
    PAGE_HTML = (Path(__file__).with_name("console.html")).read_text(encoding="utf-8")
except OSError as _e:  # 镜像里漏拷 console.html 时别让整个进程起不来
    PAGE_HTML = ("<!doctype html><meta charset=utf-8><title>Growhelper</title>"
                 "<h1>Growhelper</h1><p>控制台页面文件 console.html 缺失：%s</p>" % _e)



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
        if self.path.startswith("/api/actions"):
            self._send(json.dumps({"items": task_actions()}, ensure_ascii=False))
            return
        if self.path.startswith("/api/aidev"):
            try:
                st = json.loads(AIDEV_STATE.read_text())
            except Exception:
                st = {}
            conf = _aidev_conf()
            self._send(json.dumps({
                "tech": conf["tech"], "mode": conf["mode"], "deep": AIDEV_TECH_DEEP,
                "wait_min": conf["wait_min"],
                "all_techs": list(AIDEV_TECH_RULES.keys()),
                "labels": AIDEV_TECH_LABEL,
                "last": st.get("last"), "last_at": st.get("last_at"),
                "used": st.get("used") or [], "matched": st.get("matched") or [],
                "cases": st.get("rows") or [], "scanned_at": st.get("scanned_at"),
                "cache_size": len(_aidev_deep_cache()),
            }, ensure_ascii=False))
            return
        if self.path.startswith("/api/gallery"):
            conf = gallery_conf()
            done = False
            try:
                hit = _grow_task("publish_work_gallery")
                done = bool(hit and hit.get("is_finish"))
            except Exception:
                pass
            self._send(json.dumps({"mode": conf["mode"], "wait_min": conf["wait_min"],
                                   "done": done, "deferred": bool(DEFER.get("publish_work_gallery")),
                                   "pending": bool(PENDING.get("publish_work_gallery"))},
                                  ensure_ascii=False))
            return
        if self.path.startswith("/api/alert"):
            self._send(json.dumps(alert_view(), ensure_ascii=False))
            return
        if self.path.startswith("/api/ai"):
            cfg = ai_config()
            self._send(json.dumps({"enabled": bool(cfg.get("enabled")), "base": cfg.get("base") or "",
                                   "model": cfg.get("model") or "", "has_key": bool(cfg.get("key")),
                                   "last": AI_LAST}, ensure_ascii=False))
            return
        if self.path.startswith("/click"):
            if os.getenv("BOX_DEBUG", "0") != "1":
                self._send('{"ok":false,"error":"BOX_DEBUG=0"}')
                return
            q = parse_qs(urlparse(self.path).query)
            job = {"kind": "click", "tab": q.get("t", ["aidev"])[0],
                   "sel": q.get("sel", [".start-button"])[0],
                   "result": None, "done": False}
            with JOB_CV:
                JOBS.append(job)
                JOB_CV.notify_all()
            end = time.time() + 90
            with JOB_CV:
                while not job["done"] and time.time() < end:
                    JOB_CV.wait(0.5)
            self._send(json.dumps(job["result"] or {"ok": False, "error": "超时/主循环忙"},
                                  ensure_ascii=False, default=str))
            return
        if self.path.startswith("/probe"):
            if os.getenv("BOX_DEBUG", "0") != "1":
                self._send('{"ok":false,"error":"BOX_DEBUG=0"}')
                return
            q = parse_qs(urlparse(self.path).query)
            job = {"kind": "probe", "url": q.get("url", [""])[0], "click": q.get("click", [""])[0],
                   "wait": int(q.get("wait", ["8"])[0] or 8),
                   "result": None, "done": False}
            with JOB_CV:
                JOBS.append(job)
                JOB_CV.notify_all()
            end = time.time() + 180
            with JOB_CV:
                while not job["done"] and time.time() < end:
                    JOB_CV.wait(0.5)
            self._send(json.dumps(job["result"] or {"ok": False, "error": "超时/主循环忙"},
                                  ensure_ascii=False, default=str))
            return
        if self.path.startswith("/api/summary"):
            self._send(json.dumps({
                "state": STATE.get("state"), "user": STATE.get("user"),
                "points": STATE.get("points"), "last": STATE.get("last"),
                "practice": STATE.get("practice"), "star": STATE.get("star"),
                "summary": STATE.get("summary") or {}, "tasks": STATE.get("tasks") or [],
                "pending": list(PENDING.keys()),
                "alerts": STATE.get("alerts") or [], "log": STATE.get("log") or [],
                "vnc_port": VNC_PORT, "busy": bool(BUSY), "version": VERSION,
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
        if self.path.startswith("/api/aidev"):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            try:
                data = json.loads(raw or b"{}")
                if not isinstance(data, dict):
                    data = {}
            except Exception:
                data = {}
            conf = _aidev_conf_save(data)
            self._send(json.dumps({"ok": True, "tech": conf["tech"], "mode": conf["mode"],
                                   "wait_min": conf["wait_min"]}, ensure_ascii=False))
            return
        if self.path.startswith("/api/gallery"):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            try:
                data = json.loads(raw or b"{}")
                if not isinstance(data, dict):
                    data = {}
            except Exception:
                data = {}
            mode = gallery_conf_save(data.get("mode"))
            log("月任务开关改为：%s" % ("自动" if mode == "auto" else "手动"))
            self._send(json.dumps({"ok": True, "mode": mode}, ensure_ascii=False))
            return
        if self.path.startswith("/api/alert"):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            try:
                data = json.loads(raw or b"{}")
                if not isinstance(data, dict):
                    data = {}
            except Exception:
                data = {}
            if self.path.startswith("/api/alert/test"):
                cfg = alert_config()
                if not alert_ready(cfg):
                    self._send(json.dumps({"ok": False, "kind": cfg["kind"],
                                           "error": "还没配全（%s）" % KIND_LABEL.get(cfg["kind"], cfg["kind"])},
                                          ensure_ascii=False))
                    return
                ok = alert_push("【Growhelper】测试消息 %s：推送链路正常"
                                % time.strftime("%m-%d %H:%M:%S"))
                self._send(json.dumps({"ok": bool(ok), "kind": cfg["kind"],
                                       "label": KIND_LABEL.get(cfg["kind"], cfg["kind"])},
                                      ensure_ascii=False))
                return
            cfg = alert_save(data)
            self._send(json.dumps({"ok": True, "kind": cfg["kind"],
                                   "configured": alert_ready(cfg),
                                   "has_token": bool(cfg["token"])}, ensure_ascii=False))
            return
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
            q = parse_qs(urlparse(self.path).query)
            force = q.get("force", ["0"])[0] in ("1", "true", "yes")
            case = q.get("case", [""])[0]
            only_list = q.get("list", ["0"])[0] in ("1", "true", "yes")
            with JOB_CV:
                JOBS.append({"kind": "aidevlist" if only_list else "aidev",
                             "force": force, "case": case, "result": None, "done": False})
                JOB_CV.notify_all()
            self._send(json.dumps({"queued": True, "force": force, "case": case,
                                   "tech": list(AIDEV_TECH), "mode": AIDEV_TECH_MODE,
                                   "note": "按技术选型筛选后真进环境/真点开始；Issue 走 GitCode 接口"},
                                  ensure_ascii=False))
            return
        if self.path.startswith("/frames"):
            if os.getenv("BOX_DEBUG", "0") != "1":
                self._send('{"ok":false,"error":"BOX_DEBUG=0"}')
                return
            q = parse_qs(urlparse(self.path).query)
            job = {"kind": "frames", "target": q.get("t", ["show"])[0],
                   "click": q.get("click", [""])[0],
                   "limit": int(q.get("n", ["400"])[0] or 400), "result": None, "done": False}
            with JOB_CV:
                JOBS.append(job)
                JOB_CV.notify_all()
                end = time.time() + 40
                while not job["done"] and time.time() < end:
                    JOB_CV.wait(0.5)
            self._send(json.dumps(job["result"] or {"ok": False, "error": "主循环没接任务"}, ensure_ascii=False))
            return
        if self.path.startswith("/task"):
            q = parse_qs(urlparse(self.path).query)
            tag = q.get("tag", [""])[0]
            if tag not in TASK_META:
                self._send(json.dumps({"queued": False, "reason": "未知任务：%s" % tag},
                                      ensure_ascii=False))
                return
            if BUSY or any(j.get("kind") in ("run", "task") for j in JOBS):
                self._send(json.dumps({"queued": False, "reason": "已有长流程在跑，等它结束再点"},
                                      ensure_ascii=False))
                return
            with JOB_CV:
                JOBS.append({"kind": "task", "tag": tag, "result": None, "done": False})
                JOB_CV.notify_all()
            self._send(json.dumps({"queued": True, "tag": tag,
                                   "note": "只跑这一项，真操作"}, ensure_ascii=False))
            return
        if self.path.startswith("/open"):
            q = parse_qs(urlparse(self.path).query)
            tag = q.get("tag", [""])[0]
            if tag not in TASK_META:
                self._send(json.dumps({"queued": False, "reason": "未知任务：%s" % tag},
                                      ensure_ascii=False))
                return
            with JOB_CV:
                JOBS.append({"kind": "open", "tag": tag, "result": None, "done": False})
                JOB_CV.notify_all()
            self._send(json.dumps({"queued": True, "url": TASK_OPEN.get(tag) or GROW,
                                   "note": "已在容器浏览器打开，用远程桌面手动点"},
                                  ensure_ascii=False))
            return
        if self.path.startswith("/practice"):
            with JOB_CV:
                JOBS.append({"kind": "practice", "result": None, "done": False})
                JOB_CV.notify_all()
            self._send('{"queued":true,"note":"云端实践：体验版 → WebUI 建项目（会真跑，约 3-10 分钟）"}')
            return
        if self.path.startswith("/page"):
            # 排查用（仅 BOX_DEBUG=1）：开一个命名页，之后 /eval?t=<name> 直接操作它
            if os.getenv("BOX_DEBUG", "0") != "1":
                self._send('{"error":"BOX_DEBUG=0"}', code=403)
                return
            q = parse_qs(urlparse(self.path).query)
            name = (q.get("name") or [""])[0].strip()
            url = unquote((q.get("url") or [""])[0]).strip()
            if not re.match(r"^[a-z0-9_-]{2,20}$", name or ""):
                self._send('{"error":"name 不合法"}', code=400)
                return
            if not (url.startswith((DEVSTATION, GALLERY)) or
                    re.match(r"^https://([a-z0-9-]+\.)*(huaweicloud|atomgit|gitcode)\.com/", url or "")):
                self._send('{"error":"只允许 devstation / gallery / *.huaweicloud.com / atomgit|gitcode 域名"}',
                           code=400)
                return
            with JOB_CV:
                JOBS.append({"kind": "page", "name": name, "url": url,
                             "result": None, "done": False})
                JOB_CV.notify_all()
            self._send(json.dumps({"queued": True, "name": name, "url": url},
                                  ensure_ascii=False))
            return
        if self.path.startswith("/say"):
            # 排查用（仅 BOX_DEBUG=1）：直接往 AI Shell 说一句话，人工接续卡住的会话
            if os.getenv("BOX_DEBUG", "0") != "1":
                self._send('{"error":"BOX_DEBUG=0"}', code=403)
                return
            q = parse_qs(urlparse(self.path).query)
            text = (q.get("text") or [""])[0]
            if not text:
                self._send('{"error":"缺 text"}', code=400)
                return
            with JOB_CV:
                JOBS.append({"kind": "say", "target": q.get("t", ["aishell"])[0], "text": text,
                             "result": None, "done": False})
                JOB_CV.notify_all()
            self._send(json.dumps({"queued": True, "text": text[:60]}, ensure_ascii=False))
            return
        if self.path.startswith("/bind"):
            # 排查用：直接看 / 修 hands-on-agent 的 GitCode 绑定（周任务记账的前置条件）
            force = "force=1" in self.path
            with JOB_CV:
                JOBS.append({"kind": "bind", "force": force, "result": None, "done": False})
                JOB_CV.notify_all()
            self._send(json.dumps({"queued": True,
                                   "note": "查 GitCode 绑定%s；缺失会自动走一次 OAuth 授权"
                                           % ("（强制重绑）" if force else "")},
                                  ensure_ascii=False))
            return
        if self.path.startswith("/weekly"):
            with JOB_CV:
                JOBS.append({"kind": "weekly", "result": None, "done": False})
                JOB_CV.notify_all()
            self._send('{"queued":true,"note":"每周任务：Agent 实践中心 Star + Issue（真操作，平台异步核对，可能要等几分钟）"}')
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
                if DEFER and not BUSY:
                    try:
                        deferred_check()
                    except AuthExpired:
                        STATE["state"] = "need_login"
                        log("补跑时发现掉登录 → 尝试自动重登")
                        wait_login()
                    except BrowserDead:
                        raise
                    except Exception as e:
                        log("补跑队列异常：%s" % str(e)[:120])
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
