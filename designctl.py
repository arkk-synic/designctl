#!/usr/bin/env python3
"""designctl — AI-native design data management control plane.

Machine-first (JSON over HTTP + CLI), human-checkable (review page + signoff).
Single Python 3.9+ process, SQLite metadata, content-addressed blobs, no license.

Environment:
  DESIGNCTL_STORE       store root        (default: ~/.local/share/designctl/store)
  DESIGNCTL_TOKEN_FILE  API token file    (default: ~/.config/designctl/token)
  DESIGNCTL_TOKEN       inline token      (overrides token file; useful in tests)
  DESIGNCTL_HOST        bind host         (default: 127.0.0.1)
  DESIGNCTL_PORT        bind port         (default: 3091)
"""
import difflib
import hashlib
import hmac
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HOME = os.path.expanduser("~")
STORE = os.path.abspath(os.environ.get("DESIGNCTL_STORE", os.path.join(HOME, ".local/share/designctl/store")))
TOKEN_FILE = os.path.abspath(os.environ.get("DESIGNCTL_TOKEN_FILE", os.path.join(HOME, ".config/designctl/token")))
HOST = os.environ.get("DESIGNCTL_HOST", "127.0.0.1")
PORT = int(os.environ.get("DESIGNCTL_PORT", "3091"))
MAX_BODY = 1 << 20

DB = os.path.join(STORE, "design.db")
BLOBS = os.path.join(STORE, "blobs")
WS = os.path.join(STORE, "workspaces")
LOCK = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY, name TEXT UNIQUE, created_at REAL, meta TEXT);
CREATE TABLE IF NOT EXISTS blocks(id TEXT PRIMARY KEY, project TEXT, name TEXT, created_at REAL, meta TEXT,
  UNIQUE(project,name));
CREATE TABLE IF NOT EXISTS objects(id TEXT PRIMARY KEY, project TEXT, block TEXT, path TEXT, kind TEXT,
  current_rev INTEGER DEFAULT 0, current_sha TEXT, updated_at REAL, UNIQUE(project,path));
CREATE TABLE IF NOT EXISTS revisions(id TEXT PRIMARY KEY, object_id TEXT, rev INTEGER, sha TEXT, size INTEGER,
  actor TEXT, ticket TEXT, message TEXT, created_at REAL, parents TEXT);
