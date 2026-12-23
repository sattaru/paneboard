# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

- **Primary users:** Software developers running multiple local AI coding sessions (Claude Code, Antigravity/`agy`, Codex, Gemini CLI) across several local git repositories on Windows, macOS, and Linux who need one calm surface to see what is running, what needs input, which prompts landed in `dev` or `prod`, and what worktrees or tasks remain open.
- **Secondary users:** Engineering managers and technical program managers (TPMs) reviewing cross-repo delivery stages, Jira-to-commit linkage, team task assignments, and executive-ready progress summaries without sending source code or transcripts to a cloud service.

## Product Purpose

Paneboard is an open-source, local-first command center and dashboard for local AI-assisted software engineering. It unifies live agent activity, transcript and commit-outcome tracking, owner review queues, repository and leadership insights, worktree/note triage, MCP configuration inspection, calendar/project planning, and optional safety-gated managed terminals into one loopback-served workspace.

Success means a developer or lead can open `http://127.0.0.1:8765/` and within seconds:
- Spot any AI coding session or terminal waiting for approval or an answer and respond without hunting through windows.
- Verify whether recent AI sessions produced commits and whether those commits reached `dev` or `prod`.
- Review open work across git worktrees, Jira, Obsidian TODOs, Claude memory notes, and manual tasks in one place.
- Produce plain-English leadership updates or on-demand repository analyses from local history without leaving the machine.

## Positioning

- **Zero-build, stdlib-only local architecture:** Runs as a small Python 3.9+ server using only the Python standard library (with optional `pywinpty` on Windows for ConPTY) and a single-file HTML/CSS/JS frontend (`paneboard/static/index.html`). No bundler, no database daemon, no cloud account, and no telemetry.
- **Read-only by default, safety-gated for execution:** Local git repositories, transcripts, Obsidian vaults, Claude memory folders, and MCP configs are inspected read-only (`git --no-optional-locks`). Managed terminals are off by default (`PANEBOARD_TERMINALS=1`) and protected by server-owned launch arguments, input classification, typed session-ID confirmation for high-risk commands, a restart-persistent kill switch, and a keyed HMAC-chained audit log.
- **Zero-config startup discovery:** Automatically discovers accessible local git repositories (up to 50 repos from common workspace folders and local transcripts, disableable via `PANEBOARD_AUTO_REPOS=0`) so core views populate immediately, while optional personal sources (Obsidian, Claude memory, Jira, iCal feeds) stay off until configured.

## Operating Context

- **Runtime:** Self-hosted loopback HTTP server (`http://127.0.0.1:8765/`, configurable via `--port` or `paneboard.config.json`). Static offline mode also works by opening `paneboard/static/index.html` directly from disk for browser-stored tasks, projects, calendar events, team records, and settings; server-backed routes display a clear prompt to start the local server.
- **Local tools & sources observed:**
  - AI coding transcripts: Claude Code (`~/.claude/projects`), Antigravity (`~/.gemini`), Codex (`~/.codex`), and Cursor (`~/.cursor`).
  - Git repositories: auto-discovered local checkouts and explicit `sources.git.repos` entries.
  - Optional personal integrations: Obsidian vault (`sources.obsidian.vault`), read-only **Brain / Knowledge Vault** (Obsidian or Markdown RAG folder configured in `#/settings` via `paneboard-brain.local.json`), Claude memory folder (`sources.claudeMemory.dir`), read-only Google/Outlook secret iCal feeds, and read-only Jira Cloud (`<site>.atlassian.net`).
  - MCP client configs (read-only inventory): Claude Code, Claude Desktop, Cursor, VS Code, Gemini CLI, Codex, and Windsurf.
  - Optional managed/wrapped CLIs: default shells (`pwsh`, `bash`, `zsh`, `cmd`), Claude Code, Codex, Gemini CLI, `agy`, plus `paneboard wrap <cli>` to mirror native terminal sessions live and view-only external terminal detection across 13 agent CLIs (`paneboard/providers.py`).

## Core Views

Paneboard organizes 16 hash routes (15 visible by default, plus opt-in Terminals) into **Core Command** (always visible), a collapsible **Workspace & Tools** group (persisted in `localStorage`), and footer-pinned **Settings** & **Help & features**:

