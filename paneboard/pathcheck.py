"""Shared check for user-supplied local paths, done BEFORE any exists / isdir / git call on them.

Standard library only, no side effects on import. The textual checks below run first and never touch the
file system; only a path that passes them (a local, non-UNC path) is then resolved with os.path.realpath and
checked again, so an 8.3 short name (SSH~1), a junction or a symlink cannot point into a sensitive folder.

Why: on Windows, os.path.exists("\\\\host\\share") or `git -C //host/share` opens an SMB connection and
sends the user's NTLM credentials to that host. A local dashboard must never do that for a path that
came in over HTTP or from a config file. So a path is refused when it is:
  - not a string, empty, or longer than MAX_LEN
  - holding a NUL or other control character
  - a UNC / device / extended path (two leading slashes or backslashes: \\\\host\\share, //host/share,
    \\\\?\\C:\\..., \\\\.\\pipe\\...)
  - a file system root ("/", "C:\\") or inside a sensitive folder (~/.ssh, ~/.gnupg, ~/.aws, /etc,
    /private/etc, /proc, the Windows folder), checked on the typed path AND on its resolved real path
  - on Windows, holding a ":" after the drive letter (NTFS stream forms such as .ssh::$INDEX_ALLOCATION)
"""
import functools
import os
import re
import sys

MAX_LEN = 1024

_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_UNC = re.compile(r"^[\\/]{2}")
_DRIVE_ROOT = re.compile(r"^[a-z]:/?$")


class UnsafePath(ValueError):
    """Raised by check_local_path. .code is a short machine code, .message is safe to show."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# macOS (APFS/HFS+ default) and Windows file systems are case-insensitive: compare lower-cased there.
_FOLD_CASE = os.name == "nt" or sys.platform == "darwin"


def _norm(p):
    n = os.path.normcase(p).replace("\\", "/").rstrip("/") or "/"
    return n.lower() if _FOLD_CASE else n


def _sensitive_roots(home=None):
    h = home if home is not None else os.path.expanduser("~")
    # /private/etc is the real /etc on macOS; /proc/self/root/... reaches / on Linux.
    roots = ["/etc", "/private/etc", "/proc"]
    if h and h != "~":
        for sub in (".ssh", ".gnupg", ".aws"):
            roots.append(os.path.join(h, sub))
    win = os.environ.get("SystemRoot") or os.environ.get("windir") or ""
    roots.append(win or "C:\\Windows")
    if os.name == "nt":
        roots.append("C:\\Windows")
    return [_norm(r) for r in roots if r]


def _under(p, root):
    return p == root or p.startswith(root + "/")


def _strip_long_prefix(p):
    """realpath may return \\\\?\\C:\\... on Windows; keep the drive form. \\\\?\\UNC\\... stays as is (refused)."""
    if p.startswith("\\\\?\\") and len(p) > 6 and p[5] == ":":
        return p[4:]
    return p


@functools.lru_cache(maxsize=32)
def _real_roots_cached(roots):
    out = set(roots)
    for r in roots:
        if os.name == "nt" and r.startswith("/"):
            continue  # "/etc" is C:\\etc on Windows, not a system folder
        try:
            out.add(_norm(_strip_long_prefix(os.path.realpath(r))))
        except (OSError, ValueError):
            pass
    return out


def _real_roots(roots):
    return _real_roots_cached(tuple(roots))


def _refuse_sensitive(n, roots):
    if n == "/" or _DRIVE_ROOT.match(n.lower()):
        raise UnsafePath("sensitive_path", "A whole drive or file system root is not allowed. Pick a folder.")
    for root in roots:
        if _under(n, root):
            raise UnsafePath("sensitive_path", "That folder holds system or credential files and is not allowed.")


def check_local_path(raw, home=None):
    """Return the expanded absolute form of raw, or raise UnsafePath.

    UNC / device forms are refused before any disk access; only a local path is then resolved (realpath)."""
    if not isinstance(raw, str):
        raise UnsafePath("bad_path", "The path must be a text string.")
    if _CTRL.search(raw):
        raise UnsafePath("bad_path", "The path contains invalid characters.")
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1].strip()
    if not s:
        raise UnsafePath("bad_path", "Enter a local path.")
    if len(s) > MAX_LEN:
        raise UnsafePath("bad_path", "The path is too long.")
    if _UNC.match(s):
        raise UnsafePath("network_path", "Network (UNC) and device paths are not allowed. Use a local folder.")
    expanded = os.path.expanduser(s)
    if _UNC.match(expanded):
        raise UnsafePath("network_path", "Network (UNC) and device paths are not allowed. Use a local folder.")
    full = os.path.abspath(expanded)
    if _UNC.match(full):
        raise UnsafePath("network_path", "Network (UNC) and device paths are not allowed. Use a local folder.")
    if os.name == "nt" and ":" in full[2:]:
        # NTFS alternate stream / attribute forms (C:\\Users\\x\\.ssh::$INDEX_ALLOCATION) name the folder itself.
        # code sensitive_path (not bad_path) so callers that also accept URLs (https://...) fall through to them.
        raise UnsafePath("sensitive_path", "A ':' is only allowed after the drive letter. Use a plain folder path.")
    roots = _sensitive_roots(home)
    _refuse_sensitive(_norm(full), roots)
    # Second pass on the resolved path: 8.3 short names (SSH~1), junctions and symlinks. The path is local here
    # (UNC / device forms were refused above), so this cannot start an SMB lookup by itself.
    try:
        real = _strip_long_prefix(os.path.realpath(full))
    except (OSError, ValueError):
        real = full
    if _UNC.match(real):
        raise UnsafePath("network_path", "Network (UNC) and device paths are not allowed. Use a local folder.")
    _refuse_sensitive(_norm(real), _real_roots(roots))
    return full


def is_safe_local_path(raw, home=None):
    try:
        check_local_path(raw, home=home)
        return True
    except UnsafePath:
        return False
