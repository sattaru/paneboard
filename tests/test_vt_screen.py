"""vt_screen emulator tests. Stdlib only, no processes, no network."""
import os
import random
import sys
import time
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from paneboard import vt_screen  # noqa: E402
from paneboard.vt_screen import Screen  # noqa: E402

E = "\x1b"


def scr(rows=6, cols=20, *chunks, **kw):
    s = Screen(rows, cols, **kw)
    for c in chunks:
        s.feed(c)
    return s


class BasicTests(unittest.TestCase):
    def test_cursor_moves_keep_words_apart(self):
        # ConPTY writes runs of blanks as CHA and line changes as CUP: the old strip view glued these together.
        s = scr(4, 30, "Enter" + E + "[8Gto confirm" + E + "[2;3H· Esc to cancel")
        self.assertEqual(s.lines()[:2], ["Enter  to confirm", "  · Esc to cancel"])

    def test_cr_lf_bs_tab(self):
        s = scr(4, 20, "abc\rX\nY\bZ\tT")
        self.assertEqual(s.lines()[:2], ["Xbc", " Z      T"])

    def test_newline_mode_for_pipes(self):
        self.assertEqual(scr(3, 10, "a\nb", newline_mode=True).lines()[:2], ["a", "b"])
        self.assertEqual(scr(3, 10, "a\nb").lines()[:2], ["a", " b"])

    def test_relative_moves_and_save_restore(self):
        s = scr(5, 10, E + "[3;3H" + E + "7" + E + "[A" + E + "[2Cx" + E + "8y" + E + "[s" + E + "[5;1H" + E + "[uz")
        self.assertEqual(s.lines()[1], "    x")
        self.assertEqual(s.lines()[2], "  yz")
        s = scr(5, 10, "a" + E + "[2Bb" + E + "[Ec" + E + "[Fd" + E + "[4dV" + E + "[3`W")
        self.assertEqual(s.lines()[:4], ["a", "", "db", "cVW"])

    def test_erase(self):
        s = scr(3, 10, "abcdef\r\n123456\r\nxyz" + E + "[2;3H" + E + "[K")
        self.assertEqual(s.lines(), ["abcdef", "12", "xyz"])
        s.feed(E + "[1;3H" + E + "[1K")
        self.assertEqual(s.lines()[0], "   def")
        s.feed(E + "[1;5H" + E + "[2X")
        self.assertEqual(s.lines()[0], "   d")
        s.feed(E + "[2;1H" + E + "[J")
        self.assertEqual(s.lines(), ["   d", "", ""])
        s.feed(E + "[2J")
        self.assertEqual(s.lines(), ["", "", ""])

    def test_insert_delete_lines_and_chars(self):
        s = scr(4, 10, "1\r\n2\r\n3\r\n4" + E + "[2;1H" + E + "[L")
        self.assertEqual(s.lines(), ["1", "", "2", "3"])
        s.feed(E + "[M")
        self.assertEqual(s.lines(), ["1", "2", "3", ""])
        s.feed(E + "[1;1Habcdef" + E + "[1;2H" + E + "[2@")
        self.assertEqual(s.lines()[0], "a  bcdef")
        s.feed(E + "[3P")
        self.assertEqual(s.lines()[0], "acdef")

    def test_scroll_region_and_scrollback(self):
        s = scr(4, 10, "top\r\n" + E + "[2;3r" + E + "[2;1Ha\r\nb\r\nc\r\nd" + E + "[4;1Hbottom")
        self.assertEqual(s.lines(), ["top", "c", "d", "bottom"])
        self.assertEqual(s.history(), [])  # region scrolls never feed scrollback
        s = scr(2, 10, "1\r\n2\r\n3\r\n4")
        self.assertEqual(s.lines(), ["3", "4"])
        self.assertEqual(s.history(), ["1", "2"])
        s.feed(E + "M" + E + "M")
        self.assertEqual(s.lines(), ["", "3"])
        s.feed(E + "[S")
        self.assertEqual(s.lines(), ["3", ""])
        s.feed(E + "[3J")
        self.assertEqual(s.history(), [])

    def test_alternate_screen(self):
        s = scr(3, 10, "main" + E + "[?1049h" + E + "[Halt" + E + "[2;2H")
        self.assertEqual(s.lines()[0], "alt")
        self.assertTrue(s.snapshot()["alt"])
        s.feed(E + "[?1049l")
        self.assertEqual(s.lines()[0], "main")
        self.assertEqual((s.cy, s.cx), (0, 4))
        s.feed(E + "[?47hX" + E + "[?47l")
        self.assertEqual(s.lines()[0], "main")
        for i in range(10):  # scrolling the alt screen never touches main scrollback
            s.feed(E + "[?1049h" + "x\r\n" * 5 + E + "[?1049l")
        self.assertEqual(s.history(), [])

    def test_autowrap_and_wrapped_flag(self):
        s = scr(3, 5, "abcdefg")
        self.assertEqual(s.lines()[:2], ["abcde", "fg"])
        self.assertEqual(s.snapshot()["wrapped"][:2], [True, False])
        s = scr(3, 5, "abcde\r\n")  # exactly full then CRLF: no extra blank line, not a soft wrap
        self.assertEqual(s.lines(), ["abcde", "", ""])
        self.assertEqual(s.snapshot()["wrapped"][0], False)
        s = scr(3, 5, E + "[?7labcdefg")
        self.assertEqual(s.lines()[:2], ["abcdg", ""])

    def test_unicode_wide_and_combining(self):
        s = scr(3, 6, "中文éx")
        self.assertEqual(s.lines()[0], "中文éx")
        self.assertEqual(s.cx, 6 - 1)
        s = scr(3, 5, "abcd中")  # wide char does not fit in the last column: wraps whole
        self.assertEqual(s.lines()[:2], ["abcd", "中"])
        s = scr(3, 6, "中文" + E + "[1;2Hx")  # overwrite right half of a wide char
        self.assertEqual(s.lines()[0], " x文")
        s = scr(2, 4, "a" + "́" * 50)  # combining marks per cell are bounded
        self.assertLessEqual(len(s.lines()[0]), vt_screen.MAX_CELL_CHARS)

    def test_sgr_osc_dcs_ignored(self):
        s = scr(3, 30, E + "[1;31;48;2;1;2;3mred" + E + "[0m " + E + "]0;title\x07" + E + "]8;;http://x\x1b\\link" +
                E + "]8;;\x1b\\ " + E + "P1$r0m" + E + "\\" + E + "_apc" + E + "\\" + E + "^pm" + E + "\\" + "\x9d52;c;Zm9v\x9cend")
        self.assertEqual(s.lines()[0], "red link end")

    def test_partial_sequences_across_chunks(self):
        full = "a" + E + "[3;4Hb" + E + "]0;t\x07c中" + E + "[1;31md"
        want = scr(4, 10, full).lines()
        for cut in range(1, len(full)):
            self.assertEqual(scr(4, 10, full[:cut], full[cut:]).lines(), want, cut)

    def test_unknown_and_malformed_ignored(self):
        s = scr(3, 10, E + "[?2004h" + E + "[>4;1m" + E + "[=5u" + E + "[1 q" + E + "%G" + E + "(B" + E + "#8" +
                E + "[99999999999999999999A" + E + "[;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;;H" +
                E + "[1;2\x18ok" + "\x00\x07\x7f\x0e\x0f")
        self.assertEqual(s.lines()[0], "ok")

    def test_queries_produce_bounded_replies(self):
        s = scr(5, 10, E + "[2;3H" + E + "[6n" + E + "[5n" + E + "[c" + E + "[0c" + E + "[>c" + E + "[>0q")
        self.assertEqual(s.take_replies(), [E + "[2;3R", E + "[0n", E + "[?1;2c", E + "[?1;2c"])
        self.assertEqual(s.take_replies(), [])
        s.feed((E + "[6n") * 1000)
        self.assertEqual(len(s.take_replies()), vt_screen.MAX_REPLIES)

    def test_resize(self):
        s = scr(4, 10, "1\r\n2\r\n3\r\n4567890123")
        s.resize(2, 5)
        self.assertEqual(s.lines(), ["3", "45678"])
        self.assertEqual(s.history(), ["1", "2"])
        self.assertEqual((s.rows, s.cols), (2, 5))
        s.resize(3, 8)
        self.assertEqual(s.lines(), ["3", "45678", ""])
        s.resize(10 ** 6, 10 ** 6)
        self.assertEqual((s.rows, s.cols), (vt_screen.MAX_ROWS, vt_screen.MAX_COLS))
        s.feed(E + "[999;999Hx")
        self.assertEqual(s.lines()[-1], " " * (vt_screen.MAX_COLS - 1) + "x")
        s = Screen(10 ** 6, 0)
        self.assertEqual((s.rows, s.cols), (vt_screen.MAX_ROWS, 1))

    def test_full_reset_keeps_working(self):
        s = scr(3, 10, "abc" + E + "[?1049h" + E + "c" + "x")
        self.assertEqual(s.lines()[0], "x")
        self.assertFalse(s.in_alt)


