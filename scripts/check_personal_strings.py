#!/usr/bin/env python3
"""Fail when a tracked file matches a maintainer-only "personal string" pattern (a real name, email, host...).

The patterns are NOT in the repository (it is public). They come from, first match wins:
  1. the PERSONAL_STRINGS environment variable (CI: the repository secret of that name), one regex per line
  2. the file .personal-strings.local at the repository root (gitignored; for a maintainer's own machine)
  3. --patterns-file PATH
Lines are case-insensitive Python regexes; blank lines and lines starting with "#" are ignored.

With no patterns (a fork, or a contributor without the list) it prints a notice and exits 0.
Output names the file, line and pattern NUMBER only, never the matched text or the pattern itself, so a
public CI log does not leak what it is looking for.

Usage:  python scripts/check_personal_strings.py [--patterns-file PATH] [--root DIR]
Exit:   0 clean or no patterns, 1 a match, 2 a bad pattern or git error.
Standard library only.
"""
import argparse
import os
import re
import subprocess
import sys

ENV_NAME = "PERSONAL_STRINGS"
LOCAL_FILE = ".personal-strings.local"
EXCLUDE = {"LICENSE", LOCAL_FILE}
MAX_FILE_BYTES = 5 * 1024 * 1024


def parse_patterns(text):
    """Pattern lines from text (blank and '#' lines dropped). Raises ValueError naming the bad line NUMBER."""
    out = []
    for n, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            out.append(re.compile(line, re.IGNORECASE))
        except re.error:
            raise ValueError("pattern on line %d is not a valid regular expression" % n)
    return out


def load_patterns(root=None, env=None, patterns_file=None):
    """(patterns, source) from env PERSONAL_STRINGS, else <root>/.personal-strings.local, else patterns_file."""
    env = os.environ if env is None else env
    text = env.get(ENV_NAME) or ""
    if text.strip():
        return parse_patterns(text), "env"
    root = root or repo_root()
    for path, label in ((os.path.join(root, LOCAL_FILE), LOCAL_FILE), (patterns_file, "patterns file")):
        if path and os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                return parse_patterns(fh.read()), label
    return [], None


def repo_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def tracked_files(root):
    out = subprocess.run(["git", "-C", root, "ls-files", "-z"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         check=True)
    return [p for p in out.stdout.decode("utf-8", "replace").split("\0") if p]


def scan_text(text, patterns):
    """[(line_no, pattern_index)] for every line of text that matches a pattern (index counts from 1)."""
    hits = []
    for ln, line in enumerate(text.splitlines(), 1):
        for i, rx in enumerate(patterns, 1):
            if rx.search(line):
                hits.append((ln, i))
    return hits


def scan(root, patterns, files=None):
    """[(path, line_no, pattern_index)] over files (default: git ls-files), skipping binary and huge files."""
    hits = []
    for rel in (tracked_files(root) if files is None else files):
        if rel.replace("\\", "/") in EXCLUDE:
            continue
        path = os.path.join(root, rel)
        try:
            if os.path.getsize(path) > MAX_FILE_BYTES:
                continue
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError:
            continue  # deleted in the working tree, a broken link...
        if b"\0" in data[:8192]:
            continue  # binary
        for ln, i in scan_text(data.decode("utf-8", "replace"), patterns):
            hits.append((rel, ln, i))
    return hits


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--patterns-file", help="pattern file to use when PERSONAL_STRINGS and %s are absent" % LOCAL_FILE)
    ap.add_argument("--root", help="repository root (default: the folder above scripts/)")
    args = ap.parse_args(argv)
    root = os.path.abspath(args.root) if args.root else repo_root()
    gha = os.environ.get("GITHUB_ACTIONS") == "true"
    try:
        patterns, source = load_patterns(root, patterns_file=args.patterns_file)
    except ValueError as e:
        print(("::error::" if gha else "error: ") + str(e))
        return 2
    if not patterns:
        msg = ("No personal-string patterns configured (%s secret / %s not set); skipping the check."
               % (ENV_NAME, LOCAL_FILE))
        print(("::notice::" if gha else "notice: ") + msg)
        return 0
    try:
        hits = scan(root, patterns)
    except (OSError, subprocess.CalledProcessError):
        print(("::error::" if gha else "error: ") + "could not list tracked files with git")
        return 2
    for rel, ln, i in hits:
        if gha:
            print("::error file=%s,line=%d::Personal string (pattern #%d) found." % (rel, ln, i))
        else:
            print("%s:%d: personal string (pattern #%d)" % (rel, ln, i))
    if hits:
        print("%d personal-string match(es) in tracked files." % len(hits))
        return 1
    print("No personal strings found (%d pattern(s) from %s)." % (len(patterns), source))
    return 0


if __name__ == "__main__":
    sys.exit(main())
