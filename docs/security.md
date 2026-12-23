# Security and privacy

Paneboard is a local tool for one person on one machine. This page lists what it does, what it stores, and what it cannot protect. To report a problem, follow [SECURITY.md](../SECURITY.md) (private advisory, not a public issue). Only the latest `main` is supported.

## Threat model

- In scope: other websites you have open trying to reach the local server, accidental exposure on a network, secrets leaking into logs or the browser.
- Out of scope: malware running as your own user, other local users on a shared machine, a hostile local administrator, or running Paneboard behind a reverse proxy or on a shared host.

### Every local process is trusted

Paneboard trusts every process that can open a connection to its loopback port. Be clear about what that means:

- `GET /api/csrf` hands the write token (`X-Paneboard-Token`) to any local client that sends no `Origin` header (browsers always send one on cross-site requests, so other websites are refused; a script, a CLI or another program is not). With that token a local program can call every write route, including terminals and the AI summary, the same as the dashboard can.
- The scoped bridge token in `paneboard-bridge.json` (used by `paneboard wrap`) only works on the 4 bridge routes (attach, push, detach, poll input). It limits what that file alone grants to a process that can read it. It is not a boundary against a local process, which can ask `GET /api/csrf` for the full token instead.
- A bridge caller says which program it wraps (`command`). Only the basenames `claude`, `codex`, `gemini` and `agy` get the lenient (heuristic) input check; any other or missing name gets strict. Paneboard cannot verify the claim.
- On a machine with more than one user account, `127.0.0.1` is shared: other users' processes can reach the port and fetch the token too. Do not run Paneboard with terminals enabled on a shared or multi-user machine.

## Network surface

- Binds to `127.0.0.1` (or `localhost`). `host` and `--host` accept only these two loopback names (IPv6 `::1` is not supported). There is no option to listen on a network address.
- Every request must carry a `Host` of `127.0.0.1` or `localhost`, else 403. This blocks DNS rebinding.
- Write routes (`POST`, `PUT`, `PATCH`, `DELETE`) are limited to state, calendars (including `.ics` import), Jira, Brain vault config, watched repos / ignore list / folder preview, on-demand Repo Analyzer (`POST /api/insights/repo-analyze`), Toolbox refresh, MCP check, local AI summary (`POST /api/insights/impact/ai-summary`), Live/Sessions reply (`POST /api/live/reply`), and terminals. Everything else is 405.
- `GET /api/budget` and `GET /api/team/insights` are read-only (local token counts and read-only git + cached Jira insights). They add no write routes and never emit raw email addresses or full filesystem paths.
- Writes need the header `X-Paneboard-Token`, a random value created at each server start and served only by `GET /api/csrf`. A stale token gives 403 "Missing or stale token". An `Origin` header, when sent, must be this server's own address (`http://127.0.0.1:<port>` or `http://localhost:<port>`).
- Every `/api/*` route refuses a `Sec-Fetch-Site` that is not `same-origin` or `none`.
- Body size caps: 4 KB for most writes, larger for the data file and Jira settings, 16 KB for terminals. JSON only.
- Static files: only `/` and `/index.html` are served (allowlist `STATIC_ALLOW`). Source files, `*.local.json`, the log, 8.3 short names, trailing dots, backslashes, NTFS streams and encoded traversal all return 404.
- Response security headers: every response (HTML, API and errors) sends `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY` and a `Content-Security-Policy` header:
  - HTML responses (`/` and `/index.html`) send:
    `default-src 'self'; script-src 'self' 'sha256-<hash>'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; img-src 'self' https://github.com https://avatars.githubusercontent.com; connect-src 'self' https://api.github.com; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'`.
    The `script-src` SHA-256 hash is computed dynamically at serve time from the single inline `<script>` block in `index.html` (`'unsafe-inline'` is not enabled for scripts). This blocks clickjacking/framing (`frame-ancestors 'none'` + `X-Frame-Options: DENY`), cross-origin `connect-src` exfiltration to arbitrary hosts, plugins (`object-src 'none'`), `<base>` hijacking (`base-uri 'none'`), foreign script origins, injected inline `<script>` tags and inline `on*=` event handlers.
  - Remaining HTML CSP allowances: `style-src` keeps `'unsafe-inline'` because the single-file UI uses an inline `<style>` block and dynamic inline `style="..."` attributes; `style-src`/`font-src` allow Google Fonts (`fonts.googleapis.com` / `fonts.gstatic.com`); `connect-src` allows `https://api.github.com` for the on-demand Favourites "Refresh details" fetch; `img-src` allows `https://github.com` and `https://avatars.githubusercontent.com` for the optional GitHub profile avatar on Favourites.
  - API and error responses send a locked-down CSP: `default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`.
  - The page sets text with `textContent` or escaping; this has been checked by tests, not by an external review.

## What leaves your machine

| What | When | Where to |
| --- | --- | --- |
| Fonts stylesheet (Manrope & JetBrains Mono) | Every page load, unless blocked | `fonts.googleapis.com` (and font files from `fonts.gstatic.com`) |
| GitHub avatar | Only if you save a GitHub username on Favourites | `github.com` (redirects to `avatars.githubusercontent.com`), `referrerpolicy="no-referrer"` |
| Repo stats | Only when you press "Refresh details" on Favourites, "Check latest stats" on Toolbox, or analyze a GitHub repo via local `gh` CLI | `api.github.com`, unauthenticated, no redirects, 10 s timeout, 1 MB reply cap, Toolbox at most 40 repos per click |
| Calendar events | Only after you add a feed | `https` or `webcal` links on `calendar.google.com`, `outlook.live.com`, `outlook.office365.com`, `outlook.office.com`, `*.office365.com`, `*.outlook.com`. IPs, `localhost`, user names in the URL and non-443 ports are refused. At most 3 redirects, each re-checked. 15 s, 5 MB. |
| Jira issues | Only after you save Jira settings | `https://<site>.atlassian.net`, `GET /rest/api/3/search/jql` only. No redirects, 15 s, 5 MB. |

