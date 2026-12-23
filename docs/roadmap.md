# Roadmap

Paneboard is a v0.1 preview. This list is honest about what has shipped and what is not done. It is a set of intentions, not promises or dates, and order is not fixed.

## Done in v0.1

- Local server, loopback only (`127.0.0.1` / `localhost`), per-start write token (`GET /api/csrf` with `X-Paneboard-Token`), dynamic SHA-256 `Content-Security-Policy` (zero inline `on*=` handlers), `X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`, `Sec-Fetch-Site` guards, no telemetry.
- **Automatic startup repo discovery & 50-repo fast path**: on startup, Paneboard automatically discovers accessible local git repositories (up to 50 repos) in common workspace folders and transcripts (merged with any explicit `sources.git.repos`; disable with `PANEBOARD_AUTO_REPOS=0`), paired with a fast bounded git inspection & cache path so Sessions Outcomes, Insights, and Team & TPM Insights stay responsive across large multi-repo workspaces without editing JSON.
- Productivity & workspace views organized in a **calmer grouped sidebar** (**Core Command**: Home, Live, Terminals [opt-in], Sessions, Tasks, Insights; collapsible **Workspace & Tools** group: My work, Open items, Favourites, MCP, Projects, Calendar, Toolbox, Team; footer-pinned **Settings** and **Help & features** — all 16 routes): Home (responsive KPI grid + First-run **Onboarding** card via `GET /api/onboarding/status` with zero-config `discoveredRepos` basenames-only local repo discovery), **Live** (`#/live`, real-time 2D orbital universe canvas with project buckets & constellations, live telemetry, inline replies, and planet/session mute controls), Tasks, Calendar (own events plus read-only iCal feeds), **Projects** (`#/projects`, 5-column Kanban board, weekly pace chart & completion forecast, read-only agent cards, and project-to-repo links), Team & TPM Insights, Open items (Obsidian, Claude memory, git worktrees), Jira issues (read-only), Settings (with **Brain / Knowledge Vault**, **Safety & Audit** panel, and 6-shade theme picker), and **Help & features** (`#/help`, searchable in-app guide for all routes, keyboard/mouse shortcuts, and local-first boundaries).
- **Brain / Knowledge Vault (`#/settings`, `paneboard/brain_rag.py`)**: read-only Obsidian vault or Markdown RAG folder index (`GET/PUT/DELETE /api/brain`, `GET /api/brain/search`) with bounded scans, symlink traversal containment, `#tag` filters, recent notes, and secret-redacted quick search stored in gitignored `paneboard-brain.local.json`.
- **Repo Insights (`#/insights`, `paneboard/repo_insights.py`)**: on-demand read-only repository analyzer for any local repo path, parent folder, or GitHub URL / `owner/repo` (check-ins, contributors, value categories, hotspot files, weekly cadence, PRs, and CI checks).
- **Multi-provider sources (`sources.codex`, `sources.cursor`, `paneboard/providers.py`)**: read-only session discovery across Claude Code (`~/.claude/projects`), Antigravity (`~/.gemini`), Codex (`~/.codex` sessions and `state_5.sqlite`), and Cursor (`~/.cursor`), alongside external terminal auto-discovery for 13 agent CLIs.
- **Team & TPM Insights (`#/team`, `GET /api/team/insights`)**: built for **Engineering Managers and TPMs** (`paneboard/team_insights.py`), combining manual team records and assigned tasks with read-only git logs and cached Jira issues (zero live Jira calls, zero raw email or path leakage) to show per-member Jira-to-commit linkage, cross-repo delivery stage (`Shipped to prod` / `In dev` / `Pending`), category breakdown, and recent commit wins in one view.
- **Tasks → Owner Review Queue (`#/tasks`)**: powered by enriched `GET /api/sessions/outcomes`, tracking both **Jira stories** (key extraction + cached Jira cross-link with zero live network calls) and **ad-hoc Claude Code / `agy` sessions** (customer observations, screenshots/UI fixes, error log fixes) with full cause/problem statements, commit SHAs, `Dev ✓ / Prod ⏳` delivery trail, simple **`Open` / `Pending` / `Closed`** owner status (with local manual overrides), and 1-click **Add to My Tasks**.
- Favourites with **Launch groups** (multi-pane presets) and **Pinned commands** (risky commands still confirm on every run).
- **Insights → Leadership Wins & Delivered Value** (`paneboard/impact_summary.py`, `GET /api/insights/impact`, `POST /api/insights/impact/ai-summary`, top of `#/insights`): 100% Python stdlib, read-only summary highlighting **Top 10 Business Impacts** (CEO/Director-ready plain English), **Approx. AI Build Cost** (blended API-equivalent estimate), **Generate AI Summary** using your own local **Claude Code (`claude`)**, `llm` or a local **Ollama** model, in tool-free mode; other agent CLIs (Codex included: its read-only sandbox still runs shell commands) are not used for summaries because their tools cannot be switched off, and deliverables + direct repo commits grouped into 5 plain-English business categories (**New Features**, **SEO, Content & Marketing**, **Performance & Reliability**, **CI/CD, DevOps & Release**, and **Security & Quality**), paired with tokens used and cache hit rate + 1-click **Copy Leadership Update** (Executive summary vs Engineering detail). Followed by Claude Code and `agy` usage, token efficiency, optional daily/weekly token budgets (`paneboard/budget.py`, 80% warn / 100% over levels on Insights and Home; token-only budgets), and an interactive **Pause new launches** toggle (`POST /api/terminals/budget-pause`, HTTP 409 `budget_paused` with explicit override; running sessions continue untouched).
- **Session Outcomes Tracker** (`paneboard/session_outcomes.py`, `GET /api/sessions/outcomes`, `#/sessions` Outcomes tracker sub-tab): 100% Python stdlib, cross-platform Windows and macOS/Linux path decoding (handles Windows `C--...` and macOS `-Users-...` Claude project folder encodings plus Antigravity workspaces); maps every session to redacted problem statement, commit IDs (transcript SHA extraction + read-only git time-window correlation), and resolution status (`Done in prod`, `Done in dev`, `Not merged`, `Uncommitted`, `No commits`, `Untracked`) using read-only `git --no-optional-locks`, configurable `outcomes` dev/prod branch rules, local manual override tags, and **Resume in Terminal** (`claude --resume <session-id>`).
- Read-only MCP inventory and copyable client snippets (`#/mcp`), Toolbox suggestions (`#/toolbox`).
- Experimental managed terminals (`#/terminals`, off by default):
  - **Windows + macOS/Linux PTY parity**: pipe mode (covered by automated tests), optional Windows ConPTY via `pywinpty` (`pip install "paneboard[pty]"`, hand-verified with Claude Code and `agy`, including Job Object tree kill), and macOS/Linux Python stdlib `pty` + `termios` + `os.killpg` backend with zero extra dependencies.
  - **Cross-platform `paneboard wrap <cli>` thin PTY bridge & `paneboard shell-hook`** (`paneboard/wrap.py`, `paneboard/cli.py`, `paneboard-bridge.json`): run `claude`, `agy`, `codex`, `gemini`, or shells in Windows Terminal or macOS/Linux Terminal while mirroring live into local Paneboard over authenticated loopback (falls back transparently offline; never sends raw paths). Includes the `PANEBOARD_WRAPPED=1` safe recursion guard and read-only `paneboard shell-hook` snippets for PowerShell `$PROFILE`, `zsh`, and `bash`.
  - **External terminal auto-discovery** (`paneboard/providers.py`, `paneboard/external_terminals.py`, `GET /api/terminals/external`, `#/terminals`): automatically detects externally opened shells (`pwsh`, `powershell`, `cmd`, `zsh`, `bash`, `fish`) and 13 agent CLIs (`claude`, `codex`, `gemini`, `agy`, `copilot`, `opencode`, `kiro-cli`, `qwen`, `droid`, `amp`, `grok`, `cursor-agent`, `kimi`) using stdlib-only Win32 `ctypes` (zero subprocesses) on Windows and read-only POSIX `ps` (`comm=` only, never command-line args) on macOS/Linux; redacts and home-masks window titles, excludes Paneboard's own tree and active managed/wrapped sessions, and renders view-only cards (PID, uptime, title) plus copyable `paneboard shell-hook` snippets in `#/terminals`.
  - Built-in adapters (`claude`, `codex`, `gemini`, `agy`, shells, plus config `generic:*`) and open-only app tiles (Grok, Muse).
  - Server-side VT100/xterm-subset screen emulator (`paneboard/vt_screen.py`) with work budget, double-pass secret redaction, PTY-only query replies, and a screen/stream view toggle.
  - **`1 | 2 | 4` split pane layouts**, responsive **Mobile glance bar** (<=640px), agent cards sorted with `waiting` first, whole-screen waiting detection, waiting prompt snapshot, nav count badge, tab title `(n)` count, opt-in desktop approval alerts, and **one-click card Approve once / Deny** with server-side `promptHash` stale-prompt guard (`409 stale_prompt`).
  - **Broadcast mode (`Ctrl+B`)** with shells selected by default, per-target risk/status preview, idle-only delivery, and shared `broadcast_id` audit rows.
  - **Opt-in Pane Relay / Cross-Agent Handoff** (off by default, same-repo only, Draft & Confirm default, idle-only delivery, 3-round/10-minute cap, full classifier + audit + kill-switch enforcement).
  - Input classifier (`strict` allowlist mode for shells/generic with server-side hard `block`, `heuristic` mode for agents), confirm dialog (typed session-id gate for `high` severity), **per-session exact-match allowlist** (unchecked by default, capped at 50 entries, cleared on exit), **restart-persistent kill switch** (`paneboard-killswitch.json` with fail-closed reset), and keyed HMAC-chained audit log (`paneboard-audit.jsonl`).