CREATE TABLE IF NOT EXISTS leases(object_id TEXT PRIMARY KEY, holder TEXT, ticket TEXT, expires_at REAL, created_at REAL);
CREATE TABLE IF NOT EXISTS snapshots(id TEXT PRIMARY KEY, project TEXT, name TEXT, manifest TEXT, actor TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS evidence(id TEXT PRIMARY KEY, ticket TEXT, project TEXT, kind TEXT, payload TEXT,
  actor TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, actor TEXT, action TEXT,
  target TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS signoffs(id TEXT PRIMARY KEY, project TEXT, snapshot TEXT, actor TEXT, decision TEXT,
  note TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS gates(project TEXT PRIMARY KEY, command TEXT, enabled INTEGER DEFAULT 0, updated_at REAL);
"""


def _load_tokens():
    """Return {token: set(roles)}. Single-token file/env means an admin token.

    Token file may be plain text (one token = admin) or JSON:
    {"tokens": [{"token": "...", "name": "agent-A", "roles": ["writer"]}, ...]}
    Roles: admin | writer | reviewer | reader (see ROLE_RULES).
    """
    inline = os.environ.get("DESIGNCTL_TOKEN")
    raw = ""
    try:
        raw = open(TOKEN_FILE, encoding="utf-8").read().strip()
    except OSError:
        raw = ""
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
            out = {}
            for item in data.get("tokens", []):
                out[item["token"]] = set(item.get("roles") or ["writer"])
            if out:
                return out
        except (json.JSONDecodeError, KeyError):
            pass
    token = (inline or raw).strip()
    return {token: {"admin"}} if token else {}


TOKENS = _load_tokens()
ROLE_RULES = {
    # path: allowed roles for writes (GET always allows any authenticated role)
    "/project": {"admin", "writer"},
    "/block": {"admin", "writer"},
    "/checkout": {"admin", "writer"},
    "/checkin": {"admin", "writer"},
    "/lease/release": {"admin", "writer"},
    "/lease/renew": {"admin", "writer"},
    "/snapshot": {"admin", "writer"},
    "/restore": {"admin", "writer"},
    "/evidence": {"admin", "writer"},
    "/diff": {"reader"},
    "/history": {"reader"},
    "/manifest": {"reader"},
    "/changes": {"reader"},
    "/context": {"reader"},
    "/gate": {"admin"},
    "/signoff": {"admin", "reviewer"},
    "/gc": {"admin"},
    "/status": {"reader"},
    "/snapshot/diff": {"reader"},
    "/revert": {"admin", "writer"},
    "/rollback": {"admin", "writer"},
    "/leases": {"reader"},
}


def roles_for(header_value):
    """Resolve a request token to a role set, or None when unauthorized."""
    if not TOKENS:
        return {"admin"}
    tok = header_value or ""
    for known, roles in TOKENS.items():
        if known and hmac.compare_digest(tok, known):
            return roles
    return None


def db():
    con = sqlite3.connect(DB, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=15000")
    return con


def init():
    os.makedirs(BLOBS, exist_ok=True)
    os.makedirs(WS, exist_ok=True)
    con = db()
    con.executescript(SCHEMA)
    con.commit()
    con.close()


def audit(con, actor, action, target, detail=None):
    con.execute("INSERT INTO audit(ts,actor,action,target,detail) VALUES(?,?,?,?,?)",
                (time.time(), actor or "", action, target or "", json.dumps(detail or {}, ensure_ascii=False)))
    con.commit()


def blob_put(path):
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
            size += len(b)
    sha = h.hexdigest()
    dst = os.path.join(BLOBS, sha[:2], sha)
    if not os.path.exists(dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = dst + ".tmp." + uuid.uuid4().hex[:8]
        with open(path, "rb") as src, open(tmp, "wb") as out:
            while True:
                b = src.read(1 << 20)
                if not b:
                    break
                out.write(b)
        os.replace(tmp, dst)
    return sha, size


def blob_get(sha):
    return os.path.join(BLOBS, sha[:2], sha)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


PKG_FORMAT = "designctl-package-v1"
PKG_IGNORE_DIRS = {".git", "__pycache__", ".designctl"}
PKG_IGNORE_FILES = {".DS_Store"}


def package_scan(root):
    """Hash every file under root; return {relpath: {sha256, size}}."""
    members = {}
    for dp, dns, fns in os.walk(root):
        dns[:] = sorted(d for d in dns if d not in PKG_IGNORE_DIRS)
        for fn in sorted(fns):
            if fn in PKG_IGNORE_FILES or fn.endswith(".pyc"):
                continue
            full = os.path.join(dp, fn)
            if not os.path.isfile(full):
                continue
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            sha, size = blob_put(full)
            members[rel] = {"sha256": sha, "size": size}
    return members


def package_store(root):
    """Store a package snapshot; return (manifest_sha, total_size, members)."""
    members = package_scan(root)
    tmp = os.path.join(STORE, ".pkgtmp." + uuid.uuid4().hex[:8])
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"format": PKG_FORMAT, "members": members}, f, sort_keys=True, ensure_ascii=False)
    sha, size = blob_put(tmp)
    os.unlink(tmp)
    return sha, sum(m["size"] for m in members.values()), members


def package_load(sha):
    raw = open(blob_get(sha), encoding="utf-8").read()
    data = json.loads(raw)
    require(data.get("format") == PKG_FORMAT, 500, "corrupt package manifest")
    return data["members"]


def package_materialize(sha, dest):
    members = package_load(sha)
    for rel, meta in members.items():
        out = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(out) or dest, exist_ok=True)
        src = blob_get(meta["sha256"])
        require(os.path.exists(src), 500, f"blob missing for {rel}")
        import shutil
        shutil.copyfile(src, out)
    return members


def new_id(prefix):
    return prefix + "-" + uuid.uuid4().hex[:12]


def project_root(project):
    return os.path.join(STORE, "projects", project)


class ApiError(Exception):
    def __init__(self, code, msg):
        self.code = code
        self.msg = msg


def require(cond, code, msg):
    if not cond:
        raise ApiError(code, msg)


def get_object(con, project, path):
    return con.execute("SELECT * FROM objects WHERE project=? AND path=?", (project, path)).fetchone()


def active_lease(con, obj_id):
    r = con.execute("SELECT * FROM leases WHERE object_id=?", (obj_id,)).fetchone()
    if not r:
        return None
    if r["expires_at"] < time.time():
        con.execute("DELETE FROM leases WHERE object_id=?", (obj_id,))
        con.commit()
        return None
    return r


# ---------------- gates ----------------

def gate_config(con, project):
    row = con.execute("SELECT command, enabled FROM gates WHERE project=?", (project,)).fetchone()
    return row if row and row["command"] else None


def run_gate(con, project, actor, ticket, body, src):
    """Run the project gate command; return result dict or None when no gate applies."""
    if body.get("gate") is False:
        return None
    row = gate_config(con, project)
    if not row or not row["enabled"]:
        return None
    require(row["command"].strip() != "", 409, "gate command is empty")
    timeout = int(body.get("gate_timeout") or 300)
    cwd = src if os.path.isdir(src) else os.path.dirname(src)
    env = dict(os.environ, DESIGNCTL_PROJECT=project, DESIGNCTL_ACTOR=actor or "",
               DESIGNCTL_TICKET=ticket or "", DESIGNCTL_WORKSPACE=cwd)
    started = time.time()
    reason = ""
    try:
        r = subprocess.run(row["command"], shell=True, cwd=cwd, env=env,
                           capture_output=True, text=True, timeout=timeout)
        stdout, stderr, rc = r.stdout, r.stderr, r.returncode
    except subprocess.TimeoutExpired:
        stdout, stderr, rc = "", "timeout", 124
        reason = f"gate timeout after {timeout}s"
    except Exception as exc:
        stdout, stderr, rc = "", str(exc), 125
        reason = f"gate error: {exc}"
    result = None
    if not reason:
        try:
            parsed = json.loads(stdout.strip().splitlines()[-1]) if stdout.strip() else {}
            if isinstance(parsed, dict) and "pass" in parsed:
                result = {"pass": bool(parsed.get("pass")), "metrics": parsed.get("metrics"),
                          "artifacts": parsed.get("artifacts"), "notes": parsed.get("notes")}
                if not result["pass"]:
                    reason = str(parsed.get("reason") or parsed.get("notes") or "gate returned pass=false")
            else:
                reason = 'gate output is not {"pass": ...} JSON'
        except (json.JSONDecodeError, ValueError):
            reason = "gate output is not JSON"
    if result is None:
        result = {"pass": False, "reason": reason or "gate failed"}
    evidence_payload = {"command": row["command"], "returncode": rc, "stdout": stdout[-4000:],
                        "stderr": stderr[-2000:], "result": result, "duration_s": round(time.time() - started, 2)}
    evid = new_id("ev")
    con.execute("INSERT INTO evidence(id,ticket,project,kind,payload,actor,created_at) VALUES(?,?,?,?,?,?,?)",
                (evid, ticket, project, "gate", json.dumps(evidence_payload, ensure_ascii=False), actor, time.time()))
    result["_evidence_id"] = evid
    audit(con, actor, "gate.run", f"{project}:{ticket}", {"pass": result["pass"], "returncode": rc})
    return result


def op_gate_set(body):
    project = body["project"]
    command = body.get("command") or ""
    enabled = 1 if body.get("enabled", True) else 0
    con = db()
    require(con.execute("SELECT 1 FROM projects WHERE name=?", (project,)).fetchone(), 404, "no project")
    con.execute("INSERT INTO gates(project,command,enabled,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(project) DO UPDATE SET command=excluded.command, enabled=excluded.enabled, "
                "updated_at=excluded.updated_at", (project, command, enabled, time.time()))
    audit(con, body.get("actor") or "human", "gate.set", project, {"enabled": enabled})
    con.close()
    return {"project": project, "command": command, "enabled": bool(enabled)}


def op_gate_get(body):
    con = db()
    row = con.execute("SELECT project,command,enabled,updated_at FROM gates WHERE project=?", (body["project"],)).fetchone()
    con.close()
    if not row:
        return {"project": body["project"], "configured": False}
    return {"project": row["project"], "command": row["command"], "enabled": bool(row["enabled"]),
            "updated_at": row["updated_at"], "configured": True}


# ---------------- operations ----------------

def op_project_create(body):
    name = (body.get("name") or "").strip()
    require(name and re.fullmatch(r"[A-Za-z0-9._-]+", name), 400, "invalid project name")
    con = db()
    if con.execute("SELECT 1 FROM projects WHERE name=?", (name,)).fetchone():
        con.close()
        raise ApiError(409, "project exists")
    pid = new_id("prj")
    con.execute("INSERT INTO projects(id,name,created_at,meta) VALUES(?,?,?,?)",
                (pid, name, time.time(), json.dumps(body.get("meta") or {}, ensure_ascii=False)))
    os.makedirs(project_root(name), exist_ok=True)
    audit(con, body.get("actor", "human"), "project.create", name, {"id": pid})
    con.close()
    return {"project": name, "id": pid}


def op_block_create(body):
    project = body["project"]
    name = body["name"]
    con = db()
    require(con.execute("SELECT 1 FROM projects WHERE name=?", (project,)).fetchone(), 404, "no project")
    bid = new_id("blk")
    con.execute("INSERT INTO blocks(id,project,name,created_at,meta) VALUES(?,?,?,?,?)",
                (bid, project, name, time.time(), json.dumps(body.get("meta") or {})))
    audit(con, body.get("actor", "human"), "block.create", f"{project}/{name}", {"id": bid})
    con.close()
    return {"block": name, "id": bid}


def _materialize(obj, sha, wpath, rev=None):
    if obj["kind"] == "package":
        return package_materialize(sha, wpath)
    import shutil
    os.makedirs(os.path.dirname(wpath) or ".", exist_ok=True)
    shutil.copyfile(blob_get(sha), wpath)
    return None


def _lease_acquire(con, obj, actor, ticket, ttl):
    lease = active_lease(con, obj["id"])
    if lease and not (lease["holder"] == actor and lease["ticket"] == ticket):
        return None, f"object locked by {lease['holder']} ticket={lease['ticket']}"
    if lease:
        con.execute("UPDATE leases SET expires_at=? WHERE object_id=?", (time.time() + ttl, obj["id"]))
    else:
        con.execute("INSERT INTO leases(object_id,holder,ticket,expires_at,created_at) VALUES(?,?,?,?,?)",
                    (obj["id"], actor, ticket, time.time() + ttl, time.time()))
    return lease, None


def _checkout_one(con, project, path, actor, ticket, ttl, create, kind, mode, rev, force=False):
    """Materialize an object (current or a given revision) into the ticket workspace.

    mode=write acquires a lease; mode=read never locks. Returns a result dict.
    """
    obj = get_object(con, project, path)
    if obj is None:
        if mode == "read" or not create:
            raise ApiError(404, "object not found (use create=true)")
        kind = kind or "file"
        require(kind in ("file", "package"), 400, "kind must be file or package")
        oid = new_id("obj")
        con.execute("INSERT INTO objects(id,project,block,path,kind,current_rev,current_sha,updated_at) "
                    "VALUES(?,?,?,?,?,0,NULL,?)", (oid, project, None, path, kind, time.time()))
        con.commit()
        obj = get_object(con, project, path)
    workdir = os.path.join(WS, ticket)
    wpath = os.path.join(workdir, path)
    os.makedirs(os.path.dirname(wpath) or workdir, exist_ok=True)
    target_rev = obj["current_rev"]
    target_sha = obj["current_sha"]
    if rev is not None:
        require(int(rev) >= 1, 400, "rev must be >= 1")
        r = con.execute("SELECT sha,size FROM revisions WHERE object_id=? AND rev=?", (obj["id"], int(rev))).fetchone()
        require(r is not None, 404, f"revision {rev} not found")
        target_rev, target_sha = int(rev), r["sha"]
    if target_sha and (not os.path.exists(wpath) or
                       (rev is not None and (mode == "read" or force))):
        _materialize(obj, target_sha, wpath, target_rev)
    # local dirtiness (informational)
    dirty = False
    if target_sha and os.path.exists(wpath):
        if obj["kind"] == "package":
            dirty = package_scan(wpath) != package_load(target_sha)
        else:
            dirty = sha256_file(wpath) != target_sha
    lease_result = None
    if mode == "write":
        _, err = _lease_acquire(con, obj, actor, ticket, ttl)
        if err:
            raise ApiError(409, err)
        lease_result = round(time.time() + ttl, 1)
    audit(con, actor, "checkout", f"{project}:{path}",
          {"ticket": ticket, "ttl": ttl, "mode": mode, "rev": target_rev})
    return {"object": path, "rev": target_rev, "checked_out_rev": target_rev,
            "current_rev": obj["current_rev"], "sha256": target_sha, "kind": obj["kind"],
            "workspace_file": wpath, "mode": mode, "local_dirty": dirty,
            "lease_expires_at": lease_result}


def op_checkout(body):
    project = body["project"]
    actor = body.get("actor") or "agent"
    ticket = body.get("ticket") or "adhoc"
    ttl = int(body.get("ttl") or 900)
    mode = body.get("mode") or "write"
    require(mode in ("read", "write"), 400, "mode must be read or write")
    rev = body.get("rev")
    paths = body.get("paths")
    con = db()
    if paths:
        require(isinstance(paths, list) and paths, 400, "paths must be a non-empty list")
        results = []
        acquired = []
        try:
            for item in paths:
                if isinstance(item, str):
                    item = {"path": item}
                r = _checkout_one(con, project, item["path"], actor, ticket, ttl,
                                  item.get("create", False), item.get("kind"), mode, item.get("rev"),
                                  bool(item.get("force", body.get("force"))))
                results.append(r)
                if mode == "write":
                    obj = get_object(con, project, item["path"])
                    acquired.append(obj["id"])
        except ApiError:
            # all-or-nothing for write batches: release leases acquired in this request
            for oid in acquired:
                con.execute("DELETE FROM leases WHERE object_id=?", (oid,))
            con.commit()
            con.close()
            raise
        con.commit()
        con.close()
        return {"objects": results, "mode": mode, "ticket": ticket}
    r = _checkout_one(con, project, body["path"], actor, ticket, ttl, bool(body.get("create")),
                      body.get("kind"), mode, rev, bool(body.get("force")))
    con.commit()
    con.close()
    return r


def op_checkin(body):
    project = body["project"]
    path = body["path"]
    actor = body.get("actor") or "agent"
    ticket = body.get("ticket") or "adhoc"
    message = body.get("message") or ""
    src = body.get("workspace_file") or os.path.join(WS, ticket, path)
    force = bool(body.get("force"))
    con = db()
    obj = get_object(con, project, path)
    require(obj is not None, 404, "object not found")
    lease = active_lease(con, obj["id"])
    require(lease is not None, 409, "no active lease (checkout first)")
    require(lease["holder"] == actor and lease["ticket"] == ticket, 409, "lease held by someone else")
    base = body.get("base_rev")
    if not force and base is not None and int(base) != obj["current_rev"]:
        con.close()
        raise ApiError(409, f"conflict: current rev is {obj['current_rev']}, expected {base}")
    require(os.path.exists(src), 400, f"workspace file missing: {src}")
    gate = run_gate(con, project, actor, ticket, body, src)
    if gate is not None and not gate.get("pass"):
        con.close()
        raise ApiError(409, f"gate failed: {gate.get('reason') or gate.get('error')}")
    if obj["kind"] == "package":
        sha, size, members = package_store(src)
        members = len(members)
    else:
        sha, size = blob_put(src)
        members = None
    if sha == obj["current_sha"]:
        con.execute("DELETE FROM leases WHERE object_id=?", (obj["id"],))
        audit(con, actor, "checkin.noop", f"{project}:{path}", {"rev": obj["current_rev"], "ticket": ticket})
        con.close()
        return {"object": path, "rev": obj["current_rev"], "sha256": sha, "kind": obj["kind"],
                "unchanged": True, "members": members}
    rev = obj["current_rev"] + 1
    rid = new_id("rev")
    con.execute("INSERT INTO revisions(id,object_id,rev,sha,size,actor,ticket,message,created_at,parents) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (rid, obj["id"], rev, sha, size, actor, ticket, message, time.time(), json.dumps([obj["current_rev"]])))
    con.execute("UPDATE objects SET current_rev=?,current_sha=?,updated_at=? WHERE id=?", (rev, sha, time.time(), obj["id"]))
    if gate and gate.get("_evidence_id"):
        con.execute("UPDATE evidence SET created_at=? WHERE id=?", (time.time(), gate["_evidence_id"]))
    con.execute("DELETE FROM leases WHERE object_id=?", (obj["id"],))
    detail = {"rev": rev, "sha": sha, "ticket": ticket, "message": message}
    if members is not None:
        detail["package_members"] = members
    if gate is not None:
        detail["gate"] = gate.get("pass")
    audit(con, actor, "checkin", f"{project}:{path}", detail)
    con.close()
    out = {"object": path, "rev": rev, "sha256": sha, "size": size, "kind": obj["kind"]}
    if members is not None:
        out["members"] = members
    if gate is not None:
        out["gate"] = {k: v for k, v in gate.items() if not k.startswith("_")}
    return out


def op_lease_release(body):
    project = body["project"]
    path = body["path"]
    actor = body.get("actor") or "agent"
    con = db()
    obj = get_object(con, project, path)
    require(obj is not None, 404, "object not found")
    lease = active_lease(con, obj["id"])
    if lease and lease["holder"] != actor and not body.get("force"):
        con.close()
        raise ApiError(409, f"lease held by {lease['holder']}")
    con.execute("DELETE FROM leases WHERE object_id=?", (obj["id"],))
    audit(con, actor, "lease.release", f"{project}:{path}", {})
    con.close()
    return {"released": True}


def op_manifest(body):
    project = body["project"]
    snapshot = body.get("snapshot")
    con = db()
    if snapshot:
        s = con.execute("SELECT * FROM snapshots WHERE project=? AND name=?", (project, snapshot)).fetchone()
        con.close()
        require(s is not None, 404, "snapshot not found")
        return {"project": project, "snapshot": snapshot, "manifest": json.loads(s["manifest"])}
    rows = con.execute("SELECT path,current_rev,current_sha,kind FROM objects WHERE project=? ORDER BY path", (project,)).fetchall()
    out = {}
    for r in rows:
        entry = {"rev": r["current_rev"], "sha256": r["current_sha"], "kind": r["kind"]}
        if body.get("expand") and r["kind"] == "package" and r["current_sha"]:
            entry["members"] = package_load(r["current_sha"])
        out[r["path"]] = entry
    con.close()
    return {"project": project, "manifest": out}


def op_snapshot(body):
    project = body["project"]
    name = body["name"]
    actor = body.get("actor") or "agent"
    con = db()
    rows = con.execute("SELECT path,current_rev,current_sha,kind FROM objects WHERE project=? ORDER BY path", (project,)).fetchall()
    require(rows, 409, "project has no objects")
    if body.get("require_gate"):
        g = gate_config(con, project)
        require(g is not None and g["enabled"], 409, "no enabled gate configured")
        last = con.execute("SELECT MAX(r.created_at) FROM revisions r JOIN objects o ON o.id=r.object_id WHERE o.project=?",
                           (project,)).fetchone()[0] or 0
        ev = con.execute("SELECT payload,created_at FROM evidence WHERE project=? AND kind='gate' ORDER BY created_at DESC LIMIT 1",
                         (project,)).fetchone()
        ok = False
        if ev and ev["created_at"] >= last:
            try:
                ok = json.loads(ev["payload"]).get("result", {}).get("pass") is True
            except json.JSONDecodeError:
                ok = False
        require(ok, 409, "gate has not passed since the latest change")
    manifest = {r["path"]: {"rev": r["current_rev"], "sha256": r["current_sha"], "kind": r["kind"]} for r in rows}
    leases = con.execute("""SELECT l.ticket,o.path FROM leases l JOIN objects o ON o.id=l.object_id WHERE o.project=?""", (project,)).fetchall()
    sid = new_id("snap")
    con.execute("INSERT INTO snapshots(id,project,name,manifest,actor,created_at) VALUES(?,?,?,?,?,?)",
                (sid, project, name, json.dumps(manifest, ensure_ascii=False), actor, time.time()))
    audit(con, actor, "snapshot.create", f"{project}/{name}", {"objects": len(manifest), "uncommitted_leases": len(leases)})
    con.close()
    return {"snapshot": name, "id": sid, "objects": len(manifest), "uncommitted_leases": [dict(l) for l in leases]}


def op_restore(body):
    project = body["project"]
    snapshot = body["name"]
    dest = body.get("dest") or os.path.join(project_root(project), "restore-" + snapshot)
    con = db()
    s = con.execute("SELECT * FROM snapshots WHERE project=? AND name=?", (project, snapshot)).fetchone()
    require(s is not None, 404, "snapshot not found")
    manifest = json.loads(s["manifest"])
    con.close()
    import shutil
    verified = 0
    mismatches = []
    for path, meta in manifest.items():
        if not meta.get("sha256"):
            continue
        out = os.path.join(dest, path)
        if meta.get("kind") == "package":
            try:
                members = package_materialize(meta["sha256"], out)
            except ApiError as e:
                mismatches.append({"path": path, "error": e.msg})
                continue
            for rel, m in members.items():
                f = os.path.join(out, rel)
                if not os.path.exists(f):
                    mismatches.append({"path": path + "/" + rel, "error": "missing"})
                    continue
                h = sha256_file(f)
                if h == m["sha256"]:
                    verified += 1
                else:
                    mismatches.append({"path": path + "/" + rel, "expected": m["sha256"], "got": h})
            continue
        os.makedirs(os.path.dirname(out), exist_ok=True)
        src = blob_get(meta["sha256"])
        if not os.path.exists(src):
            mismatches.append({"path": path, "error": "blob missing"})
            continue
        shutil.copyfile(src, out)
        h = sha256_file(out)
        if h == meta["sha256"]:
            verified += 1
        else:
            mismatches.append({"path": path, "expected": meta["sha256"], "got": h})
    return {"restored_to": dest, "objects": len(manifest), "verified": verified, "mismatches": mismatches}


def op_history(body):
    project = body["project"]
    path = body["path"]
    con = db()
    obj = get_object(con, project, path)
    require(obj is not None, 404, "object not found")
    rows = con.execute("SELECT rev,sha,size,actor,ticket,message,created_at FROM revisions WHERE object_id=? ORDER BY rev", (obj["id"],)).fetchall()
    con.close()
    return {"object": path, "current_rev": obj["current_rev"], "revisions": [dict(r) for r in rows]}


def op_diff(body):
    project = body["project"]
    path = body["path"]
    a = body.get("a")
    b = body.get("b")
    con = db()
    obj = get_object(con, project, path)
    require(obj is not None, 404, "object not found")
    def get_sha(rev):
        r = con.execute("SELECT sha FROM revisions WHERE object_id=? AND rev=?", (obj["id"], rev)).fetchone()
        require(r is not None, 404, f"rev {rev} not found")
        return r["sha"]
    sa, sb = get_sha(a), get_sha(b)
    kind = obj["kind"]
    con.close()
    if kind == "package":
        ma, mb = package_load(sa), package_load(sb)
        added = sorted(set(mb) - set(ma))
        removed = sorted(set(ma) - set(mb))
        changed = sorted(k for k in set(ma) & set(mb) if ma[k]["sha256"] != mb[k]["sha256"])
        details = []
        for rel in changed[:50]:
            try:
                da = open(blob_get(ma[rel]["sha256"]), encoding="utf-8").read()
                db_ = open(blob_get(mb[rel]["sha256"]), encoding="utf-8").read()
                d = list(difflib.unified_diff(da.splitlines(), db_.splitlines(), f"rev{a}/{rel}", f"rev{b}/{rel}", lineterm=""))
                details.append({"path": rel, "kind": "text", "diff": "\n".join(d)[:8000]})
            except (UnicodeDecodeError, OSError):
                details.append({"path": rel, "kind": "binary", "sha_a": ma[rel]["sha256"], "sha_b": mb[rel]["sha256"]})
        return {"object": path, "a": a, "b": b, "kind": "package",
                "added": added, "removed": removed, "changed": changed, "details": details}
    ta = open(blob_get(sa), "rb").read()
    tb = open(blob_get(sb), "rb").read()
    try:
        da = ta.decode("utf-8")
        db_ = tb.decode("utf-8")
        diff = list(difflib.unified_diff(da.splitlines(), db_.splitlines(), f"rev{a}", f"rev{b}", lineterm=""))
        return {"object": path, "a": a, "b": b, "kind": "text", "diff": "\n".join(diff)[:20000]}
    except UnicodeDecodeError:
        return {"object": path, "a": a, "b": b, "kind": "binary", "sha_a": sa, "sha_b": sb,
                "size_a": len(ta), "size_b": len(tb)}


def op_evidence_add(body):
    con = db()
    eid = new_id("ev")
    con.execute("INSERT INTO evidence(id,ticket,project,kind,payload,actor,created_at) VALUES(?,?,?,?,?,?,?)",
                (eid, body.get("ticket"), body.get("project"), body.get("kind") or "result",
                 json.dumps(body.get("payload") or {}, ensure_ascii=False), body.get("actor") or "agent", time.time()))
    audit(con, body.get("actor") or "agent", "evidence.add", body.get("ticket") or "", {"id": eid, "kind": body.get("kind")})
    con.close()
    return {"evidence_id": eid}


def op_evidence_list(body):
    con = db()
    q = "SELECT * FROM evidence WHERE 1=1"
    args = []
    for k in ("ticket", "project", "kind"):
        if body.get(k):
            q += f" AND {k}=?"
            args.append(body[k])
    q += " ORDER BY created_at DESC LIMIT ?"
    args.append(int(body.get("limit") or 50))
    rows = con.execute(q, args).fetchall()
    con.close()
    return {"evidence": [dict(r) for r in rows]}


def op_changes(body):
    project = body["project"]
    since = body.get("since")
    con = db()
    q = """SELECT r.rev,r.sha,r.actor,r.ticket,r.message,r.created_at,o.path
           FROM revisions r JOIN objects o ON o.id=r.object_id WHERE o.project=?"""
    args = [project]
    if since:
        q += " AND r.created_at>?"
        args.append(float(since))
    q += " ORDER BY r.created_at DESC LIMIT ?"
    args.append(int(body.get("limit") or 100))
    rows = con.execute(q, args).fetchall()
    leases = con.execute("""SELECT l.*, o.path FROM leases l JOIN objects o ON o.id=l.object_id WHERE o.project=?""",
                         (project,)).fetchall()
    con.close()
    return {"changes": [dict(r) for r in rows], "active_leases": [dict(r) for r in leases]}


def op_signoff(body):
    con = db()
    sid = new_id("sig")
    con.execute("INSERT INTO signoffs(id,project,snapshot,actor,decision,note,created_at) VALUES(?,?,?,?,?,?,?)",
                (sid, body.get("project"), body.get("snapshot"), body.get("actor") or "human",
                 body.get("decision") or "approved", body.get("note") or "", time.time()))
    audit(con, body.get("actor") or "human", "signoff", f"{body.get('project')}/{body.get('snapshot')}",
          {"decision": body.get("decision"), "note": body.get("note")})
    con.close()
    return {"signoff_id": sid}


def op_audit_list(body):
    con = db()
    rows = con.execute("SELECT ts,actor,action,target,detail FROM audit ORDER BY id DESC LIMIT ?",
                       (int(body.get("limit") or 100),)).fetchall()
    con.close()
    return {"audit": [dict(r) for r in rows]}


def op_context(body):
    project = body["project"]
    con = db()
    objs = con.execute("SELECT path,current_rev,current_sha FROM objects WHERE project=?", (project,)).fetchall()
    leases = con.execute("""SELECT l.*, o.path FROM leases l JOIN objects o ON o.id=l.object_id WHERE o.project=?""",
                         (project,)).fetchall()
    snaps = con.execute("SELECT name,created_at FROM snapshots WHERE project=? ORDER BY created_at DESC LIMIT 5", (project,)).fetchall()
    ev = con.execute("SELECT ticket,kind,created_at FROM evidence WHERE project=? ORDER BY created_at DESC LIMIT 10", (project,)).fetchall()
    con.close()
    return {"project": project, "objects": [dict(o) for o in objs], "active_leases": [dict(l) for l in leases],
            "recent_snapshots": [dict(s) for s in snaps], "recent_evidence": [dict(e) for e in ev],
            "hint": "acquire lease before editing; checkin with base_rev; attach evidence; snapshot at milestones"}


def op_lease_renew(body):
    project = body["project"]
    path = body["path"]
    actor = body.get("actor") or "agent"
    ticket = body.get("ticket") or "adhoc"
    ttl = int(body.get("ttl") or 900)
    con = db()
    obj = get_object(con, project, path)
    require(obj is not None, 404, "object not found")
    lease = active_lease(con, obj["id"])
    require(lease is not None, 409, "no active lease")
    require(lease["holder"] == actor and lease["ticket"] == ticket, 409, "lease held by someone else")
    con.execute("UPDATE leases SET expires_at=? WHERE object_id=?", (time.time() + ttl, obj["id"]))
    audit(con, actor, "lease.renew", f"{project}:{path}", {"ttl": ttl})
    con.close()
    return {"object": path, "lease_expires_at": round(time.time() + ttl, 1)}


def op_status(body):
    con = db()
    counts = {}
    for table in ("projects", "blocks", "objects", "revisions", "snapshots", "evidence", "signoffs", "gates"):
        counts[table] = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    leases = con.execute("SELECT count(*) FROM leases WHERE expires_at>?", (time.time(),)).fetchone()[0]
    con.close()
    size = 0
    files = 0
    if os.path.isdir(BLOBS):
        for dp, _, fns in os.walk(BLOBS):
            for fn in fns:
                try:
                    size += os.path.getsize(os.path.join(dp, fn))
                    files += 1
                except OSError:
                    pass
    return {"counts": counts, "active_leases": leases, "store_bytes": size, "blob_files": files}


def op_snapshot_diff(body):
    project = body["project"]
    a, b = body.get("a"), body.get("b")
    con = db()
    sa = con.execute("SELECT manifest FROM snapshots WHERE project=? AND name=?", (project, a)).fetchone()
    sb = con.execute("SELECT manifest FROM snapshots WHERE project=? AND name=?", (project, b)).fetchone()
    con.close()
    require(sa is not None, 404, f"snapshot {a} not found")
    require(sb is not None, 404, f"snapshot {b} not found")
    ma, mb = json.loads(sa["manifest"]), json.loads(sb["manifest"])
    added = sorted(set(mb) - set(ma))
    removed = sorted(set(ma) - set(mb))
    changed = []
    member_changes = []
    for path in sorted(set(ma) & set(mb)):
        ea, eb = ma[path], mb[path]
        if ea.get("sha256") != eb.get("sha256"):
            changed.append(path)
            if ea.get("kind") == "package" and eb.get("kind") == "package" and ea.get("sha256") and eb.get("sha256"):
                try:
                    pm_a = package_load(ea["sha256"])
                    pm_b = package_load(eb["sha256"])
                    member_changes.append({
                        "path": path,
                        "added": sorted(set(pm_b) - set(pm_a)),
                        "removed": sorted(set(pm_a) - set(pm_b)),
                        "changed": sorted(k for k in set(pm_a) & set(pm_b) if pm_a[k]["sha256"] != pm_b[k]["sha256"]),
                    })
                except ApiError:
                    pass
    return {"project": project, "a": a, "b": b, "added": added, "removed": removed,
            "changed": changed, "package_changes": member_changes}


def op_gc(body):
    dry_run = body.get("dry_run", True)
    project = body.get("project")
    con = db()
    if project:
        rows = con.execute("""SELECT r.sha, o.kind FROM revisions r JOIN objects o ON o.id=r.object_id WHERE o.project=?""",
                           (project,)).fetchall()
    else:
        rows = con.execute("SELECT r.sha, o.kind FROM revisions r JOIN objects o ON o.id=r.object_id").fetchall()
    referenced = set()
    for sha, kind in rows:
        if not sha:
            continue
        referenced.add(sha)
        if kind == "package":
            try:
                for meta in package_load(sha).values():
                    referenced.add(meta["sha256"])
            except ApiError:
                pass
    con.close()
    garbage = []
    total = 0
    if os.path.isdir(BLOBS):
        for dp, _, fns in os.walk(BLOBS):
            for fn in fns:
                full = os.path.join(dp, fn)
                if fn in referenced:
                    continue
                try:
                    total += os.path.getsize(full)
                except OSError:
                    pass
                garbage.append(full)
    removed = 0
    if not dry_run:
        for full in garbage:
            try:
                os.unlink(full)
                removed += 1
            except OSError:
                pass
        for dp, dns, fns in os.walk(BLOBS, topdown=False):
            if dp != BLOBS and not os.listdir(dp):
                try:
                    os.rmdir(dp)
                except OSError:
                    pass
    return {"dry_run": bool(dry_run), "referenced_blobs": len(referenced),
            "garbage_blobs": len(garbage), "garbage_bytes": total, "removed": removed,
            "project": project or "ALL"}


def op_revert(body):
    project = body["project"]
    path = body["path"]
    target = int(body["rev"])
    actor = body.get("actor") or "agent"
    ticket = body.get("ticket") or "adhoc"
    message = body.get("message") or f"revert to r{target}"
    con = db()
    obj = get_object(con, project, path)
    require(obj is not None, 404, "object not found")
    lease = active_lease(con, obj["id"])
    require(lease is not None, 409, "no active lease (checkout first)")
    require(lease["holder"] == actor and lease["ticket"] == ticket, 409, "lease held by someone else")
    row = con.execute("SELECT rev,sha,size FROM revisions WHERE object_id=? AND rev=?", (obj["id"], target)).fetchone()
    require(row is not None, 404, f"revision {target} not found")
    new_rev = obj["current_rev"] + 1
    con.execute("INSERT INTO revisions(id,object_id,rev,sha,size,actor,ticket,message,created_at,parents) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (new_id("rev"), obj["id"], new_rev, row["sha"], row["size"], actor, ticket, message,
                 time.time(), json.dumps([obj["current_rev"]])))
    con.execute("UPDATE objects SET current_rev=?,current_sha=?,updated_at=? WHERE id=?",
                (new_rev, row["sha"], time.time(), obj["id"]))
    con.execute("DELETE FROM leases WHERE object_id=?", (obj["id"],))
    audit(con, actor, "revert", f"{project}:{path}",
          {"from_rev": obj["current_rev"], "to_rev": target, "new_rev": new_rev, "ticket": ticket})
    con.close()
    return {"object": path, "rev": new_rev, "reverted_from": target, "sha256": row["sha"], "kind": obj["kind"]}


def op_rollback(body):
    project = body["project"]
    snapshot = body["name"]
    mode = body.get("mode") or "commit"
    actor = body.get("actor") or "agent"
    ticket = body.get("ticket") or "adhoc"
    require(mode in ("commit", "checkout"), 400, "mode must be commit or checkout")
    if mode == "checkout":
        r = op_restore({"project": project, "name": snapshot, "dest": body.get("dest")})
        return {**r, "mode": "checkout"}
    con = db()
    s = con.execute("SELECT manifest FROM snapshots WHERE project=? AND name=?", (project, snapshot)).fetchone()
    require(s is not None, 404, "snapshot not found")
    manifest = json.loads(s["manifest"])
    active = con.execute("""SELECT count(*) FROM leases l JOIN objects o ON o.id=l.object_id WHERE o.project=?""",
                         (project,)).fetchone()[0]
    require(active == 0 or body.get("force"), 409, f"{active} active lease(s); release them or pass force=true")
    changed, skipped, missing = [], [], []
    for path, meta in sorted(manifest.items()):
        obj = get_object(con, project, path)
        if obj is None:
            missing.append(path)
            continue
        if obj["current_sha"] == meta.get("sha256"):
            skipped.append(path)
            continue
        row = con.execute("SELECT size FROM revisions WHERE object_id=? AND rev=?", (obj["id"], meta.get("rev"))).fetchone()
        size = row["size"] if row else 0
        new_rev = obj["current_rev"] + 1
        con.execute("INSERT INTO revisions(id,object_id,rev,sha,size,actor,ticket,message,created_at,parents) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (new_id("rev"), obj["id"], new_rev, meta.get("sha256"), size, actor, ticket,
                     f"rollback to snapshot {snapshot}", time.time(), json.dumps([obj["current_rev"]])))
        con.execute("UPDATE objects SET current_rev=?,current_sha=?,updated_at=? WHERE id=?",
                    (new_rev, meta.get("sha256"), time.time(), obj["id"]))
        changed.append({"path": path, "rev": new_rev, "sha256": meta.get("sha256")})
    audit(con, actor, "rollback", f"{project}/{snapshot}",
          {"mode": "commit", "changed": len(changed), "skipped": len(skipped), "missing": len(missing)})
    con.close()
    return {"project": project, "snapshot": snapshot, "mode": "commit",
            "changed": changed, "skipped": skipped, "missing": missing}


def op_leases(body):
    project = body.get("project")
    con = db()
    args = []
    q = "SELECT l.holder,l.ticket,l.expires_at,o.path,o.project FROM leases l JOIN objects o ON o.id=l.object_id"
    if project:
        q += " WHERE o.project=?"
        args.append(project)
    q += " ORDER BY l.expires_at"
    rows = con.execute(q, args).fetchall()
    con.close()
    now = time.time()
    return {"leases": [dict(r, expired=r["expires_at"] <= now) for r in rows if r["expires_at"] > now]}


ROUTES = {
    ("POST", "/project"): op_project_create,
    ("POST", "/block"): op_block_create,
    ("POST", "/checkout"): op_checkout,
    ("POST", "/checkin"): op_checkin,
    ("POST", "/lease/release"): op_lease_release,
    ("POST", "/manifest"): op_manifest,
    ("POST", "/snapshot"): op_snapshot,
    ("POST", "/restore"): op_restore,
    ("POST", "/history"): op_history,
    ("POST", "/diff"): op_diff,
    ("POST", "/evidence"): op_evidence_add,
    ("GET", "/evidence"): op_evidence_list,
    ("POST", "/changes"): op_changes,
    ("POST", "/signoff"): op_signoff,
    ("POST", "/context"): op_context,
    ("GET", "/audit"): op_audit_list,
    ("POST", "/gate"): op_gate_set,
    ("GET", "/gate"): op_gate_get,
    ("POST", "/lease/renew"): op_lease_renew,
    ("GET", "/status"): op_status,
    ("POST", "/snapshot/diff"): op_snapshot_diff,
    ("POST", "/gc"): op_gc,
    ("POST", "/revert"): op_revert,
    ("POST", "/rollback"): op_rollback,
}

GET_MAP = {
    "/audit": op_audit_list,
    "/gate": op_gate_get,
    "/status": op_status,
    "/leases": op_leases,
    "/manifest": op_manifest,
    "/history": op_history,
    "/diff": op_diff,
    "/changes": op_changes,
    "/context": op_context,
}


class Handler(BaseHTTPRequestHandler):
    server_version = "designctl/0.4"

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _auth(self, need=None):
        roles = roles_for(self.headers.get("X-Design-Token"))
        if roles is None:
            self._send(401, {"ok": False, "error": "unauthorized"})
            return False
        if need and not (roles & need):
            self._send(403, {"ok": False, "error": f"role required: {sorted(need)}"})
            return False
        return True

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/health":
            return self._send(200, {"ok": True, "host": HOST, "port": PORT, "store": STORE})
        if u.path == "/review":
            return self._review_page(u)
        if u.path == "/":
            return self._send(200, {"name": "designctl", "api": sorted({p for _, p in ROUTES}),
                                    "review": "/review?project=<name>", "health": "/health"})
        if not self._auth():
            return
        handler = GET_MAP.get(u.path)
        if handler:
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                return self._send(200, {"ok": True, **handler(q)})
            except ApiError as e:
                return self._send(e.code, {"ok": False, "error": e.msg})
        if u.path == "/evidence":
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                return self._send(200, {"ok": True, **op_evidence_list(q)})
            except ApiError as e:
                return self._send(e.code, {"ok": False, "error": e.msg})
        return self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        if not self._auth(ROLE_RULES.get(u.path, {"admin"})):
            return
        n = int(self.headers.get("Content-Length") or 0)
        if n < 0 or n > MAX_BODY:
            return self._send(413, {"ok": False, "error": "body too large"})
        raw = self.rfile.read(n) if n else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._send(400, {"ok": False, "error": "invalid json"})
        handler = ROUTES.get(("POST", u.path))
        if not handler:
            return self._send(404, {"ok": False, "error": "not found"})
        try:
            return self._send(200, {"ok": True, **handler(body)})
        except ApiError as e:
            return self._send(e.code, {"ok": False, "error": e.msg})
        except KeyError as e:
            return self._send(400, {"ok": False, "error": f"missing field {e}"})
        except Exception as e:
            return self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})

    def _review_page(self, u):
        q = parse_qs(u.query)
        project = (q.get("project") or [""])[0]
        con = db()
        rows = []
        if project:
            rows = con.execute("""SELECT r.rev,r.sha,r.actor,r.ticket,r.message,datetime(r.created_at,'unixepoch','localtime') t,o.path
                                  FROM revisions r JOIN objects o ON o.id=r.object_id WHERE o.project=?
                                  ORDER BY r.created_at DESC LIMIT 200""", (project,)).fetchall()
        snaps = con.execute("SELECT name,actor,datetime(created_at,'unixepoch','localtime') t FROM snapshots WHERE project=? ORDER BY created_at DESC LIMIT 20", (project,)).fetchall() if project else []
        sigs = con.execute("SELECT * FROM signoffs WHERE project=? ORDER BY created_at DESC LIMIT 20", (project,)).fetchall() if project else []
        con.close()

        def esc(s):
            return str(s).replace("&", "&amp;").replace("<", "&lt;")

        items = "".join(f"<li>[r{r['rev']}] {esc(r['path'])} — {esc(r['actor'])}/{esc(r['ticket'])}: "
                        f"{esc(r['message'])} <span class=muted>{esc(r['t'])} sha={esc(r['sha'][:12])}</span></li>" for r in rows)
        snap_items = "".join(f"<li>{esc(s['name'])} by {esc(s['actor'])} <span class=muted>{esc(s['t'])}</span></li>" for s in snaps)
        sig_items = "".join(f"<li>{esc(s['snapshot'])} — {esc(s['decision'])} by {esc(s['actor'])}: {esc(s['note'])}</li>" for s in sigs)
        html = f"""<!doctype html><meta charset=utf-8><title>designctl review — {esc(project)}</title>
<style>body{{font:14px/1.5 system-ui,sans-serif;max-width:1000px;margin:2em auto;padding:0 1em}}
.muted{{color:#888;font-size:.9em}} code{{background:#f4f4f4;padding:.1em .3em}}</style>
<h1>designctl review <span class=muted>{esc(project) or "(specify ?project=)"}</span></h1>
<h2>Changes</h2><ul>{items or '<li>none</li>'}</ul>
<h2>Snapshots</h2><ul>{snap_items or '<li>none</li>'}</ul>
<h2>Signoffs</h2><ul>{sig_items or '<li>none</li>'}</ul>
<p class=muted>POST /signoff {{"project":"{esc(project)}","snapshot":"...","actor":"human","decision":"approved","note":"..."}} (token required)</p>"""
        b = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)


def main():
    init()
    if not os.environ.get("DESIGNCTL_TOKEN") and not os.path.exists(TOKEN_FILE):
        os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
        tok = uuid.uuid4().hex
        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(tok + "\n")
        os.chmod(TOKEN_FILE, 0o600)
    print(f"designctl on http://{HOST}:{PORT} store={STORE}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
