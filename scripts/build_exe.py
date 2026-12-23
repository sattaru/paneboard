#!/usr/bin/env python3
"""Build a no-Python-needed Paneboard bundle with PyInstaller for the CURRENT OS and CPU (stdlib-only script).

    python scripts/build_exe.py [--out DIR] [--onefile] [--work DIR] [--python PYTHON]

It creates a throw-away virtual environment under --work (default: a new temp folder), installs a pinned
PyInstaller into it, builds scripts/paneboard.spec, and writes to --out (default ./dist, gitignored):
  default:   paneboard-<version>-<os>-<arch>.zip   (a zip of the one-folder bundle paneboard/)
  --onefile: paneboard-<version>-<os>-<arch>[.exe] (one self-extracting file)
and prints the SHA-256 of that file. Nothing is written into the source tree except Python's own caches.

PyInstaller cannot cross-compile: build on each OS you ship for (the release workflow does).
"""
import argparse
import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Pinned: 6.22.3 was the newest stable release when this script was written and is the one it was tested with
# (Windows, Python 3.12). A pin keeps builds repeatable and means a hijacked "latest" cannot enter a release.
# Bump it on purpose, then re-run the smoke test. Hash-pinning (--require-hashes) is not done here.
PYINSTALLER = "pyinstaller==6.22.3"


def version():
    with open(os.path.join(ROOT, "paneboard", "__init__.py"), encoding="utf-8") as fh:
        m = re.search(r"^__version__\s*=\s*['\"]([^'\"]+)['\"]", fh.read(), re.M)
    if not m:
        raise SystemExit("build_exe: cannot find __version__")
    return m.group(1)


def platform_tag():
    system = {"windows": "windows", "darwin": "macos", "linux": "linux"}.get(platform.system().lower(), platform.system().lower())
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "arm64", "aarch64": "arm64"}.get(machine, machine)
    return "%s-%s" % (system, arch)


def run(cmd, **kw):
    print("+ " + " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, **kw)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def zip_folder(folder, target):
    """Zip `folder` so it extracts to one top-level folder of the same name. Keeps Unix permission bits."""
    base = os.path.dirname(folder)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for dirpath, dirnames, filenames in os.walk(folder):
            dirnames.sort()
            for fn in sorted(filenames):
                p = os.path.join(dirpath, fn)
                zf.write(p, os.path.relpath(p, base).replace(os.sep, "/"))


def dir_size(folder):
    return sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(folder) for f in fs)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Build the PyInstaller bundle for this OS.")
    ap.add_argument("--out", default="dist", help="output folder (default: ./dist)")
    ap.add_argument("--work", help="working folder for the venv and PyInstaller files (default: a new temp folder)")
    ap.add_argument("--onefile", action="store_true", help="build one self-extracting file instead of a folder")
    ap.add_argument("--python", default=sys.executable, help="Python used to create the build venv (3.9+)")
    args = ap.parse_args(argv)

    out = os.path.abspath(args.out)
    auto_work = not args.work
    work = os.path.abspath(args.work) if args.work else tempfile.mkdtemp(prefix="paneboard-build-")
    real_work = os.path.realpath(work)
    real_root = os.path.realpath(ROOT)
    if real_work == real_root or real_work.startswith(real_root + os.sep):
        if auto_work:
            shutil.rmtree(work, ignore_errors=True)
        raise SystemExit("build_exe: --work must be outside the source tree")
    try:
        os.makedirs(out, exist_ok=True)
        os.makedirs(work, exist_ok=True)
        venv = os.path.join(work, "venv")
        t0 = time.time()
        if not os.path.isdir(venv):
            run([args.python, "-m", "venv", venv])
        vpy = os.path.join(venv, "Scripts" if os.name == "nt" else "bin", "python")
        run([vpy, "-m", "pip", "install", "--disable-pip-version-check", "--quiet", PYINSTALLER])
        env = dict(os.environ, PANEBOARD_ONEFILE="1" if args.onefile else "0", PYTHONHASHSEED="0")
        dist, build = os.path.join(work, "pydist"), os.path.join(work, "pybuild")
        run([vpy, "-m", "PyInstaller", "--noconfirm", "--clean", "--distpath", dist, "--workpath", build,
             os.path.join(ROOT, "scripts", "paneboard.spec")], env=env, cwd=work)

        stem = "paneboard-%s-%s" % (version(), platform_tag())
        if args.onefile:
            exe = "paneboard.exe" if os.name == "nt" else "paneboard"
            result = os.path.join(out, stem + (".exe" if os.name == "nt" else ""))
            shutil.copyfile(os.path.join(dist, exe), result)
            os.chmod(result, 0o755)
            print("onefile size: %d bytes" % os.path.getsize(result))
        else:
            folder = os.path.join(dist, "paneboard")
            result = os.path.join(out, stem + ".zip")
            print("folder size: %d bytes" % dir_size(folder))
            zip_folder(folder, result)
            print("zip size: %d bytes" % os.path.getsize(result))
            if not auto_work:
                print("run it from: %s" % os.path.join(folder, "paneboard.exe" if os.name == "nt" else "paneboard"))
        print("built %s in %.0fs" % (result, time.time() - t0))
        print("sha256  %s  %s" % (sha256(result), os.path.basename(result)))
    finally:
        if auto_work:
            shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
