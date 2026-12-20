"""Read-only Session Outcomes Tracker for Paneboard (Python stdlib only, cross-platform).

Maps Claude Code and Antigravity (agy) session transcripts to:
  - Problem statement (first real user prompt, redacted and clipped)
  - Commit IDs (extracted in memory from transcript outputs + correlated via read-only git log)
  - Resolution status: in_prod | in_dev | unmerged | uncommitted | no_commits | unknown

Safety & privacy invariants:
  - Read-only: never writes transcripts, never opens SQLite *.db files, never runs mutating or
    network git commands (all git calls use `git --no-optional-locks` with stdin=DEVNULL and timeout).
  - Never returns raw tool outputs or full filesystem paths (only repo basename and opaque repoId).
  - Redacts secrets from problem statements and commit subjects before returning.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from urllib.parse import unquote, urlparse

from . import agy_insights
from . import agy_sessions
from . import config
from . import redact_patterns

UUID_RE = re.compile(r"^[0-9a-f-]{36}$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ALL_ZERO_RE = re.compile(r"^0+$")

# Commit SHA patterns scanned in memory from assistant messages and tool outputs only.
# 1) git commit output: "[main a1b2c3d] msg", "[feat/x (root-commit) a1b2c3d] msg", "[detached HEAD a1b2c3d] msg"
RX_GIT_COMMIT_OUT = re.compile(
    r"\[([A-Za-z0-9._/@-]+(?:\s+\(root-commit\))?|detached HEAD)\s+([0-9a-f]{7,40})\]"
)
# 2) git log / git show / prose: "commit a1b2c3d...", "committed a1b2c3d", "commit: `a1b2c3d`"
RX_COMMIT_WORD = re.compile(
    r"(?i)\bcommit(?:ted)?(?:\s+(?:id|sha|hash|as))?\s*:?\s+`?([0-9a-f]{7,40})\b"
)

WRAPPER_START = (
    "<command-",
    "<local-command",
    "<system-reminder",
    "Caveat:",
    "[Request interrupted",
    "<user-prompt-submit-hook",
    "<ide_",
    "<task-notification",
    "<bash-",
)
SYS_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
PATH_ARG_KEYS = ("Cwd", "DirectoryPath", "SearchPath", "AbsolutePath", "TargetFile", "FilePath", "Path")

HUGE_LINE = 2 * 1024 * 1024
GIT_TIMEOUT = 6
DEFAULT_TTL = 30
DEFAULT_DAYS = 7
MAX_DAYS = 120
ITEM_CAP = 200
MAX_COMMITS_PER_SESSION = 20
MAX_CANDIDATE_SHAS = 30
MAX_BRANCHES_PER_COMMIT = 4
PROBLEM_CLIP = 240
SUBJECT_CLIP = 120
WINDOW_BEFORE_SECS = 60
WINDOW_AFTER_SECS = 300

RESOLUTIONS = ("in_prod", "in_dev", "unmerged", "uncommitted", "no_commits", "unknown")

# Jira key extraction & false-positive exclusion (UTF-8, HTTP-2, SHA-256, ES-2020, V-12, etc.)
JIRA_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,9}-\d{1,6})\b")
JIRA_FALSE_POSITIVE_PREFIXES = frozenset({
    "UTF", "HTTP", "HTTPS", "SHA", "MD", "CRC", "AES", "RSA", "TLS", "SSL",
    "ES", "ISO", "RFC", "ANSI", "ASCII", "WCAG", "IEEE", "ECMA", "W3C", "BASE",
    "V", "IPV", "MIME", "XHTML", "HTML", "CSS", "SQL", "POSIX",
    "CVE", "CWE", "OWASP", "NIST", "FIPS", "GDPR", "SOC", "HIPAA", "PCI",
    "H264", "MPEG", "MP", "ARM", "X86", "AMD", "WIN", "MACOS",
})
JIRA_DONE_STATUSES = frozenset({"done", "closed", "resolved"})

# Ad-hoc session cause classifiers (word-boundary matched so e.g. 'blog'/'login' don't match 'log').
CAUSE_ERROR_RE = re.compile(
    r"\b(?:errors?|exceptions?|tracebacks?|stack\s*traces?|crash(?:ed|es|ing)?|"
    r"500|404|403|bugs?|bugfix|fix(?:ed|es|ing)?|failing|failed|failure|broken|"
    r"timeouts?|timed\s*out|logs?)\b",
    re.I,
)
CAUSE_SCREENSHOT_RE = re.compile(
    r"\b(?:screenshots?|screen\s*shots?|ui|layout|css|alignment|aligned|"
    r"overlap(?:ping|s)?|mobile|visual|buttons?|themes?|fonts?)\b",
    re.I,
)
CAUSE_CUSTOMER_RE = re.compile(
    r"\b(?:customers?|clients?|user\s+reports?|observed|observations?|"
    r"feedback|support|prod\s+issues?|complaints?)\b",
    re.I,
)


def extract_jira_keys(*texts):
    """Extract deduplicated Jira keys from texts, excluding technical false positives."""
    keys = []
    seen = set()
    for text in texts:
        if not isinstance(text, str) or not text:
            continue
        for m in JIRA_KEY_RE.finditer(text):
            key = m.group(1)
            prefix = key.partition("-")[0]
            if prefix in JIRA_FALSE_POSITIVE_PREFIXES or key in seen:
                continue
            seen.add(key)
            keys.append(key)
    return keys


def _normalize_jira_issues(jira_issues):
    """Accept a list of cached issue dicts (or {'items': [...]}) and return a clean list."""
    if isinstance(jira_issues, dict):
        jira_issues = jira_issues.get("items")
    if not isinstance(jira_issues, (list, tuple)):
        return []
    return [it for it in jira_issues if isinstance(it, dict) and isinstance(it.get("key"), str) and it["key"].strip()]


def link_jira_issue(jira_keys, jira_index, safe_fn=None):
    """Cross-link the first matching Jira key against a cached issue index (never makes network calls)."""
    if not jira_keys or not jira_index:
        return None, ""
    for key in jira_keys:
        issue = jira_index.get(key.upper())
        if not issue:
            continue
        raw_url = issue.get("url")
        url = raw_url if isinstance(raw_url, str) and raw_url.startswith(("https://", "http://")) else ""
        linked = {
            "key": str(issue.get("key") or key).strip(),
            "summary": _safe_text(str(issue.get("summary") or ""), 200, safe_fn),
            "status": _clip(str(issue.get("status") or ""), 60),
            "url": url,
        }
        status_cat = str(issue.get("statusCategory") or "").strip().lower()
        return linked, status_cat
    return None, ""


def classify_cause(problem, jira_keys=(), has_image=False, commit_subjects=()):
    """Classify a session's Cause / Origin into (causeType, causeLabel)."""
    if jira_keys:
        return "jira", "Jira " + jira_keys[0]
    text = problem if (isinstance(problem, str) and problem.strip() and problem.strip() != "(no prompt text)") else ""
    if not text and commit_subjects:
        text = " ".join(s for s in commit_subjects if isinstance(s, str))
    if text and CAUSE_ERROR_RE.search(text):
        return "error_fix", "Ad-hoc \u00b7 Error fix"
    if has_image or (text and CAUSE_SCREENSHOT_RE.search(text)):
        return "screenshot", "Ad-hoc \u00b7 Screenshot / UI"
    if text and CAUSE_CUSTOMER_RE.search(text):
        return "customer_obs", "Ad-hoc \u00b7 Customer observation"
    return "adhoc", "Ad-hoc \u00b7 Session"


def classify_owner_status(resolution, jira=None, jira_status_category=""):
    """Map resolution + optional linked Jira status into simple ownerStatus: open | pending | closed."""
    jira_done = False
    if isinstance(jira, dict):
        st = str(jira.get("status") or "").strip().lower()
        if st in JIRA_DONE_STATUSES or str(jira_status_category or "").strip().lower() == "done":
            jira_done = True
    if resolution == "in_prod" or (jira_done and resolution != "uncommitted"):
        return "closed"
    if resolution in ("in_dev", "unmerged"):
        return "pending"
    return "open"


def _clip(s, n):
    s = (s or "").strip()
    return s if len(s) <= n else s[: n - 1] + "\u2026"


def _default_safe_text(s, n):
    raw = (s or "")[: n + 2000]
    masked = redact_patterns.mask(raw, "[redacted]")
    return _clip(masked, n)


def _safe_text(s, n, safe_fn=None):
    raw = (s or "")[: n + 2000]
    masked = redact_patterns.mask(raw, "[redacted]")
    if safe_fn is not None:
        return safe_fn(masked, n)
    return _clip(masked, n)


def _iso(ts):
    if ts is None:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OverflowError, OSError):
        return ""


def _git_iso(ts):
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(v):
    return agy_insights.parse_ts(v)


def _sanitize_branch(b):
    if not isinstance(b, str):
        return ""
    s = re.sub(r"[\x00-\x1f\x7f]+", "", b).strip()
    if s == "HEAD" or s.startswith("("):
        return ""
    return s[:120]


def _sanitize_repo_name(name):
    if not isinstance(name, str):
        return ""
    s = re.sub(r"[\x00-\x1f\x7f/\\]+", "", name).strip()
    if s in (".", ".."):
        return ""
    return _clip(s, 80)


def normalize_path(path):
    """Cross-platform path normalizer (handles C:\\..., C:/..., /Users/..., and file:// URIs)."""
    if not isinstance(path, str):
        return ""
    s = path.strip()
    if not s:
        return ""
    if s.lower().startswith("file://"):
        try:
            u = urlparse(s)
            p = unquote(u.path or "")
            if u.netloc and u.netloc.lower() != "localhost":
                if re.match(r"^[A-Za-z]:$", u.netloc):
                    p = u.netloc + p
                else:
                    p = "//" + u.netloc + p
            if re.match(r"^/[A-Za-z]:(?:/|$)", p):
                p = p[1:]
            s = p
        except ValueError:
            pass
    s = s.replace("\\", "/")
    unc = s.startswith("//")
    s = re.sub(r"/{2,}", "/", s)
    if unc and not s.startswith("//"):
        s = "/" + s
    if len(s) > 1 and not re.match(r"^[A-Za-z]:/$", s):
        s = s.rstrip("/")
    return s


def path_basename(path):
    """Safe basename of a Windows, macOS, Linux, or file:// path without leaking parent folders."""
    norm = normalize_path(path)
    if not norm:
        return ""
    segs = [seg for seg in norm.split("/") if seg and not re.match(r"^[A-Za-z]:$", seg)]
    return _sanitize_repo_name(segs[-1]) if segs else ""


def encode_claude_project(path):
    """Encode a filesystem path to Claude Code's projects folder key (cross-platform).

    Examples:
      C:\\Repo\\my-app         -> C--Repo-my-app
      C:/Repo/my-app           -> C--Repo-my-app
      /Users/alice/Repo/my-app -> -Users-alice-Repo-my-app
    """
    norm = normalize_path(path)
    if not norm:
        return ""
    return re.sub(r"[^A-Za-z0-9]", "-", norm)


def _encode_claude_keep_underscore(path):
    norm = normalize_path(path)
    if not norm:
        return ""
    return re.sub(r"[^A-Za-z0-9_]", "-", norm)


def repo_id_for(path):
    """Opaque stable repo id matching server.term_repos() ('r' + 10 hex)."""
    if not isinstance(path, str) or not path.strip():
        return ""
    key = os.path.normcase(os.path.abspath(path))
    return "r" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]


