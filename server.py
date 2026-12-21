#!/usr/bin/env python3
"""Asset map server: static page + JSON data API. Stdlib only."""
import hashlib, json, math, os, re, shutil, tempfile, threading, time
from datetime import datetime, date, timezone, timedelta
TZ = timezone(timedelta(hours=8))  # Asia/Shanghai, container clock is UTC
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

DATA = os.environ.get("DATA_FILE", "/data/data.json")
CHANGELOG = os.path.join(os.path.dirname(DATA), "changelog.jsonl")
RELS = ("运行在", "依赖", "托管于", "备份到", "登录用", "有关")
LEGACY_RELS = {"托管": "托管于"}  # old name read backwards; writes normalized
MAX_NODES, MAX_EDGES, MAX_BODY = 500, 2000, 1_000_000
# DNS-rebinding defence: only these Host values may talk to us. A rebound
# evil domain arrives with its own name in Host and is rejected, even though
# the browser thinks it is same-origin. Intranet/tailnet only: never expose
# this service to the public internet or put it behind a tunnel.
ALLOWED_HOSTS = {"localhost", "127.0.0.1", "::1"}  # add LAN/tailnet IPs via ALLOWED_HOSTS env
ALLOWED_HOSTS |= {h.strip().lower() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()}
PARSE_SEM = threading.BoundedSemaphore(4)  # cap concurrent body parse (memory)
CHANGELOG_LOCK = threading.Lock()  # append/rotate vs read: same lock, no half lines
CHANGELOG_MAX_BYTES = 200_000
GROUP_ORDER = ["云服务", "设备", "自托管", "网络", "凭证", "代理"]
# Renamed 2026-12-17; old group names in restored/imported data and robot
# writes are canonicalized on read/write so exports never split a group.
GROUP_ALIASES = {"网上": "云服务", "家里": "设备", "服务": "自托管", "账号凭证": "凭证"}
# Old seed nodes have no g field; keep their original groups until edited.
# Once g exists, an empty value explicitly means 其他. Any other short text is a free-form group.
LEGACY_GROUPS = {**{i: "云服务" for i in ["domain","cf","home","api","backup","mail"]},
                 **{i: "凭证" for i in ["token","gh"]},
                 **{i: "设备" for i in ["router","server","laptop","phone"]},
                 **{i: "自托管" for i in ["vault","news","rss","dns"]},
                 **{i: "网络" for i in ["vps","proxy"]}}
def normalize_edges(edges):
    out = []
    for e in edges:
        if not isinstance(e, (list, tuple)) or len(e) < 2:
            continue
        rel = e[2] if len(e) >= 3 else "有关"
        rel = LEGACY_RELS.get(rel, rel)
        out.append([e[0], e[1], rel if rel in RELS else "有关"])
    return out

def fold(value):
    """Collapse all whitespace incl. newlines: names/descs are single-line,
    so export.txt cannot be injected with fake nodes/relations."""
    return " ".join(str(value or "").split())

def clean_group(value):
    """Return a short free-form group name, or None if unusable/empty."""
    if not isinstance(value, str):
        return None
    g = " ".join(value.strip().split())[:20].strip()
    return GROUP_ALIASES.get(g, g) or None

def group_of(nid, node=None):
    if node is not None and "g" in node:
        return clean_group(node.get("g")) or "其他"
    return LEGACY_GROUPS.get(nid, "其他")

def ordered_group_names(nodes):
    seen = []
    for n in nodes:
        g = group_of(n["id"], n)
        if g not in seen:
            seen.append(g)
    return ([g for g in GROUP_ORDER if g in seen]
            + [g for g in seen if g not in GROUP_ORDER and g != "其他"]
            + (["其他"] if "其他" in seen else []))

def export_txt(d):
    nodes = {n["id"]: n for n in d["N"]}
    try:
        updated = datetime.fromtimestamp(os.path.getmtime(DATA), TZ).strftime("%Y-%m-%d %H:%M")
    except Exception:
        updated = "未知"
    lines = ["# 关系图与资源图（AI 记忆备份）", "",
             "> 给 AI 的说明：这是用户自己的资产/关系图，是其基础设施的单一事实源。",
             "> 节点 id 稳定不要改名；到期日不知道就留空，不要编造；关系读法为「A —关系→ B」。",
             "> 机器人维护接口说明见 GET /api/help（任何 AI 都可按说明读写）。",
             f"> 最后更新：{updated}；共 {len(d['N'])} 个节点、{len(d['E'])} 条关系。", ""]
    for g in ordered_group_names(d["N"]):
        ms = [n for n in d["N"] if group_of(n["id"], n) == g]
        if not ms:
            continue
        lines.append(f"## {g}")
        for n in ms:
            extra = f"（{fold(n['t'])}）" if n.get("t") else ""
            desc = "：" + " ".join(str(n["d"]).split()) if n.get("d") else ""
            exp = f"，到期 {n['e']}" if n.get("e") else ("，无期" if n.get("no_expiry") else "，到期未填")
            lines.append(f"- {fold(n['n'])}{extra}{desc}{exp} [id={n['id']}]")
        lines.append("")
    lines.append("## 关系")
    for a, b, r in normalize_edges(d["E"]):
        na = fold(nodes.get(a, {}).get("n", a)); nb = fold(nodes.get(b, {}).get("n", b))
        lines.append(f"- {na} [{a}] —{r}→ {nb} [{b}]")
    exp = sorted([n for n in d["N"] if n.get("e")], key=lambda n: n["e"])
    unfilled = [n for n in d["N"] if not n.get("e") and not n.get("no_expiry")]
    if exp or unfilled:
        lines += ["", "## 到期（按时间排）"]
        for n in exp:
            lines.append(f"- {n['e']} {fold(n['n'])}")
        if unfilled:
            lines.append("- 未填：" + "、".join(f"{fold(n['n'])} [id={n['id']}]" for n in unfilled))
    return "\n".join(lines) + "\n"

