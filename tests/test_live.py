"""Live view feed: status rules and per-minute counts. Stdlib only."""
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from paneboard import live  # noqa: E402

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

    def test_external_terminal_joins_the_repo_it_works_in(self):
        external = [
            {"pid": 11, "name": "claude", "label": "Claude Code", "kind": "agent", "ageSecs": 5, "workRepo": "alpha-repo"},
            {"pid": 12, "name": "powershell", "label": "PowerShell", "kind": "shell", "ageSecs": 5, "workRepo": ""},
        ]
        with tempfile.TemporaryDirectory() as root:
            feed = live.LiveFeed(root, list, lambda s, n: str(s)[:n], lambda: [], lambda: external)
            d = feed.snapshot(time.time())
        terms = {t["id"]: t for t in d["terminals"]}
        self.assertEqual(terms["ext-11"]["repo"], "alpha-repo")
        self.assertEqual(terms["ext-12"]["repo"], "local terminals")

    def test_terminal_errors_are_counted_not_fatal(self):
        def boom():
            raise RuntimeError("boom")
        with tempfile.TemporaryDirectory() as root:
            feed = live.LiveFeed(root, list, lambda s, n: str(s)[:n], boom, boom)
            d = feed.snapshot(time.time())
        self.assertEqual(d["terminals"], [])
        self.assertEqual(d["skipped"], 2)

    def test_stop_reason_label_only_when_not_working(self):
        txt = [{"type": "text", "text": "API Error: 429 rate limit, secret-fabricated-detail"}]
        quiet = self.snap(txt, 600)["sessions"][0]
        self.assertEqual(quiet["stopReason"], "Rate limited, retry later")
        self.assertNotIn("secret-fabricated-detail", quiet["stopReason"])
        self.assertNotIn("stopReason", self.snap(txt, 0)["sessions"][0])
        self.assertNotIn("stopReason", self.snap([{"type": "text", "text": "All done."}], 600)["sessions"][0])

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


