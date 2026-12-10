"""Paneboard MCP scan: a READ-ONLY inventory of MCP server definitions found in the config files of common AI clients.

What this module does:
  * reads a fixed list of known config files (plus per-repo files for the tracked repos passed in; no folder crawling);
  * parses each file in its own try block, so one bad file never hides the others;
  * returns server names, transport, command, masked args, masked URL, and the KEY NAMES of env and headers.
What it NEVER does:
  * start a server, run a command from a config, or spawn any process (shutil.which only looks a binary up);
  * return an env/header VALUE, URL userinfo or query value, a secret-looking argument, or any raw file text.

Masking tradeoff (we prefer hiding a harmless word over showing a private one):
  * A bare positional arg is shown ONLY when it is (a) a known runner / sub-command word, (b) a package reference
    (@scope/name, name@version, a registry image such as ghcr.io/org/img:tag or mcp/name, an mcp-server-* name or
    one of KNOWN_PACKAGES), (c) the value of an allowlisted flag, or (d) the arg straight after a package runner
    (npx, uvx, bunx, dlx, exec, -y, --yes, or the value of --from / --with). URLs, paths and KEY=VALUE get their own
    masks. Everything else (for example "correct-horse-staple" or even "server.js") becomes one MASK, and
    argsMasked counts it so the UI still shows the shape.
  * Emails, home folders (C:/Users/<name>, /home/<name>, /root) and UNC host/share/user segments are masked
    wherever they appear in any shown string. A command string with spaces is split and its args go through the
    same arg policy.
  * By design, the values of allowlisted non-secret flags (--name, --host, --directory, --port, ...) and non-home
    paths stay visible (for example "--host internal.corp.example" or "/srv/project"), with emails, home folders,
    UNC parts and secret-shaped text inside them masked. Server names and env/header KEY names are shown unless
    they contain a secret-shaped token or an email.
Python standard library only. TOML (Codex) needs Python 3.11 (tomllib); older Pythons get a notice, not a parser.
"""
import json
import os
import re
import shlex
import shutil
import sys
import time
from urllib.parse import urlsplit, urlunsplit

from . import redact_patterns

MAX_FILE_BYTES = 2 * 1024 * 1024
MASK = "\u2022"
TRANSPORTS = ("stdio", "http", "sse", "unknown")
NO_TOML = "needs Python 3.11"

# The ONE secret-shape list, shared with safety.redact (redact_patterns has no side effects on import).
# Whole-token shapes only (keyed KEY=value / --flag value patterns are handled by the args policy).
SECRET_PATTERNS = [rx for rx, g in redact_patterns.SECRET_RES if g is None or "bearer" in rx.pattern or "authorization" in rx.pattern]
KV_SECRET = redact_patterns.SECRET_RES[-1][0]
HEX_BLOB = re.compile(r"^[A-Fa-f0-9]{32,}$")
B64_BLOB = re.compile(r"^[A-Za-z0-9+_=-]{32,}$")
SECRET_FLAG = re.compile(r"(?i)^--?(?:[a-z0-9-]*(?:token|api-?key|apikey|password|passwd|secret|auth|bearer|key)[a-z0-9-]*|H|header|headers)$")


ENV = object()
DEFAULT_MANAGED = ("C:/Program Files/ClaudeCode", "/Library/Application Support/ClaudeCode", "/etc/claude-code")


class Paths:
    """Every location the scanner may read. Injectable for tests; defaults come from the environment."""

    def __init__(self, home=ENV, appdata=ENV, claude_config_dir=ENV, managed_dirs=ENV, bin_path=None):
        # ENV (the default) means "read the real environment"; passing None or a value means "use exactly this".
        self.home = os.path.expanduser("~") if home is ENV else home
        self.appdata = os.environ.get("APPDATA") if appdata is ENV else appdata
        self.claude_config_dir = os.environ.get("CLAUDE_CONFIG_DIR") if claude_config_dir is ENV else claude_config_dir
        self.managed_dirs = list(DEFAULT_MANAGED) if managed_dirs is ENV else list(managed_dirs or [])
        self.bin_path = bin_path


# ------------------------------------------------------------------ masking
def _looks_secret(s):
    if any(rx.search(s) for rx in SECRET_PATTERNS):
        return True
    if HEX_BLOB.match(s):
        return True
    return bool(B64_BLOB.match(s) and re.search(r"\d", s) and re.search(r"[A-Za-z]", s))


