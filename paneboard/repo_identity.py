"""Repo identity: the git origin is the key, so checkouts of one repo count as ONE project.

Stdlib only; read-only; no subprocess and no network. Remote URLs are reduced to a canonical
'owner/name' key (or 'host/owner/name' for other hosts); credentials are never kept.
"""
import hashlib
import os
import re

_GITHUB_HOSTS = ("github.com", "www.github.com")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://(?P<auth>[^/?#]*)(?P<path>/[^?#]*)?")
_SCP_RE = re.compile(r"^(?:[^@/\\\s]+@)?(?P<host>[A-Za-z0-9][A-Za-z0-9.\-]+):(?!//)(?P<path>[^\\\s].*)$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9._\-]{1,100}/[A-Za-z0-9._\-]{1,100}$")
_PART_RE = re.compile(r"^[A-Za-z0-9._\-]+$")


def _clean_path(path):
    path = (path or "").strip().strip("/")
    if path.lower().endswith(".git"):
        path = path[:-4]
    parts = [p for p in path.split("/") if p]
    if len(parts) < 2 or not all(_PART_RE.match(p) and p.strip(".") for p in parts):
        return None
    return parts


def _key(host, parts):
    host = host.lower()
    if host in _GITHUB_HOSTS:
        return "/".join(parts[:2]).lower() if len(parts) == 2 else ""
    return (host + "/" + "/".join(parts)).lower()


def canonical_origin(text):
    """Stable lowercase key for a remote URL, scp-style address or 'owner/name' slug; '' when unrecognised."""
    try:
        s = str(text or "").strip()
        if not s or len(s) > 500 or "\n" in s:
            return ""
        m = _SCHEME_RE.match(s)
        if m:
            if m.group("path") is None:
                return ""
            host = m.group("auth").rsplit("@", 1)[-1]  # drop user:token@
            host = re.sub(r":\d*$", "", host)
            parts = _clean_path(m.group("path"))
            if not host or not parts or not re.match(r"^[A-Za-z0-9][A-Za-z0-9.\-]*$", host):
                return ""
            return _key(host, parts)
        if _SLUG_RE.match(s):
            return _key("github.com", _clean_path(s) or [])
        m = _SCP_RE.match(s)
        if m and len(m.group("host")) > 1:
            parts = _clean_path(m.group("path"))
            return _key(m.group("host"), parts) if parts else ""
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _read(path, limit=262144):
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read(limit)


def _git_dirs(path):
    """(gitdir, commondir) for a checkout, following a worktree's '.git' file; ('', '') when not a repo."""
    dot = os.path.join(path, ".git")
    if os.path.isdir(dot):
        return dot, dot
    if not os.path.isfile(dot):
        return "", ""
    lines = _read(dot, 4096).strip().splitlines()
    first = lines[0] if lines else ""
    if not first.lower().startswith("gitdir:"):
        return "", ""
    gd = first[7:].strip()
    if not os.path.isabs(gd):
        gd = os.path.join(path, gd)
    gd = os.path.normpath(gd)
    common = gd
    cfile = os.path.join(gd, "commondir")
    if os.path.isfile(cfile):
        rel = _read(cfile, 1024).strip()
        if rel:
            common = os.path.normpath(rel if os.path.isabs(rel) else os.path.join(gd, rel))
    return gd, common


def _origin_url(config_text):
    inside = False
    for line in config_text.splitlines():
        t = line.strip()
        if t.startswith("["):
            inside = bool(re.match(r'^\[\s*remote\s+"origin"\s*\]', t, re.I))
            continue
        if inside:
            m = re.match(r"^url\s*=\s*(.+?)\s*$", t, re.I)
            if m:
                return m.group(1).strip().strip('"')
    return ""


def origin_of(path):
    """Canonical key of the remote named origin; '' when there is none or anything fails."""
    try:
        _gd, common = _git_dirs(path)
        if not common:
            return ""
        return canonical_origin(_origin_url(_read(os.path.join(common, "config"))))
    except Exception:  # noqa: BLE001
        return ""


def checkout_root(path, max_up=14):
    """Nearest folder at or above `path` holding a .git entry (dir or worktree file), or ''."""
    try:
        cur = os.path.abspath(path)
        for _ in range(max_up):
            if os.path.exists(os.path.join(cur, ".git")):
                return cur
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    except Exception:  # noqa: BLE001
        pass
    return ""


