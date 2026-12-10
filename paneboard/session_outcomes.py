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
DEFAULT_DAYS = 30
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


def _list_worktree_paths(repo_path):
    """Return discovered worktree paths for repo_path (read-only), or [] on failure."""
    if not repo_path or not os.path.isdir(repo_path):
        return []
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
                    if os.path.isdir(wt):
                        wtp = os.path.realpath(wt)
                        if wtp and wtp not in candidates:
                            candidates.append(wtp)

            for cand in candidates:
                norm = normalize_path(cand)
                if not norm:
                    continue
                low = norm.lower()
                if low in seen_paths:
                    continue
                seen_paths.add(low)
                wt_disk = cand if os.path.isdir(cand) else raw
                entry = _RepoEntry(raw, wt_disk, rname, rid, norm)
                self._path_entries.append(entry)
                for ek in entry.enc_keys:
                    self._enc_entries.append((ek, entry))

        self._path_entries.sort(key=lambda e: -len(e.norm_low))
        self._enc_entries.sort(key=lambda pair: -len(pair[0]))

    def match_path(self, path):
        """Match an absolute/file:// path (or subpath) against configured repos/worktrees."""
        norm = normalize_path(path)
        if not norm:
            return None
        candidates = [norm]
        if os.path.exists(norm):
            rp = normalize_path(os.path.realpath(norm))
            if rp and rp not in candidates:
                candidates.append(rp)
        # Try exact/prefix case-sensitive first, then case-insensitive (Windows/macOS friendly)
        for cand in candidates:
            for e in self._path_entries:
                if cand == e.norm_path or cand.startswith(e.norm_path + "/"):
                    return e
        for cand in candidates:
            low = cand.lower()
            for e in self._path_entries:
                if low == e.norm_low or low.startswith(e.norm_low + "/"):
                    return e
        return None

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

    with open(path, "rb") as fh:
        for raw in fh:
            if not raw.strip():
                continue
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
                continue
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(o, dict):
                continue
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
                continue
            if o.get("isSidechain"):
                continue
            m = o.get("message")
            if not isinstance(m, dict):
                continue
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

    with open(path, "rb") as fh:
        while True:
            raw = fh.readline(HUGE_LINE + 1)
            if not raw:
                break
            if len(raw) > HUGE_LINE and not raw.endswith(b"\n"):
                while True:
                    rest = fh.readline(1 << 20)
                    if not rest or rest.endswith(b"\n"):
                        break
            if not raw.strip():
                continue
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
                continue
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(o, dict):
                continue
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
                continue
            if typ in ("CONVERSATION_HISTORY", "KNOWLEDGE_ARTIFACTS", "EPHEMERAL_MESSAGE"):
                continue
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
                continue
            # Tool result / GENERIC step: scan in memory strictly for commit SHAs, never retain raw content
            c = o.get("content")
            if isinstance(c, str):
                _extract_shas_from_text(c, shas, seen_shas, commit_branches)
            elif isinstance(c, dict):
                for v in c.values():
                    if isinstance(v, str):
                        _extract_shas_from_text(v, shas, seen_shas, commit_branches)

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
        known = set()
        rc, out = _run_git(self.repo_path, ["for-each-ref", "--format=%(refname:short)", "refs/heads", "refs/remotes", "refs/tags"])
        if rc == 0 and out:
            for ln in out.splitlines():
                s = ln.strip()
                if s:
                    known.add(s)
        for cand_list, dest in ((self._prod_candidates, self.prod_refs), (self._dev_candidates, self.dev_refs)):
            for ref in cand_list:
                if not config.is_valid_branch(ref) or ref in dest:
                    continue
                if ref in known:
                    dest.append(ref)
                elif rc != 0:
                    rc2, out2 = _run_git(self.repo_path, ["rev-parse", "--verify", "--quiet", ref + "^{commit}"])
                    if rc2 == 0 and FULL_SHA_RE.match(out2.strip()):
                        dest.append(ref)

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
        """Batch-load recent commit SHA sets for prod/dev refs in O(refs) git calls instead of O(commits)."""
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
        for ref_list, dest in ((self.prod_refs, self._prod_sha_sets), (self.dev_refs, self._dev_sha_sets)):
            for ref in ref_list:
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
                if len(shas) >= cap:
                    self._ancestry_capped = True

    def _ensure_recent_commits(self):
        if self._recent_loaded:
            return
        self._recent_loaded = True
        if not self.is_git_repo() or self.scan_cutoff is None:
            return
        cap = 1000
        rc, out = _run_git(
            self.repo_path,
            [
                "log",
                "--all",
                "--after=" + _git_iso(self.scan_cutoff - 86400),
                "-n",
                str(cap),
                "--format=%H%x1f%ct%x1f%D%x1f%s",
            ],
        )
        if rc != 0 or not out:
            return
        rows = []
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
        rc2, subj = _run_git(self.repo_path, ["show", "-s", "--format=%s", full])
        subject = _safe_text(re.sub(r"\s+", " ", subj.strip()), SUBJECT_CLIP, self.safe_fn) if rc2 == 0 else ""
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
        if self.scan_cutoff is not None and not self._recent_capped and lo >= self.scan_cutoff - 86400:
            out = []
            for full, cts, subj in self._recent_commits:
                if lo <= cts <= hi:
                    out.append((full, subj))
                    if len(out) >= MAX_COMMITS_PER_SESSION:
                        break
            return out
        rc, out = _run_git(
            self.repo_path,
            [
                "log",
                "--all",
                "--after=" + _git_iso(lo),
                "--before=" + _git_iso(hi),
                "-n",
                str(MAX_COMMITS_PER_SESSION),
                "--format=%H%x1f%s",
            ],
        )
        if rc != 0 or not out:
            return []
        rows = []
        for line in out.splitlines():
            if not line.strip():
                continue
            full, _, raw_subj = line.partition("\x1f")
            full = full.strip().lower()
            if not FULL_SHA_RE.match(full):
                continue
            subject = _safe_text(re.sub(r"\s+", " ", raw_subj.strip()), SUBJECT_CLIP, self.safe_fn)
            info = (full, subject)
            self._commit_info[full] = info
            rows.append(info)
        return rows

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
            for ref in self.prod_refs:
                rc, _ = _run_git(self.repo_path, ["merge-base", "--is-ancestor", full_sha, ref])
                if rc == 0:
                    res = ("in_prod", [ref], ref)
                    self._commit_resolution[full_sha] = res
                    return res
            for ref in self.dev_refs:
                rc, _ = _run_git(self.repo_path, ["merge-base", "--is-ancestor", full_sha, ref])
                if rc == 0:
                    res = ("in_dev", [ref], ref)
                    self._commit_resolution[full_sha] = res
                    return res

        branches = list(self._commit_decorations.get(full_sha) or [])
        if not branches and not skip_branch_lookup and self._branch_contains_calls < 12:
            self._branch_contains_calls += 1
            rc, out = _run_git(self.repo_path, ["branch", "-a", "--contains", full_sha])
            if rc == 0 and out:
                for line in out.splitlines():
                    s = line.strip()
                    if not s:
                        continue
                    if s.startswith(("* ", "+ ")):
                        s = s[2:].strip()
                    if "->" in s or s.startswith("("):
                        continue
                    if s.startswith("remotes/"):
                        s = s[len("remotes/"):]
                    s = _sanitize_branch(s)
                    if s and s not in branches:
                        branches.append(s)
                    if len(branches) >= MAX_BRANCHES_PER_COMMIT:
                        break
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


