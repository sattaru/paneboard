#!/usr/bin/env python3
"""Paneboard local server: serves this folder statically and GET /api/items, /api/sessions, /api/session (read-only transcript viewer) and /api/session-insights (counts only).

Also read-only calendar feeds (/api/calendars, /api/calendar-events); the calendar write endpoints need a token.
Binds to 127.0.0.1 only. Python 3 stdlib only. Run: python serve.py
Sources: Obsidian TODO files, Claude memory index, git worktrees (read-only git).
"""
import atexit
import base64
import hashlib
import json
import os
import hmac
import importlib
import re
import shutil
import signal
import secrets
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

from . import brain_rag
from . import calfeeds
from . import config
from . import ics
from . import impact_summary
from . import io_util
from . import jira_feed
from . import live
from . import pathcheck
from . import redact_patterns
from . import repo_identity
from . import repo_insights
from . import session_insights
from . import session_outcomes
from . import team_insights
from . import agy_insights
from . import token_efficiency
from . import agy_sessions
from . import extra_sessions
from . import usage_summary
from . import budget
from . import statestore
from . import toolbox
from . import resources

HERE = os.path.dirname(os.path.abspath(__file__))  # the package folder: read-only, never written to
CFG = config.load()  # paneboard.config.json; see config.py for the lookup order
HOST = CFG.host
PORT = int(config.env("PORT") or CFG.port)  # PANEBOARD_PORT (or legacy DOCK_PORT) overrides the config file
# Data folder: PANEBOARD_DATA_DIR, else dataDir, else the source checkout (python serve.py / legacy files), else the
# platform data folder (config.data_dir_candidates). For a checkout CFG.data_dir stays unset, exactly as before, so
# the terminals audit log keeps its old default; otherwise the audit log follows the data folder.
DATA_DIR, DATA_DIR_SOURCE = config.resolve_data_dir(CFG)
CFG.data_dir = None if DATA_DIR_SOURCE == "checkout" else DATA_DIR
STATIC_DIR = resources.static_dir()  # None when imported from a zip: index.html is then served from memory
ALLOWED_ORIGINS = {"http://127.0.0.1:%d" % PORT, "http://localhost:%d" % PORT}
CSRF_TOKEN = secrets.token_urlsafe(32)  # new on every start; served only by GET /api/csrf
# Written to paneboard-bridge.json for `paneboard wrap`. Valid ONLY on the 4 bridge routes (attach, <sid>/push,
# <sid>/poll_in, <sid>/detach), so a process that can read that file cannot drive the rest of the API.
BRIDGE_TOKEN = secrets.token_urlsafe(32)
_BRIDGE_ROUTE = re.compile(r"^/api/terminals/(?:attach|[A-Za-z0-9_-]{1,80}/(?:push|detach|poll_in))/?$")


def _is_bridge_route(method, path):
    """True for POST /api/terminals/attach, POST /api/terminals/<sid>/{push,detach}, GET /api/terminals/<sid>/poll_in."""
    m = _BRIDGE_ROUTE.match(path or "")
    if not m:
        return False
    return method == ("GET" if path.rstrip("/").endswith("/poll_in") else "POST")
MAX_BODY = 4096
MAX_STATE_BODY = 2 * 1024 * 1024
DATA_FILE = config.env("DATA_FILE") or CFG.data_path("dock-data.local.json", DATA_DIR)
STATE = statestore.StateStore(DATA_FILE)
LOG_FILE = CFG.data_path("dock.log", DATA_DIR)
LOG_MAX = 1024 * 1024
CAL_FILE = config.env("CAL_FILE") or CFG.data_path("calendars.local.json", DATA_DIR)
_fx = config.env("ICS_FIXTURE")  # TESTING ONLY: read-only 'Test fixture' feed from a local .ics file
CAL = calfeeds.Store(CAL_FILE, fixture=_fx if _fx and os.path.isfile(_fx) else None)
JIRA_FILE = config.env("JIRA_FILE") or CFG.data_path("jira.local.json", DATA_DIR)
JIRA = jira_feed.Store(JIRA_FILE)
BRAIN_FILE = config.env("BRAIN_FILE") or CFG.data_path("paneboard-brain.local.json", DATA_DIR)
BRAIN = brain_rag.BrainVaultStore(BRAIN_FILE)
MAX_JIRA_BODY = 16 * 1024
MAX_CAL_BODY = 2_500_000
CAL_ID = re.compile(r"^[a-z0-9]{1,16}$")
ERR_STATUS = {"bad_url": 400, "bad_name": 400, "bad_file": 400, "desktop_unavailable": 400, "bad_request": 400,
              "blocked_host": 400, "read_only": 400, "duplicate": 409,
              "limit": 409, "rate_limited": 429, "not_found": 404}
JIRA_STATUS = {"bad_request": 400, "rate_limited": 429}
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Personal sources are OFF (None / empty) until set in paneboard.config.json (or Settings -> Brain / Knowledge Vault).
VAULT = CFG.obsidian_vault
MEMORY_DIR = CFG.memory_dir


def _effective_vault_info():
    """Return (vault_path, vault_label) from Settings Brain vault if configured & existing, else startup VAULT."""
    bp, blabel = BRAIN.configured_meta()
    if bp:
        return bp, blabel
    if VAULT:
        return VAULT, os.path.basename(VAULT.rstrip("/\\")) or VAULT
    return None, ""


def effective_vault():
    """Active vault directory path: Settings Brain vault if configured & existing, else startup VAULT."""
    vp, _lbl = _effective_vault_info()
    return vp


def _toolbox_vault_plugins():
    env_vp = config.env("TOOLBOX_VAULT_PLUGINS")
    if env_vp:
        return env_vp
    vp = effective_vault()
    return os.path.join(vp, ".obsidian", "plugins") if vp else None


# Toolbox detection reads folder NAMES only (PANEBOARD_TOOLBOX_* / DOCK_TOOLBOX_* are for tests). Nothing under these paths is ever written.
_HOME = os.path.expanduser("~")
TOOLBOX_PATHS = toolbox.Paths(
    vault_plugins=_toolbox_vault_plugins(),
    claude_skills=config.env("TOOLBOX_CLAUDE_SKILLS") or _HOME + "/.claude/skills",
    claude_plugins_json=config.env("TOOLBOX_CLAUDE_PLUGINS_JSON") or _HOME + "/.claude/plugins/installed_plugins.json",
    agy_skills=config.env("TOOLBOX_AGY_SKILLS") or _HOME + "/.gemini/config/skills",
    agy_plugins=config.env("TOOLBOX_AGY_PLUGINS") or _HOME + "/.gemini/config/plugins",
    bin_path=config.env("TOOLBOX_PATH") or None)
TOOLBOX_CATALOG = config.env("TOOLBOX_CATALOG") or resources.get("data", "toolbox_catalog.json")
TOOLBOX_CACHE = config.env("TOOLBOX_CACHE") or CFG.data_path("toolbox.cache.local.json", DATA_DIR)
REPOS = list(CFG.git_repos)
agy_insights.configure(REPOS)
CACHE_TTL = 30
GIT_TIMEOUT = 10
MAX_TEXT = 300


def clip(s, n=MAX_TEXT):
    s = (s or "").strip()
    return s if len(s) <= n else s[: n - 1] + "\u2026"


# ---------------------------------------------------------------- obsidian
SKIP_DIRS = {"blog-articles", "node_modules", ".obsidian"}
OBSIDIAN_SKIP_DIRS = SKIP_DIRS | brain_rag.SKIP_DIRS
OBSIDIAN_NOTE_EXTS = (".md", ".markdown")
OBSIDIAN_MAX_READ_BYTES = 256 * 1024
BOX = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\[([ xX])\]\s+(.*\S)\s*$")
HEAD = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")


def wanted_note(name):
    low = name.lower()
    if not low.endswith(OBSIDIAN_NOTE_EXTS):
        return False
    return "todo" in low or "status board" in low or name == "PROJECT.md"


def not_configured(what, key):
    """Payload for a source with no path configured. The page shows the message instead of crashing."""
    return {"error": "%s is not configured. Set %s in paneboard.config.json (see paneboard.config.example.json)." % (what, key),
            "configured": False, "status": "not_configured", "items": []}


def scan_obsidian():
    vault, vault_label = _effective_vault_info()
    if not vault:
        return not_configured("The Obsidian / Brain vault", "Settings -> Brain / Knowledge Vault or sources.obsidian.vault")
    if not os.path.isdir(vault):
        return {
            "error": "Configured Obsidian / Brain vault folder was not found on disk.",
            "configured": True,
            "status": "missing",
            "vaultLabel": redact_patterns.mask(vault_label, "[redacted]"),
            "items": [],
            "files": [],
            "openCount": 0,
            "doneCount": 0,
        }
    vault_root = os.path.realpath(vault)
    items, files = [], []
    open_n = done_n = 0
    files_seen = 0
    seen_real = set()
    max_files = brain_rag.MAX_SCAN_FILES

    for root, dirs, names in os.walk(vault_root, followlinks=False):
        kept_dirs = []
        for d in dirs:
            if d.lower() in OBSIDIAN_SKIP_DIRS:
                continue
            full_d = os.path.join(root, d)
            if os.path.islink(full_d) or not brain_rag._is_within_root(full_d, vault_root):
                continue
            kept_dirs.append(d)
        kept_dirs.sort(key=str.lower)
        dirs[:] = kept_dirs

        for name in names:
            if files_seen >= max_files:
                break
            files_seen += 1
            if not name.lower().endswith(OBSIDIAN_NOTE_EXTS):
                continue
            path = os.path.join(root, name)
            if not brain_rag._is_within_root(path, vault_root):
                continue
            try:
                real = os.path.realpath(path)
            except OSError:
                continue
            norm_real = os.path.normcase(real)
            if norm_real in seen_real or not os.path.isfile(real):
                continue
            seen_real.add(norm_real)
            rel = os.path.relpath(path, vault_root).replace("\\", "/")
            o = d = 0
            heading = ""
            fence = False
            try:
                with open(real, "rb") as fh:
                    raw = fh.read(OBSIDIAN_MAX_READ_BYTES)
                text = raw.decode("utf-8", errors="replace")
                for ln, line in enumerate(text.splitlines(), 1):
                    if line.lstrip().startswith(("```", "~~~")):
                        fence = not fence
                        continue
                    if fence:
                        continue
                    h = HEAD.match(line)
                    if h:
                        heading = clip(redact_patterns.mask(h.group(1), "[redacted]"), 120)
                        continue
                    m = BOX.match(line)
                    if not m:
                        continue
                    if m.group(1) == " ":
                        o += 1
                        clean_txt = clip(redact_patterns.mask(re.sub(r"\*\*|__|`", "", m.group(2)), "[redacted]"))
                        items.append({"text": clean_txt, "file": rel, "line": ln,
                                      "heading": heading, "done": False})
                    else:
                        d += 1
            except OSError:
                continue
            is_prio = wanted_note(name)
            if o > 0 or d > 0 or is_prio:
                files.append({"file": rel, "open": o, "done": d})
            open_n += o
            done_n += d
        if files_seen >= max_files:
            break

    files.sort(key=lambda f: (0 if (wanted_note(os.path.basename(f["file"])) and f["open"] > 0) else 1,
                              -f["open"], f["file"].lower()))
    file_rank = {f["file"]: idx for idx, f in enumerate(files)}
    items.sort(key=lambda it: (file_rank.get(it["file"], len(files)), it["line"]))
    return {
        "configured": True,
        "vaultLabel": redact_patterns.mask(vault_label, "[redacted]"),
        "items": items,
        "files": files,
        "openCount": open_n,
        "doneCount": done_n,
    }


# ------------------------------------------------------------ claude memory
INDEX_LINE = re.compile(r"^\s*-\s+\[(?P<title>[^\]]+)\]\((?P<file>[^)]+)\)\s*(?:[\u2014\u2013-]+\s*(?P<hook>.*))?$")
# (label, regex, strong). Uppercase OPEN is case-sensitive to avoid "open-source".
KEYWORDS = [
    ("OPEN", re.compile(r"\bOPEN\b(?!-)"), True),
    ("still open", re.compile(r"\bstill open\b", re.I), True),
    ("in flight", re.compile(r"\bin[ -]flight\b", re.I), True),
    ("pending", re.compile(r"\bpending\b", re.I), True),
    ("queued", re.compile(r"\bqueued\b", re.I), True),
    ("TODO", re.compile(r"\bTODO\b"), True),
    ("due", re.compile(r"\bdue\s", re.I), False),
    ("held", re.compile(r"\bheld\b", re.I), False),
    ("needs", re.compile(r"\bneeds\s", re.I), False),
]
LABEL = re.compile(r"(still open|\bOPEN:|open items)", re.I)
LABEL_CS = re.compile(r"(\bStill OPEN\b|\bOPEN:|\bOpen items\b|\bopen items\b)")
BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*\S)")


