# Terminals (experimental)

Managed terminals let the Terminals page start, watch, and steer local CLI sessions. They are off by default and the feature is a preview. Code: `paneboard/sessions.py` (sessions, adapters, backends), `paneboard/safety.py` (classifier, kill switch, confirm tokens, audit log), `paneboard/wrap.py` (thin PTY wrapper for external terminals), `paneboard/providers.py` (agent CLI capability table), `paneboard/external_terminals.py` (read-only external terminal discovery), and routes in `paneboard/server.py`.

## Enable

Either of these, then restart Paneboard:

- environment: `PANEBOARD_TERMINALS=1` (also `true`, `on`, `yes`)
- config: `"terminals": { "enabled": true }` in `paneboard.config.json`

`paneboard doctor` prints `managed terminals: enabled` or `disabled (default)`, plus `pty support:` and `wrap command: available`. While off, the Terminals nav entry is removed and every `/api/terminals...` route except `GET /api/terminals/status` answers 404 `terminals_disabled`. The flag is also checked on every launch and send.

## Model

- A session starts only inside one repo from `sources.git.repos`. The page sends an adapter id and a repo id (`r` plus 10 hex characters, a hash of the path). The path never leaves the server. The folder must exist, be absolute, not be a UNC path, and resolve inside a configured root.
- The server builds the argument list (`argv`). The browser can send only the adapter id, repo id and `opts` (at most 8 short string or integer values; built-in adapters allow `model`, `resume_sid` on `claude`, plus `cols` 20-500 and `rows` 5-200). Option values must match `[A-Za-z0-9._:/@+-]{1,64}` and not start with `-`. No shell is used.
- The child gets a minimal environment: `PATH`, `HOME`, `TERM`, locale and similar base keys, the Windows system keys on Windows, plus only the keys an adapter lists in `envAllow`. Values never reach the browser.
- Limits (config keys `maxSessions`, `bufferBytes`): 8 sessions, 256 KB output buffer per session (minimum 4 KB). Send text at most 8 KB per request. Send rate 10 per second per session. Quiet for 2 s shows `idle`. Kill grace 5 s. Statuses: `running`, `idle`, `waiting`, `exited`, `error`.

## Backends

- Pipe mode: `subprocess` with stdin and stdout pipes, `TERM=dumb`. No prompts, no colours, no cursor control. Automated tests cover pipe mode with a Python echo child.
- PTY mode: stdlib `pty` on POSIX (macOS and Linux, zero extra dependencies), picked automatically when importable. On Windows it needs the optional `pywinpty` package: `pip install "paneboard[pty]"` (Windows only; not a hard dependency). Windows PTY was exercised by hand with pywinpty 3.1.2 (launch, read, send text + Enter, keys, resize, kill of the whole tree via the Job Object); the POSIX PTY path has not yet been hand-verified end to end.
- `GET /api/terminals/status` reports `mode` (`pipe` or `pty`) and `pywinpty`. There is no config key to force a mode.
- Full-screen TUIs (editors, the interactive Claude Code and agy UIs) need PTY mode. By default the Terminals page renders each session through a bounded server-side VT100/xterm-subset screen emulator (`paneboard/vt_screen.py`), so cursor-positioned repaints (including Windows ConPTY blank runs) lay out on a readable text grid rather than running words together. Use the **Show stream history** / **Show screen** button to switch between the rendered screen and the plain escape-stripped stream. It is a plain-text screen view (no ANSI colours or mouse tracking), not a full browser terminal emulator.

## Input safety

Every send goes through `safety.classify_input` before it is written.