class SessionOutcomes:
    """Read-only Session Outcomes Tracker with lightweight TTL caching and per-file parse cache."""

    def __init__(self, claude_root, agy_root, repos=(), outcomes_cfg=None, safe_text=None, ttl=DEFAULT_TTL, item_cap=ITEM_CAP):
        self.claude_root = claude_root
        self.agy_root = agy_root
        self.repos = list(repos or [])
        self.outcomes_cfg = outcomes_cfg if isinstance(outcomes_cfg, dict) else config.default_outcomes()
        self.safe_text = safe_text
        self.ttl = ttl
        self.item_cap = item_cap
        self._lock = threading.Lock()
        self._resp_cache = {}   # cache_key -> (ts, payload)
        self._parse_cache = {}  # path -> (size, mtime_ns, extra_key, parsed_dict)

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

    def scan(self, days=DEFAULT_DAYS, claude_root=None, agy_root=None, repos=None, outcomes_cfg=None, now=None, jira_issues=None):
        """Scan Claude & Antigravity sessions and correlate read-only git outcomes."""
        days = max(1, min(MAX_DAYS, int(days)))
        c_root = self.claude_root if claude_root is None else claude_root
        a_root = self.agy_root if agy_root is None else agy_root
        repo_list = self.repos if repos is None else list(repos)
        ocfg = self.outcomes_cfg if outcomes_cfg is None else outcomes_cfg
        now_ts = time.time() if now is None else float(now)
        cutoff = now_ts - days * 86400
        jira_list = _normalize_jira_issues(jira_issues)
        jira_index = {it["key"].strip().upper(): it for it in jira_list}

        c_rows, c_live = self._discover_claude(c_root, cutoff)
        a_rows, a_live = self._discover_agy(a_root, cutoff)
        live = c_live | a_live
        for k in [p for p in self._parse_cache if p not in live]:
            self._parse_cache.pop(k, None)

        all_rows = c_rows + a_rows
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

        items = []
        counts = {"total": 0, "in_prod": 0, "in_dev": 0, "unmerged": 0, "uncommitted": 0, "no_commits": 0, "unknown": 0}
        owner_counts = {"open": 0, "pending": 0, "closed": 0}

        for sess in all_rows:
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
                insp = get_inspector(matched)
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
                        cres, cbranches, cref = insp.resolve_commit(full_sha)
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

    def get(self, days=DEFAULT_DAYS, refresh=False, claude_root=None, agy_root=None, repos=None, outcomes_cfg=None, jira_issues=None):
        """Cached outcomes lookup (TTL seconds); refresh=True bypasses cache."""
        days = max(1, min(MAX_DAYS, int(days)))
        c_root = self.claude_root if claude_root is None else claude_root
        a_root = self.agy_root if agy_root is None else agy_root
        repo_list = self.repos if repos is None else list(repos)
        ocfg = self.outcomes_cfg if outcomes_cfg is None else outcomes_cfg
        jira_list = _normalize_jira_issues(jira_issues)
        jira_fp = tuple(
            (it["key"], it.get("status") or "", it.get("statusCategory") or "", it.get("summary") or "")
            for it in jira_list
        )
        cfg_key = json.dumps(ocfg, sort_keys=True)
        key = (days, c_root, a_root, tuple(repo_list), cfg_key, jira_fp)

        with self._lock:
            hit = self._resp_cache.get(key)
            if not refresh and hit and (time.time() - hit[0]) < self.ttl:
                return hit[1]
            data = self.scan(
                days=days,
                claude_root=c_root,
                agy_root=a_root,
                repos=repo_list,
                outcomes_cfg=ocfg,
                jira_issues=jira_list,
            )
            if len(self._resp_cache) > 16:
                self._resp_cache.clear()
            self._resp_cache[key] = (time.time(), data)
            return data