- Standalone zero-backend GitHub Pages static demo (`docs/demo/index.html`) + automated test guard (`tests/test_demo_static.py`), Python package (`paneboard`, `paneboard doctor`, `paneboard wrap`, `paneboard shell-hook`), zipapp, Windows PyInstaller bundle, and release scripts.

## Not done

### Hardware & live CLI hand-verification

- Physical **macOS (MacBook) and Linux** POSIX PTY and `paneboard wrap` hand-verification end to end, plus real-world Python 3.9 runs. Automated unit tests cover the POSIX logic and mock bridge flows, and Windows ConPTY via `pywinpty` was hand-tested with Claude Code and `agy`, but real macOS and Linux hardware sessions have not yet been hand-verified.
- Real **Codex** and **Gemini CLI** hand-runs and captured tool-approval fixtures (including real `agy` tool-approval wording). Today argv construction and generic waiting regexes are covered by tests, while live tool-approval wording on those CLIs remains unverified.

### Terminals & adapters (post-v0.1)

- Optional `tmux` attach (macOS/Linux bonus): view and send to an existing `tmux` session instead of starting a new process.
- A plug-in style adapter loader contract (detect, status, tail, send, usage). See [adapters.md](adapters.md).

### Usage and cost

- Per-session live token usage from managed terminals (today Insights and token budgets read local Claude Code and `agy` transcripts only).
- Exact vendor billing / plan-limit syncing (budgets stay token-only in v0.1, while Insights provides an approximate API-equivalent AI build cost estimate from local token counts).

### Access

- Remote read-only view over Tailscale or a similar private network. This would change the threat model (today: loopback only) and needs its own design and security review first. It is not planned for any release before that review.

### Distribution and release hygiene

- Signed public releases and published SHA256 checksums for the bundled download ([install.md](install.md)) — GitHub Actions workflows (`.github/workflows/test.yml`, `release.yml`, `nightly-slow.yml`) already build, smoke-test, and prepare unsigned draft releases.
- A PyPI package. Nothing is published to PyPI yet; install from a checkout.
- Package-manager entries (winget, Homebrew) if there is demand.

### Security & platform quality

- An external security audit of the server, terminals, and wrap bridge.
- Encrypted secret storage on macOS and Linux via Keychain / Secret Service (today: Windows uses DPAPI; macOS and Linux use plain text, mode 0600).
- Hot config reload without restart.

## Not planned

- Listening on a network address by default.
- Writing to other tools' config files from the MCP page.
- Controlling Grok, Muse or other phone and desktop apps. They stay as links.