def _mask_text(s):
    return redact_patterns.mask(s, MASK)


def _unc(m):
    sep = m.group(0)[0]
    n = len([p for p in re.split(r"[\\/]", m.group(0)) if p])
    return sep * 2 + sep.join([MASK] * n)


def _scrub_paths(s):
    """UNC host/share/user segments become MASK; a home folder anywhere in the string becomes ~."""
    return HOME_ANY.sub("~", UNC.sub(_unc, s))


def _scrub(s):
    """Everything a shown string must never carry: UNC parts, home folders, emails and secret-shaped text."""
    return _mask_text(EMAIL.sub(MASK, _scrub_paths(s)))


def _split_command(s):
    try:
        toks = shlex.split(s, posix=False)
    except ValueError:
        toks = s.split()
    return toks or [s]


MAX_COMMAND_CHARS = 4096


def _first_token(tok):
    """The program of a command string: ONE token, never split again (so a quoted path with spaces cannot recurse)."""
    quoted = len(tok) >= 2 and tok[0] in "\"'"
    bare = tok.strip("\"'")
    if _looks_secret(bare):
        return MASK
    out = _mask_path(bare) if FS_PATH.match(bare) else _scrub(bare)
    return ('"' + out + '"') if quoted and re.search(r"\s", out) else out


def mask_value(s):
    """Mask a command. A single path or word is scrubbed; a command string with spaces is split and its args go
    through mask_args, so "node C:/Users/x/a.js --pw v" shows as "node ~/a.js --pw (MASK)". Never recurses: the
    first token is scrubbed as one word, the rest goes through mask_args."""
    s = str(s).strip()
    if len(s) > MAX_COMMAND_CHARS:
        return MASK
    if _looks_secret(s):
        return MASK
    if not re.search(r"\s", s):
        return _mask_path(s) if FS_PATH.match(s) else _scrub(s)
    if FS_PATH.match(s) and not re.search(r"\s", re.split(r"[\\/]", s)[-1]):
        return _mask_path(s)  # one path with a space in a folder name, e.g. C:/Program Files/nodejs/node.exe
    toks = _split_command(s)
    return " ".join([_first_token(toks[0])] + mask_args(toks[1:], command=toks[0].strip("\"'")))


def mask_name(s):
    """A server name: shown, but a secret-shaped token, email, home folder or UNC part inside it is masked."""
    out = _scrub(str(s))  # srv-<key-prefix>... becomes srv-(MASK), so names stay tell-apart-able
    return MASK if _looks_secret(out) else out


