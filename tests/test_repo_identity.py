"""Repo identity: the git origin is the key; checkouts of one repo are ONE project in Team and Live."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from paneboard import live, repo_identity as ri, server  # noqa: E402

SECRET = "tok3n-s3cret"


def _mkrepo(root, name, url=None, worktree_of=None):
    """Hand-written repo: .git dir with config (and HEAD)."""
    path = os.path.join(root, name)
    git = os.path.join(path, ".git")
    os.makedirs(git)
    with open(os.path.join(git, "HEAD"), "w", encoding="utf-8") as fh:
        fh.write("ref: refs/heads/main\n")
    cfg = "[core]\n\trepositoryformatversion = 0\n"
    if url:
        cfg += '[remote "origin"]\n\turl = %s\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n' % url
    with open(os.path.join(git, "config"), "w", encoding="utf-8") as fh:
        fh.write(cfg)
    return path


def _mkwt(root, name, main_path, rel=True):
    """Hand-written linked worktree: .git FILE -> main/.git/worktrees/<name> with commondir."""
    gd = os.path.join(main_path, ".git", "worktrees", name)
    os.makedirs(gd)
    with open(os.path.join(gd, "commondir"), "w", encoding="utf-8") as fh:
        fh.write("../..\n")
    path = os.path.join(root, name)
    os.makedirs(path)
    target = os.path.relpath(gd, path) if rel else gd
    with open(os.path.join(path, ".git"), "w", encoding="utf-8") as fh:
        fh.write("gitdir: %s\n" % target)
    return path


class CanonicalOriginTests(unittest.TestCase):
    def test_table(self):
        same = [
            "https://github.com/Acme/App", "https://github.com/acme/app.git", "https://github.com/acme/app/",
            "https://github.com/acme/app.git/", "git@github.com:acme/app.git", "ssh://git@github.com/acme/app.git",
            "ssh://git@github.com:22/acme/app", "HTTPS://GitHub.com/ACME/APP.GIT", "acme/app", "Acme/App",
            "https://user:%s@github.com/acme/app.git" % SECRET, "https://%s@github.com/acme/app" % SECRET,
            "  https://github.com/acme/app  ",
        ]
        for text in same:
            self.assertEqual(ri.canonical_origin(text), "acme/app", text)
        self.assertEqual(ri.canonical_origin("https://gitlab.example.org/team/sub/app.git"), "gitlab.example.org/team/sub/app")
        self.assertEqual(ri.canonical_origin("git@gitlab.example.org:team/app.git"), "gitlab.example.org/team/app")
        self.assertEqual(ri.canonical_origin("https://u:%s@host.example/o/r.git" % SECRET), "host.example/o/r")
        for bad in ["", None, "garbage", "C:\\work\\app", "C:/work/app", "../other", "https://github.com", "https://github.com/solo",
                    "a b/c", "x" * 600]:
            self.assertEqual(ri.canonical_origin(bad), "", repr(bad))

    def test_no_secret_in_any_result(self):
        for text in ["https://user:%s@github.com/acme/app" % SECRET, "https://u:%s@host.example/o/r" % SECRET,
                     "https://u:%s@" % SECRET, "https://u:%s@host.example" % SECRET]:
            self.assertNotIn(SECRET, ri.canonical_origin(text))


class OriginOfTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def test_origin_from_config_ignores_other_remotes(self):
        p = _mkrepo(self.root, "app", "https://u:%s@github.com/Acme/App.git" % SECRET)
        with open(os.path.join(p, ".git", "config"), "a", encoding="utf-8") as fh:
            fh.write('[remote "upstream"]\n\turl = https://github.com/other/thing.git\n')
        self.assertEqual(ri.origin_of(p), "acme/app")
        self.assertEqual(ri.identity(p), ("origin", "acme/app"))
        self.assertTrue(ri.is_main_checkout(p))

    def test_only_non_origin_remote_or_none(self):
        p = _mkrepo(self.root, "a", None)
        self.assertEqual(ri.origin_of(p), "")
        with open(os.path.join(p, ".git", "config"), "a", encoding="utf-8") as fh:
            fh.write('[remote "upstream"]\n\turl = https://github.com/o/r\n')
        self.assertEqual(ri.origin_of(p), "")
        kind, key = ri.identity(p)
        self.assertEqual(kind, "path")
        self.assertEqual(key, os.path.normcase(os.path.realpath(p)))

    def test_errors_give_empty(self):
        self.assertEqual(ri.origin_of(os.path.join(self.root, "missing")), "")
        os.makedirs(os.path.join(self.root, "plain"))
        self.assertEqual(ri.origin_of(os.path.join(self.root, "plain")), "")
        os.makedirs(os.path.join(self.root, "bad"))
        with open(os.path.join(self.root, "bad", ".git"), "w", encoding="utf-8") as fh:
            fh.write("not a pointer\n")
        self.assertEqual(ri.origin_of(os.path.join(self.root, "bad")), "")

    def test_handwritten_worktree_relative_and_absolute(self):
        main = _mkrepo(self.root, "app", "git@github.com:acme/app.git")
        for i, rel in enumerate((True, False)):
            wt = _mkwt(self.root, "wt%d" % i, main, rel=rel)
            self.assertEqual(ri.origin_of(wt), "acme/app")
            self.assertFalse(ri.is_main_checkout(wt))

    @unittest.skipUnless(shutil.which("git"), "git not on PATH")
    def test_real_worktree(self):
        main = os.path.join(self.root, "real")
        os.makedirs(main)
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_SYSTEM=os.devnull)

        def git(*a):
            subprocess.run(["git", "-C", main] + list(a), check=True, env=env, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)

        git("init", "-q")
        git("remote", "add", "origin", "https://github.com/Acme/Real.git")
        git("commit", "-q", "--allow-empty", "-m", "init")
        wt = os.path.join(self.root, "real-wt")
        git("worktree", "add", "-q", "-b", "feat", wt)
        self.assertEqual(ri.origin_of(main), "acme/real")
        self.assertEqual(ri.origin_of(wt), "acme/real")
        groups = ri.group_checkouts([wt, main])
        self.assertEqual(len(groups), 1)
        self.assertEqual(os.path.realpath(groups[0]["primary"]), os.path.realpath(main))


class GroupTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def test_primary_is_main_checkout_not_first_seen(self):
        main = _mkrepo(self.root, "app", "https://github.com/acme/app")
        wt = _mkwt(self.root, "app-wt", main)
        other = _mkrepo(self.root, "solo", "https://github.com/acme/solo")
        groups = ri.group_checkouts([wt, other, main])
        self.assertEqual([g["key"] for g in groups], ["acme/app", "acme/solo"])  # first-seen order
        self.assertEqual(groups[0]["primary"], main)
        self.assertEqual(groups[0]["checkouts"], [wt, main])
        self.assertEqual(groups[0]["kind"], "origin")

    def test_two_clones_pick_most_recent(self):
        a = _mkrepo(self.root, "a", "https://github.com/acme/app")
        b = _mkrepo(self.root, "b", "git@github.com:acme/app.git")
        for p, stamp in ((a, 1_000_000_000), (b, 1_100_000_000)):
            for rel in (".git/logs/HEAD", ".git/HEAD"):
                full = os.path.join(p, *rel.split("/"))
                if os.path.exists(full):
                    os.utime(full, (stamp, stamp))
        os.makedirs(os.path.join(b, ".git", "logs"), exist_ok=True)
        with open(os.path.join(b, ".git", "logs", "HEAD"), "w", encoding="utf-8") as fh:
            fh.write("x\n")
        os.utime(os.path.join(b, ".git", "logs", "HEAD"), (1_100_000_000, 1_100_000_000))
        for d in (a, b):  # folder mtimes must not matter: pin them equal and recent
            os.utime(os.path.join(d, ".git"), (1_200_000_000, 1_200_000_000))
        g = ri.group_checkouts([a, b])
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0]["primary"], b)

    def test_equal_activity_tie_breaks_on_path(self):
        a = _mkrepo(self.root, "a", "https://github.com/acme/app")
        b = _mkrepo(self.root, "b", "https://github.com/acme/app")
        for p in (a, b):
            os.utime(os.path.join(p, ".git", "HEAD"), (1_000_000_000, 1_000_000_000))
        for order in ([a, b], [b, a]):
            self.assertEqual(ri.group_checkouts(order)[0]["primary"], b)

    def test_realpath_and_case_dedupe(self):
        p = _mkrepo(self.root, "app", None)
        groups = ri.group_checkouts([p, p, p + os.sep, os.path.join(self.root, ".", "app")])
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(groups[0]["checkouts"]), 1)
        if os.name == "nt":
            self.assertEqual(len(ri.group_checkouts([p, p.upper()])), 1)

    def test_no_origin_means_separate_path_identities(self):
        a, b = _mkrepo(self.root, "a", None), _mkrepo(self.root, "b", None)
        groups = ri.group_checkouts([a, b])
        self.assertEqual([g["kind"] for g in groups], ["path", "path"])


class TeamMergeTests(unittest.TestCase):
    def test_workspace_explicit_checkouts_and_link_give_one_entry(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.realpath(td)
            ws = os.path.join(root, "ws")
            os.makedirs(ws)
            main = _mkrepo(ws, "app", "https://github.com/acme/app.git")
            _mkwt(ws, "app-wt", main)
            clone = _mkrepo(root, "app-second", "git@github.com:Acme/App.git")
            solo = _mkrepo(ws, "solo", "https://github.com/acme/solo")
            with mock.patch.object(server, "REPOS", [clone, "https://github.com/acme/app", "acme/app"]), \
                 mock.patch.object(server, "_insights_extra_repos", []), \
                 mock.patch.object(server, "_load_watched_repos", lambda: [ws]):
                paths = server._team_repo_paths(limit=50)
        names = sorted(os.path.basename(p) for p in paths)
        self.assertEqual(len(paths), 2, names)
        self.assertIn("solo", names)
        self.assertEqual(len([n for n in names if n.startswith("app")]), 1)
        self.assertNotIn("app-wt", names)
        self.assertIn(os.path.basename(solo), names)


class LiveMergeTests(unittest.TestCase):
    def _feed(self, targets, projects):
        feed = live.LiveFeed(projects, list, lambda s, n: str(s)[:n], repo_paths=lambda: targets)

        def fake_git(repo, args, timeout=3):
            if args[0] == "rev-parse":
                return ("feat\n" if "wt" in os.path.basename(repo) else "main\n")
            if args[0] == "status":
                return " M a.txt\n" if "wt" in os.path.basename(repo) else " M b.txt\n M c.txt\n"
            if args[0] == "log":
                base = os.path.basename(repo)
                if "wt" in base:
                    return "shared1\x1falice\x1f%d\x1fshared\n\nwt22222\x1fbob\x1f%d\x1fwt only\n" % (1_700_000_000, 1_700_000_500)
                return "shared1\x1falice\x1f%d\x1fshared\n" % 1_700_000_000
            return ""

        feed._git_ro = fake_git
        feed._gh_commits = mock.Mock(return_value={"name": "acme/app", "branch": "remote", "dirtyCount": 0, "active": False,
                                                   "committingNow": False, "lastCommitAge": None, "lastAuthor": "",
                                                   "lastSubject": "", "commits": [], "contributors": [], "_path": ""})
        return feed

    def test_checkouts_merge_into_one_record(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.realpath(td)
            projects = os.path.join(root, "projects")
            os.makedirs(projects)
            ws = os.path.join(root, "ws")
            os.makedirs(ws)
            main = _mkrepo(ws, "App-Core", "https://u:%s@github.com/acme/app-core.git" % SECRET)
            wt = _mkwt(ws, "app-core-wt", main)
            feed = self._feed([ws, "https://github.com/acme/app-core", "acme/app-core"], projects)
            recs = feed._collect_repo_activity(1_700_001_000)
            self.assertEqual(len(recs), 1, [r["name"] for r in recs])
            rec = recs[0]
            self.assertEqual(rec["name"], "App-Core")
            self.assertEqual(rec["branch"], "main")
            self.assertEqual(rec["dirtyCount"], 3)
            self.assertEqual(rec["checkoutCount"], 2)
            self.assertEqual(sorted(c["name"] for c in rec["checkouts"]), ["App-Core", "app-core-wt"])
            self.assertEqual({c["name"]: (c["branch"], c["dirty"]) for c in rec["checkouts"]}, {"App-Core": ("main", 2), "app-core-wt": ("feat", 1)})
            self.assertEqual(rec["origin"], "acme/app-core")
            self.assertEqual(rec["remote"], "acme/app-core")
            self.assertEqual(rec["_path"], main)
            self.assertEqual([c["sha"] for c in rec["commits"]], ["wt22222", "shared1"])
            self.assertEqual(rec["lastSubject"], "wt only")
            self.assertEqual({r["name"] for r in rec["contributors"]}, {"alice", "bob"})
            self.assertTrue(rec["active"] or rec["lastCommitAge"] is not None)
            feed._gh_commits.assert_not_called()
            blob = json.dumps(recs)
            self.assertNotIn(SECRET, blob)
            self.assertNotIn(ws, json.dumps([{k: v for k, v in r.items() if not k.startswith("_")} for r in recs]))

    def test_link_without_clone_stays_remote_only(self):
        with tempfile.TemporaryDirectory() as td:
            projects = os.path.join(td, "projects")
            os.makedirs(projects)
            feed = self._feed(["acme/app-core"], projects)
            recs = feed._collect_repo_activity(1_700_001_000)
            self.assertEqual([r["branch"] for r in recs], ["remote"])

    def test_different_origins_same_folder_name_stay_two_disambiguated(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.realpath(td)
            projects = os.path.join(root, "projects")
            os.makedirs(projects)
            a = _mkrepo(os.path.join(root, "one"), "app", "https://github.com/acme/app")
            b = _mkrepo(os.path.join(root, "two"), "app", "https://github.com/fork/app")
            feed = self._feed([a, b], projects)
            recs = feed._collect_repo_activity(1_700_001_000)
            names = [r["name"] for r in recs]
            self.assertEqual(len(recs), 2)
            self.assertEqual(len({n.lower() for n in names}), 2, names)
            self.assertEqual(sorted(r["origin"] for r in recs), ["acme/app", "fork/app"])
            for r in recs:
                self.assertEqual(r["checkoutCount"], 1)

    def test_snapshot_has_no_credentials(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.realpath(td)
            projects = os.path.join(root, "projects")
            os.makedirs(projects)
            main = _mkrepo(root, "app", "https://u:%s@github.com/acme/app.git" % SECRET)
            _mkwt(root, "app-wt", main)
            feed = self._feed([main, os.path.join(root, "app-wt")], projects)
            snap = feed.snapshot()
            for _ in range(50):
                if snap.get("repos"):
                    break
                snap = feed.snapshot()
            self.assertEqual(len(snap["repos"]), 1)
            self.assertEqual(snap["repos"][0]["checkoutCount"], 2)
            self.assertNotIn(SECRET, json.dumps(snap))


    def test_many_worktrees_are_counted_but_inspected_at_most_four(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.realpath(td)
            projects = os.path.join(root, "projects")
            os.makedirs(projects)
            main = _mkrepo(root, "app", "https://github.com/acme/app")
            wts = [_mkwt(root, "app-w%d" % i, main) for i in range(9)]
            touched = set()

            def fake_git(repo, args, timeout=3):
                touched.add(repo)
                return "main\n" if args[0] == "rev-parse" else ""

            feed = live.LiveFeed(projects, list, lambda s, n: str(s)[:n], repo_paths=lambda: [root])
            feed._git_ro = fake_git
            feed._busy_cwds = [wts[7]]  # a busy session pulls its checkout into the inspected set
            recs = feed._collect_repo_activity(1_700_001_000)
            self.assertEqual(len(recs), 1)
            rec = recs[0]
            self.assertEqual(rec["checkoutCount"], 10)
            self.assertLessEqual(len(touched), 4)
            self.assertIn(main, touched)
            self.assertIn(wts[7], touched)
            self.assertLessEqual(len(rec["checkouts"]), 6)
            self.assertEqual(sum(1 for c in rec["checkouts"] if c["branch"]), len(touched))


class WorktreeAttributionTests(unittest.TestCase):
    """A worktree belongs to its ORIGINAL repo: never its own planet, in sessions, terminals or records."""

    def _session(self, projects, cwd, sid="11111111-2222-3333-4444-555555555555"):
        import time
        from datetime import datetime, timezone
        os.makedirs(os.path.join(projects, "p"), exist_ok=True)
        rows = [{"type": "user", "cwd": cwd, "message": {"content": "work"}},
                {"type": "assistant", "timestamp": datetime.now(timezone.utc).isoformat(),
                 "message": {"id": "m1", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]}}]
        with open(os.path.join(projects, "p", sid + ".jsonl"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(json.dumps(r) for r in rows) + "\n")
        return time.time()

    def _feed(self, projects, targets, **kw):
        feed = live.LiveFeed(projects, list, lambda s, n: str(s)[:n], repo_paths=lambda: targets, **kw)
        feed._git_ro = lambda repo, args, timeout=3: ("main\n" if args[0] == "rev-parse" else "")
        return feed

    def test_session_in_worktree_lands_on_original_repo(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.realpath(td)
            projects = os.path.join(root, "projects")
            main = _mkrepo(root, "app", "https://github.com/acme/app")
            wt = _mkwt(root, "app-feat1", main)
            os.makedirs(os.path.join(wt, "src"))
            now = self._session(projects, os.path.join(wt, "src"))
            snap = self._feed(projects, [main, wt]).snapshot(now)
            self.assertEqual([s["repo"] for s in snap["sessions"]], ["app"])
            self.assertEqual([r["name"] for r in snap["repos"]], ["app"])
            rec = snap["repos"][0]
            self.assertEqual(rec["checkoutCount"], 2)
            by = {c["name"]: c for c in rec["checkouts"]}
            self.assertEqual(snap["sessions"][0]["status"], "working")
            self.assertEqual((by["app-feat1"]["working"], by["app"]["working"]), (1, 0))
            self.assertEqual(len(rec["agents"]), 1)

    def test_two_worktrees_one_repo_is_one_planet(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.realpath(td)
            projects = os.path.join(root, "projects")
            main = _mkrepo(root, "app", "https://github.com/acme/app")
            w1, w2 = _mkwt(root, "app-a", main), _mkwt(root, "app-b", main)
            now = self._session(projects, w1)
            snap = self._feed(projects, [w2, w1, main]).snapshot(now)
            self.assertEqual([r["name"] for r in snap["repos"]], ["app"])
            self.assertEqual(snap["repos"][0]["checkoutCount"], 3)
            self.assertEqual({s["repo"] for s in snap["sessions"]}, {"app"})

    def test_worktree_whose_main_is_not_watched_is_named_after_the_original(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.realpath(td)
            projects = os.path.join(root, "projects")
            main = _mkrepo(root, "Original-App", "https://github.com/acme/app")
            wt = _mkwt(os.path.join(root, "elsewhere"), "scratch-xyz", main) if os.makedirs(os.path.join(root, "elsewhere")) is None else None
            now = self._session(projects, wt)
            snap = self._feed(projects, [wt]).snapshot(now)
            self.assertEqual([r["name"] for r in snap["repos"]], ["Original-App"])
            self.assertEqual({s["repo"] for s in snap["sessions"]}, {"Original-App"})

    def test_terminal_row_carries_worktree(self):
        with tempfile.TemporaryDirectory() as td:
            ext = [{"pid": 4552, "name": "claude", "label": "Claude Code", "kind": "agent", "ageSecs": 5, "title": "",
                    "workDir": "~/x", "workRepo": "app", "workTree": "feat1"}]
            feed = live.LiveFeed(td, list, lambda s, n: str(s)[:n], lambda: [], lambda: ext)
            t = feed.snapshot()["terminals"][0]
            self.assertEqual((t["workRepo"], t["workTree"]), ("app", "feat1"))

    def test_team_substitutes_original_for_a_lone_worktree(self):
        with tempfile.TemporaryDirectory() as td:
            root = os.path.realpath(td)
            main = _mkrepo(root, "Original-App", "https://github.com/acme/app")
            wt = _mkwt(os.path.join(root, "w"), "scratch", main) if os.makedirs(os.path.join(root, "w")) is None else None
            with mock.patch.object(server, "REPOS", [wt]), mock.patch.object(server, "_insights_extra_repos", []), \
                 mock.patch.object(server, "_load_watched_repos", lambda: []):
                paths = server._team_repo_paths(limit=10)
            self.assertEqual([os.path.basename(p) for p in paths], ["Original-App"])


def _git(cwd, *args):
    subprocess.run(["git", "-C", cwd] + list(args), check=True, capture_output=True,
                   env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e.x", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e.x"))


@unittest.skipUnless(shutil.which("git"), "git not on PATH")
class NoRemoteWorktreeTests(unittest.TestCase):
    def _make(self, td):
        main = os.path.join(td, "ws", "app")
        os.makedirs(main)
        _git(main, "init", "-q")
        _git(main, "commit", "-q", "--allow-empty", "-m", "init")
        wt = os.path.join(td, "ws", "app-wt")
        _git(main, "worktree", "add", "-q", "-b", "feat", wt)
        return main, wt

    def test_group_checkouts_merges_main_and_worktree_without_origin(self):
        with tempfile.TemporaryDirectory() as td:
            td = os.path.realpath(td)
            main, wt = self._make(td)
            g = ri.group_checkouts([main, wt])
            self.assertEqual(len(g), 1)
            self.assertEqual(g[0]["primary"], main)
            self.assertEqual(sorted(g[0]["checkouts"]), sorted([main, wt]))

    def test_team_repo_paths_single_entry(self):
        with tempfile.TemporaryDirectory() as td:
            td = os.path.realpath(td)
            main, wt = self._make(td)
            with mock.patch.object(server, "REPOS", []), mock.patch.object(server, "_insights_extra_repos", []), \
                 mock.patch.object(server, "_load_watched_repos", lambda: [os.path.join(td, "ws")]):
                out = server._team_repo_paths(limit=20)
            self.assertEqual([os.path.basename(p) for p in out], ["app"])

    def test_live_merges_to_one_record(self):
        with tempfile.TemporaryDirectory() as td:
            td = os.path.realpath(td)
            main, wt = self._make(td)
            feed = live.LiveFeed(td, list, lambda s, n: str(s)[:n], repo_paths=lambda: [os.path.join(td, "ws")])
            feed._git_ro = lambda repo, args, timeout=3: "main\n" if args[0] == "rev-parse" else ""
            recs = feed._collect_repo_activity(1_700_001_000)
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0]["checkoutCount"], 2)


class ManyWorktreeMatchTests(unittest.TestCase):
    def test_session_in_ninth_checkout_lands_on_repo(self):
        with tempfile.TemporaryDirectory() as td:
            paths = []
            for i in range(9):
                p = os.path.join(td, "app-w%d" % i)
                os.makedirs(os.path.join(p, "src"))
                paths.append(p)
            rec = {"name": "app", "commits": [], "contributors": [], "_path": paths[0], "_checkout_paths": paths,
                   "checkouts": [{"name": "app-w%d" % i, "branch": "", "dirty": 0, "working": 0} for i in range(6)]}
            feed = live.LiveFeed(td, list, lambda s, n: str(s)[:n])
            agent = {"cwd": os.path.join(paths[8], "src"), "provider": "claude", "id": "s1", "age": 5, "title": "t"}
            out = feed._decorate_repos([rec], [agent], 1_700_000_000)
            self.assertEqual(len(out[0]["agents"]), 1)
            self.assertEqual(len(out[0]["checkouts"]), 6)
            self.assertNotIn("_checkout_paths", out[0])

    def test_merge_keeps_all_paths_but_lists_six(self):
        group = {"key": "acme/app", "kind": "origin", "primary": "/p/0", "checkouts": ["/p/%d" % i for i in range(9)], "name": "app"}
        by_path = {c: {"name": "x", "branch": "b", "dirtyCount": 0} for c in group["checkouts"]}
        rec = live._merge_checkouts(group, by_path, lambda s, n: str(s)[:n])
        self.assertEqual(len(rec["_checkout_paths"]), 9)
        self.assertEqual(len(rec["checkouts"]), 6)


if __name__ == "__main__":
    unittest.main()
