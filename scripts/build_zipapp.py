#!/usr/bin/env python3
"""Build paneboard.pyz, a single-file zipapp (standard library only, Python 3.9+).

    python scripts/build_zipapp.py [--out DIR]        (default DIR: ./dist, which is gitignored)

The archive holds the paneboard package (code, static/index.html, data/*.json) and a generated __main__.py that
calls paneboard.cli:main. It starts with the shebang line `#!/usr/bin/env python3`.

Reproducible-ish: entries are sorted, every entry gets the same timestamp (SOURCE_DATE_EPOCH if set, else
1980-01-02 UTC), and the same permissions. The same source and the same Python zlib give the same bytes.
Different zlib versions can compress differently, so compare hashes only from one toolchain.
"""
import argparse
import hashlib
import io
import os
import re
import sys
import time
import zipapp
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PKG = os.path.join(ROOT, "paneboard")
SHEBANG = "/usr/bin/env python3"
MAIN = "import sys\nfrom paneboard.cli import main\nsys.exit(main())\n"
SKIP_DIRS = {"__pycache__"}
SKIP_SUFFIXES = (".pyc", ".pyo", ".log", ".cache")


def version():
    """Read __version__ without importing the package."""
    with open(os.path.join(PKG, "__init__.py"), encoding="utf-8") as fh:
        m = re.search(r"^__version__\s*=\s*['\"]([^'\"]+)['\"]", fh.read(), re.M)
    if not m:
        raise SystemExit("build_zipapp: cannot find __version__ in paneboard/__init__.py")
    return m.group(1)


def _stamp():
    epoch = int(os.environ.get("SOURCE_DATE_EPOCH", "0") or 0)
    epoch = max(epoch, 315619200)  # zip cannot store dates before 1980-01-01
    t = time.gmtime(epoch)
    return (t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec)


def package_files():
    """Sorted [(archive name, disk path)] for everything under paneboard/ that belongs in the app."""
    found = []
    for dirpath, dirnames, filenames in os.walk(PKG):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for fn in sorted(filenames):
            if fn.endswith(SKIP_SUFFIXES) or fn.endswith(".local.json"):
                continue
            disk = os.path.join(dirpath, fn)
            rel = os.path.relpath(disk, ROOT).replace(os.sep, "/")
            found.append((rel, disk))
    return sorted(found)


def build(out_dir):
    stamp = _stamp()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        entries = [("__main__.py", MAIN.encode("utf-8"))]
        for name, disk in package_files():
            with open(disk, "rb") as fh:
                entries.append((name, fh.read()))
        for name, data in sorted(entries):
            zi = zipfile.ZipInfo(name, stamp)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = 0o644 << 16
            zi.create_system = 3  # fixed, so the bytes do not depend on the build OS
            zf.writestr(zi, data, compresslevel=9)
    buf.seek(0)
    os.makedirs(out_dir, exist_ok=True)
    target = os.path.join(out_dir, "paneboard.pyz")
    # Source is an existing archive: zipapp prepends the shebang and checks __main__.py is present.
    zipapp.create_archive(buf, target, interpreter=SHEBANG)
    os.chmod(target, 0o755)
    return target, len(entries)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Build paneboard.pyz (zipapp, stdlib only).")
    ap.add_argument("--out", default="dist", help="output folder (default: ./dist)")
    args = ap.parse_args(argv)
    if sys.version_info < (3, 9):
        raise SystemExit("build_zipapp: Python 3.9 or newer is required")
    target, n = build(os.path.abspath(args.out))
    print("built %s (paneboard %s, %d files, %d bytes)" % (target, version(), n, os.path.getsize(target)))
    print("sha256  %s  paneboard.pyz" % sha256(target))
    return 0


if __name__ == "__main__":
    sys.exit(main())
