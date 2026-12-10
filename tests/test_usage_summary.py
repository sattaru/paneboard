"""Run: python -m unittest discover -s tests -v   (from the Paneboard folder). Synthetic data only."""
import json
import os
import sys
import threading
import unittest
from datetime import date, datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
from paneboard import usage_summary as us  # noqa: E402

CANARY = "CANARY-us-3344-do-not-leak"


def day(u=0, act=0.0, tools=None, models=None):
    return {"u": u, "a": u or (1 if models else 0), "act": act, "hu": [0] * 24, "tools": tools or {}, "sub": 0, "models": models or {}}


def entry(sid, days):
    return {"id": sid, "source": "x", "days": days, "first": 1, "last": 2, "votes": {}, "events": 1, "canary": CANARY}


def cl(i=0, o=0, cr=0, cc=0):
    return {"claude-test": [i, o, cr, cc]}


def ag(i=0, o=0, cr=0):
    return {"agy-test": [i, o, cr]}


class FakeIns:
    def __init__(self, entries, hist=()):
        self.ready = True
        self._e = entries
        self._h = list(hist)
        self.lock = threading.Lock()
        self.cache = {("p%d" % i): (0, 0, e) for i, e in enumerate(entries)}

    def touch(self, max_age_days=None):
        pass

    def entries(self):
        return self._e, self._h


WED = datetime(2026, 12, 9, 12, 0)     # Wednesday; week starts Monday 2026-12-07, 2.5 days elapsed


class TestPeriods(unittest.TestCase):
    def test_week_starts_monday(self):
        self.assertEqual(us.period_start(date(2026, 12, 9), "week"), date(2026, 12, 7))
        self.assertEqual(us.period_start(date(2026, 12, 7), "week"), date(2026, 12, 7))
        self.assertEqual(us.period_start(date(2026, 12, 13), "week"), date(2026, 12, 7))   # Sunday belongs to the same week
        self.assertEqual(us.period_start(date(2026, 12, 14), "week"), date(2026, 12, 14))
        self.assertEqual(us.next_start(date(2026, 12, 7), "week"), date(2026, 12, 14))

    def test_month_boundaries(self):
        self.assertEqual(us.period_start(date(2026, 12, 31), "month"), date(2026, 12, 1))
        self.assertEqual(us.next_start(date(2026, 12, 1), "month"), date(2027, 1, 1))
        self.assertEqual(us.prev_start(date(2027, 1, 1), "month"), date(2026, 12, 1))
        self.assertEqual(us.next_start(date(2026, 2, 1), "month"), date(2026, 3, 1))
        # a day on Jan 31 and one on Feb 1 land in different buckets
        e = entry("a", {"2027-01-31": day(u=1), "2027-02-01": day(u=2)})
        b = us.tool_block([e], [], "month", datetime(2027, 2, 10))
        self.assertEqual(b["current"]["userMessages"], 2)
        self.assertEqual(b["previous"][-1]["userMessages"], 1)
        self.assertEqual(b["previous"][-1]["start"], "2027-01-01")

    def test_previous_twelve_oldest_first(self):
        b = us.tool_block([], [], "week", WED)
        self.assertEqual(len(b["previous"]), 12)
        starts = [p["start"] for p in b["previous"]]
        self.assertEqual(starts, sorted(starts))
        self.assertEqual(starts[-1], "2026-11-30")
        self.assertEqual(b["current"]["start"], "2026-12-07")
        m = us.tool_block([], [], "month", WED)
        self.assertEqual([p["start"] for p in m["previous"]][-2:], ["2026-10-01", "2026-11-01"])
        self.assertEqual(m["previous"][0]["start"], "2025-12-01")

    def test_week_spanning_month_boundary_counts_once(self):
        e = entry("a", {"2026-11-30": day(u=1), "2026-12-01": day(u=1)})
        b = us.tool_block([e], [], "week", datetime(2026, 12, 3, 12))
        self.assertEqual(b["current"]["sessions"], 1)
        self.assertEqual(b["current"]["userMessages"], 2)


class TestBestAndPct(unittest.TestCase):
    def test_best_from_completed_periods_only(self):
        e = entry("a", {"2026-11-23": day(u=10), "2026-12-08": day(u=50)})   # 10 last week, 50 this week
        b = us.tool_block([e], [], "week", WED)
        self.assertEqual(b["personalBest"]["userMessages"], 10)               # current week excluded
        self.assertEqual(b["pctOfBest"]["userMessages"], 500.0)
        self.assertTrue(b["aboveBest"])
        self.assertTrue(b["aboveBestBy"]["userMessages"])

    def test_zero_history_gives_null_not_error(self):
        e = entry("a", {"2026-12-08": day(u=5, act=600, models=cl(100, 50))})
        b = us.tool_block([e], [], "week", WED)
        self.assertIsNone(b["pctOfBest"]["userMessages"])
        self.assertIsNone(b["pctOfBest"]["tokens"])
        self.assertIsNone(b["pctOfBest"]["activeMinutes"])
        self.assertIsNone(b["personalBest"]["userMessages"])
        self.assertFalse(b["aboveBest"])
        json.dumps(b)

    def test_below_best(self):
        e = entry("a", {"2026-11-23": day(u=100), "2026-12-08": day(u=25)})
        b = us.tool_block([e], [], "week", WED)
        self.assertEqual(b["pctOfBest"]["userMessages"], 25.0)
        self.assertFalse(b["aboveBest"])

    def test_no_tokens_means_null_tokens(self):
        e = entry("a", {"2026-12-08": day(u=1)})
        b = us.tool_block([e], [], "week", WED)
        self.assertIsNone(b["current"]["tokens"])
        self.assertFalse(b["tokensAvailable"])
        self.assertIsNone(b["pctOfBest"]["tokens"])


