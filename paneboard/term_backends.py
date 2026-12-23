"""Terminal process backends and Windows Job Object containment (Python stdlib only; Python 3.9+).

Extracted from ``paneboard/sessions.py`` so process spawning, OS containment, and PTY/pipe
handling live in a dedicated module while ``paneboard.sessions`` re-exports every symbol for
100% backward compatibility.

POSIX PTY hardening:
  ``_PosixPtyProc`` uses ``subprocess.Popen(..., start_new_session=True, close_fds=True)``
  rather than ``preexec_fn``. In multithreaded servers (ThreadingHTTPServer + background
  readers), running Python bytecode in ``preexec_fn`` between ``fork()`` and ``exec()`` risks
  deadlocks on allocator or interpreter locks. ``start_new_session=True`` invokes ``setsid()``
  inside CPython's C ``_posixsubprocess`` path with zero Python execution in the child.
"""
from collections import deque
import os
import signal
import struct
import subprocess
import sys
import threading
import time

IS_WINDOWS = sys.platform.startswith("win")
WRAP_IN_MAX_ITEMS = 256
WRAP_IN_MAX_CHARS = 64 * 1024


class SessionError(Exception):
    """Refusal with a stable code and a suggested HTTP status for the server layer."""

    def __init__(self, code, message, status=400):
        Exception.__init__(self, message)
        self.code = code
        self.message = message
        self.status = status

    def as_dict(self):
        return {"ok": False, "error": self.code, "message": self.message}


# --------------------------------------------------------------------------------------------
# PTY availability
# --------------------------------------------------------------------------------------------
def _winpty():
    try:
        from winpty import PtyProcess  # optional dependency: pywinpty
        return PtyProcess
    except Exception:  # noqa: BLE001
        return None


def pty_available():
    if IS_WINDOWS:
        return _hook("_winpty")() is not None
    try:
        import pty  # noqa: F401
        import fcntl  # noqa: F401
        import termios  # noqa: F401
        return True
    except ImportError:
        return False


# --------------------------------------------------------------------------------------------
# Windows containment: one Job Object per session with KILL_ON_JOB_CLOSE. The job handle is never closed while
# this process lives, so when the server dies for ANY reason (crash, TerminateProcess, CTRL_BREAK, logoff) the
# OS closes the handle and kills every process in the job, grandchildren included. kill() uses
# TerminateJobObject (instant, whole tree); taskkill /T stays as the fallback when no job could be made.
# Known gap: a grandchild started in the few microseconds between CreateProcess and AssignProcessToJobObject
# is not in the job (Popen gives no CREATE_SUSPENDED hook).
# --------------------------------------------------------------------------------------------
_CONTAIN = {"problem": None}
_CONTAIN_LOCK = threading.Lock()


def containment_problem():
    with _CONTAIN_LOCK:
        return _CONTAIN["problem"]


def _set_contain_problem(msg):
    with _CONTAIN_LOCK:
        if _CONTAIN["problem"] is None:
            _CONTAIN["problem"] = msg


_K32 = None


def _k32():
    global _K32
    if _K32 is None:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
        k.SetInformationJobObject.restype = wintypes.BOOL
        k.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        k.AssignProcessToJobObject.restype = wintypes.BOOL
        k.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        k.TerminateJobObject.restype = wintypes.BOOL
        k.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k.CloseHandle.argtypes = (wintypes.HANDLE,)
        _K32 = k
    return _K32


