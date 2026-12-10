import copy
import json
import os
import re
import shlex
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from paneboard import mcp_snippets as ms  # noqa: E402

CATALOG = os.path.join(ROOT, "paneboard", "data", "mcp_catalog.json")

GOOD = {
    "id": "demo", "name": "Demo", "repo": "https://example.com/demo",
    "transport": "stdio", "stdio": {"command": "npx", "args": ["-y", "pkg", "<PATH>"]},
    "secrets": ["DEMO_TOKEN"], "risk": "low", "note": "n", "verifiedAt": "2026-12-08",
}
HTTP = {
    "id": "remote", "name": "Remote", "repo": "https://example.com/r",
    "transport": "http", "http": {"url": "https://example.com/mcp"},
    "secrets": ["REMOTE_TOKEN"], "risk": "medium", "note": "", "verifiedAt": "2026-12-08",
}
SPACE = copy.deepcopy(GOOD)
SPACE["stdio"]["args"] = ["a b", "it's", 'say "hi"', "<PATH>"]


def bad(base, **kw):
    e = copy.deepcopy(base)
    for k, v in kw.items():
        if v is None:
            e.pop(k, None)
        else:
            e[k] = v
    return e


def entries():
    return ms.load_catalog(CATALOG) + [GOOD, HTTP, SPACE]


def render_all():
    for e in entries():
        for c in ms.CLIENTS:
            for o in ("posix", "nt"):
                yield e, c, o, ms.snippet(e, c, o)


class Validation(unittest.TestCase):
    def test_good(self):
        ms.validate_entry(GOOD)
        ms.validate_entry(HTTP)

    def test_bad_entries(self):
        cases = [
            bad(GOOD, extra=1), bad(GOOD, id="Bad_ID"), bad(GOOD, id="a" * 41),
            bad(GOOD, id=""), bad(GOOD, name="x" * 81), bad(GOOD, risk="none"),
            bad(GOOD, secrets=["lower"]), bad(GOOD, secrets=["A" * 65]),
            bad(GOOD, secrets=["X", "X"]), bad(GOOD, transport="ws"),
            bad(GOOD, verifiedAt="today"), bad(GOOD, note="x" * 401),
            bad(GOOD, verified=True), bad(GOOD, note="a\nb"),
            bad(GOOD, stdio={"command": "npx", "extra": 1}),
            bad(GOOD, http={"url": "https://x.io/"}),
            bad(GOOD, name=None),
            bad(HTTP, http={"url": "http://example.com/mcp"}),
            bad(HTTP, http={"url": "https://user:pw@example.com/mcp"}),
            bad(HTTP, http={"url": "https://u@example.com/mcp"}),
            bad(HTTP, http={"url": "https://example.com/mcp?token=1"}),
            bad(HTTP, http={"url": "https://example.com/mcp", "x": 1}),
            bad(HTTP, secrets=["A", "B"]),
            bad(HTTP, repo="http://example.com"),
        ]
        for c in cases:
            with self.assertRaises(ms.CatalogError, msg=repr(c)):
                ms.validate_entry(c)

    def test_load_catalog_errors(self):
        with tempfile.TemporaryDirectory() as d:
            def w(obj, raw=None):
                p = os.path.join(d, "c.json")
                with open(p, "w", encoding="utf-8") as f:
                    f.write(raw if raw is not None else json.dumps(obj))
                return p
            with self.assertRaises(ms.CatalogError):
                ms.load_catalog(w(None, "not json"))
            with self.assertRaises(ms.CatalogError):
                ms.load_catalog(w({"version": 1, "servers": [GOOD, GOOD]}))
            with self.assertRaises(ms.CatalogError):
                ms.load_catalog(w({"version": 2, "servers": []}))
            with self.assertRaises(ms.CatalogError):
                ms.load_catalog(w({"version": 1, "servers": [], "x": 1}))
            self.assertEqual(len(ms.load_catalog(w({"version": 1, "servers": [GOOD, HTTP]}))), 2)

    def test_shipped_catalog(self):
        cat = ms.load_catalog(CATALOG)
        self.assertGreaterEqual(len(cat), 8)
        for e in cat:
            if e.get("verified") is not True:
                self.assertIn("check before publishing", e["note"].lower())


