"""A small VT100 / xterm-subset screen emulator (standard library only; Python 3.9+).

Paneboard feeds every managed terminal's (already redacted) output through one Screen per session so the
Terminals page can show what a full-screen CLI (claude, agy, codex, gemini, a shell) actually has on screen,
instead of an escape-stripped stream where repaints merge lines and words run together.

What it does
  - text grid rows x cols (bounded: rows <= MAX_ROWS, cols <= MAX_COLS), UTF-8 text (the session layer decodes),
    combining marks / zero-width chars join the previous cell, East Asian wide chars take two cells
  - cursor: CUU CUD CUF CUB CUP HVP CHA HPA VPA VPR HPR CNL CPL, CR LF VT FF BS TAB, save / restore (ESC 7/8,
    CSI s/u, ?1048), IND NEL RI, autowrap (?7) with the usual pending-wrap at the last column
  - erase ED EL ECH, insert / delete IL DL ICH DCH, REP, scroll regions (DECSTBM), SU SD
  - alternate screen ?1049 / ?47 / ?1047; the main screen keeps a bounded scrollback
  - SGR and every other unknown CSI / ESC sequence is parsed and ignored; OSC / DCS / SOS / PM / APC strings are
    consumed and never rendered; CAN / SUB abort a sequence; sequences split across feed() calls are fine
  - query replies (DSR 5n / 6n, primary DA) are queued (at most MAX_REPLIES) for the caller to write back to the
    program. They are protocol answers generated here, not user input.

Robustness: a hand-written state machine, no regexes. Every count from the stream is clamped, strings are not
stored, a cell holds at most MAX_CELL_CHARS chars, and scrollback is a bounded deque, so memory and time per
input char are bounded whatever bytes arrive. feed() never raises on any input text.

Work budget: a short sequence can ask for a lot of work (REP "ESC[9999b", SU "ESC[9999S", IL/DL/ICH/DCH/ECH in a
loop). Counts are clamped to what can change the visible grid (REP at most rows*cols cells, scrolls at most the
scroll region), and every grid operation other than printing one char costs work units (about one unit per
microsecond of work: 1 + cells/128). Each feed() gets WORK_PER_CHAR units per input char on top of a carried
credit of at most WORK_CAP units (refilled over time, full again after REFILL_SECONDS). When the credit runs out
the REST OF THAT feed() TEXT IS DROPPED (state back to ground, counted in self.dropped): a pathological chunk
renders partly; normal output (printing, newlines, a few full-screen clears per chunk) never comes near the cap.
"""
import time
from collections import deque
from functools import lru_cache
import unicodedata

MAX_ROWS = 200
MAX_COLS = 400
MAX_SCROLLBACK = 2000
MAX_PARAMS = 16
MAX_PARAM_CHARS = 64
MAX_PARAM_VALUE = 9999
MAX_STRING = 65536  # an OSC / DCS string never terminated is abandoned after this many chars
MAX_REPLIES = 8
MAX_CELL_CHARS = 8
WORK_PER_CHAR = 4  # work units granted per input char of a feed()
WORK_CAP = 12000  # most work units carried over between feed() calls (roughly 10-15 ms of grid operations)
REFILL_SECONDS = 0.25  # an empty credit is back to WORK_CAP after this long

_GROUND, _ESC, _ESC_INT, _CSI, _STR, _STR_ESC = range(6)
_STR_STARTERS = {"]", "P", "X", "^", "_"}
_C1_STR = {0x90, 0x98, 0x9D, 0x9E, 0x9F}


@lru_cache(maxsize=4096)
def char_width(ch):
    """0 for combining / zero-width chars, 2 for East Asian wide / fullwidth, else 1."""
    o = ord(ch)
    if o < 0x300:
        return 1
    if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


