# Worktavo

**One workspace. Everything coordinated.**

## TAVO — Tasks, Agents, Visibility, Orchestration

- **T** — Tasks and projects
- **A** — AI agents and automation
- **V** — Visibility through dashboards and analytics
- **O** — Orchestration across tools and teams

Worktavo (formerly Paneboard) is an open-source, local-first dashboard and CLI command center for developers, engineering managers, and TPMs on **Windows and macOS/Linux**. One page brings together your tasks (**Owner Review Queue** for Jira + ad-hoc sessions), **Team & TPM Insights** (team tasks, Jira-to-commit linkage, and cross-repo delivery tracking), calendar, open work, Claude Code and Antigravity (`agy`) activity, **Leadership Wins & Delivered Value**, **Session Outcomes Tracking**, and optional managed terminals. It runs as a small Python server on your own machine, uses only the Python standard library (with optional `pywinpty` on Windows for full ConPTY terminals), and has no build step and no telemetry. On startup, Paneboard automatically discovers accessible local git repositories so core views work out of the box without editing JSON; optional sources (Obsidian, Jira, calendars) stay off until you configure them.

- **Try it in your browser (zero backend, canned data):** [Interactive Static Demo](docs/demo/index.html)
- **Architecture, specs & build status:** [Product Storyboard](docs/storyboard/index.html)

<!-- Badges go here once the repository is public: CI status, licence, Python versions. -->

