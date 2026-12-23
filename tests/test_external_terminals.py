"""Tests for external terminal discovery, shell-hook CLI, wrap recursion guard, and /api/terminals/external.

Stdlib only. Cross-platform (Windows + macOS/Linux). Never touches real user profile or config files.
"""
import atexit
import http.client
import io
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

if "PANEBOARD_DATA_DIR" not in os.environ:
    _DATA_TMP = tempfile.mkdtemp(prefix="paneboard-ext-test-data-")
    atexit.register(shutil.rmtree, _DATA_TMP, True)
    os.environ["PANEBOARD_DATA_DIR"] = _DATA_TMP

from paneboard import cli, config, external_terminals, safety, sessions, wrap  # noqa: E402
from paneboard import server as serve  # noqa: E402

_ACL = []


def setUpModule():
    _ACL.append(safety.RESTRICT_KEY_ACL)
    safety.RESTRICT_KEY_ACL = False


def tearDownModule():
    if _ACL:
        safety.RESTRICT_KEY_ACL = _ACL.pop()


class _FakeProc:
    def __init__(self, pid=777001, mode="pty"):
        self.mode = mode
        self.pid = pid
        self.q = queue.Queue()
        self.written = []
        self.code = None
        self.done = threading.Event()

    def read(self, n=4096):  # noqa: ARG002
        return self.q.get() or b""

    def write(self, data):
        self.written.append(data)

    def resize(self, cols, rows):  # noqa: ARG002
        return True

    def interrupt(self):
        return True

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


class _FakeBackend:
    mode = "pty"

    def __init__(self, next_pid=777001):
        self._next_pid = next_pid
        self.spawned = []

    def spawn(self, argv, cwd, env, cols=120, rows=32):  # noqa: ARG002
        p = _FakeProc(pid=self._next_pid)
        self._next_pid += 1
        self.spawned.append(p)
        return p


class _TestServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