class Screen:
    def __init__(self, rows=24, cols=80, newline_mode=False, scrollback=500):
        self.rows = _clamp(int(rows), 1, MAX_ROWS)
        self.cols = _clamp(int(cols), 1, MAX_COLS)
        self.newline_mode = bool(newline_mode)  # LF also returns the carriage (pipe output has no CR)
        self.scrollback = deque(maxlen=_clamp(int(scrollback), 0, MAX_SCROLLBACK))
        self.version = 0
        self.replies = []
        self.dropped = 0  # input chars dropped because one feed() ran out of work credit
        self._credit = WORK_CAP
        self._credit_ts = time.monotonic()
        self._reset()

    # -- state --------------------------------------------------------------------------------
    def _blank(self):
        return [" "] * self.cols

    def _reset(self):
        self.main = [self._blank() for _ in range(self.rows)]
        self.main_wrap = [False] * self.rows
        self.alt = None
        self.alt_wrap = None
        self.grid, self.wrap = self.main, self.main_wrap
        self.in_alt = False
        self.cx = self.cy = 0
        self.pending_wrap = False
        self.top, self.bottom = 0, self.rows - 1
        self.saved = (0, 0)
        self.saved_alt = (0, 0)
        self.autowrap = True
        self.cursor_visible = True
        self.state = _GROUND
        self.params = ""
        self.private = ""
        self.inter = ""
        self.overflow = False
        self.strlen = 0
        self.last_char = None

    def take_replies(self):
        r, self.replies = self.replies, []
        return r

    def _reply(self, s):
        if len(self.replies) < MAX_REPLIES:
            self.replies.append(s)

    # -- input --------------------------------------------------------------------------------
    def feed(self, text):
        """Process decoded output text. Never raises for any str input."""
        if not text:
            return
        self.version += 1
        now = time.monotonic()
        refill = (now - self._credit_ts) / REFILL_SECONDS * WORK_CAP if now > self._credit_ts else 0
        self._credit_ts = now
        self._credit = min(WORK_CAP, self._credit + refill) + WORK_PER_CHAR * len(text)
        for i, ch in enumerate(text):
            o = ord(ch)
            st = self.state
            if st == _GROUND:
                if o >= 0x20 and o != 0x7F and not 0x80 <= o <= 0x9F:
                    self._print(ch)
                else:
                    self._control(o)
                    if self._credit < 0:
                        self._out_of_work(len(text) - i - 1)
                        break
            elif st == _CSI:
                self._csi_char(ch, o)
                if self._credit < 0:
                    self._out_of_work(len(text) - i - 1)
                    break
            elif st == _ESC:
                self._esc(ch, o)
                if self._credit < 0:
                    self._out_of_work(len(text) - i - 1)
                    break
            elif st == _STR:
                if o == 0x07 or o == 0x9C or o == 0x18 or o == 0x1A:
                    self.state = _GROUND
                elif o == 0x1B:
                    self.state = _STR_ESC
                else:
                    self.strlen += 1
                    if self.strlen > MAX_STRING:
                        self.state = _GROUND
            elif st == _STR_ESC:
                if ch == "\\":
                    self.state = _GROUND
                elif o != 0x1B:  # ESC + anything else ends the string and starts a new escape sequence
                    self.state = _ESC
                    self._esc(ch, o)
            else:  # _ESC_INT: intermediates, then one final char (charset designation and the like)
                if o == 0x1B:
                    self.state = _ESC
                elif not 0x20 <= o <= 0x2F:
                    self.state = _GROUND
        self._credit = min(self._credit, WORK_CAP)

    def _out_of_work(self, rest):
        """The credit of this feed() is used up: drop the rest of its text (pathological input)."""
        self.dropped += rest
        self.state = _GROUND
        self._credit = min(self._credit, 0)

    def _row_cost(self):
        return 1 + self.cols // 128

    def _scroll_cost(self, n):
        """Work units for scrolling n rows (a new blank row, the list moves, and the scrollback join)."""
        return 1 + 3 * n * self._row_cost()

    def _control(self, o):
        if o == 0x1B:
            self.state = _ESC
        elif o == 0x0D:
            self.cx, self.pending_wrap = 0, False
        elif o in (0x0A, 0x0B, 0x0C):
            if self.newline_mode:
                self.cx = 0
            self._index()
        elif o == 0x08:
            if self.cx > 0:
                self.cx -= 1
            self.pending_wrap = False
        elif o == 0x09:
            self.cx = min(self.cols - 1, (self.cx // 8 + 1) * 8)
            self.pending_wrap = False
        elif o == 0x9B:
            self._csi_start()
        elif o in _C1_STR:
            self.state, self.strlen = _STR, 0
        elif o == 0x84:
            self._index()
        elif o == 0x85:
            self.cx = 0
            self._index()
        elif o == 0x8D:
            self._reverse_index()
        # every other C0 / C1 control (BEL, SI, SO, NUL, DEL, ST ...) is ignored

    def _esc(self, ch, o):
        self.state = _GROUND
        if ch == "[":
            self._csi_start()
        elif ch in _STR_STARTERS:
            self.state, self.strlen = _STR, 0
        elif ch == "7":
            self._save()
        elif ch == "8":
            self._restore()
        elif ch == "D":
            self._index()
        elif ch == "E":
            self.cx = 0
            self._index()
        elif ch == "M":
            self._reverse_index()
        elif ch == "c":
            sb = self.scrollback
            self._reset()
            self.scrollback = sb
        elif o == 0x1B:
            self.state = _ESC
        elif 0x20 <= o <= 0x2F:
            self.state = _ESC_INT
        # anything else (ESC = / ESC > / ESC \ / unknown) is ignored

    def _csi_start(self):
        self.state = _CSI
        self.params = self.private = self.inter = ""
        self.overflow = False

    def _csi_char(self, ch, o):
        if 0x30 <= o <= 0x3F:
            if ch in "<=>?":
                if self.params or self.inter or len(self.private) >= 2:
                    self.overflow = True
                else:
                    self.private += ch
            elif self.inter:
                self.overflow = True
            elif len(self.params) < MAX_PARAM_CHARS:
                self.params += ch
            else:
                self.overflow = True
        elif 0x20 <= o <= 0x2F:
            if len(self.inter) < 2:
                self.inter += ch
            else:
                self.overflow = True
        elif 0x40 <= o <= 0x7E:
            self.state = _GROUND
            if not self.overflow:
                self._dispatch(ch)
        elif o == 0x1B:
            self.state = _ESC
        elif o == 0x18 or o == 0x1A:
            self.state = _GROUND
        elif o < 0x20:
            self._control(o)  # C0 controls inside a CSI are executed (VT behaviour)
        elif o == 0x9B:
            self._csi_start()
        else:
            self.state = _GROUND  # a printable or C1 char where a CSI byte belongs: drop the sequence

    def _nums(self):
        out = []
        for part in self.params.replace(":", ";").split(";")[:MAX_PARAMS]:
            if part.isdigit():  # params only ever hold 0x30-0x3B here, so isdigit means ASCII digits
                out.append(min(int(part[-5:]), MAX_PARAM_VALUE))
            else:
                out.append(None)
        return out

    def _dispatch(self, f):
        p = self._nums()
        p0 = p[0] if p else None
        n = p0 if p0 else 1  # count parameters: missing or 0 means 1
        pv, inter = self.private, self.inter
        if inter:
            return  # DECSCUSR, DECSTR, ... : nothing to render
        self.pending_wrap = False if f not in "mnc" else self.pending_wrap
        if pv == "?":
            if f in "hl":
                for m in p:
                    self._mode(m, f == "h")
            return
        if pv:
            return  # secondary DA, XTVERSION (>q), modifyOtherKeys and similar: ignored
        rows, cols = self.rows, self.cols
        if f == "A":
            self.cy = max(self.top if self.cy >= self.top else 0, self.cy - n)
        elif f == "B" or f == "e":
            self.cy = min(self.bottom if self.cy <= self.bottom else rows - 1, self.cy + n)
        elif f == "C" or f == "a":
            self.cx = min(cols - 1, self.cx + n)
        elif f == "D":
            self.cx = max(0, self.cx - n)
        elif f == "E":
            self.cy, self.cx = min(rows - 1, self.cy + n), 0
        elif f == "F":
            self.cy, self.cx = max(0, self.cy - n), 0
        elif f == "G" or f == "`":
            self.cx = _clamp(n - 1, 0, cols - 1)
        elif f == "d":
            self.cy = _clamp(n - 1, 0, rows - 1)
        elif f == "H" or f == "f":
            r = p0 or 1
            c = (p[1] if len(p) > 1 else None) or 1
            self.cy, self.cx = _clamp(r - 1, 0, rows - 1), _clamp(c - 1, 0, cols - 1)
        elif f == "J":
            self._erase_display(p0 or 0)
        elif f == "K":
            self._erase_line(p0 or 0)
        elif f == "X":
            row = self.grid[self.cy]
            e = min(cols, self.cx + n)
            row[self.cx:e] = [" "] * (e - self.cx)
            self._credit -= self._row_cost()
        elif f == "L":
            if self.top <= self.cy <= self.bottom:
                self._credit -= self._scroll_cost(min(n, self.bottom - self.cy + 1))
                self._scroll_down(n, self.cy)
                self.cx = 0
        elif f == "M":
            if self.top <= self.cy <= self.bottom:
                self._credit -= self._scroll_cost(min(n, self.bottom - self.cy + 1))
                self._scroll_up(n, self.cy)
                self.cx = 0
        elif f == "@":
            row = self.grid[self.cy]
            k = min(n, cols - self.cx)
            row[self.cx:self.cx] = [" "] * k
            del row[cols:]
            self._credit -= self._row_cost()
        elif f == "P":
            row = self.grid[self.cy]
            k = min(n, cols - self.cx)
            del row[self.cx:self.cx + k]
            row.extend([" "] * k)
            self._credit -= self._row_cost()
        elif f == "S":
            self._credit -= self._scroll_cost(min(n, self.bottom - self.top + 1))
            self._scroll_up(n, self.top)
        elif f == "T":
            self._credit -= self._scroll_cost(min(n, self.bottom - self.top + 1))
            self._scroll_down(n, self.top)
        elif f == "r":
            t = (p0 or 1) - 1
            b = ((p[1] if len(p) > 1 else None) or rows) - 1
            t, b = _clamp(t, 0, rows - 1), _clamp(b, 0, rows - 1)
            if t < b:
                self.top, self.bottom = t, b
                self.cx = self.cy = 0
        elif f == "s":
            if not self.params:
                self._save()
        elif f == "u":
            self._restore()
        elif f == "b":
            if self.last_char is not None:
                self._repeat(self.last_char, min(n, rows * cols))
        elif f == "n":
            if p0 == 5:
                self._reply("\x1b[0n")
            elif p0 == 6:
                self._reply("\x1b[%d;%dR" % (self.cy + 1, self.cx + 1))
        elif f == "c":
            if not p0:
                self._reply("\x1b[?1;2c")
        # m (SGR), t (window ops), q, and every unknown final: ignored

    def _mode(self, m, on):
        if m == 1049:
            if on:
                self._save()
                self._enter_alt(clear=True)
            else:
                self._leave_alt()
                self._restore()
        elif m in (47, 1047):
            if on:
                self._enter_alt(clear=m == 1047)
            else:
                self._leave_alt()
        elif m == 1048:
            if on:
                self._save()
            else:
                self._restore()
        elif m == 7:
            self.autowrap = on
            if not on:
                self.pending_wrap = False
        elif m == 25:
            self.cursor_visible = on

    # -- primitives ---------------------------------------------------------------------------
    def _save(self):
        if self.in_alt:
            self.saved_alt = (self.cy, self.cx)
        else:
            self.saved = (self.cy, self.cx)

    def _restore(self):
        cy, cx = self.saved_alt if self.in_alt else self.saved
        self.cy, self.cx = _clamp(cy, 0, self.rows - 1), _clamp(cx, 0, self.cols - 1)
        self.pending_wrap = False

    def _enter_alt(self, clear):
        if self.in_alt:
            if clear:
                self._erase_display(2)
            return
        if self.alt is None or clear or len(self.alt) != self.rows:
            self.alt = [self._blank() for _ in range(self.rows)]
            self.alt_wrap = [False] * self.rows
        self.grid, self.wrap, self.in_alt = self.alt, self.alt_wrap, True
        self.pending_wrap = False

    def _leave_alt(self):
        if not self.in_alt:
            return
        self.grid, self.wrap, self.in_alt = self.main, self.main_wrap, False
        self.pending_wrap = False

    def _print(self, ch):
        w = char_width(ch)
        cols = self.cols
        if w == 0:
            row = self.grid[self.cy]
            i = self.cx if self.pending_wrap else self.cx - 1
            while i > 0 and row[i] == "":
                i -= 1
            if i >= 0 and row[i] != "" and len(row[i]) < MAX_CELL_CHARS:
                row[i] += ch
            return
        if w == 2 and cols < 2:
            w = 1
        if self.pending_wrap:
            self.pending_wrap = False
            if self.autowrap:
                self.wrap[self.cy] = True
                self.cx = 0
                self._index()
        if w == 2 and self.cx == cols - 1:
            if self.autowrap:
                self.grid[self.cy][self.cx] = " "
                self.wrap[self.cy] = True
                self.cx = 0
                self._index()
            else:
                self.cx = cols - 2
        row = self.grid[self.cy]
        cx = self.cx
        if row[cx] == "" and cx > 0:
            row[cx - 1] = " "  # overwriting the right half of a wide char
        row[cx] = ch
        if w == 2:
            row[cx + 1] = ""
            if cx + 2 < cols and row[cx + 2] == "":
                row[cx + 2] = " "
        elif cx + 1 < cols and row[cx + 1] == "":
            row[cx + 1] = " "  # overwrote the left half of a wide char
        self.last_char = ch
        cx += w
        if cx >= cols:
            self.cx = cols - 1
            self.pending_wrap = self.autowrap
        else:
            self.cx = cx

    def _repeat(self, ch, n):
        """REP: print ch n times. Width-1 chars fill row segments with one slice each; others print one by one.
        Charged to the work credit; stops early when it runs out."""
        cols = self.cols
        if char_width(ch) != 1:
            for _ in range(n):
                self._print(ch)
                self._credit -= 1
                if self._credit < 0:
                    return
            return
        while n > 0 and self._credit >= 0:
            if self.pending_wrap or self.cx >= cols - 1:
                if self.pending_wrap and self.autowrap:
                    self._credit -= self._scroll_cost(1)  # this print wraps and may scroll
                self._print(ch)  # handles the wrap (or the overwrite of the last column without autowrap)
                n -= 1
                self._credit -= 1
                if not self.autowrap and self.cx == cols - 1:
                    return  # every further char lands on the same last cell
                continue
            row, cx = self.grid[self.cy], self.cx
            k = min(n, cols - 1 - cx)  # leave the last column to _print so pending-wrap works as usual
            if row[cx] == "" and cx > 0:
                row[cx - 1] = " "
            row[cx:cx + k] = [ch] * k
            if cx + k < cols and row[cx + k] == "":
                row[cx + k] = " "
            self.cx = cx + k
            self.last_char = ch
            n -= k
            self._credit -= 1 + k // 128

    def _index(self):
        # One scroll per LF / IND / wrap: bounded by the input length, so not charged here (callers that scroll
        # many rows per sequence charge _scroll_cost themselves).
        if self.cy == self.bottom:
            self._scroll_up(1, self.top)
        elif self.cy < self.rows - 1:
            self.cy += 1

    def _reverse_index(self):
        if self.cy == self.top:
            self._scroll_down(1, self.top)
        elif self.cy > 0:
            self.cy -= 1

    def _scroll_up(self, n, top):
        bottom = self.bottom
        if top > bottom:
            return
        n = min(n, bottom - top + 1)
        keep = not self.in_alt and top == 0 and self.scrollback.maxlen
        gone, gone_wrap = self.grid[top:top + n], self.wrap[top:top + n]
        del self.grid[top:top + n]
        del self.wrap[top:top + n]
        at = bottom - n + 1
        self.grid[at:at] = [self._blank() for _ in range(n)]
        self.wrap[at:at] = [False] * n
        if keep:
            m = self.scrollback.maxlen
            for line, wr in zip(gone[-m:], gone_wrap[-m:]):
                self.scrollback.append(("".join(line).rstrip(" "), wr))

    def _scroll_down(self, n, top):
        bottom = self.bottom
        if top > bottom:
            return
        n = min(n, bottom - top + 1)
        del self.grid[bottom - n + 1:bottom + 1]
        del self.wrap[bottom - n + 1:bottom + 1]
        self.grid[top:top] = [self._blank() for _ in range(n)]
        self.wrap[top:top] = [False] * n

    def _erase_line(self, mode):
        row, cols = self.grid[self.cy], self.cols
        a, b = (self.cx, cols) if mode == 0 else (0, min(cols, self.cx + 1)) if mode == 1 else (0, cols)
        if b > a:
            row[a:b] = [" "] * (b - a)
        self._credit -= self._row_cost()
        if mode != 1:
            self.wrap[self.cy] = False

    def _erase_display(self, mode):
        if mode == 3:
            self.scrollback.clear()
            return
        if mode == 0:
            self._erase_line(0)
            rng = range(self.cy + 1, self.rows)
        elif mode == 1:
            self._erase_line(1)
            rng = range(0, self.cy)
        else:
            rng = range(self.rows)
        for r in rng:
            self.grid[r] = self._blank()
            self.wrap[r] = False
        self._credit -= 1 + len(rng) * self._row_cost()

    # -- size + output --------------------------------------------------------------------------
    def resize(self, rows, cols):
        rows, cols = _clamp(int(rows), 1, MAX_ROWS), _clamp(int(cols), 1, MAX_COLS)
        if rows == self.rows and cols == self.cols:
            return
        old_rows = self.rows
        self.cols = cols

        def fit_cols(grid):
            for i, row in enumerate(grid):
                if len(row) < cols:
                    row.extend([" "] * (cols - len(row)))
                elif len(row) > cols:
                    del row[cols:]
                    if row[-1] != "" and char_width(row[-1][0]) == 2:
                        row[-1] = " "  # a wide char whose right half was cut off

        def fit_rows(grid, wrap, cursor_row, keep_sb):
            drop_top = 0
            if rows < old_rows:
                drop_top = min(old_rows - rows, max(0, cursor_row - rows + 1))
                for _ in range(drop_top):
                    line, wr = grid.pop(0), wrap.pop(0)
                    if keep_sb and self.scrollback.maxlen:
                        self.scrollback.append(("".join(line).rstrip(" "), wr))
                del grid[rows:]
                del wrap[rows:]
            while len(grid) < rows:
                grid.append([" "] * cols)
                wrap.append(False)
            return drop_top

        fit_cols(self.main)
        if self.alt is not None:
            fit_cols(self.alt)
        main_cursor = self.saved[0] if self.in_alt else self.cy
        d_main = fit_rows(self.main, self.main_wrap, main_cursor, True)
        d_alt = 0
        if self.alt is not None:
            d_alt = fit_rows(self.alt, self.alt_wrap, self.cy if self.in_alt else 0, False)
        self.rows = rows
        self.cy -= d_alt if self.in_alt else d_main
        if self.in_alt:
            self.saved = (self.saved[0] - d_main, self.saved[1])
        self.cy, self.cx = _clamp(self.cy, 0, rows - 1), _clamp(self.cx, 0, cols - 1)
        self.saved = (_clamp(self.saved[0], 0, rows - 1), _clamp(self.saved[1], 0, cols - 1))
        self.saved_alt = (_clamp(self.saved_alt[0], 0, rows - 1), _clamp(self.saved_alt[1], 0, cols - 1))
        self.top, self.bottom = 0, rows - 1
        self.pending_wrap = False
        self.version += 1

    def lines(self):
        """The visible rows as strings (wide-char right halves dropped, trailing blanks trimmed)."""
        return ["".join(row).rstrip(" ") for row in self.grid]

    def snapshot(self):
        return {"lines": self.lines(), "wrapped": list(self.wrap), "cursor": [self.cy, self.cx],
                "rows": self.rows, "cols": self.cols, "alt": self.in_alt, "cursor_visible": self.cursor_visible}

    def text(self):
        """Visible rows joined by newlines, trailing empty rows removed (for prompt matching)."""
        ls = self.lines()
        while ls and not ls[-1]:
            ls.pop()
        return "\n".join(ls)

    def history(self, n=200):
        """The last n scrollback lines of the main screen (oldest first)."""
        n = _clamp(int(n), 0, len(self.scrollback))
        return [t for t, _ in list(self.scrollback)[len(self.scrollback) - n:]]
