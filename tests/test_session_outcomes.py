"""Tests for the read-only Session Outcomes Tracker (paneboard/session_outcomes.py, config.py, server.py).

Run: python -m unittest tests.test_session_outcomes -v
Stdlib only. Uses real temporary git repositories and synthetic transcripts; never touches user data.
"""
import atexit
import builtins
from datetime import datetime, timedelta, timezone
import http.client
from http.server import ThreadingHTTPServer
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

_TEST_TMP = tempfile.mkdtemp(prefix="pb-outcomes-env-")
atexit.register(shutil.rmtree, _TEST_TMP, True)
os.environ.setdefault("PANEBOARD_DATA_DIR", _TEST_TMP)
os.environ.setdefault("DOCK_DATA_FILE", os.path.join(_TEST_TMP, "dock-data.local.json"))
os.environ.setdefault("DOCK_CAL_FILE", os.path.join(_TEST_TMP, "calendars.local.json"))
os.environ.setdefault("DOCK_JIRA_FILE", os.path.join(_TEST_TMP, "jira.local.json"))

from paneboard import config  # noqa: E402
from paneboard import server as serve  # noqa: E402
from paneboard import session_outcomes as so  # noqa: E402

SECRET_GH = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
SECRET_ANT = "sk-ant-api03-" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6"
TOOL_CANARY = "CANARY-RAW-TOOL-OUTPUT-MUST-NOT-APPEAR"

UUID1 = "11111111-1111-1111-1111-111111111111"
UUID2 = "22222222-2222-2222-2222-222222222222"
UUID3 = "33333333-3333-3333-3333-333333333333"
UUID4 = "44444444-4444-4444-4444-444444444444"
UUID5 = "55555555-5555-5555-5555-555555555555"
UUID6 = "66666666-6666-6666-6666-666666666666"
UUID7 = "77777777-7777-7777-7777-777777777777"
UUID8 = "88888888-8888-8888-8888-888888888888"


def _git(cwd, *args, env_extra=None):
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Test User")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test User")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    if env_extra:
        env.update(env_extra)
    p = subprocess.run(
        ["git", "-C", cwd, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=15,
    )
    if p.returncode != 0:
        raise AssertionError("git %r failed (%d): %s %s" % (args, p.returncode, p.stdout, p.stderr))
    return p.stdout.strip()


def _init_repo(path, initial_branch="main"):
    os.makedirs(path, exist_ok=True)
    _git(path, "init", "-b", initial_branch)
    _git(path, "config", "user.name", "Test User")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "commit.gpgsign", "false")


def _commit_file(repo, relname, content, msg, dt_utc):
    full = os.path.join(repo, relname)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(content)
    _git(repo, "add", relname)
    iso = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    _git(repo, "commit", "-m", msg, env_extra={"GIT_AUTHOR_DATE": iso, "GIT_COMMITTER_DATE": iso})
    return _git(repo, "rev-parse", "HEAD")


def _iso(dt_utc):
    return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_claude_jsonl(claude_root, pdir, sid, lines):
    folder = os.path.join(claude_root, pdir)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, sid + ".jsonl")
    with open(path, "w", encoding="utf-8") as fh:
        for obj in lines:
            fh.write((obj if isinstance(obj, str) else json.dumps(obj)) + "\n")
    return path


def _write_agy_transcript(agy_root, folder, cid, events, name="transcript_full.jsonl"):
    logs = os.path.join(agy_root, folder, "brain", cid, ".system_generated", "logs")
    os.makedirs(logs, exist_ok=True)
    path = os.path.join(logs, name)
    with open(path, "w", encoding="utf-8") as fh:
        for ev in events:
            fh.write((ev if isinstance(ev, str) else json.dumps(ev)) + "\n")
    return path


