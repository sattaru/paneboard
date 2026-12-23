"""Cross-platform thin PTY wrapper (`paneboard wrap <cmd...>`).

Runs any CLI (claude, agy, codex, gemini, shells, etc.) inside the user's normal
Windows Terminal or macOS/Linux Terminal while transparently mirroring output to a
running local Paneboard instance and accepting approved browser inputs/resizes/kills.

Design & safety invariants:
  - Pure Python stdlib on macOS/Linux (`pty`, `termios`, `tty`, `select`, `fcntl`, `SIGWINCH`).
  - Optional `pywinpty` ConPTY on Windows, with clean transparent subprocess fallback
    and a 1-line stderr notice when `pywinpty` is missing.
  - Loopback-only HTTP (`127.0.0.1` strictly hardcoded; ignores proxy env vars, never
    follows redirects, validates bridge port 1..65535, short socket timeout ~1.5s).
  - Never sends raw filesystem paths when cwd is not inside a tracked repo in `cfg.git_repos`.
  - Non-blocking bounded output queue: a slow, unreachable, or stopped Paneboard server
    NEVER stalls or crashes the wrapped command.
  - Always restores terminal attributes (`termios` / Windows console modes) and calls
    `/api/terminals/<sid>/detach` in `finally`, propagating the child's exit code.
"""
import codecs
import collections
import hashlib
import http.client
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time

from . import config

IS_WINDOWS = sys.platform.startswith("win")
WRAPPED_ENV = "PANEBOARD_WRAPPED"
BRIDGE_FILENAME = "paneboard-bridge.json"
BRIDGE_HOST = "127.0.0.1"
DEFAULT_TIMEOUT = 1.5
POLL_INTERVAL = 0.2
MAX_QUEUE_ITEMS = 64
MAX_QUEUE_BYTES = 256 * 1024
MAX_PUSH_JSON_BYTES = 12 * 1024  # safely below server TERM_MAX_BODY (16 KB)
MAX_BRIDGE_FILE_BYTES = 4096
MAX_RESPONSE_BYTES = 64 * 1024
MAX_CONSECUTIVE_ERRORS = 5
WIN_RESIZE_POLL = 0.25

_SID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _import_winpty():
    """Return `winpty.PtyProcess` when optional `pywinpty` is installed, else None."""
    try:
        from winpty import PtyProcess  # noqa: PLC0415
        return PtyProcess
    except Exception:  # noqa: BLE001
        return None


def has_winpty():
    """True when `pywinpty` can be imported."""
    return _import_winpty() is not None


def _valid_pid(pid):
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0


def is_already_wrapped(env=None):
    """True when already running inside a `paneboard wrap` session (infinite-recursion guard)."""
    src = os.environ if env is None else env
    return str(src.get(WRAPPED_ENV, "")).strip() == "1"


def _child_env(base=None):
    """Copy environment with `PANEBOARD_WRAPPED=1` set for the wrapped child process."""
    env = dict(os.environ if base is None else base)
    env[WRAPPED_ENV] = "1"
    return env


def _valid_port(port):
    return isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535


def _valid_token(token):
    return (isinstance(token, str) and 1 <= len(token) <= 512
            and bool(token.strip()) and not _CTRL_RE.search(token))


def _clamp_size(cols, rows):
    try:
        c = int(cols)
    except (TypeError, ValueError):
        c = 80
    try:
        r = int(rows)
    except (TypeError, ValueError):
        r = 24
    return max(20, min(500, c)), max(5, min(200, r))


def _terminal_size():
    try:
        sz = shutil.get_terminal_size((80, 24))
        return _clamp_size(sz.columns, sz.lines)
    except Exception:  # noqa: BLE001
        return 80, 24


def sanitize_label(label):
    """Sanitize a session label (strip control chars, clip to 60 chars)."""
    s = _CTRL_RE.sub(" ", str(label or "")).strip()
    return (s[:60] if s else "wrap")


def default_label(argv):
    """Derive a clean short label from the wrapped command basename."""
    if not argv:
        return "wrap"
    raw = str(argv[0]).rstrip("/\\")
    base = os.path.basename(raw) or "wrap"
    if IS_WINDOWS:
        low = base.lower()
        for ext in (".exe", ".cmd", ".bat"):
            if low.endswith(ext) and len(base) > len(ext):
                base = base[:-len(ext)]
                break
    return sanitize_label(base)