def _run_git(cwd, args, timeout=GIT_TIMEOUT):
    """Strictly read-only git helper: --no-optional-locks, stdin=DEVNULL, UTF-8 replace, bounded timeout."""
    cmd = ["git", "--no-optional-locks", "-C", cwd] + list(args)
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        p = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **kw,
        )
        return p.returncode, p.stdout
    except (OSError, subprocess.SubprocessError):
        return -1, ""


def _run_git_stdin(cwd, args, stdin_text, timeout=GIT_TIMEOUT):
    """Strictly read-only git helper accepting bounded stdin text (e.g. cat-file --batch-check)."""
    cmd = ["git", "--no-optional-locks", "-C", cwd] + list(args)
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        p = subprocess.run(
            cmd,
            input=stdin_text,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **kw,
        )
        return p.returncode, p.stdout
    except (OSError, subprocess.SubprocessError):
        return -1, ""


def _read_worktrees_from_common_dir(common_git_dir):
    """Read linked worktree paths directly from <common_git_dir>/worktrees/*/gitdir (zero subprocesses)."""
    paths = []
    wt_root = os.path.join(common_git_dir, "worktrees")
    try:
        entries = os.listdir(wt_root)
    except OSError:
        return paths
    for name in entries:
        gd_file = os.path.join(wt_root, name, "gitdir")
        try:
            with open(gd_file, "r", encoding="utf-8", errors="replace") as fh:
                raw = fh.readline().strip()
        except OSError:
            continue
        if not raw:
            continue
        if not os.path.isabs(raw):
            raw = os.path.normpath(os.path.join(wt_root, name, raw))
        # gitdir points to <worktree>/.git
        base = os.path.basename(raw.rstrip("/\\"))
        wt = os.path.dirname(raw.rstrip("/\\")) if base == ".git" else raw
        if wt:
            paths.append(wt)
    return paths


def _list_worktree_paths(repo_path):
    """Return discovered worktree paths for repo_path (read-only), or [] on failure.

    Fast path: read .git/worktrees/*/gitdir (and linked worktree .git files via commondir)
    directly in pure Python to avoid spawning git per repo. Falls back to git only if needed.
    """
    if not repo_path or not os.path.isdir(repo_path):
        return []
    git_entry = os.path.join(repo_path, ".git")
    if os.path.isdir(git_entry):
        return _read_worktrees_from_common_dir(git_entry)
    if os.path.isfile(git_entry):
        try:
            with open(git_entry, "r", encoding="utf-8", errors="replace") as fh:
                first = fh.readline().strip()
            if first.lower().startswith("gitdir:"):
                gd = first[7:].strip()
                if gd and not os.path.isabs(gd):
                    gd = os.path.normpath(os.path.join(repo_path, gd))
                common = gd
                cfile = os.path.join(gd, "commondir")
                if os.path.isfile(cfile):
                    with open(cfile, "r", encoding="utf-8", errors="replace") as cfh:
                        crel = cfh.readline().strip()
                    if crel:
                        common = crel if os.path.isabs(crel) else os.path.normpath(os.path.join(gd, crel))
                paths = []
                if os.path.basename(common.rstrip("/\\")) == ".git":
                    main_wt = os.path.dirname(common.rstrip("/\\"))
                    if main_wt:
                        paths.append(main_wt)
                paths.extend(_read_worktrees_from_common_dir(common))
                return paths
        except OSError:
            pass
    rc, out = _run_git(repo_path, ["worktree", "list", "--porcelain"])
    if rc != 0:
        return []
    paths = []
    for line in out.splitlines():
        if line.startswith("worktree "):
            wt = line[len("worktree "):].strip()
            if wt:
                paths.append(wt)
    return paths


class _RepoEntry:
    __slots__ = ("repo_path", "worktree_path", "name", "repo_id", "norm_path", "norm_low", "enc_keys")

    def __init__(self, repo_path, worktree_path, name, repo_id, norm_path):
        self.repo_path = repo_path
        self.worktree_path = worktree_path
        self.name = name
        self.repo_id = repo_id
        self.norm_path = norm_path
        self.norm_low = norm_path.lower()
        keys = set()
        for fn in (encode_claude_project, _encode_claude_keep_underscore):
            k = fn(norm_path)
            if k:
                keys.add(k.lower())
        self.enc_keys = tuple(sorted(keys, key=len, reverse=True))


class RepoIndex:
    """Cross-platform matcher from configured repos (+ worktrees) to Claude pdir and cwd/workspace paths."""

    def __init__(self, repos):
        self._path_entries = []  # sorted longest norm_low first
        self._enc_entries = []   # (enc_low, _RepoEntry), sorted longest enc_low first
        seen_paths = set()

        for raw in repos or []:
            if not isinstance(raw, str) or not raw.strip():
                continue
            rname = path_basename(raw)
            if not rname:
                continue
            rid = repo_id_for(raw)
            candidates = [raw]
            if os.path.isdir(raw):
                rp = os.path.realpath(raw)
                if rp and rp not in candidates:
                    candidates.append(rp)
                for wt in _list_worktree_paths(raw):
                    if wt not in candidates:
                        candidates.append(wt)

            for cand in candidates:
                norm = normalize_path(cand)
                if not norm:
                    continue
                low = norm.lower()
                if low in seen_paths:
                    continue
                seen_paths.add(low)
                # Avoid eager os.path.isdir() on hundreds of linked worktrees during index build;
                # dirty_count() verifies os.path.isdir(worktree_path) lazily only when needed.
                entry = _RepoEntry(raw, cand, rname, rid, norm)
                self._path_entries.append(entry)
                for ek in entry.enc_keys:
                    self._enc_entries.append((ek, entry))

        self._path_entries.sort(key=lambda e: -len(e.norm_low))
        self._enc_entries.sort(key=lambda pair: -len(pair[0]))
        self._match_cache = {}

    def _match_norm(self, cand):
        for e in self._path_entries:
            if cand == e.norm_path or cand.startswith(e.norm_path + "/"):
                return e
        low = cand.lower()
        for e in self._path_entries:
            if low == e.norm_low or low.startswith(e.norm_low + "/"):
                return e
        return None

    def match_path(self, path):
        """Match an absolute/file:// path (or subpath) against configured repos/worktrees."""
        norm = normalize_path(path)
        if not norm:
            return None
        if norm in self._match_cache:
            return self._match_cache[norm]
        hit = self._match_norm(norm)
        if hit is None and os.path.exists(norm):
            rp = normalize_path(os.path.realpath(norm))
            if rp and rp != norm:
                hit = self._match_norm(rp)
        if len(self._match_cache) < 4096:
            self._match_cache[norm] = hit
        return hit

    def match_claude(self, pdir, cwd=""):
        """Match a Claude session using cwd first, then encoded pdir (handles hyphens on Windows & macOS)."""
        if cwd:
            hit = self.match_path(cwd)
            if hit:
                return hit
        p_low = (pdir or "").strip().lower()
        if not p_low:
            return None
        # Exact encoded folder match always wins
        for ek, entry in self._enc_entries:
            if p_low == ek:
                return entry
        # Only fall back to pdir prefix match when cwd is absent (prevents sibling repo false positives
        # like C:/Repo/my-app matching C:/Repo/my-app-other when cwd already proves it is a sibling).
        if not cwd:
            for ek, entry in self._enc_entries:
                if p_low.startswith(ek + "-"):
                    return entry
        return None


_ANSI_CSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# Fast raw-byte pre-filters so lines that cannot yield prompts, images, toolPaths, or commit SHAs skip json.loads.
_CLAUDE_KEEP_TOKENS = (
    b'"type":"user"',
    b'"type":"assistant"',
    b'"type":"ai-title"',
    b'"type": "user"',
    b'"type": "assistant"',
    b'"type": "ai-title"',
)
_BYTES_BRACKET_SHA_RE = re.compile(
    rb"\[[A-Za-z0-9._/@-][A-Za-z0-9._/@\\() -]{0,80} [0-9a-f]{7,40}\]"
)
_BYTES_COMMIT_SHA_LOCAL_RE = re.compile(
    rb"(?i)commit(?:ted)?(?:\s+(?:id|sha|hash|as))?\s*:?\s+`?[0-9a-f]{7,40}\b"
)
_COMMIT_PREFIX_TOKENS = (b"commit", b"Commit", b"COMMIT")
_BYTES_CLAUDE_TS_RE = re.compile(rb'"timestamp"\s*:\s*"([^"]{10,40})"')
_BYTES_CLAUDE_BRANCH_RE = re.compile(rb'"gitBranch"\s*:\s*"([^"\\]{1,120})"')
_BYTES_AGY_TS_RE = re.compile(rb'"(?:created_at|timestamp)"\s*:\s*"([^"]{10,40})"')
_NAME_REV_SUFFIX_RE = re.compile(r"(?:[~^][0-9]*)+$")


def _fast_ts_from_raw(raw, rx):
    """Extract ISO timestamp from head/tail slice of a JSONL line without full JSON decoding."""
    mt = rx.search(raw[:1024])
    if not mt and len(raw) > 1024:
        mt = rx.search(raw[-1024:])
    if mt:
        return _parse_ts(mt.group(1).decode("ascii", "replace"))
    return None


def _has_sha_hint_bytes(raw):
    """Fast C-level check before regex: returns True only if raw bytes could match RX_COMMIT_WORD or RX_GIT_COMMIT_OUT."""
    for tok in _COMMIT_PREFIX_TOKENS:
        pos = 0
        while True:
            idx = raw.find(tok, pos)
            if idx < 0:
                break
            if (idx == 0 or not (65 <= raw[idx - 1] <= 90 or 97 <= raw[idx - 1] <= 122 or 48 <= raw[idx - 1] <= 57 or raw[idx - 1] == 95)):
                if _BYTES_COMMIT_SHA_LOCAL_RE.match(raw, idx, idx + 96) is not None:
                    return True
            pos = idx + 6
    return _BYTES_BRACKET_SHA_RE.search(raw) is not None


_FAST_CHUNK_THRESHOLD = 256 * 1024
_FAST_CHUNK_SIZE = 2 * 1024 * 1024


def _line_span_in_chunk(chunk, pos):
    ls = chunk.rfind(b"\n", 0, pos)
    ls = 0 if ls < 0 else ls + 1
    le = chunk.find(b"\n", pos)
    if le < 0:
        le = len(chunk)
    return ls, le


def _read_aligned_chunk(fh, chunk_size=_FAST_CHUNK_SIZE):
    """Read up to chunk_size bytes extended to the next newline (safely skipping >HUGE_LINE tails)."""
    chunk = fh.read(chunk_size)
    if not chunk:
        return b""
    if not chunk.endswith(b"\n"):
        rest = fh.readline(HUGE_LINE + 1)
        if rest:
            if len(rest) > HUGE_LINE and not rest.endswith(b"\n"):
                while True:
                    more = fh.readline(1 << 20)
                    if not more or more.endswith(b"\n"):
                        break
            chunk += rest
    return chunk