def mask_key(k):
    """An env / header KEY name: shown unless it is (or contains) a secret-shaped token or an email."""
    k = str(k)
    if any(rx.search(k) for rx in SECRET_PATTERNS) or HEX_BLOB.match(k) or EMAIL.search(k):
        return MASK
    if B64_BLOB.match(k) and not re.match(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$", k) and _looks_secret(k):
        return MASK
    return k


# URL policy: keep scheme and host; mask userinfo, every query value and bare query token, and the fragment; mask
# EVERY path segment unless it is one of these common MCP endpoint words (safer than "keep the first segment",
# because a webhook-style URL can carry its token in the first segment).
URL_PATH_WORDS = frozenset(("mcp", "sse", "api", "v1", "v2", "v3", "messages", "message", "stream", "rpc", "jsonrpc", "http"))


def _query_key(k):
    return k if re.match(r"^[A-Za-z0-9_.-]{1,40}$", k) and not _randomish(k) else MASK


def mask_url(u):
    """Mask userinfo, query values, the fragment and every path segment that is not a known endpoint word."""
    u = str(u)
    try:
        p = urlsplit(u)
        netloc = p.netloc
        if "@" in netloc:
            netloc = MASK + "@" + netloc.rsplit("@", 1)[1]
        hp = netloc.rsplit("@", 1)[-1]
        if not hp.endswith("]") and ":" in hp:  # host:port, but not a bare [::1]
            host, _, port = hp.rpartition(":")
            if not port.isdigit():
                netloc = netloc[: len(netloc) - len(hp)] + host + ":" + MASK
        query = "&".join(_query_key(k.split("=", 1)[0]) + "=" + MASK if "=" in k else MASK for k in p.query.split("&")) if p.query else ""
        path = "/".join(seg if (seg == "" or seg.lower() in URL_PATH_WORDS) else MASK for seg in p.path.split("/"))
        out = urlunsplit((p.scheme, netloc, path, query, ""))
    except ValueError:
        return MASK
    return _mask_text(EMAIL.sub(MASK, out))


# ------------------------------------------------------------ args policy
# MCP args are untrusted free text. An arg is shown only when it is one of: a flag name; a package / image / module
# name (lowercase, npm/pypi/docker shape); a known runner sub-command; a filesystem path (home folder shown as ~,
# random-looking segments masked); the value of an allowlisted non-secret flag. Everything else becomes MASK, one
# MASK per arg so the list keeps its shape. KEY=VALUE always keeps KEY only. Secret flags always mask the next arg.
BOOL_FLAGS = frozenset(("-y", "--yes", "-i", "-t", "-it", "-ti", "--rm", "-d", "--stdio", "-q", "--quiet", "-v",
                        "--verbose", "--debug", "--interactive", "--tty", "--init", "--no-install", "--offline", "--"))
VALUE_FLAGS = frozenset(("--name", "--port", "--host", "--transport", "--log-level", "--loglevel", "--mode", "--from",
                         "--with", "--package", "-p", "-m", "--directory", "--dir", "--cwd", "--root", "--python",
                         "--network", "--platform", "--pull", "--image", "-jar", "--url", "--endpoint", "--base-url",
                         "--server-url", "--browser", "--timezone", "--local-timezone", "--viewport-size", "--db-path"))
ENV_FLAGS = frozenset(("-e", "--env"))
RUNNER_WORDS = frozenset(("run", "exec", "x", "dlx", "start", "serve", "stdio", "mcp", "server", "tool", "tools",
                          "node", "python", "python3", "uv", "uvx", "npx", "deno", "bun", "docker", "podman", "java"))
FLAG_NAME = re.compile(r"^(?:--[A-Za-z0-9][A-Za-z0-9_.-]*|-[A-Za-z0-9])$")
PKG_NAME = re.compile(r"^@?[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*(?:[@:][a-z0-9][a-z0-9.^~+_-]*)?$")
ENV_NAME = re.compile(r"^(?:[A-Z_][A-Z0-9_]{0,63}|[a-z_][a-z0-9_.-]{0,63})$")  # one case only: mixed case may be base64
URL_ARG = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
FS_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|[\\/]|~[\\/]?|\.\.?[\\/])")
# A home folder ANYWHERE in a string (not only at the start), so "node C:\Users\x\a.js" loses the user name too.
HOME_ANY = re.compile(r"(?:[A-Za-z]:)?[\\/](?:Users|home)[\\/][^\\/\s\"']+|(?<![^\s\"'=:])/root(?=[\\/\s\"']|$)", re.I)
HOME_PREFIX = HOME_ANY  # old name, kept for callers
# \\host\share\user or //host/share/user (not the // after a URL scheme's colon).
UNC = re.compile(r"(?<![:\w])(?:\\\\|//)[^\\/\s]+(?:[\\/][^\\/\s]+){0,2}")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}")
# Bare positional words that may be shown (see the module docstring for the policy).
PKG_RUNNERS = frozenset(("npx", "uvx", "bunx", "pnpx", "dlx", "exec", "-y", "--yes"))
RUNNER_VALUE_FLAGS = frozenset(("--from", "--with"))
KNOWN_PACKAGES = frozenset(("mcp-remote", "mcp-proxy", "supergateway", "fastmcp", "mcp-inspector", "docs-mcp"))
SCOPED_PKG = re.compile(r"^@[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*(?:@[a-z0-9^~][a-z0-9.^~+_-]*)?$")
VERSIONED_PKG = re.compile(r"^[a-z0-9][a-z0-9._-]*@(?:[\^~]?\d[a-z0-9.+_-]*|latest|next|beta|alpha|canary|rc|stable)$")
IMAGE_REF = re.compile(r"^(?:[a-z0-9-]+(?:\.[a-z0-9-]+)+(?::\d+)?/|mcp/)[a-z0-9._-]+(?:/[a-z0-9._-]+)*(?::[a-z0-9._-]+)?$")


WORD_DIGIT = re.compile(r"^[a-z]{3,}\d{1,2}$")  # context7, k8s-style: a real word with 1-2 trailing digits


