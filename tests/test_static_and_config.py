"""Static-file allowlist and paneboard.config.json tests. Run: python -I -m unittest discover -s tests. Stdlib only."""
import atexit
import http.client
import json
import os
import re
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

PORT = 0  # ephemeral: set to the real bound port in setUpClass
_tmp = tempfile.mkdtemp(prefix="dock-static-test-")
atexit.register(shutil.rmtree, _tmp, True)
os.environ.setdefault("DOCK_PORT", "8795")  # only serve.py import-time default
os.environ.setdefault("DOCK_DATA_FILE", os.path.join(_tmp, "dock-data.local.json"))
os.environ.setdefault("DOCK_CAL_FILE", os.path.join(_tmp, "calendars.local.json"))
os.environ.setdefault("DOCK_JIRA_FILE", os.path.join(_tmp, "jira.local.json"))

from paneboard import agy_insights  # noqa: E402
from paneboard import config  # noqa: E402
if "PANEBOARD_DATA_DIR" not in os.environ:
    _DATA_TMP = tempfile.mkdtemp(prefix="paneboard-test-data-")  # never the checkout or the real data folder
    atexit.register(shutil.rmtree, _DATA_TMP, True)
    os.environ["PANEBOARD_DATA_DIR"] = _DATA_TMP
from paneboard import server as serve  # noqa: E402


def get(path, method="GET"):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    c.request(method, path, headers={"Host": "127.0.0.1"})
    r = c.getresponse()
    body = r.read()
    c.close()
    return r.status, body


class _TestServer(ThreadingHTTPServer):
    # Windows: SO_REUSEADDR lets a second process bind the same port; tests bind port 0 and never share listeners.
    allow_reuse_address = False
    daemon_threads = True


class StaticAllowlistTests(unittest.TestCase):
    srv = None
    thread = None

    @classmethod
    def setUpClass(cls):
        global PORT
        try:
            cls.srv = _TestServer(("127.0.0.1", 0), serve.Handler)
            PORT = cls.srv.server_address[1]
            cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
            cls.thread.start()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        if cls.srv is not None:
            if cls.thread is not None:
                cls.srv.shutdown()
            cls.srv.server_close()
            if cls.thread is not None:
                cls.thread.join(5)

    def test_index_is_served(self):
        for p in ("/index.html", "/", "/index.html?x=1"):
            s, b = get(p)
            self.assertEqual(s, 200, p)
            self.assertIn(b"<html", b.lower())
        self.assertEqual(get("/index.html", "HEAD")[0], 200)

    def test_everything_else_is_404(self):
        for p in ("/JIRALO~1.JSO", "/jiralo~1.jso", "/CALEND~1.JSO", "/serve.py", "/serve.py.", "/serve.py%20",
                  "/serve.py::$DATA", "/serve.py:$DATA", "/serve.py%3a%3a$DATA", "/..%5c", "/..%5cserve.py", "/..%2f..%2fserve.py",
                  "/%2e%2e/serve.py", "/dock.log", "/dock.log.1", "/calendars.local.json", "/jira.local.json",
                  "/dock-data.local.json", "/.git/config", "/README.md", "/tests/test_ics.py", "/toolbox/catalog.json",
                  "/config.py", "/paneboard.config.json", "/dock.config.json", "/index.html.", "/index.html%20", "/index.html/", "/INDEX.HTM~1",
                  "\serve.py", "/%5cserve.py", "//serve.py"):
            for m in ("GET", "HEAD"):
                self.assertEqual(get(p, m)[0], 404, (m, p))


