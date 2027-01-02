#!/usr/bin/env python3
"""Asset map server: static page + JSON data API. Stdlib only."""
import hashlib, json, math, os, re, shutil, tempfile, threading, time
from datetime import datetime, date, timezone, timedelta
TZ = timezone(timedelta(hours=8))  # Asia/Shanghai, container clock is UTC
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

DATA = os.environ.get("DATA_FILE", "/data/data.json")
CHANGELOG = os.path.join(os.path.dirname(DATA), "changelog.jsonl")
RELS = ("运行在", "依赖", "托管于", "备份到", "登录用", "有关", "supersedes")
LEGACY_RELS = {"托管": "托管于"}  # old name read backwards; writes normalized
KINDS = ("preference", "constraint", "conclusion", "lesson", "procedure", "episode")
STATUSES = ("active", "pending", "invalidated", "archived")
SENSITIVITIES = ("shared", "pointer-only")
SPEC_TEXT_FIELDS = ("source", "source_id", "kind", "status", "valid_from", "valid_to", "recorded_at", "invalidated_at", "expires_at", "next_review_at", "updated_at", "superseded_by", "sensitivity")
def _is_iso_date(v):
    if not isinstance(v, str):
        return False
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        try:
            date.fromisoformat(v); return True
        except ValueError:
            return False
    return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ].*", v))
def eff_status(n):
    st = n.get("status")
    return st if st in STATUSES else "active"