def _randomish(seg):
    """True for a token that may be an id or a key: mixed letters and digits (6+ chars), 4+ digits, or a known secret shape."""
    digits = sum(c.isdigit() for c in seg)
    return _looks_secret(seg) or digits >= 4 or (digits and any(c.isalpha() for c in seg) and len(seg) >= 6)


def _safe_word(a):
    """A package / image / module name or a runner sub-command. Everything else is untrusted text."""
    if a in RUNNER_WORDS:
        return True
    if not PKG_NAME.match(a) or not re.search(r"[-./@:_]", a) or _looks_secret(a):
        return False
    name = re.split(r"(?<!^)[@:]", a, 1)[0]  # the version / tag after @ or : is not checked for randomness
    return not any(_randomish(p) and not WORD_DIGIT.match(p) for p in re.split(r"[-./_@]", name) if p)


def _known_package(a):
    """(b) of the policy: a package / image reference we are willing to show."""
    if not _safe_word(a):
        return False
    name = re.split(r"(?<!^)@", a, 1)[0]
    return bool(SCOPED_PKG.match(a) or VERSIONED_PKG.match(a) or IMAGE_REF.match(a) or name in KNOWN_PACKAGES
                or name.startswith("mcp-server-") or name.endswith("-mcp") or name.endswith("-mcp-server"))


def _mask_path(a):
    a = _scrub_paths(a)
    a = "".join(MASK if (p not in ("/", "\\") and p and _randomish(p)) else p for p in re.split(r"([\\/])", a))
    return _mask_text(EMAIL.sub(MASK, a))


def _safe_flag(f):
    """A flag name is shown only when it is word-like (no random-looking part)."""
    return bool(FLAG_NAME.match(f)) and not any(_randomish(p) for p in re.split(r"[-_.]", f) if p)


def _key_only(a):
    k, _, v = a.partition("=")
    if not v.strip("="):  # "abc==" is base64 padding, not KEY=VALUE
        return MASK
    return (k + "=" + MASK) if ENV_NAME.match(k) and not _randomish(k) else MASK


# Strict shapes for allowlisted flag values: anything else is masked (a value is free text).
NUMBER = re.compile(r"^\d{1,6}(?:\.\d{1,4}){0,2}$")
LOCAL_HOSTS = frozenset(("localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0", "::", "host.docker.internal"))
ENUM_WORDS = frozenset(("stdio", "sse", "http", "https", "streamable-http", "streamablehttp", "ws", "websocket",
                        "debug", "info", "warn", "warning", "error", "critical", "trace", "fatal", "off", "notice",
                        "verbose", "silent", "always", "missing", "never", "host", "bridge", "none", "true", "false",
                        "read-only", "readonly", "read-write", "dev", "prod", "production", "development", "test"))
PATH_FLAGS = frozenset(("--directory", "--dir", "--cwd", "--root", "-jar"))
URL_FLAGS = frozenset(("--url", "--endpoint", "--base-url", "--server-url"))
PKG_FLAGS = frozenset(("--from", "--with", "--package", "--image"))
PLATFORM = re.compile(r"^(?:linux|windows|darwin)/(?:amd64|arm64|arm|386)(?:/v\d)?$")
MODULE = re.compile(r"^[a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)*$")


BROWSERS = frozenset(("chromium", "chrome", "firefox", "webkit", "msedge", "edge", "safari", "chrome-beta", "chrome-dev",
                      "chrome-canary", "msedge-beta", "msedge-dev"))
TIMEZONE = re.compile(r"^(?:UTC|GMT|[A-Z][A-Za-z]+(?:/[A-Z][A-Za-z_+-]+){1,2})$")
VIEWPORT = re.compile(r"^\d{2,5}[x,]\d{2,5}$")
DB_BASENAME = re.compile(r"^[A-Za-z0-9._-]{1,60}\.(?:db|sqlite|sqlite3|sqlitedb|duckdb)$")
GIT_REPO = re.compile(r"^git\+https://([a-z0-9.-]+\.[a-z]{2,})/([A-Za-z0-9._-]{1,60})/([A-Za-z0-9._-]{1,80}?)(?:\.git)?$")