def _write_agy_history(agy_root, rows):
    base = os.path.join(agy_root, "antigravity-cli")
    os.makedirs(base, exist_ok=True)
    with open(os.path.join(base, "history.jsonl"), "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


class OutcomesConfigTests(unittest.TestCase):
    def test_defaults(self):
        c = config.Config()
        self.assertIsNone(c.problem)
        self.assertEqual(c.outcomes["devBranches"], ["develop", "origin/develop", "dev", "origin/dev"])
        self.assertEqual(c.outcomes["prodBranches"], ["main", "origin/main", "master", "origin/master"])
        self.assertEqual(c.outcomes["repoBranches"], {})

    def test_valid_custom_outcomes(self):
        c = config.Config({
            "outcomes": {
                "devBranches": ["staging", "origin/staging"],
                "prodBranches": ["release/prod"],
                "repoBranches": {"my-app": {"dev": "next", "prod": "production"}},
            }
        })
        self.assertIsNone(c.problem)
        self.assertEqual(c.outcomes["devBranches"], ["staging", "origin/staging"])
        self.assertEqual(c.outcomes["prodBranches"], ["release/prod"])
        self.assertEqual(c.outcomes["repoBranches"], {"my-app": {"dev": "next", "prod": "production"}})

    def test_malformed_branches_rejected_safely(self):
        bad_branches = [
            "-leading-dash",
            "--all",
            "main..dev",
            "origin//main",
            "branch.lock",
            "has space",
            "main\n--exec=bad",
            "a" * 200,
            "",
            "bad/.",
            "trailing/",
            "trailing.",
        ]
        for bad in bad_branches:
            c = config.Config({"outcomes": {"prodBranches": [bad]}})
            self.assertIsNotNone(c.problem, bad)
            if bad:
                self.assertNotIn(bad, c.problem)  # never echoes raw invalid value
            self.assertEqual(c.outcomes["prodBranches"], list(config.OUTCOMES_DEFAULT_PROD))

    def test_malformed_outcomes_shapes_fail_safely(self):
        cases = [
            {"outcomes": "not-a-dict"},
            {"outcomes": {"unknownKey": []}},
            {"outcomes": {"devBranches": "develop"}},
            {"outcomes": {"repoBranches": {"bad/repo": {"prod": "main"}}}},
            {"outcomes": {"repoBranches": {"my-app": {"prod": "--evil"}}}},
            {"outcomes": {"repoBranches": {"my-app": {"extra": "main"}}}},
        ]
        for raw in cases:
            c = config.Config(raw)
            self.assertIsNotNone(c.problem, raw)
            self.assertEqual(c.outcomes, config.default_outcomes())


class CrossPlatformPathMatchingTests(unittest.TestCase):
    def test_windows_macos_linux_claude_encoding_with_hyphens(self):
        self.assertEqual(so.encode_claude_project(r"C:\Repo\my-app"), "C--Repo-my-app")
        self.assertEqual(so.encode_claude_project("C:/Repo/my-app"), "C--Repo-my-app")
        self.assertEqual(so.encode_claude_project("/Users/alice/Repo/my-app"), "-Users-alice-Repo-my-app")
        self.assertEqual(so.encode_claude_project("/home/bob/work/my-app"), "-home-bob-work-my-app")

        idx = so.RepoIndex([
            r"C:\Repo\my-app",
            "/Users/alice/Repo/my-app",
            "/Users/alice/Repo/my-app-v2",
        ])
        # Windows hyphenated repo match by pdir alone and by cwd
        m_win = idx.match_claude("C--Repo-my-app", "")
        self.assertIsNotNone(m_win)
        self.assertEqual(m_win.name, "my-app")

        # macOS hyphenated repo match by pdir alone
        m_mac = idx.match_claude("-Users-alice-Repo-my-app", "")
        self.assertIsNotNone(m_mac)
        self.assertEqual(m_mac.name, "my-app")

        # Longest match distinguishes my-app-v2 from my-app
        m_v2 = idx.match_claude("-Users-alice-Repo-my-app-v2", "")
        self.assertIsNotNone(m_v2)
        self.assertEqual(m_v2.name, "my-app-v2")

        # Sibling untracked repo with cwd must NOT falsely prefix-match my-app
        m_sib = idx.match_claude("C--Repo-my-app-other", r"C:\Repo\my-app-other")
        self.assertIsNone(m_sib)

    def test_agy_workspace_and_file_uri_matching(self):
        idx = so.RepoIndex([r"C:\Repo\my-app", "/Users/alice/Repo/web-ui"])
        for p in (
            r"C:\Repo\my-app",
            "C:/Repo/my-app/",
            "file:///C:/Repo/my-app",
            "file:///c%3A/Repo/my-app/packages/api",
        ):
            hit = idx.match_path(p)
            self.assertIsNotNone(hit, p)
            self.assertEqual(hit.name, "my-app")

        for p in (
            "/Users/alice/Repo/web-ui",
            "/Users/alice/Repo/web-ui/src",
            "file:///Users/alice/Repo/web-ui",
            "file://localhost/Users/alice/Repo/web-ui",
        ):
            hit = idx.match_path(p)
            self.assertIsNotNone(hit, p)
            self.assertEqual(hit.name, "web-ui")


class GitResolutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base_tmp = tempfile.mkdtemp(prefix="pb-outcomes-git-")
        cls.repo_main = os.path.join(cls.base_tmp, "repos", "my-app")
        cls.repo_dirty = os.path.join(cls.base_tmp, "repos", "dirty-app")
        cls.repo_clean = os.path.join(cls.base_tmp, "repos", "clean-app")
        cls.repo_untracked = os.path.join(cls.base_tmp, "repos", "untracked-app")

        cls.now = datetime.now(timezone.utc).replace(microsecond=0)
        # Build my-app with main (prod), develop (dev), and feat/auth (unmerged)
        _init_repo(cls.repo_main, initial_branch="main")
        cls.t_prod = cls.now - timedelta(days=5)
        cls.sha_prod = _commit_file(
            cls.repo_main,
            "app.py",
            "print('v1')\n",
            "prod release with token=" + SECRET_GH,
            cls.t_prod,
        )

        # Create develop branch ahead of main
        _git(cls.repo_main, "checkout", "-b", "develop")
        cls.t_dev = cls.now - timedelta(days=3)
        cls.sha_dev = _commit_file(
            cls.repo_main,
            "dev.py",
            "print('dev')\n",
            "add dev staging endpoint",
            cls.t_dev,
        )

        # Create feature branch ahead of develop (unmerged into both develop and main)
        _git(cls.repo_main, "checkout", "-b", "feat/auth")
        cls.t_feat = cls.now - timedelta(days=1)
        cls.sha_feat = _commit_file(
            cls.repo_main,
            "auth.py",
            "print('auth')\n",
            "implement oauth login flow",
            cls.t_feat,
        )

        # Second repo: dirty working tree, no session commits
        _init_repo(cls.repo_dirty, initial_branch="main")
        _commit_file(cls.repo_dirty, "init.txt", "init\n", "initial", cls.now - timedelta(days=20))
        with open(os.path.join(cls.repo_dirty, "wip.py"), "w", encoding="utf-8") as fh:
            fh.write("# unfinished work\n")

        # Third repo: clean working tree, no session commits
        _init_repo(cls.repo_clean, initial_branch="main")
        _commit_file(cls.repo_clean, "init.txt", "init\n", "initial", cls.now - timedelta(days=20))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base_tmp, ignore_errors=True)

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pb-outcomes-case-")
        self.claude_root = os.path.join(self.tmp, "claude_projects")
        self.agy_root = os.path.join(self.tmp, "gemini")
        os.makedirs(self.claude_root)
        os.makedirs(self.agy_root)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _tracker(self, repos=None, outcomes_cfg=None):
        return so.SessionOutcomes(
            self.claude_root,
            self.agy_root,
            repos=repos if repos is not None else [self.repo_main, self.repo_dirty, self.repo_clean],
            outcomes_cfg=outcomes_cfg or config.default_outcomes(),
            safe_text=serve.safe_text,
            ttl=30,
        )

    def test_all_six_resolutions_and_conservative_mixed(self):
        pdir_main = so.encode_claude_project(self.repo_main)
        pdir_dirty = so.encode_claude_project(self.repo_dirty)
        pdir_clean = so.encode_claude_project(self.repo_clean)
        pdir_untracked = so.encode_claude_project(self.repo_untracked)

        # 1) in_prod (transcript SHA + secret redaction + wrapper skipping + no raw tool output)
        _write_claude_jsonl(self.claude_root, pdir_main, UUID1, [
            {"type": "user", "isMeta": True, "timestamp": _iso(self.t_prod - timedelta(minutes=2)),
             "cwd": self.repo_main, "message": {"role": "user", "content": "<command-name>/clear</command-name>"}},
            {"type": "user", "timestamp": _iso(self.t_prod - timedelta(minutes=1)), "cwd": self.repo_main,
             "gitBranch": "main",
             "message": {"role": "user", "content": "<system-reminder>x</system-reminder>Fix prod login using " + SECRET_ANT}},
            {"type": "user", "timestamp": _iso(self.t_prod + timedelta(seconds=5)), "cwd": self.repo_main,
             "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "t1",
                  "content": "[main %s] prod release\n%s" % (self.sha_prod[:7], TOOL_CANARY)}
             ]}},
        ])

        # 2) in_dev (correlated purely via git time-window, no SHA in transcript)
        _write_claude_jsonl(self.claude_root, pdir_main, UUID2, [
            {"type": "user", "timestamp": _iso(self.t_dev - timedelta(seconds=20)), "cwd": self.repo_main,
             "gitBranch": "develop",
             "message": {"role": "user", "content": "Add staging endpoint on develop"}},
            {"type": "assistant", "timestamp": _iso(self.t_dev + timedelta(seconds=30)),
             "message": {"role": "assistant", "content": [{"type": "text", "text": "Done!"}]}},
        ])

        # 3) unmerged (on feat/auth, transcript SHA)
        _write_claude_jsonl(self.claude_root, pdir_main, UUID3, [
            {"type": "user", "timestamp": _iso(self.t_feat - timedelta(seconds=30)), "cwd": self.repo_main,
             "gitBranch": "feat/auth",
             "message": {"role": "user", "content": "Build OAuth login flow"}},
            {"type": "assistant", "timestamp": _iso(self.t_feat + timedelta(seconds=10)),
             "message": {"role": "assistant", "content": [
                 {"type": "text", "text": "Committed %s on feat/auth" % self.sha_feat[:7]}
             ]}},
        ])

        # 4) mixed commits (one in_prod + one unmerged -> MUST conservatively report unmerged!)
        t_mixed = self.now - timedelta(hours=6)
        _write_claude_jsonl(self.claude_root, pdir_main, UUID4, [
            {"type": "user", "timestamp": _iso(t_mixed), "cwd": self.repo_main,
             "message": {"role": "user", "content": "Ship follow-up after prod release"}},
            {"type": "assistant", "timestamp": _iso(t_mixed + timedelta(seconds=20)),
             "message": {"role": "assistant", "content": [
                 {"type": "text", "text": "Verified commit %s and created commit %s" % (self.sha_prod[:7], self.sha_feat[:7])}
             ]}},
        ])

        # 5) uncommitted (dirty repo, no commits in window)
        t_dirty = self.now - timedelta(hours=4)
        _write_claude_jsonl(self.claude_root, pdir_dirty, UUID5, [
            {"type": "user", "timestamp": _iso(t_dirty), "cwd": self.repo_dirty,
             "message": {"role": "user", "content": "Draft WIP refactor"}},
        ])

        # 6) no_commits (clean repo, no commits in window)
        t_clean = self.now - timedelta(hours=3)
        _write_claude_jsonl(self.claude_root, pdir_clean, UUID6, [
            {"type": "user", "timestamp": _iso(t_clean), "cwd": self.repo_clean,
             "message": {"role": "user", "content": "Explain architecture of clean-app"}},
        ])

        # 7) unknown (untracked repo)
        t_unk = self.now - timedelta(hours=2)
        _write_claude_jsonl(self.claude_root, pdir_untracked, UUID7, [
            {"type": "user", "timestamp": _iso(t_unk), "cwd": self.repo_untracked,
             "message": {"role": "user", "content": "Investigate untracked service"}},
        ])

        data = self._tracker().scan(days=30)
        by_sid = {it["sid"]: it for it in data["items"]}
        self.assertEqual(len(by_sid), 7)

        # Verify in_prod
        r1 = by_sid[UUID1]
        self.assertEqual(r1["resolution"], "in_prod")
        self.assertEqual(r1["repo"], "my-app")
        self.assertRegex(r1["repoId"], r"^r[0-9a-f]{10}$")
        self.assertEqual(len(r1["commits"]), 1)
        self.assertEqual(r1["commits"][0]["fullSha"], self.sha_prod)
        self.assertEqual(r1["commits"][0]["source"], "transcript")
        self.assertEqual(r1["commits"][0]["resolution"], "in_prod")
        self.assertIn("main", r1["commits"][0]["branches"])
        # Secret redaction & tool canary
        blob = json.dumps(data)
        self.assertNotIn(SECRET_GH, blob)
        self.assertNotIn(SECRET_ANT, blob)
        self.assertNotIn(TOOL_CANARY, blob)
        self.assertIn("[redacted]", r1["problem"])
        self.assertIn("[redacted]", r1["commits"][0]["subject"])

        # Verify in_dev via git_window
        r2 = by_sid[UUID2]
        self.assertEqual(r2["resolution"], "in_dev")
        self.assertEqual(r2["commits"][0]["fullSha"], self.sha_dev)
        self.assertEqual(r2["commits"][0]["source"], "git_window")
        self.assertEqual(r2["commits"][0]["resolution"], "in_dev")

        # Verify unmerged with branch name
        r3 = by_sid[UUID3]
        self.assertEqual(r3["resolution"], "unmerged")
        self.assertEqual(r3["commits"][0]["fullSha"], self.sha_feat)
        self.assertIn("feat/auth", r3["commits"][0]["branches"])

        # Verify conservative mixed resolution -> unmerged with partial detail
        r4 = by_sid[UUID4]
        self.assertEqual(r4["resolution"], "unmerged")
        self.assertIn("Partial", r4["resolutionDetail"])
        self.assertEqual({c["resolution"] for c in r4["commits"]}, {"in_prod", "unmerged"})

        # Verify uncommitted
        r5 = by_sid[UUID5]
        self.assertEqual(r5["resolution"], "uncommitted")
        self.assertGreaterEqual(r5["uncommittedCount"], 1)

        # Verify no_commits
        r6 = by_sid[UUID6]
        self.assertEqual(r6["resolution"], "no_commits")
        self.assertEqual(r6["uncommittedCount"], 0)

        # Verify unknown (untracked)
        r7 = by_sid[UUID7]
        self.assertEqual(r7["resolution"], "unknown")
        self.assertEqual(r7["resolutionDetail"], "Repo not tracked in config")
        self.assertEqual(r7["repo"], "untracked-app")
        self.assertEqual(r7["repoId"], "")

        # Verify no full filesystem paths leaked in any non-pdir field
        norm_base = so.normalize_path(self.base_tmp).lower()
        for it in data["items"]:
            sanitized_view = dict(it)
            sanitized_view.pop("pdir", None)
            sanitized_view.pop("id", None)
            text = json.dumps(sanitized_view).replace("\\\\", "/").lower()
            self.assertNotIn(norm_base, text)

        # Verify counts match items
        self.assertEqual(data["counts"], {
            "total": 7,
            "in_prod": 1,
            "in_dev": 1,
            "unmerged": 2,
            "uncommitted": 1,
            "no_commits": 1,
            "unknown": 1,
        })
        self.assertEqual(data["ownerCounts"], {
            "closed": 1,
            "pending": 3,
            "open": 3,
        })
        self.assertTrue(r1["devDone"])
        self.assertTrue(r1["prodDone"])
        self.assertEqual(r1["ownerStatus"], "closed")
        self.assertTrue(r2["devDone"])
        self.assertFalse(r2["prodDone"])
        self.assertEqual(r2["ownerStatus"], "pending")
        self.assertFalse(r3["devDone"])
        self.assertFalse(r3["prodDone"])
        self.assertEqual(r3["ownerStatus"], "pending")
        self.assertEqual(r5["ownerStatus"], "open")
        self.assertEqual(r6["ownerStatus"], "open")
        self.assertEqual(r7["ownerStatus"], "open")

        # Verify newest updatedAt first sorting
        updated = [it["updatedAt"] for it in data["items"]]
        self.assertEqual(updated, sorted(updated, reverse=True))

    def test_jira_extraction_false_positives_cause_and_owner_status(self):
        # Unit checks on Jira extraction + false-positive exclusion
        keys = so.extract_jira_keys(
            "Fix UTF-8 encoding over HTTP-2 with SHA-256 and ES-2020 V-12 for PROJ-123 and APP2-9",
            "feat/PROJ-123-oauth-login",
            "commit mentioning ENG-42 and PROJ-123 and ISO-8601",
        )
        self.assertEqual(keys, ["PROJ-123", "APP2-9", "ENG-42"])
        self.assertEqual(so.extract_jira_keys("UTF-8 HTTP-2 SHA-256 ES-2020 V-12 TLS-13 RFC-3339"), [])

        # Cause classification unit checks (including no false match on 'blog' or 'login')
        self.assertEqual(so.classify_cause("Update login form copy", jira_keys=["PROJ-1"]), ("jira", "Jira PROJ-1"))
        self.assertEqual(so.classify_cause("Fix 500 error traceback on checkout"), ("error_fix", "Ad-hoc \u00b7 Error fix"))
        self.assertEqual(so.classify_cause("Check console log timeout crash"), ("error_fix", "Ad-hoc \u00b7 Error fix"))
        self.assertEqual(so.classify_cause("Adjust button alignment in mobile layout"), ("screenshot", "Ad-hoc \u00b7 Screenshot / UI"))
        self.assertEqual(so.classify_cause("Look at this page", has_image=True), ("screenshot", "Ad-hoc \u00b7 Screenshot / UI"))
        self.assertEqual(so.classify_cause("Customer reported feedback on billing"), ("customer_obs", "Ad-hoc \u00b7 Customer observation"))
        self.assertEqual(so.classify_cause("Write blog post and login walkthrough"), ("adhoc", "Ad-hoc \u00b7 Session"))

        # End-to-end scan with cached Jira issues (no network calls) and all cause types
        pdir_main = so.encode_claude_project(self.repo_main)
        pdir_dirty = so.encode_claude_project(self.repo_dirty)
        pdir_clean = so.encode_claude_project(self.repo_clean)

        # 1) Jira key in branch + linked Done Jira on in_dev commit -> ownerStatus 'closed'
        _write_claude_jsonl(self.claude_root, pdir_main, UUID1, [
            {"type": "user", "timestamp": _iso(self.t_dev - timedelta(seconds=15)), "cwd": self.repo_main,
             "gitBranch": "feat/PROJ-101-staging",
             "message": {"role": "user", "content": "Add staging endpoint"}},
            {"type": "assistant", "timestamp": _iso(self.t_dev + timedelta(seconds=10)),
             "message": {"role": "assistant", "content": [{"type": "text", "text": "commit " + self.sha_dev[:7]}]}},
        ])
        # 2) Jira key with Done status on UNCOMMITTED repo -> MUST stay 'open' (not closed while uncommitted!)
        t_u2 = self.now - timedelta(hours=5)
        _write_claude_jsonl(self.claude_root, pdir_dirty, UUID2, [
            {"type": "user", "timestamp": _iso(t_u2), "cwd": self.repo_dirty,
             "message": {"role": "user", "content": "Work on PROJ-101 local WIP"}},
        ])
        # 3) Ad-hoc error_fix
        t_u3 = self.now - timedelta(hours=4)
        _write_claude_jsonl(self.claude_root, pdir_clean, UUID3, [
            {"type": "user", "timestamp": _iso(t_u3), "cwd": self.repo_clean,
             "message": {"role": "user", "content": "Investigate 500 exception traceback in worker"}},
        ])
        # 4) Ad-hoc screenshot via Claude image block (even with neutral text)
        t_u4 = self.now - timedelta(hours=3)
        _write_claude_jsonl(self.claude_root, pdir_clean, UUID4, [
            {"type": "user", "timestamp": _iso(t_u4), "cwd": self.repo_clean,
             "message": {"role": "user", "content": [
                 {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}},
                 {"type": "text", "text": "Please review this"},
             ]}},
        ])
        # 5) Ad-hoc customer_obs
        t_u5 = self.now - timedelta(hours=2)
        _write_claude_jsonl(self.claude_root, pdir_clean, UUID5, [
            {"type": "user", "timestamp": _iso(t_u5), "cwd": self.repo_clean,
             "message": {"role": "user", "content": "Client shared support feedback from prod issue"}},
        ])
        # 6) Ad-hoc session (with UTF-8 and SHA-256 false positives that must NOT become Jira keys)
        t_u6 = self.now - timedelta(hours=1)
        _write_claude_jsonl(self.claude_root, pdir_clean, UUID6, [
            {"type": "user", "timestamp": _iso(t_u6), "cwd": self.repo_clean,
             "message": {"role": "user", "content": "Explain UTF-8 and SHA-256 and HTTP-2 architecture"}},
        ])

        cached_jira = [
            {
                "key": "PROJ-101",
                "summary": "Staging API rollout with token=" + SECRET_GH,
                "status": "Done",
                "statusCategory": "done",
                "url": "https://example.atlassian.net/browse/PROJ-101",
            }
        ]
        data = self._tracker().scan(days=30, jira_issues=cached_jira)
        by_sid = {it["sid"]: it for it in data["items"]}

        # 1: Jira linked, in_dev + Jira Done -> closed
        s1 = by_sid[UUID1]
        self.assertEqual(s1["jiraKeys"], ["PROJ-101"])
        self.assertIsNotNone(s1["jira"])
        self.assertEqual(s1["jira"]["key"], "PROJ-101")
        self.assertEqual(s1["jira"]["status"], "Done")
        self.assertEqual(s1["jira"]["url"], "https://example.atlassian.net/browse/PROJ-101")
        self.assertNotIn(SECRET_GH, s1["jira"]["summary"])
        self.assertIn("[redacted]", s1["jira"]["summary"])
        self.assertEqual(s1["causeType"], "jira")
        self.assertEqual(s1["causeLabel"], "Jira PROJ-101")
        self.assertTrue(s1["devDone"])
        self.assertFalse(s1["prodDone"])
        self.assertEqual(s1["ownerStatus"], "closed")

        # 2: Uncommitted + Jira Done -> stays open!
        s2 = by_sid[UUID2]
        self.assertEqual(s2["resolution"], "uncommitted")
        self.assertEqual(s2["causeType"], "jira")
        self.assertEqual(s2["ownerStatus"], "open")

        # 3..6: Ad-hoc classifications
        self.assertEqual(by_sid[UUID3]["causeType"], "error_fix")
        self.assertEqual(by_sid[UUID3]["causeLabel"], "Ad-hoc \u00b7 Error fix")
        self.assertEqual(by_sid[UUID4]["causeType"], "screenshot")
        self.assertEqual(by_sid[UUID4]["causeLabel"], "Ad-hoc \u00b7 Screenshot / UI")
        self.assertEqual(by_sid[UUID5]["causeType"], "customer_obs")
        self.assertEqual(by_sid[UUID5]["causeLabel"], "Ad-hoc \u00b7 Customer observation")
        self.assertEqual(by_sid[UUID6]["causeType"], "adhoc")
        self.assertEqual(by_sid[UUID6]["causeLabel"], "Ad-hoc \u00b7 Session")
        self.assertEqual(by_sid[UUID6]["jiraKeys"], [])
        self.assertIsNone(by_sid[UUID6]["jira"])

        self.assertEqual(data["ownerCounts"], {"closed": 1, "pending": 0, "open": 5})

    def test_repo_branch_override_and_worktree_matching(self):
        # Create a linked git worktree for my-app and clean it up afterwards
        wt_dir = os.path.join(self.tmp, "worktrees", "my-app-wt")
        _git(self.repo_main, "worktree", "add", "-b", "release", wt_dir, "feat/auth")
        try:
            t_wt = self.now - timedelta(hours=1)
            _write_claude_jsonl(self.claude_root, so.encode_claude_project(wt_dir), UUID8, [
                {"type": "user", "timestamp": _iso(t_wt), "cwd": wt_dir,
                 "message": {"role": "user", "content": "Ship release from worktree"}},
                {"type": "assistant", "timestamp": _iso(t_wt + timedelta(seconds=10)),
                 "message": {"role": "assistant", "content": [{"type": "text", "text": "commit " + self.sha_feat[:7]}]}},
            ])

            # With custom repoBranches saying prod="release", sha_feat is now in_prod!
            ocfg = config.Config({
                "outcomes": {"repoBranches": {"my-app": {"prod": "release", "dev": "develop"}}}
            }).outcomes
            data = self._tracker(repos=[self.repo_main], outcomes_cfg=ocfg).scan(days=30)
            self.assertEqual(len(data["items"]), 1)
            it = data["items"][0]
            self.assertEqual(it["repo"], "my-app")
            self.assertEqual(it["repoId"], so.repo_id_for(self.repo_main))
            self.assertEqual(it["resolution"], "in_prod")
            self.assertIn("release", it["resolutionDetail"])
        finally:
            _git(self.repo_main, "worktree", "remove", "--force", wt_dir)
            _git(self.repo_main, "branch", "-D", "release")

    def test_agy_history_and_transcript_never_opens_db(self):
        t_agy = self.t_dev
        _write_agy_history(self.agy_root, [
            {
                "display": "<ADDITIONAL_METADATA>meta</ADDITIONAL_METADATA><USER_REQUEST>Build dev endpoint with password=hunter2secret</USER_REQUEST>",
                "timestamp": _iso(t_agy - timedelta(seconds=30)),
                "workspace": "file:///" + so.normalize_path(self.repo_main).lstrip("/"),
                "conversationId": UUID1,
            }
        ])
        _write_agy_transcript(self.agy_root, "antigravity-cli", UUID1, [
            {"type": "USER_INPUT", "created_at": _iso(t_agy - timedelta(seconds=20)), "content": "fallback"},
            {"type": "PLANNER_RESPONSE", "created_at": _iso(t_agy + timedelta(seconds=5)),
             "content": "Committed [develop %s] add dev staging endpoint" % self.sha_dev[:7],
             "tool_calls": [{"name": "run_command", "args": {"Cwd": self.repo_main}}]},
            {"type": "GENERIC", "created_at": _iso(t_agy + timedelta(seconds=10)), "content": TOOL_CANARY},
        ])
        # Also test agy-ide matched via tool_calls Cwd (not in history.jsonl)
        _write_agy_transcript(self.agy_root, "antigravity-ide", UUID2, [
            {"type": "USER_INPUT", "created_at": _iso(self.t_feat - timedelta(seconds=10)),
             "content": "<USER_REQUEST>Implement OAuth in IDE</USER_REQUEST>"},
            {"type": "PLANNER_RESPONSE", "created_at": _iso(self.t_feat + timedelta(seconds=5)),
             "content": "Done commit " + self.sha_feat[:7],
             "tool_calls": [{"name": "edit_file", "args": {"Path": os.path.join(self.repo_main, "auth.py")}}]},
        ], name="transcript.jsonl")

        # Plant fake SQLite DB files that must NEVER be opened
        db_paths = [
            os.path.join(self.agy_root, "antigravity-cli", "state.db"),
            os.path.join(self.agy_root, "antigravity-cli", "state.db-wal"),
            os.path.join(self.agy_root, "antigravity-cli", "brain", UUID1, "conv.db"),
        ]
        for p in db_paths:
            with open(p, "wb") as fh:
                fh.write(b"SQLite format 3\x00" + TOOL_CANARY.encode())

        opened = []
        real_open = builtins.open

        def spy_open(file, mode="r", *a, **kw):
            opened.append((str(file), mode))
            return real_open(file, mode, *a, **kw)

        builtins.open = spy_open
        try:
            data = self._tracker().scan(days=30)
        finally:
            builtins.open = real_open

        for fname, mode in opened:
            self.assertFalse(fname.lower().endswith((".db", ".db-wal", ".db-shm")), fname)
            self.assertFalse(set(mode) & set("wa+x"), (fname, mode))

        by_sid = {it["sid"]: it for it in data["items"]}
        self.assertEqual(set(by_sid), {UUID1, UUID2})

        a1 = by_sid[UUID1]
        self.assertEqual(a1["source"], "agy-cli")
        self.assertEqual(a1["id"], "agy-cli:" + UUID1)
        self.assertEqual(a1["pdir"], "")
        self.assertEqual(a1["repo"], "my-app")
        self.assertEqual(a1["resolution"], "in_dev")
        self.assertNotIn("hunter2secret", a1["problem"])
        self.assertNotIn("ADDITIONAL_METADATA", a1["problem"])
        self.assertNotIn(TOOL_CANARY, json.dumps(data))

        a2 = by_sid[UUID2]
        self.assertEqual(a2["source"], "agy-ide")
        self.assertEqual(a2["repo"], "my-app")
        self.assertEqual(a2["resolution"], "unmerged")
        self.assertEqual(a2["problem"], "Implement OAuth in IDE")

    def test_superset_cache_slicing_and_large_chunked_transcript_parser(self):
        pdir_main = so.encode_claude_project(self.repo_main)
        # Session 1: 20 days ago (inside 30d window, outside 14d window)
        t_old = self.now - timedelta(days=20)
        _write_claude_jsonl(self.claude_root, pdir_main, UUID1, [
            {"type": "user", "timestamp": _iso(t_old), "cwd": self.repo_main,
             "message": {"role": "user", "content": "Older 20d session"}},
            {"type": "assistant", "timestamp": _iso(t_old + timedelta(seconds=10)),
             "message": {"role": "assistant", "content": [{"type": "text", "text": "commit " + self.sha_prod[:7]}]}},
        ])
        # Session 2: 2 days ago, > 260 KB file to exercise chunked fast-path parser with padding + SHA + image
        t_new = self.now - timedelta(days=2)
        pad_lines = [
            {"type": "progress", "timestamp": _iso(t_new), "payload": "x" * 4000}
            for _ in range(70)
        ]
        _write_claude_jsonl(self.claude_root, pdir_main, UUID2, [
            {"type": "user", "timestamp": _iso(t_new - timedelta(minutes=2)), "cwd": self.repo_main,
             "gitBranch": "feat/auth",
             "message": {"role": "user", "content": "Large transcript session"}},
            *pad_lines,
            {"type": "user", "timestamp": _iso(t_new - timedelta(minutes=1)), "cwd": self.repo_main,
             "message": {"role": "user", "content": [
                 {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}},
                 {"type": "tool_result", "tool_use_id": "t1",
                  "content": "[feat/auth %s] implement oauth login flow" % self.sha_feat[:7]},
             ]}},
            {"type": "assistant", "timestamp": _iso(t_new),
             "message": {"role": "assistant", "content": [{"type": "text", "text": "All done."}]}},
        ])

        tracker = self._tracker(repos=[self.repo_main])
        d30 = tracker.get(days=30)
        self.assertEqual(d30["counts"]["total"], 2)
        by_sid = {it["sid"]: it for it in d30["items"]}
        self.assertEqual(by_sid[UUID2]["resolution"], "unmerged")
        self.assertEqual(by_sid[UUID2]["commits"][0]["fullSha"], self.sha_feat)
        self.assertIn("feat/auth", by_sid[UUID2]["commits"][0]["branches"])
        self.assertEqual(by_sid[UUID2]["causeType"], "screenshot")

        # Calling get(days=14) MUST slice the fresh 30d cache in memory without calling scan() again!
        scan_calls = []
        orig_scan = tracker.scan

        def spy_scan(*a, **kw):
            scan_calls.append(1)
            return orig_scan(*a, **kw)

        tracker.scan = spy_scan
        d14 = tracker.get(days=14)
        self.assertEqual(scan_calls, [])
        self.assertEqual(d14["days"], 14)
        self.assertEqual(d14["counts"]["total"], 1)
        self.assertEqual(d14["items"][0]["sid"], UUID2)
        self.assertEqual(d14["counts"]["unmerged"], 1)
        self.assertEqual(d14["ownerCounts"], {"open": 0, "pending": 1, "closed": 0})