class StructuredAskTest(unittest.TestCase):
    def test_build_asks_keeps_header_options_and_multi(self):
        info = {"ask_questions": [
            {"question": "Pick one? " + "y" * 300, "header": "Scope", "multi": False,
             "options": ["Dev", "Prod"], "optionDetails": [{"label": "Dev", "description": "dev only"}, {"label": "Prod", "description": ""}]},
            {"question": "Which?", "header": "Tasks", "multi": True, "options": ["A"]},
        ]}
        asks = live.build_asks(info, lambda text, n: str(text)[:n])
        self.assertEqual(len(asks), 2)
        self.assertEqual(asks[0]["header"], "Scope")
        self.assertFalse(asks[0]["multi"])
        self.assertGreater(len(asks[0]["question"]), 190)  # not cut at the old 190-char limit
        self.assertEqual([o["label"] for o in asks[0]["options"]], ["Dev", "Prod"])
        self.assertEqual(asks[0]["options"][0]["description"], "dev only")
        self.assertTrue(asks[1]["multi"])
        self.assertEqual(asks[1]["options"], [{"label": "A", "description": ""}])

    DECISIONS = (
        "The board is above.\n\nDecisions I need from you\n"
        "1. T4 latency.\n   - My recommendation: retry only fast failures.\n   - Alternatives: cap at 2 attempts.\n"
        "2. Prod for #2263. Cherry-pick 844e4a6e to main, which auto-deploys prod.\n"
        "3. Bokun timeout (T5). I recommend not raising it. Do you still want it raised?\n"
        "4. Ops access for prod pm2 and heap.\n\n"
        "Not green on dev yet. The board is at C:\\board.md."
    )

    def test_plain_text_decision_list_needs_you_and_is_extracted(self):
        info = {"pending": [], "text": self.DECISIONS, "last": "reply"}
        self.assertEqual(live.status_of(30, info), "needs_you")   # recent file write must not hide it as "working"
        self.assertEqual(live.status_of(5000, info), "needs_you")
        items = live.decision_items(self.DECISIONS)
        self.assertEqual(len(items), 4)
        self.assertIn("My recommendation", items[0])
        self.assertTrue(items[1].startswith("Prod for #2263"))
        asks = live.build_asks({"ask_questions": [], "text": self.DECISIONS}, lambda t, n: str(t)[:n])
        self.assertEqual([a["header"] for a in asks], ["Decision 1", "Decision 2", "Decision 3", "Decision 4"])
        qs, _ = live.extract_questions({"ask_questions": [], "text": self.DECISIONS}, lambda t, n: str(t)[:n])
        self.assertEqual(len(qs), 4)

    def test_no_decision_heading_is_not_needs_you(self):
        info = {"pending": [], "text": "Done. All tests pass and the change is merged.", "last": "reply"}
        self.assertEqual(live.decision_items(info["text"]), [])
        self.assertNotEqual(live.status_of(5000, info), "needs_you")

    def test_build_asks_empty_and_bad_input(self):
        self.assertEqual(live.build_asks({}, lambda t, n: t), [])
        self.assertEqual(live.build_asks({"ask_questions": ["x", {"question": ""}]}, lambda t, n: t), [])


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

    def test_live_view_theme_switcher(self):
        for tok in (
            "Orbital Solar System",
            "Shipping Harbor &amp; Docks",
            "Neural Synapse Graph",
            "Metro Transit Map",
            "Mission Control Radar",
            "Hub &amp; Spokes",
            'aria-label="Live view theme"',
            'data-lv="scene"',
            "paneboard.lvScene",
            "function lvSetScene(",
            "function lvPaintHarbor(",
            "function lvPaintSynapse(",
            "function lvPaintHub(",
            "function lvHubLayout(",
            "function lvSynapseModel(",
            "sc==='synapse'",
            "id==='synapse'",
            "function lvRepoMotion(",
            "No repos in the harbor",
            "No repos in this view",
            "No repos in the network.",
            "function lvPaintMetro(",
            "function lvPaintRadar(",
            "No repos on the map.",
            "No repos on the scope.",
        ):
            self.assertIn(tok, self.html, tok)

    def test_mute_archive_planets_and_sessions_controls(self):
        for tok in ("paneboard.lvHidden", "function lvHideRepo(", "function lvUnhideRepo(",
                    "function lvHideSess(", "function lvMutedSide(", 'data-lv="hideRepo"',
                    'data-lv="hideSess"', 'data-lv="restoreAll"', "Mute planet",
                    "function lvAskBox(", "Needs your answer",
                    "const LV_THEMES={", "function lvTheme()", "lv-card-bar",
                    "Project '+hub.pct+'%", "lvActiveText(hub.act,hub.actN)"):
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

            rows = []

            class _Audit:
                def write(self, action, **kw):
                    rows.append((action, kw))

            mgr = live.LiveReplyManager(
                root, lambda s, n: str(s)[:n], runner=fake_runner, which=lambda _: "/bin/claude",
                audit=lambda: _Audit(),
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
            self.assertEqual(os.path.realpath(calls[0][3]), os.path.realpath(work))
            # audited (fail-closed, before the spawn) as a confirmed reply
            self.assertEqual([a for a, _ in rows], ["confirm"])
            self.assertEqual(rows[0][1].get("via"), "live_reply")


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


class ProjectRepoBucketsAndPolishRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "paneboard", "static", "index.html"), encoding="utf-8") as fh:
            cls.html = fh.read()

    def test_live_label_collision_and_empty_filter_hint(self):
        for tok in (
            "function lvDrawPills(",
            "function lvHideQuietLabel(",
            "function lvEmptyFilterHint(",
            "Nothing needs you right now",
        ):
            self.assertIn(tok, self.html)
        self.assertEqual(self.html.count("lvEmptyFilterHint(g,w,h,th,monoFont,rrect);"), 6)
        self.assertEqual(self.html.count("lvDrawPills(g,labels,w,h,th,monoFont,rrect);"), 2)
        self.assertIn("'OLDER PROJECTS',(L.divX+w)/2,62)", self.html)

    def test_projects_and_live_bucket_wiring(self):
        for tok in (
            "/*PR-PURE-START*/",
            "/*PR-PURE-END*/",
            "function projRepoDisp(",
            "function projRepoKey(",
            "function projCleanRepos(",
            "function projForRepo(",
            "function projAssignRepo(",
            "function lvBucketLayout(",
            "function projAllKnownRepos(",
            "function projRenderRepoPicker(",
            "pr-live-tag",
            "$('#pRepoIn').addEventListener('input'",
            'id="pRepoSel"',
            'id="pRepoIn"',
            'id="pRepoPick"',
            'data-act="editProjRepos"',
            'data-act="projRmRepo"',
            'data-act="pRepoToggle"',
            "function lvInspectHtml(",
            "Last 10 commits",
            "Contributors",
            "Connected agents",
            "No commits found in this repo.",
            "No contributors in recent history.",
            "No linked AI agent.",
            "Tokens and cost are unavailable for this commit.",
            "Tokens and cost are unavailable for this agent.",
            "function lvProjectBuckets(",
            "function lvBucketsHtml(",
            "function lvToggleProj(",
            "function lvAssignRepoProj(",
            'id="lvProjSel"',
            'data-lv-assign="proj"',
            'id="lvBuckets"',
            'data-lv="proj"',
            "lv-bgrp",
        ):
            self.assertIn(tok, self.html, tok)

    def test_ui_polish_p0_and_p1_regressions(self):
        # P0: viewport-fit=cover, sidebar .av specificity fix, no demo notifications, mobile overflow minmax(0,1fr)
        self.assertIn("viewport-fit=cover", self.html)
        self.assertIn(".user>div span{font-size:12px;color:var(--muted)}", self.html)
        self.assertNotIn(".user span{font-size:12px;color:var(--muted)}", self.html)
        notif_html = self.html[self.html.index('id="notif"'):self.html.index("</header>")]
        self.assertNotIn("Priya", notif_html)
        self.assertNotIn("Lantern Mobile", notif_html)
        self.assertIn('id="notifList"', notif_html)
        self.assertIn("grid-template-columns:minmax(0,1fr);gap:2px;font-size:12.5px;color:var(--muted);overflow-wrap:anywhere", self.html)
        self.assertIn(".oc-list{display:grid;grid-template-columns:minmax(0,1fr);", self.html)
        self.assertIn(".orq-list{display:grid;grid-template-columns:minmax(0,1fr);", self.html)
        # P0: Insights donut real 0 count + var(--muted) fill
        self.assertIn("const rawTot=counts.reduce((a,x)=>a+x.n,0),tot=rawTot||1", self.html)
        self.assertIn("fill:var(--muted)", self.html)
        # P0/P1: Live Pointer Events pan, focus rings restored, no hardcoded #9ba7cc in lvMutedSide, neutral default sidebar border
        for tok in (
            "addEventListener('pointerdown'",
            "addEventListener('pointermove'",
            "addEventListener('pointerup'",
            "addEventListener('pointercancel'",
            "addEventListener('lostpointercapture'",
            "function lvCleanNote(",
            ".lv-side.has-needs{border-color:var(--lv-side-line)}",
            ".imp-ai-sel{width:auto;max-width:100%;",
            'data-act="resetTaskFilter"',
            "tm-ks-btn",
        ):
            self.assertIn(tok, self.html, tok)
        self.assertNotIn(".lv-in:focus{outline:none", self.html)
        self.assertNotIn(".ra-in:focus{outline:none", self.html)
        self.assertNotIn("color:#9ba7cc", self.html)

    def test_project_repo_pure_helpers_in_node(self):
        import shutil
        import subprocess
        if not shutil.which("node"):
            self.skipTest("node not installed")
        pure = self.html[self.html.index("/*PR-PURE-START*/"):self.html.index("/*PR-PURE-END*/")]
        code = pure + r"""
const bad=[];const chk=(c,m)=>{if(!c)bad.push(m)};
chk(projRepoKey('paneboard-public')==='paneboard-public','plain name');
chk(projRepoKey('C:\\Repo\\paneboard-public\\.git')==='paneboard-public','windows path + .git');
chk(projRepoKey('https://github.com/org/my-app.git')==='my-app','url basename');
chk(projRepoKey('/work/alpha/_wt/feat-branch')==='alpha','worktree parent');
chk(projRepoKey('/work/beta/.worktrees/fix-1')==='beta','.worktrees parent');
chk(projRepoKey('local terminals')===''&&projRepoKey('unknown')===''&&projRepoKey('')==='','ignores sentinel names');

const cleaned=projCleanRepos(['  Paneboard-Public  ','C:\\Repo\\paneboard-public','acme/web','ACME/WEB','bad\x07repo','','unknown']);
chk(cleaned.length===3&&cleaned[0]==='Paneboard-Public'&&cleaned[1]==='acme/web'&&cleaned[2]==='bad repo','clean + dedup + control strip: '+JSON.stringify(cleaned));
const many=Array.from({length:70},(_,i)=>'repo-'+i);
chk(projCleanRepos(many).length===50,'caps at 50 repos');

const projs=[
  {id:'p_arch',name:'Old',archivedAt:'2026-01-01',repos:['paneboard-public']},
  {id:'p1',name:'Core',repos:['paneboard-public','acme/api']},
  {id:'p2',name:'Web',repos:['web-ui']}
];
chk(projForRepo(projs,'paneboard-public')?.id==='p1','matches active project and skips archived');
chk(projForRepo(projs,'C:\\Repo\\paneboard-public')?.id==='p1','matches full path by basename');
chk(projForRepo(projs,'api')?.id==='p1','matches owner/repo by basename');
chk(projForRepo(projs,'WEB-UI')?.id==='p2','case-insensitive match');
chk(projForRepo(projs,'unassigned-repo')===null,'returns null for unlinked repo');
chk(projRepoDisp('Agent%20Collaboration%20Platform')==='Agent Collaboration Platform','decodes %20 display');
chk(projRepoDisp('%E0%A4%A')==='%E0%A4%A','malformed percent fallback');
chk(projRepoKey('Agent%20Collaboration%20Platform')===projRepoKey('Agent Collaboration Platform'),'encoded and decoded keys match');

chk(projAssignRepo(projs,'paneboard-public','p2')===true,'moves repo from p1 to p2');
chk(projForRepo(projs,'paneboard-public')?.id==='p2','p2 now owns paneboard-public');
chk(!projs[1].repos.includes('paneboard-public'),'p1 no longer has paneboard-public');
chk(projs[0].repos.includes('paneboard-public'),'archived project untouched');
chk(projAssignRepo(projs,'paneboard-public','')===true,'unassigns repo');
chk(projForRepo(projs,'paneboard-public')===null,'repo is now unassigned');

const lay2=lvBucketLayout([
  {id:'p1',repos:['a','b']},
  {id:'__unassigned__',repos:['r1','r2','r3','r4','r5','r6','r7','r8','r9']}
],960,590,480,295,300,190,0.68);
chk(lay2.length===2,'2-bucket layout');
chk(lay2[1].haloRX>lay2[0].haloRX&&lay2[1].haloRY>lay2[0].haloRY,'larger bucket gets larger halo');
chk(lay2[0].bx+lay2[0].haloRX<lay2[1].bx-lay2[1].haloRX,'2-bucket halos do not overlap');
const lay3=lvBucketLayout([
  {id:'p1',repos:['a']},
  {id:'p2',repos:['b','c']},
  {id:'p3',repos:['r1','r2','r3','r4','r5','r6','r7','r8']}
],960,590,480,295,300,190,0.68);
chk(lay3.length===3&&lay3[2].haloRX>lay3[0].haloRX,'3-bucket proportional sizing');
const one=lvHotSpots(1,2,800,440,400,220);
chk(one.need[0].x===400&&one.need[0].y===220,'a single needs-you repo sits in the centre');
chk(one.work.every(p=>Math.abs(p.x-400)>100),'working repos ring the needs-you one');
chk(lvHotSpots(0,1,800,440,400,220).work[0].x===400,'a single working repo takes the centre');
const out=lvOuterLayout(Array.from({length:7},()=>({repos:['a','b','c']})),800,440,400,220);
chk(out.every(o=>Math.abs(o.bx-400)-o.haloRX>180),'quiet systems stay clear of the middle');
chk(out.every(o=>o.by-o.haloRY>=0&&o.by+o.haloRY<=440),'quiet systems stay on the canvas');
console.log(JSON.stringify(bad));
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "pr_pure.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [])

    def test_brain_vault_settings_wiring(self):
        for tok in (
            "/*BR-PURE-START*/",
            "/*BR-PURE-END*/",
            "function brainSection(",
            'id="hBrain"',
            "Brain / Knowledge Vault (Obsidian / RAG)",
            'id="brForm"',
            'id="brPath"',
            'id="brLabel"',
            'id="brKind"',
            'id="brSaveBtn"',
            'data-act="brDisconnect"',
            'id="brSearchForm"',
            'id="brQ"',
            'id="brSearchRes"',
            "calReq('GET','/api/brain')",
            "calWrite('POST','/api/brain'",
            "calWrite('DELETE','/api/brain')",
            "/api/brain/search?q=",
            "brainSection()+w4SafetySection()+ciSection()+jiSection()",
            "function oiInvalidate(",
            "oiInvalidate();",
            "Connect Obsidian / Brain vault in Settings",
            "Search vault notes in Settings",
        ):
            self.assertIn(tok, self.html, tok)

    def test_brain_vault_pure_helpers_in_node(self):
        import shutil
        import subprocess
        if not shutil.which("node"):
            self.skipTest("node not installed")
        pure = self.html[self.html.index("/*BR-PURE-START*/"):self.html.index("/*BR-PURE-END*/")]
        code = pure + r"""
