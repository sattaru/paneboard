"""HOLISTIC_REVIEW 1.3: POST /api/live/reply gate, kill switch, audit, cwd check, child env, argv, errors.

Unit level (LiveReplyManager, helpers) plus the server's kill-switch helper; never starts a real CLI."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from paneboard import live  # noqa: E402
from paneboard import safety  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"


def _safe(s, n):
    return str(s)[:n]


class _Audit:
    def __init__(self, fail=False):
        self.rows = []
        self.fail = fail

    def write(self, action, **kw):
        if self.fail:
            raise safety.AuditError("disk full")
        self.rows.append((action, kw))


class _Base(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="pb-reply-")
        self.proj = os.path.join(self.td, "proj")
        self.work = os.path.join(self.td, "repo")
        os.makedirs(self.proj)
        os.makedirs(self.work)
        self._transcript(self.work)
        self.calls = []
        self.audit = _Audit()

    def tearDown(self):
        shutil.rmtree(self.td, ignore_errors=True)

    def _transcript(self, cwd):
        with open(os.path.join(self.proj, SID + ".jsonl"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "cwd": cwd, "message": {"content": "hi"}}) + "\n")

    def runner(self, exe, sid, text, cwd, timeout):
        self.calls.append((exe, sid, text, cwd))
        return 0, "ok", ""

    def mgr(self, **kw):
        kw.setdefault("runner", self.runner)
        kw.setdefault("which", lambda _: "/bin/claude")
        kw.setdefault("audit", lambda: self.audit)
        return live.LiveReplyManager(self.td, _safe, **kw)

    def wait_done(self, m):
        for _ in range(200):
            st = m.states().get(SID)
            if st and st.get("status") != "running":
                return st
            time.sleep(0.01)
        return m.states().get(SID)


class GateTests(_Base):
    def test_disabled_setting_refuses_and_hides_sources(self):
        m = self.mgr(enabled=lambda: False)
        with self.assertRaises(live.LiveReplyError) as cm:
            m.submit(SID, "yes")
        self.assertEqual((cm.exception.code, cm.exception.status), ("reply_disabled", 403))
        self.assertFalse(m.available())
        self.assertEqual(m.sources(), [])
        self.assertEqual(self.calls, [])

    def test_default_is_enabled(self):
        m = self.mgr()
        self.assertTrue(m.enabled())
        self.assertTrue(m.available())

    def test_kill_check_error_counts_as_tripped(self):
        def boom():
            raise OSError("x")
        m = self.mgr(kill_check=boom)
        with self.assertRaises(live.LiveReplyError) as cm:
            m.submit(SID, "yes")
        self.assertEqual(cm.exception.code, "kill_switch")


class AuditTests(_Base):
    def test_audit_row_written_before_spawn(self):
        order = []

        class A:
            def write(_self, action, **kw):
                order.append(("audit", action))

        def runner(exe, sid, text, cwd, timeout):
            order.append(("spawn", sid))
            return 0, "ok", ""

        m = self.mgr(runner=runner, audit=lambda: A())
        m.submit(SID, "yes please")
        self.wait_done(m)
        self.assertEqual(order, [("audit", "send"), ("spawn", SID)])

    def test_audit_failure_refuses_and_frees_the_slot(self):
        m = self.mgr(audit=lambda: _Audit(fail=True))
        with self.assertRaises(live.LiveReplyError) as cm:
            m.submit(SID, "yes")
        self.assertEqual((cm.exception.code, cm.exception.status), ("audit_failed", 503))
        self.assertEqual(self.calls, [])
        self.assertNotIn(SID, m.states())

    def test_no_audit_configured_refuses(self):
        m = live.LiveReplyManager(self.td, _safe, runner=self.runner, which=lambda _: "/bin/claude")
        with self.assertRaises(live.LiveReplyError) as cm:
            m.submit(SID, "yes")
        self.assertEqual(cm.exception.code, "audit_failed")
        self.assertEqual(self.calls, [])

    def test_blocked_input_is_audited(self):
        # grok-build is not an agent adapter id, so a destructive command stays "block" (claude lowers to confirm)
        m = self.mgr(grok_runner=self.runner, which=lambda _: "/bin/grok-build")
        with self.assertRaises(live.LiveReplyError) as cm:
            m.submit(SID, "rm -rf /", source="grok-build")
        self.assertEqual(cm.exception.code, "blocked")
        self.assertEqual(self.audit.rows[-1][0], "blocked")
        self.assertEqual(self.calls, [])

    def test_kill_switch_tripped_after_audit_refuses(self):
        state = {"n": 0}

        def kc():
            state["n"] += 1
            return state["n"] > 1  # clear at the start, tripped by the time we would spawn

        m = self.mgr(kill_check=kc)
        with self.assertRaises(live.LiveReplyError) as cm:
            m.submit(SID, "yes")
        self.assertEqual(cm.exception.code, "kill_switch")
        self.assertEqual(self.calls, [])


class CwdTests(_Base):
    def test_unc_cwd_never_reaches_isdir(self):
        self._transcript("\\\\evil-host\\share\\repo")
        with mock.patch("os.path.isdir", wraps=os.path.isdir) as isdir:
            self.assertIsNone(live._find_session_cwd(self.td, SID))
        self.assertFalse(any("evil-host" in str(c.args[0]) for c in isdir.call_args_list))
        m = self.mgr()
        with self.assertRaises(live.LiveReplyError) as cm:
            m.submit(SID, "yes")
        self.assertEqual(cm.exception.status, 404)
        self.assertEqual(self.calls, [])

    def test_check_reply_cwd_rejects_unc_and_outside_roots(self):
        for bad in ("\\\\host\\share", "//host/share", "\\\\?\\C:\\x"):
            with self.assertRaises(live.LiveReplyError) as cm:
                live.check_reply_cwd(bad, ())
            self.assertEqual(cm.exception.code, "bad_cwd")
        other = os.path.join(self.td, "elsewhere")
        os.makedirs(other)
        with self.assertRaises(live.LiveReplyError) as cm:
            live.check_reply_cwd(other, [self.work])
        self.assertEqual(cm.exception.code, "cwd_outside_workspace")
        self.assertEqual(os.path.normcase(live.check_reply_cwd(self.work, [self.td])),
                         os.path.normcase(os.path.realpath(self.work)))
        self.assertEqual(os.path.normcase(live.check_reply_cwd(self.work, ())),
                         os.path.normcase(os.path.realpath(self.work)))

    def test_submit_refuses_cwd_outside_roots(self):
        other = os.path.join(self.td, "elsewhere")
        os.makedirs(other)
        m = self.mgr(roots=lambda: [other])
        with self.assertRaises(live.LiveReplyError) as cm:
            m.submit(SID, "yes")
        self.assertEqual((cm.exception.code, cm.exception.status), ("cwd_outside_workspace", 403))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.audit.rows, [])

    def test_submit_ok_inside_roots(self):
        m = self.mgr(roots=lambda: [self.td])
        m.submit(SID, "yes")
        self.assertEqual(self.wait_done(m)["status"], "done")
        self.assertEqual(len(self.calls), 1)


class EnvArgvErrorTests(_Base):
    def test_reply_env_is_minimal(self):
        env = {"PATH": "/bin", "ANTHROPIC_API_KEY": "zzfake-key", "AWS_SECRET_ACCESS_KEY": "zzfake-aws",
               "GITHUB_TOKEN": "zzfake-gh", "MY_EXTRA": "1", "CLAUDECODE": "1"}
        with mock.patch.dict(os.environ, env, clear=True):
            e = live._reply_env("claude")
            self.assertEqual(e.get("ANTHROPIC_API_KEY"), "zzfake-key")
            for k in ("AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN", "MY_EXTRA", "CLAUDECODE"):
                self.assertNotIn(k, e)
            self.assertEqual(live._reply_env("claude", ["MY_EXTRA"]).get("MY_EXTRA"), "1")
            self.assertNotIn("ANTHROPIC_API_KEY", live._reply_env("grok-build"))

    def test_default_runner_gets_built_env_not_os_environ(self):
        seen = {}

        def fake_run(argv, **kw):
            seen["argv"], seen["env"] = argv, kw.get("env")

            class P:
                returncode, stdout, stderr = 0, "", ""
            return P()

        with mock.patch.dict(os.environ, {"PATH": "/bin", "GITHUB_TOKEN": "zzfake-gh"}, clear=True), \
                mock.patch.object(live.subprocess, "run", side_effect=fake_run):
            m = live.LiveReplyManager(self.td, _safe, which=lambda _: "/bin/claude", audit=lambda: self.audit,
                                      env_extra=lambda: {"claude": ["GITHUB_TOKEN"]})
            m.submit(SID, "yes")
            self.wait_done(m)
        self.assertEqual(seen["argv"][1:], ["--resume", SID, "-p"])
        self.assertIsInstance(seen["env"], dict)
        self.assertEqual(seen["env"].get("GITHUB_TOKEN"), "zzfake-gh")  # only because env_extra allowed it

    def test_grok_argv_has_double_dash_and_refuses_cmd_metachars_on_shims(self):
        self.assertEqual(live._grok_argv("/bin/grok-build", SID, "-rf"), ["/bin/grok-build", "desktop", "send", "--", SID, "-rf"])
        with mock.patch.object(live.os, "name", "nt"):
            with self.assertRaises(live.LiveReplyError):
                live._grok_argv("C:/x/grok-build.cmd", SID, 'a" & calc')
            self.assertEqual(live._grok_argv("C:/x/grok-build.cmd", SID, "plain words")[-1], "plain words")

    def test_runner_exception_text_is_not_echoed(self):
        def runner(exe, sid, text, cwd, timeout):
            raise RuntimeError("C:/Users/demo/secret-path zzfake-token")

        m = self.mgr(runner=runner)
        m.submit(SID, "yes")
        st = self.wait_done(m)
        self.assertEqual(st["status"], "error")
        self.assertNotIn("zzfake", st["error"])
        self.assertNotIn("RuntimeError", st["error"])


class ServerKillSwitchTests(unittest.TestCase):
    """_live_kill_tripped honours paneboard-killswitch.json even when managed terminals are off."""

    def test_persisted_switch_trips_replies_without_terminals(self):
        from paneboard import server
        td = tempfile.mkdtemp(prefix="pb-ks-")
        try:
            apath = os.path.join(td, safety.AUDIT_FILENAME)
            ks_path = safety.killswitch_path_for_audit(apath)
            with mock.patch.object(server, "TERMINALS_ENABLED", False), \
                    mock.patch.dict(server._term, {"mgr": None}), \
                    mock.patch.object(safety, "default_audit_path", lambda cfg=None: apath):
                self.assertFalse(server._live_kill_tripped())
                safety.KillSwitch(persist_path=ks_path).trip("test")
                self.assertTrue(os.path.exists(ks_path))
                self.assertTrue(server._live_kill_tripped())
                with open(ks_path, "w", encoding="utf-8") as fh:
                    fh.write("{not json")
                self.assertTrue(server._live_kill_tripped())  # corrupt file = tripped (fail closed)
                os.unlink(ks_path)
                self.assertFalse(server._live_kill_tripped())
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_live_reply_flag_parsing(self):
        from paneboard import server
        for off in ("0", "false", "FALSE", "off", "no"):
            with mock.patch.dict(os.environ, {"PANEBOARD_LIVE_REPLY": off}), \
                    mock.patch.object(server.CFG, "live_reply", True, create=True):
                self.assertFalse(server._live_reply_flag(), off)
        for on in ("1", "true", "TRUE", "on", "yes"):
            with mock.patch.dict(os.environ, {"PANEBOARD_LIVE_REPLY": on}), \
                    mock.patch.object(server.CFG, "live_reply", False, create=True):
                self.assertTrue(server._live_reply_flag(), on)
        env = {k: v for k, v in os.environ.items() if k != "PANEBOARD_LIVE_REPLY"}
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(server.CFG, "live_reply", False, create=True):
                self.assertFalse(server._live_reply_flag())
            with mock.patch.object(server.CFG, "live_reply", True, create=True):
                self.assertTrue(server._live_reply_flag())
            # Unset attribute defaults to False (opt-in)
            with mock.patch.object(server, "CFG", object()):
                self.assertFalse(server._live_reply_flag())

    def test_config_live_reply_default_off(self):
        from paneboard import config
        self.assertFalse(config.Config({}).live_reply)
        self.assertFalse(config.Config({"liveReply": False}).live_reply)
        self.assertFalse(config.Config({"liveReply": None}).live_reply)
        self.assertFalse(config.Config({"liveReply": "true"}).live_reply)
        self.assertFalse(config.Config({"liveReply": 1}).live_reply)
        self.assertTrue(config.Config({"liveReply": True}).live_reply)


if __name__ == "__main__":
    unittest.main()
