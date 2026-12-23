#!/usr/bin/env python3
"""Smoke test for a built Paneboard (stdlib only). Used by the release workflow and for local checks.

    python scripts/smoke_test.py -- path/to/paneboard.exe
    python scripts/smoke_test.py -- python paneboard.pyz

Runs `--version` and `doctor`, then starts the app on a free loopback port with a temporary data folder,
GETs /index.html, /api/items, /api/mcp and /api/terminals/status, and stops it. Exit code 0 means all passed.
It never uses port 8765 and never touches your real data folder.
"""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

PATHS = (
    "/index.html",
    "/api/items",
    "/api/live",
    "/api/brain",
    "/api/mcp",
    "/api/toolbox",
    "/api/budget",
    "/api/sessions/outcomes",
    "/api/insights/impact",
    "/api/team/insights",
    "/api/terminals/status",
)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run(cmd, env, label):
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
    first = (r.stdout.strip().splitlines() or [""])[0]
    print("%-10s exit=%d  %s" % (label, r.returncode, first))
    if r.returncode != 0:
        print(r.stdout[-800:], r.stderr[-800:])
        raise SystemExit("smoke: %s failed" % label)


def main(argv):
    cmd = argv[argv.index("--") + 1:] if "--" in argv else argv[1:]
    if not cmd:
        raise SystemExit(__doc__)
    tmp = tempfile.mkdtemp(prefix="paneboard-smoke-")
    try:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PANEBOARD_", "DOCK_"))}
        env.update(
            PANEBOARD_DATA_DIR=tmp,
            PANEBOARD_CONFIG=os.path.join(tmp, "missing.config.json"),
            PANEBOARD_AUTO_REPOS="0",
            PANEBOARD_TERMINALS="0",
        )
        run(cmd + ["--version"], env, "--version")
        run(cmd + ["doctor"], env, "doctor")
        port = free_port()
        t0 = time.time()
        proc = subprocess.Popen(cmd + ["--port", str(port)], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        ok = True
        try:
            base = "http://127.0.0.1:%d" % port
            for _ in range(240):  # up to 60 s
                if proc.poll() is not None:
                    raise SystemExit("smoke: server exited early (code %s): %s" % (proc.returncode, proc.stdout.read()[-800:].decode("utf-8", "replace")))
                try:
                    urllib.request.urlopen(base + "/index.html", timeout=2).read(1)
                    break
                except Exception:  # noqa: BLE001  (not up yet)
                    time.sleep(0.25)
            else:
                raise SystemExit("smoke: server did not become ready within 60s on port %d" % port)
            print("start      ready in %.1fs on port %d" % (time.time() - t0, port))
            for p in PATHS:
                try:
                    with urllib.request.urlopen(base + p, timeout=30) as r:
                        body = r.read()
                        good = r.status == 200 and len(body) > 0
                        print("GET %-22s %s %d bytes" % (p, r.status, len(body)))
                except Exception as e:  # noqa: BLE001
                    good = False
                    print("GET %-22s FAILED %s" % (p, type(e).__name__))
                ok = ok and good
        finally:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("RESULT     %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