def frontmatter(text):
    out = {}
    if not text.startswith("---"):
        return out, text
    end = text.find("\n---", 3)
    if end < 0:
        return out, text
    block, body = text[3:end], text[end + 4:]
    for line in block.splitlines():
        m = re.match(r"^\s*([A-Za-z_]+):\s*(.*)$", line)
        if m:
            out[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return out, body


def open_lines(body):
    """Lines after a 'Still OPEN' / 'OPEN:' / 'Open items' label (same line remainder + following bullets)."""
    res = []
    lines = body.splitlines()
    i = 0
    while i < len(lines) and len(res) < 8:
        line = lines[i]
        m = LABEL_CS.search(line) or (re.search(r"\bstill open\b", line, re.I))
        if m and not line.lstrip().startswith(("```",)):
            rest = line[m.end():].strip(" :*-\u2014#").strip()
            is_head = line.lstrip().startswith("#")
            if rest and len(rest) > 12:
                res.append(clip(re.sub(r"[*_`]", "", rest), 240))
            j = i + 1
            taken = 0
            while j < len(lines) and taken < 5 and len(res) < 8:
                nxt = lines[j]
                if not nxt.strip():
                    if is_head or taken == 0 and not rest:
                        j += 1
                        continue
                    break
                if nxt.lstrip().startswith("#"):
                    break
                b = BULLET.match(nxt)
                if b:
                    res.append(clip(re.sub(r"[*_`]", "", b.group(1)), 240))
                    taken += 1
                elif is_head or not rest:
                    res.append(clip(re.sub(r"[*_`]", "", nxt), 240))
                    taken += 1
                else:
                    break
                j += 1
            i = j
        else:
            i += 1
    return res


def scan_memory():
    if not MEMORY_DIR:
        return not_configured("The Claude memory source", "sources.claudeMemory.dir")
    index = os.path.join(MEMORY_DIR, "MEMORY.md")
    items, open_n = [], 0
    with open(index, encoding="utf-8", errors="replace") as fh:
        index_lines = fh.read().splitlines()
    seen = set()
    for line in index_lines:
        m = INDEX_LINE.match(line)
        if not m:
            continue
        title, fname, hook = m.group("title"), m.group("file"), (m.group("hook") or "")
        if not fname.endswith(".md") or "/" in fname or "\\" in fname or fname in seen:
            continue
        seen.add(fname)
        hay = title + " " + hook
        hits = [(lab, strong) for lab, rx, strong in KEYWORDS if rx.search(hay)]
        lines_found, meta = [], {}
        path = os.path.join(MEMORY_DIR, fname)
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    meta, body = frontmatter(fh.read())
                lines_found = open_lines(body)
            except OSError:
                pass
        if not hits and not lines_found:
            continue
        mtype = ""
        mt = meta.get("type")
        if mt:
            mtype = mt
        items.append({
            "title": safe_text(title, 160),
            "summary": safe_text(hook, 400),
            "file": fname,
            "kind": "memory",
            "type": safe_text(str(mtype), 60),
            "matched": [h[0] for h in hits],
            "strong": any(h[1] for h in hits),
            "bodyOnly": not hits,
            "openLines": [safe_text(x, 240) for x in lines_found],
        })
    items.sort(key=lambda x: (not x["strong"], -len(x["openLines"])))
    open_n = len(items)
    return {"items": items, "openCount": open_n}


# ---------------------------------------------------------------- worktrees
def git(path, *args):
    """Read-only git. --no-optional-locks stops status from refreshing the index."""
    p = subprocess.run(["git", "--no-optional-locks", "-C", path, *args],
                       capture_output=True, text=True, timeout=GIT_TIMEOUT,
                       encoding="utf-8", errors="replace",
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return p.returncode, p.stdout.strip()


def list_worktrees(repo):
    git_dir = os.path.join(repo, ".git")
    if os.path.isdir(git_dir):
        wt_dir = os.path.join(git_dir, "worktrees")
        try:
            has_linked = os.path.isdir(wt_dir) and bool(os.listdir(wt_dir))
        except OSError:
            has_linked = True
        if not has_linked:
            head_file = os.path.join(git_dir, "HEAD")
            try:
                with open(head_file, "r", encoding="utf-8", errors="replace") as fh:
                    head_line = fh.readline().strip()
                entry = {"worktree": repo}
                if head_line.startswith("ref: "):
                    entry["branch"] = head_line[5:].strip()
                elif head_line:
                    entry["HEAD"] = head_line
                    entry["detached"] = ""
                return [entry]
            except OSError:
                pass
    rc, out = git(repo, "worktree", "list", "--porcelain")
    if rc != 0:
        raise RuntimeError("git worktree list failed for " + repo)
    wts, cur = [], {}
    for line in out.splitlines() + [""]:
        if not line.strip():
            if cur:
                wts.append(cur)
            cur = {}
            continue
        k, _, v = line.partition(" ")
        cur[k] = v
    return wts


def inspect(repo_name, wt, is_main):
    path = wt.get("worktree", "")
    branch = wt.get("branch", "").replace("refs/heads/", "") or ("(detached)" if "detached" in wt else "")
    item = {"repo": repo_name, "branch": branch, "path": brain_rag.mask_home_path(path), "main": is_main,
            "dirty": 0, "ahead": None, "behind": None, "upstream": False,
            "lastSubject": "", "lastRelative": "", "lastTs": 0, "classification": "", "error": None}
    if "prunable" in wt or not os.path.isdir(path):
        item["classification"] = "missing"
        item["error"] = "worktree path missing (prunable)"
        return item
    try:
        rc, out = git(path, "status", "--porcelain=v2", "--branch")
        if rc != 0:
            raise RuntimeError("git status failed")
        dirty = 0
        for ln in out.splitlines():
            if ln.startswith("# branch.ab "):
                a, b = ln.split()[2:4]
                item.update(ahead=int(a[1:]), behind=int(b[1:]), upstream=True)
            elif ln.startswith("# branch.upstream"):
                item["upstream"] = True
            elif not ln.startswith("#"):
                dirty += 1
        item["dirty"] = dirty
        if item["ahead"] is None:
            # no upstream (or upstream gone): count commits not on any remote ref
            rc, out = git(path, "rev-list", "--count", "HEAD", "--not", "--remotes")
            item["ahead"] = int(out) if rc == 0 and out.isdigit() else None
        rc, out = git(path, "log", "-1", "--format=%s%x1f%cr%x1f%ct")
        if rc == 0 and out:
            parts = out.split("\x1f")
            item["lastSubject"] = safe_text(parts[0], 160)
            item["lastRelative"] = parts[1] if len(parts) > 1 else ""
            item["lastTs"] = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    except subprocess.TimeoutExpired:
        item["error"] = "git timed out"
    except Exception:  # noqa: BLE001
        item["error"] = "could not inspect worktree"
    if item["dirty"] > 0:
        item["classification"] = "dirty"
    elif (item["ahead"] or 0) > 0:
        item["classification"] = "unpushed"
    elif item["error"]:
        item["classification"] = "unknown"
    else:
        item["classification"] = "clean-pushed"
    return item


MAX_LINKED_WORKTREES_SCAN = 60


def _wt_mtime(path):
    try:
        return os.stat(path).st_mtime if path else 0.0
    except OSError:
        return 0.0


def scan_worktrees():
    if not REPOS:
        return not_configured("The git worktrees source", "sources.git.repos")
    main_jobs, linked_jobs = [], []
    seen_wt = set()

    def _list_one(repo):
        name = os.path.basename(repo.rstrip("/\\")) or repo
        try:
            wts = list_worktrees(repo)
        except Exception:  # noqa: BLE001  one inaccessible/corrupt repo must not break all others
            return []
        return [(name, wt, i == 0) for i, wt in enumerate(wts)]

    with ThreadPoolExecutor(max_workers=8) as ex:
        for repo_jobs in ex.map(_list_one, REPOS):
            for name, wt, is_main in repo_jobs:
                wpath = wt.get("worktree", "")
                key = os.path.normcase(os.path.abspath(wpath)) if wpath else ""
                if key and key in seen_wt:
                    continue
                if key:
                    seen_wt.add(key)
                if is_main:
                    main_jobs.append((name, wt, True))
                else:
                    linked_jobs.append((name, wt, False))
        if len(linked_jobs) > MAX_LINKED_WORKTREES_SCAN:
            # Prefer existing, most recently modified linked worktrees so hundreds of stale/prunable
            # worktrees don't spawn 1,000+ git processes and starve API routes at startup.
            linked_jobs.sort(
                key=lambda j: (
                    "prunable" not in j[1] and os.path.isdir(j[1].get("worktree", "")),
                    _wt_mtime(j[1].get("worktree", "")),
                ),
                reverse=True,
            )
            linked_jobs = linked_jobs[:MAX_LINKED_WORKTREES_SCAN]
        jobs = main_jobs + linked_jobs
        results = list(ex.map(lambda j: inspect(*j), jobs))
    mains = [r for r in results if r["main"]]
    items = [r for r in results if not r["main"]]
    order = {"dirty": 0, "unpushed": 1, "unknown": 2, "missing": 3, "clean-pushed": 4}
    items.sort(key=lambda r: (order.get(r["classification"], 9), r["repo"], r["branch"].lower()))
    counts = {"dirty": 0, "unpushed": 0, "cleanPushed": 0}
    for r in items:
        if r["classification"] == "dirty":
            counts["dirty"] += 1
        elif r["classification"] == "unpushed":
            counts["unpushed"] += 1
        elif r["classification"] == "clean-pushed":
            counts["cleanPushed"] += 1
    return {"items": items, "mains": mains, "counts": counts}


# ------------------------------------------------------------------- cache
_cache = {"at": 0.0, "data": None, "gen": 0}
_lock = threading.Lock()


def invalidate_items_cache():
    """Invalidate the /api/items cache so the next request rescans immediately (e.g. after vault change)."""
    with _lock:
        _cache["at"] = 0.0
        _cache["data"] = None
        _cache["gen"] += 1


def build():
    out = {"generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    for key, fn in (("obsidian", scan_obsidian), ("claudeMemory", scan_memory), ("worktrees", scan_worktrees)):
        try:
            out[key] = fn()
        except Exception as e:  # noqa: BLE001
            out[key] = {"error": _error_text("The %s scan" % key, e), "items": []}
    return out


_build_lock = threading.Lock()  # one scan at a time
_building = False


def _rebuild():
    global _building
    try:
        with _build_lock:
            with _lock:
                gen = _cache["gen"]
            data = build()
            with _lock:
                if _cache["gen"] == gen:
                    _cache.update(at=time.time(), data=data)
    finally:
        _building = False


def get_items(refresh):
    """Stale-while-revalidate: a page never waits for a 10-30 s worktree scan when an older result exists.

    refresh=True (the Refresh button) rescans now. A cache older than CACHE_TTL is returned at once and rebuilt
    in the background. Only the very first call, with nothing cached, waits for a scan.
    """
    global _building
    with _lock:
        have, age = _cache["data"], time.time() - _cache["at"]
        if have and not refresh:
            if age >= CACHE_TTL and not _building:
                _building = True
                threading.Thread(target=_rebuild, daemon=True).start()
            return have
    with _build_lock:
        with _lock:
            have, age = _cache["data"], time.time() - _cache["at"]
            if have and not refresh and age < CACHE_TTL:
                return have
            gen = _cache["gen"]
        data = build()
        with _lock:
            if _cache["gen"] == gen:
                _cache.update(at=time.time(), data=data)
        return data


# ----------------------------------------------------------- claude sessions
# Read-only viewer over Claude Code JSONL transcripts. Never runs claude, never writes.
PROJECTS_ROOT = CFG.claude_root
UUID_RE = re.compile(r"^[0-9a-f-]{36}$")
ACTIVE_SECS = 120
HEAD_STEPS = (64 * 1024, 256 * 1024, 1024 * 1024)  # grow only until a first prompt is found
TAIL_BYTES = 16 * 1024
SESSION_CAP = 300
TURN_CAP = 400
TURN_TEXT = 4000
TOOL_SUMMARY = 200
TOOLS_PER_TURN = 60


def redact(s):
    """Mask secret-shaped text. One list for the whole app: redact_patterns.SECRET_RES (names/emails stay)."""
    if not s:
        return ""
    return redact_patterns.mask(s, "[redacted]")


def safe_text(s, n):
    """Redact first (on a slice a little longer than n), then clip."""
    return clip(redact((s or "")[: n + 2000]), n)


def _error_text(where, e):
    """Generic error text for an HTTP reply: exception type only, never the message (it can hold a path or
    a secret). The detail goes to the local log, secrets masked."""
    name = type(e).__name__
    try:
        log("%s: %s: %s" % (where, name, safe_text(str(e), 300)))
    except Exception:  # noqa: BLE001
        pass
    return "%s: %s hit an error (details in the local log)." % (name, where)


def decode_project(name):
    m = re.match(r"^([A-Za-z])--(.*)$", name)
    if m:
        decoded = m.group(1).upper() + ":/" + m.group(2).replace("-", "/")
    else:
        decoded = name.replace("-", "/")
    h = os.path.expanduser("~")
    if h and h != "~" and len(h) > 3:
        h_dec = h.rstrip("\\/").replace("\\", "/").replace("-", "/")
        mh = re.match(r"^" + re.escape(h_dec) + r"(?=/|$)", decoded, flags=re.I)
        if mh:
            decoded = "~" + decoded[mh.end():]
    return brain_rag.mask_home_path(decoded)


def _mask_session_row(row):
    """Return a shallow copy of a session row with home-directory prefixes masked in cwd/project."""
    if not isinstance(row, dict):
        return row
    out = dict(row)
    if isinstance(out.get("cwd"), str) and out["cwd"]:
        out["cwd"] = brain_rag.mask_home_path(out["cwd"])
    if isinstance(out.get("project"), str) and out["project"]:
        out["project"] = brain_rag.mask_home_path(out["project"])
    return out


WRAPPER_START = ("<command-", "<local-command", "<system-reminder", "Caveat:", "[Request interrupted",
                 "<user-prompt-submit-hook", "<ide_", "<task-notification", "<bash-")
SYS_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


def block_text(content):
    """Plain text of a message.content (string or block list); '' for tool-result-only content."""
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                parts.append(b["text"])
    return "\n".join(parts)


def real_user_text(o):
    """Text of a genuine typed user prompt, else ''. Skips tool results, meta and wrapper messages."""
    if o.get("type") != "user" or o.get("isSidechain") or o.get("isMeta"):
        return ""
    m = o.get("message")
    t = block_text(m.get("content")) if isinstance(m, dict) else ""
    t = SYS_REMINDER.sub("", t).strip()
    if not t or t.startswith(WRAPPER_START):
        return ""
    return t


STR_PROMPT = re.compile(r'"content":"((?:[^"\\]|\\.)*)', re.S)
BLK_PROMPT = re.compile(r'"type":"text","text":"((?:[^"\\]|\\.)*)', re.S)


def partial_prompt(raw):
    """First-prompt text from a truncated (huge, e.g. image-carrying) user line."""
    text = raw.decode("utf-8", "replace")
    if '"type":"user"' not in text[:4000]:
        return ""
    for rx in (BLK_PROMPT, STR_PROMPT):
        m = rx.search(text)
        if m:
            frag = m.group(1)
            if frag.endswith("\\"):
                frag = frag[:-1]
            try:
                t = json.loads('"' + frag + '"')
            except ValueError:
                t = frag
            t = SYS_REMINDER.sub("", t).strip()
            if t and not t.startswith(WRAPPER_START):
                return t
    return ""


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


_head_cache = {}  # path -> dict; the head never changes once a prompt is found
_head_cache_lock = threading.Lock()


def scan_head(path, size):
    with _head_cache_lock:
        c = _head_cache.get(path)
    if c and (c["prompt"] or c["size"] == size):
        return c
    res = {"size": size, "prompt": "", "startedAt": "", "cwd": "", "branch": "", "sample": 0, "count": 0}
    with open(path, "rb") as fh:
        for step in HEAD_STEPS:
            fh.seek(0)
            data = fh.read(step)
            lines = data.split(b"\n")
            complete = len(data) >= size or data.endswith(b"\n")
            res.update(prompt="", sample=len(data),
                       count=data.count(b'"type":"user"') + data.count(b'"type":"assistant"'))
            for i, raw in enumerate(lines):
                if not raw.strip():
                    continue
                last_partial = i == len(lines) - 1 and not complete
                o = None
                if not last_partial:
                    try:
                        o = json.loads(raw)
                    except ValueError:
                        continue
                if isinstance(o, dict):
                    res["startedAt"] = res["startedAt"] or str(o.get("timestamp") or "")
                    res["cwd"] = res["cwd"] or str(o.get("cwd") or "")
                    res["branch"] = res["branch"] or str(o.get("gitBranch") or "")
                    if not res["prompt"]:
                        res["prompt"] = real_user_text(o)
                elif last_partial and not res["prompt"]:
                    res["prompt"] = partial_prompt(raw[:300000])
                if res["prompt"] and res["cwd"] and res["startedAt"]:
                    break
            if res["prompt"] or len(data) >= size:
                break
    res["prompt"] = safe_text(re.sub(r"\s+", " ", res["prompt"]), 160)
    with _head_cache_lock:
        if len(_head_cache) >= 500:
            for old in list(_head_cache)[:100]:
                _head_cache.pop(old, None)
        _head_cache[path] = res
    return res


def scan_tail(path, size):
    out = {"cwd": "", "branch": "", "sample": 0, "count": 0, "title": ""}
    off = max(0, size - TAIL_BYTES)
    with open(path, "rb") as fh:
        fh.seek(off)
        data = fh.read(TAIL_BYTES)
    out["sample"] = len(data)
    out["count"] = data.count(b'"type":"user"') + data.count(b'"type":"assistant"')
    lines = data.split(b"\n")
    if off > 0:
        lines = lines[1:]  # first line is cut
    for raw in reversed(lines):
        if not raw.strip():
            continue
        try:
            o = json.loads(raw)  # a partial last line (live write) fails here and is skipped
        except ValueError:
            continue
        if not isinstance(o, dict):
            continue
        out["cwd"] = out["cwd"] or str(o.get("cwd") or "")
        out["branch"] = out["branch"] or str(o.get("gitBranch") or "")
        if o.get("type") == "ai-title" and not out["title"]:
            out["title"] = str(o.get("aiTitle") or "")
    return out


def one_session(pdir, fname):
    path = os.path.join(PROJECTS_ROOT, pdir, fname)
    st = os.stat(path)
    size = st.st_size
    if size == 0:
        return None
    head, tail = scan_head(path, size), scan_tail(path, size)
    sampled = min(size, head["sample"] + tail["sample"])
    est = (head["count"] + tail["count"]) * size / sampled if sampled else 0
    if head["sample"] >= size:
        est = head["count"]
    return {
        "id": fname[:-6], "source": "claude", "project": decode_project(pdir), "projectDir": pdir,
        "cwd": brain_rag.mask_home_path(tail["cwd"] or head["cwd"]), "gitBranch": tail["branch"] or head["branch"],
        "firstPrompt": head["prompt"], "title": safe_text(tail["title"], 120),
        "lastActivity": iso(st.st_mtime), "startedAt": head["startedAt"],
        "sizeBytes": size, "messageCount": int(round(est)),
        "active": (time.time() - st.st_mtime) <= ACTIVE_SECS,
    }


def scan_sessions():
    items, errors = [], 0
    try:
        pdirs = os.listdir(PROJECTS_ROOT)
    except OSError:  # no Claude transcripts folder on this machine: show an empty list, not an error
        pdirs = []
    for pdir in pdirs:
        pp = os.path.join(PROJECTS_ROOT, pdir)
        if not os.path.isdir(pp):
            continue
        try:
            names = [n for n in os.listdir(pp) if n.endswith(".jsonl") and UUID_RE.match(n[:-6])]
        except OSError:
            continue
        for n in names:
            try:
                s = one_session(pdir, n)
                if s:
                    items.append(s)
            except Exception:  # noqa: BLE001  one bad file must not hide the rest
                errors += 1
    try:
        agy_rows = agy_sess.list_rows()
    except Exception:  # noqa: BLE001  agy trouble must never hide the Claude list
        agy_rows, errors = [], errors + 1
    try:
        extra_rows = extra_sess.list_rows()
    except Exception:  # noqa: BLE001  extra session trouble must never hide Claude/agy
        extra_rows, errors = [], errors + 1
    items.extend(_mask_session_row(r) for r in agy_rows)
    items.extend(_mask_session_row(r) for r in extra_rows)
    items.sort(key=lambda s: s["lastActivity"], reverse=True)
    total = len(items)
    n_agy = len(agy_rows)
    n_extra = len(extra_rows)
    act_agy = sum(1 for s in agy_rows if s["active"])
    act_extra = sum(1 for s in extra_rows if s["active"])
    counts = {"claude": total - n_agy - n_extra, "agy": n_agy}
    active_counts = {"claude": sum(1 for s in items if s["active"]) - act_agy - act_extra, "agy": act_agy}
    for s in extra_rows:
        sk = s.get("source") or "cursor"
        counts[sk] = counts.get(sk, 0) + 1
        if s.get("active"):
            active_counts[sk] = active_counts.get(sk, 0) + 1
    return {"generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "items": items[:SESSION_CAP], "total": total, "capped": total > SESSION_CAP,
            "activeCount": sum(1 for s in items if s["active"]), "skipped": errors,
            "counts": counts,
            "activeCounts": active_counts}


def human_size(n):
    return "%d B" % n if n < 1024 else "%.1f KB" % (n / 1024) if n < 1048576 else "%.1f MB" % (n / 1048576)


def tool_summary(inp):
    if not isinstance(inp, dict):
        return ""
    for k in ("command", "file_path", "path", "pattern", "url", "query", "description", "skill", "prompt", "subject"):
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            return re.sub(r"\s+", " ", v[:600])  # redacted + clipped later, only for kept turns
    return ""


def read_transcript(path):
    """Stream the file line by line (bytes); keep only the last TURN_CAP turns."""
    from collections import deque
    turns = deque(maxlen=TURN_CAP)
    total = 0
    last_aid = None
    with open(path, "rb") as fh:
        max_line = 2 * 1024 * 1024
        while True:
            raw = fh.readline(max_line + 1)
            if not raw:
                break
            if len(raw) > max_line:
                while raw and not raw.endswith(b"\n"):
                    raw = fh.readline(max_line + 1)
                continue
            if b'"type":"user"' not in raw and b'"type":"assistant"' not in raw:
                continue
            try:
                o = json.loads(raw)
            except ValueError:
                continue  # bad or still-being-written line
            if not isinstance(o, dict) or o.get("isSidechain"):
                continue
            t, m = o.get("type"), o.get("message")
            if t not in ("user", "assistant") or not isinstance(m, dict):
                continue
            ts = str(o.get("timestamp") or "")
            content = m.get("content")
            if t == "assistant":
                text, tools = [], []
                for b in content if isinstance(content, list) else []:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "text":
                        text.append(b.get("text") or "")
                    elif b.get("type") == "tool_use":
                        tools.append({"name": clip(str(b.get("name") or "tool"), 60),
                                      "summary": tool_summary(b.get("input"))})
                if not text and not tools:
                    continue
                aid = m.get("id")
                if turns and turns[-1]["role"] == "assistant" and aid and aid == last_aid:
                    turns[-1]["_text"].extend(text)
                    turns[-1]["tools"].extend(tools)
                else:
                    total += 1
                    turns.append({"role": "assistant", "ts": ts, "_text": text, "tools": tools})
                    last_aid = aid
                continue
            if o.get("isMeta"):
                continue
            blocks = content if isinstance(content, list) else []
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    c = b.get("content")
                    n = len(c) if isinstance(c, str) else len(json.dumps(c)) if c is not None else 0
                    if turns and turns[-1]["role"] == "assistant":
                        turns[-1]["tools"].append({"name": "tool result", "summary": human_size(n) + (
                            " (error)" if b.get("is_error") else "")})
            text = SYS_REMINDER.sub("", block_text(content)).strip()
            if any(isinstance(b, dict) and b.get("type") == "image" for b in blocks):
                text = (text + "\n[image]").strip()
            if text:
                total += 1
                turns.append({"role": "user", "ts": ts, "_text": [text], "tools": []})
                last_aid = None
    out = []
    for tr in turns:
        extra = max(0, len(tr["tools"]) - TOOLS_PER_TURN)
        tools = tr["tools"][:TOOLS_PER_TURN]
        tools = [{"name": x["name"], "summary": safe_text(x["summary"], TOOL_SUMMARY)} for x in tools]
        if extra:
            tools.append({"name": "+%d more" % extra, "summary": ""})
        out.append({"role": tr["role"], "ts": tr["ts"],
                    "text": safe_text("\n\n".join(tr["_text"]).strip(), TURN_TEXT), "tools": tools})
    return out, total


def session_detail(project, sid):
    """Returns (status, payload). Names must match an existing project dir and the uuid pattern."""
    if not isinstance(sid, str) or not UUID_RE.match(sid):
        return 400, {"error": "bad session id"}
    try:
        known = {n for n in os.listdir(PROJECTS_ROOT) if os.path.isdir(os.path.join(PROJECTS_ROOT, n))}
    except OSError:
        return 404, {"error": "projects folder not found"}
    if project not in known:
        return 400, {"error": "unknown project"}
    path = os.path.join(PROJECTS_ROOT, project, sid + ".jsonl")
    if not os.path.isfile(path):
        return 404, {"error": "session not found"}
    t0 = time.time()
    turns, total = read_transcript(path)
    meta = one_session(project, sid + ".jsonl") or {}
    meta.pop("firstPrompt", None)
    return 200, {"session": meta, "turns": turns, "totalTurns": total, "truncated": total > len(turns),
                 "elapsedMs": int((time.time() - t0) * 1000)}


class SWR:
    """Stale-while-revalidate cache (same idea as get_items)."""

    def __init__(self, fn, ttl=CACHE_TTL):
        self.fn, self.ttl = fn, ttl
        self.at, self.data, self.building = 0.0, None, False
        self.lock, self.build_lock = threading.Lock(), threading.Lock()

    def _rebuild(self):
        try:
            with self.build_lock:
                d = self.fn()
                with self.lock:
                    self.at, self.data = time.time(), d
        finally:
            self.building = False

    def get(self, refresh=False):
        with self.lock:
            have, age = self.data, time.time() - self.at
            if have and not refresh:
                if age >= self.ttl and not self.building:
                    self.building = True
                    threading.Thread(target=self._rebuild, daemon=True).start()
                return have
        with self.build_lock:
            with self.lock:
                have, age = self.data, time.time() - self.at
                if have and not refresh and age < self.ttl:
                    return have
            d = self.fn()
            with self.lock:
                self.at, self.data = time.time(), d
            return d


GEMINI_ROOT = CFG.agy_root
CODEX_ROOT = CFG.codex_root
CURSOR_ROOT = CFG.cursor_root
_insights_extra_repos = []  # folders analysed this run (Insights > Repo); newest INSIGHTS_EXTRA_REPOS_CAP kept
_extra_repos_lock = threading.Lock()
INSIGHTS_EXTRA_REPOS_CAP = 20


def _extra_repos_snapshot():
    with _extra_repos_lock:
        return list(_insights_extra_repos)


class _RouteGate:
    """One in-flight run per route plus a minimum gap between run starts. Never blocks: the caller sends 429.

    The gap counts only runs that actually started: leave(started=False) (a bad request, a cache hit, no CLI found)
    does not stamp it, so a typo or a cached answer never makes the next real request wait."""

    def __init__(self, label, min_interval=5.0):
        self.label = label
        self.min_interval = min_interval
        self._run = threading.Lock()
        self._meta = threading.Lock()
        self._last = None
        self._entered_at = None

    def enter(self):
        """Return None when the caller may run (then call leave()), else a 429 JSON body."""
        if not self._run.acquire(blocking=False):
            return {"error": "busy", "message": "%s is already running. Wait for it to finish." % self.label}
        with self._meta:
            now = time.monotonic()
            if self._last is not None and now - self._last < self.min_interval:
                self._run.release()
                wait = max(1, int(round(self.min_interval - (now - self._last))))
                return {"error": "rate_limited", "message": "%s ran a moment ago. Try again in %d s." % (self.label, wait)}
            self._entered_at = now
        return None

    def leave(self, started=True):
        """started: a run really began (git / an AI CLI was started). Only then the gap timestamp is set."""
        if started:
            with self._meta:
                self._last = self._entered_at if self._entered_at is not None else time.monotonic()
        self._run.release()


# POST /api/insights/impact/ai-summary starts a local AI CLI; POST /api/insights/repo-analyze runs git / gh.
ROUTE_GATES = {"impact_ai": _RouteGate("AI summary"), "repo_analyze": _RouteGate("Repo analysis")}
WATCHED_REPOS_FILE = os.path.join(DATA_DIR, "watched-repos.local.json")
_watched_lock = threading.RLock()
_GH_WATCH_RE = re.compile(r"^(?:https?://github\.com/|git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100})(?:\.git)?/?$")
_GH_SLUG_WATCH_RE = re.compile(r"^([A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100})$")


def _watched_repo_id(target):
    """Opaque stable 12-hex id for a stored watched-repo target (normalised before hashing; zero disk I/O)."""
    s = str(target or "").strip()
    if _GH_WATCH_RE.match(s) or _GH_SLUG_WATCH_RE.match(s) or s[:2] in ("\\\\", "//", "\\/", "/\\"):
        norm = s.lower()
    else:
        norm = os.path.normpath(os.path.expanduser(s)).replace("\\", "/").lower()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]


def _resolve_watched_local_path(t):
    """Return expanded local directory path if safe and existing, else None. Never touches disk for UNC/unsafe paths."""
    s = str(t or "").strip()
    if not s or len(s) > 400 or any(c in s for c in ("\x00", "\r", "\n")):
        return None
    if not pathcheck.is_safe_local_path(s):
        return None
    expanded = os.path.expanduser(s) if s.startswith("~") else s
    return expanded if os.path.isdir(expanded) else None


def _classify_watched_target(t):
    s = str(t or "").strip()
    if not s or len(s) > 400 or any(c in s for c in ("\x00", "\r", "\n")):
        return None
    # UNC / device / sensitive paths are refused before isdir (no SMB lookup on Windows)
    local = _resolve_watched_local_path(s)
    if local:
        return "local_repo" if os.path.exists(os.path.join(local, ".git")) else "folder"
    if _GH_WATCH_RE.match(s) or _GH_SLUG_WATCH_RE.match(s):
        return "git_url"
    return None


def _load_watched_repos():
    with _watched_lock:
        try:
            with open(WATCHED_REPOS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return [str(x).strip() for x in data if isinstance(x, str) and x.strip()][:50]
        except Exception:  # noqa: BLE001
            pass
        return []


def _save_watched_repos(items):
    clean = []
    seen = set()
    for x in items:
        s = str(x or "").strip()
        if not s or s.lower() in seen:
            continue
        seen.add(s.lower())
        clean.append(s)
        if len(clean) >= 50:
            break
    with _watched_lock:
        data = json.dumps(clean, indent=2).encode("utf-8")
        io_util.atomic_write_bytes(WATCHED_REPOS_FILE, data, mode=0o600, fsync=True)
    return clean


WATCHED_IGNORED_FILE = os.path.join(DATA_DIR, "watched-ignored.local.json")
# RLock: _mutate_ignored holds it across load + change + save, and _load/_save_ignored take it again inside.
_ignored_lock = threading.RLock()
IGNORED_CAP = 500
IGNORE_BATCH_MAX = 200
MAX_IGNORE_BODY = 65536
_IGNORE_KEY_RE = re.compile(r"^[A-Za-z0-9._:/\-]{1,500}$")  # 500 = repo_identity.canonical_origin's limit


def _load_ignored():
    """[{key,label,at}] of repos hidden from watched folders; [] when the file is missing or unreadable."""
    with _ignored_lock:
        try:
            with open(WATCHED_IGNORED_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:  # noqa: BLE001
            return []
    out = []
    if isinstance(data, list):
        for x in data:
            if isinstance(x, dict) and isinstance(x.get("key"), str) and _IGNORE_KEY_RE.match(x["key"]):
                out.append({"key": x["key"], "label": safe_text(x.get("label") or "", 80),
                            "at": x.get("at") if isinstance(x.get("at"), (int, float)) else 0})
    return out[:IGNORED_CAP]


def _save_ignored(items):
    clean, seen = [], set()
    for x in items:
        k = x.get("key")
        if not isinstance(k, str) or k in seen or not _IGNORE_KEY_RE.match(k):
            continue
        seen.add(k)
        clean.append({"key": k, "label": safe_text(x.get("label") or "", 80),
                      "at": x.get("at") if isinstance(x.get("at"), (int, float)) else int(time.time())})
        if len(clean) >= IGNORED_CAP:
            break
    with _ignored_lock:
        data = json.dumps(clean, indent=2).encode("utf-8")
        io_util.atomic_write_bytes(WATCHED_IGNORED_FILE, data, mode=0o600, fsync=True)
    return clean


def _mutate_ignored(fn):
    """Atomic read-modify-write of the ignore list. fn(current_list) returns the new list, or None to leave the
    file alone. Two requests changing different keys at the same time both survive."""
    with _ignored_lock:
        new = fn(_load_ignored())
        if new is None:
            return None
        return _save_ignored(new)


def _ignored_key_set():
    return {x["key"] for x in _load_ignored()}


def _is_ignored(key):
    return key in _ignored_key_set()


def _unignore_for_explicit(target):
    """An explicitly added repo folder wins: drop its identity from the ignore list."""
    try:
        t = str(target or "").strip()
        if not pathcheck.is_safe_local_path(t) and not _GH_WATCH_RE.match(t) and not _GH_SLUG_WATCH_RE.match(t):
            return
        if pathcheck.is_safe_local_path(t) and os.path.isdir(t) and os.path.exists(os.path.join(t, ".git")):
            k = repo_identity.ignore_key(t)
        else:
            k = repo_identity.canonical_origin(t) if not os.path.isdir(t) else ""
        if k:
            def _drop(cur):
                rest = [x for x in cur if x["key"] != k]
                return rest if len(rest) != len(cur) else None
            _mutate_ignored(_drop)
    except Exception:  # noqa: BLE001
        pass


def _team_repo_paths(limit=None):
    """Expand tracked repos + watched folders into deduplicated local git repository directories (read-only)."""
    cap = int(limit or getattr(team_insights, "MAX_REPOS", 10))
    # discover widely, then keep the most recently active: stopping at the first `cap`
    # repos hid the ones actually being worked in
    scan_cap = max(cap, live.REPO_SCAN_CAP)
    with _extra_repos_lock:
        extra_snap = list(_insights_extra_repos)
    raw_targets = list(REPOS) + _load_watched_repos() + extra_snap
    skip_dirs = frozenset(("node_modules", ".git", ".venv", "venv", "dist", "build", "__pycache__", "target", ".next", ".cache"))
    found = []
    seen = set()
    ignored = _ignored_key_set()
    skipped = [0]

    def _walk(root_dir, depth=0):
        if depth > 3 or len(found) >= scan_cap:
            return
        has_git = os.path.exists(os.path.join(root_dir, ".git"))
        if has_git and depth > 0:
            if ignored and repo_identity.ignore_key(root_dir) in ignored:
                skipped[0] += 1  # explicit repo targets are depth 0 and never reach this check
                return
            norm = os.path.normpath(root_dir)
            key = norm.lower()
            if key not in seen:
                seen.add(key)
                found.append(norm)
            return
        before = len(found)
        skipped_before = skipped[0]
        try:
            for entry in os.scandir(root_dir):
                if len(found) >= scan_cap:
                    break
                if entry.is_dir(follow_symlinks=False) and entry.name not in skip_dirs and not entry.name.startswith("."):
                    _walk(entry.path, depth + 1)
        except OSError:
            pass
        if not has_git and depth == 0 and len(found) == before and skipped[0] == skipped_before:
            # no repo anywhere inside: the folder itself is the project (a non-git project)
            norm = os.path.normpath(root_dir)
            if norm.lower() not in seen:
                seen.add(norm.lower())
                found.append(norm)
        if has_git and depth == 0 and len(found) < scan_cap:
            norm = os.path.normpath(root_dir)
            key = norm.lower()
            inside = len(found) - before  # repos found below it: 2+ means this is a workspace folder, not a project
            if key not in seen and (inside == 0 or (inside < 2 and os.path.isfile(os.path.join(norm, ".git", "HEAD")))):
                seen.add(key)
                found.append(norm)

    for t in raw_targets:
        if len(found) >= scan_cap:
            break
        if isinstance(t, str) and t.strip() and pathcheck.is_safe_local_path(t) and os.path.isdir(t.strip()):
            _walk(t.strip(), 0)
    # Identity = git origin: worktrees and second clones of one repo collapse into ONE entry (the main
    # checkout). Local-only on purpose: GitHub links in REPOS are skipped by the isdir() gate above, so a
    # link never adds a second Team entry for a repo that is already cloned.
    groups = repo_identity.group_checkouts(found)
    if len(groups) > cap:
        groups.sort(key=lambda g: max(team_insights._repo_recent_mtime(c) for c in g["checkouts"]), reverse=True)
    out = []
    seen_out = set()
    for g in groups[:cap]:
        p = g["primary"]
        wt = repo_identity.worktree_info(p) if not repo_identity.is_main_checkout(p) else None
        if wt and os.path.isdir(os.path.join(wt["original"], ".git")):
            p = wt["original"]  # only worktrees are watched: the project is still the ORIGINAL repo, never a worktree row
        rk = os.path.normcase(os.path.realpath(p))
        if rk in seen_out:
            continue
        seen_out.add(rk)
        out.append(p)
    return out


def _watched_repos_public():
    out = []
    for t in _load_watched_repos():
        kind = _classify_watched_target(t) or "missing"
        out.append({"id": _watched_repo_id(t), "target": brain_rag.mask_home_path(t), "kind": kind})
    ign = _load_ignored()
    return {"items": out, "ignored": ign, "ignoredCount": len(ign)}


_PREVIEW_CAP = 300
_PREVIEW_BUDGET = 3.0
_PREVIEW_SCAN_CAP = live.REPO_SCAN_CAP  # same checkout cap as the Live scan so counts agree; the 300 cap applies to repos


_preview_lock = threading.Lock()
_PREVIEW_GROUP_CHUNK = 25


def _group_within_deadline(paths, deadline, state):
    """repo_identity.group_checkouts in chunks, stopping at the deadline (sets state["truncated"]).
    Groups split across chunks are merged and their primary re-chosen with group_checkouts' own rule."""
    merged, order, redo = {}, [], set()
    for i in range(0, len(paths), _PREVIEW_GROUP_CHUNK):
        if time.monotonic() > deadline:
            state["truncated"] = True
            break
        for g in repo_identity.group_checkouts(paths[i:i + _PREVIEW_GROUP_CHUNK]):
            k = (g["kind"], g["key"])
            if k not in merged:
                merged[k] = dict(g, checkouts=list(g["checkouts"]))
                order.append(k)
            else:
                merged[k]["checkouts"].extend(g["checkouts"])
                redo.add(k)
    for k in redo:
        g = merged[k]
        members = g["checkouts"]
        mains = [m for m in members if repo_identity.is_main_checkout(m)]
        pool = mains or members
        primary = pool[0] if len(pool) == 1 else max(pool, key=lambda m: (repo_identity._mtime(m), m))
        g["primary"], g["name"] = primary, repo_identity.project_name(primary)
    return [merged[k] for k in order]


def _preview_folder(folder):
    """Read-only expansion of a folder with the live-scan rules; names and identity keys only, no git, no network."""
    deadline = time.monotonic() + _PREVIEW_BUDGET
    skip_dirs = frozenset(("node_modules", ".git", ".venv", "venv", "dist", "build", "__pycache__", "target", ".next", ".cache"))
    found = []
    state = {"truncated": False}
    root = os.path.normpath(folder)
    root_git = os.path.exists(os.path.join(root, ".git"))
    # breadth-first: depth-1 repos are found before descending anywhere, and a repo is never entered
    queue = [(root, 0)]
    qi = 0
    while qi < len(queue) and not state["truncated"]:
        cur, depth = queue[qi]
        qi += 1
        if time.monotonic() > deadline:
            state["truncated"] = True
            break
        try:
            entries = list(os.scandir(cur))
        except OSError:
            continue
        for entry in entries:
            try:
                if not entry.is_dir(follow_symlinks=False) or entry.name in skip_dirs or entry.name.startswith("."):
                    continue
                if time.monotonic() > deadline:
                    state["truncated"] = True
                    break
                if os.path.exists(os.path.join(entry.path, ".git")):
                    if len(found) >= _PREVIEW_SCAN_CAP:
                        state["truncated"] = True
                        break
                    found.append(os.path.normpath(entry.path))
                elif depth + 1 < 3:  # repos sit at depth 1..3, as in the live walk
                    queue.append((entry.path, depth + 1))
            except OSError:
                continue
    inside = len(found)
    if not state["truncated"] or found:
        if not root_git and inside == 0:
            found.append(root)  # no repo inside: the folder itself is the project
        elif root_git and (inside == 0 or (inside < 2 and os.path.isfile(os.path.join(root, ".git", "HEAD")))):
            found.append(root)
    groups = _group_within_deadline(found, deadline, state)
    ignored = _ignored_key_set()
    explicit = set()
    for t in list(REPOS) + _load_watched_repos():
        if isinstance(t, str) and t.strip() and pathcheck.is_safe_local_path(t) and os.path.isdir(t.strip()):
            explicit.add(os.path.normcase(os.path.realpath(t.strip())))
    now = time.time()
    repos = []
    for g in groups[:_PREVIEW_CAP]:
        newest = 0.0
        out_of_time = time.monotonic() > deadline
        if out_of_time:
            state["truncated"] = True  # extra worktrees are skipped, but the main checkout's age is still read
        cks = [g["primary"]] + [c for c in g["checkouts"] if c != g["primary"]][:3]
        for c in cks:
            if time.monotonic() > deadline and c is not g["primary"]:
                state["truncated"] = True
                break
            try:
                gd, _cm = repo_identity._git_dirs(c)
            except Exception:  # noqa: BLE001
                gd = ""
            for cand in ((os.path.join(gd, "logs", "HEAD"), os.path.join(gd, "HEAD")) if gd else (c,)):
                try:
                    newest = max(newest, os.stat(cand).st_mtime)
                    break
                except OSError:
                    pass
        age = max(0, int(now - newest)) if newest else None
        watched = any(os.path.normcase(os.path.realpath(c)) in explicit for c in g["checkouts"]) if not out_of_time else False
        repos.append({"name": safe_text(g.get("name") or "", 80), "key": g["ikey"], "checkouts": len(g["checkouts"]),
                      "lastActivityAge": age, "idleDays": (age // 86400) if age is not None else None,
                      "ignored": g["ikey"] in ignored, "alreadyWatched": watched})
    if len(groups) > _PREVIEW_CAP:
        state["truncated"] = True
    return {"folder": safe_text(os.path.basename(os.path.normpath(folder)) or "folder", 80),
            "repos": repos, "truncated": state["truncated"]}


def _bust_repo_caches():
    live_feed._repo_cache = (0.0, live_feed._repo_cache[1])  # stale: rescans in the background, old rows shown meanwhile
    _live_invalidate()
# Both parsers scan the default 121-day window; only /api/usage-summary?period=month widens it to 400 days (once, shared cache).
insights = session_insights.SessionInsights(PROJECTS_ROOT)
agy = agy_insights.AgyInsights(GEMINI_ROOT)
agy_sess = agy_sessions.AgySessions(GEMINI_ROOT, safe_text, insights=agy)
extra_sess = extra_sessions.ExtraSessions(CODEX_ROOT, CURSOR_ROOT, safe_text)
usage = usage_summary.UsageSummary(insights, agy)
token_eff = token_efficiency.TokenEfficiency(insights, agy, memory_dir=MEMORY_DIR)
outcomes = session_outcomes.SessionOutcomes(
    PROJECTS_ROOT, GEMINI_ROOT, repos=REPOS, outcomes_cfg=CFG.outcomes, safe_text=safe_text, ttl=impact_summary.DEFAULT_TTL, extra_sessions=extra_sess
)
impact = impact_summary.ImpactSummary(
    outcomes,
    repos=REPOS,
    outcomes_cfg=CFG.outcomes,
    token_eff=token_eff,
    usage_summary=usage,
    safe_text=safe_text,
    ttl=impact_summary.DEFAULT_TTL,
)
team = team_insights.TeamInsights(
    repos=REPOS,
    outcomes_cfg=CFG.outcomes,
    safe_text=safe_text,
    ttl=team_insights.DEFAULT_TTL,
)
sessions_cache = SWR(scan_sessions)
def _live_terminal_rows():
    """Return managed and wrapped terminal summaries (basenames only, never raw paths) for /api/live."""
    if not TERMINALS_ENABLED:
        return []
    with _term_lock:
        mgr = _term["mgr"]
        wrapped = set(_term_wrapped_pids)
    if mgr is None:
        return []
    rows = []
    for info in mgr.list():
        cwd = info.get("cwd") or ""
        repo_name = os.path.basename(os.path.normpath(cwd)) if cwd else ""
        sid = info.get("id") or ""
        adapter = str(info.get("adapter") or "")
        st = info.get("status")
        rows.append({
            "id": sid,
            "adapter": adapter,
            "name": info.get("label") or adapter or "Terminal",
            "repoName": repo_name,
            "status": st,
            "exit_code": info.get("exit_code"),
            "created": info.get("started"),
            "waitingPrompt": (info.get("waiting_prompt") or "") if st == "waiting" else "",
            "pid": info.get("pid"),
            "wrapped": sid in wrapped or adapter.startswith("wrap"),
        })
    return rows


def _live_external_rows():
    """Return read-only external terminal items for /api/live (cached 5s, never reads CLI args)."""
    from . import external_terminals as _ext  # noqa: PLC0415
    from . import proc_cwd  # noqa: PLC0415
    rows = []
    for it in _ext.discover(exclude_pids=_active_terminal_pids()).get("items", []):
        w = proc_cwd.where_item(it)
        rows.append(dict(it, workDir=w["dir"], workRepo=w["repo"], workSpace=w["workspace"], workRepos=w["repos"], workCwd=w["cwd"], workTree=w.get("worktree", "")))
    return rows


def _live_outcome_map():
    """Non-blocking peek of in-memory session outcomes cache (zero disk/git I/O, never waits on warmup)."""
    out = {}
    try:
        if not outcomes._lock.acquire(blocking=False):
            return out
        try:
            entries = sorted(outcomes._resp_cache.values(), key=lambda x: x[0], reverse=True)
        finally:
            outcomes._lock.release()
        for _ts, payload in entries:
            for it in (payload.get("items") or []):
                if not isinstance(it, dict):
                    continue
                raw_id = str(it.get("sessionId") or str(it.get("id") or "").rsplit(":", 1)[-1] or "")
                if not raw_id or raw_id in out:
                    continue
                st = str(it.get("status") or it.get("resolution") or "")
                commits = it.get("commits") or []
                out[raw_id] = {"status": st, "commits": len(commits) if isinstance(commits, list) else 0}
    except Exception:  # noqa: BLE001
        pass
    return out


def _live_repo_matcher(cwd, repo_name):
    """Map a session cwd or repo name to a tracked term_repos() id (r<hash>); never returns raw paths."""
    try:
        repos = term_repos()
        if cwd and os.path.isdir(cwd):
            norm = os.path.normcase(os.path.realpath(cwd))
            for r in repos:
                if os.path.normcase(os.path.realpath(r["_path"])) == norm:
                    return r["id"]
        target = str(repo_name or "").strip().lower()
        if target:
            for r in repos:
                if str(r.get("name") or "").strip().lower() == target:
                    return r["id"]
    except Exception:  # noqa: BLE001
        pass
    return ""


def _live_kill_tripped():
    """Kill switch for browser replies. Always honoured, also when managed terminals are off: the live manager's
    switch when it exists, plus the persisted paneboard-killswitch.json. Any error reading either = tripped."""
    with _term_lock:
        mgr = _term["mgr"]
    if mgr is not None:
        try:
            if mgr.kill_switch.is_tripped():
                return True
        except Exception:  # noqa: BLE001
            return True
    try:
        from . import safety as _sf  # noqa: PLC0415
        path = _sf.killswitch_path_for_audit(_sf.default_audit_path(CFG))
        if not os.path.lexists(path):
            return False
        return bool(_sf.KillSwitch(persist_path=path).is_tripped())  # read-only: loads the file, writes nothing
    except Exception:  # noqa: BLE001
        return True


_reply_audit = {"log": None}
_reply_audit_lock = threading.Lock()


def _live_reply_audit():
    """AuditLog for browser replies: the managed-terminal log when it exists, else one on the same file (AuditLog
    takes a file lock and reloads the chain before each row, so two instances on one path stay one chain)."""
    with _term_lock:
        mgr = _term["mgr"]
    log = getattr(mgr, "audit", None) if mgr is not None else None
    if log is not None:
        return log
    with _reply_audit_lock:
        if _reply_audit["log"] is None:
            from . import safety as _sf  # noqa: PLC0415
            apath = _sf.default_audit_path(CFG)
            os.makedirs(os.path.dirname(apath), exist_ok=True)
            _reply_audit["log"] = _sf.AuditLog(apath, anchor=_sf.anchor_from_config(CFG))
        return _reply_audit["log"]


def _live_reply_settings():
    sm = _term_mod()
    return sm.TerminalSettings.from_config(CFG, raw=TERM_CFG)


def _live_reply_roots():
    return list(_live_reply_settings().workspace_roots)


def _live_reply_env_extra():
    return dict(_live_reply_settings().env_allow or {})


def _live_invalidate():
    try:
        with live_cache.lock:
            live_cache.at = 0.0
            live_cache.data = None
    except Exception:  # noqa: BLE001
        pass


live_replies = live.LiveReplyManager(
    PROJECTS_ROOT,
    safe_text,
    on_change=_live_invalidate,
    kill_check=_live_kill_tripped,
    enabled=lambda: LIVE_REPLY_ENABLED,
    audit=_live_reply_audit,
    roots=_live_reply_roots,
    env_extra=_live_reply_env_extra,
)
live_feed = live.LiveFeed(
    PROJECTS_ROOT,
    lambda: agy_sess.list_rows(),
    safe_text,
    _live_terminal_rows,
    _live_external_rows,
    _live_outcome_map,
    _live_repo_matcher,
    reply_states=live_replies.states,
    can_reply=live_replies.available,
    reply_sources=live_replies.sources,
    agy_transcript_path=agy_sess.transcript_path,
    extra_rows=lambda: extra_sess.list_rows(),
    repo_paths=lambda: list(REPOS) + _load_watched_repos() + _extra_repos_snapshot(),
    extra_transcript_path=extra_sess.transcript_path,
    ignored_keys=_ignored_key_set,
    repo_scan_async=True,  # git repo scan (15-20 s for ~40 repos) refreshes in the background, never blocks /api/live
)
live_cache = SWR(live_feed.snapshot, ttl=2)


def _cached_jira_issues():
    """Return cached Jira issues in memory only; never triggers a live Jira network fetch."""
    try:
        with JIRA.lock:
            c = JIRA.cache
            return list(c["items"]) if isinstance(c, dict) and isinstance(c.get("items"), list) else []
    except Exception:  # noqa: BLE001
        return []


def toolbox_usage():
    """Already-cached usage numbers only. Never starts a scan: a cold cache returns None and personalisation is skipped."""
    tok = token_eff.peek(30)
    if not tok:
        return None
    subs = None
    try:
        if getattr(insights, "ready", False):
            subs = int(insights.build(30)["totals"]["subagents"])
    except Exception:  # noqa: BLE001
        subs = None
    return {"tok": tok, "subagents": subs}


TOOLBOX = toolbox.Toolbox(TOOLBOX_CATALOG, TOOLBOX_PATHS, toolbox.GitHubRefresher(TOOLBOX_CACHE, config.env("GITHUB_BASE")), toolbox_usage)


# ------------------------------------------------------------------ MCP (read-only)
# Paneboard never writes another tool's config and never launches an MCP server. mcp_scan / mcp_snippets are imported
# lazily inside the handlers, so a broken module or catalog only breaks the MCP page, never the rest of Paneboard.
MCP_CATALOG = config.env("MCP_CATALOG") or resources.get("data", "mcp_catalog.json")
MCP_PATHS = None  # tests inject an mcp_scan.Paths; None means the real environment
MCP_TTL = 10
MCP_MAX_RESPONSE = 1024 * 1024
MCP_MAX_CHECKED = 80
MCP_CMD = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._+-]{0,127}\Z")  # bare names only: a path would turn the check into a file probe. \Z: "$" accepts "node\n"
MCP_ID = re.compile(r"^[a-z0-9-]{1,40}$")
_mcp_lock = threading.Lock()
_mcp_cache = {"at": 0.0, "data": None}


class McpUnavailable(Exception):
    pass


def _mcp_import(name):
    try:
        return importlib.import_module("." + name, __package__ or "paneboard")
    except Exception as e:  # noqa: BLE001  (ImportError, SyntaxError, anything at import time)
        raise McpUnavailable(name) from e


def _mcp_fit(data):
    """Cap the response: halve the per-client server lists until the JSON fits MCP_MAX_RESPONSE."""
    body = json.dumps(data).encode("utf-8")
    limit = max([len(c.get("servers") or []) for c in data.get("clients", [])] + [0])
    while len(body) > MCP_MAX_RESPONSE and limit > 0:
        limit //= 2
        for c in data.get("clients", []):
            if len(c.get("servers") or []) > limit:
                c["servers"] = c["servers"][:limit]
                c["truncated"] = True
        data["truncated"] = True
        body = json.dumps(data).encode("utf-8")
    if len(body) > MCP_MAX_RESPONSE:
        raise ValueError("too large")
    return body


def mcp_payload(refresh=False):
    """JSON bytes of mcp_scan.scan() plus the list of paths Paneboard looked in. Cached MCP_TTL seconds."""
    ms = _mcp_import("mcp_scan")
    with _mcp_lock:
        if not refresh and _mcp_cache["data"] is not None and time.time() - _mcp_cache["at"] < MCP_TTL:
            return _mcp_cache["data"]
        paths = MCP_PATHS or ms.Paths()
        scan_repos = list(REPOS)
        _seen_r = {os.path.normcase(os.path.abspath(p)) for p in scan_repos if isinstance(p, str) and p.strip()}
        for _rp in _team_repo_paths():
            _k = os.path.normcase(os.path.abspath(_rp))
            if _k not in _seen_r:
                _seen_r.add(_k)
                scan_repos.append(_rp)
        data = ms.scan(paths, scan_repos)
        checked = []
        try:
            repos = ms._repo_list(scan_repos)
            for ad in ms.ADAPTERS:
                for spec in ad.locate(paths, repos):
                    p = ms._display(spec.path, paths.home)
                    if p not in checked:
                        checked.append(p)
        except Exception:  # noqa: BLE001  (the list is a hint for the empty state only)
            pass
        data["checked"] = checked[:MCP_MAX_CHECKED]
        data["trackedRepos"] = len(scan_repos)
        body = _mcp_fit(data)
        _mcp_cache.update(at=time.time(), data=body)
        return body


def mcp_catalog():
    sn = _mcp_import("mcp_snippets")
    try:
        entries = sn.load_catalog(MCP_CATALOG)
    except Exception as e:  # noqa: BLE001  (CatalogError, OSError: no path or file text goes out)
        raise McpUnavailable("catalog") from e
    return sn, entries


# ------------------------------------------------------------------ managed terminals (flag, OFF by default)
# /api/terminals* only (/api/sessions is the read-only transcript lister and is not touched). sessions.py and
# safety.py are imported lazily, only when the flag is on, so a broken module can never break the rest of Paneboard.
# cwd comes ONLY from a tracked-repo id; no route accepts a client path, command line, env var or argv.
TERM_CFG = CFG.terminals if isinstance(getattr(CFG, "terminals", None), dict) else {}
TERMINALS_ENABLED = (str(os.environ.get("PANEBOARD_TERMINALS", "")).strip().lower() in ("1", "true", "on", "yes")
                     or TERM_CFG.get("enabled") is True)  # read once at start; changing it needs a restart
TERM_HOW_TO = "Set PANEBOARD_TERMINALS=1 or terminals.enabled in paneboard.config.json, then restart."


def _live_reply_flag():
    """Live / Sessions reply box (POST /api/live/reply). Opt-in (OFF by default): enable with
    PANEBOARD_LIVE_REPLY=1|true|on|yes or "liveReply": true in paneboard.config.json. The env var wins."""
    v = str(os.environ.get("PANEBOARD_LIVE_REPLY", "")).strip().lower()
    if v in ("0", "false", "off", "no"):
        return False
    if v in ("1", "true", "on", "yes"):
        return True
    return getattr(CFG, "live_reply", False) is True


LIVE_REPLY_ENABLED = _live_reply_flag()  # read once at start; changing it needs a restart
TERM_MAX_BODY = 16 * 1024
TERM_MAX_TEXT = 8 * 1024
TERM_AUDIT_MAX = 200
BRIDGE_FILENAME = "paneboard-bridge.json"
TERM_ADAPTER_ID = re.compile(r"\A[a-z0-9][a-z0-9:_-]{0,63}\Z")
TERM_REPO_ID = re.compile(r"\Ar[0-9a-f]{10}\Z")
TERM_SINCE = re.compile(r"\A[0-9]{1,19}\Z")
TERM_FIELDS = {
    "launch": {"adapter", "repo", "opts", "override_budget"},
    "send": {"text", "enter", "confirm_token", "allow_session"},
    "deny": {"token"},
    "key": {"key"},
    "kill": set(),
    "killswitch": {"action", "reason"},
    "budget_pause": {"paused", "reason"},
    "approve": {"action", "prompt_hash", "confirm_token"},
    "broadcast": {"sids", "text", "include_agents", "preview_only", "confirm_token"},
    "relay": {"from_sid", "to_sid", "mode", "preview_only", "text", "confirm_token"},
    "attach": {"adapter", "label", "repo", "cols", "rows", "pid", "command"},
    "push": {"data", "encoding"},
    "detach": {"exit_code"},
}
TERM_FACTORY = None  # tests only: callable() -> sessions.SessionManager
_term = {"mgr": None}
_term_lock = threading.Lock()
_term_wrapped_pids = {}  # sid -> int pid for wrapped sessions (excluded from external discovery)
_bridge = {"path": None}
_budget_pause_lock = threading.Lock()
_budget_pause = {"paused": False, "reason": "", "ts": ""}


def budget_pause_state():
    """Return a snapshot of the server-side budgetPause latch: {paused, reason, ts}."""
    with _budget_pause_lock:
        return dict(_budget_pause)


def budget_pause_public():
    """Public budgetPause object exposed inside /api/terminals/status and /api/budget."""
    st = budget_pause_state()
    return {"paused": bool(st["paused"]), "reason": st["reason"]}


def set_budget_pause(paused, reason=""):
    """Update the server-side budgetPause latch and return the updated snapshot."""
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _budget_pause_lock:
        _budget_pause["paused"] = bool(paused)
        _budget_pause["reason"] = reason
        _budget_pause["ts"] = ts
        return dict(_budget_pause)


def _budget_launch_paused():
    """True when launches are paused via the latch OR budgets.pauseOnCap while current budget is 'over'."""
    if budget_pause_state()["paused"]:
        return True
    if isinstance(CFG.budgets, dict) and CFG.budgets.get("pauseOnCap") is True:
        try:
            return budget.is_over(budget.current(CFG.budgets, usage))
        except Exception:  # noqa: BLE001
            return False
    return False


def _onboarding_platform():
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _onboarding_pty():
    if sys.platform.startswith("win"):
        try:
            from winpty import PtyProcess  # noqa: F401, PLC0415
            return {"available": True, "backend": "pywinpty"}
        except Exception:  # noqa: BLE001
            return {"available": False, "backend": "pipe-fallback"}
    try:
        import pty  # noqa: F401, PLC0415
        import fcntl  # noqa: F401, PLC0415
        import termios  # noqa: F401, PLC0415
        return {"available": True, "backend": "stdlib-pty"}
    except Exception:  # noqa: BLE001
        return {"available": False, "backend": "pipe-fallback"}


def _onboarding_shell_found():
    cmds = ("pwsh", "powershell", "cmd") if sys.platform.startswith("win") else ("zsh", "bash", "sh")
    return any(bool(shutil.which(c)) for c in cmds)


_DISCOVER_SKIP_NAMES = frozenset({
    "", ".", "..", "desktop", "documents", "downloads", "users", "home",
    "tmp", "temp", "appdata", "library", "node_modules", "worktrees",
    ".git", ".claude", ".gemini",
})
_DISCOVER_WORKSPACE_DIRS = ("Repo", "Repos", "Projects", "code")
_DISCOVER_CAP = 10


def _read_claude_pdir_cwd(pp):
    """Read a bounded prefix of one recent Claude transcript in pp to extract its cwd (read-only, no subprocess)."""
    try:
        names = [n for n in os.listdir(pp) if n.endswith(".jsonl") and UUID_RE.match(n[:-6])]
    except OSError:
        return ""
    if not names:
        return ""
    # Pick the newest file cheaply by mtime when multiple exist (cap stat calls)
    best_path = None
    best_mt = -1.0
    for n in names[:12]:
        fp = os.path.join(pp, n)
        try:
            mt = os.path.getmtime(fp)
        except OSError:
            continue
        if mt > best_mt:
            best_mt = mt
            best_path = fp
    if not best_path:
        return ""
    try:
        with open(best_path, "rb") as fh:
            chunk = fh.read(16384)
    except OSError:
        return ""
    for raw in chunk.split(b"\n")[:25]:
        if b'"cwd"' not in raw:
            continue
        try:
            o = json.loads(raw)
        except ValueError:
            continue
        if isinstance(o, dict) and isinstance(o.get("cwd"), str) and o["cwd"].strip():
            return o["cwd"].strip()
    return ""


_AUTO_REPO_SKIP = frozenset((
    "_wt", "worktrees", "node_modules", "venv", ".venv", "__pycache__", "build", "dist", "tmp", "temp", "target",
))


def _is_accessible_git_repo(path):
    """True when path is an existing, readable/searchable main git repository (has a .git directory)."""
    if not path or not os.path.isdir(path):
        return False
    if not os.access(path, os.R_OK | os.X_OK):
        return False
    # Linked worktrees have a `.git` file pointing to their main repo and are already discovered via their parent.
    return os.path.isdir(os.path.join(path, ".git"))


def auto_discover_local_repos(configured_repos=(), claude_root=None, agy_root=None, home_dir=None, cap=50):
    """Auto-discover accessible local git repositories on startup (read-only, zero subprocesses).

    Preserves any explicit `configured_repos` first, then scans common workspace directories
    (depth 1 and 2 for umbrella project folders) plus recent Antigravity workspaces for
    readable git repos the current OS user has access to. Deduplicated by realpath.
    """
    home = os.path.expanduser("~") if home_dir is None else home_dir
    home_real = os.path.normcase(os.path.realpath(home)) if home else ""
    out = []
    seen = set()

    def _add(raw_path):
        if not isinstance(raw_path, str) or not raw_path.strip():
            return
        try:
            norm = os.path.abspath(os.path.expanduser(raw_path.strip())).replace("\\", "/")
            real = os.path.normcase(os.path.realpath(norm))
        except OSError:
            return
        if not real or real == home_real or real in seen:
            return
        if not _is_accessible_git_repo(norm):
            return
        seen.add(real)
        out.append(norm)

    # 1) Explicit user-configured repos always come first (even if .git check skipped for tests, keep existing dirs)
    for p in configured_repos or ():
        if not isinstance(p, str) or not p.strip():
            continue
        try:
            norm = os.path.abspath(os.path.expanduser(p.strip())).replace("\\", "/")
            real = os.path.normcase(os.path.realpath(norm))
        except OSError:
            continue
        if real and real not in seen and os.path.isdir(norm):
            seen.add(real)
            out.append(norm)

    discovered = []
    seen_disc = set(seen)

    def _collect(cand):
        if len(out) + len(discovered) >= cap * 2:
            return
        try:
            norm = os.path.abspath(cand).replace("\\", "/")
            real = os.path.normcase(os.path.realpath(norm))
        except OSError:
            return
        if not real or real == home_real or real in seen_disc:
            return
        if _is_accessible_git_repo(norm):
            seen_disc.add(real)
            discovered.append(norm)

    # 2) Common workspace roots (cross-platform ~/Repo, ~/Projects, ~/code, etc. + Windows C:/Repo)
    roots = []
    if home:
        for folder in _DISCOVER_WORKSPACE_DIRS + ("projects", "src", "dev", "workspace", "workspaces", "git"):
            roots.append(os.path.join(home, folder))
    if os.name == "nt" and home_dir is None:
        for drv in ("C:/Repo", "C:/Repos", "C:/Projects", "D:/Repo", "D:/Repos"):
            roots.append(drv)

    scanned_roots = set()
    for root in roots:
        try:
            if not os.path.isdir(root) or not os.access(root, os.R_OK | os.X_OK):
                continue
            rkey = os.path.normcase(os.path.realpath(root))
            if rkey in scanned_roots:
                continue
            scanned_roots.add(rkey)
            with os.scandir(root) as it:
                entries = sorted(it, key=lambda e: e.name.lower())
        except OSError:
            continue
        for ent in entries:
            name = ent.name
            if not name or name.startswith(".") or name.lower() in _AUTO_REPO_SKIP:
                continue
            try:
                if not ent.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if _is_accessible_git_repo(ent.path):
                _collect(ent.path)
            else:
                # Depth 2: umbrella folders (e.g. ~/Repo/org/service-a)
                try:
                    with os.scandir(ent.path) as sub_it:
                        sub_entries = sorted(sub_it, key=lambda e: e.name.lower())
                except OSError:
                    continue
                for sub in sub_entries:
                    sname = sub.name
                    if not sname or sname.startswith(".") or sname.lower() in _AUTO_REPO_SKIP:
                        continue
                    try:
                        if sub.is_dir(follow_symlinks=False) and _is_accessible_git_repo(sub.path):
                            _collect(sub.path)
                    except OSError:
                        continue

    # 3) Accessible git repos referenced in recent Antigravity history workspaces (skip temp/scratchpad paths)
    if agy_root:
        hp = os.path.join(agy_root, "antigravity-cli", "history.jsonl")
        try:
            with open(hp, "rb") as fh:
                for raw in fh:
                    try:
                        obj = json.loads(raw)
                    except ValueError:
                        continue
                    ws = obj.get("workspace") if isinstance(obj, dict) else None
                    if isinstance(ws, str) and ws.strip():
                        low_ws = ws.strip().replace("\\", "/").lower()
                        if any(tok in low_ws for tok in ("/appdata/local/temp/", "/tmp/", "/var/folders/", "/scratchpad/")):
                            continue
                        _collect(ws.strip())
        except OSError:
            pass

    discovered.sort(key=lambda p: (os.path.basename(p.rstrip("/\\")).lower(), p.lower()))
    remaining = max(0, int(cap) - len(out))
    out.extend(discovered[:remaining])
    return out


def _discover_untracked_repos(configured_repos, claude_root=None, agy_root=None, home_dir=None, cap=_DISCOVER_CAP):
    """Fast read-only hint of untracked repos (basenames ONLY, never full paths, never runs subprocesses)."""
    home = os.path.expanduser("~") if home_dir is None else home_dir
    home_norm = session_outcomes.normalize_path(home).lower() if home else ""
    home_base = session_outcomes.path_basename(home).lower() if home else ""

    configured_paths = set()
    configured_names = set()
    for p in configured_repos or ():
        if not isinstance(p, str) or not p.strip():
            continue
        np = session_outcomes.normalize_path(p).lower()
        if np:
            configured_paths.add(np)
        bn = session_outcomes.path_basename(p).lower()
        if bn:
            configured_names.add(bn)

    results = []
    seen = set()

    def add_candidate(raw_path, source):
        if len(results) >= cap:
            return
        norm = session_outcomes.normalize_path(raw_path).lower() if raw_path else ""
        if norm and (norm in configured_paths or (home_norm and norm == home_norm)):
            return
        name = session_outcomes.path_basename(raw_path)
        if not name or name.startswith(".") or ":" in name:
            return
        low = name.lower()
        if low in _DISCOVER_SKIP_NAMES or (home_base and low == home_base):
            return
        if low in configured_names or low in seen:
            return
        seen.add(low)
        results.append({"name": name, "source": source})

    # 1) Existing Claude transcripts
    if claude_root and os.path.isdir(claude_root) and len(results) < cap:
        try:
            pdirs = os.listdir(claude_root)
        except OSError:
            pdirs = []
        for pdir in pdirs[:30]:
            if len(results) >= cap:
                break
            pp = os.path.join(claude_root, pdir)
            if not os.path.isdir(pp):
                continue
            cwd = _read_claude_pdir_cwd(pp)
            if cwd:
                add_candidate(cwd, "transcript")

    # 2) Existing Antigravity history.jsonl workspaces
    if agy_root and len(results) < cap:
        hp = os.path.join(agy_root, "antigravity-cli", "history.jsonl")
        try:
            if os.path.isfile(hp):
                sz = os.path.getsize(hp)
                with open(hp, "rb") as fh:
                    if sz > 200000:
                        fh.seek(sz - 200000)
                        fh.readline()
                    data = fh.read(200000)
                for raw in reversed(data.splitlines()[-400:]):
                    if len(results) >= cap:
                        break
                    if b'"workspace"' not in raw:
                        continue
                    try:
                        o = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(o, dict) and isinstance(o.get("workspace"), str) and o["workspace"].strip():
                        add_candidate(o["workspace"].strip(), "transcript")
        except OSError:
            pass

    # 3) Common workspace folders under home (~/Repo, ~/Repos, ~/Projects, ~/code)
    if home and os.path.isdir(home) and len(results) < cap:
        seen_ws_dirs = set()
        for folder in _DISCOVER_WORKSPACE_DIRS:
            if len(results) >= cap:
                break
            ws_dir = os.path.join(home, folder)
            if not os.path.isdir(ws_dir):
                continue
            try:
                ws_real = os.path.normcase(os.path.realpath(ws_dir))
            except OSError:
                ws_real = os.path.normcase(ws_dir)
            if ws_real in seen_ws_dirs:
                continue
            seen_ws_dirs.add(ws_real)
            try:
                entries = list(os.scandir(ws_dir))
            except OSError:
                continue
            entries.sort(key=lambda e: e.name.lower())
            for entry in entries[:60]:
                if len(results) >= cap:
                    break
                if entry.name.startswith("."):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if not os.path.exists(os.path.join(entry.path, ".git")):
                        continue
                except OSError:
                    continue
                add_candidate(entry.path, "workspace")

    return results


def onboarding_status():
    """Read-only environment & setup detection for GET /api/onboarding/status.
    Uses shutil.which ONLY (never executes binaries, never reads credentials, never leaks full paths)."""
    repos, seen = [], set()
    all_repos = list(REPOS)
    _seen_p = {os.path.normcase(os.path.abspath(p)) for p in all_repos if isinstance(p, str) and p.strip()}
    for _rp in _team_repo_paths():
        _k = os.path.normcase(os.path.abspath(_rp))
        if _k not in _seen_p:
            _seen_p.add(_k)
            all_repos.append(_rp)
    for p in all_repos:
        if not isinstance(p, str) or not p.strip():
            continue
        rid = "r" + hashlib.sha1(os.path.normcase(os.path.abspath(p)).encode("utf-8")).hexdigest()[:10]
        if rid in seen:
            continue
        seen.add(rid)
        base = os.path.basename(p.rstrip("/\\"))
        if not base or ":" in base:
            base = rid
        repos.append({"id": rid, "name": clip(base, 80), "exists": os.path.isdir(p)})
    tools = [
        {"id": "claude", "label": "Claude Code", "kind": "agent", "found": bool(shutil.which("claude"))},
        {"id": "codex", "label": "Codex", "kind": "agent", "found": bool(shutil.which("codex"))},
        {"id": "gemini", "label": "Gemini CLI", "kind": "agent", "found": bool(shutil.which("gemini"))},
        {"id": "agy", "label": "agy", "kind": "agent", "found": bool(shutil.which("agy"))},
        {"id": "shell", "label": "Default shell", "kind": "shell", "found": _onboarding_shell_found()},
    ]
    app_tiles = [{"name": "Grok", "kind": "app_tile"}, {"name": "Muse", "kind": "app_tile"}]
    enabled = bool(TERMINALS_ENABLED)
    discovered = _discover_untracked_repos(REPOS, claude_root=PROJECTS_ROOT, agy_root=GEMINI_ROOT)
    return {
        "os": "nt" if os.name == "nt" else "posix",
        "platform": _onboarding_platform(),
        "pty": _onboarding_pty(),
        "terminalsEnabled": enabled,
        "reposCount": len(repos),
        "repos": repos,
        "discoveredRepos": discovered,
        "tools": tools,
        "appTiles": app_tiles,
        "needsOnboarding": (len(repos) == 0) or (not enabled),
        "bindHost": HOST,
    }


def bridge_file_path():
    return os.path.join(DATA_DIR, BRIDGE_FILENAME)


def write_bridge_file(port=None, token=None, path=None):
    """Write <data_dir>/paneboard-bridge.json (0600 / owner-only ACL) for `paneboard wrap` discovery.
    The token in it is BRIDGE_TOKEN (bridge routes only), never the master CSRF_TOKEN."""
    target = path or bridge_file_path()
    try:
        from . import safety as _sf  # noqa: PLC0415
        payload = json.dumps(
            {"port": int(PORT if port is None else port), "token": str(BRIDGE_TOKEN if token is None else token),
             "pid": os.getpid()},
            sort_keys=True, ensure_ascii=True, separators=(",", ":"),
        ).encode("ascii")
        _sf._atomic_write_private(target, payload)
        _bridge["path"] = target
        return target
    except Exception:  # noqa: BLE001
        return None


def remove_bridge_file(path=None):
    target = path or _bridge.get("path")
    if not target:
        return
    try:
        os.unlink(target)
    except OSError:
        pass
    if target == _bridge.get("path"):
        _bridge["path"] = None


class TermUnavailable(Exception):
    pass


def _term_mod():
    try:
        from . import sessions as _s  # noqa: PLC0415  (lazy on purpose)
        return _s
    except Exception as e:  # noqa: BLE001
        raise TermUnavailable("sessions") from e


def term_repos():
    """Tracked repos as [{id, name, _path}]. id = stable short hash of the normalised path; _path never leaves the server."""
    out, seen = [], set()
    for p in REPOS:
        if not isinstance(p, str) or not p.strip():
            continue
        rid = "r" + hashlib.sha1(os.path.normcase(os.path.abspath(p)).encode("utf-8")).hexdigest()[:10]
        if rid in seen or not os.path.isdir(p):
            continue
        seen.add(rid)
        out.append({"id": rid, "name": clip(os.path.basename(p.rstrip("/\\")) or rid, 80), "_path": p})
    return out


def _term_url_ok(u):
    if not isinstance(u, str) or not 0 < len(u) <= 300 or re.search(r"[\s\x00-\x1f\x7f]", u):
        return False
    try:
        p = urlparse(u)
    except ValueError:
        return False
    return p.scheme in ("http", "https") and bool(p.hostname) and "@" not in p.netloc and "\\" not in u


def term_app_tiles(sessions_mod):
    """App tiles (phone/desktop apps such as Grok or Muse): links only, never launched. Config list of {name,url}."""
    src = TERM_CFG.get("appTiles")
    if not isinstance(src, list):
        src = [{"name": t.get("label"), "url": t.get("open_url")} for t in sessions_mod.app_tiles()]
    out, seen = [], set()
    for t in src[:20]:
        if not isinstance(t, dict):
            continue
        name, url = t.get("name"), t.get("url")
        if not (isinstance(name, str) and name.strip() and _term_url_ok(url)):
            continue
        name = re.sub(r"[\x00-\x1f\x7f]", "", name.strip())[:60]
        tid = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30] or "app"
        base, i = tid, 2
        while tid in seen:
            tid, i = "%s-%d" % (base, i), i + 1
        seen.add(tid)
        out.append({"id": tid, "name": name, "url": url})
    return out


def term_manager():
    """The shared SessionManager, created on first use. shutdown() runs at exit (atexit + the __main__ handler)."""
    with _term_lock:
        if _term["mgr"] is None:
            if TERM_FACTORY is not None:
                m = TERM_FACTORY()
            else:
                sm = _term_mod()
                from . import safety as _sf  # noqa: PLC0415
                settings = sm.TerminalSettings.from_config(CFG, raw=TERM_CFG)
                apath = _sf.default_audit_path(CFG)
                os.makedirs(os.path.dirname(apath), exist_ok=True)
                ks = _sf.KillSwitch(persist_path=_sf.killswitch_path_for_audit(apath))
                m = sm.SessionManager(settings, audit=_sf.AuditLog(apath, anchor=_sf.anchor_from_config(CFG)), kill_switch=ks, flag=lambda: TERMINALS_ENABLED)
            _term["mgr"] = m
            atexit.register(term_shutdown)
        return _term["mgr"]


def _store_wrapped_pid(mgr, sid, pid):
    """Store a validated wrapped-session PID on the session handle and server-side map."""
    with _term_lock:
        _term_wrapped_pids[sid] = pid
    try:
        lk = getattr(mgr, "_lock", None)
        sessions_map = getattr(mgr, "_sessions", None)
        if isinstance(sessions_map, dict):
            if lk is not None:
                with lk:
                    s = sessions_map.get(sid)
                    if s is not None and getattr(s, "proc", None) is not None:
                        s.proc.pid = pid
            else:
                s = sessions_map.get(sid)
                if s is not None and getattr(s, "proc", None) is not None:
                    s.proc.pid = pid
    except Exception:  # noqa: BLE001
        pass


def _drop_wrapped_pid(sid):
    with _term_lock:
        _term_wrapped_pids.pop(sid, None)


def _active_terminal_pids():
    """Return PIDs of currently live managed and wrapped sessions so external discovery excludes them."""
    pids = set()
    with _term_lock:
        mgr = _term["mgr"]
        wrapped = dict(_term_wrapped_pids)
    live_sids = set()
    if mgr is not None:
        try:
            for info in mgr.list():
                sid = info.get("id")
                st = info.get("status")
                if st not in ("exited", "error") and info.get("exit_code") is None:
                    if sid:
                        live_sids.add(sid)
                    p = info.get("pid")
                    if isinstance(p, int) and not isinstance(p, bool) and p > 0:
                        pids.add(p)
        except Exception:  # noqa: BLE001
            pass
    stale = []
    for sid, p in wrapped.items():
        if mgr is None or sid in live_sids:
            pids.add(p)
        else:
            stale.append(sid)
    if stale:
        with _term_lock:
            for sid in stale:
                _term_wrapped_pids.pop(sid, None)
    return pids


def term_shutdown():
    with _term_lock:
        m = _term["mgr"]
        _term_wrapped_pids.clear()
    if m is not None:
        try:
            m.shutdown(timeout=2.0)
        except Exception:  # noqa: BLE001
            pass


def term_status():
    """GET /api/terminals/status payload. Never raises."""
    bp = budget_pause_public()
    off = {"enabled": False, "mode": "pipe", "pywinpty": False, "killSwitch": {"tripped": False, "reason": ""},
           "budgetPause": bp,
           "adapters": [], "repos": [], "appTiles": [], "limits": {"maxSessions": 0, "bufferKb": 0},
           "howToEnable": TERM_HOW_TO, "problem": None}
    if not TERMINALS_ENABLED:
        return off
    try:
        sm = _term_mod()
        mgr = term_manager()
        ads = []
        for a in mgr.adapters.values():
            installed = bool(a.detect().get("installed"))
            ads.append({"id": a.id, "name": clip(a.label, 60), "installed": installed,
                        "mode": getattr(a, "classify_mode", "strict"),
                        "note": "" if installed else "Not installed or not on PATH."})
        ks = mgr.kill_switch.state()
        st = mgr.settings
        return {"enabled": True, "mode": "pty" if getattr(mgr.backend, "mode", "pipe") == "pty" else "pipe",
                "pywinpty": bool(sm.IS_WINDOWS and sm._winpty() is not None),
                "killSwitch": {"tripped": bool(ks.get("tripped")), "reason": ks.get("reason") or ""},
                "budgetPause": bp,
                "adapters": ads, "repos": [{"id": r["id"], "name": r["name"]} for r in term_repos()],
                "appTiles": term_app_tiles(sm),
                "limits": {"maxSessions": int(st.max_sessions), "bufferKb": int(st.buffer_bytes) // 1024},
                "howToEnable": None, "problem": None}
    except Exception:  # noqa: BLE001  (no exception text: it could carry a path)
        return dict(off, enabled=True, howToEnable=None, problem="Managed terminals could not start. See the Paneboard log.")


def _term_view(info, rmap):
    cwd = info.get("cwd") or ""
    st = info.get("status")
    return {"id": info.get("id"), "adapter": info.get("adapter"), "name": info.get("label"),
            "repo": rmap.get(os.path.normcase(os.path.realpath(cwd))) if cwd else None,
            "status": st, "exit_code": info.get("exit_code"), "created": info.get("started"),
            "next_seq": info.get("next_seq"),
            "waitingPrompt": (info.get("waiting_prompt") or "") if st == "waiting" else "",
            "promptHash": (info.get("prompt_hash") or "") if st == "waiting" else ""}


def _term_rmap():
    return {os.path.normcase(os.path.realpath(r["_path"])): r["id"] for r in term_repos()}


def _term_scrub(s):
    """Audit verify messages: drop absolute paths (they hold the user name)."""
    s = str(s or "")
    for p in (os.path.expanduser("~"), HERE, DATA_DIR, CFG.data_dir or ""):
        if p:
            s = s.replace(p, "~").replace(p.replace("\\", "/"), "~")
    return clip(re.sub(r"(?:[A-Za-z]:)?[\\/](?:[^\\/\s:]+[\\/])+[^\\/\s:]*", "<path>", s), 200)


# ------------------------------------------------------------------ server
# The only static files served: the single-page app. index.html loads nothing else from this folder.
STATIC_ALLOW = {"/": "/index.html", "/index.html": "/index.html"}

# Response security headers. HTML gets a dynamic SHA-256 hash of its inline <script> block (no 'unsafe-inline' for
# scripts), computed from the served bytes so edits to index.html stay in sync without touching the file bytes.
# API and error responses get a locked-down default-src 'none' policy.
API_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
_SCRIPT_RE = re.compile(rb"<script(?P<attrs>\s[^>]*)?>(?P<body>.*?)</script>", re.I | re.S)
_SCRIPT_SRC_RE = re.compile(rb"(?:^|\s)src\s*=", re.I)
_csp_lock = threading.Lock()
_csp_disk_cache = {"key": None, "value": None}


def inline_script_hashes(html_bytes):
    """CSP SHA-256 source expressions for inline <script> elements (with HTML5 LF line-ending normalization)."""
    hashes = []
    for m in _SCRIPT_RE.finditer(html_bytes):
        if _SCRIPT_SRC_RE.search(m.group("attrs") or b""):
            continue
        body = m.group("body").replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        digest = base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
        hashes.append("'sha256-%s'" % digest)
    return hashes


def html_csp(html_bytes):
    """Build the Content-Security-Policy header for index.html based on the exact served bytes."""
    script_src = " ".join(["'self'"] + inline_script_hashes(html_bytes))
    return (
        "default-src 'self'; "
        "script-src %s; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' https://github.com https://avatars.githubusercontent.com; "
        "connect-src 'self' https://api.github.com; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "frame-ancestors 'none'; "
        "form-action 'self'"
    ) % script_src


def _html_csp_for_disk():
    """Return the HTML CSP for index.html on disk, cached by (path, mtime_ns, size)."""
    path = os.path.join(STATIC_DIR or HERE, "index.html")
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_mtime_ns, st.st_size)
    with _csp_lock:
        if _csp_disk_cache["key"] == key and _csp_disk_cache["value"]:
            return _csp_disk_cache["value"]
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    value = html_csp(raw)
    with _csp_lock:
        _csp_disk_cache["key"] = key
        _csp_disk_cache["value"] = value
    return value


class Handler(SimpleHTTPRequestHandler):
    # Per-socket-operation timeout (StreamRequestHandler.setup applies it). A client that claims a Content-Length and
    # then stalls, or opens a connection and sends nothing, is dropped after this many seconds instead of holding a
    # thread forever. It bounds each read/write on the socket, NOT the handler's own work: slow routes such as
    # /api/items?refresh=1 or POST /api/toolbox/refresh compute without touching the socket, so they are unaffected.
    # Idle keep-alive connections are closed after the same time (the browser simply reconnects).
    timeout = 15

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=STATIC_DIR or HERE, **kw)

    def _static_from_package(self, head):
        """Zip import only: index.html has no file on disk, so send the package resource bytes."""
        body = resources.read_bytes("static", "index.html")
        self._csp = html_csp(body)
        self.send_response(200)
        self.send_header("Content-type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _host_ok(self):
        h = (self.headers.get("Host") or "").split(":")[0].lower()
        return h in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self._host_ok():
            self.close_connection = True
            self._drain(MAX_BODY)
            self.send_error(403, "Forbidden host")
            return
        u = urlparse(self.path)
        # One gate for every /api/* GET: a foreign Origin or a cross-site fetch never reads local data.
        # (No Origin + no Sec-Fetch-Site = curl / the wrap CLI / tests: allowed, as before.)
        if u.path.startswith("/api/") and (
                not self._origin_ok() or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none")):
            self._json(403, {"error": "forbidden", "message": "Cross-site request refused."})
            return
        if u.path == "/api/items":
            q = parse_qs(u.query)
            body = json.dumps(get_items(q.get("refresh", ["0"])[0] in ("1", "true"))).encode("utf-8")
            self._raw(200, body)
            return
        if u.path == "/api/live":
            try:
                self._json(200, live_cache.get())
            except Exception as e:  # noqa: BLE001
                self._json(500, {"error": _error_text("Live view", e)})
            return
        if u.path == "/api/sessions":
            try:
                body = json.dumps(sessions_cache.get(parse_qs(u.query).get("refresh", ["0"])[0] in ("1", "true"))).encode("utf-8")
            except Exception as e:  # noqa: BLE001
                self._json(500, {"error": _error_text("Sessions", e)})
                return
            self._raw(200, body)
            return
        if u.path == "/api/sessions/outcomes":
            if not self._origin_ok() or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                self._json(403, {"error": "forbidden", "message": "Cross-site request refused."})
                return
            q = parse_qs(u.query)
            try:
                days = int((q.get("days") or [str(session_outcomes.DEFAULT_DAYS)])[0])
            except ValueError:
                days = session_outcomes.DEFAULT_DAYS
            days = max(1, min(120, days))
            refresh = (q.get("refresh") or ["0"])[0] in ("1", "true")
            try:
                self._json(200, outcomes.get(
                    days=days,
                    refresh=refresh,
                    claude_root=PROJECTS_ROOT,
                    agy_root=GEMINI_ROOT,
                    repos=_outcomes_repo_paths(),
                    outcomes_cfg=getattr(CFG, "outcomes", None),
                    jira_issues=_cached_jira_issues(),
                ))
            except Exception:  # noqa: BLE001  (no exception text: it could carry a path)
                self._json(500, {"error": "server", "message": "Session outcomes hit an error."})
            return
        if u.path == "/api/insights/impact":
            if not self._origin_ok() or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                self._json(403, {"error": "forbidden", "message": "Cross-site request refused."})
                return
            q = parse_qs(u.query)
            try:
                days = int((q.get("days") or [str(impact_summary.DEFAULT_DAYS)])[0])
            except ValueError:
                days = impact_summary.DEFAULT_DAYS
            days = max(1, min(120, days))
            refresh = (q.get("refresh") or ["0"])[0] in ("1", "true")
            try:
                self._json(200, impact.get(
                    days=days,
                    refresh=refresh,
                    claude_root=PROJECTS_ROOT,
                    agy_root=GEMINI_ROOT,
                    repos=_team_repo_paths(),
                    outcomes_cfg=getattr(CFG, "outcomes", None),
                    jira_issues=_cached_jira_issues(),
                    token_eff=token_eff,
                    usage_summary=usage,
                ))
            except Exception:  # noqa: BLE001  (no exception text: it could carry a path)
                self._json(500, {"error": "server", "message": "Impact summary hit an error."})
            return
        if u.path == "/api/team/insights":
            if not self._origin_ok() or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                self._json(403, {"error": "forbidden", "message": "Cross-site request refused."})
                return
            q = parse_qs(u.query)
            try:
                days = int((q.get("days") or [str(team_insights.DEFAULT_DAYS)])[0])
            except ValueError:
                days = team_insights.DEFAULT_DAYS
            days = max(1, min(120, days))
            refresh = (q.get("refresh") or ["0"])[0] in ("1", "true")
            try:
                self._json(200, team.get(
                    days=days,
                    refresh=refresh,
                    repos=_team_repo_paths(),
                    outcomes_cfg=getattr(CFG, "outcomes", None),
                    jira_issues=_cached_jira_issues(),
                ))
            except Exception:  # noqa: BLE001  (no exception text: it could carry a path)
                self._json(500, {"error": "server", "message": "Team insights hit an error."})
            return
        if u.path == "/api/session-insights":
            try:
                days = int((parse_qs(u.query).get("days") or ["30"])[0])
            except ValueError:
                days = 30
            try:
                self._json(200, insights.get(max(1, min(120, days))))
            except Exception:  # noqa: BLE001  (no exception text: it could carry a path)
                self._json(500, {"error": "server", "message": "Session insights hit an error."})
            return
        if u.path in ("/api/agy-insights", "/api/repo-insights"):
            try:
                days = int((parse_qs(u.query).get("days") or ["30"])[0])
            except ValueError:
                days = 30
            days = max(1, min(120, days))
            try:
                if u.path == "/api/agy-insights":
                    self._json(200, agy.get(days))
                else:
                    self._json(200, agy_insights.repo_insights(insights, agy, days))
            except Exception:  # noqa: BLE001  (no exception text: it could carry a path)
                self._json(500, {"error": "server", "message": "Antigravity insights hit an error."})
            return
        if u.path == "/api/token-efficiency":
            try:
                days = int((parse_qs(u.query).get("days") or ["30"])[0])
            except ValueError:
                days = 30
            try:
                self._json(200, token_eff.get(max(1, min(120, days))))
            except Exception:  # noqa: BLE001  (no exception text: it could carry a path)
                self._json(500, {"error": "server", "message": "Token efficiency hit an error."})
            return
        if u.path == "/api/usage-summary":
            per = (parse_qs(u.query).get("period") or ["week"])[0]
            if per not in usage_summary.PERIODS:
                self._json(400, {"error": "bad period"})
                return
            try:
                self._json(200, usage.get(per))
            except Exception:  # noqa: BLE001  (no exception text: it could carry a path)
                self._json(500, {"error": "server", "message": "Usage summary hit an error."})
            return
        if u.path == "/api/budget":
            try:
                res = budget.current(CFG.budgets, usage)
                if res.get("configured"):
                    res["budgetPause"] = budget_pause_public()
                self._json(200, res)
            except Exception:  # noqa: BLE001  (no exception text: it could carry a path)
                self._json(500, {"error": "server", "message": "Budget check hit an error."})
            return
        if u.path == "/api/onboarding/status":
            if not self._origin_ok() or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                self._json(403, {"error": "forbidden", "message": "Cross-site request refused."})
                return
            try:
                self._json(200, onboarding_status())
            except Exception:  # noqa: BLE001  (no exception text: it could carry a path)
                self._json(500, {"error": "server", "message": "Onboarding status hit an error."})
            return
        if u.path == "/api/session":
            q = parse_qs(u.query)
            try:
                src = (q.get("source") or ["claude"])[0]
                if src == "claude":
                    code, payload = session_detail((q.get("project") or [""])[0], (q.get("id") or [""])[0])
                elif src in extra_sessions.SOURCE_IDS:
                    code, payload = extra_sess.detail(src, (q.get("id") or [""])[0])
                else:
                    code, payload = agy_sess.detail(src, (q.get("id") or [""])[0])
                if code == 200 and isinstance(payload, dict) and isinstance(payload.get("session"), dict):
                    payload = dict(payload, session=_mask_session_row(payload["session"]))
            except Exception as e:  # noqa: BLE001
                code, payload = 500, {"error": _error_text("Session detail", e)}
                if (q.get("source") or ["claude"])[0] != "claude":
                    payload = {"error": "server"}   # agy errors may carry a path: generic message only
            self._json(code, payload)
            return
        if u.path == "/api/csrf":
            if not self._origin_ok() or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                self._json(403, {"error": "forbidden", "message": "Cross-site request refused."})
                return
            self._json(200, {"token": CSRF_TOKEN})
            return
        if u.path in ("/api/state", "/api/state/rev"):
            if not self._origin_ok() or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                self._json(403, {"error": "forbidden", "message": "Cross-site request refused."})
                return
            try:
                self._json(200, STATE.get() if u.path == "/api/state" else {"rev": STATE.rev()})
            except Exception:  # noqa: BLE001  (never echo exception text or state)
                self._json(500, {"error": "server", "message": "The data file could not be read."})
            return
        if u.path == "/api/toolbox":
            if not self._origin_ok() or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                self._json(403, {"error": "forbidden", "message": "Cross-site request refused."})
                return
            try:
                self._json(200, TOOLBOX.payload())
            except Exception:  # noqa: BLE001  (never echo exception text or paths)
                self._json(500, {"error": "server", "message": "The Toolbox hit an error."})
            return
        if u.path in ("/api/mcp", "/api/mcp/catalog", "/api/mcp/snippet", "/api/mcp/check"):
            self._mcp_get(u)
            return
        if u.path == "/api/terminals" or u.path.startswith("/api/terminals/"):
            self._term_get(u)
            return
        if u.path in ("/api/jira", "/api/jira-issues"):
            if not self._origin_ok() or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                self._json(403, {"error": "forbidden", "message": "Cross-site request refused."})
                return
            try:
                self._json(200, JIRA.public() if u.path == "/api/jira" else JIRA.issues())
            except Exception:  # noqa: BLE001  (never echo exception text)
                self._json(500, {"error": "server", "message": "The Jira service hit an error."})
            return
        if u.path in ("/api/brain", "/api/brain/search"):
            if not self._origin_ok() or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                self._json(403, {"error": "forbidden", "message": "Cross-site request refused."})
                return
            try:
                if u.path == "/api/brain":
                    self._json(200, BRAIN.status())
                else:
                    q = parse_qs(u.query, keep_blank_values=True)
                    query = (q.get("q") or [""])[0]
                    raw_limit = (q.get("limit") or [str(brain_rag.DEFAULT_SEARCH_LIMIT)])[0]
                    try:
                        limit = int(raw_limit)
                    except ValueError:
                        limit = brain_rag.DEFAULT_SEARCH_LIMIT
                    self._json(200, BRAIN.search(query, limit=limit))
            except brain_rag.BrainVaultError as e:
                self._json(e.status, {"error": e.code, "message": e.message})
            except Exception:  # noqa: BLE001  (never echo exception text or vault paths)
                self._json(500, {"error": "server", "message": "The Brain vault service hit an error."})
            return
        if u.path == "/api/calendars":
            self._json(200, {"feeds": CAL.list_public(), "storage": CAL.storage()})
            return
        if u.path == "/api/watched-repos":
            if not self._origin_ok() or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                self._json(403, {"error": "forbidden", "message": "Cross-site request refused."})
                return
            self._json(200, _watched_repos_public())
            return
        if u.path == "/api/calendar-events":
            q = parse_qs(u.query)
            today = datetime.now().date()
            frm = (q.get("from") or [(today - timedelta(days=30)).isoformat()])[0]
            to = (q.get("to") or [(today + timedelta(days=120)).isoformat()])[0]
            try:
                if not (DAY_RE.match(frm) and DAY_RE.match(to)):
                    raise ValueError
                if (date.fromisoformat(to) - date.fromisoformat(frm)).days > 400:
                    raise ValueError
            except ValueError:
                self._json(400, {"error": "bad_request", "message": "from and to must be YYYY-MM-DD dates at most 400 days apart."})
                return
            try:
                self._json(200, CAL.events(frm, to))
            except Exception:  # noqa: BLE001
                self._json(500, {"error": "server", "message": "The calendar service hit an error."})
            return
        # Static files: ALLOWLIST on the raw request path. Anything else (encoded forms, 8.3 short names, trailing dots or
        # spaces, backslashes, NTFS streams, data and log files, source files) is a 404, never a lookup on disk.
        if u.path not in STATIC_ALLOW:
            self.send_error(404)
            return
        self.path = STATIC_ALLOW[u.path]
        if STATIC_DIR is None:
            self._static_from_package(head=False)
            return
        self._csp = _html_csp_for_disk()
        super().do_GET()

    def do_HEAD(self):
        if not self._host_ok():
            self.close_connection = True
            self._drain(MAX_BODY)
            self.send_error(403, "Forbidden host")
            return
        if urlparse(self.path).path not in STATIC_ALLOW:
            self.send_error(404)
            return
        self.path = STATIC_ALLOW[urlparse(self.path).path]
        if STATIC_DIR is None:
            self._static_from_package(head=True)
            return
        self._csp = _html_csp_for_disk()
        super().do_HEAD()

    def _raw(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._raw(code, json.dumps(obj).encode("utf-8"))

    def _origin_ok(self):
        o = self.headers.get("Origin")
        return o is None or o in ALLOWED_ORIGINS

    def _csrf_ok(self, bridge=False):
        """Accept either X-Paneboard-Token or legacy X-Dock-Token using constant-time comparison.
        bridge=True (only the 4 `paneboard wrap` routes) also accepts BRIDGE_TOKEN."""
        tok = (self.headers.get("X-Paneboard-Token") or self.headers.get("X-Dock-Token") or "").encode("utf-8", "replace")
        ok = hmac.compare_digest(tok, CSRF_TOKEN.encode("utf-8"))
        if bridge:
            ok = hmac.compare_digest(tok, BRIDGE_TOKEN.encode("utf-8")) or ok
        return ok

    MCP_DOWN = {"error": "unavailable", "message": "The MCP scanner or catalog could not be loaded. The rest of Paneboard still works."}

    def _mcp_get(self, u):
        """GET /api/mcp, /api/mcp/catalog, /api/mcp/snippet. Read-only; never echoes raw config text or exception text."""
        if u.path == "/api/mcp/check":
            self.send_error(405)
            return
        if not self._origin_ok() or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            self._json(403, {"error": "forbidden", "message": "Cross-site request refused."})
            return
        q = parse_qs(u.query, keep_blank_values=True)
        try:
            if u.path == "/api/mcp":
                self._raw(200, mcp_payload((q.get("refresh") or ["0"])[0] in ("1", "true")))
                return
            sn, entries = mcp_catalog()
            if u.path == "/api/mcp/catalog":
                keep = ("id", "name", "repo", "transport", "secrets", "risk", "note", "verifiedAt", "verified", "source")
                self._json(200, {"entries": [{k: e[k] for k in keep if k in e} for e in entries], "clients": list(sn.CLIENTS),
                                 "note": sn.snippet_note(), "os": "nt" if os.name == "nt" else "posix"})
                return
            vals = {}
            for k in ("id", "client", "os"):
                v = q.get(k) or []
                vals[k] = v[0] if len(v) == 1 else None
            by = {e["id"]: e for e in entries}
            if not (vals["id"] and MCP_ID.match(vals["id"]) and vals["id"] in by):
                self._json(400, {"error": "bad_request", "field": "id", "message": "Unknown catalog id."})
                return
            if vals["client"] not in sn.CLIENTS:
                self._json(400, {"error": "bad_request", "field": "client", "message": "Unknown client."})
                return
            if vals["os"] not in ("posix", "nt"):
                self._json(400, {"error": "bad_request", "field": "os", "message": "os must be posix or nt."})
                return
            text = sn.snippet(by[vals["id"]], vals["client"], vals["os"])
            fmt = "toml" if vals["client"] == "codex" else "shell" if vals["client"] == "claude-code-cli" else "json"
            self._json(200, {"id": vals["id"], "client": vals["client"], "os": vals["os"], "text": text, "format": fmt, "note": sn.snippet_note()})
        except McpUnavailable:
            self._json(503, self.MCP_DOWN)
        except Exception:  # noqa: BLE001  (no exception text: it could carry a path)
            self._json(500, {"error": "server", "message": "The MCP scan hit an error."})

    # ---- managed terminals ----
    def _term_err(self, code, err, msg):
        self._json(code, {"error": err, "message": msg})

    def _drain(self, limit):
        """Read a small unread body so the client gets the reply instead of a connection reset (Windows)."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if 0 < n <= limit:
                self.rfile.read(n)
        except (ValueError, OSError):
            pass

    def _term_session_error(self, e):
        status = 409 if e.code == "adapter_missing" else int(getattr(e, "status", 400) or 400)
        self._term_err(status, e.code, e.message)

    def _term_get(self, u):
        """GET /api/terminals/status (always 200), /api/terminals, /api/terminals/audit, /api/terminals/<sid>/read."""
        if not self._origin_ok() or self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            self._term_err(403, "forbidden", "Cross-site request refused.")
            return
        path = u.path.rstrip("/")
        if path == "/api/terminals/status":
            self._json(200, term_status())
            return
        if not TERMINALS_ENABLED:
            self._term_err(404, "terminals_disabled", "Managed terminals are off. " + TERM_HOW_TO)
            return
        if path == "/api/terminals/external":
            try:
                from . import external_terminals as _ext  # noqa: PLC0415
                q = parse_qs(u.query)
                refresh = (q.get("refresh") or ["0"])[0] in ("1", "true")
                self._json(200, _ext.discover(exclude_pids=_active_terminal_pids(), refresh=refresh))
            except Exception:  # noqa: BLE001  (no exception text: it could carry a path)
                self._term_err(500, "server", "External terminal discovery hit an error.")
            return
        parts = path.split("/")
        try:
            sm = _term_mod()
            mgr = term_manager()
            if path == "/api/terminals":
                rmap = _term_rmap()
                self._json(200, {"sessions": [_term_view(i, rmap) for i in mgr.list()]})
                return
            if path == "/api/terminals/audit":
                q = parse_qs(u.query)
                raw = (q.get("n") or ["50"])[0]
                n = int(raw) if TERM_SINCE.match(raw) else 50
                n = max(1, min(TERM_AUDIT_MAX, n))
                rows = mgr.audit.tail(n)
                try:
                    anc = getattr(mgr.audit, "anchor", None)
                    v = mgr.audit.verify(anchor_value=anc.read()) if anc is not None else mgr.audit.verify()
                    ver = {"ok": bool(v.get("ok")),
                           "message": ("Audit chain verified (%d rows)." % int(v.get("rows") or 0)) if v.get("ok")
                           else "Audit chain check failed: " + _term_scrub(v.get("reason"))}
                except Exception:  # noqa: BLE001
                    ver = {"ok": False, "message": "Audit chain could not be checked."}
                self._json(200, {"rows": rows, "verify": ver})
                return
            if len(parts) == 5 and parts[4] == "read":
                sid = parts[3]
                if not sm.SESSION_ID_RE.fullmatch(sid):
                    self._term_err(400, "bad_session", "Bad session id.")
                    return
                q = parse_qs(u.query, keep_blank_values=True)
                vals = q.get("since") or ["0"]
                if len(vals) != 1 or not TERM_SINCE.match(vals[0]) or int(vals[0]) > (1 << 62):
                    self._term_err(400, "bad_request", "since must be a non-negative integer.")
                    return
                r = mgr.read(sid, int(vals[0]))
                info = mgr.info(sid)
                self._json(200, {"chunks": r["chunks"], "next_seq": r["next_seq"], "truncated": bool(r["truncated"]),
                                 "status": r["status"], "exit_code": info.get("exit_code"),
                                 # rendered, redacted screen (sessions.redact_screen_rows); None without an emulator
                                 "screen": r.get("screen")})
                return
            if len(parts) == 5 and parts[4] == "poll_in":
                if not self._csrf_ok(bridge=True):
                    self._term_err(403, "forbidden", "Missing or stale token.")
                    return
                sid = parts[3]
                if not sm.SESSION_ID_RE.fullmatch(sid):
                    self._term_err(400, "bad_session", "Bad session id.")
                    return
                self._json(200, mgr.poll_in(sid))
                return
            if (path in ("/api/terminals/killswitch", "/api/terminals/budget-pause", "/api/terminals/broadcast",
                         "/api/terminals/relay", "/api/terminals/attach")
                    or (len(parts) == 5 and parts[4] in ("send", "deny", "key", "kill", "approve", "push", "detach"))):
                self._term_err(405, "method_not_allowed", "Use POST.")
                return
            self._term_err(404, "not_found", "No such terminals route.")
        except TermUnavailable:
            self._term_err(503, "unavailable", "Managed terminals could not be loaded. The rest of Paneboard still works.")
        except Exception as e:  # noqa: BLE001  (SessionError is mapped; nothing else echoes exception text)
            if type(e).__name__ == "SessionError" and hasattr(e, "code") and hasattr(e, "message"):
                self._term_session_error(e)
            else:
                self._term_err(500, "server", "The terminals service hit an error.")

    def _term_post(self, path, body):
        """POST /api/terminals, /killswitch, /broadcast, /relay, /attach, /<sid>/{send,deny,key,kill,approve,push,detach}.
        Called after Host, CSRF-token, Origin, Sec-Fetch-Site, body-size and JSON checks in _mutate."""
        parts = path.split("/")
        if path == "/api/terminals":
            kind, sid = "launch", None
        elif path == "/api/terminals/killswitch":
            kind, sid = "killswitch", None
        elif path == "/api/terminals/budget-pause":
            kind, sid = "budget_pause", None
        elif path == "/api/terminals/broadcast":
            kind, sid = "broadcast", None
        elif path == "/api/terminals/relay":
            kind, sid = "relay", None
        elif path == "/api/terminals/attach":
            kind, sid = "attach", None
        elif len(parts) == 5 and parts[4] in ("send", "deny", "key", "kill", "approve", "push", "detach"):
            kind, sid = parts[4], parts[3]
        elif len(parts) == 5 and parts[4] in ("read", "poll_in"):
            self._term_err(405, "method_not_allowed", "Use GET.")
            return
        else:
            self._term_err(404, "not_found", "No such terminals route.")
            return
        extra = set(body) - TERM_FIELDS[kind]
        if extra:
            self._term_err(400, "bad_request", "Unknown field(s): %s." % ", ".join(sorted(str(k)[:32] for k in extra)[:5]))
            return
        try:
            sm = _term_mod()
            if sid is not None and not sm.SESSION_ID_RE.fullmatch(sid):
                self._term_err(400, "bad_session", "Bad session id.")
                return
            mgr = term_manager()
            if kind == "launch":
                adapter, repo, opts = body.get("adapter"), body.get("repo"), body.get("opts")
                override_budget = body.get("override_budget", False)
                if not isinstance(override_budget, bool):
                    self._term_err(400, "bad_request", "override_budget must be a boolean.")
                    return
                if not (isinstance(adapter, str) and TERM_ADAPTER_ID.match(adapter)):
                    self._term_err(400, "bad_adapter", "Pick an adapter from /api/terminals/status.")
                    return
                repos = {r["id"]: r for r in term_repos()}
                if not (isinstance(repo, str) and TERM_REPO_ID.match(repo) and repo in repos):
                    self._term_err(400, "bad_repo", "Pick a tracked repo id from /api/terminals/status.")
                    return
                opts = {} if opts is None else opts
                if not isinstance(opts, dict) or len(opts) > 8 or not all(
                        isinstance(k, str) and 0 < len(k) <= 32 and (isinstance(v, str) or (isinstance(v, int) and not isinstance(v, bool)))
                        for k, v in opts.items()):
                    self._term_err(400, "bad_option", "opts must be an object of at most 8 short string or integer values.")
                    return
                try:  # mirror sessions.launch: cols/rows plus the adapter's own option allowlist; nothing else is accepted
                    aid = mgr._default_shell() if adapter == "shell" else adapter
                    ad = mgr.adapters.get(aid)
                except Exception:  # noqa: BLE001  (unknown adapter: let launch() report it)
                    ad = None
                if ad is not None:
                    bad = sorted(str(k)[:32] for k in opts if k not in ("cols", "rows") and k not in ad.options)
                    if bad:
                        self._term_err(400, "bad_option", "Unknown option(s) for %s: %s." % (ad.id, ", ".join(bad[:5])))
                        return
                if not mgr.kill_switch.is_tripped() and not override_budget and _budget_launch_paused():
                    self._term_err(409, "budget_paused",
                                   "New launches are paused due to token budget. Pass override_budget to launch anyway.")
                    return
                info = mgr.launch(adapter, repos[repo]["_path"], dict(opts))
                self._json(201, {"session": _term_view(info, _term_rmap())})
                return
            if kind == "budget_pause":
                paused = body.get("paused")
                reason = body.get("reason")
                if not isinstance(paused, bool):
                    self._term_err(400, "bad_request", "paused must be a boolean.")
                    return
                if reason is not None and not (isinstance(reason, str) and len(reason) <= 200):
                    self._term_err(400, "bad_request", "reason must be text of at most 200 characters.")
                    return
                reason = re.sub(r"[\x00-\x1f\x7f]", " ", reason or "").strip()
                aud = getattr(mgr, "audit", None)
                if aud is not None and hasattr(aud, "write"):
                    from . import safety as _sf  # noqa: PLC0415
                    try:
                        aud.write(
                            "budget_pause",
                            session_id="*",
                            level="ok",
                            reason=("pause" if paused else "resume") + (": " + reason if reason else ""),
                        )
                    except _sf.AuditError:
                        self._term_err(500, "audit_failed", "Audit log could not be written; budget pause unchanged.")
                        return
                bp = set_budget_pause(paused, reason)
                self._json(200, {"ok": True, "budgetPause": bp})
                return
            if kind == "killswitch":
                action, reason = body.get("action"), body.get("reason")
                if action not in ("trip", "reset"):
                    self._term_err(400, "bad_request", "action must be trip or reset.")
                    return
                if reason is not None and not (isinstance(reason, str) and len(reason) <= 200):
                    self._term_err(400, "bad_request", "reason must be text of at most 200 characters.")
                    return
                reason = re.sub(r"[\x00-\x1f\x7f]", " ", reason or "").strip()
                if action == "trip":
                    mgr.kill_switch.trip(reason or "manual (Paneboard)")  # its listener audits the trip and kills every session
                else:
                    from . import safety as _sf  # noqa: PLC0415
                    try:  # audit first, fail closed: an unrecorded reset is refused
                        mgr.audit.write("killsw", session_id="*", level="ok", reason="reset" + (": " + reason if reason else ""))
                    except _sf.AuditError:
                        self._term_err(500, "audit_failed", "Audit log could not be written; reset refused.")
                        return
                    mgr.kill_switch.reset()
                ks = mgr.kill_switch.state()
                self._json(200, {"killSwitch": {"tripped": bool(ks.get("tripped")), "reason": ks.get("reason") or ""}})
                return
            if kind == "send":
                text, enter, tok = body.get("text"), body.get("enter", True), body.get("confirm_token")
                allow_session = body.get("allow_session", False)
                if not isinstance(text, str) or len(text) > TERM_MAX_TEXT:
                    self._term_err(400, "bad_input", "text must be a string of at most 8 KB.")
                    return
                if (not isinstance(enter, bool) or not isinstance(allow_session, bool)
                        or not (tok is None or (isinstance(tok, str) and 0 < len(tok) <= 200))):
                    self._term_err(400, "bad_request", "enter and allow_session must be booleans; confirm_token must be a token string.")
                    return
                r = mgr.send(sid, text, confirm_token=tok, enter=enter, allow_session=allow_session)
                if r.get("needs_confirm"):
                    from . import safety as _sf  # noqa: PLC0415
                    self._json(200, {"needs_confirm": True, "token": r.get("token"), "level": r.get("level"),
                                     "severity": r.get("severity"), "reasons": list(r.get("reasons") or []),
                                     "preview": _sf.preview(text), "expires_in": r.get("expires_in")})
                elif r.get("sent"):
                    self._json(200, {"sent": True})
                else:
                    self._json(403, {"error": "blocked", "message": "Paneboard blocked this input.",
                                     "reasons": list(r.get("reasons") or [])})
                return
            if kind == "approve":
                action = body.get("action")
                prompt_hash = body.get("prompt_hash")
                tok = body.get("confirm_token")
                if action not in ("approve", "deny"):
                    self._term_err(400, "bad_request", "action must be approve or deny.")
                    return
                if prompt_hash is not None and not (isinstance(prompt_hash, str) and len(prompt_hash) <= 64):
                    self._term_err(400, "bad_request", "prompt_hash must be a short string.")
                    return
                if tok is not None and not (isinstance(tok, str) and len(tok) <= 200):
                    self._term_err(400, "bad_request", "confirm_token must be a token string.")
                    return
                r = mgr.approve(sid, action, prompt_hash=prompt_hash or None, confirm_token=tok or None)
                if r.get("needs_confirm"):
                    self._json(200, {"needs_confirm": True, "token": r.get("token"), "level": "confirm",
                                     "severity": r.get("severity"), "reasons": list(r.get("reasons") or []),
                                     "preview": r.get("preview"), "expires_in": r.get("expires_in")})
                else:
                    self._json(200, {"ok": True, "sent": True, "action": r.get("action")})
                return
            if kind == "broadcast":
                sids = body.get("sids")
                text = body.get("text")
                include_agents = body.get("include_agents", False)
                preview_only = body.get("preview_only", False)
                tok = body.get("confirm_token")
                if not isinstance(sids, list) or not (1 <= len(sids) <= 8) or not all(isinstance(x, str) for x in sids):
                    self._term_err(400, "bad_request", "sids must be a list of 1 to 8 session ids.")
                    return
                if not isinstance(text, str) or len(text) > TERM_MAX_TEXT:
                    self._term_err(400, "bad_input", "text must be a string of at most 8 KB.")
                    return
                if (not isinstance(include_agents, bool) or not isinstance(preview_only, bool)
                        or not (tok is None or (isinstance(tok, str) and len(tok) <= 200))):
                    self._term_err(400, "bad_request", "Invalid broadcast parameters.")
                    return
                rmap = _term_rmap()
                r = mgr.broadcast(
                    sids, text, include_agents=include_agents, preview_only=preview_only,
                    confirm_token=tok or None,
                    repo_lookup=lambda p: rmap.get(os.path.normcase(os.path.realpath(p))),
                )
                if r.get("error") == "blocked":
                    self._json(403, {"error": "blocked", "message": "Paneboard blocked this input.",
                                     "reasons": list(r.get("reasons") or []),
                                     "targets": r.get("targets") or [], "warnings": r.get("warnings") or []})
                elif r.get("preview"):
                    out = {"preview": True, "targets": r["targets"], "warnings": r["warnings"],
                           "needs_confirm": bool(r.get("needs_confirm")), "severity": r.get("severity"),
                           "reasons": list(r.get("reasons") or []), "ready_count": r.get("ready_count", 0)}
                    if "token" in r:
                        out["token"] = r["token"]
                        out["expires_in"] = r.get("expires_in")
                    self._json(200, out)
                elif r.get("needs_confirm"):
                    self._json(200, {"needs_confirm": True, "token": r.get("token"), "level": "confirm",
                                     "severity": r.get("severity"), "reasons": list(r.get("reasons") or []),
                                     "preview": r.get("preview"), "expires_in": r.get("expires_in"),
                                     "targets": r.get("targets") or [], "warnings": r.get("warnings") or [],
                                     "ready_count": r.get("ready_count", 0)})
                else:
                    self._json(200, {"broadcast_id": r["broadcast_id"], "results": r["results"],
                                     "warnings": r.get("warnings") or []})
                return
            if kind == "relay":
                from_sid, to_sid = body.get("from_sid"), body.get("to_sid")
                mode = body.get("mode")
                preview_only = body.get("preview_only", True)
                text = body.get("text")
                tok = body.get("confirm_token")
                if not (isinstance(from_sid, str) and sm.SESSION_ID_RE.fullmatch(from_sid)
                        and isinstance(to_sid, str) and sm.SESSION_ID_RE.fullmatch(to_sid)):
                    self._term_err(400, "bad_session", "Bad session id.")
                    return
                if from_sid == to_sid:
                    self._term_err(400, "bad_request", "Source and target sessions must be different.")
                    return
                if mode not in ("commit", "findings") or not isinstance(preview_only, bool):
                    self._term_err(400, "bad_request", "mode must be commit or findings; preview_only must be boolean.")
                    return
                if text is not None and (not isinstance(text, str) or len(text) > TERM_MAX_TEXT):
                    self._term_err(400, "bad_input", "text must be a string of at most 8 KB.")
                    return
                if tok is not None and not (isinstance(tok, str) and len(tok) <= 200):
                    self._term_err(400, "bad_request", "confirm_token must be a token string.")
                    return
                rmap = _term_rmap()
                r = mgr.relay(
                    from_sid, to_sid, mode=mode, preview_only=preview_only, text=text, confirm_token=tok or None,
                    repo_lookup=lambda p: rmap.get(os.path.normcase(os.path.realpath(p))),
                )
                if r.get("error") == "blocked":
                    self._json(403, {"error": "blocked", "message": "Paneboard blocked this input.",
                                     "reasons": list(r.get("reasons") or [])})
                elif r.get("preview"):
                    self._json(200, {"preview": True, "draft": r["draft"], "to_status": r["to_status"],
                                     "target_idle": bool(r["target_idle"]), "needs_confirm": bool(r["needs_confirm"]),
                                     "severity": r["severity"], "reasons": list(r.get("reasons") or [])})
                elif r.get("needs_confirm"):
                    self._json(200, {"needs_confirm": True, "token": r.get("token"), "level": "confirm",
                                     "severity": r.get("severity"), "reasons": list(r.get("reasons") or []),
                                     "preview": r.get("preview"), "expires_in": r.get("expires_in")})
                else:
                    self._json(200, {"ok": True, "sent": True, "from_sid": r["from_sid"],
                                     "to_sid": r["to_sid"], "mode": r["mode"]})
                return
            if kind == "attach":
                adapter = body.get("adapter")
                label = body.get("label", "wrap")
                repo = body.get("repo")
                cols = body.get("cols", 80)
                rows = body.get("rows", 24)
                if adapter != "wrap":
                    self._term_err(400, "bad_adapter", "adapter must be 'wrap'.")
                    return
                if not isinstance(label, str) or len(label) > 60:
                    self._term_err(400, "bad_request", "label must be a short string.")
                    return
                command = body.get("command")  # wrapped program basename; sets the classify mode (missing = strict)
                if command is not None and (not isinstance(command, str) or len(command) > 60):
                    self._term_err(400, "bad_request", "command must be a short string.")
                    return
                if (isinstance(cols, bool) or not isinstance(cols, int)
                        or isinstance(rows, bool) or not isinstance(rows, int)):
                    self._term_err(400, "bad_request", "cols and rows must be integers.")
                    return
                cwd = None
                if repo is not None and repo != "":
                    repos = {r["id"]: r for r in term_repos()}
                    if not (isinstance(repo, str) and TERM_REPO_ID.match(repo) and repo in repos):
                        self._term_err(400, "bad_repo", "Unknown tracked repo id.")
                        return
                    cwd = repos[repo]["_path"]
                raw_pid = body.get("pid")
                valid_pid = (raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool)
                             and 0 < raw_pid <= 0x7FFFFFFF else None)
                info = (mgr.attach(label=label, cwd=cwd, cols=cols, rows=rows, command=command) if command
                        else mgr.attach(label=label, cwd=cwd, cols=cols, rows=rows))
                if valid_pid is not None:
                    _store_wrapped_pid(mgr, info["id"], valid_pid)
                self._json(201, {"sid": info["id"], "session": _term_view(info, _term_rmap())})
                return
            if kind == "push":
                data = body.get("data")
                encoding = body.get("encoding", "utf-8")
                if not isinstance(data, str) or encoding not in ("utf-8", "base64"):
                    self._term_err(400, "bad_input", "data must be a string; encoding must be utf-8 or base64.")
                    return
                r = mgr.push(sid, data, encoding=encoding)
                self._json(200, {"ok": True, "next_seq": r["next_seq"]})
                return
            if kind == "detach":
                exit_code = body.get("exit_code")
                if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)):
                    self._term_err(400, "bad_input", "exit_code must be an integer or null.")
                    return
                r = mgr.detach(sid, exit_code=exit_code)
                _drop_wrapped_pid(sid)
                self._json(200, {"ok": True, "detached": True, "exit_code": r["exit_code"]})
                return
            if kind == "deny":
                tok = body.get("token")
                if not (isinstance(tok, str) and 0 < len(tok) <= 200):
                    self._term_err(400, "bad_request", "token is required.")
                    return
                mgr.deny(sid, tok)
                self._json(200, {"denied": True})
                return
            if kind == "key":
                key = body.get("key")
                if not (isinstance(key, str) and key in sm.KEYS):
                    self._term_err(400, "bad_key", "Key is not on the allowlist.")
                    return
                r = mgr.send_key(sid, key) or {}
                reason = r.get("reason")
                self._json(200, {"ok": bool(r.get("ok", True)), "sent": bool(r.get("sent")), "delivered": bool(r.get("delivered")),
                                 "reason": reason if isinstance(reason, str) else None})  # a failed delivery is not an HTTP error
                return
            mgr.kill(sid)
            _drop_wrapped_pid(sid)
            self._json(200, {"killed": True})
        except TermUnavailable:
            self._term_err(503, "unavailable", "Managed terminals could not be loaded. The rest of Paneboard still works.")
        except Exception as e:  # noqa: BLE001  (SessionError is mapped; nothing else echoes exception text)
            if type(e).__name__ == "SessionError" and hasattr(e, "code") and hasattr(e, "message"):
                self._term_session_error(e)
            else:
                self._term_err(500, "server", "The terminals service hit an error.")

    def _mutate(self, method):
        """Only the state, Jira, calendar, Toolbox-refresh, MCP-check and terminals endpoints accept POST/PUT/PATCH/DELETE. Everything else stays 405."""
        if not self._host_ok():
            self.close_connection = True
            self._drain(MAX_BODY)
            self.send_error(403, "Forbidden host")
            return
        path = urlparse(self.path).path.rstrip("/")
        parts = path.split("/")
        route = None
        if path == "/api/terminals/external":
            self.close_connection = True
            self._drain(TERM_MAX_BODY)
            if not TERMINALS_ENABLED:
                self._term_err(404, "terminals_disabled", "Managed terminals are off. " + TERM_HOW_TO)
                return
            self._term_err(405, "method_not_allowed", "Use GET.")
            return
        if path == "/api/terminals" or path.startswith("/api/terminals/"):
            if method != "POST":
                self.close_connection = True
                self._drain(TERM_MAX_BODY)
                self._term_err(405, "method_not_allowed", "Use POST.")
                return
            if not TERMINALS_ENABLED:  # before the token check and before anything is created
                self.close_connection = True
                self._drain(TERM_MAX_BODY)
                self._term_err(404, "terminals_disabled", "Managed terminals are off. " + TERM_HOW_TO)
                return
            route = ("term", path)
        elif path == "/api/state" and method == "PUT":
            route = ("state", None)
        elif path == "/api/toolbox/refresh" and method == "POST":
            route = ("tb_refresh", None)
        elif path == "/api/mcp/check" and method == "POST":
            route = ("mcp_check", None)
        elif path == "/api/jira" and method in ("POST", "DELETE"):
            route = ("jira_set" if method == "POST" else "jira_del", None)
        elif path == "/api/brain" and method in ("POST", "DELETE"):
            route = ("brain_set" if method == "POST" else "brain_del", None)
        elif path == "/api/jira/refresh" and method == "POST":
            route = ("jira_refresh", None)
        elif path == "/api/insights/impact/ai-summary" and method == "POST":
            route = ("impact_ai", None)
        elif path == "/api/insights/repo-analyze" and method == "POST":
            route = ("repo_analyze", None)
        elif path == "/api/live/reply" and method == "POST":
            route = ("live_reply", None)
        elif path == "/api/calendars" and method == "POST":
            route = ("add", None)
        elif path == "/api/calendars/import" and method == "POST":
            route = ("cal_import", None)
        elif path == "/api/watched-repos/preview" and method == "POST":
            route = ("watched_preview", None)
        elif path == "/api/watched-repos/ignore" and method in ("POST", "DELETE"):
            route = ("watched_ignore" if method == "POST" else "watched_unignore", None)
        elif path == "/api/watched-repos" and method in ("POST", "DELETE"):
            route = ("watched_add" if method == "POST" else "watched_del", None)
        elif path == "/api/calendars/refresh" and method == "POST":
            route = ("refresh", None)
        elif len(parts) == 4 and parts[:3] == ["", "api", "calendars"] and method in ("PATCH", "DELETE") and CAL_ID.match(parts[3]):
            route = ("patch" if method == "PATCH" else "delete", parts[3])
        if route is None:
            self.close_connection = True
            self._drain(MAX_BODY)
            self.send_error(405)
            return
        self.close_connection = True
        sfs_ok = self.headers.get("Sec-Fetch-Site", "same-origin") in ("same-origin", "none")
        if not self._origin_ok() or not sfs_ok or not self._csrf_ok(bridge=_is_bridge_route(method, path)):
            # drain a small unread body so the client reads the 403 instead of a connection reset (Windows)
            self._drain(TERM_MAX_BODY if route[0] in ("term", "live_reply") else MAX_BODY)
            if not self._origin_ok() or not sfs_ok:
                self._json(403, {"error": "forbidden", "message": "Cross-site request refused."})
            else:
                self._json(403, {"error": "forbidden", "message": "Missing or stale token. Reload Paneboard and try again."})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > (MAX_STATE_BODY if route[0] == "state" else MAX_CAL_BODY if route[0] == "cal_import"
                         else MAX_JIRA_BODY if route[0] == "jira_set"
                         else MAX_IGNORE_BODY if route[0] in ("watched_ignore", "watched_unignore")
                         else TERM_MAX_BODY if route[0] in ("term", "live_reply") else MAX_BODY):
            left = n if 0 < n <= 16 * 1024 * 1024 else 0  # drain so the client gets the 413 instead of a reset
            while left > 0:
                chunk = self.rfile.read(min(65536, left))
                if not chunk:
                    break
                left -= len(chunk)
            self._json(413, {"error": "too_large", "message": "Request body is too large."})
            return
        body = {}
        if n:
            if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
                self._drain(MAX_BODY)
                self._json(415, {"error": "bad_request", "message": "Send JSON."})
                return
            try:
                body = json.loads(self.rfile.read(n).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                body = None
            if not isinstance(body, dict):
                self._json(400, {"error": "bad_request", "message": "Body must be a JSON object."})
                return
        try:
            kind, fid = route
            if kind == "term":
                self._term_post(fid, body)
                return
            if kind == "live_reply":
                try:
                    res = live_replies.submit(
                        body.get("sessionId") or body.get("id"),
                        body.get("text"),
                        confirm_token=body.get("confirm_token"),
                        source=body.get("source") or "claude",
                    )
                    self._json(200 if res.get("needs_confirm") else 202, res)
                except live.LiveReplyError as e:
                    out = {"error": e.code, "message": e.message}
                    if e.extra:
                        out.update(e.extra)
                    self._json(e.status, out)
                return
            if kind == "watched_add":
                t = str(body.get("target") or "").strip()
                t_kind = _classify_watched_target(t)
                if not t_kind:
                    self._json(400, {"error": "bad_request", "message": "Enter an existing local folder/git repo path or a GitHub URL / owner/repo."})
                    return
                if t_kind in ("local_repo", "folder") and t.startswith("~"):
                    t = os.path.expanduser(t)
                with _watched_lock:
                    cur = _load_watched_repos()
                    _save_watched_repos(cur + [t])
                _unignore_for_explicit(t)  # explicit watch wins over the ignore list
                _bust_repo_caches()
                self._json(200, _watched_repos_public())
                return
            if kind == "watched_preview":
                tid = str(body.get("id") or "").strip().lower()
                t = str(body.get("path") or "").strip()
                if tid and not t:
                    t = next((x for x in _load_watched_repos() if _watched_repo_id(x) == tid), "")
                local = _resolve_watched_local_path(t)
                if not local:
                    self._json(400, {"error": "bad_request", "message": "Enter an existing local folder path."})
                    return
                if not _preview_lock.acquire(blocking=False):  # one preview at a time: each walks a whole folder tree
                    self._json(429, {"error": "busy", "message": "A folder preview is already running. Try again in a moment."})
                    return
                try:
                    res = _preview_folder(local)
                finally:
                    _preview_lock.release()
                self._json(200, res)
                return
            if kind == "watched_ignore":
                items = body.get("items")
                if not isinstance(items, list) or not items or len(items) > IGNORE_BATCH_MAX:
                    self._json(400, {"error": "bad_request", "message": "Send 1 to %d items." % IGNORE_BATCH_MAX})
                    return
                add = []
                for it in items:
                    k = it.get("key") if isinstance(it, dict) else None
                    if not isinstance(k, str) or not _IGNORE_KEY_RE.match(k):
                        self._json(400, {"error": "bad_request", "message": "Each item needs a valid key."})
                        return
                    lab = it.get("label")
                    add.append({"key": k, "label": safe_text(lab if isinstance(lab, str) else "", 80), "at": int(time.time())})
                full = []

                def _add(cur):
                    have = {x["key"] for x in cur}
                    if len(have | {x["key"] for x in add}) > IGNORED_CAP:
                        full.append(True)
                        return None
                    return cur + [x for x in add if x["key"] not in have]
                _mutate_ignored(_add)
                if full:
                    self._json(400, {"error": "bad_request", "message": "The ignore list is full (%d)." % IGNORED_CAP})
                    return
                _bust_repo_caches()
                self._json(200, _watched_repos_public())
                return
            if kind == "watched_unignore":
                keys = body.get("keys")
                if body.get("all") is True:
                    _save_ignored([])
                elif isinstance(keys, list) and keys and len(keys) <= IGNORED_CAP and all(isinstance(k, str) for k in keys):
                    drop = set(keys)
                    _mutate_ignored(lambda cur: [x for x in cur if x["key"] not in drop])
                else:
                    self._json(400, {"error": "bad_request", "message": "Send keys (list) or all:true."})
                    return
                _bust_repo_caches()
                self._json(200, _watched_repos_public())
                return
            if kind == "watched_del":
                tid = str(body.get("id") or "").strip().lower()
                t = str(body.get("target") or "").strip()
                t_low = t.lower()
                t_fwd = t.replace("\\", "/").lower()
                t_id = _watched_repo_id(t) if t else ""

                def _keep(stored):
                    if tid and _watched_repo_id(stored) == tid:
                        return False
                    if t:
                        if stored.lower() == t_low:
                            return False
                        masked = brain_rag.mask_home_path(stored)
                        if masked.lower() == t_low or masked.replace("\\", "/").lower() == t_fwd:
                            return False
                        if _watched_repo_id(stored) == t_id:
                            return False
                    return True

                with _watched_lock:
                    cur = [x for x in _load_watched_repos() if _keep(x)]
                    _save_watched_repos(cur)
                _bust_repo_caches()
                self._json(200, _watched_repos_public())
                return
            if kind == "repo_analyze":
                target = body.get("target")
                days = body.get("days", 30)
                gate = ROUTE_GATES["repo_analyze"]
                refused = gate.enter()
                if refused:
                    self._json(429, refused)
                    return
                started = True
                try:
                    res = repo_insights.analyze(target, days=days, known_repos=REPOS)
                    if (isinstance(target, str) and pathcheck.is_safe_local_path(target)
                            and os.path.isdir(target.strip())):
                        tp = os.path.normpath(target.strip())
                        with _extra_repos_lock:
                            if tp not in REPOS and tp not in _insights_extra_repos:
                                _insights_extra_repos.append(tp)
                                del _insights_extra_repos[:-INSIGHTS_EXTRA_REPOS_CAP]  # keep the newest 20
                                _live_invalidate()
                    self._json(200, res)
                except repo_insights.RepoInsightsError as e:
                    started = e.code not in ("bad_request", "not_found")  # refused while resolving the target
                    self._json(e.status, {"error": e.code, "message": e.message})
                finally:
                    gate.leave(started=started)
                return
            if kind == "state":
                try:
                    rev, at = STATE.put(body.get("baseRev"), body.get("state"))
                    self._json(200, {"rev": rev, "updatedAt": at})
                except statestore.Conflict as c:
                    self._json(409, {"error": "conflict", "rev": c.rev, "updatedAt": c.updated_at, "state": c.state})
                except statestore.StateError as e:
                    self._json(413 if e.code == "too_large" else 400, {"error": e.code, "message": e.message})
                return
            if kind == "mcp_check":
                cmd = body.get("command")
                if not isinstance(cmd, str) or not MCP_CMD.fullmatch(cmd):
                    self._json(400, {"error": "bad_request", "message": "Send a bare command name (letters, digits, . _ + -; at most 128 characters)."})
                    return
                try:
                    res = _mcp_import("mcp_scan").check_command(cmd)  # shutil.which only: nothing is executed
                except McpUnavailable:
                    self._json(503, self.MCP_DOWN)
                    return
                self._json(200, {"ok": True, "command": cmd, "found": bool(res.get("found")), "path": res.get("path")})
                return
            if kind == "tb_refresh":
                ids = body.get("ids")
                self._json(200, dict(TOOLBOX.refresh(ids), ok=True))
                return
            if kind == "jira_set":
                res = JIRA.configure(body.get("site"), body.get("email"), body.get("token"), body.get("jql"))
                self._json(200, {"ok": res["ok"], "message": res["message"], "jira": JIRA.public()})
                return
            if kind == "jira_del":
                JIRA.delete()
                self._json(200, {"ok": True})
                return
            if kind == "brain_set":
                st = BRAIN.configure(body.get("path"), body.get("label", ""), body.get("kind", "obsidian"))
                TOOLBOX_PATHS.vault_plugins = _toolbox_vault_plugins()
                invalidate_items_cache()
                self._json(200, dict(st, ok=True))
                return
            if kind == "brain_del":
                st = BRAIN.delete()
                TOOLBOX_PATHS.vault_plugins = _toolbox_vault_plugins()
                invalidate_items_cache()
                self._json(200, dict(st, ok=True))
                return
            if kind == "jira_refresh":
                res = JIRA.refresh()
                self._json(200, {"ok": res["ok"], "message": res["message"], "jira": JIRA.public()})
                return
            if kind == "impact_ai":
                raw_days = body.get("days", impact_summary.DEFAULT_DAYS)
                try:
                    days = max(1, min(120, int(raw_days)))
                except (TypeError, ValueError):
                    days = impact_summary.DEFAULT_DAYS
                provider = body.get("provider") if isinstance(body.get("provider"), str) else "auto"
                style = body.get("style") if isinstance(body.get("style"), str) else "executive"
                refresh = bool(body.get("refresh"))
                gate = ROUTE_GATES["impact_ai"]
                refused = gate.enter()
                if refused:
                    self._json(429, refused)
                    return
                started = True
                try:  # AiSummaryError still reaches the handler's except below
                    res = impact.summarize_with_ai(
                        days=days,
                        provider=provider,
                        style=style,
                        refresh=refresh,
                        claude_root=PROJECTS_ROOT,
                        agy_root=GEMINI_ROOT,
                        repos=_team_repo_paths(),
                        outcomes_cfg=getattr(CFG, "outcomes", None),
                        jira_issues=_cached_jira_issues(),
                        token_eff=token_eff,
                        usage_summary=usage,
                    )
                    started = not (isinstance(res, dict) and res.get("cached"))  # a cache hit runs no CLI
                except impact_summary.AiSummaryError as e:
                    started = e.code not in ("bad_request", "unavailable")  # refused, or no CLI found
                    raise
                finally:
                    gate.leave(started=started)
                self._json(200, res)
                return
            if kind in ("add", "cal_import"):
                self._json(201, {"feed": CAL.add(
                    body.get("name"),
                    body.get("url"),
                    body.get("color"),
                    kind="ics_file" if kind == "cal_import" else (body.get("kind") or "web"),
                    file_path=body.get("filePath"),
                    ics_text=body.get("icsText") if kind == "cal_import" else None,
                )})
            elif kind == "refresh":
                self._json(200, {"feeds": CAL.refresh_all()})
            elif kind == "patch":
                self._json(200, {"feed": CAL.patch(fid, body)})
            else:
                CAL.delete(fid)
                self._json(200, {"ok": True})
        except ics.FeedError as e:
            self._json(ERR_STATUS.get(e.code, 400), {"error": e.code, "message": e.message})
        except jira_feed.JiraError as e:
            self._json(JIRA_STATUS.get(e.code, 400), {"error": e.code, "message": e.message})
        except brain_rag.BrainVaultError as e:
            self._json(e.status, {"error": e.code, "message": e.message})
        except toolbox.ToolboxError as e:
            self._json({"busy": 409, "bad_request": 400}.get(e.code, 502), {"error": e.code, "message": e.message})
        except impact_summary.AiSummaryError as e:
            self._json({"bad_request": 400, "unavailable": 503, "timeout": 504}.get(e.code, 502), {"error": e.code, "message": e.message})
        except Exception:  # noqa: BLE001  (never echo exception text: it could carry a feed URL or token)
            self._json(500, {"error": "server", "message": "The %s service hit an error." % ("Jira" if str(route[0]).startswith("jira") else "Brain vault" if str(route[0]).startswith("brain") else "Toolbox" if str(route[0]).startswith("tb_") else "Impact AI" if route[0] == "impact_ai" else "calendar")})

    def do_POST(self):
        self._mutate("POST")

    def do_PATCH(self):
        self._mutate("PATCH")

    def do_DELETE(self):
        self._mutate("DELETE")

    def do_PUT(self):
        self._mutate("PUT")

    def end_headers(self):
        csp = getattr(self, "_csp", None)
        self._csp = None
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", csp or API_CSP)
        super().end_headers()

    def log_message(self, fmt, *args):  # never log URLs, tokens or bodies: method and status only
        pass

    def log_request(self, code="-", size="-"):
        log("%s %s" % (getattr(self, "command", "?"), code))

    def log_error(self, fmt, *args):
        pass


_log_lock = threading.Lock()
LOG_TO_FILE = sys.stdout is None or sys.stderr is None or config.env("LOG_TO_FILE") == "1"  # pythonw has no console


def log(msg):
    """One line to dock.log (rotated at ~1 MB) when there is no console; otherwise stderr."""
    line = "%s %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg) + chr(10)
    if not LOG_TO_FILE:
        try:
            sys.stderr.write(line)
        except Exception:  # noqa: BLE001
            pass
        return
    with _log_lock:
        try:
            if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > LOG_MAX:
                os.replace(LOG_FILE, LOG_FILE + ".1")
            with open(LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass


class DockServer(ThreadingHTTPServer):
    allow_reuse_address = False  # on Windows SO_REUSEADDR lets a second copy bind the same port, so a double start would not be detected
    daemon_threads = True


def _outcomes_repo_paths():
    """Exact repo list used by GET /api/sessions/outcomes (shared by startup warmup so cache keys match)."""
    out = list(REPOS)
    seen = {os.path.normcase(os.path.abspath(p)) for p in out if isinstance(p, str) and p.strip()}
    for rp in _team_repo_paths():
        k = os.path.normcase(os.path.abspath(rp))
        if k not in seen:
            seen.add(k)
            out.append(rp)
    return out


def _auto_repos_enabled():
    return str(config.env("AUTO_REPOS") or "").strip().lower() not in ("0", "false", "off", "no")


def main():
    """Start Paneboard (what `python serve.py` did). Blocks until Ctrl+C or SIGTERM."""
    if _auto_repos_enabled():
        try:
            discovered_repos = auto_discover_local_repos(
                REPOS, claude_root=PROJECTS_ROOT, agy_root=GEMINI_ROOT
            )
            if discovered_repos:
                REPOS[:] = discovered_repos
                outcomes.repos = list(REPOS)
                impact.repos = list(REPOS)
                team.repos = list(REPOS)
                agy_insights.configure(REPOS)
        except Exception:  # noqa: BLE001
            pass
    try:
        srv = DockServer((HOST, PORT), Handler)
    except OSError:
        log("port %d is already in use; Paneboard is probably already running. Exiting." % PORT)
        sys.exit(1)
    def _warm_outcomes_and_impact():
        try:
            # Warm default 7d outcomes + impact with the exact same repo lists do_GET uses so cache keys hit.
            team_repos = _team_repo_paths()
            oc_repos = _outcomes_repo_paths()
            outcomes.get(
                days=session_outcomes.DEFAULT_DAYS,
                claude_root=PROJECTS_ROOT,
                agy_root=GEMINI_ROOT,
                repos=oc_repos,
                outcomes_cfg=getattr(CFG, "outcomes", None),
                jira_issues=_cached_jira_issues(),
            )
            impact.get(
                days=impact_summary.DEFAULT_DAYS,
                claude_root=PROJECTS_ROOT,
                agy_root=GEMINI_ROOT,
                repos=team_repos,
                outcomes_cfg=getattr(CFG, "outcomes", None),
                jira_issues=_cached_jira_issues(),
                token_eff=token_eff,
                usage_summary=usage,
            )
        except Exception:  # noqa: BLE001
            pass

    def _warm_all():
        # Build the Live snapshot first (~0.5 s alone): started together with the heavy warm-ups below it
        # took 6 s or more under contention, and /api/live waits on that first build.
        try:
            live_cache.get(True)
        except Exception:  # noqa: BLE001
            pass
        threading.Thread(target=get_items, args=(True,), daemon=True).start()  # warm the cache at startup
        threading.Thread(target=sessions_cache.get, args=(True,), daemon=True).start()
        threading.Thread(target=_warm_outcomes_and_impact, daemon=True).start()
        insights.kick()  # warm session insights in the background
        agy.kick()
        token_eff.kick(7)   # warm Leadership Wins 7d default window tokens + cost
        token_eff.kick(14)  # warm 14d window tokens + cost
        token_eff.kick(30)  # default window only; never a 400-day scan

    threading.Thread(target=_warm_all, name="startup-warm", daemon=True).start()
    log("Paneboard serving http://%s:%d/index.html (localhost only)" % (HOST, PORT))
    if sys.stdout is not None:
        print("Paneboard serving http://%s:%d/index.html  (localhost only; writes: calendar feeds, read-only Jira settings and the local data file, all token-protected)" % (HOST, PORT), flush=True)
    def _sigterm(*_a):
        raise KeyboardInterrupt  # same clean path as Ctrl+C: stop serving, then stop every managed terminal

    try:
        signal.signal(signal.SIGTERM, _sigterm)
    except (ValueError, OSError, AttributeError):
        pass
    if TERMINALS_ENABLED:
        try:
            term_manager()  # preload persisted kill-switch state on startup
        except Exception:  # noqa: BLE001
            pass
        write_bridge_file(srv.server_address[1], BRIDGE_TOKEN)
        atexit.register(remove_bridge_file)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        remove_bridge_file()
        term_shutdown()  # no-op unless a terminals manager was created; atexit runs it again harmlessly
        srv.server_close()


if __name__ == "__main__":
    main()
