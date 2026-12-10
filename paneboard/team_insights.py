"""Read-only Engineering Manager & TPM Team Insights aggregator for Paneboard (stdlib only, cross-platform).

Aggregates across tracked local git repositories and in-memory cached Jira issues:
  - Per-contributor commit counts and delivery stage (shipped to prod / in dev / pending merge)
  - Jira-to-commit key linkage AND Jira assignee-to-contributor matching (never makes live Jira calls)
  - Plain-English recent wins and 5 business-readable impact categories per team member

Safety & privacy invariants:
  - 100% read-only: never writes files, never runs mutating or network git commands, never makes live
    Jira HTTP requests (all git calls use `git --no-optional-locks` with stdin=DEVNULL and bounded timeout).
  - Never emits raw email addresses (exposes only sanitized display name and safe short handle without
    `@domain`), never leaks full filesystem paths or secrets, and strips unsafe Jira URLs (allowing only
    `http://` and `https://`).
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import threading
import time
from urllib.parse import urlparse

from . import config
from . import impact_summary
from . import redact_patterns
from . import session_outcomes

DEFAULT_DAYS = 14
MAX_DAYS = 120
DEFAULT_TTL = 60
MAX_REPOS = 10
MAX_COMMITS_PER_REPO = 80
MAX_RECENT_WINS = 8
NAME_CLIP = 80
HANDLE_CLIP = 32
SUMMARY_CLIP = 200
STATUS_CLIP = 60
MAX_URL_LEN = 2048

CATEGORY_LABELS = dict(impact_summary.CATEGORIES)
JIRA_STATUS_CATEGORIES = frozenset({"new", "indeterminate", "done"})

# Raw email patterns (stripped/redacted before any string leaves this module)
_ANGLE_EMAIL_RE = re.compile(r"<[^<>\s]+@[^<>\s]+>")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_AT_HOST_RE = re.compile(r"\b([A-Za-z0-9._%+-]+)@[A-Za-z0-9.-]+\b")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_NON_HANDLE_RE = re.compile(r"[^a-z0-9._-]+")
_NON_WORD_SPACE_RE = re.compile(r"[^a-z0-9]+")
_TZ_COMPACT_RE = re.compile(r"([+-]\d{2})(\d{2})$")


def _clip(text, limit):
    s = (text or "").strip()
    return s if len(s) <= limit else s[: limit - 1] + "\u2026"


def _scrub_emails(text):
    """Remove or redact any raw email addresses so none ever appear in API output."""
    if not isinstance(text, str) or not text:
        return ""
    s = _ANGLE_EMAIL_RE.sub("", text)
    s = _EMAIL_RE.sub("[redacted]", s)
    return s


def _clean_text(text, limit, safe_fn=None):
    """Redact secrets, scrub absolute paths and raw emails, normalize whitespace, and clip."""
    raw = (text or "")[: limit + 2000]
    masked = redact_patterns.mask(raw, "[redacted]")
    if safe_fn is not None:
        masked = safe_fn(masked, limit + 400)
    scrubbed = impact_summary.ABS_PATH_RE.sub("<path>", masked)
    scrubbed = _scrub_emails(scrubbed)
    scrubbed = _CTRL_RE.sub(" ", scrubbed)
    scrubbed = re.sub(r"\s+", " ", scrubbed).strip()
    return _clip(scrubbed, limit)


def _safe_url(raw_url):
    """Allow only clean http:// or https:// URLs with a hostname and no embedded credentials/whitespace."""
    if not isinstance(raw_url, str):
        return ""
    s = raw_url.strip()
    if not s or len(s) > MAX_URL_LEN or "\\" in s or re.search(r"[\s\x00-\x1f\x7f]", s):
        return ""
    try:
        parsed = urlparse(s)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https"):
        return ""
    if not parsed.hostname or "@" in parsed.netloc:
        return ""
    return s