Status: v0.1 preview (`oss-prep`). See [Status and limits](#status-and-limits) before relying on it.

## Highlights

- **Team & TPM Insights (`#/team`, `GET /api/team/insights`)**: built for **Engineering Managers and TPMs** to track team members' assigned manual tasks, linked Jira issues, cross-repo delivery stage (`Shipped to prod` / `In dev` / `Pending`), and commit-driven contributor insights in one view — enriching manual team records with read-only git logs and cached Jira cross-links (zero raw email or path leakage).
- **Insights → Leadership Wins & Delivered Value (`#/insights`, `GET /api/insights/impact`, `POST /api/insights/impact/ai-summary`)**: translates local sessions and commits into a **Top 10 Business Impacts** executive digest (CEO/Director-ready plain English) paired with **Approx. AI Build Cost**, tokens used, cache hit rate, 5 business categories (**New Features**, **SEO, Content & Marketing**, **Performance & Reliability**, **CI/CD, DevOps & Release**, and **Security & Quality**), **1-click Copy Leadership Update** (Executive summary vs Engineering detail), and **Generate AI Summary** using your own local **Claude Code (`claude`)**, `llm` or **Ollama** CLI in tool-free print mode (other agent CLIs, Codex included, use **Copy Prompt**).
- **Tasks → Owner Review Queue (`#/tasks`)**: tracks both **Jira stories** (key extraction + cached Jira cross-link) and **ad-hoc Claude Code / `agy` sessions** (customer observations, screenshots/UI fixes, error log fixes) showing the full **cause / problem statement**, commit SHA(s), `Dev ✓ / Prod ⏳`, simple **`Open` / `Pending` / `Closed`** owner status, and 1-click *Add to My Tasks*.
- **Calmer grouped sidebar, automatic startup repo discovery & 50-repo fast path**: organizes all 16 routes into **Core Command**, a collapsible **Workspace & Tools** group, and footer-pinned **Settings** and **Help & features**. On startup, Paneboard automatically discovers and populates accessible local git repositories (up to 50 repos) from your common workspace folders and local transcripts (plus any explicit `sources.git.repos`; disable with `PANEBOARD_AUTO_REPOS=0`) and uses a fast, bounded git scan + caching path so `#/terminals`, Sessions, Insights, and Team & TPM Insights load rapidly without editing JSON.
- **Windows + macOS/Linux parity**: managed PTYs work on Windows via optional `pywinpty` ConPTY + Job Object tree kill (with pipe fallback) and on macOS/Linux via Python stdlib `pty` + `termios` + `os.killpg` with **zero extra dependencies**. Use **`paneboard wrap <cli>`** to mirror CLIs started in your own Windows Terminal or macOS/Linux Terminal live into Paneboard, or click **Resume in Terminal** (`claude --resume`) from `#/sessions`.
- **Session Outcomes Tracker (`#/sessions`)**: 100% Python stdlib, cross-platform Windows and macOS path decoding, read-only `git --no-optional-locks` correlation mapping every Claude Code and `agy` prompt to commit SHAs and branch resolution (`Done in prod`, `Done in dev`, `Not merged`, `Uncommitted`, `No commits`, `Untracked`) with local manual overrides.
- **Opt-in Pane Relay (`#/terminals`)**: off by default; hand off commits or validation findings between any two managed panes in the same repo with **Draft & Confirm** default, **idle-only delivery**, a **3-round cap**, and full classifier, audit, and kill-switch enforcement.
- **Safety-first controls**: loopback-only bind, per-start CSRF token (`X-Paneboard-Token`), dynamic SHA-256 CSP, strict/heuristic input classifier with typed-session-ID high-risk confirm, per-session exact-match allowlist, restart-persistent kill switch (`paneboard-killswitch.json`), and keyed HMAC-chained audit log.

## What you get

Hash routes, for example `#/home`. "Server" means the page needs the local server; "static" means it also works when you open `paneboard/static/index.html` straight from disk (data then lives only in that browser).

| Page | What it does | Needs |
| --- | --- | --- |
| Home | Responsive KPI chips, focus timer, task list, up next, project/team summary, and first-run Onboarding card with zero-config `discoveredRepos` | static (live cards & onboarding need server) |
| Live | Real-time canvas map of active AI sessions, repos/worktrees, and external/managed terminals across 6 interactive scenes (Orbital, Harbor, Neural Synapse, Metro, Radar, Hub & Spokes), with side-panel details, commit stream, and reply box (`#/live`) | server |
| Tasks | **Owner Review Queue** (tracks Jira stories + ad-hoc Claude/`agy` sessions with full cause/problem statements, commit SHAs, `Dev ✓ / Prod ⏳`, `Open` / `Pending` / `Closed` owner status & 1-click *Add to My Tasks*) plus manual task list | static for manual tasks; server for Owner Review Queue |
| Calendar | Month grid and day agenda; optional read-only Google or Outlook feeds via secret iCal link | static for own events; server for feeds |
| Projects | Projects with progress, a five-column task board, weekly pace and finish forecast, read-only agent session cards | static |
| Insights | **Leadership Wins & Delivered Value** (**Top 10 Business Impacts** in plain English, **Approx. AI Build Cost**, **Generate AI Summary** via local Claude Code, `llm` or Ollama, 5 business categories, tokens ROI & 1-click **Copy Leadership Update** in Executive or Engineering detail), on-demand **Repo Analyzer**, usage, token efficiency, optional token-only daily/weekly budgets, and **Pause new launches** toggle | server |
| Team | **Team & TPM Insights** for Engineering Managers & TPMs: assigned manual tasks, linked Jira issues, cross-repo commit delivery stages (`Shipped to prod` / `In dev` / `Pending`), and contributor insights (`GET /api/team/insights`) | static for manual team/tasks; server for live Team & TPM Insights |
| Settings | Pinned in sidebar footer: name, 6-shade theme picker, focus length, **Brain / Knowledge Vault** (read-only Obsidian/Markdown search), watched repos & ignore list, calendar and Jira setup, **Safety & Audit** panel (persistent kill switch & audit tail), reset | static (integrations, Brain & safety panel need server) |
| Open items | Unchecked boxes in your Obsidian vault, Claude memory notes, dirty or unpushed git worktrees | server |
| My work | Jira issues assigned to you (read-only) | server |
| Sessions | Read-only viewer for Claude Code, `agy`, Codex, Cursor, and Grok Build transcripts, **Outcomes tracker** (prompt → commits → dev/prod status), and **Resume in Terminal** | server |
| Toolbox | Suggested Claude, Gemini and `agy` add-ons: links and commands to copy, never installed for you | server |
| Favourites | GitHub profile, favourite repos and tools, **Launch groups** (multi-pane presets), and **Pinned commands** | static (launches & GitHub refresh need server) |
| MCP | Read-only list of MCP servers your tools are set up with, security/pinning flags, masked secrets, plus copyable snippets | server |
| Terminals | Experimental: drive local CLI sessions (`1 \| 2 \| 4` split panes, card Approve/Deny, Broadcast `Ctrl+B`, Opt-in Pane Relay, `paneboard wrap`, narrow-width Mobile glance bar). Off by default | server, flag required |
| Help & features | Searchable in-app guide: what each page does, keyboard shortcuts, and what Paneboard can and cannot touch (`#/help`) | static |

Without the server, pages that need it show a short "run the server" message and the rest keeps working.

## Quick start

Requires Python 3.9 or newer. No dependencies (install optional `paneboard[pty]` on Windows for ConPTY).

**a) pipx or pip, from a checkout.**

