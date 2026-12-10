"""Run: python -m unittest discover -s tests -v   (from the Paneboard folder). Synthetic fixtures only, no real transcripts."""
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
from paneboard import session_insights as si  # noqa: E402

CANARY = "CANARY-7f3a91-do-not-leak"
SID = "11111111-1111-1111-1111-111111111111"
SID2 = "22222222-2222-2222-2222-222222222222"


def local_ts(day, hh, mm, ss=0):
    """ISO UTC string for a LOCAL wall-clock time on a local date."""
    d = datetime(day.year, day.month, day.day, hh, mm, ss).astimezone(timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def user(ts, text=CANARY, **kw):
    o = {"type": "user", "timestamp": ts, "message": {"role": "user", "content": text}}
    o.update(kw)
    return o


def tool_result(ts):
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": CANARY}]}}


def asst(ts, mid, tools=(), model="claude-test-1", usage=(10, 20, 30, 40)):
    c = [{"type": "text", "text": CANARY}] + [{"type": "tool_use", "id": "x", "name": n, "input": {"command": CANARY}} for n in tools]
    u = {"input_tokens": usage[0], "output_tokens": usage[1], "cache_read_input_tokens": usage[2], "cache_creation_input_tokens": usage[3]}
    return {"type": "assistant", "timestamp": ts, "message": {"id": mid, "role": "assistant", "model": model, "content": c, "usage": u}}


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="dock-ins-")
        self.pd = os.path.join(self.root, "C--Repo-demo")
        os.makedirs(self.pd)
        self.today = datetime.now().date()
        self.ins = si.SessionInsights(self.root)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, sid, lines, raw_tail=b""):
        p = os.path.join(self.pd, sid + ".jsonl")
        with open(p, "wb") as f:
            for o in lines:
                f.write((o if isinstance(o, bytes) else json.dumps(o).encode()) + b"\n")
            f.write(raw_tail)
        return p

    def run_scan(self, days=30):
        self.ins.scan()
        return self.ins.build(days)


