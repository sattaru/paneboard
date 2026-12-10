"""Run: python -m unittest discover -s tests -v   (from the Paneboard folder). Synthetic fixtures only, no real transcripts.

Covers the token-efficiency additions to the session parsers: hourly token buckets, cache creation, subagent (sidechain)
tokens, tool_result sizes, hourly_tokens(), and the max_age_days windowing.
"""
import json
import os
import sys
import time
import unittest
from datetime import timedelta

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "tests"))
from paneboard import agy_insights as ai  # noqa: E402
from paneboard import session_insights as si  # noqa: E402
import test_agy_insights as tai  # noqa: E402
from test_session_insights import CANARY, SID, SID2, Base, asst, local_ts, tool_result, user  # noqa: E402

SID3 = "33333333-3333-3333-3333-333333333333"


def asst_tool(ts, mid, tool_id, name, usage=(1, 1, 1, 1), model="claude-test-1", sidechain=False):
    o = {"type": "assistant", "timestamp": ts, "message": {"id": mid, "role": "assistant", "model": model, "content": [
        {"type": "text", "text": CANARY}, {"type": "tool_use", "id": tool_id, "name": name, "input": {"command": CANARY}}],
        "usage": {"input_tokens": usage[0], "output_tokens": usage[1], "cache_read_input_tokens": usage[2],
                  "cache_creation_input_tokens": usage[3]}}}
    if sidechain:
        o["isSidechain"] = True
    return o


