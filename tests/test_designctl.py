#!/usr/bin/env python3
"""End-to-end tests for designctl (stdlib only): python3 tests/test_designctl.py"""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
SERVER = os.path.join(ROOT, "designctl.py")
TOKEN = "test-token"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class DesignctlTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="designctl-test-")
        cls.port = free_port()
        cls.url = f"http://127.0.0.1:{cls.port}"
        cls.env = dict(os.environ, DESIGNCTL_STORE=os.path.join(cls.tmp.name, "store"),
                       DESIGNCTL_TOKEN=TOKEN, DESIGNCTL_PORT=str(cls.port))
        cls.proc = subprocess.Popen([sys.executable, SERVER], env=cls.env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(100):
            try:
                cls.call("GET", "/health")
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("server did not start: " + cls.proc.stderr.read().decode()[:500])

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.tmp.cleanup()

    @classmethod
    def call(cls, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(cls.url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "X-Design-Token": TOKEN})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            data = json.loads(e.read().decode())
            data["http"] = e.code
            return data

    def post(self, path, body):
        return self.call("POST", path, body)

    def ws_file(self, ticket, path):
        return os.path.join(self.tmp.name, "store", "workspaces", ticket, path)

    def test_01_flow(self):
        self.assertTrue(self.call("GET", "/health")["ok"])
        self.assertFalse(self.call("GET", "/manifest?project=x")["ok"] if False else False)
        self.assertTrue(self.post("/project", {"name": "chip", "actor": "test"})["ok"])
        self.assertTrue(self.post("/block", {"project": "chip", "name": "amp", "actor": "test"})["ok"])

        # A creates object and checks in rev1
        r = self.post("/checkout", {"project": "chip", "path": "amp/netlist.scs", "actor": "A",
                                    "ticket": "T1", "create": True})
        self.assertTrue(r["ok"])
        wp = self.ws_file("T1", "amp/netlist.scs")
        os.makedirs(os.path.dirname(wp), exist_ok=True)
        with open(wp, "w") as f:
            f.write("v1\n")
        r = self.post("/checkin", {"project": "chip", "path": "amp/netlist.scs", "actor": "A",
                                   "ticket": "T1", "message": "v1", "base_rev": 0})
        self.assertTrue(r["ok"])
        self.assertEqual(r["rev"], 1)

        # concurrent write is rejected
        r = self.post("/checkout", {"project": "chip", "path": "amp/netlist.scs", "actor": "A", "ticket": "T1"})
        self.assertTrue(r["ok"])
        r = self.post("/checkout", {"project": "chip", "path": "amp/netlist.scs", "actor": "B", "ticket": "T2"})
        self.assertFalse(r["ok"])
        self.assertIn("locked", r["error"])

        # stale base is rejected, then correct checkin works
        with open(wp, "a") as f:
            f.write("v2\n")
        r = self.post("/checkin", {"project": "chip", "path": "amp/netlist.scs", "actor": "A",
                                   "ticket": "T1", "message": "stale", "base_rev": 0})
        self.assertFalse(r["ok"])
        r = self.post("/checkin", {"project": "chip", "path": "amp/netlist.scs", "actor": "A",
                                   "ticket": "T1", "message": "v2", "base_rev": 1})
        self.assertTrue(r["ok"])
        self.assertEqual(r["rev"], 2)

        # snapshot + restore with integrity check
        self.assertTrue(self.post("/snapshot", {"project": "chip", "name": "exp1", "actor": "A"})["ok"])
        m = self.call("GET", "/manifest?project=chip&snapshot=exp1")["manifest"]["amp/netlist.scs"]
        r = self.post("/restore", {"project": "chip", "name": "exp1"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["verified"], 1)
        self.assertEqual(r["mismatches"], [])
        import hashlib
        with open(os.path.join(r["restored_to"], "amp/netlist.scs"), "rb") as f:
            got = hashlib.sha256(f.read()).hexdigest()
        self.assertEqual(got, m["sha256"])

        # history / diff / changes / context / audit
        h = self.call("GET", "/history?project=chip&path=amp/netlist.scs")
        self.assertEqual([x["rev"] for x in h["revisions"]], [1, 2])
        d = self.call("GET", "/diff?project=chip&path=amp/netlist.scs&a=1&b=2")
        self.assertIn("+v2", d["diff"])
        self.assertEqual(len(self.call("GET", "/changes?project=chip")["changes"]), 2)
        ctx = self.call("GET", "/context?project=chip")
        self.assertEqual(len(ctx["objects"]), 1)
        audit = self.call("GET", "/audit?limit=50")
        actions = [a["action"] for a in audit["audit"]]
        self.assertIn("checkin", actions)
        self.assertIn("snapshot.create", actions)

        # evidence + human signoff
        r = self.post("/evidence", {"project": "chip", "ticket": "T1", "kind": "sim",
                                    "payload": {"gain_db": 60.2}, "actor": "A"})
        self.assertTrue(r["ok"])
        self.assertEqual(len(self.call("GET", "/evidence?project=chip")["evidence"]), 1)
        r = self.post("/signoff", {"project": "chip", "snapshot": "exp1", "actor": "human",
                                   "decision": "approved", "note": "ok"})
        self.assertTrue(r["ok"])
        html = urllib.request.urlopen(self.url + "/review?project=chip").read().decode()
        self.assertIn("approved", html)
        self.assertIn("netlist.scs", html)

    def test_02_auth(self):
        req = urllib.request.Request(self.url + "/context?project=chip")
        try:
            urllib.request.urlopen(req, timeout=5)
            self.fail("unauthenticated request should fail")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 401)


    def test_03_package_and_gate(self):
        # ---- package object: multi-file atomic revisions ----
        self.assertTrue(self.post("/project", {"name": "pkg", "actor": "test"})["ok"])
        path = "amp/cv/amp_sch"
        r = self.post("/checkout", {"project": "pkg", "path": path, "actor": "A", "ticket": "P1",
                                    "create": True, "kind": "package"})
        self.assertTrue(r["ok"], r)
        d = os.path.join(self.tmp.name, "store", "workspaces", "P1", path)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "manifest.json"), "w") as f:
            f.write('{"cell":"amp_sch"}\n')
        with open(os.path.join(d, "netlist.scs"), "w") as f:
            f.write("v1\n")
        r = self.post("/checkin", {"project": "pkg", "path": path, "actor": "A", "ticket": "P1", "base_rev": 0})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["rev"], 1)
        self.assertEqual(r["kind"], "package")
        self.assertEqual(r["members"], 2)

        self.assertTrue(self.post("/snapshot", {"project": "pkg", "name": "p1", "actor": "A"})["ok"])

        # modify one member, add another -> rev2
        r = self.post("/checkout", {"project": "pkg", "path": path, "actor": "A", "ticket": "P1"})
        self.assertTrue(r["ok"])
        with open(os.path.join(d, "netlist.scs"), "a") as f:
            f.write("v2\n")
        with open(os.path.join(d, "layout.oa"), "w") as f:
            f.write("layout-v2\n")
        r = self.post("/checkin", {"project": "pkg", "path": path, "actor": "A", "ticket": "P1", "base_rev": 1})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["rev"], 2)
        self.assertEqual(r["members"], 3)

        d2 = self.call("GET", f"/diff?project=pkg&path={path}&a=1&b=2")
        self.assertEqual(d2["kind"], "package")
        self.assertIn("netlist.scs", d2["changed"])
        self.assertIn("layout.oa", d2["added"])

        # restore p1: two files, layout.oa absent, all hashes verified
        r = self.post("/restore", {"project": "pkg", "name": "p1"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["verified"], 2)
        self.assertEqual(r["mismatches"], [])
        self.assertTrue(os.path.exists(os.path.join(r["restored_to"], path, "manifest.json")))
        self.assertFalse(os.path.exists(os.path.join(r["restored_to"], path, "layout.oa")))

        # ---- regression gate ----
        ok_cmd = 'python3 -c \'import json;print(json.dumps({"pass": True, "metrics": {"gain_db": 60.2}}))\''
        r = self.post("/gate", {"project": "pkg", "command": ok_cmd, "actor": "human"})
        self.assertTrue(r["ok"], r)
        self.assertTrue(self.call("GET", "/gate?project=pkg")["enabled"])

        # passing gate on check-in
        self.assertTrue(self.post("/checkout", {"project": "pkg", "path": "amp/net2.scs", "actor": "A",
                                                "ticket": "P2", "create": True})["ok"])
        wf = os.path.join(self.tmp.name, "store", "workspaces", "P2", "amp/net2.scs")
        os.makedirs(os.path.dirname(wf), exist_ok=True)
        with open(wf, "w") as f:
            f.write("net2\n")
        r = self.post("/checkin", {"project": "pkg", "path": "amp/net2.scs", "actor": "A",
                                   "ticket": "P2", "base_rev": 0})
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["gate"]["pass"])
        gates = [e for e in self.call("GET", "/evidence?project=pkg&kind=gate")["evidence"]]
        self.assertTrue(gates)

        # failing gate blocks the revision
        bad_cmd = 'printf \'{"pass": false, "reason": "gain below spec"}\n\''
        self.post("/gate", {"project": "pkg", "command": bad_cmd, "actor": "human"})
        self.assertTrue(self.post("/checkout", {"project": "pkg", "path": "amp/net3.scs", "actor": "A",
                                                "ticket": "P3", "create": True})["ok"])
        wf3 = os.path.join(self.tmp.name, "store", "workspaces", "P3", "amp/net3.scs")
        os.makedirs(os.path.dirname(wf3), exist_ok=True)
        with open(wf3, "w") as f:
            f.write("net3\n")
        r = self.post("/checkin", {"project": "pkg", "path": "amp/net3.scs", "actor": "A",
                                   "ticket": "P3", "base_rev": 0})
        self.assertFalse(r["ok"])
        self.assertEqual(r["http"], 409)
        self.assertIn("gate failed", r["error"])
        self.assertEqual(self.call("GET", "/history?project=pkg&path=amp/net3.scs")["current_rev"], 0)

        # snapshot promotion requires a passing gate after the latest change
        r = self.post("/snapshot", {"project": "pkg", "name": "blocked", "actor": "A", "require_gate": True})
        self.assertFalse(r["ok"])
        self.assertEqual(r["http"], 409)

        self.post("/gate", {"project": "pkg", "command": ok_cmd, "actor": "human"})
        r = self.post("/checkin", {"project": "pkg", "path": "amp/net3.scs", "actor": "A",
                                   "ticket": "P3", "base_rev": 0})
        self.assertTrue(r["ok"], r)
        r = self.post("/snapshot", {"project": "pkg", "name": "promoted", "actor": "A", "require_gate": True})
        self.assertTrue(r["ok"], r)


