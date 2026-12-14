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
from contextlib import closing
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
CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY, name TEXT UNIQUE, created_at REAL, meta TEXT,
  process TEXT);
CREATE TABLE IF NOT EXISTS blocks(id TEXT PRIMARY KEY, project TEXT, name TEXT, created_at REAL, meta TEXT,
  UNIQUE(project,name));
CREATE TABLE IF NOT EXISTS objects(id TEXT PRIMARY KEY, project TEXT, block TEXT, path TEXT, kind TEXT,
  current_rev INTEGER DEFAULT 0, current_sha TEXT, updated_at REAL, library TEXT, UNIQUE(project,path));
CREATE TABLE IF NOT EXISTS libraries(id TEXT PRIMARY KEY, project TEXT, name TEXT, kind TEXT,
  created_at REAL, created_by TEXT, description TEXT, UNIQUE(project,name));
CREATE TABLE IF NOT EXISTS pdks(id TEXT PRIMARY KEY, name TEXT, version TEXT, root TEXT, models TEXT,
  files TEXT, options TEXT, status TEXT, registered_at REAL, registered_by TEXT, notes TEXT,
  UNIQUE(name,version));
CREATE TABLE IF NOT EXISTS revisions(id TEXT PRIMARY KEY, object_id TEXT, rev INTEGER, sha TEXT, size INTEGER,
  actor TEXT, ticket TEXT, message TEXT, created_at REAL, parents TEXT, branch TEXT DEFAULT 'main',
  note TEXT, refs TEXT, process TEXT);
CREATE TABLE IF NOT EXISTS leases(object_id TEXT, branch TEXT DEFAULT 'main', holder TEXT, ticket TEXT,
  expires_at REAL, created_at REAL, PRIMARY KEY(object_id, branch));
CREATE TABLE IF NOT EXISTS snapshots(id TEXT PRIMARY KEY, project TEXT, name TEXT, manifest TEXT, actor TEXT, created_at REAL,
  branch TEXT DEFAULT 'main', process TEXT);
CREATE TABLE IF NOT EXISTS branches(id TEXT PRIMARY KEY, project TEXT, name TEXT, base_branch TEXT, created_at REAL,
  created_by TEXT, status TEXT DEFAULT 'active', description TEXT, UNIQUE(project,name));
CREATE TABLE IF NOT EXISTS branch_heads(object_id TEXT, branch TEXT, rev INTEGER DEFAULT 0, sha TEXT,
  updated_at REAL, PRIMARY KEY(object_id, branch));
CREATE TABLE IF NOT EXISTS branch_bases(object_id TEXT, branch TEXT, rev INTEGER DEFAULT 0, sha TEXT,
  PRIMARY KEY(object_id, branch));
