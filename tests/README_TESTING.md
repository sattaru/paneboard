# Testing

The suite is stdlib-only (`unittest`) plus one Node test. No packages to install.

## Run everything

```
python -I -m unittest discover -s tests
node tests/usage_helpers_node_test.js
```

`-I` (isolated mode) ignores `PYTHON*` environment variables and does not put the
current directory on `sys.path`. The code lives in the `paneboard/` package, so
every test module that needs it puts the repository root on `sys.path` at its top
(`sys.path.insert(0, HERE)`, where `HERE` is the repository root) and then imports
`from paneboard import ...` (for example `from paneboard import server as serve`).
No `pip install -e .` is needed and CI runs the same command. Keep that header in
new test modules. Tests that import `paneboard.server` set `PANEBOARD_DATA_DIR` to
a temporary folder first, so the server never writes into the checkout or the
real data folder. `tests/test_packaging.py` covers `python -m paneboard`,
`paneboard doctor`, the data-folder resolution order and running from a zipapp.

## Run one module

```
python -m unittest tests.test_mcp_snippets
python -m unittest tests.test_toolbox.ServerRoutes
```

Do not add `-I` here: it drops the current directory, so `tests.<module>` cannot
be imported. Run from the repository root.

## Slow tests

Heavy tests are skipped unless you set `PANEBOARD_SLOW_TESTS=1`:

```
PANEBOARD_SLOW_TESTS=1 python -I -m unittest discover -s tests        # POSIX
$env:PANEBOARD_SLOW_TESTS = "1"; python -I -m unittest discover -s tests   # PowerShell
```

CI runs them nightly (`.github/workflows/nightly-slow.yml`), not on every push.

## How long it takes

A full quiet run takes about 200 seconds on Windows. Most of that is a few
server-backed and process-spawning modules (for example the toolbox routes,
terminal routes and strict-mode fuzz tests). Run a single module while you
iterate and the full suite before you push.

## Rules for new tests

- **Never bind a fixed port.** Bind port 0 and read the port back from the
  socket. Copy the `_TestServer` pattern from `tests/test_toolbox.py`: a
  `ThreadingHTTPServer` subclass with `allow_reuse_address = False` and
  `daemon_threads = True`, started on `("127.0.0.1", 0)` in a daemon thread and
  shut down in `tearDownClass`.
- **Never touch live data.** Tests must use temporary files and directories
  (`tempfile.mkdtemp`) and point the app at them with environment variables
  such as `PANEBOARD_DATA_DIR` / `PANEBOARD_DATA_FILE`. Never read or write the
  real user data file, home directory settings or real credentials.
- **No network.** Use local mock servers (see `tests/mock_jira.py`).
- Clean up in `tearDown`/`tearDownClass`, including when `setUpClass` fails.

## Platform skips

Tests skip themselves when the platform cannot run them:

- Windows only: job-object tests.
- POSIX only: file-mode and pty tests.
- `tests/test_strict_mode_fuzz.py` needs `bash` (Git Bash on Windows) and is
  skipped if it is missing.

A skip is not a failure. If you add a platform-specific test, guard it with
`unittest.skipUnless` and a clear reason string.

## Python versions

Python 3.9 or newer is intended. CI runs 3.9 to 3.13 on Linux and 3.9, 3.12 and
3.13 on Windows and macOS.
