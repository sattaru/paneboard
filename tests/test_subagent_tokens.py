"""Subagent token pass. Synthetic temp trees only: <project>/<uuid>/subagents/agent-*.jsonl."""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "tests"))
from paneboard import session_insights as si  # noqa: E402
from paneboard import subagent_tokens as st  # noqa: E402
from paneboard import token_efficiency as te  # noqa: E402
from paneboard import usage_summary as us  # noqa: E402
from test_session_insights import CANARY, SID, SID2, asst, local_ts, user, tool_result  # noqa: E402
from test_token_efficiency import FakeAgy  # noqa: E402
from test_usage_summary import FakeIns  # noqa: E402


def side(rec):
    rec["isSidechain"] = True
    return rec


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="dock-sub-")
        self.pd = os.path.join(self.root, "C--Repo-demo")
        os.makedirs(self.pd)
        self.today = datetime.now().date()
        self.ins = si.SessionInsights(self.root)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def main(self, sid, lines):
        p = os.path.join(self.pd, sid + ".jsonl")
        with open(p, "wb") as f:
            for o in lines:
                f.write(json.dumps(o).encode() + b"\n")
        return p

    def agent(self, sid, name, lines, raw_tail=b"", pdir=None):
        d = os.path.join(pdir or self.pd, sid, "subagents")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, name)
        with open(p, "wb") as f:
            for o in lines:
                f.write((o if isinstance(o, bytes) else json.dumps(side(o)).encode()) + b"\n")
            f.write(raw_tail)
        return p

    def both(self, days=30):
        self.ins.scan()
        self.ins.scan_subagents()
        return self.ins.build(days)


class Counting(Base):
    def test_tokens_counted_once_per_message_id_across_files_and_lines(self):
        t = local_ts(self.today, 10, 5)
        a = asst(t, "dup", usage=(1, 2, 3, 4), model="m-x")
        self.agent(SID, "agent-a.jsonl", [a, a, asst(t, "own", usage=(10, 20, 30, 40), model="m-x")])
        self.agent(SID, "agent-b.jsonl", [a])          # same id again in a second file of the same session
        r = self.both()
        self.assertEqual(r["subagentTokens"], {"input": 11, "output": 22, "cacheRead": 33, "cacheCreation": 44})
        m = [x for x in r["models"] if x["model"] == "m-x"][0]
        self.assertEqual(m["subagent"]["input"], 11)

    def test_same_id_in_two_sessions_counts_twice(self):
        t = local_ts(self.today, 10, 5)
        a = asst(t, "dup", usage=(1, 1, 1, 1))
        self.agent(SID, "agent-a.jsonl", [a])
        self.agent(SID2, "agent-a.jsonl", [a])
        self.assertEqual(self.both()["subagentTokens"]["input"], 2)

    def test_hourly_bucket_in_local_time(self):
        self.agent(SID, "agent-a.jsonl", [asst(local_ts(self.today, 23, 59), "m1", usage=(5, 6, 7, 8)),
                                          asst(local_ts(self.today, 0, 1), "m2", usage=(1, 1, 1, 1))])
        self.both()
        rows = {r["hour"]: r for r in self.ins.hourly_tokens(3)}
        k = self.today.isoformat()
        self.assertEqual(rows[k + "T23"]["subagent"], {"input": 5, "output": 6, "cacheRead": 7, "cacheCreation": 8})
        self.assertEqual(rows[k + "T00"]["subagent"]["input"], 1)
        self.assertEqual(rows[k + "T23"]["input"], 0)          # main-session columns untouched

    def test_no_turns_tools_or_active_time_added_and_parent_attribution(self):
        d = self.today
        self.main(SID, [user(local_ts(d, 9, 0)), asst(local_ts(d, 9, 1), "m1", tools=("Bash",)), user(local_ts(d, 9, 2))])
        self.ins.scan()
        before = self.ins.build(30)
        self.agent(SID, "agent-a.jsonl", [asst(local_ts(d, 9, 1), "s1", tools=("Bash", "Agent")),
                                          asst(local_ts(d, 9, 20), "s2", tools=("Read",)),
                                          tool_result(local_ts(d, 9, 21))])
        after = self.both()
        for k in ("totals", "perDay", "byHour", "byWeekday", "tools", "longest", "sessionLength", "weekOverWeek", "toolOutput", "toolOutputTotals"):
            self.assertEqual(before[k], after[k], k)
        self.assertEqual([x["id"] for x in self.ins.sub_entries()], [SID])
        self.assertEqual(after["subagentTokens"]["input"], 20)

    def test_subagent_only_session_does_not_create_a_session(self):
        self.agent(SID, "agent-a.jsonl", [asst(local_ts(self.today, 9, 0), "s1")])
        r = self.both()
        self.assertEqual(r["totals"]["sessions"], 0)
        self.assertEqual(r["subagentTokens"]["output"], 20)

    def test_partial_last_line_and_garbage(self):
        self.agent(SID, "agent-a.jsonl", [asst(local_ts(self.today, 9, 0), "s1"), b'not json "usage" "assistant"'],
                   raw_tail=b'{"type":"assistant","message":{"id":"zz","usage":{"input_tokens":9')
        self.assertEqual(self.both()["subagentTokens"]["input"], 10)

    def test_huge_line_regex_fast_path(self):
        big = asst(local_ts(self.today, 9, 0), "huge", usage=(7, 8, 9, 10))
        big["message"]["content"][0]["text"] = "x" * (st.HUGE_LINE + 1000)
        line = json.dumps(side(big)).encode()
        self.assertGreater(len(line), st.HUGE_LINE)
        p = self.agent(SID, "agent-a.jsonl", [line, asst(local_ts(self.today, 9, 1), "small", usage=(1, 1, 1, 1))])
        calls = []
        orig = json.loads
        st.json.loads = lambda raw, *a, **k: (calls.append(len(raw)), orig(raw, *a, **k))[1]
        try:
            res = st.parse_file(p)
        finally:
            st.json.loads = orig
        self.assertTrue(all(n < st.HUGE_LINE for n in calls))     # the huge line never reached json.loads
        rows = list(res["msgs"].values()) + res["anon"]
        self.assertEqual(sorted(r[3] for r in rows), [1, 7])

    def test_synthetic_models_and_zero_usage_skipped(self):
        self.agent(SID, "agent-a.jsonl", [asst(local_ts(self.today, 9, 0), "a", model="<synthetic>"),
                                          asst(local_ts(self.today, 9, 0), "b", usage=(0, 0, 0, 0))])
        self.assertEqual(sum(self.both()["subagentTokens"].values()), 0)


