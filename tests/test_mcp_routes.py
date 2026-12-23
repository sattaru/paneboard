"""Tests for the read-only MCP routes in serve.py (/api/mcp, /api/mcp/catalog, /api/mcp/snippet, POST /api/mcp/check).

Run: python -m unittest tests.test_mcp_routes. Stdlib only. Ephemeral port, no network, nothing executed.
"""
import atexit
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
_tmp = tempfile.mkdtemp(prefix="dock-mcp-test-")
atexit.register(shutil.rmtree, _tmp, True)
os.environ.setdefault("DOCK_PORT", "8799")  # only serve.py import-time default; the test server binds port 0
os.environ.setdefault("DOCK_DATA_FILE", os.path.join(_tmp, "dock-data.local.json"))
os.environ.setdefault("DOCK_CAL_FILE", os.path.join(_tmp, "cal.local.json"))
os.environ.setdefault("DOCK_JIRA_FILE", os.path.join(_tmp, "jira.local.json"))
os.environ.setdefault("DOCK_TOOLBOX_CACHE", os.path.join(_tmp, "toolbox.cache.local.json"))

if "PANEBOARD_DATA_DIR" not in os.environ:
    _DATA_TMP = tempfile.mkdtemp(prefix="paneboard-test-data-")  # never the checkout or the real data folder
    atexit.register(shutil.rmtree, _DATA_TMP, True)
    os.environ["PANEBOARD_DATA_DIR"] = _DATA_TMP

from paneboard import server as serve  # noqa: E402
from paneboard import mcp_scan  # noqa: E402

CANARY = "zqxCANARY7f3a9b2c4d5e6f708192a3b4c5d6e7f8"
REAL_HOME = os.path.expanduser("~")


def _claude_json(n_extra=0):
    servers = {
        "github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github", "--api-key", CANARY],
                   "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": CANARY, "OTHER": "plain-" + CANARY}},
        "remote": {"type": "http", "url": "https://user:%s@mcp.example.com/mcp?token=%s" % (CANARY, CANARY),
                   "headers": {"Authorization": "Bearer " + CANARY, "X-Api-Key": CANARY}},
        "local": {"command": os.path.join(REAL_HOME, "bin", "srv.exe"), "args": [os.path.join(REAL_HOME, "data"), CANARY]},
    }
    for i in range(n_extra):
        servers["extra%d" % i] = {"command": "uvx", "args": ["mcp-server-fetch"], "env": {"K%d" % i: CANARY}}
    return {"mcpServers": servers, "oauthAccount": {"emailAddress": "someone@example.com", "token": CANARY}}


class _TestServer(ThreadingHTTPServer):
    # Windows: SO_REUSEADDR lets a second process bind the same port; tests bind port 0 and never share listeners.
    allow_reuse_address = False
    daemon_threads = True


