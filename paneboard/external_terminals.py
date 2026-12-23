"""Read-only cross-platform discovery of externally started terminals and agent CLIs.

Standard library only. Never spawns subprocesses on Windows (uses Win32 ctypes
Toolhelp32 snapshot + GetProcessTimes + optional visible window titles). On
macOS/Linux uses read-only `ps -u <uid> -o pid=,ppid=,etime=,comm=` (2s timeout).

Privacy & safety invariants:
  - NEVER reads command-line arguments (so CLI flags and secrets cannot leak).
  - Restricts discovery to processes owned by the current user.
  - Strictly redacts and home-path-masks any optional window title (clipped to 80 chars).
  - Excludes Paneboard's own PID, its ancestor chain, its child processes, and any
    active managed/wrapped session PIDs (plus their descendants) so a managed or
    wrapped terminal never appears twice.
"""
import os
import re
import subprocess
import sys
import threading
import time

from . import providers, redact_patterns

IS_WINDOWS = sys.platform.startswith("win")
CACHE_TTL = 5.0
MAX_ITEMS = 32
MAX_TITLE_LEN = 80
PS_TIMEOUT = 2.0
EXTERNAL_NOTE = (
    "Started outside Paneboard (view-only). "
    "Enable shell hook or use paneboard wrap for live control."
)

# Canonical executable basename -> (label, kind)
RECOGNISED = {
    # Agents come from the provider table (paneboard/providers.py).
    **providers.agent_commands(),
    # Shells
    "pwsh": ("PowerShell", "shell"),
    "powershell": ("Windows PowerShell", "shell"),
    "cmd": ("Command Prompt", "shell"),
    "zsh": ("zsh", "shell"),
    "bash": ("bash", "shell"),
    "fish": ("fish", "shell"),
}

# Shells started by these are tool/automation helpers (an agent's tool shell, a browser
# extension's native-messaging host, an MCP or dev server), not terminals a person opened.
HELPER_PARENTS = frozenset(set(providers.agent_commands()) | {
    "chrome", "msedge", "firefox", "brave", "opera", "vivaldi",
    "node", "npm", "npx", "python", "python3", "pythonw",
})

_SHELLS = frozenset(name for name, (_label, kind) in RECOGNISED.items() if kind == "shell")
_AGENTS = frozenset(name for name, (_label, kind) in RECOGNISED.items() if kind == "agent")
# Agents whose name could be an ordinary executable: listed only inside a shell tab.
_WEAK_AGENTS = providers.weak_commands()
# Launchers that can sit between a tab's shell and the agent running in it.
_LAUNCHERS = _SHELLS | {"node", "npm", "npx", "python", "python3", "pythonw"}

HOOK_HINT = {
    "powershell": "if (-not $env:PANEBOARD_WRAPPED) { paneboard wrap pwsh; exit }",
    "zsh": '[ -z "$PANEBOARD_WRAPPED" ] && exec paneboard wrap zsh',
    "bash": '[ -z "$PANEBOARD_WRAPPED" ] && exec paneboard wrap bash',
}

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WS_RE = re.compile(r"\s+")
_HOME_ANY_RE = re.compile(
    r"(?:[A-Za-z]:)?[\\/](?:Users|home)[\\/][^\\/\s\"'|<>]+|(?<![^\s\"'=:|<>])/root(?=[\\/\s\"'|<>]|$)",
    re.I,
)
_UNC_RE = re.compile(r"(?<![:\w])(?:\\\\|//)[^\\/\s]+(?:[\\/][^\\/\s]+){0,2}")
_SEP_RE = re.compile(r"([\\/])")
_ETIME_RE = re.compile(r"\A(?:(?P<days>\d+)-)?(?:(?P<hours>\d+):)?(?P<mins>\d+):(?P<secs>\d+)\Z")
_MASK = "\u2022"
_WIN_EPOCH_DIFF = 11644473600.0  # seconds between 1601-01-01 and 1970-01-01

_cache_lock = threading.Lock()
_cache = {"at": 0.0, "snapshot": None}


def current_platform():
    """Return normalized platform identifier: 'windows', 'macos', or 'linux'."""
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def current_os():
    """Return 'nt' on Windows, else 'posix'."""
    return "nt" if os.name == "nt" else "posix"


