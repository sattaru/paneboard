"""scripts/check_personal_strings.py: pattern sources, scanning, output that never leaks the pattern.

Uses made-up patterns only (zzfake...). Never reads a real personal-strings list."""
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, "scripts"))
import check_personal_strings as cps  # noqa: E402


def _git(root, *args):
    subprocess.run(["git", "-C", root] + list(args), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


class ParseAndLoadTests(unittest.TestCase):
    def test_parse_skips_comments_and_blanks_and_is_case_insensitive(self):
        pats = cps.parse_patterns("# comment\n\n  zzfake[a]lpha  \nzzfake-beta\n")
        self.assertEqual(len(pats), 2)
        self.assertTrue(pats[0].search("xx ZZFAKEALPHA yy"))

    def test_bad_regex_reports_line_number_not_pattern(self):
        with self.assertRaises(ValueError) as cm:
            cps.parse_patterns("ok\nzzfake(unclosed\n")
        self.assertIn("line 2", str(cm.exception))
        self.assertNotIn("zzfake", str(cm.exception))

    def test_env_wins_then_local_file_then_nothing(self):
        td = tempfile.mkdtemp(prefix="pb-ps-")
        try:
            pats, src = cps.load_patterns(td, env={})
            self.assertEqual((pats, src), ([], None))
            with open(os.path.join(td, cps.LOCAL_FILE), "w", encoding="utf-8") as fh:
                fh.write("zzfakelocal\n")
            pats, src = cps.load_patterns(td, env={})
            self.assertEqual((len(pats), src), (1, cps.LOCAL_FILE))
            pats, src = cps.load_patterns(td, env={cps.ENV_NAME: "zzfakeone\nzzfaketwo"})
            self.assertEqual((len(pats), src), (2, "env"))
            pats, src = cps.load_patterns(td, env={cps.ENV_NAME: "   \n"})  # empty secret = not set
            self.assertEqual(src, cps.LOCAL_FILE)
        finally:
            shutil.rmtree(td, ignore_errors=True)


@unittest.skipUnless(shutil.which("git"), "git not installed")
class ScanTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="pb-ps-repo-")
        _git(self.td, "init", "-q")
        self.files = {
            "clean.txt": "nothing to see\n",
            "dirty.md": "line one\nhello ZZFakeName here\n",
            "LICENSE": "zzfakename is allowed here\n",
            "bin.dat": b"\x00\x01zzfakename",
        }
        for name, data in self.files.items():
            mode = "wb" if isinstance(data, bytes) else "w"
            with open(os.path.join(self.td, name), mode) as fh:
                fh.write(data)
        with open(os.path.join(self.td, "untracked.txt"), "w") as fh:
            fh.write("zzfakename untracked\n")
        _git(self.td, "add", "clean.txt", "dirty.md", "LICENSE", "bin.dat")

    def tearDown(self):
        shutil.rmtree(self.td, ignore_errors=True)

    def test_scan_finds_tracked_text_only(self):
        hits = cps.scan(self.td, cps.parse_patterns("zzfakename"))
        self.assertEqual(hits, [("dirty.md", 2, 1)])

    def _main(self, env, *argv):
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), contextlib.redirect_stdout(out):
            code = cps.main(["--root", self.td] + list(argv))
        return code, out.getvalue()

    def test_main_fails_on_match_without_printing_pattern_or_text(self):
        code, out = self._main({cps.ENV_NAME: "zzfakename", "GITHUB_ACTIONS": "true"})
        self.assertEqual(code, 1)
        self.assertIn("dirty.md", out)
        self.assertIn("pattern #1", out)
        self.assertNotIn("zzfake", out.lower())

    def test_main_passes_with_notice_when_no_patterns(self):
        code, out = self._main({cps.ENV_NAME: "", "GITHUB_ACTIONS": "true"})
        self.assertEqual(code, 0)
        self.assertIn("::notice::", out)

    def test_main_clean_and_bad_regex(self):
        self.assertEqual(self._main({cps.ENV_NAME: "zzfakeabsent"})[0], 0)
        code, out = self._main({cps.ENV_NAME: "zzfake(("})
        self.assertEqual(code, 2)
        self.assertNotIn("zzfake", out)


class RepoHygieneTests(unittest.TestCase):
    def test_tracked_pattern_file_is_gone_and_local_file_is_ignored(self):
        self.assertFalse(os.path.exists(os.path.join(HERE, ".github", "personal-strings.txt")))
        with open(os.path.join(HERE, ".gitignore"), encoding="utf-8") as fh:
            ignored = {ln.strip() for ln in fh}
        for name in (cps.LOCAL_FILE, "calendars_ics/", "paneboard-audit.jsonl*", "paneboard-killswitch.json"):
            self.assertIn(name, ignored)

    def test_workflow_reads_the_secret(self):
        with open(os.path.join(HERE, ".github", "workflows", "test.yml"), encoding="utf-8") as fh:
            wf = fh.read()
        self.assertIn("secrets.PERSONAL_STRINGS", wf)
        self.assertIn("scripts/check_personal_strings.py", wf)
        self.assertNotIn("personal-strings.txt", wf)


if __name__ == "__main__":
    unittest.main()
