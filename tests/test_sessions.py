"""Paneboard session manager tests. Stdlib only, no network, temp dirs, no server, no fixed ports."""
import os
import queue
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from paneboard import safety  # noqa: E402
from paneboard import sessions  # noqa: E402


_ACL = []


def setUpModule():
    # These tests use throwaway audit logs in temp dirs; the per-key icacls.exe spawn (~0.15-0.3 s each on
    # Windows) is covered by test_security_regressions, not needed here. Restored in tearDownModule.
    _ACL.append(safety.RESTRICT_KEY_ACL)
    safety.RESTRICT_KEY_ACL = False


def tearDownModule():
    if _ACL:
        safety.RESTRICT_KEY_ACL = _ACL.pop()


def wait_for(fn, timeout=10.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


class FakeProc:
    def __init__(self, mode="pty"):
        self.mode = mode
        self.q = queue.Queue()
        self.written = []
        self.code = None
        self.pid = 424242
        self.done = threading.Event()
        self.interrupted = 0

    def emit(self, b):
        self.q.put(b)

    def read(self, n=4096):
        b = self.q.get()
        return b or b""

    def write(self, d):
        self.written.append(d)

    def resize(self, cols, rows):
        return True

    def interrupt(self):
        self.interrupted += 1

    def poll(self):
        return self.code

    def wait(self, timeout=None):
        self.done.wait(timeout)
        return self.code

    def _end(self, code):
        if self.code is None:
            self.code = code
            self.done.set()
            self.q.put(b"")

    def terminate(self):
        self._end(-15)

    def kill(self):
        self._end(-9)

    def close(self):
        pass


class FakeBackend:
    def __init__(self, mode="pty"):
        self.mode = mode
        self.spawned = []

    def spawn(self, argv, cwd, env, cols=120, rows=32):
        p = FakeProc(self.mode)
        self.spawned.append({"argv": argv, "cwd": cwd, "env": env, "proc": p})
        return p


class FailingAudit:
    def write(self, *a, **k):
        raise safety.AuditError("disk full")


def fake_adapters():
    exe = sys.executable
    return {
        "shell:fake": sessions.Adapter("shell:fake", "fake shell", "shell", (exe,)),
        "claude": sessions.Adapter("claude", "Claude Code", "agent", (exe,), env_allow=("ANTHROPIC_API_KEY",),
                                   options={"model": "--model"}, prompt_patterns=(r"Allow\?",)),
    }


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="paneboard-sess-")
        self.root = os.path.join(self.tmp, "ws")
        self.repo = os.path.join(self.root, "repo")
        self.outside = os.path.join(self.tmp, "outside")
        os.makedirs(self.repo)
        os.makedirs(self.outside)
        self.audit_path = os.path.join(self.tmp, "audit.jsonl")
        self.audit = safety.AuditLog(self.audit_path)
        self.ks = safety.KillSwitch()
        self.flag = [True]
        self.mgrs = []

    def tearDown(self):
        for m in self.mgrs:
            m.shutdown(timeout=1.0)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def mgr(self, backend=None, **kw):
        kw.setdefault("workspace_roots", [self.root])
        kw.setdefault("kill_grace", 0.5)
        kw.setdefault("idle_after", 0.2)
        settings = sessions.TerminalSettings(**kw)
        m = sessions.SessionManager(settings, audit=self.audit, flag=lambda: self.flag[0],
                                    backend=backend or FakeBackend(), kill_switch=self.ks,
                                    adapters=fake_adapters(), tokens=safety.ConfirmTokens(ttl=60))
        self.mgrs.append(m)
        return m

    def actions(self):
        return [r["action"] for r in self.audit.tail(1000)]


class LaunchRefusalTests(Base):
    def assertCode(self, code, fn, *a):
        with self.assertRaises(sessions.SessionError) as cm:
            fn(*a)
        self.assertEqual(cm.exception.code, code)
        return cm.exception

    def test_flag_off(self):
        m = self.mgr()
        self.flag[0] = False
        e = self.assertCode("disabled", m.launch, "shell:fake", self.repo)
        self.assertEqual(e.status, 404)

    def test_flag_default_reads_env(self):
        self.assertFalse(sessions.terminals_enabled({}))
        self.assertFalse(sessions.terminals_enabled({"PANEBOARD_TERMINALS": "0"}))
        self.assertTrue(sessions.terminals_enabled({"PANEBOARD_TERMINALS": "1"}))
        self.assertTrue(sessions.terminals_enabled({"PANEBOARD_TERMINALS": "On"}))

    def test_cwd_outside(self):
        m = self.mgr()
        self.assertCode("cwd_outside_workspace", m.launch, "shell:fake", self.outside)

    def test_dotdot_escape(self):
        m = self.mgr()
        self.assertCode("cwd_outside_workspace", m.launch, "shell:fake", os.path.join(self.repo, "..", "..", "outside"))

    def test_prefix_sibling_is_not_inside(self):
        sib = self.root + "-evil"
        os.makedirs(sib)
        m = self.mgr()
        self.assertCode("cwd_outside_workspace", m.launch, "shell:fake", sib)

    def test_symlink_escape(self):
        link = os.path.join(self.repo, "link")
        try:
            os.symlink(self.outside, link, target_is_directory=True)
        except (OSError, NotImplementedError, AttributeError):
            self.skipTest("symlinks not available here")
        m = self.mgr()
        self.assertCode("cwd_outside_workspace", m.launch, "shell:fake", link)

    def test_bad_paths(self):
        m = self.mgr()
        for bad in ("\\\\server\\share\\repo", "//server/share", "relative/dir", "", None, "x\x00y",
                    os.path.join(self.repo, "missing")):
            with self.subTest(bad=bad):
                with self.assertRaises(sessions.SessionError) as cm:
                    m.launch("shell:fake", bad)
                self.assertIn(cm.exception.code, ("bad_cwd", "cwd_outside_workspace"))

    def test_unknown_adapter_and_app_tiles(self):
        m = self.mgr()
        self.assertCode("unknown_adapter", m.launch, "rm", self.repo)
        self.assertCode("unknown_adapter", m.launch, None, self.repo)
        self.assertCode("app_tile", m.launch, "grok", self.repo)
        self.assertCode("app_tile", m.launch, "muse", self.repo)
        tiles = {t["id"]: t for t in sessions.app_tiles()}
        self.assertEqual(set(tiles), {"grok", "muse"})
        for t in tiles.values():
            self.assertFalse(t["managed"])
            self.assertEqual(t["kind"], "app")
        self.assertNotIn("grok", sessions.builtin_adapters())

    def test_bad_options(self):
        m = self.mgr()
        self.assertCode("bad_option", m.launch, "claude", self.repo, {"evil": "x"})
        self.assertCode("bad_option", m.launch, "claude", self.repo, {"model": "a; rm -rf /"})
        self.assertCode("bad_option", m.launch, "claude", self.repo, {"model": "--dangerously-skip-permissions"})
        info = m.launch("claude", self.repo, {"model": "sonnet"})
        self.assertEqual(m.backend.spawned[-1]["argv"][-2:], ["--model", "sonnet"])
        self.assertEqual(info["status"], "running")

    def test_capacity(self):
        m = self.mgr(max_sessions=2)
        m.launch("shell:fake", self.repo)
        m.launch("shell:fake", self.repo)
        self.assertCode("capacity", m.launch, "shell:fake", self.repo)

    def test_audit_failure_refuses_launch(self):
        m = self.mgr()
        m.audit = FailingAudit()
        self.assertCode("audit_failed", m.launch, "shell:fake", self.repo)
        self.assertEqual(m.backend.spawned, [])

    def test_kill_switch_refuses_launch(self):
        m = self.mgr()
        self.ks.trip("test")
        e = self.assertCode("kill_switch", m.launch, "shell:fake", self.repo)
        self.assertEqual(e.status, 423)
        self.ks.reset()
        m.launch("shell:fake", self.repo)

    def test_argv_is_list_and_generic_from_config(self):
        m = self.mgr(generic=[{"id": "py", "argv": [sys.executable, "-V"]}, {"id": "BAD ID", "argv": "x"}])
        self.assertIn("generic:py", m.adapters)
        self.assertNotIn("generic:BAD ID", m.adapters)
        m.launch("generic:py", self.repo)
        argv = m.backend.spawned[-1]["argv"]
        self.assertIsInstance(argv, list)
        self.assertEqual(argv[1:], ["-V"])

    def test_detect_uses_which_only(self):
        a = sessions.Adapter("x", "x", "tool", ("definitely-not-a-real-binary-xyz",))
        d = a.detect()
        self.assertFalse(d["installed"])
        with self.assertRaises(sessions.SessionError):
            a.argv(self.repo)
        for ad in sessions.builtin_adapters().values():
            self.assertIn("installed", ad.detect())