class ParsingAndSanitizationTests(unittest.TestCase):
    def test_normalize_proc_name(self):
        self.assertEqual(external_terminals.normalize_proc_name("pwsh.exe"), "pwsh")
        self.assertEqual(external_terminals.normalize_proc_name("POWERSHELL.EXE"), "powershell")
        self.assertEqual(external_terminals.normalize_proc_name("C:\\Windows\\System32\\cmd.exe"), "cmd")
        self.assertEqual(external_terminals.normalize_proc_name("-zsh"), "zsh")
        self.assertEqual(external_terminals.normalize_proc_name("/opt/homebrew/bin/fish"), "fish")
        self.assertEqual(external_terminals.normalize_proc_name("/usr/local/bin/claude"), "claude")
        self.assertEqual(external_terminals.normalize_proc_name("agy.exe"), "agy")
        self.assertEqual(external_terminals.normalize_proc_name(""), "")
        self.assertEqual(external_terminals.normalize_proc_name(None), "")

    def test_each_tab_counts_once(self):
        def proc(pid, ppid, name, title=""):
            return {"pid": pid, "ppid": ppid, "name": name, "owned": True, "ageSecs": pid, "title": title}

        procs = [
            proc(1, 0, "windowsterminal"),
            # tab 1: shell with an agent in it, plus that agent's tool shells
            proc(10, 1, "powershell", "tab one"), proc(11, 10, "claude"),
            proc(12, 11, "bash"), proc(13, 12, "bash"), proc(14, 13, "powershell"),
            proc(15, 14, "claude"),  # agent started by an agent
            # tab 2: agent launched through a cmd shim and node
            proc(20, 1, "pwsh"), proc(21, 20, "cmd"), proc(22, 21, "node"), proc(23, 22, "codex"),
            # tab 3: a plain shell with a nested shell
            proc(30, 1, "powershell"),
            # pid-reuse loop must not hang
            proc(40, 41, "bash"), proc(41, 40, "bash"),
        ]
        items = external_terminals.filter_and_format(procs, self_pid=999)
        self.assertEqual(sorted(i["pid"] for i in items), [11, 23, 30, 40, 41])
        self.assertEqual([i["title"] for i in items if i["pid"] == 11], ["tab one"])

    def test_helper_shells_are_not_terminals(self):
        procs = [
            {"pid": 10, "ppid": 1, "name": "powershell", "owned": True, "ageSecs": 5, "title": ""},
            {"pid": 11, "ppid": 10, "name": "claude", "owned": True, "ageSecs": 4, "title": ""},
            {"pid": 12, "ppid": 11, "name": "cmd", "owned": True, "ageSecs": 3, "title": ""},
            {"pid": 20, "ppid": 1, "name": "chrome", "owned": False, "ageSecs": 0, "title": ""},
            {"pid": 21, "ppid": 20, "name": "cmd", "owned": True, "ageSecs": 3, "title": ""},
            {"pid": 30, "ppid": 1, "name": "node", "owned": False, "ageSecs": 0, "title": ""},
            {"pid": 31, "ppid": 30, "name": "cmd", "owned": True, "ageSecs": 3, "title": ""},
            {"pid": 40, "ppid": 1, "name": "cmd", "owned": True, "ageSecs": 9, "title": ""},
        ]
        got = sorted(i["pid"] for i in external_terminals.filter_and_format(procs, self_pid=999))
        self.assertEqual(got, [11, 40])

    def test_parse_etime_formats(self):
        self.assertEqual(external_terminals.parse_etime("00:00"), 0)
        self.assertEqual(external_terminals.parse_etime("07:05"), 425)
        self.assertEqual(external_terminals.parse_etime("01:02:03"), 3723)
        self.assertEqual(external_terminals.parse_etime("2-03:04:05"), 2 * 86400 + 3 * 3600 + 4 * 60 + 5)
        self.assertEqual(external_terminals.parse_etime("  12:30 "), 750)
        self.assertEqual(external_terminals.parse_etime("invalid"), 0)
        self.assertEqual(external_terminals.parse_etime(None), 0)

    def test_parse_posix_ps_output_and_no_args_leaked(self):
        sample = "\n".join([
            "  101     1    05:10 -zsh",
            "  102   101 01:00:00 /usr/local/bin/claude",
            "  103     1 2-00:01:00 bash",
            "  104     1    00:15 agy",
            "  105     1    00:45 python3",
            "  bad  line",
            "",
        ])
        procs = external_terminals.parse_posix_ps_output(sample)
        by_pid = {p["pid"]: p for p in procs}
        self.assertEqual(by_pid[101]["name"], "zsh")
        self.assertEqual(by_pid[101]["ageSecs"], 310)
        self.assertEqual(by_pid[102]["name"], "claude")
        self.assertEqual(by_pid[102]["ageSecs"], 3600)
        self.assertEqual(by_pid[103]["name"], "bash")
        self.assertEqual(by_pid[103]["ageSecs"], 2 * 86400 + 60)
        self.assertEqual(by_pid[104]["name"], "agy")
        self.assertEqual(by_pid[104]["ageSecs"], 15)
        self.assertEqual(by_pid[105]["name"], "python3")

    def test_snapshot_posix_uses_comm_only_never_args(self):
        fake_res = mock.Mock(returncode=0, stdout=" 200 1 00:30 zsh\n")
        with mock.patch.object(external_terminals.os, "getuid", create=True, return_value=501), \
             mock.patch.object(external_terminals.subprocess, "run", return_value=fake_res) as run_mock:
            procs = external_terminals._snapshot_posix()
        self.assertEqual(len(procs), 1)
        self.assertEqual(procs[0]["name"], "zsh")
        argv = run_mock.call_args[0][0]
        self.assertEqual(argv, ["ps", "-u", "501", "-o", "pid=,ppid=,etime=,comm="])
        joined = " ".join(argv).lower()
        self.assertNotIn("args", joined)
        self.assertNotIn("command", joined)
        self.assertEqual(run_mock.call_args[1]["stdin"], subprocess.DEVNULL)
        self.assertLessEqual(run_mock.call_args[1]["timeout"], 2.0)

    def test_snapshot_posix_handles_errors_gracefully(self):
        with mock.patch.object(external_terminals.os, "getuid", create=True, return_value=501), \
             mock.patch.object(external_terminals.subprocess, "run", side_effect=subprocess.TimeoutExpired("ps", 2)):
            self.assertEqual(external_terminals._snapshot_posix(), [])
        with mock.patch.object(external_terminals.os, "getuid", create=True, return_value=501), \
             mock.patch.object(external_terminals.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="")):
            self.assertEqual(external_terminals._snapshot_posix(), [])

    def test_sanitize_title_redacts_secrets_masks_home_and_clips(self):
        gh_tok = "ghp_" + "Ab3" * 12
        sk_tok = "sk-ant-api03-" + "Z9" * 14
        aws_key = "AKIA" + "1234567890ABCDEF"
        title_secret = "pwsh - token=%s %s %s password=hunter2 Bearer supersecret99" % (gh_tok, sk_tok, aws_key)
        clean = external_terminals.sanitize_title(title_secret, max_len=300)
        for leaked in (gh_tok, sk_tok, aws_key, "hunter2", "supersecret99"):
            self.assertNotIn(leaked, clean)
        self.assertIn("[redacted]", clean)

        # Home path masking (Windows, macOS, Linux, and real ~)
        self.assertEqual(
            external_terminals.sanitize_title(r"C:\Users\alice\repo\paneboard"),
            r"~\repo\paneboard",
        )
        self.assertEqual(
            external_terminals.sanitize_title("/Users/bob/src/app"),
            "~/src/app",
        )
        self.assertEqual(
            external_terminals.sanitize_title("/home/carol/work"),
            "~/work",
        )
        real_home = os.path.expanduser("~")
        if real_home and real_home != "~" and len(real_home) > 3:
            masked_real = external_terminals.sanitize_title(os.path.join(real_home, "demo"))
            self.assertNotIn(real_home.lower(), masked_real.lower())
            self.assertIn("~", masked_real)

        # Control chars stripped and clipped to 80 chars
        long_title = "PowerShell\t\n\x07 " + ("a" * 120)
        clipped = external_terminals.sanitize_title(long_title)
        self.assertLessEqual(len(clipped), 80)
        self.assertTrue(clipped.endswith("\u2026"))
        self.assertNotIn("\n", clipped)
        self.assertNotIn("\x07", clipped)


