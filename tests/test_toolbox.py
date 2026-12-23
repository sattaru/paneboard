"""Tests for the Toolbox (toolbox.py + /api/toolbox routes). Run: python -m unittest discover -s tests. Stdlib only, no real network."""
import atexit
import http.client
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
PORT = 0  # ephemeral: set to the real bound port in ServerRoutes.setUpClass
_tmp = tempfile.mkdtemp(prefix="dock-tb-test-")
atexit.register(shutil.rmtree, _tmp, True)
os.environ.setdefault("DOCK_PORT", "8799")  # only serve.py import-time default
os.environ.setdefault("DOCK_DATA_FILE", os.path.join(_tmp, "dock-data.local.json"))
os.environ.setdefault("DOCK_CAL_FILE", os.path.join(_tmp, "cal.local.json"))
os.environ.setdefault("DOCK_JIRA_FILE", os.path.join(_tmp, "jira.local.json"))
os.environ.setdefault("DOCK_TOOLBOX_CACHE", os.path.join(_tmp, "toolbox.cache.local.json"))

if "PANEBOARD_DATA_DIR" not in os.environ:
    _DATA_TMP = tempfile.mkdtemp(prefix="paneboard-test-data-")  # never the checkout or the real data folder
    atexit.register(shutil.rmtree, _DATA_TMP, True)
    os.environ["PANEBOARD_DATA_DIR"] = _DATA_TMP

from paneboard import server as serve  # noqa: E402
from paneboard import toolbox  # noqa: E402

CATALOG = os.path.join(HERE, "paneboard", "data", "toolbox_catalog.json")
RISKY = ("| bash", "| sh", "iex", "curl -o claude.md", "irm ")


