"""Run: python -m unittest discover -s tests -v   (from the Paneboard folder). Synthetic fixtures only, no real transcripts."""
import builtins
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
from paneboard import agy_insights as ai  # noqa: E402
from paneboard import session_insights as si  # noqa: E402

CANARY = "CANARY-9c2e41-agy-do-not-leak"
CANARY_PATH = "C:\\code\\app-frontend\\src\\CANARY-9c2e41-secret-file.js"
CID1 = "aaaaaaaa-1111-1111-1111-111111111111"
CID2 = "bbbbbbbb-2222-2222-2222-222222222222"
CID3 = "cccccccc-3333-3333-3333-333333333333"
CID4 = "dddddddd-4444-4444-4444-444444444444"


def lts(day, hh, mm, ss=0):
    """ISO UTC string (like created_at) for a LOCAL wall-clock time."""
    return datetime(day.year, day.month, day.day, hh, mm, ss).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch(day, hh, mm, ss=0):
    return datetime(day.year, day.month, day.day, hh, mm, ss).timestamp()


def user(ts):
    return {"content": CANARY, "created_at": ts, "source": "USER_EXPLICIT", "status": "DONE", "step_index": 1, "type": "USER_INPUT"}


def planner(ts, tools=(), model="agy-test-1", toks=(100, 20, 300), args=None):
    tcs = [{"name": n, "args": args or {"CommandLine": CANARY, "toolSummary": CANARY}} for n in tools]
    return {"created_at": ts, "source": "MODEL", "status": "DONE", "step_index": 2, "type": "PLANNER_RESPONSE", "model": model,
            "input_tokens": toks[0], "output_tokens": toks[1], "cache_read_tokens": toks[2], "thinking": CANARY, "tool_calls": tcs}


def generic(ts):
    return {"content": CANARY, "created_at": ts, "source": "MODEL", "status": "DONE", "step_index": 3, "type": "GENERIC"}


REPOS = ["C:/code/app-frontend", "C:/code/app-backend"]