class TestTokens(unittest.TestCase):
    def test_cache_creation_included_for_claude(self):
        e = entry("a", {"2026-11-23": day(models=cl(100, 50, 9000, 400)), "2026-12-08": day(models=cl(100, 50, 9000, 800))})
        b = us.tool_block([e], [], "week", WED, has_cc=True)
        self.assertEqual(b["current"]["tokens"], {"input": 100, "output": 50, "cacheRead": 9000, "cacheCreation": 800})
        self.assertEqual(b["personalBest"]["tokens"], 550)                     # 100 + 50 + 400, cache reads excluded
        self.assertEqual(b["pctOfBest"]["tokens"], round(100.0 * 950 / 550, 1))
        self.assertEqual(b["tokensByModel"][0]["cacheCreation"], 800)

    def test_agy_has_null_cache_creation(self):
        e = entry("a", {"2026-12-08": day(models=ag(100, 50, 70))})
        b = us.tool_block([e], [], "week", WED, has_cc=False)
        self.assertEqual(b["current"]["tokens"], {"input": 100, "output": 50, "cacheRead": 70, "cacheCreation": None})
        self.assertIsNone(b["tokensByModel"][0]["cacheCreation"])

    def test_build_uses_cc_for_claude_not_agy(self):
        c = FakeIns([entry("c", {"2026-12-08": day(u=1, models=cl(1, 2, 3, 4))})])
        a = FakeIns([entry("g", {"2026-12-08": day(u=1, models=ag(1, 2, 3))})])
        out = us.UsageSummary(c, a).build("week", WED)
        self.assertEqual(out["claude"]["current"]["tokens"]["cacheCreation"], 4)
        self.assertIsNone(out["agy"]["current"]["tokens"]["cacheCreation"])
        self.assertIn("local activity, not your plan's enforced limit", out["note"])
        self.assertIn("estimate", out["note"].lower())
        self.assertEqual(out["period"], "week")
        self.assertEqual(out["periodStart"], "2026-12-07")
        self.assertEqual(out["periodEnd"], "2026-12-13")
        self.assertEqual(out["resets"], "Monday")

    def test_agy_history_only_prompts_counted(self):
        ts = datetime(2026, 12, 8, 10).timestamp()
        c = FakeIns([])
        a = FakeIns([], hist=[{"ts": ts, "cid": "", "workspace": "x", "display": CANARY}])
        out = us.UsageSummary(c, a).build("week", WED)
        self.assertEqual(out["agy"]["current"]["userMessages"], 1)

    def test_no_message_text_in_response(self):
        c = FakeIns([entry("c", {"2026-12-08": day(u=3, tools={"Bash": 2}, models=cl(1, 2, 3, 4))})])
        a = FakeIns([entry("g", {"2026-12-08": day(u=1, models=ag(1, 2, 3))})],
                    hist=[{"ts": datetime(2026, 12, 8, 10).timestamp(), "cid": "", "workspace": "w", "display": CANARY}])
        out = json.dumps(us.UsageSummary(c, a).build("month", WED))
        self.assertNotIn("CANARY", out)


class TestProjection(unittest.TestCase):
    def test_none_before_one_full_day(self):
        e = entry("a", {"2026-12-07": day(u=5)})
        b = us.tool_block([e], [], "week", datetime(2026, 12, 7, 23, 0))
        self.assertIsNone(b["pace"])
        b = us.tool_block([e], [], "week", datetime(2026, 12, 7, 2, 0))
        self.assertIsNone(b["pace"])

    def test_capped_at_3x_before_two_days(self):
        e = entry("a", {"2026-12-07": day(u=10, act=60)})
        b = us.tool_block([e], [], "week", datetime(2026, 12, 8, 6, 0))       # 1.25 days elapsed, week of 7 days
        proj = b["pace"]["projected"]
        self.assertEqual(proj["userMessages"], 30)                            # linear would be 56, capped at 3x
        self.assertEqual(proj["activeMinutes"], 3.0)
        self.assertTrue(b["pace"]["estimate"])
        self.assertIn("Estimate", b["pace"]["note"])

    def test_linear_after_two_days_and_never_below_current(self):
        e = entry("a", {"2026-12-07": day(u=10)})
        b = us.tool_block([e], [], "week", datetime(2026, 12, 10, 0, 0))     # exactly 3 days elapsed
        self.assertEqual(b["pace"]["projected"]["userMessages"], int(round(10 * 7 / 3)))
        self.assertGreaterEqual(b["pace"]["projected"]["userMessages"], 10)

    def test_month_projection_and_null_tokens(self):
        e = entry("a", {"2026-12-01": day(u=10)})
        b = us.tool_block([e], [], "month", datetime(2026, 12, 11, 0, 0))    # 10 days of 31
        self.assertEqual(b["pace"]["projected"]["userMessages"], 31)
        self.assertIsNone(b["pace"]["projected"]["tokens"])
        self.assertEqual(b["pace"]["daysInPeriod"], 31)

    def test_zero_activity_projects_zero(self):
        b = us.tool_block([], [], "week", WED)
        self.assertEqual(b["pace"]["projected"]["userMessages"], 0)


class TestGetCache(unittest.TestCase):
    def test_bad_period_defaults_to_week_and_caches(self):
        s = us.UsageSummary(FakeIns([]), FakeIns([]))
        first = s.get("bogus")
        self.assertEqual(first["period"], "week")
        self.assertIs(s.get("week"), first)


if __name__ == "__main__":
    unittest.main()
