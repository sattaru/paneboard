# Adapters and app tiles

An adapter tells Paneboard how to find one CLI and how to build its argument list for a managed terminal ([terminals.md](terminals.md)). Terminals must be enabled first (`PANEBOARD_TERMINALS=1`). Code: `Adapter`, `builtin_adapters()` and `SessionManager._add_generic()` in `paneboard/sessions.py`.

## Built-in adapters

Detection is `shutil.which` only; nothing is executed to check a version.

| Id | Binary | Class | Classifier mode | Extra env keys passed | Options |
| --- | --- | --- | --- | --- | --- |
| `shell:bash`, `shell:zsh` | `bash -i`, `zsh -i` | shell | strict | none | none |
| `shell:pwsh`, `shell:powershell` | `pwsh -NoLogo`, `powershell -NoLogo` | shell | strict | none | none |
| `shell:cmd` | `cmd` | shell | strict | none | none |
| `claude` | `claude` | agent | heuristic | `ANTHROPIC_API_KEY`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_MODEL`, `CLAUDE_CONFIG_DIR` | `model` as `--model` |
| `codex` | `codex` | agent | heuristic | `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `CODEX_HOME` | `model` as `--model` |
| `gemini` | `gemini` | agent | heuristic | `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_CLOUD_PROJECT` | `model` as `--model` |
| `agy` | `agy` (Google Antigravity CLI), no arguments | agent | heuristic | `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_GEMINI_BASE_URL`, `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_CLOUD_PROJECT`, `AGY_ADC_AUTH`, `AGY_ACCOUNT` | `model` as `--model` |

`agy` deliberately offers no `--mode`, `--dangerously-skip-permissions`, `--sandbox` or `--settings` option: those change what the agent may do without asking, and a browser request should not choose that. The env keys come from `agy --help` and the CLI's own messages (no guessing). Note that agy and Claude Code both use their own saved default mode (for example agy `auto`, Claude Code auto mode), which Paneboard does not change.

The id `shell` picks a default: `pwsh`, then `powershell`, then `cmd` on Windows; `zsh`, then `bash` elsewhere. Env keys are copied from Paneboard's own environment only if they exist there. Agent adapters also carry prompt regexes used to mark a session `waiting`.

## What is verified and what is assumed

| Adapter | Verified here | Assumed or untested |
| --- | --- | --- |
| Generic and shell | Pipe mode with a Python echo child (one end-to-end test in `tests/test_terminal_routes.py`); the classifier, audit log and session hardening in `tests/test_safety.py` and `tests/test_session_hardening.py`. Route tests use a fake backend. | Real shells on every OS. PTY mode. Interactive prompts. |
| Claude Code | Detection by name on PATH; argv building and option validation in unit tests | Starting a real `claude` session, its interactive UI in pipe mode (it is a full-screen TUI and needs a real terminal), the `--model` flag, the prompt regexes against current output |
| Codex | Same as above | Everything about a real `codex` run |
| Gemini CLI | Same as above | Everything about a real `gemini` run |
| Claude Code, agy (Windows PTY) | 2026-12-08, Windows 11, pywinpty 3.1.2, Claude Code 2.1.301, agy 1.5.23: launch through the API, folder-trust dialog shown as `waiting` (after the pattern update), `/help` sent and rendered, `kill` removed the CLI, its `cmd` shim and the `OpenConsole` host | Tool-approval dialogs (no tool use was run), `--model`, long sessions, macOS/Linux PTY |

`AGY_PROMPTS` and the Claude select-dialog footer (`Enter to confirm · Esc to cancel`) come from real output; agy's tool-approval wording was not observed. The other prompt regexes (`CLAUDE_PROMPTS`, `CODEX_PROMPTS`, `GEMINI_PROMPTS`) were written from memory of each tool's confirmation wording and may not match current versions. Override or add patterns per adapter with `terminals.promptPatterns`. A session whose prompt is not recognised shows `idle`, not `waiting`.

## Detected agent CLIs

External terminals ([terminals.md](terminals.md)) are recognised from one table in `paneboard/providers.py`, by exact process image name (case-insensitive, without `.exe`). Detection only lists the process; it never reads command lines. Transcripts are read for Claude Code, Codex, Cursor and agy only.