class Base(unittest.TestCase):
    def setUp(self):
        ai.configure(REPOS)
        self.addCleanup(ai.configure, [])
        self.root = tempfile.mkdtemp(prefix="agytest-")
        self.today = datetime.now().date()
        self.d0 = self.today - timedelta(days=1)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def logs(self, folder, cid):
        p = os.path.join(self.root, folder, "brain", cid, ".system_generated", "logs")
        os.makedirs(p, exist_ok=True)
        return p

    def write(self, folder, cid, events, name="transcript_full.jsonl", tail=""):
        p = os.path.join(self.logs(folder, cid), name)
        with open(p, "w", encoding="utf-8") as f:
            for e in events:
                f.write((e if isinstance(e, str) else json.dumps(e)) + "\n")
            f.write(tail)
        return p

    def history(self, rows):
        os.makedirs(os.path.join(self.root, "antigravity-cli"), exist_ok=True)
        with open(os.path.join(self.root, "antigravity-cli", "history.jsonl"), "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def build(self, days=30):
        a = ai.AgyInsights(self.root)
        a.scan()
        return a, a.build(days, today=self.today)


class TestRepoNames(unittest.TestCase):
    def setUp(self):
        ai.configure(REPOS)
        self.addCleanup(ai.configure, [])

    def test_workspace_and_roots(self):
        f = lambda p: ai.workspace_repo(p)[0]
        self.assertEqual(f("C:/code"), "code")
        self.assertEqual(f("C:/code/"), "code")
        self.assertEqual(f("C:/code/app-frontend"), "app-frontend")
        self.assertEqual(ai.workspace_repo("C:/code/app-frontend")[1], "code")
        self.assertEqual(f("C:/code/app-frontend/src/deep"), "app-frontend")
        self.assertEqual(f("c:/CODE/App-Backend/x"), "App-Backend")
        self.assertEqual(f("C:/tools/pane-app"), "pane-app")
        self.assertEqual(f("D:/work/thing"), "thing")
        self.assertIsNone(ai.workspace_repo(""))

    def test_tool_paths(self):
        self.assertEqual(ai.repo_of("C:/code/app-backend/x.js", tool=True)[0], "app-backend")
        self.assertEqual(ai.repo_of("C:/code/notes.txt", tool=True)[0], "code")
        self.assertIsNone(ai.repo_of("C:/Users/me/.gemini/scratch/x", tool=True))
        self.assertIsNone(ai.repo_of("relative/path", tool=True))
        ai.configure([])  # no repos configured: tool paths are not credited to any repo
        self.assertIsNone(ai.repo_of("C:/code/app-backend/x.js", tool=True))

    def test_claude_dirs(self):
        c = ai.claude_repo
        self.assertEqual(c("C--code-app-frontend"), "app-frontend")
        self.assertEqual(c("C--code-Acme-AI-Platform"), "Acme-AI-Platform")
        self.assertEqual(c("c--code-Demo-V4"), "Demo-V4")
        self.assertEqual(c("C--code"), "other")
        self.assertEqual(c("C--Users-demo"), "other")
        ai.configure([])
        self.assertEqual(c("C--code-app-frontend"), "other")


class TestParsing(Base):
    def test_counts_tools_models(self):
        d = self.d0
        self.write("antigravity-cli", CID1, [
            user(lts(d, 10, 0)), planner(lts(d, 10, 1), ["read_file", "run_command", "read_file"]),
            generic(lts(d, 10, 2)), planner(lts(d, 10, 3), ["invoke_subagent"], model="agy-test-2"),
            user(lts(d, 10, 5)), planner(lts(d, 10, 6), ["run_command"])])
        _, r = self.build()
        t = r["totals"]
        self.assertEqual((t["conversations"], t["userTurns"], t["assistantTurns"], t["toolCalls"], t["subagents"]), (1, 2, 3, 5, 1))
        self.assertEqual({x["name"]: x["count"] for x in r["tools"]}, {"read_file": 2, "run_command": 2, "invoke_subagent": 1})
        self.assertEqual({m["model"] for m in r["models"]}, {"agy-test-1", "agy-test-2"})
        m1 = [m for m in r["models"] if m["model"] == "agy-test-1"][0]
        self.assertEqual((m1["inputTokens"], m1["outputTokens"], m1["cacheReadTokens"]), (200, 40, 600))
        self.assertEqual(r["sources"][0]["source"], "agy-cli")
        self.assertEqual(r["byHour"][10], 2)
        self.assertEqual(r["byWeekday"][d.weekday()], 2)
        self.assertEqual(r["perDay"][-2]["userTurns"], 2)
        self.assertEqual(r["longest"][0]["id"], "aaaaaaaa")

    def test_active_time_gap_rule(self):
        d = self.d0
        # gaps: 10 min (counted), 40 min (idle), 20 min (counted) => 30 min
        self.write("antigravity-cli", CID1, [user(lts(d, 9, 0)), generic(lts(d, 9, 10)), generic(lts(d, 9, 50)), generic(lts(d, 10, 10))])
        _, r = self.build()
        self.assertEqual(r["totals"]["estActiveMinutes"], 30.0)

    def test_ms_and_seconds_epoch(self):
        self.assertAlmostEqual(ai.parse_ts(1796279933162), 1796279933.162, 3)
        self.assertAlmostEqual(ai.parse_ts(1796279933), 1796279933.0, 3)
        self.assertAlmostEqual(ai.parse_ts("1796279933162"), 1796279933.162, 3)
        self.assertIsNone(ai.parse_ts(None))
        self.assertIsNone(ai.parse_ts("nope"))
        self.assertIsNone(ai.parse_ts(True))
        d = self.d0
        self.write("antigravity-cli", CID1, [dict(user(None), created_at=int(epoch(d, 8, 0) * 1000)),
                                              dict(generic(None), created_at=int(epoch(d, 8, 5)))])
        _, r = self.build()
        self.assertEqual(r["totals"]["userTurns"], 1)
        self.assertEqual(r["totals"]["estActiveMinutes"], 5.0)

    def test_partial_last_line_and_unknown_types(self):
        d = self.d0
        self.write("antigravity-cli", CID1, [
            user(lts(d, 11, 0)), "not json at all", "[1,2,3]", '"str"', json.dumps({"type": "BRAND_NEW", "created_at": lts(d, 11, 2)}),
            json.dumps({"no": "timestamp", "type": "USER_INPUT"}), json.dumps({"type": "USER_INPUT", "created_at": "garbage"}),
            planner(lts(d, 11, 3), [CANARY * 1 if False else "run_command"])], tail='{"type": "USER_INPUT", "created_at": "' + lts(d, 11, 4)[:10])
        _, r = self.build()
        self.assertEqual((r["totals"]["userTurns"], r["totals"]["assistantTurns"], r["totals"]["toolCalls"]), (1, 1, 1))

    def test_prefers_full_and_skips_chunks_and_db(self):
        d = self.d0
        self.write("antigravity-cli", CID1, [user(lts(d, 9, 0))], name="transcript.jsonl")
        self.write("antigravity-cli", CID1, [user(lts(d, 9, 0)), user(lts(d, 9, 1))], name="transcript_full.jsonl")
        os.makedirs(os.path.join(self.logs("antigravity-cli", CID1), "chunks", "transcript_full"))
        with open(os.path.join(self.logs("antigravity-cli", CID1), "chunks", "transcript_full", "00000000.jsonl"), "w") as f:
            f.write(json.dumps(user(lts(d, 9, 2))) + "\n")
        conv = os.path.join(self.root, "antigravity-cli", "conversations")
        os.makedirs(conv)
        for n in ("x.db", "x.db-wal", "x.db-shm"):
            with open(os.path.join(conv, n), "wb") as f:
                f.write(CANARY.encode())
        with open(os.path.join(self.root, "antigravity-cli", "conversation_summaries.db"), "wb") as f:
            f.write(CANARY.encode())
        opened = []
        real = builtins.open

        def spy(file, *a, **k):
            opened.append(str(file))
            return real(file, *a, **k)
        builtins.open = spy
        try:
            _, r = self.build()
        finally:
            builtins.open = real
        self.assertEqual(r["totals"]["userTurns"], 2)
        self.assertEqual(r["totals"]["conversations"], 1)
        bad = [p for p in opened if ".db" in p or "chunks" in p or p.endswith("transcript.jsonl")]
        self.assertEqual(bad, [])

    def test_fallback_to_transcript_jsonl(self):
        self.write("antigravity-cli", CID1, [user(lts(self.d0, 9, 0))], name="transcript.jsonl")
        _, r = self.build()
        self.assertEqual(r["totals"]["userTurns"], 1)

    def test_sources_labels(self):
        d = self.d0
        self.write("antigravity-cli", CID1, [user(lts(d, 9, 0))])
        self.write("antigravity-ide", CID2, [user(lts(d, 9, 0))], name="transcript.jsonl")
        self.write("antigravity", CID3, [user(lts(d, 9, 0))], name="transcript.jsonl")
        _, r = self.build()
        self.assertEqual([s["source"] for s in r["sources"]], ["agy-cli", "agy-ide", "antigravity"])
        self.assertEqual(r["available"], {"cli": True, "ide": True, "antigravity": True})

    def test_folders_missing(self):
        a = ai.AgyInsights(os.path.join(self.root, "nope"))
        a.scan()
        r = a.build(30, today=self.today)
        self.assertEqual(r["status"], "ready")
        self.assertEqual(r["available"], {"cli": False, "ide": False, "antigravity": False})
        self.assertEqual(r["totals"]["conversations"], 0)
        self.assertEqual(len(r["perDay"]), 30)
        self.assertEqual(r["byRepo"], [])

    def test_range_excludes_old(self):
        old = self.today - timedelta(days=50)
        self.write("antigravity-cli", CID1, [user(lts(old, 9, 0))])
        _, r = self.build(30)
        self.assertEqual(r["totals"]["conversations"], 0)
        _, r = self.build(90)
        self.assertEqual(r["totals"]["conversations"], 1)

    def test_week_over_week(self):
        self.write("antigravity-cli", CID1, [user(lts(self.today - timedelta(days=2), 9, 0)), user(lts(self.today - timedelta(days=9), 9, 0))])
        _, r = self.build()
        w = r["weekOverWeek"]
        self.assertEqual((w["thisWeek"]["userTurns"], w["lastWeek"]["userTurns"]), (1, 1))


class TestRepoMapping(Base):
    def test_history_id_wins(self):
        d = self.d0
        self.write("antigravity-cli", CID1, [user(lts(d, 9, 0)), planner(lts(d, 9, 1), ["x"], args={"Path": "C:\\code\\app-backend\\a.js"})])
        self.history([{"display": CANARY, "timestamp": int(epoch(d, 9, 0) * 1000), "workspace": "C:\\code\\app-frontend", "conversationId": CID1}])
        _, r = self.build()
        self.assertEqual(r["byRepo"][0]["repo"], "app-frontend")
        self.assertEqual(r["byRepo"][0]["parent"], "code")

    def test_history_time_window_without_id(self):
        d = self.d0
        self.write("antigravity-cli", CID1, [user(lts(d, 9, 0)), generic(lts(d, 9, 5))])
        self.history([{"display": CANARY, "timestamp": int(epoch(d, 8, 59, 30) * 1000), "workspace": "C:\\code"}])
        a, _ = self.build()
        rows = a.conv_rows(30, today=self.today)
        self.assertEqual((rows[0]["repo"], rows[0]["how"]), ("code", "history-time"))

    def test_history_in_seconds_and_outside_window(self):
        d = self.d0
        self.write("antigravity-cli", CID1, [user(lts(d, 9, 0)), generic(lts(d, 9, 5))])
        self.history([{"display": CANARY, "timestamp": int(epoch(d, 9, 1)), "workspace": "C:\\code\\umi"},
                      {"display": CANARY, "timestamp": int(epoch(d, 15, 0)), "workspace": "C:\\code\\other-thing"}])
        a, _ = self.build()
        self.assertEqual(a.conv_rows(30, today=self.today)[0]["repo"], "umi")

    def test_tool_path_votes_for_ide_and_unknown(self):
        d = self.d0
        self.write("antigravity", CID3, [user(lts(d, 9, 0)), planner(lts(d, 9, 1), ["view_file", "view_file", "run_command"],
                   args={"AbsolutePath": json.dumps("C:\\code\\app-backend\\a.js")})], name="transcript.jsonl")
        self.write("antigravity-ide", CID4, [user(lts(d, 9, 0)), planner(lts(d, 9, 1), ["view_file"], args={"Cwd": "C:\\Users\\me\\.gemini\\antigravity\\scratch"})],
                   name="transcript.jsonl")
        _, r = self.build()
        names = {x["repo"] for x in r["byRepo"]}
        self.assertEqual(names, {"app-backend", "unknown"})
        self.assertEqual(r["totals"]["unmappedConversations"], 1)

    def test_subagent_inherits_parent_workspace(self):
        d = self.d0
        self.write("antigravity-cli", CID1, [user(lts(d, 9, 0)), generic(lts(d, 9, 20))])
        self.write("antigravity-cli", CID2, [planner(lts(d, 9, 5), ["read_file"], args={"Path": "C:\\code\\app-backend\\x"}), generic(lts(d, 9, 9))])
        self.history([{"display": CANARY, "timestamp": int(epoch(d, 9, 0) * 1000), "workspace": "C:\\code", "conversationId": CID1}])
        a, _ = self.build()
        rows = {x["id"]: x for x in a.conv_rows(30, today=self.today)}
        self.assertEqual((rows[CID2]["repo"], rows[CID2]["how"]), ("code", "history-parent"))


class TestCache(Base):
    def test_invalidation_and_removal(self):
        d = self.d0
        p = self.write("antigravity-cli", CID1, [user(lts(d, 9, 0))])
        a, r = self.build()
        self.assertEqual(r["totals"]["userTurns"], 1)
        calls = []
        real = ai.parse_file
        ai.parse_file = lambda *x: (calls.append(1), real(*x))[1]
        try:
            a.scan()
            self.assertEqual(calls, [])          # unchanged: served from cache
            with open(p, "a", encoding="utf-8") as f:   # file appended to while the app runs
                f.write(json.dumps(user(lts(d, 9, 1))) + "\n")
            a.scan()
            self.assertEqual(len(calls), 1)
        finally:
            ai.parse_file = real
        self.assertEqual(a.build(30, today=self.today)["totals"]["userTurns"], 2)
        os.remove(p)
        a.scan()
        self.assertEqual(a.build(30, today=self.today)["totals"]["conversations"], 0)

    def test_warming_before_first_scan(self):
        a = ai.AgyInsights(self.root)
        self.assertEqual(a.build(30, today=self.today)["status"], "warming")


class TestRepoInsights(Base):
    def test_merge_claude_and_agy(self):
        d = self.d0
        proj = os.path.join(self.root, "claude")
        pd = os.path.join(proj, "C--code-app-frontend")
        os.makedirs(pd)
        sid = "11111111-1111-1111-1111-111111111111"
        with open(os.path.join(pd, sid + ".jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "timestamp": lts(d, 9, 0), "message": {"role": "user", "content": CANARY}}) + "\n")
            f.write(json.dumps({"type": "user", "timestamp": lts(d, 9, 5), "message": {"role": "user", "content": CANARY}}) + "\n")
        pd2 = os.path.join(proj, "C--Users-demo")
        os.makedirs(pd2)
        with open(os.path.join(pd2, sid + ".jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "timestamp": lts(d, 9, 0), "message": {"role": "user", "content": CANARY}}) + "\n")
        c = si.SessionInsights(proj)
        c.scan()
        self.write("antigravity-cli", CID1, [user(lts(d, 9, 0)), generic(lts(d, 9, 4))])
        self.history([{"display": CANARY, "timestamp": int(epoch(d, 9, 0) * 1000), "workspace": "C:\\code\\app-frontend", "conversationId": CID1}])
        a = ai.AgyInsights(self.root)
        a.scan()
        out = ai.repo_insights(c, a, 30)
        by = {r["repo"]: r for r in out["repos"]}
        self.assertEqual(by["app-frontend"]["claude"], {"sessions": 1, "userTurns": 2, "estActiveMinutes": 5.0})
        self.assertEqual(by["app-frontend"]["agy"], {"conversations": 1, "userTurns": 1, "estActiveMinutes": 4.0})
        self.assertEqual(by["other"]["claude"]["sessions"], 1)
        self.assertEqual(out["status"], "ready")
        self.assertTrue(by["app-frontend"]["lastActivity"])


class TestPrivacyCanary(Base):
    def test_canaries_never_returned(self):
        d = self.d0
        args = {"CommandLine": CANARY, "toolSummary": CANARY, "Path": CANARY_PATH, "AbsolutePath": json.dumps(CANARY_PATH), "Cwd": CANARY_PATH}
        ev = [user(lts(d, 9, 0)), planner(lts(d, 9, 1), ["read_file", "run_command"], args=args), generic(lts(d, 9, 2)),
              {"type": "SYSTEM_MESSAGE", "content": CANARY, "created_at": lts(d, 9, 3), "error": CANARY}]
        self.write("antigravity-cli", CID1, ev)
        self.write("antigravity", CID3, ev, name="transcript.jsonl")
        self.write("antigravity-ide", CID4, ev, name="transcript.jsonl")
        self.history([{"display": CANARY, "timestamp": int(epoch(d, 9, 0) * 1000), "workspace": "C:\\code", "conversationId": CID1}])
        a, r = self.build()
        proj = os.path.join(self.root, "claude", "C--code")
        os.makedirs(proj)
        with open(os.path.join(proj, CID2 + ".jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user", "timestamp": lts(d, 9, 0), "message": {"role": "user", "content": CANARY}}) + "\n")
        c = si.SessionInsights(os.path.join(self.root, "claude"))
        c.scan()
        blobs = [json.dumps(r), json.dumps(ai.repo_insights(c, a, 30)), json.dumps(a.build(120, today=self.today))]
        for b in blobs:
            self.assertNotIn("CANARY", b)
            self.assertNotIn("secret-file", b)
        self.assertEqual(r["totals"]["conversations"], 3)

    def test_canary_cwd_file_path_not_named_without_repos(self):
        ai.configure([])  # nothing configured: a file path in Cwd must not become a repo name
        d = self.d0
        args = {"Path": CANARY_PATH, "Cwd": CANARY_PATH}
        self.write("antigravity-cli", CID1, [user(lts(d, 9, 0)), planner(lts(d, 9, 1), ["run_command"], args=args)])
        a, r = self.build()
        for b in (json.dumps(r), json.dumps(a.build(120, today=self.today))):
            self.assertNotIn("CANARY", b)
            self.assertNotIn("secret-file", b)

    def cwd_repos(self, cwd):
        ai.configure([])
        self.write("antigravity-cli", CID1, [user(lts(self.d0, 9, 0)), planner(lts(self.d0, 9, 1), ["run_command"], args={"Cwd": cwd})])
        _, r = self.build()
        return {x["repo"] for x in r["byRepo"]}

    def test_dotted_folder_cwd_is_named(self):
        for folder in ("my.app", "site.com", "v1.2"):
            self.assertIn(folder, self.cwd_repos("D:\\work\\" + folder), folder)
            self.assertIn(folder, self.cwd_repos("D:/work/" + folder + "/"), folder)

    def test_file_cwd_is_not_named(self):
        for path in ("D:\\work\\tool\\leakname.js", "D:/work/tool/leakname.py", "D:/work/tool/leakname.PY"):
            names = self.cwd_repos(path)
            self.assertFalse(any("leakname" in n for n in names), (path, names))


if __name__ == "__main__":
    unittest.main()
