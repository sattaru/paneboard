"""Rendered-screen view of managed sessions: redaction on the screen, waiting from the screen, query replies.
Stdlib only, fake processes, temp dirs, no network, no server."""
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from paneboard import sessions, vt_screen  # noqa: E402
from tests.test_sessions import Base, FakeBackend, setUpModule, tearDownModule, wait_for  # noqa: E402,F401

E = "\x1b"
KEY = "ghp_" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ1234"


def screen_text(m, sid):
    scr = m.read(sid, 0)["screen"]
    return "\n".join(scr["lines"]) if scr else ""


class ScreenTests(Base):
    def setUp(self):
        Base.setUp(self)
        self.m = self.mgr()
        self.sid = self.m.launch("claude", self.repo)["id"]
        self.proc = self.m.backend.spawned[-1]["proc"]

    def emit(self, s):
        self.proc.emit(s.encode("utf-8"))

    def test_screen_is_readable_for_cursor_addressed_output(self):
        self.emit(E + "[2J" + E + "[H" + "Welcome" + E + "[9Gto" + E + "[12Gthe" + E + "[3;3Hsecond line" + E + "[1;31m!" + E + "[0m")
        txt = wait_for(lambda: "second line!" in screen_text(self.m, self.sid) and screen_text(self.m, self.sid), timeout=3)
        self.assertEqual(txt.split("\n")[:3], ["Welcome to the", "", "  second line!"])
        scr = self.m.read(self.sid, 0)["screen"]
        self.assertEqual((scr["rows"], scr["cols"]), (32, 120))
        self.assertEqual(len(scr["lines"]), 32)
        self.assertEqual(scr["cursor"], [2, 14])

    def test_secret_from_cursor_addressed_pieces_is_masked_on_screen(self):
        # "ghp_ABCD" then a cursor jump then the rest: no stream regex sees one token, the screen shows one.
        self.emit(E + "[1;1Htoken " + KEY[:8] + E + "[1;15H" + KEY[8:] + "\r\n")
        txt = wait_for(lambda: "[REDACTED]" in screen_text(self.m, self.sid) and screen_text(self.m, self.sid), timeout=3)
        self.assertNotIn(KEY, txt)
        self.assertNotIn(KEY[8:], txt)
        self.assertIn("token [REDACTED]", txt)

    def test_secret_overwritten_in_place_is_masked(self):
        # Write placeholder dots, go back, fill the token in two pieces out of order.
        self.emit("key: " + "." * len(KEY) + E + "[%dG" % (6 + 12) + KEY[12:] + E + "[6G" + KEY[:12] + "\r\n")
        txt = wait_for(lambda: "[REDACTED]" in screen_text(self.m, self.sid) and screen_text(self.m, self.sid), timeout=3)
        self.assertNotIn(KEY, txt)
        self.assertNotIn(KEY[12:], txt)

    def test_secret_split_across_rows_inside_a_box_is_masked(self):
        self.emit(E + "[1;1H│ here: " + KEY[:10] + E + "[1;40H│" + E + "[2;1H│ " + KEY[10:] + E + "[2;40H│\r\n")
        txt = wait_for(lambda: "[REDACTED]" in screen_text(self.m, self.sid) and screen_text(self.m, self.sid), timeout=3)
        rows = txt.split("\n")
        self.assertNotIn(KEY[:10], rows[0])
        self.assertNotIn(KEY[10:], rows[1])
        self.assertIn("[REDACTED]", rows[0])
        self.assertIn("[REDACTED]", rows[1])

    def test_secret_soft_wrapped_by_the_terminal_is_masked(self):
        self.m.resize(self.sid, 20, 6)
        self.emit("xx " + KEY + " yy\r\n")
        txt = wait_for(lambda: "yy" in screen_text(self.m, self.sid) and screen_text(self.m, self.sid), timeout=3)
        self.assertNotIn(KEY[:8], txt)
        for part in (KEY[i:i + 8] for i in range(4, len(KEY) - 8, 4)):
            self.assertNotIn(part, txt.replace("\n", ""))

    def test_partial_secret_stays_held_on_screen_too(self):
        self.emit("Bearer " + KEY[:12])  # unfinished word after a secret lead: the stream holds it, so does the screen
        time.sleep(0.4)
        txt = screen_text(self.m, self.sid)
        self.assertNotIn(KEY[:12], txt)
        self.assertNotIn(KEY[4:12], txt)

    def test_private_key_block_never_reaches_the_screen(self):
        body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"
        self.emit("-----BEGIN PRIVATE KEY-----\r\n" + body + "\r\n" + E + "[5;1H" + body[::-1] + "\r\n-----END PRIVATE KEY-----\r\nok\r\n")
        txt = wait_for(lambda: "ok" in screen_text(self.m, self.sid) and screen_text(self.m, self.sid), timeout=3)
        self.assertNotIn(body, txt)
        self.assertNotIn(body[::-1], txt)

    def test_osc_never_rendered(self):
        self.emit("a" + E + "]52;c;c2VjcmV0\x07b" + E + "]0;title\x07c\r\n")
        txt = wait_for(lambda: "abc" in screen_text(self.m, self.sid) and screen_text(self.m, self.sid), timeout=3)
        self.assertNotIn("c2VjcmV0", txt)
        self.assertNotIn("title", txt)

    def test_waiting_follows_the_screen_not_the_stream(self):
        self.emit(E + "[2J" + E + "[10;1HAllow? " + E + "[20;1HEnter to confirm")
        self.assertEqual(wait_for(lambda: self.m.info(self.sid)["status"] == "waiting" and "waiting", timeout=4), "waiting")
        # The dialog is answered and redrawn away. The stream (old 2 KB tail) still holds "Allow?"; the screen does not.
        self.emit(E + "[2J" + E + "[HWorking on it")
        self.assertEqual(wait_for(lambda: self.m.info(self.sid)["status"] != "waiting" and "ok", timeout=4), "ok")
        self.assertIn("Allow?", self.m.sessions_tail_for_test(self.sid) if hasattr(self.m, "sessions_tail_for_test")
                      else self.m._get(self.sid).tail)
        time.sleep(0.6)
        self.assertNotEqual(self.m.info(self.sid)["status"], "waiting")

    def test_waiting_fallback_without_screen(self):
        s = self.m._get(self.sid)
        with s.lock:
            s.screen = None
        self.emit("Allow? ")
        self.assertEqual(wait_for(lambda: self.m.info(self.sid)["status"] == "waiting" and "waiting", timeout=4), "waiting")
        self.assertIsNone(self.m.read(self.sid, 0)["screen"])

    def test_resize_resizes_the_screen(self):
        r = self.m.resize(self.sid, 40, 10)
        self.assertEqual((r["cols"], r["rows"]), (40, 10))
        scr = self.m.read(self.sid, 0)["screen"]
        self.assertEqual((scr["rows"], scr["cols"], len(scr["lines"])), (10, 40, 10))
        self.m.resize(self.sid, 500, 200)  # session allows 500 cols, the emulator caps at 400
        scr = self.m.read(self.sid, 0)["screen"]
        self.assertEqual((scr["rows"], scr["cols"]), (200, 400))


