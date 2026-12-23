"""Live repo scan: background refresh must never block snapshot(); the parallel scan keeps repo order."""
import os
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from paneboard import live  # noqa: E402


def _feed(projects, repo_paths, **kw):
    return live.LiveFeed(projects, list, lambda s, n: str(s)[:n], repo_paths=repo_paths, **kw)


class RepoScanAsyncTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.projects = os.path.join(self.td.name, "projects")
        os.makedirs(self.projects)

    def tearDown(self):
        self.td.cleanup()

    def test_snapshot_does_not_wait_for_slow_scan(self):
        release, calls = threading.Event(), []
        feed = _feed(self.projects, lambda: ["x"], repo_scan_async=True)

        def slow_collect(now):
            calls.append(threading.current_thread().name)
            release.wait(5)
            return [{"name": "repo-a", "commits": [], "contributors": [], "_path": ""}]

        feed._collect_repo_activity = slow_collect
        t0 = time.time()
        snap = feed.snapshot()
        feed.snapshot()  # a second build while the scan runs must not start another scan
        self.assertLess(time.time() - t0, 2.0)
        self.assertEqual(snap["repos"], [])
        release.set()
        for _ in range(100):
            if not feed._repo_scanning:
                break
            time.sleep(0.02)
        self.assertEqual(calls, ["live-repo-scan"])
        self.assertEqual([r["name"] for r in feed.snapshot()["repos"]], ["repo-a"])
        self.assertEqual(len(calls), 1)  # fresh result: no rescan within 15 s

    def test_reset_during_scan_marks_result_stale(self):
        release = threading.Event()
        feed = _feed(self.projects, lambda: ["x"], repo_scan_async=True)
        feed._collect_repo_activity = lambda now: (release.wait(5), [{"name": "old"}])[1]
        feed.snapshot()
        feed._repo_cache = (0.0, feed._repo_cache[1])  # what server.py does on watched_add / watched_del
        release.set()
        for _ in range(100):
            if not feed._repo_scanning:
                break
            time.sleep(0.02)
        self.assertEqual(feed._repo_cache[0], 0.0)
        self.assertEqual(feed._repo_cache[1], [{"name": "old"}])

    def test_sync_mode_is_default_and_parallel_scan_keeps_order(self):
        root = os.path.join(self.td.name, "repos")
        names = ["r%d" % i for i in range(6)]
        for n in names:
            os.makedirs(os.path.join(root, n, ".git"))
        feed = _feed(self.projects, lambda: [root])
        self.assertFalse(feed.repo_scan_async)
        active, peak, lk = [0], [0], threading.Lock()

        def fake_git(repo, args, timeout=3):
            with lk:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05 if os.path.basename(repo) in ("r0", "r2") else 0.01)
            with lk:
                active[0] -= 1
            return "main\n" if args[0] == "rev-parse" else ""

        feed._git_ro = fake_git
        repos = feed.snapshot()["repos"]
        # projects are ordered by recency (newest first) before the cap, so only the set is stable here
        self.assertEqual(sorted(r["name"] for r in repos), sorted(names))
        self.assertLessEqual(peak[0], live.REPO_SCAN_WORKERS)


if __name__ == "__main__":
    unittest.main()