class EnvTests(Base):
    def test_env_allowlist(self):
        os.environ["PANEBOARD_TEST_SECRET"] = "do-not-leak-123"
        os.environ["ANTHROPIC_API_KEY"] = os.environ.get("ANTHROPIC_API_KEY", "fake-key-for-test")
        try:
            m = self.mgr()
            m.launch("shell:fake", self.repo)
            env = m.backend.spawned[-1]["env"]
            self.assertNotIn("PANEBOARD_TEST_SECRET", env)
            self.assertNotIn("ANTHROPIC_API_KEY", env)  # shells do not get agent keys
            self.assertIn("PATH", {k.upper() for k in env})
            m.launch("claude", self.repo)
            env = m.backend.spawned[-1]["env"]
            self.assertIn("ANTHROPIC_API_KEY", env)
            self.assertNotIn("PANEBOARD_TEST_SECRET", env)
        finally:
            os.environ.pop("PANEBOARD_TEST_SECRET", None)

    def test_build_env_extra_keys(self):
        env = sessions.build_env(("A_KEY",), ("B_KEY",), source={"A_KEY": "1", "B_KEY": "2", "C_KEY": "3", "PATH": "p"})
        self.assertEqual((env.get("A_KEY"), env.get("B_KEY"), env.get("C_KEY")), ("1", "2", None))
        self.assertEqual(env["TERM"], "xterm-256color")


class SendTests(Base):
    def setUp(self):
        Base.setUp(self)
        self.m = self.mgr(send_rate=50)
        self.sid = self.m.launch("shell:fake", self.repo)["id"]
        self.proc = self.m.backend.spawned[-1]["proc"]

    def test_ok_send_writes_and_audits(self):
        r = self.m.send(self.sid, "git status")
        self.assertEqual(r, {"ok": True, "sent": True, "level": "ok", "severity": "none"})
        self.assertEqual(self.proc.written, ["git status\r"])
        self.assertEqual(self.actions()[-1], "send")

    def test_confirm_flow_single_use(self):
        r = self.m.send(self.sid, "git push origin main")
        self.assertTrue(r["needs_confirm"])
        self.assertEqual(self.proc.written, [])
        tok = r["token"]
        with self.assertRaises(sessions.SessionError) as cm:
            self.m.send(self.sid, "git push --force origin main", confirm_token=tok)  # different text
        self.assertEqual(cm.exception.code, "bad_token")
        r = self.m.send(self.sid, "git push origin main")
        ok = self.m.send(self.sid, "git push origin main", confirm_token=r["token"])
        self.assertTrue(ok["sent"])
        self.assertEqual(self.proc.written, ["git push origin main\r"])
        with self.assertRaises(sessions.SessionError):
            self.m.send(self.sid, "git push origin main", confirm_token=r["token"])
        self.assertIn("confirm", self.actions())

    def test_token_bound_to_session(self):
        other = self.m.launch("shell:fake", self.repo)["id"]
        tok = self.m.send(self.sid, "git push")["token"]
        with self.assertRaises(sessions.SessionError):
            self.m.send(other, "git push", confirm_token=tok)

    def test_deny(self):
        tok = self.m.send(self.sid, "git push")["token"]
        self.m.deny(self.sid, tok)
        self.assertEqual(self.actions()[-1], "deny")
        with self.assertRaises(sessions.SessionError):
            self.m.send(self.sid, "git push", confirm_token=tok)

    def test_block(self):
        r = self.m.send(self.sid, "rm -rf /")
        self.assertEqual((r["ok"], r["error"]), (False, "blocked"))
        self.assertEqual(self.proc.written, [])
        self.assertEqual(self.actions()[-1], "blocked")

    def test_kill_switch_blocks_send_until_reset(self):
        self.ks.trip("test")
        self.assertIsNotNone(self.proc.poll())  # listener killed the session
        with self.assertRaises(sessions.SessionError) as cm:
            self.m.send(self.sid, "ls")
        self.assertEqual(cm.exception.code, "kill_switch")
        with self.assertRaises(sessions.SessionError):
            self.m.send_key(self.sid, "ctrl-c")
        self.assertIn("killsw", self.actions())
        self.ks.reset()
        sid = self.m.launch("shell:fake", self.repo)["id"]
        self.assertTrue(self.m.send(sid, "ls")["sent"])

    def test_flag_off_blocks_send(self):
        self.flag[0] = False
        with self.assertRaises(sessions.SessionError) as cm:
            self.m.send(self.sid, "ls")
        self.assertEqual(cm.exception.code, "disabled")

    def test_audit_failure_refuses_send(self):
        self.m.audit = FailingAudit()
        with self.assertRaises(sessions.SessionError) as cm:
            self.m.send(self.sid, "ls")
        self.assertEqual(cm.exception.code, "audit_failed")
        self.assertEqual(self.proc.written, [])

    def test_control_chars_and_size(self):
        for bad in ("ls\x03", "\x1b[200~rm -rf /\x1b[201~", "a\x00b", 5, "x" * (sessions.MAX_SEND_CHARS + 1)):
            with self.assertRaises(sessions.SessionError):
                self.m.send(self.sid, bad)
        self.assertEqual(self.proc.written, [])

    def test_send_key_allowlist(self):
        self.m.send_key(self.sid, "ctrl-c")
        self.m.send_key(self.sid, "up")
        self.assertEqual(self.proc.written, ["\x03", "\x1b[A"])
        with self.assertRaises(sessions.SessionError):
            self.m.send_key(self.sid, "ctrl-z")

    def test_rate_limit(self):
        m = self.mgr(send_rate=3)
        sid = m.launch("shell:fake", self.repo)["id"]
        for _ in range(3):
            m.send(sid, "ls")
        with self.assertRaises(sessions.SessionError) as cm:
            m.send(sid, "ls")
        self.assertEqual(cm.exception.code, "rate_limited")

    def test_unknown_session(self):
        with self.assertRaises(sessions.SessionError) as cm:
            self.m.send("nope-1", "ls")
        self.assertEqual(cm.exception.status, 404)

    def test_exited_session_refuses_send(self):
        self.m.kill(self.sid)
        with self.assertRaises(sessions.SessionError) as cm:
            self.m.send(self.sid, "ls")
        self.assertEqual(cm.exception.code, "not_running")
        self.assertEqual(self.m.info(self.sid)["status"], "exited")