def _collect_sha_line_spans(chunk, spans, need_shas, extra_tokens=()):
    """Collect unique (start, end) line spans in chunk containing candidate SHA or extra byte tokens."""
    for tok in extra_tokens:
        start = 0
        while True:
            idx = chunk.find(tok, start)
            if idx < 0:
                break
            ls, le = _line_span_in_chunk(chunk, idx)
            spans.add((ls, le))
            start = le + 1
    if not need_shas:
        return
    pos = 0
    clen = len(chunk)
    while pos < clen:
        m = _BYTES_BRACKET_SHA_RE.search(chunk, pos)
        if m is None:
            break
        ls, le = _line_span_in_chunk(chunk, m.start())
        spans.add((ls, le))
        pos = le + 1
    for tok in _COMMIT_PREFIX_TOKENS:
        pos = 0
        while True:
            idx = chunk.find(tok, pos)
            if idx < 0:
                break
            if idx == 0 or not (65 <= chunk[idx - 1] <= 90 or 97 <= chunk[idx - 1] <= 122 or 48 <= chunk[idx - 1] <= 57 or chunk[idx - 1] == 95):
                if _BYTES_COMMIT_SHA_LOCAL_RE.match(chunk, idx, idx + 96) is not None:
                    ls, le = _line_span_in_chunk(chunk, idx)
                    spans.add((ls, le))
                    pos = le + 1
                    continue
            pos = idx + 6


def _scan_tail_ts_branch(fh, size, ts_rx, branch_rx=None):
    """Read only the last 32KB of a transcript to capture final timestamp and latest gitBranch accurately."""
    tail_ts = None
    tail_branch = ""
    try:
        fh.seek(max(0, size - 32768))
        data = fh.read(32768)
    except OSError:
        return tail_ts, tail_branch
    for m in ts_rx.finditer(data):
        ts = _parse_ts(m.group(1).decode("ascii", "replace"))
        if ts is not None and (tail_ts is None or ts > tail_ts):
            tail_ts = ts
    if branch_rx is not None:
        for m in branch_rx.finditer(data):
            b_str = m.group(1).decode("utf-8", "replace").strip()
            if b_str:
                tail_branch = b_str
    return tail_ts, tail_branch


def _extract_shas_from_text(text, shas, seen, branches_found):
    """In-memory scan of text strictly for commit SHA patterns (never stores raw text)."""
    if not isinstance(text, str) or not text or len(shas) >= MAX_CANDIDATE_SHAS:
        return
    # Scan bounded slice so huge tool outputs cannot stall regex matching
    buf = text if len(text) <= 200000 else (text[:100000] + "\n" + text[-100000:])
    if "\x1b" in buf:
        buf = _ANSI_CSI.sub("", buf)
    for m in RX_GIT_COMMIT_OUT.finditer(buf):
        br_raw, sha = m.group(1), m.group(2)
        if SHA_RE.match(sha) and not ALL_ZERO_RE.match(sha):
            if sha not in seen:
                seen.add(sha)
                shas.append(sha)
            br = br_raw.split()[0] if " (root-commit)" in br_raw else ("" if br_raw == "detached HEAD" else br_raw)
            br = _sanitize_branch(br)
            if br:
                branches_found.append(br)
            if len(shas) >= MAX_CANDIDATE_SHAS:
                return
    for m in RX_COMMIT_WORD.finditer(buf):
        sha = m.group(1)
        if SHA_RE.match(sha) and not ALL_ZERO_RE.match(sha) and sha not in seen:
            seen.add(sha)
            shas.append(sha)
            if len(shas) >= MAX_CANDIDATE_SHAS:
                return


def _block_text(content):
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                parts.append(b["text"])
    return "\n".join(parts)


def _real_claude_user_text(o):
    if o.get("type") != "user" or o.get("isSidechain") or o.get("isMeta"):
        return ""
    m = o.get("message")
    t = _block_text(m.get("content")) if isinstance(m, dict) else ""
    t = SYS_REMINDER.sub("", t).strip()
    if not t or t.startswith(WRAPPER_START):
        return ""
    return t


def parse_claude_session(path, pdir, sid, st):
    """Stream one Claude Code JSONL transcript in memory; extract metadata and candidate commit SHAs."""
    prompt = ""
    title = ""
    cwd = ""
    branch = ""
    first_ts = None
    last_ts = None
    shas = []
    seen_shas = set()
    commit_branches = []
    has_image = False

    def _process_claude_line(raw, prematched=False):
        nonlocal prompt, title, cwd, branch, first_ts, last_ts, has_image
        if not raw.strip():
            return
        if len(raw) > HUGE_LINE:
            # Bounded regex fallback for timestamps/images on huge lines; never parse huge JSON in memory
            head = raw[:32768]
            mt = re.search(rb'"timestamp"\s*:\s*"([^"]+)"', head[:8192])
            if mt:
                ts = _parse_ts(mt.group(1).decode("ascii", "replace"))
                if ts is not None:
                    first_ts = ts if first_ts is None or ts < first_ts else first_ts
                    last_ts = ts if last_ts is None or ts > last_ts else last_ts
            if (not has_image and b'"type":"user"' in head[:4096]
                    and b'"isSidechain":true' not in head[:4096]
                    and b'"isMeta":true' not in head[:4096]
                    and b'"type":"image"' in head):
                has_image = True
            return
        head_s = raw[:512]
        tail_s = raw[-512:] if len(raw) > 512 else b""
        keep_type = (
            b'"type":"user"' in head_s
            or b'"type":"assistant"' in head_s
            or b'"type":"ai-title"' in head_s
            or b'"type": "user"' in head_s
            or b'"type": "assistant"' in head_s
            or b'"type": "ai-title"' in head_s
            or (tail_s and (
                b'"type":"user"' in tail_s
                or b'"type":"assistant"' in tail_s
                or b'"type":"ai-title"' in tail_s
                or b'"type": "user"' in tail_s
                or b'"type": "assistant"' in tail_s
                or b'"type": "ai-title"' in tail_s
            ))
        )
        if not keep_type:
            if first_ts is None:
                ts = _fast_ts_from_raw(raw, _BYTES_CLAUDE_TS_RE)
                if ts is not None:
                    first_ts = ts
                    last_ts = ts if last_ts is None or ts > last_ts else last_ts
            return
        if (
            not prematched
            and prompt
            and cwd
            and (has_image or b'"image"' not in raw)
            and (len(shas) >= MAX_CANDIDATE_SHAS or not _has_sha_hint_bytes(raw))
        ):
            if first_ts is None:
                ts = _fast_ts_from_raw(raw, _BYTES_CLAUDE_TS_RE)
                if ts is not None:
                    first_ts = ts
                    last_ts = ts if last_ts is None or ts > last_ts else last_ts
            return
        try:
            o = json.loads(raw)
        except ValueError:
            return
        if not isinstance(o, dict):
            return
        ts = _parse_ts(o.get("timestamp"))
        if ts is not None:
            first_ts = ts if first_ts is None or ts < first_ts else first_ts
            last_ts = ts if last_ts is None or ts > last_ts else last_ts
        c_val = o.get("cwd")
        if isinstance(c_val, str) and c_val.strip():
            cwd = c_val.strip()
        b_val = o.get("gitBranch")
        if isinstance(b_val, str) and b_val.strip():
            branch = b_val.strip()
        typ = o.get("type")
        if typ == "ai-title" and not title and isinstance(o.get("aiTitle"), str):
            title = o["aiTitle"].strip()
            return
        if o.get("isSidechain"):
            return
        m = o.get("message")
        if not isinstance(m, dict):
            return
        content = m.get("content")
        if typ == "user":
            if not prompt:
                prompt = _real_claude_user_text(o)
            if not has_image and not o.get("isMeta") and isinstance(content, list):
                if any(isinstance(blk, dict) and blk.get("type") == "image" for blk in content):
                    has_image = True
            # Scan tool_result blocks strictly for commit SHAs
            if isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict) or blk.get("type") != "tool_result":
                        continue
                    tc = blk.get("content")
                    if isinstance(tc, str):
                        _extract_shas_from_text(tc, shas, seen_shas, commit_branches)
                    elif isinstance(tc, list):
                        for sub in tc:
                            if isinstance(sub, dict) and isinstance(sub.get("text"), str):
                                _extract_shas_from_text(sub["text"], shas, seen_shas, commit_branches)
        elif typ == "assistant":
            if isinstance(content, str):
                _extract_shas_from_text(content, shas, seen_shas, commit_branches)
            elif isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                        _extract_shas_from_text(blk["text"], shas, seen_shas, commit_branches)

    use_fast_chunks = st.st_size > _FAST_CHUNK_THRESHOLD
    with open(path, "rb") as fh:
        while True:
            if use_fast_chunks and prompt and cwd and first_ts is not None:
                break
            raw = fh.readline(HUGE_LINE + 1)
            if not raw:
                break
            if len(raw) > HUGE_LINE and not raw.endswith(b"\n"):
                while True:
                    rest = fh.readline(1 << 20)
                    if not rest or rest.endswith(b"\n"):
                        break
            _process_claude_line(raw)

        if use_fast_chunks and prompt and cwd and first_ts is not None:
            while True:
                need_shas = len(shas) < MAX_CANDIDATE_SHAS
                if not need_shas and has_image:
                    break
                chunk = _read_aligned_chunk(fh)
                if not chunk:
                    break
                extra = (b'"type":"image"', b'"type": "image"') if not has_image else ()
                spans = set()
                _collect_sha_line_spans(chunk, spans, need_shas, extra_tokens=extra)
                for ls, le in sorted(spans):
                    _process_claude_line(chunk[ls:le], prematched=True)
                    if len(shas) >= MAX_CANDIDATE_SHAS and has_image:
                        break

        tail_ts, tail_br = _scan_tail_ts_branch(fh, st.st_size, _BYTES_CLAUDE_TS_RE, _BYTES_CLAUDE_BRANCH_RE)
        if tail_ts is not None:
            first_ts = tail_ts if first_ts is None or tail_ts < first_ts else first_ts
            last_ts = tail_ts if last_ts is None or tail_ts > last_ts else last_ts
        if tail_br and not branch:
            branch = tail_br

    started_ts = first_ts if first_ts is not None else st.st_mtime
    updated_ts = last_ts if last_ts is not None else st.st_mtime
    raw_problem = prompt or title or "(no prompt text)"
    raw_problem = re.sub(r"\s+", " ", raw_problem).strip()
    return {
        "id": "claude:%s:%s" % (pdir, sid),
        "source": "claude",
        "sid": sid,
        "pdir": pdir,
        "rawProblem": raw_problem,
        "hasImage": has_image,
        "cwd": cwd,
        "toolPaths": [],
        "branch": _sanitize_branch(branch or (commit_branches[-1] if commit_branches else "")),
        "startedTs": started_ts,
        "updatedTs": updated_ts,
        "candidateShas": shas,
    }


def _read_agy_history(agy_root):
    """Read antigravity-cli/history.jsonl only (never SQLite DBs)."""
    hp = os.path.join(agy_root, "antigravity-cli", "history.jsonl")
    by_cid = {}
    try:
        with open(hp, "rb") as fh:
            for raw in fh:
                try:
                    o = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(o, dict):
                    continue
                cid = o.get("conversationId")
                if not isinstance(cid, str) or not cid:
                    continue
                by_cid.setdefault(cid, []).append({
                    "ts": _parse_ts(o.get("timestamp")),
                    "display": o.get("display") if isinstance(o.get("display"), str) else "",
                    "workspace": o.get("workspace") if isinstance(o.get("workspace"), str) else "",
                })
    except OSError:
        return {}
    for rows in by_cid.values():
        rows.sort(key=lambda r: r["ts"] or 0.0)
    return by_cid


