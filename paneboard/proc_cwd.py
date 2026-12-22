"""Read-only lookup of a process's current folder, and the git repo that folder belongs to.

Used by the Live view to say which repo an external terminal is working in. It only reads,
only for processes of the current user, and any failure returns "" (never raises).
"""
import os
import subprocess
import sys
import threading
import time

from .repo_identity import worktree_info

MAX_UP = 12
WHERE_TTL = 15.0      # seconds a terminal's folder lookup is reused (the live view polls every few seconds)
WORKSPACE_TTL = 60.0  # seconds a "holds several repos" answer is reused
# These shells keep their start folder in the process even after Set-Location, so it would be wrong to show.
CWD_NOT_TRACKED = frozenset({"powershell", "pwsh"})
_cache_lock = threading.Lock()
_where_cache = {}
_ws_cache = {}


def _win_cwd(pid):
    import ctypes
    from ctypes import wintypes
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        return ""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    nt = ctypes.WinDLL("ntdll")
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.ReadProcessMemory.argtypes = (wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t))
    k32.ReadProcessMemory.restype = wintypes.BOOL
    k32.IsWow64Process.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
    nt.NtQueryInformationProcess.argtypes = (wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG))
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    h = k32.OpenProcess(0x0400 | 0x0010, False, int(pid))  # QUERY_INFORMATION | VM_READ
    if not h:
        return ""
    try:
        wow = wintypes.BOOL(0)
        if not k32.IsWow64Process(h, ctypes.byref(wow)) or wow.value:
            return ""  # 32-bit process: different layout, skip
        pbi = (ctypes.c_void_p * 6)()
        ret = wintypes.ULONG(0)
        if nt.NtQueryInformationProcess(h, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret)) != 0 or not pbi[1]:
            return ""

        def read(addr, n):
            buf = ctypes.create_string_buffer(n)
            got = ctypes.c_size_t(0)
            if not k32.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, n, ctypes.byref(got)) or got.value != n:
                return None
            return buf.raw

        pp = read(pbi[1] + 0x20, 8)  # PEB.ProcessParameters
        if not pp:
            return ""
        us = read(int.from_bytes(pp, "little") + 0x38, 16)  # CurrentDirectory.DosPath (UNICODE_STRING)
        if not us:
            return ""
        length = int.from_bytes(us[0:2], "little")
        ptr = int.from_bytes(us[8:16], "little")
        if not ptr or length <= 0 or length > 4096:
            return ""
        raw = read(ptr, length)
        return raw.decode("utf-16-le", "ignore") if raw else ""
    finally:
        k32.CloseHandle(h)


def process_cwd(pid):
    """Current folder of a process, or "" when it cannot be read."""
    try:
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            return ""
        if sys.platform == "win32":
            p = _win_cwd(pid)
        elif sys.platform.startswith("linux"):
            p = os.readlink("/proc/%d/cwd" % pid)
            if p.endswith(" (deleted)"):
                p = p[: -len(" (deleted)")]
        else:
            out = subprocess.run(["lsof", "-a", "-d", "cwd", "-Fn", "-p", str(pid)], capture_output=True, text=True, timeout=2).stdout
            p = next((ln[1:] for ln in out.splitlines() if ln.startswith("n")), "")
        p = p.strip().rstrip("\\/") if len(p.strip()) > 3 else p.strip()
        return p if p and os.path.isabs(p) else ""
    except Exception:  # noqa: BLE001
        return ""


def repo_root(path):
    """Nearest folder at or above `path` that holds a .git entry, or ""."""
    try:
        cur = os.path.abspath(path)
        for _ in range(MAX_UP):
            if os.path.exists(os.path.join(cur, ".git")):
                return cur
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    except Exception:  # noqa: BLE001
        pass
    return ""


def holds_several_repos(root, limit=300):
    """True when `root` is a workspace folder: two or more of its sub-folders are repos themselves."""
    now = time.monotonic()
    with _cache_lock:
        hit = _ws_cache.get(root)
        if hit and now - hit[0] < WORKSPACE_TTL:
            return hit[1]
    res = _count_child_repos(root, limit) >= 2
    with _cache_lock:
        if len(_ws_cache) > 200:
            _ws_cache.clear()
        _ws_cache[root] = (now, res)
    return res


def child_repos(root, limit=300):
    """Names of the sub-folders of `root` that are git repos (sorted, read-only)."""
    names = []
    try:
        with os.scandir(root) as it:
            for i, e in enumerate(it):
                if i >= limit:
                    break
                if e.is_dir(follow_symlinks=False) and os.path.exists(os.path.join(e.path, ".git")):
                    names.append(e.name)
    except OSError:
        pass
    return sorted(names, key=str.lower)


def _count_child_repos(root, limit):
    n = 0
    try:
        with os.scandir(root) as it:
            for i, e in enumerate(it):
                if i >= limit:
                    break
                if e.is_dir(follow_symlinks=False) and os.path.exists(os.path.join(e.path, ".git")):
                    n += 1
                    if n >= 2:
                        break
    except OSError:
        pass
    return n


def short_path(path):
    home = os.path.expanduser("~")
    if home and home != "~" and (path == home or path.startswith(home + os.sep)):
        return "~" + path[len(home):]
    return path


def where_path(cwd):
    """{'dir': short folder, 'repo': repo folder name} for a folder path."""
    empty = {"dir": "", "repo": "", "workspace": "", "repos": "", "cwd": "", "worktree": ""}
    if not cwd:
        return dict(empty)
    root = repo_root(cwd)
    space = ""
    # A folder that holds several repos is a workspace: it names its repos but not which one the terminal is in.
    # The terminal's own folder is checked first, then the repo it sits in (a repo with repos inside it).
    if not os.path.exists(os.path.join(cwd, ".git")) and holds_several_repos(cwd):
        space = cwd
        root = ""
    elif root and holds_several_repos(root):
        space = root
        root = ""
    from .external_terminals import _mask_home_paths  # noqa: PLC0415  (same masking the window titles get)
    names = child_repos(space) if space else []
    shown = ", ".join(names[:6]) + (", ..." if len(names) > 6 else "")
    repo, tree = (os.path.basename(root) if root else ""), ""
    wt = worktree_info(root) if root else None
    if wt:  # a linked worktree belongs to its ORIGINAL repo: name that, and say which worktree it is
        repo, tree = os.path.basename(wt["original"]) or repo, wt["worktree"]
    return {"dir": _mask_home_paths(cwd), "repo": repo,
            "workspace": os.path.basename(space) if space else "", "repos": shown, "cwd": cwd, "worktree": tree}


def where(pid):
    """Same as where_path for a process; empty strings when its folder cannot be read. Cached for WHERE_TTL."""
    now = time.monotonic()
    with _cache_lock:
        hit = _where_cache.get(pid)
        if hit and now - hit[0] < WHERE_TTL:
            return dict(hit[1])
    res = where_path(process_cwd(pid))
    with _cache_lock:
        if len(_where_cache) > 200:
            _where_cache.clear()
        _where_cache[pid] = (now, res)
    return dict(res)


def where_item(item):
    """Folder and repo for one external terminal row; empty for shells whose process folder is not reliable."""
    if not isinstance(item, dict) or str(item.get("name") or "").lower() in CWD_NOT_TRACKED:
        return {"dir": "", "repo": "", "workspace": "", "repos": "", "cwd": "", "worktree": ""}
    return where(item.get("pid"))