def _semantic(d):
    return {"N": [{k: v for k, v in n.items() if k not in ("x","y","vx","vy")} for n in d["N"]],
            "E": normalize_edges(d["E"])}


# Secret-shaped strings must never land in n/d: export.txt is read by every
# AI robot. Patterns require an actual value, so names like CF令牌 or a desc
# mentioning 令牌/密码库 stay fine.
SECRET_RES = [re.compile(pat) for pat in (
    r"sk-[A-Za-z0-9_-]{16,}", r"ghp_[A-Za-z0-9]{20,}", r"github_pat_[A-Za-z0-9_]{20,}",
    r"gho_[A-Za-z0-9]{20,}", r"AKIA[0-9A-Z]{16}", r"xox[baprs]-[A-Za-z0-9-]{10,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----", r"Bearer\s+[A-Za-z0-9._-]{20,}",
    r"(?i)(password|passwd|pwd|secret|api[_-]?key|access[_-]?token|token)\s*[:=]\s*\S{4,}",
)]
def has_secret(text):
    return any(r.search(text or "") for r in SECRET_RES)

def cycle_warnings(d):
    """Detect dependency cycles among non-有关 edges (A —rel→ B means A needs
    B). Real cycles exist (server→router→dns→server), so warn, never reject."""
    names = {n["id"]: n["n"] for n in d["N"]}
    adj = {i: [] for i in names}
    for a, b, rel in normalize_edges(d["E"]):
        if rel != "有关" and a in adj and b in adj:
            adj[a].append((b, rel))
    # Tarjan SCC
    index, low, onstack, stack, sccs, counter = {}, {}, set(), [], [], [0]
    import sys
    sys.setrecursionlimit(10000)
    def strong(v):
        index[v] = low[v] = counter[0]; counter[0] += 1
        stack.append(v); onstack.add(v)
        for w, _ in adj[v]:
            if w not in index:
                strong(w); low[v] = min(low[v], low[w])
            elif w in onstack:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp = []
            while True:
                w = stack.pop(); onstack.discard(w); comp.append(w)
                if w == v: break
            if len(comp) > 1:
                sccs.append(comp)
    for v in adj:
        if v not in index:
            strong(v)
    warnings = []
    for comp in sccs[:5]:
        members = set(comp)
        # one concrete cycle path inside the SCC via DFS
        path, seen = [], {}
        def dfs(v):
            seen[v] = len(path); path.append(v)
            for w, rel in adj[v]:
                if w not in members: continue
                if w in seen:
                    return path[seen[w]:] + [w]
                r = dfs(w)
                if r: return r
            path.pop(); del seen[v]
            return None
        cyc = dfs(comp[0]) or comp + [comp[0]]
        chain = " → ".join(f"{names[i]}[{i}]" for i in cyc)
        warnings.append(f"循环依赖：{chain}。现实成立可保留；检查是否该把某条改成「有关」（如路由—有关→AdGuard），否则「影响谁」会把整环都算进去")
    return warnings