def repo_id_for_path(repo_path):
    """Compute the opaque repoId matching `paneboard.server.term_repos()`."""
    norm = os.path.normcase(os.path.abspath(repo_path))
    return "r" + hashlib.sha1(norm.encode("utf-8")).hexdigest()[:10]


def match_repo_id(cwd, git_repos):
    """Match `cwd` against `cfg.git_repos` and return the matching opaque repoId, or None.

    Never returns a raw path. If multiple configured repos are nested, the deepest match wins.
    """
    if not cwd or not git_repos:
        return None
    try:
        cwd_real = os.path.normcase(os.path.realpath(os.path.abspath(cwd)))
    except OSError:
        return None
    best_id = None
    best_len = -1
    for repo in git_repos:
        if not isinstance(repo, str) or not repo.strip():
            continue
        try:
            if not os.path.isdir(repo):
                continue
            repo_real = os.path.normcase(os.path.realpath(os.path.abspath(repo)))
            if os.path.commonpath([repo_real, cwd_real]) == repo_real:
                if len(repo_real) > best_len:
                    best_len = len(repo_real)
                    best_id = repo_id_for_path(repo)
        except (OSError, ValueError):
            continue
    return best_id


class BridgeInfo:
    """Validated local Paneboard bridge discovery record."""

    __slots__ = ("port", "token", "pid", "path")

    def __init__(self, port, token, pid=None, path=None):
        if not _valid_port(port):
            raise ValueError("bridge port must be an integer between 1 and 65535")
        if not _valid_token(token):
            raise ValueError("bridge token is invalid")
        self.port = port
        self.token = token
        self.pid = pid
        self.path = path