class FuzzTests(unittest.TestCase):
    """Hostile / random input: never raises, bounded memory, bounded time."""

    PIECES = [E, "[", "]", "?", ";", "0", "1", "9", "99999", "1049h", "1049l", "47h", "H", "J", "K", "r", "L", "M",
              "@", "P", "S", "T", "m", "n", "6n", "c", "b", "\x07", "\x9b", "\x9d", "\x9c", "\x90", "\x18", "\r", "\n",
              "\b", "\t", "中", "́", "‍", "️", "\U0001F600", "a", "Z", " ", "\\", "P", "_", "(", "#",
              "\x00", "\x7f", "\x85", "\x8d", "퟿", "￿"]

    def check(self, s):
        self.assertEqual(len(s.grid), s.rows)
        for row in s.grid:
            self.assertEqual(len(row), s.cols)
            for c in row:
                self.assertLessEqual(len(c), vt_screen.MAX_CELL_CHARS)
        self.assertTrue(0 <= s.cy < s.rows and 0 <= s.cx < s.cols)
        self.assertTrue(0 <= s.top <= s.bottom < s.rows)
        self.assertLessEqual(len(s.scrollback), s.scrollback.maxlen)
        self.assertLessEqual(len(s.replies), vt_screen.MAX_REPLIES)
        self.assertLessEqual(len(s.params), vt_screen.MAX_PARAM_CHARS)

    def test_random_and_mutated(self):
        rng = random.Random(20261208)
        seeds = [E + "[2J" + E + "[H╭─ claude ─╮\r\n│ > " + E + "[7m " + E + "[27m│" +
                 E + "[?25l" + E + "[3;1H" + E + "[K", E + "[?1049h" + E + "[1;24r" + E + "[24;1H\n" + E + "[L" +
                 E + "]0;agy\x07" + E + "[6n", "abc中文\r\n" * 3 + E + "[10S" + E + "[5T" + E + "[3@" + E + "[2P"]
        start = time.monotonic()
        total = 0
        for i in range(3000):
            s = Screen(rng.randint(1, 40), rng.randint(1, 90), newline_mode=bool(i % 2), scrollback=rng.randint(0, 50))
            for _ in range(rng.randint(1, 6)):
                kind = rng.random()
                if kind < 0.4:
                    chunk = "".join(rng.choice(self.PIECES) for _ in range(rng.randint(1, 60)))
                elif kind < 0.7:
                    base = list(rng.choice(seeds))
                    for _ in range(rng.randint(1, 8)):
                        pos = rng.randrange(len(base))
                        op = rng.random()
                        if op < 0.4:
                            base[pos] = chr(rng.randrange(0, 0x3000))
                        elif op < 0.7:
                            del base[pos]
                        else:
                            base.insert(pos, rng.choice(self.PIECES))
                    chunk = "".join(base)
                else:
                    chunk = "".join(chr(rng.randrange(0, 0x110000 if rng.random() < 0.1 else 0x100)) for _ in range(rng.randint(1, 120)))
                chunk = chunk.encode("utf-8", "replace").decode("utf-8", "replace")
                total += len(chunk)
                s.feed(chunk)
                if rng.random() < 0.1:
                    s.resize(rng.randint(-5, 60), rng.randint(-5, 120))
            s.take_replies()
            s.snapshot()
            s.text()
            self.check(s)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 30.0, "fuzz took %.1fs for %d chars" % (elapsed, total))

    def test_huge_inputs_bounded(self):
        s = Screen(24, 80, scrollback=100)
        t0 = time.monotonic()
        s.feed(E + "]" + "x" * 200000)  # unterminated OSC: abandoned after MAX_STRING chars, then plain text
        s.feed("after")
        self.assertIn("after", s.text())
        s.feed(E + "[" + "1;" * 100000 + "H")  # overlong params: sequence dropped
        s.feed("line\r\n" * 20000)  # scrollback stays bounded
        self.assertEqual(len(s.scrollback), 100)
        s.feed(E + "[9999b")  # REP is bounded by the screen size
        s.feed(E + "[9999L" + E + "[9999M" + E + "[9999S" + E + "[9999T" + E + "[9999@" + E + "[9999P")
        self.check(s)
        self.assertLess(time.monotonic() - t0, 10.0)



