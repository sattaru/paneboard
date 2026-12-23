"""Tests for Leadership Wins & Delivered Value (paneboard/impact_summary.py) and onboarding discoveredRepos.

Run: python -m unittest tests.test_impact_summary -v
Stdlib only. Uses temporary git repos and synthetic transcripts; never touches user data or makes network calls.
"""
import atexit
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
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

_TEST_TMP = tempfile.mkdtemp(prefix="pb-impact-env-")
atexit.register(shutil.rmtree, _TEST_TMP, True)
os.environ.setdefault("PANEBOARD_DATA_DIR", _TEST_TMP)
os.environ.setdefault("DOCK_DATA_FILE", os.path.join(_TEST_TMP, "dock-data.local.json"))
os.environ.setdefault("DOCK_CAL_FILE", os.path.join(_TEST_TMP, "calendars.local.json"))
os.environ.setdefault("DOCK_JIRA_FILE", os.path.join(_TEST_TMP, "jira.local.json"))

from paneboard import config  # noqa: E402
from paneboard import impact_summary as imp  # noqa: E402
from paneboard import server as serve  # noqa: E402
from paneboard import session_outcomes as so  # noqa: E402

SECRET_GH = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4"
SECRET_ANT = "sk-ant-api03-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
UUID1 = "11111111-1111-1111-1111-111111111111"
UUID2 = "22222222-2222-2222-2222-222222222222"
UUID3 = "33333333-3333-3333-3333-333333333333"
UUID4 = "44444444-4444-4444-4444-444444444444"
UUID5 = "55555555-5555-5555-5555-555555555555"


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


class CategorizationAndHeadlineTests(unittest.TestCase):
    def test_all_five_business_categories(self):
        # New Features
        self.assertEqual(imp.categorize_deliverable(subject="feat(ui): add team calendar view"), "features")
        self.assertEqual(imp.categorize_deliverable(problem="Implement billing dashboard page and invoices endpoint"), "features")

        # SEO, Content & Marketing
        self.assertEqual(imp.categorize_deliverable(subject="docs: update README and onboarding walkthrough"), "marketing_seo")
        self.assertEqual(imp.categorize_deliverable(subject="feat(demo): add storyboard demo video recorder"), "marketing_seo")
        self.assertEqual(imp.categorize_deliverable(problem="Add SEO meta tags, OpenGraph og:image, sitemap and robots.txt"), "marketing_seo")
        self.assertEqual(imp.categorize_deliverable(problem="Launch newsletter growth campaign landing copy"), "marketing_seo")

        # Performance & Reliability
        self.assertEqual(imp.categorize_deliverable(subject="perf(api): reduce startup latency with response cache"), "performance")
        self.assertEqual(imp.categorize_deliverable(problem="Fix UI freeze and memory spike on large sessions"), "performance")
        self.assertEqual(imp.categorize_deliverable(problem="Improve retry stability and token budget throttling"), "performance")

        # CI/CD, DevOps & Release
        self.assertEqual(imp.categorize_deliverable(subject="ci: add GitHub Actions workflow in .github/workflows"), "cicd")
        self.assertEqual(imp.categorize_deliverable(subject="build: package zipapp bundle and pyproject installer"), "cicd")
        self.assertEqual(imp.categorize_deliverable(problem="Add Docker release pipeline and autostart script"), "cicd")

        # Security & Quality
        self.assertEqual(imp.categorize_deliverable(subject="security: harden CSP headers and CSRF token validation"), "security_quality")
        self.assertEqual(imp.categorize_deliverable(subject="fix: stop crash on malformed session payload"), "security_quality")
        self.assertEqual(imp.categorize_deliverable(subject="test: add WCAG contrast accessibility regression checks"), "security_quality")
        self.assertEqual(imp.categorize_deliverable(problem="Add audit log redaction and kill switch confirmation"), "security_quality")

        # Fallback: new capability -> features; neutral refactor -> security_quality
        self.assertEqual(imp.categorize_deliverable(problem="Introduce custom workspace switcher"), "features")
        self.assertEqual(imp.categorize_deliverable(problem="Clean up internal helper module"), "security_quality")

    def test_headline_formatting_redaction_and_path_scrub(self):
        self.assertEqual(imp.format_headline("feat(ui): add dark theme switcher"), "Add dark theme switcher")
        self.assertEqual(imp.format_headline("fix!: resolve OAuth refresh race"), "Resolve OAuth refresh race")
        self.assertEqual(imp.format_headline("[PROJ-42] SEO sitemap generator"), "SEO sitemap generator")

        # Redacts secrets and scrubs Windows/Unix full paths
        dirty = r"feat: ship token=" + SECRET_GH + r" from C:\Users\alice\secret\app.py and /Users/alice/work/main.py"
        clean = imp.format_headline(dirty, safe_fn=serve.safe_text)
        self.assertNotIn(SECRET_GH, clean)
        self.assertNotIn("alice", clean)
        self.assertNotIn("C:\\Users", clean)
        self.assertNotIn("/Users/", clean)
        self.assertIn("[redacted]", clean)
        self.assertLessEqual(len(clean), imp.HEADLINE_CLIP)

        # Long headline clipped to <= 140 chars
        long_h = imp.format_headline("feat: " + "very long description " * 20)
        self.assertLessEqual(len(long_h), imp.HEADLINE_CLIP)


class ImpactSummaryIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pb-impact-int-")
        cls.claude_root = os.path.join(cls.tmp, "claude_projects")
        cls.agy_root = os.path.join(cls.tmp, "gemini")
        cls.repo_web = os.path.join(cls.tmp, "secret-parent", "web-app")
        cls.repo_ops = os.path.join(cls.tmp, "secret-parent", "ops-kit")
        os.makedirs(cls.claude_root)
        os.makedirs(cls.agy_root)

        cls.now = datetime.now(timezone.utc).replace(microsecond=0)

        # Repo 1: web-app (main=prod, develop=dev, feat/seo=unmerged)
        _init_repo(cls.repo_web, initial_branch="main")
        cls.t_prod_feat = cls.now - timedelta(days=5)
        cls.sha_prod_feat = _commit_file(
            cls.repo_web,
            "dashboard.py",
            "x = 1\n",
            "feat(ui): PROJ-201 add executive dashboard view",
            cls.t_prod_feat,
        )
        # Direct manual commit on main (NO session transcript attached!) -> must be captured & deduplicated
        cls.t_manual_perf = cls.now - timedelta(days=4)
        cls.sha_manual_perf = _commit_file(
            cls.repo_web,
            "cache.py",
            "c = 1\n",
            "perf: speed up query cache and cut latency with token=" + SECRET_GH,
            cls.t_manual_perf,
        )

        # develop branch commit
        _git(cls.repo_web, "checkout", "-b", "develop")
        cls.t_dev_sec = cls.now - timedelta(days=3)
        cls.sha_dev_sec = _commit_file(
            cls.repo_web,
            "csp.py",
            "s = 1\n",
            "security: harden CSP headers and WCAG contrast checks",
            cls.t_dev_sec,
        )

        # unmerged feature branch commit (SEO / Marketing)
        _git(cls.repo_web, "checkout", "-b", "feat/seo-sitemap")
        cls.t_seo = cls.now - timedelta(days=2)
        cls.sha_seo = _commit_file(
            cls.repo_web,
            "sitemap.xml",
            "<urlset/>\n",
            "docs(seo): add sitemap, OpenGraph meta tags, and landing copy",
            cls.t_seo,
        )

        # Repo 2: ops-kit (main=prod) with CI/CD direct commit
        _init_repo(cls.repo_ops, initial_branch="main")
        cls.t_cicd = cls.now - timedelta(days=1)
        cls.sha_cicd = _commit_file(
            cls.repo_ops,
            ".github/workflows/release.yml",
            "name: release\n",
            "ci: add GitHub Actions zipapp release pipeline",
            cls.t_cicd,
        )

        # Sessions covering sha_prod_feat, sha_dev_sec, sha_seo, plus one open ask (no commits)
        pdir_web = so.encode_claude_project(cls.repo_web)
        _write_claude_jsonl(cls.claude_root, pdir_web, UUID1, [
            {"type": "user", "timestamp": _iso(cls.t_prod_feat - timedelta(minutes=2)), "cwd": cls.repo_web,
             "gitBranch": "main",
             "message": {"role": "user", "content": "Build PROJ-201 executive dashboard using " + SECRET_ANT + " in " + cls.repo_web}},
            {"type": "assistant", "timestamp": _iso(cls.t_prod_feat + timedelta(seconds=10)),
             "message": {"role": "assistant", "content": [{"type": "text", "text": "[main %s] feat" % cls.sha_prod_feat[:7]}]}},
        ])
        _write_claude_jsonl(cls.claude_root, pdir_web, UUID2, [
            {"type": "user", "timestamp": _iso(cls.t_dev_sec - timedelta(minutes=1)), "cwd": cls.repo_web,
             "gitBranch": "develop",
             "message": {"role": "user", "content": "Fix CSP header error and WCAG contrast bug"}},
            {"type": "assistant", "timestamp": _iso(cls.t_dev_sec + timedelta(seconds=10)),
             "message": {"role": "assistant", "content": [{"type": "text", "text": "commit " + cls.sha_dev_sec[:7]}]}},
        ])
        _write_claude_jsonl(cls.claude_root, pdir_web, UUID3, [
            {"type": "user", "timestamp": _iso(cls.t_seo - timedelta(minutes=1)), "cwd": cls.repo_web,
             "gitBranch": "feat/seo-sitemap",
             "message": {"role": "user", "content": "Add SEO sitemap and OpenGraph landing meta tags"}},
            {"type": "assistant", "timestamp": _iso(cls.t_seo + timedelta(seconds=10)),
             "message": {"role": "assistant", "content": [{"type": "text", "text": "commit " + cls.sha_seo[:7]}]}},
        ])
        # Open ask (no commits in window)
        t_open = cls.now - timedelta(hours=2)
        _write_claude_jsonl(cls.claude_root, pdir_web, UUID4, [
            {"type": "user", "timestamp": _iso(t_open), "cwd": cls.repo_web,
             "message": {"role": "user", "content": "Customer observation on mobile onboarding layout"}},
        ])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_build_dedup_categories_markdown_metrics_and_no_leaks(self):
        tracker = so.SessionOutcomes(
            self.claude_root,
            self.agy_root,
            repos=[self.repo_web, self.repo_ops],
            outcomes_cfg=config.default_outcomes(),
            safe_text=serve.safe_text,
        )
        fake_tok_eff = {
            "status": "ready",
            "claude": {
                "blocks": [{"tokens": 3_000_000}, {"tokens": 1_000_000}],
                "cache": {"overall": {"input": 200_000, "cacheRead": 724_000, "cacheCreation": 76_000, "hitRate": 0.724}},
            },
            "agy": {
                "blocks": [{"tokens": 200_000}],
                "cache": {"overall": {"input": 0, "cacheRead": 0, "cacheCreation": None, "hitRate": None}},
            },
        }
        cached_jira = [
            {
                "key": "PROJ-201",
                "summary": "Executive dashboard rollout",
                "status": "Done",
                "statusCategory": "done",
                "url": "https://example.atlassian.net/browse/PROJ-201",
            }
        ]

        summary_gen = imp.ImpactSummary(
            tracker,
            repos=[self.repo_web, self.repo_ops],
            outcomes_cfg=config.default_outcomes(),
            token_eff=fake_tok_eff,
            safe_text=serve.safe_text,
        )
        payload = summary_gen.build(days=14, jira_issues=cached_jira, now=self.now.timestamp())

        # Verify top-level schema
        for k in ("generatedAt", "days", "summary", "categories", "markdownExecutive", "markdownEngineering"):
            self.assertIn(k, payload)
        self.assertEqual(payload["days"], 14)

        # 3 commit-backed session outcomes + 2 direct manual commits (sha_manual_perf + sha_cicd) = 5
        # shareable deliverables; the no-commit open ask (UUID4) is kept in categories flagged noCommit.
        # (sha_prod_feat, sha_dev_sec, sha_seo MUST NOT be duplicated by direct commit scan!)
        s = payload["summary"]
        self.assertEqual(s["deliverables"], 5)
        self.assertEqual(s["noCommitItems"], 1)
        self.assertEqual(s["droppedItems"], 0)
        self.assertEqual(s["shippedProd"], 3)   # sha_prod_feat, sha_manual_perf, sha_cicd
        self.assertEqual(s["inDev"], 1)         # sha_dev_sec
        self.assertEqual(s["pendingMerge"], 1)  # sha_seo
        self.assertEqual(s["openAsks"], 1)      # UUID4
        self.assertEqual(s["totalTokens"], 4_200_000)
        self.assertEqual(s["cacheHitPct"], 72.4)
        self.assertEqual(s["reposCount"], 2)
        self.assertIn("5 deliverables tracked (3 shipped to prod, 1 in dev, 1 pending merge) across 2 repos.", s["headlineText"])
        self.assertIn("1 session without a commit not included.", s["headlineText"])

        # All 5 business categories populated!
        by_cat = {c["id"]: c for c in payload["categories"]}
        self.assertEqual(
            [c["id"] for c in payload["categories"]],
            ["features", "marketing_seo", "performance", "cicd", "security_quality"],
        )
        self.assertEqual(by_cat["features"]["count"], 1)
        self.assertEqual(by_cat["marketing_seo"]["count"], 2)  # sha_seo + mobile onboarding open ask (raw)
        open_ask = [it for it in by_cat["marketing_seo"]["items"] if it["noCommit"]]
        self.assertEqual(len(open_ask), 1)
        self.assertNotIn(open_ask[0]["title"], payload["markdownExecutive"])
        self.assertNotIn(open_ask[0]["title"], payload["markdownEngineering"])
        self.assertNotIn(open_ask[0]["title"], payload["markdownEli5"])
        self.assertEqual(by_cat["performance"]["count"], 1)    # direct commit sha_manual_perf
        self.assertEqual(by_cat["cicd"]["count"], 1)           # direct commit sha_cicd
        self.assertEqual(by_cat["security_quality"]["count"], 1)  # sha_dev_sec

        # Check deduplication: each short SHA appears in at most one deliverable
        all_shas = [sha for c in payload["categories"] for it in c["items"] for sha in it["commits"]]
        self.assertEqual(len(all_shas), len(set(all_shas)))
        self.assertIn(self.sha_manual_perf[:7], all_shas)
        self.assertIn(self.sha_cicd[:7], all_shas)

        # Check direct commit item fields
        perf_item = by_cat["performance"]["items"][0]
        self.assertEqual(perf_item["causeType"], "commit")
        self.assertEqual(perf_item["causeLabel"], "Direct commit")
        self.assertEqual(perf_item["resolution"], "in_prod")
        self.assertEqual(perf_item["ownerStatus"], "closed")
        self.assertEqual(perf_item["stageLabel"], "Shipped to prod")
        self.assertEqual(perf_item["repo"], "web-app")

        # Check Jira-linked session item fields
        feat_item = by_cat["features"]["items"][0]
        self.assertEqual(feat_item["jiraKey"], "PROJ-201")
        self.assertEqual(feat_item["causeType"], "jira")
        self.assertEqual(feat_item["causeLabel"], "Jira PROJ-201")
        self.assertEqual(feat_item["title"], "Add executive dashboard view")

        # Check Markdown outputs
        md_exec = payload["markdownExecutive"]
        md_eng = payload["markdownEngineering"]
        self.assertTrue(md_exec.startswith("# Weekly Leadership Wins (Last 14 days)"))
        self.assertTrue(md_eng.startswith("# Engineering Delivery Summary (Last 14 days)"))
        self.assertIn("Add executive dashboard view", md_exec)
        self.assertNotIn(self.sha_prod_feat[:7], md_exec)  # executive summary stays plain-English without raw SHAs
        self.assertIn(self.sha_prod_feat[:7], md_eng)      # engineering summary includes SHAs
        self.assertIn("`web-app`", md_eng)

        # Zero secret or full filesystem path leakage anywhere in the entire JSON payload
        blob = json.dumps(payload)
        self.assertNotIn(SECRET_GH, blob)
        self.assertNotIn(SECRET_ANT, blob)
        self.assertNotIn("secret-parent", blob)
        self.assertNotIn(self.tmp, blob)
        self.assertNotIn(self.tmp.replace("\\", "/"), blob)

    def test_warming_token_metrics_graceful_fallback(self):
        tracker = so.SessionOutcomes(self.claude_root, self.agy_root, repos=[], safe_text=serve.safe_text)
        summary_gen = imp.ImpactSummary(tracker, repos=[], token_eff=None, usage_summary=None, safe_text=serve.safe_text)
        payload = summary_gen.build(days=14, now=self.now.timestamp())
        self.assertEqual(payload["summary"]["totalTokens"], 0)
        self.assertIsNone(payload["summary"]["cacheHitPct"])