const bad=[];const chk=(c,m)=>{if(!c)bad.push(m)};
chk(brCleanKind('obsidian')==='obsidian','obsidian kind');
chk(brCleanKind('MARKDOWN')==='markdown','markdown kind');
chk(brCleanKind('custom')==='custom','custom kind');
chk(brCleanKind('invalid')==='obsidian','fallback kind');
chk(brFmtBytes(0)==='0 B','0 bytes');
chk(brFmtBytes(512)==='512 B','512 bytes');
chk(brFmtBytes(2048)==='2.0 KB','2 KB');
chk(brFmtBytes(2*1024*1024)==='2.0 MB','2 MB');
chk(brFmtTag('arch')==='#arch'&&brFmtTag('##rag')==='#rag'&&brFmtTag('')==='','tag formatting');
chk(brKindBadge({configured:false}).label==='Not connected','unconfigured badge');
chk(brKindBadge({configured:true,exists:false}).label==='Path unavailable','missing path badge');
chk(brKindBadge({configured:true,exists:true,isObsidian:true}).label==='Obsidian vault','obsidian badge');
chk(brKindBadge({configured:true,exists:true,isObsidian:false}).label==='Markdown folder','markdown badge');
chk(brFmtMtime(1700000000,iso=>iso.slice(0,4))==='2023','epoch seconds mtime');
chk(brFmtMtime('2026-01-02T00:00:00Z',iso=>iso.slice(0,10))==='2026-01-02','iso mtime');
console.log(JSON.stringify(bad));
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "br_pure.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [])


