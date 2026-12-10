"""Read-only MCP snippet generator for Paneboard.

Paneboard NEVER writes other tools' config files and never launches servers.
This module only validates the catalog and renders copy-paste text.
Stdlib only. Pure functions; the only I/O is load_catalog(path).
"""
import json
import re
from urllib.parse import urlsplit

NOTE = "Paneboard does not write configs. Paste it yourself."

CLIENTS = ("claude-code-cli", "claude-code-json", "claude-desktop", "cursor",
           "vscode", "gemini", "codex", "windsurf")

_ID_RE = re.compile(r"^[a-z0-9-]{1,40}$")
_SECRET_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_FILE = 256 * 1024
_MAX_SERVERS = 200

_TOP = {"id", "name", "repo", "transport", "stdio", "http", "secrets",
        "risk", "note", "verifiedAt", "verified", "source"}
_REQUIRED = {"id", "name", "repo", "transport", "secrets", "risk", "note", "verifiedAt"}


class CatalogError(ValueError):
    pass


def snippet_note():
    """Warning text for the UI. Never embedded in JSON output."""
    return NOTE


def _str(v, field, cap, allow_empty=False):
    if not isinstance(v, str):
        raise CatalogError("%s must be a string" % field)
    if (not v and not allow_empty) or len(v) > cap:
        raise CatalogError("%s empty or longer than %d" % (field, cap))
    if _CTRL_RE.search(v):
        raise CatalogError("%s contains control characters" % field)
    return v


def _https(v, field):
    _str(v, field, 300)
    p = urlsplit(v)
    if p.scheme != "https" or not p.hostname:
        raise CatalogError("%s must be an https URL" % field)
    if "@" in p.netloc or p.username is not None or p.password is not None:
        raise CatalogError("%s must not contain userinfo" % field)
    if p.query or "?" in v:
        raise CatalogError("%s must not contain a query" % field)
    if p.fragment or "#" in v or " " in v:
        raise CatalogError("%s must not contain a fragment or spaces" % field)
    return v


def validate_entry(e):
    if not isinstance(e, dict):
        raise CatalogError("entry must be an object")
    unknown = set(e) - _TOP
    if unknown:
        raise CatalogError("unknown fields: %s" % ", ".join(sorted(unknown)))
    missing = _REQUIRED - set(e)
    if missing:
        raise CatalogError("missing fields: %s" % ", ".join(sorted(missing)))
    if not isinstance(e["id"], str) or not _ID_RE.match(e["id"]):
        raise CatalogError("bad id")
    _str(e["name"], "name", 80)
    _https(e["repo"], "repo")
    _str(e["note"], "note", 400, allow_empty=True)
    if e["risk"] not in ("low", "medium", "high"):
        raise CatalogError("risk must be low, medium or high")
    if not isinstance(e["verifiedAt"], str) or not _DATE_RE.match(e["verifiedAt"]):
        raise CatalogError("verifiedAt must be YYYY-MM-DD")
    if "verified" in e and not isinstance(e["verified"], bool):
        raise CatalogError("verified must be a boolean")
    if "source" in e:
        _https(e["source"], "source")
    if e.get("verified") is True and "source" not in e:
        raise CatalogError("verified entries need a source")
    secrets = e["secrets"]
    if not isinstance(secrets, list) or len(secrets) > 8:
        raise CatalogError("secrets must be a list of at most 8 names")
    for s in secrets:
        if not isinstance(s, str) or not _SECRET_RE.match(s):
            raise CatalogError("bad secret name")
    if len(set(secrets)) != len(secrets):
        raise CatalogError("duplicate secret name")
    t = e["transport"]
    if t not in ("stdio", "http"):
        raise CatalogError("transport must be stdio or http")
    other = "http" if t == "stdio" else "stdio"
    if t not in e or other in e:
        raise CatalogError("entry needs exactly the %s block" % t)
    blk = e[t]
    if not isinstance(blk, dict):
        raise CatalogError("%s must be an object" % t)
    if t == "stdio":
        if set(blk) - {"command", "args"} or "command" not in blk:
            raise CatalogError("stdio needs command and optional args only")
        _str(blk["command"], "command", 100)
        args = blk.get("args", [])
        if not isinstance(args, list) or len(args) > 16:
            raise CatalogError("args must be a list of at most 16")
        for a in args:
            _str(a, "arg", 200, allow_empty=True)
    else:
        if set(blk) != {"url"}:
            raise CatalogError("http needs url only")
        _https(blk["url"], "url")
        if len(secrets) > 1:
            raise CatalogError("http entries take at most one secret")
    return e