class ConfigTests(unittest.TestCase):
    def test_defaults_are_generic(self):
        c = config.Config()
        self.assertEqual((c.host, c.port), ("127.0.0.1", 8765))
        self.assertIsNone(c.obsidian_vault)
        self.assertIsNone(c.memory_dir)
        self.assertEqual(c.git_repos, [])
        self.assertTrue(c.claude_root.endswith("/.claude/projects"))
        self.assertTrue(c.agy_root.endswith("/.gemini"))

    def test_values_and_bad_input(self):
        c = config.Config({"host": "0.0.0.0", "port": "x", "sources": {"git": {"repos": ["/a/b", 3, ""]}, "obsidian": {"vault": "/v"}}})
        self.assertEqual((c.host, c.port), ("127.0.0.1", 8765))  # non-loopback host and bad port are ignored
        self.assertEqual(len(c.git_repos), 1)
        self.assertTrue(c.obsidian_vault.endswith("/v"))

    def test_ipv6_loopback_host_falls_back_with_problem_note(self):
        c = config.Config({"host": "::1"})
        self.assertEqual(c.host, "127.0.0.1")  # the server cannot bind IPv6
        self.assertIn("host must be 127.0.0.1 or localhost", c.problem)
        ok = config.Config({"host": "localhost"})
        self.assertEqual(ok.host, "localhost")
        self.assertIsNone(ok.problem)

    def test_load_order_env_then_cwd(self):
        d = tempfile.mkdtemp(prefix="dock-cfg-")
        f = os.path.join(d, "x.json")
        with open(f, "w", encoding="utf-8") as fh:
            json.dump({"port": 9123, "sources": {"claudeMemory": {"dir": "/m"}}}, fh)
        old = os.environ.get("DOCK_CONFIG")
        try:
            os.environ["DOCK_CONFIG"] = f
            c = config.load()
            self.assertEqual(c.port, 9123)
            self.assertTrue(c.memory_dir.endswith("/m"))
            with open(f, "w", encoding="utf-8") as fh:
                fh.write("{not json")
            c = config.load()
            self.assertEqual(c.port, 8765)
            self.assertIn("could not read", c.problem)
        finally:
            if old is None:
                os.environ.pop("DOCK_CONFIG", None)
            else:
                os.environ["DOCK_CONFIG"] = old

    def _with_env(self, **kv):
        """Context-free helper: set env vars (None removes), return a restore callable."""
        old = {k: os.environ.get(k) for k in kv}
        for k, v in kv.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

        def restore():
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        return restore

    def test_env_alias_paneboard_wins_over_dock(self):
        # one check per alias class: port, data/calendar/jira files, toolbox paths, config path
        for name in ("PORT", "DATA_FILE", "CAL_FILE", "JIRA_FILE", "TOOLBOX_CACHE", "CONFIG"):
            restore = self._with_env(**{"PANEBOARD_" + name: None, "DOCK_" + name: None})
            try:
                self.assertIsNone(config.env(name))
                self.assertEqual(config.env(name, "dflt"), "dflt")
                os.environ["DOCK_" + name] = "legacy"
                self.assertEqual(config.env(name), "legacy")  # the old DOCK_ name keeps working
                os.environ["PANEBOARD_" + name] = "new"
                self.assertEqual(config.env(name), "new")  # PANEBOARD_ wins when both are set
                os.environ["PANEBOARD_" + name] = ""
                self.assertEqual(config.env(name), "legacy")  # empty counts as unset
            finally:
                restore()

    def test_paneboard_config_env_selects_file(self):
        d = tempfile.mkdtemp(prefix="pb-cfg-")
        fa, fb = os.path.join(d, "a.json"), os.path.join(d, "b.json")
        for fp, port in ((fa, 9101), (fb, 9102)):
            with open(fp, "w", encoding="utf-8") as fh:
                json.dump({"port": port}, fh)
        restore = self._with_env(PANEBOARD_CONFIG=fb, DOCK_CONFIG=fa)
        try:
            self.assertEqual(config.load().port, 9102)
            os.environ.pop("PANEBOARD_CONFIG")
            self.assertEqual(config.load().port, 9101)
        finally:
            restore()

    def test_config_file_lookup_order(self):
        self.assertEqual(config.FILENAME, "paneboard.config.json")
        self.assertEqual(config.LEGACY_FILENAME, "dock.config.json")
        restore = self._with_env(PANEBOARD_CONFIG=None, DOCK_CONFIG=None)
        try:
            names = [os.path.basename(p) for p in config.candidate_files()]
            self.assertEqual(names, ["paneboard.config.json", "dock.config.json", "paneboard.config.json", "dock.config.json"])
            dirs = [os.path.basename(os.path.dirname(p)) for p in config.candidate_files()[2:]]
            self.assertEqual(dirs, ["paneboard", "dock"])  # platform folder, then the legacy folder
            self.assertEqual(os.path.dirname(config.candidate_files()[0]), os.path.dirname(config.candidate_files()[1]))
            # load(): paneboard.config.json beats dock.config.json in the same folder; dock.config.json still works alone
            d = tempfile.mkdtemp(prefix="pb-order-")
            oldcwd = os.getcwd()
            try:
                os.chdir(d)
                with open("dock.config.json", "w", encoding="utf-8") as fh:
                    json.dump({"port": 9201}, fh)
                self.assertEqual(config.load().port, 9201)
                with open("paneboard.config.json", "w", encoding="utf-8") as fh:
                    json.dump({"port": 9202}, fh)
                self.assertEqual(config.load().port, 9202)
            finally:
                os.chdir(oldcwd)
        finally:
            restore()

    def test_example_file_parses(self):
        with open(os.path.join(HERE, "paneboard.config.example.json"), encoding="utf-8") as fh:
            self.assertIsInstance(json.load(fh), dict)

    def test_unconfigured_sources_report_not_configured(self):
        old = serve.VAULT, serve.MEMORY_DIR, serve.REPOS
        serve.VAULT, serve.MEMORY_DIR, serve.REPOS = None, None, []
        try:
            for fn in (serve.scan_obsidian, serve.scan_memory, serve.scan_worktrees):
                r = fn()
                self.assertEqual(r["status"], "not_configured")
                self.assertFalse(r["configured"])
                self.assertEqual(r["items"], [])
                self.assertIn("paneboard.config.json", r["error"])
        finally:
            serve.VAULT, serve.MEMORY_DIR, serve.REPOS = old

    def test_repo_names_come_from_configured_repos(self):
        agy_insights.configure(["/work/code/alpha", "/work/code/beta"])
        try:
            self.assertEqual(agy_insights.repo_of("/work/code/alpha/src/x.js", tool=True), ("alpha", "code"))
            self.assertEqual(agy_insights.repo_of("/work/code/gamma", tool=False), ("gamma", "code"))
            self.assertIsNone(agy_insights.repo_of("/elsewhere/x", tool=True))
            self.assertEqual(agy_insights.claude_repo("-work-code-alpha"), "alpha")
            self.assertEqual(agy_insights.claude_repo("-other-thing"), "other")
        finally:
            agy_insights.configure([])