def parse_agy_session(path, source, cid, st, hist_rows=()):
    """Stream one Antigravity transcript JSONL in memory; never touches DB files."""
    prompt = ""
    first_ts = None
    last_ts = None
    shas = []
    seen_shas = set()
    commit_branches = []
    tool_paths = []
    has_image = False

    def _process_agy_line(raw, prematched=False):
        nonlocal prompt, first_ts, last_ts, has_image
        if not raw.strip():
            return
        if len(raw) > HUGE_LINE:
            head = raw[:32768]
            mt = re.search(rb'"created_at"\s*:\s*"([^"]+)"', head[:8192])
            if mt:
                ts = _parse_ts(mt.group(1).decode("ascii", "replace"))
                if ts is not None:
                    first_ts = ts if first_ts is None or ts < first_ts else first_ts
                    last_ts = ts if last_ts is None or ts > last_ts else last_ts
            if (not has_image and b'"USER_INPUT"' in head[:4096]
                    and any(tok in head for tok in (b'"image"', b'"image/', b'"inline_data"', b'"mime_type":"image'))):
                has_image = True
            return
        head_s = raw[:256]
        tail_s = raw[-256:] if len(raw) > 256 else b""
        if (
            b'"CONVERSATION_HISTORY"' in head_s
            or b'"KNOWLEDGE_ARTIFACTS"' in head_s
            or b'"EPHEMERAL_MESSAGE"' in head_s
            or (tail_s and (
                b'"CONVERSATION_HISTORY"' in tail_s
                or b'"KNOWLEDGE_ARTIFACTS"' in tail_s
                or b'"EPHEMERAL_MESSAGE"' in tail_s
            ))
        ):
            if first_ts is None:
                ts = _fast_ts_from_raw(raw, _BYTES_AGY_TS_RE)
                if ts is not None:
                    first_ts = ts
                    last_ts = ts if last_ts is None or ts > last_ts else last_ts
            return
        if not prematched:
            is_user_inp = b'"USER_INPUT"' in head_s or (tail_s and b'"USER_INPUT"' in tail_s)
            if is_user_inp:
                if prompt and (
                    has_image
                    or not (b'"image' in raw or b'"media"' in raw or b'"attachments"' in raw or b'"inline_data"' in raw)
                ):
                    if first_ts is None:
                        ts = _fast_ts_from_raw(raw, _BYTES_AGY_TS_RE)
                        if ts is not None:
                            first_ts = ts
                            last_ts = ts if last_ts is None or ts > last_ts else last_ts
                    return
            else:
                is_planner = b'"PLANNER_RESPONSE"' in head_s or (tail_s and b'"PLANNER_RESPONSE"' in tail_s)
                need_tool_paths = is_planner and len(tool_paths) < 40 and b'"tool_calls"' in raw
                need_shas = len(shas) < MAX_CANDIDATE_SHAS and _has_sha_hint_bytes(raw)
                if not need_tool_paths and not need_shas:
                    if first_ts is None:
                        ts = _fast_ts_from_raw(raw, _BYTES_AGY_TS_RE)
                        if ts is not None:
                            first_ts = ts
                            last_ts = ts if last_ts is None or ts > last_ts else last_ts
                    return
        try:
            o = json.loads(raw)
        except ValueError:
            return
        if not isinstance(o, dict):
            return
        ts = _parse_ts(o.get("created_at", o.get("timestamp")))
        if ts is not None:
            first_ts = ts if first_ts is None or ts < first_ts else first_ts
            last_ts = ts if last_ts is None or ts > last_ts else last_ts
        typ = o.get("type")
        if typ == "USER_INPUT":
            c_val = o.get("content")
            if not prompt and isinstance(c_val, str):
                cleaned = agy_sessions.clean_user_text(c_val)
                if cleaned and cleaned != "(no prompt text)":
                    prompt = cleaned
            if not has_image:
                if o.get("images") or o.get("media") or o.get("attachments"):
                    has_image = True
                elif isinstance(c_val, list) and any(
                    isinstance(blk, dict) and blk.get("type") in ("image", "inline_data") for blk in c_val
                ):
                    has_image = True
            return
        if typ in ("CONVERSATION_HISTORY", "KNOWLEDGE_ARTIFACTS", "EPHEMERAL_MESSAGE"):
            return
        if typ == "PLANNER_RESPONSE":
            c = o.get("content")
            if isinstance(c, str):
                _extract_shas_from_text(c, shas, seen_shas, commit_branches)
            tcs = o.get("tool_calls")
            if isinstance(tcs, list):
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    args = tc.get("args")
                    if not isinstance(args, dict):
                        continue
                    for k in PATH_ARG_KEYS:
                        val = agy_insights._plain(args.get(k))
                        if val and ("/" in val or "\\" in val) and len(tool_paths) < 40:
                            tool_paths.append(val)
            return
        # Tool result / GENERIC step: scan in memory strictly for commit SHAs, never retain raw content
        c = o.get("content")
        if isinstance(c, str):
            _extract_shas_from_text(c, shas, seen_shas, commit_branches)
        elif isinstance(c, dict):
            for v in c.values():
                if isinstance(v, str):
                    _extract_shas_from_text(v, shas, seen_shas, commit_branches)

    use_fast_chunks = st.st_size > _FAST_CHUNK_THRESHOLD
    with open(path, "rb") as fh:
        while True:
            if use_fast_chunks and prompt and first_ts is not None:
                break
            raw = fh.readline(HUGE_LINE + 1)
            if not raw:
                break
            if len(raw) > HUGE_LINE and not raw.endswith(b"\n"):
                while True:
                    rest = fh.readline(1 << 20)
                    if not rest or rest.endswith(b"\n"):
                        break
            _process_agy_line(raw)

        if use_fast_chunks and prompt and first_ts is not None:
            while True:
                need_shas = len(shas) < MAX_CANDIDATE_SHAS
                need_tp = len(tool_paths) < 40
                if not need_shas and not need_tp and has_image:
                    break
                chunk = _read_aligned_chunk(fh)
                if not chunk:
                    break
                extra = []
                if need_tp:
                    extra.append(b'"tool_calls"')
                if not has_image:
                    extra.extend((b'"USER_INPUT"',))
                spans = set()
                _collect_sha_line_spans(chunk, spans, need_shas, extra_tokens=extra)
                for ls, le in sorted(spans):
                    _process_agy_line(chunk[ls:le], prematched=True)
                    if len(shas) >= MAX_CANDIDATE_SHAS and len(tool_paths) >= 40 and has_image:
                        break

        tail_ts, _ = _scan_tail_ts_branch(fh, st.st_size, _BYTES_AGY_TS_RE)
        if tail_ts is not None:
            first_ts = tail_ts if first_ts is None or tail_ts < first_ts else first_ts
            last_ts = tail_ts if last_ts is None or tail_ts > last_ts else last_ts

    ws = next((r["workspace"] for r in hist_rows if r["workspace"]), "")
    hist_prompt = next((r["display"] for r in hist_rows if r["display"].strip()), "")
    if hist_prompt:
        cleaned = agy_sessions.clean_user_text(hist_prompt)
        if cleaned and cleaned != "(no prompt text)":
            prompt = cleaned
    hist_ts = [r["ts"] for r in hist_rows if r["ts"] is not None]
    if first_ts is None and hist_ts:
        first_ts = min(hist_ts)
    if last_ts is None and hist_ts:
        last_ts = max(hist_ts)
    started_ts = first_ts if first_ts is not None else st.st_mtime
    updated_ts = last_ts if last_ts is not None else st.st_mtime
    raw_problem = re.sub(r"\s+", " ", prompt or "(no prompt text)").strip()
    return {
        "id": "%s:%s" % (source, cid),
        "source": source,
        "sid": cid,
        "pdir": "",
        "rawProblem": raw_problem,
        "hasImage": has_image,
        "cwd": ws,
        "toolPaths": tool_paths,
        "branch": _sanitize_branch(commit_branches[-1] if commit_branches else ""),
        "startedTs": started_ts,
        "updatedTs": updated_ts,
        "candidateShas": shas,
    }


