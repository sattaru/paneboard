"""Read-only on-demand Repo Insights analyzer for Paneboard (stdlib only, cross-platform).

Accepts any of:
  - a local git repository path (e.g. C:/code/acme/web-app)
  - a local folder containing one or more git repositories (e.g. C:/code/acme)
  - a git URL or GitHub owner/repo slug (e.g. https://github.com/owner/repo or owner/repo)

Returns:
  - Contributors ("who made check-ins"): commits, share %, +lines/-lines, files touched, active days, main/branch counts
  - Value features & category breakdown (New Features, Bug Fixes, UI/UX, SEO & Marketing, Performance, Security, CI/CD, Refactor)
  - Code metrics: weekly cadence, top hotspot files & areas, recent commits
  - Optional GitHub PRs & CI check runs via read-only `gh` CLI when a GitHub remote is present

Safety & privacy invariants:
  - 100% read-only: never writes files, never clones/fetches/mutates git state, never runs shell=True.
  - All git calls use `git --no-optional-locks` with stdin=DEVNULL, CREATE_NO_WINDOW on Windows, and bounded timeouts.
  - Scrubs raw emails and masks secret patterns before returning any text.
"""
import collections
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
import re
import shutil
import subprocess

from . import pathcheck
from . import redact_patterns

MAX_COMMITS = 400
MAX_SUBDIR_SCAN = 25
GIT_TIMEOUT = 20
GH_TIMEOUT = 10

_GITHUB_URL_RE = re.compile(
    r"^(?:https?://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([A-Za-z0-9._-]{1,100})/([A-Za-z0-9._-]{1,100})(?:\.git)?/?$"
)
_GITHUB_SLUG_RE = re.compile(r"^([A-Za-z0-9._-]{1,100})/([A-Za-z0-9._-]{1,100})$")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_ANGLE_EMAIL_RE = re.compile(r"<[^<>\s]+@[^<>\s]+>")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_CATEGORY_ORDER = (
    ("features", "New Features", "accent"),
    ("fixes", "Bug Fixes & Stability", "rose"),
    ("ui_ux", "UI/UX & Content", "violet"),
    ("seo_mkt", "SEO & Marketing", "amber"),
    ("perf", "Performance", "mint"),
    ("security", "Security & Auth", "rose"),
    ("cicd", "CI/CD & Infra", "accent"),
    ("refactor", "Tests, Docs & Refactor", "muted"),
    ("general", "General", "muted"),
)
_CATEGORY_META = {cid: (label, tone) for cid, label, tone in _CATEGORY_ORDER}


class RepoInsightsError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _clean(text, limit=200):
    raw = str(text or "")[: limit + 1000]
    s = redact_patterns.mask(raw, "[redacted]")
    s = _ANGLE_EMAIL_RE.sub("", s)
    s = _EMAIL_RE.sub("[redacted]", s)
    s = _CTRL_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= limit else s[: limit - 1] + "\u2026"


def _author_key(name):
    k = _NON_ALNUM_RE.sub("", str(name or "").lower())
    return k or "unknown"


def _run(argv, cwd=None, timeout=GIT_TIMEOUT):
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        p = subprocess.run(
            list(argv),
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **kw,
        )
        return p.returncode, p.stdout or "", p.stderr or ""
    except (OSError, subprocess.SubprocessError):
        return 1, "", ""


def _git(repo, *args):
    rc, out, _ = _run(["git", "--no-optional-locks", "-C", repo, *args], timeout=GIT_TIMEOUT)
    return rc, out.strip()


def parse_github_slug(raw):
    """Return 'owner/repo' if raw is a GitHub URL or owner/repo slug, else ''."""
    s = str(raw or "").strip()
    if not s or len(s) > 300:
        return ""
    m = _GITHUB_URL_RE.match(s)
    if m:
        owner, repo = m.group(1), m.group(2)
        if repo.endswith(".git"):
            repo = repo[:-4]
        return "%s/%s" % (owner, repo)
    if "\\" not in s and ":" not in s and not s.startswith(("/", ".", "~")):
        m2 = _GITHUB_SLUG_RE.match(s)
        if m2:
            owner, repo = m2.group(1), m2.group(2)
            if repo.endswith(".git"):
                repo = repo[:-4]
            return "%s/%s" % (owner, repo)
    return ""