```
pipx install .
paneboard
```

`pip install .` works the same way (`pip install ".[pty]"` on Windows for ConPTY). A PyPI release is planned; nothing is published there yet.

**b) No Python installed.** Download a bundled executable or zipapp from a release and verify its SHA256 checksum. See [docs/install.md](docs/install.md).

**c) From source.**

```
python serve.py
```

Then open http://127.0.0.1:8765/. The server binds to loopback only. Options: `paneboard --port 9000`, `--config PATH`, `--data-dir PATH`, `--version`, `paneboard doctor`, `paneboard wrap <cmd>`.

## First run

Nothing personal is configured by default. A first-run **Onboarding** card on Home (`GET /api/onboarding/status`) reports detected CLIs, PTY readiness, configured repos, and zero-config **`discoveredRepos`** (basenames only from local transcripts and common workspace folders — never full filesystem paths). The Obsidian, Claude memory and git worktree sources report `not_configured` until you give them a path, and their pages say so. Claude sessions (`~/.claude/projects`) and `agy` (`~/.gemini`) are read from their standard folders when they exist; a missing folder shows an empty list.

Add sources in `paneboard.config.json`. Start from `paneboard.config.example.json`:

```json
{
  "port": 8765,
  "sources": {
    "obsidian": { "vault": "~/notes" },
    "claudeMemory": { "dir": "~/.claude/projects/<project-folder>/memory" },
    "git": { "repos": ["~/code/app", "~/code/tools"] }
  }
}
```

Paneboard looks for the file in this order: `PANEBOARD_CONFIG`, the current directory, then the platform config folder. All keys and environment variables are in [docs/config.md](docs/config.md).

Run `paneboard doctor` to print the version, which config file and data folder were found, which sources are configured, whether managed terminals and PTY support are active, and which agent CLIs are on your PATH. It prints facts only, with your home folder shown as `~`, and executes nothing.

## Terminals (experimental, off by default)

The Terminals page starts, watches, and steers local CLI sessions (shells, Claude Code, Codex, Gemini CLI, Antigravity CLI `agy`, or a command you list yourself) inside one of your configured git repos.

- Enable: set `PANEBOARD_TERMINALS=1` (or `"terminals": {"enabled": true}` in the config file) and restart. Until then the page is hidden and every `/api/terminals` write/read route returns 404 `terminals_disabled`.
- **Server-owned launch & screen**: the browser never supplies a folder, command, or environment. It picks an adapter id and opaque repo id; the server builds `argv`. Full-screen TUIs render through a bounded server-side VT100/xterm-subset screen emulator (`paneboard/vt_screen.py`) with double-pass secret redaction and a screen/stream toggle.
- **Workflows**: `1 | 2 | 4` split panes, waiting prompt snapshots with one-click **Approve once / Deny** (and `promptHash` stale-prompt guard), **Broadcast (`Ctrl+B`)** with per-target preview (shells by default, idle-only), **Resume in Terminal** (`claude --resume`), **Opt-in Pane Relay** (off by default, same-repo, Draft & Confirm, idle-only, 3-round cap), and **`paneboard wrap <cli>`** to mirror your normal terminal over authenticated loopback.
- **Safety & containment**: input is classified before write (`strict` allowlist + hard `block` for shells/generic; `heuristic` for agents; typed session-id gate for `high` severity; optional per-session exact-match allowlist). A restart-persistent kill switch (`paneboard-killswitch.json`) stops every session and blocks new launches, sends, approvals, broadcasts, and relays until reset. Every action is written to a keyed HMAC-chained audit log (`paneboard-audit.jsonl`) before reaching the process. On Windows each session runs in a Job Object; on POSIX each child runs in its own process group.
- **Honest limits**: on Windows PTY mode needs optional `pywinpty` (`pip install "paneboard[pty]"`); on macOS/Linux stdlib `pty` is used automatically with zero extra dependencies. Automated tests cover pipe mode and mock `paneboard wrap` bridge flows; Claude Code and `agy` were hand-tested once in Windows PTY mode, while physical macOS/Linux POSIX PTY runs and real Codex/Gemini tool-approval sessions are still unverified by hand. The classifier is a speed bump, not a sandbox.