class _RepoGitInspector:
    """Per-scan read-only git cache for one configured repository."""

    def __init__(self, repo_path, repo_name, outcomes_cfg, safe_fn=None, scan_cutoff=None):
        self.repo_path = repo_path
        self.repo_name = repo_name
        self.safe_fn = safe_fn
        self.scan_cutoff = scan_cutoff
        self._is_git = None
        self._refs_loaded = False
        self._recent_loaded = False
        self._recent_commits = []    # [(full_sha, commit_ts, subject)] newest first
        self._recent_capped = False
        self._recent_min_ts = None
        self._short_index = {}       # 7-char short sha -> full_sha (or None on collision)
        self._commit_ts = {}         # full_sha -> float commit_ts
        self._commit_decorations = {}  # full_sha -> [branch, ...] parsed from %D
        self._ancestry_loaded = False
        self._prod_sha_sets = {}     # ref -> set(full_sha)
        self._dev_sha_sets = {}      # ref -> set(full_sha)
        self._ancestry_cutoff = None
        self._ancestry_capped = False
        self._branch_contains_calls = 0
        self.prod_refs = []
        self.dev_refs = []
        self._ref_tips = {}          # short_ref -> full_sha
        self._commit_info = {}       # sha -> (full_sha, subject) or None
        self._commit_resolution = {} # full_sha -> (resolution, branches, matched_ref)
        self._status_cache = {}      # worktree_path -> int (dirty file count)

        rb = outcomes_cfg.get("repoBranches") or {}
        override = rb.get(repo_name)
        if override is None:
            low = repo_name.lower()
            for k, v in rb.items():
                if k.lower() == low:
                    override = v
                    break
        override = override if isinstance(override, dict) else {}
        default_prod = outcomes_cfg["prodBranches"] if isinstance(outcomes_cfg.get("prodBranches"), list) else config.OUTCOMES_DEFAULT_PROD
        default_dev = outcomes_cfg["devBranches"] if isinstance(outcomes_cfg.get("devBranches"), list) else config.OUTCOMES_DEFAULT_DEV
        self._prod_candidates = [override["prod"]] if override.get("prod") else list(default_prod)
        self._dev_candidates = [override["dev"]] if override.get("dev") else list(default_dev)

    def is_git_repo(self):
        if self._is_git is None:
            if not self.repo_path or not os.path.isdir(self.repo_path):
                self._is_git = False
            elif os.path.exists(os.path.join(self.repo_path, ".git")):
                self._is_git = True
            else:
                rc, _ = _run_git(self.repo_path, ["rev-parse", "--git-dir"])
                self._is_git = rc == 0
        return self._is_git

    def _ensure_refs(self):
        if self._refs_loaded:
            return
        self._refs_loaded = True
        if not self.is_git_repo():
            return
        # Query ONLY exact candidate ref paths instead of enumerating thousands of remote branches/tags.
        patterns = []
        seen_pat = set()
        for ref in self._prod_candidates + self._dev_candidates:
            if not config.is_valid_branch(ref):
                continue
            cands = (ref,) if ref.startswith("refs/") else (
                "refs/heads/" + ref,
                "refs/remotes/" + ref,
                "refs/tags/" + ref,
            )
            for pat in cands:
                if pat not in seen_pat:
                    seen_pat.add(pat)
                    patterns.append(pat)
        known = {}
        rc = -1
        if patterns:
            rc, out = _run_git(
                self.repo_path,
                ["for-each-ref", "--format=%(refname:short)%09%(*objectname)%09%(objectname)"] + patterns,
            )
            if rc == 0 and out:
                for ln in out.splitlines():
                    parts = ln.split("\t")
                    s = parts[0].strip() if parts else ""
                    peeled = parts[1].strip().lower() if len(parts) > 1 else ""
                    obj = parts[2].strip().lower() if len(parts) > 2 else ""
                    tip = peeled if FULL_SHA_RE.match(peeled) else (obj if FULL_SHA_RE.match(obj) else "")
                    if s and s not in known:
                        known[s] = tip
        for cand_list, dest in ((self._prod_candidates, self.prod_refs), (self._dev_candidates, self.dev_refs)):
            for ref in cand_list:
                if not config.is_valid_branch(ref) or ref in dest:
                    continue
                if ref in known:
                    dest.append(ref)
                    if known[ref]:
                        self._ref_tips[ref] = known[ref]
                elif rc != 0:
                    rc2, out2 = _run_git(self.repo_path, ["rev-parse", "--verify", "--quiet", ref + "^{commit}"])
                    tip = out2.strip().lower()
                    if rc2 == 0 and FULL_SHA_RE.match(tip):
                        dest.append(ref)
                        self._ref_tips[ref] = tip

    @staticmethod
    def _parse_decorations(raw):
        """Parse git log %D ref decorations into clean branch names."""
        if not raw:
            return []
        branches = []
        for token in raw.split(","):
            s = token.strip()
            if not s or s.startswith("tag:"):
                continue
            if "->" in s:
                s = s.split("->", 1)[1].strip()
            if not s or s == "HEAD" or s.endswith("/HEAD"):
                continue
            if s.startswith("refs/heads/"):
                s = s[len("refs/heads/"):]
            elif s.startswith("refs/remotes/"):
                s = s[len("refs/remotes/"):]
            elif s.startswith("remotes/"):
                s = s[len("remotes/"):]
            s = _sanitize_branch(s)
            if s and s not in branches:
                branches.append(s)
            if len(branches) >= MAX_BRANCHES_PER_COMMIT:
                break
        return branches

    def _ensure_ancestry_sets(self):
        """Batch-load recent commit SHA sets for prod/dev refs in O(unique tips) git calls instead of O(commits)."""
        if self._ancestry_loaded:
            return
        self._ancestry_loaded = True
        self._ensure_refs()
        if not self.is_git_repo():
            return
        cap = 4000
        # Buffer 30 days before scan_cutoff so commits slightly older than the window still hit O(1) sets.
        cutoff = (self.scan_cutoff - 30 * 86400) if self.scan_cutoff is not None else None
        self._ancestry_cutoff = cutoff
        by_tip = {}  # tip_sha -> set(full_sha)
        for ref_list, dest in ((self.prod_refs, self._prod_sha_sets), (self.dev_refs, self._dev_sha_sets)):
            for ref in ref_list:
                tip = self._ref_tips.get(ref)
                if tip and tip in by_tip:
                    dest[ref] = by_tip[tip]
                    continue
                args = ["rev-list", "-n", str(cap)]
                if cutoff is not None:
                    args.append("--after=" + _git_iso(cutoff))
                args.append(ref)
                rc, out = _run_git(self.repo_path, args)
                if rc != 0:
                    self._ancestry_capped = True
                    continue
                shas = set()
                for ln in out.splitlines():
                    h = ln.strip().lower()
                    if FULL_SHA_RE.match(h):
                        shas.add(h)
                dest[ref] = shas
                if tip:
                    by_tip[tip] = shas
                if len(shas) >= cap:
                    self._ancestry_capped = True

    def _ensure_recent_commits(self):
        if self._recent_loaded:
            return
        self._recent_loaded = True
        if not self.is_git_repo() or self.scan_cutoff is None:
            return
        cap = 3000
        self._ensure_refs()
        # Use HEAD + prod/dev refs + local branches instead of --all so repos with 1,000+ stale
        # remote branches don't stall git log for 10+ seconds.
        rev_args = ["HEAD"] + [r for r in (self.prod_refs + self.dev_refs) if r]
        rc, out = _run_git(
            self.repo_path,
            [
                "log",
                "--branches",
                *rev_args,
                "--after=" + _git_iso(self.scan_cutoff - 86400),
                "-n",
                str(cap),
                "--format=%H%x1f%ct%x1f%D%x1f%s",
            ],
        )
        if rc != 0 or not out:
            return
        rows = []
        min_ts = None
        for line in out.splitlines():
            if not line.strip():
                continue
            parts = line.split("\x1f", 3)
            if len(parts) < 2:
                continue
            full = parts[0].strip().lower()
            if not FULL_SHA_RE.match(full):
                continue
            try:
                cts = float(parts[1].strip())
            except ValueError:
                continue
            if min_ts is None or cts < min_ts:
                min_ts = cts
            raw_dec = parts[2] if len(parts) >= 4 else ""
            raw_subj = parts[3] if len(parts) >= 4 else (parts[2] if len(parts) == 3 else "")
            subject = _safe_text(re.sub(r"\s+", " ", raw_subj.strip()), SUBJECT_CLIP, self.safe_fn)
            self._commit_info[full] = (full, subject)
            self._commit_ts[full] = cts
            decs = self._parse_decorations(raw_dec)
            if decs:
                self._commit_decorations[full] = decs
            short7 = full[:7]
            if short7 not in self._short_index:
                self._short_index[short7] = full
            elif self._short_index[short7] != full:
                self._short_index[short7] = None
            rows.append((full, cts, subject))
        self._recent_commits = rows
        self._recent_capped = len(rows) >= cap
        self._recent_min_ts = min_ts

    def verify_commits(self, shas):
        """Batch-verify candidate SHAs in 1 cat-file --batch-check + 1 git show call (also populates _commit_ts)."""
        if not shas or not self.is_git_repo():
            return
        self._ensure_recent_commits()
        unknown = []
        seen_unk = set()
        for raw in shas:
            if not isinstance(raw, str):
                continue
            low = raw.lower()
            if not SHA_RE.match(low) or low in self._commit_info or low in seen_unk:
                continue
            if len(low) >= 7:
                hit_full = self._short_index.get(low[:7])
                if hit_full and hit_full.startswith(low) and hit_full in self._commit_info:
                    self._commit_info[low] = self._commit_info[hit_full]
                    continue
            seen_unk.add(low)
            unknown.append(low)
        if not unknown:
            return

        # Batch resolve all unknown SHAs in ONE git cat-file --batch-check call
        resolved_map = {}  # low -> full
        need_meta = []
        need_meta_seen = set()
        stdin_text = "\n".join(s + "^{commit}" for s in unknown) + "\n"
        rc, out = _run_git_stdin(
            self.repo_path,
            ["cat-file", "--batch-check=%(objecttype) %(objectname)"],
            stdin_text,
        )
        lines = out.splitlines() if rc == 0 else []
        if rc == 0 and len(lines) == len(unknown):
            for low, ln in zip(unknown, lines):
                parts = ln.strip().split()
                if len(parts) >= 2 and parts[0] == "commit" and FULL_SHA_RE.match(parts[1].lower()):
                    full = parts[1].lower()
                    resolved_map[low] = full
                    if full in self._commit_info and self._commit_info[full] is not None:
                        self._commit_info[low] = self._commit_info[full]
                    elif full not in need_meta_seen:
                        need_meta_seen.add(full)
                        need_meta.append(full)
                else:
                    self._commit_info[low] = None
        else:
            # Fallback to single-SHA verification if cat-file output shape mismatches
            for low in unknown:
                self.verify_commit(low)
            return

        # Fetch commit timestamp + subject for all newly discovered commits in batched git show calls
        for idx in range(0, len(need_meta), 64):
            chunk = need_meta[idx : idx + 64]
            rc2, out2 = _run_git(
                self.repo_path,
                ["show", "-s", "--format=%H%x1f%ct%x1f%D%x1f%s", *chunk],
            )
            if rc2 != 0 or not out2:
                continue
            for line in out2.splitlines():
                if not line.strip():
                    continue
                parts = line.split("\x1f", 3)
                if len(parts) < 2:
                    continue
                full = parts[0].strip().lower()
                if not FULL_SHA_RE.match(full):
                    continue
                try:
                    cts = float(parts[1].strip())
                    self._commit_ts[full] = cts
                except ValueError:
                    pass
                raw_dec = parts[2] if len(parts) >= 4 else ""
                raw_subj = parts[3] if len(parts) >= 4 else (parts[2] if len(parts) == 3 else "")
                subject = _safe_text(re.sub(r"\s+", " ", raw_subj.strip()), SUBJECT_CLIP, self.safe_fn)
                decs = self._parse_decorations(raw_dec)
                if decs and full not in self._commit_decorations:
                    self._commit_decorations[full] = decs
                self._commit_info[full] = (full, subject)

        for low, full in resolved_map.items():
            if low not in self._commit_info:
                self._commit_info[low] = self._commit_info.get(full) or (full, "")

    def verify_commit(self, sha):
        """Verify candidate SHA exists as a commit in this repo; returns (full_sha, subject) or None."""
        if not isinstance(sha, str) or not SHA_RE.match(sha) or not self.is_git_repo():
            return None
        low = sha.lower()
        if low in self._commit_info:
            return self._commit_info[low]
        self._ensure_recent_commits()
        if low in self._commit_info:
            return self._commit_info[low]
        if len(low) >= 7:
            hit_full = self._short_index.get(low[:7])
            if hit_full and hit_full.startswith(low) and hit_full in self._commit_info:
                info = self._commit_info[hit_full]
                self._commit_info[low] = info
                return info
        rc, out = _run_git(self.repo_path, ["rev-parse", "--verify", "--quiet", sha + "^{commit}"])
        full = out.strip().lower()
        if rc != 0 or not FULL_SHA_RE.match(full):
            self._commit_info[low] = None
            return None
        if full in self._commit_info and self._commit_info[full] is not None:
            self._commit_info[low] = self._commit_info[full]
            return self._commit_info[low]
        rc2, meta = _run_git(self.repo_path, ["show", "-s", "--format=%ct%x1f%s", full])
        subject = ""
        if rc2 == 0 and meta:
            ct_s, _, raw_subj = meta.strip().partition("\x1f")
            try:
                self._commit_ts[full] = float(ct_s.strip())
            except ValueError:
                pass
            subject = _safe_text(re.sub(r"\s+", " ", raw_subj.strip()), SUBJECT_CLIP, self.safe_fn)
        info = (full, subject)
        self._commit_info[low] = info
        self._commit_info[full] = info
        return info

    def log_window(self, started_ts, updated_ts):
        """Return [(full_sha, subject)] committed in [min-60s, max+300s], capped to MAX_COMMITS_PER_SESSION."""
        if not self.is_git_repo():
            return []
        lo = min(started_ts, updated_ts) - WINDOW_BEFORE_SECS
        hi = max(started_ts, updated_ts) + WINDOW_AFTER_SECS
        self._ensure_recent_commits()
        in_recent_window = (
            self.scan_cutoff is not None
            and lo >= self.scan_cutoff - 86400
            and (not self._recent_capped or (self._recent_min_ts is not None and lo >= self._recent_min_ts))
        )
        if in_recent_window:
            out = []
            for full, cts, subj in self._recent_commits:
                if lo <= cts <= hi:
                    out.append((full, subj))
                    if len(out) >= MAX_COMMITS_PER_SESSION:
                        break
            return out
        self._ensure_refs()
        rev_args = ["HEAD"] + [r for r in (self.prod_refs + self.dev_refs) if r]
        rc, out = _run_git(
            self.repo_path,
            [
                "log",
                "--branches",
                *rev_args,
                "--after=" + _git_iso(lo),
                "--before=" + _git_iso(hi),
                "-n",
                str(MAX_COMMITS_PER_SESSION),
                "--format=%H%x1f%ct%x1f%s",
            ],
        )
        if rc != 0 or not out:
            return []
        rows = []
        for line in out.splitlines():
            if not line.strip():
                continue
            parts = line.split("\x1f", 2)
            full = parts[0].strip().lower()
            if not FULL_SHA_RE.match(full):
                continue
            if len(parts) >= 2:
                try:
                    self._commit_ts[full] = float(parts[1].strip())
                except ValueError:
                    pass
            raw_subj = parts[2] if len(parts) >= 3 else (parts[1] if len(parts) == 2 else "")
            subject = _safe_text(re.sub(r"\s+", " ", raw_subj.strip()), SUBJECT_CLIP, self.safe_fn)
            info = (full, subject)
            self._commit_info[full] = info
            rows.append(info)
        return rows

    @staticmethod
    def _parse_name_rev_branch(raw_line):
        s = (raw_line or "").strip()
        if not s or s == "undefined" or s.startswith("("):
            return ""
        s = _NAME_REV_SUFFIX_RE.sub("", s)
        if s.startswith("heads/"):
            s = s[len("heads/"):]
        elif s.startswith("remotes/"):
            s = s[len("remotes/"):]
        return _sanitize_branch(s)

    def batch_fill_unmerged_branches(self, full_shas):
        """Resolve local branch names for multiple unmerged SHAs in ONE `git name-rev` call (ignores remote bloat)."""
        todo = []
        seen = set()
        for sha in full_shas:
            if not FULL_SHA_RE.match(sha) or sha in seen:
                continue
            seen.add(sha)
            res = self._commit_resolution.get(sha)
            if res is not None and (res[0] != "unmerged" or res[1]):
                continue
            if self._commit_decorations.get(sha):
                continue
            todo.append(sha)
        if not todo or not self.is_git_repo():
            return
        for idx in range(0, len(todo), 64):
            chunk = todo[idx : idx + 64]
            rc, out = _run_git(
                self.repo_path,
                ["name-rev", "--refs=refs/heads/*", "--name-only", *chunk],
            )
            if rc != 0 or not out:
                continue
            lines = out.splitlines()
            if len(lines) != len(chunk):
                continue
            for sha, ln in zip(chunk, lines):
                br = self._parse_name_rev_branch(ln)
                if br:
                    self._commit_decorations[sha] = [br]
                    cur = self._commit_resolution.get(sha)
                    if cur is not None and cur[0] == "unmerged" and not cur[1]:
                        self._commit_resolution[sha] = ("unmerged", [br], br)

    def resolve_commit(self, full_sha, skip_branch_lookup=False):
        """Return (resolution, branches, matched_ref) for a verified 40-char commit SHA."""
        if full_sha in self._commit_resolution:
            return self._commit_resolution[full_sha]
        self._ensure_ancestry_sets()
        for ref in self.prod_refs:
            shas = self._prod_sha_sets.get(ref)
            if shas is not None and full_sha in shas:
                res = ("in_prod", [ref], ref)
                self._commit_resolution[full_sha] = res
                return res
        for ref in self.dev_refs:
            shas = self._dev_sha_sets.get(ref)
            if shas is not None and full_sha in shas:
                res = ("in_dev", [ref], ref)
                self._commit_resolution[full_sha] = res
                return res

        # If commit timestamp is strictly inside our uncapped batch ancestry window,
        # absence from _prod_sha_sets/_dev_sha_sets proves it is unmerged without spawning git.
        cts = self._commit_ts.get(full_sha)
        covered_by_batch = (
            not self._ancestry_capped
            and self._ancestry_cutoff is not None
            and cts is not None
            and cts >= (self._ancestry_cutoff + 86400)
        )
        if not covered_by_batch:
            checked_tips = set()
            for ref in self.prod_refs:
                tip = self._ref_tips.get(ref)
                if tip and tip in checked_tips:
                    continue
                if tip:
                    checked_tips.add(tip)
                rc, _ = _run_git(self.repo_path, ["merge-base", "--is-ancestor", full_sha, ref])
                if rc == 0:
                    res = ("in_prod", [ref], ref)
                    self._commit_resolution[full_sha] = res
                    return res
            for ref in self.dev_refs:
                tip = self._ref_tips.get(ref)
                if tip and tip in checked_tips:
                    continue
                if tip:
                    checked_tips.add(tip)
                rc, _ = _run_git(self.repo_path, ["merge-base", "--is-ancestor", full_sha, ref])
                if rc == 0:
                    res = ("in_dev", [ref], ref)
                    self._commit_resolution[full_sha] = res
                    return res

        branches = list(self._commit_decorations.get(full_sha) or [])
        if not branches and not skip_branch_lookup and self._branch_contains_calls < 12:
            self._branch_contains_calls += 1
            rc, out = _run_git(self.repo_path, ["name-rev", "--refs=refs/heads/*", "--name-only", full_sha])
            if rc == 0 and out:
                br = self._parse_name_rev_branch(out.splitlines()[0])
                if br:
                    branches.append(br)
        res = ("unmerged", branches, branches[0] if branches else "")
        self._commit_resolution[full_sha] = res
        return res

    def dirty_count(self, worktree_path=None):
        """Cached `git status --porcelain` dirty line count for the matched repo/worktree."""
        target = worktree_path if (worktree_path and os.path.isdir(worktree_path)) else self.repo_path
        if target in self._status_cache:
            return self._status_cache[target]
        if not target or not os.path.isdir(target):
            self._status_cache[target] = 0
            return 0
        rc, out = _run_git(target, ["status", "--porcelain"])
        count = sum(1 for ln in out.splitlines() if ln.strip()) if rc == 0 else 0
        self._status_cache[target] = count
        return count