class Counts(Base):
    def test_counts_tools_active_time_and_day_bucketing(self):
        d0, d1 = self.today, self.today - timedelta(days=1)
        lines = [
            user(local_ts(d1, 9, 0)),
            asst(local_ts(d1, 9, 1), "m1", tools=("Bash", "Bash", "Agent")),
            tool_result(local_ts(d1, 9, 2)),
            asst(local_ts(d1, 9, 2, 30), "m1", tools=("Read",)),         # same message id: one turn
            user(local_ts(d0, 14, 0)),                                    # ~29 h gap: idle
            asst(local_ts(d0, 14, 10), "m2", tools=("Task",)),            # 10 min gap: counted
            asst(local_ts(d0, 15, 0), "m3"),                              # 50 min gap: dropped
            user(local_ts(d0, 15, 5), isMeta=True),                       # meta: event, not a prompt (+5 min)
            user(local_ts(d0, 15, 6), text="<command-name>/x</command-name>"),  # wrapper: event, not a prompt (+1 min)
            user(local_ts(d0, 15, 7), isSidechain=True),                  # sidechain: ignored
            {"type": "something-new", "timestamp": local_ts(d0, 15, 8), "x": 1},  # unknown type: ignored
            {"type": "last-prompt", "lastPrompt": CANARY},
        ]
        self.write(SID, lines)
        r = self.run_scan()
        t = r["totals"]
        self.assertEqual((t["sessions"], t["userTurns"], t["assistantTurns"]), (1, 2, 3))
        self.assertEqual(t["toolCalls"], 5)
        self.assertEqual(t["subagents"], 2)
        self.assertEqual({x["name"]: x["count"] for x in r["tools"]}, {"Bash": 2, "Agent": 1, "Read": 1, "Task": 1})
        pd = {x["date"]: x for x in r["perDay"]}
        self.assertEqual(len(r["perDay"]), 30)
        self.assertEqual((pd[d1.isoformat()]["userTurns"], pd[d1.isoformat()]["assistantTurns"]), (1, 1))
        self.assertEqual((pd[d0.isoformat()]["userTurns"], pd[d0.isoformat()]["assistantTurns"]), (1, 2))
        self.assertAlmostEqual(pd[d1.isoformat()]["activeMinutes"], 2.5, places=1)
        self.assertAlmostEqual(pd[d0.isoformat()]["activeMinutes"], 16.0, places=1)
        self.assertEqual(r["byHour"][9], 1)
        self.assertEqual(r["byHour"][14], 1)
        self.assertEqual(sum(r["byWeekday"]), 2)
        self.assertEqual(r["byProject"][0]["project"], "C:/Repo/demo")
        self.assertEqual(r["sessionLength"]["medianTurns"], 2)

    def test_gap_rule_exact(self):
        d = self.today
        self.write(SID, [user(local_ts(d, 10, 0)), asst(local_ts(d, 10, 30), "a"), asst(local_ts(d, 11, 1), "b"),
                         asst(local_ts(d, 11, 2), "c")])
        r = self.run_scan()
        # 30 min counts (<= limit), 31 min is idle, 1 min counts.
        self.assertAlmostEqual(r["totals"]["activeMinutes"], 31.0, places=1)

    def test_tokens_and_models(self):
        d = self.today
        self.write(SID, [user(local_ts(d, 9, 0)), asst(local_ts(d, 9, 1), "m1", usage=(1, 2, 3, 4)),
                         asst(local_ts(d, 9, 2), "m1", usage=(1, 2, 3, 4)), asst(local_ts(d, 9, 3), "m2", usage=(5, 6, 7, 8))])
        m = self.run_scan()["models"]
        self.assertEqual(len(m), 1)
        self.assertEqual((m[0]["model"], m[0]["sessions"], m[0]["inputTokens"], m[0]["outputTokens"], m[0]["cacheReadTokens"]),
                         ("claude-test-1", 1, 6, 8, 10))  # duplicate message id counted once

    def test_partial_last_line_and_garbage(self):
        d = self.today
        self.write(SID, [user(local_ts(d, 9, 0)), asst(local_ts(d, 9, 1), "m1")],
                   raw_tail=b'not json\n{"type":"user","timestamp":"' + local_ts(d, 9, 5).encode() + b'","mess')
        r = self.run_scan()
        self.assertEqual((r["totals"]["userTurns"], r["totals"]["assistantTurns"]), (1, 1))

    def test_huge_line_regex_path(self):
        d = self.today
        pad = si.HUGE_LINE + 10
        big = '{"type":"user","timestamp":"%s","message":{"role":"user","content":[{"type":"image","source":{"data":"%s"}},{"type":"text","text":"%s"}]}}' % (
            local_ts(d, 9, 0), "A" * pad, CANARY)
        bigtr = '{"type":"user","timestamp":"%s","message":{"content":[{"type":"tool_result","tool_use_id":"z","content":"%s"}]}}' % (
            local_ts(d, 9, 1), "B" * pad)
        bigas = ('{"type":"assistant","timestamp":"%s","message":{"id":"h","model":"claude-huge","content":"%s",'
                 '"usage":{"input_tokens":7,"output_tokens":9,"cache_read_input_tokens":11,"cache_creation_input_tokens":13}}}') % (
            local_ts(d, 9, 2), "C" * pad)
        self.write(SID, [big.encode(), bigtr.encode(), bigas.encode()])
        r = self.run_scan()
        self.assertEqual((r["totals"]["userTurns"], r["totals"]["assistantTurns"]), (1, 1))
        self.assertEqual(r["models"][0]["model"], "claude-huge")
        self.assertEqual(r["models"][0]["outputTokens"], 9)
        self.assertAlmostEqual(r["totals"]["activeMinutes"], 2.0, places=1)

    def test_days_clamped_and_old_files_skipped(self):
        p = self.write(SID, [user(local_ts(self.today, 9, 0))])
        old = time.time() - 200 * 86400
        os.utime(p, (old, old))
        r = self.run_scan(7)
        self.assertEqual(len(r["perDay"]), 7)
        self.assertEqual(r["totals"]["sessions"], 0)
        self.assertEqual(len(self.ins.get(9999)["perDay"]), 120)
        self.assertEqual(len(self.ins.get(0)["perDay"]), 1)

    def test_week_over_week(self):
        d0, dl = self.today, self.today - timedelta(days=8)
        self.write(SID, [user(local_ts(d0, 9, 0)), user(local_ts(d0, 9, 1))])
        self.write(SID2, [user(local_ts(dl, 9, 0))])
        w = self.run_scan(30)["weekOverWeek"]
        self.assertEqual((w["thisWeek"]["sessions"], w["thisWeek"]["userTurns"]), (1, 2))
        self.assertEqual((w["lastWeek"]["sessions"], w["lastWeek"]["userTurns"]), (1, 1))

    def test_non_session_files_ignored(self):
        with open(os.path.join(self.pd, "notes.jsonl"), "w") as f:
            f.write(json.dumps(user(local_ts(self.today, 9, 0))) + "\n")
        self.assertEqual(self.run_scan()["totals"]["sessions"], 0)

    def test_warming_status_before_first_scan(self):
        r = self.ins.build(30)
        self.assertEqual(r["status"], "warming")
        self.assertEqual(r["totals"]["sessions"], 0)