class _TestServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


class ImpactAndOnboardingHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pb-impact-http-")
        cls.claude_root = os.path.join(cls.tmp, "claude")
        cls.agy_root = os.path.join(cls.tmp, "agy")
        cls.fake_home = os.path.join(cls.tmp, "fake-user-home")
        cls.repo = os.path.join(cls.tmp, "secret-parent", "tracked-app")
        os.makedirs(cls.claude_root)
        os.makedirs(cls.agy_root)
        os.makedirs(cls.fake_home)

        _init_repo(cls.repo, initial_branch="main")
        now = datetime.now(timezone.utc).replace(microsecond=0)
        _commit_file(cls.repo, "base.txt", "base\n", "feat: launch tracked app", now - timedelta(days=2))
        _git(cls.repo, "checkout", "-b", "feat/seo-meta")
        cls.sha_feat = _commit_file(cls.repo, "seo.txt", "seo\n", "docs(seo): add OpenGraph meta tags", now - timedelta(minutes=10))
        _write_claude_jsonl(cls.claude_root, so.encode_claude_project(cls.repo), UUID1, [
            {"type": "user", "timestamp": _iso(now - timedelta(minutes=12)), "cwd": cls.repo,
             "gitBranch": "feat/seo-meta",
             "message": {"role": "user", "content": "Add OpenGraph SEO meta tags for PROJ-77"}},
            {"type": "assistant", "timestamp": _iso(now - timedelta(minutes=9)),
             "message": {"role": "assistant", "content": [{"type": "text", "text": "[feat/seo-meta %s] docs" % cls.sha_feat[:7]}]}},
        ])

        # Also create untracked repos for discoveredRepos testing:
        # 1) Claude transcript in an untracked repo
        untracked_claude = os.path.join(cls.tmp, "secret-parent", "claude-discovered-app")
        os.makedirs(untracked_claude)
        _write_claude_jsonl(cls.claude_root, so.encode_claude_project(untracked_claude), UUID2, [
            {"type": "user", "timestamp": _iso(now - timedelta(hours=1)), "cwd": untracked_claude,
             "message": {"role": "user", "content": "Hello"}},
        ])
        # 2) Claude transcript running directly in fake_home (MUST NOT leak fake-user-home!)
        _write_claude_jsonl(cls.claude_root, so.encode_claude_project(cls.fake_home), UUID3, [
            {"type": "user", "timestamp": _iso(now - timedelta(hours=1)), "cwd": cls.fake_home,
             "message": {"role": "user", "content": "Home session"}},
        ])
        # 3) agy history.jsonl workspace
        agy_hist_dir = os.path.join(cls.agy_root, "antigravity-cli")
        os.makedirs(agy_hist_dir)
        with open(os.path.join(agy_hist_dir, "history.jsonl"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "conversationId": UUID4,
                "timestamp": _iso(now - timedelta(hours=1)),
                "workspace": os.path.join(cls.tmp, "secret-parent", "agy-discovered-app"),
                "display": "hello",
            }) + "\n")
        # 4) Common workspace folders under fake_home (~/Projects/ws-repo-a, ~/code/ws-repo-b, plus non-git folder)
        for rel in ("Projects/ws-repo-a/.git", "code/ws-repo-b/.git", "Repos/tracked-app/.git"):
            os.makedirs(os.path.join(cls.fake_home, rel), exist_ok=True)
        os.makedirs(os.path.join(cls.fake_home, "Projects/not-a-git-dir"), exist_ok=True)

        cls._old = (serve.PROJECTS_ROOT, serve.GEMINI_ROOT, list(serve.REPOS), serve.CFG, serve.JIRA.cache, serve.log, serve.outcomes.extra_sessions)
        serve.log = lambda msg: None
        serve.PROJECTS_ROOT = cls.claude_root
        serve.GEMINI_ROOT = cls.agy_root
        serve.REPOS[:] = [cls.repo]
        serve.CFG = config.Config({"sources": {"git": {"repos": [cls.repo]}}})
        serve.outcomes.extra_sessions = None
        serve.JIRA.cache = {
            "items": [{
                "key": "PROJ-77",
                "summary": "SEO OpenGraph rollout",
                "status": "In Progress",
                "statusCategory": "indeterminate",
                "url": "https://example.atlassian.net/browse/PROJ-77",
            }],
            "truncated": False,
            "at": 0,
            "generatedAt": _iso(now),
        }
        serve.outcomes._resp_cache.clear()
        serve.impact._resp_cache.clear()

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
        pr, gr, repos, cfg, jcache, lg, ex_s = cls._old
        serve.PROJECTS_ROOT = pr
        serve.GEMINI_ROOT = gr
        serve.REPOS[:] = repos
        serve.CFG = cfg
        serve.JIRA.cache = jcache
        serve.log = lg
        serve.outcomes.extra_sessions = ex_s
        serve.outcomes._resp_cache.clear()
        serve.impact._resp_cache.clear()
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

    def test_impact_route_contract_security_and_refresh(self):
        # Must never call live Jira fetch
        with mock.patch.object(serve.JIRA, "issues", side_effect=AssertionError("must not call live JIRA.issues()")):
            st, hdrs, body = self._req("/api/insights/impact")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("cache-control"), "no-store")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
        self.assertIn("default-src 'none'", hdrs.get("content-security-policy", ""))

        payload = json.loads(body.decode("utf-8"))
        self.assertEqual(payload["days"], 7)
        self.assertGreaterEqual(payload["summary"]["deliverables"], 2)
        self.assertIn("# Weekly Leadership Wins (Last 7 days)", payload["markdownExecutive"])
        self.assertIn("# Engineering Delivery Summary (Last 7 days)", payload["markdownEngineering"])

        # Zero path leakage
        text = body.decode("utf-8")
        self.assertNotIn("secret-parent", text)
        self.assertNotIn(self.tmp, text)

        # Clamping & invalid days
        _, _, b_lo = self._req("/api/insights/impact?days=0")
        self.assertEqual(json.loads(b_lo)["days"], 1)
        _, _, b_hi = self._req("/api/insights/impact?days=999")
        self.assertEqual(json.loads(b_hi)["days"], 120)
        _, _, b_bad = self._req("/api/insights/impact?days=abc")
        self.assertEqual(json.loads(b_bad)["days"], 7)

        # Bad host & cross-site -> 403
        self.assertEqual(self._req("/api/insights/impact", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self._req("/api/insights/impact", headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self._req("/api/insights/impact", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)

        # Read-only: writes -> 405
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            self.assertEqual(self._req("/api/insights/impact", method=method)[0], 405, method)

        # Refresh=1 picks up merged commit
        _git(self.repo, "checkout", "main")
        _git(self.repo, "merge", "--ff-only", "feat/seo-meta")
        _, _, b_ref = self._req("/api/insights/impact?days=14&refresh=1")
        p_ref = json.loads(b_ref)
        seo_items = next(c["items"] for c in p_ref["categories"] if c["id"] == "marketing_seo")
        self.assertTrue(any(it["resolution"] == "in_prod" and it["jiraKey"] == "PROJ-77" for it in seo_items))

    def test_onboarding_discovered_repos_basenames_only_no_subproc(self):
        with mock.patch("os.path.expanduser", return_value=self.fake_home), \
                mock.patch.object(subprocess, "run", side_effect=AssertionError("must not exec")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("must not exec")):
            st, hdrs, body = self._req("/api/onboarding/status")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("cache-control"), "no-store")
        d = json.loads(body.decode("utf-8"))

        # All existing keys remain intact
        for key in ("os", "platform", "pty", "terminalsEnabled", "reposCount", "repos",
                    "discoveredRepos", "tools", "appTiles", "needsOnboarding", "bindHost"):
            self.assertIn(key, d)

        disc = d["discoveredRepos"]
        self.assertLessEqual(len(disc), 10)
        by_name = {r["name"]: r["source"] for r in disc}
        self.assertEqual(by_name.get("claude-discovered-app"), "transcript")
        self.assertEqual(by_name.get("agy-discovered-app"), "transcript")
        self.assertEqual(by_name.get("ws-repo-a"), "workspace")
        self.assertEqual(by_name.get("ws-repo-b"), "workspace")
        # Already-configured repo, non-git dir, and home directory name MUST be excluded
        self.assertNotIn("tracked-app", by_name)
        self.assertNotIn("not-a-git-dir", by_name)
        self.assertNotIn("fake-user-home", by_name)

        # Strictly basenames only, no full paths or parent directories anywhere
        for r in disc:
            self.assertEqual(set(r), {"name", "source"})
            self.assertIn(r["source"], ("transcript", "workspace"))
            self.assertNotIn("/", r["name"])
            self.assertNotIn("\\", r["name"])
        text = body.decode("utf-8")
        for leak in (self.tmp, self.tmp.replace("\\", "/"), "secret-parent", "fake-user-home"):
            self.assertNotIn(leak, text)

    def test_discovered_repos_cap_of_10(self):
        many_home = tempfile.mkdtemp(prefix="pb-disc-cap-")
        try:
            for i in range(15):
                os.makedirs(os.path.join(many_home, "Projects", "repo-%02d" % i, ".git"), exist_ok=True)
            res = serve._discover_untracked_repos([], claude_root=None, agy_root=None, home_dir=many_home)
            self.assertEqual(len(res), 10)
            self.assertTrue(all(r["source"] == "workspace" for r in res))
        finally:
            shutil.rmtree(many_home, ignore_errors=True)

    def test_ai_summary_generation_redaction_cache_and_http_csrf(self):
        sample = {
            "days": 14,
            "summary": {"deliverables": 2, "shippedProd": 1, "inDev": 1, "pendingMerge": 0, "openAsks": 0,
                        "totalTokens": 120000, "cacheHitPct": 74.5, "headlineText": "2 deliverables tracked."},
            "categories": [{
                "id": "features", "label": "New Features", "count": 1,
                "items": [{"id": "s1", "title": "Shipped dashboard", "stageLabel": "Shipped to prod",
                           "repo": "web-app", "causeLabel": "Jira PROJ-10", "commits": ["abc1234"]}],
            }],
        }
        seen_calls = []

        def fake_runner(provider, exe, prompt, timeout=65):
            seen_calls.append((provider, exe, prompt))
            return "# Leadership Summary\nShipped dashboard with token %s from C:\\Users\\alice\\secret\\repo" % SECRET_GH

        # Auto picks claude when available, redacts secrets & paths
        res = imp.generate_ai_summary(
            sample,
            provider="auto",
            style="executive",
            which_fn=lambda name: "/usr/bin/" + name if name == "claude" else None,
            runner=fake_runner,
            safe_fn=serve.safe_text,
        )
        self.assertEqual(res["provider"], "claude")
        self.assertEqual(res["style"], "executive")
        self.assertNotIn(SECRET_GH, res["markdown"])
        self.assertNotIn("C:\\Users\\alice", res["markdown"])
        self.assertIn("<path>", res["markdown"])
        self.assertEqual(len(seen_calls), 1)

        # Missing CLI raises unavailable
        with self.assertRaises(imp.AiSummaryError) as ctx:
            imp.generate_ai_summary(sample, provider="ollama", which_fn=lambda _n: None)
        self.assertEqual(ctx.exception.code, "unavailable")

        # Invalid provider raises bad_request
        with self.assertRaises(imp.AiSummaryError) as ctx2:
            imp.generate_ai_summary(sample, provider="unknown")
        self.assertEqual(ctx2.exception.code, "bad_request")

        origin = next(iter(serve.ALLOWED_ORIGINS))
        # HTTP POST /api/insights/impact/ai-summary requires CSRF token (403 without token)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            conn.request("POST", "/api/insights/impact/ai-summary",
                         body=b'{"days":14,"provider":"claude","style":"executive"}',
                         headers={"Host": "127.0.0.1", "Content-Type": "application/json",
                                  "Origin": origin, "Sec-Fetch-Site": "same-origin"})
            r_no_tok = conn.getresponse()
            r_no_tok.read()
            self.assertEqual(r_no_tok.status, 403)
        finally:
            conn.close()

        # Fetch CSRF token and call POST /api/insights/impact/ai-summary with mocked local CLI
        _, _, tok_body = self._req("/api/csrf")
        tok = json.loads(tok_body.decode("utf-8"))["token"]
        with mock.patch.object(imp.shutil, "which", side_effect=lambda name: "/usr/bin/" + name if name in ("agy", "claude") else None), \
                mock.patch.object(imp, "_default_ai_runner", side_effect=fake_runner):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
            try:
                conn.request("POST", "/api/insights/impact/ai-summary",
                             body=b'{"days":14,"provider":"auto","style":"engineering"}',
                             headers={"Host": "127.0.0.1", "Content-Type": "application/json",
                                      "Origin": origin, "Sec-Fetch-Site": "same-origin",
                                      "X-Paneboard-Token": tok})
                r_ok = conn.getresponse()
                body_ok = r_ok.read().decode("utf-8")
                self.assertEqual(r_ok.status, 200, body_ok)
                d_ok = json.loads(body_ok)
                self.assertEqual(d_ok["provider"], "claude")  # agy is detected but never run for summaries
                self.assertEqual(d_ok["style"], "engineering")
                self.assertNotIn(SECRET_GH, d_ok["markdown"])
            finally:
                conn.close()

    def test_top_impacts_approx_cost_and_auto_discover_local_repos(self):
        # Verify Top 10 ranking + approximate AI cost calculation
        sample_cats = [
            {
                "id": "features",
                "label": "New Features",
                "count": 2,
                "items": [
                    {"id": "1", "title": "Shipped multi-repo terminal launcher", "repo": "paneboard",
                     "resolution": "in_prod", "stageLabel": "Shipped to prod", "commits": ["a1", "b2"], "jiraKey": "PROJ-1", "updatedAt": "2026-12-10T01:00:00Z"},
                    {"id": "2", "title": "wip", "repo": "paneboard",
                     "resolution": "uncommitted", "stageLabel": "In progress", "commits": [], "updatedAt": "2026-12-10T02:00:00Z"},
                ],
            },
            {
                "id": "performance",
                "label": "Performance & Reliability",
                "count": 1,
                "items": [
                    {"id": "3", "title": "Cut dashboard cold load time by 10x", "repo": "web-app",
                     "resolution": "in_dev", "stageLabel": "In dev", "commits": ["c3"], "updatedAt": "2026-12-10T03:00:00Z"},
                ],
            },
        ]
        top = imp.build_top_impacts(sample_cats, limit=10)
        self.assertEqual(len(top), 2)  # the no-commit "wip" item is never a Top impact
        self.assertEqual(top[0]["rank"], 1)
        self.assertEqual(top[0]["title"], "Shipped multi-repo terminal launcher")
        self.assertEqual(top[1]["title"], "Cut dashboard cold load time by 10x")

        cost = imp._estimate_cost_usd(t_in=1_000_000, t_out=200_000, t_cr=2_000_000, t_cc=0)
        self.assertEqual(cost, 6.6)
        self.assertIsNone(imp._estimate_cost_usd(0, 0, 0, 0))

        # Verify auto_discover_local_repos finds depth-1 and depth-2 git repos and skips _wt/non-git/linked-wt/temp
        ws_tmp = tempfile.mkdtemp(prefix="pb-auto-repos-")
        try:
            os.makedirs(os.path.join(ws_tmp, "Projects", "alpha-app", ".git"), exist_ok=True)
            os.makedirs(os.path.join(ws_tmp, "Projects", "org-group", "beta-api", ".git"), exist_ok=True)
            os.makedirs(os.path.join(ws_tmp, "Projects", "_wt", "ignored-wt", ".git"), exist_ok=True)
            os.makedirs(os.path.join(ws_tmp, "Projects", "not-a-repo"), exist_ok=True)
            # Linked worktree has .git as a file, not a directory -> must be skipped to prevent duplicate scans
            linked_dir = os.path.join(ws_tmp, "Projects", "linked-wt-copy")
            os.makedirs(linked_dir, exist_ok=True)
            with open(os.path.join(linked_dir, ".git"), "w", encoding="utf-8") as fh:
                fh.write("gitdir: ../alpha-app/.git/worktrees/linked\n")
            found = serve.auto_discover_local_repos([], home_dir=ws_tmp, cap=20)
            names = [os.path.basename(p) for p in found]
            self.assertIn("alpha-app", names)
            self.assertIn("beta-api", names)
            self.assertNotIn("ignored-wt", names)
            self.assertNotIn("not-a-repo", names)
            self.assertNotIn("linked-wt-copy", names)
        finally:
            shutil.rmtree(ws_tmp, ignore_errors=True)

        # Verify scan_worktrees tolerates a failing repo without crashing healthy repos
        with mock.patch.object(serve, "REPOS", [self.repo, os.path.join(self.tmp, "missing-broken-repo")]):
            wt_res = serve.scan_worktrees()
        self.assertIn("mains", wt_res)
        self.assertEqual(len(wt_res["mains"]), 1)
        self.assertEqual(wt_res["mains"][0]["repo"], "tracked-app")

    def test_ai_auto_fallback_desktop_detection_and_error_hints(self):
        sample = {
            "days": 7,
            "summary": {"deliverables": 1, "shippedProd": 1, "inDev": 0, "pendingMerge": 0, "openAsks": 0,
                        "headlineText": "1 deliverable shipped."},
            "categories": [{"id": "features", "label": "New Features", "count": 1,
                            "items": [{"id": "1", "title": "Added desktop sync", "stageLabel": "Shipped to prod",
                                       "repo": "paneboard"}]}],
        }
        tried = []

        def fallback_runner(provider, exe, prompt, timeout=65):
            tried.append(provider)
            if provider == "llm":
                raise imp.AiSummaryError("failed", "not logged in")
            return "## Summary\nShipped desktop sync via %s" % provider

        res = imp.generate_ai_summary(
            sample,
            provider="auto",
            style="eli5",
            which_fn=lambda n: ("/usr/bin/" + n) if n in ("agent", "windsurf-agent", "codex", "llm", "ollama", "grok-build", "cursor") else None,
            runner=fallback_runner,
        )
        self.assertEqual(tried, ["llm", "ollama"])  # agent / windsurf-agent / codex are not summary-capable
        self.assertEqual(res["provider"], "ollama")
        self.assertEqual(res["style"], "eli5")

        desk = imp.detect_desktop_ai_apps(which_fn=lambda n: ("/bin/" + n) if n in ("grok-build", "windsurf") else None)
        self.assertEqual([d["id"] for d in desk], ["grok-build", "windsurf"])

        msg = imp._summarize_cli_error("codex", 1, "Error: 401 Unauthorized — not logged in with token %s" % SECRET_GH)
        self.assertIn("not signed in", msg)
        self.assertNotIn(SECRET_GH, msg)


if __name__ == "__main__":
    unittest.main()