class ReplyTests(Base):
    def setUp(self):
        Base.setUp(self)
        self.m = self.mgr()
        self.sid = self.m.launch("claude", self.repo)["id"]
        self.proc = self.m.backend.spawned[-1]["proc"]

    def test_cursor_report_written_back_not_audited(self):
        self.proc.emit(b"\x1b[3;7H\x1b[6n")  # no newline: a real TUI waits for the answer before drawing more
        got = wait_for(lambda: [w for w in self.proc.written if w.endswith("R")], timeout=3)
        self.assertEqual(got, ["\x1b[3;7R"])
        self.proc.emit(b"\x1b[c")
        self.assertTrue(wait_for(lambda: "\x1b[?1;2c" in self.proc.written, timeout=3))
        self.assertEqual(self.actions(), ["launch"])  # no send / key row: replies are not user input
        rows = self.audit.tail(100)
        self.assertFalse(any("1;2c" in str(r) or ";7R" in str(r) for r in rows))

    def test_replies_are_rate_limited(self):
        for _ in range(20):
            self.proc.emit(b"\x1b[6n" * 50)
        wait_for(lambda: len(self.proc.written) >= sessions.REPLY_RATE, timeout=3)
        time.sleep(0.2)
        self.assertLessEqual(len(self.proc.written), sessions.REPLY_RATE * 2)  # at most two 1 s windows in this test
        s = self.m._get(self.sid)
        self.assertGreater(s.replies_dropped, 0)

    def test_no_replies_after_kill_switch(self):
        self.ks.trip("test") if hasattr(self.ks, "trip") else self.ks.engage("test")
        self.proc.emit(b"\x1b[6n\r\n")
        time.sleep(0.4)
        self.assertEqual([w for w in self.proc.written if w.endswith("R")], [])