class FilteringCacheAndLiveSmokeTests(unittest.TestCase):
    def setUp(self):
        external_terminals.clear_cache()

    def tearDown(self):
        external_terminals.clear_cache()

    def test_excludes_self_ancestors_descendants_and_managed_pids_and_sorts(self):
        procs = [
            # Paneboard ancestor chain: 1 -> 10 (pwsh) -> 20 (python=self) -> 30 (bash managed child)
            {"pid": 10, "ppid": 1, "name": "pwsh", "owned": True, "ageSecs": 900, "title": "parent shell"},
            {"pid": 20, "ppid": 10, "name": "python", "owned": True, "ageSecs": 100, "title": ""},
            {"pid": 30, "ppid": 20, "name": "bash", "owned": True, "ageSecs": 50, "title": ""},
            # Managed / wrapped session (pid 400) and its child (401)
            {"pid": 400, "ppid": 1, "name": "pwsh", "owned": True, "ageSecs": 120, "title": ""},
            {"pid": 401, "ppid": 400, "name": "claude", "owned": True, "ageSecs": 60, "title": ""},
            # Other user's process (owned=False) must be excluded
            {"pid": 500, "ppid": 1, "name": "pwsh", "owned": False, "ageSecs": 10, "title": "other user"},
            # Unrecognised process must be excluded
            {"pid": 600, "ppid": 1, "name": "notepad", "owned": True, "ageSecs": 5, "title": ""},
            # Genuine external terminals & agents
            {"pid": 701, "ppid": 1, "name": "pwsh", "owned": True, "ageSecs": 500, "title": r"C:\Users\alice\proj"},
            {"pid": 702, "ppid": 1, "name": "powershell", "owned": True, "ageSecs": 100, "title": ""},
            {"pid": 703, "ppid": 1, "name": "claude", "owned": True, "ageSecs": 300, "title": "Claude"},
            {"pid": 704, "ppid": 1, "name": "agy", "owned": True, "ageSecs": 45, "title": ""},
            {"pid": 705, "ppid": 1, "name": "codex", "owned": True, "ageSecs": 90, "title": ""},
            {"pid": 706, "ppid": 1, "name": "gemini", "owned": True, "ageSecs": 200, "title": ""},
            {"pid": 707, "ppid": 1, "name": "cmd", "owned": True, "ageSecs": 20, "title": ""},
        ]
        items = external_terminals.filter_and_format(procs, exclude_pids={400}, self_pid=20)
        pids = [it["pid"] for it in items]
        # Agents first (newest first): agy(45), codex(90), gemini(200), claude(300)
        # Shells second (newest first): cmd(20), powershell(100), pwsh(500)
        self.assertEqual(pids, [704, 705, 706, 703, 707, 702, 701])
        self.assertEqual(items[0]["kind"], "agent")
        self.assertEqual(items[0]["status"], "external")
        self.assertIn("view-only", items[0]["note"])
        self.assertEqual(items[-1]["label"], "PowerShell")
        self.assertEqual(items[-1]["title"], r"~\proj")

    def test_cap_at_32_and_5s_ttl_cache_with_dynamic_exclude_pids(self):
        raw = [
            {"pid": 1000 + i, "ppid": 1, "name": "pwsh", "owned": True, "ageSecs": i, "title": ""}
            for i in range(40)
        ]
        with mock.patch.object(external_terminals, "_raw_snapshot", return_value=raw) as snap_mock:
            res1 = external_terminals.discover(exclude_pids=set(), self_pid=999999)
            self.assertEqual(len(res1["items"]), 32)
            self.assertEqual(snap_mock.call_count, 1)

            # Within 5s TTL: cached snapshot reused, but newly excluded PID is filtered out immediately!
            res2 = external_terminals.discover(exclude_pids={1000, 1001}, self_pid=999999)
            self.assertEqual(snap_mock.call_count, 1)
            pids2 = [it["pid"] for it in res2["items"]]
            self.assertNotIn(1000, pids2)
            self.assertNotIn(1001, pids2)
            self.assertEqual(len(pids2), 32)

            # refresh=True forces a fresh scan
            external_terminals.discover(exclude_pids=set(), refresh=True, self_pid=999999)
            self.assertEqual(snap_mock.call_count, 2)

    def test_live_smoke_discover_fast_and_no_subprocess_on_windows(self):
        external_terminals.clear_cache()
        if external_terminals.IS_WINDOWS:
            # Verify zero subprocess spawning on Windows!
            with mock.patch.object(subprocess, "run", side_effect=AssertionError("must not spawn on Windows")), \
                 mock.patch.object(subprocess, "Popen", side_effect=AssertionError("must not spawn on Windows")):
                t0 = time.monotonic()
                res = external_terminals.discover(refresh=True)
                elapsed = time.monotonic() - t0
            self.assertEqual(res["os"], "nt")
            self.assertEqual(res["platform"], "windows")
            self.assertLess(elapsed, 2.0)
        else:
            res = external_terminals.discover(refresh=True)
            self.assertEqual(res["os"], "posix")
            self.assertIn(res["platform"], ("macos", "linux"))

        self.assertIsInstance(res["items"], list)
        self.assertLessEqual(len(res["items"]), external_terminals.MAX_ITEMS)
        self.assertEqual(set(res["hookHint"]), {"powershell", "zsh", "bash"})
        my_pid = os.getpid()
        for it in res["items"]:
            self.assertNotEqual(it["pid"], my_pid)
            self.assertEqual(it["status"], "external")
            self.assertIn(it["kind"], ("shell", "agent"))
            self.assertLessEqual(len(it["title"]), 80)


class WrapRecursionGuardAndPidTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="paneboard-wrap-guard-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_already_wrapped_env_skips_bridge_and_runs_child_directly(self):
        bridge_path = os.path.join(self.tmp, wrap.BRIDGE_FILENAME)
        with open(bridge_path, "w", encoding="utf-8") as fh:
            json.dump({"port": 8765, "token": "tok-abc", "pid": os.getpid()}, fh)
        with mock.patch.dict(os.environ, {wrap.WRAPPED_ENV: "1"}), \
             mock.patch.object(wrap, "discover_bridge", side_effect=AssertionError("must not double-wrap")):
            rc = wrap.wrap_command(
                [sys.executable, "-c", "import os, sys; sys.exit(0 if os.environ.get('PANEBOARD_WRAPPED') == '1' else 9)"],
                cfg=config.Config(),
                data_dir=self.tmp,
            )
        self.assertEqual(rc, 0)

    def test_wrap_sets_paneboard_wrapped_in_child_even_when_offline(self):
        env = {k: v for k, v in os.environ.items() if k != wrap.WRAPPED_ENV}
        env.update(
            PANEBOARD_CONFIG=os.path.join(self.tmp, "missing.json"),
            PANEBOARD_DATA_DIR=self.tmp,
        )
        res = subprocess.run(
            [sys.executable, "-m", "paneboard", "wrap", "--no-bridge", "--",
             sys.executable, "-c", "import os; print('WRAPPED=' + os.environ.get('PANEBOARD_WRAPPED', ''))"],
            cwd=HERE, env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("WRAPPED=1", res.stdout)

    def test_bridge_client_attach_includes_pid_when_provided(self):
        seen = []

        def fake_req(method, path, payload=None):
            seen.append((method, path, payload))
            return 201, {"sid": "wrap-abc-1"}

        client = wrap.BridgeClient(8765, "tok-123")
        with mock.patch.object(client, "_request", side_effect=fake_req):
            sid1 = client.attach("pwsh", cols=100, rows=30)
            sid2 = client.attach("pwsh", cols=100, rows=30, pid=24680)
            sid3 = client.attach("pwsh", cols=100, rows=30, pid=True)  # bool ignored
        self.assertEqual(sid1, "wrap-abc-1")
        self.assertEqual(sid2, "wrap-abc-1")
        self.assertEqual(sid3, "wrap-abc-1")
        self.assertNotIn("pid", seen[0][2])
        self.assertEqual(seen[1][2]["pid"], 24680)
        self.assertNotIn("pid", seen[2][2])


class ShellHookCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="paneboard-hook-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_default_shell_detection(self):
        self.assertEqual(cli.default_shell_for_platform("win32"), "pwsh")
        self.assertEqual(cli.default_shell_for_platform("darwin"), "zsh")
        self.assertEqual(cli.default_shell_for_platform("linux"), "bash")

    def test_parse_shell_hook_args(self):
        a0 = cli.parse_args(["shell-hook"])
        self.assertEqual(a0.command, "shell-hook")
        self.assertIsNone(a0.shell)
        a1 = cli.parse_args(["shell-hook", "--shell", "zsh"])
        self.assertEqual(a1.command, "shell-hook")
        self.assertEqual(a1.shell, "zsh")
        a2 = cli.parse_args(["--data-dir", self.tmp, "shell-hook", "--shell", "pwsh"])
        self.assertEqual(a2.command, "shell-hook")
        self.assertEqual(a2.shell, "pwsh")
        self.assertEqual(a2.data_dir, self.tmp)
        # Ensure wrap still isolates --shell for child commands
        a3 = cli.parse_args(["wrap", "mytool", "--shell", "zsh"])
        self.assertEqual(a3.command, "wrap")
        self.assertEqual(a3.wrap_cmd, ["mytool", "--shell", "zsh"])

    def test_shell_hook_outputs_pwsh_powershell_zsh_bash_and_never_mutates_home(self):
        for sh_name, expected_guard in (
            ("pwsh", "if (-not $env:PANEBOARD_WRAPPED) { paneboard wrap pwsh; exit }"),
            ("powershell", "if (-not $env:PANEBOARD_WRAPPED) { paneboard wrap powershell; exit }"),
            ("zsh", '[ -z "$PANEBOARD_WRAPPED" ] && exec paneboard wrap zsh'),
            ("bash", '[ -z "$PANEBOARD_WRAPPED" ] && exec paneboard wrap bash'),
        ):
            buf = io.StringIO()
            rc = cli.shell_hook(shell=sh_name, out=buf)
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            for agent in ("claude", "agy", "codex", "gemini"):
                self.assertIn(agent, out, sh_name)
            self.assertIn(expected_guard, out, sh_name)

        # Subprocess smoke test with empty HOME: verifies zero files created/modified
        home = os.path.join(self.tmp, "empty-home")
        os.makedirs(home)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PANEBOARD_", "DOCK_", "PYTHON"))}
        env.update(HOME=home, USERPROFILE=home)
        res = subprocess.run(
            [sys.executable, "-m", "paneboard", "shell-hook", "--shell", "zsh"],
            cwd=HERE, env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn('exec paneboard wrap zsh', res.stdout)
        self.assertEqual(os.listdir(home), [], "shell-hook must never mutate profile files")


class ExternalTerminalsRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="paneboard-ext-route-")
        cls.repo = os.path.join(cls.tmp, "ws", "demo")
        os.makedirs(cls.repo)
        cls._old = (
            serve.TERMINALS_ENABLED,
            serve.TERM_FACTORY,
            list(serve.REPOS),
            set(serve.ALLOWED_ORIGINS),
            serve._term["mgr"],
            serve.log,
        )
        serve.log = lambda msg: None
        serve.TERMINALS_ENABLED = True
        serve.REPOS[:] = [cls.repo]
        serve._term["mgr"] = None
        cls.srv = _TestServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.srv.server_address[1]
        serve.ALLOWED_ORIGINS.update({
            "http://127.0.0.1:%d" % cls.port,
            "http://localhost:%d" % cls.port,
        })
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.token = cls.request("GET", "/api/csrf")[1]["token"]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.thread.join(5)
        serve.term_shutdown()
        (serve.TERMINALS_ENABLED, serve.TERM_FACTORY, repos, origins, serve._term["mgr"], serve.log) = cls._old
        serve.REPOS[:] = repos
        serve.ALLOWED_ORIGINS.clear()
        serve.ALLOWED_ORIGINS.update(origins)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        external_terminals.clear_cache()
        serve.TERMINALS_ENABLED = True
        serve.term_shutdown()
        serve._term["mgr"] = None
        self.audit_dir = tempfile.mkdtemp(prefix="paneboard-ext-audit-")
        self.backend = _FakeBackend(next_pid=881001)
        exe = sys.executable

        def factory():
            settings = sessions.TerminalSettings(
                workspace_roots=list(serve.REPOS), max_sessions=8, kill_grace=0.5, idle_after=0.2,
            )
            ads = {"shell:fake": sessions.Adapter("shell:fake", "fake shell", "shell", (exe,))}
            return sessions.SessionManager(
                settings,
                audit=safety.AuditLog(os.path.join(self.audit_dir, "a.jsonl")),
                flag=lambda: serve.TERMINALS_ENABLED,
                backend=self.backend,
                kill_switch=safety.KillSwitch(),
                adapters=ads,
                tokens=safety.ConfirmTokens(ttl=60),
            )

        serve.TERM_FACTORY = factory

    def tearDown(self):
        external_terminals.clear_cache()
        serve.term_shutdown()
        serve._term["mgr"] = None
        shutil.rmtree(self.audit_dir, ignore_errors=True)

    @classmethod
    def request(cls, method, path, body=None, token=True, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=15)
        h = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            h.setdefault("Content-Type", "application/json")
        if token and method != "GET" and getattr(cls, "token", None):
            h.setdefault("X-Dock-Token", cls.token)
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read().decode("utf-8", "replace")
        hdrs = dict(r.getheaders())
        c.close()
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = None
        return r.status, obj, hdrs

    def test_disabled_returns_404(self):
        serve.TERMINALS_ENABLED = False
        st, body, hdrs = self.request("GET", "/api/terminals/external")
        self.assertEqual((st, body["error"]), (404, "terminals_disabled"))
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        self.assertIn("default-src 'none'", hdrs.get("Content-Security-Policy", ""))
        st_post, body_post, _ = self.request("POST", "/api/terminals/external", {})
        self.assertEqual((st_post, body_post["error"]), (404, "terminals_disabled"))

    def test_enabled_200_headers_contract_405_and_403(self):
        fake_procs = [
            {"pid": 55001, "ppid": 1, "name": "pwsh", "owned": True, "ageSecs": 420, "title": r"C:\Users\bob\repo"},
            {"pid": 55002, "ppid": 1, "name": "claude", "owned": True, "ageSecs": 60, "title": "Claude token=ghp_" + "a" * 36},
        ]
        with mock.patch.object(external_terminals, "_raw_snapshot", return_value=fake_procs):
            st, body, hdrs = self.request("GET", "/api/terminals/external")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        self.assertIn("default-src 'none'", hdrs.get("Content-Security-Policy", ""))
        self.assertIn(body["os"], ("nt", "posix"))
        self.assertIn(body["platform"], ("windows", "macos", "linux"))
        self.assertEqual(set(body["hookHint"]), {"powershell", "zsh", "bash"})
        self.assertEqual([it["pid"] for it in body["items"]], [55002, 55001])
        self.assertEqual(body["items"][0]["kind"], "agent")
        self.assertNotIn("ghp_" + "a" * 36, body["items"][0]["title"])
        self.assertEqual(body["items"][1]["title"], r"~\repo")

        # 405 on all write methods
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            st_w, b_w, _ = self.request(method, "/api/terminals/external", {})
            self.assertEqual((st_w, b_w["error"]), (405, "method_not_allowed"), method)

        # 403 on bad Host, foreign Origin, cross-site Sec-Fetch-Site
        self.assertEqual(self.request("GET", "/api/terminals/external", headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.request("GET", "/api/terminals/external", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.request("GET", "/api/terminals/external", headers={"Host": "evil.example"})[0], 403)

    def test_managed_and_wrapped_pids_excluded_and_invalid_attach_pid_ignored(self):
        status_b = self.request("GET", "/api/terminals/status")[1]
        rid = status_b["repos"][0]["id"]

        # Launch a managed session (FakeBackend assigns pid=881001)
        st, launched, _ = self.request("POST", "/api/terminals", {"adapter": "shell:fake", "repo": rid})
        self.assertEqual(st, 201, launched)
        managed_sid = launched["session"]["id"]

        # Attach a wrapped session with valid pid=882002
        st, att1, _ = self.request("POST", "/api/terminals/attach", {
            "adapter": "wrap", "label": "pwsh", "cols": 100, "rows": 30, "pid": 882002,
        })
        self.assertEqual(st, 201, att1)
        wrap_sid = att1["sid"]

        # Invalid pid values on attach are gracefully ignored (still 201)
        for bad_pid in ("not-a-pid", -10, 0, True, None):
            st_bad, att_bad, _ = self.request("POST", "/api/terminals/attach", {
                "adapter": "wrap", "label": "bash", "pid": bad_pid,
            })
            self.assertEqual(st_bad, 201, (bad_pid, att_bad))
            self.request("POST", "/api/terminals/%s/detach" % att_bad["sid"], {"exit_code": 0})

        fake_procs = [
            {"pid": 881001, "ppid": 1, "name": "pwsh", "owned": True, "ageSecs": 10, "title": "managed"},
            {"pid": 882002, "ppid": 1, "name": "pwsh", "owned": True, "ageSecs": 20, "title": "wrapped"},
            {"pid": 882003, "ppid": 882002, "name": "claude", "owned": True, "ageSecs": 15, "title": "child of wrapped"},
            {"pid": 883003, "ppid": 1, "name": "pwsh", "owned": True, "ageSecs": 30, "title": "truly external"},
        ]
        with mock.patch.object(external_terminals, "_raw_snapshot", return_value=fake_procs):
            st, ext1, _ = self.request("GET", "/api/terminals/external")
            self.assertEqual(st, 200)
            self.assertEqual([it["pid"] for it in ext1["items"]], [883003])

            # Detach wrapped session & kill managed session -> PIDs are no longer excluded
            self.assertEqual(self.request("POST", "/api/terminals/%s/detach" % wrap_sid, {"exit_code": 0})[0], 200)
            self.assertEqual(self.request("POST", "/api/terminals/%s/kill" % managed_sid, {})[0], 200)
            st, ext2, _ = self.request("GET", "/api/terminals/external")
            self.assertEqual(st, 200)
            # 882002 is the tab that 882003 runs in, so only the agent is listed.
            self.assertEqual(sorted(it["pid"] for it in ext2["items"]), [881001, 882003, 883003])



class OrphanShellTests(unittest.TestCase):
    """Git Bash leaves shells behind whose starter has exited; they are not tabs."""

    def test_orphaned_bash_is_not_a_terminal(self):
        procs = [
            {"pid": 10, "ppid": 1, "name": "WindowsTerminal.exe"},
            {"pid": 20, "ppid": 10, "name": "bash.exe"},       # a real tab
            {"pid": 30, "ppid": 999, "name": "bash.exe"},      # starter gone
            {"pid": 31, "ppid": 30, "name": "bash.exe"},       # its child
            {"pid": 40, "ppid": 999, "name": "powershell.exe"},  # not a fork leftover
        ]
        hidden, _host = external_terminals._one_per_tab(procs)
        self.assertEqual(hidden, {30, 31})

if __name__ == "__main__":
    unittest.main()