def _parse_iso_ts(value):
    """Parse an ISO-8601 timestamp or numeric epoch into UTC float seconds (Python 3.9+ safe)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    else:
        s = _TZ_COMPACT_RE.sub(r"\1:\2", s)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _extract_email_local(raw_email):
    """Return the safe local handle part before '@' (handling GitHub noreply and +tags), never the domain."""
    if not isinstance(raw_email, str):
        return ""
    s = raw_email.strip().strip("<>").strip()
    if not s or "@" not in s:
        return ""
    local, _, domain = s.partition("@")
    local = local.strip()
    domain = domain.strip().lower()
    if not local:
        return ""
    if domain.endswith("noreply.github.com") and "+" in local:
        local = local.split("+", 1)[1]
    elif "+" in local:
        local = local.split("+", 1)[0]
    return local


def _sanitize_handle(raw):
    """Normalize a handle to lowercase [a-z0-9._-] with no '@domain' and bounded length."""
    if not isinstance(raw, str):
        return ""
    s = raw.strip().strip("<>").strip()
    if "@" in s:
        s = _extract_email_local(s) or s.split("@", 1)[0]
    s = redact_patterns.mask(s, "")
    s = impact_summary.ABS_PATH_RE.sub("", s)
    s = _NON_HANDLE_RE.sub(".", s.lower()).strip("._-")
    s = re.sub(r"\.{2,}", ".", s)
    return s[:HANDLE_CLIP]


def _sanitize_display_name(raw_name, fallback_handle="", safe_fn=None):
    """Return a clean display name with emails, secrets, and absolute paths removed."""
    s = raw_name if isinstance(raw_name, str) else ""
    s = _ANGLE_EMAIL_RE.sub("", s).strip()
    # If the display name itself is an email address, keep only its safe local part.
    if "@" in s and " " not in s:
        s = _extract_email_local(s) or s.split("@", 1)[0]
    else:
        s = _AT_HOST_RE.sub(lambda m: m.group(1), s)
    cleaned = _clean_text(s, NAME_CLIP, safe_fn=safe_fn)
    if cleaned and cleaned != "[redacted]":
        return cleaned
    if fallback_handle:
        return fallback_handle[:NAME_CLIP]
    return "Unknown contributor"


def _norm_name(name):
    """Case-insensitive normalized name for matching contributors across git and Jira."""
    if not isinstance(name, str) or not name:
        return ""
    return _NON_WORD_SPACE_RE.sub(" ", name.lower()).strip()


def _compact_token(text):
    """Alphanumeric-only lowercase key (e.g. 'Alex Rivera' == 'alex.rivera' -> 'alexrivera')."""
    if not isinstance(text, str) or not text:
        return ""
    return _NON_WORD_SPACE_RE.sub("", text.lower())


def _extract_jira_assignee(issue):
    """Extract (raw_name, raw_email) from a cached Jira issue's assignee field (string or dict)."""
    if not isinstance(issue, dict):
        return "", ""
    assignee = issue.get("assignee")
    if isinstance(assignee, str) and assignee.strip():
        val = assignee.strip()
        if "@" in val and " " not in val:
            return val, val
        return val, ""
    if isinstance(assignee, dict):
        name = ""
        for key in ("displayName", "name", "username", "handle"):
            v = assignee.get(key)
            if isinstance(v, str) and v.strip():
                name = v.strip()
                break
        email = ""
        for key in ("emailAddress", "email"):
            v = assignee.get(key)
            if isinstance(v, str) and v.strip():
                email = v.strip()
                break
        if name or email:
            return name or email, email
    for fallback_key in ("assigneeName", "assigneeDisplayName"):
        v = issue.get(fallback_key)
        if isinstance(v, str) and v.strip():
            return v.strip(), (v.strip() if "@" in v and " " not in v.strip() else "")
    return "", ""


def _sanitize_jira_issue(issue, safe_fn=None):
    """Return a contract-compliant, sanitized Jira issue dict (never leaks paths/secrets/unsafe URLs)."""
    key = str(issue.get("key") or "").strip().upper()
    summary = _clean_text(str(issue.get("summary") or ""), SUMMARY_CLIP, safe_fn=safe_fn)
    status = _clean_text(str(issue.get("status") or ""), STATUS_CLIP, safe_fn=safe_fn)
    raw_cat = str(issue.get("statusCategory") or "").strip().lower()
    status_cat = raw_cat if raw_cat in JIRA_STATUS_CATEGORIES else ""
    url = _safe_url(issue.get("url"))
    return {
        "key": key,
        "summary": summary,
        "status": status,
        "statusCategory": status_cat,
        "url": url,
    }


def _repo_recent_mtime(repo_path):
    """Fast stat-only recency score via .git/logs/HEAD without spawning git."""
    best = 0.0
    for rel in (".git/logs/HEAD", ".git/HEAD", ".git", ""):
        cand = os.path.join(repo_path, rel) if rel else repo_path
        try:
            mt = os.stat(cand).st_mtime
            if mt > best:
                best = mt
        except OSError:
            continue
    return best