def worktree_info(path):
    """For a linked worktree root: {'original': main repo folder, 'worktree': this folder's name}; else None.
    The original is the parent of the common git dir (read from the gitdir pointer + commondir; no git run)."""
    try:
        if not os.path.isfile(os.path.join(path, ".git")):
            return None
        gd, common = _git_dirs(path)
        if not gd or gd == common or os.path.basename(common.rstrip("\\/")).lower() != ".git":
            return None
        orig = os.path.dirname(common.rstrip("\\/"))
        if not orig:
            return None
        name = os.path.basename(os.path.normpath(path))
        prefix = os.path.basename(orig).lower() + "-"
        if name.lower().startswith(prefix) and len(name) > len(prefix):
            name = name[len(prefix):]  # 'app-feat1' next to 'app' reads as worktree 'feat1'
        return {"original": orig, "worktree": name}
    except Exception:  # noqa: BLE001
        return None


def original_name(path):
    """Folder name of the ORIGINAL repo when `path` is inside a linked worktree, else ''."""
    root = checkout_root(path)
    info = worktree_info(root) if root else None
    return os.path.basename(info["original"]) if info else ""


def project_name(path):
    """Display name for a checkout: the original repo's folder name for a worktree, else its own folder name."""
    info = worktree_info(path)
    base = info["original"] if info else path
    return os.path.basename(os.path.normpath(base)) or base


def is_main_checkout(path):
    return os.path.isdir(os.path.join(path, ".git"))


def identity(path):
    key = origin_of(path)
    if key:
        return ("origin", key)
    try:
        # no remote: a main clone and its linked worktrees still share one common git dir
        _gd, common = _git_dirs(path)
        if common:
            c = os.path.realpath(common)
            if os.path.basename(c.rstrip("\\/")).lower() == ".git":
                c = os.path.dirname(c.rstrip("\\/"))
            return ("path", os.path.normcase(c))
    except Exception:  # noqa: BLE001
        pass
    try:
        real = os.path.realpath(path)
    except OSError:
        real = path
    return ("path", os.path.normcase(real))


def ignore_key_for(kind, key):
    """Stable, path-free key used by the ignore list: the origin 'owner/name', or 'p:<hash>' for a local-only repo."""
    if kind == "origin":
        return key
    return "p:" + hashlib.sha1(str(key).encode("utf-8", "replace")).hexdigest()[:16]


def ignore_key(path):
    kind, key = identity(path)
    return ignore_key_for(kind, key)


def _mtime(path):
    """Last activity of a checkout: .git/logs/HEAD or HEAD mtime; folder mtimes only when neither exists."""
    best = 0.0
    gd = ""
    try:
        gd, _c = _git_dirs(path)
    except Exception:  # noqa: BLE001
        pass
    for cand in ((os.path.join(gd, "logs", "HEAD"), os.path.join(gd, "HEAD")) if gd else ()):
        try:
            best = max(best, os.stat(cand).st_mtime)
        except OSError:
            continue
    if best:
        return best
    for cand in (os.path.join(path, ".git"), path):
        try:
            best = max(best, os.stat(cand).st_mtime)
        except OSError:
            continue
    return best


def group_checkouts(paths):
    """Group checkout paths by identity, first-seen order. Returns [{'key','kind','primary','checkouts'}]."""
    seen_real = set()
    order = []
    groups = {}
    for p in paths or []:
        if not isinstance(p, str) or not p:
            continue
        try:
            real = os.path.normcase(os.path.realpath(p))
        except OSError:
            real = os.path.normcase(os.path.normpath(p))
        if real in seen_real:
            continue
        seen_real.add(real)
        ident = identity(p)
        if ident not in groups:
            groups[ident] = []
            order.append(ident)
        groups[ident].append(p)
    out = []
    for ident in order:
        members = groups[ident]
        mains = [m for m in members if is_main_checkout(m)]
        pool = mains or members
        primary = pool[0] if len(pool) == 1 else max(pool, key=lambda m: (_mtime(m), m))  # path breaks ties deterministically
        out.append({"key": ident[1], "ikey": ignore_key_for(ident[0], ident[1]), "kind": ident[0], "primary": primary, "checkouts": members,
                    "name": project_name(primary)})
    return out
