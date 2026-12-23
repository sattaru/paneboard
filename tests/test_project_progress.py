"""Project % (typed override or finished tasks) and active-work % on Live: pure helpers run in node."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = os.path.join(ROOT, "paneboard", "static", "index.html")


def _html():
    with open(HTML, encoding="utf-8") as fh:
        return fh.read().replace("\r\n", "\n")


def _run(expr):
    html = _html()
    block = html[html.index("/*PRP-PURE-START*/"):html.index("/*PRP-PURE-END*/")]
    code = block + "\nconsole.log(JSON.stringify(" + expr + "));"
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "p.js")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(code)
        out = subprocess.run(["node", p], capture_output=True, text=True, encoding="utf-8", timeout=30)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class ProjectPctTests(unittest.TestCase):
    def test_clean_pct(self):
        got = _run("[0,50,100,'70',' 7 ',70.4,70.5,-1,101,'abc','',null,undefined,true,NaN,Infinity].map(projCleanPct)")
        self.assertEqual(got, [0, 50, 100, 70, 7, 70, 71, None, None, None, None, None, None, None, None, None])

    def test_tasks_only(self):
        tasks = "[{project:'a',done:true},{project:'a',done:false},{project:'a',done:true},{project:'b',done:true}]"
        g = _run("projPctFrom({id:'a'}," + tasks + ")")
        self.assertEqual((g["total"], g["done"], g["pct"], g["manual"], g["known"]), (3, 2, 67, None, True))

    def test_manual_wins_even_with_tasks(self):
        g = _run("projPctFrom({id:'a',progress:30},[{project:'a',done:true}])")
        self.assertEqual((g["pct"], g["auto"], g["manual"], g["known"]), (30, 100, 30, True))

    def test_manual_zero_is_a_real_value(self):
        g = _run("projPctFrom({id:'a',progress:0},[{project:'a',done:true}])")
        self.assertEqual((g["pct"], g["manual"], g["known"]), (0, 0, True))

    def test_no_tasks_and_no_override_is_unknown_not_zero(self):
        g = _run("projPctFrom({id:'a'},[{project:'b',done:true}])")
        self.assertFalse(g["known"])

    def test_bad_stored_override_is_ignored(self):
        g = _run("projPctFrom({id:'a',progress:'lots'},[{project:'a',done:false}])")
        self.assertEqual((g["pct"], g["manual"], g["known"]), (0, None, True))

    def test_text_says_when_it_was_typed(self):
        t = _run("[projPctText(projPctFrom({id:'a',progress:40},[{project:'a',done:true}])),"
                 "projPctText(projPctFrom({id:'a'},[{project:'a',done:true}]))]")
        self.assertEqual(t[0], "40% (set by you) · 1 of 1 tasks done")
        self.assertEqual(t[1], "100% complete · 1 of 1 tasks")


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class ActiveWorkTests(unittest.TestCase):
    def test_only_open_sessions_count(self):
        got = _run("lvActiveWork([{status:'working',progress:50},{status:'needs_you',progress:85},"
                   "{status:'dormant',progress:100},{status:'dormant'},{status:'unfinished',progress:60}])")
        self.assertEqual(got, {"act": 65, "actN": 3, "doneN": 3})  # (50+85+60)/3; dormant never lowers or lifts it

    def test_many_old_sessions_do_not_inflate_it(self):
        old = ",".join(["{status:'dormant',progress:100}"] * 40)
        got = _run("lvActiveWork([" + old + ",{status:'working',progress:50}])")
        self.assertEqual((got["act"], got["actN"]), (50, 1))

    def test_nothing_open_gives_none(self):
        got = _run("lvActiveWork([{status:'dormant',progress:100}])")
        self.assertIsNone(got["act"])
        self.assertEqual(got["actN"], 0)
        self.assertEqual(_run("lvActiveWork(null)")["act"], None)

    def test_missing_progress_counts_as_half(self):
        self.assertEqual(_run("lvActiveWork([{status:'working'}])")["act"], 50)

    def test_text(self):
        self.assertEqual(_run("[lvActiveText(70,1),lvActiveText(70,3)]"),
                         ["Active work 70% · 1 open session", "Active work 70% · 3 open sessions"])


class WiringTests(unittest.TestCase):
    def test_dialog_field_save_and_clean(self):
        h = _html()
        self.assertIn('id="pProg"', h)
        self.assertIn("progRaw=$('#pProg').value.trim(),prog=projCleanPct(progRaw)", h)
        self.assertIn("progress:prog,", h)
        self.assertIn("p.progress=projCleanPct(p.progress)", h)
        self.assertIn("lvActiveWork(r.list)", h)
        self.assertIn("lvBucketTip(b)", h)
        self.assertLess(h.index("/*PRP-PURE-START*/"), h.index("/*PRP-PURE-END*/"))

    def test_live_no_longer_averages_repo_scores_into_the_project(self):
        h = _html()
        self.assertNotIn("% avg", h)
        self.assertNotIn("withPct", h)


if __name__ == "__main__":
    unittest.main()