def load_catalog(path):
    if hasattr(path, "read_bytes"):  # package resource inside a zip (see resources.py)
        raw = path.read_bytes()[:_MAX_FILE + 1]
    else:
        with open(path, "rb") as f:
            raw = f.read(_MAX_FILE + 1)
    if len(raw) > _MAX_FILE:
        raise CatalogError("catalog too large")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as ex:
        raise CatalogError("catalog is not valid JSON: %s" % ex)
    if not isinstance(data, dict) or set(data) != {"version", "servers"}:
        raise CatalogError("catalog needs exactly version and servers")
    if data["version"] != 1:
        raise CatalogError("unsupported catalog version")
    servers = data["servers"]
    if not isinstance(servers, list) or len(servers) > _MAX_SERVERS:
        raise CatalogError("servers must be a list")
    seen = set()
    for e in servers:
        validate_entry(e)
        if e["id"] in seen:
            raise CatalogError("duplicate id %s" % e["id"])
        seen.add(e["id"])
    return servers


# ---------------------------------------------------------------- rendering

def _launch(entry, os_name):
    """(command, args) for a stdio entry; npx is wrapped in cmd /c on Windows."""
    cmd = entry["stdio"]["command"]
    args = list(entry["stdio"].get("args", []))
    if os_name == "nt" and cmd.lower() in ("npx", "npm", "pnpm", "yarn"):
        return "cmd", ["/c", cmd] + args
    return cmd, args


def _ph(name):
    return "<YOUR_%s>" % name


def _bearer(entry):
    s = entry["secrets"]
    return {"Authorization": "Bearer " + _ph(s[0])} if s else {}


def _env(entry):
    return {n: _ph(n) for n in entry["secrets"]}


_SAFE_POSIX = re.compile(r"^[A-Za-z0-9_@%+=:,./-]+$")
_SAFE_NT = re.compile(r"^[A-Za-z0-9_@%+=:,./\\-]+$")


def _q_posix(s):
    if _SAFE_POSIX.match(s):
        return s
    return "'" + s.replace("'", "'\"'\"'") + "'"


def _q_nt(s):
    if _SAFE_NT.match(s):
        return s
    return '"' + s.replace('"', '\\"') + '"'


def _dump(obj):
    return json.dumps(obj, indent=2)


def _servers_json(entry, os_name, key, style):
    sid = entry["id"]
    body = {}
    if entry["transport"] == "stdio":
        cmd, args = _launch(entry, os_name)
        if style == "typed":
            body["type"] = "stdio"
        body["command"] = cmd
        body["args"] = args
        if entry["secrets"]:
            body["env"] = _env(entry)
    else:
        url = entry["http"]["url"]
        if style == "bridge":
            # Claude Desktop config only starts local commands: bridge via mcp-remote.
            cmd, args = ("cmd", ["/c", "npx"]) if os_name == "nt" else ("npx", [])
            args = args + ["-y", "mcp-remote", url]
            body = {"command": cmd}
            if entry["secrets"]:
                args += ["--header", "Authorization:${DOCK_AUTH_HEADER}"]
                body["args"] = args
                body["env"] = {"DOCK_AUTH_HEADER": "Bearer " + _ph(entry["secrets"][0])}
            else:
                body["args"] = args
        else:
            if style == "typed":
                body["type"] = "http"
            body[{"typed": "url", "url": "url", "httpUrl": "httpUrl",
                  "serverUrl": "serverUrl"}[style]] = url
            if entry["secrets"]:
                body["headers"] = _bearer(entry)
    return _dump({key: {sid: body}})


