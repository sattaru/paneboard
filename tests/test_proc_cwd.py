"""Tests for paneboard/proc_cwd.py and how Live shows the repo an external terminal works in."""
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
from paneboard import live, proc_cwd  # noqa: E402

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
        self.assertEqual(proc_cwd.where(99999999), {"dir": "", "repo": "", "workspace": "", "repos": "", "cwd": "", "worktree": ""})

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
        with open(os.path.join(HERE, "paneboard", "static", "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        m = re.search(r"function lvTermDetail\(t\)\{.*?\n\}", html, re.S)
        self.assertIsNotNone(m)
        body = m.group(0)
        self.assertIn("row('Working in repo'", body)
        self.assertIn("row('Folder',t.workDir)", body)
        self.assertIn("esc(", body)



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


class TermListCardTests(unittest.TestCase):
    def test_terminal_list_card_shows_repo_or_folder(self):
        with open(os.path.join(HERE, "paneboard", "static", "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        m = re.search(r"function lvTermItem\(t\)\{.*?\n\}", html, re.S)
        self.assertIsNotNone(m)
        self.assertIn("lvTermWhere(t)", m.group(0))
        w = re.search(r"function lvTermWhere\(t\)\{.*?\n\}", html, re.S)
        self.assertIsNotNone(w)
        for part in ("t.workRepo", "t.workDir", "esc(w)", "no single repo", "your home folder"):
            self.assertIn(part, w.group(0))


class ServerWiringTests(unittest.TestCase):
    def test_live_external_rows_merges_folder_and_skips_powershell(self):
        from unittest import mock
        from paneboard import external_terminals as ext, server
        items = [
            {"pid": 11, "name": "claude", "label": "Claude Code", "kind": "agent", "ageSecs": 1, "title": ""},
            {"pid": 12, "name": "powershell", "label": "Windows PowerShell", "kind": "shell", "ageSecs": 1, "title": ""},
        ]
        with mock.patch.object(ext, "discover", return_value={"items": items}), \
                mock.patch.object(server, "_active_terminal_pids", return_value=set()), \
                mock.patch.object(proc_cwd, "where", side_effect=lambda pid: {"dir": "~/w/a", "repo": "a", "workspace": "", "repos": "", "cwd": "/w/a"}):
            rows = {r["pid"]: r for r in server._live_external_rows()}
        self.assertEqual((rows[11]["workDir"], rows[11]["workRepo"]), ("~/w/a", "a"))
        self.assertEqual((rows[12]["workDir"], rows[12]["workRepo"]), ("", ""))

    def test_where_is_cached_and_deleted_suffix_is_not_expected_on_windows(self):
        from unittest import mock
        proc_cwd._where_cache.clear()
        with mock.patch.object(proc_cwd, "process_cwd", return_value="") as pc:
            proc_cwd.where(4242)
            proc_cwd.where(4242)
        self.assertEqual(pc.call_count, 1)


if __name__ == "__main__":
    unittest.main()


class WorkspaceAndGuessTests(unittest.TestCase):
    def test_workspace_names_its_repos(self):
        with tempfile.TemporaryDirectory() as d:
            ws = os.path.join(os.path.realpath(d), "org")
            for n in ("fe", "be", "admin"):
                os.makedirs(os.path.join(ws, n, ".git"))
            w = proc_cwd.where_path(ws)
            self.assertEqual((w["repo"], w["workspace"], w["repos"]), ("", "org", "admin, be, fe"))
            self.assertEqual(proc_cwd.where_path(os.path.join(ws, "be"))["repo"], "be")

    def test_agent_terminal_gets_the_repo_of_its_latest_session_in_that_folder(self):
        cwd = "C:\\Repo\\org"
        sess = [
            {"source": "claude", "dir": "C--Repo-org", "repo": "be", "age": 60, "status": "working"},
            {"source": "claude", "dir": "C--Repo-org", "repo": "fe", "age": 900, "status": "working"},
            {"source": "claude", "dir": "C--Repo-other", "repo": "zzz", "age": 5, "status": "working"},
            {"source": "claude", "dir": "C--Repo-org", "repo": "unknown", "age": 1, "status": "working"},
        ]
        ext = [{"pid": 5, "name": "claude", "label": "Claude Code", "kind": "agent", "ageSecs": 1, "workCwd": cwd, "workSpace": "org"}]
        with tempfile.TemporaryDirectory() as root:
            feed = live.LiveFeed(root, list, lambda s, n: str(s)[:n], lambda: [], lambda: ext)
            self.assertEqual(feed._repo_from_sessions(cwd, sess), "be")
            self.assertEqual(feed._repo_from_sessions(cwd, sess, max_age=30), "")
            self.assertEqual(feed._repo_from_sessions("", sess), "")
            d = feed.snapshot(time.time())
        self.assertNotIn("workCwd", d["terminals"][0])  # the unmasked path is never published


class WorktreeWhereTests(unittest.TestCase):
    def test_terminal_in_worktree_reports_the_original_repo(self):
        with tempfile.TemporaryDirectory() as d:
            d = os.path.realpath(d)
            main = os.path.join(d, "app")
            gd = os.path.join(main, ".git", "worktrees", "app-feat1")
            os.makedirs(gd)
            with open(os.path.join(gd, "commondir"), "w", encoding="utf-8") as fh:
                fh.write("../..\n")
            wt = os.path.join(d, "app-feat1")
            os.makedirs(os.path.join(wt, "src"))
            with open(os.path.join(wt, ".git"), "w", encoding="utf-8") as fh:
                fh.write("gitdir: " + gd + "\n")
            got = proc_cwd.where_path(os.path.join(wt, "src"))
            self.assertEqual((got["repo"], got["worktree"]), ("app", "feat1"))
            plain = proc_cwd.where_path(main)
            self.assertEqual((plain["repo"], plain["worktree"]), ("app", ""))