### Core Command
- **Home (`#/home`):** Responsive KPI strip (optional token budget chip, Done today, Focus time, Overdue), Today activity rings, Up next meeting card, Focus timer (`15` / `25` / `50` min presets), My tasks, This week bar chart, Projects progress, Team right now, summary cards for My work, Open items, and Sessions, plus a dismissible first-run Onboarding card showing detected CLIs, PTY readiness, and zero-config `discoveredRepos` basenames.
- **Live (`#/live`):** Real-time 2D universe canvas mapping active and recent Claude Code and Antigravity (`agy`) sessions and connected terminals as nodes orbiting color-coded repository planets with orbital progress halos. Tracks live `calls / min`, `tokens / min`, `files touched`, and active `tool` telemetry across both Claude Code and `agy` sessions. Includes clickable status filter metrics (`Working`, `Needs you`, `Unfinished`, `Dormant`, `Terminals`, `Muted`), **Project Buckets & Constellations** (when active projects have linked repos, a bucket filter bar and tinted spatial constellations group planets by project alongside `Unassigned`, with 1-click project assignment from planet details), zoom/pan controls, a synchronized detail/attention sidebar with extracted questions and inline browser replies (for Claude Code sessions and managed terminals), and planet/session mute-archive controls.
- **Terminals (`#/terminals`):** Opt-in, experimental local CLI runner (hidden unless `PANEBOARD_TERMINALS=1` or `terminals.enabled: true`). Supports `1 | 2 | 4` split panes, server-side VT100/xterm screen emulation with stream toggle, waiting-prompt cards with **Approve once / Deny** (`promptHash` stale-prompt guard), **Broadcast (`Ctrl+B`)** (shells checked by default, idle-only), **Opt-in Pane Relay** (same-repo, Draft & Confirm, idle-only, 3-round cap), `paneboard wrap <cli>` mirroring, view-only external terminal detection, kill switch, HMAC audit log viewer, and plain-link app tiles (e.g., Grok, Muse).
- **Sessions (`#/sessions`):** Two sub-tabs:
  - *Transcripts:* Read-only viewer for Claude Code and `agy` (`agy-cli`, `agy-ide`, `antigravity`) conversations with pattern-based secret redaction and one-click **Resume in Terminal** (`claude --resume <uuid>`) for Claude sessions (never invents resume flags for `agy`).
  - *Outcomes tracker:* Correlates prompts to commit SHAs and git branch resolution (`Done in prod`, `Done in dev`, `Not merged`, `Uncommitted`, `No commits`, `Untracked`) with local manual overrides (`In review`, `Parked`, `Dropped`) stored in local Paneboard state.
- **Tasks (`#/tasks`):** Combines the **Owner Review Queue** (tracking Jira stories and ad-hoc Claude/`agy` sessions with full problem statements, commit SHAs, `Dev ✓ / Prod ⏳` trails, `Open` / `Pending` / `Closed` status overrides, and 1-click *Add to My Tasks* deduplication) with a local manual task list (quick-add, `all`/`today`/`overdue`/`done` filters, project/assignee filters, and task edit modal).
- **Insights (`#/insights`):**
  - *Repo Insights:* On-demand read-only analyzer for any local repo path, parent folder, or GitHub URL / `owner/repo` (check-ins, contributors, value categories, hotspot files, weekly cadence, PRs, and CI checks).
  - *Leadership Wins & Delivered Value:* Top 10 Business Impacts in plain English, approximate API-equivalent AI build cost, token totals and cache hit rate, 5 business categories (*New Features*, *SEO, Content & Marketing*, *Performance & Reliability*, *CI/CD, DevOps & Release*, *Security & Quality*), 1-click *Copy Leadership Update* (Executive vs. Engineering detail), and optional local read-only *Generate AI Summary* via `claude` or `agy`.
  - *Activity, Budgets & Efficiency:* Weekly focus hours and tasks-by-project charts, optional config-driven token budgets with *Pause new launches* toggle, weekly/monthly local usage gauges, Claude & `agy` session breakdowns, Claude-vs-`agy` by-repo comparison, and token efficiency estimates.

