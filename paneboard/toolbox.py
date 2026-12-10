"""Paneboard Toolbox: a catalog of Claude / Gemini+agy / Obsidian add-ons, local 'already installed' detection and personalised hints.

Paneboard NEVER installs or runs anything. What this module touches:
  * reads toolbox/catalog.json (tracked in git, no secrets);
  * lists directory NAMES in the vault plugin folder, ~/.claude/skills, ~/.gemini/config/skills and /plugins;
  * reads the KEY NAMES of ~/.claude/plugins/installed_plugins.json (never values, never other files);
  * shutil.which(name) for a few binaries (the binaries are never executed);
  * one optional outbound call: GET https://api.github.com/repos/<owner>/<repo> when the user presses a button.
Nothing is ever written under ~/.claude, ~/.gemini or the vault. The only file it writes is toolbox.cache.local.json (gitignored).
Python standard library only.
"""
import http.client
import json
import os
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

API_HOST = "api.github.com"
MAX_REPOS = 40
TTL = 24 * 3600
STALE_DAYS = 365
TIMEOUT = 10
MAX_BODY = 1024 * 1024
MAX_NAMES = 500
RISKS = ("safe", "moderate", "invasive")
REPO_RE = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})/?$")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
LOCAL_HOSTS = ("127.0.0.1", "localhost")

MESSAGES = {
    "busy": "A check is already running. Wait for it to finish.",
    "bad_request": "The list of items to check is not valid.",
    "timeout": "GitHub did not answer within 10 seconds.",
    "network": "Could not reach GitHub. Check the internet connection.",
    "rate_limited": "GitHub refused the request because of its rate limit. Try again later.",
    "not_found": "GitHub has no repository at that address.",
    "upstream": "GitHub answered with a server error.",
    "too_large": "GitHub sent a reply that is too large.",
    "bad_reply": "GitHub sent a reply Paneboard could not read.",
    "unexpected": "GitHub sent an unexpected reply.",
}


class ToolboxError(Exception):
    def __init__(self, code, message=None):
        super().__init__(code)
        self.code, self.message = code, message or MESSAGES.get(code, "The Toolbox hit an error.")


def repo_of(url):
    """('owner', 'repo') for a plain https://github.com/owner/repo URL, else None."""
    m = REPO_RE.match(url or "")
    return (m.group(1), m.group(2)) if m else None


# ------------------------------------------------------------------ catalog
def load_catalog(path):
    if hasattr(path, "read_bytes"):  # package resource inside a zip (see resources.py)
        c = json.loads(path.read_bytes().decode("utf-8"))
    else:
        with open(path, "r", encoding="utf-8") as fh:
            c = json.load(fh)
    if not isinstance(c, dict) or c.get("schema") != 1 or not isinstance(c.get("entries"), list):
        raise ValueError("bad catalog")
    return c


# ---------------------------------------------------------------- detection
class Paths:
    """All locations the detector reads. Injectable for tests; the real defaults live in serve.py."""

    def __init__(self, vault_plugins=None, claude_skills=None, claude_plugins_json=None, agy_skills=None, agy_plugins=None, bin_path=None):
        self.vault_plugins, self.claude_skills, self.claude_plugins_json = vault_plugins, claude_skills, claude_plugins_json
        self.agy_skills, self.agy_plugins, self.bin_path = agy_skills, agy_plugins, bin_path


def dir_names(path):
    """Names of the sub-directories of `path`; None when the folder cannot be read. Never opens a file."""
    if not path:
        return None
    try:
        out = []
        with os.scandir(path) as it:
            for e in it:
                try:
                    if e.is_dir():
                        out.append(e.name)
                except OSError:
                    continue
                if len(out) >= MAX_NAMES:
                    break
        return sorted(out, key=str.lower)
    except OSError:
        return None


