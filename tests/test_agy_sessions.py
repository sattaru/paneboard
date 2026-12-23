"""Run: python -m unittest discover -s tests -v   (from the Paneboard folder). Synthetic fixtures only, no real transcripts."""
import atexit
import builtins
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
from paneboard import agy_insights as ai  # noqa: E402
from paneboard import agy_sessions as ags  # noqa: E402
sys.path.insert(0, os.path.join(HERE, "tests"))
import test_ics  # noqa: E402,F401  sets the DOCK_* test env BEFORE serve is first imported (serve reads it at import time)
if "PANEBOARD_DATA_DIR" not in os.environ:
    _DATA_TMP = tempfile.mkdtemp(prefix="paneboard-test-data-")  # never the checkout or the real data folder
    atexit.register(shutil.rmtree, _DATA_TMP, True)
    os.environ["PANEBOARD_DATA_DIR"] = _DATA_TMP
from paneboard import server as serve  # noqa: E402

CANARY = "CANARY-5d1b77-tool-output-do-not-leak"
SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
CID1 = "aaaaaaaa-1111-1111-1111-111111111111"
CID2 = "bbbbbbbb-2222-2222-2222-222222222222"
CID3 = "cccccccc-3333-3333-3333-333333333333"


def ts_at(day, hh, mm, ss=0):
    return datetime(day.year, day.month, day.day, hh, mm, ss).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def user(ts, text):
    return {"content": text, "created_at": ts, "source": "USER_EXPLICIT", "type": "USER_INPUT", "step_index": 1}


def planner(ts, text="", tools=(), model="agy-test-1", args=None):
    tcs = [{"name": n, "args": args if args is not None else {"CommandLine": "ls src"}} for n in tools]
    return {"created_at": ts, "source": "MODEL", "type": "PLANNER_RESPONSE", "model": model, "content": text, "tool_calls": tcs,
            "input_tokens": 5, "output_tokens": 6, "cache_read_tokens": 7}


def generic(ts, content=CANARY):
    return {"content": content, "created_at": ts, "source": "MODEL", "type": "GENERIC", "step_index": 3}


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="agysess-")
        self.day = datetime.now().date() - timedelta(days=1)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, folder, cid, events, name="transcript_full.jsonl", tail=""):
        p = os.path.join(self.root, folder, "brain", cid, ".system_generated", "logs")
        os.makedirs(p, exist_ok=True)
        p = os.path.join(p, name)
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

    def sess(self, with_insights=True):
        ins = None
        if with_insights:
            ins = ai.AgyInsights(self.root)
            ins.scan()
        return ags.AgySessions(self.root, serve.safe_text, insights=ins)

    def basic(self):
        d = self.day
        self.write("antigravity-cli", CID1, [user(ts_at(d, 9, 0), "hello " + SECRET), planner(ts_at(d, 9, 1), "ok", ["run_command"]),
                                             generic(ts_at(d, 9, 2))])
        self.history([{"display": "typed prompt " + SECRET, "timestamp": ts_at(d, 8, 59),
                       "workspace": "C:\\code\\app-frontend", "conversationId": CID1}])