### Workspace & Tools
- **My work (`#/mywork`):** Read-only list of Jira issues assigned to the user with search and status pills.
- **Open items & Worktrees (`#/open-items`):** Tabbed triage across Obsidian unchecked boxes, Claude memory open notes, and git **Worktrees** (`dirty`, `unpushed`, `clean-pushed`, `missing`/`unknown`) with one-click *Add to my tasks*.
- **Favourites (`#/favorites`):** Local GitHub profile, favourite repos and tools, multi-pane **Launch groups**, and **Pinned commands**.
- **MCP (`#/mcp`):** Read-only inventory of MCP servers across configured AI clients, masked env/header keys, safe bare-command PATH lookup (`Check command`), and copyable client/OS config snippets.
- **Projects (`#/projects`):** Active and archived project cards with status badges, completion progress bars, due dates, sidebar pinning, undoable delete, and **Project → Repo associations** (`S.projects[i].repos`) rendered as color-coded repo pills with a discovered-repo picker (prioritizing live repos) plus custom repo name/path entry to drive `#/live` project buckets. Opening a project switches to tabbed **Overview**, **Board**, and **Activity** views: Overview shows a status breakdown bar, overdue count, a 4-week **Finished per week** pace chart, and a **completion forecast** compared against the project due date; **Board** provides a **5-column Kanban board** (`Backlog`, `To do`, `Doing`, `Review`, `Done`) with drag-and-drop, keyboard pickup/move, quick-add to `To do`, and toggleable read-only live agent session cards (`Working` in `Doing`, `Needs you` in `Review`).
- **Calendar (`#/calendar`):** Month grid and day agenda combining local focus/meeting/task events with optional read-only Google or Outlook iCal feeds.
- **Toolbox (`#/toolbox`):** Curated, copy-only catalog of Claude, Gemini/`agy`, and Obsidian add-ons with risk badges (`safe`, `moderate`, `invasive`), folder-name install detection, and custom `https://` links.
- **Team (`#/team`):** **Team & TPM Insights** merging manual team member profiles and assigned tasks with read-only local git contributor logs and cached Jira cross-links (delivery stages, category breakdown, recent commit wins, and 1-click `+ Assign task`).

### Footer-Pinned
- **Settings (`#/settings`):** Profile name, 6-mode theme & shade picker (`Auto`, `Day`, `Night`, `Dusk`, `Midnight`, `Sand`), focus length & daily goal, **Brain / Knowledge Vault (Obsidian / RAG)** read-only local index (`/api/brain` and `/api/brain/search` for vault path setup, `.obsidian` auto-detection, note/folder/size stats, clickable top `#tags`, recent notes, and secret-redacted quick search), **Safety & Audit** panel (persistent kill switch status and audit log tail), Calendar and Jira integration privacy/storage status, and sample data reset.
- **Help & features (`#/help`):** Searchable in-app guide covering every route (with `Works offline`, `Needs the server`, and `Partly needs the server` badges and direct open links), keyboard and mouse shortcuts, and a plain-language summary of what Paneboard can and cannot touch (no telemetry, read-only observation, local-only writes, and terminal safety boundaries).

## Capabilities and Constraints

### Privacy, Local-First & Security Invariants
- **Loopback-only binding:** Binds strictly to `127.0.0.1` (or `localhost`); rejects non-loopback `Host` headers, cross-origin `Origin` headers, and cross-site `Sec-Fetch-Site` requests (`403`).
- **CSRF & CSP hardening:** Every write endpoint (`POST`, `PUT`, `DELETE`, `PATCH`) requires a per-start random CSRF token (`X-Paneboard-Token`; legacy `X-Dock-Token` accepted for compatibility) fetched from `GET /api/csrf`. HTML responses emit a dynamic SHA-256 `Content-Security-Policy` computed from the served bytes, with zero inline `on*=` event handlers.
- **Strict static allowlist:** Only `/` and `/index.html` are served statically; every other path returns `404`.
- **Read-only by default:** Git commands always pass `--no-optional-locks`. Transcripts, Obsidian vaults, Brain / Knowledge Vault folders (bounded 2,500-file scan skipping `.git`, `node_modules`, `.obsidian`, `.trash`, `.venv`, `__pycache__`, with symlink traversal containment and secret redaction on titles/snippets), Claude memory files, and MCP configs are never modified. Managed terminals stay disabled until explicitly enabled via environment variable or config file.
- **Server-owned terminal execution:** The browser never supplies a filesystem path, raw command string, or environment to launch a terminal; it sends an adapter ID and opaque repo ID (`r<10-hex>`) and the server constructs `argv`. High-risk inputs require typing the exact session ID; blocked inputs have no override path.
- **Data minimization & secret protection:** No raw email addresses or full filesystem paths are exposed in onboarding or team APIs (`discoveredRepos` returns basenames only; `paneboard doctor` masks home directories as `~`). MCP env/header values are never sent to the browser. Brain vault config is stored locally in gitignored `paneboard-brain.local.json` (`0600` permissions, never logging vault contents). Saved iCal links and Jira tokens use Windows DPAPI encryption on Windows and mode `0600` local files on macOS/Linux.
- **Explicit outbound network boundary:** Zero telemetry, accounts, or analytics. The only outbound requests are (1) Google Fonts stylesheet for `Manrope` and `JetBrains Mono` (falls back cleanly to system fonts if blocked/offline), (2) user-initiated GitHub API calls from Favourites, Toolbox refresh, or Repo Insights, and (3) user-configured read-only Google/Outlook iCal feeds and Jira Cloud (`*.atlassian.net`).