class Rendering(unittest.TestCase):
    def test_render_all(self):
        n = 0
        for e, c, o, s in render_all():
            self.assertIsInstance(s, str)
            self.assertTrue(s.strip())
            n += 1
        self.assertEqual(n, len(entries()) * len(ms.CLIENTS) * 2)

    def test_json_parses_and_no_note_key(self):
        for e, c, o, s in render_all():
            if c in ("claude-code-cli", "codex"):
                continue
            d = json.loads(s)
            self.assertNotIn("_note", d)
            self.assertNotIn("Paneboard does not write", s)
            top = "servers" if c == "vscode" else "mcpServers"
            self.assertIn(e["id"], d[top])

    def test_toml_parses(self):
        if sys.version_info < (3, 11):
            self.skipTest("tomllib needs 3.11")
        import tomllib
        for e, c, o, s in render_all():
            if c == "codex":
                d = tomllib.loads(s)
                self.assertIn(e["id"], d["mcp_servers"])

    def test_note_in_comment_formats(self):
        for e, c, o, s in render_all():
            if c in ("claude-code-cli", "codex"):
                self.assertTrue(s.startswith("# " + ms.NOTE + "\n"))
        self.assertEqual(ms.snippet_note(), ms.NOTE)

    def test_no_real_secrets(self):
        pat = re.compile(r"ghp_|sk-|AKIA|github_pat_")
        for e, c, o, s in render_all():
            self.assertIsNone(pat.search(s), (e["id"], c))

    def test_placeholders_present(self):
        for e, c, o, s in render_all():
            for n in e["secrets"]:
                self.assertIn("<YOUR_%s>" % n, s, (e["id"], c, o))

    def test_no_personal_strings(self):
        _FORBIDDEN = ("sat" + "ta", "imer" + "zn", "prav" + "een")
        for e, c, o, s in render_all():
            low = s.lower()
            for w in _FORBIDDEN:
                self.assertNotIn(w, low)
        with open(CATALOG, encoding="utf-8") as f:
            low = f.read().lower()
        for w in _FORBIDDEN:
            self.assertNotIn(w, low)

    def test_http_only_https(self):
        for e, c, o, s in render_all():
            for u in re.findall(r"https?://[^\s\"']+", s):
                self.assertTrue(u.startswith("https://"), u)

    def test_cli_quoting_posix(self):
        lines = ms.snippet(SPACE, "claude-code-cli", "posix").splitlines()
        toks = shlex.split(lines[1])
        self.assertEqual(toks[toks.index("--") + 1:], ["npx"] + SPACE["stdio"]["args"])
        self.assertIn("DEMO_TOKEN=<YOUR_DEMO_TOKEN>", toks)
        self.assertIn("'a b'", lines[1])
        self.assertIn("'<PATH>'", lines[1])

    def test_cli_quoting_nt(self):
        s = ms.snippet(SPACE, "claude-code-cli", "nt").splitlines()[1]
        self.assertIn('"a b"', s)
        self.assertIn('"<PATH>"', s)
        self.assertIn('"say \\"hi\\""', s)
        self.assertIn("-- cmd /c npx", s)

    def test_args_stay_list_in_json(self):
        d = json.loads(ms.snippet(SPACE, "cursor", "posix"))
        self.assertEqual(d["mcpServers"]["demo"]["args"], SPACE["stdio"]["args"])
        d = json.loads(ms.snippet(SPACE, "vscode", "posix"))
        self.assertEqual(d["servers"]["demo"]["args"], SPACE["stdio"]["args"])

    def test_nt_wraps_npx_only(self):
        d = json.loads(ms.snippet(GOOD, "claude-desktop", "nt"))["mcpServers"]["demo"]
        self.assertEqual(d["command"], "cmd")
        self.assertEqual(d["args"][:2], ["/c", "npx"])
        fetch = [e for e in entries() if e["id"] == "fetch"][0]
        d = json.loads(ms.snippet(fetch, "cursor", "nt"))["mcpServers"]["fetch"]
        self.assertEqual(d["command"], "uvx")
        d = json.loads(ms.snippet(GOOD, "cursor", "posix"))["mcpServers"]["demo"]
        self.assertEqual(d["command"], "npx")

    def test_vscode_inputs(self):
        d = json.loads(ms.snippet(GOOD, "vscode"))
        self.assertEqual(d["inputs"][0]["id"], "demo_token")
        self.assertEqual(d["servers"]["demo"]["env"]["DEMO_TOKEN"], "${input:demo_token}")
        d = json.loads(ms.snippet(HTTP, "vscode"))
        self.assertEqual(d["servers"]["remote"]["headers"]["Authorization"],
                         "Bearer ${input:remote_token}")

    def test_http_shapes(self):
        self.assertIn("httpUrl", json.loads(ms.snippet(HTTP, "gemini"))["mcpServers"]["remote"])
        self.assertIn("serverUrl", json.loads(ms.snippet(HTTP, "windsurf"))["mcpServers"]["remote"])
        self.assertEqual(json.loads(ms.snippet(HTTP, "claude-code-json"))["mcpServers"]["remote"]["type"], "http")
        self.assertIn("bearer_token_env_var", ms.snippet(HTTP, "codex"))

    def test_bad_args(self):
        with self.assertRaises(ValueError):
            ms.snippet(GOOD, "nope")
        with self.assertRaises(ValueError):
            ms.snippet(GOOD, "cursor", "mac")
        with self.assertRaises(ms.CatalogError):
            ms.snippet(bad(GOOD, extra=1), "cursor")


if __name__ == "__main__":
    unittest.main()
