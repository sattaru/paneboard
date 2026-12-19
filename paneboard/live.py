"""Live view data: what every recent session is doing right now. Stdlib only, read-only.

Reads the tail of Claude Code transcripts changed in the last 24 hours (plus the last few minutes of their subagent
files) and the agy session list. Titles and snippets pass through the server's redactor before leaving.
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime

from . import safety

WINDOW_SECS = 24 * 3600
WORKING_SECS = 90
RATE_SECS = 60
TAIL_BYTES = 384 * 1024
MAX_SESSIONS = 60
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
FILE_KEYS = ("file_path", "notebook_path")
AGY_FILE_KEYS = (
    "Path", "FilePath", "TargetFile", "AbsolutePath", "ScriptPath",
    "path", "file_path", "target_file", "absolute_path", "notebook_path",
)
AGY_SOURCE_FOLDERS = {
    "agy-cli": "antigravity-cli",
    "agy-ide": "antigravity-ide",
    "antigravity": "antigravity",
}
AGY_SUBAGENT_TOOLS = frozenset(("invoke_subagent", "start_subagent", "browser_subagent", "Agent", "Task"))
AGY_META_TYPES = frozenset(("SYSTEM_MESSAGE", "CONVERSATION_HISTORY", "KNOWLEDGE_ARTIFACTS", "EPHEMERAL_MESSAGE"))
AGY_RUNNING_STATUSES = frozenset(("RUNNING", "IN_PROGRESS", "PENDING"))
ASKING_TOOLS = ("AskUserQuestion", "ExitPlanMode")
WAITING_RE = re.compile(
    r"(?:"
    r"waiting\s+on\s+you|"
    r"waiting\s+for\s+(?:your|you)|"
    r"need\s+your\s+(?:answer|answers|approval|input|confirm|go-ahead)|"
    r"reply\s+[\"']|"
    r"\bsay\s+[\"'](?:merge|push|yes|go|signed\s+in)[\"']|"
    r"tell\s+me\s+to\s+|"
    r"go\s+with\s+that|"
    r"which\s+one\s+would\s+you"
    r")",
    re.I,
)
UNFINISHED_RE = re.compile(
    r"(?:"
    r"not\s+committed\s+yet|"
    r"has\s+not\s+passed|"
    r"didn['’]t\s+finish|"
    r"haven['’]t\s+checked|"
    r"not\s+deployed\s+yet|"
    r"uncommitted\s+(?:change|work|file)"
    r")",
    re.I,
)


def _ts(s):
    if isinstance(s, bool) or s is None:
        return 0.0
    if isinstance(s, (int, float)):
        x = float(s)
        return x / 1000.0 if x > 1e11 else (x if x > 0 else 0.0)
    try:
        st = str(s).strip()
        if not st:
            return 0.0
        if re.match(r"^\d+(\.\d+)?$", st):
            x = float(st)
            return x / 1000.0 if x > 1e11 else x
        return datetime.fromisoformat(st.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return 0.0


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def _agy_plain(v):
    """Unwrap an agy tool argument string (transcript.jsonl stores string args as JSON-encoded strings)."""
    if not isinstance(v, str) or len(v) >= 2048:
        return None
    s = v.strip()
    if len(s) > 1 and s[0] == '"' and s[-1] == '"':
        try:
            d = json.loads(s)
            if isinstance(d, str):
                return d
        except ValueError:
            return None
    return v


def _prefer_compact_transcript(path):
    """Prefer sibling transcript.jsonl over transcript_full.jsonl for bounded tail reads when it is fresh and non-empty.

    transcript_full.jsonl embeds full tool outputs that can push recent PLANNER_RESPONSE events outside TAIL_BYTES,
    while transcript.jsonl keeps PLANNER_RESPONSE token counts, tool calls, and assistant text intact.
    """
    if not path or os.path.basename(path) != "transcript_full.jsonl":
        return path
    compact = os.path.join(os.path.dirname(path), "transcript.jsonl")
    try:
        st_full = os.stat(path)
        st_compact = os.stat(compact)
        if st_compact.st_size > 0 and st_compact.st_mtime >= st_full.st_mtime - 5:
            return compact
    except OSError:
        pass
    return path


def parse_tail(path, size):
    """Events from the end of one transcript. Text is raw here; the caller redacts what it returns."""
    off = max(0, size - TAIL_BYTES)
    with open(path, "rb") as fh:
        fh.seek(off)
        lines = fh.read(TAIL_BYTES).split(b"\n")
    if off:
        lines = lines[1:]  # first line is cut
    out = {"branch": "", "cwd": "", "title": "", "prompt": "", "calls": [], "tokens": {}, "files": set(), "last": "", "text": "", "ask_questions": []}
    pending = {}  # tool_use id -> tool name, until its result shows up
    ask_pending = {}  # tool_use id -> list of structured AskUserQuestion dicts
    for raw in lines:
        try:
            o = json.loads(raw)
        except ValueError:
            continue  # blank line or a partial live write
        if not isinstance(o, dict):
            continue
        out["cwd"] = str(o.get("cwd") or "") or out["cwd"]
        out["branch"] = str(o.get("gitBranch") or "") or out["branch"]
        kind = o.get("type")
        if kind == "ai-title":
            out["title"] = str(o.get("aiTitle") or "") or out["title"]
            continue
        m = o.get("message")
        if kind not in ("user", "assistant") or not isinstance(m, dict) or o.get("isSidechain") or o.get("isMeta"):
            continue
        content = m.get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
        blocks = [b for b in blocks if isinstance(b, dict)]
        text = "\n".join(b["text"] for b in blocks if b.get("type") == "text" and isinstance(b.get("text"), str)).strip()
        if kind == "user":
            results = [b for b in blocks if b.get("type") == "tool_result"]
            for b in results:
                tid = b.get("tool_use_id")
                pending.pop(tid, None)
                ask_pending.pop(tid, None)
            if text.startswith("[Request interrupted"):
                pending.clear()
                ask_pending.clear()
                out["last"] = "interrupted"
            elif results:
                out["last"] = "tool_result"
            elif text and not text.startswith("<"):
                pending.clear()
                ask_pending.clear()
                out["last"], out["prompt"] = "prompt", text
            continue
        ts = _ts(o.get("timestamp"))
        usage = m.get("usage")
        if isinstance(usage, dict):  # one message spans several lines; the id keeps it counted once
            out["tokens"][m.get("id") or o.get("uuid")] = (ts, sum(_int(usage.get(k)) for k in (
                "input_tokens", "output_tokens", "cache_creation_input_tokens")))
        for b in blocks:
            if b.get("type") != "tool_use":
                continue
            pending[b.get("id")] = str(b.get("name") or "")
            out["calls"].append(ts)
            inp = b.get("input")
            if isinstance(inp, dict):
                out["files"].update(inp[k] for k in FILE_KEYS if isinstance(inp.get(k), str))
                if b.get("name") == "AskUserQuestion":
                    qs = inp.get("questions")
                    if isinstance(qs, list) and qs:
                        parsed_qs = []
                        for qobj in qs[:4]:
                            if not isinstance(qobj, dict):
                                continue
                            qtxt = str(qobj.get("question") or "").strip()
                            opts = []
                            for op in (qobj.get("options") or [])[:5]:
                                if isinstance(op, dict) and op.get("label"):
                                    opts.append(str(op.get("label")).strip())
                            if qtxt:
                                parsed_qs.append({"question": qtxt, "options": opts})
                        if parsed_qs:
                            ask_pending[b.get("id")] = parsed_qs
                            text = text or parsed_qs[0]["question"]
            out["last"] = "tool_use"
        if text:
            out["text"] = text
            if out["last"] != "tool_use" or not pending:
                out["last"] = "reply"
    out["pending"] = sorted(set(pending.values()))
    out["ask_questions"] = [q for qs in ask_pending.values() for q in qs]
    return out


def parse_agy_tail(path, size):
    """Events from the bounded tail of one Antigravity (agy) transcript.jsonl (read-only).

    Token accounting matches usage_summary.py / agy_insights.py / Claude parse_tail:
    - Real usage tokens: input_tokens + output_tokens + cache_creation_input_tokens (excluding cache_read_tokens so
      cached context re-reads do not dwarf active billed tokens). Checks top-level fields first, then nested `usage`.
    - Fallback estimate when a PLANNER_RESPONSE omits usage token counts: int(round(chars / 4)) over assistant text
      plus serialized tool_calls (matching token_efficiency.py's chars/4 heuristic; minimum 1 if chars > 0).
    Text is raw here; the caller must pass displayed snippets through safe_text() before returning.
    """
    out = {
        "calls": [],
        "tokens": {},
        "files": set(),
        "pending": [],
        "recent_tools": [],
        "last_tool_ts": 0.0,
        "last": "",
        "text": "",
    }
    if not size or size <= 0:
        return out
    off = max(0, size - TAIL_BYTES)
    with open(path, "rb") as fh:
        fh.seek(off)
        lines = fh.read(TAIL_BYTES).split(b"\n")
    if off:
        lines = lines[1:]  # first line is cut
    pending = []
    recent_tools = []
    last_tool_ts = 0.0
    for idx, raw in enumerate(lines):
        if not raw.strip():
            continue
        try:
            o = json.loads(raw)
        except ValueError:
            continue  # blank line, corrupt JSON, or partial live write
        if not isinstance(o, dict):
            continue
        typ = o.get("type")
        if typ in AGY_META_TYPES:
            continue
        ts = _ts(o.get("created_at") if o.get("created_at") is not None else o.get("timestamp"))
        if typ == "USER_INPUT" or (o.get("source") == "USER_EXPLICIT" and typ is None):
            pending.clear()
            recent_tools = []
            out["last"] = "prompt"
            continue
        if typ == "PLANNER_RESPONSE":
            # 1. Real usage tokens (input + output + cache_creation; cache_read excluded)
            tok = (
                _int(o.get("input_tokens"))
                + _int(o.get("output_tokens"))
                + _int(o.get("cache_creation_input_tokens"))
            )
            if tok == 0 and isinstance(o.get("usage"), dict):
                u = o["usage"]
                tok = (
                    (_int(u.get("input_tokens")) or _int(u.get("prompt_tokens")))
                    + (_int(u.get("output_tokens")) or _int(u.get("completion_tokens")))
                    + _int(u.get("cache_creation_input_tokens"))
                )
            txt = o.get("content").strip() if isinstance(o.get("content"), str) else ""
            tcs = o.get("tool_calls")
            # 2. Fallback estimate (chars / 4) when usage token fields are absent
            if tok == 0:
                chars = len(txt)
                if isinstance(tcs, list) and tcs:
                    try:
                        chars += len(json.dumps(tcs, ensure_ascii=False))
                    except (TypeError, ValueError):
                        pass
                if chars > 0:
                    tok = max(1, int(round(chars / 4.0)))
            if tok > 0:
                key = o.get("step_index")
                tok_key = ("step", key) if isinstance(key, int) and not isinstance(key, bool) else ("line", idx)
                out["tokens"][tok_key] = (ts, tok)
            turn_tools = []
            if isinstance(tcs, list):
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    raw_name = tc.get("name")
                    if not isinstance(raw_name, str) or not raw_name.strip():
                        continue
                    tname = raw_name.strip()[:60]
                    out["calls"].append(ts)
                    turn_tools.append(tname)
                    args = tc.get("args")
                    if not isinstance(args, dict):
                        args = tc.get("input") if isinstance(tc.get("input"), dict) else tc.get("arguments")
                    if isinstance(args, dict):
                        for k in AGY_FILE_KEYS:
                            pv = _agy_plain(args.get(k))
                            if pv:
                                cleaned = pv.strip().replace("\\", "/").rstrip("/")
                                if cleaned:
                                    out["files"].add(cleaned)
            if turn_tools:
                pending = list(turn_tools)
                recent_tools = list(dict.fromkeys(turn_tools))
                last_tool_ts = ts
                out["last"] = "tool_use"
            if txt:
                out["text"] = txt
                if not turn_tools:
                    pending.clear()
                    out["last"] = "reply"
            continue
        # Tool result / execution step (e.g., GENERIC, RUN_COMMAND, etc.)
        step_status = str(o.get("status") or "").upper()
        if step_status in AGY_RUNNING_STATUSES:
            out["last"] = "tool_use"
        else:
            if pending:
                pending.pop(0)
            out["last"] = "tool_result"
    out["pending"] = list(dict.fromkeys(pending))
    out["recent_tools"] = recent_tools
    out["last_tool_ts"] = last_tool_ts
    return out


_QUOTE_REPLY_RE = re.compile(
    r"""\b(?:say|reply|type|respond|answer)\s+(?:\*\*)?["'“]([^"'”\n]{1,40})["'”](?:\*\*)?""",
    re.I,
)
_NUMBERED_ITEM_RE = re.compile(r"(?:^|\n|\s)(\d{1,2})\.\s+(.+?)(?=(?:\s+\d{1,2}\.\s+|\n|$))")
_MD_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")


def _strip_md(s):
    s = _MD_BOLD_RE.sub(r"\1", str(s or ""))
    s = re.sub(r"`([^`]+)`", r"\1", s)
    return re.sub(r"\s+", " ", s).strip()


def extract_questions(info, safe_text):
    """Extract concise questions needing user input and explicit quick-reply suggestions."""
    questions = []
    suggestions = []
    seen_q = set()
    seen_s = set()

    def add_q(raw):
        cleaned = safe_text(_strip_md(raw), 190)
        if not cleaned or len(cleaned) < 4:
            return
        key = cleaned.lower()
        if key in seen_q or len(questions) >= 4:
            return
        seen_q.add(key)
        questions.append(cleaned)

    def add_s(raw):
        cleaned = safe_text(_strip_md(raw), 40).strip(" .,;:")
        if not cleaned or len(cleaned) < 2:
            return
        key = cleaned.lower()
        if key in seen_s or key in ("yes", "no", "go do it", "more info") or len(suggestions) >= 4:
            return
        seen_s.add(key)
        suggestions.append(cleaned)

    # 1. Structured AskUserQuestion tool calls take top priority
    for qobj in (info.get("ask_questions") or []):
        add_q(qobj.get("question"))
        for opt in (qobj.get("options") or []):
            add_s(opt)
    if questions:
        return questions, suggestions

    # 2. Extract from assistant reply text
    tail = str(info.get("text") or "").strip()[-1500:]
    if not tail:
        return questions, suggestions

    for m in _QUOTE_REPLY_RE.finditer(tail):
        add_s(m.group(1))

    # 2a. Check for an explicit "Waiting on you" / "need your answers" block with numbered items
    sec_m = re.search(
        r"(?:waiting\s+on\s+you|need\s+your\s+(?:answer|answers|approval|input|confirm|go-ahead)|before\s+prod,\s+i\s+need\s+your\s+answers)[:*\s]*([\s\S]{10,900})$",
        tail,
        re.I,
    )
    if sec_m:
        sec_txt = sec_m.group(1)
        for nm in _NUMBERED_ITEM_RE.finditer(sec_txt):
            item = nm.group(2).strip()
            # Stop numbered item at "My suggestion:" or "Reply " trailing summary
            item = re.split(r"\b(?:My suggestion:|Reply\s+[\"'])", item, maxsplit=1, flags=re.I)[0].strip()
            if item:
                add_q("%s. %s" % (nm.group(1), item))

    # 2b. Extract direct question sentences ending with '?'
    flat = re.sub(r"\s+", " ", tail)
    for sent in re.split(r"(?<=[.?!])\s+", flat):
        st = sent.strip()
        if "?" in st and len(st) >= 8:
            # Skip if already captured inside a numbered item
            low = _strip_md(st).lower()
            if not any(low in q.lower() or q.lower() in low for q in questions):
                add_q(st)

    # 2c. Fallback: extract sentence matching WAITING_RE (e.g. "tell me to rerun the tests...")
    if not questions:
        for sent in re.split(r"(?<=[.?!])\s+", flat):
            st = sent.strip()
            if WAITING_RE.search(st):
                add_q(st)

    return questions, suggestions


def status_of(age, info, outcome=None):
    """working | needs_you | unfinished | dormant."""
    if any(n in ASKING_TOOLS for n in info["pending"]):
        return "needs_you"
    tail = (info["text"] or "").strip()[-400:]
    asks = tail.endswith("?") or bool(WAITING_RE.search(tail))
    if age <= WORKING_SECS:
        if info["last"] == "reply" and asks:
            return "needs_you"
        return "working"
    if info["last"] == "reply":
        if asks:
            return "needs_you"
        if UNFINISHED_RE.search(tail):
            return "unfinished"
        if outcome in ("uncommitted", "unmerged"):
            return "unfinished"
        return "dormant"
    if info["last"] in ("tool_use", "tool_result", "prompt"):
        return "unfinished"
    if outcome in ("uncommitted", "unmerged"):
        return "unfinished"
    return "dormant"


def progress_of(status, outcome=None, commits=0):
    """Return (percent_or_None, short_stage_label) from real session status and cached git outcome."""
    if outcome == "done_prod":
        return 100, "Shipped to prod"
    if outcome == "done_dev":
        return 85, "In dev"
    if outcome == "unmerged":
        if status == "needs_you":
            return 80, "Waiting on you · unmerged"
        return 75, "Committed · not merged"
    if outcome == "uncommitted":
        if status == "needs_you":
            return 85, "Waiting on you · uncommitted"
        return 70, "Uncommitted changes"
    if status == "needs_you":
        return 85, "Waiting on you"
    if status == "unfinished":
        return 60, "Needs follow-up"
    if status == "working":
        return 50, "In progress"
    if commits and commits > 0:
        return 100, "Committed"
    return None, ""


def _repo_name(cwd, fallback="unknown", pdir=""):
    raw = str(cwd or "").rstrip("\\/")
    if raw:
        part = re.split(r"[\\/]", raw)[-1]
        if part:
            return part
    if pdir:
        base = os.path.basename(pdir)
        if base:
            return base
    return fallback


def _term_status(raw):
    s = str(raw or "").lower()
    if s == "waiting":
        return "needs_you"
    if s == "error":
        return "unfinished"
    if s == "exited":
        return "dormant"
    return "working"


class LiveFeed:
    def __init__(self, projects_root, agy_rows, safe_text, terminal_rows=None, external_rows=None,
                 outcome_map=None, repo_matcher=None, reply_states=None, can_reply=None,
                 agy_transcript_path=None, extra_rows=None, repo_paths=None):
        self.root, self.agy_rows, self.safe_text = projects_root, agy_rows, safe_text
        self.terminal_rows = terminal_rows
        self.external_rows = external_rows
        self.outcome_map = outcome_map
        self.repo_matcher = repo_matcher
        self.reply_states = reply_states
        self.can_reply = can_reply
        self.agy_transcript_path = agy_transcript_path
        self.extra_rows = extra_rows
        self.repo_paths = repo_paths
        self._cache = {}  # path -> (size, mtime_ns, parsed)
        self._repo_cache = (0.0, [])  # (ts, repos_list)
        self._lock = threading.Lock()

    def _git_ro(self, repo_path, args, timeout=3):
        """Run a read-only git command with --no-optional-locks and bounded timeout."""
        kw = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
            "timeout": timeout,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        try:
            res = subprocess.run(["git", "--no-optional-locks", "-C", repo_path] + list(args), **kw)
            return res.stdout if res.returncode == 0 else ""
        except Exception:  # noqa: BLE001
            return ""

    def _gh_commits(self, slug, now):
        """Read-only GitHub commits heartbeat via `gh api` (cached 60s, zero writes)."""
        cache = getattr(self, "_gh_cache", None)
        if cache is None:
            cache = self._gh_cache = {}
        hit = cache.get(slug)
        if hit and now - hit[0] < 60.0:
            return hit[1]
        if not shutil.which("gh"):
            return None
        kw = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
            "timeout": 6,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        try:
            res = subprocess.run(["gh", "api", "repos/%s/commits?per_page=8" % slug], **kw)
            if res.returncode != 0 or not res.stdout.strip():
                return None
            data = json.loads(res.stdout)
            if not isinstance(data, list):
                return None
        except Exception:  # noqa: BLE001
            return None
        commits = []
        for item in data[:8]:
            if not isinstance(item, dict):
                continue
            sha = str(item.get("sha") or "")[:12]
            cm = item.get("commit") if isinstance(item.get("commit"), dict) else {}
            au = cm.get("author") if isinstance(cm.get("author"), dict) else {}
            author = str(au.get("name") or (item.get("author") or {}).get("login") or "unknown")
            cts = _ts(au.get("date"))
            age_s = int(max(0, now - cts)) if cts > 0 else None
            subj = str(cm.get("message") or "").splitlines()[0] if cm.get("message") else ""
            commits.append({
                "sha": sha,
                "author": self.safe_text(author, 48),
                "age": age_s,
                "subject": self.safe_text(subj, 140),
            })
        last = commits[0] if commits else None
        last_age = last["age"] if last else None
        committing_now = bool(last_age is not None and last_age <= 7200)
        active = bool(committing_now or (last_age is not None and last_age <= WINDOW_SECS))
        rec = {
            "name": self.safe_text(slug, 60),
            "branch": "remote",
            "dirtyCount": 0,
            "active": active,
            "committingNow": committing_now,
            "lastCommitAge": last_age,
            "lastAuthor": last["author"] if last else "",
            "lastSubject": last["subject"] if last else "",
            "commits": commits,
        }
        cache[slug] = (now, rec)
        return rec

    def _scan_repo_activity(self, now):
        """Inspect tracked git repos, folders of repos, and GitHub URLs for recent commits (cached 15s, read-only)."""
        if not callable(self.repo_paths):
            return []
        if now - self._repo_cache[0] < 15.0:
            return self._repo_cache[1]
        try:
            raw_targets = list(self.repo_paths() or [])
        except Exception:  # noqa: BLE001
            return self._repo_cache[1]
        gh_url_re = re.compile(r"^(?:https?://github\.com/|git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100})(?:\.git)?/?$")
        gh_slug_re = re.compile(r"^([A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100})$")
        skip_dirs = frozenset(("node_modules", ".git", ".venv", "venv", "dist", "build", "__pycache__", "target", ".next", ".cache"))
        local_paths = []
        gh_slugs = []

        def _walk_repos(root_dir, depth=0):
            if depth > 3 or len(local_paths) >= 40:
                return
            if os.path.exists(os.path.join(root_dir, ".git")):
                local_paths.append(root_dir)
                return
            try:
                for entry in os.scandir(root_dir):
                    if len(local_paths) >= 40:
                        break
                    if entry.is_dir(follow_symlinks=False) and entry.name not in skip_dirs and not entry.name.startswith("."):
                        _walk_repos(entry.path, depth + 1)
            except OSError:
                pass

        for t in raw_targets:
            if not isinstance(t, str) or not t.strip():
                continue
            s = t.strip()
            m = gh_url_re.match(s) or gh_slug_re.match(s)
            if m and not os.path.isdir(s):
                slug = m.group(1).removesuffix(".git")
                if slug not in gh_slugs:
                    gh_slugs.append(slug)
                continue
            if os.path.isdir(s):
                _walk_repos(s, 0)
        seen = set()
        out = []
        for rp in local_paths[:40]:
            norm = os.path.normpath(rp)
            if norm.lower() in seen:
                continue
            seen.add(norm.lower())
            name = os.path.basename(norm) or norm
            parent_folder = os.path.basename(os.path.dirname(norm)) or ""
            branch = self._git_ro(norm, ["rev-parse", "--abbrev-ref", "HEAD"]).strip()
            if not branch:
                continue
            status_raw = self._git_ro(norm, ["status", "--porcelain"])
            dirty_count = sum(1 for ln in status_raw.splitlines() if ln.strip())
            log_raw = self._git_ro(norm, ["log", "-n", "8", "--format=%h%x1f%an%x1f%at%x1f%s"])
            commits = []
            for ln in log_raw.splitlines():
                parts = ln.split("\x1f")
                if len(parts) < 4:
                    continue
                sha, author, cts_s, subj = parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3].strip()
                try:
                    cts = float(cts_s)
                except ValueError:
                    cts = 0.0
                age_s = int(max(0, now - cts)) if cts > 0 else None
                commits.append({
                    "sha": sha[:12],
                    "author": self.safe_text(author, 48),
                    "age": age_s,
                    "subject": self.safe_text(subj, 140),
                })
            last = commits[0] if commits else None
            last_age = last["age"] if last else None
            committing_now = bool(dirty_count > 0 or (last_age is not None and last_age <= 7200))
            active = bool(committing_now or (last_age is not None and last_age <= WINDOW_SECS))
            out.append({
                "name": self.safe_text(name, 60),
                "folder": self.safe_text(parent_folder, 60),
                "branch": self.safe_text(branch, 60),
                "dirtyCount": dirty_count,
                "active": active,
                "committingNow": committing_now,
                "lastCommitAge": last_age,
                "lastAuthor": last["author"] if last else "",
                "lastSubject": last["subject"] if last else "",
                "commits": commits,
            })
        for slug in gh_slugs[:10]:
            rec = self._gh_commits(slug, now)
            if rec:
                out.append(rec)
        self._repo_cache = (now, out)
        return out

    def _parse(self, path, st):
        c = self._cache.get(path)
        if not c or c[:2] != (st.st_size, st.st_mtime_ns):
            c = (st.st_size, st.st_mtime_ns, parse_tail(path, st.st_size))
            self._cache[path] = c
        return c[2]

    def _parse_agy(self, path, st):
        c = self._cache.get(path)
        if not c or c[:2] != (st.st_size, st.st_mtime_ns):
            c = (st.st_size, st.st_mtime_ns, parse_agy_tail(path, st.st_size))
            self._cache[path] = c
        return c[2]

    def _resolve_agy_transcript(self, row, aid, agy_source):
        """Resolve an agy session's transcript path from the row dict or self.agy_transcript_path (read-only)."""
        direct = row.get("transcriptPath") or row.get("path")
        if isinstance(direct, str) and direct.strip() and os.path.isfile(direct):
            return _prefer_compact_transcript(direct)
        resolver = self.agy_transcript_path
        if not resolver or not isinstance(aid, str) or not UUID_RE.match(aid):
            return None
        if callable(resolver):
            try:
                p = resolver(agy_source, aid)
            except Exception:  # noqa: BLE001
                return None
            if isinstance(p, str) and p.strip() and os.path.isfile(p):
                return _prefer_compact_transcript(p)
            return None
        if isinstance(resolver, str) and resolver.strip():
            # Accept either a direct brain/ folder (<root>/<id>/.system_generated/logs/...)
            # or a gemini root (<root>/<source_folder>/brain/<id>/.system_generated/logs/...).
            bases = [resolver]
            folder = AGY_SOURCE_FOLDERS.get(agy_source)
            if folder:
                bases.append(os.path.join(resolver, folder, "brain"))
            for base in bases:
                real_base = os.path.realpath(base)
                logs = os.path.join(real_base, aid, ".system_generated", "logs")
                for name in ("transcript.jsonl", "transcript_full.jsonl"):
                    cand = os.path.realpath(os.path.join(logs, name))
                    if cand.startswith(real_base + os.sep) and os.path.isfile(cand):
                        return cand
        return None

    def _recent(self, now):
        found = []
        try:
            projects = list(os.scandir(self.root))
        except OSError:
            return found
        for p in projects:
            try:
                for e in os.scandir(p.path):
                    if e.name.endswith(".jsonl") and UUID_RE.match(e.name[:-6]):
                        st = os.stat(e.path)
                        if st.st_size and now - st.st_mtime <= WINDOW_SECS:
                            found.append((st.st_mtime, e.path, e.name[:-6], p.path, st))
            except OSError:
                continue
        found.sort(key=lambda x: -x[0])
        return found[:MAX_SESSIONS]

    def _subagents(self, pdir, sid, now):
        """(running count, parsed tails) for subagent files written in the last few minutes."""
        running, parsed = 0, []
        try:
            entries = list(os.scandir(os.path.join(pdir, sid, "subagents")))
        except OSError:
            return 0, parsed
        for e in entries:
            if not (e.name.startswith("agent-") and e.name.endswith(".jsonl")):
                continue
            try:
                st = os.stat(e.path)
                if now - st.st_mtime <= 300:
                    parsed.append(self._parse(e.path, st))
                    running += now - st.st_mtime <= WORKING_SECS
            except OSError:
                continue
        return running, parsed

    def snapshot(self, now=None):
        with self._lock:
            now = now or time.time()
            sessions, calls, tokens, files, errors = [], 0, 0, set(), 0
            live_paths = set()
            outcomes = {}
            if self.outcome_map:
                try:
                    outcomes = self.outcome_map() or {}
                except Exception:  # noqa: BLE001
                    errors += 1
            match_repo = self.repo_matcher
            def _match(cwd, name):
                if not match_repo:
                    return ""
                try:
                    return str(match_repo(cwd, name) or "")
                except Exception:  # noqa: BLE001
                    return ""
            for mtime, path, sid, pdir, st in self._recent(now):
                live_paths.add(path)
                try:
                    info = self._parse(path, st)
                    subs, sub_info = self._subagents(pdir, sid, now)
                except Exception:  # noqa: BLE001  one bad file must not blank the page
                    errors += 1
                    continue
                every = [info] + sub_info
                n_calls = sum(1 for i in every for t in i["calls"] if now - t <= RATE_SECS)
                n_tok = sum(v for i in every for t, v in i["tokens"].values() if now - t <= RATE_SECS)
                touched = set().union(*(i["files"] for i in every))
                age = 0 if subs else max(0, now - mtime)
                oc = outcomes.get(sid) or {}
                oc_res = str(oc.get("status") or "")
                oc_commits = int(oc.get("commits") or 0)
                status = status_of(age, info, outcome=oc_res)
                pct, stage = progress_of(status, outcome=oc_res, commits=oc_commits)
                qs, sugs = extract_questions(info, self.safe_text) if status == "needs_you" else ([], [])
                repo_label = self.safe_text(_repo_name(info["cwd"], "unknown", pdir), 60)
                rid = _match(info["cwd"], repo_label)
                calls, tokens = calls + n_calls, tokens + n_tok
                files |= touched
                sessions.append({
                    "id": sid, "source": "claude", "dir": os.path.basename(pdir),
                    "repo": repo_label, "repoId": rid,
                    "title": self.safe_text(re.sub(r"\s+", " ", info["title"] or info["prompt"] or "(untitled)"), 80),
                    "note": self.safe_text(re.sub(r"\s+", " ", info["text"])[-600:], 600),
                    "questions": qs, "suggestions": sugs,
                    "status": status, "age": int(age), "branch": self.safe_text(info["branch"], 60),
                    "prompt": self.safe_text(re.sub(r"\s+", " ", info["prompt"]), 300),
                    "fileNames": sorted({self.safe_text(re.split(r"[\\/]", f)[-1], 60) for f in touched})[:12], "calls": n_calls, "tokens": n_tok,
                    "files": len(touched), "subagents": subs, "tool": ", ".join(info["pending"])[:60],
                    "progress": pct, "stage": stage, "outcome": oc_res, "commits": oc_commits,
                })
            try:
                agy = self.agy_rows()
            except Exception:  # noqa: BLE001
                agy, errors = [], errors + 1
            for r in agy:
                age = now - _ts(r.get("lastActivity"))
                if age > WINDOW_SECS or len(sessions) >= MAX_SESSIONS:
                    continue
                aid = str(r["id"])
                agy_source = r.get("source") or "agy-cli"
                oc = outcomes.get(aid) or {}
                oc_res = str(oc.get("status") or "")
                oc_commits = int(oc.get("commits") or 0)
                st = "working" if age <= WORKING_SECS else ("unfinished" if oc_res in ("uncommitted", "unmerged") else "dormant")
                pct, stage = progress_of(st, outcome=oc_res, commits=oc_commits)
                raw_cwd = str(r.get("cwd") or r.get("project") or "")
                repo_label = self.safe_text(_repo_name(raw_cwd, "agy"), 60)
                rid = _match(raw_cwd, repo_label)
                n_calls, n_tok, touched, a_subs, a_tool, a_note = 0, 0, set(), 0, "", ""
                agy_path = self._resolve_agy_transcript(r, aid, agy_source)
                if agy_path:
                    live_paths.add(agy_path)
                    try:
                        fst = os.stat(agy_path)
                        if fst.st_size > 0:
                            ainfo = self._parse_agy(agy_path, fst)
                            n_calls = sum(1 for t in ainfo["calls"] if t > 0 and now - t <= RATE_SECS)
                            n_tok = sum(v for t, v in ainfo["tokens"].values() if t > 0 and now - t <= RATE_SECS)
                            touched = set(ainfo["files"])
                            if st == "working":
                                a_subs = sum(1 for n in ainfo["pending"] if n in AGY_SUBAGENT_TOOLS)
                                if ainfo["pending"]:
                                    a_tool = self.safe_text(", ".join(ainfo["pending"]), 60)
                                elif ainfo["recent_tools"] and (
                                    ainfo["last"] in ("tool_use", "tool_result")
                                    or (ainfo["last_tool_ts"] > 0 and now - ainfo["last_tool_ts"] <= RATE_SECS)
                                ):
                                    a_tool = self.safe_text(", ".join(ainfo["recent_tools"]), 60)
                            if ainfo["text"]:
                                a_note = self.safe_text(re.sub(r"\s+", " ", ainfo["text"])[-600:], 600)
                    except Exception:  # noqa: BLE001  one bad agy file must not hide the row
                        errors += 1
                calls, tokens = calls + n_calls, tokens + n_tok
                files |= touched
                sessions.append({
                    "id": aid, "source": "agy", "agySource": agy_source,
                    "repo": repo_label, "repoId": rid,
                    "title": self.safe_text(r.get("title") or r.get("firstPrompt") or "(untitled)", 80),
                    "note": a_note, "status": st, "age": int(max(0, age)),
                    "fileNames": sorted({self.safe_text(re.split(r"[\\/]", f)[-1], 60) for f in touched if f})[:12],
                    "calls": n_calls, "tokens": n_tok, "files": len(touched), "subagents": a_subs, "tool": a_tool,
                    "progress": pct, "stage": stage, "outcome": oc_res, "commits": oc_commits,
                })
            if callable(self.extra_rows):
                try:
                    ex_rows = self.extra_rows() or []
                except Exception:  # noqa: BLE001
                    ex_rows, errors = [], errors + 1
                for r in ex_rows:
                    age = now - _ts(r.get("lastActivity"))
                    if age > WINDOW_SECS or len(sessions) >= MAX_SESSIONS:
                        continue
                    eid = str(r.get("id") or "")
                    esrc = str(r.get("source") or "cursor")
                    st = "working" if age <= WORKING_SECS else "dormant"
                    pct, stage = progress_of(st)
                    raw_cwd = str(r.get("cwd") or r.get("project") or "")
                    repo_label = self.safe_text(_repo_name(raw_cwd, esrc), 60)
                    rid = _match(raw_cwd, repo_label)
                    sessions.append({
                        "id": eid, "source": esrc,
                        "repo": repo_label, "repoId": rid,
                        "title": self.safe_text(r.get("title") or r.get("firstPrompt") or "(untitled)", 80),
                        "note": "", "status": st, "age": int(max(0, age)),
                        "fileNames": [], "calls": 0, "tokens": 0, "files": 0, "subagents": 0, "tool": "",
                        "progress": pct, "stage": stage, "outcome": "", "commits": 0,
                    })
            terminals = []
            if self.terminal_rows:
                try:
                    trows = self.terminal_rows() or []
                except Exception:  # noqa: BLE001
                    trows, errors = [], errors + 1
                for t in trows:
                    if not isinstance(t, dict):
                        continue
                    raw_st = str(t.get("status") or "running")
                    created = t.get("created")
                    age = max(0, now - float(created)) if isinstance(created, (int, float)) and created > 0 else 0
                    pid = t.get("pid")
                    terminals.append({
                        "id": str(t.get("id") or ""),
                        "kind": "wrapped" if t.get("wrapped") else "managed",
                        "adapter": self.safe_text(t.get("adapter") or "", 40),
                        "label": self.safe_text(t.get("name") or t.get("label") or t.get("adapter") or "Terminal", 60),
                        "procKind": self.safe_text(t.get("procKind") or "terminal", 20),
                        "repo": self.safe_text(_repo_name(t.get("repoName") or t.get("repo"), "terminals"), 60),
                        "status": _term_status(raw_st),
                        "rawStatus": self.safe_text(raw_st, 24),
                        "age": int(age),
                        "note": self.safe_text(re.sub(r"\s+", " ", str(t.get("waitingPrompt") or "")), 200),
                        "pid": pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None,
                        "exitCode": t.get("exit_code"),
                    })
            if self.external_rows:
                try:
                    erows = self.external_rows() or []
                except Exception:  # noqa: BLE001
                    erows, errors = [], errors + 1
                for e in erows:
                    if not isinstance(e, dict):
                        continue
                    pid = e.get("pid")
                    if not (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0):
                        continue
                    age_s = e.get("ageSecs")
                    terminals.append({
                        "id": "ext-%d" % pid,
                        "kind": "external",
                        "adapter": self.safe_text(e.get("name") or "", 40),
                        "label": self.safe_text(e.get("label") or e.get("name") or "Terminal", 60),
                        "procKind": self.safe_text(e.get("kind") or "shell", 20),
                        "repo": "local terminals",
                        "status": "external",
                        "rawStatus": "external",
                        "age": int(max(0, age_s)) if isinstance(age_s, (int, float)) else 0,
                        "note": self.safe_text(re.sub(r"\s+", " ", str(e.get("title") or "")), 200),
                        "pid": pid,
                        "exitCode": None,
                    })
            self._cache = {p: c for p, c in self._cache.items() if p in live_paths or "subagents" in p}
            replies = {}
            if self.reply_states:
                try:
                    replies = self.reply_states() or {}
                except Exception:  # noqa: BLE001
                    errors += 1
            can_reply = bool(self.can_reply()) if callable(self.can_reply) else bool(shutil.which("claude"))
            repos_act = self._scan_repo_activity(now)
            return {"sessions": sessions, "terminals": terminals, "repos": repos_act, "callsPerMin": calls, "tokensPerMin": tokens,
                    "files": len(files), "skipped": errors, "replies": replies, "canReply": can_reply}


REPLY_MAX_TEXT = 8000
REPLY_MAX_CONCURRENT = 4
REPLY_TIMEOUT = 180
REPLY_RETAIN_SECS = 600


class LiveReplyError(Exception):
    def __init__(self, code, message, status=400, extra=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra or {}


def _find_session_cwd(projects_root, sid):
    """Return the verified transcript's recorded cwd (must exist on disk) for a Claude session UUID, or None."""
    if not (isinstance(sid, str) and UUID_RE.fullmatch(sid)):
        return None
    try:
        projects = list(os.scandir(projects_root))
    except OSError:
        return None
    target_name = sid + ".jsonl"
    for p in projects:
        cand = os.path.join(p.path, target_name)
        if not os.path.isfile(cand):
            continue
        try:
            st = os.stat(cand)
            info = parse_tail(cand, st.st_size)
        except OSError:
            return None
        cwd = str(info.get("cwd") or "").strip()
        if cwd and os.path.isdir(cwd):
            return cwd
        # Fallback: scan the start of the transcript in case the tail had no cwd entry
        try:
            with open(cand, "rb") as fh:
                head = fh.read(64 * 1024).split(b"\n")
            for raw in head:
                try:
                    o = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(o, dict):
                    c2 = str(o.get("cwd") or "").strip()
                    if c2 and os.path.isdir(c2):
                        return c2
        except OSError:
            pass
        return None
    return None


def _default_claude_reply_runner(exe, sid, text, cwd, timeout=REPLY_TIMEOUT):
    """Run `claude --resume <sid> -p` with prompt on stdin in the session's verified folder (no console window)."""
    env = dict(os.environ)
    for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
        env.pop(k, None)
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        [exe, "--resume", sid, "-p"],
        input=text,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        env=env,
        timeout=timeout,
        **kw,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


class LiveReplyManager:
    """Safely send follow-up replies to Claude Code sessions directly from the Live browser panel."""

    def __init__(self, projects_root, safe_text, on_change=None, runner=None, which=None, kill_check=None):
        self.root = projects_root
        self.safe_text = safe_text
        self.on_change = on_change
        self._runner = runner or _default_claude_reply_runner
        self._which = which or shutil.which
        self._kill_check = kill_check
        self._confirms = safety.ConfirmTokens()
        self._lock = threading.Lock()
        self._states = {}  # sid -> dict

    def available(self):
        return bool(self._which("claude"))

    def states(self):
        now = time.time()
        with self._lock:
            stale = [k for k, v in self._states.items()
                     if v.get("status") != "running" and now - float(v.get("finishedAt") or 0) > REPLY_RETAIN_SECS]
            for k in stale:
                del self._states[k]
            return {k: dict(v) for k, v in self._states.items()}

    def _notify(self):
        if callable(self.on_change):
            try:
                self.on_change()
            except Exception:  # noqa: BLE001
                pass

    def submit(self, sid, text, confirm_token=None):
        """Validate, classify, and start a background Claude reply. Returns a JSON-ready dict."""
        if callable(self._kill_check) and self._kill_check():
            raise LiveReplyError("kill_switch", "Kill switch is tripped; reset it before sending replies.", 403)
        sid = str(sid or "").strip().lower()
        if not UUID_RE.fullmatch(sid):
            raise LiveReplyError("bad_session", "Only Claude Code session UUIDs can receive browser replies.", 400)
        if not isinstance(text, str) or not text.strip() or len(text) > REPLY_MAX_TEXT:
            raise LiveReplyError("bad_input", "Message must be non-empty text of at most 8 KB.", 400)
        if confirm_token is not None and not (isinstance(confirm_token, str) and len(confirm_token) <= 200):
            raise LiveReplyError("bad_request", "confirm_token must be a short string.", 400)

        verdict = safety.classify_input(text, "claude")
        level = verdict.get("level")
        reasons = list(verdict.get("reasons") or [])
        if level == "block":
            raise LiveReplyError("blocked", "Paneboard blocked this input.", 403, {"reasons": reasons})
        if level == "confirm":
            if not (confirm_token and self._confirms.redeem(confirm_token, sid, text)):
                tok = self._confirms.issue(sid, text)
                return {
                    "needs_confirm": True,
                    "token": tok,
                    "level": "confirm",
                    "severity": verdict.get("severity") or "medium",
                    "reasons": reasons,
                    "preview": safety.preview(text),
                    "expires_in": int(self._confirms.ttl),
                }

        exe = self._which("claude")
        if not exe:
            raise LiveReplyError("unavailable", "Claude Code CLI (`claude`) was not found on PATH.", 503)
        cwd = _find_session_cwd(self.root, sid)
        if not cwd:
            raise LiveReplyError("not_found", "Could not locate that Claude session's working folder on disk.", 404)

        now = time.time()
        with self._lock:
            cur = self._states.get(sid)
            if cur and cur.get("status") == "running":
                raise LiveReplyError("already_running", "A reply is already running for this session.", 409)
            active_n = sum(1 for v in self._states.values() if v.get("status") == "running")
            if active_n >= REPLY_MAX_CONCURRENT:
                raise LiveReplyError("busy", "Too many replies running at once (%d max). Wait a moment." % REPLY_MAX_CONCURRENT, 429)
            self._states[sid] = {
                "status": "running",
                "sent": self.safe_text(safety.preview(text, 120), 120),
                "reply": "",
                "error": "",
                "startedAt": int(now),
                "finishedAt": 0,
            }
        self._notify()

        def _worker():
            try:
                rc, out, err = self._runner(exe, sid, text, cwd, REPLY_TIMEOUT)
                raw_out = re.sub(r"\r\n?", "\n", safety.redact(out)).strip()
                red_out = self.safe_text(raw_out, 2000)
                red_err = self.safe_text(re.sub(r"\s+", " ", safety.redact(err)).strip(), 320)
                with self._lock:
                    st = self._states.get(sid)
                    if st is not None:
                        if rc == 0:
                            st["status"] = "done"
                            st["reply"] = red_out or "Reply delivered to Claude."
                            st["error"] = ""
                        else:
                            st["status"] = "error"
                            st["error"] = red_err or ("Claude exited with code %d." % rc)
                        st["finishedAt"] = int(time.time())
            except subprocess.TimeoutExpired:
                with self._lock:
                    st = self._states.get(sid)
                    if st is not None:
                        st["status"] = "error"
                        st["error"] = "Claude took longer than %ds (it may still be running in the session)." % REPLY_TIMEOUT
                        st["finishedAt"] = int(time.time())
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    st = self._states.get(sid)
                    if st is not None:
                        st["status"] = "error"
                        st["error"] = self.safe_text("%s: %s" % (type(exc).__name__, exc), 200)
                        st["finishedAt"] = int(time.time())
            finally:
                self._notify()

        threading.Thread(target=_worker, name="pb-live-reply", daemon=True).start()
        return {"ok": True, "queued": True, "sessionId": sid, "status": "running"}
