"""A watched folder with many repos must yield the recently active ones, not the first ten found."""
import os
import tempfile
import unittest
from unittest import mock

from paneboard import server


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


if __name__ == "__main__":
    unittest.main()