CREATE TABLE IF NOT EXISTS evidence(id TEXT PRIMARY KEY, ticket TEXT, project TEXT, kind TEXT, payload TEXT,
  actor TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, actor TEXT, action TEXT,
  target TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS signoffs(id TEXT PRIMARY KEY, project TEXT, snapshot TEXT, actor TEXT, decision TEXT,
  note TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS gates(project TEXT PRIMARY KEY, command TEXT, enabled INTEGER DEFAULT 0,
  require_json TEXT, updated_at REAL);
CREATE TABLE IF NOT EXISTS notifications(id TEXT PRIMARY KEY, created_at REAL, kind TEXT, project TEXT,
  ref TEXT, message TEXT, payload TEXT, webhook_status TEXT);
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
    "/library": {"admin", "writer"},
    "/pdk": {"admin"},
    "/pdk/scan": {"admin"},
    "/process": {"admin"},
    "/block": {"admin", "writer"},
    "/checkout": {"admin", "writer", "reader"},
    "/checkin": {"admin", "writer"},
    "/lease/release": {"admin", "writer"},
    "/lease/renew": {"admin", "writer"},
    "/snapshot": {"admin", "writer"},
    "/restore": {"admin", "writer"},
    "/evidence": {"admin", "writer"},
    "/diff": {"reader"},
    "/note": {"reader"},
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
    "/branch": {"admin", "writer"},
    "/branch/close": {"admin", "writer"},
    "/merge": {"admin", "writer"},
    "/merge/preview": {"admin", "writer", "reader"},
    "/lease/takeover": {"admin"},
    "/leases": {"reader"},
    "/branches": {"reader"},
    "/generations": {"reader"},
    "/verify": {"reader"},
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
    con.execute("PRAGMA synchronous=FULL")   # fsync on commit: survive power loss
    con.execute("PRAGMA busy_timeout=15000")
    return con


def _columns(con, table):
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def _ensure_migrations(con):
    """Upgrade existing tables in the caller's transaction, including skipped releases."""
    # CREATE TABLE IF NOT EXISTS leaves older layouts intact. Keep optional
    # metadata NULL for historical records that never had it.
    branch = "TEXT DEFAULT 'main'"
    additions = {
        "projects": {"process": "TEXT"},
        "objects": {"library": "TEXT"},
        "revisions": {"branch": branch, "note": "TEXT", "refs": "TEXT", "process": "TEXT"},
        "snapshots": {"branch": branch, "process": "TEXT"},
        "gates": {"require_json": "TEXT"},
    }
    for table, columns in additions.items():
        existing = _columns(con, table)
        for column, definition in columns.items():
            if column not in existing:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    # rebuild leases to key on (object, branch) once
    if "branch" not in _columns(con, "leases"):
        con.execute("ALTER TABLE leases RENAME TO leases_v04")
        con.execute("""CREATE TABLE leases(object_id TEXT, branch TEXT DEFAULT 'main', holder TEXT, ticket TEXT,
                        expires_at REAL, created_at REAL, PRIMARY KEY(object_id, branch))""")
        con.execute("INSERT INTO leases(object_id,branch,holder,ticket,expires_at,created_at) "
                    "SELECT object_id,'main',holder,ticket,expires_at,created_at FROM leases_v04")
        con.execute("DROP TABLE leases_v04")
    # backfill main branch heads from objects
    con.execute("""INSERT OR IGNORE INTO branch_heads(object_id, branch, rev, sha, updated_at)
                   SELECT id,'main',current_rev,current_sha,? FROM objects""", (time.time(),))


def init():
    os.makedirs(BLOBS, exist_ok=True)
    os.makedirs(WS, exist_ok=True)
    with closing(db()) as con, con:
        # executescript commits any pending transaction before running its SQL.
        con.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
        _ensure_migrations(con)
        ok = con.execute("PRAGMA quick_check").fetchone()[0]
        if ok != "ok":
            raise RuntimeError(f"designctl store integrity check failed: {ok}")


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


DEFAULT_BRANCH = "main"


def active_lease(con, obj_id, branch=DEFAULT_BRANCH):
    r = con.execute("SELECT * FROM leases WHERE object_id=? AND branch=?", (obj_id, branch)).fetchone()
    if not r:
        return None
    if r["expires_at"] < time.time():
        con.execute("DELETE FROM leases WHERE object_id=? AND branch=?", (obj_id, branch))
        con.commit()
        return None
    return r


def get_branch(con, project, name):
    return con.execute("SELECT * FROM branches WHERE project=? AND name=?", (project, name)).fetchone()


def require_branch(con, project, name):
    if name == DEFAULT_BRANCH:
        require(con.execute("SELECT 1 FROM projects WHERE name=?", (project,)).fetchone(), 404, "no project")
        return
    require(get_branch(con, project, name) is not None, 404, f"branch {name} not found")


LIBRARY_KINDS = ("circuit", "tb", "sim")


def get_library(con, project, name):
    return con.execute("SELECT * FROM libraries WHERE project=? AND name=?", (project, name)).fetchone()


def require_library(con, project, name):
    if not name:
        return None
    row = get_library(con, project, name)
    require(row is not None, 404, f"library {name} not found")
    return row


PROCESS_FIELDS = ("name", "version", "pdk", "models", "corners", "process_code", "pdk_id", "options", "notes")


def get_pdk(con, pdk_id=None, name=None, version=None):
    if pdk_id:
        return con.execute("SELECT * FROM pdks WHERE id=?", (pdk_id,)).fetchone()
    if name and version:
        return con.execute("SELECT * FROM pdks WHERE name=? AND version=?", (name, version)).fetchone()
    return None


def pdk_integrity(pdk):
    """Verify the registered PDK key files are unchanged. Read-only by design."""
    files = []
    try:
        files = json.loads(pdk["files"] or "[]")
    except json.JSONDecodeError:
        pass
    out = {"pdk": f"{pdk['name']}@{pdk['version']}", "ok": True, "checked": 0, "mismatched": []}
    for item in files:
        path = item.get("path") if isinstance(item, dict) else str(item)
        if not path:
            continue
        out["checked"] += 1
        want = item.get("sha256") if isinstance(item, dict) else None
        if not os.path.exists(path):
            out["ok"] = False
            out["mismatched"].append({"path": path, "reason": "missing", "expected": want})
            continue
        got = sha256_file(path)
        if want and got != want:
            out["ok"] = False
            out["mismatched"].append({"path": path, "reason": "sha256-changed", "expected": want, "actual": got})
    return out


def bind_process(con, project, raw, actor, require_version=True):
    """Validate and finalize a project process binding (PDK reference + variants)."""
    process = normalize_process(raw)
    require(process is not None, 400, "process required")
    if require_version:
        require(process.get("version"), 400, "process.version is required (PDK release)")
    pdk = None
    if process.get("pdk_id"):
        pdk = get_pdk(con, pdk_id=process["pdk_id"])
        require(pdk is not None, 404, "registered PDK not found")
        process["pdk_id"] = pdk["id"]
        process.setdefault("name", pdk["name"])
        process.setdefault("version", pdk["version"])
    elif process.get("name") and process.get("version"):
        pdk_row = get_pdk(con, name=process["name"], version=process["version"])
        if pdk_row:
            pdk = pdk_row
            process["pdk_id"] = pdk_row["id"]
    if pdk is not None:
        allowed = {}
        try:
            allowed = json.loads(pdk["options"] or "{}")
        except json.JSONDecodeError:
            allowed = {}
        chosen = process.get("options") or {}
        require(isinstance(chosen, dict), 400, "process.options must be an object")
        for key, values in allowed.items():
            if key not in chosen:
                continue
            require(chosen[key] in values, 400,
                    f"option {key}={chosen[key]!r} not in allowed {values}")
        process["options"] = chosen
        process["integrity"] = pdk_integrity(pdk)
        process["pdk_registered"] = True
    else:
        process["pdk_registered"] = False
    process["confirmed_by"] = actor
    process["confirmed_at"] = time.time()
    return process


def normalize_process(raw):
    """Validate/normalize a project process (PDK) binding."""
    if raw is None:
        return None
    require(isinstance(raw, dict), 400, "process must be an object")
    name = str(raw.get("name") or "").strip()
    require(name, 400, "process.name is required")
    out = {"name": name}
    for key in ("version", "pdk", "models", "notes", "pdk_id", "process_code"):
        val = raw.get(key)
        if val not in (None, ""):
            out[key] = str(val)
    options = raw.get("options")
    if options is not None:
        require(isinstance(options, dict), 400, "process.options must be an object")
        out["options"] = {str(k): v for k, v in options.items()}
    corners = raw.get("corners")
    if corners:
        require(isinstance(corners, list), 400, "process.corners must be a list")
        out["corners"] = [str(c) for c in corners]
    if out.get("models") and os.path.exists(out["models"]):
        out["models_sha256"] = sha256_file(out["models"])
    return out


def project_process(con, project):
    row = con.execute("SELECT process FROM projects WHERE name=?", (project,)).fetchone()
    if not row or not row["process"]:
        return None
    try:
        return json.loads(row["process"])
    except json.JSONDecodeError:
        return None


def branch_head(con, obj_id, branch):
    r = con.execute("SELECT rev, sha FROM branch_heads WHERE object_id=? AND branch=?", (obj_id, branch)).fetchone()
    if r:
        return r["rev"] or 0, r["sha"]
    if branch == DEFAULT_BRANCH:
        o = con.execute("SELECT current_rev, current_sha FROM objects WHERE id=?", (obj_id,)).fetchone()
        if o:
            return o["current_rev"] or 0, o["current_sha"]
    return 0, None


def set_branch_head(con, obj_id, branch, rev, sha):
    con.execute("INSERT INTO branch_heads(object_id,branch,rev,sha,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(object_id,branch) DO UPDATE SET rev=excluded.rev, sha=excluded.sha, "
                "updated_at=excluded.updated_at", (obj_id, branch, rev, sha, time.time()))


def sync_object_if_main(con, obj_id, branch, rev, sha):
    if branch == DEFAULT_BRANCH:
        con.execute("UPDATE objects SET current_rev=?, current_sha=?, updated_at=? WHERE id=?",
                    (rev, sha, time.time(), obj_id))


def branch_revision(con, obj, branch, sha, size, actor, ticket, message, parents_rev=None, note=None,
                    refs=None, process=None):
    rev, _ = branch_head(con, obj["id"], branch)
    new_rev = rev + 1
    con.execute("INSERT INTO revisions(id,object_id,rev,sha,size,actor,ticket,message,created_at,parents,branch,note,refs,process) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_id("rev"), obj["id"], new_rev, sha, size, actor, ticket, message, time.time(),
                 json.dumps([parents_rev if parents_rev is not None else rev]), branch, note,
                 json.dumps(refs, ensure_ascii=False) if refs else None,
                 json.dumps(process, ensure_ascii=False) if process else None))
    set_branch_head(con, obj["id"], branch, new_rev, sha)
    sync_object_if_main(con, obj["id"], branch, new_rev, sha)
    return new_rev


# ---------------- notifications ----------------

def notify_event(con, kind, project, ref, message, payload=None):
    """Record a notification and deliver it to DESIGNCTL_WEBHOOK when configured."""
    nid = new_id("ntf")
    status = "off"
    hook = os.environ.get("DESIGNCTL_WEBHOOK")
    body = {"kind": kind, "project": project, "ref": ref, "message": message,
            "payload": payload or {}, "created_at": time.time()}
    if hook:
        try:
            req = urllib.request.Request(hook, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                         headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=3) as r:
                status = str(r.status)
        except Exception as exc:
            status = "error: " + str(exc)[:120]
    con.execute("INSERT INTO notifications(id,created_at,kind,project,ref,message,payload,webhook_status) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (nid, time.time(), kind, project, ref, message,
                 json.dumps(payload or {}, ensure_ascii=False), status))
    return nid


def op_notifications(body):
    con = db()
    sql = "SELECT * FROM notifications"
    where, params = [], []
    if body.get("since"):
        where.append("created_at > ?")
        params.append(float(body["since"]))
    if body.get("project"):
        where.append("project = ?")
        params.append(body["project"])
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(int(body.get("limit") or 100))
    rows = con.execute(sql, params).fetchall()
    con.close()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["payload"] = json.loads(d.get("payload") or "{}")
        except json.JSONDecodeError:
            d["payload"] = {}
        out.append(d)
    return {"notifications": out}


# ---------------- gates ----------------

def check_process_requirements(con, project, process, actor, ticket):
    """Enforce the project's required process fields (version/code/options/corners)."""
    row = con.execute("SELECT require_json FROM gates WHERE project=?", (project,)).fetchone()
    if not row or not row["require_json"]:
        return None
    try:
        req = json.loads(row["require_json"])
    except json.JSONDecodeError:
        return None
    process = process or {}
    problems = []
    if req.get("version") and process.get("version") != req["version"]:
        problems.append(f"version {process.get('version')!r} != required {req['version']!r}")
    if req.get("process_code") and process.get("process_code") != req["process_code"]:
        problems.append(f"process_code {process.get('process_code')!r} != required {req['process_code']!r}")
    opts = req.get("options") or {}
    have = process.get("options") or {}
    for k, v in opts.items():
        if have.get(k) != v:
            problems.append(f"option {k}={have.get(k)!r} != required {v!r}")
    corners = req.get("corners_include") or []
    if corners:
        got = set(process.get("corners") or [])
        missing = [c for c in corners if c not in got]
        if missing:
            problems.append("missing corners: " + ",".join(missing))
    if problems:
        msg = "process check failed: " + "; ".join(problems)
        notify_event(con, "gate.process_fail", project, ticket, msg,
                     {"process": process.get("name"), "version": process.get("version"),
                      "problems": problems})
        con.commit()
        con.close()
        raise ApiError(409, msg)
    return {"pass": True, "checked": [k for k in ("version", "process_code", "options", "corners_include") if req.get(k)]}


def gate_config(con, project):
    row = con.execute("SELECT command, enabled, require_json FROM gates WHERE project=?", (project,)).fetchone()
    return row if row and (row["command"] or row["require_json"]) else None


def run_gate(con, project, actor, ticket, body, src):
    """Run the project gate command; return result dict or None when no gate applies."""
    if body.get("gate") is False:
        return None
    row = gate_config(con, project)
    if not row or not row["enabled"]:
        return None
    if not (row["command"] or "").strip():
        return None  # process-requirements only gate, nothing to execute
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
    if not result["pass"]:
        notify_event(con, "gate.fail", project, ticket, f"gate failed for {ticket}: {result.get('reason', '')}",
                     {"evidence_id": evid, "result": result})
    return result


