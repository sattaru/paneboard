"""Shared strictly read-only git and repository discovery helpers (Python stdlib only).

Invariants:
  - Never uses shell=True or mutating/network git subcommands.
  - All git invocations pass ``--no-optional-locks`` and ``stdin=DEVNULL`` (unless bounded
    ``stdin_text`` is supplied), use UTF-8 with ``errors="replace"``, apply a bounded timeout,
    and pass ``CREATE_NO_WINDOW`` on Windows to prevent console window flashes.
"""
import os
import subprocess

DEFAULT_TIMEOUT = 6


def run_cmd(argv, cwd=None, stdin_text=None, timeout=DEFAULT_TIMEOUT):
    """Run a subprocess safely (no shell, UTF-8 replace, CREATE_NO_WINDOW on Windows).

    Returns ``(returncode, stdout, stderr)``. On OSError or SubprocessError (including timeout),
    returns ``(-1, "", "")``.
    """
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if stdin_text is None:
        kw["stdin"] = subprocess.DEVNULL
    else:
        kw["input"] = stdin_text
    try:
        proc = subprocess.run(
            list(argv),
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **kw,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.SubprocessError):
        return -1, "", ""


def run_git(cwd, args, timeout=DEFAULT_TIMEOUT, stdin_text=None):
    """Strictly read-only git helper: ``--no-optional-locks``, UTF-8 replace, bounded timeout.

    Returns ``(returncode, stdout)``.
    """
    cmd = ["git", "--no-optional-locks", "-C", cwd] + list(args)
    rc, out, _ = run_cmd(cmd, stdin_text=stdin_text, timeout=timeout)
    return rc, out


def run_git_stdin(cwd, args, stdin_text, timeout=DEFAULT_TIMEOUT):
    """Strictly read-only git helper accepting bounded stdin text (e.g. cat-file --batch-check)."""
    return run_git(cwd, args, timeout=timeout, stdin_text=stdin_text)


def is_git_dir(path):
    """Fast stat-only check for a repository root or linked worktree (``.git`` dir or file)."""
    if not isinstance(path, str) or not path or not os.path.isdir(path):
        return False
    return os.path.exists(os.path.join(path, ".git"))


def repo_recent_mtime(repo_path):
    """Fast stat-only recency score for prioritizing active repos without spawning git."""
    best = 0.0
    if not isinstance(repo_path, str) or not repo_path:
        return best
    for rel in (".git/logs/HEAD", ".git/HEAD", ".git", ""):
        cand = os.path.join(repo_path, rel) if rel else repo_path
        try:
            mt = os.stat(cand).st_mtime
            if mt > best:
                best = mt
        except OSError:
            continue
    return best


def read_worktrees_from_common_dir(common_git_dir):
    """Read linked worktree paths directly from ``<common_git_dir>/worktrees/*/gitdir`` (zero subprocesses)."""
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
        base = os.path.basename(raw.rstrip("/\\"))
        wt = os.path.dirname(raw.rstrip("/\\")) if base == ".git" else raw
        if wt:
            paths.append(wt)
    return paths


def list_worktree_paths(repo_path, timeout=DEFAULT_TIMEOUT):
    """Return discovered worktree paths for ``repo_path`` (read-only), or ``[]`` on failure.

    Fast path reads ``.git/worktrees/*/gitdir`` (and linked worktree ``.git`` files via ``commondir``)
    in pure Python to avoid spawning git per repo. Falls back to ``git worktree list --porcelain``.
    """
    if not repo_path or not os.path.isdir(repo_path):
        return []
    git_entry = os.path.join(repo_path, ".git")
    if os.path.isdir(git_entry):
        return read_worktrees_from_common_dir(git_entry)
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
                paths.extend(read_worktrees_from_common_dir(common))
                return paths
        except OSError:
            pass
    rc, out = run_git(repo_path, ["worktree", "list", "--porcelain"], timeout=timeout)
    if rc != 0:
        return []
    paths = []
    for line in out.splitlines():
        if line.startswith("worktree "):
            wt = line[len("worktree "):].strip()
            if wt:
                paths.append(wt)
    return paths


def discover_child_repos(parent_dir, max_scan=25, max_results=None):
    """Discover immediate non-hidden child git repositories under ``parent_dir`` (1 level deep, no symlink follow)."""
    child_repos = []
    if not isinstance(parent_dir, str) or not parent_dir or not os.path.isdir(parent_dir):
        return child_repos
    try:
        entries = sorted(os.scandir(parent_dir), key=lambda e: e.name.lower())
    except OSError:
        return child_repos
    scanned = 0
    for entry in entries:
        if scanned >= max_scan:
            break
        if not entry.is_dir(follow_symlinks=False) or entry.name.startswith("."):
            continue
        scanned += 1
        if os.path.exists(os.path.join(entry.path, ".git")):
            child_repos.append(entry.path)
            if max_results is not None and len(child_repos) >= max_results:
                break
    return child_repos


def select_active_repos(repos, repo_id_fn, basename_fn, cap=None, require_git_dir=False):
    """Deduplicate valid local repos and optionally cap to the top ``cap`` most recently modified repos.

    Returns ``[(repo_id, raw_path, repo_name), ...]``.
    """
    seen_ids = set()
    valid = []
    for raw_path in repos or ():
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        rid = repo_id_fn(raw_path)
        if not rid or rid in seen_ids:
            continue
        seen_ids.add(rid)
        repo_name = basename_fn(raw_path)
        if not repo_name or not os.path.isdir(raw_path):
            continue
        if require_git_dir and not os.path.exists(os.path.join(raw_path, ".git")):
            continue
        valid.append((rid, raw_path, repo_name))
    if cap is not None and len(valid) > cap:
        valid.sort(key=lambda tup: repo_recent_mtime(tup[1]), reverse=True)
        valid = valid[:cap]
    return valid