class McpRoutes(unittest.TestCase):
    srv = thread = _old = None
    port = 0

    @classmethod
    def setUpClass(cls):
        try:
            cls._setup()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def _setup(cls):
        cls.home = tempfile.mkdtemp(prefix="dock-mcp-home-")
        cls.repo = os.path.join(cls.home, "repo")
        os.makedirs(cls.repo)
        cls.write_home(_claude_json())
        os.makedirs(os.path.join(cls.home, ".cursor"))
        with open(os.path.join(cls.home, ".cursor", "mcp.json"), "w", encoding="utf-8") as f:
            f.write('{"mcpServers": {"x": {"env": {"T": "%s"}}' % CANARY)  # broken JSON with a secret inside
        with open(os.path.join(cls.repo, ".mcp.json"), "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"proj": {"command": "node", "args": ["server.js"], "env": {"DB_PASSWORD": CANARY}}}}, f)
        cls._old = (serve.MCP_PATHS, list(serve.REPOS), serve.MCP_CATALOG, serve.MCP_MAX_RESPONSE, set(serve.ALLOWED_ORIGINS))
        serve.MCP_PATHS = mcp_scan.Paths(home=cls.home, appdata=None, claude_config_dir=None, managed_dirs=[])
        serve.REPOS[:] = [cls.repo]
        cls.srv = _TestServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.srv.server_address[1]
        serve.ALLOWED_ORIGINS.update({"http://127.0.0.1:%d" % cls.port, "http://localhost:%d" % cls.port})
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.token = cls.call("GET", "/api/csrf")[1]["token"]

    @classmethod
    def tearDownClass(cls):
        if cls.srv is not None:
            if cls.thread is not None:
                cls.srv.shutdown()
            cls.srv.server_close()
            if cls.thread is not None:
                cls.thread.join(5)
        if cls._old is not None:
            serve.MCP_PATHS, repos, serve.MCP_CATALOG, serve.MCP_MAX_RESPONSE, origins = cls._old
            serve.REPOS[:] = repos
            serve.ALLOWED_ORIGINS.clear()
            serve.ALLOWED_ORIGINS.update(origins)
        serve._mcp_cache.update(at=0.0, data=None)
        for d in (getattr(cls, "home", None), getattr(cls, "repo", None)):
            if d:
                shutil.rmtree(d, ignore_errors=True)

    def setUp(self):
        serve._mcp_cache.update(at=0.0, data=None)

    @classmethod
    def write_home(cls, obj):
        with open(os.path.join(cls.home, ".claude.json"), "w", encoding="utf-8") as f:
            json.dump(obj, f)

    @classmethod
    def call(cls, method, path, body=None, headers=None, host=None, raw=None):
        c = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=10)
        h = dict(headers or {})
        data = raw
        if body is not None:
            data = json.dumps(body)
            h["Content-Type"] = "application/json"
        if host:
            h["Host"] = host
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = r.read()
        hdrs = {k.lower(): v for k, v in r.getheaders()}
        c.close()
        cls.last_headers, cls.last_raw = hdrs, out.decode("utf-8", "replace")
        try:
            return r.status, json.loads(out.decode("utf-8"))
        except ValueError:
            return r.status, out

    def assertClean(self, text):
        self.assertNotIn(CANARY, text)
        self.assertNotIn("zqxCANARY", text)
        self.assertNotIn("someone@example.com", text)
        low = text.lower().replace("\\\\", "/").replace("\\", "/")
        for p in (REAL_HOME, self.home, self.repo):
            self.assertNotIn(p.lower().replace("\\", "/"), low)

    def post_check(self, body, headers=None, raw=None):
        h = {"X-Dock-Token": self.token}
        h.update(headers or {})
        return self.call("POST", "/api/mcp/check", body=body, headers=h, raw=raw)

    # ------------------------------------------------------------- GET /api/mcp
    def test_scan_shape_masking_and_no_store(self):
        st, j = self.call("GET", "/api/mcp")
        self.assertEqual(st, 200)
        self.assertEqual(self.last_headers.get("cache-control"), "no-store")
        self.assertClean(self.last_raw)
        by = {c["id"]: c for c in j["clients"]}
        cc = by["claude-code"]
        self.assertTrue(cc["detected"])
        names = {s["name"]: s for s in cc["servers"]}
        self.assertEqual(set(names), {"github", "remote", "local", "proj"})
        self.assertIn("GITHUB_PERSONAL_ACCESS_TOKEN", names["github"]["envKeys"])
        self.assertEqual(names["remote"]["transport"], "http")
        self.assertTrue(names["remote"]["headerKeys"])
        self.assertIn("~/.claude.json", [f["path"] for f in cc["files"]])
        self.assertIsInstance(j["checked"], list)
        self.assertTrue(j["checked"] and len(j["checked"]) <= serve.MCP_MAX_CHECKED)
        self.assertEqual(j["trackedRepos"], 1)

    def test_bad_file_is_isolated(self):
        st, j = self.call("GET", "/api/mcp")
        self.assertEqual(st, 200)
        cur = [c for c in j["clients"] if c["id"] == "cursor"][0]
        self.assertTrue(cur["detected"])
        self.assertFalse(cur["files"][0]["ok"])
        self.assertIn("invalid JSON", cur["files"][0]["error"])
        self.assertEqual(cur["files"][0]["path"], "~/.cursor/mcp.json")
        self.assertTrue([c for c in j["clients"] if c["id"] == "claude-code"][0]["servers"])  # others still listed
        self.assertClean(self.last_raw)

    def test_cache_and_refresh(self):
        st, j = self.call("GET", "/api/mcp")
        n = len([c for c in j["clients"] if c["id"] == "claude-code"][0]["servers"])
        try:
            self.write_home(_claude_json(n_extra=2))
            j2 = self.call("GET", "/api/mcp")[1]
            self.assertEqual(len([c for c in j2["clients"] if c["id"] == "claude-code"][0]["servers"]), n)  # cached
            j3 = self.call("GET", "/api/mcp?refresh=1")[1]
            self.assertEqual(len([c for c in j3["clients"] if c["id"] == "claude-code"][0]["servers"]), n + 2)
            self.assertClean(self.last_raw)
        finally:
            self.write_home(_claude_json())

    def test_response_size_capped(self):
        try:
            self.write_home(_claude_json(n_extra=60))
            serve.MCP_MAX_RESPONSE = 6000
            st, j = self.call("GET", "/api/mcp?refresh=1")
            self.assertEqual(st, 200)
            self.assertLessEqual(len(self.last_raw.encode("utf-8")), 6000)
            self.assertTrue(j.get("truncated"))
        finally:
            serve.MCP_MAX_RESPONSE = self._old[3]
            self.write_home(_claude_json())

    def test_host_origin_and_methods(self):
        for p in ("/api/mcp", "/api/mcp/catalog", "/api/mcp/snippet?id=memory&client=cursor&os=posix"):
            self.assertEqual(self.call("GET", p, host="evil.example.com")[0], 403)
            self.assertEqual(self.call("GET", p, headers={"Origin": "http://evil.example"})[0], 403)
            self.assertEqual(self.call("GET", p, headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        for m, p in (("POST", "/api/mcp"), ("PUT", "/api/mcp"), ("POST", "/api/mcp/catalog"), ("DELETE", "/api/mcp/snippet"),
                     ("PUT", "/api/mcp/check"), ("PATCH", "/api/mcp/check"), ("GET", "/api/mcp/check")):
            self.assertEqual(self.call(m, p, body=None if m == "GET" else {})[0], 405, (m, p))

    def test_source_files_not_served(self):
        for p in ("/mcp_scan.py", "/mcp_snippets.py", "/mcp/catalog.json", "/serve.py", "/api/mcp/../serve.py"):
            self.assertEqual(self.call("GET", p)[0], 404, p)

    # ------------------------------------------------------------- catalog + snippet
    def test_catalog_shape(self):
        st, j = self.call("GET", "/api/mcp/catalog")
        self.assertEqual(st, 200)
        self.assertEqual(self.last_headers.get("cache-control"), "no-store")
        self.assertIn("cursor", j["clients"])
        self.assertEqual(j["note"], "Paneboard does not write configs. Paste it yourself.")
        self.assertIn(j["os"], ("posix", "nt"))
        ids = [e["id"] for e in j["entries"]]
        self.assertIn("memory", ids)
        for e in j["entries"]:
            self.assertTrue({"id", "name", "risk", "note", "verifiedAt"} <= set(e))
        self.assertClean(self.last_raw)

    def test_snippet_ok(self):
        for client, fmt in (("cursor", "json"), ("codex", "toml"), ("claude-code-cli", "shell")):
            for osn in ("posix", "nt"):
                st, j = self.call("GET", "/api/mcp/snippet?id=memory&client=%s&os=%s" % (client, osn))
                self.assertEqual(st, 200, (client, osn))
                self.assertEqual(self.last_headers.get("cache-control"), "no-store")
                self.assertEqual(j["format"], fmt)
                self.assertTrue(j["text"].strip())
                self.assertEqual(j["note"], "Paneboard does not write configs. Paste it yourself.")

    def test_snippet_bad_params(self):
        bad = ("/api/mcp/snippet", "/api/mcp/snippet?id=nope-nope&client=cursor&os=posix",
               "/api/mcp/snippet?id=..%2Fetc&client=cursor&os=posix",
               "/api/mcp/snippet?id=memory&client=%3Cscript%3Ezq&os=posix", "/api/mcp/snippet?id=memory&client=cursor&os=win",
               "/api/mcp/snippet?id=memory&id=fetch&client=cursor&os=posix", "/api/mcp/snippet?id=MEMORY&client=cursor&os=posix",
               "/api/mcp/snippet?id=memory&client=cursor")
        for p in bad:
            st, j = self.call("GET", p)
            self.assertEqual(st, 400, p)
            self.assertEqual(j["error"], "bad_request")
            for s in ("<script>", "zq", "..", "nope-nope", "MEMORY", "win"):
                self.assertNotIn(s, self.last_raw)

    # ------------------------------------------------------------- POST /api/mcp/check
    def test_check_protections(self):
        self.assertEqual(self.call("POST", "/api/mcp/check", {"command": "python"})[0], 403)  # no token
        self.assertEqual(self.post_check({"command": "python"}, {"X-Dock-Token": "nope"})[0], 403)
        self.assertEqual(self.post_check({"command": "python"}, {"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.call("POST", "/api/mcp/check", {"command": "python"}, {"X-Dock-Token": self.token}, host="evil.example.com")[0], 403)
        self.assertEqual(self.post_check(None, {"Content-Type": "application/json"}, raw="{" + " " * 5000 + "}")[0], 413)
        for cmd in ("", "a" * 129, "C:/Windows/notepad.exe", "/bin/sh", "../x", "rm -rf /", "a;b", 5, None, ["x"]):
            self.assertEqual(self.post_check({"command": cmd})[0], 400, cmd)

    def test_check_never_executes(self):
        seen = []

        def fake_which(cmd, mode=os.F_OK | os.X_OK, path=None):
            seen.append(cmd)
            return os.path.join(REAL_HOME, "bin", cmd + ".exe") if cmd == "fakebin" else None

        def boom(*a, **k):
            raise AssertionError("a process was started")

        with mock.patch.object(mcp_scan.shutil, "which", fake_which), mock.patch.object(subprocess, "Popen", boom), \
                mock.patch.object(os, "system", boom):
            st, j = self.post_check({"command": "fakebin"})
            self.assertEqual((st, j["found"]), (200, True))
            self.assertClean(self.last_raw)  # the home folder in the found path is masked
            st, j = self.post_check({"command": "nothere-xyz"})
            self.assertEqual((st, j["found"], j["path"]), (200, False, None))
        self.assertEqual(seen, ["fakebin", "nothere-xyz"])

    # ------------------------------------------------------------- degraded modes
    def test_import_failure_is_a_clear_json_error(self):
        with mock.patch.dict(sys.modules, {"paneboard.mcp_scan": None}):
            st, j = self.call("GET", "/api/mcp?refresh=1")
            self.assertEqual((st, j["error"]), (503, "unavailable"))
            self.assertIn("rest of Paneboard still works", j["message"])
            self.assertEqual(self.post_check({"command": "python"})[0], 503)
            self.assertEqual(self.call("GET", "/api/csrf")[0], 200)
            self.assertEqual(self.call("GET", "/index.html")[0], 200)
        with mock.patch.dict(sys.modules, {"paneboard.mcp_snippets": None}):
            self.assertEqual(self.call("GET", "/api/mcp/catalog")[0], 503)
            self.assertEqual(self.call("GET", "/api/mcp/snippet?id=memory&client=cursor&os=posix")[0], 503)
        self.assertEqual(self.call("GET", "/api/mcp?refresh=1")[0], 200)  # back to normal

    def test_broken_catalog(self):
        bad = os.path.join(self.home, "bad-catalog.json")
        with open(bad, "w", encoding="utf-8") as f:
            f.write('{"version": 1, "servers": [{"id": "x"}]}')
        try:
            serve.MCP_CATALOG = bad
            st, j = self.call("GET", "/api/mcp/catalog")
            self.assertEqual((st, j["error"]), (503, "unavailable"))
            self.assertClean(self.last_raw)
            self.assertNotIn("bad-catalog", self.last_raw)
            self.assertEqual(self.call("GET", "/api/mcp")[0], 200)
        finally:
            serve.MCP_CATALOG = self._old[2]

    def test_scan_exception_is_generic_500(self):
        with mock.patch.object(mcp_scan, "scan", side_effect=RuntimeError(REAL_HOME + " " + CANARY)):
            st, j = self.call("GET", "/api/mcp?refresh=1")
        self.assertEqual((st, j["error"]), (500, "server"))
        self.assertClean(self.last_raw)


if __name__ == "__main__":
    unittest.main()
