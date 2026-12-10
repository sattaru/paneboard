"""V8 / V9 hardening regressions for sessions.py and safety.AuditLog: path masking (no user name / home in any
shown output), per-boot session ids, Windows job-object containment of children when the server dies hard,
parallel shutdown, rate-limit buckets, deny() token invalidation, verify() under concurrent writes, key audit.
Stdlib only, temp dirs, no server, no fixed ports. Every process started here is killed in tearDown."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "tests"))

from paneboard import safety  # noqa: E402
from paneboard import sessions  # noqa: E402
from test_sessions import Base, FakeProc, FailingAudit, wait_for  # noqa: E402

IS_WIN = sys.platform.startswith("win")
CANARY = "zqcanary7731"
CHILD = textwrap.dedent("""
    import os, sys, time
    sys.stdout.write("PID %d\\n" % os.getpid()); sys.stdout.flush()
    try:
        sys.stdin.read()          # ignore stdin EOF: keep running after it
    except Exception:
        pass
    time.sleep(60)
""")


def _alive(pid):
    if IS_WIN:
        import ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = ctypes.c_void_p
        h = k.OpenProcess(0x00100000 | 0x1000, False, int(pid))  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            return k.WaitForSingleObject(ctypes.c_void_p(h), 0) == 0x102  # WAIT_TIMEOUT: still running
        finally:
            k.CloseHandle(ctypes.c_void_p(h))
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _reap(pid):
    if pid and _alive(pid):
        try:
            if IS_WIN:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10)
            else:
                os.kill(int(pid), 9)
        except Exception:  # noqa: BLE001
            pass


class MaskingTests(Base):
    """P1-a: a home folder / user name canary never appears in shown output."""

    def setUp(self):
        Base.setUp(self)
        self.home = os.path.join(self.tmp, "Users", CANARY)
        self.root = os.path.join(self.home, "ws")
        self.repo = os.path.join(self.root, "repo")
        os.makedirs(self.repo)
        self.script = os.path.join(self.home, "tools", CANARY + "_echo.py")
        os.makedirs(os.path.dirname(self.script))
        with open(self.script, "w", encoding="utf-8") as fh:
            fh.write("import sys\nfor l in sys.stdin:\n    print('ECHO:' + l.strip(), flush=True)\n")
        self._env = {k: os.environ.get(k) for k in ("USERPROFILE", "HOME", "USERNAME", "USER")}
        os.environ.update(USERPROFILE=self.home, HOME=self.home, USERNAME=CANARY, USER=CANARY)

    def tearDown(self):
        Base.tearDown(self)
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_mask_path_shapes(self):
        self.assertEqual(sessions.mask_path(os.path.join(self.home, "a", "b")), os.path.join("~", "a", "b"))
        self.assertNotIn(CANARY, sessions.mask_path(r"C:\Users\%s\x" % CANARY))
        self.assertNotIn(CANARY, sessions.mask_path("/home/%s/x" % CANARY))
        self.assertNotIn(CANARY, sessions.mask_path(r"D:\work\%s\x" % CANARY))  # drive-qualified, not under Users
        u = sessions.mask_path(r"\\fileserver\share\%s\x" % CANARY)
        self.assertNotIn("fileserver", u)
        self.assertNotIn(CANARY, u)
        self.assertEqual(sessions.shown_command("generic:py", ["/x/" + CANARY + "/python", "-u", "/y"], True),
                         "generic:py python +2 args")

    def test_canary_absent_from_audit_list_info_catalog_errors(self):
        settings = sessions.TerminalSettings(
            workspace_roots=[self.root], kill_grace=0.5, idle_after=0.2, backend="pipe",
            generic=[{"id": "pyecho", "label": "py echo", "argv": [sys.executable, "-u", self.script]}])
        m = sessions.SessionManager(settings, audit=self.audit, flag=True, backend=sessions.PipeBackend(),
                                    kill_switch=self.ks, adapters=dict(sessions.builtin_adapters()),
                                    tokens=safety.ConfirmTokens(ttl=60))
        self.mgrs.append(m)
        info = m.launch("generic:pyecho", self.repo)
        sid = info["id"]
        m.send(sid, "echo mail alice@example.com")  # user-typed email stays searchable in the audit preview
        errors = []
        for fn in (lambda: m.launch("generic:pyecho", os.path.join(self.home, "nope")),
                   lambda: m.launch("generic:pyecho", self.tmp),
                   lambda: m.launch("claude", self.repo, {"model": "/home/" + CANARY})):
            try:
                fn()
            except sessions.SessionError as e:
                errors.append(e.as_dict())
        m.kill(sid)
        wait_for(lambda: m.info(sid)["status"] == "exited", 10)
        shown = dict(info)
        shown.pop("cwd")  # server-internal real path (serve.py maps it to a repo id and never returns it)
        out = json.dumps({"info": shown, "list": [dict(i, cwd=None) for i in m.list()], "catalog": m.catalog(),
                          "status": m.status(), "errors": errors, "audit": self.audit.tail(1000)})
        self.assertNotIn(CANARY, out)
        self.assertNotIn(CANARY.upper(), out.upper())
        with open(self.audit_path, encoding="utf-8") as fh:
            raw = fh.read()
        self.assertNotIn(CANARY, raw)
        launch = [r for r in self.audit.tail(1000) if r["action"] == "launch"][0]
        self.assertEqual(launch["preview"], "generic:pyecho %s +2 args" % os.path.basename(sys.executable))
        self.assertIn("alice@example.com", raw)
        self.assertNotIn(CANARY, info["cwd_shown"])


class IdRateDenyKeyTests(Base):
    def test_ids_carry_boot_nonce_and_stay_valid(self):
        m = self.mgr()
        ids = [m.launch("shell:fake", self.repo)["id"] for _ in range(3)]
        for i in ids:
            self.assertRegex(i, sessions.SESSION_ID_RE)
            self.assertIn("-%s-" % sessions.BOOT_NONCE, i)
        self.assertEqual(len(set(ids)), 3)
        self.assertRegex(sessions.BOOT_NONCE, r"^[a-z0-9]{6}$")

    def test_needs_confirm_does_not_use_the_send_budget(self):
        m = self.mgr(send_rate=2)
        sid = m.launch("shell:fake", self.repo)["id"]
        for _ in range(5):  # probe bucket is 3 x send_rate = 6
            self.assertTrue(m.send(sid, "rm -rf build")["needs_confirm"])
        self.assertTrue(m.send(sid, "ls")["sent"])
        self.assertTrue(m.send(sid, "ls")["sent"])
        with self.assertRaises(sessions.SessionError) as cm:
            m.send(sid, "ls")
        self.assertEqual(cm.exception.code, "rate_limited")
        m.send(sid, "rm -rf build")  # 6th probe still allowed
        with self.assertRaises(sessions.SessionError):
            m.send(sid, "rm -rf build")  # 7th is bounded

    def test_deny_with_failed_audit_discards_token(self):
        m = self.mgr()
        sid = m.launch("shell:fake", self.repo)["id"]
        tok = m.send(sid, "rm -rf build")["token"]
        m.audit = FailingAudit()
        with self.assertRaises(sessions.SessionError):
            m.deny(sid, tok)
        m.audit = self.audit
        with self.assertRaises(sessions.SessionError) as cm:
            m.send(sid, "rm -rf build", confirm_token=tok)
        self.assertEqual(cm.exception.code, "bad_token")

    def test_key_press_is_audited_and_reports_delivery(self):
        m = self.mgr()
        sid = m.launch("shell:fake", self.repo)["id"]
        r = m.send_key(sid, "up")
        self.assertEqual(r, {"ok": True, "sent": True, "delivered": True, "reason": None})
        s = m._get(sid)
        s.mode = "pipe"
        s.proc.interrupt = lambda: False
        r = m.send_key(sid, "ctrl-c")
        self.assertEqual(r, {"ok": True, "sent": False, "delivered": False, "reason": "interrupt_unavailable"})
        rows = [x for x in self.audit.tail(100) if x["action"] == "key"]
        self.assertEqual([(x["key"], x["delivered"]) for x in rows], [("up", True), ("ctrl-c", False)])

    def test_problem_reported_when_containment_degrades(self):
        m = self.mgr()
        saved = dict(sessions._CONTAIN)
        try:
            sessions._CONTAIN["problem"] = None
            self.assertIsNone(m.catalog()["problem"])
            sessions._set_contain_problem("Windows job object unavailable (X): test")
            self.assertIn("job object", m.catalog()["problem"])
            self.assertIn("job object", m.status()["problem"])
        finally:
            sessions._CONTAIN.update(saved)

    def test_install_exit_hooks_is_idempotent(self):
        sessions.install_exit_hooks()
        n = list(sessions._HOOKS["signals"])
        sessions.install_exit_hooks()
        self.assertEqual(sessions._HOOKS["signals"], n)
        self.assertTrue(sessions._HOOKS["installed"])


class AuditVerifyConcurrencyTests(unittest.TestCase):
    def test_verify_never_reports_a_torn_tail_while_writes_run(self):
        tmp = tempfile.mkdtemp(prefix="paneboard-v8-")
        try:
            log = safety.AuditLog(os.path.join(tmp, "a.jsonl"))
            log.write("send", session_id="s", text="x")
            stop, bad = threading.Event(), []

            def writer():
                while not stop.is_set():
                    log.write("send", session_id="s", text="y")

            ts = [threading.Thread(target=writer) for _ in range(2)]
            for t in ts:
                t.start()
            end = time.monotonic() + 2.0
            n = 0
            while time.monotonic() < end:
                r = safety.AuditLog(log.path).verify()
                n += 1
                if not r["ok"]:
                    bad.append(r)
            stop.set()
            for t in ts:
                t.join(10)
            self.assertEqual(bad, [])
            self.assertGreater(n, 0)
            self.assertTrue(log.verify()["ok"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_hwm_survives_over_1000_rows(self):
        tmp = tempfile.mkdtemp(prefix="paneboard-hwm1k-")
        try:
            log = safety.AuditLog(os.path.join(tmp, "a.jsonl"))
            batch = [("send", {"session_id": "s", "text": "y"})] * 500
            log.write_many(batch)
            log.write_many(batch)
            for _ in range(5):
                log.write("send", session_id="s", text="z")
            r = safety.AuditLog(log.path).verify()
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["rows"], 1005)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class _Crash(BaseException):
    pass


class AuditBatchCrashTests(unittest.TestCase):
    """write_many() keeps the crash guarantees of write(): every stage recovers, a torn batch is all-or-nothing."""

    def _log(self, tmp):
        return safety.AuditLog(os.path.join(tmp, "a.jsonl"))

    def _items(self, n):
        return [("kill", {"session_id": "s%d" % i, "level": "ok", "reason": "t"}) for i in range(n)]

    def test_batch_crash_matrix(self):
        for stage in ("after_intent", "after_ctr", "after_row", "after_hwm", "after_commit", "torn"):
            tmp = tempfile.mkdtemp(prefix="paneboard-batch-")
            try:
                log = self._log(tmp)
                log.write("send", session_id="a", text="x")
                hook = "after_row" if stage == "torn" else stage

                def boom(st, hook=hook):
                    if st == hook:
                        raise _Crash()
                log._crash_hook = boom
                with self.assertRaises(_Crash):
                    log.write_many(self._items(5))
                if stage == "torn":
                    size = os.path.getsize(log.path)
                    with open(log.path, "r+b") as fh:
                        fh.truncate(size - 40)  # cut into the batch: some whole rows + a partial one remain
                    self.assertTrue(self._log(tmp).verify()["ok"], stage)
                fresh = self._log(tmp)
                self.assertTrue(fresh.verify()["ok"], (stage, fresh.verify()))
                fresh.write("send", session_id="b", text="y")
                r = fresh.verify()
                self.assertTrue(r["ok"], (stage, r))
                acts = [x["action"] for x in fresh.tail(100)]
                kills = acts.count("kill")
                self.assertIn(kills, (0, 5), stage)  # all or nothing
                if stage in ("after_row", "after_hwm"):
                    self.assertEqual(kills, 5, stage)  # rolled forward
                if stage in ("after_intent", "after_ctr", "torn"):
                    self.assertEqual(kills, 0, stage)  # rolled back
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

    def test_batch_is_one_chain_with_single_writes(self):
        tmp = tempfile.mkdtemp(prefix="paneboard-batch-")
        try:
            log = self._log(tmp)
            log.write("send", session_id="a")
            log.write_many(self._items(3))
            log.write_many(self._items(1))
            log.write("exit", session_id="a", exit_code=0)
            r = self._log(tmp).verify()
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["rows"], 6)
            self.assertEqual([x["seq"] for x in log.tail(10)], list(range(6)))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class RealProcessTests(Base):
    """Real children (python -S, small). Kept light: free memory on the dev box is low."""

    def _child_script(self):
        p = os.path.join(self.tmp, "stubborn_child.py")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(CHILD)
        return p

    def _mgr(self, n=1):
        settings = sessions.TerminalSettings(
            workspace_roots=[self.root], kill_grace=0.5, idle_after=0.2, backend="pipe", max_sessions=max(8, n),
            generic=[{"id": "stub", "argv": [sys.executable, "-I", "-S", "-u", self._child_script()]}])
        m = sessions.SessionManager(settings, audit=self.audit, flag=True, backend=sessions.PipeBackend(),
                                    kill_switch=self.ks, adapters={}, tokens=safety.ConfirmTokens(ttl=60))
        self.mgrs.append(m)
        return m

    def test_shutdown_stops_children_and_waits_for_kill_rows(self):
        m = self._mgr(4)
        sids = [m.launch("generic:stub", self.repo)["id"] for _ in range(4)]
        pids = [m._get(s).proc.pid for s in sids]
        t0 = time.monotonic()
        m.shutdown(timeout=0.5)
        self.assertLess(time.monotonic() - t0, 8.0)
        try:
            self.assertTrue(wait_for(lambda: not any(_alive(p) for p in pids), 5.0))
            kills = [r for r in self.audit.tail(1000) if r["action"] == "kill"]
            self.assertEqual(sorted(r["session"] for r in kills), sorted(sids))  # all rows on disk at return
            self.assertTrue(self.audit.verify()["ok"])
        finally:
            for p in pids:
                _reap(p)

    def test_kill_all_32_real_sessions_under_5s(self):
        m = self._mgr(32)
        sids = [m.launch("generic:stub", self.repo)["id"] for _ in range(32)]
        pids = [m._get(s).proc.pid for s in sids]
        try:
            t0 = time.monotonic()
            n = m.kill_all("test")
            took = time.monotonic() - t0
            self.assertEqual(n, 32)
            self.assertLess(took, 5.0, "kill_all took %.2fs" % took)
            self.assertTrue(wait_for(lambda: not any(_alive(p) for p in pids), 5.0))
            self.assertTrue(self.audit.verify()["ok"])
        finally:
            for p in pids:
                _reap(p)


PARENT = textwrap.dedent("""
    import os, sys, time
    sys.path.insert(0, sys.argv[1])
    from paneboard import safety, sessions
    safety.RESTRICT_KEY_ACL = False
    root, child = sys.argv[2], sys.argv[3]
    st = sessions.TerminalSettings(workspace_roots=[root], backend="pipe",
                                   generic=[{"id": "stub", "argv": [sys.executable, "-I", "-S", "-u", child]}])
    m = sessions.SessionManager(st, audit=safety.AuditLog(os.path.join(root, "audit.jsonl")), flag=True,
                                backend=sessions.PipeBackend(), kill_switch=safety.KillSwitch(), adapters={})
    sid = m.launch("generic:stub", root)["id"]
    print("CHILD %d" % m._get(sid).proc.pid, flush=True)
    print("PROBLEM %s" % m.problem(), flush=True)
    if len(sys.argv) > 4:
        m.shutdown(timeout=0.5)
        print("DONE", flush=True)
    time.sleep(60)