def _aggregate_commits_resolution(commits, matched_refs):
    """Conservative session-level resolution from commit resolutions.

    If ANY commit is unmerged -> 'unmerged' (never hides forgotten commits behind 'done').
    Else if ANY commit is in_dev -> 'in_dev'.
    Else -> 'in_prod'.
    """
    unmerged = [c for c in commits if c["resolution"] == "unmerged"]
    in_dev = [c for c in commits if c["resolution"] == "in_dev"]
    in_prod = [c for c in commits if c["resolution"] == "in_prod"]

    if unmerged:
        if in_dev or in_prod:
            parts = ["%d unmerged" % len(unmerged)]
            if in_dev:
                parts.append("%d in dev" % len(in_dev))
            if in_prod:
                parts.append("%d in prod" % len(in_prod))
            return "unmerged", "Partial merge: " + ", ".join(parts)
        first = unmerged[0]
        br = first["branches"][0] if first["branches"] else ""
        if len(unmerged) == 1:
            if br:
                return "unmerged", "Not merged on %s (%s)" % (br, first["sha"])
            return "unmerged", "Not merged (%s)" % first["sha"]
        if br:
            return "unmerged", "%d commits not merged on %s" % (len(unmerged), br)
        return "unmerged", "%d commits not merged" % len(unmerged)

    if in_dev:
        ref = matched_refs.get("in_dev") or "dev"
        if in_prod:
            return "in_dev", "In %s (%d in dev, %d in prod)" % (ref, len(in_dev), len(in_prod))
        if len(in_dev) == 1:
            return "in_dev", "In %s (%s)" % (ref, in_dev[0]["sha"])
        return "in_dev", "In %s (%d commits)" % (ref, len(in_dev))

    ref = matched_refs.get("in_prod") or "main"
    if len(in_prod) == 1:
        return "in_prod", "In %s (%s)" % (ref, in_prod[0]["sha"])
    return "in_prod", "In %s (%d commits)" % (ref, len(in_prod))


def _untracked_repo_name(sess):
    """Derive a safe basename only for an untracked session (never leaks a full path)."""
    if sess.get("cwd"):
        name = path_basename(sess["cwd"])
        if name:
            return name
    for tp in sess.get("toolPaths") or ():
        name = path_basename(tp)
        if name:
            return name
    pdir = sess.get("pdir") or ""
    if pdir:
        cand = agy_insights.claude_repo(pdir)
        if cand and cand != "other":
            return _sanitize_repo_name(cand)
        segs = [s for s in pdir.split("-") if s]
        if segs:
            return _sanitize_repo_name(segs[-1])
    return ""


def parse_extra_session(path, row, st=None):
    """Stream one extra AI tool transcript (Grok Build, Codex, Cursor, Gemini, Copilot) in memory."""
    source = str(row.get("source") or "cursor")
    sid = str(row.get("id") or "")
    pdir = str(row.get("projectDir") or row.get("project") or "")
    cwd = str(row.get("cwd") or "")
    branch = str(row.get("gitBranch") or "")
    prompt = str(row.get("firstPrompt") or row.get("title") or "")
    shas = []
    seen_shas = set()
    commit_branches = []
    tool_paths = []
    has_image = False

    started_ts = _parse_ts(row.get("startedAt")) or 0.0
    updated_ts = _parse_ts(row.get("lastActivity")) or 0.0
    if st is not None:
        if not updated_ts:
            updated_ts = st.st_mtime
        if not started_ts:
            started_ts = st.st_mtime
    if not started_ts:
        started_ts = updated_ts
    if not updated_ts:
        updated_ts = started_ts

    _PATH_KEYS = ("path", "file_path", "working_directory", "cwd", "AbsolutePath", "TargetFile", "FilePath")

    def _collect_paths(obj):
        if not isinstance(obj, dict) or len(tool_paths) >= 40:
            return
        for k in _PATH_KEYS:
            v = obj.get(k)
            if isinstance(v, str) and v.strip() and ("/" in v or "\\" in v):
                tool_paths.append(v.strip())
                if len(tool_paths) >= 40:
                    return

    def _scan_obj(o):
        nonlocal cwd, branch, has_image
        if not isinstance(o, dict):
            return
        if not cwd:
            for ck in ("cwd", "workspace"):
                cv = o.get(ck)
                if isinstance(cv, str) and cv.strip():
                    cwd = cv.strip()
                    break
            pl = o.get("payload")
            if not cwd and isinstance(pl, dict) and isinstance(pl.get("cwd"), str) and pl["cwd"].strip():
                cwd = pl["cwd"].strip()
        if not branch:
            gb = o.get("gitBranch") or (o.get("payload", {}).get("git", {}).get("branch") if isinstance(o.get("payload"), dict) and isinstance(o.get("payload", {}).get("git"), dict) else "")
            if isinstance(gb, str) and gb.strip():
                branch = gb.strip()
        # Extract text & tool inputs from common schemas (Grok/Cursor/Claude-like, Codex, Copilot)
        msg = o.get("message") if isinstance(o.get("message"), dict) else o
        content = msg.get("content")
        if isinstance(content, str):
            _extract_shas_from_text(content, shas, seen_shas, commit_branches)
        elif isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt in ("image", "image_url", "input_image"):
                    has_image = True
                if isinstance(b.get("text"), str):
                    _extract_shas_from_text(b["text"], shas, seen_shas, commit_branches)
                if bt in ("tool_use", "function_call") and isinstance(b.get("input"), dict):
                    _collect_paths(b["input"])
                if bt == "tool_result":
                    tc = b.get("content")
                    if isinstance(tc, str):
                        _extract_shas_from_text(tc, shas, seen_shas, commit_branches)
                    elif isinstance(tc, list):
                        for tb in tc:
                            if isinstance(tb, dict) and isinstance(tb.get("text"), str):
                                _extract_shas_from_text(tb["text"], shas, seen_shas, commit_branches)
        pl = o.get("payload")
        if isinstance(pl, dict):
            _collect_paths(pl)
            for tk in ("output", "text", "message", "arguments"):
                tv = pl.get(tk)
                if isinstance(tv, str):
                    _extract_shas_from_text(tv, shas, seen_shas, commit_branches)
                    if tk == "arguments" and len(tool_paths) < 40 and ("/" in tv or "\\" in tv):
                        try:
                            _collect_paths(json.loads(tv))
                        except ValueError:
                            pass
            pc = pl.get("content")
            if isinstance(pc, list):
                for b in pc:
                    if isinstance(b, dict) and isinstance(b.get("text"), str):
                        _extract_shas_from_text(b["text"], shas, seen_shas, commit_branches)

    if path and os.path.isfile(path) and st is not None and st.st_size > 0:
        try:
            if path.endswith(".json"):
                with open(path, "rb") as fh:
                    o = json.loads(fh.read(min(st.st_size, 512 * 1024)))
                if isinstance(o, dict) and isinstance(o.get("messages"), list):
                    for m in o["messages"][:200]:
                        _scan_obj(m)
            else:
                with open(path, "rb") as fh:
                    read_bytes = 0
                    # Scan head for cwd, toolPaths, and SHAs (up to 512 KB)
                    while read_bytes < 512 * 1024:
                        raw = fh.readline()
                        if not raw:
                            break
                        read_bytes += len(raw)
                        if len(raw) > 2 * 1024 * 1024:
                            continue
                        try:
                            o = json.loads(raw)
                        except ValueError:
                            continue
                        _scan_obj(o)
                    # Scan remainder in aligned chunks only for SHA hints / image markers
                    while len(shas) < MAX_CANDIDATE_SHAS or not has_image:
                        need_shas = len(shas) < MAX_CANDIDATE_SHAS
                        chunk = _read_aligned_chunk(fh)
                        if not chunk:
                            break
                        extra = (b'"type":"image"', b'"type": "image"') if not has_image else ()
                        spans = set()
                        _collect_sha_line_spans(chunk, spans, need_shas, extra_tokens=extra)
                        for ls, le in sorted(spans):
                            try:
                                o = json.loads(chunk[ls:le])
                            except ValueError:
                                continue
                            _scan_obj(o)
                            if len(shas) >= MAX_CANDIDATE_SHAS and has_image:
                                break
        except (OSError, ValueError):
            pass

    raw_problem = re.sub(r"\s+", " ", prompt or "(no prompt text)").strip()
    return {
        "id": "%s:%s" % (source, sid),
        "source": source,
        "sid": sid,
        "pdir": pdir,
        "rawProblem": raw_problem,
        "hasImage": has_image,
        "cwd": cwd,
        "toolPaths": tool_paths,
        "branch": _sanitize_branch(branch or (commit_branches[-1] if commit_branches else "")),
        "startedTs": started_ts,
        "updatedTs": updated_ts,
        "candidateShas": shas,
    }


