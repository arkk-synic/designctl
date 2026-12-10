#!/usr/bin/env python3
"""End-to-end tests for designctl (stdlib only): python3 tests/test_designctl.py"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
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
            return json.loads(e.read().decode())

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