- Levels: `ok` (sent), `confirm` (the server returns `needs_confirm` with a single-use token that expires in 60 s), `block` (refused, HTTP 403 `blocked`).
- `strict` mode (shells and generic adapters): only an allowlist of read-only commands (for example `ls`, `cat`, `git status`) is `ok`. Anything else asks.
- `heuristic` mode (agents: `claude`, `codex`, `gemini`, `agy`): input is a chat prompt, so `block` is lowered to a high-severity `confirm`.
- Multi-line input is checked line by line, and the worst line wins. A multi-line paste that needs confirming is always severity `high` (the dialog asks you to type the session id).
- The classifier normalises Unicode, removes zero-width and control characters, looks through quoting, wrappers (`env`, `sudo`, `nohup`) and brace lists, and flags command substitution, decoding into a shell and encoded PowerShell. It is a speed bump, not a sandbox. A determined user or a prompt-injected agent can find a spelling it does not know. Real limits are the repo check, the minimal environment, the kill switch and the OS account the server runs as.
- The confirm dialog is bound to the exact text and session. For `high` severity confirmations, the dialog requires typing the exact session id before **Send anyway** is enabled; lower severities use a two-button confirm. Esc and Cancel deny. A second request with the token sends the text once.

### Per-session exact-match allowlist

Standard `/send` confirmation dialogs include an unchecked-by-default option: **Allow this exact command for this session only**. When checked and confirmed with a valid `confirm_token`, Paneboard adds that exact normalised command string to the session's in-memory allowlist (at most 50 entries; cleared when the session exits or is killed).

- Exact match only — no wildcards or prefixes.
- Never bypasses hard `block` rules or the kill switch.
- Every subsequent send is still recorded in the audit log.

## Kill switch

`POST /api/terminals/killswitch` with `{"action": "trip"}` or `{"action": "reset"}` (optional `reason`, 200 characters). Tripping kills every live session and refuses launches, sends, approvals, broadcasts, and relays until reset.

- **Persists across restarts**: tripping atomically writes `paneboard-killswitch.json` (`{"tripped": true, "reason": ..., "ts": ...}`) next to the audit log (mode `0600` on POSIX, best-effort owner-only ACL on Windows). On server startup, Paneboard reloads an active latch so a crash or restart cannot silently re-enable terminals.
- **Fail-closed reset**: `reset` writes the audit row first and refuses to clear or remove `paneboard-killswitch.json` if the audit log cannot be written.
- Individual sessions: `POST /api/terminals/<id>/kill`.

## Budget pause

`POST /api/terminals/budget-pause` with `{"paused": true}` or `{"paused": false}` (optional `reason`, up to 200 characters) lets you pause new terminal launches from the Insights token-budget card without killing already-running sessions.

- **Soft launch gate**: while paused (or when `budgets.pauseOnCap` is `true` and a configured daily or weekly token budget reaches 100%), `POST /api/terminals` refuses new launches with HTTP `409 budget_paused` unless `{"override_budget": true}` is passed explicitly. Existing live sessions continue untouched.
- **Fail-closed audit**: toggling budget pause writes a `budget_pause` audit row before changing state and returns `500 audit_failed` if the audit log cannot be written.

## Audit log

