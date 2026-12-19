"""Live view feed: status rules and per-minute counts. Stdlib only."""
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone

from paneboard import live

SID = "11111111-2222-3333-4444-555555555555"


class LiveFeedTest(unittest.TestCase):
    def snap(self, blocks, later=0):
        stamp = datetime.now(timezone.utc).isoformat()
        usage = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 999}
        rows = [{"type": "user", "cwd": "/x/demo", "message": {"content": "do it"}}]
        rows += [{"type": "assistant", "timestamp": stamp, "message": {"id": "m1", "usage": usage, "content": [b]}} for b in blocks]
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, "p"))
            with open(os.path.join(root, "p", SID + ".jsonl"), "w", encoding="utf-8") as fh:
                fh.write("\n".join(json.dumps(r) for r in rows) + "\n{partial")
            return live.LiveFeed(root, list, lambda s, n: str(s)[:n]).snapshot(time.time() + later)

    def test_working_counts_each_message_once(self):
        tool = {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/x/a.py"}}
        d = self.snap([{"type": "text", "text": "Reading."}, tool])
        self.assertEqual((d["sessions"][0]["status"], d["sessions"][0]["repo"]), ("working", "demo"))
        self.assertEqual((d["callsPerMin"], d["tokensPerMin"], d["files"]), (1, 15, 1))
        self.assertEqual(d["sessions"][0]["fileNames"], ["a.py"])

    def test_quiet_sessions(self):
        tool = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}
        self.assertEqual(self.snap([tool], 600)["sessions"][0]["status"], "unfinished")
        self.assertEqual(self.snap([{"type": "text", "text": "Which one?"}], 600)["sessions"][0]["status"], "needs_you")
        self.assertEqual(self.snap([{"type": "text", "text": "Done."}], 600)["sessions"][0]["status"], "dormant")

    def test_managed_wrapped_and_external_terminals(self):
        now = time.time()
        managed = [
            {
                "id": "t-1", "adapter": "claude", "name": "Claude Code",
                "repoName": "/home/me/work/alpha", "status": "waiting",
                "created": now - 45, "waitingPrompt": "Approve edit?", "pid": 1001, "wrapped": False,
            },
            {
                "id": "t-2", "adapter": "wrap:pwsh", "name": "PowerShell",
                "repoName": "beta", "status": "running",
                "created": now - 10, "waitingPrompt": "", "pid": 1002, "wrapped": True,
            },
            {
                "id": "t-3", "adapter": "bash", "name": "bash",
                "repoName": "beta", "status": "error",
                "created": now - 5, "exit_code": 1, "pid": 1003, "wrapped": False,
            },
        ]
        external = [
            {"pid": 4552, "name": "claude", "label": "Claude Code", "kind": "agent", "ageSecs": 120, "title": "Claude"},
            {"pid": 7516, "name": "powershell", "label": "Windows PowerShell", "kind": "shell", "ageSecs": 300, "title": ""},
            {"pid": "bad", "name": "cmd", "label": "Ignored"},
        ]
        with tempfile.TemporaryDirectory() as root:
            feed = live.LiveFeed(root, list, lambda s, n: str(s)[:n], lambda: managed, lambda: external)
            d = feed.snapshot(now)
        terms = {t["id"]: t for t in d["terminals"]}
        self.assertEqual(set(terms), {"t-1", "t-2", "t-3", "ext-4552", "ext-7516"})
        self.assertEqual((terms["t-1"]["kind"], terms["t-1"]["status"], terms["t-1"]["repo"]), ("managed", "needs_you", "alpha"))
        self.assertEqual(terms["t-1"]["note"], "Approve edit?")
        self.assertEqual((terms["t-2"]["kind"], terms["t-2"]["status"], terms["t-2"]["repo"]), ("wrapped", "working", "beta"))
        self.assertEqual((terms["t-3"]["status"], terms["t-3"]["exitCode"]), ("unfinished", 1))
        self.assertEqual((terms["ext-4552"]["kind"], terms["ext-4552"]["procKind"], terms["ext-4552"]["repo"]), ("external", "agent", "local terminals"))
        self.assertEqual((terms["ext-7516"]["status"], terms["ext-7516"]["age"]), ("external", 300))

    def test_terminal_errors_are_counted_not_fatal(self):
        def boom():
            raise RuntimeError("boom")
        with tempfile.TemporaryDirectory() as root:
            feed = live.LiveFeed(root, list, lambda s, n: str(s)[:n], boom, boom)
            d = feed.snapshot(time.time())
        self.assertEqual(d["terminals"], [])
        self.assertEqual(d["skipped"], 2)

    def test_waiting_and_unfinished_cues_with_progress_and_repo_id(self):
        self.assertEqual(
            self.snap([{"type": "text", "text": 'Waiting on you: say "merge" to ship.'}], 600)["sessions"][0]["status"],
            "needs_you",
        )
        self.assertEqual(
            self.snap([{"type": "text", "text": 'Reply "go with that" or change any of it.'}], 600)["sessions"][0]["status"],
            "needs_you",
        )
        unfin = self.snap([{"type": "text", "text": "Nothing is committed yet. I haven't checked in a browser."}], 600)["sessions"][0]
        self.assertEqual((unfin["status"], unfin["progress"]), ("unfinished", 60))

        stamp = datetime.now(timezone.utc).isoformat()
        rows = [
            {"type": "user", "cwd": "/x/demo", "message": {"content": "ship it"}},
            {"type": "assistant", "timestamp": stamp, "message": {"id": "m1", "content": [{"type": "text", "text": "Done on branch."}]}},
        ]
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, "p"))
            with open(os.path.join(root, "p", SID + ".jsonl"), "w", encoding="utf-8") as fh:
                fh.write("\n".join(json.dumps(r) for r in rows))
            feed = live.LiveFeed(
                root, list, lambda s, n: str(s)[:n],
                outcome_map=lambda: {SID: {"status": "unmerged", "commits": 3}},
                repo_matcher=lambda cwd, name: "r1234567890" if name == "demo" else "",
            )
            s = feed.snapshot(time.time() + 600)["sessions"][0]
        self.assertEqual((s["status"], s["progress"], s["outcome"], s["commits"], s["repoId"]), ("unfinished", 75, "unmerged", 3, "r1234567890"))


class LiveUiStaticTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "paneboard", "static", "index.html"), encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_clickable_status_filters_and_distinct_repo_colors(self):
        self.assertIn('data-lv="filter"', self.html)
        self.assertIn('data-lv="clearFilter"', self.html)
        self.assertIn("function lvToggleFilter(", self.html)
        self.assertIn("function lvRepoCol(", self.html)
        self.assertIn("function rpColorSlot(", self.html)
        self.assertIn("LV_REPO_PAL=[", self.html)
        self.assertIn("const hubLabels=[],nodeLabels=[];", self.html)
        self.assertIn("const hitsRect=rc=>", self.html)

    def test_inline_browser_reply_controls_and_endpoint(self):
        self.assertIn("'/api/live/reply'", self.html)
        self.assertIn("function lvReplyBox(", self.html)
        self.assertIn("function lvSendReply(", self.html)
        self.assertIn('data-lv="sendReply"', self.html)
        self.assertIn('data-lv="qsend"', self.html)
        self.assertIn("Go do it", self.html)
        self.assertIn("tmConfirmOpen(", self.html)

    def test_mute_archive_planets_and_sessions_controls(self):
        for tok in ("paneboard.lvHidden", "function lvHideRepo(", "function lvUnhideRepo(",
                    "function lvHideSess(", "function lvMutedSide(", 'data-lv="hideRepo"',
                    'data-lv="hideSess"', 'data-lv="restoreAll"', "Mute planet",
                    "function lvAskBox(", "Needs your answer",
                    "const LV_THEMES={", "function lvTheme()", "lv-card-bar",
                    "total work"):
            self.assertIn(tok, self.html, tok)

    def test_extract_questions_and_suggestions(self):
        # 1. Structured AskUserQuestion
        qs, sugs = live.extract_questions(
            {"ask_questions": [{"question": "Deploy to prod now?", "options": ["Deploy now", "Wait 24h"]}], "text": ""},
            lambda s, n: str(s)[:n],
        )
        self.assertEqual(qs, ["Deploy to prod now?"])
        self.assertEqual(sugs, ["Deploy now", "Wait 24h"])

        # 2. Plain text numbered waiting list + quoted reply cue
        txt = (
            '**Before prod, I need your answers** 1. **Price check:** may I compare calendar prices? '
            '2. **Timing:** Do you want to wait or port now? Reply "go with that" or change any of it.'
        )
        qs2, sugs2 = live.extract_questions({"ask_questions": [], "text": txt}, lambda s, n: str(s)[:n])
        self.assertGreaterEqual(len(qs2), 2)
        self.assertIn("go with that", sugs2)

        # 3. Direct question sentence
        qs3, _ = live.extract_questions(
            {"ask_questions": [], "text": "Cleanup done. Should I check the deploys now?"},
            lambda s, n: str(s)[:n],
        )
        self.assertEqual(qs3, ["Should I check the deploys now?"])


