# Configuration reference

Paneboard needs no configuration to start. Everything personal is off until you set it. Code: `paneboard/config.py`. A full example is `paneboard.config.example.json`.

## Where the config file is found

The first file that exists wins:

1. `PANEBOARD_CONFIG`, or `--config PATH`. When set, no other location is tried.
2. `./paneboard.config.json` in the folder you start Paneboard from.
3. The platform config folder (`paneboard.config.json`):
   Windows `%APPDATA%\paneboard`, macOS `~/Library/Application Support/paneboard`, Linux `$XDG_CONFIG_HOME/paneboard` or `~/.config/paneboard`.

The file is plain JSON (a UTF-8 BOM is accepted). Do not put secrets in it. If it cannot be read or parsed, Paneboard starts with defaults and `paneboard doctor` prints `config problem: ...`. `paneboard.config.json` is git-ignored in a checkout.

## Keys

All optional. `~` is expanded. Wrong types are ignored.

| Key | Meaning | Default |
| --- | --- | --- |
| `host` | Bind address. Only `127.0.0.1` or `localhost` are accepted (not `::1`: the server cannot bind IPv6); anything else is ignored and `paneboard doctor` reports `host must be 127.0.0.1 or localhost`. | `127.0.0.1` |
| `port` | Port, 1-65535. | `8765` |
| `dataDir` | Folder for data files, log, caches and the terminals audit log. Created if missing. | see below |
| `sources.obsidian.vault` | Vault folder scanned for open checkboxes (`*TODO*.md`, `*Status Board*.md`, `PROJECT.md`). Also used for the Toolbox's installed vault plugins. | not configured |
| `sources.claudeMemory.dir` | Claude Code memory folder (contains `MEMORY.md`). | not configured |
| `sources.git.repos` | List of git repo folders. Used for worktrees, MCP project files, repo names in Insights, Team & TPM Insights, Session Outcomes git correlation, and as the only places a terminal may start. On startup, Paneboard also auto-discovers accessible local git repositories in common workspace folders and transcripts unless `PANEBOARD_AUTO_REPOS=0`. | `[]` (plus auto-discovered local repos) |
| `sources.claudeSessions.root` | Folder with Claude Code transcripts (`<root>/*/*.jsonl`). | `~/.claude/projects` |
| `sources.agy.root` | Antigravity data folder. | `~/.gemini` |
| `sources.codex.root` | Codex data folder (sessions & read-only `state_5.sqlite`). | `~/.codex` |
| `sources.cursor.root` | Cursor data folder. | `~/.cursor` |
| `audit.anchorPath` | Optional external file path that mirrors the audit chain head (`count`, `last` hash) for tamper verification. Must be a safe local path. | not configured |
| `budgets` | Optional local token budgets (`dailyTokens`, `weeklyTokens`, `pauseOnCap`). | not configured |
| `outcomes` | Optional Session Outcomes Tracker branch mapping (below). | default dev/prod lists |
| `terminals` | Managed terminals settings (below). | off |
| `liveReply` | `true` turns on the reply box on the Live and Sessions pages (`POST /api/live/reply`, which resumes a Claude Code, Codex or Grok Build session with your text). Off by default (opt-in); independent of `terminals.enabled`. Restart needed. | `false`  If `claude` or `codex` is not on the server's PATH (a server started from a menu or a service has a shorter PATH than your terminal), Paneboard also looks in the usual install folders: `%APPDATA%\npm` and the `NVM_SYMLINK` folder on Windows, `~/.local/bin`, `~/.claude/local`, `~/.npm-global/bin` and the Homebrew and nvm folders elsewhere.|

A source marked "not configured" returns `{"configured": false, "status": "not_configured", ...}` from `GET /api/items`, and its tab says so. A missing sessions or agy folder gives empty lists, not an error.