class _TestServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


class OutcomesHttpEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pb-outcomes-http-")
        cls.claude_root = os.path.join(cls.tmp, "claude")
        cls.agy_root = os.path.join(cls.tmp, "agy")
        cls.repo = os.path.join(cls.tmp, "demo-repo")
        os.makedirs(cls.claude_root)
        os.makedirs(cls.agy_root)
        _init_repo(cls.repo, initial_branch="main")
        now = datetime.now(timezone.utc).replace(microsecond=0)
        _commit_file(cls.repo, "base.txt", "base\n", "initial", now - timedelta(days=2))
        _git(cls.repo, "checkout", "-b", "feat/demo")
        cls.sha_feat = _commit_file(cls.repo, "feat.txt", "feat\n", "add demo feature", now - timedelta(minutes=10))
        _write_claude_jsonl(cls.claude_root, so.encode_claude_project(cls.repo), UUID1, [
            {"type": "user", "timestamp": _iso(now - timedelta(minutes=12)), "cwd": cls.repo,
             "gitBranch": "feat/demo",
             "message": {"role": "user", "content": "Add demo feature"}},
            {"type": "assistant", "timestamp": _iso(now - timedelta(minutes=9)),
             "message": {"role": "assistant", "content": [{"type": "text", "text": "[feat/demo %s] add demo feature" % cls.sha_feat[:7]}]}},
        ])

        cls._old = (serve.PROJECTS_ROOT, serve.GEMINI_ROOT, serve.REPOS, serve.CFG, serve.outcomes.extra_sessions)
        serve.PROJECTS_ROOT = cls.claude_root
        serve.GEMINI_ROOT = cls.agy_root
        serve.REPOS = [cls.repo]
        serve.CFG = config.Config({"sources": {"git": {"repos": [cls.repo]}}})
        serve.outcomes.extra_sessions = None
        serve.outcomes._resp_cache.clear()

        cls.srv = _TestServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "srv", None) is not None:
            cls.srv.shutdown()
            cls.srv.server_close()
        if getattr(cls, "thread", None) is not None:
            cls.thread.join(5)
        serve.PROJECTS_ROOT, serve.GEMINI_ROOT, serve.REPOS, serve.CFG, serve.outcomes.extra_sessions = cls._old
        serve.outcomes._resp_cache.clear()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _req(self, path, method="GET", headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = {"Host": "127.0.0.1"}
        if headers:
            hdrs.update(headers)
        c.request(method, path, headers=hdrs)
        r = c.getresponse()
        body = r.read()
        rh = {k.lower(): v for k, v in r.getheaders()}
        c.close()
        return r.status, rh, body

    def test_headers_contract_clamping_and_security(self):
        status, hdrs, body = self._req("/api/sessions/outcomes")
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get("cache-control"), "no-store")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
        self.assertIn("default-src 'none'", hdrs.get("content-security-policy", ""))

        payload = json.loads(body.decode("utf-8"))
        for key in ("generatedAt", "days", "config", "counts", "ownerCounts", "items"):
            self.assertIn(key, payload)
        self.assertEqual(payload["days"], 7)
        self.assertEqual(payload["counts"]["unmerged"], 1)
        self.assertEqual(payload["ownerCounts"], {"open": 0, "pending": 1, "closed": 0})
        self.assertEqual(len(payload["items"]), 1)
        it0 = payload["items"][0]
        for key in ("jiraKeys", "jira", "causeType", "causeLabel", "devDone", "prodDone", "ownerStatus"):
            self.assertIn(key, it0)
        self.assertFalse(it0["devDone"])
        self.assertFalse(it0["prodDone"])
        self.assertEqual(it0["ownerStatus"], "pending")

        # Clamping days param
        _, _, b_lo = self._req("/api/sessions/outcomes?days=0")
        self.assertEqual(json.loads(b_lo)["days"], 1)
        _, _, b_hi = self._req("/api/sessions/outcomes?days=999")
        self.assertEqual(json.loads(b_hi)["days"], 120)
        _, _, b_bad = self._req("/api/sessions/outcomes?days=notanint")
        self.assertEqual(json.loads(b_bad)["days"], 7)

        # Bad host and cross-site requests blocked
        s_host, _, _ = self._req("/api/sessions/outcomes", headers={"Host": "evil.example"})
        self.assertEqual(s_host, 403)
        s_orig, _, _ = self._req("/api/sessions/outcomes", headers={"Origin": "https://evil.example"})
        self.assertEqual(s_orig, 403)
        s_site, _, _ = self._req("/api/sessions/outcomes", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(s_site, 403)

        # Strictly read-only (write methods -> 405)
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            s_m, _, _ = self._req("/api/sessions/outcomes", method=method)
            self.assertEqual(s_m, 405, method)

    def test_ttl_cache_and_refresh_bypass(self):
        # Prime cache (feat/demo is unmerged)
        _, _, b1 = self._req("/api/sessions/outcomes?days=30&refresh=1")
        p1 = json.loads(b1)
        self.assertEqual(p1["items"][0]["resolution"], "unmerged")

        # Merge feat/demo into main in the underlying git repo
        _git(self.repo, "checkout", "main")
        _git(self.repo, "merge", "--ff-only", "feat/demo")

        # Without refresh=1, cached response still returns unmerged
        _, _, b_cached = self._req("/api/sessions/outcomes?days=30")
        p_cached = json.loads(b_cached)
        self.assertEqual(p_cached["items"][0]["resolution"], "unmerged")

        # With refresh=1, cache is bypassed and resolution updates to in_prod
        _, _, b_ref = self._req("/api/sessions/outcomes?days=30&refresh=1")
        p_ref = json.loads(b_ref)
        self.assertEqual(p_ref["items"][0]["resolution"], "in_prod")
        self.assertEqual(p_ref["counts"]["in_prod"], 1)


class ExtraSessionsOutcomesTests(unittest.TestCase):
    def test_grok_build_and_codex_sessions_correlate_with_git_commits(self):
        tmp = tempfile.mkdtemp(prefix="pb-extra-oc-")
        try:
            parent_ws = os.path.join(tmp, "workspace")
            repo = os.path.join(parent_ws, "my-app")
            os.makedirs(repo)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "dev@example.com")
            _git(repo, "config", "user.name", "Dev")
            now = datetime.now(timezone.utc)
            with open(os.path.join(repo, "app.py"), "w", encoding="utf-8") as f:
                f.write("print('v1')\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "feat: initial app")
            sha_prod = _git(repo, "rev-parse", "HEAD")

            # Grok Build transcript whose cwd is the parent workspace, with tool_use pointing into my-app
            grok_tr = os.path.join(tmp, "grok.jsonl")
            with open(grok_tr, "w", encoding="utf-8") as f:
                f.write(json.dumps({
                    "role": "assistant",
                    "message": {
                        "content": [
                            {"type": "tool_use", "name": "Read", "input": {"path": os.path.join(repo, "app.py")}},
                            {"type": "text", "text": "Committed [main %s] feat: initial app" % sha_prod[:7]},
                        ]
                    }
                }) + "\n")

            class _FakeExtra:
                def list_rows(self_inner):
                    return [
                        {
                            "id": "gb-session-1",
                            "source": "grok-build",
                            "project": "workspace",
                            "projectDir": "",
                            "cwd": parent_ws,
                            "gitBranch": "main",
                            "firstPrompt": "Build initial app",
                            "title": "Build initial app",
                            "startedAt": _iso(now - timedelta(minutes=5)),
                            "lastActivity": _iso(now),
                        },
                        {
                            "id": "cx-session-1",
                            "source": "codex",
                            "project": "my-app",
                            "projectDir": "",
                            "cwd": repo,
                            "gitBranch": "main",
                            "firstPrompt": "Review app.py",
                            "title": "Review app.py",
                            "startedAt": _iso(now - timedelta(minutes=3)),
                            "lastActivity": _iso(now),
                        },
                    ]

                def transcript_path(self_inner, source, sid):
                    return grok_tr if (source, sid) == ("grok-build", "gb-session-1") else None

            oc = so.SessionOutcomes(
                os.path.join(tmp, "no-claude"),
                os.path.join(tmp, "no-agy"),
                repos=[repo],
                extra_sessions=_FakeExtra(),
            )
            res = oc.scan(days=7)
            self.assertEqual(res["counts"]["total"], 2)
            by_src = {it["source"]: it for it in res["items"]}
            self.assertIn("grok-build", by_src)
            self.assertIn("codex", by_src)
            self.assertEqual(by_src["grok-build"]["repo"], "my-app")
            self.assertEqual(by_src["grok-build"]["resolution"], "in_prod")
            self.assertTrue(any(c["fullSha"] == sha_prod for c in by_src["grok-build"]["commits"]))
            self.assertEqual(by_src["codex"]["repo"], "my-app")
            self.assertEqual(by_src["codex"]["resolution"], "in_prod")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
