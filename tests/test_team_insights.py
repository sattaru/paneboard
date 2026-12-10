"""Tests for Manager & TPM Team Insights (paneboard/team_insights.py).

Run: python -m unittest tests.test_team_insights -v
Stdlib only. Uses temporary git repos and synthetic cached Jira dicts; never touches user data or network.
"""
import atexit
from datetime import datetime, timedelta, timezone
import http.client
from http.server import ThreadingHTTPServer
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

_TEST_TMP = tempfile.mkdtemp(prefix="pb-team-env-")
atexit.register(shutil.rmtree, _TEST_TMP, True)
os.environ.setdefault("PANEBOARD_DATA_DIR", _TEST_TMP)
os.environ.setdefault("DOCK_DATA_FILE", os.path.join(_TEST_TMP, "dock-data.local.json"))
os.environ.setdefault("DOCK_CAL_FILE", os.path.join(_TEST_TMP, "calendars.local.json"))
os.environ.setdefault("DOCK_JIRA_FILE", os.path.join(_TEST_TMP, "jira.local.json"))

from paneboard import config  # noqa: E402
from paneboard import server as serve  # noqa: E402
from paneboard import team_insights as ti  # noqa: E402

SECRET_GH = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
SECRET_ANT = "sk-ant-api03-" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6"
EMAIL_LEAK_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _git(cwd, *args, env_extra=None):
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Alex Rivera")
    env.setdefault("GIT_AUTHOR_EMAIL", "alex@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Alex Rivera")
    env.setdefault("GIT_COMMITTER_EMAIL", "alex@example.com")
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
    _git(path, "config", "user.name", "Alex Rivera")
    _git(path, "config", "user.email", "alex@example.com")
    _git(path, "config", "commit.gpgsign", "false")


def _commit(repo, relname, content, msg, dt_utc, author_name="Alex Rivera", author_email="alex@example.com"):
    full = os.path.join(repo, relname)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(content)
    _git(repo, "add", relname)
    iso = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    _git(
        repo,
        "commit",
        "-m",
        msg,
        env_extra={
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": author_name,
            "GIT_COMMITTER_EMAIL": author_email,
            "GIT_AUTHOR_DATE": iso,
            "GIT_COMMITTER_DATE": iso,
        },
    )
    return _git(repo, "rev-parse", "HEAD")


class TeamInsightsUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pb-team-insights-")
        self.now = datetime(2026, 12, 10, 16, 0, 0, tzinfo=timezone.utc)
        self.now_ts = self.now.timestamp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_multi_author_multi_repo_stages_categories_and_contract(self):
        repo_web = os.path.join(self.tmp, "web-app")
        repo_api = os.path.join(self.tmp, "api")
        _init_repo(repo_web, "main")
        _init_repo(repo_api, "main")

        # Old commit outside 14d window (must be ignored)
        _commit(
            repo_web,
            "old.txt",
            "old\n",
            "feat: legacy landing page",
            self.now - timedelta(days=30),
            author_name="Old Contributor",
            author_email="old@example.com",
        )

        # Alex Rivera: shipped to prod in web-app (with noreply email dedup!)
        _commit(
            repo_web,
            "feat1.py",
            "x = 1\n",
            "feat: PROJ-101 add team insights dashboard",
            self.now - timedelta(days=2),
            author_name="Alex Rivera",
            author_email="alex@example.com",
        )
        _commit(
            repo_web,
            "perf1.py",
            "x = 2\n",
            "perf: optimize git log cache latency",
            self.now - timedelta(days=1, hours=4),
            author_name="Alex Rivera",
            author_email="123456+alex@users.noreply.github.com",
        )

        # dev branch in web-app: Priya Patel in_dev commit
        _git(repo_web, "checkout", "-b", "dev")
        _commit(
            repo_web,
            "seo.html",
            "<meta />\n",
            "docs: update SEO sitemap and onboarding copy",
            self.now - timedelta(hours=18),
            author_name="Priya Patel",
            author_email="priya.patel@example.com",
        )

        # feature branch in web-app: Alex Rivera unmerged commit with Jira key in branch + subject
        _git(repo_web, "checkout", "-b", "feat/PROJ-104-export")
        _commit(
            repo_web,
            "ci.yml",
            "name: ci\n",
            "ci: PROJ-104 add release workflow pipeline",
            self.now - timedelta(hours=6),
            author_name="Alex Rivera",
            author_email="alex@example.com",
        )

        # Second repo (api): Alex Rivera prod security fix + Priya Patel prod feature
        _commit(
            repo_api,
            "auth.py",
            "ok = True\n",
            "security: harden CSRF validation and audit logging",
            self.now - timedelta(hours=10),
            author_name="Alex Rivera",
            author_email="alex@example.com",
        )
        _commit(
            repo_api,
            "billing.py",
            "bill = 1\n",
            "feat: implement team invoice endpoint",
            self.now - timedelta(hours=8),
            author_name="Priya Patel",
            author_email="priya.patel@example.com",
        )

        cached_jira = {
            "items": [
                {
                    "key": "PROJ-101",
                    "summary": "Build Manager & TPM Team Insights view",
                    "status": "In Progress",
                    "statusCategory": "indeterminate",
                    "url": "https://acme.atlassian.net/browse/PROJ-101",
                    "updated": "2026-12-10T15:00:00Z",
                }
            ]
        }

        engine = ti.TeamInsights(repos=[repo_web, repo_api], outcomes_cfg=config.default_outcomes())
        data = engine.build(days=14, jira_issues=cached_jira, now=self.now_ts)

        # Top-level contract
        self.assertEqual(set(data.keys()), {"generatedAt", "days", "summary", "members"})
        self.assertEqual(data["days"], 14)
        self.assertEqual(data["summary"]["membersCount"], 2)
        self.assertEqual(data["summary"]["totalCommits"], 6)
        self.assertEqual(data["summary"]["jiraLinkedCount"], 2)  # PROJ-101 + PROJ-104
        self.assertEqual(data["summary"]["activeReposCount"], 2)

        by_name = {m["name"]: m for m in data["members"]}
        self.assertEqual(set(by_name.keys()), {"Alex Rivera", "Priya Patel"})

        alex = by_name["Alex Rivera"]
        self.assertRegex(alex["id"], r"^m_[0-9a-f]{8}$")
        self.assertEqual(alex["handle"], "alex")
        self.assertEqual(alex["sources"], ["git", "jira"])
        self.assertEqual(alex["commitsCount"], 4)
        self.assertEqual(alex["shippedProd"], 3)
        self.assertEqual(alex["inDev"], 0)
        self.assertEqual(alex["pendingMerge"], 1)
        self.assertEqual(alex["repos"], ["web-app", "api"])
        self.assertEqual(set(alex["jiraKeys"]), {"PROJ-101", "PROJ-104"})
        self.assertEqual(len(alex["jiraIssues"]), 1)
        self.assertEqual(alex["jiraIssues"][0]["key"], "PROJ-101")
        self.assertEqual(alex["jiraIssues"][0]["statusCategory"], "indeterminate")
        self.assertEqual(alex["jiraIssues"][0]["url"], "https://acme.atlassian.net/browse/PROJ-101")
        self.assertEqual(
            alex["categories"],
            {"features": 1, "marketing_seo": 0, "performance": 1, "cicd": 1, "security_quality": 1},
        )
        self.assertEqual(len(alex["recentWins"]), 4)
        win_keys = {"title", "repo", "sha", "stageLabel", "resolution", "jiraKey", "category", "updatedAt"}
        for w in alex["recentWins"]:
            self.assertEqual(set(w.keys()), win_keys)
            self.assertEqual(len(w["sha"]), 7)
            self.assertIn(w["resolution"], ("in_prod", "in_dev", "unmerged"))
        self.assertTrue(alex["lastActiveAt"].startswith("2026-12-10T10:00:00"))

        priya = by_name["Priya Patel"]
        self.assertEqual(priya["handle"], "priya.patel")
        self.assertEqual(priya["sources"], ["git"])
        self.assertEqual(priya["commitsCount"], 2)
        self.assertEqual(priya["shippedProd"], 1)
        self.assertEqual(priya["inDev"], 1)
        self.assertEqual(priya["pendingMerge"], 0)
        self.assertEqual(priya["categories"]["features"], 1)
        self.assertEqual(priya["categories"]["marketing_seo"], 1)

    def test_jira_assignee_matching_and_jira_only_members(self):
        repo = os.path.join(self.tmp, "core-svc")
        _init_repo(repo, "main")
        _commit(
            repo,
            "a.py",
            "1\n",
            "feat: PROJ-10 add webhook dispatcher",
            self.now - timedelta(days=1),
            author_name="Alex Rivera",
            author_email="alex@company.example",
        )

        jira_issues = [
            # Matched via commit key (no assignee)
            {
                "key": "PROJ-10",
                "summary": "Webhook dispatcher",
                "status": "Done",
                "statusCategory": "done",
                "url": "https://acme.atlassian.net/browse/PROJ-10",
                "updated": "2026-12-09T12:00:00Z",
            },
            # Matched via handle assignee string ("alex")
            {
                "key": "PROJ-11",
                "summary": "Retry dead-letter queue",
                "status": "In Progress",
                "statusCategory": "indeterminate",
                "url": "https://acme.atlassian.net/browse/PROJ-11",
                "assignee": "alex",
                "updated": "2026-12-10T14:00:00Z",
            },
            # Matched via dict assignee displayName (case-insensitive)
            {
                "key": "PROJ-12",
                "summary": "Add metrics dashboard",
                "status": "To Do",
                "statusCategory": "new",
                "url": "https://acme.atlassian.net/browse/PROJ-12",
                "assignee": {"displayName": "alex rivera", "emailAddress": "alex@company.example"},
                "updated": "2026-12-10T13:00:00+0000",
            },
            # Duplicate of PROJ-10 with assignee -> must NOT duplicate on Alex
            {
                "key": "PROJ-10",
                "summary": "Webhook dispatcher",
                "status": "Done",
                "statusCategory": "done",
                "url": "https://acme.atlassian.net/browse/PROJ-10",
                "assignee": "Alex Rivera",
            },
            # Jira-only contributor (no git commits in window)
            {
                "key": "PROJ-99",
                "summary": "Finalize Q4 release checklist",
                "status": "In Progress",
                "statusCategory": "indeterminate",
                "url": "https://acme.atlassian.net/browse/PROJ-99",
                "assignee": "Jordan Kim",
                "updated": "2026-12-10T11:30:00+0000",
            },
        ]

        engine = ti.TeamInsights(repos=[repo], outcomes_cfg=config.default_outcomes())
        data = engine.build(days=14, jira_issues=jira_issues, now=self.now_ts)

        self.assertEqual(data["summary"]["membersCount"], 2)
        self.assertEqual(data["summary"]["jiraLinkedCount"], 4)

        by_name = {m["name"]: m for m in data["members"]}
        alex = by_name["Alex Rivera"]
        self.assertEqual(alex["sources"], ["git", "jira"])
        self.assertEqual(set(alex["jiraKeys"]), {"PROJ-10", "PROJ-11", "PROJ-12"})
        self.assertEqual(len(alex["jiraIssues"]), 3)

        jordan = by_name["Jordan Kim"]
        self.assertEqual(jordan["sources"], ["jira"])
        self.assertEqual(jordan["commitsCount"], 0)
        self.assertEqual(jordan["repos"], [])
        self.assertEqual(jordan["recentWins"], [])
        self.assertEqual(jordan["jiraKeys"], ["PROJ-99"])
        self.assertEqual(len(jordan["jiraIssues"]), 1)
        self.assertEqual(jordan["lastActiveAt"], "2026-12-10T11:30:00+00:00")

    def test_privacy_zero_raw_emails_paths_secrets_and_unsafe_urls(self):
        repo = os.path.join(self.tmp, "secure-repo")
        _init_repo(repo, "main")

        # Author with raw email in name + secret + Windows/Unix paths in subject
        _commit(
            repo,
            "s.py",
            "1\n",
            r"fix: PROJ-50 leak token=" + SECRET_GH
            + r" api=" + SECRET_ANT
            + r" from C:\Users\alice\private\cfg.py and /Users/alice/secrets/id_rsa for bob@secret-corp.com",
            self.now - timedelta(hours=3),
            author_name="Alice <alice.private@secret-corp.com>",
            author_email="alice.private@secret-corp.com",
        )
        # Author whose git name IS a raw email address
        _commit(
            repo,
            "s2.py",
            "2\n",
            "feat: add export from file:///Users/charlie/local.db",
            self.now - timedelta(hours=2),
            author_name="charlie.ops@internal.example.org",
            author_email="charlie.ops@internal.example.org",
        )

        jira_issues = [
            {
                "key": "PROJ-50",
                "summary": r"Rotate " + SECRET_GH + r" at C:\Users\alice\token.txt contact dave@secret-corp.com",
                "status": "In Progress",
                "statusCategory": "indeterminate",
                "url": "javascript:alert(document.domain)",
            },
            {
                "key": "PROJ-51",
                "summary": "Data URI attempt",
                "status": "To Do",
                "statusCategory": "new",
                "url": "data:text/html,<script>alert(1)</script>",
                "assignee": "eve.sec@secret-corp.com",
            },
            {
                "key": "PROJ-52",
                "summary": "File URI attempt",
                "status": "To Do",
                "statusCategory": "new",
                "url": "file:///etc/passwd",
                "assignee": "eve.sec@secret-corp.com",
            },
            {
                "key": "PROJ-53",
                "summary": "Userinfo URL attempt",
                "status": "To Do",
                "statusCategory": "new",
                "url": "https://user:pass@evil.example/browse/PROJ-53",
                "assignee": "eve.sec@secret-corp.com",
            },
            {
                "key": "PROJ-54",
                "summary": "Legit HTTPS link",
                "status": "Done",
                "statusCategory": "done",
                "url": "https://acme.atlassian.net/browse/PROJ-54",
                "assignee": "eve.sec@secret-corp.com",
            },
        ]

        engine = ti.TeamInsights(repos=[repo], outcomes_cfg=config.default_outcomes())
        data = engine.build(days=14, jira_issues=jira_issues, now=self.now_ts)
        serialized = json.dumps(data)

        # Zero raw email addresses anywhere in the entire JSON payload
        self.assertIsNone(EMAIL_LEAK_RE.search(serialized), "Leaked email in: " + serialized)
        self.assertNotIn("@secret-corp.com", serialized)
        self.assertNotIn("@internal.example.org", serialized)
        for m in data["members"]:
            self.assertNotIn("@", m["handle"])
            self.assertNotIn("@", m["name"])

        # Zero secrets or absolute filesystem paths anywhere
        self.assertNotIn(SECRET_GH, serialized)
        self.assertNotIn(SECRET_ANT, serialized)
        self.assertNotIn("C:\\Users\\alice", serialized)
        self.assertNotIn("/Users/alice", serialized)
        self.assertNotIn("/Users/charlie", serialized)
        self.assertNotIn("file://", serialized)
        self.assertNotIn(self.tmp, serialized)

        # Unsafe Jira URLs stripped to "", safe HTTPS preserved
        issues_by_key = {}
        for m in data["members"]:
            for iss in m["jiraIssues"]:
                issues_by_key[iss["key"]] = iss
        self.assertEqual(issues_by_key["PROJ-50"]["url"], "")
        self.assertEqual(issues_by_key["PROJ-51"]["url"], "")
        self.assertEqual(issues_by_key["PROJ-52"]["url"], "")
        self.assertEqual(issues_by_key["PROJ-53"]["url"], "")
        self.assertEqual(issues_by_key["PROJ-54"]["url"], "https://acme.atlassian.net/browse/PROJ-54")

    def test_recent_wins_cap_and_top_10_repo_cap(self):
        # 1) Create 12 repos and verify only top 10 most recent are scanned
        repos = []
        base_ts = self.now_ts - 5000
        for i in range(12):
            rp = os.path.join(self.tmp, "repo-%02d" % i)
            _init_repo(rp, "main")
            _commit(
                rp,
                "f.txt",
                "%d\n" % i,
                "feat: add module %02d capability" % i,
                self.now - timedelta(hours=12 - i),
                author_name="Alex Rivera",
                author_email="alex@example.com",
            )
            # Set deterministic mtime on .git/logs/HEAD so repo-02..repo-11 are the newest 10
            mt = base_ts + i * 100
            for rel in (".git/logs/HEAD", ".git/HEAD", ".git", ""):
                p = os.path.join(rp, rel) if rel else rp
                if os.path.exists(p):
                    os.utime(p, (mt, mt))
            repos.append(rp)

        # Add 10 commits in the newest repo to verify recentWins cap == 8
        for j in range(10):
            _commit(
                repos[-1],
                "win_%d.py" % j,
                "%d\n" % j,
                "feat: ship customer workflow improvement %d" % j,
                self.now - timedelta(minutes=30 - j),
                author_name="Alex Rivera",
                author_email="alex@example.com",
            )

        engine = ti.TeamInsights(repos=repos, outcomes_cfg=config.default_outcomes())
        data = engine.build(days=14, now=self.now_ts)

        self.assertEqual(data["summary"]["activeReposCount"], 10)
        alex = data["members"][0]
        self.assertEqual(len(alex["repos"]), 10)
        self.assertNotIn("repo-00", alex["repos"])
        self.assertNotIn("repo-01", alex["repos"])
        self.assertEqual(len(alex["recentWins"]), ti.MAX_RECENT_WINS)

    def test_ttl_cache_and_refresh_bypass(self):
        repo = os.path.join(self.tmp, "cache-repo")
        _init_repo(repo, "main")
        now_dt = datetime.now(timezone.utc)
        _commit(
            repo,
            "c1.py",
            "1\n",
            "feat: initial team insights feature",
            now_dt - timedelta(minutes=10),
            author_name="Alex Rivera",
            author_email="alex@example.com",
        )

        engine = ti.TeamInsights(repos=[repo], outcomes_cfg=config.default_outcomes(), ttl=60)
        first = engine.get(days=14, refresh=False)
        self.assertEqual(first["summary"]["totalCommits"], 1)

        # Add a second commit; cached get() must still return 1 commit without re-scanning
        _commit(
            repo,
            "c2.py",
            "2\n",
            "feat: second team insights feature",
            now_dt - timedelta(minutes=5),
            author_name="Alex Rivera",
            author_email="alex@example.com",
        )
        with mock.patch.object(engine, "build", wraps=engine.build) as spy:
            cached = engine.get(days=14, refresh=False)
            self.assertEqual(cached["summary"]["totalCommits"], 1)
            self.assertEqual(spy.call_count, 0)

            # refresh=True must bypass cache and see the new commit
            refreshed = engine.get(days=14, refresh=True)
            self.assertEqual(refreshed["summary"]["totalCommits"], 2)
            self.assertEqual(spy.call_count, 1)

        # Expired TTL triggers fresh build (advance clock by 120s > 60s TTL, still inside 14d window)
        future_ts = now_dt.timestamp() + 120.0
        with mock.patch.object(ti.time, "time", return_value=future_ts):
            with mock.patch.object(engine, "build", wraps=engine.build) as spy2:
                expired = engine.get(days=14, refresh=False)
                self.assertEqual(expired["summary"]["totalCommits"], 2)
                self.assertEqual(spy2.call_count, 1)

    def test_empty_repos_merge_exclusion_and_days_clamping(self):
        # Non-existent and non-git directories are skipped safely
        not_a_repo = os.path.join(self.tmp, "plain-folder")
        os.makedirs(not_a_repo, exist_ok=True)
        empty_engine = ti.TeamInsights(repos=[not_a_repo, os.path.join(self.tmp, "does-not-exist")])
        res_lo = empty_engine.build(days=0, now=self.now_ts)
        self.assertEqual(res_lo["days"], 1)
        self.assertEqual(res_lo["members"], [])
        self.assertEqual(
            res_lo["summary"],
            {"membersCount": 0, "totalCommits": 0, "jiraLinkedCount": 0, "activeReposCount": 0},
        )
        res_hi = empty_engine.build(days=999, now=self.now_ts)
        self.assertEqual(res_hi["days"], ti.MAX_DAYS)

        # Merge commits must not be double-counted (--no-merges)
        repo = os.path.join(self.tmp, "merge-repo")
        _init_repo(repo, "main")
        _commit(repo, "base.txt", "base\n", "feat: base commit for merge test", self.now - timedelta(hours=5))
        _git(repo, "checkout", "-b", "topic")
        _commit(repo, "topic.txt", "topic\n", "feat: topic branch change", self.now - timedelta(hours=4))
        _git(repo, "checkout", "main")
        _commit(repo, "main2.txt", "main2\n", "feat: parallel main change", self.now - timedelta(hours=3))
        iso = (self.now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        _git(
            repo,
            "merge",
            "--no-ff",
            "topic",
            "-m",
            "Merge branch 'topic'",
            env_extra={"GIT_AUTHOR_DATE": iso, "GIT_COMMITTER_DATE": iso},
        )

        engine = ti.TeamInsights(repos=[repo], outcomes_cfg=config.default_outcomes())
        data = engine.build(days=14, now=self.now_ts)
        self.assertEqual(data["summary"]["totalCommits"], 3)
        titles = [w["title"] for w in data["members"][0]["recentWins"]]
        self.assertFalse(any("Merge branch" in t for t in titles))


class _TestServer(ThreadingHTTPServer):
    allow_reuse_address = True


class TeamInsightsRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pb-team-route-")
        cls.repo = os.path.join(cls.tmp, "secret-parent", "team-app")
        _init_repo(cls.repo, "main")
        now = datetime.now(timezone.utc)
        _commit(
            cls.repo,
            "feat.py",
            "x = 1\n",
            "feat: PROJ-201 ship manager team insights view",
            now - timedelta(hours=4),
            author_name="Alex Rivera",
            author_email="alex.private@corp.example",
        )
        _commit(
            cls.repo,
            "sec.py",
            "y = 2\n",
            "security: redact " + SECRET_GH + " in logs",
            now - timedelta(hours=2),
            author_name="Priya Patel",
            author_email="priya@corp.example",
        )

        cls._old = (list(serve.REPOS), serve.CFG, serve.JIRA.cache, serve.log)
        serve.log = lambda msg: None
        serve.REPOS[:] = [cls.repo]
        serve.CFG = config.Config({"sources": {"git": {"repos": [cls.repo]}}})
        serve.JIRA.cache = {
            "items": [
                {
                    "key": "PROJ-201",
                    "summary": "Manager & TPM Team Insights dashboard",
                    "status": "In Progress",
                    "statusCategory": "indeterminate",
                    "url": "https://acme.atlassian.net/browse/PROJ-201",
                },
                {
                    "key": "PROJ-202",
                    "summary": "Bad URL check",
                    "status": "To Do",
                    "statusCategory": "new",
                    "url": "javascript:alert(1)",
                    "assignee": "Priya Patel",
                },
            ],
            "truncated": False,
            "at": 0,
            "generatedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        serve.team._cache.clear()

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
        repos, cfg, jcache, lg = cls._old
        serve.REPOS[:] = repos
        serve.CFG = cfg
        serve.JIRA.cache = jcache
        serve.log = lg
        serve.team._cache.clear()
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

    def test_route_contract_security_headers_and_405_on_writes(self):
        # Never calls live Jira network fetch
        with mock.patch.object(serve.JIRA, "issues", side_effect=AssertionError("must not call live JIRA.issues()")):
            st, hdrs, body = self._req("/api/team/insights?days=14&refresh=1")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("cache-control"), "no-store")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
        self.assertIn("default-src 'none'", hdrs.get("content-security-policy", ""))

        text = body.decode("utf-8")
        payload = json.loads(text)
        self.assertEqual(payload["days"], 14)
        self.assertEqual(payload["summary"]["membersCount"], 2)
        self.assertEqual(payload["summary"]["totalCommits"], 2)
        self.assertEqual(payload["summary"]["jiraLinkedCount"], 2)
        self.assertEqual(payload["summary"]["activeReposCount"], 1)

        # Privacy invariants over HTTP response
        self.assertIsNone(EMAIL_LEAK_RE.search(text))
        self.assertNotIn("@corp.example", text)
        self.assertNotIn("secret-parent", text)
        self.assertNotIn(self.tmp, text)
        self.assertNotIn(SECRET_GH, text)
        self.assertNotIn("javascript:", text)

        # Invalid & out-of-range days clamping
        _, _, b_bad = self._req("/api/team/insights?days=abc")
        self.assertEqual(json.loads(b_bad)["days"], ti.DEFAULT_DAYS)
        _, _, b_lo = self._req("/api/team/insights?days=0")
        self.assertEqual(json.loads(b_lo)["days"], 1)
        _, _, b_hi = self._req("/api/team/insights?days=999")
        self.assertEqual(json.loads(b_hi)["days"], 120)

        # Cross-origin / bad Host / Sec-Fetch-Site refused with 403
        self.assertEqual(self._req("/api/team/insights", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self._req("/api/team/insights", headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self._req("/api/team/insights", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)

        # Read-only endpoint rejects all write verbs with 405
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            self.assertEqual(self._req("/api/team/insights", method=method)[0], 405, method)

        # Refresh=1 sees a newly added commit immediately
        now = datetime.now(timezone.utc)
        _commit(
            self.repo,
            "fresh.py",
            "z = 3\n",
            "perf: cache team insights response",
            now - timedelta(minutes=2),
            author_name="Alex Rivera",
            author_email="alex.private@corp.example",
        )
        st2, _, body2 = self._req("/api/team/insights?days=14&refresh=1")
        self.assertEqual(st2, 200)
        self.assertEqual(json.loads(body2)["summary"]["totalCommits"], 3)


if __name__ == "__main__":
    unittest.main()