def _remote_github_slug(repo_path):
    rc, out = _git(repo_path, "remote", "get-url", "origin")
    if rc == 0 and out:
        slug = parse_github_slug(out)
        if slug:
            return slug
    return ""


def resolve_target(target, known_repos=None):
    """Resolve a user-supplied repo path, parent folder, or git URL/slug into (local_repos[], github_slug).

    For a parent folder like C:\\code\\acme, detects immediate child git repos BEFORE
    walking up to an unrelated ancestor repo.
    """
    raw = str(target or "").strip().strip('"').strip("'")
    if not raw or len(raw) > 500:
        raise RepoInsightsError("bad_request", "Enter a local repo path, folder, or GitHub URL / owner/repo.")
    # UNC / device / control-char paths are refused before ANY exists/isdir/git call (no SMB lookups).
    try:
        pathcheck.check_local_path(raw)
        local_ok = True
    except pathcheck.UnsafePath as e:
        if e.code != "sensitive_path":
            raise RepoInsightsError("bad_request", e.message) from None
        local_ok = False

    # 1. Check if it's a GitHub URL or owner/repo slug
    slug = parse_github_slug(raw)
    if slug and not (local_ok and os.path.exists(os.path.expanduser(raw))):
        matched = []
        target_name = slug.split("/", 1)[1].lower()
        for kp in (known_repos or ()):
            if not kp or not os.path.isdir(kp):
                continue
            rslug = _remote_github_slug(kp)
            if rslug and rslug.lower() == slug.lower():
                matched.append(kp)
                break
        if not matched:
            for kp in (known_repos or ()):
                if kp and os.path.isdir(kp) and os.path.basename(os.path.normpath(kp)).lower() == target_name:
                    rslug = _remote_github_slug(kp)
                    if not rslug or rslug.lower() == slug.lower():
                        matched.append(kp)
                        break
        return matched, slug

    # 2. Local path / folder resolution
    if not local_ok:
        raise RepoInsightsError("bad_request", "That folder holds system or credential files, or is a drive root, and is not allowed.")
    expanded = os.path.abspath(os.path.expanduser(raw))
    if not os.path.exists(expanded):
        raise RepoInsightsError("not_found", "That path was not found on this machine.", 404)
    if os.path.isfile(expanded):
        expanded = os.path.dirname(expanded)
    if not os.path.isdir(expanded):
        raise RepoInsightsError("not_found", "That path is not a folder.", 404)

    # 2a. Exact repo root (.git directly inside this folder)
    if os.path.exists(os.path.join(expanded, ".git")):
        return [expanded], _remote_github_slug(expanded)

    # 2b. Parent folder containing one or more git repos (scan 1 level deep, up to MAX_SUBDIR_SCAN)
    child_repos = []
    try:
        entries = sorted(os.scandir(expanded), key=lambda e: e.name.lower())
    except OSError:
        entries = []
    scanned = 0
    for e in entries:
        if scanned >= MAX_SUBDIR_SCAN:
            break
        if not e.is_dir(follow_symlinks=False) or e.name.startswith("."):
            continue
        scanned += 1
        if os.path.exists(os.path.join(e.path, ".git")):
            child_repos.append(e.path)
    if child_repos:
        gh_slug = _remote_github_slug(child_repos[0]) if len(child_repos) == 1 else ""
        return child_repos[:10], gh_slug

    # 2c. Subdirectory inside an existing git repo (e.g. C:\Repo\myrepo\src)
    rc, top = _git(expanded, "rev-parse", "--show-toplevel")
    if rc == 0 and top and os.path.isdir(top):
        return [os.path.normpath(top)], _remote_github_slug(top)

    raise RepoInsightsError("not_a_repo", "No git repository was found at or inside that folder.", 400)