def _select_active_repos(repos, cap=MAX_REPOS):
    """Deduplicate valid local git repos and cap to the top `cap` most recently modified repos."""
    seen_ids = set()
    valid = []
    for raw_path in repos or ():
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        rid = session_outcomes.repo_id_for(raw_path)
        if not rid or rid in seen_ids:
            continue
        seen_ids.add(rid)
        repo_name = session_outcomes.path_basename(raw_path)
        if not repo_name or not os.path.isdir(raw_path):
            continue
        if not os.path.exists(os.path.join(raw_path, ".git")):
            continue
        valid.append((raw_path, repo_name))
    if len(valid) > cap:
        valid.sort(key=lambda pair: _repo_recent_mtime(pair[0]), reverse=True)
        valid = valid[:cap]
    return valid


def _scan_one_repo(raw_path, repo_name, cutoff_ts, outcomes_cfg, jira_index, safe_fn=None):
    """Read-only git log scan for a single repository (<= MAX_COMMITS_PER_REPO non-merge commits)."""
    insp = session_outcomes._RepoGitInspector(
        raw_path, repo_name, outcomes_cfg, safe_fn=safe_fn, scan_cutoff=cutoff_ts
    )
    if not insp.is_git_repo():
        return []

    insp._ensure_refs()
    log_refs = []
    seen_refs = set()
    for ref in ["HEAD"] + list(insp.prod_refs) + list(insp.dev_refs):
        if ref and ref not in seen_refs:
            seen_refs.add(ref)
            log_refs.append(ref)

    rc, out = session_outcomes._run_git(
        raw_path,
        [
            "log",
            "--branches",
            *log_refs,
            "--no-merges",
            "--after=" + session_outcomes._git_iso(cutoff_ts),
            "-n",
            str(MAX_COMMITS_PER_REPO),
            "--format=%H%x1f%ct%x1f%an%x1f%ae%x1f%D%x1f%s",
        ],
    )
    if rc != 0 or not out:
        return []

    commits = []
    seen_shas = set()
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\x1f", 5)
        if len(parts) < 6:
            continue
        full_sha = parts[0].strip().lower()
        if not session_outcomes.FULL_SHA_RE.match(full_sha) or full_sha in seen_shas:
            continue
        try:
            commit_ts = float(parts[1].strip())
        except ValueError:
            continue
        if commit_ts < cutoff_ts:
            continue
        seen_shas.add(full_sha)

        raw_name, raw_email, raw_dec, raw_subj = parts[2], parts[3], parts[4], parts[5]
        subj_clean = _clean_text(raw_subj, session_outcomes.SUBJECT_CLIP, safe_fn=safe_fn)
        insp._commit_ts[full_sha] = commit_ts
        decs = insp._parse_decorations(raw_dec)
        if decs:
            insp._commit_decorations[full_sha] = decs
        cres, cbranches, _ = insp.resolve_commit(full_sha, skip_branch_lookup=True)
        if cres not in ("in_prod", "in_dev", "unmerged"):
            cres = "unmerged"

        jira_keys = session_outcomes.extract_jira_keys(subj_clean, *cbranches)
        first_jira_summary = ""
        for jk in jira_keys:
            hit = jira_index.get(jk.upper())
            if hit and hit.get("summary"):
                first_jira_summary = _clean_text(str(hit.get("summary") or ""), SUMMARY_CLIP, safe_fn=safe_fn)
                break

        cat_id = impact_summary.categorize_deliverable(
            subject=subj_clean,
            problem="",
            branch=cbranches[0] if cbranches else "",
            jira_summary=first_jira_summary,
        )
        raw_headline = impact_summary.format_headline(
            subj_clean or first_jira_summary or "Repository update",
            safe_fn=safe_fn,
        )
        title = _clean_text(raw_headline, impact_summary.HEADLINE_CLIP, safe_fn=safe_fn) or "Repository update"

        commits.append({
            "fullSha": full_sha,
            "sha": full_sha[:7],
            "ts": commit_ts,
            "updatedAt": session_outcomes._iso(commit_ts),
            "rawName": raw_name,
            "rawEmail": raw_email,
            "repo": repo_name,
            "resolution": cres,
            "stageLabel": impact_summary.STAGE_LABELS.get(cres, "In progress"),
            "jiraKeys": jira_keys,
            "catId": cat_id,
            "category": CATEGORY_LABELS.get(cat_id, "New Features"),
            "title": title,
        })
    return commits