class TestList(Base):
    def test_rows_and_source_field(self):
        self.basic()
        self.write("antigravity-ide", CID2, [user(ts_at(self.day, 10, 0), "ide question"), planner(ts_at(self.day, 10, 1), "answer")])
        self.write("antigravity", CID3, [user(ts_at(self.day, 11, 0), "app question")], name="transcript.jsonl")
        rows = {r["id"]: r for r in self.sess().list_rows()}
        self.assertEqual({r["source"] for r in rows.values()}, {"agy-cli", "agy-ide", "antigravity"})
        r = rows[CID1]
        self.assertEqual(r["project"], "app-frontend")
        self.assertEqual(r["cwd"], "C:\\code\\app-frontend")
        for k in ("firstPrompt", "lastActivity", "startedAt", "sizeBytes", "messageCount", "active"):
            self.assertIn(k, r)
        self.assertIsInstance(r["active"], bool)
        self.assertTrue(r["active"])  # just written
        self.assertGreater(r["messageCount"], 0)
        self.assertGreater(r["sizeBytes"], 0)

    def test_first_prompt_redacted_and_clipped(self):
        self.basic()
        r = self.sess().list_rows()[0]
        self.assertNotIn(SECRET, json.dumps(r))
        self.assertIn("typed prompt", r["firstPrompt"])  # history display wins over USER_INPUT
        self.write("antigravity-ide", CID2, [user(ts_at(self.day, 10, 0), "x" * 500)])
        r2 = next(x for x in self.sess().list_rows() if x["id"] == CID2)
        self.assertLessEqual(len(r2["firstPrompt"]), 160)
        self.assertEqual(r2["project"], "unknown")

    def test_empty_and_bad_dirs_skipped(self):
        self.write("antigravity-cli", CID1, [])
        os.makedirs(os.path.join(self.root, "antigravity-cli", "brain", "not-a-uuid", ".system_generated", "logs"))
        self.assertEqual(self.sess().list_rows(), [])

    def test_no_tool_output_canary_in_list(self):
        self.basic()
        self.assertNotIn(CANARY, json.dumps(self.sess().list_rows()))

    def test_claude_rows_unchanged_and_merged_in_serve(self):
        self.basic()
        old = serve.agy_sess, serve.PROJECTS_ROOT, serve.extra_sess
        pr = tempfile.mkdtemp(prefix="claudeproj-")
        csid = "11111111-1111-1111-1111-111111111111"
        try:
            pd = os.path.join(pr, "C--Repo-demo")
            os.makedirs(pd)
            with open(os.path.join(pd, csid + ".jsonl"), "w") as f:
                f.write(json.dumps({"type": "user", "timestamp": "2026-01-01T00:00:00.000Z", "cwd": "C:/Repo/demo",
                                    "message": {"role": "user", "content": "claude prompt"}}) + "\n")
            serve.agy_sess, serve.PROJECTS_ROOT = self.sess(), pr
            serve.extra_sess = type("_Empty", (), {"list_rows": staticmethod(lambda: [])})()
            data = serve.scan_sessions()
            by = {s["id"]: s for s in data["items"]}
            self.assertEqual(by[csid]["source"], "claude")
            self.assertEqual(by[csid]["firstPrompt"], "claude prompt")
            self.assertEqual(by[CID1]["source"], "agy-cli")
            self.assertEqual(data["counts"], {"claude": 1, "agy": 1})
        finally:
            serve.agy_sess, serve.PROJECTS_ROOT, serve.extra_sess = old
            shutil.rmtree(pr, ignore_errors=True)


class TestCleanup(Base):
    WRAPPED = ("<ADDITIONAL_METADATA>\nThe local time is 2026-12-01T10:00:00\n</ADDITIONAL_METADATA>\n"
               "<USER_REQUEST>\nfix the login bug\n</USER_REQUEST>\n<USER_SETTINGS_CHANGE>mode=fast</USER_SETTINGS_CHANGE>")

    def test_clean_function(self):
        c = ags.clean_user_text
        self.assertEqual(c(self.WRAPPED), "fix the login bug")
        self.assertEqual(c("plain text <b>kept</b>"), "plain text <b>kept</b>")
        self.assertEqual(c("<USER_REQUEST>unclosed ask"), "unclosed ask")
        self.assertEqual(c("<USER_REQUEST>ask</USER_REQUEST><ADDITIONAL_METADATA>local time never closed"), "ask")
        self.assertEqual(c("<ADDITIONAL_METADATA>only meta</ADDITIONAL_METADATA>"), "(no prompt text)")
        self.assertEqual(c("   "), "(no prompt text)")
        self.assertEqual(c(None), "(no prompt text)")

    def test_transcript_and_list_cleaned_and_still_redacted(self):
        self.write("antigravity-ide", CID2, [user(ts_at(self.day, 9, 0), self.WRAPPED.replace("login bug", "bug " + SECRET)),
                                             planner(ts_at(self.day, 9, 1), "ok <USER_REQUEST>keep in assistant</USER_REQUEST>"),
                                             user(ts_at(self.day, 9, 2), "<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>")])
        s = self.sess()
        row = next(r for r in s.list_rows() if r["id"] == CID2)
        self.assertEqual(row["firstPrompt"].split()[0:2], ["fix", "the"])
        for tag in ("USER_REQUEST", "ADDITIONAL_METADATA", "USER_SETTINGS_CHANGE", "local time"):
            self.assertNotIn(tag, row["firstPrompt"])
        _, p = s.detail("agy-ide", CID2)
        self.assertNotIn("ADDITIONAL_METADATA", p["turns"][0]["text"])
        self.assertTrue(p["turns"][0]["text"].startswith("fix the"))
        self.assertEqual(p["turns"][-1]["text"], "(no prompt text)")
        self.assertIn("<USER_REQUEST>", p["turns"][1]["text"])      # assistant text untouched
        self.assertNotIn(SECRET, json.dumps(p) + json.dumps(row))