### `budgets`
- Optional: `{"budgets": {"dailyTokens": 2000000, "weeklyTokens": 10000000}}`. Each value is a whole number from 1 to 1,000,000,000,000. Either key may be left out. Leave `budgets` out and the feature is off: `GET /api/budget` returns `{"configured": false}`.
- Strict: a wrong type, a value out of range or an unknown key turns the whole feature off and `paneboard doctor` prints a `config problem`.
- `GET /api/budget` compares tokens used today (local calendar day) and this week (Monday to Sunday) with each limit. Per budget it returns `limit`, `used`, `pct` and `level`: `ok` below 80%, `warn` from 80%, `over` from 100%. Tokens are input + output + cache creation, as in the usage summary. There are no prices or dollar amounts. It reads the same local logs as the usage summary, is read-only, and sends nothing off the machine. It is your local activity, not your plan's enforced limit.
- The Insights page shows these as a "Token budget" card with one progress bar per budget (text such as "82% of daily budget", not colour alone). When any budget is at `warn` or `over`, Home also shows a small chip. With no `budgets` set, the card tells you how to add them. The page only reads; edit the config file to change the limits. The card pauses while the browser tab is hidden and hides itself if `/api/budget` cannot be read.

### `outcomes`

Optional branch rules for the read-only **Session Outcomes Tracker** (`GET /api/sessions/outcomes`, shown in the `#/sessions` **Outcomes tracker** sub-tab). Works cross-platform on Windows and macOS/Linux (matching both Windows `C--...` and macOS/Linux `-Users-...` Claude Code project folder encodings and Antigravity workspace paths against `sources.git.repos`).

```json
{
  "outcomes": {
    "devBranches": ["develop", "origin/develop", "dev", "origin/dev"],
    "prodBranches": ["main", "origin/main", "master", "origin/master"],
    "repoBranches": {
      "my-repo": { "dev": "develop", "prod": "main" }
    }
  }
}
```

| Key | Meaning | Default |
| --- | --- | --- |
| `devBranches` | Ordered list of branch or ref names checked to classify commits as `Done in dev` (`in_dev`). | `["develop", "origin/develop", "dev", "origin/dev"]` |
| `prodBranches` | Ordered list of branch or ref names checked to classify commits as `Done in prod` (`in_prod`). | `["main", "origin/main", "master", "origin/master"]` |
| `repoBranches` | Map from repo folder basename (for example `"my-repo"`) to `{"dev": "<ref>", "prod": "<ref>"}`, overriding the global lists for that repo. | `{}` |

- Branch/ref names are validated strictly (safe git ref characters only, no leading `-`, length-capped). Malformed entries fall back safely and `paneboard doctor` reports a `config problem`.
- Read-only: `GET /api/sessions/outcomes` runs only read-only `git --no-optional-locks` commands (never fetches, pushes, or modifies repositories).
- Optional manual override tags set in the UI (`Auto (git)`, `Done in prod`, `Done in dev`, `In review`, `Parked`, `Dropped`) are stored locally in Paneboard's local state file via `/api/state`, not in `paneboard.config.json`.

### `terminals`

| Key | Meaning | Default |
| --- | --- | --- |
| `enabled` | `true` turns managed terminals on (same as `PANEBOARD_TERMINALS=1`). Restart needed. | `false` |
| `maxSessions` | Most live sessions. Positive integer. | `8` |
| `bufferBytes` | Output buffer per session, minimum 4096. | `262144` |
| `generic` | Your own commands, see [adapters.md](adapters.md). | `[]` |
| `envAllow` | Extra environment variable names per adapter id, for example `{"claude": ["MY_KEY"]}`. | none |
| `promptPatterns` | Extra regexes per adapter id that mark a session as `waiting`. | built-in |
| `appTiles` | List of `{name, url}` links (http or https only, at most 20). | Grok and Muse |
| `workspaceRoots` | Extra folders accepted by the folder check. The launch route still takes only a repo id from `sources.git.repos`. | none |

## Data folder

First match wins; the folder must be creatable:

1. `PANEBOARD_DATA_DIR` or `--data-dir`
2. `dataDir` in the config file
3. The checkout folder, when started with `python serve.py` or when it already contains local Paneboard state files (`calendars.local.json`, `jira.local.json`, or the tasks/settings state file). Never for an installed copy or a zipapp.
4. Platform data folder: Windows `%LOCALAPPDATA%\paneboard`, macOS `~/Library/Application Support/paneboard`, Linux `$XDG_DATA_HOME/paneboard` or `~/.local/share/paneboard`.