def _flag_special(v, flag):
    """Strict per-flag shapes. Returns the text to show, or None to fall through to the generic rules."""
    low = v.lower()
    if flag == "--browser":
        return v if low in BROWSERS else MASK
    if flag in ("--timezone", "--local-timezone"):
        return v if TIMEZONE.match(v) and not _looks_secret(v) else MASK
    if flag == "--viewport-size":
        return v if VIEWPORT.match(v) else MASK
    if flag == "--db-path":
        base = re.split(r"[\\/]", v)[-1]
        if not DB_BASENAME.match(base) or any(_randomish(p) for p in re.split(r"[-_.]", base) if p):
            return MASK
        return base if base == v else MASK + "/" + base  # directories (they may hold the user name) are hidden
    if flag in PKG_FLAGS:
        m = GIT_REPO.match(v)
        if m and not any(_randomish(g) or _looks_secret(g) for g in m.groups()[1:]):
            return v
    return None


def _show_value(v, flag=None):
    """Display the value of an allowlisted (non-secret) flag: only a strict safe shape is shown."""
    sp = _flag_special(v, flag)
    if sp is not None:
        return sp
    if flag in URL_FLAGS or (flag is None and URL_ARG.match(v)):
        return mask_url(v) if URL_ARG.match(v) else MASK
    if URL_ARG.match(v):
        return mask_url(v)
    if flag in PATH_FLAGS or (flag is None and FS_PATH.match(v)):
        return _mask_path(v) if FS_PATH.match(v) and not re.search(r"\s", v) else MASK
    if "=" in v:
        return _key_only(v)
    if _looks_secret(v) or re.search(r"\s", v):
        return MASK
    low = v.lower()
    if NUMBER.match(v) or low in ENUM_WORDS or low in LOCAL_HOSTS:
        return v
    if re.match(r"^(?:localhost|127\.0\.0\.1|\[::1\]|0\.0\.0\.0):\d{1,5}$", low):
        return v
    if flag in PKG_FLAGS or flag == "-p":
        return v if _known_package(v) else MASK
    if flag == "--platform" and PLATFORM.match(v):
        return v
    if flag == "-m" and MODULE.match(v) and not any(_randomish(p) for p in v.split(".")):
        return v
    return MASK


def _env_value(v):
    if "=" in v:
        return _key_only(v)
    return v if ENV_NAME.match(v) and not _looks_secret(v) else MASK


def _positional(a, after_runner=False, tool_ok=False):
    if EMAIL.search(a):
        return MASK  # alice@example.com also looks like name@version
    if a in RUNNER_WORDS:
        return a
    if URL_ARG.match(a):
        return mask_url(a)
    if FS_PATH.match(a) and not re.search(r"\s", a):
        return _mask_path(a)
    if "=" in a:
        return _key_only(a)
    if tool_ok and _safe_word(a):  # uvx --from <shown repo> <tool>: the entry-point name
        return a
    if _known_package(a):  # after npx / uvx / -y too: an unknown bare word may be a private name
        return a
    return MASK


def _is_runner_command(command):
    if not isinstance(command, str) or not command.strip():
        return False
    base = re.split(r"[\\/]", command.strip())[-1].lower()
    return re.sub(r"\.(?:cmd|exe|bat|ps1)$", "", base) in PKG_RUNNERS


