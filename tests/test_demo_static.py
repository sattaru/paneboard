"""Static verification tests for the standalone GitHub Pages demo (docs/demo/index.html).
Run: python -I -m unittest tests.test_demo_static -v. Stdlib only (plus optional node --check)."""
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from html.parser import HTMLParser

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO_PATH = os.path.join(HERE, "docs", "demo", "index.html")
PERSONAL_STRINGS_PATH = os.path.join(HERE, ".github", "personal-strings.txt")

VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})


class _TagBalanceParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack = []
        self.errors = []
        self.inline_event_attrs = []
        self.scripts = []
        self._in_script = False
        self._script_buf = []

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        for name, _ in attrs:
            if name and re.match(r"^on[a-z]+$", name, re.IGNORECASE):
                self.inline_event_attrs.append((t, name))
        if t == "script":
            self._in_script = True
            self._script_buf = []
        if t not in VOID_TAGS:
            self.stack.append(t)

    def handle_startendtag(self, tag, attrs):
        t = tag.lower()
        for name, _ in attrs:
            if name and re.match(r"^on[a-z]+$", name, re.IGNORECASE):
                self.inline_event_attrs.append((t, name))

    def handle_endtag(self, tag):
        t = tag.lower()
        if t == "script" and self._in_script:
            self.scripts.append("".join(self._script_buf))
            self._in_script = False
            self._script_buf = []
        if t in VOID_TAGS:
            return
        if not self.stack:
            self.errors.append("unexpected closing tag </%s>" % t)
            return
        if self.stack[-1] != t:
            self.errors.append("mismatched closing tag </%s> (expected </%s>)" % (t, self.stack[-1]))
            if t in self.stack:
                while self.stack and self.stack[-1] != t:
                    self.stack.pop()
                if self.stack:
                    self.stack.pop()
        else:
            self.stack.pop()

    def handle_data(self, data):
        if self._in_script:
            self._script_buf.append(data)


def _load_personal_patterns():
    if not os.path.isfile(PERSONAL_STRINGS_PATH):
        return []
    pats = []
    with open(PERSONAL_STRINGS_PATH, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            pats.append((line, re.compile(line, re.IGNORECASE)))
    return pats


class DemoStaticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.path.isfile(DEMO_PATH):
            raise AssertionError("docs/demo/index.html must exist")
        with open(DEMO_PATH, encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.parser = _TagBalanceParser()
        cls.parser.feed(cls.html)
        cls.parser.close()

    def test_exists_and_has_doctype(self):
        self.assertTrue(os.path.isfile(DEMO_PATH))
        self.assertTrue(self.html.lstrip().lower().startswith("<!doctype html>"))

    def test_balanced_html(self):
        self.assertEqual(self.parser.errors, [], "HTML balance errors: %r" % (self.parser.errors,))
        self.assertEqual(self.parser.stack, [], "Unclosed HTML tags: %r" % (self.parser.stack,))

    def test_zero_inline_event_handlers(self):
        self.assertEqual(self.parser.inline_event_attrs, [],
                         "Inline on*= attributes found in HTML: %r" % (self.parser.inline_event_attrs,))
        # Also verify no inline on*= handlers are generated in embedded scripts.
        for idx, script in enumerate(self.parser.scripts):
            hits = re.findall(r"""\bon[a-z]+\s*=\s*['"]""", script, re.IGNORECASE)
            self.assertEqual(hits, [], "Inline on*= attribute in script #%d: %r" % (idx, hits))

    def test_zero_network_calls(self):
        forbidden = [
            (r"\bfetch\s*\(", "fetch("),
            (r"\bXMLHttpRequest\b", "XMLHttpRequest"),
            (r"\bEventSource\b", "EventSource"),
            (r"\bWebSocket\b", "WebSocket"),
            (r"\bsendBeacon\s*\(", "sendBeacon("),
            (r"https?://127\.0\.0\.1", "http://127.0.0.1"),
            (r"https?://localhost\b", "http://localhost"),
            (r"\b127\.0\.0\.1\b", "127.0.0.1"),
            (r"\blocalhost\b", "localhost"),
        ]
        for pat, label in forbidden:
            m = re.search(pat, self.html, re.IGNORECASE)
            self.assertIsNone(m, "Forbidden network/loopback reference found (%s): %r" % (label, m.group(0) if m else None))

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_embedded_scripts_pass_node_check(self):
        self.assertGreater(len(self.parser.scripts), 0, "Expected at least one embedded <script>")
        with tempfile.TemporaryDirectory(prefix="paneboard-demo-js-") as td:
            for idx, script in enumerate(self.parser.scripts):
                js_path = os.path.join(td, "demo_%d.js" % idx)
                with open(js_path, "w", encoding="utf-8") as fh:
                    fh.write(script)
                r = subprocess.run(["node", "--check", js_path], capture_output=True, text=True, timeout=30)
                self.assertEqual(r.returncode, 0, "node --check failed on script #%d:\n%s" % (idx, r.stderr))

    def test_required_demo_views_and_controls(self):
        for needle in (
            "Static demo · canned sample data · no local server",
            'data-view="terminals"',
            'data-view="sessions"',
            'data-view="insights"',
            'data-view="mcp"',
            'data-view="favourites"',
            "codex#3",
            "Approve once",
            "highGateInput",
            "Opt-in Pane Relay",
            "Trip kill switch",
            "Grok bots",
            "Muse",
            "Outcomes Tracker",
            "Pause new launches",
            "FE morning",
        ):
            self.assertIn(needle, self.html, "Missing expected demo element: %s" % needle)

    def test_zero_personal_strings(self):
        patterns = _load_personal_patterns()
        if not patterns:
            self.skipTest(".github/personal-strings.txt not present")
        for raw, rx in patterns:
            m = rx.search(self.html)
            self.assertIsNone(m, "Personal string pattern %r matched in docs/demo/index.html" % (raw,))


if __name__ == "__main__":
    unittest.main()