class BufferTests(Base):
    def setUp(self):
        Base.setUp(self)
        self.m = self.mgr(buffer_bytes=4096)
        self.sid = self.m.launch("shell:fake", self.repo)["id"]
        self.proc = self.m.backend.spawned[-1]["proc"]

    def test_seq_semantics_and_truncation(self):
        for i in range(10):
            self.proc.emit((("line%02d " % i) + "x" * 990 + "\n").encode())
        wait_for(lambda: self.m.info(self.sid)["next_seq"] >= 10)
        r = self.m.read(self.sid, 0)
        seqs = [c["seq"] for c in r["chunks"]]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(seqs[-1], 10)
        self.assertTrue(r["truncated"])
        self.assertLess(len(seqs), 10)
        self.assertEqual(r["next_seq"], 10)
        r2 = self.m.read(self.sid, r["next_seq"])
        self.assertEqual((r2["chunks"], r2["next_seq"], r2["truncated"]), ([], 10, False))
        self.proc.emit(b"tail\n")
        r3 = wait_for(lambda: self.m.read(self.sid, 10)["chunks"])
        self.assertEqual(r3[0]["seq"], 11)
        self.assertEqual(self.m.read(self.sid, 999)["next_seq"], 11)  # client ahead of server: clamp

    def test_partial_line_flushes_after_hold(self):
        self.proc.emit(b"$ ")
        got = wait_for(lambda: "".join(c["data"] for c in self.m.read(self.sid, 0)["chunks"]), timeout=3)
        self.assertEqual(got, "$ ")

    def test_output_redacted_even_when_split(self):
        key = "ghp_" + "K" * 30
        self.proc.emit(("token: " + key[:10]).encode())
        self.proc.emit((key[10:] + "\n").encode())
        out = wait_for(lambda: "".join(c["data"] for c in self.m.read(self.sid, 0)["chunks"]))
        self.assertNotIn(key, out)
        self.assertIn("[REDACTED]", out)

    def test_osc52_stripped(self):
        self.proc.emit(b"a\x1b]52;c;ZXZpbA==\x07b\n")
        out = wait_for(lambda: "".join(c["data"] for c in self.m.read(self.sid, 0)["chunks"]))
        self.assertEqual(out, "ab\n")

    def test_utf8_split_across_reads(self):
        b = "caf\u00e9\n".encode("utf-8")
        self.proc.emit(b[:4])
        self.proc.emit(b[4:])
        out = wait_for(lambda: "".join(c["data"] for c in self.m.read(self.sid, 0)["chunks"]))
        self.assertEqual(out, "caf\u00e9\n")


class StatusTests(Base):
    def test_running_idle_waiting_exited(self):
        m = self.mgr()
        sid = m.launch("claude", self.repo)["id"]
        proc = m.backend.spawned[-1]["proc"]
        proc.emit(b"working\n")
        wait_for(lambda: m.info(sid)["next_seq"] >= 1)
        self.assertEqual(m.info(sid)["status"], "running")
        self.assertEqual(wait_for(lambda: m.info(sid)["status"] == "idle" and "idle", timeout=3), "idle")
        proc.emit(b"Allow? (y/n) ")
        self.assertEqual(wait_for(lambda: m.info(sid)["status"] == "waiting" and "waiting", timeout=3), "waiting")
        proc._end(0)
        self.assertEqual(wait_for(lambda: m.info(sid)["status"] == "exited" and "exited", timeout=3), "exited")
        self.assertEqual(m.info(sid)["exit_code"], 0)
        self.assertIn("exit", self.actions())

    def test_exit_row_is_written_before_status_shows_exited(self):
        # Ordering contract: a slow audit write must delay "exited", never the other way round.
        real = self.audit.write

        def slow(action, **k):
            if action == "exit":
                time.sleep(0.3)
            return real(action, **k)
        self.audit.write = slow
        m = self.mgr()
        sid = m.launch("shell:fake", self.repo)["id"]
        m.backend.spawned[-1]["proc"]._end(3)
        seen = wait_for(lambda: m.info(sid)["status"] == "exited" and self.actions(), timeout=5)
        self.assertEqual(seen[-1], "exit")
        self.assertEqual(self.audit.tail(1)[0]["exit_code"], 3)

    def test_deny_drops_token_before_writing_its_row(self):
        m = self.mgr()
        sid = m.launch("shell:fake", self.repo)["id"]
        tok = m.tokens.issue(sid, "x")
        real = self.audit.write
        state = {}

        def spy(action, **k):
            if action == "deny":
                state["token_live_at_audit"] = tok in m.tokens._tokens
            return real(action, **k)
        self.audit.write = spy
        m.deny(sid, tok)
        self.assertFalse(state["token_live_at_audit"])  # V8: the token is invalid before the row is attempted
        self.assertFalse(m.tokens.redeem(tok, sid, "x"))
        self.assertEqual(self.actions()[-1], "deny")

    def test_resize_and_list(self):
        m = self.mgr()
        sid = m.launch("shell:fake", self.repo, {"cols": 100, "rows": 30})["id"]
        self.assertEqual(m.resize(sid, 9999, 1), {"ok": True, "cols": 500, "rows": 5, "applied": True})
        ids = [s["id"] for s in m.list()]
        self.assertEqual(ids, [sid])
        self.assertTrue(sessions.SESSION_ID_RE.match(sid))

    def test_bad_prompt_pattern_is_reported(self):
        m = self.mgr(prompt_patterns={"claude": ["(unclosed"]})
        self.assertTrue(any("prompt pattern" in p for p in m.settings.problems))