Details: [docs/terminals.md](docs/terminals.md). Adapters: [docs/adapters.md](docs/adapters.md).

## MCP page

The MCP page lists the MCP servers that Claude Code, Claude Desktop, Cursor, VS Code, Gemini CLI, Codex and Windsurf are configured with. It is read-only: Paneboard never writes another tool's config file and never starts an MCP server. Environment and header values are never sent to the browser, only their key names; URLs, home folders and emails are masked. "Check command" only looks a bare command name up on PATH. Project-level files are read only for repos in `sources.git.repos`. See [docs/mcp.md](docs/mcp.md).

## Grok, Muse and other apps

Grok bots, Muse and similar phone or desktop apps appear on the Terminals page as app tiles: plain links (http or https only). Paneboard does not launch them, control them, or read any cost or usage data for them. Add your own tiles with `terminals.appTiles`. See [docs/adapters.md](docs/adapters.md).

## Privacy and security

- Loopback only. The server binds to `127.0.0.1` and refuses any other `Host` header. Writes need a per-start random token (`X-Paneboard-Token`, fetched from `GET /api/csrf`), a matching `Origin`, and `Sec-Fetch-Site` validation. HTML responses emit a dynamic SHA-256 `Content-Security-Policy` with zero inline `on*=` handlers. Static files are an allowlist of two paths.
- No telemetry, no accounts, no analytics.
- Reads are read-only: transcripts, vaults and git repos (`git --no-optional-locks`) are never modified. Transcript text shown in Sessions is redacted for common secret shapes. That is pattern matching, not a guarantee.

Where data is stored (first match wins):

| Order | Location |
| --- | --- |
| 1 | `PANEBOARD_DATA_DIR` or `--data-dir` |
| 2 | `dataDir` in the config file |
| 3 | The checkout folder, when started with `python serve.py` or when it already holds local Paneboard data files |
| 4 | Windows `%LOCALAPPDATA%\paneboard`, macOS `~/Library/Application Support/paneboard`, Linux `$XDG_DATA_HOME/paneboard` or `~/.local/share/paneboard` |

Files there: your local Paneboard state file (tasks and settings, plus `.bak1` to `.bak3`), `calendars.local.json`, `jira.local.json`, `toolbox.cache.local.json`, the local server log, plus `paneboard-audit.jsonl` and `paneboard-killswitch.json` when terminals are used.

Secrets (calendar iCal links, Jira token): on Windows they are encrypted with DPAPI for the current user. On macOS and Linux they are stored as plain text in a file with mode 0600. Anything running as your user can read them, so treat your account as the boundary. The Settings page states which method is active.

What leaves your machine:

- A Google Fonts stylesheet request (Manrope and JetBrains Mono). It falls back to system fonts if blocked.
- Optional: the Favourites and Toolbox "refresh" buttons call the GitHub API when you press them (and on-demand Repo Analyzer can query GitHub via local `gh` CLI when installed).
- Optional: calendar feeds (Google or Outlook hosts only) and Jira (`<site>.atlassian.net` only), once you configure them.

Nothing else is sent anywhere. Full detail: [docs/security.md](docs/security.md) and [SECURITY.md](SECURITY.md).

## Status and limits

- v0.1 preview on `oss-prep`. All P1–P6 features are implemented and covered by the local unittest suite on Windows; real-hardware hand-testing on macOS/Linux and Python 3.9 is not yet done.
- Remaining before public v0.1 release: physical macOS/Linux POSIX PTY & `paneboard wrap` hand-tests, real Codex & Gemini CLI hand-runs and captured tool-approval fixtures, external security audit, signed releases with SHA256 checksums, a PyPI package, and syncing `oss-prep` to `public-main`. See [docs/roadmap.md](docs/roadmap.md) and [docs/storyboard/index.html](docs/storyboard/index.html).
- Token and usage numbers are estimates from local logs. Optional budgets are token-only, while Insights also computes an approximate API-equivalent AI build cost from local token counts; Paneboard does not know your plan limits.
- Common questions: [docs/faq.md](docs/faq.md).

## Contributing and tests

```
python -I -m unittest discover -s tests
node tests/usage_helpers_node_test.js
```

See [tests/README_TESTING.md](tests/README_TESTING.md) and [CONTRIBUTING.md](CONTRIBUTING.md). Report security problems privately, as described in [SECURITY.md](SECURITY.md).

## Licence

MIT. See [LICENSE](LICENSE).
