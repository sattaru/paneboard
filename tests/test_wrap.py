"""Unit and mock-server integration tests for `paneboard wrap` (paneboard/wrap.py & paneboard/cli.py).

Stdlib only. Cross-platform (Windows + macOS/Linux). Never touches real user config or data directories.
"""
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from paneboard import cli, config, wrap  # noqa: E402


def _child_env(tmp, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PANEBOARD_", "DOCK_", "PYTHON"))}
    home = os.path.join(tmp, "home")
    os.makedirs(home, exist_ok=True)
    env.update(
        HOME=home,
        USERPROFILE=home,
        PANEBOARD_CONFIG=os.path.join(tmp, "missing.config.json"),
        PANEBOARD_DATA_DIR=os.path.join(tmp, "data"),
    )
    env.update(extra)
    return env


class _MockBridgeState:
    def __init__(self, token="tok-secret-123", sid="wrap-abc123"):
        self.token = token
        self.sid = sid
        self.lock = threading.Lock()
        self.attach_reqs = []
        self.pushes = []
        self.poll_count = 0
        self.detach_reqs = []
        self.headers_seen = []
        self.pending_writes = []
        self.pending_resize = None
        self.pending_kill = False
        self.redirect_all = False
        self.fail_status = None
        self.delay_push = 0.0


def _start_mock_bridge(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: ARG002
            return

        def _send_json(self, code, obj):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self):
            tok = self.headers.get("X-Dock-Token")
            host = self.headers.get("Host") or ""
            with state.lock:
                state.headers_seen.append({"method": self.command, "path": self.path, "token": tok, "host": host})
            if state.redirect_all:
                self.send_response(302)
                self.send_header("Location", "http://example.invalid/steal")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return False
            if state.fail_status is not None:
                self._send_json(state.fail_status, {"error": "injected"})
                return False
            if tok != state.token:
                self._send_json(403, {"error": "bad_token"})
                return False
            return True

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n > 0 else b"{}"
            if not self._check_auth():
                return
            body = json.loads(raw.decode("utf-8")) if raw else {}
            if self.path == "/api/terminals/attach":
                with state.lock:
                    state.attach_reqs.append(body)
                self._send_json(200, {"sid": state.sid, "session": {"id": state.sid, "adapter": body.get("adapter")}})
                return
            if self.path == "/api/terminals/%s/push" % state.sid:
                if state.delay_push:
                    time.sleep(state.delay_push)
                with state.lock:
                    state.pushes.append((body.get("data", ""), len(raw)))
                self._send_json(200, {"ok": True})
                return
            if self.path == "/api/terminals/%s/detach" % state.sid:
                with state.lock:
                    state.detach_reqs.append(body)
                self._send_json(200, {"ok": True})
                return
            self._send_json(404, {"error": "not_found"})

        def do_GET(self):
            if not self._check_auth():
                return
            if self.path == "/api/terminals/%s/poll_in" % state.sid:
                with state.lock:
                    state.poll_count += 1
                    writes = list(state.pending_writes)
                    state.pending_writes.clear()
                    resize = state.pending_resize
                    state.pending_resize = None
                    kill = state.pending_kill
                    state.pending_kill = False
                self._send_json(200, {"writes": writes, "resize": resize, "kill": kill})
                return
            self._send_json(404, {"error": "not_found"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, srv.server_address[1]


class DiscoveryAndValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="paneboard-wrap-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _write_bridge(self, payload):
        p = os.path.join(self.tmp, wrap.BRIDGE_FILENAME)
        with open(p, "w", encoding="utf-8") as fh:
            if isinstance(payload, str):
                fh.write(payload)
            else:
                json.dump(payload, fh)
        return p

    def test_missing_bridge_file_returns_none(self):
        self.assertIsNone(wrap.discover_bridge(data_dir=self.tmp))

    def test_valid_bridge_file_discovered(self):
        self._write_bridge({"port": 8765, "token": "abc-123_XYZ", "pid": 4321, "host": "evil.example"})
        info = wrap.discover_bridge(data_dir=self.tmp)
        self.assertIsNotNone(info)
        self.assertEqual(info.port, 8765)
        self.assertEqual(info.token, "abc-123_XYZ")
        self.assertEqual(info.pid, 4321)
        client = wrap.BridgeClient(info.port, info.token)
        self.assertEqual(client.host, "127.0.0.1")

    def test_invalid_bridge_payloads_rejected(self):
        bad_cases = [
            "not json{{{",
            [],
            {"port": 0, "token": "abc"},
            {"port": -5, "token": "abc"},
            {"port": 65536, "token": "abc"},
            {"port": "8765", "token": "abc"},
            {"port": True, "token": "abc"},
            {"port": 8765, "token": ""},
            {"port": 8765, "token": "   "},
            {"port": 8765, "token": "tok\r\nX-Injected: 1"},
            {"port": 8765, "token": "abc", "pid": -1},
            {"port": 8765, "token": "abc", "pid": "123"},
        ]
        for case in bad_cases:
            self._write_bridge(case)
            self.assertIsNone(wrap.discover_bridge(data_dir=self.tmp), repr(case))

    def test_bridge_client_rejects_bad_port_or_token(self):
        for bad_port in (0, -1, 70000, "8765", True, None):
            with self.assertRaises(ValueError):
                wrap.BridgeClient(bad_port, "tok")
        for bad_tok in ("", "   ", "a\nb", None):
            with self.assertRaises(ValueError):
                wrap.BridgeClient(8765, bad_tok)

    def test_discover_respects_env_data_dir_strictly(self):
        empty_dir = os.path.join(self.tmp, "isolated")
        os.makedirs(empty_dir)
        with mock.patch.dict(os.environ, {"PANEBOARD_DATA_DIR": empty_dir}):
            self.assertIsNone(wrap.discover_bridge(cfg=config.Config()))
        with open(os.path.join(empty_dir, wrap.BRIDGE_FILENAME), "w", encoding="utf-8") as fh:
            json.dump({"port": 9123, "token": "env-tok", "pid": 99}, fh)
        with mock.patch.dict(os.environ, {"PANEBOARD_DATA_DIR": empty_dir}):
            info = wrap.discover_bridge(cfg=config.Config())
            self.assertIsNotNone(info)
            self.assertEqual(info.port, 9123)

    def test_match_repo_id_matches_server_hash_and_never_leaks_unmatched(self):
        repo = os.path.join(self.tmp, "my-repo")
        sub = os.path.join(repo, "src", "pkg")
        other = os.path.join(self.tmp, "untracked")
        os.makedirs(sub)
        os.makedirs(other)
        expected = "r" + hashlib.sha1(os.path.normcase(os.path.abspath(repo)).encode("utf-8")).hexdigest()[:10]
        self.assertEqual(wrap.match_repo_id(repo, [repo]), expected)
        self.assertEqual(wrap.match_repo_id(sub, [repo]), expected)
        self.assertIsNone(wrap.match_repo_id(other, [repo]))
        self.assertIsNone(wrap.match_repo_id(other, []))


class BridgeClientAndWorkerTests(unittest.TestCase):
    def setUp(self):
        self.state = _MockBridgeState()
        self.srv, self.port = _start_mock_bridge(self.state)
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.srv.shutdown()
        self.srv.server_close()

    def test_client_attach_push_poll_detach_and_headers(self):
        client = wrap.BridgeClient(self.port, self.state.token, timeout=1.5)
        self.assertEqual(client.host, "127.0.0.1")

        sid = client.attach("claude", repo="r0123456789", cols=120, rows=40)
        self.assertEqual(sid, self.state.sid)
        self.assertEqual(self.state.attach_reqs[0], {
            "adapter": "wrap", "label": "claude", "repo": "r0123456789", "cols": 120, "rows": 40,
        })

        self.assertTrue(client.push("hello world\n"))
        self.assertEqual(self.state.pushes[0][0], "hello world\n")

        with self.state.lock:
            self.state.pending_writes.append("y\r")
            self.state.pending_resize = [100, 30]
            self.state.pending_kill = True
        polled = client.poll_in()
        self.assertEqual(polled, {"writes": ["y\r"], "resize": (100, 30), "kill": True})

        self.assertTrue(client.detach(exit_code=42))
        self.assertEqual(self.state.detach_reqs[0], {"exit_code": 42})

        # Every single request carried X-Dock-Token and loopback Host.
        self.assertEqual(len(self.state.headers_seen), 4)
        for h in self.state.headers_seen:
            self.assertEqual(h["token"], self.state.token)
            self.assertTrue(h["host"].startswith("127.0.0.1:"), h["host"])

    def test_client_rejects_wrong_token_and_never_follows_redirects(self):
        bad = wrap.BridgeClient(self.port, "wrong-token", timeout=1.5)
        self.assertIsNone(bad.attach("claude"))
        self.assertEqual(bad.last_status, 403)

        self.state.redirect_all = True
        good = wrap.BridgeClient(self.port, self.state.token, timeout=1.5)
        self.assertIsNone(good.attach("claude"))
        self.assertEqual(good.last_status, 302)

    def test_worker_pushes_polls_dispatches_kill_and_detaches_exit_code(self):
        got_inputs = []
        got_resizes = []
        got_kill = threading.Event()

        client = wrap.BridgeClient(self.port, self.state.token, timeout=1.5)
        worker = wrap.BridgeWorker(
            client,
            label="agent",
            repo="rabcdef0123",
            cols=90,
            rows=30,
            on_input=got_inputs.append,
            on_resize=lambda c, r: got_resizes.append((c, r)),
            on_kill=got_kill.set,
            poll_interval=0.05,
        )
        worker.start()
        self.assertTrue(worker.wait_attached(timeout=2.0))

        # Push an escape-heavy chunk larger than MAX_PUSH_JSON_BYTES to verify safe splitting.
        big = ("\x1b[32mhello\x1b[0m\n") * 800
        worker.enqueue(big)

        with self.state.lock:
            self.state.pending_writes.append("approve\r")
            self.state.pending_resize = [110, 35]
            self.state.pending_kill = True

        self.assertTrue(got_kill.wait(timeout=2.0), "kill signal should be dispatched")
        worker.close(exit_code=7, join_timeout=2.0)

        self.assertEqual(got_inputs, ["approve\r"])
        self.assertEqual(got_resizes, [(110, 35)])
        self.assertEqual(self.state.detach_reqs, [{"exit_code": 7}])
        # All pushed bodies must be strictly under 16 KB (TERM_MAX_BODY).
        combined = "".join(text for text, _ in self.state.pushes)
        self.assertEqual(combined, big)
        for _, raw_len in self.state.pushes:
            self.assertLessEqual(raw_len, wrap.MAX_PUSH_JSON_BYTES)

    def test_worker_bounded_queue_never_blocks_when_server_slow_or_dead(self):
        self.state.delay_push = 0.25
        client = wrap.BridgeClient(self.port, self.state.token, timeout=0.5)
        worker = wrap.BridgeWorker(
            client, label="flood", poll_interval=0.2, max_queue_items=4, max_queue_bytes=128,
        )
        worker.start()
        self.assertTrue(worker.wait_attached(timeout=2.0))

        t0 = time.monotonic()
        for i in range(50):
            worker.enqueue("line-%03d-" % i + "x" * 40)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.2, "enqueue must be non-blocking even when server is slow")
        self.assertGreater(worker.dropped, 0, "bounded queue should drop oldest items under backpressure")
        worker.close(exit_code=0, join_timeout=1.5)

    def test_worker_handles_unreachable_port_gracefully(self):
        # Stop the mock server before starting worker so attach hits connection refused immediately.
        self._stop_server()
        client = wrap.BridgeClient(self.port, self.state.token, timeout=0.5)
        worker = wrap.BridgeWorker(client, label="offline", poll_interval=0.05)
        worker.start()
        self.assertFalse(worker.wait_attached(timeout=2.0))
        worker.enqueue("should not raise or block")
        worker.close(exit_code=0, join_timeout=1.0)


class CliParsingAndDoctorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="paneboard-cli-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_parse_wrap_without_double_dash(self):
        args = cli.parse_args(["wrap", "python", "-c", "print(1)"])
        self.assertEqual(args.command, "wrap")
        self.assertIsNone(args.label)
        self.assertFalse(args.no_bridge)
        self.assertEqual(args.wrap_cmd, ["python", "-c", "print(1)"])

    def test_parse_wrap_with_options_and_double_dash_isolates_child_flags(self):
        args = cli.parse_args([
            "--data-dir", self.tmp, "wrap", "--label", "my-claude", "--no-bridge",
            "--", "claude", "--version", "--port", "9999", "--no-bridge",
        ])
        self.assertEqual(args.command, "wrap")
        self.assertEqual(args.data_dir, self.tmp)
        self.assertEqual(args.label, "my-claude")
        self.assertTrue(args.no_bridge)
        self.assertEqual(args.wrap_cmd, ["claude", "--version", "--port", "9999", "--no-bridge"])

    def test_parse_wrap_child_flags_not_consumed_without_double_dash(self):
        args = cli.parse_args(["wrap", "claude", "--label", "not-wrap-label", "--no-bridge"])
        self.assertEqual(args.command, "wrap")
        self.assertIsNone(args.label)
        self.assertFalse(args.no_bridge)
        self.assertEqual(args.wrap_cmd, ["claude", "--label", "not-wrap-label", "--no-bridge"])

    def test_parse_wrap_missing_cmd_errors(self):
        for bad in (["wrap"], ["wrap", "--"], ["wrap", "--no-bridge", "--"]):
            buf = io.StringIO()
            with mock.patch("sys.stderr", buf):
                with self.assertRaises(SystemExit) as cm:
                    cli.parse_args(bad)
            self.assertEqual(cm.exception.code, 2)

    def test_backward_compat_serve_doctor_and_flags(self):
        a0 = cli.parse_args([])
        self.assertEqual(a0.command, "serve")
        a1 = cli.parse_args(["serve", "--port", "9010", "--host", "localhost"])
        self.assertEqual(a1.command, "serve")
        self.assertEqual(a1.port, 9010)
        self.assertEqual(a1.host, "localhost")
        a2 = cli.parse_args(["--data-dir", "wrap", "doctor"])
        self.assertEqual(a2.command, "doctor")
        self.assertEqual(a2.data_dir, "wrap")

    def test_doctor_reports_pty_and_wrap(self):
        buf = io.StringIO()
        env = _child_env(self.tmp)
        with mock.patch.dict(os.environ, env, clear=True):
            rc = cli.doctor(out=buf)
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("wrap command: available", out)
        if sys.platform.startswith("win"):
            self.assertIn("pty support: pywinpty", out)
        else:
            self.assertIn("pty support: stdlib pty", out)


class WrapExecutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="paneboard-exec-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_offline_wrap_runs_python_echo_and_propagates_exit_codes(self):
        env = _child_env(self.tmp)
        r0 = subprocess.run(
            [sys.executable, "-m", "paneboard", "wrap", sys.executable, "-c", "print('hello-wrap')"],
            cwd=HERE, env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(r0.returncode, 0, r0.stderr)
        self.assertIn("hello-wrap", r0.stdout)

        r7 = subprocess.run(
            [sys.executable, "-m", "paneboard", "wrap", "--no-bridge", "--", sys.executable, "-c",
             "import sys; print('bye-7'); sys.exit(7)"],
            cwd=HERE, env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(r7.returncode, 7, r7.stderr)
        self.assertIn("bye-7", r7.stdout)

    def test_windows_missing_pywinpty_fallback_prints_notice_and_runs_child(self):
        bridge_path = os.path.join(self.tmp, wrap.BRIDGE_FILENAME)
        with open(bridge_path, "w", encoding="utf-8") as fh:
            json.dump({"port": 9876, "token": "tok-win-fallback", "pid": os.getpid()}, fh)
        err = io.StringIO()
        with mock.patch.object(wrap, "IS_WINDOWS", True), mock.patch.object(wrap, "_import_winpty", return_value=None):
            rc = wrap.wrap_command(
                [sys.executable, "-c", "import sys; sys.exit(5)"],
                cfg=config.Config(),
                data_dir=self.tmp,
                stderr=err,
            )
        self.assertEqual(rc, 5)
        self.assertIn("pywinpty", err.getvalue())
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1)

    def test_winpty_runner_mirrors_output_accepts_input_resize_kill_and_detaches(self):
        state = _MockBridgeState(token="tok-winpty", sid="wrap-win1")
        srv, port = _start_mock_bridge(state)
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))

        events = {"written": [], "resized": [], "terminated": False, "closed": False}

        class FakePtyProc:
            def __init__(self, argv, cwd=None, dimensions=(24, 80)):  # noqa: ARG002
                self._alive = True
                self.exitstatus = 0
                self._reads = ["ready? [y/N]\n"]
                self._gate = threading.Event()

            @classmethod
            def spawn(cls, argv, cwd=None, dimensions=(24, 80)):
                return cls(argv, cwd=cwd, dimensions=dimensions)

            def read(self, n=4096):  # noqa: ARG002
                if self._reads:
                    return self._reads.pop(0)
                self._gate.wait(timeout=2.0)
                raise EOFError()

            def write(self, data):
                events["written"].append(data)

            def setwinsize(self, rows, cols):
                events["resized"].append((cols, rows))

            def isalive(self):
                return self._alive

            def terminate(self, force=False):  # noqa: ARG002
                events["terminated"] = True
                self.exitstatus = 13
                self._alive = False
                self._gate.set()

            def close(self):
                events["closed"] = True
                self._alive = False
                self._gate.set()

        with state.lock:
            state.pending_writes.append("y\r")
            state.pending_resize = [100, 32]
            state.pending_kill = True

        bridge_info = wrap.BridgeInfo(port=port, token=state.token, pid=os.getpid())
        orig_poll = wrap.POLL_INTERVAL
        try:
            with mock.patch.object(wrap, "POLL_INTERVAL", 0.05), \
                 mock.patch.object(wrap, "WIN_RESIZE_POLL", 0.05), \
                 mock.patch.object(sys, "stdout", io.StringIO()):
                rc = wrap._run_winpty(["fake-cli"], bridge_info, "fake-cli", None, FakePtyProc)
        finally:
            self.assertEqual(wrap.POLL_INTERVAL, orig_poll)

        self.assertEqual(rc, 13)
        self.assertEqual(events["written"], ["y\r"])
        self.assertEqual(events["resized"], [(100, 32)])
        self.assertTrue(events["terminated"])
        self.assertTrue(events["closed"])
        self.assertTrue(any("ready? [y/N]" in chunk for chunk, _ in state.pushes))
        self.assertEqual(state.detach_reqs, [{"exit_code": 13}])


if __name__ == "__main__":
    unittest.main()