class Cache(Base):
    def test_cache_invalidates_on_change_and_reuses_otherwise(self):
        d = self.today
        p = self.write(SID, [user(local_ts(d, 9, 0))])
        self.assertEqual(self.run_scan()["totals"]["userTurns"], 1)
        calls = []
        orig = si.parse_file
        si.parse_file = lambda *a: (calls.append(a[0]), orig(*a))[1]
        try:
            self.ins.scan()
            self.assertEqual(calls, [])  # unchanged: not re-parsed
            with open(p, "ab") as f:
                f.write((json.dumps(user(local_ts(d, 9, 1))) + "\n").encode())
            self.ins.scan()
            self.assertEqual(len(calls), 1)
        finally:
            si.parse_file = orig
        self.assertEqual(self.ins.build(30)["totals"]["userTurns"], 2)
        os.remove(p)
        self.ins.scan()
        self.assertEqual(self.ins.build(30)["totals"]["sessions"], 0)


class Privacy(Base):
    def test_no_message_text_or_tool_input_in_response(self):
        d = self.today
        self.write(SID, [user(local_ts(d, 9, 0)), asst(local_ts(d, 9, 1), "m1", tools=("Bash", "Agent")), tool_result(local_ts(d, 9, 2)),
                         {"type": "last-prompt", "lastPrompt": CANARY}])
        big = '{"type":"user","timestamp":"%s","message":{"content":"%s %s"}}' % (local_ts(d, 9, 3), CANARY, "A" * (si.HUGE_LINE + 5))
        self.write(SID2, [big.encode()])
        blob = json.dumps(self.run_scan())
        self.assertNotIn(CANARY, blob)
        self.assertNotIn(self.root, blob)
        keys = set()

        def walk(o):
            if isinstance(o, dict):
                keys.update(o)
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(json.loads(blob))
        for bad in ("text", "content", "prompt", "message", "cwd", "path", "command"):
            self.assertNotIn(bad, keys)
        # "input" is allowed only as a token count (subagentTokens / models[].subagent), never as a tool input
        ints = []

        def vals(o):
            if isinstance(o, dict):
                if "input" in o:
                    ints.append(o["input"])
                for v in o.values():
                    vals(v)
            elif isinstance(o, list):
                for v in o:
                    vals(v)
        vals(json.loads(blob))
        self.assertTrue(all(isinstance(v, int) for v in ints))


if __name__ == "__main__":
    unittest.main()