""")


class ContainmentTests(Base):
    """P1-b: a child that ignores stdin EOF must not survive its server being force-killed."""

    def _run_parent(self, graceful=False):
        script = os.path.join(self.tmp, "parent.py")
        child = os.path.join(self.tmp, "stubborn_child.py")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(PARENT)
        with open(child, "w", encoding="utf-8") as fh:
            fh.write(CHILD)
        args = [sys.executable, "-u", script, HERE, self.root, child] + (["graceful"] if graceful else [])
        p = subprocess.Popen(args, cwd=self.tmp, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        cpid, problem, lines = None, None, []
        end = time.monotonic() + 15
        while time.monotonic() < end:
            ln = p.stdout.readline()
            if not ln:
                break
            lines.append(ln)
            if ln.startswith("CHILD "):
                cpid = int(ln.split()[1])
            if ln.startswith("PROBLEM "):
                problem = ln[8:].strip()
                if not graceful:
                    break
            if ln.startswith("DONE"):
                break
        return p, cpid, problem, lines

    @unittest.skipUnless(IS_WIN, "Windows job object")
    def test_force_killed_server_takes_children_with_it(self):
        p, cpid, problem, lines = self._run_parent()
        try:
            self.assertIsNotNone(cpid, "".join(lines))
            self.assertEqual(problem, "None")
            self.assertTrue(_alive(cpid))
            p.kill()  # TerminateProcess: no atexit, no signal handler, no shutdown()
            p.wait(5)
            t0 = time.monotonic()
            gone = wait_for(lambda: not _alive(cpid), 5.0, 0.05)
            self.assertTrue(gone, "child %d survived its server" % cpid)
            print("\n[job-object] child %d gone %.2fs after TerminateProcess(parent)" % (cpid, time.monotonic() - t0))
        finally:
            if p.poll() is None:
                p.kill()
            p.wait(5)
            p.stdout.close()
            _reap(cpid)

    def test_graceful_shutdown_in_child_server(self):
        p, cpid, problem, lines = self._run_parent(graceful=True)
        try:
            self.assertIsNotNone(cpid, "".join(lines))
            self.assertIn("DONE\n", lines)
            self.assertTrue(wait_for(lambda: not _alive(cpid), 5.0, 0.05))
        finally:
            if p.poll() is None:
                p.kill()
            p.wait(5)
            p.stdout.close()
            _reap(cpid)


if __name__ == "__main__":
    unittest.main()