def mask_args(args, command=None):
    """Mask an args list (one output entry per input arg). `command` (optional) is the program the args belong to;
    when it is a package runner such as npx, the first positional arg is treated as the package name."""
    tool_ok = False  # True right after a --from value that was shown, so the entry-point name may be shown too
    out, nxt, vflag = [], None, None  # nxt: how to show the next arg ("secret", "value", "env", "unknown") or None
    runner = _is_runner_command(command)  # True: the next positional arg directly follows a package runner
    for a in args:
        a = str(a)
        if nxt == "secret":
            out.append(MASK)
            nxt, runner = None, False
            continue
        if a.startswith("-") and len(a) > 1:
            flag, eq, val = a.partition("=")
            nxt = None
            if a in BOOL_FLAGS:
                out.append(a)
                runner = runner or a in PKG_RUNNERS
                continue
            runner = bool(eq) and flag in RUNNER_VALUE_FLAGS
            tool_ok = False
            if eq:
                if SECRET_FLAG.match(flag) or not _safe_flag(flag):
                    out.append((flag if _safe_flag(flag) else MASK) + "=" + MASK)
                elif flag in VALUE_FLAGS:
                    out.append(flag + "=" + _show_value(val, flag))
                    tool_ok = flag == "--from" and out[-1] != flag + "=" + MASK
                elif flag in ENV_FLAGS:
                    out.append(flag + "=" + _env_value(val))
                else:
                    out.append(flag + "=" + MASK)
            elif SECRET_FLAG.match(a):
                out.append(a if _safe_flag(a) else MASK)
                nxt = "secret"
            elif a in VALUE_FLAGS:
                out.append(a)
                nxt, vflag = "value", a
            elif a in ENV_FLAGS:
                out.append(a)
                nxt = "env"
            elif _safe_flag(a):
                out.append(a)
                nxt = "unknown"  # may take a value we cannot classify
            elif re.match(r"^-[A-Za-z]", a) and not a.startswith("--"):
                out.append(a[:2] + MASK)  # -Hvalue / -pSECRET: short flag with the value attached
            else:
                out.append(MASK)
            continue
        nxt_runner = False
        if nxt == "value":
            out.append(_show_value(a, vflag))
            tool_ok = vflag == "--from" and out[-1] != MASK
            nxt_runner = vflag in RUNNER_VALUE_FLAGS  # uvx --from pkg <tool>: the tool name follows a runner
        elif nxt == "env":
            out.append(_env_value(a))
        elif nxt == "unknown":
            out.append(_key_only(a) if "=" in a else MASK)
        else:
            out.append(_positional(a, runner, tool_ok))
            tool_ok = False
            nxt_runner = a in PKG_RUNNERS
        nxt, vflag, runner = None, None, nxt_runner
    return out


# ------------------------------------------------------------ server record
def _keys(v):
    return sorted(mask_key(k) for k in v) if isinstance(v, dict) else []


def _server(name, cfg, scope, source, project=None, enabled=None):
    cfg = cfg if isinstance(cfg, dict) else {}
    url = cfg.get("httpUrl") or cfg.get("serverUrl") or cfg.get("url")
    command = cfg.get("command")
    t = str(cfg.get("type") or cfg.get("transport") or "").lower()
    if t in ("streamable-http", "streamablehttp", "http"):
        transport = "http"
    elif t == "sse":
        transport = "sse"
    elif t == "stdio":
        transport = "stdio"
    elif url:
        transport = "http"
    elif command:
        transport = "stdio"
    else:
        transport = "unknown"
    if transport in ("http", "sse") and not url:
        transport = "unknown"
    if cfg.get("disabled") is True or cfg.get("enabled") is False:
        enabled = False
    elif cfg.get("enabled") is True:
        enabled = True
    args = cfg.get("args")
    raw_args = [str(a) for a in args] if isinstance(args, list) else []
    shown = mask_args(raw_args, command)
    rec = {
        "name": mask_name(name), "transport": transport,
        "command": mask_value(command) if isinstance(command, str) else None,
        "args": shown,
        "argsMasked": sum(1 for a, b in zip(raw_args, shown) if a != b),  # how many args were hidden or shortened
        "url": mask_url(url) if isinstance(url, str) else None,
        "envKeys": _keys(cfg.get("env")),
        "headerKeys": sorted(set(_keys(cfg.get("headers")) + _keys(cfg.get("http_headers")) + _keys(cfg.get("env_http_headers")))),
        "scope": scope, "source": source, "enabled": enabled,
    }
    if project:
        rec["project"] = _project_name(project)
    return rec


def _project_name(path):
    """A tracked repo's display name: its folder name (never the absolute path, which holds the user name)."""
    p = str(path).replace("\\", "/").rstrip("/")
    if HOME_ANY.fullmatch(p) or re.fullmatch(r"(?:[A-Za-z]:)?/(?:Users|home)", p, re.I):
        return "~"
    return mask_name(p.rsplit("/", 1)[-1] or p)


def _servers_from(table, scope, source, project=None, disabled=()):
    out = []
    if isinstance(table, dict):
        for name, cfg in table.items():
            out.append(_server(name, cfg, scope, source, project, False if name in disabled else None))
    return out


# ------------------------------------------------------------------ adapters
# To support another agent, append ONE Adapter(id, name, locate) to ADAPTERS; locate(paths, repos) returns FileSpecs.
class FileSpec:
    def __init__(self, path, scope, root, fmt, extract):
        self.path, self.scope, self.root, self.fmt, self.extract = path, scope, root, fmt, extract