class RepoInspectTests(unittest.TestCase):
    def test_author_redaction_encoding_and_path_match(self):
        self.assertEqual(live.redact_author("secret@example.com"), "redacted")
        self.assertEqual(live.redact_author("Ada <secret@example.com>"), "Ada")
        self.assertNotIn("@", live.redact_author("Ada Lovelace <secret@example.com>"))
        self.assertEqual(
            live.encode_cursor_project(r"C:\Users\sample.user\Documents\repo").lower(),
            "c-users-sample-user-documents-repo",
        )
        repo_a = os.path.join(tempfile.gettempdir(), "repo-a")
        repo_b = os.path.join(tempfile.gettempdir(), "repo-b")
        parent = tempfile.gettempdir()
        self.assertIsNone(live.match_agent_to_repo("", "", [repo_a, repo_b]))
        self.assertIsNone(live.match_agent_to_repo("repo-a", "", [repo_a, repo_b]))
        self.assertIsNone(live.match_agent_to_repo(parent, "", [repo_a, repo_b]))
        inside = live.match_agent_to_repo(os.path.join(repo_a, "sub"), "", [repo_a, repo_b])
        self.assertEqual(inside, (0, "cwd is inside this repo"))
        exact = live.match_agent_to_repo(repo_a, "", [repo_b, repo_a])
        self.assertEqual(exact[0], 1)
        self.assertEqual(exact[1], "cwd matches this repo")
        encoded = live.match_agent_to_repo("", live.encode_cursor_project(repo_b), [repo_a, repo_b])
        self.assertEqual(encoded, (1, "cursor project folder encodes this repo path"))
        # Colliding Cursor project encodings must stay unmatched rather than picking the first repo.
        col_a = os.path.join(tempfile.gettempdir(), "work", "foo", "bar")
        col_b = os.path.join(tempfile.gettempdir(), "work", "foo-bar")
        self.assertEqual(
            live.encode_cursor_project(col_a).lower(),
            live.encode_cursor_project(col_b).lower(),
        )
        self.assertIsNone(
            live.match_agent_to_repo("", live.encode_cursor_project(col_a), [col_a, col_b])
        )

    def test_usage_scan_cost_and_heuristics(self):
        self.assertEqual(live.estimate_inspect_cost(1000000, 0, 0, 0), 3.0)
        self.assertEqual(live.estimate_inspect_cost(10000, 2000, 0, 0), 0.06)
        self.assertIsNone(live.estimate_inspect_cost(0, 0, 0, 0))
        none = live.usage_from_scan(None, 0)
        self.assertIsNone(none["tokens"])
        self.assertIn("unavailable", none["tokenBasis"].lower())
        counted = live.usage_from_scan(None, 4)
        self.assertEqual(counted["tokens"], 2000)
        self.assertTrue(counted["tokensEstimated"])
        self.assertIn("500", counted["tokenBasis"])
        self.assertTrue(counted["costEstimated"])
        self.assertEqual(counted["costUsd"], live.cost_from_aggregate(2000))
        chars = live.usage_from_scan({"recorded": False, "text_chars": 40, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0}, 9)
        self.assertEqual(chars["tokens"], 10)
        self.assertIn("characters/4", chars["tokenBasis"])
        raw = "\n".join([
            json.dumps({"message": {"id": "m1", "usage": {"input_tokens": 10000, "output_tokens": 2000, "cache_read_input_tokens": 50}}}),
            json.dumps({"message": {"id": "m1", "usage": {"input_tokens": 10000, "output_tokens": 2000, "cache_read_input_tokens": 50}}}),
        ]) + "\n"
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "tail.jsonl")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(raw)
            scan = live.scan_usage_tail(path)
        self.assertEqual((scan["input"], scan["output"], scan["cache_read"]), (10000, 2000, 50))
        self.assertFalse(scan["partial"])
        recorded = live.usage_from_scan(scan, 4)
        self.assertEqual(recorded["tokens"], 12000)
        self.assertFalse(recorded["tokensEstimated"])
        self.assertTrue(recorded["costEstimated"])
        self.assertEqual(recorded["costUsd"], live.estimate_inspect_cost(10000, 2000, 50, 0))
        self.assertIn("cache read excluded", recorded["tokenBasis"])
        self.assertIn("Not measured spend", recorded["costBasis"])
        # Antigravity-style large cache_read events must not inflate active token totals.
        agy_raw = "\n".join([
            json.dumps({"step_index": 1, "usage": {"input_tokens": 500, "output_tokens": 50, "cache_read_tokens": 9000}}),
            json.dumps({"step_index": 2, "usage": {"input_tokens": 1200, "output_tokens": 300, "cache_read_tokens": 50000}}),
        ]) + "\n"
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "agy.jsonl")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(agy_raw)
            agy_scan = live.scan_usage_tail(path)
        agy_usage = live.usage_from_scan(agy_scan, 2)
        self.assertEqual(agy_usage["tokens"], 2050)
        self.assertFalse(agy_usage["tokensEstimated"])
        # A partial tail scan (> TAIL_BYTES) must be marked as an estimate.
        partial_usage = live.usage_from_scan({**agy_scan, "partial": True}, 2)
        self.assertEqual(partial_usage["tokens"], 2050)
        self.assertTrue(partial_usage["tokensEstimated"])
        self.assertIn("Partial recorded usage", partial_usage["tokenBasis"])

    def test_log_parser_shortstat(self):
        now = 1_700_000_000
        raw = "abc1234\x1fAda Lovelace\x1f1699999000\x1fAdd inspect panel\n 2 files changed, 10 insertions(+), 3 deletions(-)\n\n" \
              "def5678\x1fsecret@example.com\x1f1699998000\x1fHide the address\n"
        commits = live.parse_inspect_log(raw, now)
        self.assertEqual(len(commits), 2)
        self.assertEqual(commits[0]["sha"], "abc1234")
        self.assertEqual((commits[0]["files"], commits[0]["insertions"], commits[0]["deletions"]), (2, 10, 3))
        self.assertEqual(commits[1]["author"], "redacted")
        self.assertIsNone(commits[1]["files"])
        rows = live.contributor_rows(commits)
        self.assertEqual(rows[0]["name"], "Ada Lovelace")
        self.assertNotIn("secret@example.com", json.dumps(rows))

    def test_snapshot_links_agents_and_attributes_cost(self):
        import shutil
        if not shutil.which("git"):
            self.skipTest("git not installed")
        sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        with tempfile.TemporaryDirectory() as td:
            parent = os.path.join(td, "work")
            repo_a = os.path.join(parent, "repo-a")
            repo_b = os.path.join(parent, "repo-b")
            os.makedirs(repo_a)
            os.makedirs(os.path.join(repo_b, "sub"))
            try:
                self._git(repo_a, "init", "-b", "main")
                self._git(repo_b, "init", "-b", "main")
                self._commit(repo_a, "one.txt", "one", "Wire repo inspect")
                self._commit(repo_a, "two.txt", "two", "Show contributor rollup")
                self._commit(repo_a, "three.txt", "three", "Hide email authors", author="secret@example.com")
                self._commit(repo_b, "docs.txt", "docs", "Document fees")
            except AssertionError as exc:
                self.skipTest("git commit unavailable: %s" % exc)
            projects = os.path.join(td, "projects")
            os.makedirs(os.path.join(projects, "p"))
            stamp = datetime.now(timezone.utc).isoformat()
            usage = {"input_tokens": 10000, "output_tokens": 2000}
            rows = [
                {"type": "user", "cwd": repo_a, "message": {"content": "inspect this repo"}},
                {"type": "assistant", "timestamp": stamp, "message": {"id": "m1", "usage": usage, "content": [{"type": "text", "text": "Done."}]}},
                {"type": "assistant", "timestamp": stamp, "message": {"id": "m1", "usage": usage, "content": [{"type": "text", "text": "Done."}]}},
            ]
            with open(os.path.join(projects, "p", sid + ".jsonl"), "w", encoding="utf-8") as fh:
                fh.write("\n".join(json.dumps(r) for r in rows) + "\n")
            codex_path = os.path.join(td, "codex.jsonl")
            with open(codex_path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"role": "assistant", "message": {"content": "a" * 40}}) + "\n")

            now = time.time()

            def extra_rows():
                return [
                    {"id": "cursor1234", "source": "cursor", "cwd": "", "projectDir": live.encode_cursor_project(repo_b),
                     "title": "Refactor billing panel", "lastActivity": now, "startedAt": now - 30, "messageCount": 4},
                    {"id": "codex12345", "source": "codex", "cwd": os.path.join(repo_b, "sub"), "projectDir": "",
                     "title": "Explain the fee path", "lastActivity": now, "startedAt": now - 30, "messageCount": 0},
                    {"id": "gemini1234", "source": "gemini", "cwd": "", "projectDir": "",
                     "title": "No workspace path", "lastActivity": now, "messageCount": 9},
                    {"id": "parent1234", "source": "copilot", "cwd": parent, "projectDir": "",
                     "title": "Parent workspace", "lastActivity": now, "messageCount": 2},
                ]

            def extra_path(source, sid_):
                if source == "codex" and sid_ == "codex12345":
                    return codex_path
                return None

            feed = live.LiveFeed(
                projects, list, lambda s, n: str(s)[:n],
                extra_rows=extra_rows, repo_paths=lambda: [parent], extra_transcript_path=extra_path,
            )
            snap = feed.snapshot(now)
            blob = json.dumps(snap)
            agent_blob = json.dumps([r.get("agents") for r in snap["repos"]])
            self.assertNotIn("secret@example.com", blob)
            self.assertNotIn("hidden@example.com", blob)
            self.assertNotIn(repo_a, blob)
            self.assertNotIn("_path", blob)
            self.assertNotIn("No workspace path", agent_blob)
            self.assertNotIn("Parent workspace", agent_blob)
            by_name = {r["name"]: r for r in snap["repos"]}
            self.assertIn("repo-a", by_name)
            self.assertIn("repo-b", by_name)
            a = by_name["repo-a"]
            self.assertEqual(len(a["commits"]), 3)
            self.assertLessEqual(len(a["commits"]), 10)
            top = a["commits"][0]
            self.assertTrue(top["sha"])
            self.assertTrue(top["subject"])
            self.assertIsInstance(top["files"], int)
            self.assertGreaterEqual(top["files"], 1)
            names = {c["name"]: c["commits"] for c in a["contributors"]}
            self.assertEqual(names.get("Ada Lovelace"), 2)
            self.assertEqual(names.get("redacted"), 1)
            self.assertEqual(len(a["agents"]), 1)
            agent = a["agents"][0]
            self.assertEqual(agent["providerName"], "Claude Code")
            self.assertEqual(agent["status"], "working")
            self.assertEqual(agent["matchReason"], "cwd matches this repo")
            self.assertEqual(agent["tokens"], 12000)
            self.assertFalse(agent["tokensEstimated"])
            self.assertTrue(agent["costEstimated"])
            self.assertEqual(agent["costUsd"], 0.06)
            self.assertIn("Recorded usage", agent["tokenBasis"])
            self.assertIn("Not measured spend", agent["costBasis"])
            self.assertEqual(a["usage"]["tokens"], 12000)
            self.assertFalse(a["usage"]["tokensEstimated"])
            for commit in a["commits"]:
                self.assertEqual(commit["tokens"], 4000)
                self.assertTrue(commit["tokensEstimated"])
                self.assertIn("even split", commit["tokenBasis"])
                self.assertTrue(commit["costEstimated"])
            b = by_name["repo-b"]
            providers = sorted(agent["provider"] for agent in b["agents"])
            self.assertEqual(providers, ["codex", "cursor"])
            cursor = next(agent for agent in b["agents"] if agent["provider"] == "cursor")
            codex = next(agent for agent in b["agents"] if agent["provider"] == "codex")
            self.assertEqual(cursor["matchReason"], "cursor project folder encodes this repo path")
            self.assertEqual(cursor["tokens"], 2000)
            self.assertTrue(cursor["tokensEstimated"])
            self.assertIn("500", cursor["tokenBasis"])
            self.assertEqual(codex["matchReason"], "cwd is inside this repo")
            self.assertEqual(codex["tokens"], 10)
            self.assertTrue(codex["tokensEstimated"])
            self.assertIn("characters/4", codex["tokenBasis"])
            self.assertTrue(b["usage"]["tokensEstimated"])
            self.assertEqual(b["usage"]["tokens"], 2010)
            self.assertEqual(b["commits"][0]["tokens"], 2010)
            self.assertTrue(b["commits"][0]["tokensEstimated"])
            self.assertIn("even split", b["commits"][0]["tokenBasis"])

    def test_same_basename_repos_do_not_collapse(self):
        import shutil
        if not shutil.which("git"):
            self.skipTest("git not installed")
        with tempfile.TemporaryDirectory() as td:
            repo_work = os.path.join(td, "work", "paneboard")
            repo_src = os.path.join(td, "src", "paneboard")
            os.makedirs(repo_work)
            os.makedirs(repo_src)
            try:
                self._git(repo_work, "init", "-b", "main")
                self._git(repo_src, "init", "-b", "main")
                self._commit(repo_work, "a.txt", "work", "Work checkout commit")
                self._commit(repo_src, "b.txt", "src", "Src checkout commit")
            except AssertionError as exc:
                self.skipTest("git commit unavailable: %s" % exc)
            projects = os.path.join(td, "projects")
            os.makedirs(projects)
            now = time.time()
            feed = live.LiveFeed(
                projects, list, lambda s, n: str(s)[:n],
                repo_paths=lambda: [repo_work, repo_src],
            )
            snap = feed.snapshot(now)
            names = [r["name"] for r in snap["repos"]]
            self.assertEqual(len(names), 2)
            self.assertEqual(len(set(names)), 2)
            by_name = {r["name"]: r for r in snap["repos"]}
            self.assertIn("work/paneboard", by_name)
            self.assertIn("src/paneboard", by_name)
            self.assertEqual(by_name["work/paneboard"]["commits"][0]["subject"], "Work checkout commit")
            self.assertEqual(by_name["src/paneboard"]["commits"][0]["subject"], "Src checkout commit")

    def _git(self, cwd, *args, env_extra=None):
        import subprocess
        env = os.environ.copy()
        env.setdefault("GIT_AUTHOR_NAME", "Ada Lovelace")
        env.setdefault("GIT_AUTHOR_EMAIL", "hidden@example.com")
        env.setdefault("GIT_COMMITTER_NAME", "Ada Lovelace")
        env.setdefault("GIT_COMMITTER_EMAIL", "hidden@example.com")
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(
            ["git", "-c", "user.name=Ada Lovelace", "-c", "user.email=hidden@example.com", "-c", "commit.gpgsign=false", "-C", cwd, *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=env, timeout=20,
        )
        if proc.returncode != 0:
            raise AssertionError("git %s failed: %s %s" % (args, proc.stdout, proc.stderr))
        return proc.stdout

    def _commit(self, repo, relname, content, msg, author=None):
        full = os.path.join(repo, relname)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content + "\n")
        extra = None
        if author:
            extra = {
                "GIT_AUTHOR_NAME": author,
                "GIT_COMMITTER_NAME": author,
                "GIT_AUTHOR_EMAIL": "hidden@example.com",
                "GIT_COMMITTER_EMAIL": "hidden@example.com",
            }
        self._git(repo, "add", relname, env_extra=extra)
        self._git(repo, "commit", "-m", msg, env_extra=extra)


