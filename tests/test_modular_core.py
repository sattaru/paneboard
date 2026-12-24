"""Unit tests for modular backend core: git_util, cache, term_backends, and public inspector APIs.

Run standalone or with isolated mode:
  python -I -m unittest tests.test_modular_core
"""
import ast
import inspect
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from paneboard import cache
from paneboard import config
from paneboard import git_util
from paneboard import impact_summary
from paneboard import repo_insights
from paneboard import session_outcomes
from paneboard import sessions
from paneboard import team_insights
from paneboard import term_backends


def _git_setup(repo_dir):
    kw = {"cwd": repo_dir, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.run(["git", "init", "-b", "main"], check=True, **kw)
    subprocess.run(["git", "config", "user.email", "test@example.com"], check=True, **kw)
    subprocess.run(["git", "config", "user.name", "Test User"], check=True, **kw)
    with open(os.path.join(repo_dir, "README.md"), "w", encoding="utf-8") as fh:
        fh.write("hello\n")
    subprocess.run(["git", "add", "README.md"], check=True, **kw)
    subprocess.run(["git", "commit", "-m", "feat: initial commit"], check=True, **kw)


class GitUtilTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pb-gitutil-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_run_git_passes_no_optional_locks_and_utf8_flags(self):
        captured = {}

        def fake_run(cmd, **kw):
            captured["cmd"] = cmd
            captured["kw"] = kw
            return types.SimpleNamespace(returncode=0, stdout="ok\n", stderr="")

        with mock.patch.object(git_util.subprocess, "run", side_effect=fake_run):
            rc, out = git_util.run_git(self.tmp, ["status", "--porcelain"], timeout=9)

        self.assertEqual(rc, 0)
        self.assertEqual(out, "ok\n")
        self.assertEqual(captured["cmd"], ["git", "--no-optional-locks", "-C", self.tmp, "status", "--porcelain"])
        self.assertEqual(captured["kw"]["stdin"], subprocess.DEVNULL)
        self.assertEqual(captured["kw"]["encoding"], "utf-8")
        self.assertEqual(captured["kw"]["errors"], "replace")
        self.assertEqual(captured["kw"]["timeout"], 9)
        if os.name == "nt":
            self.assertEqual(captured["kw"]["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def test_run_git_handles_errors_and_timeouts_cleanly(self):
        with mock.patch.object(git_util.subprocess, "run", side_effect=subprocess.TimeoutExpired(["git"], 1)):
            self.assertEqual(git_util.run_git(self.tmp, ["status"]), (-1, ""))
        with mock.patch.object(git_util.subprocess, "run", side_effect=OSError("missing")):
            self.assertEqual(git_util.run_git_stdin(self.tmp, ["cat-file"], "HEAD\n"), (-1, ""))

    def test_run_git_and_stdin_on_real_repo(self):
        repo = os.path.join(self.tmp, "demo")
        os.makedirs(repo)
        _git_setup(repo)
        rc, head = git_util.run_git(repo, ["rev-parse", "HEAD"])
        self.assertEqual(rc, 0)
        sha = head.strip()
        self.assertEqual(len(sha), 40)

        rc2, out2 = git_util.run_git_stdin(
            repo, ["cat-file", "--batch-check=%(objecttype) %(objectname)"], sha + "^{commit}\n"
        )
        self.assertEqual(rc2, 0)
        self.assertIn("commit " + sha, out2)
        self.assertTrue(git_util.is_git_dir(repo))
        self.assertGreater(git_util.repo_recent_mtime(repo), 0.0)
        self.assertEqual(git_util.repo_recent_mtime(os.path.join(self.tmp, "nope")), 0.0)

    def test_discover_child_repos_and_select_active_repos(self):
        parent = os.path.join(self.tmp, "ws")
        os.makedirs(parent)
        r1 = os.path.join(parent, "alpha")
        r2 = os.path.join(parent, "beta")
        hidden = os.path.join(parent, ".hidden")
        plain = os.path.join(parent, "notes")
        for d in (r1, r2, hidden, plain):
            os.makedirs(d)
        for d in (r1, r2, hidden):
            os.makedirs(os.path.join(d, ".git"))

        found = git_util.discover_child_repos(parent, max_scan=10)
        self.assertEqual(found, [r1, r2])
        self.assertEqual(git_util.discover_child_repos(parent, max_scan=10, max_results=1), [r1])

        now = time.time()
        # pin every stat the recency score reads, so a coarse folder timestamp cannot tip the order
        for d, t in ((r1, now - 100), (r2, now)):
            os.utime(os.path.join(d, ".git"), (t, t))
            os.utime(d, (t, t))

        selected = git_util.select_active_repos(
            [r1, r2, r2, plain],
            session_outcomes.repo_id_for,
            session_outcomes.path_basename,
            cap=1,
            require_git_dir=True,
        )
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0][1], r2)
        self.assertEqual(selected[0][2], "beta")

    def test_worktree_discovery_from_common_dir(self):
        common = os.path.join(self.tmp, "main", ".git")
        wt_meta = os.path.join(common, "worktrees", "wt1")
        os.makedirs(wt_meta)
        wt_path = os.path.join(self.tmp, "wt-feature")
        with open(os.path.join(wt_meta, "gitdir"), "w", encoding="utf-8") as fh:
            fh.write(os.path.join(wt_path, ".git") + "\n")
        paths = git_util.list_worktree_paths(os.path.join(self.tmp, "main"))
        self.assertEqual(paths, [wt_path])


class TTLCacheTests(unittest.TestCase):
    def test_ttl_expiry_and_eviction(self):
        now_box = [1000.0]
        c = cache.TTLCache(ttl=30.0, max_entries=2, clock=lambda: now_box[0])
        c.set("k1", "v1")
        now_box[0] = 1001.0
        c.set("k2", "v2")
        self.assertEqual(c.peek("k1"), "v1")
        # Adding k3 evicts oldest entry (k1)
        now_box[0] = 1002.0
        c.set("k3", "v3")
        self.assertIsNone(c.peek("k1"))
        self.assertEqual(c.peek("k2"), "v2")
        self.assertEqual(c.peek("k3"), "v3")
        # Advance past TTL
        now_box[0] = 1040.0
        self.assertEqual(c.get("k2"), (False, None))
        self.assertEqual(c.get("k3"), (False, None))

    def test_dynamic_time_patch_honored(self):
        c = cache.TTLCache(ttl=10.0, max_entries=4)
        with mock.patch.object(time, "time", return_value=500.0):
            c.set("a", 42)
            self.assertEqual(c.peek("a"), 42)
        with mock.patch.object(time, "time", return_value=515.0):
            self.assertIsNone(c.peek("a"))

    def test_single_flight_coalesces_concurrent_callers(self):
        c = cache.TTLCache(ttl=60.0, max_entries=8)
        calls = []
        started = threading.Event()
        release = threading.Event()

        def slow_compute():
            calls.append(1)
            started.set()
            release.wait(timeout=5.0)
            return {"count": len(calls)}

        results = []
        errors = []
        barrier = threading.Barrier(6)

        def worker():
            try:
                barrier.wait(timeout=5.0)
                results.append(c.get_or_compute("same", slow_compute))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        self.assertTrue(started.wait(timeout=5.0))
        time.sleep(0.05)
        release.set()
        for t in threads:
            t.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 6)
        self.assertTrue(all(r == {"count": 1} for r in results))

    def test_single_flight_propagates_error_and_recovers(self):
        c = cache.TTLCache(ttl=60.0, max_entries=8)
        started = threading.Event()
        release = threading.Event()

        def boom():
            started.set()
            release.wait(timeout=5.0)
            raise RuntimeError("boom")

        errs = []
        t1 = threading.Thread(target=lambda: self._capture_err(errs, lambda: c.get_or_compute("k", boom)))
        t2 = threading.Thread(target=lambda: self._capture_err(errs, lambda: c.get_or_compute("k", boom)))
        t1.start()
        self.assertTrue(started.wait(timeout=5.0))
        t2.start()
        time.sleep(0.05)
        release.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        self.assertEqual(len(errs), 2)
        self.assertTrue(all(isinstance(e, RuntimeError) for e in errs))
        # Subsequent call retries and succeeds cleanly
        val = c.get_or_compute("k", lambda: "recovered")
        self.assertEqual(val, "recovered")

    @staticmethod
    def _capture_err(bucket, fn):
        try:
            fn()
        except BaseException as exc:  # noqa: BLE001
            bucket.append(exc)

    def test_refresh_and_fallback_lookup(self):
        c = cache.TTLCache(ttl=60.0, max_entries=8)
        c.set("wide", [1, 2, 3])
        called = []

        def fb(entries, now_ts, eff_ttl):
            hit = entries.get("wide")
            if hit and (now_ts - hit[0]) < eff_ttl:
                return True, hit[1][:2]
            return False, None

        val = c.get_or_compute("narrow", lambda: called.append(1) or ["fresh"], fallback_lookup=fb)
        self.assertEqual(val, [1, 2])
        self.assertEqual(called, [])
        val2 = c.get_or_compute("narrow", lambda: called.append(1) or ["fresh"], refresh=True, fallback_lookup=fb)
        self.assertEqual(val2, ["fresh"])
        self.assertEqual(called, [1])


