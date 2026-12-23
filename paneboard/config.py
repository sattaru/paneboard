"""Paneboard configuration (standard library only). Paneboard was formerly called Dock.

Lookup order for the config file (first one that exists wins):
  1. $PANEBOARD_CONFIG, else $DOCK_CONFIG (a path to a JSON file)
  2. ./paneboard.config.json, then ./dock.config.json (current working directory)
  3. paneboard.config.json, then dock.config.json, in the platform config folder (`paneboard`, falling back to `dock`):
       Windows  %APPDATA%/paneboard
       macOS    ~/Library/Application Support/paneboard
       other    $XDG_CONFIG_HOME/paneboard or ~/.config/paneboard

Keys (all optional):
  host, port, dataDir,
  sources: obsidian{vault}, claudeMemory{dir}, git{repos[]}, claudeSessions{root}, agy{root},
  budgets{dailyTokens, weeklyTokens, pauseOnCap} (optional token budgets; whole numbers + optional boolean pauseOnCap; absent = no alerts),
  outcomes{devBranches[], prodBranches[], repoBranches{}} (optional branch mapping for session outcomes),
  terminals{...} (managed terminals; OFF unless terminals.enabled is true or PANEBOARD_TERMINALS=1)
  liveReply (Live / Sessions reply box; OFF unless true or PANEBOARD_LIVE_REPLY=1)

Sources that need a personal path (obsidian, claudeMemory, git) are OFF until you configure them.
claudeSessions and agy default to the standard folders under your home directory.
Data folder (local data files, log, caches, terminals audit log), first match wins (see data_dir_candidates()):
  1. $PANEBOARD_DATA_DIR (legacy $DOCK_DATA_DIR)   2. dataDir in the config file
  3. the source checkout's root, when running from a checkout started with `python serve.py`, or when the
     checkout already holds legacy data files (dock-data.local.json, calendars.local.json, jira.local.json)
  4. the platform data folder: Windows %LOCALAPPDATA%/paneboard, macOS ~/Library/Application Support/paneboard,
     other $XDG_DATA_HOME/paneboard or ~/.local/share/paneboard. Never inside the installed package.
Environment variables (PANEBOARD_PORT, PANEBOARD_DATA_FILE, ...) are applied by the caller and win over this file.
Every legacy DOCK_* variable still works; when both PANEBOARD_X and DOCK_X are set, PANEBOARD_X wins (see env()).
A bad or unreadable file is ignored (defaults are used) and the reason is kept in Config.problem.
"""
import json
import os
import re
import sys

from . import budget
from . import pathcheck

FILENAME = "paneboard.config.json"
LEGACY_FILENAME = "dock.config.json"
LOOPBACK = ("127.0.0.1", "localhost")  # the server cannot bind IPv6, so "::1" is not accepted


def platform_config_dir():
    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
    elif sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "paneboard")


def platform_data_dir():
    if sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    elif sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "paneboard")


LEGACY_DATA_FILES = ("dock-data.local.json", "calendars.local.json", "jira.local.json")
CHECKOUT_MODE = False  # set True by the root serve.py shim before paneboard.server is imported


def source_checkout_root():
    """The repository root when this package runs from a source checkout (serve.py next to paneboard/), else None.
    Always None for an installed wheel or a zipapp (no serve.py there, and __file__ is not a real folder in a zip)."""
    pkg = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(pkg)
    if os.path.isfile(os.path.join(pkg, "server.py")) and os.path.isfile(os.path.join(root, "serve.py")):
        return root
    return None


def _load_local_env():
    """Load optional local-only .env.local / .env files (stdlib only, never overwrites existing env vars)."""
    dirs = []
    root = source_checkout_root()
    if root:
        dirs.append(root)
    dirs.append(platform_config_dir())
    for d in dirs:
        for name in (".env.local", ".env"):
            p = os.path.join(d, name)
            if not os.path.isfile(p):
                continue
            try:
                with open(p, "r", encoding="utf-8") as f:
                    for raw in f:
                        line = raw.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip('"').strip("'")
                        if k and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
                            os.environ.setdefault(k, v)
            except OSError:
                pass


_load_local_env()