`paneboard doctor` shows the choice and where it came from. Files: the local Paneboard state file for tasks and settings (+ `.bak1`-`.bak3`, rotated at most every 5 minutes), `calendars.local.json`, `jira.local.json`, `toolbox.cache.local.json`, and the local server log (rotated near 1 MB, written only when there is no console). The terminals audit log (which also records every Live / Sessions reply) is `paneboard-audit.jsonl` (plus `.key`, `.head`, `.ctr`, `.lock`) and follows the same order, with one exception: a source checkout started with `python serve.py` with no `PANEBOARD_DATA_DIR`/`--data-dir` and no `dataDir` keeps it in `<platform config folder>/paneboard/` (for example `%APPDATA%\paneboard\paneboard` on Windows), never in the checkout folder. See [terminals.md](terminals.md#audit-log).

## Environment variables

Environment variables override the config file. Empty values count as unset.

| Name | Meaning |
| --- | --- |
| `PANEBOARD_CONFIG` | Config file path |
| `PANEBOARD_DATA_DIR` | Data folder |
| `PANEBOARD_PORT` | Port |
| `PANEBOARD_AUTO_REPOS` | Set to `0` or `false` to disable automatic startup discovery of local git repositories |
| `PANEBOARD_DATA_FILE` | Path of the tasks and settings file |
| `PANEBOARD_CAL_FILE` | Path of the calendar feeds file |
| `PANEBOARD_JIRA_FILE` | Path of the Jira settings file |
| `PANEBOARD_BRAIN_FILE` | Path of the Brain / Knowledge Vault config file (`paneboard-brain.local.json`) |
| `PANEBOARD_LOG_TO_FILE` | Set to `1` to write server logs to `dock.log` even when a console is attached |
| `PANEBOARD_TOOLBOX_*` | Test overrides for Toolbox paths (vault plugins, skills, catalog, cache) |
| `PANEBOARD_TERMINALS` | `1`, `true`, `on` or `yes` enables terminals |
| `PANEBOARD_LIVE_REPLY` | `1`, `true`, `on` or `yes` turns the Live / Sessions reply box on (off by default); `0`, `false`, `off` or `no` turns it off. Wins over `liveReply`. |
| `PANEBOARD_FORCE_NO_DPAPI`, `PANEBOARD_JIRA_BASE`, `PANEBOARD_GITHUB_BASE` | Tests only: pretend DPAPI is missing; point Jira or GitHub calls at a localhost mock |

## Command line

`paneboard [--host 127.0.0.1|localhost] [--port N] [--config PATH] [--data-dir PATH] [serve|doctor|wrap|shell-hook]` and `--version`. Options set the environment variables above, so `python serve.py` and `paneboard` behave the same.

Optional local-only `.env.local` / `.env` files in the checkout root or platform config folder are loaded with `setdefault` semantics (existing process environment variables always win).

## Removing repos found inside a watched folder

When you watch a high-level folder, every repo inside it is picked up. To drop one without un-watching the whole folder, ignore it. Paneboard stores the ignore list in `watched-ignored.local.json` in the data folder (up to 500 entries, each with a key, a short label and a time).

- An ignored repo disappears from the Live feed and from Team insights, and a rescan does not bring it back.
- Ignoring covers every checkout and worktree of the repo, because they share one identity (the git origin, or the folder for a repo with no origin).
- A repo you add by its own path or GitHub link always wins. Adding it removes it from the ignore list.
- To restore, remove the entry from the ignore list in Settings, or delete `watched-ignored.local.json`.
- To see what a folder holds before you add it, use the preview (`POST /api/watched-repos/preview` with `{"path": ...}`). It reads the folder only. It runs no git command, uses no network and returns names, identity keys and idle time, never full paths.

## Known limitations

- No config reload. Restart after any change.
- Paths in the file are not checked at load time; a wrong path shows as an empty source.
- `host` cannot make Paneboard listen on a network address. That is deliberate.
