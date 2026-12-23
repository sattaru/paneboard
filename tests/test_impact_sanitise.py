"""Share-safety tests for Leadership Wins (paneboard/impact_summary.py).

Run: python -m unittest tests.test_impact_sanitise -v
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from paneboard import impact_summary as imp  # noqa: E402

FAKE_A = "someone@example.com"
FAKE_B = "other.person+tag@mail.example.org"


def _cats(items, cid="security_quality", label="Security & Quality"):
    return [{"id": cid, "label": label, "count": len(items), "items": items}]


def _item(title, commits, cause="", repo="web-app", **kw):
    it = {
        "id": "x:" + title[:8], "title": title, "cause": cause, "causeLabel": "Ad-hoc",
        "repo": repo, "commits": list(commits), "noCommit": not commits,
        "resolution": "in_prod" if commits else "no_commits",
        "stageLabel": "Shipped to prod" if commits else "In progress",
        "updatedAt": "2026-12-19T00:00:00Z",
    }
    it.update(kw)
    return it


class SanitiseTextTests(unittest.TestCase):
    def test_pasted_content_block_and_stray_tags(self):
        s = imp.sanitize_share_text('Analyse <pasted_content id="ab12">secret table\nrows</pasted_content> please')
        self.assertEqual(s, "Analyse please")
        self.assertEqual(imp.sanitize_share_text("stray </pasted_content> close"), "stray close")
        # Unclosed (clipped) paste: everything after the opening tag is pasted content and is dropped.
        self.assertEqual(imp.sanitize_share_text('Work in parallel <pasted_content id="00c8"> lots of text'),
                         "Work in parallel")

    def test_box_drawing_and_block_chars(self):
        s = imp.sanitize_share_text("┌──┐ Lens │ P0 │ █▓░ done └┘")
        self.assertEqual(s, "Lens P0 done")
        for ch in s:
            self.assertFalse(0x2500 <= ord(ch) <= 0x259F)

    def test_emails_removed_including_forwarded_header(self):
        fwd = ("Analyze Begin forwarded message: From: Some Person <%s> Date: Dec 1 "
               "To: %s, mailto:%s Subject: login issue" % (FAKE_A, FAKE_B, FAKE_A))
        s = imp.sanitize_share_text(fwd)
        self.assertNotIn("@", s)
        self.assertNotIn("example", s)
        self.assertNotIn("<>", s)
        self.assertIn("Subject: login issue", s)
        self.assertEqual(imp.sanitize_share_text(FAKE_A + " can you check logs"), "can you check logs")

    def test_empty_after_clean_and_headline(self):
        self.assertEqual(imp.sanitize_share_text('<pasted_content id="1">x</pasted_content> ── ' + FAKE_A), "")
        self.assertEqual(imp.sanitize_share_text(None), "")
        self.assertEqual(imp.format_headline('<pasted_content id="1">only paste'), "Untitled update")
        self.assertNotIn("@", imp.format_headline("fix: login for " + FAKE_A + " users"))


class ConversationalDropTests(unittest.TestCase):
    def test_conversational_titles(self):
        for t in ('- Start a new session and say "resume the widget work".',
                  "Cannot reach serve.py. Run python serve.py in the folder, then press Retry.",
                  "Can you analyse system logs for the login failure",
                  "Please look into the deploy pipeline today",
                  "Run the migration script on dev now",
                  "Resume from the previous session state",
                  "Continue with the remaining items here",
                  "OK, go ahead with the plan as written", "Yes do all of them right now",
                  "Say hello to the team in the channel",
                  "ELI5", "Resume", "", "(no prompt text)", "Untitled update"):
            self.assertTrue(imp.is_conversational_title(t), t)
        for t in ("Add partner-only signup flow for localites",
                  "Okta login integration for admin portal",
                  "Continuous deployment pipeline for widgets",
                  "Runtime cache for the booking calendar"):
            self.assertFalse(imp.is_conversational_title(t), t)

    def test_prompt_only_session_dropped_but_commit_subject_kept(self):
        prompt_only = {"problem": "Can you check why the deploy is failing again", "commits": []}
        self.assertIsNone(imp._session_title(prompt_only, has_commits=False))
        empty_after_clean = {"problem": '<pasted_content id="9">big paste</pasted_content>', "commits": []}
        self.assertIsNone(imp._session_title(empty_after_clean, has_commits=False))
        # Same words as a commit subject: trusted, kept verbatim.
        commit_backed = {"problem": "whatever",
                         "commits": [{"sha": "abc1234", "subject": "Can you check deploy: retry on 502 from the API"}]}
        self.assertEqual(imp._session_title(commit_backed, has_commits=True),
                         "Can you check deploy: retry on 502 from the API")
        # Conversational prompt but real commits without a usable subject: keep the item, neutral title.
        sha_only = {"problem": "continue", "commits": [{"sha": "abc1234", "subject": ""}]}
        self.assertEqual(imp._session_title(sha_only, has_commits=True), "Repository update")
        # Jira summary is also trusted.
        jira = {"problem": "ok", "commits": [], "jira": {"summary": "Please add SSO to admin portal"}}
        self.assertEqual(imp._session_title(jira, has_commits=False), "Please add SSO to admin portal")


class RenderExclusionTests(unittest.TestCase):
    def setUp(self):
        self.cats = _cats([
            _item("Ship partner payouts dashboard", ["abc1234"],
                  cause="Asked by " + FAKE_A + ' <pasted_content id="1">table</pasted_content>'),
            _item("Investigate the flaky admin login reports", [], cause="raw prompt text"),
        ])
        self.summary = {"deliverables": 1, "shippedProd": 1, "inDev": 0, "pendingMerge": 0,
                        "openAsks": 1, "headlineText": "1 deliverable tracked."}

    def test_renders_exclude_no_commit_items(self):
        top = imp.build_top_impacts(self.cats)
        self.assertEqual([t["title"] for t in top], ["Ship partner payouts dashboard"])
        outs = [
            imp.render_markdown_eli5(7, self.summary, self.cats, top_impacts=top),
            imp.render_markdown_executive(7, self.summary, self.cats, top_impacts=top),
            imp.render_markdown_engineering(7, self.summary, self.cats),
            imp.build_ai_summary_prompt({"days": 7, "summary": self.summary, "categories": self.cats}),
            imp.build_ai_summary_prompt({"days": 7, "summary": self.summary, "categories": self.cats},
                                        style="engineering"),
        ]
        for md in outs:
            self.assertIn("Ship partner payouts dashboard", md)
            self.assertNotIn("flaky admin login", md)
            self.assertNotIn("@", md)
            self.assertNotIn("pasted_content", md)
        self.assertIn("## Security & Quality (1)", outs[1])
        self.assertIn("## Security & Quality (1)", outs[2])
        self.assertIn("#### Security & Quality (1)", outs[3])
        # Raw categories are not mutated.
        self.assertEqual(len(self.cats[0]["items"]), 2)

    def test_render_sanitises_legacy_unsanitised_titles(self):
        cats = _cats([_item("Fix login │─ for " + FAKE_B + " accounts", ["def5678"])])
        md = imp.render_markdown_engineering(7, self.summary, cats)
        self.assertIn("Fix login for accounts", md)
        self.assertNotIn("@", md)
        self.assertNotIn("│", md)


class AiOutputSanitiseTests(unittest.TestCase):
    def test_clean_ai_markdown_strips_but_keeps_structure(self):
        ai = ("# Weekly Wins\n\n"
              "## Top Impacts\n"
              "1. **Payouts dashboard** shipped (thanks %s)\n"
              "  - nested bullet keeps indent\n"
              "- Contact: <%s>\n"
              "┌──┐\n"
              "│ Lens │\n"
              '<pasted_content id="7">From: %s\nleaked line two\n</pasted_content>\n'
              "| Col | Val |\n|---|---|\n| a | 1 |\n"
              "Done." % (FAKE_A, FAKE_B, FAKE_A))
        out = imp._clean_ai_markdown(ai)
        self.assertNotIn("@", out)
        self.assertNotIn("example", out)
        self.assertNotIn("pasted_content", out)
        self.assertNotIn("leaked line two", out)
        self.assertFalse(any(0x2500 <= ord(ch) <= 0x259F for ch in out))
        lines = out.split("\n")
        self.assertEqual(lines[0], "# Weekly Wins")
        self.assertEqual(lines[1], "")
        self.assertIn("## Top Impacts", lines)
        self.assertIn("1. **Payouts dashboard** shipped (thanks", out)
        self.assertIn("  - nested bullet keeps indent", lines)
        self.assertIn("- Contact:", lines)
        self.assertIn("| Col | Val |", lines)
        self.assertIn("|---|---|", lines)
        self.assertEqual(lines[-1], "Done.")
        self.assertNotIn("\n\n\n", out)

    def test_cli_error_snippet_never_shows_paste_or_email(self):
        err = '<pasted_content id="1">\nuser %s secret body\n</pasted_content>\nboom: bad flag for %s' % (FAKE_A, FAKE_B)
        msg = imp._summarize_cli_error("claude", 2, err)
        self.assertNotIn("@", msg)
        self.assertNotIn("secret body", msg)
        self.assertIn("boom: bad flag for", msg)

    def test_sanitize_share_markdown_empty(self):
        self.assertEqual(imp.sanitize_share_markdown(None), "")
        self.assertEqual(imp.sanitize_share_markdown(FAKE_A + "\n──\n"), "")


if __name__ == "__main__":
    unittest.main()