class Adapter:
    def __init__(self, id, name, locate):
        self.id, self.name, self.locate = id, name, locate


def _simple(key, scope):
    return lambda data, src: _servers_from(data.get(key), scope, src)


def _norm_path(p):
    """Compare key for a folder path: / and \\ unified, trailing slashes dropped, case folded on Windows."""
    p = str(p).replace("\\", "/")
    p = p.rstrip("/") or p
    return p.casefold() if os.name == "nt" else p


def _claude_user_extract(data, src, repos=()):
    """User servers plus local-scope servers of TRACKED repos only; other projects in ~/.claude.json are skipped unread."""
    out = _servers_from(data.get("mcpServers"), "user", src)
    tracked = {_norm_path(os.path.abspath(r)) for r in repos} | {_norm_path(r) for r in repos}
    projs = data.get("projects")
    if isinstance(projs, dict) and tracked:
        for pth, pc in projs.items():
            if _norm_path(pth) in tracked and isinstance(pc, dict):
                dis = pc.get("disabledMcpServers")
                out += _servers_from(pc.get("mcpServers"), "local", src, str(pth), dis if isinstance(dis, list) else ())
    return out


def _j(*parts):
    return os.path.join(*parts)


def _user_spec(f, p, fmt, extract):
    return FileSpec(f, "user", p.home if f.startswith(p.home) else os.path.dirname(f), fmt, extract)


def _claude_code(p, repos):
    cfg = p.claude_config_dir
    specs = [FileSpec(_j(cfg, ".claude.json") if cfg else _j(p.home, ".claude.json"), "user", cfg or p.home, "json",
                      lambda data, src: _claude_user_extract(data, src, repos))]
    for d in p.managed_dirs:
        specs.append(FileSpec(_j(d, "managed-mcp.json"), "managed", d, "json", _simple("mcpServers", "managed")))
    return specs + [FileSpec(_j(r, ".mcp.json"), "project", r, "json", _simple("mcpServers", "project")) for r in repos]


def _claude_desktop(p, repos):
    files = []
    if p.appdata:
        files.append(_j(p.appdata, "Claude", "claude_desktop_config.json"))
        pk = _j(os.path.dirname(p.appdata), "Local", "Packages")  # MSIX installs keep a virtualised copy here
        try:
            names = sorted(n for n in os.listdir(pk) if n.startswith("Claude_"))
        except OSError:
            names = []
        files += [_j(pk, n, "LocalCache", "Roaming", "Claude", "claude_desktop_config.json") for n in names]
    files.append(_j(p.home, "Library", "Application Support", "Claude", "claude_desktop_config.json"))
    files.append(_j(p.home, ".config", "Claude", "claude_desktop_config.json"))
    return [_user_spec(f, p, "json", _simple("mcpServers", "user")) for f in files]


def _cursor(p, repos):
    specs = [_user_spec(_j(p.home, ".cursor", "mcp.json"), p, "json", _simple("mcpServers", "user"))]
    return specs + [FileSpec(_j(r, ".cursor", "mcp.json"), "project", r, "json", _simple("mcpServers", "project")) for r in repos]


def _vscode(p, repos):
    files = [_j(p.appdata, "Code", "User", "mcp.json")] if p.appdata else []
    files += [_j(p.home, "Library", "Application Support", "Code", "User", "mcp.json"), _j(p.home, ".config", "Code", "User", "mcp.json")]
    specs = [_user_spec(f, p, "json", _simple("servers", "user")) for f in files]
    return specs + [FileSpec(_j(r, ".vscode", "mcp.json"), "project", r, "json", _simple("servers", "project")) for r in repos]


def _gemini(p, repos):
    specs = [_user_spec(_j(p.home, ".gemini", "settings.json"), p, "json", _simple("mcpServers", "user"))]
    return specs + [FileSpec(_j(r, ".gemini", "settings.json"), "project", r, "json", _simple("mcpServers", "project")) for r in repos]


def _codex(p, repos):
    specs = [_user_spec(_j(p.home, ".codex", "config.toml"), p, "toml", _simple("mcp_servers", "user"))]
    return specs + [FileSpec(_j(r, ".codex", "config.toml"), "project", r, "toml", _simple("mcp_servers", "project")) for r in repos]