def eff_conf_label(n):
    c = n.get("confidence")
    if c is None:
        return "未评级"
    if c >= 0.90:
        return "高"
    if c >= 0.70:
        return "中"
    if c >= 0.50:
        return "低"
    return "拒绝"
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
_ETAG_CACHE = {"key": None, "etag": None}
_LOAD_KEY = threading.local()  # etag cache key = hash of the exact bytes load() parsed in this thread
_ETAG_LOCK = threading.Lock()
_PAGE_CACHE = {"key": None, "data": None}
_PAGE_LOCK = threading.Lock()
GROUP_ORDER = ["云服务", "设备", "自托管", "网络", "凭证", "代理"]
# Renamed 2026-12-17; old group names in restored/imported data and robot
# writes are canonicalized on read/write so exports never split a group.
GROUP_ALIASES = {"网上": "云服务", "家里": "设备", "服务": "自托管", "账号凭证": "凭证"}
# Old seed nodes have no g field; keep their original groups until edited.
# Once g exists, an empty value explicitly means 其他. Any other short text is a free-form group.
LEGACY_GROUPS = {**{i: "云服务" for i in ["domain","cf","home","sky","api","r2","mail"]},
                 **{i: "凭证" for i in ["token","gh"]},
                 **{i: "设备" for i in ["router","server","laptop","phone"]},
                 **{i: "自托管" for i in ["vault","news","rss","dns"]},
                 **{i: "网络" for i in ["rn","proxy"]}}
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
    B). Real cycles exist (server→router→DNS→server), so warn, never reject."""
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
        warnings.append(f"循环依赖：{chain}。现实成立可保留；检查是否该把某条改成「有关」（如路由—有关→DNS），否则「影响谁」会把整环都算进去")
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
        for f in ("n", "t", "d", "g", "e", "no_expiry", "source", "confidence", "updated_at", "source_id", "kind", "status", "valid_from", "valid_to", "recorded_at", "invalidated_at", "expires_at", "next_review_at", "superseded_by", "sensitivity"):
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
             "ops": {"ADD": len([i for i in new_names if i not in prev_names]), "UPDATE": len([i for i in new_names if i in prev_sem and prev_sem[i] != new_sem[i]]), "INVALIDATE": len([i for i in new_sem if i in prev_sem and prev_sem[i].get("status") == "invalidated" and prev_sem[i].get("status") != (new_sem[i].get("status") or "active")]), "NOOP": len([i for i in new_names if i in prev_sem and prev_sem[i] == new_sem[i]])},
             "edges_changed": normalize_edges(prev["E"]) != normalize_edges(new["E"]),
             "source": source[:80]}
    try:
        with CHANGELOG_LOCK:
            os.makedirs(os.path.dirname(CHANGELOG), exist_ok=True)
            # Hash chain: each new entry seals the previous line. Legacy
            # lines (48 pre-chain entries) have no "h" and verify as genesis;
            # rotation keeps newest lines intact so the chain stays checkable
            # from the first retained "h"-bearing line onward.
            _prev_h = ""
            _prev_raw = ""
            try:
                with open(CHANGELOG, encoding="utf-8") as _pf:
                    for _line in _pf:
                        if _line.strip():
                            _prev_raw = _line.rstrip("\n")
                            try:
                                _prev_h = json.loads(_prev_raw).get("h") or ""
                            except Exception:
                                _prev_h = ""
            except Exception:
                pass
            entry["prev"] = _prev_h
            entry["h"] = hashlib.sha256((_prev_raw + "|" + json.dumps(entry, ensure_ascii=False, sort_keys=True)).encode()).hexdigest()[:32]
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

def _chain_ok(rows):
    """Verify prev/h links. Legacy lines without h are genesis (accepted);
    once an h appears, every later line must link to its predecessor."""
    prev_raw, prev_h, seen_h = "", "", False
    for raw, obj in rows:
        h = obj.get("h") if isinstance(obj, dict) else None
        if h:
            if seen_h:
                if obj.get("prev") != prev_h:
                    return False
                expect_src = dict(obj); expect_src.pop("h", None)
                expect = hashlib.sha256((prev_raw + "|" + json.dumps(expect_src, ensure_ascii=False, sort_keys=True)).encode()).hexdigest()[:32]
                if expect != h:
                    return False
            seen_h = True
            prev_h = h
        prev_raw = raw
    return True
def read_changelog(limit=50):
    try:
        pairs = []
        with CHANGELOG_LOCK, open(CHANGELOG, encoding="utf-8") as f:
            for x in f:
                if x.strip():
                    try:
                        pairs.append((x.rstrip("\n"), json.loads(x)))
                    except Exception:
                        continue
        rows = [o for _, o in pairs]
        out = rows[-limit:][::-1]
        # Attach chain status to the newest entry only (no shape break for
        # existing consumers that read a list of entries).
        ok = _chain_ok(pairs)
        if out and isinstance(out[0], dict):
            out = [dict(out[0])] + out[1:]
            out[0]["_chain_ok"] = ok
        return out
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
            json.dump(obj, f, ensure_ascii=False, sort_keys=True)
            f.write("\n")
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

def _parse_day(v):
    if not v: return None
    try: return date.fromisoformat(str(v)[:10])
    except (TypeError, ValueError): return None

def pending_nodes(d):
    """Pending-review facts (status=pending), confidence desc then updated_at desc. Read-only derive."""
    out = []
    for n in d["N"]:
        if eff_status(n) != "pending": continue
        out.append({"id": n.get("id"), "n": n.get("n"), "t": n.get("t"), "g": group_of(n.get("id"), n),
                    "d": n.get("d"), "kind": n.get("kind"), "source": n.get("source"),
                    "source_id": n.get("source_id"), "confidence": n.get("confidence"),
                    "conf_label": eff_conf_label(n), "updated_at": n.get("updated_at"),
                    "status": eff_status(n), "sensitivity": n.get("sensitivity"),
                    "superseded_by": n.get("superseded_by")})
    out.sort(key=lambda x: (x["confidence"] if isinstance(x["confidence"], (int, float)) else -1, x["updated_at"] or ""), reverse=True)
    return out

def export_jsonl(d):
    """Derived read-only JSONL export (one node per line, then edges). data.json stays the only truth source."""
    lines = []
    for n in d["N"]:
        lines.append(json.dumps({"_type": "node", **n}, ensure_ascii=False, sort_keys=True))
    for e in d["E"]:
        lines.append(json.dumps({"_type": "edge", "from": e[0], "to": e[1], "rel": e[2] if len(e) > 2 else None}, ensure_ascii=False, sort_keys=True))
    return "\n".join(lines) + "\n"

def review_proposals(d, today=None):
    """Read-only consolidation proposals (never writes). Types: renew / duplicate / invalidate."""
    today = today or datetime.now(TZ).date()
    props = []
    # renew: expiring within 30d, overdue, or next_review_at passed (active only)
    for n in d["N"]:
        if eff_status(n) != "active": continue
        why, due = None, None
        exp = _parse_day(n.get("expires_at") or n.get("e"))
        if exp and (exp - today).days <= 30:
            why, due = ("已过期" if (exp - today).days < 0 else "30天内到期"), exp.isoformat()
        rev = _parse_day(n.get("next_review_at"))
        if rev and rev < today and not why:
            why, due = "已过复核期", rev.isoformat()
        if why:
            props.append({"type": "renew", "id": n.get("id"), "n": n.get("n"), "reason": why, "due": due,
                          "confidence": n.get("confidence"), "basis": "expires_at/e/next_review_at"})
    # duplicate: same normalized name (active only)
    seen = {}
    for n in d["N"]:
        if eff_status(n) != "active": continue
        key = re.sub(r"\s+", "", (n.get("n") or "")).lower()
        if not key: continue
        if key in seen:
            props.append({"type": "duplicate", "id": n.get("id"), "n": n.get("n"), "duplicate_of": seen[key],
                          "reason": "名称与节点 %s 相同" % seen[key], "confidence": n.get("confidence"), "basis": "name-normalized"})
        else:
            seen[key] = n.get("id")
    # invalidate suggestions: pending older than 30d by updated_at, or active with valid_to passed
    for n in d["N"]:
        st = eff_status(n)
        if st == "pending":
            upd = _parse_day(n.get("updated_at"))
            if upd and (today - upd).days > 30:
                props.append({"type": "invalidate", "id": n.get("id"), "n": n.get("n"), "reason": "pending 超过30天未审",
                              "due": upd.isoformat(), "confidence": n.get("confidence"), "basis": "status+updated_at"})
        elif st == "active":
            vt = _parse_day(n.get("valid_to"))
            if vt and vt < today:
                props.append({"type": "invalidate", "id": n.get("id"), "n": n.get("n"), "reason": "valid_to 已过",
                              "due": vt.isoformat(), "confidence": n.get("confidence"), "basis": "valid_to"})
    # stale-review: active but unverified for >180d (updated_at) or never verified (null)
    for n in d["N"]:
        if eff_status(n) != "active": continue
        upd = _parse_day(n.get("updated_at"))
        if upd is None:
            props.append({"type": "review", "id": n.get("id"), "n": n.get("n"), "reason": "从未核实（updated_at 为空）",
                          "due": None, "confidence": n.get("confidence"), "basis": "updated_at-null"})
        elif (today - upd).days > 180:
            props.append({"type": "review", "id": n.get("id"), "n": n.get("n"), "reason": "超过180天未核实",
                          "due": upd.isoformat(), "confidence": n.get("confidence"), "basis": "updated_at"})
    # supersedes-chain inconsistency (read-only flags only)
    _by = {n.get("id"): n for n in d["N"]}
    for n in d["N"]:
        tgt_id = n.get("superseded_by")
        if not tgt_id: continue
        tgt = _by.get(tgt_id)
        if tgt is None:
            props.append({"type": "chain", "id": n.get("id"), "n": n.get("n"), "reason": "superseded_by 指向不存在的节点 %s" % tgt_id,
                          "due": None, "confidence": n.get("confidence"), "basis": "superseded_by-dangling"})
        elif eff_status(n) == "active" and eff_status(tgt) == "active":
            props.append({"type": "chain", "id": n.get("id"), "n": n.get("n"), "reason": "与 %s 互相替代但双方仍 active" % tgt_id,
                          "due": None, "confidence": n.get("confidence"), "basis": "superseded_by-both-active"})
    return props


def _data_cache_key():
    # Key must come from the bytes this thread parsed, never a fresh stat:
    # stat-then-load races a concurrent PUT (old snapshot + new ETag would
    # let a stale writer pass If-Match and overwrite newer data).
    return getattr(_LOAD_KEY, "key", None)
def _page_bytes():
    try:
        st = os.stat(PAGE)
        key = (st.st_mtime_ns, st.st_size)
    except Exception:
        key = None
    with _PAGE_LOCK:
        if key is not None and _PAGE_CACHE.get("key") == key and _PAGE_CACHE.get("data") is not None:
            return _PAGE_CACHE["data"]
        with open(PAGE, "rb") as f:
            data = f.read()
        _PAGE_CACHE.update({"key": key, "data": data})
        return data
def data_etag(d):
    # Semantic ETag: node positions (x/y/vx/vy) excluded, so dragging a node
    # in the UI does not invalidate a robot's If-Match. Any content change
    # (name/type/desc/group/expiry/relations) still changes the ETag.
    key = _data_cache_key()
    if key is not None:
        with _ETAG_LOCK:
            if _ETAG_CACHE.get("key") == key and _ETAG_CACHE.get("etag"):
                return _ETAG_CACHE["etag"]
    raw = json.dumps(_semantic(d), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    etag = '"' + hashlib.sha256(raw).hexdigest()[:32] + '"'
    if key is not None:
        with _ETAG_LOCK:
            _ETAG_CACHE.update({"key": key, "etag": etag})
    return etag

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
                      ETag 带不带 W/ 弱前缀都接受；data.json 落盘为键排序确定性格式（逻辑内容不变）。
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
GET  /api/context-pack?q=关键词  只读上下文包（Markdown）：把召回命中的 active 核心事实打包成 Agent 可直接用的上下文，含来源/置信度/更新时间/分数与替代链溯源；不含失效/待审事实与密钥原文；预算同 recall（约2000 token/最多20条），无 q 时按分数取当前最相关 active 事实。
POST /api/import-preview（头同 PUT）导入预检（只读不写入）：按与 PUT 相同守卫校验整包，返回新增/删除/修改/新置失效的 id 清单与计数；守卫不过返回 400 中文错误。网页“从文件恢复”会先预检、展示差异，确认后才真正写入。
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
节点 N[]：{id, n, t, d, g, e, no_expiry, source, confidence, updated_at}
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
筛选参数（可选，向后兼容）：GET /api/data?q=关键词&type=类型&g=分组&layer=asset|fact|pointer&status=active
  无参数行为与原版完全一致（全量+ETag）。带筛选时只返回命中节点及两端都命中的连线，并带 X-Filtered: 1 头。
  layer 三层视图：asset=资产层（全部节点）；fact=事实层（已填来源且置信度非空的节点）；pointer=私密指针层（说明含 okey:// 引用的节点，只存引用不存密钥原文）。
  status=active 只留已填到期日或已标无期的节点。GET /api/changelog?node=<id> 只返回与该节点有关的变更记录。
引用规范：说明里引用节点用 assetmap://<id>，引用 Okey 令牌用 okey://<域/令牌名>，只写引用不写密钥原文；格式不规范只提示，不阻断存量打开。
连线 E[]：[起点id, 终点id, 关系]
  关系只能是：运行在 / 依赖 / 托管于 / 备份到 / 登录用 / 有关 / supersedes（旧名「托管」会被自动改成「托管于」；
  非法关系写入时 400 拒绝；数据文件里若已有非法关系，读取直接 500 报错并指出是哪条，
  不会静默改义，先修文件或恢复备份；连线写成 2 元 [a,b] 等于「有关」）
  「登录用」读法：[token, cf, 登录用] = 这个令牌是登录/调用 Cloudflare 用的（凭证在前，被登录的在后）
  「supersedes」读法：[新事实id, 旧事实id, supersedes] = 新事实替代旧事实；只置失效不真删，旧节点保留可追溯
  读法：「A —关系→ B」，如 [vault, server, 运行在] = 密码库运行在服务器上；
  [domain, cf, 托管于] = 域名托管于 Cloudflare（被托管的一方在前）
  同一对节点只能有一条连线；不能连自己；两端 id 必须存在

规范字段（事实层，定版）：source_id 来源记录ID、kind 六枚举 preference/constraint/conclusion/lesson/procedure/episode、status 四态 active/pending/invalidated/archived（存量缺失按 active 解释）、valid_from/valid_to 世界时间、recorded_at/invalidated_at 系统时间、expires_at、next_review_at、superseded_by 被取代指向、sensitivity shared/pointer-only。
  读取：默认只读 active；显式 GET /api/data?recall=1&q=关键词&source=来源&kind=类型&layer=fact|pointer 先预过滤再排序，token预算2000（约8000字）最多20条，返回带 conf_label（高/中/低/拒绝/未评级）与 score_parts 三分项 {relevance, confidence_factor, freshness_factor}（三者乘积即 score 总分，公式/排序不变）。无参 GET /api/data 仍全量向后兼容。
  写入守卫：PUT 时校验新字段类型/枚举/日期、密钥形态、assetmap:// 指向存在、pointer-only 必须含 okey://、新事实置信度<0.50 拒绝；changelog 记录 ADD/UPDATE/INVALIDATE/NOOP 计数。AI审核与夜间巩固（03:30）为外部流程，本服务只预留字段与状态，不新建审核服务。
系统边界（必须遵守）
--------------------
1. 本系统只允许在内网使用，不得部署到公网，不得开放公网访问。
2. 用户拥有最终编辑权。用户手动编辑的数据必须保留，机器人不得擅自覆盖。
3. 不得自动拉取外部数据、同步第三方服务或擅自导入信息。只有用户明确要求时，才可按指令处理。
4. Asset Map 不内置 AI，不增加 AI 聊天、自动化管理或其他 AI 功能。机器人仅通过现有接口维护记忆地图（旧称资产地图，仅兼容说明）。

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
Host 白名单（防 DNS 重绑定）：只接受 localhost、127.0.0.1 及部署时 ALLOWED_HOSTS 环境变量里加的域名/IP
（及部署时 ALLOWED_HOSTS 环境变量里加的域名）；用别的域名/IP 访问会被 403。
本系统仅供内网使用，不支持公网部署或公网访问。Host 白名单仅用于限制允许访问的内网地址，不代表允许开放公网访问。
400 情形：节点>500、连线>2000、重复 id、连线指向不存在节点、自环、重复连线对、非法关系、
到期日格式错、名称为空/过长（>60）、说明>500、类型/分组/说明非文字、位置非数字、
名称/说明疑似含密钥。
服务端归一（不报错、直接改）：名称/类型/分组/说明里的换行和多余空白折叠成单空格；
类型超 20 字截断、空类型变「服务」；分组超 20 字截断、空分组变「其他」、旧组名网上/家里/服务/账号凭证自动改新名；
未知字段丢弃；有到期日时 no_expiry 强制 false。X-Actor 只接受英文/数字/._-（<=40），否则记 unknown。
智能召回与受控提议（RECHECK24）
--------------------------------------
GET /api/data?recall=1&q=关键词[&layer=fact|pointer][&kind=][&source=]：智能召回升级——
相关性（名称/说明/id 命中）×置信度×时效打分排序，有 q 时附带一跳图谱相关节点（via=hop1:<id>，
分数衰减）；每条带 score/via/supersedes_chain 溯源。只返回 active，token 预算 2000（约8000字）、最多20条不变。
POST /api/propose（头同 PUT：Content-Type application/json + X-Asset-Map: 1，可带 X-Actor）：外部/AI 受控提议写入——
只能进 pending 待审区，绝不直接写 active；守卫：schema、密钥扫描、事实类 confidence<0.50 拒绝、
assetmap:// 须指向存在节点、pointer-only 须含 okey://、同名/同源重复只给 hints 不拒绝。
通过/驳回仍走网页待审区或 PUT。无参 GET /api/data 全量与旧 recall 行为向后兼容（仅多 score/via/chain 字段）。

待审核区（人工通过/驳回，不自动生效）
--------------------------------------
GET  /api/pending    只读列出 status=pending 的事实，按 confidence 从高到低排序（带 conf_label）。
网页端「待审核」页签或节点详情可通过（pending→active）/驳回（pending→invalidated），
操作走 PUT /api/data 整包替换并留 changelog，驳回不删节点。recall 只读 active，pending 不进正式区。

巩固提议（只读派生，不写数据）
--------------------------------------
GET  /api/proposals  只读提议清单：renew（30天内到期/已过复核期）/duplicate（同名）/invalidate
（pending 超30天未审、valid_to 已过），每条带依据与置信度。提议不是第二真相源，
采纳须人工经 PUT 落地。每晚 03:30 定时脚本生成提议文件并（有提议时）推脱敏 ntfy。

JSONL 派生导出（只读，不双写）
--------------------------------------
GET  /api/export.jsonl  一行一节点的派生导出（节点在前、连线在后，含 _type=node/edge），
供审计/diff/blame。唯一真相源仍是 data.json；本导出不回写、不作第二真相源。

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
        _LOAD_KEY.key = None
        return {"N": [], "E": []}
    try:
        with open(DATA, "rb") as f:
            _raw = f.read()
        d = json.loads(_raw.decode("utf-8"))
        _LOAD_KEY.key = (len(_raw), hashlib.sha256(_raw).hexdigest()[:16])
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
                if "source" in n and n["source"] is not None and not isinstance(n["source"], str):
                    raise DataCorrupt(f"数据文件里节点 {n['id']} 的 source 不是文字，先修文件或恢复备份再改")
                if "confidence" in n and n["confidence"] is not None and not (isinstance(n["confidence"], (int, float)) and not isinstance(n["confidence"], bool) and 0 <= n["confidence"] <= 1):
                    raise DataCorrupt(f"数据文件里节点 {n['id']} 的 confidence 不对（须0到1数字或空），先修文件或恢复备份再改")
                if "updated_at" in n and n["updated_at"] is not None and not isinstance(n["updated_at"], str):
                    raise DataCorrupt(f"数据文件里节点 {n['id']} 的 updated_at 不是文字，先修文件或恢复备份再改")
                for _f in ("source_id", "kind", "status", "valid_from", "valid_to", "recorded_at", "invalidated_at", "expires_at", "next_review_at", "superseded_by", "sensitivity"):
                    if _f in n and n[_f] is not None and not isinstance(n[_f], str):
                        raise DataCorrupt(f"数据文件里节点 {n['id']} 的 {_f} 不是文字，先修文件或恢复备份再改")
                if n.get("kind") is not None and n.get("kind") not in KINDS:
                    raise DataCorrupt(f"数据文件里节点 {n['id']} 的 kind 不对（须六枚举之一或空），先修文件或恢复备份再改")
                if n.get("status") is not None and n.get("status") not in STATUSES:
                    raise DataCorrupt(f"数据文件里节点 {n['id']} 的 status 不对（须四态之一或空），先修文件或恢复备份再改")
                if n.get("sensitivity") is not None and n.get("sensitivity") not in SENSITIVITIES:
                    raise DataCorrupt(f"数据文件里节点 {n['id']} 的 sensitivity 不对，先修文件或恢复备份再改")
                for _f in ("valid_from", "valid_to", "recorded_at", "invalidated_at", "expires_at", "next_review_at"):
                    if n.get(_f) is not None and not _is_iso_date(n[_f]):
                        raise DataCorrupt(f"数据文件里节点 {n['id']} 的 {_f} 日期格式不对，先修文件或恢复备份再改")
                if n.get("superseded_by") is not None and n.get("superseded_by") not in ids:
                    raise DataCorrupt(f"数据文件里节点 {n['id']} 的 superseded_by 指向不存在的节点，先修文件或恢复备份再改")
                if not n["n"].strip():
                    raise DataCorrupt(f"数据文件里节点 {n['id']} 名称为空，先修文件或恢复备份再改")
                if (has_secret(n["n"]) or has_secret(n.get("d") if isinstance(n.get("d"), str) else "")
                        or has_secret(n.get("t") if isinstance(n.get("t"), str) else "")
                        or has_secret(n.get("g") if isinstance(n.get("g"), str) else "")
                        or any(has_secret(n.get(_f) if isinstance(n.get(_f), str) else "") for _f in SPEC_TEXT_FIELDS)):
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
        if name.endswith("."): name = name[:-1]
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
            self._send(200, _page_bytes(), "text/html; charset=utf-8")
        elif self.path == "/api/data":
            try:
                d = load()
            except DataCorrupt as e:
                return self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False), "application/json; charset=utf-8")
            etag = data_etag(d)
            q = (query.get("q") or [""])[0].strip().lower()
            ftype = (query.get("type") or [""])[0].strip()
            fgroup = (query.get("g") or [""])[0].strip()
            layer = (query.get("layer") or [""])[0].strip()
            status = (query.get("status") or [""])[0].strip()
            fsource = (query.get("source") or [""])[0].strip()
            fkind = (query.get("kind") or [""])[0].strip()
            recall = (query.get("recall") or [""])[0].strip()
            if recall:
                # RECHECK24 smart recall: pre-filter (active only) -> relevance x confidence x freshness
                # -> one-hop graph expansion when q given -> supersedes-chain resolution (invalidated never returned).
                # Backward compatible: same shape/budget (2000 tok ~8000 chars, max 20), adds score/via/chain fields.
                today_d = datetime.now(TZ).date()
                by_id = {n["id"]: n for n in d["N"]}
                def _fresh(n):
                    upd = _parse_day(n.get("updated_at"))
                    if upd is None: return 0.5
                    age = max(0, (today_d - upd).days)
                    return 1.0 / (1.0 + age / 180.0)
                def _rel(n):
                    sc = 0.0
                    if q:
                        if q in (n.get("n") or "").lower(): sc += 3.0
                        if q in (n.get("d") or "").lower(): sc += 2.0
                        if q in n.get("id", ""): sc += 2.0
                    return sc
                def _passes(n):
                    if fsource and n.get("source") != fsource: return False
                    if fkind and n.get("kind") != fkind: return False
                    if layer == "fact" and not (n.get("kind") in KINDS): return False
                    if layer == "pointer" and "okey://" not in (n.get("d") or ""): return False
                    return True
                cand = []
                for n in d["N"]:
                    if eff_status(n) != "active": continue
                    if not _passes(n): continue
                    r = _rel(n)
                    if q and r <= 0: continue
                    c = n.get("confidence")
                    cf = c if isinstance(c, (int, float)) else 0.5
                    score = round((r if q else 1.0) * (0.5 + cf) * (0.5 + 0.5 * _fresh(n)), 4)
                    cand.append((score, n, "direct", {"relevance": r if q else 1.0, "confidence_factor": round(0.5 + cf, 4), "freshness_factor": round(0.5 + 0.5 * _fresh(n), 4)}))
                if q:
                    hit_ids = {n["id"] for _, n, _, _p in cand}
                    adj = {}
                    for a, b, rel in [(e[0], e[1], e[2] if len(e) > 2 else "") for e in d["E"]]:
                        adj.setdefault(a, []).append(b); adj.setdefault(b, []).append(a)
                    for _, n, _, _p in list(cand):
                        for nid in adj.get(n["id"], []):
                            if nid in hit_ids: continue
                            m = by_id.get(nid)
                            if not m or eff_status(m) != "active" or not _passes(m): continue
                            c = m.get("confidence"); cf = c if isinstance(c, (int, float)) else 0.5
                            cand.append((round(0.3 * (0.5 + cf) * (0.5 + 0.5 * _fresh(m)), 4), m, "hop1:" + n["id"], {"relevance": 0.3, "confidence_factor": round(0.5 + cf, 4), "freshness_factor": round(0.5 + 0.5 * _fresh(m), 4)}))
                            hit_ids.add(nid)
                cand.sort(key=lambda x: (x[0], x[1].get("updated_at") or ""), reverse=True)
                picked, used = [], 0
                for score, n, via, parts in cand:
                    chain = []
                    cur, seen_chain = n, set()
                    while cur is not None and cur.get("superseded_by") and cur["superseded_by"] not in seen_chain:
                        seen_chain.add(cur["id"]); nxt = by_id.get(cur["superseded_by"])
                        if nxt is None: break
                        chain.append({"id": nxt["id"], "status": eff_status(nxt)})
                        cur = nxt
                    item = {"id": n["id"], "n": n.get("n"), "t": n.get("t"), "g": n.get("g"), "d": n.get("d"),
                            "source": n.get("source"), "confidence": n.get("confidence"), "conf_label": eff_conf_label(n),
                            "updated_at": n.get("updated_at"), "status": eff_status(n), "kind": n.get("kind"),
                            "score": score, "score_parts": parts, "via": via, "supersedes_chain": chain}
                    ln = len(json.dumps(item, ensure_ascii=False))
                    if picked and (len(picked) >= 20 or used + ln > 8000): break
                    picked.append(item); used += ln
                return self._send(200, json.dumps({"facts": picked, "count": len(picked), "budget_tokens": 2000}, ensure_ascii=False), "application/json; charset=utf-8", headers={"ETag": etag, "X-Recall": "1"})
            if q or ftype or fgroup or layer or status or fsource or fkind:
                def _in_layer(n):
                    if layer == "asset":
                        return True
                    if layer == "fact":
                        return bool(n.get("source")) and n.get("confidence") is not None
                    if layer == "pointer":
                        return "okey://" in (n.get("d") or "")
                    return True
                keep_nodes = []
                for n in d["N"]:
                    if q and q not in (n.get("n") or "").lower() and q not in (n.get("d") or "").lower() and q not in n.get("id", ""):
                        continue
                    if ftype and n.get("t") != ftype:
                        continue
                    if fgroup and n.get("g") != fgroup:
                        continue
                    if fsource and n.get("source") != fsource:
                        continue
                    if fkind and n.get("kind") != fkind:
                        continue
                    if status == "active" and n.get("e") is None and not n.get("no_expiry"):
                        continue
                    if not _in_layer(n):
                        continue
                    keep_nodes.append(n)
                keep_ids = {n["id"] for n in keep_nodes}
                out = {"N": keep_nodes, "E": [e for e in d["E"] if e[0] in keep_ids and e[1] in keep_ids]}
                return self._send(200, json.dumps(out, ensure_ascii=False), "application/json; charset=utf-8",
                                  headers={"ETag": etag, "X-Filtered": "1"})
            inm = (self.headers.get("If-None-Match") or "").strip()
            if inm and (inm == "*" or inm.removeprefix("W/") == etag):
                return self._send(304, b"", "application/json; charset=utf-8",
                                  headers={"ETag": etag})
            self._send(200, json.dumps(d, ensure_ascii=False), "application/json; charset=utf-8",
                       headers={"ETag": etag})
        elif self.path == "/api/pending":
            try:
                result = pending_nodes(load())
            except DataCorrupt as e:
                return self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False), "application/json; charset=utf-8")
            self._send(200, json.dumps({"pending": result, "count": len(result)}, ensure_ascii=False), "application/json; charset=utf-8")
        elif self.path == "/api/proposals":
            try:
                result = review_proposals(load())
            except DataCorrupt as e:
                return self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False), "application/json; charset=utf-8")
            self._send(200, json.dumps({"proposals": result, "count": len(result)}, ensure_ascii=False), "application/json; charset=utf-8")
        elif self.path == "/api/export.jsonl":
            try:
                self._send(200, export_jsonl(load()), "application/x-ndjson; charset=utf-8")
            except DataCorrupt as e:
                self._send(500, str(e), "text/plain; charset=utf-8")
        elif self.path == "/api/context-pack":
            try:
                d = load()
                qc = (query.get("q") or [""])[0].strip().lower()
                today_d = datetime.now(TZ).date()
                by_id = {n["id"]: n for n in d["N"]}
                def _fresh2(n):
                    upd = _parse_day(n.get("updated_at"))
                    if upd is None: return 0.5
                    age = max(0, (today_d - upd).days)
                    return 1.0 / (1.0 + age / 180.0)
                def _rel2(n):
                    sc = 0.0
                    if qc:
                        if qc in (n.get("n") or "").lower(): sc += 3.0
                        if qc in (n.get("d") or "").lower(): sc += 2.0
                        if qc in n.get("id", ""): sc += 2.0
                    return sc
                cand2 = []
                for n in d["N"]:
                    if eff_status(n) != "active": continue
                    r = _rel2(n)
                    if qc and r <= 0: continue
                    c = n.get("confidence"); cf = c if isinstance(c, (int, float)) else 0.5
                    cand2.append((round((r if qc else 1.0) * (0.5 + cf) * (0.5 + 0.5 * _fresh2(n)), 4), n))
                cand2.sort(key=lambda x: (x[0], x[1].get("updated_at") or ""), reverse=True)
                picked2, used2 = [], 0
                for sc2, n in cand2:
                    ln2 = len((n.get("n") or "") + (n.get("d") or "")) + 80
                    if picked2 and (len(picked2) >= 20 or used2 + ln2 > 8000): break
                    picked2.append((sc2, n)); used2 += ln2
                lines = ["# 记忆地图上下文包（只读，active 事实）", "", f"生成：{today_d.isoformat()}，共 {len(picked2)} 条（预算约2000 token / 最多20条）。溯源见每条来源/置信度/更新时间；不含失效或待审事实，不含密钥原文。", ""]
                for sc2, n in picked2:
                    chain2 = []
                    cur2, seen2 = n, set()
                    while cur2 is not None and cur2.get("superseded_by") and cur2["superseded_by"] not in seen2:
                        seen2.add(cur2["id"]); nxt2 = by_id.get(cur2["superseded_by"])
                        if nxt2 is None: break
                        chain2.append(nxt2["id"]); cur2 = nxt2
                    lines.append(f"## {n.get('n') or n['id']} [{n['id']}]")
                    lines.append(f"- 类型/分组：{n.get('t') or ''} / {n.get('g') or ''}" + (f"；kind：{n.get('kind')}" if n.get("kind") else ""))
                    lines.append(f"- 说明：{n.get('d') or ''}")
                    lines.append(f"- 来源：{n.get('source') or '（未填）'}；置信度：{n.get('confidence') if n.get('confidence') is not None else '未评级'}（{eff_conf_label(n)}）；更新：{n.get('updated_at') or '（未填）'}；分数：{sc2}" + (f"；替代链：{' → '.join(chain2)}" if chain2 else ""))
                    if n.get("e") or n.get("no_expiry"): lines.append(f"- 到期：{n.get('e') or '无期'}")
                    lines.append("")
                self._send(200, "\n".join(lines), "text/markdown; charset=utf-8")
            except DataCorrupt as e:
                self._send(500, str(e), "text/plain; charset=utf-8")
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
            node_filter = (query.get("node") or [""])[0].strip()
            rows = read_changelog()
            if node_filter:
                rows = [r for r in rows if node_filter in str(r.get("added", [])) or node_filter in str(r.get("removed", []))
                        or node_filter in str(r.get("changed", [])) or any(isinstance(x, dict) and x.get("id") == node_filter for x in r.get("diff", []))]
            self._send(200, json.dumps(rows, ensure_ascii=False), "application/json; charset=utf-8")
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
        if if_match.startswith("W/"): if_match = if_match[2:].strip()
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
                if "source" in x and x["source"] is not None:
                    check(isinstance(x["source"], str) and len(x["source"]) <= 200, "来源必须是文字且不超过200字")
                    check(not has_secret(x["source"]), "来源疑似含密钥")
                if "confidence" in x and x["confidence"] is not None:
                    check(isinstance(x["confidence"], (int, float)) and not isinstance(x["confidence"], bool) and 0 <= x["confidence"] <= 1, "置信度必须是0到1之间的数字或空")
                if "updated_at" in x and x["updated_at"] is not None:
                    check(isinstance(x["updated_at"], str) and len(x["updated_at"]) <= 40 and re.fullmatch(r"\d{4}-\d{2}-\d{2}([T ].*)?", x["updated_at"]), "更新时间格式不对，要 YYYY-MM-DD（可带时间），不知道就留空")
                for _f in ("source_id", "kind", "status", "valid_from", "valid_to", "recorded_at", "invalidated_at", "expires_at", "next_review_at", "superseded_by", "sensitivity"):
                    if _f in x and x[_f] is not None:
                        check(isinstance(x[_f], str) and len(x[_f]) <= 200, f"{_f} 必须是文字且不超过200字")
                        check(not has_secret(x[_f]), f"{_f} 疑似含密钥")
                if x.get("kind") is not None:
                    check(x["kind"] in KINDS, "kind 必须是 preference/constraint/conclusion/lesson/procedure/episode 之一或空")
                if x.get("status") is not None:
                    check(x["status"] in STATUSES, "status 必须是 active/pending/invalidated/archived 之一或空")
                if x.get("sensitivity") is not None:
                    check(x["sensitivity"] in SENSITIVITIES, "sensitivity 必须是 shared/pointer-only 之一或空")
                for _f in ("valid_from", "valid_to", "recorded_at", "invalidated_at", "expires_at", "next_review_at"):
                    if x.get(_f) is not None:
                        check(_is_iso_date(x[_f]), f"{_f} 日期格式不对，要 YYYY-MM-DD（可带时间），不知道就留空")
                if x.get("superseded_by") is not None:
                    check(x["superseded_by"] in idset, "superseded_by 指向不存在的节点")
                if x.get("sensitivity") == "pointer-only":
                    check("okey://" in (x.get("d") or ""), "pointer-only 节点说明必须含 okey:// 引用，只存引用不存密钥原文")
                # spec guard (code-decidable part): reject sub-0.50 confidence for NEW fact nodes only; legacy null untouched
                if x.get("kind") in KINDS and isinstance(x.get("confidence"), (int, float)) and x["confidence"] < 0.50:
                    check(False, "置信度低于0.50拒绝入库（只记计数），请改 pending 待复核或提高置信度")
                # dedupe by source_id among fact nodes in this payload: same source_id + same kind + normalized title -> duplicate warning via deny on exact dup submit handled by changelog NOOP; here only format guard
                for _m in re.finditer(r"assetmap://([A-Za-z0-9_-]+)", x.get("d") or ""):
                    check(_m.group(1) in idset, f"说明里 assetmap://{_m.group(1)} 指向不存在的节点")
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
        keep = ("id", "n", "t", "d", "g", "e", "no_expiry", "x", "y", "vx", "vy", "source", "confidence", "updated_at", "source_id", "kind", "status", "valid_from", "valid_to", "recorded_at", "invalidated_at", "expires_at", "next_review_at", "superseded_by", "sensitivity")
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
            _LOAD_KEY.key = None  # response ETag computed from `new`, not prev bytes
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
        if self.path == "/api/import-preview":
            def deny2(code, msg):
                return self._send(code, json.dumps({"error": msg}, ensure_ascii=False), "application/json; charset=utf-8")
            if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
                return deny2(415, "Content-Type 必须是 application/json")
            if (self.headers.get("X-Asset-Map") or "").strip() != "1":
                return deny2(403, "缺少 X-Asset-Map: 1 请求头（防跨站伪造，见 /api/help）")
            try:
                n = int(self.headers.get("Content-Length", 0))
            except ValueError:
                return deny2(400, "Content-Length 不对")
            if n <= 0: return deny2(400, "请求体为空")
            if n > MAX_BODY:
                self.close_connection = True
                return deny2(413, f"请求体太大，上限 {MAX_BODY} 字节")
            if not PARSE_SEM.acquire(timeout=5):
                return deny2(503, "服务器忙，稍后再试")
            def check2(cond, msg):
                if not cond: raise ValueError(msg)
            try:
                d = json.loads(self._read_body(n))
                check2(isinstance(d, dict) and isinstance(d.get("N"), list) and isinstance(d.get("E"), list), "数据格式不对，要 {N:[],E:[]}")
                check2(len(d["N"]) <= MAX_NODES, f"节点太多，上限 {MAX_NODES}")
                check2(len(d["E"]) <= MAX_EDGES, f"连线太多，上限 {MAX_EDGES}")
                check2(all(isinstance(x, dict) and isinstance(x.get("id"), str) and re.fullmatch(r"[A-Za-z0-9_-]+", x["id"]) and isinstance(x.get("n"), str) and x["n"].strip() for x in d["N"]), "节点缺 id/名称")
                ids2 = [x["id"] for x in d["N"]]
                check2(len(ids2) == len(set(ids2)), "节点 id 重复")
                idset2 = set(ids2)
                check2(not any(isinstance(x, list) and len(x) in (2, 3) and x[0] == x[1] for x in d["E"]), "不能连自己")
                check2(all(isinstance(x, list) and len(x) in (2, 3) and x[0] in idset2 and x[1] in idset2 and (len(x) == 2 or x[2] in RELS or x[2] in LEGACY_RELS) for x in d["E"]), "连线指向不存在的节点或关系不对")
                pairs2 = [frozenset((x[0], x[1])) for x in d["E"]]
                check2(len(pairs2) == len(set(pairs2)), "连线重复")
                for x in d["N"]:
                    check2(len(x["n"].strip()) <= 60, "名称太长")
                    check2(not has_secret(x["n"]) and not has_secret(x.get("d") if isinstance(x.get("d"), str) else ""), "说明疑似含密钥：名称/说明里别放密码、令牌原文，只写用途")
                    if x.get("kind") is not None: check2(x["kind"] in KINDS, "kind 必须是 preference/constraint/conclusion/lesson/procedure/episode 之一或空")
                    if x.get("status") is not None: check2(x["status"] in STATUSES, "status 必须是 active/pending/invalidated/archived 之一或空")
                    if x.get("sensitivity") is not None: check2(x["sensitivity"] in SENSITIVITIES, "sensitivity 必须是 shared/pointer-only 之一或空")
                    if x.get("superseded_by") is not None: check2(x["superseded_by"] in idset2, "superseded_by 指向不存在的节点")
                    if x.get("sensitivity") == "pointer-only": check2("okey://" in (x.get("d") or ""), "pointer-only 节点说明必须含 okey:// 引用，只存引用不存密钥原文")
                    if x.get("kind") in KINDS and isinstance(x.get("confidence"), (int, float)) and x["confidence"] < 0.50:
                        check2(False, "置信度低于0.50拒绝入库（只记计数），请改 pending 待复核或提高置信度")
                cur = load()
                cur_by = {x["id"]: x for x in cur["N"]}
                new_by = {x["id"]: x for x in d["N"]}
                def _sem(x):
                    return {k: v for k, v in x.items() if k not in ("x", "y", "vx", "vy")}
                added = [i for i in new_by if i not in cur_by]
                removed = [i for i in cur_by if i not in new_by]
                changed = [i for i in new_by if i in cur_by and _sem(new_by[i]) != _sem(cur_by[i])]
                invalidated = [i for i in changed if eff_status(new_by[i]) == "invalidated" and eff_status(cur_by[i]) != "invalidated"]
                self._send(200, json.dumps({"ok": True, "preview": True, "nodes": len(d["N"]), "edges": len(d["E"]), "added": added, "removed": removed, "changed": changed, "invalidated": invalidated, "counts": {"added": len(added), "removed": len(removed), "changed": len(changed), "invalidated": len(invalidated)}}, ensure_ascii=False), "application/json; charset=utf-8")
            except ValueError as e:
                return deny2(400, str(e))
            except Exception as e:
                return deny2(400, f"预检失败：{e}")
            finally:
                try: PARSE_SEM.release()
                except Exception: pass
            return
        if self.path in ("/api/ai", "/api/config"):
            return self._send(410, json.dumps({"error": "这个接口已删除，机器人维护看 /api/help"}, ensure_ascii=False), "application/json; charset=utf-8")
        if self.path != "/api/propose":
            return self._send(404, "not found", "text/plain")
        # Controlled proposal intake: external/AI may ONLY propose into pending. Never writes active directly.
        # Guards: same host/CSRF headers as PUT, schema checks, secret scan, confidence>=0.50 for facts,
        # duplicate hints (same normalized name / same source_id+kind). Approval still via review UI (PUT).
        def deny(code, msg):
            return self._send(code, json.dumps({"error": msg}, ensure_ascii=False), "application/json; charset=utf-8")
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json": return deny(415, "Content-Type 必须是 application/json")
        if (self.headers.get("X-Asset-Map") or "").strip() != "1": return deny(403, "缺少 X-Asset-Map: 1 请求头")
        host = (self.headers.get("Host") or "").strip().lower()
        for hdr in ("Origin", "Referer"):
            v = (self.headers.get(hdr) or "").strip()
            if v and v != "null":
                netloc = urlsplit(v).netloc.lower()
                if netloc and host and netloc != host: return deny(403, "跨站请求拒绝")
        try: nbody = int(self.headers.get("Content-Length", 0))
        except ValueError: return deny(400, "Content-Length 不对")
        if nbody <= 0: return deny(400, "请求体为空")
        if nbody > 65536: return deny(413, "提议体太大")
        try: prop = json.loads(self._read_body(nbody))
        except Exception: return deny(400, "提议 JSON 不合法")
        if not isinstance(prop, dict): return deny(400, "提议必须是 JSON 对象")
        # force pending: ignore any caller-supplied status except explicit pending
        if prop.get("status") not in (None, "pending"):
            return deny(400, "提议只能进 pending 待审区，不能直接写 active（正式区变更走待审通过或 PUT）")
        name = prop.get("n"); desc = prop.get("d") or ""
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 60: return deny(400, "名称不能为空且不超过60字")
        if not isinstance(desc, str) or len(desc) > 500: return deny(400, "说明必须是文字且不超过500字")
        if has_secret(name) or has_secret(desc): return deny(400, "提议疑似含密钥，只写引用不写原文")
        kind = prop.get("kind")
        if kind not in (None, "") and kind not in KINDS: return deny(400, "kind 必须是六种事实类型之一或空")
        conf = prop.get("confidence")
        if conf is not None and not (isinstance(conf, (int, float)) and not isinstance(conf, bool) and 0 <= conf <= 1):
            return deny(400, "置信度必须是0到1之间的数字或空")
        if kind in KINDS and isinstance(conf, (int, float)) and conf < 0.50:
            return deny(400, "事实类提议置信度低于0.50拒绝入库，请提高置信度或只留计数")
        for _f in ("source", "source_id"):
            v = prop.get(_f)
            if v is not None and (not isinstance(v, str) or len(v) > 200 or has_secret(v)):
                return deny(400, _f + " 不合法或疑似含密钥")
        sens = prop.get("sensitivity") or "shared"
        if sens not in SENSITIVITIES: return deny(400, "sensitivity 必须是 shared/pointer-only 之一")
        if sens == "pointer-only" and "okey://" not in desc: return deny(400, "pointer-only 提议说明必须含 okey:// 引用")
        for _m in re.finditer(r"assetmap://([A-Za-z0-9_-]+)", desc):
            pass  # existence checked under lock below
        sup = prop.get("superseded_by")
        if sup is not None and not isinstance(sup, str): return deny(400, "superseded_by 必须是节点 id 或空")
        actor = (self.headers.get("X-Actor") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", actor): actor = "unknown"
        with LOCK:
            try: prev = load()
            except DataCorrupt as e:
                return self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False), "application/json; charset=utf-8")
            ids = {x["id"] for x in prev["N"]}
            if sup and sup not in ids: return deny(400, "superseded_by 指向不存在的节点")
            for _m in re.finditer(r"assetmap://([A-Za-z0-9_-]+)", desc):
                if _m.group(1) not in ids: return deny(400, "说明里 assetmap://%s 指向不存在的节点" % _m.group(1))
            norm_name = re.sub(r"\s+", "", name.strip()).lower()
            hints = []
            for x in prev["N"]:
                if re.sub(r"\s+", "", (x.get("n") or "")).lower() == norm_name:
                    hints.append({"type": "same-name", "id": x["id"]})
                elif prop.get("source_id") and x.get("source_id") == prop.get("source_id") and (x.get("kind") or None) == (kind or None):
                    hints.append({"type": "same-source", "id": x["id"]})
            base_id = prop.get("id")
            if not (isinstance(base_id, str) and re.fullmatch(r"[A-Za-z0-9_-]+", base_id)):
                base_id = "p" + hashlib.sha256((name + "|" + (prop.get("source_id") or "") + "|" + str(time.time())).encode()).hexdigest()[:10]
            if base_id in ids:
                return deny(409, "节点 id 已存在（%s），换个 id 或走 PUT 更新" % base_id)
            node = {"id": base_id, "n": " ".join(name.strip().split()), "t": (prop.get("t") or "服务") if isinstance(prop.get("t") or "服务", str) else "服务",
                    "d": " ".join(desc.split()), "g": (prop.get("g") or "其他") if isinstance(prop.get("g") or "其他", str) else "其他",
                    "e": prop.get("e") if isinstance(prop.get("e"), str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", prop.get("e") or "") else None,
                    "no_expiry": bool(prop.get("no_expiry")) if prop.get("e") is None else False,
                    "source": prop.get("source"), "confidence": conf, "updated_at": prop.get("updated_at"),
                    "source_id": prop.get("source_id"), "kind": kind or None, "status": "pending",
                    "valid_from": prop.get("valid_from"), "valid_to": None, "recorded_at": prop.get("recorded_at"),
                    "invalidated_at": None, "expires_at": prop.get("expires_at"), "next_review_at": prop.get("next_review_at"),
                    "superseded_by": sup, "sensitivity": sens, "x": 0, "y": 0}
            for _f in ("updated_at", "valid_from", "recorded_at", "expires_at", "next_review_at"):
                if node.get(_f) is not None and not _is_iso_date(node[_f]): return deny(400, _f + " 日期格式不对")
            new = {"N": prev["N"] + [node], "E": list(prev["E"])}
            store(new)
            _LOAD_KEY.key = None
            append_changelog(prev, new, actor)
            return self._send(201, json.dumps({"ok": True, "id": base_id, "status": "pending", "hints": hints}, ensure_ascii=False),
                              "application/json; charset=utf-8", headers={"ETag": data_etag(new)})
    def _method_not_allowed(self):
        if not self._host_ok(): return
        self._send(405, json.dumps({"error": "这个方法不支持"}, ensure_ascii=False),
                   "application/json; charset=utf-8", headers={"Allow": "GET, PUT, POST, HEAD"})
    def do_HEAD(self):
        if not self._host_ok(): return
        path = urlsplit(self.path).path
        self.path = path
        if path == "/health":
            self._send(200, '{"ok":true}', "application/json")
        elif path in ("/", "/index.html"):
            self._send(200, _page_bytes(), "text/html; charset=utf-8")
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