def _pid_alive_same_user(pid):
    """Best-effort check that `pid` is alive and belongs to the current user."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "posix":
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return False  # exists, owned by another user
        except ProcessLookupError:
            return False  # dead / stale bridge file
        except OSError:
            return False
    if IS_WINDOWS:
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
            k32.GetExitCodeProcess.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = (wintypes.HANDLE,)
            h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            try:
                code = wintypes.DWORD(0)
                return bool(k32.GetExitCodeProcess(h, ctypes.byref(code)) and code.value == 259)  # STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        except Exception:  # noqa: BLE001
            return False
    return True


def _load_bridge_file(path, verify_pid=False):
    """Read and strictly validate a `paneboard-bridge.json` file. Returns BridgeInfo or None."""
    if not path or not os.path.isfile(path) or os.path.islink(path):
        return None
    if os.name == "posix":
        try:
            st = os.lstat(path)
            if st.st_mode & 0o022:
                return None  # refuse group/world-writable bridge file
            if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
                return None  # refuse bridge file owned by another user
        except OSError:
            return None
    try:
        with open(path, "rb") as fh:
            raw = fh.read(MAX_BRIDGE_FILE_BYTES + 1)
        if not raw or len(raw) > MAX_BRIDGE_FILE_BYTES:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    port = data.get("port")
    token = data.get("token")
    pid = data.get("pid")
    if not _valid_port(port) or not _valid_token(token):
        return None
    if pid is not None and (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0):
        return None
    if verify_pid and pid is not None and not _pid_alive_same_user(pid):
        return None
    return BridgeInfo(port=port, token=token, pid=pid, path=path)


def discover_bridge(cfg=None, data_dir=None, verify_pid=False):
    """Locate and validate `<data_dir>/paneboard-bridge.json` without creating folders.

    Respects explicit `data_dir`, `PANEBOARD_DATA_DIR`, and `cfg.data_dir` strictly so tests
    and isolated configs never fall through to another directory.
    """
    if data_dir:
        return _load_bridge_file(os.path.join(data_dir, BRIDGE_FILENAME), verify_pid=verify_pid)
    cfg = cfg if cfg is not None else config.load()
    cands = config.data_dir_candidates(cfg)
    first_dir, first_src = cands[0]
    if first_src in ("env", "config"):
        return _load_bridge_file(os.path.join(first_dir, BRIDGE_FILENAME), verify_pid=verify_pid)
    search = [first_dir]
    if first_src == "platform":
        root = config.source_checkout_root()
        if root and root not in search:
            search.append(root)
    for folder in search:
        info = _load_bridge_file(os.path.join(folder, BRIDGE_FILENAME), verify_pid=verify_pid)
        if info is not None:
            return info
    return None


class BridgeClient:
    """Loopback-only HTTP client for the Paneboard wrap bridge.

    Always connects strictly to `127.0.0.1:<port>`, sends `X-Dock-Token`, never follows
    redirects, and uses a short socket timeout.
    """

    def __init__(self, port, token, timeout=DEFAULT_TIMEOUT):
        if not _valid_port(port):
            raise ValueError("bridge port must be an integer between 1 and 65535")
        if not _valid_token(token):
            raise ValueError("bridge token is invalid")
        self.host = BRIDGE_HOST
        self.port = port
        self.token = token
        self.timeout = float(timeout)
        self.sid = None
        self.last_status = None

    def _request(self, method, path, payload=None):
        """Send one HTTP/1.1 request to 127.0.0.1:<port>. Never follows redirects."""
        self.last_status = None
        headers = {
            "Host": "%s:%d" % (self.host, self.port),
            "X-Dock-Token": self.token,
            "Accept": "application/json",
            "Connection": "close",
        }
        body = None
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(body))
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            self.last_status = resp.status
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                return resp.status, None
            if not raw:
                return resp.status, {}
            try:
                return resp.status, json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return resp.status, None
        except (OSError, http.client.HTTPException):
            return None, None
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def attach(self, label, repo=None, cols=80, rows=24, pid=None, command=None):
        """Register this wrapped session with local Paneboard. Returns sid or None.
        command: the wrapped program's basename; the server picks the input-safety mode from it, not from label."""
        c, r = _clamp_size(cols, rows)
        payload = {
            "adapter": "wrap",
            "label": sanitize_label(label),
            "cols": c,
            "rows": r,
        }
        if isinstance(command, str) and command:
            payload["command"] = sanitize_label(command)
        if isinstance(repo, str) and repo:
            payload["repo"] = repo
        if _valid_pid(pid):
            payload["pid"] = pid
        status, data = self._request("POST", "/api/terminals/attach", payload)
        if status not in (200, 201) or not isinstance(data, dict):
            return None
        sid = data.get("sid")
        if not sid and isinstance(data.get("session"), dict):
            sid = data["session"].get("id")
        if not isinstance(sid, str) or not _SID_RE.match(sid):
            return None
        self.sid = sid
        return sid

    def push(self, data):
        """Push a UTF-8 output chunk to `/api/terminals/<sid>/push`. Returns True on 2xx."""
        if not self.sid or not isinstance(data, str) or not data:
            return False
        status, _ = self._request("POST", "/api/terminals/%s/push" % self.sid, {"data": data})
        return status is not None and 200 <= status < 300

    def poll_in(self):
        """Poll `/api/terminals/<sid>/poll_in` for browser inputs, resize, or kill signal."""
        if not self.sid:
            return None
        status, data = self._request("GET", "/api/terminals/%s/poll_in" % self.sid)
        if status != 200 or not isinstance(data, dict):
            return None
        raw_writes = data.get("writes")
        writes = [w for w in raw_writes if isinstance(w, str) and w] if isinstance(raw_writes, list) else []
        raw_resize = data.get("resize")
        resize = None
        if (isinstance(raw_resize, (list, tuple)) and len(raw_resize) == 2
                and all(isinstance(v, int) and not isinstance(v, bool) for v in raw_resize)):
            c, r = raw_resize
            if 20 <= c <= 500 and 5 <= r <= 200:
                resize = (c, r)
        kill = bool(data.get("kill"))
        return {"writes": writes, "resize": resize, "kill": kill}

    def detach(self, exit_code=None):
        """Notify Paneboard that this wrapped session exited. Best effort."""
        if not self.sid:
            return False
        code = exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None
        status, _ = self._request("POST", "/api/terminals/%s/detach" % self.sid, {"exit_code": code})
        return status is not None and 200 <= status < 300