def _windsurf(p, repos):
    return [_user_spec(_j(p.home, ".codeium", "windsurf", "mcp_config.json"), p, "json", _simple("mcpServers", "user"))]


ADAPTERS = [
    Adapter("claude-code", "Claude Code", _claude_code),
    Adapter("claude-desktop", "Claude Desktop", _claude_desktop),
    Adapter("cursor", "Cursor", _cursor),
    Adapter("vscode", "VS Code", _vscode),
    Adapter("gemini-cli", "Gemini CLI", _gemini),
    Adapter("codex", "Codex", _codex),
    Adapter("windsurf", "Windsurf", _windsurf),
]


# ------------------------------------------------------------------ reading
def _inside(child, root):
    try:
        c, r = os.path.normcase(os.path.realpath(child)), os.path.normcase(os.path.realpath(root))
        return os.path.commonpath([c, r]) == r
    except (ValueError, OSError):
        return False


def _display(path, home):
    a, h = os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.abspath(home))
    try:
        if os.path.commonpath([a, h]) == h:
            return "~/" + os.path.relpath(os.path.abspath(path), os.path.abspath(home)).replace(os.sep, "/")
    except ValueError:
        pass
    return _scrub_paths(os.path.abspath(path).replace(os.sep, "/"))


def _read(spec):
    """(ok, error, servers). Never raises; never returns raw file content."""
    if not _inside(spec.path, spec.root):
        return False, "symlink points outside the allowed folder", []
    try:
        if os.path.getsize(spec.path) > MAX_FILE_BYTES:
            return False, "file larger than 2 MB, skipped", []
        with open(spec.path, "rb") as fh:
            raw = fh.read(MAX_FILE_BYTES + 1)
    except OSError:
        return False, "cannot read file", []
    if len(raw) > MAX_FILE_BYTES:
        return False, "file larger than 2 MB, skipped", []
    try:
        text = raw.decode("utf-8-sig")
        if spec.fmt == "toml":
            if sys.version_info < (3, 11):
                return False, NO_TOML, []
            import tomllib
            data = tomllib.loads(text)
        else:
            data = json.loads(text)
    except json.JSONDecodeError as e:
        return False, "invalid JSON at line %d" % e.lineno, []
    except UnicodeDecodeError:
        return False, "file is not UTF-8 text", []
    except Exception as e:  # tomllib.TOMLDecodeError, or anything unexpected inside a parser
        m = re.search(r"line (\d+)", str(e))
        return False, ("invalid TOML at line " + m.group(1)) if m else "invalid TOML", []
    if not isinstance(data, dict):
        return False, "top level is not an object", []
    try:
        return True, None, spec.extract(data, os.path.basename(spec.path))
    except Exception:
        return False, "unexpected structure", []


def _repo_list(tracked):
    out, seen = [], set()
    for r in tracked or []:
        if isinstance(r, str) and r and os.path.isdir(r):
            k = os.path.normcase(os.path.realpath(r))
            if k not in seen:
                seen.add(k)
                out.append(r)
    return out


def scan(paths=None, tracked_repos=None, adapters=None):
    paths = paths or Paths()
    repos = _repo_list(tracked_repos)
    clients = []
    for ad in (adapters if adapters is not None else ADAPTERS):
        files, servers, notices = [], [], []
        try:
            specs = ad.locate(paths, repos)
        except Exception:
            specs = []
        for spec in specs:
            if not os.path.lexists(spec.path):
                continue
            ok, err, found = _read(spec)
            if err == NO_TOML and NO_TOML not in notices:
                notices.append(NO_TOML)
            files.append({"path": _display(spec.path, paths.home), "scope": spec.scope, "ok": ok, "error": err, "serverCount": len(found)})
            servers += found
        c = {"id": ad.id, "name": ad.name, "detected": bool(files), "files": files, "servers": servers}
        if notices:
            c["notices"] = notices
        clients.append(c)
    return {"schema": 1, "scannedAt": int(time.time()), "py": "%d.%d.%d" % tuple(sys.version_info[:3]), "clients": clients}


def check_command(command, path=None):
    """Look a command up on PATH. shutil.which only; the binary is never executed."""
    if not isinstance(command, str) or not command.strip():
        return {"found": False, "path": None}
    found = shutil.which(command.strip(), path=path)
    return {"found": bool(found), "path": _mask_path(found) if found else None}
