"""Review repos dialog, ignored list and Live 'Stop watching' button: static checks plus node-run pure helpers."""
import json
import os
import re
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(ROOT, "paneboard", "static", "index.html"), encoding="utf-8") as fh:
    HTML = fh.read()
BLOCK = HTML[HTML.index("/* ---------- Settings: review repos found inside"):HTML.index("/* ---------- open items (live sources")]
PURE = BLOCK[BLOCK.index("/*RR-PURE-START*/") + 17:BLOCK.index("/*RR-PURE-END*/")]


def run_js(expr):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not installed")
    out = subprocess.run([node, "-e", PURE + "\nconsole.log(JSON.stringify(" + expr + "))"],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


REPOS = ("[{key:'a',name:'A',idleDays:3,ignored:false},{key:'b',name:'B',idleDays:200,ignored:false},"
         "{key:'c',name:'C',idleDays:null,ignored:false},{key:'d',name:'D',idleDays:5,ignored:true},"
         "{key:'e',name:'E',idleDays:90,ignored:false}]")


class PureHelpers(unittest.TestCase):
    def test_default_untick_rule(self):
        self.assertEqual(run_js("rrDefaultSel(%s,90)" % REPOS), {"a": True, "b": False, "c": True, "d": False, "e": False})

    def test_review_mode_ticks_everything_not_ignored(self):
        self.assertEqual(run_js("rrDefaultSel(%s,null)" % REPOS), {"a": True, "b": True, "c": True, "d": False, "e": True})

    def test_untick_idle_only_unticks(self):
        got = run_js("rrUntickIdle(%s,rrSetAll(%s,true),30)" % (REPOS, REPOS))
        self.assertEqual(got, {"a": True, "b": False, "c": True, "d": True, "e": False})

    def test_counters(self):
        self.assertEqual(run_js("rrCount(%s,rrDefaultSel(%s,90))" % (REPOS, REPOS)), {"n": 2, "total": 5})
        self.assertEqual(run_js("rrCount(%s,rrSetAll(%s,false))" % (REPOS, REPOS)), {"n": 0, "total": 5})

    def test_diff_ignores_new_unticked_and_restores_new_ticked(self):
        got = run_js("rrDiff(%s,{a:true,b:false,c:true,d:true,e:false})" % REPOS)
        self.assertEqual([x["key"] for x in got["ignore"]], ["b", "e"])
        self.assertEqual([x["key"] for x in got["restore"]], ["d"])
        self.assertEqual(got["ignore"][0], {"key": "b", "label": "B"})

    def test_no_change_gives_empty_diff(self):
        got = run_js("rrDiff(%s,rrDefaultSel(%s,null))" % (REPOS, REPOS))
        self.assertEqual(got, {"ignore": [], "restore": []})

    def test_invert_swaps_sides(self):
        got = run_js("rrInvert({ignore:[{key:'x',label:'X'}],restore:[{key:'y',label:'Y'}]})")
        self.assertEqual(got, {"ignore": [{"key": "y", "label": "Y"}], "restore": [{"key": "x", "label": "X"}]})

    def test_chunking_to_200(self):
        got = run_js("rrChunk(Array.from({length:450},(_,i)=>i),RR_CHUNK).map(c=>c.length)")
        self.assertEqual(got, [200, 200, 50])
        self.assertEqual(run_js("rrChunk([],RR_CHUNK)"), [])

    def test_idle_text(self):
        self.assertEqual(run_js("[rrIdleText({idleDays:1}),rrIdleText({idleDays:12}),rrIdleText({idleDays:null}),rrIdleText({})]"),
                         ["1 day idle", "12 days idle", "no activity info", "no activity info"])


class StaticChecks(unittest.TestCase):
    def test_no_native_dialogs(self):
        for w in ("alert(", "confirm(", "prompt("):
            self.assertNotRegex(BLOCK, r"(?<![\w.])" + re.escape(w))
        live = HTML[HTML.index("function lvIkey("):HTML.index("function lvPinUnpin(")]
        self.assertNotRegex(live, r"(?<![\w.])(alert|confirm|prompt)\(")

    def test_dialog_is_accessible(self):
        for needle in ("setAttribute('role','dialog')", "aria-modal", "aria-labelledby','rrT'", "e.key==='Escape'", "e.key==='Tab'",
                       "back.focus", "role','alert'"):
            self.assertIn(needle, BLOCK.replace('"', "'"), needle)

    def test_dynamic_fields_are_escaped(self):
        for frag in ("esc(r.name||'(unnamed)')", "esc(rrIdleText(r))", "esc(r.checkouts-1)", "esc(it.label||'(unnamed)')", "esc(it.key)", "esc(n)"):
            self.assertIn(frag, BLOCK, frag)
        self.assertIn("esc(it.target)", HTML[HTML.index("function wrSection"):HTML.index("/* ---------- Settings: review repos")])
        self.assertIn("esc(LV.stopErr.msg)", HTML)
        # server text used via textContent only
        self.assertIn("h.textContent='Review repos in '+String(pv.folder", BLOCK)

    def test_api_contract(self):
        self.assertIn("/api/watched-repos/preview", BLOCK)
        self.assertIn("/api/watched-repos/ignore", BLOCK)
        self.assertIn("rrReq('DELETE',{all:true})", BLOCK)
        self.assertIn("{keys:c.map(x=>x.key)}", BLOCK)
        self.assertIn("calWrite(", BLOCK)  # CSRF-token helper

    def test_settings_row_and_ignored_section(self):
        self.assertIn('data-act="rrOpen"', HTML)
        for c in ("case 'rrOpen'", "case 'rrRestore'", "case 'rrRestoreAll'"):
            self.assertIn(c, HTML)
        self.assertIn("Ignored repos (", BLOCK)
        self.assertIn("if(!n)return ''", BLOCK)

    def test_live_button_needs_ikey(self):
        self.assertIn("(lvIkey(hub)&&lvIgnorable(hub)?'<button", HTML)
        self.assertIn("act==='removeWatch'", HTML)
        self.assertIn("data-lv=\"stopWatch\"", HTML)
        self.assertIn("act==='stopWatch'", HTML)
        self.assertIn("'Stopped watching '+name", HTML)

    def test_add_flow_previews_before_adding(self):
        w = HTML[HTML.index("function wrAdd(){"):HTML.index("function wrAddNow(")]
        self.assertLess(w.index("rrPreview(t)"), w.index("wrAddNow(t)"))
        self.assertIn("repos.length>1", w)

    def test_no_personal_strings(self):
        self.assertNotRegex(BLOCK, "(?i)" + "|".join(["pra"+"veen","imer"+"zn","sat"+"ta"]))


if __name__ == "__main__":
    unittest.main()