def _split_for_push(text, max_json_bytes=MAX_PUSH_JSON_BYTES):
    """Split `text` into pieces whose `{"data": piece}` JSON encoding fits `max_json_bytes`."""
    if not text:
        return []
    if len(json.dumps({"data": text}, separators=(",", ":")).encode("utf-8")) <= max_json_bytes:
        return [text]
    pieces = []
    # Conservative initial step; binary-shrink if dense escaping (e.g. \u001b) exceeds budget.
    i, n = 0, len(text)
    while i < n:
        step = min(n - i, max(64, max_json_bytes // 6))
        while step > 1:
            cand = text[i:i + step]
            if len(json.dumps({"data": cand}, separators=(",", ":")).encode("utf-8")) <= max_json_bytes:
                break
            step //= 2
        pieces.append(text[i:i + step])
        i += step
    return pieces


class BridgeWorker:
    """Non-blocking background worker handling attach, batched push, poll_in, and detach."""

    def __init__(self, client, label, repo=None, cols=80, rows=24,
                 on_input=None, on_resize=None, on_kill=None,
                 poll_interval=POLL_INTERVAL,
                 max_queue_items=MAX_QUEUE_ITEMS,
                 max_queue_bytes=MAX_QUEUE_BYTES,
                 pid=None, command=None):
        self.client = client
        self.label = label
        self.command = command
        self.repo = repo
        self.cols, self.rows = _clamp_size(cols, rows)
        self.pid = pid if _valid_pid(pid) else None
        self.on_input = on_input
        self.on_resize = on_resize
        self.on_kill = on_kill
        self.poll_interval = float(poll_interval)
        self.max_queue_items = int(max_queue_items)
        self.max_queue_bytes = int(max_queue_bytes)

        self._cond = threading.Condition()
        self._queue = collections.deque()
        self._queue_bytes = 0
        self.dropped = 0
        self._stop = False
        self._exit_code = None
        self._connected = False
        self._attach_done = threading.Event()
        self._thread = None

    @property
    def connected(self):
        return self._connected

    @property
    def sid(self):
        return self.client.sid

    def start(self):
        """Start the background daemon thread."""
        self._thread = threading.Thread(target=self._run, name="paneboard-wrap-bridge", daemon=True)
        self._thread.start()
        return self

    def wait_attached(self, timeout=2.0):
        """Wait until the initial attach attempt completes (primarily for tests)."""
        self._attach_done.wait(timeout)
        return self._connected

    def enqueue(self, text):
        """Queue output text for pushing without ever blocking the caller.

        If the bounded queue is full (slow or dead server), oldest queued chunks are dropped.
        """
        if not text:
            return
        nbytes = len(text.encode("utf-8", "replace"))
        with self._cond:
            if self._stop or (self._attach_done.is_set() and not self._connected):
                return
            self._queue.append((text, nbytes))
            self._queue_bytes += nbytes
            while (len(self._queue) > self.max_queue_items
                   or (self._queue_bytes > self.max_queue_bytes and len(self._queue) > 1)):
                _, old_b = self._queue.popleft()
                self._queue_bytes -= old_b
                self.dropped += 1
            self._cond.notify()

    def _drain_pending(self):
        with self._cond:
            if not self._queue:
                return ""
            parts = []
            while self._queue:
                txt, nb = self._queue.popleft()
                self._queue_bytes -= nb
                parts.append(txt)
            return "".join(parts)

    def _flush_text(self, text):
        """Push text in body-size-safe batches. Returns (ok, fatal)."""
        for piece in _split_for_push(text):
            ok = self.client.push(piece)
            if not ok:
                fatal = self.client.last_status in (401, 403, 404)
                return False, fatal
        return True, False

    def _run(self):
        if self.command:
            sid = self.client.attach(self.label, repo=self.repo, cols=self.cols, rows=self.rows, pid=self.pid,
                                     command=self.command)
        else:
            sid = self.client.attach(self.label, repo=self.repo, cols=self.cols, rows=self.rows, pid=self.pid)
        if not sid:
            with self._cond:
                self._connected = False
                self._queue.clear()
                self._queue_bytes = 0
                self._attach_done.set()
            return
        with self._cond:
            self._connected = True
            self._attach_done.set()

        failures = 0
        last_poll = 0.0
        kill_delivered = False

        while True:
            pending = self._drain_pending()
            if pending:
                ok, fatal = self._flush_text(pending)
                if ok:
                    failures = 0
                else:
                    failures += 1
                    if fatal or failures >= MAX_CONSECUTIVE_ERRORS:
                        self._connected = False
                        break

            now = time.monotonic()
            if now - last_poll >= self.poll_interval:
                last_poll = now
                res = self.client.poll_in()
                if res is None:
                    failures += 1
                    if self.client.last_status in (401, 403, 404) or failures >= MAX_CONSECUTIVE_ERRORS:
                        self._connected = False
                        break
                else:
                    failures = 0
                    for w in res["writes"]:
                        if self.on_input:
                            try:
                                self.on_input(w)
                            except Exception:  # noqa: BLE001
                                pass
                    if res["resize"] and self.on_resize:
                        try:
                            self.on_resize(res["resize"][0], res["resize"][1])
                        except Exception:  # noqa: BLE001
                            pass
                    if res["kill"] and not kill_delivered:
                        kill_delivered = True
                        if self.on_kill:
                            try:
                                self.on_kill()
                            except Exception:  # noqa: BLE001
                                pass

            with self._cond:
                if self._stop:
                    break
                if self._queue:
                    continue
                wait_s = max(0.01, self.poll_interval - (time.monotonic() - last_poll))
                self._cond.wait(timeout=wait_s)
                if self._stop:
                    break

        if self._connected:
            # One quick best-effort flush of tail output before detaching.
            tail = self._drain_pending()
            if tail:
                try:
                    self._flush_text(tail)
                except Exception:  # noqa: BLE001
                    pass
            try:
                self.client.detach(exit_code=self._exit_code)
            except Exception:  # noqa: BLE001
                pass
            self._connected = False

    def close(self, exit_code=None, join_timeout=1.5):
        """Signal shutdown, send detach with `exit_code`, and join briefly."""
        with self._cond:
            self._exit_code = exit_code
            self._stop = True
            self._cond.notify_all()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=join_timeout)


def _resolve_argv(argv):
    """Resolve `argv[0]` via PATH (needed on Windows for `.cmd`/`.bat` shims like `claude.cmd`)."""
    out = [str(a) for a in argv]
    if not out:
        return out
    cmd = out[0]
    if os.path.sep not in cmd and (os.path.altsep is None or os.path.altsep not in cmd):
        found = shutil.which(cmd)
        if found:
            out[0] = found
    return out


def _normalize_returncode(rc):
    if rc is None:
        return 0
    if not IS_WINDOWS and rc < 0:
        return 128 + abs(rc)
    return int(rc)


def _run_transparent(argv, stderr=None, env=None):
    """Run `argv` directly inheriting stdio, forwarding Ctrl-C naturally and returning exit code."""
    err = stderr or sys.stderr
    run_env = _child_env() if env is None else env
    try:
        proc = subprocess.Popen(argv, env=run_env)
    except FileNotFoundError:
        print("paneboard wrap: command not found: %s" % argv[0], file=err)
        return 127
    except PermissionError:
        print("paneboard wrap: permission denied: %s" % argv[0], file=err)
        return 126
    except OSError as exc:
        print("paneboard wrap: failed to launch %s: %s" % (argv[0], exc), file=err)
        return 126
    while True:
        try:
            rc = proc.wait()
            return _normalize_returncode(rc)
        except KeyboardInterrupt:
            # Child shares the terminal/console and receives SIGINT directly; keep waiting.
            if proc.poll() is not None:
                return _normalize_returncode(proc.returncode)


def _write_all_fd(fd, data):
    view = memoryview(data)
    written = 0
    while written < len(view):
        try:
            n = os.write(fd, view[written:])
            if n <= 0:
                break
            written += n
        except InterruptedError:
            continue
        except OSError:
            break


def _set_posix_winsize(fd, cols, rows):
    import fcntl  # noqa: PLC0415
    import termios  # noqa: PLC0415
    c, r = _clamp_size(cols, rows)
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", r, c, 0, 0))
    except OSError:
        pass


def _run_posix_pty(argv, bridge_info, label, repo_id, stderr=None, command=None):
    """Run `argv` under a stdlib POSIX PTY, bridging output/input to local Paneboard."""
    import fcntl  # noqa: PLC0415
    import pty  # noqa: PLC0415
    import select  # noqa: PLC0415
    import termios  # noqa: PLC0415
    import tty  # noqa: PLC0415

    err = stderr or sys.stderr
    cols, rows = _terminal_size()
    master_fd, slave_fd = pty.openpty()
    _set_posix_winsize(master_fd, cols, rows)

    def _child_setup():
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    try:
        proc = subprocess.Popen(
            argv,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=_child_env(),
            close_fds=True,
            preexec_fn=_child_setup,
        )
    except FileNotFoundError:
        os.close(master_fd)
        print("paneboard wrap: command not found: %s" % argv[0], file=err)
        return 127
    except PermissionError:
        os.close(master_fd)
        print("paneboard wrap: permission denied: %s" % argv[0], file=err)
        return 126
    except OSError as exc:
        os.close(master_fd)
        print("paneboard wrap: failed to launch %s: %s" % (argv[0], exc), file=err)
        return 126
    finally:
        try:
            os.close(slave_fd)
        except OSError:
            pass

    write_lock = threading.Lock()
    master_closed = threading.Event()

    def _write_master(raw_bytes):
        if master_closed.is_set() or not raw_bytes:
            return
        with write_lock:
            if not master_closed.is_set():
                _write_all_fd(master_fd, raw_bytes)

    def _on_input(text):
        _write_master(text.encode("utf-8", "replace"))

    def _on_resize(c, r):
        if not master_closed.is_set():
            with write_lock:
                if not master_closed.is_set():
                    _set_posix_winsize(master_fd, c, r)

    def _on_kill():
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
        def _escalate():
            time.sleep(2.0)
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
        threading.Thread(target=_escalate, daemon=True).start()

    child_pid = getattr(proc, "pid", None)
    client = BridgeClient(bridge_info.port, bridge_info.token)
    worker = BridgeWorker(
        client,
        label=label,
        command=command or default_label(argv),
        repo=repo_id,
        cols=cols,
        rows=rows,
        on_input=_on_input,
        on_resize=_on_resize,
        on_kill=_on_kill,
        pid=child_pid if _valid_pid(child_pid) else os.getpid(),
    )
    worker.start()

    stdin_fd = None
    stdout_fd = 1
    try:
        stdin_fd = sys.stdin.fileno()
    except (OSError, ValueError, AttributeError):
        stdin_fd = None
    try:
        stdout_fd = sys.stdout.fileno()
    except (OSError, ValueError, AttributeError):
        stdout_fd = 1

    old_tty = None
    if stdin_fd is not None and os.isatty(stdin_fd):
        try:
            old_tty = termios.tcgetattr(stdin_fd)
            tty.setraw(stdin_fd)
        except termios.error:
            old_tty = None

    old_winch = None
    winch_installed = False
    if hasattr(signal, "SIGWINCH") and threading.current_thread() is threading.main_thread():
        def _handle_winch(_signum, _frame):
            c, r = _terminal_size()
            _on_resize(c, r)
        try:
            old_winch = signal.getsignal(signal.SIGWINCH)
            signal.signal(signal.SIGWINCH, _handle_winch)
            winch_installed = True
        except (OSError, ValueError):
            winch_installed = False

    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    exit_code = None
    stdin_open = stdin_fd is not None and stdin_fd >= 0

    try:
        while True:
            rlist = [master_fd]
            if stdin_open:
                rlist.append(stdin_fd)
            try:
                ready, _, _ = select.select(rlist, [], [], 0.1)
            except InterruptedError:
                continue
            except (OSError, ValueError):
                break

            if master_fd in ready:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                _write_all_fd(stdout_fd, chunk)
                text = decoder.decode(chunk)
                if text:
                    worker.enqueue(text)

            if stdin_open and stdin_fd in ready:
                try:
                    inp = os.read(stdin_fd, 4096)
                except OSError:
                    stdin_open = False
                    continue
                if not inp:
                    stdin_open = False
                else:
                    _write_master(inp)

            if not ready and proc.poll() is not None:
                # Drain any remaining buffered output before closing.
                while True:
                    try:
                        r2, _, _ = select.select([master_fd], [], [], 0.0)
                    except (OSError, ValueError):
                        break
                    if not r2:
                        break
                    try:
                        chunk = os.read(master_fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    _write_all_fd(stdout_fd, chunk)
                    text = decoder.decode(chunk)
                    if text:
                        worker.enqueue(text)
                break

        tail = decoder.decode(b"", final=True)
        if tail:
            worker.enqueue(tail)
        exit_code = _normalize_returncode(proc.wait())
        return exit_code
    finally:
        master_closed.set()
        if winch_installed:
            try:
                signal.signal(signal.SIGWINCH, old_winch)
            except (OSError, ValueError):
                pass
        if old_tty is not None and stdin_fd is not None:
            try:
                termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_tty)
            except termios.error:
                pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        worker.close(exit_code=exit_code)


class _WinConsoleRaw:
    """Context manager enabling Windows raw VT input/output when attached to a real console."""

    _STD_INPUT_HANDLE = -10
    _STD_OUTPUT_HANDLE = -11
    _ENABLE_PROCESSED_INPUT = 0x0001
    _ENABLE_LINE_INPUT = 0x0002
    _ENABLE_ECHO_INPUT = 0x0004
    _ENABLE_VIRTUAL_TERMINAL_INPUT = 0x0200
    _ENABLE_PROCESSED_OUTPUT = 0x0001
    _ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004

    def __init__(self):
        self._k32 = None
        self._h_in = None
        self._h_out = None
        self._old_in = None
        self._old_out = None

    def __enter__(self):
        if not IS_WINDOWS:
            return self
        try:
            import ctypes  # noqa: PLC0415
            from ctypes import wintypes  # noqa: PLC0415
            k32 = ctypes.windll.kernel32
            self._k32 = k32
            h_in = k32.GetStdHandle(self._STD_INPUT_HANDLE)
            h_out = k32.GetStdHandle(self._STD_OUTPUT_HANDLE)
            in_mode = wintypes.DWORD()
            out_mode = wintypes.DWORD()
            if h_in and k32.GetConsoleMode(h_in, ctypes.byref(in_mode)):
                self._h_in = h_in
                self._old_in = in_mode.value
                raw_in = (in_mode.value & ~(self._ENABLE_LINE_INPUT | self._ENABLE_ECHO_INPUT | self._ENABLE_PROCESSED_INPUT))
                raw_in |= self._ENABLE_VIRTUAL_TERMINAL_INPUT
                k32.SetConsoleMode(h_in, raw_in)
            if h_out and k32.GetConsoleMode(h_out, ctypes.byref(out_mode)):
                self._h_out = h_out
                self._old_out = out_mode.value
                k32.SetConsoleMode(
                    h_out,
                    out_mode.value | self._ENABLE_PROCESSED_OUTPUT | self._ENABLE_VIRTUAL_TERMINAL_PROCESSING,
                )
        except Exception:  # noqa: BLE001
            pass
        return self

    def __exit__(self, *_exc):
        if self._k32 is None:
            return
        try:
            if self._h_in is not None and self._old_in is not None:
                self._k32.SetConsoleMode(self._h_in, self._old_in)
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._h_out is not None and self._old_out is not None:
                self._k32.SetConsoleMode(self._h_out, self._old_out)
        except Exception:  # noqa: BLE001
            pass


def _run_winpty(argv, bridge_info, label, repo_id, pty_cls, stderr=None, command=None):
    """Run `argv` under Windows ConPTY (`pywinpty`), bridging output/input to local Paneboard."""
    err = stderr or sys.stderr
    cols, rows = _terminal_size()
    child_env = _child_env()
    try:
        try:
            proc = pty_cls.spawn(list(argv), cwd=os.getcwd(), env=child_env, dimensions=(rows, cols))
        except TypeError:
            # Compatibility with minimal mock/older spawn(argv, cwd=..., dimensions=...) signatures.
            prev_wrapped = os.environ.get(WRAPPED_ENV)
            os.environ[WRAPPED_ENV] = "1"
            try:
                proc = pty_cls.spawn(list(argv), cwd=os.getcwd(), dimensions=(rows, cols))
            finally:
                if prev_wrapped is None:
                    os.environ.pop(WRAPPED_ENV, None)
                else:
                    os.environ[WRAPPED_ENV] = prev_wrapped
    except FileNotFoundError:
        print("paneboard wrap: command not found: %s" % argv[0], file=err)
        return 127
    except OSError as exc:
        print("paneboard wrap: failed to launch %s: %s" % (argv[0], exc), file=err)
        return 126
    except Exception as exc:  # noqa: BLE001
        print("paneboard wrap: ConPTY failed to start %s: %s" % (argv[0], exc), file=err)
        return 126

    write_lock = threading.Lock()
    done = threading.Event()

    def _on_input(text):
        if done.is_set() or not text:
            return
        with write_lock:
            if not done.is_set():
                try:
                    proc.write(text)
                except Exception:  # noqa: BLE001
                    pass

    def _on_resize(c, r):
        if done.is_set():
            return
        c, r = _clamp_size(c, r)
        with write_lock:
            if not done.is_set():
                try:
                    proc.setwinsize(r, c)
                except Exception:  # noqa: BLE001
                    pass

    def _on_kill():
        try:
            proc.terminate(force=True)
        except Exception:  # noqa: BLE001
            pass

    child_pid = getattr(proc, "pid", None)
    client = BridgeClient(bridge_info.port, bridge_info.token)
    worker = BridgeWorker(
        client,
        label=label,
        command=command or default_label(argv),
        repo=repo_id,
        cols=cols,
        rows=rows,
        on_input=_on_input,
        on_resize=_on_resize,
        on_kill=_on_kill,
        pid=child_pid if _valid_pid(child_pid) else os.getpid(),
    )
    worker.start()

    def _read_output():
        out_buf = getattr(sys.stdout, "buffer", None)
        while not done.is_set():
            try:
                chunk = proc.read(4096)
            except EOFError:
                break
            except Exception:  # noqa: BLE001
                break
            if not chunk:
                if not proc.isalive():
                    break
                time.sleep(0.01)
                continue
            if isinstance(chunk, bytes):
                raw = chunk
                text = chunk.decode("utf-8", "replace")
            else:
                text = str(chunk)
                raw = text.encode("utf-8", "replace")
            try:
                if out_buf is not None:
                    out_buf.write(raw)
                    out_buf.flush()
                else:
                    sys.stdout.write(text)
                    sys.stdout.flush()
            except OSError:
                pass
            worker.enqueue(text)
        done.set()

    def _read_stdin():
        try:
            stdin_fd = sys.stdin.fileno()
        except (OSError, ValueError, AttributeError):
            return
        if stdin_fd < 0:
            return
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        while not done.is_set():
            try:
                raw = os.read(stdin_fd, 256)
            except OSError:
                break
            if not raw:
                break
            txt = dec.decode(raw)
            if txt:
                _on_input(txt)

    exit_code = None
    with _WinConsoleRaw():
        t_out = threading.Thread(target=_read_output, name="paneboard-wrap-out", daemon=True)
        t_out.start()
        if getattr(sys.stdin, "isatty", lambda: False)():
            t_in = threading.Thread(target=_read_stdin, name="paneboard-wrap-in", daemon=True)
            t_in.start()
        last_size = (cols, rows)
        try:
            while not done.is_set():
                try:
                    alive = proc.isalive()
                except Exception:  # noqa: BLE001
                    alive = False
                if not alive:
                    break
                cur_size = _terminal_size()
                if cur_size != last_size:
                    last_size = cur_size
                    _on_resize(cur_size[0], cur_size[1])
                done.wait(timeout=WIN_RESIZE_POLL)
            t_out.join(timeout=1.0)
            done.set()
            try:
                st = proc.exitstatus
            except Exception:  # noqa: BLE001
                st = 0
            exit_code = int(st) if isinstance(st, int) and not isinstance(st, bool) else 0
            return exit_code
        finally:
            done.set()
            try:
                proc.close()
            except Exception:  # noqa: BLE001
                pass
            worker.close(exit_code=exit_code)


def wrap_command(argv, label=None, no_bridge=False, cfg=None, data_dir=None, stderr=None):
    """Run `argv` wrapped with optional live Paneboard bridge mirroring. Returns child exit code."""
    err = stderr or sys.stderr
    if not argv:
        print("paneboard wrap: missing command", file=err)
        return 2

    sess_label = sanitize_label(label) if label else default_label(argv)
    cmd_base = default_label(argv)  # the real program; --label is display text only
    exec_argv = _resolve_argv(argv)

    # Infinite-recursion guard: never double-wrap if already inside a wrapped session.
    if is_already_wrapped():
        return _run_transparent(exec_argv, stderr=err)

    bridge_info = None
    repo_id = None
    if not no_bridge:
        cfg = cfg if cfg is not None else config.load()
        bridge_info = discover_bridge(cfg=cfg, data_dir=data_dir, verify_pid=True)
        if bridge_info is not None:
            repo_id = match_repo_id(os.getcwd(), cfg.git_repos)

    if bridge_info is None:
        return _run_transparent(exec_argv, stderr=err)

    if IS_WINDOWS:
        pty_cls = _import_winpty()
        if pty_cls is None:
            print(
                'paneboard wrap: pywinpty is not installed; running without PTY mirroring '
                '(install with: pip install "paneboard[pty]").',
                file=err,
            )
            return _run_transparent(exec_argv, stderr=err)
        return _run_winpty(exec_argv, bridge_info, sess_label, repo_id, pty_cls, stderr=err, command=cmd_base)

    return _run_posix_pty(exec_argv, bridge_info, sess_label, repo_id, stderr=err, command=cmd_base)
