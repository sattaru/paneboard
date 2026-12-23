"""Unit tests for Antigravity (agy) live metrics in paneboard.live. Stdlib only, synthetic fixtures."""
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from paneboard import live  # noqa: E402
from paneboard import safety  # noqa: E402

CLAUDE_SID = "11111111-2222-3333-4444-555555555555"
AGY_SID_1 = "aaaaaaaa-1111-2222-3333-444444444444"
AGY_SID_2 = "bbbbbbbb-1111-2222-3333-444444444444"
FAKE_SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_redact(s, n):
    """Test helper matching server.safe_text: redact secrets first, then clip."""
    txt = safety.redact(str(s or ""))
    txt = txt.strip()
    return txt if len(txt) <= n else txt[: n - 1] + "\u2026"


def _write_jsonl(path, lines, trailing=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for item in lines:
            fh.write((item if isinstance(item, str) else json.dumps(item)) + "\n")
        if trailing:
            fh.write(trailing)
    return path


class ParseAgyTailTest(unittest.TestCase):
    def test_window_filtering_files_tokens_and_corrupt_lines(self):
        now = 1_750_000_100.0
        old_ts = now - 180.0
        recent_ts = now - 15.0
        events = [
            "not valid json {",
            "[1, 2, 3]",
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso(old_ts),
                "input_tokens": 500,
                "output_tokens": 50,
                "cache_read_tokens": 9000,
                "content": "Older turn.",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": json.dumps("/work/demo/old.py")}},
                ],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": _iso(old_ts + 1),
                "content": "file body",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso(recent_ts),
                "input_tokens": 1200,
                "output_tokens": 300,
                "cache_read_tokens": 50000,  # excluded from active tokens
                "content": "Checking files with token " + FAKE_SECRET,
                "tool_calls": [
                    {"name": "edit_file", "args": {"Path": json.dumps("C:\\work\\demo\\app.py")}},
                    {"name": "read_file", "args": {"Path": "C:/work/demo/app.py"}},  # same file, slash variant
                    {"name": "view_file", "args": {"AbsolutePath": "/work/demo/util.py"}},
                ],
            },
            {
                "step_index": 4,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "created_at": _iso(recent_ts + 2),
                "content": "ok",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            p = _write_jsonl(os.path.join(td, "transcript.jsonl"), events, trailing='{"step_index":5,"type":"PLANNER_RES')
            info = live.parse_agy_tail(p, os.path.getsize(p))

        # 1 old call + 3 recent calls parsed; filtering by RATE_SECS leaves 3
        self.assertEqual(len(info["calls"]), 4)
        recent_calls = [t for t in info["calls"] if t > 0 and now - t <= live.RATE_SECS]
        self.assertEqual(len(recent_calls), 3)

        # Tokens: step 1 has 550 (outside 60s), step 3 has 1500 (inside 60s, cache_read excluded)
        recent_tokens = sum(v for t, v in info["tokens"].values() if t > 0 and now - t <= live.RATE_SECS)
        self.assertEqual(recent_tokens, 1500)

        # Unique files normalized: old.py, app.py (deduped), util.py
        self.assertEqual(info["files"], {"/work/demo/old.py", "C:/work/demo/app.py", "/work/demo/util.py"})

        # 3 calls launched, 1 GENERIC completed -> 2 still pending (read_file, view_file)
        self.assertEqual(info["pending"], ["read_file", "view_file"])
        self.assertEqual(info["recent_tools"], ["edit_file", "read_file", "view_file"])
        self.assertIn("Checking files with token", info["text"])

    def test_fallback_token_estimate_and_nested_usage(self):
        now = 1_750_000_200.0
        # Step 1: no usage fields -> chars/4 fallback estimate
        text_40 = "a" * 40  # 40 chars -> 10 tokens
        events = [
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso(now - 10),
                "content": text_40,
            },
            # Step 2: nested usage dict with prompt_tokens + completion_tokens
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso(now - 5),
                "usage": {"prompt_tokens": 80, "completion_tokens": 20, "cache_read_input_tokens": 500},
                "content": "All set.",
            },
            # Duplicate step_index 2 should overwrite (deduplicate), not double-count
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": _iso(now - 5),
                "usage": {"prompt_tokens": 80, "completion_tokens": 20},
                "content": "All set.",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            p = _write_jsonl(os.path.join(td, "transcript.jsonl"), events)
            info = live.parse_agy_tail(p, os.path.getsize(p))

        total_tok = sum(v for t, v in info["tokens"].values() if t > 0 and now - t <= live.RATE_SECS)
        self.assertEqual(total_tok, 10 + 100)
        self.assertEqual(info["last"], "reply")
        self.assertEqual(info["pending"], [])
        self.assertEqual(info["text"], "All set.")

    def test_bounded_tail_read_skips_cut_first_line(self):
        now = 1_750_000_300.0
        big_padding = {"step_index": 0, "type": "GENERIC", "status": "DONE", "created_at": _iso(now - 300), "content": "x" * 20000}
        recent_evt = {
            "step_index": 99,
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": _iso(now - 5),
            "input_tokens": 42,
            "output_tokens": 8,
            "content": "Tail event survived.",
            "tool_calls": [{"name": "write_file", "args": {"TargetFile": "/work/demo/tail.py"}}],
        }
        with tempfile.TemporaryDirectory() as td:
            # Write > TAIL_BYTES of padding followed by recent_evt
            p = _write_jsonl(os.path.join(td, "transcript.jsonl"), [big_padding] * 25 + [recent_evt])
            sz = os.path.getsize(p)
            self.assertGreater(sz, live.TAIL_BYTES)
            info = live.parse_agy_tail(p, sz)

        self.assertEqual(len(info["calls"]), 1)
        self.assertEqual(sum(v for _, v in info["tokens"].values()), 50)
        self.assertEqual(info["files"], {"/work/demo/tail.py"})
        self.assertEqual(info["text"], "Tail event survived.")