class TermBackendsAndPosixPtyHardeningTests(unittest.TestCase):
    def test_sessions_reexports_all_term_backend_symbols(self):
        symbols = (
            "IS_WINDOWS",
            "WRAP_IN_MAX_ITEMS",
            "WRAP_IN_MAX_CHARS",
            "SessionError",
            "_winpty",
            "pty_available",
            "_CONTAIN",
            "_CONTAIN_LOCK",
            "containment_problem",
            "_set_contain_problem",
            "_K32",
            "_k32",
            "_make_kill_job",
            "_contain",
            "_job_kill",
            "_job_close",
            "_release_job",
            "_has_console",
            "_terminate_tree",
            "_PipeProc",
            "_PosixPtyProc",
            "_WinPtyProc",
            "PipeBackend",
            "PtyBackend",
            "_WrappedProc",
            "WrappedBackend",
            "default_backend",
        )
        for name in symbols:
            self.assertTrue(hasattr(term_backends, name), "missing in term_backends: %s" % name)
            self.assertTrue(hasattr(sessions, name), "missing re-export in sessions: %s" % name)
            self.assertIs(getattr(sessions, name), getattr(term_backends, name), "mismatch for %s" % name)

    def test_term_backends_source_hygiene_and_no_preexec_fn(self):
        path = os.path.join(HERE, "paneboard", "term_backends.py")
        with open(path, "r", encoding="utf-8") as fh:
            src = fh.read()
        src.encode("ascii")
        compact = "".join(src.split())
        self.assertNotIn("shell=True", compact)
        self.assertNotIn("os.system(", compact)
        self.assertNotIn("os.popen(", compact)

        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    self.assertNotEqual(kw.arg, "preexec_fn", "preexec_fn must never be passed to Popen")

    def test_posix_pty_proc_uses_start_new_session_and_safe_fd_lifecycle(self):
        closed_fds = []
        popen_calls = []
        written = []
        killpg_calls = []

        fake_pty = types.SimpleNamespace(openpty=lambda: (101, 102))
        fake_fcntl = types.SimpleNamespace(ioctl=lambda fd, req, buf: 0)
        fake_termios = types.SimpleNamespace(
            TIOCSWINSZ=1,
            ISIG=0x08,
            tcgetattr=lambda fd: [0, 0, 0, 0x08],
        )

        class FakePopen:
            def __init__(self, argv, **kw):
                popen_calls.append((argv, kw))
                self.pid = 4242

            def poll(self):
                return None

            def wait(self, timeout=None):
                return 0

        def fake_write(fd, data):
            written.append((fd, data))
            return len(data)

        with mock.patch.dict(sys.modules, {"pty": fake_pty, "fcntl": fake_fcntl, "termios": fake_termios}), \
             mock.patch.object(term_backends.subprocess, "Popen", FakePopen), \
             mock.patch.object(term_backends.os, "close", side_effect=lambda fd: closed_fds.append(fd)), \
             mock.patch.object(term_backends.os, "write", side_effect=fake_write), \
             mock.patch.object(term_backends.os, "set_inheritable", create=True):
            proc = term_backends._PosixPtyProc(["/bin/echo", "hi"], "/tmp", {"TERM": "xterm"}, 100, 30)

            self.assertEqual(len(popen_calls), 1)
            argv, kw = popen_calls[0]
            self.assertEqual(argv, ["/bin/echo", "hi"])
            self.assertTrue(kw["start_new_session"])
            self.assertTrue(kw["close_fds"])
            self.assertEqual(kw["stdin"], 102)
            self.assertEqual(kw["stdout"], 102)
            self.assertEqual(kw["stderr"], 102)
            self.assertNotIn("preexec_fn", kw)
            # Slave fd closed immediately in parent; master stays open
            self.assertEqual(closed_fds, [102])
            self.assertEqual(proc.fd, 101)

            # Canonical ISIG mode with no ctty pgrp -> signals session process group
            with mock.patch.object(term_backends.os, "tcgetpgrp", side_effect=OSError("no ctty"), create=True), \
                 mock.patch.object(term_backends.os, "getpgid", return_value=4242, create=True), \
                 mock.patch.object(term_backends.os, "killpg", side_effect=lambda pg, sig: killpg_calls.append((pg, sig)), create=True):
                self.assertTrue(proc.interrupt())
            self.assertEqual(killpg_calls, [(4242, signal.SIGINT)])
            self.assertEqual(written, [])

            # When ctty pgrp IS attached -> writes Ctrl-C byte to master PTY
            with mock.patch.object(term_backends.os, "tcgetpgrp", return_value=4242, create=True):
                self.assertTrue(proc.interrupt())
            self.assertEqual(written, [(101, b"\x03")])

            # close() is idempotent and prevents double-close
            proc.close()
            proc.close()
            self.assertIsNone(proc.fd)
            self.assertEqual(closed_fds, [102, 101])

    def test_posix_pty_proc_closes_both_fds_on_spawn_failure(self):
        closed_fds = []
        fake_pty = types.SimpleNamespace(openpty=lambda: (201, 202))
        fake_fcntl = types.SimpleNamespace(ioctl=lambda fd, req, buf: 0)
        fake_termios = types.SimpleNamespace(TIOCSWINSZ=1)

        with mock.patch.dict(sys.modules, {"pty": fake_pty, "fcntl": fake_fcntl, "termios": fake_termios}), \
             mock.patch.object(term_backends.subprocess, "Popen", side_effect=OSError("enoent")), \
             mock.patch.object(term_backends.os, "close", side_effect=lambda fd: closed_fds.append(fd)), \
             mock.patch.object(term_backends.os, "set_inheritable", create=True):
            with self.assertRaises(OSError):
                term_backends._PosixPtyProc(["/nonexistent"], "/tmp", {}, 80, 24)
        self.assertEqual(set(closed_fds), {201, 202})

    def test_job_close_monkeypatch_works_via_either_module(self):
        closed = []
        orig_tb = term_backends._job_close
        orig_s = sessions._job_close
        try:
            sessions._job_close = lambda j: closed.append(("s", j)) or True
            p1 = types.SimpleNamespace(job=10, poll=lambda: 0)
            self.assertTrue(term_backends._release_job(p1))
            sessions._job_close = orig_s

            term_backends._job_close = lambda j: closed.append(("tb", j)) or True
            p2 = types.SimpleNamespace(job=20, poll=lambda: 0)
            self.assertTrue(term_backends._release_job(p2))
        finally:
            term_backends._job_close = orig_tb
            sessions._job_close = orig_s
        self.assertEqual(closed, [("s", 10), ("tb", 20)])


class PublicInspectorAndCacheWiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pb-modcore-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_public_repo_git_inspector_and_aliases(self):
        self.assertIs(session_outcomes._RepoGitInspector, session_outcomes.RepoGitInspector)
        self.assertIs(session_outcomes._normalize_jira_issues, session_outcomes.normalize_jira_issues)
        self.assertIs(session_outcomes._iso, session_outcomes.format_iso)
        self.assertIs(session_outcomes._git_iso, session_outcomes.format_git_iso)
        self.assertIs(impact_summary._repo_recent_mtime, git_util.repo_recent_mtime)
        self.assertIs(team_insights._repo_recent_mtime, git_util.repo_recent_mtime)
        self.assertIs(impact_summary._STAGE_IMPACT_WEIGHT, impact_summary.STAGE_IMPACT_WEIGHT)
        self.assertIs(impact_summary._CAT_IMPACT_WEIGHT, impact_summary.CAT_IMPACT_WEIGHT)
        self.assertIs(impact_summary._TRIVIAL_IMPACT_RE, impact_summary.TRIVIAL_IMPACT_RE)

        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo)
        _git_setup(repo)
        insp = session_outcomes.RepoGitInspector(repo, "repo", config.default_outcomes())
        self.assertTrue(insp.is_git_repo())
        refs = insp.log_refs()
        self.assertIn("HEAD", refs)
        self.assertIn("main", refs)
        self.assertEqual(
            session_outcomes.RepoGitInspector.parse_decorations("HEAD -> main, origin/main, tag: v1.0"),
            ["main", "origin/main"],
        )
        rc, sha = git_util.run_git(repo, ["rev-parse", "HEAD"])
        self.assertEqual(rc, 0)
        full_sha = sha.strip()
        insp.record_commit_metadata(full_sha, commit_ts=time.time(), raw_decorations="HEAD -> main")
        res, branches, _ = insp.resolve_commit(full_sha, skip_branch_lookup=True)
        self.assertEqual(res, "in_prod")
        self.assertIn("main", branches)

    def test_cache_dict_compatibility_across_modules(self):
        so = session_outcomes.SessionOutcomes(None, None, repos=[])
        self.assertIs(so._resp_cache, so._ttl_cache.entries)
        self.assertIs(so._lock, so._ttl_cache.lock)

        imp = impact_summary.ImpactSummary(so, repos=[])
        self.assertIs(imp._resp_cache, imp._ttl_cache.entries)
        self.assertIs(imp._lock, imp._ttl_cache.lock)

        ti = team_insights.TeamInsights(repos=[])
        self.assertIs(ti._cache, ti._ttl_cache.entries)
        self.assertIs(ti._lock, ti._ttl_cache.lock)

        # Ensure repo_insights delegates cleanly to git_util
        self.assertIn("git_util", inspect.getsource(repo_insights._git))


if __name__ == "__main__":
    unittest.main()
