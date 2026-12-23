# MCP page

The MCP page (`#/mcp`) shows which MCP servers your AI tools are set up with, and helps you copy a snippet to add one. It needs the local server. Code: `paneboard/mcp_scan.py` (scan and masking), `paneboard/mcp_snippets.py` (snippets), `paneboard/data/mcp_catalog.json` (catalog).

## Read-only guarantee

- Paneboard never writes another tool's config file.
- It never starts an MCP server and never runs a command taken from a config file.
- "Check command" (`POST /api/mcp/check`, needs the write token) calls `shutil.which` on a bare command name. Nothing is executed.
- Snippets are text for you to paste yourself.

## Files read

A fixed list, with no folder crawling. User-scope files are read always. Project files are read only for the repos in `sources.git.repos`.

| Client | User scope | Project scope (per tracked repo) |
| --- | --- | --- |
| Claude Code | `~/.claude.json` (user servers, plus local-scope servers of tracked repos only) and a managed `managed-mcp.json` when present | `.mcp.json` |
| Claude Desktop | `claude_desktop_config.json` in the usual per-OS folder | none |
| Cursor | `~/.cursor/mcp.json` | `.cursor/mcp.json` |
| VS Code | `Code/User/mcp.json` in the per-OS user folder | `.vscode/mcp.json` |
| Gemini CLI | `~/.gemini/settings.json` | `.gemini/settings.json` |
| Codex | `~/.codex/config.toml` *(requires Python 3.11+)* | `.codex/config.toml` *(requires Python 3.11+)* |
| Windsurf | `~/.codeium/windsurf/mcp_config.json` | none |

Each file is parsed on its own. A file that cannot be parsed is listed with a short reason and does not hide the others. Files over 2 MB are skipped. With no repos configured, only user-scope files are read. Codex TOML files (`config.toml`) are parsed with the Python 3.11+ standard-library `tomllib` module; on Python 3.9–3.10 they are listed with a `needs Python 3.11` notice while all JSON-based clients continue to work normally.

## What is shown and what is masked

Per server: name, transport, masked command and arguments, masked URL, KEY names of environment variables and headers, scope, and the source file relative to `~`. Masking is done on the server, so raw config text never reaches the browser.

- Environment and header values are never sent. Only the key names appear (shown as `KEY=` followed by bullets).
- URL user info and query values are masked.
- Secret-looking arguments and the values of secret-named flags are masked.
- Home folders, email addresses and UNC host and share names are masked wherever they appear.
- A positional argument is shown only if it is a known runner word, a package reference, or an allowlisted flag value. Others are masked and counted.
- Commands over 4096 characters are cut. Responses are capped at 1 MB. Errors never include exception text or file content.

Masking prefers hiding a harmless word over showing a private one. The scan is pattern based, so treat unusual configs with care.

## Catalog and snippets

"Add a server" lists entries from the catalog (`GET /api/mcp/catalog`; file limit 256 KB, 200 servers). Each entry has `id`, `name`, `repo`, `transport` (stdio or http), `secrets` (names only), `risk`, `note` and `verifiedAt`. `GET /api/mcp/snippet?id=<id>&client=<client>&os=posix|nt` renders a snippet. Clients: `claude-code-cli`, `claude-code-json`, `claude-desktop`, `cursor`, `vscode`, `gemini`, `codex`, `windsurf`. Secret values are placeholders: you fill them in. The page repeats: "Paneboard does not write configs. Paste it yourself."

Catalog entries record the date they were last checked against the upstream README. Check the upstream project before you install anything.

## Routes

- `GET /api/mcp` (cached 10 s, `?refresh=1` rescans)
- `GET /api/mcp/catalog`
- `GET /api/mcp/snippet`
- `POST /api/mcp/check` (needs `X-Paneboard-Token`)

GET routes refuse requests whose Origin is not this server, or whose `Sec-Fetch-Site` is cross-site.

## Known limitations

- The client list and file locations are fixed in code. A client that moves its config file is missed until Paneboard is updated.
- Per-OS file locations (for example packaged Claude Desktop folders) were written from documentation and are only checked on Windows here.
- Masking can hide useful arguments.
- Codex `config.toml` scanning requires Python 3.11 or newer (stdlib `tomllib`). Older Python versions (3.9–3.10) report a notice instead of parsing TOML files.
- The scan shows what is configured, not whether a server works or is safe.