class OnboardingAndTokenAliasTests(unittest.TestCase):
    """Tests for GET /api/onboarding/status and X-Paneboard-Token / X-Dock-Token CSRF header alias."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pb-onboard-")
        cls.existing_repo = os.path.join(cls.tmp, "secret-parent", "alpha-repo")
        cls.missing_repo = os.path.join(cls.tmp, "secret-parent", "missing-repo")
        os.makedirs(cls.existing_repo)
        cls._old = (serve.TERMINALS_ENABLED, list(serve.REPOS), set(serve.ALLOWED_ORIGINS), serve.log)
        serve.log = lambda msg: None
        cls.srv = _TestServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.srv.server_address[1]
        serve.ALLOWED_ORIGINS.update({"http://127.0.0.1:%d" % cls.port, "http://localhost:%d" % cls.port})
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        _, raw, _ = cls._req("GET", "/api/csrf")
        cls.token = json.loads(raw)["token"]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.thread.join(5)
        serve.TERMINALS_ENABLED, repos, origins, serve.log = cls._old
        serve.REPOS[:] = repos
        serve.ALLOWED_ORIGINS.clear()
        serve.ALLOWED_ORIGINS.update(origins)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def _req(cls, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=10)
        h = {"Host": "127.0.0.1:%d" % cls.port}
        if headers:
            h.update(headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        hdrs = dict(r.getheaders())
        c.close()
        return r.status, raw, hdrs

    def test_onboarding_status_shape_security_and_no_path_leak(self):
        serve.TERMINALS_ENABLED = False
        serve.REPOS[:] = [self.existing_repo, self.missing_repo]
        fake_which = lambda cmd: ("/usr/bin/" + cmd) if cmd in ("claude", "cmd", "bash") else None
        with mock.patch.object(shutil, "which", side_effect=fake_which), \
                mock.patch.object(subprocess, "run", side_effect=AssertionError("must not exec")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("must not exec")):
            st, raw, hdrs = self._req("GET", "/api/onboarding/status")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        self.assertEqual(hdrs.get("Content-Security-Policy"), serve.API_CSP)
        self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(hdrs.get("X-Frame-Options"), "DENY")
        self.assertEqual(hdrs.get("Referrer-Policy"), "no-referrer")

        d = json.loads(raw)
        self.assertIn(d["os"], ("nt", "posix"))
        self.assertIn(d["platform"], ("windows", "macos", "linux"))
        self.assertIsInstance(d["pty"]["available"], bool)
        self.assertIn(d["pty"]["backend"], ("pywinpty", "stdlib-pty", "pipe-fallback"))
        self.assertFalse(d["terminalsEnabled"])
        self.assertTrue(d["needsOnboarding"])
        self.assertEqual(d["bindHost"], serve.HOST)
        self.assertEqual(d["reposCount"], 2)
        self.assertEqual([(r["name"], r["exists"]) for r in d["repos"]],
                         [("alpha-repo", True), ("missing-repo", False)])
        for r in d["repos"]:
            self.assertRegex(r["id"], r"^r[0-9a-f]{10}$")
            self.assertEqual(set(r), {"id", "name", "exists"})
        self.assertEqual([(t["id"], t["label"], t["kind"]) for t in d["tools"]], [
            ("claude", "Claude Code", "agent"),
            ("codex", "Codex", "agent"),
            ("gemini", "Gemini CLI", "agent"),
            ("agy", "agy", "agent"),
            ("shell", "Default shell", "shell"),
        ])
        by_id = {t["id"]: t["found"] for t in d["tools"]}
        self.assertTrue(by_id["claude"])
        self.assertFalse(by_id["codex"])
        self.assertFalse(by_id["gemini"])
        self.assertFalse(by_id["agy"])
        self.assertTrue(by_id["shell"])
        self.assertEqual(d["appTiles"], [{"name": "Grok", "kind": "app_tile"}, {"name": "Muse", "kind": "app_tile"}])

        # Never leaks full filesystem paths or parent folder names
        text = raw.decode("utf-8")
        for leak in (self.tmp, self.tmp.replace("\\", "/"), "secret-parent", "/usr/bin",
                     os.path.expanduser("~"), os.path.expanduser("~").replace("\\", "/")):
            self.assertNotIn(leak, text)
            self.assertNotIn(json.dumps(leak)[1:-1], text)

    def test_onboarding_needs_onboarding_flag_and_method_guards(self):
        serve.TERMINALS_ENABLED = True
        serve.REPOS[:] = [self.existing_repo]
        st, raw, _ = self._req("GET", "/api/onboarding/status")
        self.assertEqual(st, 200)
        self.assertFalse(json.loads(raw)["needsOnboarding"])

        serve.REPOS[:] = []
        st, raw, _ = self._req("GET", "/api/onboarding/status")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["needsOnboarding"])
        self.assertEqual(json.loads(raw)["reposCount"], 0)

        # Cross-origin / bad Host -> 403; write methods -> 405
        self.assertEqual(self._req("GET", "/api/onboarding/status", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self._req("GET", "/api/onboarding/status", headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self._req("GET", "/api/onboarding/status", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        for m in ("POST", "PUT", "PATCH", "DELETE"):
            self.assertEqual(self._req(m, "/api/onboarding/status", {})[0], 405, m)

    def test_x_paneboard_token_and_legacy_x_dock_token_alias(self):
        # X-Paneboard-Token works
        st, raw, _ = self._req("POST", "/api/mcp/check", {"command": "definitely-not-a-cmd-xyz"},
                               headers={"X-Paneboard-Token": self.token})
        self.assertEqual(st, 200, raw)
        self.assertTrue(json.loads(raw)["ok"])

        # Legacy X-Dock-Token continues to work
        st, raw, _ = self._req("POST", "/api/mcp/check", {"command": "definitely-not-a-cmd-xyz"},
                               headers={"X-Dock-Token": self.token})
        self.assertEqual(st, 200, raw)
        self.assertTrue(json.loads(raw)["ok"])

        # Missing or wrong token rejected
        self.assertEqual(self._req("POST", "/api/mcp/check", {"command": "node"})[0], 403)
        self.assertEqual(self._req("POST", "/api/mcp/check", {"command": "node"},
                                   headers={"X-Paneboard-Token": "wrong-token"})[0], 403)
        self.assertEqual(self._req("POST", "/api/mcp/check", {"command": "node"},
                                   headers={"X-Dock-Token": "wrong-token"})[0], 403)


def _hex_to_rgb(val):
    h = val.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _wcag_contrast(hex_a, hex_b):
    def lum(rgb):
        out = []
        for c in rgb:
            s = c / 255.0
            out.append(s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4)
        return 0.2126 * out[0] + 0.7152 * out[1] + 0.0722 * out[2]
    l1, l2 = sorted((lum(_hex_to_rgb(hex_a)), lum(_hex_to_rgb(hex_b))), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


def _extract_shade_vars(css_text, shade):
    m = re.search(r':root\[data-theme="' + re.escape(shade) + r'"\]\s*\{([^}]+)\}', css_text)
    if not m:
        return None
    body = m.group(1)
    props = {}
    for pm in re.finditer(r'(--[a-z0-9-]+|color-scheme)\s*:\s*([^;]+)', body):
        props[pm.group(1).strip()] = pm.group(2).strip()
    return props


class ThemeAndTypographyTests(unittest.TestCase):
    """Verify 6-shade theme system, live OS auto listener, WCAG AA contrast, typography, and zero inline handlers."""

    HTML_FILES = (
        os.path.join(HERE, "paneboard", "static", "index.html"),
        os.path.join(HERE, "docs", "storyboard", "index.html"),
        os.path.join(HERE, "docs", "demo", "index.html"),
    )
    CONCRETE_SHADES = ("light", "dark", "dusk", "midnight", "sand")
    ALL_MODES = ("auto", "light", "dark", "dusk", "midnight", "sand")
    REQUIRED_VARS = (
        "--bg", "--bg2", "--glass", "--glass-2", "--line", "--line-2",
        "--text", "--muted", "--faint", "--accent", "--accent-ink",
        "--mint", "--amber", "--rose", "--violet",
        "--shadow", "--blob1", "--blob2", "--blob3", "color-scheme",
    )

    def _read_parts(self, path):
        with open(path, encoding="utf-8") as fh:
            html = fh.read()
        style = re.search(r"<style>(.*?)</style>", html, re.S)
        script = re.search(r"<script>(.*?)</script>", html, re.S)
        self.assertIsNotNone(style, path)
        self.assertIsNotNone(script, path)
        return html, style.group(1), script.group(1)

    def test_all_six_themes_css_vars_and_wcag_aa_contrast(self):
        for path in self.HTML_FILES:
            _, css, js = self._read_parts(path)
            for mode in self.ALL_MODES:
                self.assertIn("'" + mode + "'", js, (path, mode))
            self.assertIn("prefers-color-scheme: dark", js, path)
            self.assertIn("addEventListener('change'", js, path)
            self.assertRegex(css, r"select option[^{]*\{[^}]*background\s*:\s*var\(--bg2\)[^}]*color\s*:\s*var\(--text\)", path)
            for font_tok in ("Manrope", "Segoe UI", "-apple-system", "JetBrains Mono", "Cascadia Mono", "SF Mono"):
                self.assertIn(font_tok, css, (path, font_tok))
            for shade in self.CONCRETE_SHADES:
                props = _extract_shade_vars(css, shade)
                self.assertIsNotNone(props, (path, shade))
                for var in self.REQUIRED_VARS:
                    self.assertIn(var, props, (path, shade, var))
                expected_cs = "light" if shade in ("light", "sand") else "dark"
                self.assertEqual(props["color-scheme"], expected_cs, (path, shade))
                for fg in ("--text", "--muted", "--faint", "--accent", "--mint", "--amber", "--rose", "--violet"):
                    for bg in ("--bg", "--bg2"):
                        ratio = _wcag_contrast(props[fg], props[bg])
                        self.assertGreaterEqual(ratio, 4.5, "%s %s %s vs %s contrast %.2f < 4.5" % (path, shade, fg, bg, ratio))
                ink_ratio = _wcag_contrast(props["--accent-ink"], props["--accent"])
                self.assertGreaterEqual(ink_ratio, 4.5, "%s %s --accent-ink vs --accent contrast %.2f < 4.5" % (path, shade, ink_ratio))

    def test_app_settings_picker_and_zero_inline_handlers(self):
        app_path = self.HTML_FILES[0]
        html, css, js = self._read_parts(app_path)
        self.assertIn("function applyTheme()", js)
        self.assertIn("cleanTheme(", js)
        self.assertIn("dataset.themeMode", js)
        self.assertIn('role="radiogroup"', js)
        for mode in self.ALL_MODES:
            self.assertIn(".th-dot.th-" + mode, css)
        for path in self.HTML_FILES:
            with open(path, encoding="utf-8") as fh:
                raw = fh.read()
            hits = re.findall(r"<[a-z][^>]*\bon[a-z]{2,20}\s*=", raw, re.I)
            self.assertEqual(hits, [], (path, hits))

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_app_and_storyboard_scripts_pass_node_check(self):
        with tempfile.TemporaryDirectory(prefix="pb-theme-js-") as td:
            for idx, path in enumerate(self.HTML_FILES[:2]):
                _, _, js = self._read_parts(path)
                js_path = os.path.join(td, "script_%d.js" % idx)
                with open(js_path, "w", encoding="utf-8") as fh:
                    fh.write(js)
                r = subprocess.run(["node", "--check", js_path], capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 0, "node --check failed for %s:\n%s" % (path, r.stderr))


if __name__ == "__main__":
    unittest.main()