The audit log is `paneboard-audit.jsonl`, plus `.key`, `.head`, `.ctr` and `.lock` files next to it, in the [data folder](config.md#data-folder). The order is: `PANEBOARD_DATA_DIR` or `--data-dir`, then `dataDir` in the config file, then the platform data folder (for example `%LOCALAPPDATA%\paneboard` on Windows). One exception: a source checkout started with `python serve.py` with neither set uses `<platform config folder>/paneboard/` (for example `%APPDATA%\paneboard\paneboard` on Windows), never the checkout folder itself. Rows are append-only JSON lines with actions such as `launch`, `send`, `approve`, `key`, `confirm`, `deny`, `kill`, `killsw`, `budget_pause`, `relay`, `exit`, `blocked`, `recovered`. Each row holds an HMAC of the input and a redacted, clipped preview, never the raw input. Rows are chained with a keyed hash (key in a `.key` file, mode 0600 on POSIX; owner-only ACL on Windows, best effort) with a signed head file, so deleted or edited rows are detected. Rotation at 5 MB keeps 3 older files. `GET /api/terminals/audit?n=50` returns the last rows (1-200) and `verify` with the chain result. If a row cannot be written, the action fails closed.

## Output handling

Output is redacted before the UI sees it (the same secret shapes as the audit log: `sk-`, `ghp_`, `AKIA`, JWTs, private key blocks, `password=` values and similar). So you cannot copy a secret out of the pane. OSC, DCS and APC escape strings (titles, clipboard writes, hyperlinks) are stripped. Each session also renders a screen (a small terminal emulator), and the rendered rows are masked again before the page gets them. That second pass treats escape sequences as separators (`password=` then a cursor move then the value is still masked), ignores zero-width, joiner, bidi and combining characters inside a secret, masks the rows of a private key block drawn with cursor moves (up to the END line or 100 rows), and masks a token-like word that continues a masked token after a cursor jump or at the start of the next row. These rules over-mask on purpose: a normal word right after a masked token at a row end can show as `[REDACTED]`. Not covered: a secret split across two panes side by side, or drawn in pieces out of order across separate reads without a cursor jump next to them.

The emulator bounds its own work: repeat and scroll counts are clamped to the visible grid, and each output chunk has a work budget; when a chunk asks for far more grid work than its size (for example thousands of `ESC[9999b`), the rest of that chunk is not rendered on the screen (the stream view still has it).

Waiting detection is a regex heuristic over the whole rendered screen when the session is quiet (rows joined by newlines, by spaces, and as terminal-wrapped logical lines, so a prompt wrapped by a narrow pane still matches); without a screen it falls back to the last ~2 KB of output. Unknown prompts show as `idle`. Known false positive: prompt text that is still visible on screen (answered, but not erased or scrolled away) still counts as `waiting`.

Terminal query replies (cursor position, status, device attributes) are answered only in PTY mode. In pipe mode they are never written, so the child's input is exactly the text you sent and audited.

## Windows containment

Each session gets a Job Object with kill-on-close. If the server dies for any reason, Windows kills the whole process tree. Known gap: a grandchild started in the microseconds between process creation and job assignment is not in the job. If a job cannot be created, `taskkill /T` is the fallback and the page shows a notice. On POSIX each child gets its own session and the process group is signalled.

## Agent grid, split layouts, and card approvals

### Split layouts (`1 | 2 | 4`)

Use the `Layout: 1 | 2 | 4` switcher in the `#/terminals` toolbar to show 1, 2, or 4 live panes side by side in a responsive grid (collapsing back to a single column on narrow viewports). Clicking an agent card opens or focuses it in the active slot; each pane has its own header, screen/stream toggle, compact input bar, and slot close button.

### Agent cards and approval alerts

The Terminals page shows one card per session: tool name, repo name (never a path or command line), status, age, the last few lines of output, and the Kill button. Cards that are `waiting` come first. The output tail is the same server-redacted text the page already reads from `/read`; for sessions you have not opened, the page reads them at most every 3 seconds (up to 8 sessions).

When a session changes to `waiting`, the Terminals nav item gets a count badge and the tab title gets a `(n)` prefix. Both clear when the status changes. Off the Terminals page, the page lists sessions every 5 s (15 s with none running) while the tab is visible, and only when terminals are enabled. With terminals off there is no extra UI and no extra polling.

Desktop notifications are off until you press **Enable desktop alerts**; the page never asks for permission by itself. A notification names the tool and repo only, never output. If you enable them, the page also checks every 20 s while the tab is hidden and a session is live; otherwise polling stops when the tab is hidden.

### One-click card Approve / Deny (with stale-prompt guard)

When a session is `waiting`, its card displays a redacted `waitingPrompt` snippet (up to 240 chars) alongside **Approve once** and **Deny** buttons (`POST /api/terminals/<id>/approve`).

- **One-time only**: card Approve never sends an "always allow" reply.
- **Stale-prompt guard**: the card sends the `promptHash` of the prompt currently displayed. If the session stopped waiting or moved to a different prompt before your click arrived, the server returns `409 stale_prompt` and sends nothing.
- **Classifier & audit**: `approve` classifies the redacted `waitingPrompt` snippet; risky prompts open the normal confirmation dialog (`needs_confirm`) before anything is written. Both `approve` and `deny` are audited before writing to the session.

## Broadcast mode (`Ctrl+B`)

Press `Ctrl+B` on `#/terminals` (or click **Broadcast** in the toolbar; `Esc` exits) to send one command to multiple live sessions at once (`POST /api/terminals/broadcast`).

- **Shells by default, agents off by default**: shell panes are selected automatically; agent panes (`claude`, `codex`, `gemini`, `agy`) are unchecked until you explicitly toggle **Include agents**.
- **Preview first**: click **Preview** to see per-target status (`ready`, `skipped_busy`, `skipped_agent`, `exited`) and any warnings (for example, mixing PowerShell/`cmd` and `bash`/`zsh` panes with shell-specific syntax like `&&`, `$env:`, `|`, or `;`).
- **Idle-only delivery**: panes that are `running` or `waiting` are skipped (`skipped_busy`) rather than queued silently.
- **Shared risk & audit**: the command is classified against every ready target's mode and the worst decision wins. On send, every ready target is audited under one shared `broadcast_id` (`bc_...`) before writing.

## Resume in Terminal (`claude --resume`)

From `#/sessions`, any Claude Code session whose UUID is valid and whose project matches a tracked repo in `sources.git.repos` shows a **Resume in Terminal** button when managed terminals are enabled. Clicking it calls `POST /api/terminals` with `{"adapter": "claude", "repo": "<repoId>", "opts": {"resume_sid": "<uuid>"}}`, launching `claude --resume <uuid>` inside a managed Paneboard PTY (identical on Windows and macOS/Linux) and jumping straight to `#/terminals`. Malformed session IDs are rejected with `400`.

## Opt-in Pane Relay

Pane Relay is collapsed and off by default. When at least two live panes share the same tracked repo, a subtle **Relay ->** toggle appears in `#/terminals` so you can hand off context between panes (for example, a coding pane and a testing/review pane) without leaving Paneboard (`POST /api/terminals/relay`).

- **Same repo only**: `from_sid` and `to_sid` must both be live and share the exact same `repoId`.
- **Two modes**:
  - `commit`: runs read-only `git --no-optional-locks log -1` in that repo to draft a redacted commit-review instruction for the target pane.
  - `findings`: takes the redacted tail of the source pane (clipped to 1500 chars) to draft feedback for the target pane.
- **Mandatory guardrails**:
  - **Draft & Confirm**: `preview_only: true` is the default so you can inspect and edit the drafted text before sending.
  - **Idle-only target**: sending while the target pane is `running` or `waiting` is refused (`409 target_busy`).
  - **Round cap**: capped at 3 relays per pair within 10 minutes (`429 relay_cap`) to prevent runaway ping-pong loops.
  - Every relay runs through `safety.classify_input`, confirm tokens when required, `paneboard-audit.jsonl` (action `relay`), and the global kill switch.

## Mirroring your own terminal (`paneboard wrap`)

`paneboard wrap` is a thin, cross-platform PTY wrapper that lets you run `claude`, `agy`, `codex`, `gemini`, or any other CLI directly in your normal Windows Terminal or macOS/Linux Terminal while mirroring it live into local Paneboard and accepting browser inputs, approvals, resizes, and kills.

```
paneboard wrap [--label NAME] [--no-bridge] [--] <cmd> [args...]
```

### How it works

- When Paneboard runs with managed terminals enabled, it writes `<data_dir>/paneboard-bridge.json` (mode `0600`) with `{"port": <int>, "token": "<bridge-token>", "pid": <int>}`. The bridge token is accepted only on the terminal attach, push, poll and detach routes; it is not the page token and removes it on clean shutdown.
- `paneboard wrap` discovers that file using the same data-folder resolution as `paneboard`, validates the port (`1..65535`), and connects strictly to `http://127.0.0.1:<port>` with `X-Paneboard-Token` (no redirects, short ~1.5 s HTTP timeout).
- **Privacy**: if your current working directory is inside one of `sources.git.repos`, `paneboard wrap` sends only the matching opaque `repoId`; otherwise it omits the repo and never sends raw filesystem paths.
- **Non-blocking & graceful offline**: if `paneboard-bridge.json` is missing, Paneboard isn't running, or `--no-bridge` is set, `paneboard wrap` runs `<cmd...>` transparently with zero crash or delay. Output pushed to the bridge uses a bounded background queue so a slow or stopped server never stalls your terminal.
- **Platform backends**:
  - **macOS / Linux**: pure Python stdlib (`pty`, `termios`, `tty`, `select`, `fcntl`, `SIGWINCH`) — zero extra packages.
  - **Windows**: uses optional `pywinpty` ConPTY (`pip install "paneboard[pty]"`). If `pywinpty` is not installed when a bridge is active, `paneboard wrap` prints a one-line notice to stderr and falls back transparently to running the command directly.
- **Infinite-recursion guard**: `paneboard wrap` sets `PANEBOARD_WRAPPED=1` in the child environment and checks it on startup; if already set, `<cmd...>` runs directly without double-wrapping, making shell-profile auto-wrap hooks safe even when Paneboard is offline.
- Child exit codes are propagated faithfully, local terminal settings are always restored on exit, and `/api/terminals/<id>/detach` is called in `finally`.

## External terminal auto-discovery (`GET /api/terminals/external`)

When managed terminals are enabled, `GET /api/terminals/external` performs a fast, read-only scan of externally opened terminals and agent CLIs owned by the current user so `#/terminals` can surface sessions you started outside Paneboard (for example, multiple PowerShell windows on Windows or `zsh`/`bash`/`claude`/`agy` sessions on macOS/Linux):

- **Recognised processes**: 13 external agent CLIs from `paneboard/providers.py` — `claude` (Claude Code), `codex` (Codex), `gemini` (Gemini CLI), `agy` (agy), `copilot` (GitHub Copilot CLI), `opencode` (OpenCode), `kiro-cli` (Kiro), `qwen` (Qwen Code), `droid` (Factory Droid), `amp` (Amp), `grok` (Grok), `cursor-agent` (Cursor Agent), and `kimi` (Kimi) — plus shells (`pwsh`, `powershell`, `cmd`, `zsh`, `bash`, `fish`). Matching is strictly on the exact normalised process image name (never substrings or command-line arguments); the three generic-sounding names (`droid`, `amp`, `kimi`, flagged `weak`) are listed only when running inside a shell tab. Agents are sorted first, then shells, newest first, capped at 32 items with a 5-second cache.
- **View-only until wrapped**: external processes cannot be controlled directly from the browser; each item carries `status: "external"` alongside copy-pasteable `hookHint` snippets for upgrading to live control with `paneboard wrap` or `paneboard shell-hook`.
- **Zero command-line leakage**:
  - **Windows**: pure Python stdlib `ctypes` (`CreateToolhelp32Snapshot`, `Process32FirstW`/`Process32NextW`, `GetProcessTimes`, optional visible window titles via `EnumWindows`) — zero subprocesses, fast (<10 ms), never reads process command lines. Any optional window title is redacted for secrets, home-path masked (`~`), and clipped to 80 characters.
  - **macOS / Linux**: read-only `ps -u <uid> -o pid=,ppid=,etime=,comm=` (2 s timeout, `stdin=DEVNULL`), never reading command arguments.
- **No duplicates**: Paneboard excludes its own PID, its parent/ancestor chain, its child processes, and all active managed or `paneboard wrap` session PIDs (plus their descendants), so a managed or wrapped terminal never appears twice.

## Shell profile hooks (`paneboard shell-hook`)

`paneboard shell-hook` prints clean, copy-pasteable snippets for your shell profile so you can wrap agent CLIs or auto-wrap every new terminal window for live browser control. It is strictly **read-only** and never edits your profile files automatically.

```
paneboard shell-hook [--shell pwsh|powershell|zsh|bash]
```

Without `--shell`, it auto-detects the default shell for your OS (`pwsh` on Windows, `zsh` on macOS, `bash` on Linux).

### Windows PowerShell (`$PROFILE`)

Run `paneboard shell-hook --shell pwsh` (or `--shell powershell` for Windows PowerShell), then paste the option you prefer into `notepad $PROFILE`:

```powershell
# Option A: Wrap agent CLIs only (falls back transparently when Paneboard is offline)
# For live ConPTY mirroring on Windows, install once: pip install "paneboard[pty]"
function claude { paneboard wrap claude @args }
function agy    { paneboard wrap agy @args }
function codex  { paneboard wrap codex @args }
function gemini { paneboard wrap gemini @args }

# Option B: Auto-wrap every new PowerShell window (guarded by PANEBOARD_WRAPPED)
if (-not $env:PANEBOARD_WRAPPED) { paneboard wrap pwsh; exit }
```

### macOS / Linux (`~/.zshrc` or `~/.bashrc`)

Run `paneboard shell-hook --shell zsh` (macOS) or `paneboard shell-hook --shell bash` (Linux) — uses Python stdlib `pty` with no extra install needed:

```zsh
# Option A: Wrap agent CLIs only (falls back transparently when Paneboard is offline)
claude() { paneboard wrap -- claude "$@"; }
agy()    { paneboard wrap -- agy "$@"; }
codex()  { paneboard wrap -- codex "$@"; }
gemini() { paneboard wrap -- gemini "$@"; }

# Option B: Auto-wrap every new zsh window (guarded by PANEBOARD_WRAPPED)
[ -z "$PANEBOARD_WRAPPED" ] && exec paneboard wrap zsh
```

Inside `paneboard wrap`, the child runs directly via `PATH` with `PANEBOARD_WRAPPED=1` set (even when Paneboard is offline), preventing infinite recursion in both Option A and Option B.

## API summary

All writes are `POST` and need `X-Paneboard-Token` (from `GET /api/csrf`), a matching Origin (or no Origin for authenticated loopback CLI bridge requests), JSON, and a body of at most 16 KB. Unknown JSON fields are rejected with 400.

- `GET /api/terminals/status`, `GET /api/terminals`, `GET /api/terminals/external`, `GET /api/terminals/audit`, `GET /api/terminals/<id>/read?since=<seq>`
- `POST /api/terminals` (`adapter`, `repo`, `opts` including optional `resume_sid` on `claude`, optional `override_budget`)
- `POST /api/terminals/<id>/send` (`text`, `enter`, `confirm_token`, `allow_session`), `/<id>/approve` (`action`, `prompt_hash`, `confirm_token`), `/<id>/deny` (`token`), `/<id>/key`, `/<id>/kill`
- `POST /api/terminals/broadcast` (`sids`, `text`, `include_agents`, `preview_only`, `confirm_token`)
- `POST /api/terminals/relay` (`from_sid`, `to_sid`, `mode`, `preview_only`, `text`, `confirm_token`)
- `POST /api/terminals/killswitch` (`action`, `reason`)
- `POST /api/terminals/budget-pause` (`paused`, `reason`)
- Loopback CLI bridge (`paneboard wrap`, requires `X-Paneboard-Token` + loopback `Host`):
  - `POST /api/terminals/attach` (`adapter`, `label`, `repo`, `cols`, `rows`, optional `pid`)
  - `POST /api/terminals/<id>/push` (`data`)
  - `GET /api/terminals/<id>/poll_in`
  - `POST /api/terminals/<id>/detach` (`exit_code`)
- Keys allowed: `ctrl-c`, `ctrl-d`, `esc`, `enter`, `tab`, `backspace`, arrows. In pipe mode `ctrl-c` signals the process group instead of writing a byte.

## Known limitations

- Automated tests cover pipe mode with a Python echo child and mock-server `paneboard wrap` bridge flows. Real Claude Code and agy sessions were run by hand once in Windows PTY mode; POSIX PTY, Codex, and Gemini real sessions are still unverified by hand.
- No PTY or live `paneboard wrap` mirroring on Windows without `pywinpty` (`pip install "paneboard[pty]"`).
- Redacting output removes secrets you may want to copy.
- Prompt detection is heuristic and may show `idle` for a waiting agent.
- The classifier does not understand every shell. Treat it as a prompt to think.
- The audit key file sits next to the log. The chain detects tampering by someone without the key, not by someone who owns your account.