### Honest Limits
- Token counts, usage gauges, and approximate API-equivalent AI build costs are local estimates derived from session logs; Paneboard does not know provider-enforced plan quotas.
- Transcript and terminal redaction uses pattern matching, not a formal DLP guarantee.
- The terminal input classifier is a safety speed bump, not an OS sandbox.

## Brand Commitments

- **Name:** Paneboard (legacy internal compatibility tokens like `dock.v1`, `X-Dock-Token`, and `window.Dock` remain internal-only; zero user-facing `Dock` branding appears in visible UI copy or markup).
- **Voice:** Direct, calm, factual, and transparent about what is read-only, what is estimated, and what requires user consent.

## Product Principles

1. **Operate-mode precision over spectacle:** Every screen serves an active engineering or delivery task. Earned familiarity, scannable hierarchy, and consistent affordances outrank novelty.
2. **Read-only by default, explicit consent for action:** Observing local tools must never mutate files, configs, or repositories. Any state change or CLI execution is opt-in, clearly previewed, and auditable.
3. **Truthful telemetry and honest boundaries:** Never fabricate precision or hide caveats—distinguish local estimates from provider limits, surface stale/offline/unconfigured states clearly, and state security boundaries plainly.
4. **Calm density and graceful degradation:** Long lists stay responsive through lazy loading, bounded scans, and CSS containment; missing sources, older servers, or offline static launches degrade cleanly with actionable next steps.
5. **Local ownership:** All user state lives in plain local files under the user's control (with rolling `.bak1`–`.bak3` backups and cross-tab revision checks so a stale tab never overwrites newer edits).

## Non-Goals

- **Not a cloud SaaS or multi-user hosted server:** Paneboard is strictly single-user and loopback-bound; exposing it to a LAN or public internet is explicitly unsupported.
- **Not a security sandbox:** Managed terminals execute with the local user's account permissions; the classifier and kill switch reduce accidental damage but do not replace OS isolation.
- **Not a package manager or config writer:** Toolbox and MCP surfaces provide copyable commands and snippets only—Paneboard never installs add-ons, edits external tool configs, or starts MCP servers.
- **Not a provider billing/quota source of truth:** Paneboard cannot query private Anthropic, Google, or OpenAI account limits.
- **Not a launcher/controller for proprietary desktop or mobile apps:** Third-party tools such as Grok or Muse are represented strictly as plain `http`/`https` app tiles.
- **Not a build-step frontend framework:** Adding a mandatory Node/bundler build pipeline would break the zero-build, single-file distribution invariant.

## Accessibility & Inclusion

- **Contrast standard:** WCAG 2.1 AA (`>= 4.5:1`) verified programmatically across all 5 concrete themes (`dark`, `dusk`, `midnight`, `light`, `sand`) for every foreground/semantic token against `--bg` and `--bg2`, and for `--accent-ink` against `--accent`.
- **Never color alone:** Every status chip, resolution pill, risk badge, and terminal indicator pairs color with explicit text labels and/or distinct geometric symbols (`▶`, `◇`, `◆`, `■`, `▲`, `✓`, `●`, `○`, `◎`).
- **Keyboard & assistive tech:** Visible `2px solid var(--accent)` `:focus-visible` outlines, skip-to-content link, semantic landmarks (`aside`, `header`, `main`, `nav`), ARIA live regions (`role="status"`, `role="alert"`), `role="meter"` gauges, accessible `Show as table` alternatives for charts, and focus-trapped `role="alertdialog"` confirmation modals with Cancel focused by default.
- **Motion sensitivity:** Global `@media (prefers-reduced-motion: reduce)` disables all transitions and animations, and the Live canvas freezes orbital/particle animation when reduced motion is active.