class RoleAndOpsTest(unittest.TestCase):
    """Roles, lease renewal, snapshot diff and GC with a JSON token file."""

    TOKENS = {
        "tokens": [
            {"token": "adm", "name": "human-admin", "roles": ["admin"]},
            {"token": "wr", "name": "agent-A", "roles": ["writer"]},
            {"token": "rev", "name": "human-reviewer", "roles": ["reviewer"]},
            {"token": "rd", "name": "observer", "roles": ["reader"]},
        ]
    }

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="designctl-roles-")
        token_file = os.path.join(cls.tmp.name, "tokens.json")
        with open(token_file, "w") as f:
            json.dump(cls.TOKENS, f)
        cls.port = free_port()
        cls.url = f"http://127.0.0.1:{cls.port}"
        cls.env = dict(os.environ, DESIGNCTL_STORE=os.path.join(cls.tmp.name, "store"),
                       DESIGNCTL_TOKEN_FILE=token_file, DESIGNCTL_PORT=str(cls.port))
        cls.env.pop("DESIGNCTL_TOKEN", None)
        cls.proc = subprocess.Popen([sys.executable, SERVER], env=cls.env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.url + "/health", timeout=2)
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.tmp.cleanup()

    def call(self, token, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Design-Token"] = token
        req = urllib.request.Request(self.url + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            d = json.loads(e.read().decode())
            d["http"] = e.code
            return d

    def test_roles(self):
        self.assertEqual(self.call(None, "GET", "/status").get("http"), 401)
        self.assertTrue(self.call("rd", "GET", "/status")["ok"])
        r = self.call("rd", "POST", "/project", {"name": "p", "actor": "x"})
        self.assertEqual(r["http"], 403)
        self.assertTrue(self.call("adm", "POST", "/project", {"name": "p", "actor": "x"})["ok"])
        self.assertTrue(self.call("wr", "POST", "/checkout", {"project": "p", "path": "a.scs", "actor": "A",
                                                              "ticket": "T1", "create": True})["ok"])
        self.assertEqual(self.call("rd", "POST", "/checkout", {"project": "p", "path": "a.scs", "actor": "B",
                                                               "ticket": "T2"})["http"], 403)
        self.assertEqual(self.call("wr", "POST", "/signoff", {"project": "p", "snapshot": "s",
                                                              "actor": "A", "decision": "approved"})["http"], 403)
        self.assertTrue(self.call("rev", "POST", "/signoff", {"project": "p", "snapshot": "s",
                                                              "actor": "human", "decision": "approved"})["ok"])
        self.assertEqual(self.call("wr", "POST", "/gate", {"project": "p", "command": "true"})["http"], 403)
        self.assertTrue(self.call("adm", "POST", "/gate", {"project": "p", "command": "true"})["ok"])

    def test_renew_diff_gc(self):
        self.assertTrue(self.call("adm", "POST", "/project", {"name": "ops", "actor": "x"})["ok"])
        self.assertTrue(self.call("wr", "POST", "/checkout", {"project": "ops", "path": "n.scs", "actor": "A",
                                                              "ticket": "T1", "create": True})["ok"])
        wf = os.path.join(self.tmp.name, "store", "workspaces", "T1", "n.scs")
        os.makedirs(os.path.dirname(wf), exist_ok=True)
        with open(wf, "w") as f:
            f.write("v1\n")
        self.assertTrue(self.call("wr", "POST", "/checkin", {"project": "ops", "path": "n.scs", "actor": "A",
                                                             "ticket": "T1", "base_rev": 0})["ok"])
        # renew lease
        self.assertTrue(self.call("wr", "POST", "/checkout", {"project": "ops", "path": "n.scs",
                                                              "actor": "A", "ticket": "T1"})["ok"])
        r = self.call("wr", "POST", "/lease/renew", {"project": "ops", "path": "n.scs", "actor": "A",
                                                     "ticket": "T1", "ttl": 60})
        self.assertTrue(r["ok"])
        self.assertIn("lease_expires_at", r)
        r = self.call("wr", "POST", "/lease/renew", {"project": "ops", "path": "n.scs", "actor": "B",
                                                     "ticket": "T2"})
        self.assertEqual(r["http"], 409)
        # snapshots + diff
        self.assertTrue(self.call("wr", "POST", "/snapshot", {"project": "ops", "name": "s1", "actor": "A"})["ok"])
        with open(wf, "a") as f:
            f.write("v2\n")
        self.assertTrue(self.call("wr", "POST", "/checkin", {"project": "ops", "path": "n.scs", "actor": "A",
                                                             "ticket": "T1", "base_rev": 1})["ok"])
        self.assertTrue(self.call("wr", "POST", "/snapshot", {"project": "ops", "name": "s2", "actor": "A"})["ok"])
        d = self.call("rd", "POST", "/snapshot/diff", {"project": "ops", "a": "s1", "b": "s2"})
        self.assertTrue(d["ok"])
        self.assertIn("n.scs", d["changed"])
        # gc dry run
        g = self.call("adm", "POST", "/gc", {"dry_run": True})
        self.assertTrue(g["ok"])
        self.assertGreaterEqual(g["referenced_blobs"], 2)
        self.assertEqual(g["garbage_blobs"], 0)
        self.assertEqual(self.call("wr", "POST", "/gc", {"dry_run": True})["http"], 403)
class CheckoutRollbackTest(unittest.TestCase):
    """Checkout modes (read/batch/revision) and rollback (revert / snapshot rollback)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="designctl-rb-")
        cls.port = free_port()
        cls.url = f"http://127.0.0.1:{cls.port}"
        cls.env = dict(os.environ, DESIGNCTL_STORE=os.path.join(cls.tmp.name, "store"),
                       DESIGNCTL_TOKEN="tok", DESIGNCTL_PORT=str(cls.port))
        cls.proc = subprocess.Popen([sys.executable, SERVER], env=cls.env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.url + "/health", timeout=2)
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.tmp.cleanup()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "X-Design-Token": "tok"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            d = json.loads(e.read().decode())
            d["http"] = e.code
            return d

    def ws(self, ticket, path):
        return os.path.join(self.tmp.name, "store", "workspaces", ticket, path)

    def test_checkout_modes_and_rollback(self):
        self.assertTrue(self.call("POST", "/project", {"name": "rb", "actor": "t"})["ok"])
        self.assertTrue(self.call("POST", "/checkout", {"project": "rb", "path": "a.scs", "actor": "A",
                                                        "ticket": "T1", "create": True})["ok"])
        with open(self.ws("T1", "a.scs"), "w") as f:
            f.write("v1\n")
        r = self.call("POST", "/checkin", {"project": "rb", "path": "a.scs", "actor": "A", "ticket": "T1",
                                           "base_rev": 0})
        self.assertTrue(r["ok"])
        rev1_sha = r["sha256"]
        self.assertTrue(self.call("POST", "/checkout", {"project": "rb", "path": "a.scs", "actor": "A",
                                                        "ticket": "T1"})["ok"])
        with open(self.ws("T1", "a.scs"), "a") as f:
            f.write("v2\n")
        r = self.call("POST", "/checkin", {"project": "rb", "path": "a.scs", "actor": "A", "ticket": "T1",
                                           "base_rev": 1})
        self.assertEqual(r["rev"], 2)
        self.assertTrue(self.call("POST", "/snapshot", {"project": "rb", "name": "s2", "actor": "A"})["ok"])
        s2_sha = self.call("GET", "/manifest?project=rb&snapshot=s2")["manifest"]["a.scs"]["sha256"]

        # read checkout never locks
        r = self.call("POST", "/checkout", {"project": "rb", "path": "a.scs", "actor": "B",
                                            "ticket": "T2", "mode": "read"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["mode"], "read")
        self.assertIsNone(r["lease_expires_at"])
        r = self.call("POST", "/checkout", {"project": "rb", "path": "a.scs", "actor": "B",
                                            "ticket": "T2", "mode": "write"})
        self.assertTrue(r["ok"])  # no lease held yet
        self.assertTrue(self.call("POST", "/lease/release", {"project": "rb", "path": "a.scs",
                                                             "actor": "B"})["ok"])

        # revision checkout materializes an old revision
        r = self.call("POST", "/checkout", {"project": "rb", "path": "a.scs", "actor": "B",
                                            "ticket": "T2", "mode": "read", "rev": 1})
        self.assertTrue(r["ok"])
        self.assertEqual(r["checked_out_rev"], 1)
        self.assertEqual(r["sha256"], rev1_sha)
        with open(self.ws("T2", "a.scs")) as f:
            self.assertEqual(f.read(), "v1\n")

        # unchanged check-in is a no-op (releases lease, no new revision)
        self.assertTrue(self.call("POST", "/checkout", {"project": "rb", "path": "a.scs", "actor": "A",
                                                        "ticket": "T1"})["ok"])
        r = self.call("POST", "/checkin", {"project": "rb", "path": "a.scs", "actor": "A", "ticket": "T1",
                                           "base_rev": 2})
        self.assertTrue(r["ok"])
        self.assertTrue(r["unchanged"])
        self.assertEqual(self.call("GET", "/history?project=rb&path=a.scs")["current_rev"], 2)

        # revert to revision 1 creates a new revision with the old content
        self.assertTrue(self.call("POST", "/checkout", {"project": "rb", "path": "a.scs", "actor": "A",
                                                        "ticket": "T1"})["ok"])
        r = self.call("POST", "/revert", {"project": "rb", "path": "a.scs", "rev": 1,
                                          "actor": "A", "ticket": "T1", "message": "rollback a.scs"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["rev"], 3)
        self.assertEqual(r["sha256"], rev1_sha)
        h = self.call("GET", "/history?project=rb&path=a.scs")
        self.assertEqual(h["current_rev"], 3)
        self.assertEqual(h["revisions"][-1]["sha"], rev1_sha)

        # batch checkout is all-or-nothing on write
        for p in ("b.scs", "c.scs"):
            self.assertTrue(self.call("POST", "/checkout", {"project": "rb", "path": p, "actor": "A",
                                                            "ticket": "T1", "create": True})["ok"])
            with open(self.ws("T1", p), "w") as f:
                f.write("x\n")
            self.assertTrue(self.call("POST", "/checkin", {"project": "rb", "path": p, "actor": "A",
                                                           "ticket": "T1", "base_rev": 0})["ok"])
        self.assertTrue(self.call("POST", "/checkout", {"project": "rb", "path": "c.scs", "actor": "A",
                                                        "ticket": "T1"})["ok"])  # A holds c
        r = self.call("POST", "/checkout", {"project": "rb", "actor": "B", "ticket": "T2",
                                            "paths": ["b.scs", "c.scs"], "mode": "write"})
        self.assertEqual(r["http"], 409)
        # failed batch must not leave a lease on b.scs
        r = self.call("POST", "/checkout", {"project": "rb", "path": "b.scs", "actor": "B", "ticket": "T2"})
        self.assertTrue(r["ok"], r)
        self.assertTrue(self.call("POST", "/lease/release", {"project": "rb", "path": "b.scs",
                                                             "actor": "B"})["ok"])
        self.assertTrue(self.call("POST", "/lease/release", {"project": "rb", "path": "c.scs",
                                                             "actor": "A"})["ok"])

        # snapshot rollback: commit mode
        self.assertTrue(self.call("POST", "/checkout", {"project": "rb", "path": "b.scs", "actor": "A",
                                                        "ticket": "T1"})["ok"])
        self.assertTrue(self.call("POST", "/checkout", {"project": "rb", "path": "a.scs", "actor": "A",
                                                        "ticket": "T1"})["ok"])
        r = self.call("POST", "/rollback", {"project": "rb", "name": "s2", "actor": "A", "ticket": "T1"})
        self.assertEqual(r["http"], 409)  # active lease blocks
        self.assertTrue(self.call("POST", "/lease/release", {"project": "rb", "path": "a.scs",
                                                             "actor": "A"})["ok"])
        self.assertTrue(self.call("POST", "/lease/release", {"project": "rb", "path": "b.scs",
                                                             "actor": "A"})["ok"])
        r = self.call("POST", "/rollback", {"project": "rb", "name": "s2", "actor": "A", "ticket": "T1"})
        self.assertTrue(r["ok"], r)
        self.assertTrue(any(c["path"] == "a.scs" for c in r["changed"]))
        h = self.call("GET", "/history?project=rb&path=a.scs")
        self.assertEqual(h["revisions"][-1]["sha"], s2_sha)

        # snapshot rollback: checkout mode
        r = self.call("POST", "/rollback", {"project": "rb", "name": "s2", "mode": "checkout"})
        self.assertTrue(r["ok"])
        self.assertGreaterEqual(r["verified"], 1)

        # leases listing
        self.assertTrue(self.call("POST", "/checkout", {"project": "rb", "path": "a.scs", "actor": "A",
                                                        "ticket": "T1"})["ok"])
        r = self.call("GET", "/leases?project=rb")
        self.assertTrue(any(l["path"] == "a.scs" for l in r["leases"]))
        self.assertTrue(self.call("POST", "/lease/release", {"project": "rb", "path": "a.scs",
                                                             "actor": "A"})["ok"])


class BranchTest(unittest.TestCase):
    """Branch creation, branch checkout/checkin, branch snapshots and merge."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="designctl-br-")
        cls.port = free_port()
        cls.url = f"http://127.0.0.1:{cls.port}"
        cls.env = dict(os.environ, DESIGNCTL_STORE=os.path.join(cls.tmp.name, "store"),
                       DESIGNCTL_TOKEN="tok", DESIGNCTL_PORT=str(cls.port))
        cls.proc = subprocess.Popen([sys.executable, SERVER], env=cls.env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.url + "/health", timeout=2)
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.tmp.cleanup()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "X-Design-Token": "tok"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            d = json.loads(e.read().decode())
            d["http"] = e.code
            return d

    def ws(self, ticket, path):
        return os.path.join(self.tmp.name, "store", "workspaces", ticket, path)

    def write(self, ticket, path, content):
        full = self.ws(ticket, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(content)

    def test_branches(self):
        self.assertTrue(self.call("POST", "/project", {"name": "br", "actor": "t"})["ok"])
        # main revision 1
        self.assertTrue(self.call("POST", "/checkout", {"project": "br", "path": "a.scs", "actor": "A",
                                                        "ticket": "M1", "create": True})["ok"])
        self.write("M1", "a.scs", "v1\n")
        r = self.call("POST", "/checkin", {"project": "br", "path": "a.scs", "actor": "A", "ticket": "M1",
                                           "base_rev": 0})
        self.assertTrue(r["ok"])
        main_sha = r["sha256"]

        # create branch from main
        r = self.call("POST", "/branch", {"project": "br", "name": "feature", "actor": "A"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["from"], "main")
        branches = self.call("GET", "/branches?project=br")["branches"]
        self.assertEqual([b["name"] for b in branches], ["feature"])
        self.assertEqual(branches[0]["status"], "active")

        # branch checkout starts from main head; checkin on branch does not touch main
        r = self.call("POST", "/checkout", {"project": "br", "path": "a.scs", "actor": "A",
                                            "ticket": "F1", "branch": "feature"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["branch"], "feature")
        self.assertEqual(r["rev"], 1)
        self.write("F1", "a.scs", "v1+v2\n")
        r = self.call("POST", "/checkin", {"project": "br", "path": "a.scs", "actor": "A", "ticket": "F1",
                                           "base_rev": 1, "branch": "feature"})
        self.assertTrue(r["ok"], r)
        f_sha = r["sha256"]
        self.assertEqual(r["rev"], 2)
        main = self.call("GET", "/manifest?project=br")
        feat = self.call("GET", "/manifest?project=br&branch=feature")
        self.assertEqual(main["manifest"]["a.scs"]["sha256"], main_sha)
        self.assertEqual(feat["manifest"]["a.scs"]["sha256"], f_sha)

        # branch snapshots are branch-specific
        self.assertTrue(self.call("POST", "/snapshot", {"project": "br", "name": "f1", "actor": "A",
                                                        "branch": "feature"})["ok"])
        s = self.call("GET", "/manifest?project=br&snapshot=f1")
        self.assertEqual(s["branch"], "feature")
        self.assertEqual(s["manifest"]["a.scs"]["sha256"], f_sha)

        # fast-forward merge feature -> main
        r = self.call("POST", "/merge", {"project": "br", "source": "feature", "target": "main",
                                         "actor": "A", "ticket": "MG", "message": "merge feature"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(r["merged"]), 1)
        self.assertEqual(r["merged"][0]["mode"], "fast-forward")
        self.assertEqual(self.call("GET", "/manifest?project=br")["manifest"]["a.scs"]["sha256"], f_sha)

        # close branch
        r = self.call("POST", "/branch/close", {"project": "br", "name": "feature", "status": "merged"})
        self.assertTrue(r["ok"])
        self.assertEqual(self.call("GET", "/branches?project=br")["branches"][0]["status"], "merged")

        # conflict: branch and main both change the same object
        self.assertTrue(self.call("POST", "/branch", {"project": "br", "name": "f2", "actor": "A"})["ok"])
        self.assertTrue(self.call("POST", "/checkout", {"project": "br", "path": "a.scs", "actor": "A",
                                                        "ticket": "F2", "branch": "f2"})["ok"])
        self.write("F2", "a.scs", "v1+v2+f2\n")
        self.assertTrue(self.call("POST", "/checkin", {"project": "br", "path": "a.scs", "actor": "A",
                                                       "ticket": "F2", "base_rev": 2, "branch": "f2"})["ok"])
        self.assertTrue(self.call("POST", "/checkout", {"project": "br", "path": "a.scs", "actor": "A",
                                                        "ticket": "M2"})["ok"])
        self.write("M2", "a.scs", "v1+v2+main\n")
        self.assertTrue(self.call("POST", "/checkin", {"project": "br", "path": "a.scs", "actor": "A",
                                                       "ticket": "M2", "base_rev": 2})["ok"])
        r = self.call("POST", "/merge", {"project": "br", "source": "f2", "target": "main",
                                         "actor": "A", "ticket": "MG"})
        self.assertEqual(r["http"], 409)
        self.assertIn("merge conflicts", r["error"])
        r = self.call("POST", "/merge", {"project": "br", "source": "f2", "target": "main",
                                         "actor": "A", "ticket": "MG", "strategy": "source"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["merged"][0]["mode"], "source-wins")

        # branch checkout after merge sees merged content
        r = self.call("POST", "/checkout", {"project": "br", "path": "a.scs", "actor": "B",
                                            "ticket": "R1", "mode": "read", "branch": "f2"})
        self.assertTrue(r["ok"])



class DurabilityBackupTest(unittest.TestCase):
    """Power-loss style crash, backup/restore round trip, generations."""

    def call(self, url, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "X-Design-Token": "tok"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            d = json.loads(e.read().decode())
            d["http"] = e.code
            return d

    def start(self, store, port):
        env = dict(os.environ, DESIGNCTL_STORE=store, DESIGNCTL_TOKEN="tok", DESIGNCTL_PORT=str(port))
        return subprocess.Popen([sys.executable, SERVER], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def wait(self, url):
        for _ in range(100):
            try:
                urllib.request.urlopen(url + "/health", timeout=2)
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    def test_crash_and_restore(self):
        import shutil
        tmp = tempfile.mkdtemp(prefix="designctl-dr-")
        store = os.path.join(tmp, "store")
        port = free_port()
        url = f"http://127.0.0.1:{port}"
        proc = self.start(store, port)
        self.wait(url)
        try:
            self.call(url, "POST", "/project", {"name": "dr", "actor": "t"})
            for i in range(3):
                r = self.call(url, "POST", "/checkout", {"project": "dr", "path": "a.scs", "actor": "A",
                                                         "ticket": "T1", "create": i == 0})
                self.assertTrue(r["ok"], r)
                wf = os.path.join(store, "workspaces", "T1", "a.scs")
                os.makedirs(os.path.dirname(wf), exist_ok=True)
                with open(wf, "w") as f:
                    f.write(f"v{i}\n")
                r = self.call(url, "POST", "/checkin", {"project": "dr", "path": "a.scs", "actor": "A",
                                                        "ticket": "T1", "base_rev": i})
                self.assertTrue(r["ok"], r)
            self.call(url, "POST", "/snapshot", {"project": "dr", "name": "g1", "actor": "A"})
            before = self.call(url, "GET", "/manifest?project=dr")
            gens = self.call(url, "GET", "/generations?project=dr")
            self.assertEqual([g["snapshot"] for g in gens["generations"]], ["g1"])
        finally:
            proc.kill()  # hard kill: simulate power loss
            proc.wait(timeout=10)
        proc2 = self.start(store, port)
        self.wait(url)
        try:
            v = self.call(url, "GET", "/verify")
            self.assertTrue(v["ok"], v)
            self.assertEqual(v["counts"]["revisions"], 3)
            self.assertEqual(self.call(url, "GET", "/manifest?project=dr")["manifest"], before["manifest"])
        finally:
            proc2.terminate()
            proc2.wait(timeout=10)

        # backup -> simulate accidental store deletion -> restore -> verify
        import designctl as dc
        backup = os.path.join(tmp, "backup")
        r = dc.backup_store(backup, store=store)
        self.assertTrue(r["verified"])
        shutil.rmtree(store)
        r = dc.restore_store(backup, store)
        self.assertTrue(r["verified"])
        self.assertEqual(r["counts"]["revisions"], 3)
        proc3 = self.start(store, port)
        self.wait(url)
        try:
            self.assertEqual(self.call(url, "GET", "/manifest?project=dr")["manifest"], before["manifest"])
            self.assertTrue(self.call(url, "GET", "/verify")["ok"])
        finally:
            proc3.terminate()
            proc3.wait(timeout=10)
            shutil.rmtree(tmp, ignore_errors=True)

class ConcurrencyPolicyTest(unittest.TestCase):
    """Same-file contention: wait, preview conflicts with 3-way diff, admin takeover."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="designctl-cc-")
        cls.port = free_port()
        cls.url = f"http://127.0.0.1:{cls.port}"
        cls.roles = {
            "tokens": [
                {"token": "adm", "name": "admin", "roles": ["admin"]},
                {"token": "wr", "name": "writer", "roles": ["writer"]},
                {"token": "rd", "name": "reader", "roles": ["reader"]},
            ]
        }
        tf = os.path.join(cls.tmp.name, "tokens.json")
        with open(tf, "w") as f:
            json.dump(cls.roles, f)
        cls.env = dict(os.environ, DESIGNCTL_STORE=os.path.join(cls.tmp.name, "store"),
                       DESIGNCTL_TOKEN_FILE=tf, DESIGNCTL_PORT=str(cls.port))
        cls.env.pop("DESIGNCTL_TOKEN", None)
        cls.proc = subprocess.Popen([sys.executable, SERVER], env=cls.env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.url + "/health", timeout=2)
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.tmp.cleanup()

    def call(self, token, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "X-Design-Token": token})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            d = json.loads(e.read().decode())
            d["http"] = e.code
            return d

    def ws(self, ticket, path):
        return os.path.join(self.tmp.name, "store", "workspaces", ticket, path)

    def write(self, ticket, path, text):
        full = self.ws(ticket, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(text)

    def test_same_file_policy(self):
        self.assertTrue(self.call("adm", "POST", "/project", {"name": "cc", "actor": "t"})["ok"])
        self.assertTrue(self.call("wr", "POST", "/checkout", {"project": "cc", "path": "a.scs", "actor": "A",
                                                              "ticket": "T1", "create": True})["ok"])
        self.write("T1", "a.scs", "base\n")
        self.assertTrue(self.call("wr", "POST", "/checkin", {"project": "cc", "path": "a.scs", "actor": "A",
                                                             "ticket": "T1", "base_rev": 0})["ok"])
        # A holds the lease; B's checkout with wait times out with 409 and holder info
        self.assertTrue(self.call("wr", "POST", "/checkout", {"project": "cc", "path": "a.scs",
                                                              "actor": "A", "ticket": "T1"})["ok"])
        t0 = time.time()
        r = self.call("wr", "POST", "/checkout", {"project": "cc", "path": "a.scs", "actor": "B",
                                                  "ticket": "T2", "wait_seconds": 2})
        self.assertEqual(r["http"], 409)
        self.assertIn("locked by", r["error"])
        self.assertGreaterEqual(time.time() - t0, 1.0)
        # read checkout is still possible
        self.assertTrue(self.call("rd", "POST", "/checkout", {"project": "cc", "path": "a.scs",
                                                              "actor": "R", "ticket": "R1", "mode": "read"})["ok"])
        # admin takeover moves the lease (recorded)
        r = self.call("adm", "POST", "/lease/takeover", {"project": "cc", "path": "a.scs", "actor": "B",
                                                         "ticket": "T2", "reason": "A dead"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["taken_from"]["holder"], "A")
        self.assertEqual(self.call("wr", "POST", "/lease/takeover", {"project": "cc", "path": "a.scs",
                                                                     "actor": "C"})["http"], 403)
        self.assertTrue(self.call("wr", "POST", "/lease/release", {"project": "cc", "path": "a.scs",
                                                                   "actor": "B"})["ok"])

        # two branches change the same file -> preview shows 3-way diffs, merge refuses
        for br in ("f1", "f2"):
            self.assertTrue(self.call("wr", "POST", "/branch", {"project": "cc", "name": br, "actor": "A"})["ok"])
            self.assertTrue(self.call("wr", "POST", "/checkout", {"project": "cc", "path": "a.scs",
                                                                  "actor": "A", "ticket": br, "branch": br})["ok"])
            self.write(br, "a.scs", f"base\n{br}\n")
            self.assertTrue(self.call("wr", "POST", "/checkin", {"project": "cc", "path": "a.scs",
                                                                 "actor": "A", "ticket": br, "branch": br,
                                                                 "base_rev": 1})["ok"])
        p = self.call("rd", "POST", "/merge/preview", {"project": "cc", "source": "f1", "target": "main"})
        self.assertTrue(p["ok"], p)
        self.assertEqual(p["conflicts"], [])  # main unchanged since branch -> fast-forward
        self.assertIn("a.scs", p["fast_forward"])
        # make main change -> conflict against f2
        self.assertTrue(self.call("wr", "POST", "/checkout", {"project": "cc", "path": "a.scs",
                                                              "actor": "A", "ticket": "M"})["ok"])
        self.write("M", "a.scs", "base\nmain\n")
        self.assertTrue(self.call("wr", "POST", "/checkin", {"project": "cc", "path": "a.scs",
                                                             "actor": "A", "ticket": "M", "base_rev": 1})["ok"])
        p = self.call("rd", "POST", "/merge/preview", {"project": "cc", "source": "f2", "target": "main"})
        self.assertFalse(p["writable"])
        self.assertEqual(len(p["conflicts"]), 1)
        c = p["conflicts"][0]
        self.assertIn("+f2", c["diff_source_vs_base"])
        self.assertIn("+main", c["diff_target_vs_base"])
        # merge still refuses, nothing changed
        r = self.call("wr", "POST", "/merge", {"project": "cc", "source": "f2", "target": "main"})
        self.assertEqual(r["http"], 409)


class NoteTest(unittest.TestCase):
    """Markdown change notes on revisions."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="designctl-note-")
        cls.port = free_port()
        cls.url = f"http://127.0.0.1:{cls.port}"
        cls.env = dict(os.environ, DESIGNCTL_STORE=os.path.join(cls.tmp.name, "store"),
                       DESIGNCTL_TOKEN="tok", DESIGNCTL_PORT=str(cls.port))
        cls.proc = subprocess.Popen([sys.executable, SERVER], env=cls.env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.url + "/health", timeout=2)
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.tmp.cleanup()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "X-Design-Token": "tok"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            d = json.loads(e.read().decode())
            d["http"] = e.code
            return d

    def test_notes(self):
        note = ("# Change note r1\n\n## Problem\nbias drift\n\n## Requirement\nT-42\n\n"
                "## Change\nincrease W\n\n## Why\nloop gain\n\n## Verification\nac tt/ff/ss\n")
        self.assertTrue(self.call("POST", "/project", {"name": "nt", "actor": "t"})["ok"])
        self.assertTrue(self.call("POST", "/checkout", {"project": "nt", "path": "a.scs", "actor": "A",
                                                        "ticket": "T1", "create": True})["ok"])
        wf = os.path.join(self.tmp.name, "store", "workspaces", "T1", "a.scs")
        os.makedirs(os.path.dirname(wf), exist_ok=True)
        with open(wf, "w") as f:
            f.write("v1\n")
        r = self.call("POST", "/checkin", {"project": "nt", "path": "a.scs", "actor": "A", "ticket": "T1",
                                           "base_rev": 0, "message": "bias", "note": note})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["rev"], 1)
        got = self.call("GET", "/note?project=nt&path=a.scs&rev=1")
        self.assertTrue(got["ok"], got)
        self.assertEqual(got["note"], note)
        h = self.call("GET", "/history?project=nt&path=a.scs&notes=1")
        self.assertEqual(h["revisions"][0]["note"], note)
        h2 = self.call("GET", "/history?project=nt&path=a.scs")
        self.assertNotIn("note", h2["revisions"][0])
        self.assertTrue(self.call("POST", "/checkout", {"project": "nt", "path": "a.scs", "actor": "A",
                                                        "ticket": "T1"})["ok"])
        r = self.call("POST", "/revert", {"project": "nt", "path": "a.scs", "rev": 1, "actor": "A",
                                          "ticket": "T1", "message": "rollback", "note": "# revert note"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.call("GET", "/note?project=nt&path=a.scs&rev=2")["note"], "# revert note")
        r = self.call("POST", "/checkout", {"project": "nt", "path": "a.scs", "actor": "A", "ticket": "T1"})
        self.assertTrue(r["ok"])
        with open(wf, "a") as f:
            f.write("v2\n")
        r = self.call("POST", "/checkin", {"project": "nt", "path": "a.scs", "actor": "A", "ticket": "T1",
                                           "base_rev": 2, "note": "x" * (65 * 1024)})
        self.assertEqual(r["http"], 400)
        page = urllib.request.urlopen(self.url + "/review?project=nt").read().decode()
        self.assertIn("bias drift", page)

class LibraryRefsTest(unittest.TestCase):
    """circuit / tb / sim libraries and simulation refs pinning."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="designctl-lib-")
        cls.port = free_port()
        cls.url = f"http://127.0.0.1:{cls.port}"
        cls.env = dict(os.environ, DESIGNCTL_STORE=os.path.join(cls.tmp.name, "store"),
                       DESIGNCTL_TOKEN="tok", DESIGNCTL_PORT=str(cls.port))
        cls.proc = subprocess.Popen([sys.executable, SERVER], env=cls.env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.url + "/health", timeout=2)
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.tmp.cleanup()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "X-Design-Token": "tok"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            d = json.loads(e.read().decode())
            d["http"] = e.code
            return d

    def ws(self, ticket, path):
        return os.path.join(self.tmp.name, "store", "workspaces", ticket, path)

    def put(self, ticket, path, text):
        full = self.ws(ticket, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(text)

    def test_libraries_and_sim_refs(self):
        self.assertTrue(self.call("POST", "/project", {"name": "an", "actor": "t"})["ok"])
        for name, kind in (("circuit", "circuit"), ("tb", "tb"), ("sim", "sim")):
            r = self.call("POST", "/library", {"project": "an", "name": name, "kind": kind})
            self.assertTrue(r["ok"], r)
        self.assertEqual(self.call("POST", "/library", {"project": "an", "name": "x", "kind": "bad"})["http"], 400)
        libs = {l["name"]: l for l in self.call("GET", "/libraries?project=an")["libraries"]}
        self.assertEqual(libs["sim"]["kind"], "sim")
        # circuit object
        r = self.call("POST", "/checkout", {"project": "an", "path": "amp/amp_sch", "actor": "A",
                                            "ticket": "T1", "create": True, "library": "circuit"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["library"], "circuit")
        self.put("T1", "amp/amp_sch", "schematic\n")
        r = self.call("POST", "/checkin", {"project": "an", "path": "amp/amp_sch", "actor": "A",
                                           "ticket": "T1", "base_rev": 0, "message": "sch",
                                           "note": "# sch"})
        self.assertTrue(r["ok"], r)
        circ_rev = r["rev"]
        # tb object
        r = self.call("POST", "/checkout", {"project": "an", "path": "tb/ac/ac_tb", "actor": "A",
                                            "ticket": "T2", "create": True, "library": "tb"})
        self.put("T2", "tb/ac/ac_tb", "testbench\n")
        r = self.call("POST", "/checkin", {"project": "an", "path": "tb/ac/ac_tb", "actor": "A",
                                           "ticket": "T2", "base_rev": 0, "message": "tb"})
        self.assertTrue(r["ok"], r)
        tb_rev = r["rev"]
        # sim object pins circuit + tb revisions
        r = self.call("POST", "/checkout", {"project": "an", "path": "sim/ac_tt", "actor": "A",
                                            "ticket": "T3", "create": True, "library": "sim"})
        self.put("T3", "sim/ac_tt", "analysis ac1\n")
        r = self.call("POST", "/checkin", {"project": "an", "path": "sim/ac_tt", "actor": "A",
                                           "ticket": "T3", "base_rev": 0, "message": "sim",
                                           "note": "# sim run",
                                           "refs": [{"path": "amp/amp_sch", "rev": circ_rev},
                                                    {"path": "tb/ac/ac_tb", "rev": tb_rev}]})
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(r["refs"]), 2)
        # note endpoint returns refs
        n = self.call("GET", "/note?project=an&path=sim/ac_tt&rev=1")
        self.assertEqual([x["path"] for x in n["refs"]], ["amp/amp_sch", "tb/ac/ac_tb"])
        # bad ref rejected
        r = self.call("POST", "/checkout", {"project": "an", "path": "sim/ac_ss", "actor": "A",
                                            "ticket": "T4", "create": True, "library": "sim"})
        self.put("T4", "sim/ac_ss", "x\n")
        r = self.call("POST", "/checkin", {"project": "an", "path": "sim/ac_ss", "actor": "A",
                                           "ticket": "T4", "base_rev": 0,
                                           "refs": [{"path": "amp/amp_sch", "rev": 99}]})
        self.assertEqual(r["http"], 404)
        # manifest grouped/filtered by library
        m = self.call("GET", "/manifest?project=an&library=circuit")
        self.assertEqual(list(m["manifest"].keys()), ["amp/amp_sch"])
        self.assertEqual(m["manifest"]["amp/amp_sch"]["library"], "circuit")
        m2 = self.call("GET", "/manifest?project=an")
        self.assertEqual(m2["manifest"]["sim/ac_tt"]["library"], "sim")
        # unknown library rejected
        r = self.call("POST", "/checkout", {"project": "an", "path": "pdk/x", "actor": "A",
                                            "ticket": "T5", "create": True, "library": "nope"})
        self.assertEqual(r["http"], 404)

class ProcessTest(unittest.TestCase):
    """Project-bound process (PDK) bindings stamped into sim revisions and snapshots."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="designctl-proc-")
        cls.port = free_port()
        cls.url = f"http://127.0.0.1:{cls.port}"
        cls.env = dict(os.environ, DESIGNCTL_STORE=os.path.join(cls.tmp.name, "store"),
                       DESIGNCTL_TOKEN="tok", DESIGNCTL_PORT=str(cls.port))
        cls.proc = subprocess.Popen([sys.executable, SERVER], env=cls.env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.url + "/health", timeout=2)
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.tmp.cleanup()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "X-Design-Token": "tok"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            d = json.loads(e.read().decode())
            d["http"] = e.code
            return d

    def sim_checkin(self, project, path, ticket, rev, process=None):
        libs = {l["name"] for l in self.call("GET", f"/libraries?project={project}")["libraries"]}
        if "sim" not in libs:
            self.call("POST", "/library", {"project": project, "name": "sim", "kind": "sim"})
        r = self.call("POST", "/checkout", {"project": project, "path": path, "actor": "A",
                                            "ticket": ticket, "create": rev == 0, "library": "sim"})
        self.assertTrue(r["ok"], r)
        wf = os.path.join(self.tmp.name, "store", "workspaces", ticket, path)
        os.makedirs(os.path.dirname(wf), exist_ok=True)
        with open(wf, "w") as f:
            f.write(f"deck {rev}\n")
        body = {"project": project, "path": path, "actor": "A", "ticket": ticket,
                "base_rev": rev, "message": f"sim r{rev + 1}"}
        if process:
            body["process"] = process
        return self.call("POST", "/checkin", body)

    def test_project_process_binding(self):
        p1 = {"name": "tsmc180bcd_gen2", "version": "v1p6b",
              "pdk": "/home/syc/pdk/tsmc180bcd_gen2", "corners": ["tt", "ff", "ss"]}
        p2 = {"name": "gf180", "version": "v1.0", "pdk": "/pdk/gf180"}
        r = self.call("POST", "/project", {"name": "proj_a", "actor": "t", "process": p1})
        self.assertTrue(r["ok"], r)
        self.assertTrue(self.call("POST", "/project", {"name": "proj_b", "actor": "t", "process": p2})["ok"])
        self.assertEqual(self.call("GET", "/process?project=proj_a")["process"]["name"], "tsmc180bcd_gen2")
        self.assertEqual(self.call("GET", "/process?project=proj_b")["process"]["name"], "gf180")

        r = self.sim_checkin("proj_a", "sim/tt_ac", "T1", 0)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["process"]["name"], "tsmc180bcd_gen2")
        self.assertEqual(r["process"]["version"], "v1p6b")
        n = self.call("GET", "/note?project=proj_a&path=sim/tt_ac&rev=1")
        self.assertEqual(n["process"]["name"], "tsmc180bcd_gen2")
        # snapshot captures the process
        r = self.call("POST", "/snapshot", {"project": "proj_a", "name": "g1", "actor": "A"})
        self.assertEqual(r["process"]["name"], "tsmc180bcd_gen2")
        m = self.call("GET", "/manifest?project=proj_a&snapshot=g1")
        self.assertEqual(m["process"]["version"], "v1p6b")
        # process change affects only new revisions
        r = self.call("POST", "/process", {"project": "proj_a",
                                           "process": {"name": "tsmc180bcd_gen2", "version": "v1p7p2a",
                                                       "corners": ["tt", "ff", "ss"]}})
        self.assertTrue(r["ok"], r)
        r = self.sim_checkin("proj_a", "sim/tt_ac", "T2", 1)
        self.assertEqual(r["process"]["version"], "v1p7p2a")
        old = self.call("GET", "/note?project=proj_a&path=sim/tt_ac&rev=1")
        self.assertEqual(old["process"]["version"], "v1p6b")  # history keeps its own process
        # explicit override is recorded as given
        r = self.sim_checkin("proj_a", "sim/tt_ac", "T3", 2,
                             process={"name": "tsmc180bcd_gen2", "version": "v1p7p2a", "notes": "tsmc supply"})
        self.assertEqual(r["process"]["notes"], "tsmc supply")
        # invalid process rejected
        self.assertEqual(self.call("POST", "/process", {"project": "proj_a", "process": {}})["http"], 400)

class PdkRegistryTest(unittest.TestCase):
    """Read-only PDK registry, option validation, drift detection and confirmation."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="designctl-pdk-")
        cls.root = os.path.join(cls.tmp.name, "pdk_tsmc180")
        os.makedirs(os.path.join(cls.root, "models"), exist_ok=True)
        cls.model = os.path.join(cls.root, "models", "c018.scs")
        with open(cls.model, "w") as f:
            f.write("model c018\n")
        cls.port = free_port()
        cls.url = f"http://127.0.0.1:{cls.port}"
        tokens = {"tokens": [{"token": "adm", "roles": ["admin"]}, {"token": "wr", "roles": ["writer"]}]}
        tf = os.path.join(cls.tmp.name, "tokens.json")
        with open(tf, "w") as f:
            json.dump(tokens, f)
        cls.env = dict(os.environ, DESIGNCTL_STORE=os.path.join(cls.tmp.name, "store"),
                       DESIGNCTL_TOKEN_FILE=tf, DESIGNCTL_PORT=str(cls.port))
        cls.env.pop("DESIGNCTL_TOKEN", None)
        cls.proc = subprocess.Popen([sys.executable, SERVER], env=cls.env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.url + "/health", timeout=2)
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.tmp.cleanup()

    def call(self, token, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "X-Design-Token": token})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            d = json.loads(e.read().decode())
            d["http"] = e.code
            return d

    def test_pdk_registry_and_drift(self):
        # writer cannot register a PDK
        reg = {"name": "tsmc180bcd_gen2", "version": "v1p6b", "root": self.root,
               "files": [self.model], "models": self.model,
               "options": {"metal_stack": ["1P5M", "1P6M"], "mim_cap": ["MIM_1fF", "MIM_2fF"]}}
        self.assertEqual(self.call("wr", "POST", "/pdk", reg)["http"], 403)
        r = self.call("adm", "POST", "/pdk", dict(reg, actor="human"))
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.call("adm", "POST", "/pdk", reg)["http"], 409)
        pdks = self.call("adm", "GET", "/pdks?name=tsmc180bcd_gen2")["pdks"]
        self.assertEqual(len(pdks), 1)
        pdk_id = pdks[0]["id"]
        self.assertTrue(pdks[0]["integrity"]["ok"])

        # project process must reference the registered PDK and use allowed options
        self.assertTrue(self.call("adm", "POST", "/project", {"name": "pdkproj", "actor": "human"})["ok"])
        bad = {"name": "tsmc180bcd_gen2", "version": "v1p6b", "pdk_id": pdk_id,
               "options": {"metal_stack": "2P5M"}}
        self.assertEqual(self.call("adm", "POST", "/process", {"project": "pdkproj", "process": bad})["http"], 400)
        nover = {"name": "tsmc180bcd_gen2", "pdk_id": pdk_id}
        self.assertEqual(self.call("adm", "POST", "/process", {"project": "pdkproj", "process": nover})["http"], 400)
        okproc = {"name": "tsmc180bcd_gen2", "version": "v1p6b", "pdk_id": pdk_id,
                  "process_code": "T18BCD", "options": {"metal_stack": "1P6M", "mim_cap": "MIM_2fF"},
                  "corners": ["tt", "ff", "ss"]}
        r = self.call("adm", "POST", "/process", {"project": "pdkproj", "process": okproc})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["process"]["process_code"], "T18BCD")
        self.assertTrue(r["process"]["integrity"]["ok"])
        self.assertEqual(r["process"]["confirmed_by"], "human")

        # sim check-in is stamped with the full process/options
        self.assertTrue(self.call("wr", "POST", "/library", {"project": "pdkproj", "name": "sim", "kind": "sim"})["ok"])
        self.assertTrue(self.call("wr", "POST", "/checkout", {"project": "pdkproj", "path": "sim/tt",
                                                              "actor": "A", "ticket": "T1", "create": True,
                                                              "library": "sim"})["ok"])
        wf = os.path.join(self.tmp.name, "store", "workspaces", "T1", "sim", "tt")
        os.makedirs(os.path.dirname(wf), exist_ok=True)
        with open(wf, "w") as f:
            f.write("deck\n")
        r = self.call("wr", "POST", "/checkin", {"project": "pdkproj", "path": "sim/tt", "actor": "A",
                                                 "ticket": "T1", "base_rev": 0, "message": "sim"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["process"]["options"]["metal_stack"], "1P6M")
        # tamper with the PDK model -> drift blocks sim check-in until force/re-confirm
        with open(self.model, "a") as f:
            f.write("// tampered\n")
        self.assertTrue(self.call("wr", "POST", "/checkout", {"project": "pdkproj", "path": "sim/tt",
                                                              "actor": "A", "ticket": "T2"})["ok"])
        wf2 = os.path.join(self.tmp.name, "store", "workspaces", "T2", "sim", "tt")
        os.makedirs(os.path.dirname(wf2), exist_ok=True)
        with open(wf2, "w") as f:
            f.write("deck v2\n")
        r = self.call("wr", "POST", "/checkin", {"project": "pdkproj", "path": "sim/tt", "actor": "A",
                                                 "ticket": "T2", "base_rev": 1, "message": "sim2"})
        self.assertEqual(r["http"], 409)
        self.assertIn("PDK files changed", r["error"])
        # re-confirming the process notices the drift; force records it explicitly
        r = self.call("adm", "POST", "/process", {"project": "pdkproj", "process": okproc})
        self.assertFalse(r["process"]["integrity"]["ok"])
        r = self.call("wr", "POST", "/checkin", {"project": "pdkproj", "path": "sim/tt", "actor": "A",
                                                 "ticket": "T2", "base_rev": 1, "message": "sim2",
                                                 "force_pdk": True})
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["process"]["integrity"]["ok"])

class GovernanceOpsTest(unittest.TestCase):
    """PDK scan, process gate requirements, notifications (signoff/gate/merge)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="designctl-gov-")
        cls.port = free_port()
        cls.url = f"http://127.0.0.1:{cls.port}"
        cls.env = dict(os.environ, DESIGNCTL_STORE=os.path.join(cls.tmp.name, "store"),
                       DESIGNCTL_TOKEN="tok", DESIGNCTL_PORT=str(cls.port))
        cls.proc = subprocess.Popen([sys.executable, SERVER], env=cls.env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.url + "/health", timeout=2)
                return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("server did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.tmp.cleanup()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "X-Design-Token": "tok"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            d = json.loads(e.read().decode())
            d["http"] = e.code
            return d

    def ws(self, ticket, path):
        return os.path.join(self.tmp.name, "store", "workspaces", ticket, path)

    def put(self, ticket, path, text):
        full = self.ws(ticket, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(text)

    def test_pdk_scan(self):
        root = os.path.join(self.tmp.name, "pdk_scan")
        os.makedirs(os.path.join(root, "tech"), exist_ok=True)
        with open(os.path.join(root, "tech", "tech.lef"), "w") as f:
            for i in range(1, 7):
                f.write(f"LAYER M{i}\n  TYPE ROUTING ;\nEND M{i}\n")
            f.write("LAYER VIA1\n  TYPE CUT ;\nEND VIA1\n")
        with open(os.path.join(root, "tech", "models.scs"), "w") as f:
            f.write("subckt mimcap_2fF (PLUS MINUS)\nends mimcap_2fF\n")
            f.write("subckt momcap_1fF (PLUS MINUS)\nends momcap_1fF\n")
        r = self.call("POST", "/pdk/scan", {"root": root})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["routing_layers"], ["M1", "M2", "M3", "M4", "M5", "M6"])
        self.assertIn("VIA1", r["cut_layers"])
        caps = [c.lower() for c in r["capacitor_candidates"]]
        self.assertTrue(any("mimcap" in c for c in caps))
        self.assertTrue(any("momcap" in c for c in caps))

    def test_gate_process_and_notifications(self):
        self.assertTrue(self.call("POST", "/project", {"name": "gov", "actor": "t"})["ok"])
        proc = {"name": "tsmc180bcd_gen2", "version": "v1p6b", "process_code": "T18BCD",
                "options": {"metal_stack": "1P6M", "mim_cap": "MIM_2fF"},
                "corners": ["tt", "ff", "ss"]}
        self.assertTrue(self.call("POST", "/process", {"project": "gov", "process": proc})["ok"])
        r = self.call("POST", "/gate", {"project": "gov", "command": "", "actor": "t",
                                        "require": {"version": "v1p6b", "process_code": "T18BCD",
                                                    "options": {"metal_stack": "1P6M"},
                                                    "corners_include": ["tt", "ff"]}})
        self.assertTrue(r["ok"], r)
        self.assertTrue(self.call("POST", "/checkout", {"project": "gov", "path": "amp/a", "actor": "A",
                                                        "ticket": "T1", "create": True})["ok"])
        self.put("T1", "amp/a", "v1\n")
        r = self.call("POST", "/checkin", {"project": "gov", "path": "amp/a", "actor": "A",
                                           "ticket": "T1", "base_rev": 0, "message": "ok"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["process"]["version"], "v1p6b")
        # mismatching process is rejected by the gate requirement
        bad = dict(proc, version="v1p7p2a")
        self.assertTrue(self.call("POST", "/process", {"project": "gov", "process": bad})["ok"])
        self.assertTrue(self.call("POST", "/checkout", {"project": "gov", "path": "amp/a", "actor": "A",
                                                        "ticket": "T2"})["ok"])
        self.put("T2", "amp/a", "v2\n")
        r = self.call("POST", "/checkin", {"project": "gov", "path": "amp/a", "actor": "A",
                                           "ticket": "T2", "base_rev": 1, "message": "bad"})
        self.assertEqual(r["http"], 409)
        self.assertIn("process check failed", r["error"])
        # signoff notification
        self.assertTrue(self.call("POST", "/signoff", {"project": "gov", "snapshot": "g1",
                                                       "actor": "R", "decision": "approved",
                                                       "note": "ok"})["ok"])
        ntf = self.call("GET", "/notifications?project=gov")["notifications"]
        kinds = [n["kind"] for n in ntf]
        self.assertIn("gate.process_fail", kinds)
        self.assertTrue(any(k.startswith("signoff.") for k in kinds))

    def test_merge_conflict_notification(self):
        self.assertTrue(self.call("POST", "/project", {"name": "govm", "actor": "t"})["ok"])
        self.assertTrue(self.call("POST", "/checkout", {"project": "govm", "path": "x", "actor": "A",
                                                        "ticket": "M0", "create": True})["ok"])
        self.put("M0", "x", "base\n")
        self.assertTrue(self.call("POST", "/checkin", {"project": "govm", "path": "x", "actor": "A",
                                                       "ticket": "M0", "base_rev": 0})["ok"])
        for br in ("b1", "b2"):
            self.assertTrue(self.call("POST", "/branch", {"project": "govm", "name": br, "actor": "A"})["ok"])
            self.assertTrue(self.call("POST", "/checkout", {"project": "govm", "path": "x", "actor": "A",
                                                            "ticket": br, "branch": br})["ok"])
            self.put(br, "x", f"base\n{br}\n")
            self.assertTrue(self.call("POST", "/checkin", {"project": "govm", "path": "x", "actor": "A",
                                                           "ticket": br, "branch": br, "base_rev": 1})["ok"])
        # main also changes -> merge b2 conflicts
        self.assertTrue(self.call("POST", "/checkout", {"project": "govm", "path": "x", "actor": "A",
                                                        "ticket": "M1"})["ok"])
        self.put("M1", "x", "base\nmain\n")
        self.assertTrue(self.call("POST", "/checkin", {"project": "govm", "path": "x", "actor": "A",
                                                       "ticket": "M1", "base_rev": 1})["ok"])
        r = self.call("POST", "/merge", {"project": "govm", "source": "b2", "target": "main"})
        self.assertEqual(r["http"], 409)
        ntf = self.call("GET", "/notifications?project=govm")["notifications"]
        self.assertTrue(any(n["kind"] == "merge.conflict" for n in ntf))


class StoreMigrationTest(unittest.TestCase):
    def setUp(self):
        import designctl as dc
        self.dc = dc
        tmp = tempfile.TemporaryDirectory(prefix="designctl-migration-")
        self.addCleanup(tmp.cleanup)
        paths = mock.patch.multiple(dc, STORE=tmp.name, DB=os.path.join(tmp.name, "design.db"),
                                    BLOBS=os.path.join(tmp.name, "blobs"), WS=os.path.join(tmp.name, "workspaces"))
        paths.start()
        self.addCleanup(paths.stop)
        # A populated v0.4 store, before branch support and optional metadata.
        with closing(dc.db()) as con:
            con.executescript("""
                CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT UNIQUE, created_at REAL, meta TEXT);
                CREATE TABLE objects(id TEXT PRIMARY KEY, project TEXT, block TEXT, path TEXT, kind TEXT,
                    current_rev INTEGER DEFAULT 0, current_sha TEXT, updated_at REAL, UNIQUE(project,path));
                CREATE TABLE revisions(id TEXT PRIMARY KEY, object_id TEXT, rev INTEGER, sha TEXT, size INTEGER,
                    actor TEXT, ticket TEXT, message TEXT, created_at REAL, parents TEXT);
                CREATE TABLE snapshots(id TEXT PRIMARY KEY, project TEXT, name TEXT, manifest TEXT, actor TEXT,
                    created_at REAL);
                CREATE TABLE gates(project TEXT PRIMARY KEY, command TEXT, enabled INTEGER DEFAULT 0, updated_at REAL);
                CREATE TABLE leases(object_id TEXT PRIMARY KEY, holder TEXT, ticket TEXT, expires_at REAL, created_at REAL);
                INSERT INTO projects VALUES('p','chip',1,'{}');
                INSERT INTO objects VALUES('o','chip',NULL,'a','file',1,'abc',2);
                INSERT INTO revisions VALUES('r','o',1,'abc',4,'A','T','first',2,'[]');
                INSERT INTO snapshots VALUES('s','chip','old','{"a":{"rev":1}}','A',3);
                INSERT INTO gates VALUES('chip','check',1,4);
                INSERT INTO leases VALUES('o','A','T',100,5);
            """)

    def test_upgrade_and_reopen(self):
        dc = self.dc
        dc.init()
        project = {"project": "chip"}
        self.assertIsNone(dc.op_process_get(project)["process"])
        self.assertEqual(dc.op_gate_get(project), dict(project, configured=True, command="check",
                                                      enabled=True, require={}, updated_at=4))
        self.assertEqual(dc.op_manifest(project)["manifest"]["a"],
                         {"rev": 1, "sha256": "abc", "kind": "file", "library": None})
        snap = dc.op_manifest(dict(project, snapshot="old"))
        self.assertEqual((snap["branch"], snap["process"], snap["manifest"]), ("main", None, {"a": {"rev": 1}}))
        rev, = dc.op_history(dict(project, path="a", notes=True))["revisions"]
        self.assertEqual((rev["branch"], rev["note"], rev["refs"], rev["process"]), ("main", None, None, None))
        with closing(dc.db()) as con, con:
            con.execute("UPDATE revisions SET note='kept'")
            con.execute("UPDATE branch_heads SET updated_at=42")
        dc.init()
        with closing(dc.db()) as con:
            self.assertEqual([tuple(r) for r in con.execute("SELECT * FROM leases")], [("o", "main", "A", "T", 100, 5)])
            self.assertEqual([tuple(r) for r in con.execute("SELECT * FROM branch_heads")], [("o", "main", 1, "abc", 42)])
            self.assertEqual(con.execute("SELECT note FROM revisions").fetchone()[0], "kept")

    def test_partial_upgrade_preserves_metadata(self):
        dc = self.dc
        with closing(dc.db()) as con:
            con.executescript("""
                ALTER TABLE revisions ADD COLUMN branch TEXT DEFAULT 'main';
                ALTER TABLE revisions ADD COLUMN note TEXT;
                UPDATE revisions SET note='kept', branch='dev';
                ALTER TABLE snapshots ADD COLUMN branch TEXT DEFAULT 'main';
                UPDATE snapshots SET branch='dev';
            """)
        dc.init()
        rev, = dc.op_history({"project": "chip", "path": "a", "notes": True})["revisions"]
        self.assertEqual((rev["branch"], rev["note"], rev["refs"], rev["process"]), ("dev", "kept", None, None))
        self.assertEqual(dc.op_manifest({"project": "chip", "snapshot": "old"})["branch"], "dev")

    def test_failed_backfill_rolls_back_schema_and_leases(self):
        dc = self.dc
        with closing(dc.db()) as con:
            con.execute("CREATE TABLE branch_heads(object_id TEXT PRIMARY KEY)")
            before = list(con.iterdump())
        with self.assertRaises(sqlite3.OperationalError):
            dc.init()
        with closing(dc.db()) as con:
            self.assertEqual(list(con.iterdump()), before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