class TestDetail(Base):
    def test_turn_structure_and_no_tool_output(self):
        self.basic()
        code, p = self.sess().detail("agy-cli", CID1)
        self.assertEqual(code, 200)
        self.assertEqual([t["role"] for t in p["turns"]], ["user", "assistant"])
        blob = json.dumps(p)
        self.assertNotIn(CANARY, blob)       # GENERIC step content is a marker only
        self.assertNotIn(SECRET, blob)
        a = p["turns"][1]
        self.assertEqual(a["model"], "agy-test-1")
        self.assertEqual(p["session"]["model"], "agy-test-1")
        self.assertEqual(a["tools"][0]["name"], "run_command")
        self.assertEqual(a["tools"][0]["summary"], "ls src")
        self.assertEqual(a["tools"][1]["name"], "tool result")      # the marker row
        self.assertRegex(a["tools"][1]["summary"], r"^\d+(\.\d)? (B|KB|MB)")
        self.assertFalse(p["truncated"])
        self.assertNotIn("firstPrompt", p["session"])

    def test_text_clipped_and_redacted(self):
        self.write("antigravity-ide", CID2, [user(ts_at(self.day, 9, 0), "k " + SECRET + " " + "y" * 9000),
                                             planner(ts_at(self.day, 9, 1), "password=hunter2hunter", ["t"], args={"Query": "q" * 900})])
        code, p = self.sess().detail("agy-ide", CID2)
        self.assertEqual(code, 200)
        self.assertLessEqual(len(p["turns"][0]["text"]), 4000)
        self.assertNotIn(SECRET, json.dumps(p))
        self.assertNotIn("hunter2hunter", json.dumps(p))
        self.assertLessEqual(len(p["turns"][1]["tools"][0]["summary"]), 200)

    def test_tool_summary_secret_redacted(self):
        cmd = "curl -H 'Authorization: Bearer abcdefghijklmnop' x"
        self.write("antigravity-ide", CID2, [user(ts_at(self.day, 9, 0), "hi"),
                                             planner(ts_at(self.day, 9, 1), "", ["run_command"], args={"CommandLine": cmd})])
        _, p = self.sess().detail("agy-ide", CID2)
        self.assertNotIn("abcdefghijklmnop", json.dumps(p))

    def test_turn_cap_400_and_truncated(self):
        ev = []
        for i in range(450):
            ev.append(user(ts_at(self.day, 9, 0, i % 60), "q%d" % i))
            ev.append(planner(ts_at(self.day, 9, 0, i % 60), "a%d" % i))
        self.write("antigravity-ide", CID2, ev)
        _, p = self.sess().detail("agy-ide", CID2)
        self.assertEqual(len(p["turns"]), 400)
        self.assertTrue(p["truncated"])
        self.assertEqual(p["turns"][-1]["text"], "a449")
        self.assertEqual(p["totalTurns"], 900)

    def test_transcript_json_string_args(self):
        # transcript.jsonl stores argument values as JSON text
        args = {"CommandLine": json.dumps("npm test"), "Cwd": json.dumps("C:\\Repo\\x")}
        self.write("antigravity", CID3, [user(ts_at(self.day, 9, 0), "go"), planner(ts_at(self.day, 9, 1), "done", ["run_command"], args=args)],
                   name="transcript.jsonl")
        _, p = self.sess().detail("antigravity", CID3)
        self.assertEqual(p["turns"][1]["tools"][0]["summary"], "npm test")

    def test_full_preferred_over_short(self):
        self.write("antigravity-ide", CID2, [user(ts_at(self.day, 9, 0), "from full")], name="transcript_full.jsonl")
        self.write("antigravity-ide", CID2, [user(ts_at(self.day, 9, 0), "from short")], name="transcript.jsonl")
        _, p = self.sess().detail("agy-ide", CID2)
        self.assertEqual(p["turns"][0]["text"], "from full")
        os.remove(os.path.join(self.root, "antigravity-ide", "brain", CID2, ".system_generated", "logs", "transcript_full.jsonl"))
        _, p = self.sess().detail("agy-ide", CID2)
        self.assertEqual(p["turns"][0]["text"], "from short")

    def test_partial_last_line_ignored(self):
        self.write("antigravity-ide", CID2, [user(ts_at(self.day, 9, 0), "complete")],
                   tail='{"type": "PLANNER_RESPONSE", "content": "cut of')
        sess = self.sess()
        code, p = sess.detail("agy-ide", CID2)
        self.assertEqual(code, 200)
        self.assertEqual([t["text"] for t in p["turns"]], ["complete"])
        self.assertEqual(len([r for r in sess.list_rows() if r["id"] == CID2]), 1)

    def test_huge_line_is_marker_only(self):
        big = json.dumps(generic(ts_at(self.day, 9, 1), "Z" * (ags.HUGE + 5000)))
        self.write("antigravity-ide", CID2, [user(ts_at(self.day, 9, 0), "hi"), planner(ts_at(self.day, 9, 0, 30), "a"), big,
                                             user(ts_at(self.day, 9, 2), "after")])
        _, p = self.sess().detail("agy-ide", CID2)
        self.assertNotIn("ZZZZ", json.dumps(p))
        self.assertEqual([t["role"] for t in p["turns"]], ["user", "assistant", "user"])
        self.assertEqual(p["turns"][1]["tools"][-1]["name"], "tool result")

    def test_validation_rejects(self):
        self.basic()
        s = self.sess()
        self.assertEqual(s.detail("agy-cli", "../../etc/passwd")[0], 400)
        self.assertEqual(s.detail("agy-cli", CID1 + "/../" + CID1)[0], 400)
        self.assertEqual(s.detail("agy-cli", CID1.upper())[0], 400)
        self.assertEqual(s.detail("agy-cli", "")[0], 400)
        self.assertEqual(s.detail("claude", CID1)[0], 400)
        self.assertEqual(s.detail("../antigravity-cli", CID1)[0], 400)
        self.assertEqual(s.detail("agy-ide", CID1)[0], 404)   # valid shape, wrong source: not found
        self.assertEqual(s.detail("agy-cli", CID2)[0], 404)
        self.assertEqual(s.detail("agy-cli", CID1)[0], 200)

    def test_resolved_path_must_stay_in_brain(self):
        self.basic()
        outside = tempfile.mkdtemp(prefix="agyout-")
        try:
            logs = os.path.join(outside, ".system_generated", "logs")
            os.makedirs(logs)
            with open(os.path.join(logs, "transcript_full.jsonl"), "w") as f:
                f.write(json.dumps(user(ts_at(self.day, 9, 0), "outside")) + "\n")
            link = os.path.join(self.root, "antigravity-cli", "brain", CID2)
            try:
                os.symlink(outside, link, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks not permitted here")
            self.assertIsNone(self.sess().transcript_path("agy-cli", CID2))
            self.assertEqual(self.sess().detail("agy-cli", CID2)[0], 404)
        finally:
            shutil.rmtree(outside, ignore_errors=True)


class TestNeverOpensDb(Base):
    def test_db_files_never_opened_or_written(self):
        self.basic()
        base = os.path.join(self.root, "antigravity-cli")
        dbs = [os.path.join(base, "state.db"), os.path.join(base, "state.db-wal"), os.path.join(base, "state.db-shm"),
               os.path.join(base, "brain", CID1, "conv.db")]
        for p in dbs:
            with open(p, "wb") as f:
                f.write(b"SQLite format 3\x00" + CANARY.encode())
        before = {p: os.stat(p).st_mtime_ns for p in dbs}
        opened = []
        real = builtins.open

        def spy(file, mode="r", *a, **k):
            opened.append((str(file), mode))
            return real(file, mode, *a, **k)

        builtins.open = spy
        try:
            s = self.sess()
            s.list_rows()
            s.detail("agy-cli", CID1)
        finally:
            builtins.open = real
        self.assertTrue(opened)
        for name, mode in opened:
            self.assertFalse(name.lower().endswith((".db", ".db-wal", ".db-shm")), name)
            self.assertFalse(set(mode) & set("wa+x"), (name, mode))   # nothing opened for writing
        self.assertEqual(before, {p: os.stat(p).st_mtime_ns for p in dbs})


class TestExtraSessionsGrokBuild(unittest.TestCase):
    def test_grok_build_not_stolen_by_cursor_mirror_and_enriches_meta(self):
        from paneboard import extra_sessions
        with tempfile.TemporaryDirectory() as td:
            codex_root = os.path.join(td, ".codex")
            cursor_root = os.path.join(td, ".cursor")
            grok_root = os.path.join(td, ".grok")
            sid_a = "aaaaaaaa-1111-2222-3333-444444444444"
            sid_b = "bbbbbbbb-1111-2222-3333-444444444444"
            sid_live = "cccccccc-1111-2222-3333-444444444444"
            sid_cursor = "dddddddd-1111-2222-3333-444444444444"
            sid_bot = "bc-1111-2222-3333-444444444444"
            pdir = "c-Users-dev-Documents-repo"

            # Mirror sid_a and sid_b in BOTH ~/.grok and ~/.cursor (prompt mentions "cursor bot")
            for root in (grok_root, cursor_root):
                base = os.path.join(root, "agent-host-daemon", "projects", pdir, "agent-transcripts") if root == grok_root else os.path.join(root, "projects", pdir, "agent-transcripts")
                for sid, txt in ((sid_a, "<user_query>check cursor bot support</user_query>"), (sid_b, "<user_query>build pdf report</user_query>")):
                    d = os.path.join(base, sid)
                    os.makedirs(d, exist_ok=True)
                    with open(os.path.join(d, sid + ".jsonl"), "w", encoding="utf-8") as fh:
                        fh.write(json.dumps({"role": "user", "message": {"content": txt}}) + "\n")

            # Cursor-only sessions (not in ~/.grok)
            cbase = os.path.join(cursor_root, "projects", pdir, "agent-transcripts")
            for sid, txt in ((sid_cursor, "<user_query>mention bugbot in prompt</user_query>"), (sid_bot, "<user_query>automated check</user_query>")):
                d = os.path.join(cbase, sid)
                os.makedirs(d, exist_ok=True)
                with open(os.path.join(d, sid + ".jsonl"), "w", encoding="utf-8") as fh:
                    fh.write(json.dumps({"role": "user", "message": {"content": txt}}) + "\n")

            # Grok Build daemon meta.json for sid_a (active), sid_b (checkpointed 0B WAL), and sid_live (no .jsonl yet)
            now_ms = int(time.time() * 1000)
            old_ms = now_ms - 48 * 3600 * 1000
            for sid, title, upd, ws, wal_bytes in (
                (sid_a, "Paneboard local setup", now_ms, [os.path.join(td, "repo-one")], b"waldata"),
                (sid_b, "PDF report", old_ms, [os.path.join(td, "zayo-mcp-project")], b""),
                (sid_live, "Live agent before flush", now_ms, [os.path.join(td, "repo-two")], b"waldata"),
            ):
                sp = os.path.join(grok_root, "agent-host-daemon", "sessions", sid)
                os.makedirs(sp, exist_ok=True)
                with open(os.path.join(sp, "meta.json"), "w", encoding="utf-8") as fh:
                    json.dump({"sessionId": sid, "title": title, "createdAtMs": upd, "updatedAtMs": upd, "workspacePaths": ws, "isArchived": False}, fh)
                with open(os.path.join(sp, "session.sqlite-wal"), "wb") as fh:
                    fh.write(wal_bytes)
            # Push sid_b's .jsonl mtime back 48h so 0-byte WAL must not make it active
            old_s = time.time() - 48 * 3600
            for root in (grok_root, cursor_root):
                base = os.path.join(root, "agent-host-daemon", "projects", pdir, "agent-transcripts") if root == grok_root else os.path.join(root, "projects", pdir, "agent-transcripts")
                p = os.path.join(base, sid_b, sid_b + ".jsonl")
                os.utime(p, (old_s, old_s))

            es = extra_sessions.ExtraSessions(codex_root, cursor_root, lambda s, n: str(s)[:n], cursor_vscdb="", grok_root=grok_root)
            rows = es.list_rows()
            by_id = {r["id"]: r for r in rows}

            # All 3 Grok Build sessions stay grok-build and are NOT duplicated under cursor
            self.assertEqual(by_id[sid_a]["source"], "grok-build")
            self.assertTrue(by_id[sid_a]["active"])
            self.assertEqual(by_id[sid_a]["title"], "Paneboard local setup")
            self.assertEqual(by_id[sid_a]["project"], "repo-one")

            self.assertEqual(by_id[sid_b]["source"], "grok-build")
            self.assertFalse(by_id[sid_b]["active"])
            self.assertEqual(by_id[sid_b]["project"], "zayo-mcp-project")

            self.assertEqual(by_id[sid_live]["source"], "grok-build")
            self.assertTrue(by_id[sid_live]["active"])
            self.assertEqual(by_id[sid_live]["title"], "Live agent before flush")

            # Cursor-only session mentioning "bugbot" in prompt stays cursor-build, while bc-* stays cursor-bot
            self.assertEqual(by_id[sid_cursor]["source"], "cursor-build")
            self.assertEqual(by_id[sid_bot]["source"], "cursor-bot")
            self.assertEqual(len([r for r in rows if r["id"] == sid_a]), 1)


def approval_line(kind, cid, step):
    what = "added to queue and marked seen" if kind == "add" else "adding to removed list"
    return "I1220 22:48:30.639301    1514 subagent_manager.go:1073] updatePendingApprovalsQueue: %s: %s step %d" % (what, cid, step)


class TestPendingApprovals(Base):
    def log(self, name, lines, age=0):
        d = os.path.join(self.root, "antigravity-cli", "log")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        if age:
            t = time.time() - age
            os.utime(p, (t, t))
        return p

    def test_open_pairs_only(self):
        self.log("cli-20261220_201401.log", [
            "I1220 noise " + CANARY + " " + SECRET,
            approval_line("add", CID1, 5),
            approval_line("auto", CID2, 1).replace("adding to removed list", "auto-approving"),
            approval_line("add", CID2, 7),
            approval_line("remove", CID2, 7),
            approval_line("remove", CID1, 5),
            approval_line("add", CID1, 9),            # a later step of CID1 is still waiting
            approval_line("remove", CID3, 4),         # a removal without its add is ignored
        ])
        self.assertEqual(self.sess(False).pending_approvals(), {CID1})

    def test_stale_and_foreign_logs_ignored(self):
        self.log("cli-20261219_090000.log", [approval_line("add", CID1, 5)], age=ags.LOG_FRESH_SECS + 60)
        self.log("other.log", [approval_line("add", CID2, 5)])
        self.assertEqual(self.sess(False).pending_approvals(), set())

    def test_no_log_folder(self):
        self.assertEqual(self.sess(False).pending_approvals(), set())

    def test_list_rows_flag_and_no_leak(self):
        self.basic()
        self.write("antigravity-cli", CID2, [planner(ts_at(self.day, 10, 1), "", ["run_command"])])
        self.write("antigravity-ide", CID1, [user(ts_at(self.day, 10, 0), "ide question")])
        self.log("cli-20261220_201401.log", ["noise " + CANARY, approval_line("add", CID1, 3)])
        rows = {(r["source"], r["id"]): r for r in self.sess().list_rows()}
        self.assertIs(rows[("agy-cli", CID1)]["awaitingApproval"], True)
        self.assertIs(rows[("agy-cli", CID2)]["awaitingApproval"], False)
        self.assertIs(rows[("agy-ide", CID1)]["awaitingApproval"], False)   # the CLI log speaks for agy-cli only
        self.assertNotIn(CANARY, json.dumps(list(rows.values())))

    def test_tool_confirmation_prompt_open_and_closed(self):
        surf = lambda n: "I1222 00:16:31.133731    1515 tool_confirmation_manager.go:299] Surfacing tool confirmation: \"Bash\" at step %d" % n
        resp = lambda c, n: "I1222 00:13:36.686451      95 input_loop.go:1310] Responding to tool confirmation: convID=%s, stepIdx=%d, approved=true, sandboxOverride=false" % (c, n)
        done = lambda c, n: "I1222 00:13:36.686451  361654 server.go:3539] Tool confirmation for conversation %s step %d (type=*x approved=true)" % (c, n)
        start = lambda c: "I1222 00:23:46.818275    1514 server.go:1609] Starting conversation update stream for " + c
        s = self.sess(False)
        # open prompt: the log's current conversation is the one waiting
        self.log("cli-20261220_201401.log", [start(CID2), "noise " + CANARY, surf(976), resp(CID1, 975), surf(977)])
        self.assertEqual(s.pending_approvals(), {CID1})
        # answered: the response closes the step
        self.log("cli-20261220_201401.log", [surf(976), resp(CID1, 976), done(CID1, 976)])
        self.assertEqual(self.sess(False).pending_approvals(), set())
        # a surfaced step without any conversation id in the tail cannot be attributed
        self.log("cli-20261220_201401.log", [surf(5)])
        self.assertEqual(self.sess(False).pending_approvals(), set())
        # two conversations in one log: the later stream start must not steal the prompt of the one that asked
        self.log("cli-20261220_201401.log", [start(CID1), resp(CID1, 975), done(CID1, 975), surf(976), start(CID2)])
        self.assertEqual(self.sess(False).pending_approvals(), {CID1})
        # auto-approved steps never surface
        self.log("cli-20261220_201401.log", [start(CID1), "I1222 tool_confirmation_manager.go:239] auto mode: auto-approving file write \"Edit\" at step 104", done(CID1, 104)])
        self.assertEqual(self.sess(False).pending_approvals(), set())

    def test_cache_refreshes_on_resolution(self):
        s = self.sess(False)
        p = self.log("cli-20261220_201401.log", [approval_line("add", CID1, 3)])
        self.assertEqual(s.pending_approvals(), {CID1})
        with open(p, "a", encoding="utf-8") as f:
            f.write(approval_line("remove", CID1, 3) + "\n")
        self.assertEqual(s.pending_approvals(), set())


if __name__ == "__main__":
    unittest.main()