| Key | Label | Process name | Listed when |
| --- | --- | --- | --- |
| `claude` | Claude Code | `claude` | always |
| `codex` | Codex | `codex` | always |
| `gemini` | Gemini CLI | `gemini` | always |
| `agy` | agy | `agy` | always |
| `copilot` | GitHub Copilot CLI | `copilot` | always |
| `opencode` | OpenCode | `opencode` | always |
| `kiro` | Kiro | `kiro-cli` | always |
| `qwen` | Qwen Code | `qwen` | always |
| `grok` | Grok | `grok` | always |
| `cursor-agent` | Cursor Agent | `cursor-agent` | always |
| `amp` | Amp | `amp` | weak: only inside a shell tab |
| `droid` | Factory Droid | `droid` | weak: only inside a shell tab |
| `kimi` | Kimi | `kimi` | weak: only inside a shell tab |

A weak entry has a short name that could be an ordinary program. It is listed only when its parent chain, through shells and `node`/`npm`/`npx`/`python` launchers, reaches a shell; a process started by an editor, browser or helper alone is not listed. Names such as `amp-helper` or `ampere` never match.

## Add a generic CLI adapter in config

Add to `paneboard.config.json`, then restart:

```json
"terminals": {
  "enabled": true,
  "generic": [
    {
      "id": "npm-dev",
      "label": "npm run dev",
      "argv": ["npm", "run", "dev"],
      "envAllow": ["NODE_ENV"],
      "classifyMode": "strict"
    }
  ]
}
```

Rules:

- `id`: lowercase letters, digits and `-`, up to 40 characters. The adapter id becomes `generic:<id>`.
- `argv`: a non-empty list of non-empty strings. `argv[0]` is looked up on PATH (or an absolute file path). No shell string, no expansion, no pipes. Items with a NUL are refused.
- `envAllow`: names of environment variables copied to the child, on top of a small base set (`PATH`, `HOME`, `TERM`, locale, and on Windows the system keys). Names must match `[A-Za-z_][A-Za-z0-9_]{0,63}`. Default: none.
- `classifyMode`: `strict` (default; only an allowlist of read-only commands skips the confirm dialog) or `heuristic` (chat-prompt style; a block becomes a high-severity confirm). Any other value falls back to `strict` and is noted as a problem.
- `label`: shown in the UI, 60 characters at most.
- Generic adapters take no `opts` from the browser, and the argv is exactly the list you wrote. In audit rows a generic command is reduced to its executable name plus an argument count, so arguments are not logged.
- Generic entries are read from the local config file only. A request can never add or change one. An entry with a bad id or argv is ignored.

Status and adapter ids are listed by `GET /api/terminals/status`.

## Writing an adapter module (design sketch, not implemented)

Paneboard has no plug-in loader today. Adding a built-in adapter means editing `builtin_adapters()` in `paneboard/sessions.py`. A future adapter module would implement this small contract; the first three already exist in `Adapter` and `SessionManager`, and the last two are planned:

- `detect()`: report whether the CLI is installed (PATH lookup, no execution). Exists.
- `status(session)`: return one of `running`, `idle`, `waiting`, `exited`, `error`. Today this is generic, from output timing plus the adapter's prompt regexes.
- `tail(session, since)`: return redacted output chunks after a sequence number. Exists as `SessionManager.read` and `GET /api/terminals/<id>/read`.
- `send(session, text)`: pass through the classifier, the confirm token and the audit log before writing. Exists; adapters do not bypass it.
- `usage(session)`: report token or cost data. Not implemented. Today Paneboard reads usage only from local transcripts (Claude Code and agy) in Insights, and nothing from a live session.

Any adapter must keep the existing rules: an argv list built on the server, a minimal environment, a folder inside a configured repo, and no browser-supplied commands.

## App tiles: Grok, Muse and other apps

Some tools are phone or desktop apps, not CLIs. They appear as app tiles on the Terminals page: a name and a link. Paneboard does not launch them, send input, tail output or read any cost data for them. Launching an app tile id as a terminal is refused with `app_tile`.

Built-in tiles are Grok (`https://grok.com`) and Muse. Muse has no built-in link, so it is dropped until you set one in `appTiles`. To define your own, set `terminals.appTiles` (this replaces the built-in list):

```json
"appTiles": [
  { "name": "Grok", "url": "https://grok.com" },
  { "name": "Notes app", "url": "https://example.com/open" }
]
```

Only `http` and `https` URLs are accepted. Entries that fail validation are dropped. At most 20 are shown. Tiles are visible only while terminals are enabled.

## Known limitations

- No Codex or Gemini behaviour is verified beyond argv construction.
- No per-adapter usage or cost data from live sessions.
- Interactive full-screen CLIs do not work in pipe mode.
- Adapters cannot be added without editing code, except generic ones in config.
