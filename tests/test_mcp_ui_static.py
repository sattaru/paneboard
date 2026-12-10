"""Static checks of the MCP page in index.html. Run: python -m unittest tests.test_mcp_ui_static. Stdlib only (node optional)."""
import os
import re
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = open(os.path.join(HERE, "paneboard", "static", "index.html"), encoding="utf-8").read()
START = HTML.index("/* ---------- MCP:")
MC = HTML[START:HTML.index("/* ---------- Favourites:", START)]
CSS = "\n".join(re.findall(r"^\.mc-[^\n]*$", HTML, re.M))


class McpUiStatic(unittest.TestCase):
    def test_route_and_nav(self):
        self.assertIn("ROUTES.mcp=['MCP',vMcp,'plug']", MC)
        self.assertIn("ICON.plug=", MC)
        # the nav is built from ROUTES, so registering the route adds the "MCP" nav item
        self.assertIn("Object.keys(ROUTES).map(k=>'<a href=\"#/'+k+'\"", HTML)

    def test_copy_text_and_states(self):
        for t in ("Paneboard does not write configs. Paste it yourself.", "No MCP clients detected. Paneboard looked in:", "Retry",
                  "Clients detected", "Servers:", "Files with errors", "Check command", "Not found on PATH", "Found",
                  "Scanning MCP configs...", "Loading the catalog...", "Add a server", "Search servers", "=••••",
                  "Files Paneboard could not read", "sources.git.repos"):
            self.assertIn(t, MC, t)

    def test_endpoints(self):
        for p in ("'/api/mcp'", "'/api/mcp/catalog'", "'/api/mcp/snippet?id='", "'/api/mcp/check'", "?refresh=1"):
            self.assertIn(p, MC)
        self.assertIn("encodeURIComponent(MC.sel)", MC)
        self.assertIn("encodeURIComponent(MC.sc)", MC)
        self.assertIn("encodeURIComponent(MC.os)", MC)

    def test_check_uses_csrf_helper(self):
        # calWrite fetches /api/csrf and sends X-Dock-Token; the MCP page must not hand-roll a POST
        self.assertIn("calWrite('POST','/api/mcp/check',{command:c})", MC)
        self.assertNotIn("method:'POST'", MC)
        self.assertIn("h['X-Dock-Token']=tok", HTML)

    def test_copy_has_catch_and_fallback(self):
        fn = MC[MC.index("function mcCopy"):MC.index("function mcSrc")]
        self.assertIn("navigator.clipboard.writeText(t)", fn)
        self.assertIn(".catch(fb)", fn)
        self.assertIn("selectNodeContents", fn)
        self.assertIn("addRange", fn)

    def test_dynamic_fields_escaped(self):
        fields = ("s.name", "s.transport", "s.command", "s.url", "s.scope", "s.project", "s.argsMasked", "c.name", "c.id",
                  "e.name", "e.note", "e.risk", "e.verifiedAt", "e.transport", "e.id", "MC.snip.text", "MC.snip.format",
                  "MC.err", "MC.catErr", "MC.snipErr", "ck.msg", "ck.path", "b.c", "b.p", "b.e", "p", "k", "x", "sel.name", "MC.q")
        for f in fields:
            m = re.search(r"'\s*\+\s*" + re.escape(f) + r"\s*\+\s*'", MC)
            self.assertIsNone(m, "unescaped %s near %s" % (f, m and MC[max(0, m.start() - 40):m.end() + 10]))
        for f in ("esc(s.name)", "esc(s.url)", "esc(c.name)", "esc(e.note)", "esc(MC.snip.text)", "esc(k)", "esc(p)", "esc(mcSrc(c,s))"):
            self.assertIn(f, MC)

    def test_no_raw_innerhtml_or_dangerous_calls(self):
        uses = re.findall(r"innerHTML\s*=\s*([A-Za-z_.]+\(\))", MC)
        self.assertEqual(uses, ["mcBody()"])  # the only innerHTML write in the page: re-rendered, escaped card markup
        self.assertEqual(len(re.findall(r"innerHTML", MC)), 1)
        for bad in ("alert(", "confirm(", "prompt(", "eval(", "new Function", "document.write", "outerHTML", "insertAdjacentHTML"):
            self.assertNotIn(bad, MC)

    def test_css_min_size_scroll_and_mobile(self):
        self.assertTrue(CSS)
        for px in re.findall(r"font-size:(\d+(?:\.\d+)?)px", CSS):
            self.assertGreaterEqual(float(px), 11)
        self.assertRegex(CSS, r"\.mc-snip\{[^}]*overflow:auto")
        self.assertRegex(CSS, r"\.mc-snip\{[^}]*min-width:0")
        self.assertIn("@media (max-width:640px){.tb-list{grid-template-columns:minmax(0,1fr)}}", HTML)  # cards stack
        self.assertIn("prefers-reduced-motion:reduce", HTML)
        self.assertNotRegex(CSS, r"transition|animation")

    def test_a11y(self):
        self.assertIn('aria-label="Filter by client"', MC)
        self.assertIn("aria-pressed=\"'+(MC.client===c.id)+'\"", MC)
        self.assertIn('class="off" aria-label="', MC)  # not-detected clients greyed and labelled
        self.assertIn('aria-label="Client"', MC)
        self.assertIn('aria-label="Operating system"', MC)
        self.assertIn('<label for="mcQ">', MC)
        self.assertIn('role="alert"', MC)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_inline_script_syntax(self):
        scripts = re.findall(r"<script>(.*?)</script>", HTML, re.S)
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "inline.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(max(scripts, key=len))
            r = subprocess.run(["node", "--check", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)


    def test_search_input_uses_input_tokens(self):
        self.assertIn('<label for="mcQ">Search servers</label><input id="mcQ" type="search"', MC)
        self.assertRegex(HTML, r"select,input\[type=text\][^{]*\.field input\[type=search\][^{]*\{width:100%;padding:9px 12px;border-radius:12px;background:var\(--glass\);border:1px solid var\(--line\)")


if __name__ == "__main__":
    unittest.main()