def _win_score(commit):
    """Score a commit so highest-impact, non-trivial wins surface first."""
    title = commit["title"]
    score = (
        impact_summary._STAGE_IMPACT_WEIGHT.get(commit["resolution"], 2)
        + impact_summary._CAT_IMPACT_WEIGHT.get(commit["catId"], 6)
        + (4 if commit["jiraKeys"] else 0)
    )
    if impact_summary._TRIVIAL_IMPACT_RE.match(title) or len(title) < 18:
        score -= 25
    return score


class _MemberAccumulator:
    """In-memory per-contributor aggregator (emails are kept strictly for dedup, never emitted)."""

    __slots__ = (
        "name",
        "handle",
        "email_keys",
        "norm_names",
        "compact_keys",
        "handles",
        "sources",
        "commits",
        "shipped_prod",
        "in_dev",
        "pending_merge",
        "repo_counts",
        "jira_keys",
        "jira_keys_seen",
        "jira_issues",
        "jira_issues_seen",
        "categories",
        "last_ts",
    )

    def __init__(self, name, handle):
        self.name = name
        self.handle = handle
        self.email_keys = set()
        self.norm_names = set()
        self.compact_keys = set()
        self.handles = set()
        self.sources = set()
        self.commits = []
        self.shipped_prod = 0
        self.in_dev = 0
        self.pending_merge = 0
        self.repo_counts = {}
        self.jira_keys = []
        self.jira_keys_seen = set()
        self.jira_issues = []
        self.jira_issues_seen = set()
        self.categories = {cid: 0 for cid, _ in impact_summary.CATEGORIES}
        self.last_ts = 0.0

    def register_identity(self, name, handle, email_key=""):
        if name and name != "Unknown contributor":
            # Prefer a richer display name (e.g. "Alex Rivera" over "Alex" or "alex")
            cur_has_space = " " in self.name
            new_has_space = " " in name
            if (
                self.name == "Unknown contributor"
                or (new_has_space and not cur_has_space)
                or (new_has_space == cur_has_space and len(name) > len(self.name))
            ):
                self.name = name
            nn = _norm_name(name)
            if nn:
                self.norm_names.add(nn)
                ck = _compact_token(nn)
                if len(ck) >= 4:
                    self.compact_keys.add(ck)
        if handle:
            if not self.handle or (len(handle) < len(self.handle) and "." not in handle and "." in self.handle):
                self.handle = handle
            self.handles.add(handle)
            ck = _compact_token(handle)
            if len(ck) >= 4:
                self.compact_keys.add(ck)
        if email_key:
            self.email_keys.add(email_key)

    def add_jira_key(self, key):
        k = (key or "").strip().upper()
        if k and k not in self.jira_keys_seen:
            self.jira_keys_seen.add(k)
            self.jira_keys.append(k)

    def add_jira_issue(self, sanitized_issue, updated_ts=None):
        key = sanitized_issue["key"]
        if not key:
            return
        self.add_jira_key(key)
        self.sources.add("jira")
        if key not in self.jira_issues_seen:
            self.jira_issues_seen.add(key)
            self.jira_issues.append(sanitized_issue)
        if updated_ts is not None and updated_ts > self.last_ts:
            self.last_ts = updated_ts