def data_dir_candidates(cfg, checkout_mode=None):
    """Ordered [(folder, source)] for the data folder; source is env, config, checkout or platform.
    The caller uses the first folder it can create. The platform folder is always last."""
    out = []
    forced = _path(env("DATA_DIR"))
    if forced:
        out.append((forced, "env"))
    if getattr(cfg, "data_dir", None):
        out.append((cfg.data_dir, "config"))
    root = source_checkout_root()
    if root and ((CHECKOUT_MODE if checkout_mode is None else checkout_mode)
                 or any(os.path.isfile(os.path.join(root, n)) for n in LEGACY_DATA_FILES)):
        out.append((root, "checkout"))
    out.append((platform_data_dir().replace("\\", "/"), "platform"))
    return out


def ensure_dir(path):
    """Create path (owner-only where the OS supports modes). True when it exists afterwards."""
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
    except OSError:
        return False
    return os.path.isdir(path)


def resolve_data_dir(cfg, checkout_mode=None):
    """(folder, source) of the first candidate that exists or can be created."""
    cands = data_dir_candidates(cfg, checkout_mode)
    for d, src in cands:
        if src == "checkout" or ensure_dir(d):
            return d, src
    return cands[-1]


def legacy_platform_config_dir():
    return os.path.join(os.path.dirname(platform_config_dir()), "dock")


def env(name, default=None):
    """Value of PANEBOARD_<name>, else the legacy DOCK_<name>, else default. Empty strings count as unset."""
    return os.environ.get("PANEBOARD_" + name) or os.environ.get("DOCK_" + name) or default


def candidate_files():
    forced = env("CONFIG")
    if forced:
        return [forced]
    out = []
    for d in (os.getcwd(), None):
        for d2, name in ((d or platform_config_dir(), FILENAME), (d or legacy_platform_config_dir(), LEGACY_FILENAME)):
            out.append(os.path.join(d2, name))
    return out


def _path(v):
    """Expanded absolute path with forward slashes, or None when v is not a non-empty string."""
    if not isinstance(v, str) or not v.strip():
        return None
    return os.path.abspath(os.path.expanduser(v.strip())).replace("\\", "/")


def _get(d, *keys):
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


OUTCOMES_DEFAULT_DEV = ("develop", "origin/develop", "dev", "origin/dev")
OUTCOMES_DEFAULT_PROD = ("main", "origin/main", "master", "origin/master")
_BRANCH_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._/-]{0,127}\Z")
_REPO_NAME_RE = re.compile(r"\A[A-Za-z0-9._@+][A-Za-z0-9._@ +-]{0,119}\Z")
_OUTCOMES_KEYS = frozenset(("devBranches", "prodBranches", "repoBranches"))
_REPO_BRANCH_KEYS = frozenset(("dev", "prod"))


def is_valid_branch(name):
    """True when name is a safe git branch/ref string (no leading '-', '..', '//', '.lock', control chars)."""
    if not isinstance(name, str) or not _BRANCH_RE.match(name):
        return False
    if (".." in name or "//" in name or "/." in name or "./" in name
            or name.endswith("/") or name.endswith(".") or name.endswith(".lock")):
        return False
    return True


def default_outcomes():
    return {
        "devBranches": list(OUTCOMES_DEFAULT_DEV),
        "prodBranches": list(OUTCOMES_DEFAULT_PROD),
        "repoBranches": {},
    }


