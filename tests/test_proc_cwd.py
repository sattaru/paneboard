"""Tests for paneboard/proc_cwd.py and how Live shows the repo an external terminal works in."""
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest

from paneboard import live, proc_cwd

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ProcCwdTests(unittest.TestCase):
    def test_own_process_folder(self):
        self.assertEqual(os.path.normcase(proc_cwd.process_cwd(os.getpid())), os.path.normcase(os.getcwd()))

    def test_child_process_folder_and_repo(self):
        with tempfile.TemporaryDirectory() as d:
            d = os.path.realpath(d)
            sub = os.path.join(d, "app", "src")
            os.makedirs(os.path.join(d, "app", ".git"))
            os.makedirs(sub)
            p = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"], cwd=sub)
            try:
                got = ""
                for _ in range(30):
                    got = proc_cwd.process_cwd(p.pid)
                    if got:
                        break
                    time.sleep(0.1)
                self.assertEqual(os.path.normcase(os.path.realpath(got)), os.path.normcase(sub))
                self.assertEqual(os.path.basename(proc_cwd.repo_root(sub)), "app")
            finally:
                p.kill()
                p.wait()

    def test_unreadable_pids_give_empty_text(self):
        for bad in (0, -1, 99999999, True, "12", None, 1.5):
            self.assertEqual(proc_cwd.process_cwd(bad), "")
        self.assertEqual(proc_cwd.where(99999999), {"dir": "", "repo": ""})

    def test_home_is_shortened(self):
        home = os.path.expanduser("~")
        self.assertEqual(proc_cwd.short_path(os.path.join(home, "work")), "~" + os.sep + "work")
        self.assertEqual(proc_cwd.short_path(os.path.join(os.sep, "elsewhere")), os.path.join(os.sep, "elsewhere"))


class LiveExternalWhereTests(unittest.TestCase):
    def test_live_row_carries_folder_and_repo(self):
        ext = [
            {"pid": 4552, "name": "claude", "label": "Claude Code", "kind": "agent", "ageSecs": 5, "title": "", "workDir": "~/work/alpha", "workRepo": "alpha"},
            {"pid": 7516, "name": "powershell", "label": "PowerShell", "kind": "shell", "ageSecs": 9, "title": ""},
        ]
        with tempfile.TemporaryDirectory() as root:
            feed = live.LiveFeed(root, list, lambda s, n: str(s)[:n], lambda: [], lambda: ext)
            d = feed.snapshot(time.time())
        t = {x["id"]: x for x in d["terminals"]}
        self.assertEqual((t["ext-4552"]["workRepo"], t["ext-4552"]["workDir"]), ("alpha", "~/work/alpha"))
        self.assertEqual((t["ext-7516"]["workRepo"], t["ext-7516"]["workDir"]), ("", ""))

    def test_panel_shows_repo_and_folder_rows(self):
        html = open(os.path.join(HERE, "paneboard", "static", "index.html"), encoding="utf-8").read()
        m = re.search(r"function lvTermDetail\(t\)\{.*?\n\}", html, re.S)
        self.assertIsNotNone(m)
        body = m.group(0)
        self.assertIn("row('Working in repo'", body)
        self.assertIn("row('Folder',t.workDir)", body)
        self.assertIn("esc(", body)


if __name__ == "__main__":
    unittest.main()


class WorkspaceFolderTests(unittest.TestCase):
    def test_workspace_folder_is_not_one_repo_but_a_project_inside_it_is(self):
        with tempfile.TemporaryDirectory() as d:
            ws = os.path.realpath(d)
            os.makedirs(os.path.join(ws, ".git"))
            for name in ("alpha", "beta"):
                os.makedirs(os.path.join(ws, name, ".git"))
            os.makedirs(os.path.join(ws, "alpha", "src"))
            os.makedirs(os.path.join(ws, "notes"))
            self.assertTrue(proc_cwd.holds_several_repos(ws))
            self.assertFalse(proc_cwd.holds_several_repos(os.path.join(ws, "alpha")))
            for sub, want in (("alpha/src", "alpha"), ("alpha", "alpha"), ("notes", ""), ("", "")):
                cwd = os.path.join(ws, *sub.split("/")) if sub else ws
                self.assertEqual(proc_cwd.where_path(cwd)["repo"], want, sub)