class Discovery(Base):
    def test_ignored_paths(self):
        t = local_ts(self.today, 9, 0)
        self.agent(SID, "agent-ok.jsonl", [asst(t, "ok", usage=(1, 0, 0, 0))])
        self.agent("not-a-uuid", "agent-a.jsonl", [asst(t, "x1")])
        self.agent(SID, "notagent.jsonl", [asst(t, "x2")])
        self.agent(SID, "agent-a.txt", [asst(t, "x3")])
        os.makedirs(os.path.join(self.pd, SID2, "other"))
        with open(os.path.join(self.pd, SID2, "other", "agent-z.jsonl"), "w") as f:      # not under subagents/
            f.write(json.dumps(side(asst(t, "x4"))) + "\n")
        deeper = os.path.join(self.pd, SID, "subagents", "deeper")                         # nested, not a direct child
        os.makedirs(deeper)
        with open(os.path.join(deeper, "agent-d.jsonl"), "w") as f:
            f.write(json.dumps(side(asst(t, "x6"))) + "\n")
        outside = tempfile.mkdtemp(prefix="dock-outside-")
        try:
            with open(os.path.join(outside, "agent-link.jsonl"), "w") as f:
                f.write(json.dumps(side(asst(t, "x5"))) + "\n")
            try:
                os.symlink(os.path.join(outside, "agent-link.jsonl"), os.path.join(self.pd, SID, "subagents", "agent-link.jsonl"))
                os.symlink(outside, os.path.join(self.pd, SID2, "subagents"), target_is_directory=True)
            except (OSError, NotImplementedError):
                pass                                        # no symlink privilege on this machine
            found = [os.path.basename(x[0]) for x in st.discover(self.root, 30)]
            self.assertEqual(found, ["agent-ok.jsonl"])
            self.assertEqual(self.both()["subagentTokens"]["input"], 1)
        finally:
            shutil.rmtree(outside, ignore_errors=True)

    def test_window_and_newest_first(self):
        t = local_ts(self.today, 9, 0)
        a = self.agent(SID, "agent-old.jsonl", [asst(t, "o")])
        b = self.agent(SID, "agent-new.jsonl", [asst(t, "n")])
        os.utime(a, (time.time() - 10 * 86400,) * 2)
        os.utime(b, (time.time() - 5,) * 2)
        names = [os.path.basename(x[0]) for x in st.discover(self.root, 30)]
        self.assertEqual(names, ["agent-new.jsonl", "agent-old.jsonl"])
        self.assertEqual([os.path.basename(x[0]) for x in st.discover(self.root, 5)], ["agent-new.jsonl"])

    def test_size_cap_skips_and_counts(self):
        t = local_ts(self.today, 9, 0)
        self.agent(SID, "agent-big.jsonl", [asst(t, "b", usage=(100, 0, 0, 0)), asst(t, "c", usage=(100, 0, 0, 0))])
        self.agent(SID, "agent-small.jsonl", [asst(t, "s", usage=(1, 0, 0, 0))])
        cap = os.path.getsize(os.path.join(self.pd, SID, "subagents", "agent-small.jsonl")) + 5
        self.ins = si.SessionInsights(self.root, max_file_bytes=cap)
        r = self.both()
        self.assertEqual(r["subagentTokens"]["input"], 1)
        self.assertEqual(r["subagentProgress"]["skippedLarge"], 1)
        self.assertEqual(r["subagentProgress"]["done"], 2)