class ReplyHardeningTests(Base):
    """V12 P2: replies only in PTY mode, split queries, queries after a held word, no reply once stopping."""

    def setUp(self):
        Base.setUp(self)
        self.m = self.mgr()
        self.sid = self.m.launch("claude", self.repo)["id"]
        self.proc = self.m.backend.spawned[-1]["proc"]

    def replies(self):
        return [w for w in self.proc.written if w.endswith("R") or w.endswith("c") or w.endswith("n")]

    def test_pipe_mode_never_writes_replies(self):
        m = self.mgr(backend=FakeBackend("pipe"))
        sid = m.launch("shell:fake", self.repo)["id"]
        proc = m.backend.spawned[-1]["proc"]
        proc.emit(b"loading\x1b[6n\n\x1b[5n\x1b[c\x9b6n\n")
        wait_for(lambda: "loading" in screen_text(m, sid), timeout=3)
        time.sleep(0.3)
        self.assertEqual(proc.written, [])
        s = m._get(sid)
        self.assertEqual(len(s.replies), 0)
        self.assertEqual(s.replies_sent, 0)

    def test_split_query_is_answered(self):
        self.proc.emit(b"abc\x1b[")
        time.sleep(0.2)
        self.proc.emit(b"6n")
        got = wait_for(lambda: [w for w in self.proc.written if w.endswith("R")], timeout=3)
        self.assertEqual(got, ["\x1b[1;4R"])
        self.proc.emit(b"\x1b")
        time.sleep(0.1)
        self.proc.emit(b"[5n")
        self.assertTrue(wait_for(lambda: "\x1b[0n" in self.proc.written, timeout=3))

    def test_query_after_held_word_is_answered_at_once(self):
        t0 = time.monotonic()
        self.proc.emit(("Bearer " + KEY[:12] + "\x1b[6n").encode())
        got = wait_for(lambda: [w for w in self.proc.written if w.endswith("R")], timeout=3)
        self.assertLess(time.monotonic() - t0, sessions.SECRET_HOLD)  # not after the secret hold times out
        self.assertEqual(len(got), 1)
        txt = screen_text(self.m, self.sid)
        self.assertNotIn(KEY[:12], txt)
        self.assertNotIn(KEY[4:12], "".join(c["data"] for c in self.m.read(self.sid, 0)["chunks"]))

    def test_no_reply_once_stopping(self):
        s = self.m._get(self.sid)
        s.stopping = True
        self.proc.emit(b"\x1b[6n\x1b[c")
        time.sleep(0.4)
        self.assertEqual(self.replies(), [])
        self.assertGreater(s.replies_dropped, 0)

    def test_queries_are_capped(self):
        self.proc.emit(b"\x1b[6n" * 200)
        wait_for(lambda: len(self.proc.written) >= 1, timeout=3)
        time.sleep(0.3)
        self.assertLessEqual(len(self.proc.written), sessions.REPLY_RATE)
        self.assertLessEqual(len(self.proc.written), vt_screen.MAX_REPLIES)


class RealPipeReplyTests(Base):
    def test_pipe_child_stdin_is_exactly_the_sent_line(self):
        child = ("import sys\nE=chr(27)\nsys.stdout.write('loading'+E+'[6n\\n');sys.stdout.flush()\n"
                 "l=sys.stdin.readline()\nsys.stdout.write('GOT '+ascii(l)+'\\n');sys.stdout.flush()\n")
        path = os.path.join(self.repo, "child_q.py")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(child)
        m = self.mgr(backend=sessions.PipeBackend(),
                     generic=[{"id": "q", "argv": [sys.executable, "-u", path], "classifyMode": "heuristic"}])
        sid = m.launch("generic:q", self.repo)["id"]
        out = lambda: "".join(c["data"] for c in m.read(sid, 0)["chunks"])  # noqa: E731
        self.assertTrue(wait_for(lambda: "loading" in out(), timeout=10), out())
        time.sleep(0.3)
        m.send(sid, "hello")
        self.assertTrue(wait_for(lambda: "GOT" in out(), timeout=10), out())
        self.assertIn("GOT 'hello\\n'", out())