def normalize_proc_name(raw_name):
    """Extract canonical lowercase executable name (strips paths, login '-', and '.exe')."""
    if not isinstance(raw_name, str):
        return ""
    s = raw_name.strip()
    if not s:
        return ""
    # Strip any directory prefix (handle both '/' and '\\' regardless of host OS).
    s = s.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    if s.startswith("-"):
        s = s[1:]
    s = s.strip().lower()
    if s.endswith(".exe") and len(s) > 4:
        s = s[:-4]
    return s


def parse_etime(raw):
    """Parse POSIX `ps -o etime=` (`[[dd-]hh:]mm:ss`) into non-negative integer seconds."""
    if not isinstance(raw, str):
        return 0
    m = _ETIME_RE.match(raw.strip())
    if not m:
        return 0
    days = int(m.group("days") or 0)
    hours = int(m.group("hours") or 0)
    mins = int(m.group("mins") or 0)
    secs = int(m.group("secs") or 0)
    return max(0, days * 86400 + hours * 3600 + mins * 60 + secs)


def _unc_mask(match):
    sep = match.group(0)[0]
    parts = [p for p in re.split(r"[\\/]", match.group(0)) if p]
    return sep * 2 + sep.join([_MASK] * len(parts))


def _user_words():
    out = set()
    for key in ("USERNAME", "USER", "LOGNAME"):
        val = os.environ.get(key)
        if val and len(val) >= 2:
            out.add(val.lower())
    home = os.path.expanduser("~")
    if home and home != "~":
        base = os.path.basename(home.rstrip("\\/"))
        if len(base) >= 2:
            out.add(base.lower())
    return out


def _mask_home_paths(text):
    """Replace home paths, /Users/<x>, /home/<x>, C:\\Users\\<x>, and UNC shares."""
    out = text
    home = os.path.expanduser("~")
    if home and home != "~" and len(home) > 3:
        h_clean = home.rstrip("\\/")
        for variant in (h_clean, h_clean.replace("\\", "/"), h_clean.replace("/", "\\")):
            if variant:
                out = re.sub(re.escape(variant), lambda _m: "~", out, flags=re.I)
    out = _UNC_RE.sub(_unc_mask, out)
    out = _HOME_ANY_RE.sub("~", out)
    # Mask bare login username only when it appears as a path segment (between/adjacent to slashes).
    users = _user_words()
    if users and ("/" in out or "\\" in out):
        tokens = _SEP_RE.split(out)
        for i in range(0, len(tokens), 2):
            has_sep = (i > 0) or (i + 1 < len(tokens))
            if has_sep and tokens[i].lower() in users:
                tokens[i] = _MASK
        out = "".join(tokens)
    return out


def sanitize_title(raw_title, max_len=MAX_TITLE_LEN):
    """Redact secrets, mask home paths, strip control chars, and clip an optional window title."""
    if not isinstance(raw_title, str) or not raw_title.strip():
        return ""
    s = _CTRL_RE.sub(" ", raw_title[: max_len + 2000])
    s = redact_patterns.mask(s, "[redacted]")
    s = _mask_home_paths(s)
    s = _WS_RE.sub(" ", s).strip()
    if len(s) > max_len:
        s = s[: max_len - 1] + "\u2026"
    return s


# ------------------------------------------------------------------ Windows (ctypes, zero subprocesses)

def _win32_process_sid(k32, adv32, h_proc):
    """Return raw SID bytes for `h_proc` via OpenProcessToken/GetTokenInformation, or None."""
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    TOKEN_QUERY = 0x0008
    TokenUser = 1
    h_tok = wintypes.HANDLE()
    if not adv32.OpenProcessToken(h_proc, TOKEN_QUERY, ctypes.byref(h_tok)):
        return None
    try:
        needed = wintypes.DWORD(0)
        adv32.GetTokenInformation(h_tok, TokenUser, None, 0, ctypes.byref(needed))
        if needed.value <= 0 or needed.value > 65536:
            return None
        buf = ctypes.create_string_buffer(needed.value)
        if not adv32.GetTokenInformation(h_tok, TokenUser, buf, needed.value, ctypes.byref(needed)):
            return None
        # TOKEN_USER starts with SID_AND_ATTRIBUTES { PSID Sid; DWORD Attributes; }
        sid_ptr = ctypes.c_void_p.from_buffer(buf).value
        if not sid_ptr:
            return None
        sid_len = adv32.GetLengthSid(ctypes.c_void_p(sid_ptr))
        if sid_len <= 0 or sid_len > 256:
            return None
        return ctypes.string_at(sid_ptr, sid_len)
    finally:
        k32.CloseHandle(h_tok)


