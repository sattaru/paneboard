"""/api/terminals* routes in serve.py. Stdlib only, no network, ephemeral ports, temp dirs.

No real CLI is ever launched: the route tests use a fake backend; one end-to-end test runs `sys.executable -u -c <echo
loop>` through a generic config adapter in a temp repo and checks the child is gone afterwards.
"""
import atexit
import base64
import http.client
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from paneboard import safety  # noqa: E402
if "PANEBOARD_DATA_DIR" not in os.environ:
    _DATA_TMP = tempfile.mkdtemp(prefix="paneboard-test-data-")  # never the checkout or the real data folder
    atexit.register(shutil.rmtree, _DATA_TMP, True)
    os.environ["PANEBOARD_DATA_DIR"] = _DATA_TMP
from paneboard import server as serve  # noqa: E402
from paneboard import sessions  # noqa: E402

HOME = os.path.expanduser("~")
_ACL = []


def setUpModule():
    _ACL.append(safety.RESTRICT_KEY_ACL)  # temp audit logs: skip the per-key icacls spawn (covered elsewhere)
    safety.RESTRICT_KEY_ACL = False


def tearDownModule():
    if _ACL:
        safety.RESTRICT_KEY_ACL = _ACL.pop()


def wait_for(fn, timeout=10.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


class FakeProc:  # same shape as tests/test_sessions.py
    def __init__(self, mode="pty"):
        self.mode = mode
        self.q = queue.Queue()
        self.written = []
        self.code = None
        self.pid = 424242
        self.done = threading.Event()

    def emit(self, b):
        self.q.put(b)

    def read(self, n=4096):
        return self.q.get() or b""

    def write(self, d):
        self.written.append(d)

    def resize(self, cols, rows):
        return True

    def interrupt(self):
        pass

    def poll(self):
        return self.code

    def wait(self, timeout=None):
        self.done.wait(timeout)
        return self.code

    def _end(self, code):
        if self.code is None:
            self.code = code
            self.done.set()
            self.q.put(b"")

    def terminate(self):
        self._end(-15)

    def kill(self):
        self._end(-9)

    def close(self):
        pass


class FakeBackend:
    def __init__(self, mode="pty"):
        self.mode = mode
        self.spawned = []

    def spawn(self, argv, cwd, env, cols=120, rows=32):
        p = FakeProc(self.mode)
        self.spawned.append({"argv": argv, "cwd": cwd, "env": env, "proc": p})
        return p


class _TestServer(ThreadingHTTPServer):
    allow_reuse_address = False  # Windows: never share a port
    daemon_threads = True


class _ShortTimeoutHandler(serve.Handler):
    timeout = 1


class Base(unittest.TestCase):
    """One server per class on port 0; serve's module globals are patched and restored."""
    handler = serve.Handler
    enabled = True

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="dock-term-")
        cls.alpha = os.path.join(cls.tmp, "ws", "alpha")
        cls.beta = os.path.join(cls.tmp, "ws", "beta")
        cls.other = os.path.join(cls.tmp, "elsewhere")
        for d in (cls.alpha, cls.beta, cls.other):
            os.makedirs(d)
        cls._old = (serve.TERMINALS_ENABLED, serve.TERM_FACTORY, serve.TERM_CFG, list(serve.REPOS),
                    set(serve.ALLOWED_ORIGINS), serve._term["mgr"], serve.log)
        serve.log = lambda msg: None  # keep test output quiet
        serve.TERMINALS_ENABLED = cls.enabled
        serve.TERM_CFG = {"appTiles": [{"name": "Grok", "url": "https://grok.com"},
                                       {"name": "Bad", "url": "javascript:alert(1)"},
                                       {"name": "Creds", "url": "https://u:p@example.com"},
                                       {"name": "Ftp", "url": "ftp://example.com"},
                                       {"name": "Muse", "url": "https://example.com/muse"}]}
        serve.REPOS[:] = [cls.alpha, cls.beta]
        serve._term["mgr"] = None
        cls.srv = _TestServer(("127.0.0.1", 0), cls.handler)
        cls.port = cls.srv.server_address[1]
        serve.ALLOWED_ORIGINS.update({"http://127.0.0.1:%d" % cls.port, "http://localhost:%d" % cls.port})
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.token = cls.call("GET", "/api/csrf")[1]["token"]
        cls.bodies = []

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.thread.join(5)
        serve.term_shutdown()
        (serve.TERMINALS_ENABLED, serve.TERM_FACTORY, serve.TERM_CFG, repos, origins, serve._term["mgr"],
         serve.log) = cls._old
        serve.REPOS[:] = repos
        serve.ALLOWED_ORIGINS.clear()
        serve.ALLOWED_ORIGINS.update(origins)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def call(cls, method, path, body=None, token=True, headers=None, raw=None, ctype="application/json"):
        c = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=30)
        h = dict(headers or {})
        data = raw
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        if data is not None and ctype:
            h["Content-Type"] = ctype
        if token and method != "GET" and getattr(cls, "token", None):
            h["X-Dock-Token"] = cls.token
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        text = r.read().decode("utf-8", "replace")
        c.close()
        if path != "/api/csrf":
            cls.bodies.append(text)
        try:
            obj = json.loads(text)
        except ValueError:
            obj = None
        return r.status, obj, r.getheader("Cache-Control")

    def assertNoPaths(self):
        for b in self.bodies:
            for p in (HOME, HOME.replace("\\", "/"), HOME.replace("\\", "\\\\"), self.tmp, self.tmp.replace("\\", "\\\\")):
                self.assertNotIn(p, b)