class LiveReplyManagerTest(unittest.TestCase):
    def _make_root(self, td):
        proj = os.path.join(td, "proj")
        work = os.path.join(td, "repo")
        os.makedirs(proj)
        os.makedirs(work)
        with open(os.path.join(proj, SID + ".jsonl"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "cwd": work, "message": {"content": "hello"}}) + "\n")
        return td, work

    def test_rejects_bad_uuid_empty_and_kill_switch(self):
        with tempfile.TemporaryDirectory() as td:
            root, _ = self._make_root(td)
            mgr = live.LiveReplyManager(root, lambda s, n: str(s)[:n], which=lambda _: "/bin/claude")
            with self.assertRaises(live.LiveReplyError) as ctx:
                mgr.submit("not-a-uuid", "yes")
            self.assertEqual(ctx.exception.status, 400)
            with self.assertRaises(live.LiveReplyError) as ctx2:
                mgr.submit(SID, "   ")
            self.assertEqual(ctx2.exception.status, 400)

            killed = live.LiveReplyManager(root, lambda s, n: str(s)[:n], which=lambda _: "/bin/claude", kill_check=lambda: True)
            with self.assertRaises(live.LiveReplyError) as ctx3:
                killed.submit(SID, "yes")
            self.assertEqual(ctx3.exception.status, 403)
            self.assertEqual(ctx3.exception.code, "kill_switch")

    def test_safety_confirm_then_async_delivery_and_redaction(self):
        with tempfile.TemporaryDirectory() as td:
            root, work = self._make_root(td)
            calls = []

            def fake_runner(exe, sid, text, cwd, timeout):
                calls.append((exe, sid, text, cwd))
                return 0, "Done. Token sk-ant-api03-SECRETSECRETSECRETSECRET1234567890", ""

            mgr = live.LiveReplyManager(
                root, lambda s, n: str(s)[:n], runner=fake_runner, which=lambda _: "/bin/claude"
            )
            # Risky force-push command requires confirmation token first
            r1 = mgr.submit(SID, "git push --force origin main")
            self.assertTrue(r1.get("needs_confirm"))
            self.assertTrue(r1.get("token"))
            self.assertEqual(calls, [])

            # Redeeming confirm token queues the background reply
            r2 = mgr.submit(SID, "git push --force origin main", confirm_token=r1["token"])
            self.assertTrue(r2.get("ok"))
            self.assertTrue(r2.get("queued"))

            for _ in range(50):
                st = mgr.states().get(SID)
                if st and st.get("status") != "running":
                    break
                time.sleep(0.02)
            st = mgr.states()[SID]
            self.assertEqual(st["status"], "done")
            self.assertNotIn("SECRETSECRET", st["reply"])
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1], SID)
            self.assertEqual(calls[0][3], work)


class LiveStartupStaticTests(unittest.TestCase):
    def test_apply_theme_does_not_call_route_before_routes_init(self):
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent / "paneboard" / "static" / "index.html").read_text(
            encoding="utf-8"
        )
        start = html.index("function applyTheme(")
        end = html.index("if(themeMQ){", start)
        body = html[start:end]
        self.assertNotIn("route()", body)
        self.assertIn("lvCanvas", body)


if __name__ == "__main__":
    unittest.main()