def op_gate_set(body):
    project = body["project"]
    command = body.get("command") or ""
    enabled = 1 if body.get("enabled", True) else 0
    req = body.get("require") or {}
    require(isinstance(req, dict), 400, "require must be an object")
    if req.get("options") is not None:
        require(isinstance(req["options"], dict), 400, "require.options must be an object")
    if req.get("corners_include") is not None:
        require(isinstance(req["corners_include"], list), 400, "require.corners_include must be a list")
    con = db()
    require(con.execute("SELECT 1 FROM projects WHERE name=?", (project,)).fetchone(), 404, "no project")
    con.execute("INSERT INTO gates(project,command,enabled,require_json,updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(project) DO UPDATE SET command=excluded.command, enabled=excluded.enabled, "
                "require_json=excluded.require_json, updated_at=excluded.updated_at",
                (project, command, enabled, json.dumps(req, ensure_ascii=False) if req else None, time.time()))
    audit(con, body.get("actor") or "human", "gate.set", project,
          {"enabled": enabled, "require": req})
    con.close()
    return {"project": project, "command": command, "enabled": bool(enabled), "require": req}


def op_gate_get(body):
    con = db()
    row = con.execute("SELECT project,command,enabled,require_json,updated_at FROM gates WHERE project=?",
                      (body["project"],)).fetchone()
    con.close()
    if not row:
        return {"project": body["project"], "configured": False}
    req = {}
    try:
        req = json.loads(row["require_json"]) if row["require_json"] else {}
    except json.JSONDecodeError:
        req = {}
    return {"project": row["project"], "command": row["command"], "enabled": bool(row["enabled"]),
            "require": req, "updated_at": row["updated_at"], "configured": True}


# ---------------- backup / restore / verify ----------------

def store_counts(store=None):
    store = store or STORE
    con = sqlite3.connect(os.path.join(store, "design.db"))
    con.row_factory = sqlite3.Row
    out = {}
    for table in ("projects", "blocks", "objects", "revisions", "snapshots", "evidence", "signoffs", "gates", "branches"):
        try:
            out[table] = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        except sqlite3.OperationalError:
            out[table] = 0
    con.close()
    return out


def verify_store(store=None, check_blobs=True):
    """Integrity check + referenced blob check. Returns a report dict."""
    store = store or STORE
    db_path = os.path.join(store, "design.db")
    require(os.path.exists(db_path), 404, f"no store database at {db_path}")
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    report = {"store": store, "ok": True, "problems": []}
    rc = con.execute("PRAGMA integrity_check").fetchone()[0]
    if rc != "ok":
        report["ok"] = False
        report["problems"].append(f"integrity_check: {rc}")
    referenced = {}
    for row in con.execute("SELECT r.sha, o.kind FROM revisions r JOIN objects o ON o.id=r.object_id"):
        if not row["sha"]:
            continue
        referenced[row["sha"]] = row["kind"]
    con.close()
    blobs = os.path.join(store, "blobs")
    missing = 0
    bad = 0
    checked = 0
    if check_blobs:
        for sha, kind in referenced.items():
            path = os.path.join(blobs, sha[:2], sha)
            if not os.path.exists(path):
                missing += 1
                if len(report["problems"]) < 50:
                    report["problems"].append(f"missing blob {sha}")
                continue
            if checked < 2000:  # hash a bounded sample for big stores
                checked += 1
                if sha256_file(path) != sha:
                    bad += 1
                    if len(report["problems"]) < 50:
                        report["problems"].append(f"corrupt blob {sha}")
            if kind == "package":
                try:
                    for meta in package_load(sha).values():
                        p2 = os.path.join(blobs, meta["sha256"][:2], meta["sha256"])
                        if not os.path.exists(p2):
                            missing += 1
                except ApiError:
                    bad += 1
    report.update({"referenced_blobs": len(referenced), "hashed_sample": checked,
                   "missing_blobs": missing, "corrupt_blobs": bad, "counts": store_counts(store)})
    if missing or bad:
        report["ok"] = False
    return report