def parse_outcomes(raw):
    """(outcomes_dict, problem). Strict validation; malformed input falls back to defaults with a short note."""
    out = default_outcomes()
    if raw is None:
        return out, None
    if not isinstance(raw, dict):
        return out, "outcomes must be an object; using defaults"
    if any(k not in _OUTCOMES_KEYS for k in raw):
        return out, "outcomes has an unknown key; using defaults"
    for key in ("devBranches", "prodBranches"):
        if key in raw:
            val = raw[key]
            if not isinstance(val, list) or len(val) > 20 or not all(is_valid_branch(b) for b in val):
                return default_outcomes(), "outcomes.%s must be a list of valid branch names; using defaults" % key
            out[key] = list(dict.fromkeys(val))
    if "repoBranches" in raw:
        rb = raw["repoBranches"]
        if not isinstance(rb, dict) or len(rb) > 100:
            return default_outcomes(), "outcomes.repoBranches must be an object; using defaults"
        parsed_rb = {}
        for repo_name, spec in rb.items():
            if (not isinstance(repo_name, str) or not _REPO_NAME_RE.match(repo_name)
                    or repo_name in (".", "..") or not isinstance(spec, dict)):
                return default_outcomes(), "outcomes.repoBranches has an invalid repo entry; using defaults"
            if any(k not in _REPO_BRANCH_KEYS for k in spec):
                return default_outcomes(), "outcomes.repoBranches entries may only set dev and prod; using defaults"
            entry = {}
            for bk in ("dev", "prod"):
                if bk in spec and spec[bk] is not None:
                    if not is_valid_branch(spec[bk]):
                        return default_outcomes(), "outcomes.repoBranches.%s must be a valid branch name; using defaults" % bk
                    entry[bk] = spec[bk]
            if entry:
                parsed_rb[repo_name] = entry
        out["repoBranches"] = parsed_rb
    return out, None


class Config:
    def __init__(self, raw=None, source=None, problem=None):
        raw = raw if isinstance(raw, dict) else {}
        self.source = source
        self.problem = problem
        home = os.path.expanduser("~")
        host = raw.get("host")
        self.host = host if isinstance(host, str) and host in LOOPBACK else "127.0.0.1"
        if host is not None and self.host != host and not problem:
            self.problem = "host must be 127.0.0.1 or localhost; using 127.0.0.1"
        port = raw.get("port")
        self.port = port if isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536 else 8765
        self.data_dir = _path(raw.get("dataDir"))
        self.obsidian_vault = _path(_get(raw, "sources", "obsidian", "vault"))
        self.memory_dir = _path(_get(raw, "sources", "claudeMemory", "dir"))
        repos = _get(raw, "sources", "git", "repos")
        self.git_repos = [p for p in (_path(r) for r in repos) if p] if isinstance(repos, list) else []
        self.claude_root = _path(_get(raw, "sources", "claudeSessions", "root")) or os.path.join(home, ".claude", "projects").replace("\\", "/")
        self.agy_root = _path(_get(raw, "sources", "agy", "root")) or os.path.join(home, ".gemini").replace("\\", "/")
        self.codex_root = _path(_get(raw, "sources", "codex", "root")) or os.path.join(home, ".codex").replace("\\", "/")
        self.cursor_root = _path(_get(raw, "sources", "cursor", "root")) or os.path.join(home, ".cursor").replace("\\", "/")
        terminals = raw.get("terminals")  # passed through as-is; serve.py / sessions.py validate it
        self.terminals = terminals if isinstance(terminals, dict) else {}
        # Live / Sessions reply box: opt-in, off unless "liveReply": true (or PANEBOARD_LIVE_REPLY=1|true|on|yes)
        self.live_reply = raw.get("liveReply") is True
        anchor_raw = _get(raw, "audit", "anchorPath")
        self.audit_anchor_path = _path(anchor_raw) if (isinstance(anchor_raw, str) and pathcheck.is_safe_local_path(anchor_raw)) else None
        self.budgets, bproblem = budget.parse_budgets(raw.get("budgets"))  # {} = not configured (feature inactive)
        if bproblem and not self.problem:
            self.problem = bproblem
        self.outcomes, oproblem = parse_outcomes(raw.get("outcomes"))
        if oproblem and not self.problem:
            self.problem = oproblem

    @property
    def budget_pause_on_cap(self):
        """True when budgets.pauseOnCap is explicitly enabled in config."""
        return bool(isinstance(self.budgets, dict) and self.budgets.get("pauseOnCap") is True)

    def data_path(self, name, here):
        """Default location of a local data file: dataDir when configured, else the app folder."""
        return os.path.join(self.data_dir or here, name)


def load():
    for f in candidate_files():
        if not os.path.isfile(f):
            continue
        try:
            with open(f, encoding="utf-8-sig") as fh:
                return Config(json.load(fh), source=f)
        except (OSError, ValueError) as e:
            return Config(None, source=f, problem="could not read config file (%s)" % type(e).__name__)
    return Config()