Nothing else. There is no telemetry, no crash reporting, no update check, and no account. Paneboard never runs `git fetch` or `git push`; git is run read-only with `--no-optional-locks`.

## What is stored and where

See [config.md](config.md) for the data folder order. Files: your local Paneboard state file for tasks and settings (plain JSON, with three rotating backups), `calendars.local.json`, `calendars_ics/`, `jira.local.json`, `paneboard-brain.local.json`, `watched-repos.local.json`, `watched-ignored.local.json`, `toolbox.cache.local.json`, `paneboard-killswitch.json`, `paneboard-bridge.json` (while terminals are enabled), the local server log (about 1 MB, rotated; no URLs or data), and in browser `localStorage` a copy of tasks and settings plus Favourites. The terminals audit log is covered in [terminals.md](terminals.md).

## Secrets handling

- Calendar secret iCal links and the Jira API token are the only secrets Paneboard stores.
- Windows: encrypted with DPAPI (current user scope, via `ctypes`). Another Windows user, or a copy of the file on another computer, cannot decrypt them.
- macOS and Linux: stored as plain text in the same file, created with mode 0600 (owner only). There is no encryption. Anyone who can read your files as you, or a backup of your home folder, can read them. Treat the data folder as sensitive and keep it out of cloud sync and Git.
- On every platform, software running as your own user can read them (on Windows it can ask DPAPI to decrypt). Treat your OS account as the boundary.
- The Settings page shows which storage is active, based on what the server reports. Secrets are not put in `localStorage`, logs or API responses. The calendar list returns only a masked host and the last 6 characters; the Jira token is never shown again after you save it.
- To revoke: remove the calendar in Paneboard and reset its secret address at Google (or unpublish at Outlook); revoke the Jira token at id.atlassian.com.

## Local AI summary

"Generate AI Summary" runs only Claude Code (`claude -p --tools "" --strict-mcp-config`, prompt on stdin), `llm` or Ollama, in an empty temp folder with a minimal environment. Codex and other agent CLIs are not started for summaries: their tools (Codex's read-only sandbox still runs shell commands) could read credential files into the text. Use "Copy Prompt" with them. The child gets the CLI's own auth keys plus proxy / TLS names (`HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY`, `NODE_EXTRA_CA_CERTS`, `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `XDG_CONFIG_HOME`) and, for Claude Code on Bedrock / Vertex, `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`, `ANTHROPIC_MODEL`, `AWS_REGION`, `AWS_DEFAULT_REGION` and `AWS_PROFILE`. Static AWS keys (`AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`) are never passed: Bedrock users sign in with a named profile or SSO.

## Reading your local data

Paneboard reads, never writes: Claude Code transcripts (`~/.claude/projects`), agy data (`~/.gemini`), Codex/Cursor/Grok Build session metadata (including read-only SQLite `mode=ro` reads of `~/.codex/state_5.sqlite` and Cursor `state.vscdb`), your Obsidian / Brain vault markdown files, Claude memory notes, git worktree status, MCP config files, and folder names for the Toolbox. For the Live view it also reads the current folder of your own terminal processes, to show which repo each one is in (on Windows this is a read-only look at the process's memory, never another user's process; PowerShell shells are skipped because their folder is not tracked in the process). Insights holds only counts, sizes, timestamps, tool and model names in memory. SQLite files under `~/.gemini` are never opened. The Sessions page shows transcript text, with common secret shapes (`sk-`, `ghp_`, `AKIA`, JWTs, private keys, `password=` values) replaced by `[redacted]`. This is pattern matching, not a guarantee, so do not expose the page.

## Terminals

The riskiest feature, and off by default. See [terminals.md](terminals.md): repo-bound launches, server-built argv, minimal environment, input classifier (a speed bump, not a sandbox), confirm tokens, kill switch, hash-chained audit log, Windows job objects.

The Live / Sessions reply box (`POST /api/live/reply`) is separate from managed terminals and is off by default (opt-in: enable with `"liveReply": true` or `PANEBOARD_LIVE_REPLY=1`; see [config.md](config.md)). Each reply runs through the same input classifier and confirm tokens, is refused while the kill switch is tripped (also the saved `paneboard-killswitch.json` when terminals are off), is written to `paneboard-audit.jsonl` before the process starts (no row, no reply), runs with the minimal environment (plus `terminals.envAllow.claude` / `.codex`), and only in the session's own folder when that folder is a local path (no network / UNC paths) inside `sources.git.repos` or `terminals.workspaceRoots` (any safe local folder when neither is set). Error messages never echo raw exception text.

## Known limitations

- No external security review has been done. No signed releases yet.
- The HTML `Content-Security-Policy` allows `'unsafe-inline'` in `style-src` (required by the single-file HTML architecture's inline `<style>` block and dynamic `style="..."` attributes), and permits Google Fonts and on-demand GitHub endpoints listed above. `script-src` does not allow `'unsafe-inline'` (it uses a dynamic SHA-256 hash of the inline `<script>` block).
- Plain-text secrets on macOS and Linux (0600 only).
- The data file is not encrypted on any platform.
- Same-user malware and other local users are not defended against (see "Every local process is trusted").
- Transcript redaction is best effort.
- Windows is the only platform tested by hand. Permission and DPAPI-fallback behaviour on macOS and Linux is covered by unit tests in CI but unproven in daily use.