class KeyAuditAndJobTests(Base):
    def test_key_write_failure_audited_not_delivered(self):
        m = self.mgr()
        sid = m.launch("shell:fake", self.repo)["id"]
        proc = m.backend.spawned[-1]["proc"]

        def boom(d):
            raise OSError("closed")
        proc.write = boom
        with self.assertRaises(sessions.SessionError) as cm:
            m.send_key(sid, "enter")
        self.assertEqual((cm.exception.code, cm.exception.status), ("write_failed", 409))
        rows = [r for r in self.audit.tail(1000) if r["action"] == "key"]
        self.assertEqual(len(rows), 1)
        self.assertIs(rows[0]["delivered"], False)
        self.assertEqual(rows[0]["reason"], "write_failed")

    def test_key_success_row_delivered_true(self):
        m = self.mgr()
        sid = m.launch("shell:fake", self.repo)["id"]
        m.send_key(sid, "enter")
        rows = [r for r in self.audit.tail(1000) if r["action"] == "key"]
        self.assertEqual([r["delivered"] for r in rows], [True])

    def test_session_id_nonce_is_six_chars(self):
        self.assertEqual(len(sessions.BOOT_NONCE), 6)
        self.assertTrue(sessions.SESSION_ID_RE.match("claude-%s-12" % sessions.BOOT_NONCE))

    def test_job_handle_released_only_after_exit_and_per_session(self):
        closed = []
        orig = sessions._job_close
        sessions._job_close = lambda j: closed.append(j) or True
        try:
            def mk(job, code):
                o = sessions._PipeProc.__new__(sessions._PipeProc)
                o.job = job
                o.p = type("P", (), {"stdin": None, "stdout": None, "poll": lambda self: code})()
                o.pid = 1
                return o
            running, done, other = mk(111, None), mk(222, 0), mk(333, None)
            running.close()
            self.assertEqual(closed, [])          # still running: job kept
            done.close()
            done.close()                          # idempotent
            self.assertEqual(closed, [222])       # only that session's job
            self.assertEqual((running.job, other.job), (111, 333))
        finally:
            sessions._job_close = orig


class BackendSelectionTests(unittest.TestCase):
    def test_pipe_fallback_without_pywinpty(self):
        if sessions.IS_WINDOWS and sessions._winpty() is None:
            self.assertFalse(sessions.pty_available())
            self.assertIsInstance(sessions.default_backend(), sessions.PipeBackend)
            with self.assertRaises(sessions.SessionError) as cm:
                sessions.PtyBackend().spawn([sys.executable], os.getcwd(), {})
            self.assertEqual(cm.exception.code, "pty_unavailable")
        self.assertIsInstance(sessions.default_backend("pipe"), sessions.PipeBackend)


CHILD = r'''
import os, sys
print("ready", flush=True)
for line in sys.stdin:
    line = line.strip()
    if line == "env":
        print("LEAK:%s" % os.environ.get("PANEBOARD_TEST_SECRET"), flush=True)
    elif line == "key":
        print("KEY=" + "ghp_" + "Q" * 30, flush=True)
    elif line == "quit":
        break
    else:
        print("echo:" + line, flush=True)
'''