def _win32_visible_titles(target_pids):
    """Map pid -> raw visible top-level window title for `target_pids` only."""
    if not target_pids:
        return {}
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    titles = {}
    try:
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        u32.EnumWindows.argtypes = (WNDENUMPROC, wintypes.LPARAM)
        u32.EnumWindows.restype = wintypes.BOOL
        u32.IsWindowVisible.argtypes = (wintypes.HWND,)
        u32.IsWindowVisible.restype = wintypes.BOOL
        u32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        u32.GetWindowThreadProcessId.restype = wintypes.DWORD
        u32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
        u32.GetWindowTextLengthW.restype = ctypes.c_int
        u32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
        u32.GetWindowTextW.restype = ctypes.c_int

        wanted = set(target_pids)

        @WNDENUMPROC
        def _cb(hwnd, _lparam):
            if not u32.IsWindowVisible(hwnd):
                return True
            wpid = wintypes.DWORD(0)
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
            pid = int(wpid.value)
            if pid not in wanted or pid in titles:
                return True
            length = int(u32.GetWindowTextLengthW(hwnd))
            if length <= 0:
                return True
            cap = min(length, 256)
            buf = ctypes.create_unicode_buffer(cap + 1)
            copied = int(u32.GetWindowTextW(hwnd, buf, cap + 1))
            if copied > 0 and buf.value.strip():
                titles[pid] = buf.value
            return True

        u32.EnumWindows(_cb, 0)
    except Exception:  # noqa: BLE001
        return titles
    return titles


def _snapshot_windows():
    """Return raw process snapshot on Windows using ctypes Win32 APIs (zero subprocesses)."""
    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
    k32.Process32FirstW.restype = wintypes.BOOL
    k32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))
    k32.Process32NextW.restype = wintypes.BOOL
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetCurrentProcess.argtypes = ()
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.GetProcessTimes.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    )
    k32.GetProcessTimes.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = (wintypes.HANDLE,)
    k32.CloseHandle.restype = wintypes.BOOL

    adv32 = None
    self_sid = None
    try:
        adv32 = ctypes.WinDLL("advapi32", use_last_error=True)
        adv32.OpenProcessToken.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
        adv32.OpenProcessToken.restype = wintypes.BOOL
        adv32.GetTokenInformation.argtypes = (
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        )
        adv32.GetTokenInformation.restype = wintypes.BOOL
        adv32.GetLengthSid.argtypes = (ctypes.c_void_p,)
        adv32.GetLengthSid.restype = wintypes.DWORD
        self_sid = _win32_process_sid(k32, adv32, k32.GetCurrentProcess())
    except Exception:  # noqa: BLE001
        adv32 = None
        self_sid = None

    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return []

    raw_rows = []
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            pid = int(pe.th32ProcessID)
            ppid = int(pe.th32ParentProcessID)
            if pid > 0:
                raw_rows.append((pid, ppid, str(pe.szExeFile)))
            ok = k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        k32.CloseHandle(snap)

    now = time.time()
    candidate_pids = set()
    for pid, _ppid, exe in raw_rows:
        if normalize_proc_name(exe) in RECOGNISED:
            candidate_pids.add(pid)

    titles = _win32_visible_titles(candidate_pids)
    procs = []
    for pid, ppid, exe in raw_rows:
        name = normalize_proc_name(exe)
        if name not in RECOGNISED:
            # Keep minimal (pid, ppid) so ancestor/descendant exclusion works across helper processes.
            procs.append({"pid": pid, "ppid": ppid, "name": name, "owned": False, "ageSecs": 0, "title": ""})
            continue
        h_proc = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h_proc:
            # Access denied (another user / SYSTEM) or exited -> keep tree link only, not owned.
            procs.append({"pid": pid, "ppid": ppid, "name": name, "owned": False, "ageSecs": 0, "title": ""})
            continue
        owned = True
        age_secs = 0
        try:
            if self_sid is not None and adv32 is not None:
                psid = _win32_process_sid(k32, adv32, h_proc)
                if psid is not None and psid != self_sid:
                    owned = False
            if owned:
                ft_create = wintypes.FILETIME()
                ft_exit = wintypes.FILETIME()
                ft_kernel = wintypes.FILETIME()
                ft_user = wintypes.FILETIME()
                if k32.GetProcessTimes(
                    h_proc,
                    ctypes.byref(ft_create),
                    ctypes.byref(ft_exit),
                    ctypes.byref(ft_kernel),
                    ctypes.byref(ft_user),
                ):
                    raw_ft = (int(ft_create.dwHighDateTime) << 32) | int(ft_create.dwLowDateTime)
                    if raw_ft > 0:
                        created_ts = (raw_ft / 10_000_000.0) - _WIN_EPOCH_DIFF
                        age_secs = max(0, int(now - created_ts))
        finally:
            k32.CloseHandle(h_proc)
        procs.append({
            "pid": pid,
            "ppid": ppid,
            "name": name,
            "owned": owned,
            "ageSecs": age_secs,
            "title": titles.get(pid, "") if owned else "",
        })
    return procs


