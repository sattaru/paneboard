"""Unit tests for paneboard.repo_insights (on-demand local repo, parent folder, and GitHub URL insights)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from paneboard import repo_insights  # noqa: E402


def _git(cwd, *args, env=None):
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    subprocess.run(
        ["git", "-C", cwd, *args],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=full_env,
    )


class RepoInsightsTest(unittest.TestCase):
    def test_parse_github_slug(self):
        self.assertEqual(repo_insights.parse_github_slug("https://github.com/octo/demo-web.git"), "octo/demo-web")
        self.assertEqual(repo_insights.parse_github_slug("git@github.com:octo/demo-web.git"), "octo/demo-web")
        self.assertEqual(repo_insights.parse_github_slug("octo/demo-web"), "octo/demo-web")
        self.assertEqual(repo_insights.parse_github_slug(r"C:\code\acme"), "")
        self.assertEqual(repo_insights.parse_github_slug("/tmp/myrepo"), "")

    def test_resolve_parent_folder_prefers_child_repo_over_ancestor(self):
        with tempfile.TemporaryDirectory() as td:
            # Ancestor repo at td, nested folder td/parent/child-repo
            _git(td, "init")
            parent = os.path.join(td, "parent")
            child = os.path.join(parent, "child-repo")
            os.makedirs(child)
            _git(child, "init")
            repos, _ = repo_insights.resolve_target(parent)
            self.assertEqual([os.path.normcase(os.path.realpath(r)) for r in repos],
                             [os.path.normcase(os.path.realpath(child))])

    def test_analyze_local_repo_merges_author_aliases_and_classifies(self):
        with tempfile.TemporaryDirectory() as td:
            repo = os.path.join(td, "demo-site")
            os.makedirs(repo)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.email", "dev@example.com")
            _git(repo, "config", "user.name", "Alice Dev")

            with open(os.path.join(repo, "index.html"), "w", encoding="utf-8") as fh:
                fh.write("<h1>Hello</h1>\n<p>Line 2</p>\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "feat(home): add landing page hero")

            _git(repo, "config", "user.name", "alice.dev")
            with open(os.path.join(repo, "index.html"), "a", encoding="utf-8") as fh:
                fh.write("<meta name='description' content='SEO'>\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "seo(meta): add meta tags for indexing")

            _git(repo, "config", "user.name", "Bob QA")
            with open(os.path.join(repo, "app.js"), "w", encoding="utf-8") as fh:
                fh.write("console.log('ok');\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "fix(nav): resolve mobile menu crash")

            res = repo_insights.analyze(repo, days=30, gh_runner=lambda _args: (1, ""))
            self.assertEqual(res["title"], "demo-site")
            self.assertEqual(res["summary"]["commits"], 3)
            self.assertEqual(res["summary"]["contributors"], 2)  # Alice Dev + alice.dev merged
            self.assertEqual(res["contributors"][0]["name"], "Alice Dev")
            self.assertEqual(res["contributors"][0]["commits"], 2)
            self.assertEqual(res["summary"]["featuresCount"], 1)
            self.assertEqual(res["summary"]["fixesCount"], 1)
            self.assertEqual(res["hotspots"][0]["file"], "index.html")
            self.assertEqual(res["hotspots"][0]["commits"], 2)

    def test_analyze_github_slug_fallback_with_mock_gh(self):
        def fake_gh(args):
            if args[0] == "api":
                return 0, json.dumps([{
                    "sha": "abcdef1234567890",
                    "commit": {"message": "feat(api): add metrics endpoint", "author": {"name": "Jane", "date": "2026-12-18T10:00:00Z"}},
                }])
            if args[0] == "pr":
                return 0, json.dumps([{"number": 7, "title": "Add metrics", "state": "MERGED", "author": {"login": "jane"}, "createdAt": "2026-12-18T09:00:00Z", "mergedAt": "2026-12-18T10:00:00Z", "baseRefName": "main"}])
            if args[0] == "run":
                return 0, json.dumps([{"name": "CI", "displayTitle": "Add metrics", "status": "completed", "conclusion": "success", "headBranch": "main", "event": "push", "createdAt": "2026-12-18T10:01:00Z"}])
            return 1, ""

        res = repo_insights.analyze("octo/demo-repo", days=30, known_repos=[], gh_runner=fake_gh)
        self.assertEqual(res["sourceMode"], "github")
        self.assertEqual(res["summary"]["commits"], 1)
        self.assertEqual(res["summary"]["checksPassed"], 1)
        self.assertEqual(res["summary"]["prsMerged"], 1)


if __name__ == "__main__":
    unittest.main()