class RealPipeTests(Base):
    def _out(self, m, sid):
        return "".join(c["data"] for c in m.read(sid, 0)["chunks"])

    def _mgr(self, script, mode="heuristic"):
        path = os.path.join(self.repo, "child.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(script)
        g = {"id": "child", "argv": [sys.executable, "-u", path]}
        if mode:
            g["classifyMode"] = mode  # the child is a line-echo test program, not a shell
        m = self.mgr(backend=sessions.PipeBackend(), generic=[g])
        m.adapters.pop("shell:fake")
        return m

    def test_roundtrip_env_and_redaction(self):
        os.environ["PANEBOARD_TEST_SECRET"] = "pipe-secret-456"
        try:
            m = self._mgr(CHILD)
            info = m.launch("generic:child", self.repo)
            sid = info["id"]
            self.assertEqual(info["mode"], "pipe")
            self.assertTrue(wait_for(lambda: "ready" in self._out(m, sid)), self._out(m, sid))
            m.send(sid, "hello")
            self.assertTrue(wait_for(lambda: "echo:hello" in self._out(m, sid)))
            m.send(sid, "env")
            self.assertTrue(wait_for(lambda: "LEAK:" in self._out(m, sid)))
            self.assertIn("LEAK:None", self._out(m, sid))
            self.assertNotIn("pipe-secret-456", self._out(m, sid))
            m.send(sid, "key")
            self.assertTrue(wait_for(lambda: "KEY=" in self._out(m, sid)))
            self.assertNotIn("ghp_" + "Q" * 30, self._out(m, sid))
            m.send(sid, "quit")
            self.assertTrue(wait_for(lambda: m.info(sid)["status"] == "exited"))
            self.assertEqual(m.info(sid)["exit_code"], 0)
        finally:
            os.environ.pop("PANEBOARD_TEST_SECRET", None)
        with open(self.audit_path, encoding="utf-8") as fh:
            raw = fh.read()
        self.assertNotIn("pipe-secret-456", raw)

    def test_kill_cleans_process_and_threads(self):
        m = self._mgr("import time\nprint('up', flush=True)\ntime.sleep(60)\n")
        sid = m.launch("generic:child", self.repo)["id"]
        self.assertTrue(wait_for(lambda: "up" in self._out(m, sid)))
        s = m._sessions[sid]
        t0 = time.monotonic()
        m.kill(sid)
        self.assertLess(time.monotonic() - t0, 8)
        self.assertIsNotNone(s.proc.poll())
        self.assertFalse(s.reader.is_alive())
        self.assertEqual(m.info(sid)["status"], "exited")

    def test_shutdown_kills_all(self):
        m = self._mgr("import time\nprint('up', flush=True)\ntime.sleep(60)\n")
        sids = [m.launch("generic:child", self.repo)["id"] for _ in range(2)]
        for sid in sids:
            self.assertTrue(wait_for(lambda: "up" in self._out(m, sid)))
        procs = [m._sessions[s] for s in sids]
        m.shutdown(timeout=1.0)
        for s in procs:
            self.assertIsNotNone(s.proc.poll())
            self.assertFalse(s.reader.is_alive())
        with self.assertRaises(sessions.SessionError):
            m.launch("generic:child", self.repo)

    def test_ctrl_c_in_pipe_mode(self):
        if sessions.IS_WINDOWS and not sessions._has_console():
            self.skipTest("Windows pipe mode without a console cannot deliver CTRL_BREAK (documented gap)")
        m = self._mgr("import time\nprint('up', flush=True)\ntry:\n    time.sleep(30)\nexcept KeyboardInterrupt:\n"
                      "    print('interrupted', flush=True)\n")
        sid = m.launch("generic:child", self.repo)["id"]
        self.assertTrue(wait_for(lambda: "up" in self._out(m, sid)))
        m.send_key(sid, "ctrl-c")
        ok = wait_for(lambda: m.info(sid)["status"] == "exited", timeout=10)
        self.assertTrue(ok)  # exits via KeyboardInterrupt (POSIX) or CTRL_BREAK (Windows)


@unittest.skipUnless(os.name == "posix", "POSIX pty only")
class RealPosixPtyTests(Base):
    def test_pty_roundtrip(self):
        code = ("import sys\nprint('tty=%s' % sys.stdin.isatty(), flush=True)\n"
                "for line in sys.stdin:\n"
                "    s = line.strip()\n"
                "    if s == 'quit': break\n"
                "    print('echo:' + s, flush=True)\n")
        m = self.mgr(backend=sessions.PtyBackend(), generic=[{"id": "py", "classifyMode": "heuristic",
                                                              "argv": [sys.executable, "-u", "-c", code]}])
        sid = m.launch("generic:py", self.repo)["id"]
        out = lambda: "".join(c["data"] for c in m.read(sid, 0)["chunks"])  # noqa: E731
        self.assertTrue(wait_for(lambda: "tty=True" in out()), out())
        r = m.send(sid, "hi")
        self.assertTrue(r.get("sent"), r)
        self.assertTrue(wait_for(lambda: "echo:hi" in out()), out())
        m.send(sid, "quit")
        self.assertTrue(wait_for(lambda: m.info(sid)["status"] == "exited"))


class AgyAdapterTests(Base):
    """Built-in agy adapter: argv, env allowlist, classifier mode, waiting patterns (from real agy 1.5.23 output)."""

    def setUp(self):
        Base.setUp(self)
        self.ad = sessions.builtin_adapters()["agy"]
        self.ad._which = lambda: "/opt/bin/agy"  # no real binary needed: argv building only

    def test_argv_is_bare_binary_plus_model_only(self):
        self.assertEqual(self.ad.argv(self.repo), ["/opt/bin/agy"])
        self.assertEqual(self.ad.argv(self.repo, {"model": "gemini-x"}), ["/opt/bin/agy", "--model", "gemini-x"])
        for k, v in (("mode", "auto"), ("dangerously-skip-permissions", "1"), ("sandbox", "1"), ("settings", "x"),
                     ("project", "p")):
            with self.assertRaises(sessions.SessionError) as cm:
                self.ad.argv(self.repo, {k: v})
            self.assertEqual(cm.exception.code, "bad_option")
        for v in ("--dangerously-skip-permissions", "a b", "x;y", "m\n"):
            with self.assertRaises(sessions.SessionError):
                self.ad.argv(self.repo, {"model": v})

    def test_agent_kind_heuristic_mode_and_safety_parity(self):
        self.assertEqual(self.ad.kind, "agent")
        self.assertEqual(self.ad.classify_mode, "heuristic")
        self.assertEqual(safety.default_mode("agy"), "heuristic")
        self.assertEqual(self.ad.detect()["id"], "agy")

    def test_env_allowlist(self):
        want = {"GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GEMINI_BASE_URL", "GOOGLE_APPLICATION_CREDENTIALS",
                "GOOGLE_CLOUD_PROJECT", "AGY_ADC_AUTH", "AGY_ACCOUNT"}
        self.assertEqual(set(self.ad.env_allow), want)
        src = {"PATH": "/bin", "GEMINI_API_KEY": "k", "AGY_ACCOUNT": "a", "ANTHROPIC_API_KEY": "no",
               "OPENAI_API_KEY": "no", "AWS_SECRET_ACCESS_KEY": "no", "GITHUB_TOKEN": "no"}
        env = sessions.build_env(self.ad.env_allow, source=src)
        self.assertEqual(env.get("GEMINI_API_KEY"), "k")
        self.assertEqual(env.get("AGY_ACCOUNT"), "a")
        for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN"):
            self.assertNotIn(k, env)

    def _waits(self, pats, text):
        tail = sessions._tail_text(text)
        return any(re.search(p, tail) for p in pats)

    def test_agy_prompt_patterns_on_real_shapes(self):
        # Shapes copied from a real ConPTY capture: blanks between words are written as ESC[<col>G.
        trust = ("\x1b[2GDo\x1b[5Gyou\x1b[9Gtrust\x1b[15Gthe\x1b[19Gcontents\x1b[28Gof\x1b[31Gthis\x1b[36Gproject?\r\n"
                 "\x1b[2G> Yes, I trust this folder\r\n\x1b[2G\u2191/\u2193\x1b[6GNavigate\x1b[15G\u00b7\x1b[17Genter\x1b[23GConfirm")
        self.assertTrue(self._waits(sessions.AGY_PROMPTS, trust))
        help_view = "Keyboard:\x1b[11G\u2191/\u2193 Navigate\x1b[25G\u2190/\u2192 Switch View\x1b[44Gesc Close\r\n"
        self.assertFalse(self._waits(sessions.AGY_PROMPTS, help_view))
        idle = "\x1b[2G?\x1b[4Gfor\x1b[8Gshortcuts\x1b[94Gauto\x1b[99G\u00b7\x1b[101GGemini\r\n"
        self.assertFalse(self._waits(sessions.AGY_PROMPTS, idle))

    def test_claude_select_footer_waits(self):
        footer = "\x1b[2GEnter\x1b[8Gto\x1b[11Gconfirm\x1b[19G\u00b7\x1b[21GEsc\x1b[25Gto\x1b[28Gcancel\r\n"
        self.assertTrue(self._waits(sessions.CLAUDE_PROMPTS, footer))
        self.assertFalse(self._waits(sessions.CLAUDE_PROMPTS, "\x1b[3GEsc\x1b[7Gto\x1b[10Gcancel\r\n"))

    def test_tail_text_maps_moves_and_strips_rest(self):
        self.assertEqual(sessions._tail_text("a\x1b[5Gb\x1b[2Cc\x1b[1Bd\x1b[3;4He\x1b[31mf\x1b[0m"), "a b c\nd\nef")

    def test_status_waiting_through_manager(self):
        ads = fake_adapters()
        ads["agy"] = sessions.Adapter("agy", "agy", "agent", (sys.executable,), prompt_patterns=sessions.AGY_PROMPTS)
        settings = sessions.TerminalSettings(workspace_roots=[self.root], kill_grace=0.5, idle_after=0.2)
        m = sessions.SessionManager(settings, audit=self.audit, flag=lambda: True, backend=FakeBackend(),
                                    kill_switch=self.ks, adapters=ads, tokens=safety.ConfirmTokens(ttl=60))
        self.mgrs.append(m)
        sid = m.launch("agy", self.repo)["id"]
        proc = m.backend.spawned[-1]["proc"]
        proc.emit("\x1b[2G\u2191/\u2193\x1b[6GNavigate\x1b[15G\u00b7\x1b[17Genter\x1b[23GConfirm".encode("utf-8"))
        self.assertEqual(wait_for(lambda: m.info(sid)["status"] == "waiting" and "waiting", timeout=3), "waiting")
        # slash commands are plain ok sends for agents (no confirm), and go out with CR in pty mode
        self.assertEqual(m.send(sid, "/help")["level"], "ok")
        self.assertEqual(proc.written[-1], "/help\r")
        # stored output is unchanged (the move-to-space mapping is for the waiting tail only)
        self.assertIn("\x1b[6GNavigate", "".join(c["data"] for c in m.read(sid, 0)["chunks"]))


@unittest.skipUnless(os.name == "nt" and sessions._winpty() is not None, "Windows + optional pywinpty only")
class RealWinPtyTests(Base):
    def test_winpty_roundtrip_resize_kill(self):
        cmd = os.path.join(os.environ.get("SYSTEMROOT", "C:\\Windows"), "System32", "cmd.exe")
        m = self.mgr(backend=sessions.PtyBackend(), generic=[{"id": "cmd", "argv": [cmd]}])
        sid = m.launch("generic:cmd", self.repo, {"cols": 100, "rows": 30})["id"]
        self.assertEqual(m.info(sid)["mode"], "pty")
        out = lambda: "".join(c["data"] for c in m.read(sid, 0)["chunks"])  # noqa: E731
        self.assertTrue(wait_for(lambda: ">" in out(), timeout=15))
        r = m.send(sid, "echo pty-ok-%d" % 7)
        if r.get("needs_confirm"):
            r = m.send(sid, "echo pty-ok-%d" % 7, confirm_token=r["token"])
        self.assertTrue(r.get("sent"))
        self.assertTrue(wait_for(lambda: "pty-ok-7\r\n" in out() or "pty-ok-7\n" in out(), timeout=15))
        self.assertTrue(m.resize(sid, 90, 25)["applied"])
        s = m._get(sid)
        self.assertTrue(s.proc.job)  # contained in a kill-on-close Job Object
        m.kill(sid)
        self.assertEqual(wait_for(lambda: m.info(sid)["status"] == "exited" and "exited", timeout=10), "exited")


class SourceHygieneTests(unittest.TestCase):
    FILES = ("sessions.py", "safety.py")

    def _src(self, name):
        with open(os.path.join(HERE, name if name.startswith("tests/") else os.path.join("paneboard", name)), encoding="utf-8") as fh:
            return fh.read()

    def test_no_shell_true_or_os_system(self):
        for f in self.FILES:
            src = re.sub(r"\s+", "", self._src(f))
            self.assertNotIn("shell" + "=True", src, f)
            self.assertNotIn("os." + "system(", src, f)
            self.assertNotIn("os." + "popen(", src, f)

    def test_no_personal_strings(self):
        bad = ["ime" + "rzn", "sat" + "ta", "pra" + "veen", "C:/" + "Repo", "C:\\\\" + "Users\\\\"]
        for f in self.FILES + ("tests/test_sessions.py", "tests/test_safety.py"):
            src = self._src(f).lower()
            for b in bad:
                self.assertNotIn(b.lower(), src, "%s contains a personal string" % f)

    def test_ascii_source(self):
        for f in self.FILES:
            self._src(f).encode("ascii")

class V7SessionLifecycleTests(Base):
    """V7a P2-5..P3-9: every started process gets exactly one exit row before it is observable as exited."""

    def exits(self, sid):
        return [r for r in self.audit.tail(5000) if r["action"] == "exit" and r["session"] == sid]

    def test_cancelled_launch_gets_exactly_one_exit_row(self):
        m = self.mgr()
        seen = {}

        def trip(sid):
            seen["sid"] = sid
            self.ks.trip("test")
        m._before_store = trip
        with self.assertRaises(sessions.SessionError):
            m.launch("shell:fake", self.repo)
        sid = seen["sid"]
        rows = [i for i in m.list() if i["id"] == sid]
        self.assertTrue(rows and rows[0]["status"] == "exited", rows)
        self.assertEqual(len(self.exits(sid)), 1)

    def test_forget_waits_for_the_exit_row(self):
        m = self.mgr()
        for _ in range(40 if os.environ.get("PANEBOARD_SLOW_TESTS") == "1" else 8):
            sid = m.launch("shell:fake", self.repo)["id"]
            orig = m._record_exit

            def slow(s, code, reason=None, orig=orig):
                time.sleep(0.02)  # widen the window between process end and the exit row
                orig(s, code, reason)
            m._record_exit = slow
            m._get(sid).proc._end(0)
            try:
                m.forget(sid)
            except sessions.SessionError as e:
                self.assertEqual(e.code, "not_exited")
                wait_for(lambda: m._get(sid).exit_code is not None, step=0.005)
                m.forget(sid)
            m._record_exit = orig
            self.assertEqual(len(self.exits(sid)), 1, sid)

    def test_list_tolerates_concurrent_forget(self):
        # Default: a few batches of exited sessions are forgotten one by one while a lister thread hammers
        # list() (yielding between calls so it does not starve the forgetters). PANEBOARD_SLOW_TESTS=1 runs the
        # original 60 sequential launch/kill/forget rounds.
        slow = os.environ.get("PANEBOARD_SLOW_TESTS") == "1"
        m = self.mgr(max_sessions=64)
        stop, errors, calls = threading.Event(), [], [0]

        real_info = m._info

        def slow_info(s):
            time.sleep(0.0005)  # widen the window in which list() is mid-iteration while forget() runs
            return real_info(s)
        m._info = slow_info

        def lister():
            while not stop.is_set():
                try:
                    m.list()
                    calls[0] += 1
                except Exception as e:  # noqa: BLE001
                    errors.append(e)
                time.sleep(0.0002)
        t = threading.Thread(target=lister)
        t.start()
        try:
            if slow:
                for _ in range(60):
                    sid = m.launch("shell:fake", self.repo)["id"]
                    m.kill(sid)
                    wait_for(lambda: m._get(sid).exit_code is not None, step=0.005)
                    m.forget(sid)
            else:
                for _ in range(3):
                    sids = [m.launch("shell:fake", self.repo)["id"] for _ in range(8)]
                    for sid in sids:
                        m.kill(sid)
                    for sid in sids:
                        wait_for(lambda: m._get(sid).exit_code is not None, step=0.005)
                    for sid in reversed(sids):  # newest first: the entries a listing has not reached yet vanish
                        m.forget(sid)
                        time.sleep(0.001)  # let the lister observe the registry mid-forget
        finally:
            stop.set()
            t.join(5)
        self.assertEqual(errors, [])
        self.assertGreater(calls[0], 0)

    def test_deny_fails_closed_when_audit_fails(self):
        m = self.mgr()
        sid = m.launch("shell:fake", self.repo)["id"]
        tok = m.tokens.issue(sid, "rm -rf x\n<enter>")
        m.audit = FailingAudit()
        with self.assertRaises(sessions.SessionError) as cm:
            m.deny(sid, tok)
        self.assertEqual(cm.exception.code, "audit_failed")
        self.assertFalse(m.tokens.redeem(tok, sid, "rm -rf x\n<enter>"))  # V8: a cancel always invalidates it
        m.audit = self.audit

    def test_kill_switch_with_32_sessions_is_fast(self):
        class SlowProc(FakeProc):
            def terminate(self):
                threading.Timer(0.3, self._end, args=(-15,)).start()  # a process that takes a while to die

        class SlowBackend(FakeBackend):
            def spawn(self, argv, cwd, env, cols=120, rows=32):
                p = SlowProc(self.mode)
                self.spawned.append({"proc": p})
                return p
        b = SlowBackend()
        m = self.mgr(backend=b, max_sessions=40, kill_grace=2.0)
        for _ in range(32):
            m.launch("shell:fake", self.repo)
        t0 = time.monotonic()
        self.ks.trip("test")
        took = time.monotonic() - t0
        self.assertLess(took, 5.0)
        self.assertTrue(all(x["proc"].code is not None for x in b.spawned))
        wait_for(lambda: all(i["status"] == "exited" for i in m.list()))
        for i in m.list():
            self.assertEqual(len(self.exits(i["id"])), 1, i["id"])



# --------------------------------------------------------------------------------------------
# W11b: streamed redaction regressions (verifier V7b red2.py / typed.py / esc.py)
# --------------------------------------------------------------------------------------------
_A = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"


def _rnd(n, seed):
    import random
    r = random.Random(seed)
    return "".join(r.choice(_A) for _ in range(n))


_SECRETS = {  # name: (text, shown lead that is not secret)
    "ghp": ("ghp_" + _rnd(36, 1), None),
    "github_pat": ("github_pat_" + _rnd(22, 2) + "_" + _rnd(40, 3), None),
    "AKIA": ("AKIA" + "QWERTYUPASDFGHJK", None),
    "sk-ant": ("sk-ant-api03-" + _rnd(40, 4), None),
    "JWT": ("eyJ" + _rnd(20, 5) + "." + _rnd(30, 6) + "." + _rnd(30, 7), None),
    "xox": ("xoxb-" + _rnd(12, 8) + "-" + _rnd(24, 9), None),
    "glpat": ("glpat-" + _rnd(20, 10), None),
    "npm": ("npm_" + _rnd(36, 11), None),
    "pypi": ("pypi-" + _rnd(60, 12), None),
    "bearer": ("Bearer " + _rnd(32, 13), "Bearer "),
    "password=": ("password=" + _rnd(16, 14), "password="),
    "PASSWORD:": ("DB_PASSWORD: " + _rnd(16, 15), "DB_PASSWORD: "),
    "--token": ("--token " + _rnd(24, 16), "--token "),
    "postgres": ("postgres://admin:" + _rnd(14, 17) + "@db.host/x", "postgres://admin:"),
    "mysql": ("mysql://root:" + _rnd(14, 18) + "@h/x", "mysql://root:"),
    "mongodb": ("mongodb://u:" + _rnd(14, 19) + "@h/x", "mongodb://u:"),
}
_PFX = {"ghp": 4, "github_pat": 11, "AKIA": 4, "sk-ant": 3, "JWT": 3, "xox": 5, "glpat": 6, "npm": 4, "pypi": 5}


def _secret_body(name):
    text, pre = _SECRETS[name]
    body = text[len(pre):] if pre else text[_PFX[name]:]
    return body.split("@")[0]


def _run(chunks, gap):
    s = sessions._Session("t", None, ".", None, 1 << 20, 80, 24)
    seen = []
    for c in chunks:
        s.ingest(c.encode())
        if gap:
            s.pending_ts -= gap
            with s.lock:
                if s.pending:
                    s._process("idle")
        seen.append("".join(t for _, t, _ in s.chunks))
    s.ingest(b"", final=True)
    seen.append("".join(t for _, t, _ in s.chunks))
    return seen


def _leak(texts, body, n=5):
    wins = {body[i:i + n] for i in range(len(body) - n + 1)}
    return [w for t in texts for w in wins if w in t]


class W11StreamRedactionTests(unittest.TestCase):
    def test_split_at_every_offset_two_and_three_reads(self):
        for name in _SECRETS:
            full = "out: " + _SECRETS[name][0] + " done\n"
            body = _secret_body(name)
            for gap in (0, 0.3, 3.5):
                variants = [[full[:i], full[i:]] for i in range(1, len(full))]
                variants += [[full[:i], full[i:j], full[j:]]
                             for i in range(1, len(full), 3) for j in range(i + 1, len(full), 5)]
                bad = [v for v in variants if _leak(_run(v, gap), body)]
                with self.subTest(name=name, gap=gap):
                    self.assertEqual(bad[:1], [])

    def test_typed_char_by_char_shows_at_most_the_prefix(self):
        for name in _SECRETS:
            full = "out: " + _SECRETS[name][0] + " done\n"
            body = _secret_body(name)
            for gap in (0, 0.3, 3.5):
                texts = _run(list(full), gap)
                with self.subTest(name=name, gap=gap):
                    self.assertEqual(_leak(texts, body, 3)[:1], [])
                    self.assertIn(" done\n", texts[-1])

    def test_private_key_block_split_and_idle(self):
        key = _rnd(60, 20)
        pem = "-----BEGIN RSA PRIVATE KEY-----\n" + key + "\n-----END RSA PRIVATE KEY-----\nafter\n"
        for i in range(1, len(pem), 3):
            for gap in (0, 3.5):
                texts = _run([pem[:i], pem[i:]], gap)
                with self.subTest(i=i, gap=gap):
                    self.assertFalse(_leak(texts, key))
                    self.assertTrue(texts[-1].endswith("after\n"))

    def test_quiet_secret_is_masked_after_secret_hold(self):
        s = sessions._Session("t", None, ".", None, 1 << 20, 80, 24)
        s.ingest(b"token ghp_abc")
        s.pending_ts -= 1.0
        s.flush()
        self.assertEqual("".join(t for _, t, _ in s.chunks), "token ")  # still held under SECRET_HOLD
        s.pending_ts -= sessions.SECRET_HOLD
        s.flush()
        self.assertEqual("".join(t for _, t, _ in s.chunks), "token ghp_" + safety.REDACT_LABEL)
        s.ingest(b"defghijkl more\n")
        self.assertEqual("".join(t for _, t, _ in s.chunks), "token ghp_" + safety.REDACT_LABEL + " more\n")

    def test_plain_partial_line_and_port_url_not_held(self):
        for text in ("$ git status", "listening on http://localhost:8080", "progress 45%", "Password: "):
            s = sessions._Session("t", None, ".", None, 1 << 20, 80, 24)
            s.ingest(text.encode())
            s.pending_ts -= 1.0
            s.flush()
            with self.subTest(text=text):
                self.assertEqual("".join(t for _, t, _ in s.chunks), text)

    def test_benign_keyed_values_are_not_masked(self):
        for text in ("tokens: 1234", "max_tokens=4096", "token_budget: 8000", "pwd=/path", "PWD=/c/Repo",
                     "api_key_found: false"):
            with self.subTest(text=text):
                self.assertEqual(safety.redact(text), text)
                self.assertEqual(_run([text + "\n"], 0)[-1], text + "\n")
                self.assertEqual(_run([text], 3.5)[0], text)
                self.assertEqual(_run(list(text + "\n"), 0.3)[-1], text + "\n")

    def test_secret_keyed_values_stay_masked(self):
        for text, shown in (("password=hunter22xyz", "password="), ("PASSWORD: S3cretPw!", "PASSWORD: "),
                            ("token=ghp_" + "a" * 20, "token="), ("api_key=AbCd1234EfGh5678", "api_key="),
                            ("--token S3cretPw!x", "--token "), ("password=12345678", "password=")):
            with self.subTest(text=text):
                self.assertEqual(safety.redact(text), shown + safety.REDACT_LABEL)
                self.assertEqual(_run([text + "\n"], 0)[-1], shown + safety.REDACT_LABEL + "\n")


class W11EscapeStringTests(unittest.TestCase):
    def test_overlong_escape_string_each_terminator(self):
        for intro in ("\x1b]0;", "\x1bP1$r", "\x1b_G", "\x1b^", "\x1bX", "\x9d0;", "\x90q"):
            for term in ("\x07", "\x1b\\", "\x9c"):
                with self.subTest(intro=ascii(intro), term=ascii(term)):
                    out = _run([intro + "A" * 6000, "B" * 10, term + "after-visible\nnext\n"], 0)[-1]
                    self.assertEqual(out, "after-visible\nnext\n")

    def test_terminator_split_across_reads(self):
        out = _run(["\x1b]0;" + "A" * 6000 + "\x1b", "\\after-visible\n"], 0)[-1]
        self.assertEqual(out, "after-visible\n")

    def test_never_terminated_string_is_capped(self):
        s = sessions._Session("t", None, ".", None, 1 << 22, 80, 24)
        s.ingest(("\x1b]0;" + "A" * 6000).encode())
        for _ in range(20):
            s.ingest(("B" * 4000).encode())
        s.ingest(b"tail of junk\nvisible again\n")
        self.assertEqual("".join(t for _, t, _ in s.chunks), "visible again\n")



class SplitSendTests(Base):
    """HOLISTIC_REVIEW 1.4: un-entered input is buffered per session and classified together with the next send."""

    def setUp(self):
        Base.setUp(self)
        self.m = self.mgr(send_rate=100)
        self.sid = self.m.launch("shell:fake", self.repo)["id"]
        self.proc = self.m.backend.spawned[-1]["proc"]

    def _pending(self):
        return self.m._sessions[self.sid].input_pending

    def _send(self, text, enter):
        """Send, confirming once when strict mode asks (a partial word is not on the read-only allowlist)."""
        r = self.m.send(self.sid, text, enter=enter)
        if r.get("needs_confirm"):
            r = self.m.send(self.sid, text, enter=enter, confirm_token=r["token"])
        self.assertTrue(r.get("sent"), r)
        return r

    def test_split_dangerous_command_is_blocked_on_the_second_fragment(self):
        r1 = self.m.send(self.sid, "rm -r", enter=False)
        if r1.get("needs_confirm"):  # strict mode: "rm -r" alone already needs confirm; confirm it
            r1 = self.m.send(self.sid, "rm -r", enter=False, confirm_token=r1["token"])
        self.assertTrue(r1.get("sent"), r1)
        self.assertEqual(self._pending(), "rm -r")
        r2 = self.m.send(self.sid, "f /", enter=True)
        self.assertEqual((r2["ok"], r2.get("error"), r2.get("level")), (False, "blocked", "block"))
        self.assertEqual(self.proc.written, ["rm -r"])  # the second fragment never reached the process
        self.assertEqual(self.actions()[-1], "blocked")
        row = self.audit.tail(1)[-1]
        self.assertEqual(row.get("pending_chars"), 5)

    def test_enter_newline_and_ctrl_c_clear_the_buffer(self):
        self._send("git sta", enter=False)
        self.assertEqual(self._pending(), "git sta")
        r = self.m.send(self.sid, "tus", enter=True)  # "git status" as a whole is allowlisted: no confirm
        self.assertTrue(r["sent"], r)
        self.assertEqual(self._pending(), "")
        self._send("ls", enter=False)
        self.m.send_key(self.sid, "ctrl-c")
        self.assertEqual(self._pending(), "")
        self._send("ls", enter=False)
        self.m.send_key(self.sid, "enter")
        self.assertEqual(self._pending(), "")
        self._send("ls\npwd", enter=False)
        self.assertEqual(self._pending(), "pwd")  # text after the last newline stays typed

    def test_backspace_edits_the_buffer(self):
        self._send("lsx", enter=False)
        self.m.send_key(self.sid, "backspace")
        self.assertEqual(self._pending(), "ls")

    def test_confirm_token_is_bound_to_pending_plus_text(self):
        self._send("git", enter=False)
        r = self.m.send(self.sid, " push origin main", enter=True)
        self.assertTrue(r.get("needs_confirm"), r)
        ok = self.m.send(self.sid, " push origin main", enter=True, confirm_token=r["token"])
        self.assertTrue(ok["sent"])
        self.assertEqual(self.proc.written, ["git", " push origin main\r"])
        self.assertEqual(self._pending(), "")

    def test_relay_and_broadcast_skip_a_pane_with_pending_input(self):
        self._send("rm -r", enter=False)
        res = self.m.broadcast([self.sid], "f /", preview_only=True)
        self.assertEqual(res["targets"][0]["status"], "skipped_busy")


class WrapClassifyModeTests(unittest.TestCase):
    """HOLISTIC_REVIEW 1.4: the classify mode follows the wrapped command, not the free-text --label."""

    def test_label_alone_never_downgrades_to_heuristic(self):
        ad = sessions._wrap_adapter_for_label("claude")
        self.assertEqual(ad.classify_mode, "strict")
        ad = sessions._wrap_adapter_for_label("claude", "bash")
        self.assertEqual(ad.classify_mode, "strict")
        self.assertEqual(ad.label, "claude")

    def test_command_basename_picks_agent_mode(self):
        for cmd in ("claude", "C:/tools/claude.exe", "/usr/local/bin/codex", "gemini.cmd", "agy"):
            ad = sessions._wrap_adapter_for_label("my label", cmd)
            self.assertEqual(ad.classify_mode, "heuristic", cmd)
        self.assertEqual(sessions._wrap_adapter_for_label("x", "python").classify_mode, "strict")

    def test_unknown_or_look_alike_command_falls_back_to_strict(self):
        # A bridge-token caller sends `command`; only the 4 listed agent basenames get heuristic mode.
        for cmd in ("bash", "pwsh", "claude-evil", "claude.sh", "my-claude", "claude.exe.bat", "codex2",
                    "/usr/bin/claude/bash", "C:/tools/claude/cmd.exe", "", "   ", "claude\x00x", "..", None, 5, ["claude"]):
            self.assertEqual(sessions._wrap_adapter_for_label("claude", cmd).classify_mode, "strict", repr(cmd))

    def test_attach_uses_command(self):
        tmp = tempfile.mkdtemp(prefix="paneboard-wrapmode-")
        try:
            settings = sessions.TerminalSettings(workspace_roots=[tmp])
            m = sessions.SessionManager(settings, audit=safety.AuditLog(os.path.join(tmp, "a.jsonl")),
                                        flag=lambda: True, backend=FakeBackend(), kill_switch=safety.KillSwitch(),
                                        adapters=fake_adapters(), tokens=safety.ConfirmTokens(ttl=60))
            try:
                sid = m.attach(label="claude")["id"]
                self.assertTrue(m.send(sid, "explain this function").get("needs_confirm"))
                sid2 = m.attach(label="anything", command="claude")["id"]
                self.assertTrue(m.send(sid2, "explain this function").get("sent"))
            finally:
                m.shutdown(timeout=1.0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
