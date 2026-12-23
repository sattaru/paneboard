"""Local file store for the Paneboard state (dock-data.local.json). Python 3 stdlib only.

File shape: {"version": 1, "rev": <int>, "updatedAt": <ISO>, "state": <Paneboard state object>}.
Plain JSON on disk (NOT encrypted); kept out of Git via .gitignore. State contents are never logged.
"""
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

from . import io_util

MAX_STATE_BYTES = 2 * 1024 * 1024
BACKUP_INTERVAL = 300  # seconds: rotate at most once per 5 minutes so backups differ
BACKUPS = 3


class StateError(Exception):
    def __init__(self, code, message):
        super().__init__(code)
        self.code, self.message = code, message


class Conflict(Exception):
    def __init__(self, rev, state, updated_at):
        super().__init__("conflict")
        self.rev, self.state, self.updated_at = rev, state, updated_at


def valid_state(s):
    return isinstance(s, dict) and isinstance(s.get("tasks"), list) and isinstance(s.get("ui"), dict)


class StateStore:
    def __init__(self, path, backup_interval=BACKUP_INTERVAL):
        self.path = path
        self.backup_interval = backup_interval
        self.lock = threading.Lock()
        self._ign = (0.0, False)

    # -- reading
    def _read_one(self, path):
        """Return (rev, updatedAt, state) or None when `path` is missing or invalid."""
        try:
            with open(path, "rb") as fh:
                d = json.loads(fh.read().decode("utf-8"))
            rev = d.get("rev") if isinstance(d, dict) else None
            if isinstance(rev, int) and not isinstance(rev, bool) and valid_state(d.get("state")):
                return rev, str(d.get("updatedAt") or ""), d["state"]
        except (OSError, ValueError, UnicodeDecodeError):
            pass
        return None

    def _read(self):
        """Return (rev, updatedAt, state), falling back to .bak1..3 if the primary file is corrupted."""
        primary = self._read_one(self.path)
        if primary is not None:
            return primary
        if os.path.exists(self.path):
            # Primary exists on disk but is corrupt/truncated: recover from the newest valid backup
            # rather than resetting to rev=0 and overwriting healthy backups on the next save.
            for i in range(1, BACKUPS + 1):
                bak = self._read_one("%s.bak%d" % (self.path, i))
                if bak is not None:
                    return bak
        return 0, "", None

    def get(self):
        with self.lock:
            rev, at, st = self._read()
        return {"rev": rev, "updatedAt": at or None, "state": st, "storage": self.storage()}

    def rev(self):
        with self.lock:
            return self._read()[0]

    # -- writing
    def put(self, base_rev, state):
        if not isinstance(base_rev, int) or isinstance(base_rev, bool) or base_rev < 0:
            raise StateError("bad_request", "baseRev must be a non-negative integer.")
        if not valid_state(state):
            raise StateError("bad_state", "State must be an object with a tasks list and a ui object.")
        with self.lock:
            rev, at, cur = self._read()
            if base_rev != rev:
                raise Conflict(rev, cur, at or None)
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            data = json.dumps({"version": 1, "rev": rev + 1, "updatedAt": now, "state": state},
                              ensure_ascii=False).encode("utf-8")
            if len(data) > MAX_STATE_BYTES:
                raise StateError("too_large", "State is too large.")
            self._rotate()
            self._atomic_write(data)
            return rev + 1, now

    def _atomic_write(self, data):
        io_util.atomic_write_bytes(self.path, data, mode=0o600, fsync=True)

    def _rotate(self):
        if not os.path.exists(self.path):
            return
        # Never rotate a corrupt primary file over healthy backups.
        if self._read_one(self.path) is None:
            return
        b1 = self.path + ".bak1"
        try:
            if os.path.exists(b1) and time.time() - os.path.getmtime(b1) < self.backup_interval:
                return
            for i in range(BACKUPS, 1, -1):
                src = "%s.bak%d" % (self.path, i - 1)
                if os.path.exists(src):
                    os.replace(src, "%s.bak%d" % (self.path, i))
            with open(self.path, "rb") as fh:
                raw = fh.read(MAX_STATE_BYTES + 1)
            io_util.atomic_write_bytes(b1, raw, mode=0o600, fsync=False)
        except OSError:
            pass  # a failed backup must not block saving

    # -- info
    def storage(self):
        t = time.time()
        with self.lock:
            ign_ts, ign_val = self._ign
        if t - ign_ts > 30:
            ign_val = self._git_ignored()
            with self.lock:
                self._ign = (t, ign_val)
        return {"file": os.path.basename(self.path), "gitignored": ign_val, "encrypted": False}

    def _git_ignored(self):
        try:
            kw = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if sys.platform == "win32" else {}
            r = subprocess.run(["git", "check-ignore", "-q", os.path.basename(self.path)],
                               cwd=os.path.dirname(os.path.abspath(self.path)),
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, **kw)
            return r.returncode == 0
        except Exception:  # noqa: BLE001
            return False