def _toml_str(s):
    # JSON string escapes are valid TOML basic-string escapes.
    return json.dumps(s, ensure_ascii=True)


def _toml_arr(items):
    return "[" + ", ".join(_toml_str(i) for i in items) + "]"


def _codex(entry, os_name):
    sid = entry["id"]
    lines = ["# " + NOTE, "[mcp_servers.%s]" % sid]
    if entry["transport"] == "stdio":
        cmd, args = _launch(entry, os_name)
        lines.append("command = " + _toml_str(cmd))
        lines.append("args = " + _toml_arr(args))
        if entry["secrets"]:
            lines.append("")
            lines.append("[mcp_servers.%s.env]" % sid)
            for n in entry["secrets"]:
                lines.append("%s = %s" % (n, _toml_str(_ph(n))))
    else:
        lines.append("url = " + _toml_str(entry["http"]["url"]))
        if entry["secrets"]:
            n = entry["secrets"][0]
            lines.append("bearer_token_env_var = " + _toml_str(n))
            lines.append("# Set the environment variable %s to %s before you start Codex." % (n, _ph(n)))
    return "\n".join(lines) + "\n"


def _cli(entry, os_name):
    q = _q_nt if os_name == "nt" else _q_posix
    parts = ["claude", "mcp", "add"]
    if entry["transport"] == "stdio":
        parts += ["--transport", "stdio"]
        for n in entry["secrets"]:
            parts += ["-e", "%s=%s" % (n, _ph(n))]
        parts.append(entry["id"])
        cmd, args = _launch(entry, os_name)
        parts += ["--", cmd] + args
    else:
        parts += ["--transport", "http", entry["id"], entry["http"]["url"]]
        if entry["secrets"]:
            parts += ["--header", "Authorization: Bearer " + _ph(entry["secrets"][0])]
    return "# " + NOTE + "\n" + " ".join(q(p) for p in parts) + "\n"


def _vscode(entry, os_name):
    inputs = []
    for n in entry["secrets"]:
        inputs.append({"type": "promptString", "id": n.lower(),
                       "description": "Enter your value for %s" % _ph(n),
                       "password": True})
    if entry["transport"] == "stdio":
        cmd, args = _launch(entry, os_name)
        body = {"type": "stdio", "command": cmd, "args": args}
        if entry["secrets"]:
            body["env"] = {n: "${input:%s}" % n.lower() for n in entry["secrets"]}
    else:
        body = {"type": "http", "url": entry["http"]["url"]}
        if entry["secrets"]:
            body["headers"] = {"Authorization": "Bearer ${input:%s}" % entry["secrets"][0].lower()}
    out = {}
    if inputs:
        out["inputs"] = inputs
    out["servers"] = {entry["id"]: body}
    return _dump(out)


def snippet(entry, client, os_name="posix"):
    """Render a copy-paste snippet. Pure function, plain string."""
    if client not in CLIENTS:
        raise ValueError("unknown client: %s" % client)
    if os_name not in ("posix", "nt"):
        raise ValueError("os_name must be posix or nt")
    validate_entry(entry)
    if client == "claude-code-cli":
        return _cli(entry, os_name)
    if client == "claude-code-json":
        return _servers_json(entry, os_name, "mcpServers", "typed")
    if client == "claude-desktop":
        return _servers_json(entry, os_name, "mcpServers", "bridge")
    if client == "cursor":
        return _servers_json(entry, os_name, "mcpServers", "url")
    if client == "gemini":
        return _servers_json(entry, os_name, "mcpServers", "httpUrl")
    if client == "windsurf":
        return _servers_json(entry, os_name, "mcpServers", "serverUrl")
    if client == "vscode":
        return _vscode(entry, os_name)
    return _codex(entry, os_name)