def classify_commit(subject):
    """Classify a commit subject into a business-readable value category id."""
    s = str(subject or "").strip().lower()
    if re.search(r"\b(seo|meta|sitemap|robots|og:|marketing|blog|analytics|gtag|utm|social|json-ld|schema)\b", s):
        return "seo_mkt"
    if re.search(r"\b(sec|auth|csrf|xss|csp|rbac|permission|token|secret|encrypt|vuln|audit|guard|oauth|jwt)\b", s):
        return "security"
    if re.search(r"\b(perf|cache|optim|speed|lazy|fast|latency|bundle|index|mem|cwv|lcp|cls|webp)\b", s):
        return "perf"
    if re.search(r"\b(ci|cd|deploy|docker|workflow|github|action|vercel|netlify|build|pipeline|release|infra|env|regression)\b", s):
        return "cicd"
    if re.search(r"^(fix|bug|hotfix|patch)\b|\b(fix|fixed|bug|error|crash|broken|revert|defect|repair)\b", s):
        return "fixes"
    if re.search(r"^(feat|add|implement|create|build|new|enable|include|launch)\b|\b(feature|page|dashboard|modal|form|search|filter|export|import|stripe|payment|email|chat|ai|api|admin|partner|sponsor|calendar|faq|cta)\b", s):
        return "features"
    if re.search(r"^(style|polish|content)\b|\b(ui|ux|style|css|theme|layout|responsive|mobile|design|polish|copy|font|color|logo|image|hero|nav|footer|a11y|wcag|contrast)\b", s):
        return "ui_ux"
    if re.search(r"^(test|docs|chore|refactor|lint|fmt|merge|initial)\b", s):
        return "refactor"
    return "general"


def _analyze_local_repo(repo_path, days, known_slug=None):
    """Inspect a single local git repo read-only and return structured metrics."""
    name = _clean(os.path.basename(os.path.normpath(repo_path)) or "repo", 80)
    _, cur_branch = _git(repo_path, "branch", "--show-current")

    # Determine main/prod branch commit set in one ref lookup instead of 4 sequential spawns
    main_ref = "HEAD"
    rc_refs, refs_out = _git(
        repo_path, "for-each-ref", "--format=%(refname:short)",
        "refs/heads/main", "refs/heads/master",
        "refs/remotes/origin/main", "refs/remotes/origin/master",
    )
    if rc_refs == 0 and refs_out:
        found = set(refs_out.splitlines())
        for cand in ("main", "master", "origin/main", "origin/master"):
            if cand in found:
                main_ref = cand
                break
    _, main_raw = _git(repo_path, "rev-list", main_ref)
    main_lines = main_raw.splitlines() if main_raw else []
    main_set = set(main_lines)
    total_head_count = len(main_lines)

    log_args = ["log", "--all", "--no-merges", "--format=COMMIT|%H|%h|%aI|%an|%s", "--numstat", "-n", str(MAX_COMMITS)]
    if days and days > 0:
        log_args.append("--since=%d days ago" % int(days))
    rc, raw = _git(repo_path, *log_args)
    commits = []
    if rc == 0 and raw:
        cur = None
        for line in raw.splitlines():
            if line.startswith("COMMIT|"):
                if cur:
                    commits.append(cur)
                parts = line.split("|", 5)
                if len(parts) < 6:
                    cur = None
                    continue
                cur = {
                    "sha": parts[1],
                    "short": parts[2][:10],
                    "date": parts[3],
                    "author": _clean(parts[4], 60) or "Unknown",
                    "subject": _clean(parts[5], 160),
                    "add": 0,
                    "del": 0,
                    "files": [],
                    "inMain": parts[1] in main_set,
                    "repo": name,
                }
            elif cur is not None and "\t" in line:
                parts = line.split("\t", 2)
                if len(parts) == 3:
                    a, d, f = parts
                    if a.isdigit():
                        cur["add"] += int(a)
                    if d.isdigit():
                        cur["del"] += int(d)
                    if f:
                        cur["files"].append(_clean(f, 140))
        if cur:
            commits.append(cur)

    return {
        "name": name,
        "branch": _clean(cur_branch or main_ref, 60),
        "mainRef": _clean(main_ref, 40),
        "totalHeadCommits": total_head_count or len(commits),
        "githubSlug": known_slug if known_slug is not None else _remote_github_slug(repo_path),
        "commits": commits,
    }


