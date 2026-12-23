# scripts/

Build tooling for the no-Python downloads. Run everything from the repository root. Outputs go to `--out`
(default `./dist`, which is gitignored); nothing is written into the source tree.

| File | What it does | Needs |
|---|---|---|
| `build_zipapp.py` | Builds `paneboard.pyz`, a one-file app that runs with any Python 3.9+. | standard library only |
| `build_exe.py` | Builds a PyInstaller bundle for the OS you run it on and zips it. | network (pip), about 300 MB temp space |
| `paneboard.spec` | PyInstaller recipe used by `build_exe.py`. | PyInstaller |
| `paneboard_entry.py` | Entry point for the frozen app (`paneboard/__main__.py` uses a relative import). | none |
| `smoke_test.py` | Checks a built app: `--version`, `doctor`, start, GET 4 URLs, stop. | standard library only |
| `check_personal_strings.py` | CI lint helper that checks tracked files against newline-separated regex patterns from `PERSONAL_STRINGS`. | standard library only |
| `record_demo_video.mjs` | Launches a real temporary Paneboard server with synthetic seeded data and records a 1280×720 WebM product walkthrough. | Node.js, Playwright (`playwright` / `playwright-core`), Chrome/Chromium, Python |

## Zipapp

```sh
python scripts/build_zipapp.py --out dist
python scripts/smoke_test.py -- python dist/paneboard.pyz
```

Prints the file size and SHA-256. The archive has the shebang `#!/usr/bin/env python3`, entry
`paneboard.cli:main`, and holds `paneboard/` with `static/` and `data/`. `__pycache__`, `*.pyc` and
`*.local.json` are left out.

**Reproducibility.** Entries are sorted, all get one timestamp (`SOURCE_DATE_EPOCH` if set, else 1980-01-02 UTC),
fixed permissions and a fixed "created on Unix" flag. Two builds from the same files on the same Python gave the
same SHA-256 here. Different zlib versions can compress differently, so compare hashes from one toolchain only.

## PyInstaller bundle

```sh
python scripts/build_exe.py --out dist            # folder bundle, zipped (default)
python scripts/build_exe.py --out dist --onefile  # one self-extracting file (slower start, more antivirus hits)
python scripts/build_exe.py --work /path/to/scratch   # keep the venv and build files there
```

It makes a temporary venv (outside the source tree), installs the pinned `pyinstaller==6.22.3`, builds
`paneboard.spec`, and writes `paneboard-<version>-<os>-<arch>.zip` (or the single file with `--onefile`) to `--out`.
Then it prints the SHA-256. To test the result, unzip it into an empty folder and run
`python scripts/smoke_test.py -- <folder>/paneboard/paneboard[.exe]`.

- PyInstaller cannot cross-compile. Build on each OS (the release workflow does).
- The folder form is the default: fewer antivirus false positives and a faster start than one file.
- The bundle is **not** reproducible (PyInstaller embeds build data) and **not** signed.
- `paneboard.spec` automatically discovers every `paneboard/*.py` submodule (excluding `__init__.py`) from the `paneboard/` folder via `os.listdir()` and passes them as `hiddenimports`. This is needed because `server.py` loads some modules dynamically with `importlib.import_module()`, which PyInstaller's static analysis cannot trace, and `collect_submodules()` would fail when `paneboard` is not installed in the build venv. New `paneboard/*.py` modules are included automatically; `smoke_test.py` verifies dynamic routes such as `/api/mcp`.
- Data files are placed at `_internal/paneboard/{static,data}`, the same layout `paneboard/resources.py` reads
  from disk. No frozen-mode code is needed.

## Demo video recorder

```sh
node scripts/record_demo_video.mjs --out docs/demo/paneboard-demo.webm
```

Starts the real Paneboard server (`serve.py`) against an isolated temporary workspace seeded with synthetic git repositories, sample Claude Code JSONL transcripts, sample `.mcp.json`, and sample local state (zero personal data or real user paths), then records a 1280×720 WebM walkthrough via Playwright + Chrome CDP (`Page.startScreencast`). Optional flags: `--out <path>`, `--poster <path>`, `--port <num>`, `--frames-dir <dir>`. Environment overrides: `CHROME_PATH`, `PLAYWRIGHT_PATH`, `PYTHON_PATH`.

## Release

`.github/workflows/release.yml` runs these scripts on a `v*` tag or by hand, smoke-tests each build, writes
`SHA256SUMS` and opens a **draft** GitHub release. Signing, notarization and PyPI are not part of it.