def claude_plugin_keys(path):
    """(plugin names, marketplace names) from the KEYS of installed_plugins.json['plugins']; values are discarded. None when unreadable."""
    if not path:
        return None
    try:
        if os.path.getsize(path) > 2 * 1024 * 1024:
            return None
        with open(path, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        plugins = d.get("plugins") if isinstance(d, dict) else None
        if not isinstance(plugins, dict):
            return None
        names, markets = set(), set()
        for k in list(plugins)[:MAX_NAMES]:
            if isinstance(k, str):
                a, _, b = k.partition("@")
                names.add(a)
                if b:
                    markets.add(b)
        return sorted(names), sorted(markets)
    except (OSError, ValueError):
        return None


def scan_local(paths):
    """Collect names only. Result keys are None when the source is not readable on this machine."""
    cp = claude_plugin_keys(paths.claude_plugins_json)
    return {"vault": dir_names(paths.vault_plugins), "claudeSkill": dir_names(paths.claude_skills),
            "claudePlugin": cp[0] if cp else None, "claudeMarketplace": cp[1] if cp else None,
            "agySkill": dir_names(paths.agy_skills), "agyPlugin": dir_names(paths.agy_plugins)}


def _which(name, bin_path):
    if not NAME_RE.match(name or ""):
        return False
    try:
        return bool(shutil.which(name, path=bin_path) if bin_path else shutil.which(name))
    except Exception:  # noqa: BLE001
        return False


LABELS = {"obsidianId": ("vault", "Obsidian plugin folder"), "claudeSkill": ("claudeSkill", "Claude skill"),
          "claudePlugin": ("claudePlugin", "Claude plugin"), "claudeMarketplace": ("claudeMarketplace", "Claude marketplace"),
          "agySkill": ("agySkill", "agy skill")}


def detect_entry(det, local, bin_path=None):
    """('yes'|'no'|'unknown', how). 'unknown' = nothing to look at, or every source was unreadable."""
    if not isinstance(det, dict) or not det:
        return "unknown", ""
    hits, readable = [], False
    for key, (src, label) in LABELS.items():
        want = det.get(key)
        if not want:
            continue
        want = [want] if isinstance(want, str) else list(want)
        have = local.get(src)
        if have is None:
            continue
        readable = True
        low = {h.lower() for h in have}
        for w in want:
            if str(w).lower() in low:
                hits.append("%s %s" % (label, w))
    for b in det.get("binary") or []:
        readable = True
        if _which(b, bin_path):
            hits.append("command %s on PATH" % b)
    if hits:
        return "yes", "; ".join(hits[:4])
    return ("no", "") if readable else ("unknown", "")


# ------------------------------------------------------------ personalisation
def _num(v, d=0):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else d


def suggestions(entries, installed, usage, vault_names):
    """Rules table. `usage` is already-cached data only: {'tok': token_efficiency payload or None, 'subagents': int or None}.
    Every reason is a statement of a measured number; no saving is promised. Cold caches skip the usage rules silently."""
    by = {e["id"]: e for e in entries}
    out, seen = [], set()

    def add(i, reason):
        e = by.get(i)
        if e and i not in seen and e.get("recommended", True) and installed.get(i) != "yes":
            seen.add(i)
            out.append({"id": i, "reason": reason})

    usage = usage or {}
    tok = usage.get("tok") if isinstance(usage.get("tok"), dict) else None
    if tok:
        days = _num(tok.get("days"), 30)
        claude = tok.get("claude") or {}
        to = claude.get("toolOutput") or {}
        total = _num(to.get("totalChars"))
        bash = next((r for r in to.get("tools", []) if isinstance(r, dict) and r.get("name") == "Bash"), None)
        if bash and total >= 200000 and _num(bash.get("sharePct")) >= 30:
            add("rtk", "Bash output was %s%% of your tool output characters in the last %d days (%s of %s characters, %s results). RTK filters shell output before the agent reads it."
                % (round(_num(bash.get("sharePct")), 1), days, _fmt(_num(bash.get("chars"))), _fmt(total), _fmt(_num(bash.get("results")))))
        co = tok.get("contextOverhead") or {}
        always = _num(co.get("alwaysLoadedEstTokens"))
        if always >= 3000:
            hit = ((claude.get("cache") or {}).get("overall") or {}).get("hitRate")
            tail = " Your prompt cache hit rate was %s%%." % round(100 * hit) if isinstance(hit, (int, float)) and not isinstance(hit, bool) else ""
            add("claude-token-efficient", "Your always-loaded context (CLAUDE.md files and the memory index) is about %s estimated tokens, sent at the start of every turn.%s "
                "A drop-in CLAUDE.md adds to that: the project's own benchmarks show about 4-12%% fewer output tokens, and its curl command overwrites an existing CLAUDE.md. "
                "Trimming your own memory index is the safer first step." % (_fmt(always), tail))
        a = ((tok.get("agy") or {}).get("cache") or {}).get("overall") or {}
        if _num(a.get("input")) + _num(a.get("cacheRead")) > 0:
            add("agy-plugins", "You used the Antigravity CLI (agy) in the last %d days. agy installs plugins from GitHub or a local folder and can import Claude plugins." % days)
    subs = usage.get("subagents")
    if isinstance(subs, int) and not isinstance(subs, bool) and subs >= 20:
        add("serena", "Claude started %d subagent runs in the last 30 days. Serena adds symbol-level code search, which matters most in large code bases." % subs)
        add("code-review-graph", "Claude started %d subagent runs in the last 30 days. code-review-graph builds a code graph for review; run its --dry-run first, because it edits config for every AI tool it finds." % subs)
    if vault_names is not None and len(vault_names) >= 3:
        lr = any(n.lower() == "obsidian-local-rest-api" for n in vault_names)
        add("obsidian-skills", "Your vault has %d community plugins. These skills teach an agent Obsidian's Markdown, Bases and Canvas formats." % len(vault_names))
        if lr:
            add("mcp-obsidian", "Your vault already runs the Local REST API plugin, which is the endpoint this MCP server connects to. It can also write and delete notes, so give it a test vault first.")
    add("claude-code-usage-monitor", "Optional. Paneboard already shows usage and token efficiency on the Insights page; this adds a live terminal view of the same kind of numbers.")
    return out


def _fmt(n):
    n = float(n)
    for lim, suf in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if n >= lim:
            return ("%.1f%s" % (n / lim, suf)).replace(".0", "")
    return str(int(n))


# ----------------------------------------------------------- GitHub refresh
def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


class GitHubRefresher:
    """Freshness check against api.github.com/repos/<owner>/<repo> only. Unauthenticated, https only (test hook: a localhost mock),
    redirects are never followed, 10 s timeout, 1 MB cap, 24 h cache, one call at a time."""

    def __init__(self, cache_file=None, base=None, now=time.time):
        self.cache_file, self.now = cache_file, now
        self.scheme, self.host, self.port = "https", API_HOST, 443
        if base:
            u = urlparse(base)
            if u.scheme in ("http", "https") and u.hostname in LOCAL_HOSTS and u.port:  # only a local mock may replace the host
                self.scheme, self.host, self.port = u.scheme, u.hostname, u.port
        self._mem = {}
        self._loaded = False
        self._busy = threading.Lock()
        self._io = threading.Lock()

    # cache
    def _load(self):
        if self._loaded:
            return
        self._loaded = True
        try:
            with open(self.cache_file, "r", encoding="utf-8") as fh:
                d = json.load(fh)
            for k, v in (d.get("repos") or {}).items():
                if isinstance(v, dict) and isinstance(v.get("at"), (int, float)) and isinstance(v.get("data"), dict) and REPO_RE.match("https://github.com/" + k):
                    self._mem[k] = {"at": v["at"], "data": v["data"]}
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def _save(self):
        if not self.cache_file:
            return
        tmp = self.cache_file + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"schema": 1, "repos": self._mem}, fh)
            os.replace(tmp, self.cache_file)
        except OSError:
            pass

    def cached(self):
        """{ 'owner/repo': data+checkedAt } for entries cached at any age (the UI shows the stamp)."""
        with self._io:
            self._load()
            return {k: dict(v["data"], checkedAt=_iso(v["at"])) for k, v in self._mem.items()}

    # network
    def _get(self, owner, repo):
        path = "/repos/%s/%s" % (owner, repo)
        conn = (http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection)(self.host, self.port, timeout=TIMEOUT)
        try:
            conn.request("GET", path, headers={"User-Agent": "Paneboard-Toolbox", "Accept": "application/vnd.github+json"})
            r = conn.getresponse()
            body = r.read(MAX_BODY + 1)
            return r.status, r.getheader("Location") or "", r.getheader("X-RateLimit-Remaining"), body
        finally:
            conn.close()

    def _one(self, owner, repo):
        want = "%s/%s" % (owner, repo)
        try:
            status, loc, remaining, body = self._get(owner, repo)
        except TimeoutError:
            raise ToolboxError("timeout")
        except OSError:
            raise ToolboxError("network")
        except http.client.HTTPException:
            raise ToolboxError("network")
        if len(body) > MAX_BODY:
            raise ToolboxError("too_large")
        if status in (301, 302, 307, 308):
            moved = None
            m = re.match(r"^(?:https://%s)?/repos/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/?$" % re.escape(API_HOST), loc or "")
            if m:
                moved = m.group(1)
            return {"moved": True, "movedTo": moved, "fullName": want}
        if status == 404:
            raise ToolboxError("not_found")
        if status in (403, 429):
            raise ToolboxError("rate_limited")
        if status >= 500:
            raise ToolboxError("upstream")
        if status != 200:
            raise ToolboxError("unexpected")
        try:
            j = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ToolboxError("bad_reply")
        if not isinstance(j, dict):
            raise ToolboxError("bad_reply")
        full = j.get("full_name") if isinstance(j.get("full_name"), str) and REPO_RE.match("https://github.com/" + j["full_name"]) else want
        lic = j.get("license")
        lic = (lic.get("spdx_id") or lic.get("name")) if isinstance(lic, dict) else None
        stars = j.get("stargazers_count")
        pushed = j.get("pushed_at") if isinstance(j.get("pushed_at"), str) else None
        d = {"fullName": full, "stars": stars if isinstance(stars, int) and not isinstance(stars, bool) else None,
             "pushedAt": pushed, "archived": bool(j.get("archived")), "license": str(lic)[:60] if lic else None,
             "moved": full.lower() != want.lower(), "movedTo": full if full.lower() != want.lower() else None}
        d["stale"] = self._stale(pushed)
        return d

    def _stale(self, pushed):
        try:
            t = datetime.fromisoformat((pushed or "").replace("Z", "+00:00")).timestamp()
        except ValueError:
            return False
        return (self.now() - t) > STALE_DAYS * 86400

    def refresh(self, repos):
        """repos: list of (owner, repo). Returns {'results': {key: data|{'error','message'}}, 'checkedAt', 'fromCache', 'capped'}."""
        if not self._busy.acquire(blocking=False):
            raise ToolboxError("busy")
        try:
            seen, todo = set(), []
            for o, r in repos:
                k = "%s/%s" % (o, r)
                if k.lower() not in seen:
                    seen.add(k.lower())
                    todo.append((o, r))
            capped = len(todo) > MAX_REPOS
            todo = todo[:MAX_REPOS]
            results, from_cache, now = {}, 0, self.now()
            with self._io:
                self._load()
            for o, r in todo:
                k = "%s/%s" % (o, r)
                with self._io:
                    hit = self._mem.get(k)
                if hit and now - hit["at"] < TTL:
                    results[k] = dict(hit["data"], checkedAt=_iso(hit["at"]))
                    from_cache += 1
                    continue
                try:
                    data = self._one(o, r)
                except ToolboxError as e:
                    results[k] = {"error": e.code, "message": e.message}
                    if e.code in ("rate_limited", "network", "timeout"):
                        break  # the rest would fail the same way; do not hammer
                    continue
                with self._io:
                    self._mem[k] = {"at": now, "data": data}
                results[k] = dict(data, checkedAt=_iso(now))
            with self._io:
                self._save()
            return {"results": results, "checkedAt": _iso(now), "fromCache": from_cache, "capped": capped}
        finally:
            self._busy.release()