# ------------------------------------------------------------------ POSIX (macOS / Linux)

def parse_posix_ps_output(stdout_text):
    """Parse `ps -u <uid> -o pid=,ppid=,etime=,comm=` output into raw process records."""
    procs = []
    if not isinstance(stdout_text, str):
        return procs
    for line in stdout_text.splitlines():
        s = line.strip()
        if not s:
            continue
        parts = s.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        if pid <= 0:
            continue
        age_secs = parse_etime(parts[2])
        name = normalize_proc_name(parts[3])
        procs.append({
            "pid": pid,
            "ppid": ppid,
            "name": name,
            "owned": True,
            "ageSecs": age_secs,
            "title": "",
        })
    return procs


def _snapshot_posix():
    """Return raw process snapshot on macOS/Linux via read-only `ps` (never reads args)."""
    uid = os.getuid() if hasattr(os, "getuid") else None
    if uid is None:
        return []
    try:
        res = subprocess.run(
            ["ps", "-u", str(uid), "-o", "pid=,ppid=,etime=,comm="],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PS_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    return parse_posix_ps_output(res.stdout or "")


def _raw_snapshot():
    """Collect current process snapshot for this platform (uncached)."""
    try:
        if IS_WINDOWS:
            return _snapshot_windows()
        return _snapshot_posix()
    except Exception:  # noqa: BLE001
        return []


def clear_cache():
    """Clear the 5-second process snapshot cache (primarily for tests)."""
    with _cache_lock:
        _cache["at"] = 0.0
        _cache["snapshot"] = None


def _get_snapshot(refresh=False):
    """Return cached raw process snapshot (5s TTL), refreshing when stale or requested."""
    now = time.monotonic()
    with _cache_lock:
        if not refresh and _cache["snapshot"] is not None and (now - _cache["at"]) < CACHE_TTL:
            return _cache["snapshot"]
    snap = _raw_snapshot()
    with _cache_lock:
        _cache["at"] = time.monotonic()
        _cache["snapshot"] = snap
    return snap


def _build_exclusions(procs, self_pid, exclude_pids):
    """Compute the full set of PIDs to exclude: self, self ancestors, self descendants,
    and every PID in `exclude_pids` plus its descendants."""
    ppid_map = {}
    children_map = {}
    for row in procs:
        pid = row.get("pid")
        ppid = row.get("ppid")
        if isinstance(pid, int) and pid > 0:
            if isinstance(ppid, int) and ppid > 0:
                ppid_map[pid] = ppid
                children_map.setdefault(ppid, []).append(pid)

    excluded = set()

    def _add_descendants(root_pid):
        stack = [root_pid]
        while stack:
            cur = stack.pop()
            if cur in excluded:
                continue
            excluded.add(cur)
            for child in children_map.get(cur, ()):
                if child not in excluded:
                    stack.append(child)

    if isinstance(self_pid, int) and self_pid > 0:
        # Exclude self and all descendants (including Paneboard-spawned helpers/sessions).
        _add_descendants(self_pid)
        # Walk up Paneboard's ancestor chain (bounded to avoid loops).
        cur = ppid_map.get(self_pid)
        hops = 0
        while cur and cur not in excluded and hops < 64:
            excluded.add(cur)
            cur = ppid_map.get(cur)
            hops += 1

    if exclude_pids:
        for pid in exclude_pids:
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                _add_descendants(pid)

    return excluded


def _ancestors(pid, parent_of, name_of):
    """Yield (pid, name) for each ancestor, nearest first. Safe against PID-reuse loops."""
    seen = {pid}
    cur = parent_of.get(pid)
    while cur and cur not in seen and cur in name_of:
        seen.add(cur)
        yield cur, name_of[cur]
        cur = parent_of.get(cur)


def _one_per_tab(procs):
    """Return (pids to hide, {agent pid: host shell pid}) so each tab is listed once."""
    name_of = {r.get("pid"): normalize_proc_name(r.get("name") or "") for r in procs}
    parent_of = {r.get("pid"): r.get("ppid") for r in procs}
    hidden = set()
    host_of = {}
    for pid, name in name_of.items():
        if name in _SHELLS:
            # A shell under only other shells, started by an agent or a browser, is a helper.
            for _apid, aname in _ancestors(pid, parent_of, name_of):
                if aname not in _SHELLS:
                    if aname in HELPER_PARENTS:
                        hidden.add(pid)
                    break
            # Git Bash forks leave shells whose starter has already exited; no tab holds them.
            if name in ("bash", "sh"):
                top = pid
                for apid, _aname in _ancestors(pid, parent_of, name_of):
                    if _aname not in _SHELLS:
                        top = None
                        break
                    top = apid
                gone = parent_of.get(top) if top else None
                if gone and gone > 1 and gone not in name_of:
                    hidden.add(pid)
        elif name in _AGENTS:
            chain = list(_ancestors(pid, parent_of, name_of))
            if any(aname in _AGENTS for _apid, aname in chain):
                hidden.add(pid)  # started by another agent, not a tab of its own
                continue
            for apid, aname in chain:
                if aname not in _LAUNCHERS:
                    break
                if aname in _SHELLS:
                    hidden.add(apid)  # the tab this agent runs in
                    host_of.setdefault(pid, apid)
            if name in _WEAK_AGENTS and pid not in host_of:
                hidden.add(pid)  # no shell tab above it (editor/browser/helper child): not a terminal
    return hidden, host_of


def filter_and_format(procs, exclude_pids=None, self_pid=None, cap=MAX_ITEMS):
    """Filter raw process snapshot into sorted, capped external terminal items."""
    my_pid = os.getpid() if self_pid is None else self_pid
    excluded = _build_exclusions(procs, my_pid, exclude_pids)

    hidden, host_of = _one_per_tab(procs)
    title_of = {r.get("pid"): r.get("title") for r in procs}
    seen_pids = set()
    items = []
    for row in procs:
        pid = row.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            continue
        if pid in excluded or pid in seen_pids or pid in hidden:
            continue
        if not row.get("owned", True):
            continue
        name = normalize_proc_name(row.get("name") or "")
        meta = RECOGNISED.get(name)
        if meta is None:
            continue
        label, kind = meta
        raw_age = row.get("ageSecs", 0)
        age_secs = max(0, int(raw_age)) if isinstance(raw_age, (int, float)) and not isinstance(raw_age, bool) else 0
        title = sanitize_title(row.get("title") or title_of.get(host_of.get(pid)) or "")
        seen_pids.add(pid)
        items.append({
            "pid": pid,
            "name": name,
            "label": label,
            "kind": kind,
            "ageSecs": age_secs,
            "title": title,
            "status": "external",
            "note": EXTERNAL_NOTE,
        })

    # Agents first, then shells; newest (smallest ageSecs) first; deterministic PID tie-break.
    items.sort(key=lambda it: (0 if it["kind"] == "agent" else 1, it["ageSecs"], it["pid"]))
    return items[: max(0, int(cap))]


def discover(exclude_pids=None, refresh=False, self_pid=None):
    """Discover externally opened shells and agent CLIs owned by the current user."""
    snap = _get_snapshot(refresh=refresh)
    items = filter_and_format(snap, exclude_pids=exclude_pids, self_pid=self_pid, cap=MAX_ITEMS)
    return {
        "os": current_os(),
        "platform": current_platform(),
        "items": items,
        "hookHint": dict(HOOK_HINT),
    }
