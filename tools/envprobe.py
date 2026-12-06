import json
import app.box as b

keys = ["PORT", "VNC_PORT", "KEEPALIVE_MIN", "RUN_AT", "PRACTICE_WAIT_MIN", "SUMMARY_MIN",
        "COOKIE_REFRESH_MIN", "ALERT_KIND", "ALERT_WEBHOOK", "ONEBOT_BASE", "ONEBOT_TARGET",
        "ONEBOT_TYPE", "PUBLIC_URL", "GITCODE_TOKEN", "AIDEV_TECH", "AIDEV_TECH_MODE",
        "AIDEV_WAIT_MIN", "AIDEV_FLUSH_SEC"]
out = {}
for k in keys:
    v = getattr(b, k, "<missing>")
    out[k] = v if isinstance(v, (str, int, tuple)) else str(v)
# 布尔开关在代码里是按 os.getenv 实时读的，单独列
import os
for k in ("DO_DEVSPACE", "DO_STAR", "DO_AIDEV", "BOX_DEBUG", "SCREEN"):
    out[k] = os.getenv(k, "<unset>")
print(json.dumps(out, ensure_ascii=False, default=str, indent=1))
print("VERSION", b.VERSION)