# ------------------------------------------------------------------- facade
class Toolbox:
    def __init__(self, catalog_file, paths, refresher, usage_source=None):
        self.catalog_file, self.paths, self.refresher, self.usage_source = catalog_file, paths, refresher, usage_source

    def catalog(self):
        return load_catalog(self.catalog_file)

    def payload(self):
        cat = self.catalog()
        local = scan_local(self.paths)
        live = self.refresher.cached()
        entries, installed = [], {}
        for e in cat["entries"]:
            e = dict(e)
            st, how = detect_entry(e.get("detect"), local, self.paths.bin_path)
            e["installedLocal"], e["installedHow"] = st, how
            installed[e["id"]] = st
            rp = repo_of(e.get("url"))
            if rp and ("%s/%s" % rp) in live:
                e["live"] = live["%s/%s" % rp]
            entries.append(e)
        usage = None
        if self.usage_source:
            try:
                usage = self.usage_source()
            except Exception:  # noqa: BLE001  caches cold or broken: skip personalisation silently
                usage = None
        sug = suggestions(entries, installed, usage, local.get("vault"))
        return {"schema": 1, "generatedAt": cat.get("generatedAt"), "verifiedAt": cat.get("verifiedAt"),
                "howItFits": cat.get("howItFits") or [], "platformFacts": cat.get("platformFacts") or [],
                "maintenance": cat.get("maintenance"), "entries": entries,
                "vaultPlugins": local.get("vault"), "suggested": sug, "personalised": bool(usage and usage.get("tok")),
                "installedSources": {k: v is not None for k, v in local.items()}}

    def refresh(self, ids=None):
        cat = self.catalog()
        want = None
        if ids is not None:
            if not isinstance(ids, list) or not all(isinstance(i, str) and ID_RE.match(i) for i in ids):
                raise ToolboxError("bad_request")
            want = set(ids)
        repos = []
        for e in cat["entries"]:
            if want is not None and e["id"] not in want:
                continue
            rp = repo_of(e.get("url"))
            if rp:
                repos.append(rp)
        return self.refresher.refresh(repos)
