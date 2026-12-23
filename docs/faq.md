# FAQ

## What is Paneboard?

A local-first dashboard and CLI command center for developers, engineering managers, and TPMs: tasks, Team & TPM Insights, calendar, open work from your notes and repos, Leadership Wins, and a read-only view of your Claude Code, Codex, and Antigravity activity. It runs as a small Python server on your machine.

## Is it safe to run?

It binds to loopback only, has no telemetry, and reads your files without changing them. See [security.md](security.md) for the exact list of network calls and stored secrets. The Terminals feature is off by default and is the riskiest part.

## Does it send my data anywhere?

No, apart from the Google Fonts stylesheet, and the optional GitHub, calendar and Jira calls you trigger or configure. Details in [security.md](security.md).

## The page says "Not configured". What do I do?

That source has no path yet. Copy `paneboard.config.example.json` to `paneboard.config.json`, set the path (for example `sources.obsidian.vault`), and restart. Run `paneboard doctor` to see which config file was found. See [config.md](config.md).

## The page says "Run python serve.py". Why?

Open items, Sessions, Insights, live Team & TPM Insights, MCP, Terminals, calendar feeds and Jira need the local server. Manual tasks, projects, team cards and favourites work without it, but save only in that browser. When the server is running, your data is also saved to a file and survives a cleared browser.

## Where is my data?

In the data folder: see the data folder section in [config.md](config.md). `paneboard doctor` prints it. Back up your local Paneboard state file in that folder to keep your tasks and settings.

## Do I need Python?

To run from source, with pip, or via the single-file `paneboard.pyz` zipapp, yes: Python 3.9 or newer, with no required third-party packages. For people without Python, unsigned PyInstaller folder bundles (Windows, macOS, and Linux) and `SHA256SUMS` are built by the release workflow (`.github/workflows/release.yml`, published as draft GitHub releases): see [install.md](install.md).

## Does it run on macOS and Linux?

The author has tested by hand on Windows with Python 3.12 only. CI runs the unit tests on Linux, macOS and Windows, but real-world use elsewhere is not confirmed. Please report issues.

## Can I reach it from my phone or another machine?

No. It only listens on loopback by design. Remote read-only access is on the [roadmap](roadmap.md) and would need its own security review.

## Why do Insights numbers not match my plan limits?

They are estimates from local logs. Paneboard does not know your plan's limits and hard-codes none. "Busiest of last 12 periods" is compared with your own history only.

## Can Paneboard control Grok, Muse or other apps?

No. Phone and desktop apps appear as links (app tiles). Paneboard does not launch them, send input or read costs. See [adapters.md](adapters.md).

## Can the Terminals page run Claude Code, Codex or Gemini?

Yes, when managed terminals are enabled (`PANEBOARD_TERMINALS=1` or `"terminals": {"enabled": true}`). Paneboard uses **PTY mode** automatically on macOS/Linux (Python stdlib `pty`) and on Windows when the optional `pywinpty` ConPTY extra is installed (`pip install "paneboard[pty]"`), falling back to pipe mode otherwise. For full-screen TUIs, a bounded server-side **VT100/xterm screen emulator** (`paneboard/vt_screen.py`) renders cursor-positioned output cleanly with a screen/stream toggle. You can also run any CLI in your own native terminal and mirror it live into Paneboard with `paneboard wrap <cli>` (or print profile snippets with `paneboard shell-hook`). Real Claude Code and `agy` sessions have been hand-tested on Windows ConPTY; POSIX PTY, Codex, and Gemini CLI remain unverified by hand. See [terminals.md](terminals.md).

## Why did a harmless command ask for confirmation?

In strict mode, only an allowlist of read-only commands skips the dialog. Quoted text is also checked, so `echo 'rm -rf /'` asks. Rephrase, or confirm.

## Does the MCP page change my tools' config?

Never. It reads, masks and lists. Snippets are for you to paste. See [mcp.md](mcp.md).

## How do I start it at login?

On Windows from a checkout, run `autostart\install-autostart.ps1` (add `-WhatIf` to preview). It creates a shortcut in your Startup folder that runs the server with no window; `autostart\uninstall-autostart.ps1` removes it. There is no autostart helper for macOS or Linux; use your own service manager.

## How do I run the tests?

`python -I -m unittest discover -s tests`. See [tests/README_TESTING.md](../tests/README_TESTING.md).

## How do I report a security problem?

Privately, through a GitHub security advisory. See [SECURITY.md](../SECURITY.md).