class Status(Base):
    def test_off_then_warming_then_ready_without_blocking_main(self):
        self.main(SID, [user(local_ts(self.today, 9, 0))])
        self.agent(SID, "agent-a.jsonl", [asst(local_ts(self.today, 9, 0), "s1")])
        self.assertEqual(self.ins.build(30)["subagentStatus"], "off")
        gate, entered = threading.Event(), threading.Event()
        orig = st.parse_file

        def slow(p):
            entered.set()
            gate.wait(10)
            return orig(p)
        st.parse_file = slow
        try:
            self.ins.scan()                                  # main pass finishes first
            self.ins.kick_subagents()
            self.assertTrue(entered.wait(10))
            r = self.ins.build(30)
            self.assertEqual(r["status"], "ready")           # main does not wait for subagents
            self.assertEqual(r["subagentStatus"], "warming")
            self.assertEqual(r["subagentProgress"]["total"], 1)
            self.assertEqual(r["subagentTokens"]["input"], 0)
            gate.set()
            for _ in range(200):
                if self.ins.build(30)["subagentStatus"] == "ready":
                    break
                time.sleep(0.02)
        finally:
            gate.set()
            st.parse_file = orig
        r = self.ins.build(30)
        self.assertEqual(r["subagentStatus"], "ready")
        self.assertEqual(r["subagentTokens"]["input"], 10)
        self.assertEqual(r["subagentProgress"]["done"], 1)
        self.assertGreater(r["subagentProgress"]["bytes"], 0)

    def test_disabled_stays_off(self):
        self.ins = si.SessionInsights(self.root, subagents=False)
        self.agent(SID, "agent-a.jsonl", [asst(local_ts(self.today, 9, 0), "s1")])
        self.ins.touch()
        time.sleep(0.1)
        self.assertEqual(self.ins.build(30)["subagentStatus"], "off")

    def test_touch_starts_pass_after_main_ready(self):
        self.agent(SID, "agent-a.jsonl", [asst(local_ts(self.today, 9, 0), "s1")])
        self.ins.touch()
        for _ in range(300):
            if self.ins.build(30)["subagentStatus"] == "ready":
                break
            time.sleep(0.02)
        self.assertEqual(self.ins.build(30)["subagentTokens"]["input"], 10)


class Cache(Base):
    def test_reuse_when_unchanged_and_reread_on_change(self):
        t = local_ts(self.today, 9, 0)
        p = self.agent(SID, "agent-a.jsonl", [asst(t, "s1", usage=(1, 0, 0, 0))])
        self.both()
        calls = []
        orig = st.parse_file
        st.parse_file = lambda path: (calls.append(path), orig(path))[1]
        try:
            self.ins.scan_subagents()
            self.assertEqual(calls, [])
            with open(p, "ab") as f:
                f.write(json.dumps(side(asst(t, "s2", usage=(2, 0, 0, 0)))).encode() + b"\n")
            self.ins.scan_subagents()
            self.assertEqual(len(calls), 1)
            self.agent(SID, "agent-b.jsonl", [asst(t, "s3", usage=(4, 0, 0, 0))])
            self.ins.scan_subagents()
            self.assertEqual(len(calls), 2)                  # only the new file
        finally:
            st.parse_file = orig
        self.assertEqual(self.ins.build(30)["subagentTokens"]["input"], 7)
        os.remove(p)
        self.ins.scan_subagents()
        self.assertEqual(self.ins.build(30)["subagentTokens"]["input"], 4)