class CatalogLint(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = toolbox.load_catalog(CATALOG)

    def test_top_level(self):
        c = self.c
        self.assertEqual(c["schema"], 1)
        for k in ("generatedAt", "verifiedAt"):
            self.assertRegex(c[k], r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(len(c["howItFits"]), 3)

    def test_entries(self):
        ids = [e["id"] for e in self.c["entries"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertNotIn("second-brain-mcp", ids)
        self.assertNotIn("vinipx-brain", ids)
        hosts = {"github.com", "geminicli.com", "antigravity.google"}
        for e in self.c["entries"]:
            self.assertRegex(e["id"], toolbox.ID_RE)
            self.assertIn(e["risk"], toolbox.RISKS, e["id"])
            self.assertIn(e["area"], ("claude", "gemini", "obsidian"))
            m = re.match(r"^https://([^/]+)", e["url"])
            self.assertTrue(m and m.group(1) in hosts, e["id"])
            self.assertTrue(e.get("verifiedAt"), e["id"])
            self.assertIsInstance(e.get("recommended"), bool)
            self.assertIsInstance(e.get("detect"), dict)
            if e.get("deepLink"):
                self.assertRegex(e["deepLink"], r"^obsidian://show-plugin\?id=[A-Za-z0-9._-]+$")
                self.assertEqual(e["deepLink"].split("=", 1)[1], e["detect"]["obsidianId"])
            texts = [e.get("install") or ""] + list(e.get("altInstall") or [])
            if any(any(r in t.lower() for r in RISKY) for t in texts):
                self.assertIn(e["risk"], ("moderate", "invasive"), e["id"])
                self.assertTrue((e.get("caution") or "").strip(), e["id"])

    def test_known_facts(self):
        by = {e["id"]: e for e in self.c["entries"]}
        self.assertEqual(by["obsidian-skills"]["url"], "https://github.com/obsidianmd/obsidian-skills")
        self.assertFalse(by["obsidian-calendar"]["recommended"])
        self.assertFalse(by["obsidian-periodic-notes"]["recommended"])
        self.assertIn("OVERWRITES", by["claude-token-efficient"]["caution"])
        self.assertIn("4-12%", by["claude-token-efficient"]["caution"])
        self.assertIn("crates.io", by["rtk"]["caution"])


class DetectionTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="dock-tb-det-")
        j = lambda *p: os.path.join(self.d, *p)  # noqa: E731
        for p in (("vault", "smart-connections"), ("vault", "kanban"), ("skills", "impeccable"), ("skills", "skill-creator"), ("agy", "obsidian-kanban")):
            os.makedirs(j(*p))
        self.canary = "CANARY-SECRET-77"
        with open(j("vault", "smart-connections", "data.json"), "w") as f:
            f.write(self.canary)
        with open(j("skills", "impeccable", "SKILL.md"), "w") as f:
            f.write(self.canary)
        with open(j("vault", "stray-file.txt"), "w") as f:
            f.write("x")
        with open(j("installed.json"), "w") as f:
            json.dump({"plugins": {"superpowers@claude-plugins-official": [{"installPath": self.canary}]}}, f)
        self.paths = toolbox.Paths(vault_plugins=j("vault"), claude_skills=j("skills"), claude_plugins_json=j("installed.json"),
                                   agy_skills=j("agy"), agy_plugins=j("missing"), bin_path=j("bin"))

    def test_names_only(self):
        loc = toolbox.scan_local(self.paths)
        self.assertEqual(loc["vault"], ["kanban", "smart-connections"])  # files are not listed
        self.assertEqual(loc["claudePlugin"], ["superpowers"])
        self.assertEqual(loc["claudeMarketplace"], ["claude-plugins-official"])
        self.assertIsNone(loc["agyPlugin"])
        self.assertNotIn(self.canary, json.dumps(loc))

    def test_entry_states(self):
        loc = toolbox.scan_local(self.paths)
        self.assertEqual(toolbox.detect_entry({"obsidianId": "smart-connections"}, loc)[0], "yes")
        self.assertEqual(toolbox.detect_entry({"obsidianId": "dataview"}, loc)[0], "no")
        self.assertEqual(toolbox.detect_entry({"claudeSkill": ["skill-creator"]}, loc)[0], "yes")
        self.assertEqual(toolbox.detect_entry({"claudePlugin": ["superpowers"]}, loc)[0], "yes")
        self.assertEqual(toolbox.detect_entry({"agyPlugin": ["x"]}, loc)[0], "unknown")
        self.assertEqual(toolbox.detect_entry({}, loc)[0], "unknown")
        self.assertEqual(toolbox.detect_entry({"binary": ["definitely-not-a-real-tool-xyz"]}, loc, self.paths.bin_path)[0], "no")

    def test_binary_never_executed(self):
        b = os.path.join(self.d, "bin")
        os.makedirs(b)
        marker = os.path.join(self.d, "ran.txt")
        exe = os.path.join(b, "faketool.bat")
        with open(exe, "w") as f:
            f.write("@echo off\necho x> \"%s\"\n" % marker)
        os.chmod(exe, 0o755)
        st = toolbox.detect_entry({"binary": ["faketool"]}, {}, b)[0]
        self.assertIn(st, ("yes", "no"))
        self.assertFalse(os.path.exists(marker))

    def test_payload_has_no_canary_and_no_writes(self):
        before = sorted(os.listdir(self.d))
        tb = toolbox.Toolbox(CATALOG, self.paths, toolbox.GitHubRefresher(None))
        p = tb.payload()
        self.assertNotIn(self.canary, json.dumps(p))
        by = {e["id"]: e for e in p["entries"]}
        self.assertEqual(by["obsidian-smart-connections"]["installedLocal"], "yes")
        self.assertEqual(by["anthropics-skills"]["installedLocal"], "yes")
        self.assertEqual(by["superpowers"]["installedLocal"], "yes")
        self.assertEqual(by["obsidian-dataview"]["installedLocal"], "no")
        self.assertEqual(sorted(os.listdir(self.d)), before)


def tok(bash_pct=60, total=5_000_000, always=6000, hit=0.9, agy_in=0):
    return {"days": 30, "claude": {"toolOutput": {"totalChars": total, "tools": [{"name": "Bash", "chars": int(total * bash_pct / 100), "results": 400, "sharePct": bash_pct}]},
                                   "cache": {"overall": {"hitRate": hit}}},
            "agy": {"cache": {"overall": {"input": agy_in, "cacheRead": 0}}}, "contextOverhead": {"alwaysLoadedEstTokens": always}}


class Personalisation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.entries = toolbox.load_catalog(CATALOG)["entries"]

    def ids(self, usage, installed=None, vault=None):
        return {s["id"]: s["reason"] for s in toolbox.suggestions(self.entries, installed or {}, usage, vault)}

    def test_cold_cache_skips_usage_rules(self):
        s = self.ids(None)
        self.assertNotIn("rtk", s)
        self.assertNotIn("claude-token-efficient", s)
        self.assertNotIn("serena", s)

    def test_rtk_reason_has_numbers(self):
        s = self.ids({"tok": tok()})
        self.assertIn("60% of your tool output characters in the last 30 days", s["rtk"])
        self.assertNotIn("rtk", self.ids({"tok": tok(bash_pct=10)}))
        self.assertNotIn("rtk", self.ids({"tok": tok(total=1000)}))

    def test_context_reason_is_honest(self):
        r = self.ids({"tok": tok()})["claude-token-efficient"]
        self.assertIn("4-12%", r)
        self.assertIn("overwrites", r)
        self.assertIn("90%", r)
        self.assertNotIn("claude-token-efficient", self.ids({"tok": tok(always=500)}))

    def test_subagents_and_vault_and_agy(self):
        s = self.ids({"tok": None, "subagents": 25}, vault=["a", "b", "obsidian-local-rest-api"])
        self.assertIn("25 subagent runs", s["serena"])
        self.assertIn("code-review-graph", s)
        self.assertIn("obsidian-skills", s)
        self.assertIn("mcp-obsidian", s)
        self.assertNotIn("serena", self.ids({"subagents": 3}))
        self.assertIn("agy-plugins", self.ids({"tok": tok(agy_in=10)}))

    def test_installed_and_not_recommended_skipped(self):
        s = self.ids({"tok": tok()}, installed={"rtk": "yes"})
        self.assertNotIn("rtk", s)
        for r in s.values():
            self.assertNotRegex(r.lower(), r"\b(save you|will save|guarantee)")

    def test_usage_monitor_says_optional(self):
        self.assertIn("Paneboard already shows", self.ids(None)["claude-code-usage-monitor"])


class Mock(BaseHTTPRequestHandler):
    log = []
    mode = {}

    def do_GET(self):
        Mock.log.append((self.path, dict(self.headers)))
        m = re.match(r"^/repos/([^/]+)/([^/]+)$", self.path)
        name = m.group(2) if m else ""
        mode = Mock.mode.get(name, "ok")
        if mode == "moved":
            self.send_response(301)
            self.send_header("Location", "https://api.github.com/repos/new-owner/%s" % name)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if mode in ("404", "403", "500"):
            self.send_response(int(mode))
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
            return
        if mode == "big":
            body = b"x" * (toolbox.MAX_BODY + 10)
        elif mode == "junk":
            body = b"not json"
        else:
            pushed = "2020-01-01T00:00:00Z" if mode == "stale" else "2026-12-01T00:00:00Z"
            body = json.dumps({"full_name": "%s/%s" % (m.group(1), name), "stargazers_count": 4242, "pushed_at": pushed,
                               "archived": mode == "archived", "license": {"spdx_id": "MIT", "name": "MIT License"}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class RefreshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock = ThreadingHTTPServer(("127.0.0.1", 0), Mock)
        cls.port = cls.mock.server_address[1]
        threading.Thread(target=cls.mock.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.mock.shutdown()
        cls.mock.server_close()

    def setUp(self):
        Mock.log, Mock.mode = [], {}
        self.cache = os.path.join(tempfile.mkdtemp(prefix="dock-tb-cache-"), "c.local.json")
        self.r = toolbox.GitHubRefresher(self.cache, "http://127.0.0.1:%d" % self.port)

    def test_stars_update_and_no_auth_header(self):
        out = self.r.refresh([("o", "a")])["results"]["o/a"]
        self.assertEqual((out["stars"], out["license"], out["stale"], out["archived"], out["moved"]), (4242, "MIT", False, False, False))
        h = {k.lower() for k in Mock.log[0][1]}
        self.assertNotIn("authorization", h)
        self.assertNotIn("cookie", h)

    def test_moved_stale_archived(self):
        Mock.mode = {"m": "moved", "s": "stale", "z": "archived"}
        res = self.r.refresh([("o", "m"), ("o", "s"), ("o", "z")])["results"]
        self.assertTrue(res["o/m"]["moved"])
        self.assertEqual(res["o/m"]["movedTo"], "new-owner/m")
        self.assertEqual(len(Mock.log), 3)  # redirect not followed
        self.assertTrue(res["o/s"]["stale"])
        self.assertTrue(res["o/z"]["archived"])

    def test_cache_24h(self):
        self.r.refresh([("o", "a")])
        out = self.r.refresh([("o", "a")])
        self.assertEqual((out["fromCache"], len(Mock.log)), (1, 1))
        later = toolbox.GitHubRefresher(self.cache, "http://127.0.0.1:%d" % self.port, now=lambda: time.time() + 25 * 3600)
        later.refresh([("o", "a")])
        self.assertEqual(len(Mock.log), 2)
        again = toolbox.GitHubRefresher(self.cache, "http://127.0.0.1:%d" % self.port)  # loaded from the file
        self.assertEqual(again.refresh([("o", "a")])["fromCache"], 1)

    def test_error_messages_without_exception_text(self):
        for mode, code in (("404", "not_found"), ("403", "rate_limited"), ("500", "upstream"), ("big", "too_large"), ("junk", "bad_reply")):
            Mock.mode = {"e": mode}
            r = toolbox.GitHubRefresher(None, "http://127.0.0.1:%d" % self.port).refresh([("o", "e")])["results"]["o/e"]
            self.assertEqual(r["error"], code)
            self.assertEqual(r["message"], toolbox.MESSAGES[code])
        dead = toolbox.GitHubRefresher(None, "http://127.0.0.1:1")
        r = dead.refresh([("o", "e")])["results"]["o/e"]
        self.assertIn(r["error"], ("network", "timeout"))
        self.assertNotRegex(r["message"], r"Errno|127\.0\.0\.1|Traceback")

    def test_cap_40(self):
        out = self.r.refresh([("o", "r%d" % i) for i in range(55)])
        self.assertTrue(out["capped"])
        self.assertEqual(len(out["results"]), 40)
        self.assertEqual(len(Mock.log), 40)

    def test_one_in_flight(self):
        gate = threading.Event()
        orig = self.r._one
        self.r._one = lambda o, r: (gate.wait(5), orig(o, r))[1]
        t = threading.Thread(target=self.r.refresh, args=([("o", "a")],))
        t.start()
        time.sleep(0.2)
        with self.assertRaises(toolbox.ToolboxError) as cx:
            self.r.refresh([("o", "b")])
        self.assertEqual(cx.exception.code, "busy")
        gate.set()
        t.join()

    def test_host_lock(self):
        r = toolbox.GitHubRefresher(None, "http://evil.example.com:80")
        self.assertEqual((r.scheme, r.host), ("https", "api.github.com"))
        r = toolbox.GitHubRefresher(None, "https://evil.example.com")
        self.assertEqual(r.host, "api.github.com")
        self.assertIsNone(toolbox.repo_of("https://geminicli.com/extensions/browse/"))
        self.assertIsNone(toolbox.repo_of("https://github.com/a/b/../../c"))
        self.assertEqual(toolbox.repo_of("https://github.com/a/b"), ("a", "b"))
        tb = toolbox.Toolbox(CATALOG, toolbox.Paths(), self.r)
        tb.refresh()
        for path, _ in Mock.log:
            self.assertRegex(path, r"^/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
        self.assertLessEqual(len(Mock.log), 40)

    def test_bad_ids(self):
        tb = toolbox.Toolbox(CATALOG, toolbox.Paths(), self.r)
        for bad in ("x", ["../x"], [1], {"a": 1}):
            with self.assertRaises(toolbox.ToolboxError):
                tb.refresh(bad)


class _TestServer(ThreadingHTTPServer):
    # Windows: SO_REUSEADDR lets a second process bind the same port; tests bind port 0 and never share listeners.
    allow_reuse_address = False
    daemon_threads = True


class ServerRoutes(unittest.TestCase):
    mock = srv = _old = None
    mthread = thread = None

    @classmethod
    def setUpClass(cls):
        try:
            cls._setup()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def _setup(cls):
        global PORT
        cls.mock = _TestServer(("127.0.0.1", 0), Mock)
        cls.mthread = threading.Thread(target=cls.mock.serve_forever, daemon=True)
        cls.mthread.start()
        cls._old = (serve.TOOLBOX, set(serve.ALLOWED_ORIGINS))
        cls.tmp = tempfile.mkdtemp(prefix="dock-tb-srv-")
        ref = toolbox.GitHubRefresher(os.path.join(cls.tmp, "c.local.json"), "http://127.0.0.1:%d" % cls.mock.server_address[1])
        serve.TOOLBOX = toolbox.Toolbox(CATALOG, toolbox.Paths(vault_plugins=os.path.join(cls.tmp, "v")), ref, lambda: None)
        cls.srv = _TestServer(("127.0.0.1", 0), serve.Handler)
        PORT = cls.srv.server_address[1]
        serve.ALLOWED_ORIGINS.update({"http://127.0.0.1:%d" % PORT, "http://localhost:%d" % PORT})
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.token = cls.call("GET", "/api/csrf")[1]["token"]

    @classmethod
    def tearDownClass(cls):
        for s, t in ((cls.srv, cls.thread), (cls.mock, cls.mthread)):
            if s is not None:
                if t is not None:
                    s.shutdown()
                s.server_close()
                if t is not None:
                    t.join(5)
        if cls._old is not None:
            serve.TOOLBOX = cls._old[0]
            serve.ALLOWED_ORIGINS.clear()
            serve.ALLOWED_ORIGINS.update(cls._old[1])

    @classmethod
    def call(cls, method, path, body=None, headers=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
        h = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body)
            h["Content-Type"] = "application/json"
        if host:
            h["Host"] = host
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            return r.status, json.loads(raw.decode("utf-8"))
        except ValueError:
            return r.status, raw

    def test_get(self):
        st, j = self.call("GET", "/api/toolbox")
        self.assertEqual(st, 200)
        self.assertTrue(j["entries"] and j["suggested"] is not None)
        self.assertEqual(self.call("GET", "/api/toolbox", host="evil.example.com")[0], 403)
        self.assertEqual(self.call("GET", "/api/toolbox", headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.call("GET", "/api/toolbox", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.call("POST", "/api/toolbox", {})[0], 405)
        self.assertEqual(self.call("PUT", "/api/toolbox/refresh", {})[0], 405)

    def test_refresh_protections(self):
        n = len(Mock.log)
        self.assertEqual(self.call("POST", "/api/toolbox/refresh", {})[0], 403)  # no token
        self.assertEqual(self.call("POST", "/api/toolbox/refresh", {}, {"X-Dock-Token": "nope"})[0], 403)
        self.assertEqual(self.call("POST", "/api/toolbox/refresh", {}, {"X-Dock-Token": self.token, "Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.call("POST", "/api/toolbox/refresh", {}, {"X-Dock-Token": self.token}, host="evil.example.com")[0], 403)
        self.assertEqual(len(Mock.log), n)  # nothing reached the network
        self.assertEqual(self.call("GET", "/api/toolbox/refresh")[0], 404)

    def test_refresh_ok_and_reflected(self):
        Mock.mode = {}
        st, j = self.call("POST", "/api/toolbox/refresh", {"ids": ["rtk"]}, {"X-Dock-Token": self.token})
        self.assertEqual(st, 200)
        self.assertEqual(j["results"]["rtk-ai/rtk"]["stars"], 4242)
        st, j = self.call("GET", "/api/toolbox")
        rtk = [e for e in j["entries"] if e["id"] == "rtk"][0]
        self.assertEqual(rtk["live"]["stars"], 4242)
        st, j = self.call("POST", "/api/toolbox/refresh", {"ids": "bad"}, {"X-Dock-Token": self.token})
        self.assertEqual(st, 400)


if __name__ == "__main__":
    unittest.main()