class LiveFeedAgyAggregationTest(unittest.TestCase):
    def _make_claude_session(self, root, now):
        stamp = _iso(now - 5)
        rows = [
            {"type": "user", "cwd": "/work/alpha", "message": {"content": "check tests"}},
            {
                "type": "assistant",
                "timestamp": stamp,
                "message": {
                    "id": "m-claude-1",
                    "usage": {"input_tokens": 100, "output_tokens": 25, "cache_read_input_tokens": 5000},
                    "content": [
                        {"type": "text", "text": "Running tests."},
                        {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/work/alpha/shared.py"}},
                    ],
                },
            },
        ]
        p = _write_jsonl(os.path.join(root, "proj-a", CLAUDE_SID + ".jsonl"), rows)
        os.utime(p, (now - 5, now - 5))

    def test_snapshot_aggregates_claude_and_agy_with_redaction(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            claude_root = os.path.join(td, "claude")
            gemini_root = os.path.join(td, "gemini")
            self._make_claude_session(claude_root, now)

            # Active agy-cli session under gemini_root/antigravity-cli/brain/<id>/.system_generated/logs/
            agy_logs = os.path.join(gemini_root, "antigravity-cli", "brain", AGY_SID_1, ".system_generated", "logs")
            agy_events = [
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": _iso(now - 10),
                    "input_tokens": 400,
                    "output_tokens": 75,
                    "cache_read_tokens": 10000,
                    "content": "Inspecting auth secret=" + FAKE_SECRET + " done.",
                    "tool_calls": [
                        {"name": "read_file", "args": {"Path": json.dumps("/work/alpha/shared.py")}},
                        {"name": "edit_file", "args": {"Path": json.dumps("/work/beta/engine.py")}},
                        {"name": "invoke_subagent", "args": {"Prompt": "verify"}},
                    ],
                },
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": _iso(now - 8),
                    "content": "read complete",
                },
            ]
            # Write both transcript_full.jsonl (bloated) and transcript.jsonl (compact)
            _write_jsonl(os.path.join(agy_logs, "transcript.jsonl"), agy_events)
            full_path = _write_jsonl(os.path.join(agy_logs, "transcript_full.jsonl"), agy_events)

            # Dormant agy-ide session carrying transcriptPath directly on the row
            agy2_path = _write_jsonl(
                os.path.join(td, "direct", "transcript.jsonl"),
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": _iso(now - 900),
                        "input_tokens": 999,
                        "output_tokens": 111,
                        "content": "Finished earlier.",
                        "tool_calls": [{"name": "write_file", "args": {"Path": "/work/beta/old_doc.md"}}],
                    }
                ],
            )

            agy_rows = [
                {
                    "id": AGY_SID_1,
                    "source": "agy-cli",
                    "cwd": "/work/beta",
                    "title": "Wire agy metrics",
                    "lastActivity": _iso(now - 5),
                },
                {
                    "id": AGY_SID_2,
                    "source": "agy-ide",
                    "cwd": "/work/beta",
                    "title": "Older IDE run",
                    "lastActivity": _iso(now - 900),
                    "transcriptPath": agy2_path,
                },
            ]

            def resolver(source, cid):
                if source == "agy-cli" and cid == AGY_SID_1:
                    return full_path
                return None

            feed = live.LiveFeed(
                claude_root,
                lambda: agy_rows,
                _safe_redact,
                agy_transcript_path=resolver,
            )
            snap = feed.snapshot(now)

        # Top-level aggregation: Claude (1 call, 125 tok) + agy1 (3 calls, 475 tok) + agy2 (0 recent)
        self.assertEqual(snap["callsPerMin"], 4)
        self.assertEqual(snap["tokensPerMin"], 600)
        # Unique files: /work/alpha/shared.py (deduped across Claude+agy1), /work/beta/engine.py, /work/beta/old_doc.md
        self.assertEqual(snap["files"], 3)

        by_id = {s["id"]: s for s in snap["sessions"]}
        a1 = by_id[AGY_SID_1]
        self.assertEqual(a1["status"], "working")
        self.assertEqual(a1["calls"], 3)
        self.assertEqual(a1["tokens"], 475)
        self.assertEqual(a1["files"], 2)
        self.assertEqual(a1["fileNames"], ["engine.py", "shared.py"])
        self.assertEqual(a1["tool"], "edit_file, invoke_subagent")
        self.assertEqual(a1["subagents"], 1)
        self.assertIn("Inspecting auth", a1["note"])
        self.assertNotIn(FAKE_SECRET, a1["note"])

        a2 = by_id[AGY_SID_2]
        self.assertEqual(a2["status"], "dormant")
        self.assertEqual((a2["calls"], a2["tokens"], a2["files"]), (0, 0, 1))
        self.assertEqual(a2["tool"], "")
        self.assertEqual(a2["note"], "Finished earlier.")

        # Compact sibling transcript.jsonl was preferred over transcript_full.jsonl and retained in cache
        compact_path = os.path.join(agy_logs, "transcript.jsonl")
        self.assertIn(compact_path, feed._cache)
        self.assertIn(agy2_path, feed._cache)

    def test_directory_resolver_and_cache_reuse(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            claude_root = os.path.join(td, "claude")
            os.makedirs(claude_root)
            brain_dir = os.path.join(td, "brain")
            tpath = os.path.join(brain_dir, AGY_SID_1, ".system_generated", "logs", "transcript.jsonl")
            _write_jsonl(
                tpath,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": _iso(now - 5),
                        "input_tokens": 200,
                        "output_tokens": 50,
                        "content": "Working on parser.",
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}],
                    },
                    {
                        "step_index": 2,
                        "type": "GENERIC",
                        "status": "DONE",
                        "created_at": _iso(now - 4),
                        "content": "ok",
                    },
                ],
            )
            agy_rows = [{"id": AGY_SID_1, "source": "agy-cli", "cwd": "/work/gamma", "lastActivity": _iso(now - 4)}]
            feed = live.LiveFeed(claude_root, lambda: agy_rows, _safe_redact, agy_transcript_path=brain_dir)

            with mock.patch.object(live, "parse_agy_tail", wraps=live.parse_agy_tail) as spy:
                s1 = feed.snapshot(now)
                s2 = feed.snapshot(now + 1)
                self.assertEqual(spy.call_count, 1)  # cached by (size, mtime_ns) across snapshots

            self.assertEqual(s1["callsPerMin"], 1)
            self.assertEqual(s1["tokensPerMin"], 250)
            self.assertEqual(s2["sessions"][0]["tool"], "run_command")

            # Appending to transcript invalidates cache and updates metrics
            with open(tpath, "a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "step_index": 3,
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": _iso(now + 2),
                            "input_tokens": 300,
                            "output_tokens": 100,
                            "tool_calls": [{"name": "edit_file", "args": {"Path": "/work/gamma/mod.py"}}],
                        }
                    )
                    + "\n"
                )
            s3 = feed.snapshot(now + 3)
            self.assertEqual(s3["callsPerMin"], 2)
            self.assertEqual(s3["tokensPerMin"], 650)
            self.assertEqual(s3["files"], 1)
            self.assertEqual(s3["sessions"][0]["tool"], "edit_file")

    def test_backward_compatible_without_resolver_or_path(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            agy_rows = [{"id": AGY_SID_1, "source": "agy-cli", "cwd": "/work/demo", "lastActivity": _iso(now - 10)}]
            feed = live.LiveFeed(td, lambda: agy_rows, _safe_redact)
            snap = feed.snapshot(now)
        self.assertEqual(snap["callsPerMin"], 0)
        self.assertEqual(snap["tokensPerMin"], 0)
        self.assertEqual(snap["files"], 0)
        self.assertEqual(len(snap["sessions"]), 1)
        self.assertEqual(snap["sessions"][0]["tool"], "")
        self.assertEqual(snap["sessions"][0]["fileNames"], [])


class AgyWaitingOnTests(unittest.TestCase):
    def _info(self, events):
        with tempfile.TemporaryDirectory() as td:
            p = _write_jsonl(os.path.join(td, "transcript.jsonl"), events)
            return live.parse_agy_tail(p, os.path.getsize(p))

    def test_pending_tool_call_summary_is_captured(self):
        ts = _iso(time.time() - 5)
        ev = [{"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": ts, "content": "",
               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "gh pr merge  12\n--merge", "Cwd": "/x"}}]}]
        info = self._info(ev)
        self.assertEqual(info["pending"], ["run_command"])
        self.assertEqual(info["wait"], {"run_command": "gh pr merge 12 --merge"})

    def test_answered_call_leaves_no_wait_and_summary_is_clipped(self):
        ts = _iso(time.time() - 5)
        ev = [{"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "created_at": ts, "content": "",
               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "x" * 900}}]},
              {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE", "created_at": ts, "content": "ok"}]
        info = self._info(ev)
        self.assertEqual(info["wait"], {})
        ev2 = ev[:1]
        self.assertEqual(len(self._info(ev2)["wait"]["run_command"]), 300)
