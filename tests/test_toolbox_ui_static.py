"""Static checks of the Toolbox page in index.html. Run: python -m unittest discover -s tests. Stdlib only (node optional)."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(HERE, "paneboard", "static", "index.html"), encoding="utf-8") as _fh:
    HTML = _fh.read()
START, END = HTML.index("/* ---------- Toolbox:"), HTML.index("/* ---------- chrome ---------- */")
TB = HTML[START:END]


class ToolboxUiStatic(unittest.TestCase):
    def test_copy_and_route(self):
        self.assertIn("Paneboard only shows links and commands. It never installs anything.", TB)
        self.assertIn("ROUTES.toolbox=['Toolbox',vToolbox,'tool']", HTML)
        for t in ("Suggested for you", "Claude", "Gemini &", "Obsidian", "Saved", "Check latest stats", "Show install command",
                  "Installed in your vault", "How it fits together", "Add your own link", "Start serve.py to load the Toolbox", "Retry"):
            self.assertIn(t, TB)

    def test_no_auto_run_no_native_dialogs(self):
        for bad in ("alert(", "confirm(", "prompt(", "child_process", "eval(", "new Function", "innerHTML=e.install"):
            self.assertNotIn(bad, TB)
        self.assertNotIn("/api/toolbox/refresh", HTML.replace("calWrite('POST','/api/toolbox/refresh'", ""))  # only the click handler calls it
        self.assertEqual(len(re.findall(r"tbRefresh\(\)", HTML)), 2)  # definition + the click case
        self.assertNotRegex(TB, r"setTimeout\([^)]*tbRefresh")

    def test_external_links_are_safe(self):
        anchors = re.findall(r"<a [^>]*href=\"'\+[^;]*?>", TB)
        self.assertTrue(anchors)
        for a in anchors:
            self.assertIn("rel=\"noopener noreferrer\"", a)
        self.assertEqual(len(re.findall(r'target="_blank"', TB)), 2)
        for a in re.findall(r'target="_blank"[^>]*', TB):
            self.assertIn("noopener noreferrer", a)

    def test_dynamic_text_escaped(self):
        # every catalog / custom string field that reaches HTML goes through esc()
        for field in ("e.name", "e.summary", "e.whyForUser", "e.caution", "e.changesOnMachine", "e.kind", "e.maintenance", "c.name", "c.note", "c.url", "reason", "d.verifiedAt"):
            for m in re.finditer(r"\+\s*" + re.escape(field) + r"\s*\+", TB.replace("(e.name+' '+e.summary+' '+e.kind)", "")):
                self.fail("unescaped %s near %s" % (field, TB[max(0, m.start() - 30):m.end() + 10]))
        self.assertIn("esc(e.install", TB.replace("esc(cmd)", "esc(e.install"))
        self.assertIn("esc(cmd)", TB)

    def test_deeplink_restricted(self):
        self.assertIn(r"/^obsidian:\/\/show-plugin\?id=[A-Za-z0-9._-]{1,80}$/", TB)
        with open(os.path.join(HERE, "paneboard", "data", "toolbox_catalog.json"), encoding="utf-8") as fh:
            cat = json.load(fh)
        for e in cat["entries"]:
            if e.get("deepLink"):
                self.assertTrue(e["deepLink"].startswith("obsidian://show-plugin?id="))

    def test_state_migration(self):
        self.assertIn("s.toolbox=tbClean(s.toolbox)", HTML)
        self.assertIn("return normalize(seed())", HTML)

    def test_cheap_css(self):
        css = "\n".join(re.findall(r"^\.tb-[^\n]*$", HTML, re.M))
        self.assertIn("content-visibility:auto", css)
        self.assertNotIn("backdrop-filter", css)
        self.assertNotIn("animation", css)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_link_validation_matrix(self):
        code = TB[TB.index("/*TB-VALIDATE-START*/"):TB.index("/*TB-VALIDATE-END*/")]
        code += """
const bad=['javascript:alert(1)','JaVaScRiPt:alert(1)','data:text/html,<b>x</b>','http://example.com','https://user:pw@example.com/','https://user@example.com',
 'https://','https:///x','https:example.com','ftp://example.com','','   ','https://exa mple.com','//example.com','https://example.com/\\u0000','obsidian://show-plugin?id=x'];
const good=['https://example.com','https://github.com/a/b','HTTPS://Example.com/x?y=1'];
let fails=[];
bad.forEach(u=>{if(!tbCheckLink('n',u,''))fails.push('accepted '+u)});
good.forEach(u=>{if(tbCheckLink('n',u,''))fails.push('rejected '+u)});
if(!tbCheckLink('','https://example.com',''))fails.push('empty name');
if(!tbCheckLink('x'.repeat(81),'https://example.com',''))fails.push('long name');
if(tbCheckLink('x'.repeat(80),'https://example.com',''))fails.push('80 name');
if(!tbCheckLink('n','https://example.com','y'.repeat(301)))fails.push('long note');
if(tbCheckLink('n','https://example.com','y'.repeat(300)))fails.push('300 note');
if(tbHref('javascript:alert(1)'))fails.push('href js');
if(tbHref('obsidian://show-plugin?id=dataview')!=='obsidian://show-plugin?id=dataview')fails.push('href obs');
if(tbHref('obsidian://open?vault=x'))fails.push('href obs open');
if(tbHref('http://example.com'))fails.push('href http');
if(!tbHref('https://github.com/a/b'))fails.push('href https');
console.log(JSON.stringify(fails));process.exit(fails.length?1:0);
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "v.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_inline_script_syntax(self):
        scripts = re.findall(r"<script>(.*?)</script>", HTML, re.S)
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "inline.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(max(scripts, key=len))
            r = subprocess.run(["node", "--check", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