class _MemberRegistry:
    """Deduplicates contributors across git commits and Jira assignees without leaking emails."""

    def __init__(self, safe_fn=None):
        self.safe_fn = safe_fn
        self.members = []
        self._by_email = {}
        self._by_norm_name = {}
        self._by_handle = {}
        self._by_compact = {}

    def _index_member(self, m):
        for ek in m.email_keys:
            self._by_email.setdefault(ek, m)
        for nn in m.norm_names:
            self._by_norm_name.setdefault(nn, m)
        for h in m.handles:
            self._by_handle.setdefault(h, m)
        for ck in m.compact_keys:
            self._by_compact.setdefault(ck, m)

    def _find(self, name, handle, email_key):
        if email_key and email_key in self._by_email:
            return self._by_email[email_key]
        nn = _norm_name(name)
        if nn and nn in self._by_norm_name:
            return self._by_norm_name[nn]
        if handle and handle in self._by_handle:
            # Avoid merging two clearly different full names that share a generic short handle
            cand = self._by_handle[handle]
            if not nn or not cand.norm_names or nn in cand.norm_names or " " not in nn:
                return cand
        for raw_tok in (nn, handle):
            ck = _compact_token(raw_tok)
            if len(ck) >= 4 and ck in self._by_compact:
                return self._by_compact[ck]
        if nn and " " not in nn and nn in self._by_handle:
            return self._by_handle[nn]
        if handle and handle in self._by_norm_name:
            return self._by_norm_name[handle]
        return None

    def get_or_create(self, raw_name, raw_email=""):
        email_key = ""
        if isinstance(raw_email, str) and "@" in raw_email.strip():
            email_key = raw_email.strip().strip("<>").lower()

        handle_from_email = _sanitize_handle(_extract_email_local(raw_email)) if raw_email else ""
        name = _sanitize_display_name(raw_name, fallback_handle=handle_from_email, safe_fn=self.safe_fn)
        handle = handle_from_email or _sanitize_handle(name) or "contributor"

        m = self._find(name, handle, email_key)
        if m is None:
            m = _MemberAccumulator(name, handle)
            self.members.append(m)
        m.register_identity(name, handle, email_key=email_key)
        self._index_member(m)
        return m