class MaskGapTests(Base):
    """V12 P2/P3 masking gaps: control sequences, cursor-assembled key headers, token continuations, invisibles."""

    def setUp(self):
        Base.setUp(self)
        self.m = self.mgr()
        self.sid = self.m.launch("claude", self.repo)["id"]
        self.proc = self.m.backend.spawned[-1]["proc"]

    def both(self, payload, until="ok fin"):
        self.proc.emit((payload + "\r\n" + until + "\r\n").encode("utf-8"))
        txt = wait_for(lambda: until in screen_text(self.m, self.sid) and screen_text(self.m, self.sid), timeout=3)
        stream = "".join(c["data"] for c in self.m.read(self.sid, 0)["chunks"])
        return txt, stream

    def test_keyed_value_after_cursor_move(self):
        txt, stream = self.both(E + "[7;1Hpassword=" + E + "[8;1Hhunter2xyz")
        self.assertNotIn("hunter2", txt)
        self.assertNotIn("hunter2", stream)
        self.assertNotIn(";1H", txt)  # the escape bytes are not swallowed into the mask any more
        self.assertIn("password=", txt)

    def test_key_header_assembled_with_cursor_moves(self):
        body, body2 = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC", "abcdefSECRETBODYxyz"
        txt, stream = self.both(E + "[3;1H-----BEGIN " + E + "[3;12HPRIVATE KEY-----" + E + "[4;1H" + body +
                                E + "[5;1H" + body2 + E + "[6;1H-----END PRIVATE KEY-----" + E + "[8;1H")
        for t in (txt, stream):
            self.assertNotIn(body, t)
            self.assertNotIn(body2, t)

    def test_key_header_rows_masked_on_screen(self):
        rows = ["-----BEGIN PRIVATE KEY-----", "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC", "", "abc def", "-----END PRIVATE KEY-----",
                "after"]
        out = sessions.redact_screen_rows(rows, [False] * len(rows))
        self.assertNotIn("MIIEvQ", "".join(out))
        self.assertNotIn("abc def", out)
        self.assertEqual(out[-1], "after")
        rows = ["-----BEGIN RSA PRIVATE KEY-----"] + ["Zm9vYmFy%03d" % i for i in range(150)]
        out = sessions.redact_screen_rows(rows, [False] * len(rows))
        self.assertTrue(all(r == "[REDACTED]" for r in out[:sessions._PEM_ROWS + 1]))

    def test_token_continued_after_cursor_jump(self):
        tok = "sk-ant-api03-ab"
        for jump in (E + "[1;40H", E + "[2;1H"):
            self.proc.emit((E + "[2J" + E + "[1;1Hkey: " + tok + jump + "cdefghijklmnop rest\r\n").encode())
            txt = wait_for(lambda: "rest" in screen_text(self.m, self.sid) and screen_text(self.m, self.sid), timeout=3)
            stream = "".join(c["data"] for c in self.m.read(self.sid, 0)["chunks"])
            self.assertNotIn("cdefghijklmnop", txt)
            self.assertNotIn("cdefghijklmnop", stream)
            self.emit_clear()

    def emit_clear(self):
        self.proc.emit((E + "[2J" + E + "[HCLEARED\r\n").encode())
        wait_for(lambda: "CLEARED" in screen_text(self.m, self.sid), timeout=3)

    def test_token_at_row_end_continues_on_next_row(self):
        out = sessions.redact_screen_rows(["key: [REDACTED]", "cdefghijklmnop rest"], [False, False])
        self.assertEqual(out, ["key: [REDACTED]", "[REDACTED] rest"])

    def test_invisible_chars_inside_a_secret(self):
        cases = ["tok ghp_ABCD\u200bEFGHIJKLMNOPQRSTUV1234 x", "tok sk-ant-\u200dapi03-abcdefghijklmnop x",
                 "tok ghp_ABCD\u202eEFGHIJKLMNOPQRSTUV1234 x", "tok ghp_ABCD\u0301EFGHIJKLMNOPQRSTUV1234 x",
                 "tok ghp_ABCD\ufeffEFGHIJKLMNOPQRSTUV1234 x"]
        for c in cases:
            self.emit_clear()
            txt, stream = self.both(c)
            for t in (txt, stream):
                self.assertNotIn("EFGHIJKLMNOPQRSTUV1234", t)
                self.assertNotIn("abcdefghijklmnop", t)
                self.assertIn("tok [REDACTED] x", t)
        out = sessions.redact_screen_rows(["tok ghp_AB\u200bCDEFGHIJKLMNOP x"], [False])
        self.assertEqual(out, ["tok [REDACTED] x"])

    def test_plain_text_masking_is_unchanged(self):
        line = "x " + KEY + " password=hunter2 Bearer abcdefghijkl ok"
        self.assertEqual(sessions.mask_keep_controls(line, "[R]"), sessions.redact_patterns.mask(line, "[R]"))
        self.assertEqual(sessions.mask_keep_controls("plain " + E + "[1mbold" + E + "[0m", "[R]"),
                         "plain " + E + "[1mbold" + E + "[0m")