class AgyNeedsYouTest(unittest.TestCase):
    AID = "aaaaaaaa-1111-1111-1111-111111111111"

    def snap(self, steps, age, **row_extra):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "transcript_full.jsonl")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(json.dumps(s) for s in steps) + "\n")
            last = datetime.fromtimestamp(time.time() - age, timezone.utc).isoformat()
            row = {"id": self.AID, "source": "agy-cli", "cwd": "C:/code/demo", "firstPrompt": "(no prompt text)",
                   "lastActivity": last, "transcriptPath": path}
            row.update(row_extra)
            d = live.LiveFeed(root, lambda: [row], lambda s, n: str(s)[:n]).snapshot()
        return next(s for s in d["sessions"] if s["id"] == self.AID)

    @staticmethod
    def planner(*tools):
        return {"type": "PLANNER_RESPONSE", "status": "DONE", "source": "MODEL", "created_at": datetime.now(timezone.utc).isoformat(),
                "tool_calls": [{"name": t, "args": {}} for t in tools]}

    def test_approval_flag_overrides_age_status(self):
        steps = [self.planner("run_command")]
        self.assertEqual(self.snap(steps, 30)["status"], "working")
        self.assertEqual(self.snap(steps, 600)["status"], "dormant")
        for age in (30, 600):
            s = self.snap(steps, age, awaitingApproval=True)
            self.assertEqual((s["status"], s["stage"], s["tool"]), ("needs_you", "Waiting on you", "run_command"))
        self.assertEqual(self.snap(steps, 30, awaitingApproval="yes")["status"], "working")   # only a real True counts

    def test_pending_ask_question_is_needs_you(self):
        self.assertEqual(self.snap([self.planner("ask_question")], 30)["status"], "needs_you")
        answered = [self.planner("ask_question"), {"type": "GENERIC", "status": "DONE", "source": "MODEL", "content": "x"}]
        self.assertEqual(self.snap(answered, 30)["status"], "working")


if __name__ == "__main__":
    unittest.main()