def _fetch_github_extras(slug, gh_runner=None):
    """Best-effort read-only GitHub PRs and CI check runs via `gh` CLI (parallel). Never raises."""
    if not slug:
        return {"prs": [], "checks": [], "remoteCommits": [], "available": False}
    exe = shutil.which("gh") if gh_runner is None else "gh"
    if not exe:
        return {"prs": [], "checks": [], "remoteCommits": [], "available": False}

    def run_gh(*args):
        if gh_runner is not None:
            return gh_runner(args)
        rc, out, _ = _run([exe, *args], timeout=GH_TIMEOUT)
        return rc, out

    pr_args = (
        "pr", "list", "-R", slug, "--state", "all", "--limit", "20",
        "--json", "number,title,state,author,createdAt,mergedAt,baseRefName",
    )
    run_args = (
        "run", "list", "-R", slug, "--limit", "15",
        "--json", "name,status,conclusion,headBranch,event,createdAt,displayTitle",
    )
    if gh_runner is not None:
        rc, out = run_gh(*pr_args)
        rc2, out2 = run_gh(*run_args)
    else:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_pr = pool.submit(run_gh, *pr_args)
            f_run = pool.submit(run_gh, *run_args)
            rc, out = f_pr.result()
            rc2, out2 = f_run.result()

    prs, checks = [], []
    if rc == 0 and out.strip():
        try:
            for item in json.loads(out):
                if not isinstance(item, dict):
                    continue
                au = item.get("author") or {}
                prs.append({
                    "number": int(item.get("number") or 0),
                    "title": _clean(item.get("title"), 150),
                    "state": _clean(item.get("state"), 20).upper(),
                    "author": _clean(au.get("name") or au.get("login") or "Unknown", 60),
                    "createdAt": str(item.get("createdAt") or "")[:19],
                    "mergedAt": str(item.get("mergedAt") or "")[:19],
                    "base": _clean(item.get("baseRefName"), 40),
                })
        except ValueError:
            pass

    if rc2 == 0 and out2.strip():
        try:
            for item in json.loads(out2):
                if not isinstance(item, dict):
                    continue
                checks.append({
                    "name": _clean(item.get("name"), 80),
                    "title": _clean(item.get("displayTitle"), 120),
                    "status": _clean(item.get("status"), 20).lower(),
                    "conclusion": _clean(item.get("conclusion") or item.get("status"), 20).lower(),
                    "branch": _clean(item.get("headBranch"), 50),
                    "event": _clean(item.get("event"), 24),
                    "createdAt": str(item.get("createdAt") or "")[:19],
                })
        except ValueError:
            pass

    return {"prs": prs, "checks": checks, "available": bool(prs or checks or rc == 0 or rc2 == 0)}


