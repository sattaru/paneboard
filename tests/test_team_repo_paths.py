"""A watched folder with many repos must yield the recently active ones, not the first ten found."""
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from paneboard import server  # noqa: E402


class TeamRepoDiscoveryTests(unittest.TestCase):
    def test_most_recent_repos_win(self):
        with tempfile.TemporaryDirectory() as root:
            for i in range(14):
                git = os.path.join(root, "repo%02d" % i, ".git")
                os.makedirs(git)
                head = os.path.join(git, "HEAD")
                with open(head, "w", encoding="utf-8") as fh:
                    fh.write("ref: refs/heads/main\n")
                stamp = 1_000_000_000 + i * 1000
                os.utime(head, (stamp, stamp))
                os.utime(git, (stamp, stamp))
                os.utime(os.path.dirname(git), (stamp, stamp))
            with mock.patch.object(server, "REPOS", []), \
                 mock.patch.object(server, "_insights_extra_repos", []), \
                 mock.patch.object(server, "_load_watched_repos", lambda: [root]):
                names = sorted(os.path.basename(p) for p in server._team_repo_paths())
        self.assertEqual(names, ["repo%02d" % i for i in range(4, 14)])


class WatchedFolderOnlyRepoTests(unittest.TestCase):
    """A folder you pass in is searched for git repos; the folder itself is not a project when it holds several."""

    def _make(self, root, rel, head=True):
        git = os.path.join(root, *rel.split("/"), ".git")
        os.makedirs(git)
        if head:
            with open(os.path.join(git, "HEAD"), "w", encoding="utf-8") as fh:
                fh.write("ref: refs/heads/main\n")

    def _names(self, root):
        with mock.patch.object(server, "REPOS", []), \
             mock.patch.object(server, "_insights_extra_repos", []), \
             mock.patch.object(server, "_load_watched_repos", lambda: [root]):
            return sorted(os.path.basename(p) for p in server._team_repo_paths(limit=50))

    def test_workspace_that_is_itself_a_repo_only_yields_the_repos_inside(self):
        with tempfile.TemporaryDirectory() as root:
            self._make(root, "")  # the folder has its own .git with a HEAD
            self._make(root, "alpha")
            self._make(root, "beta")
            os.makedirs(os.path.join(root, "notes", "drafts"))  # a plain folder is never a project
            self.assertEqual(self._names(root), ["alpha", "beta"])

    def test_plain_folder_of_repos_and_non_repos(self):
        with tempfile.TemporaryDirectory() as root:
            self._make(root, "alpha")
            self._make(root, "group/beta")
            os.makedirs(os.path.join(root, "docs"))
            self.assertEqual(self._names(root), ["alpha", "beta"])

    def test_a_single_repo_passed_directly_is_still_a_project(self):
        with tempfile.TemporaryDirectory() as root:
            self._make(root, "")
            os.makedirs(os.path.join(root, "src", "pkg"))
            self.assertEqual(self._names(root), [os.path.basename(root)])

    def test_folder_without_any_repo_is_itself_the_project(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "notes", "drafts"))
            self.assertEqual(self._names(root), [os.path.basename(root)])

    def test_folder_with_a_repo_inside_does_not_count_itself(self):
        with tempfile.TemporaryDirectory() as root:
            self._make(root, "alpha")
            os.makedirs(os.path.join(root, "docs"))
            self.assertNotIn(os.path.basename(root), self._names(root))

    def test_live_feed_uses_a_repo_free_folder_as_a_project(self):
        import time
        from paneboard import live
        with tempfile.TemporaryDirectory() as td:
            plain = os.path.join(td, "plainproject")
            os.makedirs(os.path.join(plain, "sub"))
            feed = live.LiveFeed(td, list, lambda s, n: str(s)[:n], repo_paths=lambda: [plain])
            feed._git_ro = lambda repo, args, timeout=3: ""
            names = sorted(r["name"] for r in feed.snapshot(time.time())["repos"])
        self.assertEqual(names, ["plainproject"])

    def test_live_feed_scan_follows_the_same_rule(self):
        import time
        from paneboard import live
        with tempfile.TemporaryDirectory() as td:
            ws = os.path.join(td, "ws")
            self._make(ws, "")
            self._make(ws, "alpha")
            self._make(ws, "beta")
            feed = live.LiveFeed(td, list, lambda s, n: str(s)[:n], repo_paths=lambda: [ws])
            feed._git_ro = lambda repo, args, timeout=3: "main\n" if args[0] == "rev-parse" else ""
            names = sorted(r["name"] for r in feed.snapshot(time.time())["repos"])
        self.assertEqual(names, ["alpha", "beta"])


if __name__ == "__main__":
    unittest.main()