def backup_store(dest=None, store=None):
    """Consistent online backup: sqlite backup API + blobs copy + manifest + verification."""
    import shutil
    store = store or STORE
    dest = dest or os.path.join(HOME, "designctl-backups", time.strftime("%Y%m%d-%H%M%S"))
    require(not os.path.exists(os.path.join(dest, "design.db")), 409, f"backup already exists: {dest}")
    os.makedirs(os.path.join(dest, "blobs"), exist_ok=True)
    src = sqlite3.connect(os.path.join(store, "design.db"))
    dst = sqlite3.connect(os.path.join(dest, "design.db"))
    src.backup(dst)
    dst.close()
    src.close()
    blob_count = 0
    blob_bytes = 0
    for dp, _, fns in os.walk(os.path.join(store, "blobs")):
        for fn in fns:
            full = os.path.join(dp, fn)
            rel = os.path.relpath(full, os.path.join(store, "blobs"))
            out = os.path.join(dest, "blobs", rel)
            os.makedirs(os.path.dirname(out), exist_ok=True)
            shutil.copyfile(full, out)
            blob_count += 1
            blob_bytes += os.path.getsize(full)
    manifest = {"created_at": time.time(), "source_store": os.path.abspath(store),
                "db_sha256": sha256_file(os.path.join(dest, "design.db")),
                "counts": store_counts(dest), "blob_files": blob_count, "blob_bytes": blob_bytes,
                "designctl_version": "0.6"}
    with open(os.path.join(dest, "backup-manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    report = verify_store(dest)
    manifest["verify"] = report
    with open(os.path.join(dest, "backup-manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    require(report["ok"], 500, f"backup verification failed: {report['problems'][:5]}")
    return {"backup_dir": dest, "counts": manifest["counts"], "blob_files": blob_count,
            "blob_bytes": blob_bytes, "verified": True}


def restore_store(src, dest, force=False):
    """Restore a backup into a store directory (service must be stopped)."""
    import shutil
    require(os.path.isdir(src), 404, f"backup not found: {src}")
    require(os.path.exists(os.path.join(src, "design.db")), 404, "backup has no design.db")
    dest = os.path.abspath(dest)
    if os.path.exists(os.path.join(dest, "design.db")) and not force:
        raise ApiError(409, f"destination store already exists: {dest} (pass force=true to overwrite)")
    report = verify_store(src)
    require(report["ok"], 500, f"backup is corrupt: {report['problems'][:5]}")
    if force and os.path.isdir(dest):
        shutil.rmtree(dest)
    os.makedirs(os.path.join(dest, "blobs"), exist_ok=True)
    shutil.copyfile(os.path.join(src, "design.db"), os.path.join(dest, "design.db"))
    for dp, _, fns in os.walk(os.path.join(src, "blobs")):
        for fn in fns:
            full = os.path.join(dp, fn)
            rel = os.path.relpath(full, os.path.join(src, "blobs"))
            out = os.path.join(dest, "blobs", rel)
            os.makedirs(os.path.dirname(out), exist_ok=True)
            shutil.copyfile(full, out)
    if os.path.exists(os.path.join(src, "backup-manifest.json")):
        shutil.copyfile(os.path.join(src, "backup-manifest.json"),
                        os.path.join(dest, "backup-manifest.json"))
    after = verify_store(dest)
    require(after["ok"], 500, f"restore verification failed: {after['problems'][:5]}")
    return {"restored_to": dest, "counts": store_counts(dest), "verified": True}


def op_generations(body):
    project = body["project"]
    con = db()
    rows = con.execute("SELECT name,branch,created_at,actor,manifest FROM snapshots WHERE project=? ORDER BY created_at",
                       (project,)).fetchall()
    out = []
    for r in rows:
        try:
            n = len(json.loads(r["manifest"]))
        except (json.JSONDecodeError, TypeError):
            n = 0
        out.append({"snapshot": r["name"], "branch": r["branch"] or DEFAULT_BRANCH,
                    "created_at": r["created_at"], "actor": r["actor"], "objects": n})
    revs = con.execute("SELECT count(*) c, max(created_at) t FROM revisions r JOIN objects o ON o.id=r.object_id WHERE o.project=?",
                       (project,)).fetchone()
    con.close()
    return {"project": project, "generations": out, "revisions": revs["c"],
            "latest_change": revs["t"]}


def op_verify(body):
    return verify_store(body.get("store") or STORE)


# ---------------- read-only PDK registry ----------------

def op_pdk_register(body):
    name = (body.get("name") or "").strip()
    version = (body.get("version") or "").strip()
    require(re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name or ""), 400, "invalid PDK name")
    require(version, 400, "version required")
    root = body.get("root")
    require(root and os.path.isdir(root), 400, "root must be an existing PDK directory")
    files = body.get("files") or []
    require(isinstance(files, list), 400, "files must be a list")
    recorded = []
    for path in files:
        path = str(path)
        entry = {"path": path}
        if os.path.exists(path):
            entry["sha256"] = sha256_file(path)
        recorded.append(entry)
    options = body.get("options") or {}
    require(isinstance(options, dict), 400, "options must be an object of allowed values")
    for key, vals in options.items():
        require(isinstance(vals, list) and vals, 400, f"options[{key}] must be a non-empty list")
    con = db()
    require(get_pdk(con, name=name, version=version) is None, 409, "PDK already registered")
    pid = new_id("pdk")
    con.execute("INSERT INTO pdks(id,name,version,root,models,files,options,status,registered_at,registered_by,notes) "
                "VALUES(?,?,?,?,?,?,?,'active',?,?,?)",
                (pid, name, version, root, body.get("models"), json.dumps(recorded, ensure_ascii=False),
                 json.dumps(options, ensure_ascii=False), time.time(),
                 body.get("actor") or "human", body.get("notes") or ""))
    audit(con, body.get("actor") or "human", "pdk.register", f"{name}@{version}",
          {"root": root, "files": recorded, "options": options})
    con.close()
    return {"id": pid, "name": name, "version": version, "status": "active",
            "files": recorded, "options": options}


def op_pdk_list(body):
    con = db()
    sql = "SELECT * FROM pdks"
    params = []
    where = []
    if body.get("name"):
        where.append("name=?")
        params.append(body["name"])
    if body.get("version"):
        where.append("version=?")
        params.append(body["version"])
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY registered_at DESC"
    rows = con.execute(sql, params).fetchall()
    out = []
    for r in rows:
        out.append({"id": r["id"], "name": r["name"], "version": r["version"], "root": r["root"],
                    "status": r["status"], "registered_by": r["registered_by"],
                    "options": json.loads(r["options"] or "{}"),
                    "files": json.loads(r["files"] or "[]"),
                    "integrity": pdk_integrity(r)})
    con.close()
    return {"pdks": out}


def scan_pdk_tree(root, max_files=4000):
    """Best-effort scan of a PDK tree for metal layers and capacitor options.

    Heuristics only: results are candidates with file:line evidence, not authority.
    """
    require(root and os.path.isdir(root), 400, "root must be an existing PDK directory")
    routing, cut, caps = {}, {}, {}
    evidence = []
    scanned = 0
    patterns = (".lef", ".tlef", ".tf", ".tcl", ".scs", ".mdl", ".pm", ".map")
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")][:40]
        for fn in filenames:
            if scanned >= max_files:
                break
            low = fn.lower()
            if not low.endswith(patterns):
                continue
            full = os.path.join(dirpath, fn)
            try:
                if os.path.getsize(full) > 20 * 1024 * 1024:
                    continue
                with open(full, encoding="utf-8", errors="ignore") as f:
                    lines = f.readlines()
            except OSError:
                continue
            scanned += 1
            rel = os.path.relpath(full, root)
            if low.endswith((".lef", ".tlef")):
                last = None
                for i, line in enumerate(lines):
                    m = re.match(r"\s*LAYER\s+([A-Za-z][A-Za-z0-9_]*)\s*$", line)
                    if m:
                        last = m.group(1)
                        continue
                    if last and re.search(r"\bTYPE\s+(ROUTING|CUT)\b", line):
                        typ = "ROUTING" if "ROUTING" in line else "CUT"
                        bucket = routing if typ == "ROUTING" else cut
                        if last not in bucket:
                            bucket[last] = {"file": rel, "line": i + 1, "layer": last, "type": typ}
                            if len(evidence) < 60:
                                evidence.append({"file": rel, "line": i + 1, "text": line.strip()[:120]})
                        last = None
            else:
                for i, line in enumerate(lines):
                    for m in re.finditer(r"\b(subckt|section|model|cell)\s+([A-Za-z0-9_]*?(?:mim|mom|cap)[A-Za-z0-9_]*)\b",
                                         line, re.IGNORECASE):
                        name = m.group(2)
                        key = name.lower()
                        if key not in caps:
                            caps[key] = {"name": name, "file": rel, "line": i + 1}
                            if len(evidence) < 120:
                                evidence.append({"file": rel, "line": i + 1, "text": line.strip()[:120]})
    metals = sorted(routing.keys(), key=lambda x: (len(x), x))
    return {
        "root": os.path.abspath(root),
        "files_scanned": scanned,
        "routing_layers": metals,
        "routing_layer_count": len(metals),
        "cut_layers": sorted(cut.keys(), key=lambda x: (len(x), x)),
        "metal_stack_candidates": metals,
        "capacitor_candidates": sorted({v["name"] for v in caps.values()}),
        "evidence": evidence,
        "note": "heuristic scan: confirm version, metal stack and capacitor options with the PDK owner before use",
    }


def op_pdk_scan(body):
    return scan_pdk_tree(body.get("root"))


# ---------------- process (PDK) binding ----------------

def op_process_set(body):
    project = body["project"]
    actor = body.get("actor") or "human"
    con = db()
    require(con.execute("SELECT 1 FROM projects WHERE name=?", (project,)).fetchone(), 404, "no project")
    process = bind_process(con, project,
                           body.get("process") or {k: body.get(k) for k in PROCESS_FIELDS}, actor)
    con.execute("UPDATE projects SET process=? WHERE name=?",
                (json.dumps(process, ensure_ascii=False), project))
    audit(con, actor, "process.set", project, process)
    con.close()
    return {"project": project, "process": process}


def op_process_get(body):
    con = db()
    require(con.execute("SELECT 1 FROM projects WHERE name=?", (body["project"],)).fetchone(), 404, "no project")
    process = project_process(con, body["project"])
    con.close()
    return {"project": body["project"], "process": process}


# ---------------- libraries ----------------

def op_library_create(body):
    project = body["project"]
    name = (body.get("name") or "").strip()
    kind = body.get("kind") or ""
    actor = body.get("actor") or "agent"
    require(re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name or ""), 400, "invalid library name")
    require(kind in LIBRARY_KINDS, 400, f"kind must be one of {LIBRARY_KINDS}")
    con = db()
    require(con.execute("SELECT 1 FROM projects WHERE name=?", (project,)).fetchone(), 404, "no project")
    require(get_library(con, project, name) is None, 409, "library exists")
    con.execute("INSERT INTO libraries(id,project,name,kind,created_at,created_by,description) VALUES(?,?,?,?,?,?,?)",
                (new_id("lib"), project, name, kind, time.time(), actor, body.get("description") or ""))
    audit(con, actor, "library.create", f"{project}/{name}", {"kind": kind})
    con.close()
    return {"project": project, "library": name, "kind": kind}


def op_library_list(body):
    project = body["project"]
    con = db()
    require(con.execute("SELECT 1 FROM projects WHERE name=?", (project,)).fetchone(), 404, "no project")
    rows = con.execute("SELECT * FROM libraries WHERE project=? ORDER BY kind, name", (project,)).fetchall()
    out = []
    for r in rows:
        count = con.execute("SELECT count(*) FROM objects WHERE project=? AND library=?",
                            (project, r["name"])).fetchone()[0]
        out.append({"name": r["name"], "kind": r["kind"], "description": r["description"],
                    "objects": count, "created_at": r["created_at"]})
    con.close()
    return {"project": project, "libraries": out}


# ---------------- operations ----------------

def op_project_create(body):
    name = (body.get("name") or "").strip()
    require(name and re.fullmatch(r"[A-Za-z0-9._-]+", name), 400, "invalid project name")
    con = db()
    if con.execute("SELECT 1 FROM projects WHERE name=?", (name,)).fetchone():
        con.close()
        raise ApiError(409, "project exists")
    pid = new_id("prj")
    process = bind_process(con, name, body.get("process"), body.get("actor") or "human",
                           require_version=False) if body.get("process") else None
    con.execute("INSERT INTO projects(id,name,created_at,meta,process) VALUES(?,?,?,?,?)",
                (pid, name, time.time(), json.dumps(body.get("meta") or {}, ensure_ascii=False),
                 json.dumps(process, ensure_ascii=False) if process else None))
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


def _lease_acquire(con, obj, actor, ticket, ttl, branch=DEFAULT_BRANCH):
    lease = active_lease(con, obj["id"], branch)
    if lease and not (lease["holder"] == actor and lease["ticket"] == ticket):
        return None, f"object locked by {lease['holder']} ticket={lease['ticket']} on {branch}"
    if lease:
        con.execute("UPDATE leases SET expires_at=? WHERE object_id=? AND branch=?",
                    (time.time() + ttl, obj["id"], branch))
    else:
        con.execute("INSERT INTO leases(object_id,branch,holder,ticket,expires_at,created_at) "
                    "VALUES(?,?,?,?,?,?)", (obj["id"], branch, actor, ticket, time.time() + ttl, time.time()))
    return lease, None


def _checkout_one(con, project, path, actor, ticket, ttl, create, kind, mode, rev, force=False,
                  branch=DEFAULT_BRANCH, library=None):
    """Materialize an object (current or a given revision) into the ticket workspace.

    mode=write acquires a lease; mode=read never locks. Returns a result dict.
    """
    require_branch(con, project, branch)
    obj = get_object(con, project, path)
    if obj is None:
        if mode == "read" or not create:
            raise ApiError(404, "object not found (use create=true)")
        kind = kind or "file"
        require(kind in ("file", "package"), 400, "kind must be file or package")
        require_library(con, project, library)
        oid = new_id("obj")
        con.execute("INSERT INTO objects(id,project,block,path,kind,current_rev,current_sha,updated_at,library) "
                    "VALUES(?,?,?,?,?,0,NULL,?,?)", (oid, project, None, path, kind, time.time(), library or None))
        set_branch_head(con, oid, DEFAULT_BRANCH, 0, None)
        if branch != DEFAULT_BRANCH:
            set_branch_head(con, oid, branch, 0, None)
        con.commit()
        obj = get_object(con, project, path)
    workdir = os.path.join(WS, ticket)
    wpath = os.path.join(workdir, path)
    os.makedirs(os.path.dirname(wpath) or workdir, exist_ok=True)
    target_rev, target_sha = branch_head(con, obj["id"], branch)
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
        _, err = _lease_acquire(con, obj, actor, ticket, ttl, branch)
        if err:
            raise ApiError(409, err)
        lease_result = round(time.time() + ttl, 1)
    audit(con, actor, "checkout", f"{project}:{path}",
          {"ticket": ticket, "ttl": ttl, "mode": mode, "rev": target_rev, "branch": branch})
    return {"object": path, "branch": branch, "library": obj["library"] or None, "rev": target_rev,
            "checked_out_rev": target_rev, "current_rev": target_rev, "sha256": target_sha, "kind": obj["kind"],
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
    branch = body.get("branch") or DEFAULT_BRANCH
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
                                  bool(item.get("force", body.get("force"))),
                                  item.get("branch", branch), body.get("library"))
                results.append(r)
                if mode == "write":
                    obj = get_object(con, project, item["path"])
                    acquired.append((obj["id"], item.get("branch", branch)))
        except ApiError:
            # all-or-nothing for write batches: release leases acquired in this request
            for oid, br in acquired:
                con.execute("DELETE FROM leases WHERE object_id=? AND branch=?", (oid, br))
            con.commit()
            con.close()
            raise
        con.commit()
        con.close()
        return {"objects": results, "mode": mode, "ticket": ticket, "branch": branch}
    wait = int(body.get("wait_seconds") or 0)
    deadline = time.time() + wait
    while True:
        try:
            r = _checkout_one(con, project, body["path"], actor, ticket, ttl, bool(body.get("create")),
                              body.get("kind"), mode, rev, bool(body.get("force")), branch,
                              body.get("library"))
            break
        except ApiError as e:
            if e.code == 409 and time.time() < deadline:
                con.rollback()
                time.sleep(1)
                continue
            con.close()
            raise
    con.commit()
    con.close()
    return r


def op_checkin(body):
    project = body["project"]
    path = body["path"]
    actor = body.get("actor") or "agent"
    ticket = body.get("ticket") or "adhoc"
    message = body.get("message") or ""
    note = body.get("note")
    if note is not None:
        require(isinstance(note, str) and len(note) <= 64 * 1024, 400, "note must be a string <= 64 KiB")
    refs = body.get("refs")
    if refs is not None:
        require(isinstance(refs, list) and len(refs) <= 100, 400, "refs must be a list of <= 100 entries")
        for ref in refs:
            require(isinstance(ref, dict) and ref.get("path") and ref.get("rev") is not None,
                    400, "refs entries need path and rev")
    src = body.get("workspace_file") or os.path.join(WS, ticket, path)
    force = bool(body.get("force"))
    branch = body.get("branch") or DEFAULT_BRANCH
    con = db()
    require_branch(con, project, branch)
    obj = get_object(con, project, path)
    require(obj is not None, 404, "object not found")
    lease = active_lease(con, obj["id"], branch)
    require(lease is not None, 409, "no active lease (checkout first)")
    require(lease["holder"] == actor and lease["ticket"] == ticket, 409, "lease held by someone else")
    process = (normalize_process(body.get("process")) if body.get("process") is not None
               else project_process(con, project))
    if process and process.get("pdk_id"):
        pdk_row = get_pdk(con, pdk_id=process["pdk_id"])
        if pdk_row is not None:
            live = pdk_integrity(pdk_row)
            process["integrity"] = live
            if not live["ok"] and not bool(body.get("force_pdk")):
                con.close()
                raise ApiError(409, "PDK files changed since confirmation: " +
                               ", ".join(m["path"] + " (" + m["reason"] + ")" for m in live["mismatched"][:5]) +
                               "; re-confirm with process set (or pass force_pdk=true with a documented note)")
    head_rev, head_sha = branch_head(con, obj["id"], branch)
    base = body.get("base_rev")
    if not force and base is not None and int(base) != head_rev:
        con.close()
        raise ApiError(409, f"conflict: {branch} rev is {head_rev}, expected {base}")
    require(os.path.exists(src), 400, f"workspace file missing: {src}")
    check_process_requirements(con, project, process, actor, ticket)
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
    if sha == head_sha:
        con.execute("DELETE FROM leases WHERE object_id=? AND branch=?", (obj["id"], branch))
        audit(con, actor, "checkin.noop", f"{project}:{path}@{branch}",
              {"rev": head_rev, "ticket": ticket, "branch": branch})
        con.close()
        return {"object": path, "branch": branch, "rev": head_rev, "sha256": sha,
                "kind": obj["kind"], "unchanged": True, "members": members}
    if refs:
        for ref in refs:
            robj = get_object(con, project, ref["path"])
            require(robj is not None, 404, f"ref object not found: {ref['path']}")
            rrow = con.execute("SELECT 1 FROM revisions WHERE object_id=? AND rev=?",
                               (robj["id"], int(ref["rev"]))).fetchone()
            require(rrow is not None, 404, f"ref revision not found: {ref['path']} r{ref['rev']}")
        refs = [{"path": r["path"], "rev": int(r["rev"]), **( {"branch": r["branch"]} if r.get("branch") else {} )}
                for r in refs]
    rev = branch_revision(con, obj, branch, sha, size, actor, ticket, message, head_rev, note, refs, process)
    if gate and gate.get("_evidence_id"):
        con.execute("UPDATE evidence SET created_at=? WHERE id=?", (time.time(), gate["_evidence_id"]))
    con.execute("DELETE FROM leases WHERE object_id=? AND branch=?", (obj["id"], branch))
    detail = {"rev": rev, "sha": sha, "ticket": ticket, "message": message, "branch": branch,
              "note_chars": len(note) if note else 0,
              "process": (process or {}).get("name")}
    if members is not None:
        detail["package_members"] = members
    if gate is not None:
        detail["gate"] = gate.get("pass")
    audit(con, actor, "checkin", f"{project}:{path}@{branch}", detail)
    con.close()
    out = {"object": path, "branch": branch, "library": obj["library"] or None, "rev": rev,
           "sha256": sha, "size": size, "kind": obj["kind"]}
    if refs:
        out["refs"] = refs
    if process:
        out["process"] = process
    if members is not None:
        out["members"] = members
    if gate is not None:
        out["gate"] = {k: v for k, v in gate.items() if not k.startswith("_")}
    return out


def op_lease_release(body):
    project = body["project"]
    path = body["path"]
    actor = body.get("actor") or "agent"
    branch = body.get("branch") or DEFAULT_BRANCH
    con = db()
    obj = get_object(con, project, path)
    require(obj is not None, 404, "object not found")
    lease = active_lease(con, obj["id"], branch)
    if lease and lease["holder"] != actor and not body.get("force"):
        con.close()
        raise ApiError(409, f"lease held by {lease['holder']}")
    con.execute("DELETE FROM leases WHERE object_id=? AND branch=?", (obj["id"], branch))
    audit(con, actor, "lease.release", f"{project}:{path}@{branch}", {"branch": branch})
    con.close()
    return {"released": True, "branch": branch}


def op_manifest(body):
    project = body["project"]
    snapshot = body.get("snapshot")
    branch = body.get("branch") or DEFAULT_BRANCH
    con = db()
    if snapshot:
        s = con.execute("SELECT * FROM snapshots WHERE project=? AND name=?", (project, snapshot)).fetchone()
        con.close()
        require(s is not None, 404, "snapshot not found")
        process = None
        try:
            process = json.loads(s["process"]) if s["process"] else None
        except json.JSONDecodeError:
            process = None
        return {"project": project, "snapshot": snapshot, "branch": s["branch"] or DEFAULT_BRANCH,
                "process": process, "manifest": json.loads(s["manifest"])}
    require_branch(con, project, branch)
    library = body.get("library")
    rows = con.execute("""SELECT o.path, h.rev, h.sha, o.kind, o.library FROM branch_heads h
                          JOIN objects o ON o.id=h.object_id
                          WHERE o.project=? AND h.branch=? ORDER BY o.path""", (project, branch)).fetchall()
    out = {}
    for r in rows:
        if library and (r["library"] or None) != library:
            continue
        entry = {"rev": r["rev"] or 0, "sha256": r["sha"], "kind": r["kind"], "library": r["library"] or None}
        if body.get("expand") and r["kind"] == "package" and r["sha"]:
            entry["members"] = package_load(r["sha"])
        out[r["path"]] = entry
    process = project_process(con, project)
    con.close()
    return {"project": project, "branch": branch, "process": process, "manifest": out}


def op_snapshot(body):
    project = body["project"]
    name = body["name"]
    actor = body.get("actor") or "agent"
    branch = body.get("branch") or DEFAULT_BRANCH
    con = db()
    require_branch(con, project, branch)
    process = project_process(con, project)
    rows = con.execute("""SELECT o.path, h.rev, h.sha, o.kind, o.library FROM branch_heads h
                          JOIN objects o ON o.id=h.object_id
                          WHERE o.project=? AND h.branch=? ORDER BY o.path""", (project, branch)).fetchall()
    rows = [r for r in rows if (r["rev"] or 0) > 0 or r["sha"]]
    require(rows, 409, f"branch {branch} has no committed objects")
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
    manifest = {r["path"]: {"rev": r["rev"], "sha256": r["sha"], "kind": r["kind"],
                            "library": r["library"] or None} for r in rows}
    leases = con.execute("""SELECT l.ticket,o.path FROM leases l JOIN objects o ON o.id=l.object_id
                            WHERE o.project=? AND l.branch=?""", (project, branch)).fetchall()
    sid = new_id("snap")
    con.execute("INSERT INTO snapshots(id,project,name,manifest,actor,created_at,branch,process) VALUES(?,?,?,?,?,?,?,?)",
                (sid, project, name, json.dumps(manifest, ensure_ascii=False), actor, time.time(), branch,
                 json.dumps(process, ensure_ascii=False) if process else None))
    audit(con, actor, "snapshot.create", f"{project}/{name}@{branch}",
          {"objects": len(manifest), "uncommitted_leases": len(leases), "branch": branch})
    con.close()
    return {"snapshot": name, "id": sid, "branch": branch, "objects": len(manifest),
            "process": process, "uncommitted_leases": [dict(l) for l in leases]}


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
    include_notes = bool(body.get("notes"))
    cols = "rev,sha,size,actor,ticket,message,created_at,COALESCE(branch,'main') branch" + (
        ",note,refs,process" if include_notes else "")
    rows = con.execute(f"SELECT {cols} FROM revisions WHERE object_id=? ORDER BY rev", (obj["id"],)).fetchall()
    branch = body.get("branch")
    head = branch_head(con, obj["id"], branch) if branch else (obj["current_rev"], obj["current_sha"])
    con.close()
    return {"object": path, "branch": branch or DEFAULT_BRANCH, "current_rev": head[0],
            "revisions": [dict(r) for r in rows]}


def op_note(body):
    project = body["project"]
    path = body["path"]
    rev = int(body["rev"])
    con = db()
    obj = get_object(con, project, path)
    require(obj is not None, 404, "object not found")
    row = con.execute("SELECT rev,sha,size,actor,ticket,message,created_at,COALESCE(branch,'main') branch,note,refs,process "
                      "FROM revisions WHERE object_id=? AND rev=?", (obj["id"], rev)).fetchone()
    con.close()
    require(row is not None, 404, f"revision {rev} not found")
    out = dict(row)
    out["note"] = row["note"] or ""
    out["refs"] = json.loads(row["refs"]) if row["refs"] else []
    try:
        out["process"] = json.loads(row["process"]) if row["process"] else None
    except json.JSONDecodeError:
        out["process"] = None
    return {"object": path, **out}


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
    branch = body.get("branch")
    q = """SELECT r.rev,r.sha,r.actor,r.ticket,r.message,r.created_at,o.path,
           COALESCE(r.branch,'main') branch
           FROM revisions r JOIN objects o ON o.id=r.object_id WHERE o.project=?"""
    args = [project]
    if branch:
        q += " AND COALESCE(r.branch,'main')=?"
        args.append(branch)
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
    decision = body.get("decision") or "approved"
    notify_event(con, "signoff." + str(decision), body.get("project"), body.get("snapshot"),
                 f"signoff {decision} on {body.get('project')}/{body.get('snapshot')}",
                 {"actor": body.get("actor"), "note": body.get("note")})
    con.commit()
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
    branches = con.execute("SELECT name,base_branch,status FROM branches WHERE project=? ORDER BY created_at", (project,)).fetchall()
    libs = con.execute("SELECT name,kind FROM libraries WHERE project=? ORDER BY kind,name", (project,)).fetchall()
    process = project_process(con, project)
    con.close()
    return {"project": project, "objects": [dict(o) for o in objs], "active_leases": [dict(l) for l in leases],
            "recent_snapshots": [dict(s) for s in snaps], "recent_evidence": [dict(e) for e in ev],
            "branches": [dict(b) for b in branches] + [{"name": DEFAULT_BRANCH, "base_branch": None, "status": "active"}],
            "libraries": [dict(x) for x in libs],
            "process": process,
            "hint": "acquire lease before editing (per branch); checkin with base_rev; attach evidence; snapshot at milestones; merge branches with /merge"}


def op_lease_renew(body):
    project = body["project"]
    path = body["path"]
    actor = body.get("actor") or "agent"
    ticket = body.get("ticket") or "adhoc"
    ttl = int(body.get("ttl") or 900)
    branch = body.get("branch") or DEFAULT_BRANCH
    con = db()
    obj = get_object(con, project, path)
    require(obj is not None, 404, "object not found")
    lease = active_lease(con, obj["id"], branch)
    require(lease is not None, 409, "no active lease")
    require(lease["holder"] == actor and lease["ticket"] == ticket, 409, "lease held by someone else")
    con.execute("UPDATE leases SET expires_at=? WHERE object_id=? AND branch=?",
                (time.time() + ttl, obj["id"], branch))
    audit(con, actor, "lease.renew", f"{project}:{path}@{branch}", {"ttl": ttl, "branch": branch})
    con.close()
    return {"object": path, "branch": branch, "lease_expires_at": round(time.time() + ttl, 1)}


def op_status(body):
    con = db()
    counts = {}
    for table in ("projects", "blocks", "objects", "revisions", "snapshots", "evidence", "signoffs", "gates", "branches"):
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
    note = body.get("note")
    if note is not None:
        require(isinstance(note, str) and len(note) <= 64 * 1024, 400, "note must be a string <= 64 KiB")
    branch = body.get("branch") or DEFAULT_BRANCH
    con = db()
    require_branch(con, project, branch)
    obj = get_object(con, project, path)
    require(obj is not None, 404, "object not found")
    lease = active_lease(con, obj["id"], branch)
    require(lease is not None, 409, "no active lease (checkout first)")
    require(lease["holder"] == actor and lease["ticket"] == ticket, 409, "lease held by someone else")
    row = con.execute("SELECT rev,sha,size,COALESCE(branch,'main') b FROM revisions "
                      "WHERE object_id=? AND rev=?", (obj["id"], target)).fetchone()
    require(row is not None, 404, f"revision {target} not found")
    head_rev, _ = branch_head(con, obj["id"], branch)
    new_rev = branch_revision(con, obj, branch, row["sha"], row["size"], actor, ticket, message, head_rev, note)
    con.execute("DELETE FROM leases WHERE object_id=? AND branch=?", (obj["id"], branch))
    audit(con, actor, "revert", f"{project}:{path}@{branch}",
          {"from_rev": head_rev, "to_rev": target, "to_branch": row["b"], "new_rev": new_rev,
           "ticket": ticket, "branch": branch})
    con.close()
    return {"object": path, "branch": branch, "rev": new_rev, "reverted_from": target,
            "sha256": row["sha"], "kind": obj["kind"]}


def op_rollback(body):
    project = body["project"]
    snapshot = body["name"]
    mode = body.get("mode") or "commit"
    actor = body.get("actor") or "agent"
    ticket = body.get("ticket") or "adhoc"
    note = body.get("note")
    if note is not None:
        require(isinstance(note, str) and len(note) <= 64 * 1024, 400, "note must be a string <= 64 KiB")
    require(mode in ("commit", "checkout"), 400, "mode must be commit or checkout")
    if mode == "checkout":
        r = op_restore({"project": project, "name": snapshot, "dest": body.get("dest")})
        return {**r, "mode": "checkout"}
    con = db()
    s = con.execute("SELECT manifest, branch FROM snapshots WHERE project=? AND name=?", (project, snapshot)).fetchone()
    require(s is not None, 404, "snapshot not found")
    manifest = json.loads(s["manifest"])
    branch = body.get("branch") or s["branch"] or DEFAULT_BRANCH
    require_branch(con, project, branch)
    active = con.execute("""SELECT count(*) FROM leases l JOIN objects o ON o.id=l.object_id
                            WHERE o.project=? AND l.branch=?""", (project, branch)).fetchone()[0]
    require(active == 0 or body.get("force"), 409, f"{active} active lease(s); release them or pass force=true")
    changed, skipped, missing = [], [], []
    for path, meta in sorted(manifest.items()):
        obj = get_object(con, project, path)
        if obj is None:
            missing.append(path)
            continue
        head_rev, head_sha = branch_head(con, obj["id"], branch)
        if head_sha == meta.get("sha256"):
            skipped.append(path)
            continue
        row = con.execute("SELECT size FROM revisions WHERE object_id=? AND rev=?", (obj["id"], meta.get("rev"))).fetchone()
        size = row["size"] if row else 0
        new_rev = branch_revision(con, obj, branch, meta.get("sha256"), size, actor, ticket,
                                  f"rollback to snapshot {snapshot}", head_rev, note)
        changed.append({"path": path, "rev": new_rev, "sha256": meta.get("sha256")})
    audit(con, actor, "rollback", f"{project}/{snapshot}@{branch}",
          {"mode": "commit", "branch": branch, "changed": len(changed), "skipped": len(skipped), "missing": len(missing)})
    con.close()
    return {"project": project, "snapshot": snapshot, "branch": branch, "mode": "commit",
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


def op_branch_create(body):
    project = body["project"]
    name = (body.get("name") or "").strip()
    base = body.get("from") or DEFAULT_BRANCH
    actor = body.get("actor") or "agent"
    require(re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name or ""), 400, "invalid branch name")
    require(name != DEFAULT_BRANCH, 409, "branch name reserved")
    con = db()
    require(con.execute("SELECT 1 FROM projects WHERE name=?", (project,)).fetchone(), 404, "no project")
    require(get_branch(con, project, name) is None, 409, "branch exists")
    require_branch(con, project, base)
    con.execute("INSERT INTO branches(id,project,name,base_branch,created_at,created_by,status,description) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (new_id("br"), project, name, base, time.time(), actor, "active",
                 body.get("description") or ""))
    con.execute("""INSERT INTO branch_heads(object_id,branch,rev,sha,updated_at)
                   SELECT object_id,?,rev,sha,? FROM branch_heads WHERE branch=?""",
                (name, time.time(), base))
    con.execute("""INSERT INTO branch_bases(object_id,branch,rev,sha)
                   SELECT object_id,?,COALESCE(rev,0),sha FROM branch_heads WHERE branch=?""",
                (name, base))
    count = con.execute("SELECT count(*) FROM branch_heads WHERE branch=?", (name,)).fetchone()[0]
    audit(con, actor, "branch.create", f"{project}/{name}", {"from": base, "objects": count})
    con.close()
    return {"branch": name, "project": project, "from": base, "objects": count}


def op_branch_list(body):
    project = body["project"]
    con = db()
    require(con.execute("SELECT 1 FROM projects WHERE name=?", (project,)).fetchone(), 404, "no project")
    rows = con.execute("SELECT * FROM branches WHERE project=? ORDER BY created_at", (project,)).fetchall()
    out = []
    for r in rows:
        committed = con.execute("""SELECT count(*) FROM branch_heads h JOIN objects o ON o.id=h.object_id
                                   WHERE o.project=? AND h.branch=? AND COALESCE(h.rev,0)>0""",
                                (project, r["name"])).fetchone()[0]
        out.append({"name": r["name"], "base_branch": r["base_branch"], "status": r["status"],
                    "created_at": r["created_at"], "created_by": r["created_by"],
                    "committed_objects": committed, "description": r["description"]})
    con.close()
    return {"project": project, "branches": out}


def op_branch_close(body):
    project = body["project"]
    name = body["name"]
    status = body.get("status") or "closed"
    require(status in ("merged", "closed"), 400, "status must be merged or closed")
    require(name != DEFAULT_BRANCH, 409, "cannot close main")
    con = db()
    br = get_branch(con, project, name)
    require(br is not None, 404, "branch not found")
    con.execute("UPDATE branches SET status=? WHERE project=? AND name=?", (status, project, name))
    audit(con, body.get("actor") or "agent", "branch.close", f"{project}/{name}", {"status": status})
    con.close()
    return {"branch": name, "status": status}


def _merge_plan(con, project, source, target, strategy=None):
    """Compute a merge plan without writing anything."""
    objs = con.execute("SELECT * FROM objects WHERE project=? ORDER BY path", (project,)).fetchall()
    plans, skipped, conflicts = [], [], []
    for obj in objs:
        s_rev, s_sha = branch_head(con, obj["id"], source)
        if not s_rev or not s_sha:
            continue
        base = con.execute("SELECT rev,sha FROM branch_bases WHERE object_id=? AND branch=?",
                           (obj["id"], source)).fetchone()
        base_sha = base["sha"] if base else None
        t_rev, t_sha = branch_head(con, obj["id"], target)
        if s_sha == base_sha:
            skipped.append(obj["path"])
            continue
        if t_sha == base_sha:
            plans.append(("fast-forward", obj, s_sha, s_rev))
        elif strategy == "source":
            plans.append(("source-wins", obj, s_sha, s_rev))
        else:
            conflicts.append({"path": obj["path"], "base_sha": base_sha,
                              "source_sha": s_sha, "target_sha": t_sha,
                              "source_rev": s_rev, "target_rev": t_rev})
    return plans, skipped, conflicts


def _text_of_sha(sha, limit=4000):
    if not sha:
        return ""
    path = blob_get(sha)
    if not os.path.exists(path):
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()[:limit]
    except (UnicodeDecodeError, OSError):
        return ""


def _conflict_detail(con, project, conflict, base_sha):
    obj = get_object(con, project, conflict["path"])
    if obj is None:
        return conflict
    def text(sha):
        if not sha:
            return ""
        try:
            members = package_load(sha)
            return "\n".join(f"{k}: {v['sha256'][:12]}" for k, v in list(members.items())[:50])
        except (ApiError, KeyError, ValueError, OSError):
            pass
        return _text_of_sha(sha)
    base = text(conflict["base_sha"])
    src = text(conflict["source_sha"])
    tgt = text(conflict["target_sha"])
    import difflib as _d
    detail = dict(conflict)
    detail["diff_source_vs_base"] = "\n".join(
        _d.unified_diff(base.splitlines(), src.splitlines(), "base", "source", lineterm=""))[:6000]
    detail["diff_target_vs_base"] = "\n".join(
        _d.unified_diff(base.splitlines(), tgt.splitlines(), "base", "target", lineterm=""))[:6000]
    detail["kind"] = obj["kind"]
    return detail


def op_merge_preview(body):
    project = body["project"]
    source = body.get("source") or body.get("branch")
    target = body.get("target") or DEFAULT_BRANCH
    strategy = body.get("strategy")
    require(source, 400, "source branch required")
    require(source != target, 409, "source and target are the same branch")
    require(strategy in (None, "source"), 400, "strategy must be 'source' or omitted")
    con = db()
    require_branch(con, project, source)
    require_branch(con, project, target)
    require(con.execute("SELECT 1 FROM branches WHERE project=? AND name=?", (project, source)).fetchone(),
            404, "source must be a non-main branch")
    plans, skipped, conflicts = _merge_plan(con, project, source, target, strategy)
    details = [_conflict_detail(con, project, c, c.get("base_sha")) for c in conflicts]
    con.close()
    return {"project": project, "source": source, "target": target, "strategy": strategy,
            "fast_forward": [p[1]["path"] for p in plans if p[0] == "fast-forward"],
            "source_wins": [p[1]["path"] for p in plans if p[0] == "source-wins"],
            "skipped": skipped, "conflicts": details,
            "writable": not details}


def op_merge(body):
    project = body["project"]
    source = body.get("source") or body.get("branch")
    target = body.get("target") or DEFAULT_BRANCH
    actor = body.get("actor") or "agent"
    ticket = body.get("ticket") or "adhoc"
    message = body.get("message") or ""
    note = body.get("note")
    if note is not None:
        require(isinstance(note, str) and len(note) <= 64 * 1024, 400, "note must be a string <= 64 KiB")
    strategy = body.get("strategy")
    require(source, 400, "source branch required")
    require(source != target, 409, "source and target are the same branch")
    require(strategy in (None, "source"), 400, "strategy must be 'source' or omitted")
    con = db()
    require_branch(con, project, source)
    require_branch(con, project, target)
    require(con.execute("SELECT 1 FROM branches WHERE project=? AND name=?", (project, source)).fetchone(),
            404, "source must be a non-main branch")
    plans, skipped, conflicts = _merge_plan(con, project, source, target, strategy)
    if conflicts:
        paths = [c["path"] for c in conflicts]
        notify_event(con, "merge.conflict", project, f"{source}->{target}",
                     "merge conflicts: " + ", ".join(paths),
                     {"paths": paths, "source": source, "target": target})
        con.commit()
        con.close()
        raise ApiError(409, "merge conflicts: " + ", ".join(paths) +
                       " (run merge/preview for 3-way diffs, or pass strategy=source to take source content)")
    merged = []
    for kind, obj, sha, s_rev in plans:
        size_row = con.execute("SELECT size FROM revisions WHERE object_id=? AND rev=?",
                               (obj["id"], s_rev)).fetchone()
        size = size_row["size"] if size_row else 0
        head_rev, _ = branch_head(con, obj["id"], target)
        new_rev = branch_revision(con, obj, target, sha, size, actor, ticket,
                                  f"merge {source}->{target}: {message}".strip(), head_rev, note)
        merged.append({"path": obj["path"], "rev": new_rev, "sha256": sha, "mode": kind})
    audit(con, actor, "merge", f"{project}:{source}->{target}",
          {"merged": len(merged), "skipped": len(skipped), "conflicts": 0, "strategy": strategy})
    con.close()
    return {"project": project, "source": source, "target": target,
            "merged": merged, "skipped": skipped, "conflicts": []}


def op_lease_takeover(body):
    project = body["project"]
    path = body["path"]
    actor = body.get("actor") or "agent"
    ticket = body.get("ticket") or "adhoc"
    branch = body.get("branch") or DEFAULT_BRANCH
    reason = body.get("reason") or ""
    ttl = int(body.get("ttl") or 900)
    con = db()
    obj = get_object(con, project, path)
    require(obj is not None, 404, "object not found")
    require_branch(con, project, branch)
    old = active_lease(con, obj["id"], branch)
    if old:
        con.execute("DELETE FROM leases WHERE object_id=? AND branch=?", (obj["id"], branch))
    con.execute("INSERT INTO leases(object_id,branch,holder,ticket,expires_at,created_at) "
                "VALUES(?,?,?,?,?,?)", (obj["id"], branch, actor, ticket, time.time() + ttl, time.time()))
    audit(con, actor, "lease.takeover", f"{project}:{path}@{branch}",
          {"from_holder": old["holder"] if old else None,
           "from_ticket": old["ticket"] if old else None, "reason": reason})
    con.close()
    return {"object": path, "branch": branch, "holder": actor, "ticket": ticket,
            "lease_expires_at": round(time.time() + ttl, 1),
            "taken_from": {"holder": old["holder"], "ticket": old["ticket"]} if old else None}


ROUTES = {
    ("POST", "/project"): op_project_create,
    ("POST", "/pdk"): op_pdk_register,
    ("POST", "/pdk/scan"): op_pdk_scan,
    ("GET", "/pdks"): op_pdk_list,
    ("POST", "/process"): op_process_set,
    ("GET", "/process"): op_process_get,
    ("POST", "/library"): op_library_create,
    ("GET", "/libraries"): op_library_list,
    ("POST", "/block"): op_block_create,
    ("POST", "/checkout"): op_checkout,
    ("POST", "/checkin"): op_checkin,
    ("POST", "/lease/release"): op_lease_release,
    ("POST", "/manifest"): op_manifest,
    ("POST", "/snapshot"): op_snapshot,
    ("POST", "/restore"): op_restore,
    ("POST", "/history"): op_history,
    ("POST", "/diff"): op_diff,
    ("POST", "/note"): op_note,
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
    ("POST", "/branch"): op_branch_create,
    ("GET", "/branches"): op_branch_list,
    ("POST", "/branch/close"): op_branch_close,
    ("POST", "/merge"): op_merge,
    ("POST", "/merge/preview"): op_merge_preview,
    ("POST", "/lease/takeover"): op_lease_takeover,
    ("GET", "/generations"): op_generations,
    ("GET", "/verify"): op_verify,
}

GET_MAP = {
    "/audit": op_audit_list,
    "/gate": op_gate_get,
    "/status": op_status,
    "/note": op_note,
    "/leases": op_leases,
    "/branches": op_branch_list,
    "/libraries": op_library_list,
    "/process": op_process_get,
    "/notifications": op_notifications,
    "/pdks": op_pdk_list,
    "/generations": op_generations,
    "/verify": op_verify,
    "/manifest": op_manifest,
    "/history": op_history,
    "/diff": op_diff,
    "/changes": op_changes,
    "/context": op_context,
}


class Handler(BaseHTTPRequestHandler):
    server_version = "designctl/0.12"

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
        self._roles = roles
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
        # read-mode checkout is allowed for every role; write-mode needs writer/admin
        if u.path == "/checkout" and str(body.get("mode") or "write") != "read":
            if not ((self._roles or set()) & {"admin", "writer"}):
                return self._send(403, {"ok": False, "error": "role required: write checkout needs writer or admin"})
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
            rows = con.execute("""SELECT r.rev,r.sha,r.actor,r.ticket,r.message,r.note,
                                  datetime(r.created_at,'unixepoch','localtime') t,o.path
                                  FROM revisions r JOIN objects o ON o.id=r.object_id WHERE o.project=?
                                  ORDER BY r.created_at DESC LIMIT 200""", (project,)).fetchall()
        snaps = con.execute("SELECT name,actor,datetime(created_at,'unixepoch','localtime') t FROM snapshots WHERE project=? ORDER BY created_at DESC LIMIT 20", (project,)).fetchall() if project else []
        sigs = con.execute("SELECT * FROM signoffs WHERE project=? ORDER BY created_at DESC LIMIT 20", (project,)).fetchall() if project else []
        con.close()

        def esc(s):
            return str(s).replace("&", "&amp;").replace("<", "&lt;")

        def note_block(n):
            if not n:
                return ""
            return (f"<details><summary>change note</summary>"
                    f"<pre class=note>{esc(n)}</pre></details>")

        items = "".join(f"<li>[r{r['rev']}] {esc(r['path'])} — {esc(r['actor'])}/{esc(r['ticket'])}: "
                        f"{esc(r['message'])} <span class=muted>{esc(r['t'])} sha={esc(r['sha'][:12])}</span>"
                        f"{note_block(r['note'])}</li>" for r in rows)
        snap_items = "".join(f"<li>{esc(s['name'])} by {esc(s['actor'])} <span class=muted>{esc(s['t'])}</span></li>" for s in snaps)
        sig_items = "".join(f"<li>{esc(s['snapshot'])} — {esc(s['decision'])} by {esc(s['actor'])}: {esc(s['note'])}</li>" for s in sigs)
        html = f"""<!doctype html><meta charset=utf-8><title>designctl review — {esc(project)}</title>
<style>body{{font:14px/1.5 system-ui,sans-serif;max-width:1000px;margin:2em auto;padding:0 1em}}
.muted{{color:#888;font-size:.9em}} code{{background:#f4f4f4;padding:.1em .3em}}
.note{{white-space:pre-wrap;background:#f7f7f9;border-left:3px solid #bbb;padding:.6em;margin:.3em 0;font:12px/1.45 ui-monospace,monospace}}</style>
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