def result(ts, tool_id, content, sidechain=False):
    o = {"type": "user", "timestamp": ts, "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tool_id, "content": content}]}}
    if sidechain:
        o["isSidechain"] = True
    return o


def side(ts, mid, usage=(100, 200, 300, 400), model="claude-test-1", tools=()):
    o = asst(ts, mid, tools=tools, model=model, usage=usage)
    o["isSidechain"] = True
    return o


class Hourly(Base):
    def test_hourly_buckets_sum_to_per_day_model_totals(self):
        d0, d1 = self.today, self.today - timedelta(days=1)
        self.write(SID, [user(local_ts(d1, 9, 0)), asst(local_ts(d1, 9, 5), "a", usage=(1, 2, 3, 4)),
                         asst(local_ts(d1, 10, 5), "b", usage=(10, 20, 30, 40)),
                         asst(local_ts(d1, 10, 6), "b", usage=(10, 20, 30, 40)),         # duplicate id: once
                         asst(local_ts(d0, 23, 59), "c", usage=(5, 6, 7, 8), model="claude-other")])
        self.write(SID2, [asst(local_ts(d1, 9, 30), "z", usage=(100, 200, 300, 400))])
        self.ins.scan()
        hours = self.ins.hourly_tokens(30)
        self.assertEqual([h["hour"] for h in hours], ["%sT09" % d1, "%sT10" % d1, "%sT23" % d0])
        h9 = hours[0]
        self.assertEqual((h9["input"], h9["output"], h9["cacheRead"], h9["cacheCreation"]), (101, 202, 303, 404))
        # cross-check against the per-model totals of build()
        r = self.ins.build(30)
        tot = [0, 0, 0, 0]
        for m in r["models"]:
            for i, k in enumerate(("inputTokens", "outputTokens", "cacheReadTokens", "cacheCreationTokens")):
                tot[i] += m[k]
        self.assertEqual(tot, [sum(h[k] for h in hours) for k in ("input", "output", "cacheRead", "cacheCreation")])
        self.assertEqual(tot, [116, 228, 340, 452])

    def test_only_hours_with_tokens_are_stored(self):
        d = self.today
        self.write(SID, [user(local_ts(d, 9, 0)), user(local_ts(d, 11, 0))])
        self.ins.scan()
        self.assertEqual(self.ins.hourly_tokens(30), [])
        for r in self.ins.cache.values():
            for day in r[2]["days"].values():
                self.assertEqual(day["hr"], {})

    def test_hourly_tokens_ordering_and_range_filter(self):
        d0 = self.today
        far = self.today - timedelta(days=20)
        near = self.today - timedelta(days=3)
        self.write(SID, [asst(local_ts(d0, 15, 0), "n1"), asst(local_ts(far, 8, 0), "f1"), asst(local_ts(near, 12, 0), "m1")])
        self.ins.scan()
        all_hours = [h["hour"] for h in self.ins.hourly_tokens(30)]
        self.assertEqual(all_hours, sorted(all_hours))
        self.assertEqual(len(all_hours), 3)
        recent = [h["hour"] for h in self.ins.hourly_tokens(5)]
        self.assertEqual(recent, ["%sT12" % near, "%sT15" % d0])
        self.assertEqual(len(self.ins.hourly_tokens(0)), 1)  # clamped to one day

    def test_hourly_tokens_does_not_read_files(self):
        self.write(SID, [asst(local_ts(self.today, 9, 0), "a")])
        self.ins.scan()
        calls = []
        orig = si.parse_file
        si.parse_file = lambda *a: (calls.append(a), orig(*a))[1]
        try:
            self.assertEqual(len(self.ins.hourly_tokens(30)), 1)
        finally:
            si.parse_file = orig
        self.assertEqual(calls, [])


class CacheCreation(Base):
    def test_cache_creation_exposed_and_old_keys_kept(self):
        d = self.today
        self.write(SID, [user(local_ts(d, 9, 0)), asst(local_ts(d, 9, 1), "m1", usage=(1, 2, 3, 4)),
                         asst(local_ts(d, 9, 2), "m2", usage=(5, 6, 7, 8))])
        m = self.run_scan()["models"][0]
        self.assertEqual((m["inputTokens"], m["outputTokens"], m["cacheReadTokens"], m["cacheCreationTokens"]), (6, 8, 10, 12))
        self.assertEqual(m["sessions"], 1)

    def test_huge_line_path_reads_cache_creation(self):
        pad = si.HUGE_LINE + 10
        bigas = ('{"type":"assistant","timestamp":"%s","message":{"id":"h","model":"claude-huge","content":"%s",'
                 '"usage":{"input_tokens":7,"output_tokens":9,"cache_read_input_tokens":11,"cache_creation_input_tokens":13}}}') % (
            local_ts(self.today, 9, 2), "C" * pad)
        self.write(SID, [bigas.encode()])
        r = self.run_scan()
        self.assertEqual(r["models"][0]["cacheCreationTokens"], 13)
        self.assertEqual(self.ins.hourly_tokens(30)[0]["cacheCreation"], 13)


class Subagent(Base):
    def test_sidechain_tokens_counted_once_and_not_as_turns_tools_or_time(self):
        d = self.today
        lines = [user(local_ts(d, 9, 0)), asst(local_ts(d, 9, 1), "m1", usage=(1, 2, 3, 4)),
                 side(local_ts(d, 9, 20), "s1", usage=(100, 200, 300, 400), tools=("Bash", "Agent")),
                 side(local_ts(d, 9, 21), "s1", usage=(100, 200, 300, 400)),            # same id again: once
                 side(local_ts(d, 9, 22), "s2", usage=(1, 1, 1, 1), model="claude-sub-only"),
                 user(local_ts(d, 9, 25), isSidechain=True),
                 result(local_ts(d, 9, 26), "nope", "S" * 500, sidechain=True)]
        self.write(SID, lines)
        baseline = [user(local_ts(d, 9, 0)), asst(local_ts(d, 9, 1), "m1", usage=(1, 2, 3, 4))]
        self.write(SID2, baseline)
        r = self.run_scan()
        t = r["totals"]
        # SID and SID2 both have exactly 1 user turn / 1 assistant turn and 1 minute of active time
        self.assertEqual((t["sessions"], t["userTurns"], t["assistantTurns"]), (2, 2, 2))
        self.assertEqual((t["toolCalls"], t["subagents"]), (0, 0))
        self.assertAlmostEqual(t["activeMinutes"], 2.0, places=1)
        self.assertEqual(r["tools"], [])
        self.assertEqual(r["toolOutputTotals"]["results"], 0)
        self.assertEqual(r["subagentTokens"], {"input": 101, "output": 201, "cacheRead": 301, "cacheCreation": 401})
        main = next(m for m in r["models"] if m["model"] == "claude-test-1")
        self.assertEqual((main["inputTokens"], main["outputTokens"]), (2, 4))   # main totals unchanged by sidechain
        self.assertEqual(main["subagent"], {"input": 100, "output": 200, "cacheRead": 300, "cacheCreation": 400})
        only = next(m for m in r["models"] if m["model"] == "claude-sub-only")
        self.assertEqual((only["inputTokens"], only["sessions"], only["subagent"]["input"]), (0, 0, 1))
        # hourly: sidechain is reported separately from main
        h = self.ins.hourly_tokens(30)
        self.assertEqual(len(h), 1)
        self.assertEqual((h[0]["input"], h[0]["subagent"]["input"], h[0]["subagent"]["cacheCreation"]), (2, 101, 401))

    def test_sidechain_only_day_still_reports_tokens(self):
        d = self.today
        self.write(SID, [side(local_ts(d, 9, 20), "s1")])
        r = self.run_scan()
        self.assertEqual(r["totals"]["sessions"], 0)
        self.assertEqual(r["subagentTokens"]["output"], 200)

    def test_sidechain_tokens_outside_range_excluded(self):
        old = self.today - timedelta(days=40)
        self.write(SID, [side(local_ts(old, 9, 0), "s1")])
        self.assertEqual(self.run_scan(7)["subagentTokens"]["input"], 0)
        self.assertEqual(self.ins.build(60)["subagentTokens"]["input"], 100)

    def test_huge_sidechain_line_is_not_a_turn(self):
        pad = si.HUGE_LINE + 10
        big = ('{"type":"assistant","isSidechain":true,"timestamp":"%s","message":{"id":"h","model":"claude-huge","content":"%s",'
               '"usage":{"input_tokens":7,"output_tokens":9,"cache_read_input_tokens":11,"cache_creation_input_tokens":13}}}') % (
            local_ts(self.today, 9, 2), "C" * pad)
        self.write(SID, [big.encode()])
        r = self.run_scan()
        self.assertEqual(r["totals"]["assistantTurns"], 0)
        self.assertEqual(r["subagentTokens"], {"input": 7, "output": 9, "cacheRead": 11, "cacheCreation": 13})


class ToolOutput(Base):
    def test_sizes_mapped_by_tool_use_id(self):
        d = self.today
        lines = [user(local_ts(d, 9, 0)),
                 asst_tool(local_ts(d, 9, 1), "a1", "tu1", "Bash"),
                 result(local_ts(d, 9, 2), "tu1", "x" * 100),
                 asst_tool(local_ts(d, 9, 3), "a2", "tu2", "Read"),
                 result(local_ts(d, 9, 4), "tu2", [{"type": "text", "text": "y" * 30}, {"type": "text", "text": "z" * 20},
                                                  {"type": "image", "source": {"data": "I" * 5000}}]),
                 asst_tool(local_ts(d, 9, 5), "a3", "tu3", "Bash"),
                 result(local_ts(d, 9, 6), "tu3", "w" * 50),
                 result(local_ts(d, 9, 7), "ghost", "q" * 7),                # unknown tool_use_id
                 tool_result(local_ts(d, 9, 8))]                              # helper result: id t1, content = CANARY
        self.write(SID, lines)
        r = self.run_scan()
        by = {x["name"]: x for x in r["toolOutput"]}
        self.assertEqual((by["Bash"]["results"], by["Bash"]["chars"]), (2, 150))
        self.assertEqual((by["Read"]["results"], by["Read"]["chars"]), (1, 50))     # image block adds 0 chars
        self.assertEqual((by["(unknown)"]["results"], by["(unknown)"]["chars"]), (2, 7 + len(CANARY)))
        self.assertEqual([x["name"] for x in r["toolOutput"]][0], "Bash")           # sorted by chars descending
        tt = r["toolOutputTotals"]
        self.assertEqual((tt["results"], tt["chars"], tt["images"], tt["approximate"]), (5, 150 + 50 + 7 + len(CANARY), 1, 0))
        self.assertEqual(r["totals"]["userTurns"], 1)                               # results are still not prompts

    def test_top_12_only(self):
        d = self.today
        lines = []
        for i in range(15):
            lines.append(asst_tool(local_ts(d, 9, 0, i), "m%d" % i, "t%d" % i, "Tool%02d" % i))
            lines.append(result(local_ts(d, 9, 1, i), "t%d" % i, "x" * (i + 1)))
        self.write(SID, lines)
        r = self.run_scan()
        self.assertEqual(len(r["toolOutput"]), 12)
        self.assertEqual(r["toolOutput"][0]["name"], "Tool14")
        self.assertEqual(r["toolOutputTotals"]["results"], 15)

    def test_huge_line_approximation_counter(self):
        d = self.today
        pad = si.HUGE_LINE + 10
        bigtr = '{"type":"user","timestamp":"%s","message":{"content":[{"type":"tool_result","tool_use_id":"tu9","content":"%s"}]}}' % (
            local_ts(d, 9, 3), "B" * pad)
        self.write(SID, [asst_tool(local_ts(d, 9, 1), "a1", "tu9", "Grep"), bigtr.encode()])
        r = self.run_scan()
        tt = r["toolOutputTotals"]
        self.assertEqual((tt["results"], tt["approximate"]), (1, 1))
        self.assertGreaterEqual(r["toolOutput"][0]["chars"], pad)
        self.assertEqual(r["toolOutput"][0]["name"], "Grep")
        self.assertEqual(r["totals"]["userTurns"], 0)

    def test_toolOutput_keys_and_values_are_sizes_only(self):
        d = self.today
        self.write(SID, [asst_tool(local_ts(d, 9, 1), "a1", "tu1", "Bash"), result(local_ts(d, 9, 2), "tu1", CANARY)])
        r = self.run_scan()
        for row in r["toolOutput"]:
            self.assertEqual(set(row), {"name", "results", "chars"})
        self.assertEqual(r["toolOutput"][0]["chars"], len(CANARY))


class MaxAge(Base):
    def _old(self, sid, days):
        p = self.write(sid, [user(local_ts(self.today, 9, 0)), asst(local_ts(self.today, 9, 1), "o" + sid[:2])])
        t = time.time() - days * 86400
        os.utime(p, (t, t))
        return p

    def test_default_window_skips_old_files_and_wide_window_reuses(self):
        self.write(SID, [user(local_ts(self.today, 9, 0))])
        self._old(SID2, 200)
        calls = []
        orig = si.parse_file
        si.parse_file = lambda *a: (calls.append(os.path.basename(a[0])), orig(*a))[1]
        try:
            self.ins.scan()
            self.assertEqual(calls, [SID + ".jsonl"])               # 200-day-old file not parsed by default
            self.assertEqual(self.ins.covered, 121)
            self.ins.scan(400)
            self.assertEqual(calls, [SID + ".jsonl", SID2 + ".jsonl"])   # parsed once for 400
            self.ins.scan()                                          # default window again: old entry kept, nothing re-parsed
            self.ins.scan(400)
            self.assertEqual(len(calls), 2)
            self.assertEqual(len(self.ins.cache), 2)                 # not evicted by the narrower scan
        finally:
            si.parse_file = orig

    def test_status_warming_until_requested_window_is_covered(self):
        self._old(SID2, 200)
        self.ins.scan()
        self.assertEqual(self.ins.build(30)["status"], "ready")
        self.assertEqual(self.ins.build(30, max_age_days=400)["status"], "warming")
        self.ins.scan(400)
        self.assertEqual(self.ins.build(30, max_age_days=400)["status"], "ready")

    def test_deleted_file_is_evicted_even_outside_default_window(self):
        p = self._old(SID2, 200)
        self.ins.scan(400)
        self.assertEqual(len(self.ins.cache), 1)
        os.remove(p)
        self.ins.scan()
        self.assertEqual(len(self.ins.cache), 0)

    def test_touch_widens_the_sticky_window_and_kick_covers_it(self):
        self._old(SID2, 200)
        self.ins.scan()
        self.ins.touch(400)
        self.assertEqual(self.ins.want, 400)
        for _ in range(100):
            if self.ins.covered >= 400:
                break
            time.sleep(0.05)
        self.assertEqual(self.ins.covered, 400)
        self.assertEqual(len(self.ins.cache), 1)

    def test_server_does_not_force_400_days(self):
        with open(os.path.join(HERE, "paneboard", "server.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("max_age_days=USAGE_MAX_AGE_DAYS", src)


class Privacy(Base):
    def test_new_fields_never_carry_text_paths_or_tool_input(self):
        d = self.today
        self.write(SID, [user(local_ts(d, 9, 0)), asst_tool(local_ts(d, 9, 1), "a1", "tu1", "Bash"),
                         result(local_ts(d, 9, 2), "tu1", [{"type": "text", "text": CANARY}, {"type": "image", "source": {"data": CANARY}}]),
                         side(local_ts(d, 9, 3), "s1", tools=("Bash",)), result(local_ts(d, 9, 4), "tu1", CANARY, sidechain=True)])
        big = '{"type":"user","timestamp":"%s","message":{"content":[{"type":"tool_result","tool_use_id":"tu1","content":"%s %s"}]}}' % (
            local_ts(d, 9, 5), CANARY, "A" * (si.HUGE_LINE + 5))
        self.write(SID2, [big.encode()])
        self.ins.scan()
        blob = json.dumps({"build": self.ins.build(30), "hourly": self.ins.hourly_tokens(30)})
        self.assertNotIn(CANARY, blob)
        self.assertNotIn(self.root, blob)
        self.assertNotIn("tu1", blob)


class Agy(unittest.TestCase):
    def setUp(self):
        self.t = tai.Base("setUp")
        self.t.setUp()

    def tearDown(self):
        self.t.tearDown()

    def test_agy_hourly_bucket_and_helper(self):
        t = self.t
        d = t.d0
        t.write("antigravity-cli", tai.CID1, [tai.user(tai.lts(d, 9, 0)),
                                              tai.planner(tai.lts(d, 9, 5), toks=(1, 2, 3)),
                                              tai.planner(tai.lts(d, 9, 50), toks=(10, 20, 30), model="agy-test-2"),
                                              tai.planner(tai.lts(d, 11, 0), toks=(100, 200, 300))])
        a = ai.AgyInsights(t.root)
        a.scan()
        hours = a.hourly_tokens(30, today=t.today)
        self.assertEqual([h["hour"] for h in hours], ["%sT09" % d, "%sT11" % d])
        self.assertEqual((hours[0]["input"], hours[0]["output"], hours[0]["cacheRead"], hours[0]["cacheCreation"]), (11, 22, 33, 0))
        self.assertEqual(hours[0]["subagent"], {"input": 0, "output": 0, "cacheRead": 0, "cacheCreation": 0})
        # equals the per-model totals in build()
        b = a.build(30, today=t.today)
        self.assertEqual(sum(m["inputTokens"] for m in b["models"]), sum(h["input"] for h in hours))
        self.assertEqual(sum(m["cacheReadTokens"] for m in b["models"]), sum(h["cacheRead"] for h in hours))
        self.assertEqual(a.hourly_tokens(0, today=d), [h for h in hours])  # clamped to 1 day: yesterday is the "today" here
        self.assertEqual(a.hourly_tokens(1, today=t.today), [])             # yesterday is out of a 1-day range
        blob = json.dumps(hours)
        self.assertNotIn(tai.CANARY, blob)

    def test_agy_max_age_window(self):
        t = self.t
        p = t.write("antigravity-cli", tai.CID1, [tai.user(tai.lts(t.d0, 9, 0)), tai.planner(tai.lts(t.d0, 9, 5))])
        old = time.time() - 200 * 86400
        os.utime(p, (old, old))
        a = ai.AgyInsights(t.root)
        a.scan()
        self.assertEqual(len(a.cache), 0)
        self.assertEqual(a.build(30, today=t.today, max_age_days=400)["status"], "warming")
        a.scan(400)
        self.assertEqual(len(a.cache), 1)
        a.scan()
        self.assertEqual(len(a.cache), 1)                                    # narrower scan does not evict
        self.assertEqual(a.build(30, today=t.today, max_age_days=400)["status"], "ready")


if __name__ == "__main__":
    unittest.main()