def _fetch_remote_github_commits(slug, days, gh_runner=None):
    """Fallback read-only commit fetch via `gh api` when a GitHub URL/slug has no local clone."""
    exe = shutil.which("gh") if gh_runner is None else "gh"
    if not exe or not slug:
        return []
    url = "repos/%s/commits?per_page=100" % slug
    if days and days > 0:
        since_ts = datetime.now(timezone.utc).timestamp() - int(days) * 86400
        since_iso = datetime.fromtimestamp(since_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        url += "&since=" + since_iso
    if gh_runner is not None:
        rc, out = gh_runner(("api", url))
    else:
        rc, out, _ = _run([exe, "api", url], timeout=GH_TIMEOUT)
    if rc != 0 or not out.strip():
        return []
    commits = []
    try:
        rows = json.loads(out)
    except ValueError:
        return []
    repo_name = slug.split("/", 1)[1]
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        cm = r.get("commit") or {}
        au = cm.get("author") or {}
        gh_au = r.get("author") or {}
        msg = str(cm.get("message") or "").splitlines()[0] if cm.get("message") else ""
        sha = str(r.get("sha") or "")
        commits.append({
            "sha": sha,
            "short": sha[:10],
            "date": str(au.get("date") or ""),
            "author": _clean(au.get("name") or gh_au.get("login") or "Unknown", 60),
            "subject": _clean(msg, 160),
            "add": 0,
            "del": 0,
            "files": [],
            "inMain": True,
            "repo": repo_name,
        })
    return commits


def analyze(target, days=30, known_repos=None, gh_runner=None):
    """Analyze a local repo, folder of repos, or GitHub URL/slug and return a rich JSON payload."""
    try:
        days_int = int(days)
    except (TypeError, ValueError):
        days_int = 30
    if days_int < 0 or days_int > 3650:
        days_int = 30

    local_repos, gh_slug = resolve_target(target, known_repos=known_repos)
    repo_infos = []
    all_commits = []
    gh_future = None
    gh_pool = None
    if gh_slug and gh_runner is None:
        gh_pool = ThreadPoolExecutor(max_workers=1)
        gh_future = gh_pool.submit(_fetch_github_extras, gh_slug)

    try:
        if local_repos:
            for i, rp in enumerate(local_repos):
                kslug = gh_slug if (len(local_repos) == 1 and gh_slug) else None
                info = _analyze_local_repo(rp, days_int, known_slug=kslug)
                repo_infos.append({
                    "name": info["name"],
                    "branch": info["branch"],
                    "mainRef": info["mainRef"],
                    "commitsInWindow": len(info["commits"]),
                    "totalHeadCommits": info["totalHeadCommits"],
                    "githubSlug": info["githubSlug"],
                })
                all_commits.extend(info["commits"])
            if not gh_slug and len(repo_infos) == 1:
                gh_slug = repo_infos[0]["githubSlug"]
            source_mode = "local"
        elif gh_slug:
            remote_commits = _fetch_remote_github_commits(gh_slug, days_int, gh_runner=gh_runner)
            repo_name = gh_slug.split("/", 1)[1]
            repo_infos.append({
                "name": repo_name,
                "branch": "default",
                "mainRef": "default",
                "commitsInWindow": len(remote_commits),
                "totalHeadCommits": len(remote_commits),
                "githubSlug": gh_slug,
            })
            all_commits.extend(remote_commits)
            source_mode = "github"
        else:
            raise RepoInsightsError("not_found", "Could not resolve that repo path, folder, or GitHub URL.", 404)
    finally:
        if gh_pool is not None and not repo_infos:
            gh_pool.shutdown(wait=False)

    all_commits.sort(key=lambda c: c.get("date") or "", reverse=True)

    # Deduplicate & aggregate by contributor
    authors = {}
    cat_counts = collections.Counter()
    weekly = collections.Counter()
    areas = collections.Counter()
    hotspots = collections.Counter()
    total_add, total_del, in_main_n = 0, 0, 0

    for c in all_commits:
        cid = classify_commit(c["subject"])
        c["category"] = cid
        c["categoryLabel"] = _CATEGORY_META[cid][0]
        c["categoryTone"] = _CATEGORY_META[cid][1]
        cat_counts[cid] += 1
        total_add += c["add"]
        total_del += c["del"]
        if c["inMain"]:
            in_main_n += 1

        day = (c["date"] or "")[:10]
        if len(day) == 10:
            try:
                dt = datetime.fromisoformat(c["date"].replace("Z", "+00:00"))
                weekly["%d-W%02d" % (dt.isocalendar().year, dt.isocalendar().week)] += 1
            except ValueError:
                pass

        ak = _author_key(c["author"])
        rec = authors.get(ak)
        if rec is None:
            rec = {
                "name": c["author"],
                "aliases": set(),
                "commits": 0,
                "inMain": 0,
                "add": 0,
                "del": 0,
                "files": set(),
                "days": set(),
                "repos": set(),
                "cats": collections.Counter(),
                "firstDate": day or "",
                "lastDate": day or "",
            }
            authors[ak] = rec
        # Prefer properly capitalized display name with spaces
        if " " in c["author"] and " " not in rec["name"]:
            rec["name"] = c["author"]
        rec["aliases"].add(c["author"])
        rec["commits"] += 1
        if c["inMain"]:
            rec["inMain"] += 1
        rec["add"] += c["add"]
        rec["del"] += c["del"]
        rec["repos"].add(c["repo"])
        rec["cats"][cid] += 1
        if day:
            rec["days"].add(day)
            if not rec["firstDate"] or day < rec["firstDate"]:
                rec["firstDate"] = day
            if not rec["lastDate"] or day > rec["lastDate"]:
                rec["lastDate"] = day
        for f in c["files"]:
            rec["files"].add(f)
            hotspots[f] += 1
            top = f.split("/", 1)[0] if "/" in f else "(root)"
            areas[top] += 1

    total_commits = len(all_commits)
    contributors = []
    for rec in sorted(authors.values(), key=lambda x: (-x["commits"], x["name"].lower())):
        top_cats = [
            {"id": k, "label": _CATEGORY_META[k][0], "tone": _CATEGORY_META[k][1], "count": v}
            for k, v in rec["cats"].most_common(3)
        ]
        contributors.append({
            "name": rec["name"],
            "commits": rec["commits"],
            "sharePct": round(rec["commits"] * 100.0 / total_commits, 1) if total_commits else 0.0,
            "inMain": rec["inMain"],
            "add": rec["add"],
            "del": rec["del"],
            "net": rec["add"] - rec["del"],
            "filesTouched": len(rec["files"]),
            "activeDays": len(rec["days"]),
            "repos": sorted(rec["repos"]),
            "topCategories": top_cats,
            "firstDate": rec["firstDate"],
            "lastDate": rec["lastDate"],
        })

    categories = [
        {
            "id": cid,
            "label": label,
            "tone": tone,
            "count": cat_counts.get(cid, 0),
            "pct": round(cat_counts.get(cid, 0) * 100.0 / total_commits, 1) if total_commits else 0.0,
        }
        for cid, label, tone in _CATEGORY_ORDER
        if cat_counts.get(cid, 0) > 0
    ]

    if gh_future is not None:
        gh = gh_future.result()
        gh_pool.shutdown(wait=False)
    else:
        gh = _fetch_github_extras(gh_slug, gh_runner=gh_runner)
    checks = gh["checks"]
    checks_passed = sum(1 for c in checks if c["conclusion"] == "success")
    checks_failed = sum(1 for c in checks if c["conclusion"] in ("failure", "timed_out", "cancelled"))
    prs = gh["prs"]
    prs_merged = sum(1 for p in prs if p["state"] == "MERGED")
    prs_open = sum(1 for p in prs if p["state"] == "OPEN")

    title = repo_infos[0]["name"] if len(repo_infos) == 1 else "%d repositories" % len(repo_infos)
    return {
        "title": title,
        "sourceMode": source_mode,
        "days": days_int,
        "githubSlug": gh_slug,
        "repos": repo_infos,
        "summary": {
            "commits": total_commits,
            "inMain": in_main_n,
            "contributors": len(contributors),
            "linesAdded": total_add,
            "linesDeleted": total_del,
            "netLines": total_add - total_del,
            "filesTouched": len(hotspots),
            "featuresCount": cat_counts.get("features", 0),
            "fixesCount": cat_counts.get("fixes", 0),
            "checksTotal": len(checks),
            "checksPassed": checks_passed,
            "checksFailed": checks_failed,
            "prsMerged": prs_merged,
            "prsOpen": prs_open,
        },
        "contributors": contributors,
        "categories": categories,
        "weekly": [{"week": wk, "commits": cnt} for wk, cnt in sorted(weekly.items())[-12:]],
        "areas": [{"name": a, "touches": n} for a, n in areas.most_common(10)],
        "hotspots": [{"file": f, "commits": n} for f, n in hotspots.most_common(10)],
        "commits": [
            {
                "sha": c["short"],
                "date": (c["date"] or "")[:10],
                "author": c["author"],
                "repo": c["repo"],
                "inMain": c["inMain"],
                "category": c["category"],
                "categoryLabel": c["categoryLabel"],
                "categoryTone": c["categoryTone"],
                "add": c["add"],
                "del": c["del"],
                "subject": c["subject"],
            }
            for c in all_commits[:60]
        ],
        "prs": prs[:15],
        "checks": checks[:15],
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