class Consumers(Base):
    def setUp(self):
        super().setUp()
        t = local_ts(self.today, 9, 0)
        self.main(SID, [user(t), asst(t, "m1", usage=(100, 10, 5, 1))])
        self.agent(SID, "agent-a.jsonl", [asst(t, "s1", usage=(1000, 100, 50, 10))])

    def eff(self):
        return te.TokenEfficiency(self.ins, FakeAgy([]), global_md="/nonexistent/a", project_mds=(), memory_dir="/nonexistent/c")

    def test_token_efficiency_included_only_when_ready(self):
        self.ins.scan()
        self.ins.sub_state = "warming"
        r = self.eff().build(30)["claude"]
        self.assertFalse(r["subagentTokensIncluded"])
        self.assertEqual(r["subagentStatus"], "warming")
        self.ins.scan_subagents()
        r = self.eff().build(30)["claude"]
        self.assertIs(r["subagentTokensIncluded"], True)
        self.assertEqual(r["subagent"]["input"], 1000)
        self.assertEqual(r["blocks"][0]["tokens"], 100 + 10 + 1 + 1000 + 100 + 10)    # cache reads excluded
        self.assertIn("subagent runs are now counted", r["subagentNote"])

    def test_partial_while_warming_with_tokens(self):
        self.ins.scan()
        self.ins.scan_subagents()
        self.ins.sub_state = "warming"                       # simulate a refresh pass in progress
        r = self.eff().build(30)["claude"]
        self.assertEqual(r["subagentTokensIncluded"], "partial")
        self.assertEqual(r["blocks"][0]["tokens"], 111)       # not added to totals until ready
        self.assertEqual(r["subagent"]["input"], 1000)

    def test_usage_summary_totals_and_slice(self):
        self.ins.scan()
        self.ins.scan_subagents()
        now = datetime.now()
        out = us.UsageSummary(self.ins, FakeIns([])).build("week", now)["claude"]
        self.assertIs(out["subagentTokensIncluded"], True)
        cur = out["current"]
        self.assertEqual(cur["tokens"]["input"], 1100)
        self.assertEqual(cur["tokens"]["cacheRead"], 55)
        self.assertEqual(cur["subagent"]["input"], 1000)
        self.assertEqual(cur["sessions"], 1)
        self.assertIn("now counted", out["subagentNote"])
        self.ins.sub_state = "warming"
        out = us.UsageSummary(self.ins, FakeIns([])).build("week", now)["claude"]
        self.assertEqual(out["subagentTokensIncluded"], "partial")
        self.assertEqual(out["current"]["tokens"]["input"], 100)
        self.assertEqual(out["current"]["subagent"]["input"], 1000)


class Privacy(Base):
    def test_canary_never_in_any_response(self):
        d = self.today
        self.main(SID, [user(local_ts(d, 9, 0)), asst(local_ts(d, 9, 1), "m1")])
        self.agent(SID, "agent-a.jsonl", [asst(local_ts(d, 9, 1), "s1", tools=("Bash",)), user(local_ts(d, 9, 2)), tool_result(local_ts(d, 9, 3))])
        self.ins.scan()
        self.ins.scan_subagents()
        t = te.TokenEfficiency(self.ins, FakeAgy([]), global_md="/nonexistent/a", project_mds=(), memory_dir="/nonexistent/c")
        blob = json.dumps([self.ins.build(30), self.ins.hourly_tokens(30), t.build(30),
                           us.UsageSummary(self.ins, FakeIns([])).build("week", datetime.now())])
        self.assertNotIn(CANARY, blob)
        self.assertNotIn(self.root, blob)
        parsed = st.parse_file(os.path.join(self.pd, SID, "subagents", "agent-a.jsonl"))
        self.assertNotIn(CANARY, repr(parsed))


if __name__ == "__main__":
    unittest.main()