class TeamInsights:
    """Read-only Manager & TPM Team Insights aggregator with thread-safe TTL caching."""

    def __init__(self, repos=(), outcomes_cfg=None, safe_text=None, ttl=DEFAULT_TTL):
        self.repos = list(repos or [])
        self.outcomes_cfg = outcomes_cfg if isinstance(outcomes_cfg, dict) else config.default_outcomes()
        self.safe_text = safe_text
        self.ttl = ttl
        self._lock = threading.Lock()
        self._cache = {}

    def build(self, days=DEFAULT_DAYS, repos=None, outcomes_cfg=None, jira_issues=None, now=None):
        """Build the Manager & TPM Team Insights payload for the last `days` (1..120)."""
        days = max(1, min(MAX_DAYS, int(days)))
        repo_list = self.repos if repos is None else list(repos)
        ocfg = self.outcomes_cfg if outcomes_cfg is None else outcomes_cfg
        now_ts = time.time() if now is None else float(now)
        cutoff_ts = now_ts - days * 86400

        jira_list = session_outcomes._normalize_jira_issues(jira_issues)
        jira_index = {it["key"].strip().upper(): it for it in jira_list}
        jira_sanitized = {k: _sanitize_jira_issue(v, safe_fn=self.safe_text) for k, v in jira_index.items()}

        active_repos = _select_active_repos(repo_list, cap=MAX_REPOS)
        repo_results = []
        if len(active_repos) > 1:
            workers = min(4, len(active_repos))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [
                    ex.submit(_scan_one_repo, rp, rn, cutoff_ts, ocfg, jira_index, self.safe_text)
                    for rp, rn in active_repos
                ]
                for fut in futs:
                    try:
                        repo_results.append(fut.result())
                    except Exception:  # noqa: BLE001
                        repo_results.append([])
        elif len(active_repos) == 1:
            rp, rn = active_repos[0]
            repo_results.append(_scan_one_repo(rp, rn, cutoff_ts, ocfg, jira_index, self.safe_text))

        registry = _MemberRegistry(safe_fn=self.safe_text)
        active_repo_names = set()
        total_commits = 0

        for commits in repo_results:
            for c in commits:
                member = registry.get_or_create(c["rawName"], c["rawEmail"])
                member.sources.add("git")
                member.commits.append(c)
                total_commits += 1
                active_repo_names.add(c["repo"])
                member.repo_counts[c["repo"]] = member.repo_counts.get(c["repo"], 0) + 1
                if c["resolution"] == "in_prod":
                    member.shipped_prod += 1
                elif c["resolution"] == "in_dev":
                    member.in_dev += 1
                else:
                    member.pending_merge += 1
                cat_id = c["catId"]
                if cat_id in member.categories:
                    member.categories[cat_id] += 1
                if c["ts"] > member.last_ts:
                    member.last_ts = c["ts"]
                for jk in c["jiraKeys"]:
                    member.add_jira_key(jk)
                    san = jira_sanitized.get(jk.upper())
                    if san is not None:
                        member.add_jira_issue(san)

        # Match cached Jira issues by assignee (name/handle/email) to existing or Jira-only members.
        for raw_issue in jira_list:
            key = raw_issue["key"].strip().upper()
            san = jira_sanitized.get(key)
            if san is None:
                continue
            a_name, a_email = _extract_jira_assignee(raw_issue)
            if not a_name and not a_email:
                continue
            member = registry.get_or_create(a_name, a_email)
            updated_ts = _parse_iso_ts(raw_issue.get("updated"))
            member.add_jira_issue(san, updated_ts=updated_ts)

        used_ids = set()
        all_jira_keys = set()
        members_out = []

        # Sort contributors: most commits first, then most Jira issues, most recent activity, then name.
        registry.members.sort(
            key=lambda m: (-len(m.commits), -len(m.jira_issues), -m.last_ts, m.name.lower())
        )

        for m in registry.members:
            canon = _norm_name(m.name) or m.handle or "contributor"
            mid = "m_" + hashlib.sha256(canon.encode("utf-8")).hexdigest()[:8]
            suffix = 2
            while mid in used_ids:
                mid = "m_" + hashlib.sha256(("%s#%d" % (canon, suffix)).encode("utf-8")).hexdigest()[:8]
                suffix += 1
            used_ids.add(mid)

            repos_sorted = [
                r for r, _cnt in sorted(m.repo_counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))
            ]
            ranked_commits = sorted(m.commits, key=lambda c: (_win_score(c), c["ts"]), reverse=True)
            recent_wins = [
                {
                    "title": c["title"],
                    "repo": c["repo"],
                    "sha": c["sha"],
                    "stageLabel": c["stageLabel"],
                    "resolution": c["resolution"],
                    "jiraKey": c["jiraKeys"][0] if c["jiraKeys"] else None,
                    "category": c["category"],
                    "updatedAt": c["updatedAt"],
                }
                for c in ranked_commits[:MAX_RECENT_WINS]
            ]

            sources_ordered = [src for src in ("git", "jira") if src in m.sources]
            all_jira_keys.update(m.jira_keys)

            members_out.append({
                "id": mid,
                "name": m.name,
                "handle": m.handle,
                "sources": sources_ordered,
                "commitsCount": len(m.commits),
                "shippedProd": m.shipped_prod,
                "inDev": m.in_dev,
                "pendingMerge": m.pending_merge,
                "repos": repos_sorted,
                "jiraKeys": list(m.jira_keys),
                "jiraIssues": list(m.jira_issues),
                "recentWins": recent_wins,
                "categories": dict(m.categories),
                "lastActiveAt": session_outcomes._iso(m.last_ts) if m.last_ts > 0 else "",
            })

        return {
            "generatedAt": datetime.fromtimestamp(now_ts, timezone.utc).isoformat(timespec="seconds"),
            "days": days,
            "summary": {
                "membersCount": len(members_out),
                "totalCommits": total_commits,
                "jiraLinkedCount": len(all_jira_keys),
                "activeReposCount": len(active_repo_names),
            },
            "members": members_out,
        }

    def get(self, days=DEFAULT_DAYS, refresh=False, repos=None, outcomes_cfg=None, jira_issues=None):
        """Cached Team Insights lookup (TTL seconds); refresh=True bypasses the cache."""
        days = max(1, min(MAX_DAYS, int(days)))
        repo_list = self.repos if repos is None else list(repos)
        ocfg = self.outcomes_cfg if outcomes_cfg is None else outcomes_cfg
        jira_list = session_outcomes._normalize_jira_issues(jira_issues)
        jira_fp = tuple(
            (
                it["key"],
                it.get("status") or "",
                it.get("statusCategory") or "",
                it.get("summary") or "",
                it.get("url") or "",
                _extract_jira_assignee(it),
            )
            for it in jira_list
        )
        cfg_key = json.dumps(ocfg, sort_keys=True)
        key = (days, tuple(repo_list), cfg_key, jira_fp)

        with self._lock:
            hit = self._cache.get(key)
            if not refresh and hit and (time.time() - hit[0]) < self.ttl:
                return hit[1]
            data = self.build(
                days=days,
                repos=repo_list,
                outcomes_cfg=ocfg,
                jira_issues=jira_list,
            )
            if len(self._cache) > 16:
                self._cache.clear()
            self._cache[key] = (time.time(), data)
            return data