def _make_kill_job():
    """A new Job Object that kills its processes when its last handle closes. None (and a problem note) on failure."""
    try:
        import ctypes
        from ctypes import wintypes
        k = _k32()

        class _Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class _Io(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

        class _Ext(ctypes.Structure):
            _fields_ = [("Basic", _Basic), ("Io", _Io), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        h = k.CreateJobObjectW(None, None)
        if not h:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
        info = _Ext()
        info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k.SetInformationJobObject(h, 9, ctypes.byref(info), ctypes.sizeof(info)):  # JobObjectExtendedLimitInformation
            err = ctypes.get_last_error()
            k.CloseHandle(h)
            raise OSError(err, "SetInformationJobObject failed")
        return h
    except Exception as e:  # noqa: BLE001
        _set_contain_problem("Windows job object unavailable (%s): child processes may outlive a crashed server."
                             % type(e).__name__)
        return None


def _contain(pid, popen=None):
    """Put a just-started child in its own kill-on-close job. Returns the job handle or None (best effort)."""
    if not IS_WINDOWS:
        return None
    job = _make_kill_job()
    if job is None:
        return None
    k = _k32()
    ph, opened = None, False
    try:
        ph = int(popen._handle) if popen is not None and getattr(popen, "_handle", None) else None
    except (TypeError, ValueError):
        ph = None
    if ph is None:
        ph = k.OpenProcess(0x0100 | 0x0001, False, int(pid))  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        opened = bool(ph)
    ok = bool(ph) and bool(k.AssignProcessToJobObject(job, ph))  # (hJob, hProcess)
    if opened:
        k.CloseHandle(ph)
    if not ok:
        if popen is not None and popen.poll() is not None:
            k.CloseHandle(job)  # it already exited: nothing to contain
            return None
        k.CloseHandle(job)
        _set_contain_problem("A terminal could not be added to a Windows job object: it may outlive a crashed server.")
        return None
    return job  # kept open while the session runs; released by _release_job once the session has exited


def _job_kill(job):
    try:
        return bool(job) and bool(_k32().TerminateJobObject(job, 1))
    except Exception:  # noqa: BLE001
        return False


def _job_close(job):
    try:
        return bool(job) and bool(_k32().CloseHandle(job))
    except Exception:  # noqa: BLE001
        return False


def _release_job(proc):
    """Close this session's own job handle, once, and only after its process has exited (KILL_ON_JOB_CLOSE then
    reaps any leftover grandchildren of THIS session; other sessions have their own jobs). Never while running."""
    job = getattr(proc, "job", None)
    if not job:
        return False
    try:
        if proc.poll() is None:
            return False
    except Exception:  # noqa: BLE001
        return False
    proc.job = None
    return _hook("_job_close")(job)


def _has_console():
    try:
        import ctypes
        return bool(ctypes.windll.kernel32.GetConsoleWindow())
    except Exception:  # noqa: BLE001
        return False


def _terminate_tree(pid, popen, force):
    if popen is not None and popen.poll() is not None:
        return
    if IS_WINDOWS:
        tk = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "taskkill.exe")
        if os.path.isfile(tk):
            try:
                subprocess.run([tk, "/T", "/F", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except (OSError, subprocess.SubprocessError):
                pass
        if popen is not None and popen.poll() is None:
            try:
                popen.kill()
            except OSError:
                pass
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL if force else signal.SIGTERM)
    except (OSError, ProcessLookupError):
        if popen is not None:
            try:
                popen.kill() if force else popen.terminate()
            except OSError:
                pass


# --------------------------------------------------------------------------------------------
# Process wrappers and backends
# --------------------------------------------------------------------------------------------
class _PipeProc:
    mode = "pipe"

    def __init__(self, argv, cwd, env):
        kw = {}
        if IS_WINDOWS:
            # New process group so CTRL_BREAK and taskkill /T reach the tree. CREATE_NO_WINDOW only when this
            # server has no console (pythonw/autostart): a console-less child cannot receive CTRL_BREAK.
            kw["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
                | (0 if _hook("_has_console")() else getattr(subprocess, "CREATE_NO_WINDOW", 0))
            )
        else:
            kw["start_new_session"] = True
        self.p = subprocess.Popen(list(argv), cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, bufsize=0, close_fds=True, **kw)
        self.pid = self.p.pid
        self.job = _hook("_contain")(self.pid, self.p)

    def read(self, n=4096):
        try:
            return self.p.stdout.read(n) or b""
        except (OSError, ValueError):
            return b""

    def write(self, data):
        self.p.stdin.write(data.encode("utf-8"))
        self.p.stdin.flush()

    def resize(self, cols, rows):
        return False

    def interrupt(self):
        """True when the interrupt was delivered. On Windows CTRL_BREAK needs this server to have a console
        (a pythonw / autostart server has none, and its children were started with CREATE_NO_WINDOW)."""
        try:
            if IS_WINDOWS:
                if not _hook("_has_console")():
                    return False
                os.kill(self.pid, signal.CTRL_BREAK_EVENT)
            else:
                os.killpg(os.getpgid(self.pid), signal.SIGINT)
            return True
        except (OSError, AttributeError, ValueError):
            return False

    def poll(self):
        return self.p.poll()

    def wait(self, timeout=None):
        try:
            return self.p.wait(timeout)
        except subprocess.TimeoutExpired:
            return None

    def terminate(self):
        if IS_WINDOWS and self.p.poll() is None and _hook("_job_kill")(self.job):
            return
        _hook("_terminate_tree")(self.pid, self.p, force=False)

    def kill(self):
        if IS_WINDOWS and self.p.poll() is None and _hook("_job_kill")(self.job):
            return
        _hook("_terminate_tree")(self.pid, self.p, force=True)

    def close(self):
        _hook("_release_job")(self)
        for f in (self.p.stdin, self.p.stdout):
            try:
                if f:
                    f.close()
            except OSError:
                pass


class _PosixPtyProc:
    """POSIX PTY process wrapper using ``start_new_session=True`` (no ``preexec_fn`` fork hazard)."""
    mode = "pty"

    def __init__(self, argv, cwd, env, cols, rows):
        import fcntl
        import pty
        import termios
        self._fcntl, self._termios = fcntl, termios
        self._fd_lock = threading.Lock()
        self.fd = None
        master, slave = pty.openpty()
        try:
            if hasattr(os, "set_inheritable"):
                try:
                    os.set_inheritable(master, False)
                except OSError:
                    pass
            self._set_size(master, cols, rows)
            # Use start_new_session=True (C-level setsid in _posixsubprocess) instead of preexec_fn
            # to avoid multithreaded fork-deadlock hazards in Python 3.9+ stdlib.
            self.p = subprocess.Popen(
                list(argv),
                cwd=cwd,
                env=env,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                close_fds=True,
                start_new_session=True,
            )
        except Exception:
            try:
                os.close(master)
            except OSError:
                pass
            raise
        finally:
            try:
                os.close(slave)
            except OSError:
                pass
        self.fd = master
        self.pid = self.p.pid

    def _set_size(self, fd, cols, rows):
        if fd is None or fd < 0:
            return
        try:
            self._fcntl.ioctl(fd, self._termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except OSError:
            pass

    def read(self, n=4096):
        fd = self.fd
        if fd is None or fd < 0:
            return b""
        try:
            return os.read(fd, n)
        except OSError:
            return b""  # EIO when the child side closes

    def write(self, data):
        fd = self.fd
        if fd is None or fd < 0:
            raise OSError("PTY master is closed")
        b = data.encode("utf-8")
        while b:
            k = os.write(fd, b)
            b = b[k:]

    def resize(self, cols, rows):
        fd = self.fd
        if fd is None or fd < 0:
            return False
        self._set_size(fd, cols, rows)
        return True

    def _has_ctty_pgrp(self, fd):
        try:
            return os.tcgetpgrp(fd) > 0
        except (OSError, AttributeError):
            return False

    def _isig_enabled(self, fd):
        try:
            attrs = self._termios.tcgetattr(fd)
            return bool(attrs[3] & self._termios.ISIG)
        except (OSError, IndexError, AttributeError):
            return False

    def interrupt(self):
        """Send Ctrl-C to the PTY; if canonical ISIG mode has no ctty pgrp, signal the session process group."""
        fd = self.fd
        if fd is not None and fd >= 0 and self._isig_enabled(fd) and not self._has_ctty_pgrp(fd):
            try:
                os.killpg(os.getpgid(self.pid), signal.SIGINT)
                return True
            except (OSError, AttributeError, ValueError):
                pass
        self.write("\x03")
        return True

    def poll(self):
        return self.p.poll()

    def wait(self, timeout=None):
        try:
            return self.p.wait(timeout)
        except subprocess.TimeoutExpired:
            return None

    def terminate(self):
        _hook("_terminate_tree")(self.pid, self.p, force=False)

    def kill(self):
        _hook("_terminate_tree")(self.pid, self.p, force=True)

    def close(self):
        with self._fd_lock:
            fd, self.fd = self.fd, None
        if fd is not None and fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


class _WinPtyProc:
    """pywinpty (ConPTY) wrapper. Exercised by hand on Windows 11 with pywinpty 3.1.2 (launch, read, send, resize,
    kill of the whole tree via the Job Object); not in CI, because pywinpty is optional (`paneboard[pty]`)."""
    mode = "pty"

    def __init__(self, argv, cwd, env, cols, rows, PtyProcess):
        self.p = PtyProcess.spawn(list(argv), cwd=cwd, env=env, dimensions=(rows, cols))
        self.pid = self.p.pid
        self.job = _hook("_contain")(self.pid, None)

    def read(self, n=4096):
        try:
            s = self.p.read(n)
        except EOFError:
            return b""
        except Exception:  # noqa: BLE001
            return b""
        return s.encode("utf-8") if isinstance(s, str) else (s or b"")

    def write(self, data):
        self.p.write(data)

    def resize(self, cols, rows):
        try:
            self.p.setwinsize(rows, cols)
            return True
        except Exception:  # noqa: BLE001
            return False

    def interrupt(self):
        self.write("\x03")

    def poll(self):
        try:
            return None if self.p.isalive() else (self.p.exitstatus if self.p.exitstatus is not None else 0)
        except Exception:  # noqa: BLE001
            return 0

    def wait(self, timeout=None):
        end = time.monotonic() + (timeout or 0)
        while self.poll() is None:
            if timeout is not None and time.monotonic() >= end:
                return None
            time.sleep(0.05)
        return self.poll()

    def terminate(self):
        if _hook("_job_kill")(self.job):
            return
        _hook("_terminate_tree")(self.pid, None, force=False)

    def kill(self):
        if _hook("_job_kill")(self.job):
            return
        try:
            self.p.terminate(force=True)
        except Exception:  # noqa: BLE001
            _hook("_terminate_tree")(self.pid, None, force=True)

    def close(self):
        _hook("_release_job")(self)
        try:
            self.p.close()
        except Exception:  # noqa: BLE001
            pass


class PipeBackend:
    mode = "pipe"

    def spawn(self, argv, cwd, env, cols=120, rows=32):
        return _PipeProc(argv, cwd, env)


class PtyBackend:
    mode = "pty"

    def spawn(self, argv, cwd, env, cols=120, rows=32):
        if IS_WINDOWS:
            cls = _hook("_winpty")()
            if cls is None:
                raise SessionError("pty_unavailable", "PTY mode on Windows needs the optional pywinpty package.", 500)
            return _WinPtyProc(argv, cwd, env, cols, rows, cls)
        return _PosixPtyProc(argv, cwd, env, cols, rows)


class _WrappedProc:
    """In-memory proc handle for `paneboard wrap` sessions: output arrives via push(), approved inputs queue for poll_in()."""
    mode = "pty"
    is_wrapped = True

    def __init__(self):
        self.pid = None
        self._lock = threading.Lock()
        self._writes = deque()
        self._writes_chars = 0
        self._resize = None
        self._kill = False
        self._exit_code = None
        self._done = threading.Event()

    def write(self, data):
        with self._lock:
            if self._exit_code is not None or self._kill:
                raise OSError("wrapped session is closed")
            if len(self._writes) >= WRAP_IN_MAX_ITEMS or self._writes_chars + len(data) > WRAP_IN_MAX_CHARS:
                raise OSError("wrapped input queue is full")
            self._writes.append(data)
            self._writes_chars += len(data)

    def resize(self, cols, rows):
        with self._lock:
            if self._exit_code is not None or self._kill:
                return False
            self._resize = [int(cols), int(rows)]
            return True

    def interrupt(self):
        try:
            self.write("\x03")
            return True
        except OSError:
            return False

    def poll(self):
        with self._lock:
            return self._exit_code

    def wait(self, timeout=None):
        self._done.wait(timeout)
        return self.poll()

    def terminate(self):
        with self._lock:
            self._kill = True
            self._writes.clear()
            self._writes_chars = 0
            if self._exit_code is None:
                self._exit_code = -15
        self._done.set()

    def kill(self):
        with self._lock:
            self._kill = True
            self._writes.clear()
            self._writes_chars = 0
            if self._exit_code is None:
                self._exit_code = -9
        self._done.set()

    def mark_exited(self, exit_code=None):
        with self._lock:
            if self._exit_code is None:
                self._exit_code = 0 if exit_code is None else int(exit_code)
            self._writes.clear()
            self._writes_chars = 0
        self._done.set()

    def drain_in(self):
        with self._lock:
            writes = list(self._writes)
            self._writes.clear()
            self._writes_chars = 0
            resize = self._resize
            self._resize = None
            kill = self._kill
        return {"writes": writes, "resize": resize, "kill": kill}

    def close(self):
        self._done.set()


class WrappedBackend:
    mode = "pty"

    def spawn(self, argv=None, cwd=None, env=None, cols=80, rows=24):
        return _WrappedProc()


def default_backend(mode="auto"):
    if mode == "pipe":
        return PipeBackend()
    if mode == "pty" or pty_available():
        return PtyBackend()
    return PipeBackend()


# Preserve monkeypatch compatibility when tests patch either paneboard.sessions.<name>
# or paneboard.term_backends.<name>.
_ORIG_HOOKS = {
    "_winpty": _winpty,
    "_has_console": _has_console,
    "_contain": _contain,
    "_job_kill": _job_kill,
    "_job_close": _job_close,
    "_release_job": _release_job,
    "_terminate_tree": _terminate_tree,
}


def _hook(name):
    cur = globals()[name]
    orig = _ORIG_HOOKS[name]
    if cur is not orig:
        return cur
    smod = sys.modules.get("paneboard.sessions")
    if smod is not None:
        sfn = getattr(smod, name, None)
        if sfn is not None and sfn is not orig:
            return sfn
    return cur