class DisabledTests(Base):
    enabled = False

    def setUp(self):
        self.made = []
        serve.TERM_FACTORY = lambda: self.made.append(1)

    def test_status_says_disabled(self):
        st, b, cc = self.call("GET", "/api/terminals/status")
        self.assertEqual(st, 200)
        self.assertEqual(cc, "no-store")
        self.assertFalse(b["enabled"])
        self.assertEqual(b["adapters"], [])
        self.assertEqual(b["repos"], [])
        self.assertEqual(b["appTiles"], [])
        self.assertIn("PANEBOARD_TERMINALS=1", b["howToEnable"])

    def test_every_other_route_404_and_nothing_created(self):
        for m, p, body in (("GET", "/api/terminals", None), ("GET", "/api/terminals/audit", None),
                           ("GET", "/api/terminals/fake-1/read?since=0", None), ("GET", "/api/terminals/whatever", None),
                           ("GET", "/api/terminals/fake-1/poll_in", None),
                           ("POST", "/api/terminals", {"adapter": "shell:fake", "repo": "r0000000000"}),
                           ("POST", "/api/terminals/killswitch", {"action": "trip"}),
                           ("POST", "/api/terminals/fake-1/send", {"text": "ls"}),
                           ("POST", "/api/terminals/fake-1/approve", {"action": "approve"}),
                           ("POST", "/api/terminals/broadcast", {"sids": ["fake-1"], "text": "ls"}),
                           ("POST", "/api/terminals/relay", {"from_sid": "fake-1", "to_sid": "fake-2", "mode": "commit"}),
                           ("POST", "/api/terminals/attach", {"adapter": "wrap"}),
                           ("POST", "/api/terminals/fake-1/push", {"data": "hi"}),
                           ("POST", "/api/terminals/fake-1/detach", {"exit_code": 0}),
                           ("POST", "/api/terminals/fake-1/kill", {})):
            st, b, _ = self.call(m, p, body)
            self.assertEqual((st, b["error"]), (404, "terminals_disabled"), (m, p))
        st, b, _ = self.call("POST", "/api/terminals", {"adapter": "x"}, token=False)
        self.assertEqual(st, 404)
        self.assertEqual(self.made, [])
        self.assertIsNone(serve._term["mgr"])

    def test_existing_pages_still_work(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/")
        r = c.getresponse()
        r.read()
        c.close()
        self.assertEqual(r.status, 200)
        self.assertEqual(self.call("GET", "/api/calendars")[0], 200)


class EnabledTests(Base):
    def setUp(self):
        serve.term_shutdown()
        serve._term["mgr"] = None
        self.audit_dir = tempfile.mkdtemp(prefix="dock-term-audit-")
        self.backend = FakeBackend()
        self.ks = safety.KillSwitch()
        self.max_sessions = 8
        exe = sys.executable

        def factory():
            settings = sessions.TerminalSettings(workspace_roots=list(serve.REPOS), max_sessions=self.max_sessions,
                                                 kill_grace=0.5, idle_after=0.2)
            ads = {"shell:fake": sessions.Adapter("shell:fake", "fake shell", "shell", (exe,)),
                   "claude": sessions.Adapter("claude", "Claude Code", "agent", (exe,), options={"model": "--model"}),
                   "missing": sessions.Adapter("missing", "Missing tool", "tool", ("no-such-binary-dock-xyz",))}
            return sessions.SessionManager(settings, audit=safety.AuditLog(os.path.join(self.audit_dir, "a.jsonl")),
                                           flag=lambda: serve.TERMINALS_ENABLED, backend=self.backend,
                                           kill_switch=self.ks, adapters=ads, tokens=safety.ConfirmTokens(ttl=60))
        serve.TERM_FACTORY = factory

    def tearDown(self):
        serve.term_shutdown()
        serve._term["mgr"] = None
        shutil.rmtree(self.audit_dir, ignore_errors=True)

    def repo_ids(self):
        b = self.call("GET", "/api/terminals/status")[1]
        return {r["name"]: r["id"] for r in b["repos"]}

    def launch(self, adapter="shell:fake", repo="alpha"):
        st, b, _ = self.call("POST", "/api/terminals", {"adapter": adapter, "repo": self.repo_ids()[repo]})
        self.assertEqual(st, 201, b)
        return b["session"]

    def test_status_enabled(self):
        st, b, cc = self.call("GET", "/api/terminals/status")
        self.assertEqual((st, cc), (200, "no-store"))
        self.assertTrue(b["enabled"])
        self.assertIsNone(b["howToEnable"])
        self.assertIn(b["mode"], ("pipe", "pty"))
        ads = {a["id"]: a for a in b["adapters"]}
        self.assertEqual(ads["shell:fake"]["mode"], "strict")
        self.assertEqual(ads["claude"]["mode"], "heuristic")
        self.assertTrue(ads["shell:fake"]["installed"])
        self.assertFalse(ads["missing"]["installed"])
        self.assertEqual(sorted(r["name"] for r in b["repos"]), ["alpha", "beta"])
        for r in b["repos"]:
            self.assertRegex(r["id"], r"^r[0-9a-f]{10}$")
        self.assertEqual([t["name"] for t in b["appTiles"]], ["Grok", "Muse"])
        self.assertEqual(b["limits"], {"maxSessions": 8, "bufferKb": 256})
        self.assertFalse(b["killSwitch"]["tripped"])
        self.assertEqual(self.repo_ids(), self.repo_ids())  # stable ids
        self.assertNoPaths()

    def test_launch_list_read_kill(self):
        s = self.launch()
        self.assertEqual(set(s), {"id", "adapter", "name", "repo", "status", "exit_code", "created", "next_seq",
                                  "waitingPrompt", "promptHash"})
        self.assertEqual((s["waitingPrompt"], s["promptHash"]), ("", ""))
        self.assertEqual(s["repo"], self.repo_ids()["alpha"])
        self.assertEqual(os.path.normcase(self.backend.spawned[0]["cwd"]), os.path.normcase(os.path.realpath(self.alpha)))
        st, b, _ = self.call("GET", "/api/terminals")
        self.assertEqual([x["id"] for x in b["sessions"]], [s["id"]])
        self.backend.spawned[0]["proc"].emit(b"hello world\n")
        got = wait_for(lambda: [c for c in self.call("GET", "/api/terminals/%s/read?since=0" % s["id"])[1]["chunks"]
                                if "hello world" in c["data"]])
        self.assertTrue(got)
        b = self.call("GET", "/api/terminals/%s/read?since=0" % s["id"])[1]
        self.assertEqual(set(b), {"chunks", "next_seq", "truncated", "status", "exit_code", "screen"})
        # The rendered screen: rows x cols, the printed line on row 0, cursor below it, no cwd / path keys.
        scr = b["screen"]
        self.assertEqual(set(scr), {"lines", "cursor", "rows", "cols", "alt", "cursor_visible"})
        self.assertEqual(scr["lines"][0], "hello world")
        self.assertEqual(len(scr["lines"]), scr["rows"])
        self.assertEqual(self.call("GET", "/api/terminals/%s/read?since=%d" % (s["id"], b["next_seq"]))[1]["chunks"], [])
        st, b, _ = self.call("POST", "/api/terminals/%s/kill" % s["id"], {})
        self.assertEqual((st, b), (200, {"killed": True}))
        b = wait_for(lambda: (lambda r: r if r["status"] == "exited" else None)(
            self.call("GET", "/api/terminals/%s/read?since=0" % s["id"])[1]))
        self.assertEqual(b["status"], "exited")
        self.assertIsNotNone(b["exit_code"])
        self.assertNoPaths()

    def test_cwd_cannot_be_influenced_by_the_client(self):
        rid = self.repo_ids()["alpha"]
        for body in ({"adapter": "shell:fake", "repo": rid, "cwd": self.other},
                     {"adapter": "shell:fake", "repo": rid, "argv": ["evil"]},
                     {"adapter": "shell:fake", "repo": rid, "env": {"X": "1"}},
                     {"adapter": "shell:fake", "repo": self.other},
                     {"adapter": "shell:fake", "repo": "../elsewhere"},
                     {"adapter": "shell:fake", "repo": "C:\\"},
                     {"adapter": "shell:fake", "repo": "r" + "0" * 10},
                     {"adapter": "shell:fake", "repo": rid + "\n"},
                     {"adapter": "shell:fake", "repo": rid, "opts": {"cwd": self.other}},
                     {"adapter": "claude", "repo": rid, "opts": {"model": "--dangerous"}},
                     {"adapter": "shell:fake", "repo": rid, "opts": ["x"]},
                     {"adapter": "/bin/sh", "repo": rid},
                     {"adapter": "nope", "repo": rid},
                     {"adapter": "grok", "repo": rid}):
            st, b, _ = self.call("POST", "/api/terminals", body)
            self.assertEqual(st, 400, (body, b))
            self.assertEqual(set(b), {"error", "message"})
        self.assertEqual(self.backend.spawned, [])
        st, b, _ = self.call("POST", "/api/terminals", {"adapter": "missing", "repo": rid})
        self.assertEqual((st, b["error"]), (409, "adapter_missing"))

    def test_unknown_opts_keys_rejected(self):
        rid = self.repo_ids()["alpha"]
        for body in ({"adapter": "shell:fake", "repo": rid, "opts": {"cwd": "C:/"}},
                     {"adapter": "claude", "repo": rid, "opts": {"model": "x", "cwd": "C:/"}},
                     {"adapter": "claude", "repo": rid, "opts": {"zzz": "1"}},
                     {"adapter": "shell:fake", "repo": rid, "opts": {"model": "x"}}):
            st, b, _ = self.call("POST", "/api/terminals", body)
            self.assertEqual((st, b.get("error")), (400, "bad_option"), (body, b))
        self.assertEqual(self.backend.spawned, [])
        for body in ({"adapter": "shell:fake", "repo": rid, "opts": {}},
                     {"adapter": "shell:fake", "repo": rid, "opts": {"cols": 100, "rows": 30}},
                     {"adapter": "claude", "repo": rid, "opts": {"model": "sonnet"}}):
            st, b, _ = self.call("POST", "/api/terminals", body)
            self.assertEqual(st, 201, (body, b))

    def test_key_passthrough_when_interrupt_fails(self):
        self.backend.mode = "pipe"
        s = self.launch()
        proc = self.backend.spawned[0]["proc"]
        proc.interrupt = lambda: False
        url = "/api/terminals/%s/key" % s["id"]
        st, b, _ = self.call("POST", url, {"key": "ctrl-c"})
        self.assertEqual(st, 200)  # a failed delivery is not an HTTP error
        self.assertEqual(b, {"ok": True, "sent": False, "delivered": False, "reason": "interrupt_unavailable"})
        proc.interrupt = lambda: True
        st, b, _ = self.call("POST", url, {"key": "ctrl-c"})
        self.assertEqual((st, b["delivered"], b["reason"]), (200, True, None))
        self.assertEqual(self.call("POST", url, {"key": "f13"})[0], 400)
        for k in ("cwd", "cwd_shown", "path"):
            self.assertNotIn(k, s)

    def test_send_confirm_deny_block_key(self):
        s = self.launch()
        proc = self.backend.spawned[0]["proc"]
        url = "/api/terminals/%s/" % s["id"]
        self.assertEqual(self.call("POST", url + "send", {"text": "git status"})[1], {"sent": True})
        st, b, _ = self.call("POST", url + "send", {"text": "npm install"})
        self.assertEqual(st, 200)
        self.assertTrue(b["needs_confirm"])
        self.assertEqual(set(b), {"needs_confirm", "token", "level", "severity", "reasons", "preview", "expires_in"})
        self.assertEqual(b["level"], "confirm")
        self.assertEqual(b["severity"], "medium")
        st, b2, _ = self.call("POST", url + "send", {"text": "npm install", "confirm_token": b["token"]})
        self.assertEqual((st, b2), (200, {"sent": True}))
        self.assertIn("npm install\r", proc.written)  # fake backend is pty mode: enter is \r
        st, bh, _ = self.call("POST", url + "send", {"text": "git push --force"})
        self.assertEqual(st, 200)
        self.assertTrue(bh["needs_confirm"])
        self.assertEqual((bh["level"], bh["severity"]), ("confirm", "high"))
        self.assertEqual(self.call("POST", url + "deny", {"token": bh["token"]})[1], {"denied": True})
        b = self.call("POST", url + "send", {"text": "npm install"})[1]
        self.assertEqual(self.call("POST", url + "deny", {"token": b["token"]})[1], {"denied": True})
        st, b3, _ = self.call("POST", url + "send", {"text": "npm install", "confirm_token": b["token"]})
        self.assertEqual((st, b3["error"]), (409, "bad_token"))
        st, b, _ = self.call("POST", url + "send", {"text": "rm -rf /"})
        self.assertEqual((st, b["error"]), (403, "blocked"))
        self.assertTrue(b["reasons"])
        self.assertEqual(self.call("POST", url + "send", {"text": "x" * (8 * 1024 + 1)})[0], 400)
        self.assertEqual(self.call("POST", url + "send", {"text": "ls", "enter": "yes"})[0], 400)
        st, kb, _ = self.call("POST", url + "key", {"key": "ctrl-c"})
        self.assertEqual((st, kb), (200, {"ok": True, "sent": True, "delivered": True, "reason": None}))
        self.assertEqual(self.call("POST", url + "key", {"key": "f13"})[0], 400)
        b = self.call("POST", url + "send", {"text": "export TOKEN=ghp_" + "a" * 36})[1]
        if b.get("needs_confirm"):
            self.assertNotIn("ghp_" + "a" * 36, b["preview"])

    def test_secret_in_output_never_reaches_read(self):
        s = self.launch()
        secret = "ghp_" + "Ab3" * 12
        self.backend.spawned[0]["proc"].emit(("leak " + secret + " done\n").encode())
        got = wait_for(lambda: (lambda t: t if "done" in t else None)("".join(c["data"] for c in self.call(
            "GET", "/api/terminals/%s/read?since=0" % s["id"])[1]["chunks"])))
        self.assertIn("done", got)
        self.assertNotIn(secret, got)
        for b in self.bodies:
            self.assertNotIn(secret, b)

    def test_killswitch_and_audit(self):
        s = self.launch()
        rid = self.repo_ids()["alpha"]
        st, b, _ = self.call("POST", "/api/terminals/killswitch", {"action": "trip", "reason": "test\ntrip"})
        self.assertEqual(st, 200)
        self.assertEqual(b["killSwitch"], {"tripped": True, "reason": "test trip"})
        self.assertTrue(self.call("GET", "/api/terminals/status")[1]["killSwitch"]["tripped"])
        st, b, _ = self.call("POST", "/api/terminals", {"adapter": "shell:fake", "repo": rid})
        self.assertEqual((st, b["error"]), (423, "kill_switch"))
        st, b, _ = self.call("POST", "/api/terminals/%s/send" % s["id"], {"text": "ls"})
        self.assertEqual(st, 423)
        self.assertIsNotNone(self.backend.spawned[0]["proc"].poll())  # trip killed the live session
        self.assertEqual(self.call("POST", "/api/terminals/killswitch", {"action": "explode"})[0], 400)
        self.assertEqual(self.call("POST", "/api/terminals/killswitch", {"action": "trip", "reason": "x" * 201})[0], 400)
        st, b, _ = self.call("POST", "/api/terminals/killswitch", {"action": "reset"})
        self.assertEqual(b["killSwitch"], {"tripped": False, "reason": ""})
        self.launch()
        st, b, _ = self.call("GET", "/api/terminals/audit?n=5000")
        self.assertEqual(st, 200)
        self.assertLessEqual(len(b["rows"]), 200)
        self.assertTrue(b["verify"]["ok"], b["verify"])
        acts = [r["action"] for r in b["rows"]]
        self.assertIn("killsw", acts)
        self.assertIn("launch", acts)
        self.assertTrue(any(r["action"] == "killsw" and "reset" in str(r.get("reason")) for r in b["rows"]))
        self.assertEqual(len(self.call("GET", "/api/terminals/audit?n=2")[1]["rows"]), 2)
        self.assertEqual(self.call("GET", "/api/terminals/audit?n=abc")[0], 200)
        self.assertNoPaths()

    def test_capacity_429(self):
        self.max_sessions = 2
        self.launch()
        self.launch(repo="beta")
        st, b, _ = self.call("POST", "/api/terminals", {"adapter": "shell:fake", "repo": self.repo_ids()["alpha"]})
        self.assertEqual((st, b["error"]), (429, "capacity"))

    def test_csrf_origin_size_method(self):
        s = self.launch()
        posts = ["/api/terminals", "/api/terminals/killswitch"] + ["/api/terminals/%s/%s" % (s["id"], a)
                                                                    for a in ("send", "deny", "key", "kill")]
        for p in posts:
            st, b, _ = self.call("POST", p, {}, token=False)
            self.assertEqual((st, b["error"]), (403, "forbidden"), p)
            st, b, _ = self.call("POST", p, {}, headers={"Origin": "http://evil.example"})
            self.assertEqual(st, 403, p)
            st, b, _ = self.call("POST", p, raw=b"{" + b" " * (17 * 1024) + b"}")
            self.assertEqual(st, 413, p)
            st, b, _ = self.call("POST", p, raw=b"text=1", ctype="application/x-www-form-urlencoded")
            self.assertEqual(st, 415, p)
            for m in ("PUT", "DELETE", "PATCH"):
                self.assertEqual(self.call(m, p, {})[0], 405, (m, p))
        st, b, _ = self.call("GET", "/api/terminals", headers={"Origin": "http://evil.example"})
        self.assertEqual(st, 403)
        st, b, _ = self.call("GET", "/api/terminals", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st, 403)
        self.assertEqual(self.call("GET", "/api/terminals/killswitch")[0], 405)
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", "/api/terminals", headers={"Host": "evil.example"})
        self.assertEqual(c.getresponse().status, 403)
        c.close()
        self.assertIsNone(self.backend.spawned[0]["proc"].poll())  # none of the refused calls killed it

    def test_bad_sid_and_since(self):
        s = self.launch()
        for sid in ("BAD", "a" * 41, "..", "-x", "x%0a", "fake-1%2f..", "x_y"):
            st, b, _ = self.call("GET", "/api/terminals/%s/read?since=0" % sid)
            self.assertIn(st, (400, 404), sid)
            st, b, _ = self.call("POST", "/api/terminals/%s/kill" % sid, {})
            self.assertIn(st, (400, 404), sid)
        self.assertEqual(self.call("GET", "/api/terminals/nope-9/read")[0], 404)
        self.assertEqual(self.call("POST", "/api/terminals/nope-9/kill", {})[0], 404)
        base = "/api/terminals/%s/read" % s["id"]
        for q in ("?since=-1", "?since=abc", "?since=1e5", "?since=" + "9" * 30, "?since=%d" % ((1 << 62) + 1),
                  "?since=1&since=2", "?since="):
            self.assertEqual(self.call("GET", base + q)[0], 400, q)
        self.assertEqual(self.call("GET", base + "?since=%d" % (1 << 62))[0], 200)
        self.assertEqual(self.call("GET", base)[0], 200)


class TimeoutAndMcpTests(Base):
    handler = _ShortTimeoutHandler
    enabled = False

    def test_stalled_body_is_dropped(self):
        t0 = time.monotonic()
        s = socket.create_connection(("127.0.0.1", self.port), timeout=20)
        try:
            s.sendall(("PUT /api/state HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\n"
                       "X-Dock-Token: %s\r\nContent-Length: 4096\r\n\r\n{" % (self.port, self.token)).encode())
            data = b""
            while True:
                try:
                    chunk = s.recv(4096)
                except (ConnectionResetError, ConnectionAbortedError):
                    break
                if not chunk:
                    break
                data += chunk
        finally:
            s.close()
        took = time.monotonic() - t0
        self.assertLess(took, 20)
        self.assertGreaterEqual(took, 0.5)
        self.assertNotIn(b"200 OK", data)

    def test_default_timeout_is_set(self):
        self.assertTrue(0 < serve.Handler.timeout <= 60)

    def test_mcp_cmd_rejects_trailing_newline(self):
        self.assertIsNone(serve.MCP_CMD.fullmatch("node\n"))
        self.assertIsNone(serve.MCP_CMD.match("node\n"))
        self.assertIsNotNone(serve.MCP_CMD.fullmatch("node"))
        st, b, _ = self.call("POST", "/api/mcp/check", {"command": "node\n"})
        self.assertEqual(st, 400)
        st, b, _ = self.call("POST", "/api/mcp/check", {"command": "definitely-not-a-cmd-xyz"})
        self.assertEqual(st, 200)
        self.assertFalse(b["found"])


ECHO = "import sys\nprint('ready', flush=True)\nfor line in sys.stdin:\n    print('echo:' + line.strip(), flush=True)\n"


class RealEndToEnd(Base):
    def setUp(self):
        serve.term_shutdown()
        serve._term["mgr"] = None
        self.audit_dir = tempfile.mkdtemp(prefix="dock-term-audit-")

        def factory():
            settings = sessions.TerminalSettings(
                workspace_roots=list(serve.REPOS), kill_grace=1.0, idle_after=0.2, backend="pipe",
                generic=[{"id": "echo", "label": "echo loop", "argv": [sys.executable, "-u", "-c", ECHO]}])
            return sessions.SessionManager(settings, audit=safety.AuditLog(os.path.join(self.audit_dir, "a.jsonl")),
                                           flag=lambda: serve.TERMINALS_ENABLED, kill_switch=safety.KillSwitch(),
                                           adapters={})
        serve.TERM_FACTORY = factory

    def tearDown(self):
        serve.term_shutdown()
        serve._term["mgr"] = None
        shutil.rmtree(self.audit_dir, ignore_errors=True)

    def test_python_child_launch_send_read_kill(self):
        deadline = time.monotonic() + 30
        rid = {r["name"]: r["id"] for r in self.call("GET", "/api/terminals/status")[1]["repos"]}["beta"]
        st, b, _ = self.call("POST", "/api/terminals", {"adapter": "generic:echo", "repo": rid})
        self.assertEqual(st, 201, b)
        sid = b["session"]["id"]
        proc = serve._term["mgr"]._sessions[sid].proc
        try:
            def text():
                return "".join(c["data"] for c in self.call("GET", "/api/terminals/%s/read?since=0" % sid)[1]["chunks"])
            self.assertIn("ready", wait_for(lambda: "ready" in text() and text(), timeout=max(1, deadline - time.monotonic())) or "")
            b = self.call("POST", "/api/terminals/%s/send" % sid, {"text": "ping"})[1]
            if b.get("needs_confirm"):  # strict mode: "ping" is not a read-only allowlisted command
                b = self.call("POST", "/api/terminals/%s/send" % sid, {"text": "ping", "confirm_token": b["token"]})[1]
            self.assertEqual(b, {"sent": True})
            out = wait_for(lambda: "echo:ping" in text() and text(), timeout=max(1, deadline - time.monotonic()))
            self.assertIn("echo:ping", out or "")
            self.assertEqual(self.call("POST", "/api/terminals/%s/kill" % sid, {})[1], {"killed": True})
            self.assertIsNotNone(wait_for(lambda: proc.poll() is not None, timeout=max(1, deadline - time.monotonic())))
            self.assertIsNotNone(proc.poll())
            self.assertLess(time.monotonic(), deadline)
            self.assertNoPaths()
        finally:
            if proc.poll() is None:
                proc.kill()


class Wave3RoutesTests(Base):
    """Tests covering all 7 Wave 3 terminal backend contracts."""

    def setUp(self):
        serve.term_shutdown()
        serve._term["mgr"] = None
        self.audit_dir = tempfile.mkdtemp(prefix="dock-wave3-audit-")
        self.audit_path = os.path.join(self.audit_dir, "paneboard-audit.jsonl")
        self.ks_path = safety.killswitch_path_for_audit(self.audit_path)
        self.backend = FakeBackend()
        self.max_sessions = 8
        self.idle_after = 0.15
        self.clock_now = [1000.0]
        self.use_real_clock = True
        exe = sys.executable

        def factory():
            settings = sessions.TerminalSettings(
                workspace_roots=list(serve.REPOS), max_sessions=self.max_sessions,
                kill_grace=0.5, idle_after=self.idle_after, send_rate=50,
            )
            ads = {
                "shell:fake": sessions.Adapter("shell:fake", "fake shell", "shell", (exe,)),
                "shell:bash": sessions.Adapter("shell:bash", "bash", "shell", (exe,)),
                "shell:pwsh": sessions.Adapter("shell:pwsh", "PowerShell 7", "shell", (exe,)),
                "claude": sessions.Adapter(
                    "claude", "Claude Code", "agent", (exe,),
                    options={"model": "--model", "resume_sid": "--resume"},
                    prompt_patterns=sessions.CLAUDE_PROMPTS,
                ),
            }
            ks = safety.KillSwitch(persist_path=self.ks_path)
            clk = time.monotonic if self.use_real_clock else (lambda: self.clock_now[0])
            return sessions.SessionManager(
                settings, audit=safety.AuditLog(self.audit_path),
                flag=lambda: serve.TERMINALS_ENABLED, backend=self.backend,
                kill_switch=ks, adapters=ads, tokens=safety.ConfirmTokens(ttl=60), clock=clk,
            )

        self._factory = factory
        serve.TERM_FACTORY = factory

    def tearDown(self):
        serve.term_shutdown()
        serve._term["mgr"] = None
        shutil.rmtree(self.audit_dir, ignore_errors=True)

    def repo_ids(self):
        b = self.call("GET", "/api/terminals/status")[1]
        return {r["name"]: r["id"] for r in b["repos"]}

    def launch(self, adapter="shell:fake", repo="alpha", opts=None):
        body = {"adapter": adapter, "repo": self.repo_ids()[repo]}
        if opts is not None:
            body["opts"] = opts
        st, b, _ = self.call("POST", "/api/terminals", body)
        self.assertEqual(st, 201, b)
        return b["session"], self.backend.spawned[-1]["proc"]

    def wait_status(self, sid, want, timeout=5.0):
        def check():
            st, b, _ = self.call("GET", "/api/terminals")
            if st != 200:
                return None
            for s in b["sessions"]:
                if s["id"] == sid and s["status"] == want:
                    return s
            return None
        got = wait_for(check, timeout=timeout)
        self.assertIsNotNone(got, "session %s did not reach %s" % (sid, want))
        return got

    # 1. Kill-switch persistence across restarts
    def test_killswitch_persists_across_restart_and_reset_requires_audit(self):
        st, b, _ = self.call("POST", "/api/terminals/killswitch", {"action": "trip", "reason": "persist-check"})
        self.assertEqual(st, 200)
        self.assertTrue(b["killSwitch"]["tripped"])
        self.assertTrue(os.path.isfile(self.ks_path))
        with open(self.ks_path, encoding="utf-8") as fh:
            persisted = json.load(fh)
        self.assertEqual(persisted["tripped"], True)
        self.assertEqual(persisted["reason"], "persist-check")
        self.assertIsInstance(persisted["ts"], (int, float))

        # Simulate server restart: shut down manager and drop instance; new manager loads disk state.
        serve.term_shutdown()
        serve._term["mgr"] = None
        st, status_b, _ = self.call("GET", "/api/terminals/status")
        self.assertEqual(st, 200)
        self.assertTrue(status_b["killSwitch"]["tripped"])
        self.assertEqual(status_b["killSwitch"]["reason"], "persist-check")
        st, b, _ = self.call("POST", "/api/terminals", {"adapter": "shell:fake", "repo": self.repo_ids()["alpha"]})
        self.assertEqual((st, b["error"]), (423, "kill_switch"))

        # Audit failure on reset refuses reset and preserves paneboard-killswitch.json on disk!
        orig_write = serve._term["mgr"].audit.write
        def fail_write(*a, **kw):
            raise safety.AuditError("disk full")
        serve._term["mgr"].audit.write = fail_write
        try:
            st, b, _ = self.call("POST", "/api/terminals/killswitch", {"action": "reset"})
            self.assertEqual((st, b["error"]), (500, "audit_failed"))
            self.assertTrue(os.path.isfile(self.ks_path))
            self.assertTrue(serve._term["mgr"].kill_switch.is_tripped())
        finally:
            serve._term["mgr"].audit.write = orig_write

        # Reset succeeds once audit works and unlinks the state file.
        st, b, _ = self.call("POST", "/api/terminals/killswitch", {"action": "reset", "reason": "cleared"})
        self.assertEqual(st, 200)
        self.assertFalse(b["killSwitch"]["tripped"])
        self.assertFalse(os.path.exists(self.ks_path))
        serve.term_shutdown()
        serve._term["mgr"] = None
        self.assertFalse(self.call("GET", "/api/terminals/status")[1]["killSwitch"]["tripped"])

    # 2. Resume in Terminal (`resume_sid`)
    def test_resume_sid_validation_and_argv(self):
        # Verify builtin claude adapter definition directly.
        builtin_claude = sessions.builtin_adapters()["claude"]
        self.assertEqual(builtin_claude.options.get("resume_sid"), "--resume")
        uid = "12345678-1234-4abc-9def-0123456789ab"
        rid = self.repo_ids()["alpha"]

        # Valid resume_sid alone
        s, _ = self.launch("claude", opts={"resume_sid": uid})
        self.assertEqual(self.backend.spawned[-1]["argv"][1:], ["--resume", uid])

        # Valid resume_sid + model
        self.launch("claude", opts={"model": "sonnet", "resume_sid": uid})
        self.assertEqual(self.backend.spawned[-1]["argv"][1:], ["--resume", uid, "--model", "sonnet"])

        # Malformed resume_sid values rejected with 400
        for bad in ("not-a-uuid", uid.upper(), uid + "\n", "--dangerously-skip-permissions",
                    "12345678-1234-4abc-9def-0123456789ag", "", 12345):
            st, b, _ = self.call("POST", "/api/terminals", {"adapter": "claude", "repo": rid, "opts": {"resume_sid": bad}})
            self.assertEqual((st, b["error"]), (400, "bad_option"), bad)

        # Shell adapter rejects resume_sid
        st, b, _ = self.call("POST", "/api/terminals", {"adapter": "shell:fake", "repo": rid, "opts": {"resume_sid": uid}})
        self.assertEqual((st, b["error"]), (400, "bad_option"))

    # 3. Waiting Prompt Snapshot + One-click Card Approve / Deny
    def test_waiting_prompt_and_card_approve_deny(self):
        s, proc = self.launch("claude")
        sid = s["id"]
        secret = "ghp_" + "Xy9" * 12

        # Not waiting yet -> stale_prompt (409)
        self.wait_status(sid, "idle")
        st, b, _ = self.call("POST", "/api/terminals/%s/approve" % sid, {"action": "approve"})
        self.assertEqual((st, b["error"]), (409, "stale_prompt"))
        self.assertEqual(proc.written, [])

        # Emit waiting prompt containing a secret -> waitingPrompt must redact the secret!
        proc.emit(("Do you want to proceed with token=" + secret + "?\nEnter to confirm \u00b7 Esc to cancel\n").encode("utf-8"))
        w = self.wait_status(sid, "waiting")
        self.assertTrue(w["waitingPrompt"])
        self.assertLessEqual(len(w["waitingPrompt"]), 240)
        self.assertNotIn(secret, w["waitingPrompt"])
        self.assertRegex(w["promptHash"], r"^[0-9a-f]{12}$")

        # Stale prompt_hash mismatch -> 409 stale_prompt and NOTHING sent
        st, b, _ = self.call("POST", "/api/terminals/%s/approve" % sid, {"action": "approve", "prompt_hash": "000000000000"})
        self.assertEqual((st, b["error"]), (409, "stale_prompt"))
        self.assertEqual(proc.written, [])

        # Safe prompt one-time approve -> sends Enter (\r), audits approve
        st, b, _ = self.call("POST", "/api/terminals/%s/approve" % sid, {"action": "approve", "prompt_hash": w["promptHash"]})
        self.assertEqual((st, b), (200, {"ok": True, "sent": True, "action": "approve"}))
        self.assertEqual(proc.written[-1], "\r")

        # Clear screen and emit a risky prompt (y/n) -> needs_confirm first, then confirms and sends "y\r"
        proc.emit(b"\x1b[2J\x1b[HDo you want to run git push --force origin main? (y/n)\n")
        w2 = self.wait_status(sid, "waiting")
        st, b, _ = self.call("POST", "/api/terminals/%s/approve" % sid, {"action": "approve", "prompt_hash": w2["promptHash"]})
        self.assertEqual(st, 200)
        self.assertTrue(b["needs_confirm"])
        self.assertEqual(b["level"], "confirm")
        self.assertEqual(b["severity"], "high")
        self.assertEqual(b["preview"], w2["waitingPrompt"])
        self.assertEqual(len(proc.written), 1)  # nothing written yet!
        st, b2, _ = self.call("POST", "/api/terminals/%s/approve" % sid,
                              {"action": "approve", "prompt_hash": w2["promptHash"], "confirm_token": b["token"]})
        self.assertEqual((st, b2), (200, {"ok": True, "sent": True, "action": "approve"}))
        self.assertEqual(proc.written[-1], "y\r")

        # Card deny on a prompt -> sends deny key ("n\r" for (y/n), Esc for menu) and audits deny
        st, bd, _ = self.call("POST", "/api/terminals/%s/approve" % sid, {"action": "deny", "prompt_hash": w2["promptHash"]})
        self.assertEqual((st, bd), (200, {"ok": True, "sent": True, "action": "deny"}))
        self.assertEqual(proc.written[-1], "n\r")

        # Menu prompt deny sends Esc (\x1b)
        proc.emit(b"\x1b[2J\x1b[HDo you want to create file.txt?\nEnter to confirm \xc2\xb7 Esc to cancel\n")
        w3 = self.wait_status(sid, "waiting")
        st, bd2, _ = self.call("POST", "/api/terminals/%s/approve" % sid, {"action": "deny", "prompt_hash": w3["promptHash"]})
        self.assertEqual((st, bd2), (200, {"ok": True, "sent": True, "action": "deny"}))
        self.assertEqual(proc.written[-1], "\x1b")

        # Unknown field -> 400; GET -> 405
        self.assertEqual(self.call("POST", "/api/terminals/%s/approve" % sid, {"action": "approve", "always": True})[0], 400)
        self.assertEqual(self.call("GET", "/api/terminals/%s/approve" % sid)[0], 405)

        # Verify audit rows include approve and deny and chain verifies
        st, aud, _ = self.call("GET", "/api/terminals/audit?n=50")
        self.assertEqual(st, 200)
        self.assertTrue(aud["verify"]["ok"])
        acts = [r["action"] for r in aud["rows"]]
        self.assertIn("approve", acts)
        self.assertIn("deny", acts)
        self.assertNoPaths()

    # 4. Per-session Exact-Match Allowlist
    def test_per_session_allowlist(self):
        s1, proc1 = self.launch("shell:fake")
        s2, proc2 = self.launch("shell:fake")
        u1 = "/api/terminals/%s/send" % s1["id"]
        u2 = "/api/terminals/%s/send" % s2["id"]

        # Non-boolean allow_session rejected
        self.assertEqual(self.call("POST", u1, {"text": "git status", "allow_session": "yes"})[0], 400)

        # Confirm with allow_session=True adds exact command to s1 only
        st, b, _ = self.call("POST", u1, {"text": "npm install"})
        self.assertEqual((st, b.get("needs_confirm")), (200, True))
        st, b2, _ = self.call("POST", u1, {"text": "npm install", "confirm_token": b["token"], "allow_session": True})
        self.assertEqual((st, b2), (200, {"sent": True}))

        # Exact same command on s1 skips confirm now
        st, b3, _ = self.call("POST", u1, {"text": "npm install"})
        self.assertEqual((st, b3), (200, {"sent": True}))
        self.assertEqual(proc1.written.count("npm install\r"), 2)

        # Different command on s1 still requires confirm (no wildcards!)
        st, b4, _ = self.call("POST", u1, {"text": "npm install express"})
        self.assertEqual((st, b4.get("needs_confirm")), (200, True))

        # Same command on s2 still requires confirm (per-session only!)
        st, b5, _ = self.call("POST", u2, {"text": "npm install"})
        self.assertEqual((st, b5.get("needs_confirm")), (200, True))

        # Hard block is NEVER bypassed
        st, blk, _ = self.call("POST", u1, {"text": "rm -rf /"})
        self.assertEqual((st, blk["error"]), (403, "blocked"))

        # Audit recorded allow_session: true
        rows = self.call("GET", "/api/terminals/audit?n=50")[1]["rows"]
        self.assertTrue(any(r.get("allow_session") is True for r in rows))
        self.assertTrue(any(r.get("allowlisted") is True for r in rows))

        # Kill clears the session allowlist
        sess_obj = serve._term["mgr"]._sessions[s1["id"]]
        self.assertEqual(len(sess_obj.allowlist), 1)
        self.call("POST", "/api/terminals/%s/kill" % s1["id"], {})
        self.assertEqual(len(sess_obj.allowlist), 0)

    # 5. Broadcast Mode
    def test_broadcast_preview_filters_mixed_shell_and_confirm(self):
        s_bash, p_bash = self.launch("shell:bash")
        s_pwsh, p_pwsh = self.launch("shell:pwsh")
        s_busy, p_busy = self.launch("shell:fake")
        s_agent, p_agent = self.launch("claude")
        s_dead, p_dead = self.launch("shell:fake")
        self.call("POST", "/api/terminals/%s/kill" % s_dead["id"], {})

        # Wait for bash, pwsh, agent to become idle; keep s_busy running with fresh output
        self.wait_status(s_bash["id"], "idle")
        self.wait_status(s_pwsh["id"], "idle")
        self.wait_status(s_agent["id"], "idle")
        self.wait_status(s_dead["id"], "exited")
        p_busy.emit(b"working...\n")
        self.wait_status(s_busy["id"], "running")

        all_sids = [s_bash["id"], s_pwsh["id"], s_busy["id"], s_agent["id"], s_dead["id"], "missing-9"]

        # Preview with mixed shell syntax (&&) -> warns and needs_confirm, sends NOTHING
        st, pv, _ = self.call("POST", "/api/terminals/broadcast", {
            "sids": all_sids, "text": "git status && echo ok", "include_agents": False, "preview_only": True,
        })
        self.assertEqual(st, 200, pv)
        self.assertTrue(pv["preview"])
        self.assertTrue(pv["needs_confirm"])
        self.assertEqual(pv["ready_count"], 2)
        self.assertTrue(pv["warnings"])
        by_sid = {t["sid"]: t["status"] for t in pv["targets"]}
        self.assertEqual(by_sid[s_bash["id"]], "ready")
        self.assertEqual(by_sid[s_pwsh["id"]], "ready")
        self.assertEqual(by_sid[s_busy["id"]], "skipped_busy")
        self.assertEqual(by_sid[s_agent["id"]], "skipped_agent")
        self.assertEqual(by_sid[s_dead["id"]], "exited")
        self.assertEqual(by_sid["missing-9"], "missing")
        self.assertEqual((p_bash.written, p_pwsh.written, p_busy.written, p_agent.written), ([], [], [], []))

        # Send without token -> returns needs_confirm with token
        p_busy.emit(b"still working\n")
        st, nc, _ = self.call("POST", "/api/terminals/broadcast", {
            "sids": all_sids, "text": "git status && echo ok", "include_agents": False, "preview_only": False,
        })
        self.assertEqual(st, 200)
        self.assertTrue(nc["needs_confirm"])
        self.assertTrue(nc["token"])

        # Send with confirm_token -> writes ONLY to the 2 ready shells with shared broadcast_id in audit
        p_busy.emit(b"still working\n")
        st, res, _ = self.call("POST", "/api/terminals/broadcast", {
            "sids": all_sids, "text": "git status && echo ok", "include_agents": False,
            "preview_only": False, "confirm_token": nc["token"],
        })
        self.assertEqual(st, 200, res)
        self.assertRegex(res["broadcast_id"], r"^bc_[0-9a-f]{10}$")
        rmap = {r["sid"]: r["status"] for r in res["results"]}
        self.assertEqual(rmap[s_bash["id"]], "sent")
        self.assertEqual(rmap[s_pwsh["id"]], "sent")
        self.assertEqual(rmap[s_busy["id"]], "skipped_busy")
        self.assertEqual(rmap[s_agent["id"]], "skipped_agent")
        self.assertEqual(p_bash.written, ["git status && echo ok\r"])
        self.assertEqual(p_pwsh.written, ["git status && echo ok\r"])
        self.assertEqual((p_busy.written, p_agent.written), ([], []))

        aud = self.call("GET", "/api/terminals/audit?n=50")[1]
        self.assertTrue(aud["verify"]["ok"])
        bc_rows = [r for r in aud["rows"] if r.get("broadcast_id") == res["broadcast_id"]]
        self.assertEqual(len(bc_rows), 2)

        # include_agents=True with safe command reaches agent without confirm
        st, res2, _ = self.call("POST", "/api/terminals/broadcast", {
            "sids": [s_bash["id"], s_agent["id"]], "text": "git status", "include_agents": True, "preview_only": False,
        })
        self.assertEqual(st, 200, res2)
        self.assertEqual(p_agent.written, ["git status\r"])

        # Block verdict -> 403 blocked
        st, blk, _ = self.call("POST", "/api/terminals/broadcast", {
            "sids": [s_bash["id"]], "text": "rm -rf /", "preview_only": False,
        })
        self.assertEqual((st, blk["error"]), (403, "blocked"))

        # Validation: >8 sids, 0 sids, unknown field, GET 405
        self.assertEqual(self.call("POST", "/api/terminals/broadcast", {"sids": [], "text": "ls"})[0], 400)
        self.assertEqual(self.call("POST", "/api/terminals/broadcast", {"sids": ["a-1"] * 9, "text": "ls"})[0], 400)
        self.assertEqual(self.call("POST", "/api/terminals/broadcast", {"sids": [s_bash["id"]], "text": "ls", "x": 1})[0], 400)
        self.assertEqual(self.call("GET", "/api/terminals/broadcast")[0], 405)

    # 6. Opt-in Pane Relay
    def test_relay_commit_findings_idle_only_and_round_cap(self):
        # Create a real git commit in alpha for mode="commit"
        env = dict(os.environ, GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="t@example.com",
                   GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="t@example.com")
        subprocess.run(["git", "init", "-q"], cwd=self.alpha, check=True, env=env)
        with open(os.path.join(self.alpha, "README.md"), "w", encoding="utf-8") as fh:
            fh.write("hello\n")
        subprocess.run(["git", "add", "README.md"], cwd=self.alpha, check=True, env=env)
        subprocess.run(["git", "commit", "-q", "-m", "feat: wave3 relay test"], cwd=self.alpha, check=True, env=env)

        s1, p1 = self.launch("claude", repo="alpha")
        s2, p2 = self.launch("claude", repo="alpha")
        s_beta, _ = self.launch("claude", repo="beta")
        self.wait_status(s1["id"], "idle")
        self.wait_status(s2["id"], "idle")

        # Same sid or different repo -> 400
        self.assertEqual(self.call("POST", "/api/terminals/relay",
                                   {"from_sid": s1["id"], "to_sid": s1["id"], "mode": "commit"})[0], 400)
        st, b, _ = self.call("POST", "/api/terminals/relay",
                             {"from_sid": s1["id"], "to_sid": s_beta["id"], "mode": "commit"})
        self.assertEqual((st, b["error"]), (400, "different_repo"))

        # Commit preview (default preview_only=True)
        st, pv, _ = self.call("POST", "/api/terminals/relay",
                              {"from_sid": s1["id"], "to_sid": s2["id"], "mode": "commit"})
        self.assertEqual(st, 200, pv)
        self.assertTrue(pv["preview"])
        self.assertTrue(pv["target_idle"])
        self.assertIn("feat: wave3 relay test", pv["draft"])
        self.assertIn("git show", pv["draft"])
        self.assertEqual(p2.written, [])

        # Findings preview redacts secrets and clips to 1500 chars
        secret = "sk-ant-api03-" + "q" * 28
        p1.emit(("Found bug near " + secret + " " + "x" * 2000 + "\n").encode("utf-8"))
        wait_for(lambda: "Found bug" in "".join(
            c["data"] for c in self.call("GET", "/api/terminals/%s/read?since=0" % s1["id"])[1]["chunks"]))
        st, pv2, _ = self.call("POST", "/api/terminals/relay",
                               {"from_sid": s1["id"], "to_sid": s2["id"], "mode": "findings", "preview_only": True})
        self.assertEqual(st, 200, pv2)
        self.assertTrue(pv2["draft"].startswith("Feedback from claude:\n"))
        self.assertNotIn(secret, pv2["draft"])
        self.assertLessEqual(len(pv2["draft"]), 1540)

        # Target busy -> 409 target_busy
        p2.emit(b"busy output\n")
        self.wait_status(s2["id"], "running")
        st, busy_b, _ = self.call("POST", "/api/terminals/relay",
                                  {"from_sid": s1["id"], "to_sid": s2["id"], "mode": "commit", "preview_only": False})
        self.assertEqual((st, busy_b["error"]), (409, "target_busy"))

        # Wait idle -> 3 relays succeed, 4th hits 429 relay_cap (even reversed!)
        self.wait_status(s2["id"], "idle")
        self.wait_status(s1["id"], "idle")
        for i in range(3):
            st, r, _ = self.call("POST", "/api/terminals/relay", {
                "from_sid": s1["id"], "to_sid": s2["id"], "mode": "commit",
                "preview_only": False, "text": "Please review round %d" % i,
            })
            self.assertEqual(st, 200, r)
            self.assertTrue(r["sent"])
        st, cap, _ = self.call("POST", "/api/terminals/relay", {
            "from_sid": s2["id"], "to_sid": s1["id"], "mode": "commit",
            "preview_only": False, "text": "Round 4 ping-pong",
        })
        self.assertEqual((st, cap["error"]), (429, "relay_cap"))

        # Verify audit log has "relay" rows and valid chain
        aud = self.call("GET", "/api/terminals/audit?n=50")[1]
        self.assertTrue(aud["verify"]["ok"])
        self.assertEqual(len([r for r in aud["rows"] if r["action"] == "relay"]), 3)
        self.assertEqual(self.call("GET", "/api/terminals/relay")[0], 405)

    # 7. Cross-platform `paneboard wrap` loopback bridge
    def test_wrap_bridge_lifecycle_and_auth(self):
        # Discovery file write & remove
        bpath = os.path.join(self.audit_dir, serve.BRIDGE_FILENAME)
        written = serve.write_bridge_file(port=self.port, token=self.token, path=bpath)
        self.assertEqual(written, bpath)
        with open(bpath, encoding="utf-8") as fh:
            meta = json.load(fh)
        self.assertEqual(meta, {"port": self.port, "token": self.token, "pid": os.getpid()})
        serve.remove_bridge_file(bpath)
        self.assertFalse(os.path.exists(bpath))

        rid = self.repo_ids()["alpha"]
        # Attach with missing Origin (CLI client) + valid X-Dock-Token -> 201
        st, att, _ = self.call("POST", "/api/terminals/attach",
                               {"adapter": "wrap", "label": "claude", "command": "claude", "repo": rid,
                                "cols": 90, "rows": 25})
        self.assertEqual(st, 201, att)
        sid = att["sid"]
        self.assertTrue(sid.startswith("wrap-"))
        self.assertEqual(att["session"]["repo"], rid)

        # Auth checks on ALL 4 bridge routes: missing token -> 403, foreign Origin -> 403, foreign Host -> 403
        for m, p, body in (("POST", "/api/terminals/attach", {"adapter": "wrap"}),
                           ("POST", "/api/terminals/%s/push" % sid, {"data": "hi"}),
                           ("GET", "/api/terminals/%s/poll_in" % sid, None),
                           ("POST", "/api/terminals/%s/detach" % sid, {"exit_code": 0})):
            st, b, _ = self.call(m, p, body, token=False)
            self.assertEqual((st, b["error"]), (403, "forbidden"), ("no-token", m, p))
            st, b, _ = self.call(m, p, body, headers={"X-Dock-Token": self.token, "Origin": "http://evil.example"})
            self.assertEqual((st, b["error"]), (403, "forbidden"), ("bad-origin", m, p))
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.request(m, p, body=json.dumps(body).encode() if body is not None else None,
                      headers={"Host": "evil.example", "X-Dock-Token": self.token, "Content-Type": "application/json"})
            self.assertEqual(c.getresponse().status, 403, ("bad-host", m, p))
            c.close()

        # Push UTF-8 with secret + base64 chunk -> redacted in read & screen
        secret = "ghp_" + "Z9k" * 12
        st, pr, _ = self.call("POST", "/api/terminals/%s/push" % sid,
                              {"data": "hello " + secret + "\n"})
        self.assertEqual(st, 200, pr)
        b64 = base64.b64encode(b"second line\n").decode("ascii")
        st, pr2, _ = self.call("POST", "/api/terminals/%s/push" % sid,
                               {"data": b64, "encoding": "base64"})
        self.assertEqual(st, 200, pr2)
        rd = self.call("GET", "/api/terminals/%s/read?since=0" % sid)[1]
        joined = "".join(c["data"] for c in rd["chunks"])
        self.assertIn("hello", joined)
        self.assertIn("second line", joined)
        self.assertNotIn(secret, joined)
        self.assertNotIn(secret, "\n".join(rd["screen"]["lines"]))

        # Browser send + key queue into poll_in
        st, sr, _ = self.call("POST", "/api/terminals/%s/send" % sid, {"text": "explain this function"})
        self.assertEqual((st, sr), (200, {"sent": True}))
        st, kr, _ = self.call("POST", "/api/terminals/%s/key" % sid, {"key": "esc"})
        self.assertEqual(st, 200)
        st, pin, _ = self.call("GET", "/api/terminals/%s/poll_in" % sid,
                               headers={"X-Dock-Token": self.token})
        self.assertEqual(st, 200, pin)
        self.assertEqual(pin, {"writes": ["explain this function\r", "\x1b"], "resize": None, "kill": False})
        # Second poll_in is drained
        st, pin2, _ = self.call("GET", "/api/terminals/%s/poll_in" % sid,
                                headers={"X-Dock-Token": self.token})
        self.assertEqual((st, pin2), (200, {"writes": [], "resize": None, "kill": False}))

        # Detach marks session exited with exit_code
        st, det, _ = self.call("POST", "/api/terminals/%s/detach" % sid, {"exit_code": 0})
        self.assertEqual((st, det), (200, {"ok": True, "detached": True, "exit_code": 0}))
        self.wait_status(sid, "exited")

        # Attach another wrapped session without repo -> kill switch delivers kill: True on poll_in!
        st, att2, _ = self.call("POST", "/api/terminals/attach", {"adapter": "wrap", "label": "bash"})
        self.assertEqual(st, 201, att2)
        sid2 = att2["sid"]
        self.assertIsNone(att2["session"]["repo"])
        self.call("POST", "/api/terminals/killswitch", {"action": "trip", "reason": "stop-wrap"})
        st, pin3, _ = self.call("GET", "/api/terminals/%s/poll_in" % sid2,
                                headers={"X-Dock-Token": self.token})
        self.assertEqual((st, pin3["kill"], pin3["writes"]), (200, True, []))
        self.assertNoPaths()

    # 8. paneboard-bridge.json carries a bridge-only token, never the master CSRF token
    def test_bridge_token_is_scoped_to_the_four_bridge_routes(self):
        self.assertNotEqual(serve.BRIDGE_TOKEN, self.token)
        bpath = os.path.join(self.audit_dir, "bridge-default.json")
        self.assertEqual(serve.write_bridge_file(port=self.port, path=bpath), bpath)
        with open(bpath, encoding="utf-8") as fh:
            meta = json.load(fh)
        serve.remove_bridge_file(bpath)
        self.assertEqual(meta["token"], serve.BRIDGE_TOKEN)
        self.assertNotIn(self.token, json.dumps(meta))
        bt = {"X-Dock-Token": serve.BRIDGE_TOKEN}
        rid = self.repo_ids()["alpha"]
        st, att, _ = self.call("POST", "/api/terminals/attach",
                               {"adapter": "wrap", "label": "claude", "repo": rid, "cols": 90, "rows": 25},
                               token=False, headers=bt)
        self.assertEqual(st, 201, att)
        sid = att["sid"]
        st, pr, _ = self.call("POST", "/api/terminals/%s/push" % sid, {"data": "hi\n"}, token=False, headers=bt)
        self.assertEqual(st, 200, pr)
        st, pin, _ = self.call("GET", "/api/terminals/%s/poll_in" % sid, headers=bt)
        self.assertEqual(st, 200, pin)
        # the bridge token opens NOTHING else: browser-only writes, the kill switch, launch, state
        for m, p, body in (("POST", "/api/terminals/%s/send" % sid, {"text": "x"}),
                           ("POST", "/api/terminals/%s/kill" % sid, {}),
                           ("POST", "/api/terminals/killswitch", {"action": "trip", "reason": "x"}),
                           ("POST", "/api/terminals", {"adapter": "shell", "repo": rid}),
                           ("PUT", "/api/state", {"baseRev": 0, "state": {}})):
            st, b, _ = self.call(m, p, body, token=False, headers=bt)
            self.assertEqual((st, (b or {}).get("error")), (403, "forbidden"), (m, p))
        self.assertFalse(self.call("GET", "/api/terminals/status")[1]["killSwitch"]["tripped"])
        st, det, _ = self.call("POST", "/api/terminals/%s/detach" % sid, {"exit_code": 0}, token=False, headers=bt)
        self.assertEqual(st, 200, det)
        self.wait_status(sid, "exited")


if __name__ == "__main__":
    unittest.main()
