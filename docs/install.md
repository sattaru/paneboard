# Install Paneboard (no Python needed)

Paneboard runs on your own computer and listens on `127.0.0.1` only. Pick the way that fits you.

| You have | Use | Python needed |
|---|---|---|
| Windows, macOS or Linux | [Download the app](#1-download-the-app-no-python) | no |
| Python 3.9 or newer | [Single file `paneboard.pyz`](#2-the-single-file-paneboardpyz) | yes |
| Python 3.9 or newer, or `uv` | [`pipx` or `uv tool`](#3-pipx-or-uv-tool) | `uv` fetches it for you |

Status, stated plainly:

- The **Windows** bundle was built and tested on a Windows 11 PC (starts, serves the page and the API).
- The **Linux** and **macOS** bundles are built by the release workflow on GitHub only. Nobody has run them
  by hand yet. If one fails to start, run `paneboard doctor` and open an issue.
- The downloads are **not code-signed**. Windows SmartScreen and macOS Gatekeeper will warn. That is expected for
  now. Check the SHA-256 (see [Verify your download](#verify-your-download)) before you run anything.
- Releases are created as drafts and published by a person. Download only from the project's Releases page.

## 1. Download the app (no Python)

Files are named `paneboard-<version>-<os>-<arch>.zip`, for example `paneboard-0.1.0-windows-x86_64.zip`.
Choose `windows-x86_64`, `linux-x86_64`, `macos-arm64` (Apple silicon) or `macos-x86_64` (Intel Mac).
Each zip holds one folder `paneboard/`. Keep that whole folder together; the program needs the files next to it.

### Windows

1. Download the zip and [verify it](#verify-your-download).
2. Right-click the zip, choose **Extract All**, and pick a folder you own, for example `C:\Users\you\Apps`.
3. Open the `paneboard` folder and double-click `paneboard.exe`. A console window opens and stays open while
   Paneboard runs. Open <http://127.0.0.1:8765/index.html> in your browser.
4. If Windows shows **Windows protected your PC** (SmartScreen): the file is not signed, so Windows has no
   publisher to show. After you verified the SHA-256, choose **More info**, then **Run anyway**.
   If your antivirus quarantines the file, that is a false positive common to unsigned apps built with
   PyInstaller. The folder form (not a single file) is used to make this less likely, but it cannot be ruled out.
   Do not turn your antivirus off; restore the file from quarantine or ask your IT team to allow it.

Close the console window (or press Ctrl+C in it) to stop Paneboard.

### macOS and Linux

```sh
unzip paneboard-0.1.0-macos-arm64.zip        # use the file you downloaded
cd paneboard
chmod +x ./paneboard                          # only needed if the execute bit was lost
./paneboard
```

Then open <http://127.0.0.1:8765/index.html>.

**macOS Gatekeeper.** The app is not signed or notarized, so the first launch can be blocked with a message like
"paneboard cannot be opened because the developer cannot be verified". Files downloaded in a browser carry a
"quarantine" flag; Gatekeeper checks files that have it. After you verified the SHA-256 you can remove the flag
from the folder:

```sh
xattr -dr com.apple.quarantine ./paneboard
```

`xattr -d` deletes one extended attribute, `-r` does it for every file inside. This tells macOS you trust this
download; it does not change the app. Alternative: in **System Settings > Privacy & Security**, press **Open Anyway**
after the first blocked launch. Files fetched with `curl` carry no quarantine flag.

**Linux.** No signing step. You need a normal desktop glibc distribution; the bundle is built on the current
Ubuntu runner, so very old distributions can fail with a "GLIBC_x.y not found" error. Use the zipapp or `pipx` there.

Options and commands (all forms): `--port N`, `--host 127.0.0.1|localhost`, `--config PATH`, `--data-dir PATH`, `--version`, and subcommands `serve` (default), `doctor` (environment report), `wrap` (`paneboard wrap [--label NAME] [--no-bridge] [--] <cmd> [args...]`, mirror a native CLI session live into Paneboard), and `shell-hook` (`paneboard shell-hook [--shell pwsh|powershell|zsh|bash]`, print read-only shell profile snippets). See [terminals.md](terminals.md) for `wrap` and `shell-hook` details.

## 2. The single file `paneboard.pyz`

Needs Python 3.9 or newer already installed. One file, no install step:

```sh
python3 paneboard.pyz --version
python3 paneboard.pyz doctor
python3 paneboard.pyz            # serve on 127.0.0.1:8765
```

On macOS and Linux you can also `chmod +x paneboard.pyz && ./paneboard.pyz`. On Windows use
`py paneboard.pyz` or `python paneboard.pyz`. It has no dependencies.

## 3. `pipx` or `uv tool`

`uv` is the closest to "automatic" if you have no Python: it downloads a suitable Python by itself.

```sh
uv tool install .            # run inside a checkout of the repository
paneboard --version
```

`pipx`:

```sh
pipx install .              # today: run inside a checkout of the repository
# pipx install paneboard    # AFTER the first PyPI release. It is not on PyPI yet, so this fails today.
```

Update by running the same command again from an updated checkout. Remove with `uv tool uninstall paneboard`
or `pipx uninstall paneboard`.

## Verify your download

The release has a `SHA256SUMS` file with one line per download. Compare your file's hash with the matching line.
This protects against a damaged or swapped download; it is not a signature.

- **Windows (PowerShell):** `Get-FileHash .\paneboard-0.1.0-windows-x86_64.zip -Algorithm SHA256`
- **Windows (cmd):** `certutil -hashfile paneboard-0.1.0-windows-x86_64.zip SHA256`
- **macOS:** `shasum -a 256 paneboard-0.1.0-macos-arm64.zip`
- **Linux:** `sha256sum paneboard-0.1.0-linux-x86_64.zip`, or `sha256sum -c SHA256SUMS --ignore-missing`

The two values must be identical, letter for letter (case does not matter on Windows).

## Where your data and settings live

Paneboard writes only to your user folders, never next to the program.

| | Windows | macOS | Linux |
|---|---|---|---|
| Config file `paneboard.config.json` (you create it) | `%APPDATA%\paneboard` | `~/Library/Application Support/paneboard` | `$XDG_CONFIG_HOME/paneboard` or `~/.config/paneboard` |
| Data (notes, caches, logs) | `%LOCALAPPDATA%\paneboard` | `~/Library/Application Support/paneboard` | `$XDG_DATA_HOME/paneboard` or `~/.local/share/paneboard` |

Override with `--config PATH` / `--data-dir PATH` or the environment variables `PANEBOARD_CONFIG` and
`PANEBOARD_DATA_DIR`. A `paneboard.config.json` in the folder you start Paneboard from is also read.
See `paneboard.config.example.json` in the repository for the keys, and [config.md](config.md).

## Start at login

- **Windows:** the scripts in `autostart/` (`install-autostart.ps1`, `status.ps1`, `uninstall-autostart.ps1`)
  create a shortcut in your Startup folder. They start Paneboard from a source checkout with Python. For the
  downloaded app, the simple way is to press Win+R, run `shell:startup`, and put a shortcut to `paneboard.exe` there.
- **Linux (systemd user unit, untested).** Save as `~/.config/systemd/user/paneboard.service`, fix the path, then run
  `systemctl --user daemon-reload && systemctl --user enable --now paneboard`:

  ```ini
  [Unit]
  Description=Paneboard (local dashboard)

  [Service]
  ExecStart=%h/Apps/paneboard/paneboard
  Restart=on-failure

  [Install]
  WantedBy=default.target
  ```

- **macOS (launchd, untested).** Save as `~/Library/LaunchAgents/com.example.paneboard.plist`, fix the path, then run
  `launchctl load ~/Library/LaunchAgents/com.example.paneboard.plist`:

  ```xml
  <?xml version="1.0" encoding="UTF-8"?>
  <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
  <plist version="1.0"><dict>
    <key>Label</key><string>com.example.paneboard</string>
    <key>ProgramArguments</key><array><string>/Users/you/Apps/paneboard/paneboard</string></array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
  </dict></plist>
  ```

## Uninstall

1. Stop Paneboard and remove any start-at-login entry you added.
2. Delete the `paneboard` folder you extracted (or `pipx uninstall paneboard` / `uv tool uninstall paneboard`).
3. Optional: delete the config and data folders from the table above. This removes your Paneboard settings and
   local data. It does not touch your Claude Code, Codex or Obsidian files.

## Troubleshooting

- **Run `paneboard doctor` first.** It prints the version, which config file and data folder are used, whether
  the usual sources were found, and whether managed terminals are on. It prints no secrets.
- **"port 8765 is already in use".** Paneboard may already be running (check your taskbar or tray for a console
  window). Otherwise use another port: `paneboard --port 8800`.
- **"Config not found" or settings ignored.** Doctor shows `config file: none (defaults)` when no file was found.
  Put `paneboard.config.json` in the config folder from the table, or pass `--config PATH`. A file that is not valid
  JSON is ignored and doctor shows `config problem:`.
- **The page does not load.** Use `http://127.0.0.1:8765/index.html` (loopback only; other computers cannot reach it).
- **Windows: the console flashes and closes.** Start `paneboard.exe` from a terminal to read the message.
- **Antivirus or SmartScreen warnings.** See the notes above; the files are unsigned.
