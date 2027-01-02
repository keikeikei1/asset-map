#!/usr/bin/env python3
# RECHECK23 nightly consolidation proposals: READ-ONLY. Never writes data.json, never PUT.
# Writes proposal file (derived, not a second truth source); pushes desensitized ntfy only when proposals exist.
import json, urllib.request, urllib.error, os, sys, base64
from datetime import datetime

BASE = os.environ.get("ASSET_MAP_BASE", "http://127.0.0.1:8092").rstrip("/")
OUTDIR = "/data/apps/asset-map/proposals"
LOG = os.path.join(OUTDIR, "consolidate.log")

def log(msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = "%s %s" % (ts, msg)
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f: f.write(line + "\n")
    except OSError:
        pass

def fetch(path):
    with urllib.request.urlopen(BASE + path, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))

def main():
    os.makedirs(OUTDIR, exist_ok=True)
    try:
        props = fetch("/api/proposals").get("proposals", [])
    except Exception as e:
        log("FETCH_FAIL %r" % (e,)); return 1
    today = datetime.now().strftime("%Y%m%d")
    path = os.path.join(OUTDIR, "proposals-%s.json" % today)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"generated_at": datetime.now().isoformat(timespec="seconds"),
                   "source": "GET /api/proposals (derived, not a second truth source)",
                   "count": len(props), "proposals": props}, f, ensure_ascii=False, indent=1)
    log("WROTE %s count=%d" % (path, len(props)))
    if not props:
        log("NO_PROPOSALS silent"); return 0
    # desensitized ntfy push: ids/types/reasons only, no secrets (proposals carry none by design)
    env = {}
    try:
        for line in open("/data/apps/pusher/.env", encoding="utf-8"):
            if "=" in line:
                k, v = line.strip().split("=", 1); env[k.strip()] = v.strip()
    except OSError:
        pass
    auth = os.environ.get("NTFY_AUTH") or env.get("NTFY_AUTH", "")
    topic = os.environ.get("NTFY_TOPIC") or env.get("NTFY_TOPIC", "memory-map")
    base = (os.environ.get("NTFY_BASE") or env.get("NTFY_BASE", "http://127.0.0.1:8095")).rstrip("/")
    lines = ["记忆地图夜间巩固提议 %d 条（只读，未改数据）：" % len(props)]
    for p in props[:10]:
        lines.append("- [%s] %s（%s）%s" % (p.get("type"), p.get("n") or p.get("id"), p.get("id"), p.get("reason", "")))
    if len(props) > 10: lines.append("- …另有 %d 条见 %s" % (len(props) - 10, path))
    payload = {"topic": topic, "title": "记忆地图巩固提议 %d 条" % len(props),
               "message": "\n".join(lines), "priority": 3, "tags": ["memo"]}
    req = urllib.request.Request(base + "/", data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                   headers={"Content-Type": "application/json"})
    if auth:
        req.add_header("Authorization", "Basic " + base64.b64encode(auth.encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            log("NTFY_OK status=%s" % r.status)
    except urllib.error.HTTPError as e:
        log("NTFY_HTTP_FAIL %s" % e.code)
    except Exception as e:
        log("NTFY_FAIL %r" % (e,))
    return 0

if __name__ == "__main__":
    sys.exit(main())
