"""Tests for token budget alerts (paneboard/budget.py, GET /api/budget).

Run: python -I -m unittest tests.test_budget. Stdlib only. Ephemeral port, temp data dir, no real logs read.
"""
import atexit
import http.client
import json
import os
import queue
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import date, datetime
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
_tmp = tempfile.mkdtemp(prefix="paneboard-budget-test-")
atexit.register(shutil.rmtree, _tmp, True)
os.environ.setdefault("PANEBOARD_DATA_DIR", _tmp)
os.environ.setdefault("DOCK_DATA_FILE", os.path.join(_tmp, "d.local.json"))
os.environ.setdefault("DOCK_CAL_FILE", os.path.join(_tmp, "c.local.json"))
os.environ.setdefault("DOCK_JIRA_FILE", os.path.join(_tmp, "j.local.json"))
os.environ.setdefault("DOCK_TOOLBOX_CACHE", os.path.join(_tmp, "t.cache.local.json"))

from paneboard import budget, config, safety, sessions  # noqa: E402
from paneboard import server as serve  # noqa: E402


class Srv(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


def entry(days):
    """days {ISO day: tokens}; one model row [in, out, cacheRead, cacheCreation]. cacheRead is ignored by design."""
    return {"id": "x", "days": {k: {"u": 1, "a": 0, "act": 0, "tools": {}, "models": {"m": [v, 0, 999999, 0]}} for k, v in days.items()}}


class ParseTests(unittest.TestCase):
    def test_absent_inactive(self):
        self.assertEqual(budget.parse_budgets(None), ({}, None))
        self.assertEqual(budget.parse_budgets({}), ({}, None))
        self.assertEqual(config.Config({}).budgets, {})

    def test_valid(self):
        b, p = budget.parse_budgets({"dailyTokens": 5, "weeklyTokens": 10 ** 12})
        self.assertEqual((b, p), ({"dailyTokens": 5, "weeklyTokens": 10 ** 12}, None))
        self.assertEqual(config.Config({"budgets": {"dailyTokens": 7}}).budgets, {"dailyTokens": 7})

    def test_rejected(self):
        for bad in (0, -1, 1.5, "5", True, None, [], 10 ** 12 + 1):
            b, p = budget.parse_budgets({"dailyTokens": bad})
            self.assertEqual(b, {}, bad)
            self.assertTrue(p, bad)
        for bad in ([], "x", 5):
            self.assertTrue(budget.parse_budgets(bad)[1])
        b, p = budget.parse_budgets({"dailyTokens": 5, "monthlyTokens": 9})
        self.assertEqual(b, {})
        self.assertNotIn("monthly", p)  # key names from the file are not echoed
        c = config.Config({"budgets": {"dailyTokens": 0}})
        self.assertEqual(c.budgets, {})
        self.assertTrue(c.problem)

    def test_pause_on_cap_valid_and_rejected(self):
        self.assertEqual(budget.parse_budgets({"dailyTokens": 100, "pauseOnCap": True}),
                         ({"dailyTokens": 100, "pauseOnCap": True}, None))
        self.assertEqual(budget.parse_budgets({"dailyTokens": 100, "pauseOnCap": False}),
                         ({"dailyTokens": 100, "pauseOnCap": False}, None))
        self.assertTrue(config.Config({"budgets": {"dailyTokens": 100, "pauseOnCap": True}}).budget_pause_on_cap)
        self.assertFalse(config.Config({"budgets": {"dailyTokens": 100}}).budget_pause_on_cap)
        for bad in ("true", "false", 1, 0, None, [], {}):
            b, p = budget.parse_budgets({"dailyTokens": 100, "pauseOnCap": bad})
            self.assertEqual(b, {}, bad)
            self.assertTrue(p, bad)
            c = config.Config({"budgets": {"dailyTokens": 100, "pauseOnCap": bad}})
            self.assertEqual(c.budgets, {}, bad)
            self.assertTrue(c.problem, bad)
            self.assertFalse(c.budget_pause_on_cap, bad)


class ComputeTests(unittest.TestCase):
    TODAY = date(2026, 12, 9)  # Wednesday; week starts Mon 2026-12-07

    def daily(self, used, limit=100):
        return budget.compute({"dailyTokens": limit}, {self.TODAY.isoformat(): used}, self.TODAY)["daily"]

    def test_thresholds(self):
        for used, level in ((0, "ok"), (79, "ok"), (80, "warn"), (99, "warn"), (100, "over"), (101, "over")):
            r = self.daily(used)
            self.assertEqual((r["level"], r["used"], r["limit"], r["pct"]), (level, used, 100, float(used)), used)

    def test_pct_floored_and_consistent_with_level(self):
        r = self.daily(99999, limit=100000)  # 99.999% must not display as 100.0 while level is warn
        self.assertEqual((r["pct"], r["level"]), (99.9, "warn"))
        r = self.daily(100000, limit=100000)
        self.assertEqual((r["pct"], r["level"]), (100.0, "over"))
        self.assertEqual(self.daily(57)["pct"], 57.0)  # no float drift below the true value
        self.assertEqual(self.daily(1, limit=3)["pct"], 33.3)

    def test_not_configured(self):
        self.assertEqual(budget.compute({}, {"2026-12-09": 5}, self.TODAY), {"configured": False})

    def test_only_requested_keys(self):
        r = budget.compute({"weeklyTokens": 100}, {}, self.TODAY)
        self.assertNotIn("daily", r)
        self.assertEqual(r["weekly"]["used"], 0)

    def test_day_and_week_boundaries(self):
        pd = {"2026-12-06": 1000,   # Sunday before: previous week
              "2026-12-07": 10,     # Monday: in week
              "2026-12-08": 20,
              "2026-12-09": 30,     # today
              "2026-12-10": 5000,   # future: excluded
              "bad-date": 7}
        r = budget.compute({"dailyTokens": 100, "weeklyTokens": 100}, pd, self.TODAY)
        self.assertEqual(r["daily"]["used"], 30)
        self.assertEqual(r["weekly"]["used"], 60)
        self.assertEqual(r["weekStart"], "2026-12-07")
        mon = budget.compute({"weeklyTokens": 100}, pd, date(2026, 12, 7))  # Monday: the week holds only today
        self.assertEqual(mon["weekly"]["used"], 10)

    def test_day_tokens_definition(self):
        e = entry({"2026-12-09": 40})
        e["days"]["2026-12-09"]["models"]["m"] = [40, 10, 999999, 5]  # in + out + cacheCreation, not cacheRead
        sub = [{"days": {"2026-12-09": {"side": {"m": [1, 2, 777, 3]}}}}]
        self.assertEqual(budget.day_tokens([e], sub), {"2026-12-09": 61})
        self.assertEqual(budget.day_tokens([{"days": {"2026-12-09": {"models": {"a": [3, 4, 5]}}}}]), {"2026-12-09": 7})  # agy: 3 fields

    def test_no_money_fields(self):
        txt = json.dumps(budget.compute({"dailyTokens": 1, "weeklyTokens": 1}, {}, self.TODAY)).lower()
        for w in ("usd", "price", "cost", "dollar", "$"):
            self.assertNotIn(w, txt)

    def test_pause_on_cap_compute_and_is_over(self):
        self.assertEqual(budget.compute({"pauseOnCap": True}, {"2026-12-09": 50}, self.TODAY), {"configured": False})
        r_default = budget.compute({"dailyTokens": 100}, {self.TODAY.isoformat(): 99}, self.TODAY)
        self.assertFalse(r_default["pauseOnCap"])
        self.assertFalse(budget.is_over(r_default))
        r_over = budget.compute({"dailyTokens": 100, "pauseOnCap": True}, {self.TODAY.isoformat(): 100}, self.TODAY)
        self.assertTrue(r_over["pauseOnCap"])
        self.assertTrue(budget.is_over(r_over))
        self.assertFalse(budget.is_over({"configured": False}))


class Lock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeClaude:
    ready, covered, sub_state = True, 999, None
    lock = Lock()

    def __init__(self, entries):
        self.cache = {"p": (0, 0, e) for e in entries}

    def touch(self, age):
        pass


class FakeAgy:
    ready, covered = True, 999

    def touch(self, age):
        pass

    def entries(self):
        return [], []


class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old = (serve.CFG.budgets, serve.usage)
        today = datetime.now().date().isoformat()
        serve.usage = SimpleNamespace(claude=FakeClaude([entry({today: 85})]), agy=FakeAgy())
        cls.srv = Srv(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.srv.server_address[1]
        cls.t = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.t.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.t.join(5)
        serve.CFG.budgets, serve.usage = cls.old

    def get(self, path="/api/budget", method="GET", host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, headers={"Host": host or "127.0.0.1:%d" % self.port})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, body

    def test_not_configured(self):
        serve.CFG.budgets = {}
        st, body = self.get()
        self.assertEqual((st, json.loads(body)), (200, {"configured": False}))

    def test_configured_shape(self):
        serve.CFG.budgets = {"dailyTokens": 100, "weeklyTokens": 1000, "pauseOnCap": True}
        st, body = self.get()
        self.assertEqual(st, 200)
        d = json.loads(body)
        self.assertTrue(d["configured"])
        self.assertTrue(d["pauseOnCap"])
        self.assertEqual(d["budgetPause"], {"paused": False, "reason": ""})
        self.assertEqual(d["daily"], {"limit": 100, "used": 85, "pct": 85.0, "level": "warn"})
        self.assertEqual(d["weekly"]["limit"], 1000)
        self.assertIn(d["weekly"]["level"], ("ok", "warn"))
        self.assertIn(d["status"], ("ready", "warming"))
        s = body.decode()
        for leak in (HERE, HERE.replace("\\", "/"), _tmp, os.path.expanduser("~").replace("\\", "/")):
            self.assertNotIn(leak, s)
            self.assertNotIn(json.dumps(leak)[1:-1], s)

    def test_bad_host_and_no_write(self):
        serve.CFG.budgets = {"dailyTokens": 100}
        self.assertEqual(self.get(host="evil.example.com")[0], 403)
        for m in ("POST", "PUT", "DELETE", "PATCH"):
            self.assertNotEqual(self.get(method=m)[0], 200, m)


class _FakeProc:
    def __init__(self):
        self.mode = "pty"
        self.q = queue.Queue()
        self.code = None
        self.pid = 515151
        self.done = threading.Event()

    def read(self, n=4096):
        return self.q.get() or b""

    def write(self, d):
        pass

    def resize(self, cols, rows):
        return True

    def interrupt(self):
        return True

    def poll(self):
        return self.code

    def wait(self, timeout=None):
        self.done.wait(timeout)
        return self.code

    def terminate(self):
        if self.code is None:
            self.code = -15
            self.done.set()
            self.q.put(b"")

    def kill(self):
        self.terminate()

    def close(self):
        pass


class _FakeBackend:
    def __init__(self):
        self.mode = "pty"
        self.spawned = []

    def spawn(self, argv, cwd, env, cols=120, rows=32):
        p = _FakeProc()
        self.spawned.append({"argv": argv, "cwd": cwd, "proc": p})
        return p


class BudgetPauseTests(unittest.TestCase):
    """Tests for POST /api/terminals/budget-pause, 409 budget_paused + override_budget, and budgets.pauseOnCap."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="paneboard-bpause-")
        cls.repo = os.path.join(cls.tmp, "demo-repo")
        os.makedirs(cls.repo)
        cls._old_acl = safety.RESTRICT_KEY_ACL
        safety.RESTRICT_KEY_ACL = False
        cls._old = (
            serve.CFG.budgets, serve.usage, serve.TERMINALS_ENABLED, serve.TERM_FACTORY,
            list(serve.REPOS), set(serve.ALLOWED_ORIGINS), serve._term["mgr"], serve.log,
            serve.budget_pause_state(),
        )
        serve.log = lambda msg: None
        today = datetime.now().date().isoformat()
        serve.usage = SimpleNamespace(claude=FakeClaude([entry({today: 85})]), agy=FakeAgy())
        serve.TERMINALS_ENABLED = True
        serve.REPOS[:] = [cls.repo]
        serve._term["mgr"] = None
        cls.srv = Srv(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.srv.server_address[1]
        serve.ALLOWED_ORIGINS.update({"http://127.0.0.1:%d" % cls.port, "http://localhost:%d" % cls.port})
        cls.t = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.t.start()
        _, body = cls._req("GET", "/api/csrf")
        cls.token = json.loads(body)["token"]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.t.join(5)
        serve.term_shutdown()
        (serve.CFG.budgets, serve.usage, serve.TERMINALS_ENABLED, serve.TERM_FACTORY,
         repos, origins, serve._term["mgr"], serve.log, old_bp) = cls._old
        serve.set_budget_pause(old_bp["paused"], old_bp["reason"])
        serve.REPOS[:] = repos
        serve.ALLOWED_ORIGINS.clear()
        serve.ALLOWED_ORIGINS.update(origins)
        safety.RESTRICT_KEY_ACL = cls._old_acl
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def _req(cls, method, path, body=None, token_header="X-Paneboard-Token", token=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=10)
        h = {"Host": "127.0.0.1:%d" % cls.port}
        if headers:
            h.update(headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        if token_header and method != "GET":
            tok = getattr(cls, "token", None) if token is None else token
            if tok is not None:
                h[token_header] = tok
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r.status, raw

    def setUp(self):
        serve.term_shutdown()
        serve._term["mgr"] = None
        serve.TERMINALS_ENABLED = True
        serve.CFG.budgets = {"dailyTokens": 100}
        serve.set_budget_pause(False, "")
        self.audit_dir = tempfile.mkdtemp(prefix="pb-bp-aud-")
        self.backend = _FakeBackend()

        def factory():
            settings = sessions.TerminalSettings(workspace_roots=list(serve.REPOS), max_sessions=8,
                                                 kill_grace=0.5, idle_after=0.2)
            ads = {"shell:fake": sessions.Adapter("shell:fake", "fake shell", "shell", (sys.executable,))}
            return sessions.SessionManager(
                settings,
                audit=safety.AuditLog(os.path.join(self.audit_dir, "audit.jsonl")),
                flag=lambda: serve.TERMINALS_ENABLED,
                backend=self.backend,
                kill_switch=safety.KillSwitch(),
                adapters=ads,
                tokens=safety.ConfirmTokens(ttl=60),
            )
        serve.TERM_FACTORY = factory

    def tearDown(self):
        serve.term_shutdown()
        serve._term["mgr"] = None
        serve.set_budget_pause(False, "")
        shutil.rmtree(self.audit_dir, ignore_errors=True)

    def _rid(self):
        st, raw = self._req("GET", "/api/terminals/status")
        self.assertEqual(st, 200)
        return json.loads(raw)["repos"][0]["id"]

    def test_manual_pause_resume_audit_and_launch_override(self):
        rid = self._rid()
        st, raw = self._req("POST", "/api/terminals/budget-pause", {"paused": True, "reason": "Daily\ncap hit"})
        self.assertEqual(st, 200, raw)
        d = json.loads(raw)
        self.assertTrue(d["ok"])
        self.assertTrue(d["budgetPause"]["paused"])
        self.assertEqual(d["budgetPause"]["reason"], "Daily cap hit")
        self.assertTrue(d["budgetPause"]["ts"])

        # Visible in both /api/terminals/status and /api/budget
        st_s, raw_s = self._req("GET", "/api/terminals/status")
        self.assertEqual(st_s, 200)
        self.assertEqual(json.loads(raw_s)["budgetPause"], {"paused": True, "reason": "Daily cap hit"})
        st_b, raw_b = self._req("GET", "/api/budget")
        self.assertEqual(st_b, 200)
        self.assertEqual(json.loads(raw_b)["budgetPause"], {"paused": True, "reason": "Daily cap hit"})

        # Normal launch refused with 409 budget_paused; nothing spawned
        st_l, raw_l = self._req("POST", "/api/terminals", {"adapter": "shell:fake", "repo": rid})
        self.assertEqual(st_l, 409, raw_l)
        self.assertEqual(json.loads(raw_l), {
            "error": "budget_paused",
            "message": "New launches are paused due to token budget. Pass override_budget to launch anyway.",
        })
        self.assertEqual(self.backend.spawned, [])

        # override_budget: true succeeds
        st_o, raw_o = self._req("POST", "/api/terminals", {"adapter": "shell:fake", "repo": rid, "override_budget": True})
        self.assertEqual(st_o, 201, raw_o)
        self.assertEqual(len(self.backend.spawned), 1)

        # Resume via legacy X-Dock-Token also works
        st_r, raw_r = self._req("POST", "/api/terminals/budget-pause", {"paused": False}, token_header="X-Dock-Token")
        self.assertEqual(st_r, 200, raw_r)
        self.assertFalse(json.loads(raw_r)["budgetPause"]["paused"])
        self.assertEqual(json.loads(raw_r)["budgetPause"]["reason"], "")

        # Normal launch works again
        st_l2, _ = self._req("POST", "/api/terminals", {"adapter": "shell:fake", "repo": rid})
        self.assertEqual(st_l2, 201)

        # Audit log contains budget_pause rows and chain verifies cleanly
        st_a, raw_a = self._req("GET", "/api/terminals/audit?n=50")
        self.assertEqual(st_a, 200)
        aud = json.loads(raw_a)
        self.assertTrue(aud["verify"]["ok"], aud["verify"])
        bp_rows = [r for r in aud["rows"] if r["action"] == "budget_pause"]
        self.assertEqual(len(bp_rows), 2)

    def test_pause_on_cap_auto_blocks_when_over_and_allows_override(self):
        rid = self._rid()
        # Over cap (used=85, limit=50) + pauseOnCap=True -> 409 even when manual latch is False
        serve.CFG.budgets = {"dailyTokens": 50, "pauseOnCap": True}
        st, raw = self._req("POST", "/api/terminals", {"adapter": "shell:fake", "repo": rid})
        self.assertEqual(st, 409, raw)
        self.assertEqual(json.loads(raw)["error"], "budget_paused")
        self.assertEqual(self.backend.spawned, [])

        # override_budget: true bypasses pauseOnCap
        st_o, _ = self._req("POST", "/api/terminals", {"adapter": "shell:fake", "repo": rid, "override_budget": True})
        self.assertEqual(st_o, 201)

        # Under cap (used=85, limit=100, "warn") + pauseOnCap=True -> allowed
        serve.CFG.budgets = {"dailyTokens": 100, "pauseOnCap": True}
        st_w, _ = self._req("POST", "/api/terminals", {"adapter": "shell:fake", "repo": rid})
        self.assertEqual(st_w, 201)

        # Over cap + pauseOnCap=False -> allowed
        serve.CFG.budgets = {"dailyTokens": 50, "pauseOnCap": False}
        st_f, _ = self._req("POST", "/api/terminals", {"adapter": "shell:fake", "repo": rid})
        self.assertEqual(st_f, 201)

    def test_budget_pause_validation_auth_and_methods(self):
        rid = self._rid()
        # Unknown fields rejected
        self.assertEqual(self._req("POST", "/api/terminals/budget-pause", {"paused": True, "extra": 1})[0], 400)
        # Non-boolean paused rejected
        for bad in ("true", 1, 0, None):
            self.assertEqual(self._req("POST", "/api/terminals/budget-pause", {"paused": bad})[0], 400, bad)
        self.assertEqual(self._req("POST", "/api/terminals/budget-pause", {})[0], 400)
        # Invalid reason rejected
        self.assertEqual(self._req("POST", "/api/terminals/budget-pause", {"paused": True, "reason": "x" * 201})[0], 400)
        self.assertEqual(self._req("POST", "/api/terminals/budget-pause", {"paused": True, "reason": 123})[0], 400)
        # Non-boolean override_budget on launch rejected
        self.assertEqual(self._req("POST", "/api/terminals",
                                   {"adapter": "shell:fake", "repo": rid, "override_budget": "yes"})[0], 400)
        # Auth / Origin / Sec-Fetch-Site / Method checks
        self.assertEqual(self._req("POST", "/api/terminals/budget-pause", {"paused": True}, token_header=None)[0], 403)
        self.assertEqual(self._req("POST", "/api/terminals/budget-pause", {"paused": True},
                                   headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self._req("POST", "/api/terminals/budget-pause", {"paused": True},
                                   headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        for m in ("GET", "PUT", "PATCH", "DELETE"):
            self.assertEqual(self._req(m, "/api/terminals/budget-pause", None if m == "GET" else {"paused": True})[0], 405, m)
        # Terminals disabled -> 404
        serve.TERMINALS_ENABLED = False
        st, raw = self._req("POST", "/api/terminals/budget-pause", {"paused": True})
        self.assertEqual((st, json.loads(raw)["error"]), (404, "terminals_disabled"))


if __name__ == "__main__":
    unittest.main()