class WorkBudgetTests(unittest.TestCase):
    """V12 P2: one 4 KB chunk of REP / SU / SD / IL / DL / ICH / DCH / ECH must not hold the session lock for long."""

    WORST = {
        "REP": "x" + (E + "[9999b") * 600, "REP-wide": "\u4e2d" + (E + "[9999b") * 600, "SU": (E + "[9999S") * 600,
        "SD": (E + "[9999T") * 600, "IL": E + "[100;1H" + (E + "[9999L") * 600,
        "DL": E + "[100;1H" + (E + "[9999M") * 600, "ICH": (E + "[9999@") * 600, "DCH": (E + "[9999P") * 600,
        "ECH": (E + "[9999X") * 600, "ED": (E + "[2J") * 1200, "mix": (E + "[9999b" + E + "[9999S" + E + "[9999L") * 200,
    }

    def test_worst_case_chunks_are_fast(self):
        for name, chunk in self.WORST.items():
            chunk = chunk[:4096]
            best = None
            for _ in range(3):  # best of 3: the bound is about work done, not scheduler noise
                s = Screen(200, 400)
                t0 = time.perf_counter()
                s.feed(chunk)
                s.feed(chunk)  # a second chunk right after gets no fresh carried credit
                d = (time.perf_counter() - t0) / 2
                best = d if best is None else min(best, d)
            self.assertLess(best, 0.05, "%s took %.1f ms per 4 KB" % (name, best * 1000))
            self.assertEqual(len(s.grid), 200)

    def test_pathological_rest_is_dropped_and_screen_recovers(self):
        s = Screen(200, 400)
        s.feed("x" + (E + "[9999b") * 600)
        self.assertGreater(s.dropped, 0)
        self.assertEqual(s.state, vt_screen._GROUND)
        time.sleep(vt_screen.REFILL_SECONDS)
        s.feed(E + "[2J" + E + "[Hhello")
        self.assertEqual(s.lines()[0], "hello")

    def test_normal_output_is_never_dropped(self):
        s = Screen(200, 400)
        for _ in range(20):
            s.feed(("line of normal output text\r\n" * 150)[:4096])
            s.feed(E + "[2J" + E + "[H" + "frame " * 30 + E + "[10;1H" + E + "[K" + E + "[3L" + E + "[2M")
        self.assertEqual(s.dropped, 0)

    def test_rep_matches_printing_one_by_one(self):
        rng = random.Random(9)
        for _ in range(400):
            rows, cols = rng.randint(1, 8), rng.randint(1, 30)
            pre = rng.choice(["", "ab", "\u4e2d", E + "[?7l", "x" * rng.randint(0, 40), E + "[2;5H", "\u4e2dz"])
            ch = rng.choice(["x", "-", "\u2500"])
            n = rng.randint(0, rows * cols)  # REP is capped at rows * cols (more only scrolls the same char)
            a = Screen(rows, cols)
            a.feed(pre + ch + E + "[%db" % n)
            b = Screen(rows, cols)  # reference: the previous per-char REP loop (CSI dispatch clears pending wrap first)
            b.feed(pre + ch)
            b.pending_wrap = False
            for _ in range(min(max(1, n), rows * cols)):
                b._print(ch)
            self.assertEqual((a.grid, a.wrap, a.cx, a.cy, a.pending_wrap), (b.grid, b.wrap, b.cx, b.cy, b.pending_wrap),
                             (rows, cols, pre, ch, n))
            self.assertEqual(list(a.scrollback), list(b.scrollback))


if __name__ == "__main__":
    unittest.main()
