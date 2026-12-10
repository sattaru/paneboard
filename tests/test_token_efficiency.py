"""Run: python -m unittest discover -s tests -v   (from the Paneboard folder). Synthetic data only; never reads the real CLAUDE.md."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "tests"))
from paneboard import token_efficiency as te  # noqa: E402
from test_session_insights import Base, asst, local_ts, user  # noqa: E402
from test_token_parser import SID3, asst_tool, result  # noqa: E402

CANARY = "CANARY-te-5521-do-not-leak"
NOW = datetime(2026, 12, 9, 12, 30)


def hr(day, hh, i=0, o=0, cr=0, cc=0, sub=None):
    return {"hour": "%sT%02d" % (day, hh), "input": i, "output": o, "cacheRead": cr, "cacheCreation": cc,
            "subagent": sub or {"input": 0, "output": 0, "cacheRead": 0, "cacheCreation": 0}}


def blocks_of(rows):
    return te.build_blocks(rows, "claude")


class FakeClaude:
    def __init__(self, rows, build=None, ready=True):
        self.rows, self._build, self.ready = rows, build, ready
        self.builds = 0

    def touch(self, max_age_days=None):
        pass

    def hourly_tokens(self, days, today=None):
        return self.rows

    def build(self, days):
        self.builds += 1
        b = {"status": "ready" if self.ready else "warming", "totals": {"assistantTurns": 100}, "models": [], "toolOutput": [],
             "toolOutputTotals": {"results": 0, "chars": 0, "images": 0, "approximate": 0}}
        b.update(self._build or {})
        return b


class FakeAgy(FakeClaude):
    def build(self, days):
        raise AssertionError("agy build is not used")


class TestBlocks(unittest.TestCase):
    def test_exactly_five_hours_starts_a_new_block(self):
        bl = blocks_of([hr("2026-12-09", 8, i=1), hr("2026-12-09", 13, i=1)])
        self.assertEqual(len(bl), 2)
        self.assertEqual(bl[0]["end"], datetime(2026, 12, 9, 13))
        self.assertEqual(bl[1]["start"], datetime(2026, 12, 9, 13))

    def test_bucket_inside_the_window_joins_the_block(self):
        bl = blocks_of([hr("2026-12-09", 8, i=1), hr("2026-12-09", 12, i=5)])
        self.assertEqual(len(bl), 1)
        self.assertEqual(bl[0]["tokens"], 6)

    def test_gap_resets_the_block_start(self):
        bl = blocks_of([hr("2026-12-09", 8, i=1), hr("2026-12-09", 20, i=1)])
        self.assertEqual([b["start"].hour for b in bl], [8, 20])

    def test_back_to_back_blocks(self):
        bl = blocks_of([hr("2026-12-09", 1, i=1), hr("2026-12-09", 6, i=1), hr("2026-12-09", 11, i=1)])
        self.assertEqual([b["start"].hour for b in bl], [1, 6, 11])
        self.assertEqual([b["end"].hour for b in bl], [6, 11, 16])

    def test_block_tokens_exclude_cache_reads_which_are_separate(self):
        bl = blocks_of([hr("2026-12-09", 8, i=1, o=2, cr=1000, cc=4)])
        self.assertEqual((bl[0]["tokens"], bl[0]["cacheRead"]), (7, 1000))

    def test_cache_read_only_hour_still_opens_a_block(self):
        bl = blocks_of([hr("2026-12-09", 8, cr=50)])
        self.assertEqual((len(bl), bl[0]["tokens"], bl[0]["cacheRead"]), (1, 0, 50))

    def test_public_block_shape_and_minutes(self):
        rows = [hr("2026-12-09", 8, i=1), hr("2026-12-09", 10, i=1)]
        out = te.tool_blocks(rows, "agy", 30, NOW)["blocks"][0]
        self.assertEqual(set(out), {"start", "end", "tokens", "cacheRead", "minutes", "tool"})
        self.assertEqual((out["tool"], out["minutes"]), ("agy", 180))   # 08:00 to the end of the 10:xx bucket
        self.assertEqual(out["end"], "2026-12-09T13:00")

    def test_days_window_filters_old_blocks_in_list_only(self):
        rows = [hr("2026-12-01", 8, i=1), hr("2026-12-09", 8, i=1)]
        self.assertEqual(len(te.tool_blocks(rows, "claude", 3, NOW)["blocks"]), 1)
        self.assertEqual(len(te.tool_blocks(rows, "claude", 30, NOW)["blocks"]), 2)

    def test_malformed_hour_keys_ignored(self):
        self.assertEqual(blocks_of([{"hour": "garbage", "input": 1, "output": 0, "cacheRead": 0, "cacheCreation": 0}]), [])


class TestCurrentBlock(unittest.TestCase):
    def test_active_block(self):
        cb = te.tool_blocks([hr("2026-12-09", 10, i=100)], "claude", 30, NOW)["currentBlock"]
        self.assertTrue(cb["active"])
        self.assertEqual((cb["elapsedMinutes"], cb["remainingMinutes"]), (150, 150))
        self.assertEqual(cb["endsAt"], "2026-12-09T15:00")
        self.assertTrue(cb["estimate"])

    def test_completed_block_is_not_current(self):
        cb = te.tool_blocks([hr("2026-12-09", 6, i=100)], "claude", 30, NOW)["currentBlock"]    # ended 11:00
        self.assertEqual(cb, {"active": False, "estimate": True})
        self.assertEqual(te.tool_blocks([], "claude", 30, NOW)["currentBlock"]["active"], False)

    def test_exact_end_is_not_active(self):
        cb = te.tool_blocks([hr("2026-12-09", 8, i=1)], "claude", 30, datetime(2026, 12, 9, 13, 0))["currentBlock"]
        self.assertFalse(cb["active"])

    def test_burn_rate_uses_last_hour_with_fractional_buckets(self):
        # now 12:30, window 11:30-12:30. Bucket 12 (3000, spread over 12:00-12:30) fully inside; bucket 11 (6000 over 60 min)
        # contributes half. Bucket 10 is outside the window.
        rows = [hr("2026-12-09", 10, i=6000), hr("2026-12-09", 11, i=6000), hr("2026-12-09", 12, i=3000)]
        cb = te.tool_blocks(rows, "claude", 30, NOW)["currentBlock"]
        self.assertEqual(cb["burnRateTokensPerMin"], 100.0)           # (3000 + 3000) / 60
        self.assertEqual(cb["tokens"], 15000)
        self.assertEqual(cb["projectedBlockTokens"], 15000 + 100 * 150)   # remaining 150 min (block starts 10:00)

    def test_burn_rate_window_shrinks_for_a_young_block(self):
        rows = [hr("2026-12-09", 12, i=3000)]
        cb = te.tool_blocks(rows, "claude", 30, datetime(2026, 12, 9, 12, 10))["currentBlock"]
        self.assertEqual(cb["burnRateTokensPerMin"], 300.0)           # all 3000 tokens in the 10 elapsed minutes
        self.assertEqual(cb["projectedBlockTokens"], 9000)            # raw 3000 + 300*290 = 90000, capped at 3x because elapsed < 30
        self.assertIn("Estimate", cb["burnRateNote"])

    def test_projection_not_capped_after_30_minutes(self):
        rows = [hr("2026-12-09", 12, i=3000)]
        cb = te.tool_blocks(rows, "claude", 30, datetime(2026, 12, 9, 12, 30))["currentBlock"]
        self.assertEqual(cb["burnRateTokensPerMin"], 100.0)
        self.assertEqual(cb["projectedBlockTokens"], 3000 + 100 * 270)

    def test_burn_rate_none_in_the_first_minute(self):
        cb = te.tool_blocks([hr("2026-12-09", 12, i=10)], "claude", 30, datetime(2026, 12, 9, 12, 0, 30))["currentBlock"]
        self.assertIsNone(cb["burnRateTokensPerMin"])
        self.assertIsNone(cb["projectedBlockTokens"])


class TestP90AndBands(unittest.TestCase):
    PAST = [("2026-12-05", 8, 1000), ("2026-12-05", 18, 2000), ("2026-12-06", 8, 3000), ("2026-12-07", 8, 4000), ("2026-12-08", 8, 10000)]

    def rows(self, past, cur):
        return [hr(d, h, i=t) for d, h, t in past] + [hr("2026-12-09", 12, i=cur)]

    def test_fewer_than_three_completed_blocks_gives_null(self):
        cb = te.tool_blocks(self.rows(self.PAST[:2], 5000), "claude", 30, NOW)["currentBlock"]
        self.assertEqual(cb["completedBlocksForP90"], 2)
        self.assertIsNone(cb["p90Tokens"])
        self.assertIsNone(cb["vsP90"])
        self.assertIsNone(cb["band"])

    def test_p90_ratio_and_band(self):
        cb = te.tool_blocks(self.rows(self.PAST, 7000), "claude", 30, NOW)["currentBlock"]
        self.assertEqual((cb["completedBlocksForP90"], cb["p90Tokens"]), (5, 10000))
        self.assertEqual((cb["vsP90"], cb["band"]), (0.7, "amber"))
        self.assertEqual(te.tool_blocks(self.rows(self.PAST, 6900), "claude", 30, NOW)["currentBlock"]["band"], "green")
        self.assertEqual(te.tool_blocks(self.rows(self.PAST, 10000), "claude", 30, NOW)["currentBlock"]["band"], "amber")
        self.assertEqual(te.tool_blocks(self.rows(self.PAST, 10100), "claude", 30, NOW)["currentBlock"]["band"], "red")

    def test_blocks_older_than_192_hours_are_not_in_the_p90(self):
        old = [("2026-11-20", 8, 99999)] + self.PAST[:2]
        cb = te.tool_blocks(self.rows(old, 5), "claude", 30, NOW)["currentBlock"]
        self.assertEqual(cb["completedBlocksForP90"], 2)
        self.assertIsNone(cb["band"])

    def test_band_thresholds(self):
        self.assertIsNone(te.band_for(None))
        self.assertEqual([te.band_for(x) for x in (0.0, 0.699, 0.7, 1.0, 1.001, 3)],
                         ["green", "green", "amber", "amber", "red", "red"])

    def test_percentile90(self):
        self.assertIsNone(te.percentile90([]))
        self.assertEqual(te.percentile90([5]), 5)
        self.assertEqual(te.percentile90(list(range(1, 11))), 9)


class TestCache(unittest.TestCase):
    def test_hit_rate_math_and_zero_denominators(self):
        rows = [hr("2026-12-08", 9, i=10, cr=80, cc=10), hr("2026-12-08", 10, i=0, cr=0, cc=0), hr("2026-12-09", 9)]
        c = te.cache_efficiency(rows)
        self.assertEqual(c["overall"]["hitRate"], 0.8)
        self.assertEqual([d["date"] for d in c["perDay"]], ["2026-12-08", "2026-12-09"])
        self.assertEqual(c["perDay"][0]["hitRate"], 0.8)
        self.assertIsNone(c["perDay"][1]["hitRate"])
        self.assertIsNone(te.cache_efficiency([])["overall"]["hitRate"])
        self.assertEqual(te.cache_efficiency([])["perDay"], [])

    def test_agy_has_no_cache_creation(self):
        c = te.cache_efficiency([hr("2026-12-08", 9, i=25, cr=75, cc=999)], has_cc=False)
        self.assertEqual(c["overall"]["hitRate"], 0.75)
        self.assertIsNone(c["overall"]["cacheCreation"])
        self.assertIsNone(c["perDay"][0]["cacheCreation"])

    def test_per_model_rows(self):
        m = [{"model": "a", "inputTokens": 10, "cacheReadTokens": 80, "cacheCreationTokens": 10},
             {"model": "b", "inputTokens": 0, "cacheReadTokens": 0, "cacheCreationTokens": 0}]
        pm = te.cache_efficiency([], m)["perModel"]
        self.assertEqual((pm[0]["hitRate"], pm[1]["hitRate"]), (0.8, None))


class TestToolOutput(unittest.TestCase):
    def test_shares_sum_to_100_with_other_row(self):
        rows = [{"name": "Bash", "results": 3, "chars": 333}, {"name": "Read", "results": 2, "chars": 333}]
        out = te.tool_output(rows, {"results": 7, "chars": 1000, "images": 1, "approximate": 0})
        self.assertEqual([t["name"] for t in out["tools"]], ["Bash", "Read", "other"])
        self.assertAlmostEqual(sum(t["sharePct"] for t in out["tools"]), 100.0, places=6)
        self.assertEqual(out["tools"][2]["chars"], 334)
        self.assertEqual((out["unit"], out["images"], out["totalChars"]), ("characters", 1, 1000))
        self.assertNotIn("approx", out)

    def test_exact_list_has_no_other_row_and_approx_note(self):
        rows = [{"name": "A", "results": 1, "chars": 1}, {"name": "B", "results": 1, "chars": 1}, {"name": "C", "results": 1, "chars": 1}]
        out = te.tool_output(rows, {"results": 3, "chars": 3, "images": 0, "approximate": 2})
        self.assertEqual(len(out["tools"]), 3)
        self.assertAlmostEqual(sum(t["sharePct"] for t in out["tools"]), 100.0, places=6)
        self.assertIn("approx", out)

    def test_empty(self):
        out = te.tool_output([], {"results": 0, "chars": 0})
        self.assertEqual((out["tools"], out["totalChars"]), ([], 0))


class TestContextOverhead(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="dock-te-")
        self.g = os.path.join(self.d, "global-CLAUDE.md")
        self.p1 = os.path.join(self.d, "proj1.md")
        self.p2 = os.path.join(self.d, "missing.md")
        self.mem = os.path.join(self.d, "memory")
        os.makedirs(self.mem)
        with open(self.g, "w", encoding="utf-8") as f:
            f.write(("%s\n" % CANARY) + "x" * 395 + "\n")                  # 2 lines, ~420 chars
        with open(self.p1, "w", encoding="utf-8") as f:
            f.write("p" * 80)
        with open(os.path.join(self.mem, "MEMORY.md"), "w", encoding="utf-8") as f:
            f.write("# idx\n- [One](one.md) - hook\n- [Two](two.md) - hook\nplain line\n")
        for n in ("one.md", "two.md", "extra.md"):
            with open(os.path.join(self.mem, n), "w", encoding="utf-8") as f:
                f.write("t" * 40 + CANARY)
        with open(os.path.join(self.mem, "notes.txt"), "w") as f:
            f.write("not counted")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def over(self, turns=10):
        return te.context_overhead(self.g, (self.p1, self.p2), self.mem, turns)

    def test_items_and_flags(self):
        o = self.over()
        labels = [i["label"] for i in o["items"]]
        self.assertEqual(labels, ["Global CLAUDE.md", "Project CLAUDE.md", "Memory index", "Memory topic files (3)"])
        g, p, m, t = o["items"]
        self.assertEqual((g["lines"], g["alwaysLoaded"]), (2, True))
        self.assertEqual(g["bytes"], os.path.getsize(self.g))
        self.assertEqual(g["estTokens"], round((len(CANARY) + 1 + 395 + 1) / 4))
        self.assertEqual((p["files"], p["bytes"], p["estTokens"]), (1, 80, 20))
        self.assertEqual((m["alwaysLoaded"], m["indexedEntries"], m["lines"]), (True, 2, 4))
        self.assertEqual((t["alwaysLoaded"], t["files"], t["lines"]), (False, 3, None))
        self.assertEqual(t["bytes"], 3 * (40 + len(CANARY)))
        self.assertIn("only when", t["note"])

    def test_totals_and_upper_bound_use_always_loaded_items(self):
        o = self.over(turns=10)
        always = sum(i["estTokens"] for i in o["items"] if i["alwaysLoaded"])
        self.assertEqual(o["alwaysLoadedEstTokens"], always)
        self.assertEqual(o["totalEstTokens"], sum(i["estTokens"] for i in o["items"]))
        self.assertGreater(o["totalEstTokens"], always)
        self.assertEqual(o["fixedInputTokensUpperBound"], always * 10)
        self.assertIn("cache", o["caveat"])

    def test_missing_everything_is_harmless(self):
        o = te.context_overhead(os.path.join(self.d, "no.md"), (os.path.join(self.d, "no2.md"),), os.path.join(self.d, "nodir"), 5)
        self.assertEqual((o["items"], o["totalEstTokens"], o["fixedInputTokensUpperBound"]), ([], 0, 0))

    def test_response_has_no_content_names_or_paths(self):
        blob = json.dumps(self.over())
        self.assertNotIn(CANARY, blob)
        self.assertNotIn(self.d, blob)
        self.assertNotIn(os.path.basename(self.d), blob)
        for name in ("global-CLAUDE", "proj1", "one.md", "two.md", "extra.md", "notes"):
            self.assertNotIn(name, blob)


class TestClass(unittest.TestCase):
    def make(self, rows=(), build=None, ready=True, arows=()):
        return te.TokenEfficiency(FakeClaude(list(rows), build, ready), FakeAgy(list(arows)), global_md="/nonexistent/a",
                                  project_mds=("/nonexistent/b",), memory_dir="/nonexistent/c")

    def test_response_shape(self):
        t = self.make([hr("2026-12-09", 10, i=100, cr=300, cc=100)], arows=[hr("2026-12-09", 10, i=5, o=5, cr=20)])
        r = t.get(30, now=NOW)
        self.assertEqual(set(r), {"generatedAt", "days", "status", "estimate", "note", "claude", "agy", "contextOverhead", "privacy"})
        self.assertEqual(set(r["claude"]), {"blocks", "currentBlock", "cache", "toolOutput", "subagentTokensIncluded", "subagentNote"})
        self.assertEqual(set(r["agy"]), {"blocks", "currentBlock", "cache"})
        self.assertTrue(r["estimate"])
        self.assertIn("hourly", r["note"])
        self.assertEqual(r["claude"]["blocks"][0]["tokens"], 200)
        self.assertEqual(r["agy"]["blocks"][0]["tool"], "agy")
        self.assertEqual(r["claude"]["cache"]["overall"]["hitRate"], 0.6)    # 300 / (300 + 100 + 100)
        self.assertEqual(r["agy"]["cache"]["overall"]["hitRate"], 0.8)       # 20 / (20 + 5)

    def test_subagent_flag_is_data_driven(self):
        none = self.make([hr("2026-12-09", 10, i=1)]).get(30, now=NOW)["claude"]
        self.assertFalse(none["subagentTokensIncluded"])
        self.assertIn("not included", none["subagentNote"])
        sub = {"input": 7, "output": 0, "cacheRead": 0, "cacheCreation": 0}
        some = self.make([hr("2026-12-09", 10, i=1, sub=sub)]).get(30, now=NOW)["claude"]
        self.assertTrue(some["subagentTokensIncluded"])
        self.assertNotIn("subagentNote", some)
        self.assertEqual(some["blocks"][0]["tokens"], 8)                      # subagent tokens count toward the block

    def test_status_warming_until_both_parsers_ready(self):
        self.assertEqual(self.make(ready=False).get(30, now=NOW)["status"], "warming")
        self.assertEqual(self.make(ready=True).get(30, now=NOW)["status"], "ready")
        t = self.make(ready=True)
        t.agy.ready = False
        self.assertEqual(t.get(30, now=NOW)["status"], "warming")

    def test_days_clamped(self):
        t = self.make()
        self.assertEqual(t.get(0, now=NOW)["days"], 1)
        self.assertEqual(t.get(9999, now=NOW)["days"], 120)

    def test_ttl_cache_serves_stale_and_refreshes_in_background(self):
        t = self.make()
        t.get(30)
        t.get(30)
        self.assertEqual(t.claude.builds, 1)                                   # second call served from the cache
        t.ttl = 0
        t.get(30)                                                              # stale: served immediately, rebuild kicked
        for _ in range(100):
            if t.claude.builds >= 2:
                break
            time.sleep(0.02)
        self.assertGreaterEqual(t.claude.builds, 2)

    def test_kick_never_raises(self):
        t = self.make()
        t.claude.build = lambda days: 1 / 0
        t.kick(30)
        time.sleep(0.1)


class TestRealParserIntegration(Base):
    def test_tool_output_cache_and_no_leaks_end_to_end(self):
        d = self.today
        self.write(SID3, [user(local_ts(d, 9, 0)),
                          asst_tool(local_ts(d, 9, 1), "m1", "t1", "Bash", usage=(10, 20, 80, 10)),
                          result(local_ts(d, 9, 2), "t1", CANARY * 10),
                          asst_tool(local_ts(d, 9, 3), "m2", "t2", "Read", usage=(1, 2, 3, 4)),
                          result(local_ts(d, 9, 4), "t2", CANARY)])
        self.ins.scan()

        class Agy(FakeAgy):
            pass
        t = te.TokenEfficiency(self.ins, Agy([]), global_md="/nonexistent/a", project_mds=(), memory_dir="/nonexistent/c")
        r = t.build(30)
        blob = json.dumps(r)
        self.assertNotIn(CANARY, blob)
        self.assertNotIn(self.root, blob)
        self.assertNotIn("sat" + "ta", blob.lower())
        tools = {x["name"]: x for x in r["claude"]["toolOutput"]["tools"]}
        self.assertEqual(tools["Bash"]["chars"], len(CANARY) * 10)
        self.assertAlmostEqual(sum(x["sharePct"] for x in tools.values()), 100.0, places=6)
        self.assertEqual(r["claude"]["cache"]["overall"]["cacheRead"], 83)
        self.assertEqual(r["claude"]["cache"]["perModel"][0]["cacheCreation"], 14)
        self.assertEqual(r["contextOverhead"]["assistantTurns"], 2)
        self.assertEqual(r["status"], "ready")
        self.assertFalse(r["claude"]["subagentTokensIncluded"])
        self.assertEqual(sorted(r["claude"]["cache"]["overall"]), ["cacheCreation", "cacheRead", "hitRate", "input"])

    def test_no_paths_or_text_keys_anywhere(self):
        self.write(SID3, [user(local_ts(self.today, 9, 0)), asst(local_ts(self.today, 9, 1), "m1")])
        self.ins.scan()
        t = te.TokenEfficiency(self.ins, FakeAgy([]), global_md="/nonexistent/a", project_mds=(), memory_dir="/nonexistent/c")
        keys = set()

        def walk(o):
            if isinstance(o, dict):
                keys.update(o)
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(t.build(30))
        for bad in ("text", "content", "prompt", "message", "cwd", "path", "command", "file", "project", "projectDir"):
            self.assertNotIn(bad, keys)


class TestServeWiring(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(HERE, "paneboard", "server.py"), encoding="utf-8") as f:
            self.src = f.read()

    def test_route_registered_and_clamped_with_generic_error(self):
        i = self.src.index('u.path == "/api/token-efficiency"')
        block = self.src[i:i + 700]
        self.assertIn("max(1, min(120, days))", block)
        self.assertIn("token_eff.get(", block)
        self.assertIn("Token efficiency hit an error.", block)
        self.assertNotIn("str(e)", block)
        self.assertNotIn("type(e)", block)

    def test_instance_uses_memory_dir_and_is_warmed_for_the_default_window_only(self):
        self.assertIn("token_efficiency.TokenEfficiency(insights, agy, memory_dir=MEMORY_DIR)", self.src)
        self.assertIn("token_eff.kick(30)", self.src)
        self.assertNotIn("token_eff.kick(400)", self.src)
        self.assertLess(self.src.index("insights.kick()"), self.src.index("token_eff.kick(30)"))


if __name__ == "__main__":
    unittest.main()