class WaitingScreenTests(Base):
    def setUp(self):
        Base.setUp(self)
        self.m = self.mgr()
        self.sid = self.m.launch("claude", self.repo)["id"]
        self.proc = self.m.backend.spawned[-1]["proc"]

    def test_dialog_near_top_with_full_rows_below(self):
        self.m.resize(self.sid, 200, 60)
        out = E + "[2J" + E + "[2;1HAllow?"
        for r in range(4, 61):
            out += E + "[%d;1H" % r + ("row%02d " % r) * 33 + "zz"
        self.proc.emit(out.encode())
        st = wait_for(lambda: self.m.info(self.sid)["status"] == "waiting" and "waiting", timeout=4)
        self.assertEqual(st, "waiting")
        scr = self.m._get(self.sid).screen
        self.assertGreater(len(scr.text()), 4096)  # the old last-4096-chars window could not see row 2

    def test_prompt_wrapped_by_a_narrow_terminal(self):
        self.m.resize(self.sid, 20, 10)
        self.proc.emit(b"x" * 17 + b" Allow?")
        st = wait_for(lambda: self.m.info(self.sid)["status"] == "waiting" and "waiting", timeout=4)
        self.assertEqual(st, "waiting")
        self.assertNotIn("Allow", self.m._get(self.sid).screen.text())  # it really is split across rows


class PipeModeTests(Base):
    def test_pipe_newlines_render_as_lines(self):
        m = self.mgr(backend=FakeBackend("pipe"))
        sid = m.launch("shell:fake", self.repo)["id"]
        proc = m.backend.spawned[-1]["proc"]
        proc.emit(b"first\nsecond\nthird\n")
        txt = wait_for(lambda: "third" in screen_text(m, sid) and screen_text(m, sid), timeout=3)
        self.assertEqual(txt.split("\n")[:3], ["first", "second", "third"])


class RedactRowsTests(unittest.TestCase):
    def test_plain_rows_untouched_and_trimmed(self):
        self.assertEqual(sessions.redact_screen_rows(["abc   ", "  d  "], [False, False]), ["abc", "  d"])

    def test_each_row_masked(self):
        out = sessions.redact_screen_rows(["x " + KEY + "  ", "", "password=hunter2"], [False, False, False])
        self.assertEqual(out, ["x [REDACTED]", "", "password=[REDACTED]"])
        # Adjacent rows: the row-junction check errs on the masking side (the token may continue on the next row),
        # so the first word of the next row is masked too (all of it: a row that ends in a masked token takes the
        # token-like first word of the next row). Over-masking, never under-masking.
        out = sessions.redact_screen_rows(["x " + KEY, "password=hunter2"], [False, False])
        self.assertEqual(out, ["x [REDACTED]", "[REDACTED]"])

    def test_wrapped_rows_joined(self):
        rows = ["aa " + KEY[:7], KEY[7:20], KEY[20:] + " ok"]
        out = sessions.redact_screen_rows(rows, [True, True, False])
        self.assertEqual(out, ["aa [REDACTED]", "[REDACTED]", "[REDACTED] ok"])

    def test_keyed_value_on_next_row(self):
        out = sessions.redact_screen_rows(["│ password: │", "│ hunter2  │"], [False, False])
        self.assertNotIn("hunter2", "".join(out))
        out = sessions.redact_screen_rows(["Authorization: Bearer", "abcdefghijklmnop"], [False, False])
        self.assertNotIn("abcdefghijklmnop", "".join(out))

    def test_no_false_join_for_normal_text(self):
        out = sessions.redact_screen_rows(["the token", "count is 5"], [False, False])
        self.assertEqual(out, ["the token", "count is 5"])


if __name__ == "__main__":
    unittest.main()