class SessionOutcomes:
    """Read-only Session Outcomes Tracker with lightweight TTL caching and per-file parse cache."""

    def __init__(self, claude_root, agy_root, repos=(), outcomes_cfg=None, safe_text=None, ttl=DEFAULT_TTL, item_cap=ITEM_CAP, extra_sessions=None):
        self.claude_root = claude_root
        self.agy_root = agy_root
        self.extra_sessions = extra_sessions
        self.repos = list(repos or [])
        self.outcomes_cfg = outcomes_cfg if isinstance(outcomes_cfg, dict) else config.default_outcomes()
        self.safe_text = safe_text
        self.ttl = ttl
        self.item_cap = item_cap
        self._lock = threading.Lock()
        self._resp_cache = {}   # cache_key -> (ts, payload)
        self._parse_cache = {}  # path -> (size, mtime_ns, extra_key, parsed_dict)
        self._last_inspectors = None  # (ts, cutoff, cfg_key, {repo_id: _RepoGitInspector})

    def _get_cached_inspectors(self, cutoff, outcomes_cfg):
        """Return reusable {repo_id: _RepoGitInspector} from the most recent scan if still fresh and covers cutoff."""
        snap = self._last_inspectors
        if not snap:
            return {}
        ts, snap_cutoff, snap_cfg, by_rid = snap
        cfg_key = json.dumps(outcomes_cfg, sort_keys=True)
        if cfg_key != snap_cfg:
            return {}
        # A wider/older scan_cutoff (e.g. 30d) is a strict superset of a narrower window (e.g. 14d/7d).
        if float(snap_cutoff) > float(cutoff) + 300:
            return {}
        if (time.time() - ts) > max(float(self.ttl), 30.0):
            return {}
        return dict(by_rid)

    def _discover_claude(self, claude_root, cutoff):
        rows = []
        live = set()
        if not claude_root:
            return rows, live
        try:
            pdirs = os.listdir(claude_root)
        except OSError:
            return rows, live
        for pdir in pdirs:
            pp = os.path.join(claude_root, pdir)
            if not os.path.isdir(pp):
                continue
            try:
                names = [n for n in os.listdir(pp) if n.endswith(".jsonl") and UUID_RE.match(n[:-6])]
            except OSError:
                continue
            for n in names:
                path = os.path.join(pp, n)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if not st.st_size or st.st_mtime < cutoff - 86400:
                    continue
                live.add(path)
                hit = self._parse_cache.get(path)
                if hit and hit[0] == st.st_size and hit[1] == st.st_mtime_ns and hit[2] == pdir:
                    parsed = hit[3]
                else:
                    try:
                        parsed = parse_claude_session(path, pdir, n[:-6], st)
                    except OSError:
                        continue
                    self._parse_cache[path] = (st.st_size, st.st_mtime_ns, pdir, parsed)
                if parsed["updatedTs"] >= cutoff:
                    rows.append(parsed)
        return rows, live

    def _discover_agy(self, agy_root, cutoff):
        rows = []
        live = set()
        if not agy_root:
            return rows, live
        hist_by_cid = _read_agy_history(agy_root)
        for folder, source in agy_insights.SOURCES:
            brain = os.path.realpath(os.path.join(agy_root, folder, "brain"))
            try:
                cids = os.listdir(brain)
            except OSError:
                continue
            for cid in cids:
                if not agy_sessions.SID_RE.match(cid):
                    continue
                logs = os.path.join(brain, cid, ".system_generated", "logs")
                tpath = None
                for name in agy_sessions.TRANSCRIPTS:
                    cand = os.path.realpath(os.path.join(logs, name))
                    if not cand.startswith(brain + os.sep):
                        tpath = None
                        break
                    if os.path.isfile(cand):
                        tpath = cand
                        break
                if not tpath:
                    continue
                try:
                    st = os.stat(tpath)
                except OSError:
                    continue
                if not st.st_size or st.st_mtime < cutoff - 86400:
                    continue
                live.add(tpath)
                hrows = hist_by_cid.get(cid, ())
                hkey = (source, len(hrows), hrows[0]["workspace"] if hrows else "", hrows[0]["display"][:40] if hrows else "")
                hit = self._parse_cache.get(tpath)
                if hit and hit[0] == st.st_size and hit[1] == st.st_mtime_ns and hit[2] == hkey:
                    parsed = hit[3]
                else:
                    try:
                        parsed = parse_agy_session(tpath, source, cid, st, hist_rows=hrows)
                    except OSError:
                        continue
                    self._parse_cache[tpath] = (st.st_size, st.st_mtime_ns, hkey, parsed)
                if parsed["updatedTs"] >= cutoff:
                    rows.append(parsed)
        return rows, live

    def _discover_extra(self, extra_sess, cutoff):
        rows = []
        live = set()
        if extra_sess is None:
            return rows, live
        try:
            listed = extra_sess.list_rows()
        except Exception:  # noqa: BLE001
            return rows, live
        for r in listed:
            if not isinstance(r, dict):
                continue
            source = str(r.get("source") or "")
            sid = str(r.get("id") or "")
            if not source or not sid:
                continue
            upd = _parse_ts(r.get("lastActivity")) or 0.0
            if upd and upd < cutoff - 86400:
                continue
            tpath = None
            try:
                tpath = extra_sess.transcript_path(source, sid)
            except Exception:  # noqa: BLE001
                tpath = None
            st = None
            if tpath:
                try:
                    st = os.stat(tpath)
                except OSError:
                    st = None
            cache_key = ("extra", source, sid, tpath or "")
            if tpath and st is not None:
                live.add(cache_key)
                ekey = (source, str(r.get("title") or "")[:40], str(r.get("cwd") or "")[:80])
                hit = self._parse_cache.get(cache_key)
                if hit and hit[0] == st.st_size and hit[1] == st.st_mtime_ns and hit[2] == ekey:
                    parsed = hit[3]
                else:
                    parsed = parse_extra_session(tpath, r, st=st)
                    self._parse_cache[cache_key] = (st.st_size, st.st_mtime_ns, ekey, parsed)
            else:
                parsed = parse_extra_session(None, r, st=None)
            if parsed["updatedTs"] >= cutoff:
                rows.append(parsed)
        return rows, live

    def scan(self, days=DEFAULT_DAYS, claude_root=None, agy_root=None, repos=None, outcomes_cfg=None, now=None, jira_issues=None, extra_sessions=None):
        """Scan Claude, Antigravity, and extra AI tool sessions (Grok Build, Codex, Cursor, Gemini, Copilot) and correlate read-only git outcomes."""
        days = max(1, min(MAX_DAYS, int(days)))
        c_root = self.claude_root if claude_root is None else claude_root
        a_root = self.agy_root if agy_root is None else agy_root
        e_sess = self.extra_sessions if extra_sessions is None else extra_sessions
        repo_list = self.repos if repos is None else list(repos)
        ocfg = self.outcomes_cfg if outcomes_cfg is None else outcomes_cfg
        now_ts = time.time() if now is None else float(now)
        cutoff = now_ts - days * 86400
        jira_list = _normalize_jira_issues(jira_issues)
        jira_index = {it["key"].strip().upper(): it for it in jira_list}

        c_rows, c_live = self._discover_claude(c_root, cutoff)
        a_rows, a_live = self._discover_agy(a_root, cutoff)
        e_rows, e_live = self._discover_extra(e_sess, cutoff)
        live = c_live | a_live | e_live
        for k in [p for p in self._parse_cache if p not in live]:
            self._parse_cache.pop(k, None)

        all_rows = c_rows + a_rows + e_rows
        all_rows.sort(key=lambda r: (r["updatedTs"], r["id"]), reverse=True)
        all_rows = all_rows[: self.item_cap]

        repo_index = RepoIndex(repo_list)
        inspectors = {}

        def get_inspector(entry):
            insp = inspectors.get(entry.repo_path)
            if insp is None:
                insp = _RepoGitInspector(entry.repo_path, entry.name, ocfg, safe_fn=self.safe_text, scan_cutoff=cutoff)
                inspectors[entry.repo_path] = insp
            return insp

        # Phase 1: match all sessions to repos in memory first so we can batch & parallelize git I/O per repo.
        matched_list = []
        repo_sessions = {}  # repo_path -> (entry, [(idx, sess, matched_entry), ...])
        for idx, sess in enumerate(all_rows):
            if sess["source"] == "claude":
                matched = repo_index.match_claude(sess["pdir"], sess["cwd"])
            else:
                matched = repo_index.match_path(sess["cwd"]) if sess["cwd"] else None
                if matched is None and sess["toolPaths"]:
                    votes = {}
                    for tp in sess["toolPaths"]:
                        m = repo_index.match_path(tp)
                        if m is not None:
                            votes[m.repo_path] = (votes.get(m.repo_path, (0, m))[0] + 1, m)
                    if votes:
                        matched = max(votes.values(), key=lambda x: x[0])[1]
                if matched is None and sess.get("pdir"):
                    matched = repo_index.match_claude(sess["pdir"], sess["cwd"])
            matched_list.append(matched)
            if matched is not None:
                bucket = repo_sessions.get(matched.repo_path)
                if bucket is None:
                    bucket = (matched, [])
                    repo_sessions[matched.repo_path] = bucket
                bucket[1].append((idx, sess, matched))

        # Phase 2: pre-warm and batch-verify all matched repos in parallel (each repo owns its own inspector).
        for entry, _ in repo_sessions.values():
            get_inspector(entry)

        def _prepare_repo(repo_path):
            insp = inspectors[repo_path]
            if not insp.is_git_repo():
                return
            _, sess_group = repo_sessions[repo_path]
            all_cands = []
            for _idx, sess, _m in sess_group:
                all_cands.extend(sess["candidateShas"])
            insp._ensure_recent_commits()
            insp._ensure_ancestry_sets()
            if all_cands:
                insp.verify_commits(all_cands)

            # Resolve commits for all sessions in this repo and batch-fill unmerged branch names in 1 call.
            unmerged_missing_br = []
            dirty_worktrees = set()
            for _idx, sess, m_entry in sess_group:
                seen_full = set()
                commit_pairs = []
                for cand_sha in sess["candidateShas"]:
                    info = insp.verify_commit(cand_sha)
                    if info and info[0] not in seen_full:
                        seen_full.add(info[0])
                        commit_pairs.append(info[0])
                        if len(commit_pairs) >= MAX_COMMITS_PER_SESSION:
                            break
                if len(commit_pairs) < MAX_COMMITS_PER_SESSION:
                    for full_sha, _subj in insp.log_window(sess["startedTs"], sess["updatedTs"]):
                        if full_sha not in seen_full:
                            seen_full.add(full_sha)
                            commit_pairs.append(full_sha)
                            if len(commit_pairs) >= MAX_COMMITS_PER_SESSION:
                                break
                if commit_pairs:
                    for full_sha in commit_pairs:
                        cres, cbranches, _ = insp.resolve_commit(full_sha, skip_branch_lookup=True)
                        if cres == "unmerged" and not cbranches:
                            unmerged_missing_br.append(full_sha)
                else:
                    dirty_worktrees.add(m_entry.worktree_path)

            if unmerged_missing_br:
                insp.batch_fill_unmerged_branches(unmerged_missing_br)
            for wt_path in dirty_worktrees:
                insp.dirty_count(wt_path)

        if len(repo_sessions) >= 2:
            with ThreadPoolExecutor(max_workers=min(6, len(repo_sessions))) as ex:
                list(ex.map(_prepare_repo, list(repo_sessions.keys())))
        else:
            for rp in repo_sessions:
                _prepare_repo(rp)

        # Save snapshot for optional reuse by ImpactSummary._scan_direct_commits within the same scan window.
        self._last_inspectors = (
            time.time(),
            cutoff,
            json.dumps(ocfg, sort_keys=True),
            {repo_id_for(rp): insp for rp, insp in inspectors.items()},
        )

        items = []
        counts = {"total": 0, "in_prod": 0, "in_dev": 0, "unmerged": 0, "uncommitted": 0, "no_commits": 0, "unknown": 0}
        owner_counts = {"open": 0, "pending": 0, "closed": 0}

        for sess, matched in zip(all_rows, matched_list):
            problem = _safe_text(sess["rawProblem"], PROBLEM_CLIP, self.safe_text) or "(no prompt text)"
            branch = sess["branch"]
            commits_out = []
            uncommitted_count = 0

            if matched is None:
                repo_name = _untracked_repo_name(sess)
                repo_id = ""
                resolution = "unknown"
                resolution_detail = "Repo not tracked in config"
            else:
                repo_name = matched.name
                repo_id = matched.repo_id
                insp = inspectors[matched.repo_path]
                if not insp.is_git_repo():
                    resolution = "unknown"
                    resolution_detail = "Repo not a git directory"
                else:
                    seen_full = set()
                    commit_pairs = []  # (full_sha, subject, source_tag)
                    for cand_sha in sess["candidateShas"]:
                        info = insp.verify_commit(cand_sha)
                        if info and info[0] not in seen_full:
                            seen_full.add(info[0])
                            commit_pairs.append((info[0], info[1], "transcript"))
                            if len(commit_pairs) >= MAX_COMMITS_PER_SESSION:
                                break
                    if len(commit_pairs) < MAX_COMMITS_PER_SESSION:
                        for full_sha, subj in insp.log_window(sess["startedTs"], sess["updatedTs"]):
                            if full_sha not in seen_full:
                                seen_full.add(full_sha)
                                commit_pairs.append((full_sha, subj, "git_window"))
                                if len(commit_pairs) >= MAX_COMMITS_PER_SESSION:
                                    break

                    matched_refs = {}
                    for full_sha, subj, csrc in commit_pairs:
                        cres, cbranches, cref = insp.resolve_commit(full_sha, skip_branch_lookup=True)
                        if cref and cres not in matched_refs:
                            matched_refs[cres] = cref
                        commits_out.append({
                            "sha": full_sha[:7],
                            "fullSha": full_sha,
                            "subject": subj,
                            "source": csrc,
                            "resolution": cres,
                            "branches": list(cbranches),
                        })

                    if commits_out:
                        resolution, resolution_detail = _aggregate_commits_resolution(commits_out, matched_refs)
                        if not branch and commits_out[0]["branches"]:
                            branch = commits_out[0]["branches"][0]
                    else:
                        dirty = insp.dirty_count(matched.worktree_path)
                        if dirty > 0:
                            resolution = "uncommitted"
                            uncommitted_count = dirty
                            resolution_detail = "%d uncommitted change%s in %s" % (dirty, "" if dirty == 1 else "s", repo_name)
                        else:
                            resolution = "no_commits"
                            resolution_detail = "No commits found"

            commit_subjects = [c["subject"] for c in commits_out]
            jira_keys = extract_jira_keys(problem, branch, *commit_subjects)
            jira_obj, jira_cat = link_jira_issue(jira_keys, jira_index, safe_fn=self.safe_text)
            cause_type, cause_label = classify_cause(
                problem,
                jira_keys=jira_keys,
                has_image=bool(sess.get("hasImage")),
                commit_subjects=commit_subjects,
            )
            dev_done = resolution in ("in_dev", "in_prod")
            prod_done = resolution == "in_prod"
            owner_status = classify_owner_status(resolution, jira=jira_obj, jira_status_category=jira_cat)

            counts["total"] += 1
            counts[resolution] += 1
            owner_counts[owner_status] += 1
            items.append({
                "id": sess["id"],
                "source": sess["source"],
                "sid": sess["sid"],
                "pdir": sess["pdir"],
                "problem": problem,
                "repo": repo_name,
                "repoId": repo_id,
                "branch": branch,
                "startedAt": _iso(sess["startedTs"]),
                "updatedAt": _iso(sess["updatedTs"]),
                "commits": commits_out,
                "resolution": resolution,
                "resolutionDetail": resolution_detail,
                "uncommittedCount": uncommitted_count,
                "jiraKeys": jira_keys,
                "jira": jira_obj,
                "causeType": cause_type,
                "causeLabel": cause_label,
                "devDone": dev_done,
                "prodDone": prod_done,
                "ownerStatus": owner_status,
            })

        return {
            "generatedAt": datetime.fromtimestamp(now_ts, timezone.utc).isoformat(timespec="seconds"),
            "days": days,
            "config": {
                "devBranches": list(ocfg["devBranches"]) if isinstance(ocfg.get("devBranches"), list) else list(config.OUTCOMES_DEFAULT_DEV),
                "prodBranches": list(ocfg["prodBranches"]) if isinstance(ocfg.get("prodBranches"), list) else list(config.OUTCOMES_DEFAULT_PROD),
            },
            "counts": counts,
            "ownerCounts": owner_counts,
            "items": items,
        }

    def _slice_cached_superset(self, days, base_key, now_ts):
        """Reuse a fresh wider-window cached scan (e.g. 30d -> 14d/7d) in O(items) when it wasn't truncated."""
        cutoff_iso = _iso(now_ts - days * 86400)
        for k, (ts, payload) in self._resp_cache.items():
            if (now_ts - ts) >= self.ttl:
                continue
            c_days = k[0]
            if c_days <= days or k[1:] != base_key:
                continue
            c_items = payload.get("items") or []
            # Safe to slice iff the wider scan didn't hit item_cap OR its oldest item is already older than cutoff_iso
            if len(c_items) >= self.item_cap and c_items and (c_items[-1].get("updatedAt") or "") >= cutoff_iso:
                continue
            sub_items = [it for it in c_items if (it.get("updatedAt") or "") >= cutoff_iso]
            counts = {"total": 0, "in_prod": 0, "in_dev": 0, "unmerged": 0, "uncommitted": 0, "no_commits": 0, "unknown": 0}
            owner_counts = {"open": 0, "pending": 0, "closed": 0}
            for it in sub_items:
                counts["total"] += 1
                res = it.get("resolution") or "unknown"
                if res in counts:
                    counts[res] += 1
                ost = it.get("ownerStatus") or "open"
                if ost in owner_counts:
                    owner_counts[ost] += 1
            return {
                "generatedAt": payload.get("generatedAt") or _iso(now_ts),
                "days": days,
                "config": dict(payload.get("config") or {}),
                "counts": counts,
                "ownerCounts": owner_counts,
                "items": sub_items,
            }
        return None

    def get(self, days=DEFAULT_DAYS, refresh=False, claude_root=None, agy_root=None, repos=None, outcomes_cfg=None, jira_issues=None, extra_sessions=None):
        """Cached outcomes lookup (TTL seconds); refresh=True bypasses cache."""
        days = max(1, min(MAX_DAYS, int(days)))
        c_root = self.claude_root if claude_root is None else claude_root
        a_root = self.agy_root if agy_root is None else agy_root
        e_sess = self.extra_sessions if extra_sessions is None else extra_sessions
        repo_list = self.repos if repos is None else list(repos)
        ocfg = self.outcomes_cfg if outcomes_cfg is None else outcomes_cfg
        jira_list = _normalize_jira_issues(jira_issues)
        jira_fp = tuple(
            (it["key"], it.get("status") or "", it.get("statusCategory") or "", it.get("summary") or "")
            for it in jira_list
        )
        cfg_key = json.dumps(ocfg, sort_keys=True)
        base_key = (c_root, a_root, id(e_sess) if e_sess is not None else 0, tuple(repo_list), cfg_key, jira_fp)
        key = (days,) + base_key

        with self._lock:
            now_ts = time.time()
            hit = self._resp_cache.get(key)
            if not refresh and hit and (now_ts - hit[0]) < self.ttl:
                return hit[1]
            if not refresh:
                sliced = self._slice_cached_superset(days, base_key, now_ts)
                if sliced is not None:
                    if len(self._resp_cache) > 16:
                        self._resp_cache.clear()
                    self._resp_cache[key] = (now_ts, sliced)
                    return sliced
            data = self.scan(
                days=days,
                claude_root=c_root,
                agy_root=a_root,
                repos=repo_list,
                outcomes_cfg=ocfg,
                jira_issues=jira_list,
                extra_sessions=e_sess,
            )
            if len(self._resp_cache) > 16:
                self._resp_cache.clear()
            self._resp_cache[key] = (time.time(), data)
            return data