def append_changelog(prev, new, source=""):
    if _semantic(prev) == _semantic(new):
        return
    prev_names = {n["id"]: n["n"] for n in prev["N"]}
    new_names = {n["id"]: n["n"] for n in new["N"]}
    prev_sem = {n["id"]: {k: v for k, v in n.items() if k not in ("x","y","vx","vy")} for n in prev["N"]}
    new_sem = {n["id"]: {k: v for k, v in n.items() if k not in ("x","y","vx","vy")} for n in new["N"]}
    def _names(pairs):
        names = [f"{fold(n)[:60]}[{i}]" for i, n in pairs]
        return names[:20] + ([f"…（共{len(names)}个）"] if len(names) > 20 else [])
    def _trunc(v):
        if v is None or isinstance(v, bool):
            return v
        v = fold(v)
        return v[:80] + ("…" if len(v) > 80 else "")
    diff = []
    diff_total = 0
    for i in new_sem:
        if i not in prev_sem:
            continue
        for f in ("n", "t", "d", "g", "e", "no_expiry"):
            if prev_sem[i].get(f) != new_sem[i].get(f):
                diff_total += 1
                if len(diff) < 20:
                    diff.append({"id": i, "field": f,
                                 "from": _trunc(prev_sem[i].get(f)),
                                 "to": _trunc(new_sem[i].get(f))})
    entry = {"time": datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
             "nodes": len(new["N"]), "edges": len(new["E"]),
             "added": _names((i, new_names[i]) for i in new_names if i not in prev_names),
             "removed": _names((i, prev_names[i]) for i in prev_names if i not in new_names),
             "changed": _names((i, new_names[i]) for i in new_names if i in prev_sem and prev_sem[i] != new_sem[i]),
             "diff": diff,
             "diff_total": diff_total,
             "edges_changed": normalize_edges(prev["E"]) != normalize_edges(new["E"]),
             "source": source[:80]}
    try:
        with CHANGELOG_LOCK:
            os.makedirs(os.path.dirname(CHANGELOG), exist_ok=True)
            with open(CHANGELOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n"); f.flush(); os.fsync(f.fileno())
            if os.path.getsize(CHANGELOG) > CHANGELOG_MAX_BYTES:
                # rotate by bytes: keep newest lines totalling <=100KB
                rows = open(CHANGELOG, "rb").read().splitlines(keepends=True)
                keep, total = [], 0
                for row in reversed(rows):
                    if total + len(row) > 100_000:
                        break
                    keep.append(row); total += len(row)
                with open(CHANGELOG, "wb") as f:
                    f.writelines(reversed(keep)); f.flush(); os.fsync(f.fileno())
    except Exception as ex:
        print(f"changelog write failed: {ex!r}", flush=True)

def read_changelog(limit=50):
    try:
        rows = []
        with CHANGELOG_LOCK, open(CHANGELOG, encoding="utf-8") as f:
            for x in f:
                try:
                    if x.strip():
                        rows.append(json.loads(x))
                except Exception:
                    continue
        return rows[-limit:][::-1]
    except Exception:
        return []
def _fsync_dir(path):
    try:
        fd = os.open(path or ".", os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except Exception:
        pass

def _atomic_json(path, obj, mode=None, keep_bak=True):
    """Write JSON via tmp file: flush+fsync file, rename, fsync dir. Keeps .bak."""
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    if keep_bak and os.path.exists(path):
        shutil.copyfile(path, path + ".bak")
        os.chmod(path + ".bak", 0o600)
        try:
            with open(path + ".bak", "r+b") as bf:
                os.fsync(bf.fileno())
        except Exception:
            pass
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
        _fsync_dir(d)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise

def expiring_nodes(d, days, today=None):
    """Return overdue nodes plus nodes expiring within `days`, soonest first."""
    today = today or datetime.now(TZ).date()
    out = []
    for n in d["N"]:
        raw = n.get("e")
        if not raw:
            if not n.get("no_expiry"):  # expiry unfilled: robots must not miss it
                out.append({"id": n.get("id"), "n": n.get("n"), "t": n.get("t"),
                            "g": group_of(n.get("id"), n), "e": None,
                            "days_left": None, "overdue": False, "unfilled": True})
            continue
        try:
            expiry = date.fromisoformat(raw)
        except (TypeError, ValueError):
            continue
        days_left = (expiry - today).days
        if days_left <= days:
            out.append({
                "id": n.get("id"),
                "n": n.get("n"),
                "t": n.get("t"),
                "g": group_of(n.get("id"), n),
                "e": expiry.isoformat(),
                "days_left": days_left,
                "overdue": days_left < 0,
            })
    return sorted(out, key=lambda x: (x["days_left"] is None, x["days_left"] or 0, x["e"] or "", x["id"] or ""))

def data_etag(d):
    # Semantic ETag: node positions (x/y/vx/vy) excluded, so dragging a node
    # in the UI does not invalidate a robot's If-Match. Any content change
    # (name/type/desc/group/expiry/relations) still changes the ETag.
    raw = json.dumps(_semantic(d), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return '"' + hashlib.sha256(raw).hexdigest()[:32] + '"'

HELP_TXT = """关系图与资源图 · 机器人维护接口说明
======================================
这是一张用户自己的资产/关系图，是其基础设施的单一事实源。
任何 AI 机器人都可以按本说明维护它，不限于某个助手。用户本人只看和搜索，手动编辑保留。

接口（同源相对路径）
--------------------
GET  /api/help        本说明（纯文本）
GET  /api/data        读全部数据，JSON {N:[...], E:[...]}；响应头带 ETag。
                      ETag 只算内容（名称/类型/说明/分组/到期/关系），不算节点位置，
                      界面上拖动节点不会让你的 If-Match 失效。带 If-None-Match: <ETag>
                      且内容没变时返回 304 无正文，轮询省流量。
PUT  /api/data        写全部数据（整包替换）。请求头必须同时带：
                      Content-Type: application/json
                      If-Match: <上次 GET 的 ETag>（必填；缺失 428，带 * 拒绝 412，
                      版本对不上 409，先重新 GET 再改，不要强写覆盖）
                      X-Asset-Map: 1（防跨站伪造；浏览器跨站请求带不了这个头）
                      可选 X-Actor: your-name（只用英文/数字，记进变更记录方便追责）
                      位置保护：普通内容 PUT 里已有节点的 x/y/vx/vy 会被忽略，
                      服务端保留当前最新位置，机器人拿旧数据改内容也不会覆盖
                      用户刚拖好的位置；新节点才采用请求里给的位置。只有带
                      X-Position-Only: 1 的位置保存请求才会更新已有节点位置，
                      机器人维护内容不要带这个头。
                      上限：节点 <=500、连线 <=2000、请求体 <=1MB（超了 400/413）。
                      成功返回 {"ok":true,"warnings":[...]}：warnings 是提醒不拒绝，
                      目前查循环依赖（非「有关」边成环，如 服务器→路由→DNS→服务器）；
                      现实成立可保留，但「影响谁」会把整环算进去，能改「有关」的弱边就改。
GET  /api/export.txt  给 AI 读的纯文本版（分组/关系句/到期清单；到期段末尾有
                      「未填：…」一行列出到期未填节点，没有未填时不出现）
GET  /api/expiring?days=30
                      快到期清单（JSON 数组，按到期日升序）：含已过期节点，以及
                      未来 days 天内到期（含当天）的节点；days 缺省 30，可填 0–3650。
                      每项含 id/n/t/g/e/days_left/overdue；days_left<0 表示已过期。
                      到期未填的节点也包含（e=null, days_left=null, unfilled=true），排在最后。
GET  /api/changelog   最近变更记录（JSON 数组，新在前，最多 50 条；added/removed/changed
                      格式「名称[id]」，diff 记语义字段改动 [{id,field,from,to}] 最多 20 条，
                      diff_total 是字段改动总数，超过 20 时 diff 只含前 20 条）
GET  /health          健康检查 {"ok":true}（HEAD /health 和 HEAD / 也可用，探活用）

数据结构
--------
节点 N[]：{id, n, t, d, g, e, no_expiry}
  id        稳定唯一标识，[A-Za-z0-9_-]+，建好不要改名；新节点起个短英文 id
  n         名称（必填，<=60 字）
  t         类型，自由文本（如 域名/服务/设备/账号），<=20 字
  d         一句话说明，<=500 字，可空
  g         分组，自由文本（如 云服务/设备/自托管/网络/凭证，也可自创），空=其他，<=20 字；
            每个节点都应写明 g，不要靠服务端旧映射猜分组。旧组名网上/家里/服务/账号凭证
            会被服务端自动改成云服务/设备/自托管/凭证，写入时请直接用新名
  e         到期日 "YYYY-MM-DD"，没有就 null
  no_expiry true=无期；与 e 二选一
  （x/y/vx/vy 是图上位置；普通内容 PUT 会忽略已有节点的这些字段并保留
   服务端最新位置，新节点可带初始位置；X-Position-Only: 1 是位置专用保存，
   服务端只更新已有节点 x/y，名称/说明/到期/连线等语义内容一律以服务器为准，
   请求里带的不同语义内容会被忽略，不会覆盖机器人改动）
连线 E[]：[起点id, 终点id, 关系]
  关系只能是：运行在 / 依赖 / 托管于 / 备份到 / 登录用 / 有关（旧名「托管」会被自动改成「托管于」；
  非法关系写入时 400 拒绝；数据文件里若已有非法关系，读取直接 500 报错并指出是哪条，
  不会静默改义，先修文件或恢复备份；连线写成 2 元 [a,b] 等于「有关」）
  「登录用」读法：[token, cf, 登录用] = 这个令牌是登录/调用 Cloudflare 用的（凭证在前，被登录的在后）
  读法：「A —关系→ B」，如 [vault, server, 运行在] = Vaultwarden 运行在服务器上；
  [domain, cf, 托管于] = 域名托管于 Cloudflare（被托管的一方在前）
  同一对节点只能有一条连线；不能连自己；两端 id 必须存在

系统边界（必须遵守）
--------------------
1. 本系统只允许在内网使用，不得部署到公网，不得开放公网访问。
2. 用户拥有最终编辑权。用户手动编辑的数据必须保留，机器人不得擅自覆盖。
3. 不得自动拉取外部数据、同步第三方服务或擅自导入信息。只有用户明确要求时，才可按指令处理。
4. Asset Map 不内置 AI，不增加 AI 聊天、自动化管理或其他 AI 功能。机器人仅通过现有接口维护资产地图。

维护规则（必须遵守）
--------------------
1. 改之前先 GET /api/data 拿到最新数据和 ETag，改完 PUT 带 If-Match；409 就重读再改。
2. 到期必填：每个节点要么 e 是具体日期，要么 no_expiry=true（无期）。
   不知道到期日不要编造：保持 e=null 且 no_expiry 不填（页面会标「到期未填」等用户确认）。
3. 只写确实知道的信息，不确定的不要猜、不要补。说明里别放密码/密钥/令牌原文：
   写入时服务端会查 sk-/ghp_/私钥头/password=/token= 等密钥形态，命中直接 400
   「说明疑似含密钥」。只写用途（如「连接器令牌，Tunnel/DNS 权限」）没问题。
4. id 稳定：改名只改 n，不改 id；删节点要同时删它的连线，删之前确认用户同意。
5. 关系方向别写反：谁运行在谁上、谁依赖谁，按读法核对；「有关」不参与影响传播，
   只影响附属功能的弱关联用「有关」，别用「依赖」夸大。
6. 整包 PUT：没改的节点原样带回，别丢内容字段；已有节点位置由服务端保留，
   请求里的旧 x/y/vx/vy 不会覆盖用户拖动结果，不要带 X-Position-Only 头。
7. 改完 GET /api/export.txt 自查一遍，确认关系句读得通、到期清单正确。
8. 到期提醒：机器人每天 GET /api/expiring?days=30 检查一次；在 days_left 为
   30、7、1 以及已过期（days_left<0）时，通过机器人自己的渠道提醒用户。
   本服务只提供清单，不发推送、不存 webhook/token；提醒去重由机器人负责。

校验与归一（写错会被拒绝，数据不损坏）
--------------------------------------
状态码：400 数据不对 / 403 缺 X-Asset-Map、跨站或 Host 不在白名单 / 409 版本冲突 /
412 If-Match 是 * / 413 请求体>1MB / 415 Content-Type 不对 / 428 缺 If-Match / 503 服务器忙。
Host 白名单（防 DNS 重绑定）：只接受 localhost、127.0.0.1
（及部署时 ALLOWED_HOSTS 环境变量里加的域名）；用别的域名/IP 访问会被 403。
本系统仅供内网使用，不支持公网部署或公网访问。Host 白名单仅用于限制允许访问的内网地址，不代表允许开放公网访问。
400 情形：节点>500、连线>2000、重复 id、连线指向不存在节点、自环、重复连线对、非法关系、
到期日格式错、名称为空/过长（>60）、说明>500、类型/分组/说明非文字、位置非数字、
名称/说明疑似含密钥。
服务端归一（不报错、直接改）：名称/类型/分组/说明里的换行和多余空白折叠成单空格；
类型超 20 字截断、空类型变「服务」；分组超 20 字截断、空分组变「其他」、旧组名网上/家里/服务/账号凭证自动改新名；
未知字段丢弃；有到期日时 no_expiry 强制 false。X-Actor 只接受英文/数字/._-（<=40），否则记 unknown。
平台可收回、到期不确定的东西（如免费子域名）不要标无期：保持 e=null 且 no_expiry 不填，
等用户确认，这样 /api/expiring 会一直提示未填，不会被误当成永久。
"""
LOCK = threading.Lock()
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
PORT = int(os.environ.get("PORT", "8092"))

class DataCorrupt(Exception):
    pass

def load():
    if not os.path.exists(DATA):
        if os.path.exists(DATA + ".bak") or os.path.exists(CHANGELOG):
            raise DataCorrupt("服务器数据文件不见了，先恢复备份再改")
        return {"N": [], "E": []}
    try:
        with open(DATA, encoding="utf-8") as f:
            d = json.load(f)
        if (isinstance(d.get("N"), list) and isinstance(d.get("E"), list)
                and all(isinstance(n, dict) and isinstance(n.get("id"), str)
                        and isinstance(n.get("n"), str) for n in d["N"])):
            if len(d["N"]) > MAX_NODES or len(d["E"]) > MAX_EDGES:
                raise DataCorrupt("数据文件节点/连线超上限，先修文件或恢复备份再改")
            ids = {n["id"] for n in d["N"]}
            if len(ids) != len(d["N"]):
                raise DataCorrupt("数据文件里有重复节点 id，先修文件或恢复备份再改")
            for n in d["N"]:
                if not re.fullmatch(r"[A-Za-z0-9_-]+", n["id"]):
                    raise DataCorrupt(f"数据文件里节点 id 格式不对 {n['id']!r}，先修文件或恢复备份再改")
                for f in ("t", "d", "g"):
                    if f in n and not isinstance(n[f], str):
                        raise DataCorrupt(f"数据文件里节点 {n['id']} 的 {f} 不是文字，先修文件或恢复备份再改")
                if not n["n"].strip():
                    raise DataCorrupt(f"数据文件里节点 {n['id']} 名称为空，先修文件或恢复备份再改")
                if has_secret(n["n"]) or has_secret(n.get("d") if isinstance(n.get("d"), str) else ""):
                    raise DataCorrupt(f"数据文件里节点 {n['id']} 名称/说明疑似含密钥，先修文件或恢复备份再改")
                if n.get("e") is not None and n.get("no_expiry"):
                    raise DataCorrupt(f"数据文件里节点 {n['id']} 到期日与无期标记并存，先修文件或恢复备份再改")
                if len(n["n"]) > 60 or len(n.get("t", "")) > 20 or len(n.get("d", "")) > 500 or len(n.get("g", "")) > 20:
                    raise DataCorrupt(f"数据文件里节点 {n['id']} 字段超长，先修文件或恢复备份再改")
                for f in ("x", "y", "vx", "vy"):
                    if f in n and not (isinstance(n[f], (int, float)) and not isinstance(n[f], bool) and math.isfinite(n[f])):
                        raise DataCorrupt(f"数据文件里节点 {n['id']} 位置字段 {f} 不是数字，先修文件或恢复备份再改")
                if n.get("e") is not None:
                    ok = isinstance(n["e"], str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", n["e"])
                    if ok:
                        try:
                            date.fromisoformat(n["e"])
                        except ValueError:
                            ok = False
                    if not ok:
                        raise DataCorrupt(f"数据文件里节点 {n['id']} 到期日期不对 {n['e']!r}，先修文件或恢复备份再改")
                if "no_expiry" in n and not isinstance(n["no_expiry"], bool):
                    raise DataCorrupt(f"数据文件里节点 {n['id']} 无期标记不对，先修文件或恢复备份再改")
            seen_pairs = set()
            for e in d["E"]:
                if isinstance(e, list) and len(e) in (2, 3) and e[0] == e[1]:
                    raise DataCorrupt(f"数据文件里有自环连线 {e!r}，先修文件或恢复备份再改")
                if isinstance(e, list) and len(e) in (2, 3):
                    pair = frozenset((e[0], e[1]))
                    if pair in seen_pairs:
                        raise DataCorrupt(f"数据文件里有重复连线 {e!r}，先修文件或恢复备份再改")
                    seen_pairs.add(pair)
                if not (isinstance(e, list) and len(e) in (2, 3)
                        and e[0] in ids and e[1] in ids):
                    raise DataCorrupt(f"数据文件里有坏连线 {e!r}，先修文件或恢复备份再改")
                rel = e[2] if len(e) == 3 else "有关"
                if rel not in RELS and rel not in LEGACY_RELS:
                    raise DataCorrupt(
                        f"数据文件里有非法关系「{rel}」（{e[0]}→{e[1]}），"
                        "不会静默改义，先修文件或恢复备份再改")
            d["E"] = normalize_edges(d["E"])  # only legacy 托管→托管于 remains
            return d
    except DataCorrupt:
        raise
    except Exception:
        pass
    raise DataCorrupt("服务器数据文件坏了，先恢复备份再改")

def store(d, keep_bak=True):
    _atomic_json(DATA, d, keep_bak=keep_bak)

class H(BaseHTTPRequestHandler):
    server_version = "asset-map"
    sys_version = ""
    timeout = 10  # slow-loris: drop idle/slow connections
    def version_string(self):
        return "asset-map"
    def _host_ok(self):
        host = (self.headers.get("Host") or "").strip().lower()
        name = host[1:].split("]", 1)[0] if host.startswith("[") else host.split(":", 1)[0]
        if name in ALLOWED_HOSTS:
            return True
        self._send(403, json.dumps({"error": "Host 不在白名单（防 DNS 重绑定）"}, ensure_ascii=False),
                   "application/json; charset=utf-8")
        return False
    def _read_body(self, n, deadline_s=15):
        """Read exactly n bytes with a TOTAL deadline (slow-drip defence)."""
        end = time.monotonic() + deadline_s
        chunks, got = [], 0
        while got < n:
            left = end - time.monotonic()
            if left <= 0:
                raise TimeoutError("请求体发送太慢")
            self.connection.settimeout(min(10, left))
            chunk = self.rfile.read1(min(65536, n - got))
            if not chunk:
                break
            chunks.append(chunk); got += len(chunk)
        return b"".join(chunks)
    def _send(self, code, body, ctype, headers=None):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'unsafe-inline'; img-src 'self' data: blob:; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if self.path.startswith("/api/") or self.path == "/health":
            self.send_header("X-API-Version", "1")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":  # HEAD: same headers, no body
            self.wfile.write(b)
    def do_GET(self):
        if not self._host_ok(): return
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query)
        self.path = parsed.path
        if self.path in ("/", "/index.html"):
            with open(PAGE, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif self.path == "/api/data":
            try:
                d = load()
            except DataCorrupt as e:
                return self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False), "application/json; charset=utf-8")
            etag = data_etag(d)
            inm = (self.headers.get("If-None-Match") or "").strip()
            if inm and inm.removeprefix("W/") == etag:
                return self._send(304, b"", "application/json; charset=utf-8",
                                  headers={"ETag": etag})
            self._send(200, json.dumps(d, ensure_ascii=False), "application/json; charset=utf-8",
                       headers={"ETag": etag})
        elif self.path == "/api/export.txt":
            try:
                self._send(200, export_txt(load()), "text/plain; charset=utf-8")
            except DataCorrupt as e:
                self._send(500, str(e), "text/plain; charset=utf-8")
        elif self.path == "/api/expiring":
            raw_days = query.get("days", ["30"])[0]
            try:
                if not re.fullmatch(r"\d+", raw_days):
                    raise ValueError
                days = int(raw_days)
                if not 0 <= days <= 3650:
                    raise ValueError
            except (TypeError, ValueError):
                return self._send(400, json.dumps(
                    {"error": "days 必须是 0–3650 的整数"}, ensure_ascii=False),
                    "application/json; charset=utf-8")
            try:
                result = expiring_nodes(load(), days)
            except DataCorrupt as e:
                return self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False), "application/json; charset=utf-8")
            self._send(200, json.dumps(result, ensure_ascii=False), "application/json; charset=utf-8")
        elif self.path == "/api/changelog":
            self._send(200, json.dumps(read_changelog(), ensure_ascii=False), "application/json; charset=utf-8")
        elif self.path == "/api/help":
            self._send(200, HELP_TXT, "text/plain; charset=utf-8")
        elif self.path in ("/api/config", "/api/ai"):
            self._send(410, json.dumps({"error": "这个接口已删除，机器人维护看 /api/help"}, ensure_ascii=False), "application/json; charset=utf-8")
        elif self.path == "/health":
            self._send(200, '{"ok":true}', "application/json")
        else:
            self._send(404, "not found", "text/plain")
    def do_PUT(self):
        if not self._host_ok(): return
        self.path = self.path.split("?", 1)[0]
        if self.path in ("/api/config", "/api/ai"):
            return self._send(410, json.dumps({"error": "这个接口已删除，机器人维护看 /api/help"}, ensure_ascii=False), "application/json; charset=utf-8")
        if self.path != "/api/data":
            return self._send(404, "not found", "text/plain")
        def deny(code, msg):
            return self._send(code, json.dumps({"error": msg}, ensure_ascii=False),
                              "application/json; charset=utf-8")
        # CSRF: cross-site simple requests cannot set these headers, and a
        # JSON content-type forces a CORS preflight we never approve.
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            return deny(415, "Content-Type 必须是 application/json")
        if (self.headers.get("X-Asset-Map") or "").strip() != "1":
            return deny(403, "缺少 X-Asset-Map: 1 请求头（防跨站伪造，见 /api/help）")
        host = (self.headers.get("Host") or "").strip().lower()
        for hdr in ("Origin", "Referer"):
            v = (self.headers.get(hdr) or "").strip()
            if v and v != "null":
                netloc = urlsplit(v).netloc.lower()
                if netloc and host and netloc != host:
                    return deny(403, "跨站请求拒绝")
        if_match = (self.headers.get("If-Match") or "").strip()
        if not if_match:
            return deny(428, "必须带 If-Match（上次 GET 的 ETag），见 /api/help")
        if if_match == "*":
            return deny(412, "If-Match 不能是 *，带上次 GET 的 ETag")
        try:
            n = int(self.headers.get("Content-Length", 0))
        except ValueError:
            return deny(400, "Content-Length 不对")
        if n <= 0:
            return deny(400, "请求体为空")
        if n > MAX_BODY:
            self.close_connection = True
            return deny(413, f"请求体太大，上限 {MAX_BODY} 字节")
        if not PARSE_SEM.acquire(timeout=5):
            return deny(503, "服务器忙，稍后再试")
        def check(cond, msg):
            # Explicit raise, NOT assert: python -O strips asserts and would
            # silently disable all input validation.
            if not cond:
                raise ValueError(msg)
        try:
            d = json.loads(self._read_body(n))
            check(isinstance(d, dict) and isinstance(d["N"], list) and isinstance(d["E"], list), "数据格式不对，要 {N:[],E:[]}")
            check(len(d["N"]) <= MAX_NODES, f"节点太多，上限 {MAX_NODES}")
            check(len(d["E"]) <= MAX_EDGES, f"连线太多，上限 {MAX_EDGES}")
            check(all(isinstance(x, dict) and isinstance(x.get("id"), str)
                       and re.fullmatch(r"[A-Za-z0-9_-]+", x["id"])
                       and isinstance(x.get("n"), str) and x["n"].strip() for x in d["N"]), "节点缺 id/名称")
            ids = [x["id"] for x in d["N"]]
            check(len(ids) == len(set(ids)), "节点 id 重复")
            idset = set(ids)
            check(not any(isinstance(x, list) and len(x) in (2, 3) and x[0] == x[1]
                          for x in d["E"]), "不能连自己")
            check(all(isinstance(x, list) and len(x) in (2, 3) and x[0] in idset and x[1] in idset
                       and (len(x) == 2 or x[2] in RELS or x[2] in LEGACY_RELS) for x in d["E"]), "连线指向不存在的节点或关系不对")
            pairs = [frozenset((x[0], x[1])) for x in d["E"]]
            check(len(pairs) == len(set(pairs)), "连线重复")
            for x in d["N"]:
                check(len(x["n"].strip()) <= 60, "名称太长")
                check(not has_secret(x["n"]) and not has_secret(x.get("d") if isinstance(x.get("d"), str) else "") and not has_secret(x.get("t") if isinstance(x.get("t"), str) else "") and not has_secret(x.get("g") if isinstance(x.get("g"), str) else ""),
                      "说明疑似含密钥：名称/说明里别放密码、令牌原文（导出会被所有 AI 读），只写用途")
                x["n"] = fold(x["n"])
                if "t" in x and x["t"] is not None:
                    check(isinstance(x["t"], str), "类型必须是文字")
                x["t"] = " ".join(str(x.get("t") or "").strip().split())[:20] or "服务"
                if "d" in x and x["d"] is not None:
                    check(isinstance(x["d"], str), "说明必须是文字")
                check(len(x.get("d") or "") <= 500, "说明太长")
                x["d"] = fold(x.get("d") or "")
                if "g" in x:
                    check(x["g"] is None or isinstance(x["g"], str), "分组必须是文字")
                    x["g"] = clean_group(x["g"]) or "其他"
                e = x.get("e")
                if e:
                    check(isinstance(e, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", e),
                          f"到期日格式不对：{e!r}，要 YYYY-MM-DD（如 2027-01-10）")
                    try:
                        date.fromisoformat(e)
                    except ValueError:
                        raise ValueError(f"到期日不对：{e} 不是真实日期（如月份/天数超出范围），改成真实日期")
                    if "no_expiry" in x:
                        x["no_expiry"] = False
                else:
                    if "e" in x:
                        x["e"] = None
                    check("no_expiry" not in x or isinstance(x["no_expiry"], bool), "无期标记不对")
                for k in ("x", "y", "vx", "vy"):
                    if k in x:
                        check(isinstance(x[k], (int, float)) and not isinstance(x[k], bool) and math.isfinite(x[k]), "位置必须是数字")
        except Exception as e:
            msg = str(e) or "数据格式不对"
            if not re.search(r"[\u4e00-\u9fff]", msg):
                msg = "数据格式不对，检查 JSON 和字段（见 /api/help）"
            return deny(400, msg)
        finally:
            PARSE_SEM.release()
        keep = ("id", "n", "t", "d", "g", "e", "no_expiry", "x", "y", "vx", "vy")
        new = {"N": [{k: x[k] for k in keep if k in x} for x in d["N"]], "E": normalize_edges(d["E"])}
        with LOCK:
            try:
                prev = load()
            except DataCorrupt as e:
                return self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False), "application/json; charset=utf-8")
            cur = data_etag(prev)
            if if_match.removeprefix("W/") != cur:
                return self._send(409, json.dumps(
                    {"error": "服务器数据已更新，刷新后再改"}, ensure_ascii=False),
                    "application/json; charset=utf-8", headers={"ETag": cur})
            position_only = (self.headers.get("X-Position-Only") or "").strip() == "1"
            if position_only:
                # Position-only save: semantic content always stays as on
                # the server; only x/y of existing nodes update. A stale
                # page dragging a node can never undo a robot's rename.
                pos = {x["id"]: x for x in new["N"]}
                for x in prev["N"]:
                    src = pos.get(x["id"])
                    if src and isinstance(src.get("x"), (int, float)) and isinstance(src.get("y"), (int, float)):
                        x["x"], x["y"] = src["x"], src["y"]
                        x.pop("vx", None); x.pop("vy", None)
                new = prev
            if not position_only:
                # Semantic ETag intentionally excludes positions. To stop a
                # robot's stale whole-package PUT from undoing a UI drag,
                # ordinary content writes never move existing nodes: keep
                # prev x/y/vx/vy exactly (including absent keys). New nodes
                # keep the position supplied in this request. Only an
                # explicit X-Position-Only: 1 save may update positions.
                prev_by_id = {x["id"]: x for x in prev["N"]}
                for x in new["N"]:
                    old = prev_by_id.get(x["id"])
                    if old is None:
                        continue
                    for k in ("x", "y", "vx", "vy"):
                        if k in old:
                            x[k] = old[k]
                        else:
                            x.pop(k, None)
            store(new, keep_bak=not position_only)
            actor = (self.headers.get("X-Actor") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", actor):
                actor = "unknown"
            append_changelog(prev, new, actor)
            warnings = [] if position_only else cycle_warnings(new)
        self._send(200, json.dumps({"ok": True, "warnings": warnings}, ensure_ascii=False),
                   "application/json; charset=utf-8", headers={"ETag": data_etag(new)})
    def do_POST(self):
        if not self._host_ok(): return
        self.path = self.path.split("?", 1)[0]
        if self.path in ("/api/ai", "/api/config"):
            return self._send(410, json.dumps({"error": "这个接口已删除，机器人维护看 /api/help"}, ensure_ascii=False), "application/json; charset=utf-8")
        self._send(404, "not found", "text/plain")
    def _method_not_allowed(self):
        if not self._host_ok(): return
        self._send(405, json.dumps({"error": "这个方法不支持"}, ensure_ascii=False),
                   "application/json; charset=utf-8", headers={"Allow": "GET, PUT, HEAD"})
    def do_HEAD(self):
        if not self._host_ok(): return
        path = urlsplit(self.path).path
        self.path = path
        if path == "/health":
            self._send(200, '{"ok":true}', "application/json")
        elif path in ("/", "/index.html"):
            with open(PAGE, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        else:
            self._method_not_allowed()
    do_DELETE = _method_not_allowed
    do_OPTIONS = _method_not_allowed
    do_PATCH = _method_not_allowed
    def log_message(self, *a):
        pass

class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32
    _sem = threading.BoundedSemaphore(32)  # cap concurrent connections
    def process_request(self, request, client_address):
        if not self._sem.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
            except Exception:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._sem.release()
            raise
    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._sem.release()

if __name__ == "__main__":
    print(f"asset-map on :{PORT}, data={DATA}", flush=True)
    Server(("0.0.0.0", PORT), H).serve_forever()
