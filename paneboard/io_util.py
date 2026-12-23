"""Shared atomic private file writer (Python stdlib only, Windows + POSIX).

Every local Paneboard data/config/cache file written to disk goes through `atomic_write_bytes`:
- creates parent directory (mode 0700 where supported)
- opens a unique sibling temp file with O_CREAT | O_EXCL | O_BINARY (mode 0600)
- loops os.write() until all bytes are written
- optionally fsyncs and applies owner-only ACL on Windows
- atomically swaps into place with os.replace() (short retry on Windows reader contention)
"""
import os
import secrets
import time


def atomic_write_bytes(path, data, mode=0o600, fsync=True, restrict_acl=False):
    """Atomically write `data` (bytes) to `path` via a unique private temp file."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    tmp = "%s.%d.%s.tmp" % (path, os.getpid(), secrets.token_hex(6))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, mode)
    try:
        view = memoryview(data)
        off = 0
        total = len(data)
        while off < total:
            n = os.write(fd, view[off:])
            if n <= 0:
                raise OSError("short write")
            off += n
        if fsync:
            os.fsync(fd)
        if os.name == "posix":
            try:
                os.fchmod(fd, mode)
            except OSError:
                pass
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.close(fd)
    if restrict_acl and os.name == "nt":
        try:
            from . import safety  # noqa: PLC0415
            safety._restrict_acl(tmp)
        except Exception:  # noqa: BLE001
            pass
    try:
        for i in range(25):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if i == 24 or os.name != "nt":
                    raise
                time.sleep(0.01)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
