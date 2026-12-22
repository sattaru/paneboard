"""Paneboard managed terminal sessions (standard library only; Python 3.9+).

Everything here is OFF unless the PANEBOARD_TERMINALS flag is on (env "1"/"true"/"on"/"yes"),
and SessionManager checks the flag on every launch and send, not only at start.

Pieces
  Adapter / ADAPTERS   how to find a CLI (shutil.which only, nothing is executed) and build its argv.
                       argv is always a list built on the server; browser input is never a shell string.
  APP_TILES            Grok and Muse are phone/desktop apps, not CLIs: catalog entries with an open hint,
                       no session, no cost data. They can never be launched as terminals.
  PtyBackend           POSIX: stdlib pty. Windows: pywinpty when importable (optional, not required).
  PipeBackend          subprocess pipes on every OS. Never uses a shell. New process group / session so
                       kill() reaches the whole tree.
  SessionManager       launch / send / send_key / kill / resize / read / list / shutdown with the policy
                       order: kill switch -> flag -> session checks -> classifier -> confirm token -> audit -> write.

Output redaction tradeoff: output is redacted (same secret shapes as the audit log) before it is stored
for the UI. A secret printed by a tool is therefore never served, but the user also cannot copy it from
the pane. Redaction is a carry-over buffer whose result does not depend on timing: complete lines are
redacted together with the already-shown start of their line (CTX_KEEP raw chars), and a partial line is
shown after PARTIAL_HOLD seconds of quiet EXCEPT a last word that starts a known secret (GitHub/AWS/Anthropic key prefixes, sk-,
eyJ, password=, ...) or follows a secret lead (Bearer, --token, password:): that stays held until it ends,
and is masked if it grows past MAX_HOLD. A secret whose start was already shown (it did not look like one
yet) masks everything after the shown part. Private key blocks are masked from BEGIN to END across lines.
Every OSC / DCS / APC / PM / SOS escape string (OSC 52 clipboard, OSC 8 links, titles) is stripped; an
unterminated one is held, and dropped if it grows past MAX_HOLD.

Screen view: every session also has a vt_screen.Screen fed with the SAME redacted text that is stored for the
stream view (never the raw PTY bytes), so anything held or masked there is held or masked on screen too. Because
a TUI can assemble a secret from cursor-addressed pieces that no stream regex sees as one word, every rendered row
is masked again with redact_patterns before it is served (see redact_screen_rows): wrapped rows (autowrap, or a
row filled to its last column) are joined into one logical line, and the last word of a row + the first word of
the next row (borders and box-drawing chars ignored) are also checked. Matching runs on normalised copies too
(match_spans): control sequences count as separators ("password=" ESC[8;1H "hunter2" masks "hunter2" and keeps
the escape bytes), and zero-width / format / bidi / combining chars are removed before matching (the cells that
held the secret are masked). A token that ends at a cursor jump takes the token-like word after the jump; a row
that ends in a masked token takes the token-like first word of the next row; a private key header on a row masks
the rows below it up to the END marker or _PEM_ROWS rows; a key header assembled with cursor moves also opens
the stream's key block. These rules over-mask on purpose (a normal 4+ char word right after a masked token at a
row end is masked too). The stored stream view uses the strong matching; the emulator is fed the plain
redact_patterns masking (with escape bytes never swallowed), because masking a fragment there early would hide a
secret that the screen only assembles later; redact_screen_rows then masks the rendered rows.
Known gaps: a secret split across rows in any other layout (two panes side by side, a gap mid-row without a
cursor jump in the same emit, pieces drawn out of order across separate reads) is not re-joined; prompt-pattern
waiting detection ignores whether the prompt text is still current (see below).
Query replies the program waits on (DSR 5n / 6n, primary DA) are written straight to the process ONLY in real PTY
mode (never with the pipe backend: there the bytes would be glued in front of the next user input line, so the
child's stdin would differ from what was classified and audited). They are protocol answers, not user input, so
they skip the classifier and the audit log, and are bounded (vt_screen.MAX_REPLIES queued, REPLY_RATE per second;
the rest are dropped), and never written once the kill switch is on, the session is stopping or has exited (the
check and the write happen under the session's reply lock, which _stop takes before terminating). The 7-bit forms
(ESC [ 5n, ESC [ 6n, ESC [ c, ESC [ 0c) are cut out of the raw output in ingest BEFORE redaction and answered there
from the emulator's cursor, so a query split across reads ("ESC[" then "6n") or one glued to a held word
("Bearer abc ESC[6n") is still answered at once; the cursor column then ignores text that is still held (a
program asking for its position right after a secret-looking word gets a slightly early column, not a hang).
Other forms (C1 CSI) still reach the emulator, which answers them the same way.

Waiting detection is a heuristic: when the session has gone quiet, per-adapter regexes run over the WHOLE rendered
screen (bounded by WAIT_SCAN chars), in three forms: rows joined by newlines, rows joined by spaces, and rows joined
into logical lines where the terminal wrapped them (so a prompt wrapped at a narrow width still matches). A dialog
that was redrawn away stops counting; prompt text that is still visible (scrolled up, not erased) still counts. Without a screen
(emulator failed) the old fallback is used: the last ~2 KB of ANSI-stripped output. Patterns are configurable;
unknown prompts simply show as "idle".
"""
import atexit
import base64
import codecs
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import unicodedata
import weakref
from collections import deque

from . import redact_patterns
from . import safety
from . import vt_screen

IS_WINDOWS = sys.platform.startswith("win")
FLAG_ENV = "PANEBOARD_TERMINALS"
SESSION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
OPT_VALUE_RE = re.compile(r"\A[A-Za-z0-9._:/@+-]{1,64}\Z")  # \Z, not $: "$" accepts a trailing newline
RESUME_UUID_RE = re.compile(r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
WAITING_PROMPT_MAX = 240
RELAY_FINDINGS_MAX = 1500
RELAY_CAP = 3
RELAY_WINDOW_SECS = 600.0
BROADCAST_MAX_SIDS = 8
PUSH_MAX_BYTES = 16 * 1024
PUSH_RATE = 120
WRAP_IN_MAX_ITEMS = 256
WRAP_IN_MAX_CHARS = 64 * 1024
_WIN_SHELL_ADAPTERS = frozenset(("shell:pwsh", "shell:powershell", "shell:cmd"))
_POSIX_SHELL_ADAPTERS = frozenset(("shell:bash", "shell:zsh"))
_YN_PROMPT_RE = re.compile(r"(?i)\[y/n\]|\(y/n\)|\(y\)es\b")
_MENU_YES_RE = re.compile(r"\b1\.\s*Yes\b")
_ENTER_CONFIRM_RE = re.compile(r"Enter to confirm|enter Confirm")
_PROMPT_FOOTER_RE = re.compile(r"Enter to confirm|enter Confirm|\(y/n\)|\[y/N\]|\(y\)es|\b1\.\s*Yes\b", re.I)
PARTIAL_HOLD = 0.15
MAX_HOLD = 4096  # longest partial word / escape string held back from the UI
CTX_KEEP = 512  # raw chars of the current line kept so a secret split across emits is still matched
SCAN_CHUNK = 4096  # most new output chars handed to the redaction regexes per pass (see _Session.ingest)
SECRET_HOLD = 2.0  # seconds a quiet secret-looking partial word is held; then its prefix + REDACT_LABEL is shown
OSC_DROP_CAP = 64 * 1024  # an escape string never terminated: after this many dropped chars resume at the next newline
MAX_SEND_CHARS = 64 * 1024
REPLY_RATE = 10  # emulator query replies (DSR / DA) written per second per session; extra ones are dropped
WAIT_SCAN = 96 * 1024  # most chars of rendered screen text prompt patterns are matched against (a full 200x400 grid fits)
# A cursor-position / status / device-attributes query (7-bit form). ingest cuts the ones it answers (5n, 6n, c, 0c)
# out of the raw output before redaction, shows the partial line first (idle mode: secret-looking tails stay held)
# and answers from the emulator's cursor, so a held word or a split read cannot delay the answer.
_QUERY = re.compile(r"\x1b\[([0-9;]{0,8})([nc])")
# The start of such a query still open at the end of a read: carried over to the next read (at most 11 chars).
_QUERY_TAIL = re.compile(r"\x1b(?:\[[0-9;]{0,8})?\Z")
# Chars ignored at the edge of a row when re-joining a word split across rows (spaces, pipes, box drawing, U+23BF).
_ROW_EDGE = " \t|\u23bf" + "".join(chr(c) for c in range(0x2500, 0x25A0))
STATUSES = ("running", "idle", "waiting", "exited", "error")

BASE_ENV_KEYS = ("PATH", "HOME", "USERPROFILE", "TERM", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "SHELL", "USER", "LOGNAME")
WINDOWS_ENV_KEYS = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "APPDATA", "LOCALAPPDATA",
                    "HOMEDRIVE", "HOMEPATH", "USERNAME", "SYSTEMDRIVE", "PROGRAMFILES", "PROGRAMFILES(X86)",
                    "PROGRAMDATA", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS")

KEYS = {
    "ctrl-c": "\x03", "ctrl-d": "\x04", "esc": "\x1b", "enter": "\r", "tab": "\t", "backspace": "\x7f",
    "up": "\x1b[A", "down": "\x1b[B", "right": "\x1b[C", "left": "\x1b[D",
}
_CTRL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
# Every OSC (title, clipboard 52, hyperlink 8, ...) and DCS / SOS / PM / APC string, 7-bit and 8-bit forms.
_OSC_STRIP = re.compile(r"(?:\x1b[\]P_^X]|[\x90\x98\x9d\x9e\x9f])[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)")
# An escape string (or a lone ESC) still open at the end of the buffer.
_OSC_OPEN = re.compile(r"(?:(?:\x1b[\]P_^X]|[\x90\x98\x9d\x9e\x9f])[^\x07\x1b\x9c]*\x1b?|\x1b)\Z")
# Cursor moves that stand for whitespace in a TUI repaint. Windows ConPTY writes runs of blanks as "ESC[<n>G" and
# line changes as "ESC[<n>B" / "ESC[<r>;<c>H", so a plain ANSI strip glues words ("Enter\x1b[8Gto" -> "Enterto")
# and waiting patterns never match. Used only for the waiting-detection tail; stored output is unchanged.
_MOVE_SPACE = re.compile(r"\x1b\[[0-9]*[CG]")
_MOVE_LINE = re.compile(r"\x1b\[[0-9;]*[BEFHfd]")


def _tail_text(text):
    return _ANSI.sub("", _MOVE_LINE.sub("\n", _MOVE_SPACE.sub(" ", text)))


_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_PEM_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")
# scheme://user:PASS with the authority not finished yet (the "@" that makes PASS a password has not arrived).
_URL_AUTH_OPEN = re.compile(r"(?i)(?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,31}://[^/\s:@]{1,256}:([^@\s/]{0,512})\Z")
_KEYED_KEY = re.compile(r"(?i)(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?key|auth[_-]?token|(token))"
                        r"[A-Za-z0-9_.-]{0,64}\s{0,16}[=:]\s{0,16}")


# A CSI or two-char ESC sequence still in the text handed to masking (OSC / DCS strings are already stripped).
_CTL_SEQ = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b[ -/]*[0-~]")
# Cursor moves (CUP HVP CHA HPA VPA CUF CUB CUU CUD CNL CPL HPR VPR): a secret cut by one continues elsewhere.
_CTL_JUMP = re.compile(r"(?:\x1b\[[0-9;]*[HfGdCABEF`ae])+")
# The rest of a token after a cursor jump or at the start of the next row (no blanks; base64 / url-safe chars).
_TOKENISH = re.compile(r"[A-Za-z0-9_+/=.-]{4,}")
_PEM_ROWS = 100  # rows masked below a private key header on the rendered screen when no END marker is seen


def _invisible(ch):
    """Zero-width, format (ZWSP, ZWJ, bidi controls) and combining chars: removed from the copy that is matched."""
    return ord(ch) >= 0x300 and unicodedata.category(ch) in ("Cf", "Mn", "Me")


def _strip_for_match(s):
    """(copy, index): s without control sequences and invisible chars; index[i] is the position in s of copy[i]."""
    out, idx = [], []
    pos = 0
    for m in _CTL_SEQ.finditer(s):
        for i in range(pos, m.start()):
            if not _invisible(s[i]):
                out.append(s[i])
                idx.append(i)
        pos = m.end()
    for i in range(pos, len(s)):
        if not _invisible(s[i]):
            out.append(s[i])
            idx.append(i)
    return "".join(out), idx


def match_spans(s, normalise=True):
    """Secret spans of s (redact_patterns.secret_spans), also matched on normalised copies so control sequences and
    invisible chars cannot hide a secret: (1) every control sequence blanked to spaces (a sequence separates words,
    so "password=ESC[8;1Hhunter2" masks "hunter2", not the escape bytes), (2) control sequences and zero-width /
    format / combining chars removed ("tok_AB<ZWSP>CD..."). A span that ends right before a cursor jump also takes
    the token-like word after the jump ("sk-api03-ab" ESC[1;40H "cdef..."): over-masking is accepted. Spans are
    in s's coordinates, sorted and merged. normalise=False: only the raw spans plus the cursor-jump extension."""
    spans = list(redact_patterns.secret_spans(s))
    has_esc = "\x1b" in s
    if has_esc and normalise:
        spans += redact_patterns.secret_spans(_CTL_SEQ.sub(lambda m: " " * len(m.group(0)), s))
    if normalise and (has_esc or any(_invisible(c) for c in s if ord(c) >= 0x300)):
        cp, idx = _strip_for_match(s)
        for x, y in redact_patterns.secret_spans(cp):
            if y > x:
                spans.append((idx[x], idx[y - 1] + 1))
    if has_esc:
        more = []
        for _, b in spans:
            j = _CTL_JUMP.match(s, b)
            if j:
                t = _TOKENISH.match(s, j.end())
                if t:
                    more.append((b, t.end()))
        spans += more
    spans.sort()
    out = []
    for a, b in spans:
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def mask_keep_controls(s, label, start=0, strong=True):
    """Like redact_patterns.mask, but control sequences inside a masked span are kept (each text run inside the span
    becomes label), so the cursor still moves where the program asked and no ESC byte is swallowed into a mask
    (which left "password=[REDACTED];1Hhunter2" as literal text). strong=True matches with match_spans (the stored
    stream view); strong=False only with redact_patterns' own spans (the emulator's input: masking a fragment there
    early would break the assembled-on-screen detection of redact_screen_rows, which masks the rendered rows)."""
    if "\x1b" not in s and (not strong or not any(_invisible(c) for c in s if ord(c) >= 0x300)):
        return redact_patterns.mask(s, label, start)
    ctl = [(m.start(), m.end()) for m in _CTL_SEQ.finditer(s)]
    spans = []
    for a, b in match_spans(s, normalise=strong):  # a span that cuts a sequence takes all of it (the bytes are kept, not masked)
        for cs, ce in ctl:
            if cs < a < ce:
                a = cs
            if cs < b < ce:
                b = ce
        if spans and a <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], b))
        else:
            spans.append((a, b))
    out, pos = [], start
    for a, b in spans:
        if b <= start:
            continue
        a = max(a, start)
        out.append(s[pos:a])
        q = a
        for cs, ce in ctl:
            if ce <= a or cs >= b:
                continue
            if cs > q:
                out.append(label)
            out.append(s[max(cs, q):ce])
            q = ce
        if b > q:
            out.append(label)
        pos = max(b, q)
    out.append(s[pos:])
    return "".join(out)


# A short per-boot nonce in every session id, so audit rows from different runs never share an id like "pyecho-1".
BOOT_NONCE = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(6))

# --------------------------------------------------------------------------------------------
# Path masking for everything shown (audit rows, list/info, catalog, errors). Mirrors mcp_scan's helpers
# (home folder -> "~", UNC host/share -> masked) plus the real home path and the login name as a path segment.
# --------------------------------------------------------------------------------------------
MASK = "\u2022"
_HOME_ANY = re.compile(r"(?:[A-Za-z]:)?[\\/](?:Users|home)[\\/][^\\/\s\"']+|(?<![^\s\"'=:])/root(?=[\\/\s\"']|$)", re.I)
_UNC = re.compile(r"(?<![:\w])(?:\\\\|//)[^\\/\s]+(?:[\\/][^\\/\s]+){0,2}")
_SEP = re.compile(r"([\\/])")


def _unc_mask(m):
    sep = m.group(0)[0]
    n = len([x for x in re.split(r"[\\/]", m.group(0)) if x])
    return sep * 2 + sep.join([MASK] * n)


def _user_words():
    out = set()
    for k in ("USERNAME", "USER", "LOGNAME"):
        v = os.environ.get(k)
        if v and len(v) >= 2:
            out.add(v.lower())
    h = os.path.expanduser("~")
    if h and h != "~":
        b = os.path.basename(h.rstrip("\\/"))
        if len(b) >= 2:
            out.add(b.lower())
    return out


def mask_path(p):
    """A filesystem path safe to show: the real home folder and any /Users/<x>, /home/<x>, C:/Users/<x> prefix
    become "~", UNC host/share segments are masked, and a segment equal to the login name is masked."""
    if not isinstance(p, str) or not p:
        return p
    out = p
    h = os.path.expanduser("~")
    if h and h != "~" and len(h) > 3:
        out = re.sub(re.escape(h.rstrip("\\/")), lambda m: "~", out, flags=re.I)
    out = _HOME_ANY.sub(lambda m: "~", _UNC.sub(_unc_mask, out))
    users = _user_words()
    if users:
        out = "".join(MASK if x.lower() in users else x for x in _SEP.split(out))
    return out


def shown_command(adapter_id, argv, generic):
    """The command as audit rows show it: adapter id, executable basename, then the arguments. Generic (config)
    argv is reduced to a count; built-in adapter args (server-built flags + validated options) are path-masked."""
    exe = mask_path(os.path.basename(str(argv[0]))) if argv else ""
    rest = list(argv[1:])
    if generic:
        tail = (" +%d args" % len(rest)) if rest else ""
    else:
        tail = "".join(" " + (mask_path(a) if ("/" in a or "\\" in a) else a) for a in rest)
    return "%s %s%s" % (adapter_id, exe, tail)


def terminals_enabled(env=None):
    v = (env if env is not None else os.environ).get(FLAG_ENV, "")
    return str(v).strip().lower() in ("1", "true", "on", "yes")


class SessionError(Exception):
    """Refusal with a stable code and a suggested HTTP status for the serve.py layer."""

    def __init__(self, code, message, status=400):
        Exception.__init__(self, message)
        self.code = code
        self.message = message
        self.status = status

    def as_dict(self):
        return {"ok": False, "error": self.code, "message": self.message}


# --------------------------------------------------------------------------------------------
# Adapters
# --------------------------------------------------------------------------------------------
class Adapter:
    """One CLI. detect() uses shutil.which only; argv() returns a list, never a string."""

    def __init__(self, id, label, kind, binaries, base_args=(), env_allow=(), options=None,
                 prompt_patterns=(), fixed_argv=None, classify_mode=None, option_validators=None):
        self.id = id
        self.label = label
        self.kind = kind  # "shell" | "agent" | "tool"
        self.binaries = tuple(binaries)
        self.base_args = list(base_args)
        self.env_allow = tuple(env_allow)
        self.options = dict(options or {})  # opt name -> flag, e.g. {"model": "--model"}
        self.option_validators = dict(option_validators or {})
        if "resume_sid" in self.options and "resume_sid" not in self.option_validators:
            self.option_validators["resume_sid"] = RESUME_UUID_RE
        self.prompt_patterns = [re.compile(p) for p in prompt_patterns]
        self.fixed_argv = list(fixed_argv) if fixed_argv else None
        # Input classifier mode (safety.classify_input): "heuristic" for agents (input is a chat prompt),
        # "strict" for shells and generic/config tools (only allowlisted read-only commands skip the confirm).
        if classify_mode is None:
            classify_mode = "heuristic" if kind == "agent" else "strict"
        if classify_mode not in safety.MODES:
            raise ValueError("classify_mode must be one of %r" % (safety.MODES,))
        self.classify_mode = classify_mode

    def _which(self):
        for b in self.binaries:
            if os.path.isabs(b):
                if os.path.isfile(b):
                    return b
                continue
            p = shutil.which(b)
            if p:
                return os.path.abspath(p)
        return None

    def detect(self):
        p = self._which()
        return {"id": self.id, "label": self.label, "kind": self.kind, "installed": bool(p),
                "path": mask_path(p), "reason": None if p else "missing"}

    def argv(self, cwd, opts=None):
        exe = self._which()
        if not exe:
            raise SessionError("adapter_missing", "%s is not installed or not on PATH." % self.label, 400)
        if self.fixed_argv is not None:
            return [exe] + self.fixed_argv[1:]
        out = [exe] + self.base_args
        items = list((opts or {}).items())
        # Place --resume first when present so argv is deterministically [binary, "--resume", sid, ...].
        items.sort(key=lambda kv: (0 if kv[0] == "resume_sid" else 1))
        for k, v in items:
            flag = self.options.get(k)
            if flag is None:
                raise SessionError("bad_option", "Option %r is not allowed for %s." % (str(k)[:32], self.id), 400)
            validator = self.option_validators.get(k)
            if validator is not None:
                if not isinstance(v, str) or not validator.match(v):
                    raise SessionError("bad_option", "Option value for %r is not allowed." % str(k)[:32], 400)
            elif not isinstance(v, str) or not OPT_VALUE_RE.match(v) or v.startswith("-"):
                raise SessionError("bad_option", "Option value for %r is not allowed." % str(k)[:32], 400)
            out += [flag, v]
        return out


CLAUDE_PROMPTS = (r"Do you want to (?:proceed|make this edit|create|run|allow)", r"\b1\.\s*Yes\b.*\n?.*\b2\.\s",
                  r"\(y/n\)\s*$",
                  # Claude Code select dialogs (folder trust, MCP server, permission) end with this footer
                  # (seen in a real Windows PTY run, Claude Code 2.1.301).
                  r"Enter to confirm\s*\u00b7\s*Esc to cancel")
CODEX_PROMPTS = (r"(?i)allow (?:command|this)\?", r"(?i)\bapprove\b.*\?", r"\[y/N\]\s*$", r"(?i)\(y\)es.*\(n\)o")
GEMINI_PROMPTS = (r"(?i)allow execution\?", r"(?i)\bapply this change\?", r"\(y/n\)\s*$")
# agy (Antigravity CLI 1.5.23) dialogs, from a real Windows PTY run: the folder-trust question and the select footer
# "Navigate <middle dot> enter Confirm". The /help view's footer ("Navigate  Switch View  esc Close") has no
# "enter Confirm", so it stays idle. Tool-approval wording was NOT observed (no tool use in the smoke run).
AGY_PROMPTS = (r"(?i)do you trust the contents of this project\?", r"Navigate\s*\u00b7\s*enter Confirm",
               r"(?i)\b(?:allow|approve|run) (?:this|command|tool)[^\n?]{0,60}\?", r"\(y/n\)\s*$")


def _shell_adapters():
    out = [
        Adapter("shell:bash", "bash", "shell", ("bash",), ("-i",)),
        Adapter("shell:zsh", "zsh", "shell", ("zsh",), ("-i",)),
        Adapter("shell:pwsh", "PowerShell 7", "shell", ("pwsh",), ("-NoLogo",)),
        Adapter("shell:powershell", "Windows PowerShell", "shell", ("powershell",), ("-NoLogo",)),
        Adapter("shell:cmd", "cmd", "shell", ("cmd",), ()),
    ]
    return out


def builtin_adapters():
    ads = _shell_adapters() + [
        Adapter("claude", "Claude Code", "agent", ("claude",),
                env_allow=("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL", "CLAUDE_CONFIG_DIR"),
                options={"model": "--model", "resume_sid": "--resume"},
                option_validators={"resume_sid": RESUME_UUID_RE},
                prompt_patterns=CLAUDE_PROMPTS),
        Adapter("codex", "Codex", "agent", ("codex",),
                env_allow=("OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_HOME"),
                options={"model": "--model"}, prompt_patterns=CODEX_PROMPTS),
        Adapter("gemini", "Gemini CLI", "agent", ("gemini",),
                env_allow=("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_CLOUD_PROJECT"),
                options={"model": "--model"}, prompt_patterns=GEMINI_PROMPTS),
        # Google Antigravity CLI. Interactive argv is the bare binary. Options: --model only. --mode (auto /
        # accept-edits), --dangerously-skip-permissions, --sandbox and --settings are deliberately NOT offered:
        # they change what the agent may do without asking, and that is not a choice a browser request makes.
        # env_allow: auth and endpoint keys agy itself reads (from agy's own help text and messages).
        Adapter("agy", "Antigravity CLI (agy)", "agent", ("agy",),
                env_allow=("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GEMINI_BASE_URL", "GOOGLE_APPLICATION_CREDENTIALS",
                           "GOOGLE_CLOUD_PROJECT", "AGY_ADC_AUTH", "AGY_ACCOUNT"),
                options={"model": "--model"}, prompt_patterns=AGY_PROMPTS),
    ]
    return {a.id: a for a in ads}


APP_TILES = [
    {"id": "grok", "label": "Grok", "kind": "app", "managed": False, "open_url": "https://grok.com",
     "hint": "Grok bots run in the Grok phone or desktop app. Open it there; Paneboard does not run or meter it."},
    {"id": "muse", "label": "Muse", "kind": "app", "managed": False, "open_url": None,
     "hint": "Muse is a phone or desktop app. Open it there; Paneboard does not run or meter it."},
]


def app_tiles():
    return [dict(t) for t in APP_TILES]


# --------------------------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------------------------
class TerminalSettings:
    """Plain settings object. from_config() reads Paneboard's Config plus an optional raw "terminals" dict:
    {"workspaceRoots": [...], "maxSessions": 8, "bufferBytes": 262144,
     "generic": [{"id": "npm-dev", "label": "npm run dev", "argv": ["npm", "run", "dev"], "envAllow": []}],
     "envAllow": {"claude": ["EXTRA_KEY"]}, "promptPatterns": {"codex": ["regex"]}}
    Generic argv entries come from the local config file only, never from a request."""

    def __init__(self, workspace_roots=(), max_sessions=8, buffer_bytes=256 * 1024, generic=(), env_allow=None,
                 prompt_patterns=None, kill_grace=5.0, idle_after=2.0, send_rate=10, backend="auto"):
        self.workspace_roots = [r for r in workspace_roots if isinstance(r, str) and r.strip()]
        self.max_sessions = max(1, int(max_sessions))
        self.buffer_bytes = max(4096, int(buffer_bytes))
        self.generic = list(generic)
        self.env_allow = dict(env_allow or {})
        self.prompt_patterns = dict(prompt_patterns or {})
        self.kill_grace = float(kill_grace)
        self.idle_after = float(idle_after)
        self.send_rate = int(send_rate)
        self.backend = backend  # "auto" | "pty" | "pipe"
        self.problems = []

    @classmethod
    def from_config(cls, cfg=None, raw=None):
        raw = raw if isinstance(raw, dict) else {}
        roots = list(getattr(cfg, "git_repos", None) or [])
        for r in raw.get("workspaceRoots") or []:
            if isinstance(r, str) and r.strip():
                roots.append(os.path.abspath(os.path.expanduser(r.strip())))

        def num(k, d):
            v = raw.get(k)
            return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else d

        return cls(workspace_roots=roots, max_sessions=num("maxSessions", 8), buffer_bytes=num("bufferBytes", 256 * 1024),
                   generic=raw.get("generic") or [], env_allow=raw.get("envAllow") or {},
                   prompt_patterns=raw.get("promptPatterns") or {})


# --------------------------------------------------------------------------------------------
# Backends
# --------------------------------------------------------------------------------------------
def _winpty():
    try:
        from winpty import PtyProcess  # optional dependency: pywinpty
        return PtyProcess
    except Exception:  # noqa: BLE001
        return None


def pty_available():
    if IS_WINDOWS:
        return _winpty() is not None
    try:
        import pty  # noqa: F401
        import fcntl  # noqa: F401
        import termios  # noqa: F401
        return True
    except ImportError:
        return False


# --------------------------------------------------------------------------------------------
# Windows containment: one Job Object per session with KILL_ON_JOB_CLOSE. The job handle is never closed while
# this process lives, so when the server dies for ANY reason (crash, TerminateProcess, CTRL_BREAK, logoff) the
# OS closes the handle and kills every process in the job, grandchildren included. kill() uses
# TerminateJobObject (instant, whole tree); taskkill /T stays as the fallback when no job could be made.
# Known gap: a grandchild started in the few microseconds between CreateProcess and AssignProcessToJobObject
# is not in the job (Popen gives no CREATE_SUSPENDED hook).
# --------------------------------------------------------------------------------------------
_CONTAIN = {"problem": None}
_CONTAIN_LOCK = threading.Lock()


def containment_problem():
    with _CONTAIN_LOCK:
        return _CONTAIN["problem"]


def _set_contain_problem(msg):
    with _CONTAIN_LOCK:
        if _CONTAIN["problem"] is None:
            _CONTAIN["problem"] = msg


_K32 = None


def _k32():
    global _K32
    if _K32 is None:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
        k.SetInformationJobObject.restype = wintypes.BOOL
        k.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        k.AssignProcessToJobObject.restype = wintypes.BOOL
        k.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        k.TerminateJobObject.restype = wintypes.BOOL
        k.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k.CloseHandle.argtypes = (wintypes.HANDLE,)
        _K32 = k
    return _K32


def _make_kill_job():
    """A new Job Object that kills its processes when its last handle closes. None (and a problem note) on failure."""
    try:
        import ctypes
        from ctypes import wintypes
        k = _k32()

        class _Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class _Io(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

        class _Ext(ctypes.Structure):
            _fields_ = [("Basic", _Basic), ("Io", _Io), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        h = k.CreateJobObjectW(None, None)
        if not h:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
        info = _Ext()
        info.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k.SetInformationJobObject(h, 9, ctypes.byref(info), ctypes.sizeof(info)):  # JobObjectExtendedLimitInformation
            err = ctypes.get_last_error()
            k.CloseHandle(h)
            raise OSError(err, "SetInformationJobObject failed")
        return h
    except Exception as e:  # noqa: BLE001
        _set_contain_problem("Windows job object unavailable (%s): child processes may outlive a crashed server."
                             % type(e).__name__)
        return None


def _contain(pid, popen=None):
    """Put a just-started child in its own kill-on-close job. Returns the job handle or None (best effort)."""
    if not IS_WINDOWS:
        return None
    job = _make_kill_job()
    if job is None:
        return None
    k = _k32()
    ph, opened = None, False
    try:
        ph = int(popen._handle) if popen is not None and getattr(popen, "_handle", None) else None
    except (TypeError, ValueError):
        ph = None
    if ph is None:
        ph = k.OpenProcess(0x0100 | 0x0001, False, int(pid))  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        opened = bool(ph)
    ok = bool(ph) and bool(k.AssignProcessToJobObject(job, ph))  # (hJob, hProcess)
    if opened:
        k.CloseHandle(ph)
    if not ok:
        if popen is not None and popen.poll() is not None:
            k.CloseHandle(job)  # it already exited: nothing to contain
            return None
        k.CloseHandle(job)
        _set_contain_problem("A terminal could not be added to a Windows job object: it may outlive a crashed server.")
        return None
    return job  # kept open while the session runs; released by _release_job once the session has exited


def _job_kill(job):
    try:
        return bool(job) and bool(_k32().TerminateJobObject(job, 1))
    except Exception:  # noqa: BLE001
        return False


def _job_close(job):
    try:
        return bool(job) and bool(_k32().CloseHandle(job))
    except Exception:  # noqa: BLE001
        return False


def _release_job(proc):
    """Close this session's own job handle, once, and only after its process has exited (KILL_ON_JOB_CLOSE then
    reaps any leftover grandchildren of THIS session; other sessions have their own jobs). Never while running."""
    job = getattr(proc, "job", None)
    if not job:
        return False
    try:
        if proc.poll() is None:
            return False
    except Exception:  # noqa: BLE001
        return False
    proc.job = None
    return _job_close(job)


class _PipeProc:
    mode = "pipe"

    def __init__(self, argv, cwd, env):
        kw = {}
        if IS_WINDOWS:
            # New process group so CTRL_BREAK and taskkill /T reach the tree. CREATE_NO_WINDOW only when this
            # server has no console (pythonw/autostart): a console-less child cannot receive CTRL_BREAK.
            kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200) | (0 if _has_console() else getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            kw["start_new_session"] = True
        self.p = subprocess.Popen(list(argv), cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, bufsize=0, close_fds=True, **kw)
        self.pid = self.p.pid
        self.job = _contain(self.pid, self.p)

    def read(self, n=4096):
        try:
            return self.p.stdout.read(n) or b""
        except (OSError, ValueError):
            return b""

    def write(self, data):
        self.p.stdin.write(data.encode("utf-8"))
        self.p.stdin.flush()

    def resize(self, cols, rows):
        return False

    def interrupt(self):
        """True when the interrupt was delivered. On Windows CTRL_BREAK needs this server to have a console
        (a pythonw / autostart server has none, and its children were started with CREATE_NO_WINDOW)."""
        try:
            if IS_WINDOWS:
                if not _has_console():
                    return False
                os.kill(self.pid, signal.CTRL_BREAK_EVENT)
            else:
                os.killpg(os.getpgid(self.pid), signal.SIGINT)
            return True
        except (OSError, AttributeError, ValueError):
            return False

    def poll(self):
        return self.p.poll()

    def wait(self, timeout=None):
        try:
            return self.p.wait(timeout)
        except subprocess.TimeoutExpired:
            return None

    def terminate(self):
        if IS_WINDOWS and self.p.poll() is None and _job_kill(self.job):
            return
        _terminate_tree(self.pid, self.p, force=False)

    def kill(self):
        if IS_WINDOWS and self.p.poll() is None and _job_kill(self.job):
            return
        _terminate_tree(self.pid, self.p, force=True)

    def close(self):
        _release_job(self)
        for f in (self.p.stdin, self.p.stdout):
            try:
                if f:
                    f.close()
            except OSError:
                pass


def _has_console():
    try:
        import ctypes
        return bool(ctypes.windll.kernel32.GetConsoleWindow())
    except Exception:  # noqa: BLE001
        return False


def _terminate_tree(pid, popen, force):
    if popen is not None and popen.poll() is not None:
        return
    if IS_WINDOWS:
        tk = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "taskkill.exe")
        if os.path.isfile(tk):
            try:
                subprocess.run([tk, "/T", "/F", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except (OSError, subprocess.SubprocessError):
                pass
        if popen is not None and popen.poll() is None:
            try:
                popen.kill()
            except OSError:
                pass
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL if force else signal.SIGTERM)
    except (OSError, ProcessLookupError):
        if popen is not None:
            try:
                popen.kill() if force else popen.terminate()
            except OSError:
                pass


class _PosixPtyProc:
    mode = "pty"

    def __init__(self, argv, cwd, env, cols, rows):
        import fcntl
        import pty
        import termios
        self._fcntl, self._termios = fcntl, termios
        master, slave = pty.openpty()
        self._set_size(master, cols, rows)

        def _child():  # runs in the child between fork and exec: new session + controlling tty
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        try:
            self.p = subprocess.Popen(list(argv), cwd=cwd, env=env, stdin=slave, stdout=slave, stderr=slave,
                                      close_fds=True, preexec_fn=_child)
        finally:
            os.close(slave)
        self.fd = master
        self.pid = self.p.pid

    def _set_size(self, fd, cols, rows):
        import struct
        try:
            self._fcntl.ioctl(fd, self._termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except OSError:
            pass

    def read(self, n=4096):
        try:
            return os.read(self.fd, n)
        except OSError:
            return b""  # EIO when the child side closes

    def write(self, data):
        b = data.encode("utf-8")
        while b:
            k = os.write(self.fd, b)
            b = b[k:]

    def resize(self, cols, rows):
        self._set_size(self.fd, cols, rows)
        return True

    def interrupt(self):
        self.write("\x03")

    def poll(self):
        return self.p.poll()

    def wait(self, timeout=None):
        try:
            return self.p.wait(timeout)
        except subprocess.TimeoutExpired:
            return None

    def terminate(self):
        _terminate_tree(self.pid, self.p, force=False)

    def kill(self):
        _terminate_tree(self.pid, self.p, force=True)

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


class _WinPtyProc:
    """pywinpty (ConPTY) wrapper. Exercised by hand on Windows 11 with pywinpty 3.1.2 (launch, read, send, resize,
    kill of the whole tree via the Job Object); not in CI, because pywinpty is optional (`paneboard[pty]`)."""
    mode = "pty"

    def __init__(self, argv, cwd, env, cols, rows, PtyProcess):
        self.p = PtyProcess.spawn(list(argv), cwd=cwd, env=env, dimensions=(rows, cols))
        self.pid = self.p.pid
        self.job = _contain(self.pid, None)

    def read(self, n=4096):
        try:
            s = self.p.read(n)
        except EOFError:
            return b""
        except Exception:  # noqa: BLE001
            return b""
        return s.encode("utf-8") if isinstance(s, str) else (s or b"")

    def write(self, data):
        self.p.write(data)

    def resize(self, cols, rows):
        try:
            self.p.setwinsize(rows, cols)
            return True
        except Exception:  # noqa: BLE001
            return False

    def interrupt(self):
        self.write("\x03")

    def poll(self):
        try:
            return None if self.p.isalive() else (self.p.exitstatus if self.p.exitstatus is not None else 0)
        except Exception:  # noqa: BLE001
            return 0

    def wait(self, timeout=None):
        end = time.monotonic() + (timeout or 0)
        while self.poll() is None:
            if timeout is not None and time.monotonic() >= end:
                return None
            time.sleep(0.05)
        return self.poll()

    def terminate(self):
        if _job_kill(self.job):
            return
        _terminate_tree(self.pid, None, force=False)

    def kill(self):
        if _job_kill(self.job):
            return
        try:
            self.p.terminate(force=True)
        except Exception:  # noqa: BLE001
            _terminate_tree(self.pid, None, force=True)

    def close(self):
        _release_job(self)
        try:
            self.p.close()
        except Exception:  # noqa: BLE001
            pass


class PipeBackend:
    mode = "pipe"

    def spawn(self, argv, cwd, env, cols=120, rows=32):
        return _PipeProc(argv, cwd, env)


class PtyBackend:
    mode = "pty"

    def spawn(self, argv, cwd, env, cols=120, rows=32):
        if IS_WINDOWS:
            cls = _winpty()
            if cls is None:
                raise SessionError("pty_unavailable", "PTY mode on Windows needs the optional pywinpty package.", 500)
            return _WinPtyProc(argv, cwd, env, cols, rows, cls)
        return _PosixPtyProc(argv, cwd, env, cols, rows)


class _WrappedProc:
    """In-memory proc handle for `paneboard wrap` sessions: output arrives via push(), approved inputs queue for poll_in()."""
    mode = "pty"
    is_wrapped = True

    def __init__(self):
        self.pid = None
        self._lock = threading.Lock()
        self._writes = deque()
        self._writes_chars = 0
        self._resize = None
        self._kill = False
        self._exit_code = None
        self._done = threading.Event()

    def write(self, data):
        with self._lock:
            if self._exit_code is not None or self._kill:
                raise OSError("wrapped session is closed")
            if len(self._writes) >= WRAP_IN_MAX_ITEMS or self._writes_chars + len(data) > WRAP_IN_MAX_CHARS:
                raise OSError("wrapped input queue is full")
            self._writes.append(data)
            self._writes_chars += len(data)

    def resize(self, cols, rows):
        with self._lock:
            if self._exit_code is not None or self._kill:
                return False
            self._resize = [int(cols), int(rows)]
            return True

    def interrupt(self):
        try:
            self.write("\x03")
            return True
        except OSError:
            return False

    def poll(self):
        with self._lock:
            return self._exit_code

    def wait(self, timeout=None):
        self._done.wait(timeout)
        return self.poll()

    def terminate(self):
        with self._lock:
            self._kill = True
            self._writes.clear()
            self._writes_chars = 0
            if self._exit_code is None:
                self._exit_code = -15
        self._done.set()

    def kill(self):
        with self._lock:
            self._kill = True
            self._writes.clear()
            self._writes_chars = 0
            if self._exit_code is None:
                self._exit_code = -9
        self._done.set()

    def mark_exited(self, exit_code=None):
        with self._lock:
            if self._exit_code is None:
                self._exit_code = 0 if exit_code is None else int(exit_code)
            self._writes.clear()
            self._writes_chars = 0
        self._done.set()

    def drain_in(self):
        with self._lock:
            writes = list(self._writes)
            self._writes.clear()
            self._writes_chars = 0
            resize = self._resize
            self._resize = None
            kill = self._kill
        return {"writes": writes, "resize": resize, "kill": kill}

    def close(self):
        self._done.set()


class WrappedBackend:
    mode = "pty"

    def spawn(self, argv=None, cwd=None, env=None, cols=80, rows=24):
        return _WrappedProc()


def default_backend(mode="auto"):
    if mode == "pipe":
        return PipeBackend()
    if mode == "pty" or pty_available():
        return PtyBackend()
    return PipeBackend()


# --------------------------------------------------------------------------------------------
# Path checks
# --------------------------------------------------------------------------------------------
def _is_unc(p):
    return p.startswith("\\\\") or p.startswith("//")


def _norm(p):
    return os.path.normcase(os.path.realpath(p))


def resolve_cwd(cwd, roots):
    """Real path of cwd when it is a directory inside one of roots, else SessionError."""
    if not isinstance(cwd, str) or not cwd.strip() or "\x00" in cwd or len(cwd) > 1024:
        raise SessionError("bad_cwd", "Working folder is missing or invalid.", 400)
    raw = cwd.strip()
    if _is_unc(raw) or raw.startswith("\\\\?\\"):
        raise SessionError("bad_cwd", "Network (UNC) paths are not allowed.", 400)
    if not os.path.isabs(raw):
        raise SessionError("bad_cwd", "Working folder must be an absolute path.", 400)
    real = _norm(raw)
    if _is_unc(real):
        raise SessionError("bad_cwd", "Network (UNC) paths are not allowed.", 400)
    if not os.path.isdir(real):
        raise SessionError("bad_cwd", "Working folder does not exist.", 400)
    for r in roots:
        if not isinstance(r, str) or not r.strip() or _is_unc(r):
            continue
        rr = _norm(r)
        try:
            if os.path.commonpath([rr, real]) == rr:
                return os.path.realpath(raw)
        except ValueError:  # different drives
            continue
    raise SessionError("cwd_outside_workspace", "Working folder is outside the tracked repos and workspace roots.", 403)


def build_env(adapter_keys=(), extra_keys=(), source=None, pipe_mode=False):
    """Minimal child environment: base keys + adapter/config allowlisted keys. Values never leave the server."""
    src = os.environ if source is None else source
    want = list(BASE_ENV_KEYS) + (list(WINDOWS_ENV_KEYS) if IS_WINDOWS else []) + list(adapter_keys) + list(extra_keys)
    valid = [k for k in want if isinstance(k, str) and ENV_KEY_RE.match(k.replace("(X86)", ""))]
    want_u = {k.upper() for k in valid} | set(valid)  # exact names too: no_proxy is not NO_PROXY on POSIX
    env = {}
    for k, v in src.items():
        if (k.upper() if IS_WINDOWS else k) in want_u or k in want_u:
            env[k] = v
    if "TERM" not in env:
        env["TERM"] = "dumb" if pipe_mode else "xterm-256color"
    if pipe_mode:
        env.setdefault("PYTHONUNBUFFERED", "1")
    return env


# --------------------------------------------------------------------------------------------
# Session
# --------------------------------------------------------------------------------------------
class _Session:
    def __init__(self, sid, adapter, cwd, proc, buffer_bytes, cols, rows):
        self.id = sid
        self.adapter = adapter
        self.cwd = cwd
        self.proc = proc
        self.mode = getattr(proc, "mode", "pipe")
        self.cols, self.rows = cols, rows
        self.started = time.time()
        self.last_output = time.monotonic()
        self.exit_code = None
        self.error = None
        self.lock = threading.Lock()
        self.chunks = deque()  # (seq, text)
        self.size = 0
        self.cap = buffer_bytes
        self.seq = 0
        self.dropped_through = 0  # highest seq evicted from the ring
        self.pending = ""  # raw output not shown yet (partial line, held secret, open escape string)
        self.pending_ts = 0.0
        self.ctx = ""  # raw text of the current line already shown (redaction context for the next emit)
        self.in_pem = False
        self.osc_drop = False
        self.osc_dropped = 0  # chars dropped inside the current overlong escape string
        self._pem_held = False  # last _hold_point held an unfinished "-----BEGIN" header
        self.mask_open = False
        self.tail = ""  # ANSI-stripped recent output: waiting-detection fallback when there is no screen
        try:
            self.screen = vt_screen.Screen(rows, cols, newline_mode=self.mode == "pipe")
        except Exception:  # noqa: BLE001
            self.screen = None
        self.replies = deque(maxlen=vt_screen.MAX_REPLIES)  # emulator answers not written to the process yet
        self.reply_times = deque()
        self.replies_sent = self.replies_dropped = 0
        self.reply_lock = threading.Lock()  # held while checking + writing a reply; _stop takes it before stopping
        self.stopping = False
        self.qcarry = ""  # an unfinished query ("ESC[", "ESC[6") at the end of the last read
        self._screen_cache = None  # (version, served screen dict)
        self._wait_cache = None  # (version, adapter patterns id, waiting bool)
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.sends = deque()
        self.pushes = deque()
        self.allowlist = safety.SessionAllowlist()
        # Text sent with enter=False that the user has not submitted yet. send() classifies pending + new text so
        # a command cannot be split across sends ("rm -r" then "f /") to dodge the classifier. Cleared by a send
        # with enter, by a newline in the text and by the enter / ctrl-c keys.
        self.input_pending = ""
        self.input_lock = threading.Lock()
        self.reader = None
        self.closed = False

    def _store(self, text, screen_text=None):
        """Store text for the stream view and feed the emulator screen_text (default: the same text). Both are
        redacted; screen_text may be masked less eagerly (see mask_keep_controls), and redact_screen_rows masks the
        rendered rows again before they are served."""
        if not text:
            return
        self.seq += 1
        n = len(text.encode("utf-8", "replace"))
        self.chunks.append((self.seq, text, n))
        self.size += n
        while self.size > self.cap and len(self.chunks) > 1:
            s, _, k = self.chunks.popleft()
            self.size -= k
            self.dropped_through = s
        self.tail = (self.tail + _tail_text(text))[-2048:]
        if self.screen is not None:
            try:  # the emulator only ever sees text that has already been through _emit's redaction
                self.screen.feed(text if screen_text is None else screen_text)
                for r in self.screen.take_replies():
                    self._queue_reply(r)
            except Exception:  # noqa: BLE001  (never expected; the stream view keeps working without a screen)
                self.screen = None

    def _queue_reply(self, r):
        """Queue a query answer for the reader thread to write (caller holds self.lock). PTY mode only."""
        if self.mode != "pty":
            return
        if len(self.replies) == self.replies.maxlen:
            self.replies_dropped += 1
        self.replies.append(r)

    def _answer_query(self, m):
        """Answer a 7-bit DSR / DA query cut out of the raw output (caller holds self.lock). False when it is not
        one that is answered here (it then stays in the text and the emulator treats it as usual)."""
        params, final = m.group(1), m.group(2)
        first = params.split(";")[0]
        p0 = int(first[-5:]) if first.isdigit() else None
        if final == "c":
            if p0:
                return False
            if self.pending:
                self._process(mode="idle")
            self._queue_reply("\x1b[?1;2c")
            return True
        if p0 not in (5, 6):
            return False
        if self.pending:  # show the partial line first (held secrets stay held) so the cursor is where it belongs
            self._process(mode="idle")
        if p0 == 5:
            self._queue_reply("\x1b[0n")
        else:
            cy, cx = (self.screen.cy, self.screen.cx) if self.screen is not None else (0, 0)
            self._queue_reply("\x1b[%d;%dR" % (cy + 1, cx + 1))
        return True

    def ingest(self, data, final=False):
        text = self.decoder.decode(data, final=final)
        with self.lock:
            text, self.qcarry = self.qcarry + text, ""
            if not final:  # an unfinished query at the end of this read: finish it with the next read
                t = _QUERY_TAIL.search(text, max(0, len(text) - 11))
                if t:
                    text, self.qcarry = text[:t.start()], text[t.start():]
            pos = 0
            for m in _QUERY.finditer(text):
                head = text[pos:m.start()]
                self._ingest_text(head)
                if self._answer_query(m):
                    pos = m.end()
                else:
                    self._ingest_text(m.group(0))
                    pos = m.end()
            self._ingest_text(text[pos:])
            if final:
                self._process(mode="final")

    def _ingest_text(self, text):
        # Feed at most SCAN_CHUNK chars per pass so one redaction call never scans more than about
        # SCAN_CHUNK + MAX_HOLD + CTX_KEEP chars, however large a single read is (DoS bound on the regexes).
        for i in range(0, len(text), SCAN_CHUNK):
            piece = text[i:i + SCAN_CHUNK]
            self.last_output = time.monotonic()
            if not self.pending:
                self.pending_ts = time.monotonic()
            self.pending += piece
            self._process(mode="force" if len(self.pending) > MAX_HOLD else "lines")

    def flush(self, force=False, locked=False):
        """Show a quiet partial line (idle) or everything (force). Secret-looking tails stay held / masked."""
        def go():
            if self.pending and (force or time.monotonic() - self.pending_ts >= PARTIAL_HOLD):
                self._process(mode="final" if force else "idle")
        if locked:
            go()
        else:
            with self.lock:
                go()

    # -- carry-over redaction (caller holds self.lock) --
    def _process(self, mode):
        """mode: "lines" (emit complete lines only), "idle" / "force" (also the partial line, holding a
        secret-looking last word), "final" (emit everything; a held secret becomes REDACT_LABEL)."""
        buf, self.pending = self.pending, ""
        if self.osc_drop:  # inside an overlong escape string: drop until its terminator (BEL, ESC \ or C1 ST)
            m = re.search(r"\x07|\x1b\\|\x9c", buf)
            if not m:
                if buf.endswith("\x1b") and mode != "final":  # ESC of a split ESC \ : keep it for the next read
                    self.osc_dropped += len(buf) - 1
                    self.pending = "\x1b"
                    if self.osc_dropped <= OSC_DROP_CAP:
                        return
                    buf = buf[:-1]
                else:
                    self.osc_dropped += len(buf)
                if self.osc_dropped <= OSC_DROP_CAP:
                    return
                # Never terminated: stop dropping at the next newline so later output is not lost forever.
                nl = buf.find("\n")
                if nl < 0:
                    self.pending = ""
                    return
                m = re.match(r"[^\n]*\n", buf)
                self.pending = ""
            buf, self.osc_drop, self.osc_dropped = buf[m.end():], False, 0
        if self.mask_open:  # continuation of a word already masked: drop until whitespace
            m = re.match(r"\S*", buf)
            if m.end() == len(buf) and mode != "final":
                return
            buf, self.mask_open = buf[m.end():], False
        buf = _OSC_STRIP.sub("", buf)
        esc = ""
        m = _OSC_OPEN.search(buf)
        if m:
            buf, esc = buf[:m.start()], buf[m.start():]
            if mode == "final":
                esc = ""
            elif len(esc) > MAX_HOLD:
                # Drop it; keep a trailing ESC so an ESC \ terminator split across reads is still found.
                esc, self.osc_drop = ("\x1b" if esc.endswith("\x1b") else ""), True
        cut = buf.rfind("\n") + 1
        if cut:
            self._emit(buf[:cut])
            self.pending_ts = time.monotonic()  # the hold clock of the new partial line starts now
        rest = buf[cut:]
        if rest and self.in_pem and mode != "final":
            # Inside a private key block: nothing is shown until END; keep only enough to find the END marker.
            self.pending = rest[-MAX_HOLD:] + esc
            return
        if rest and mode != "lines":
            hold, reveal = self._hold_point(rest)
            if self.osc_drop:  # the pending buffer now belongs to the dropped escape string: settle rest now
                mode = "final"
            if mode == "final":
                self._emit(rest[:reveal])
                if reveal < len(rest):
                    self._emit_label()
                rest = ""
            elif len(rest) - hold > MAX_HOLD or (
                    hold < len(rest) and mode == "idle" and not self._pem_held
                    and time.monotonic() - self.pending_ts >= SECRET_HOLD):
                # A "secret" that never ends, or one held SECRET_HOLD seconds: show what was shown plus its
                # recognisable prefix (e.g. token prefix, password=), mask the rest and drop its continuation up to whitespace.
                self._emit(rest[:reveal])
                if reveal < len(rest):
                    self._emit_label()
                    self.mask_open = True
                rest = ""
            else:
                self._emit(rest[:hold])
                rest = rest[hold:]
        self.pending = rest + esc
        if not self.pending:
            self.pending_ts = 0.0

    def _hold_point(self, rest):
        """(hold, reveal) indexes in rest. Text from hold on must stay held; when it is finally shown masked, only
        rest[hold:reveal] (the secret's own prefix, e.g. a token prefix or "password=") is shown raw.

        Decided on the already-shown start of the line (self.ctx) + rest, so a secret whose first characters were
        shown before it was recognisable ("np" then "m_...") still holds everything that follows. Held: a word with
        a secret prefix in it, the word after a secret lead (Bearer, --token, password=), an unfinished URL
        authority (scheme://user:PASS before the "@"), an unfinished PEM header."""
        ctx = self.ctx
        k = len(ctx)
        t = ctx + rest
        n = len(rest)
        hold = reveal = n

        def take(start_t, reveal_t):
            nonlocal hold, reveal
            h = max(0, start_t - k)
            if h < hold:
                hold, reveal = h, max(h, min(n, reveal_t - k))

        b = t.rfind("-----BEGIN")
        self._pem_held = b >= 0 and not re.search(r"KEY-----", t[b:])
        if self._pem_held:  # an unfinished key header is held (no SECRET_HOLD timeout) until it ends or MAX_HOLD
            take(b, b)
        ws = max(t.rfind(" "), t.rfind("\t"), t.rfind("\r"))
        word_start = ws + 1
        if word_start < len(t):
            word = t[word_start:]
            m = redact_patterns.SECRET_PREFIX.search(t, word_start)
            if m:
                km = _KEYED_KEY.match(t, m.start())
                if km and self._benign(t[km.end():], km.group(1)):
                    m = None
            if m:
                end = m.start() + 4 if t[m.start():m.start() + 4] in redact_patterns.AWS_KEY_PREFIXES else m.end()
                take(m.start(), end)
            mu = _URL_AUTH_OPEN.search(t, word_start)
            if mu and not re.fullmatch(r"\d{0,5}", mu.group(1)):  # host:port is not a password
                take(mu.start(1), mu.start(1))
            lead = t[:word_start]
            if redact_patterns.SECRET_LEAD.search(lead):
                km = re.search(_KEYED_KEY.pattern + r"\Z", lead[-200:])
                if not (km and self._benign(word, km.group(1))):
                    take(word_start, word_start)
        return hold, reveal

    @staticmethod
    def _benign(value, token_key):
        """A KEY=value value that redact_patterns does not mask (false, /a/path, or a number after a token-count key)."""
        if not value:
            return False
        return bool(redact_patterns.BENIGN_VALUE.match(value)
                    or (token_key and redact_patterns.BENIGN_NUMBER.match(value)))

    def _emit_label(self):
        self._store(safety.REDACT_LABEL)
        self.ctx = ""

    def _emit(self, raw):
        """Redact raw together with the already-shown start of its line, store only the new part."""
        if not raw:
            return
        if self.in_pem:
            m = _PEM_END.search(raw)
            end = m.end() if m else None
            if end is None and "\x1b" in raw:  # an END marker assembled with cursor moves
                cp, idx = _strip_for_match(raw)
                m = _PEM_END.search(cp)
                end = idx[m.end() - 1] + 1 if m else None
            if end is None:
                return
            raw, self.in_pem, self.ctx = raw[end:], False, ""
            if not raw:
                return
        s, k = self.ctx + raw, len(self.ctx)
        begins = [m.start() for m in _PEM_BEGIN.finditer(s) if m.start() >= k or m.end() > k]
        open_pem = begins and not _PEM_END.search(s, begins[-1])
        if not begins and "\x1b" in s:  # a key header assembled with cursor moves ("-----BEGIN " ESC[3;12H "PRIVATE ...")
            cp, idx = _strip_for_match(s)
            bm = [m for m in _PEM_BEGIN.finditer(cp) if idx[m.end() - 1] >= k]
            if bm and not _PEM_END.search(cp, bm[-1].end()):
                begins, open_pem = [idx[bm[-1].start()]], True
        if open_pem:
            out = mask_keep_controls(s[:begins[-1]], safety.REDACT_LABEL, k) + safety.REDACT_LABEL
            scr = mask_keep_controls(s[:begins[-1]], safety.REDACT_LABEL, k, strong=False) + safety.REDACT_LABEL
            self.in_pem = True
        else:
            out = mask_keep_controls(s, safety.REDACT_LABEL, k)
            scr = mask_keep_controls(s, safety.REDACT_LABEL, k, strong=False)
        self._store(out, scr)
        nl = s.rfind("\n")
        self.ctx = ("" if open_pem else s[nl + 1:])[-CTX_KEEP:]


    def screen_waiting(self, patterns):
        """True when a prompt pattern matches the rendered screen (caller holds self.lock). Cached per version."""
        return self.screen_waiting_info(patterns)[0]

    def screen_waiting_info(self, patterns):
        """(hit, waiting_prompt, prompt_hash) against the rendered screen (caller holds self.lock). Cached per version."""
        scr = self.screen
        c = self._wait_cache
        if c and c[0] == scr.version and c[1] is patterns:
            return c[2], c[3], c[4]
        rows = scr.lines()
        while rows and not rows[-1]:
            rows.pop()
        logical, cur = [], ""
        for row, wrapped in zip(rows, scr.wrap):
            cur += row if wrapped else row.rstrip(" ")
            if not wrapped:
                logical.append(cur)
                cur = ""
        if cur:
            logical.append(cur)
        texts = ["\n".join(rows)[-WAIT_SCAN:], " ".join(rows)[-WAIT_SCAN:], "\n".join(logical)[-WAIT_SCAN:]]
        hit = any(p.search(t) for p in patterns for t in texts)
        if hit:
            view = self.screen_view()
            snippet = _extract_prompt_snippet(view["lines"] if view else rows, patterns)
            phash = _prompt_hash(snippet)
        else:
            snippet, phash = "", ""
        self._wait_cache = (scr.version, patterns, hit, snippet, phash)
        return hit, snippet, phash

    def screen_snapshot(self):
        """(cached view, None) or (None, raw snapshot) of the screen (caller holds self.lock; a cheap copy). The
        redaction of a raw snapshot runs in finish_screen_view WITHOUT the lock, so the reader thread is not held up."""
        scr = self.screen
        if scr is None:
            return None, None
        c = self._screen_cache
        if c and c[0] == scr.version:
            return c[1], None
        raw = ["".join(row) for row in scr.grid]
        cont = [w or (row[-1] != " ") for w, row in zip(scr.wrap, scr.grid)]
        meta = {"cursor": [scr.cy, scr.cx], "rows": scr.rows, "cols": scr.cols, "alt": scr.in_alt,
                "cursor_visible": scr.cursor_visible}
        return None, (scr.version, raw, cont, meta)

    def finish_screen_view(self, snap):
        """Redact a raw snapshot (no lock needed), then cache it if the screen has not changed meanwhile."""
        version, raw, cont, meta = snap
        view = dict(meta, lines=redact_screen_rows(raw, cont))
        with self.lock:
            if self.screen is not None and self.screen.version == version:
                self._screen_cache = (version, view)
        return view

    def screen_view(self):
        """The redacted screen for the read payload (caller holds self.lock). Cached per emulator version."""
        view, snap = self.screen_snapshot()
        if snap is None:
            return view
        version, raw, cont, meta = snap
        view = dict(meta, lines=redact_screen_rows(raw, cont))
        self._screen_cache = (version, view)
        return view


def _row_word_edges(row, at_end):
    """(start, end) of the last word of row (at_end) or the first word, ignoring borders and box drawing."""
    if at_end:
        e = len(row.rstrip(_ROW_EDGE))
        b = e
        while b > 0 and not row[b - 1].isspace() and row[b - 1] not in _ROW_EDGE:
            b -= 1
        return b, e
    b = len(row) - len(row.lstrip(_ROW_EDGE))
    e = b
    while e < len(row) and not row[e].isspace() and row[e] not in _ROW_EDGE:
        e += 1
    return b, e


def redact_screen_rows(rows, cont):
    """Mask secrets in rendered screen rows with the same secret shapes (redact_patterns) as the stream.

    rows are the raw visible rows; cont[i] is True when row i continues on row i+1 (autowrap, or the row is filled
    to its last column). Such rows are joined into one logical line before matching. The last word of a row and the
    first word of the next row are also matched joined ("" and " " between them), so a token a TUI wraps by hand
    inside a box is still caught. Each masked piece becomes REDACT_LABEL; trailing blanks are trimmed."""
    n = len(rows)
    masks = [[] for _ in range(n)]
    label = safety.REDACT_LABEL
    groups = []
    i = 0
    while i < n:
        j = i
        while j < n - 1 and cont[j]:
            j += 1
        groups.append((i, j))
        i = j + 1
    for a, b in groups:
        offs, pos = [], 0
        for k in range(a, b + 1):
            offs.append(pos)
            pos += len(rows[k])
        joined = "".join(rows[a:b + 1])
        for x, y in match_spans(joined):
            for k in range(a, b + 1):
                rs = offs[k - a]
                re_ = rs + len(rows[k])
                if x < re_ and y > rs:
                    masks[k].append((max(x, rs) - rs, min(y, re_) - rs))
    for (_, b), (a2, _) in zip(groups, groups[1:]):
        ts, te = _row_word_edges(rows[b], True)
        hs, he = _row_word_edges(rows[a2], False)
        tail, head = rows[b][ts:te], rows[a2][hs:he]
        if not tail or not head:
            continue
        for sep in ("", " "):
            t, lj = len(tail), len(tail) + len(sep)
            for x, y in match_spans(tail + sep + head):
                if x <= lj < y:
                    if x < t:
                        masks[b].append((ts + x, te))
                    masks[a2].append((hs, hs + min(y - lj, len(head))))
        # A token cut at the end of a row (masked there, or already masked by the stream) continues on the next
        # row: mask a token-like first word there too. Over-masks a normal word that follows a masked token.
        ends_masked = tail.endswith(label) or any(y >= te > x for x, y in masks[b])
        hm = _TOKENISH.match(head)
        if ends_masked and hm and hm.end() == len(head):
            masks[a2].append((hs, he))
    # Private key block drawn with cursor moves: a BEGIN header on a row masks the rows below it up to the END
    # marker (or _PEM_ROWS rows), whatever the stream saw.
    k = 0
    while k < n:
        if _PEM_BEGIN.search(_strip_for_match(rows[k])[0]):
            masks[k].append((0, len(rows[k])))
            j = k + 1
            while j < n and j <= k + _PEM_ROWS:
                masks[j].append((0, len(rows[j])))
                if _PEM_END.search(_strip_for_match(rows[j])[0]):
                    break
                j += 1
            k = j + 1
            continue
        k += 1
    out = []
    for k in range(n):
        row = rows[k]
        if masks[k] and row.strip(" "):
            parts, pos = [], 0
            for x, y in sorted(masks[k]):
                if y <= pos:
                    continue
                if x < pos:  # overlaps the piece just masked: one label for both
                    pos = y
                    continue
                parts.append(row[pos:x])
                parts.append(label)
                pos = y
            parts.append(row[pos:])
            row = "".join(parts)
        out.append(row.rstrip(" "))
    return out


def _clean(text):
    """One-shot redaction of a complete string (escape strings stripped). Streaming output uses _Session._emit."""
    return safety.redact(_OSC_STRIP.sub("", text))


def _prompt_hash(text):
    return hashlib.sha256((text or "").encode("utf-8", "replace")).hexdigest()[:12] if text else ""


def _extract_prompt_snippet(lines, patterns):
    """Redacted 1-2 line snippet (max 240 chars) around the matched waiting prompt."""
    non_empty = [re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", ln).strip() for ln in lines]
    non_empty = [ln for ln in non_empty if ln]
    if not non_empty:
        return ""
    hit_idx = None
    for i in range(len(non_empty) - 1, -1, -1):
        if any(p.search(non_empty[i]) for p in patterns):
            hit_idx = i
            break
    if hit_idx is not None:
        cur = non_empty[hit_idx]
        if _PROMPT_FOOTER_RE.search(cur) and hit_idx > 0:
            picked = [non_empty[hit_idx - 1], cur]
        elif hit_idx + 1 < len(non_empty):
            picked = [cur, non_empty[hit_idx + 1]]
        elif hit_idx > 0:
            picked = [non_empty[hit_idx - 1], cur]
        else:
            picked = [cur]
    else:
        picked = non_empty[-2:]
    snippet = safety.redact("\n".join(picked))
    snippet = re.sub(r"[ \t]+", " ", snippet).strip()
    if len(snippet) > WAITING_PROMPT_MAX:
        snippet = snippet[: WAITING_PROMPT_MAX - 1] + "\u2026"
    return snippet


def _approve_key_for_prompt(prompt_text, mode):
    """One-time approve key (never 'always')."""
    eol = "\r" if mode == "pty" else "\n"
    if _YN_PROMPT_RE.search(prompt_text or ""):
        return "y" + eol
    if _ENTER_CONFIRM_RE.search(prompt_text or ""):
        return eol
    if _MENU_YES_RE.search(prompt_text or ""):
        return "1" + eol
    return eol


def _deny_key_for_prompt(prompt_text, mode):
    """Cancel / deny key (never 'always')."""
    eol = "\r" if mode == "pty" else "\n"
    if _YN_PROMPT_RE.search(prompt_text or "") and not _ENTER_CONFIRM_RE.search(prompt_text or ""):
        return "n" + eol
    return "\x1b"


def _wrap_adapter_for_label(label, command=None):
    """Adapter metadata for a `paneboard wrap` session. label is display text only (`--label` is free text).
    The classify mode and prompt patterns come from command, the wrapped program's basename: a known agent gets
    heuristic mode and its prompt patterns, anything else (or no command) gets strict."""
    clean = re.sub(r"[\x00-\x1f\x7f]", "", str(label or "wrap")).strip()[:60] or "wrap"
    cmd = re.sub(r"[\x00-\x1f\x7f]", "", command).strip()[:260] if isinstance(command, str) else ""
    base = re.sub(r"\.(?:exe|cmd|bat)$", "", os.path.basename(cmd.replace("\\", "/")).lower())
    agent_pats = {"claude": CLAUDE_PROMPTS, "codex": CODEX_PROMPTS, "gemini": GEMINI_PROMPTS, "agy": AGY_PROMPTS}
    if base in agent_pats:
        return Adapter("wrap", clean, "agent", ("wrap",), prompt_patterns=agent_pats[base], classify_mode="heuristic")
    return Adapter("wrap", clean, "tool", ("wrap",), prompt_patterns=(), classify_mode="strict")


# --------------------------------------------------------------------------------------------
# Manager
# --------------------------------------------------------------------------------------------
_MANAGERS = weakref.WeakSet()
_HOOKS = {"installed": False, "signals": []}
_HOOKS_LOCK = threading.Lock()


def _shutdown_all():
    for m in list(_MANAGERS):
        try:
            m.shutdown(timeout=1.0)
        except Exception:  # noqa: BLE001
            pass


def _signal_handler_for(prev):
    def handler(signum, frame):
        _shutdown_all()
        if callable(prev):
            return prev(signum, frame)
        if prev == signal.SIG_IGN:
            return None
        raise SystemExit(128 + int(signum))
    return handler


def install_exit_hooks():
    """Idempotent: atexit + SIGINT / SIGTERM / SIGBREAK handlers that shut every live SessionManager down, then
    chain to the handler that was there before. Signal handlers can only be set from the main thread; elsewhere
    only atexit is registered (and the Windows job objects still kill children if the process dies hard)."""
    with _HOOKS_LOCK:
        if not _HOOKS["installed"]:
            atexit.register(_shutdown_all)
            _HOOKS["installed"] = True
        if threading.current_thread() is not threading.main_thread() or _HOOKS["signals"]:
            return
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                prev = signal.getsignal(sig)
                signal.signal(sig, _signal_handler_for(prev))
                _HOOKS["signals"].append(name)
            except (ValueError, OSError, RuntimeError):
                continue


class SessionManager:
    def __init__(self, config=None, audit=None, safety_mod=None, flag=None, backend=None, kill_switch=None,
                 adapters=None, tokens=None, clock=time.monotonic):
        self.settings = config if isinstance(config, TerminalSettings) else TerminalSettings.from_config(config)
        self.audit = audit if audit is not None else safety.AuditLog()
        self.safety = safety_mod or safety
        self._flag = flag if flag is not None else terminals_enabled
        self.backend = backend or default_backend(self.settings.backend)
        self.kill_switch = kill_switch or self.safety.kill_switch
        self.tokens = tokens or self.safety.ConfirmTokens()
        self._clock = clock
        self.adapters = adapters if adapters is not None else builtin_adapters()
        self._add_generic()
        self._apply_patterns()
        self._lock = threading.Lock()
        self._sessions = {}
        self._counter = 0
        self._reserved = 0  # launches between the capacity check and the registry insert
        self._closed = False
        self._before_store = None  # test hook only: callable(sid) run between spawn and registry insert
        self._stoppers = []  # kill threads still running (kill switch / kill_all); shutdown() waits for them
        self._relay_history = {}  # (sid_a, sid_b) -> deque of monotonic timestamps
        self.kill_switch.add_listener(self._on_kill_switch)
        _MANAGERS.add(self)
        install_exit_hooks()

    # -- setup --
    def _add_generic(self):
        for g in self.settings.generic:
            if not isinstance(g, dict):
                continue
            gid, argv = g.get("id"), g.get("argv")
            if not (isinstance(gid, str) and SESSION_ID_RE.match(gid) and isinstance(argv, list) and argv
                    and all(isinstance(a, str) and a and "\x00" not in a for a in argv)):
                self.settings.problems.append("generic adapter ignored (needs id and argv list)")
                continue
            aid = "generic:" + gid
            env_allow = [k for k in (g.get("envAllow") or []) if isinstance(k, str) and ENV_KEY_RE.match(k)]
            mode = g.get("classifyMode", "strict")
            if mode not in safety.MODES:
                self.settings.problems.append("generic adapter %s: classifyMode must be strict or heuristic; using strict" % gid)
                mode = "strict"
            self.adapters[aid] = Adapter(aid, str(g.get("label") or gid)[:60], "tool", (argv[0],),
                                         env_allow=env_allow, fixed_argv=argv, classify_mode=mode)

    def _apply_patterns(self):
        for aid, pats in self.settings.prompt_patterns.items():
            ad = self.adapters.get(aid)
            if ad is None or not isinstance(pats, list):
                continue
            comp = []
            for p in pats:
                try:
                    comp.append(re.compile(str(p)[:300]))
                except re.error:
                    self.settings.problems.append("bad prompt pattern for %s" % aid)
            ad.prompt_patterns = comp

    def _flag_on(self):
        f = self._flag
        return bool(f() if callable(f) else f)

    def _guard(self):
        if self._closed:
            raise SessionError("shutdown", "Session manager is shut down.", 503)
        if self.kill_switch.is_tripped():
            raise SessionError("kill_switch", "Kill switch is on. Reset it to launch or send.", 423)
        if not self._flag_on():
            raise SessionError("disabled", "Managed terminals are off (PANEBOARD_TERMINALS).", 404)

    def _get(self, session_id):
        with self._lock:
            s = self._sessions.get(session_id) if isinstance(session_id, str) else None
        if s is None:
            raise SessionError("unknown_session", "No such session.", 404)
        return s

    def _audit(self, action, sid, text=None, level=None, **extra):
        try:
            self.audit.write(action, session_id=sid, text=text, level=level, **extra)
            return True
        except safety.AuditError:
            return False

    def _audit_many(self, items):
        wm = getattr(self.audit, "write_many", None)
        if callable(wm):
            try:
                wm(items)
                return True
            except safety.AuditError:
                return False
        ok = True
        for action, kw in items:
            kw = dict(kw)
            ok = self._audit(action, kw.pop("session_id", None), **kw) and ok
        return ok

    # -- catalog --
    def catalog(self):
        """Detected adapters plus app tiles. No execution: shutil.which only."""
        return {"adapters": [a.detect() for a in self.adapters.values()], "apps": app_tiles(),
                "pty": pty_available(), "backend": getattr(self.backend, "mode", "pipe"), "problem": self.problem()}

    def problem(self):
        """One line for the UI when containment or the PTY backend is degraded, else None."""
        msgs = []
        c = containment_problem()
        if c:
            msgs.append(c)
        mode = getattr(self.backend, "mode", "pipe")
        want = self.settings.backend
        if (want == "pty" and not pty_available()) or (want == "auto" and mode == "pipe" and not IS_WINDOWS
                                                       and not pty_available()):
            msgs.append("PTY backend unavailable; terminals run on pipes (no prompts or colours).")
        return " ".join(msgs) or None

    def status(self):
        return {"backend": getattr(self.backend, "mode", "pipe"), "problem": self.problem(),
                "sessions": len(self._sessions), "closed": self._closed}

    # -- launch --
    def launch(self, adapter_id, cwd, opts=None):
        opts = dict(opts or {})
        cols = _int(opts.pop("cols", 120), 20, 500, 120)
        rows = _int(opts.pop("rows", 32), 5, 200, 32)
        self._guard()
        if any(t["id"] == adapter_id for t in APP_TILES):
            raise SessionError("app_tile", "That is a phone/desktop app, not a terminal. Open it in its own app.", 400)
        if adapter_id == "shell":
            adapter_id = self._default_shell()
        ad = self.adapters.get(adapter_id) if isinstance(adapter_id, str) else None
        if ad is None:
            raise SessionError("unknown_adapter", "Adapter is not on the allowlist.", 400)
        real = resolve_cwd(cwd, self.settings.workspace_roots)
        with self._lock:  # reserve the slot under the lock; it is released on every failure below
            live = [s for s in self._sessions.values() if s.exit_code is None and s.error is None]
            if len(live) + self._reserved >= self.settings.max_sessions:
                raise SessionError("capacity", "Too many sessions (max %d)." % self.settings.max_sessions, 429)
            self._reserved += 1
            self._counter += 1
            slug = re.sub(r"[^a-z0-9]+", "-", ad.id.split(":")[-1].lower()).strip("-")[:24].strip("-") or "s"
            sid = "%s-%s-%d" % (slug, BOOT_NONCE, self._counter)
        stored = False
        cancelled = False
        try:
            s = self._spawn(ad, sid, real, opts, cols, rows)
            if self._before_store is not None:  # test hook: force an interleave between spawn and store
                self._before_store(sid)
            with self._lock:
                self._sessions[sid] = s
                self._reserved -= 1
                stored = True
                # Re-check AFTER the session is visible to kill_all(). A trip that lands before this check is
                # handled here; one that lands after it sets the latch first, so its listener's kill_all() (which
                # takes this lock) is guaranteed to see the stored session. Either way no live process survives.
                cancelled = self._closed or self.kill_switch.is_tripped() or not self._flag_on()
        finally:
            if not stored:
                with self._lock:
                    self._reserved -= 1
        if cancelled:
            self._audit("kill", sid, level="ok", reason="launch cancelled after spawn: kill switch, flag off or shutdown")
            self._stop(s, grace=0.5)
            code = None
            try:
                code = s.proc.poll()
                s.proc.close()
            except Exception:  # noqa: BLE001
                pass
            # The process did start, so it gets its one "exit" row before it can be seen as exited.
            self._record_exit(s, -1 if code is None else code, reason="launch cancelled after spawn")
            raise SessionError("kill_switch", "Launch cancelled: kill switch is on, terminals are off or the manager shut down.", 423)
        s.reader = threading.Thread(target=self._read_loop, args=(s,), name="paneboard-read-" + sid, daemon=True)
        s.reader.start()
        return self.info(sid)

    def _spawn(self, ad, sid, real, opts, cols, rows):
        argv = ad.argv(real, opts)
        pipe = getattr(self.backend, "mode", "pipe") == "pipe"
        env = build_env(ad.env_allow, self.settings.env_allow.get(ad.id, ()), pipe_mode=pipe)
        # Never the full binary path or generic argv (they hold the user name / home folder): see shown_command.
        shown = shown_command(ad.id, argv, ad.fixed_argv is not None)
        if not self._audit("launch", sid, text=shown, level="ok", adapter=ad.id,
                           cwd=os.path.basename(mask_path(real).rstrip("\\/")) or "~"):
            raise SessionError("audit_failed", "Audit log could not be written; launch refused.", 500)
        try:
            proc = self.backend.spawn(argv, real, env, cols, rows)
        except SessionError:
            raise
        except Exception as e:  # noqa: BLE001
            self._audit("exit", sid, level="error", reason="spawn failed (%s)" % type(e).__name__)
            raise SessionError("spawn_failed", "Could not start %s (%s)." % (ad.label, type(e).__name__), 500)
        if self._closed or self.kill_switch.is_tripped():  # shut down / tripped while spawning: do not leak it
            try:
                proc.kill()
                proc.wait(2.0)
                proc.close()
            except Exception:  # noqa: BLE001
                pass
            self._audit("exit", sid, level="error", reason="launch cancelled by kill switch or shutdown")
            raise SessionError("kill_switch", "Launch cancelled: kill switch is on or the manager shut down.", 423)
        s = _Session(sid, ad, real, proc, self.settings.buffer_bytes, cols, rows)
        s.exit_lock, s.exit_logged = threading.Lock(), False
        return s

    def _record_exit(self, s, code, reason=None):
        """Write the session's single "exit" row, THEN publish exit_code (what makes it observable as exited).
        Every path that ends a started process calls this; the per-session lock makes it exactly once, and a
        second caller waits until the first one has written the row."""
        lk = getattr(s, "exit_lock", None)
        if lk is None:  # sessions built outside _spawn (tests): same contract, no dedupe needed
            lk = s.exit_lock = threading.Lock()
        with lk:
            if not getattr(s, "exit_logged", False):
                extra = {"exit_code": code}
                if reason:
                    extra["reason"] = reason
                self._audit("exit", s.id, level="ok" if code == 0 else "error", **extra)
                s.exit_logged = True
            if s.exit_code is None:
                s.exit_code = code
        if hasattr(s, "allowlist"):
            s.allowlist.clear()

    def _default_shell(self):
        order = ("shell:pwsh", "shell:powershell", "shell:cmd") if IS_WINDOWS else ("shell:zsh", "shell:bash")
        for aid in order:
            ad = self.adapters.get(aid)
            if ad and ad.detect()["installed"]:
                return aid
        return order[-1]

    def _read_loop(self, s):
        try:
            while True:
                data = s.proc.read(4096)
                if not data:
                    break
                s.ingest(data)
                if s.replies:
                    self._send_replies(s)
        except Exception as e:  # noqa: BLE001
            s.error = "reader failed (%s)" % type(e).__name__
        s.ingest(b"", final=True)
        code = s.proc.wait(2.0)
        if code is None:
            code = s.proc.poll()
        code = code if code is not None else -1
        s.proc.close()
        # Ordering contract: the "exit" audit row is written BEFORE exit_code is set, because exit_code is what
        # makes the session observable as "exited" (info/list/read/forget-ready). No reader can see an exited
        # session whose exit row is not yet in the log. A failed audit write still lets the status flip.
        self._record_exit(s, code)

    def _send_replies(self, s):
        """Write the queued query answers (DSR / DA) to the process. Server-generated protocol bytes, not user
        input: no classifier, no audit row. PTY mode only (a pipe child would read them as the start of the next
        input line). Bounded: REPLY_RATE per second. Never after exit, stop or the kill switch: the check and the
        write are done under s.reply_lock, which _stop takes before it terminates the process."""
        with s.lock:
            out = list(s.replies)
            s.replies.clear()
        if not out:
            return
        if s.mode != "pty" or getattr(s.proc, "mode", "pipe") != "pty":
            return  # never queued in pipe mode; belt and braces
        with s.reply_lock:
            now = time.monotonic()
            while s.reply_times and now - s.reply_times[0] > 1.0:
                s.reply_times.popleft()
            for r in out:
                if self.kill_switch.is_tripped() or s.exit_code is not None or s.closed or s.stopping:
                    s.replies_dropped += 1
                    continue
                if len(s.reply_times) >= REPLY_RATE:
                    s.replies_dropped += 1
                    continue
                s.reply_times.append(now)
                try:
                    s.proc.write(r)
                    s.replies_sent += 1
                except Exception:  # noqa: BLE001
                    s.replies_dropped += 1

    # -- send --
    PROBE_RATE_FACTOR = 3  # requests that write nothing (needs_confirm, blocked) get a larger, separate budget

    def _check_rate(self, s, probe=False):
        """Real sends (ok / confirmed / keys) share send_rate per second. Requests that only get a verdict back
        (needs_confirm, blocked) use their own bucket of PROBE_RATE_FACTOR x send_rate, so they cannot use up the
        real-send budget but are still bounded (each costs a classify and maybe an audit row)."""
        now = self._clock()
        q = getattr(s, "probes", None) if probe else s.sends
        if q is None:
            q = s.probes = deque()
        cap = max(1, self.settings.send_rate) * (self.PROBE_RATE_FACTOR if probe else 1)
        while q and now - q[0] > 1.0:
            q.popleft()
        if len(q) >= cap:
            raise SessionError("rate_limited", "Too many sends per second.", 429)
        q.append(now)

    def _live(self, s):
        if s.exit_code is not None or s.error is not None or s.proc.poll() is not None:
            raise SessionError("not_running", "Session is not running.", 409)

    def send(self, session_id, text, confirm_token=None, enter=True, allow_session=False):
        """Classify and write text. Returns {ok:True, sent:True, level} or {ok:True, needs_confirm:True, token,...}
        or {ok:False, error:"blocked", ...}. Raises SessionError for every other refusal."""
        self._guard()
        s = self._get(session_id)
        if not isinstance(text, str) or len(text) > MAX_SEND_CHARS:
            raise SessionError("bad_input", "Input must be text up to 64 KB.", 400)
        if _CTRL_CHARS.search(text):
            raise SessionError("bad_input", "Control characters are not allowed in text; use send_key.", 400)
        if not isinstance(allow_session, bool):
            raise SessionError("bad_input", "allow_session must be true or false.", 400)
        self._live(s)
        with s.input_lock:
            return self._send_locked(s, text, confirm_token, enter, allow_session)

    @staticmethod
    def _after_send_pending(line, enter):
        """What stays typed but unsubmitted after writing line (enter=False keeps the part after the last newline)."""
        if enter:
            return ""
        return re.split(r"[\r\n]", line)[-1]

    def _send_locked(self, s, text, confirm_token, enter, allow_session):
        pending = s.input_pending
        line = pending + text  # what the program will see on its input line once this text is written
        if len(line) > MAX_SEND_CHARS:
            raise SessionError("bad_input", "Unsent typed input is too long; press Enter or Ctrl-C first.", 400)
        extra_p = {"pending_chars": len(pending)} if pending else {}
        bound = line + ("\n<enter>" if enter else "")
        verdict = self.safety.classify_input(line, s.adapter.id, mode=getattr(s.adapter, "classify_mode", "strict"))
        level = verdict["level"]
        allowlisted = (level == "confirm" and confirm_token is None and s.allowlist.contains(line))
        self._check_rate(s, probe=level == "block" or (level == "confirm" and confirm_token is None and not allowlisted))
        if level == "block":
            self._audit("blocked", s.id, text=line, level="block", rules=verdict["rules"], severity=verdict["severity"],
                        **extra_p)
            return {"ok": False, "error": "blocked", "level": "block", "severity": verdict["severity"],
                    "reasons": verdict["reasons"], "rules": verdict["rules"]}
        if level == "confirm":
            if allowlisted:
                if not self._audit("send", s.id, text=line, level="ok", allowlisted=True, rules=verdict["rules"],
                                   **extra_p):
                    raise SessionError("audit_failed", "Audit log could not be written; send refused.", 500)
            else:
                if confirm_token is None:
                    tok = self.tokens.issue(s.id, bound)
                    return {"ok": True, "needs_confirm": True, "token": tok, "level": "confirm",
                            "severity": verdict["severity"], "reasons": verdict["reasons"], "rules": verdict["rules"],
                            "expires_in": self.tokens.ttl}
                if not self.tokens.redeem(confirm_token, s.id, bound):
                    raise SessionError("bad_token", "Confirmation expired or does not match this input. Try again.", 409)
                extra = {"allow_session": True} if allow_session else {}
                extra.update(extra_p)
                if not self._audit("confirm", s.id, text=line, level="confirm", rules=verdict["rules"],
                                   severity=verdict["severity"], **extra):
                    raise SessionError("audit_failed", "Audit log could not be written; send refused.", 500)
                if allow_session:
                    s.allowlist.add(line)
        elif not self._audit("send", s.id, text=line, level="ok", **extra_p):
            raise SessionError("audit_failed", "Audit log could not be written; send refused.", 500)
        if self.kill_switch.is_tripped():  # tripped between the guard and the write
            raise SessionError("kill_switch", "Kill switch is on.", 423)
        payload = text + (("\r" if s.mode == "pty" else "\n") if enter else "")
        try:
            s.proc.write(payload)
        except (OSError, ValueError) as e:
            raise SessionError("write_failed", "Could not write to the session (%s)." % type(e).__name__, 409)
        s.input_pending = self._after_send_pending(line, enter)
        return {"ok": True, "sent": True, "level": level, "severity": verdict["severity"]}

    def approve(self, session_id, action, prompt_hash=None, confirm_token=None):
        """One-click card Approve (one-time only) or Deny for a waiting session, with stale-prompt guard."""
        self._guard()
        if action not in ("approve", "deny"):
            raise SessionError("bad_request", "action must be approve or deny.", 400)
        s = self._get(session_id)
        st, waiting_prompt, cur_hash = self._status_and_prompt(s)
        if st != "waiting" or s.proc.poll() is not None or (prompt_hash and prompt_hash != cur_hash):
            raise SessionError("stale_prompt", "Session is no longer waiting on that prompt.", 409)
        if action == "deny":
            self._check_rate(s)
            if not self._audit("deny", s.id, text=waiting_prompt, level="ok", prompt_hash=cur_hash, via="card"):
                raise SessionError("audit_failed", "Audit log could not be written; deny refused.", 500)
            if self.kill_switch.is_tripped():
                raise SessionError("kill_switch", "Kill switch is on.", 423)
            key = _deny_key_for_prompt(waiting_prompt, s.mode)
            try:
                s.proc.write(key)
            except (OSError, ValueError) as e:
                raise SessionError("write_failed", "Could not write to the session (%s)." % type(e).__name__, 409)
            return {"ok": True, "sent": True, "action": "deny"}
        verdict = self.safety.classify_input(waiting_prompt, mode="heuristic")
        risky = verdict["level"] != "ok"
        self._check_rate(s, probe=risky and not confirm_token)
        if risky:
            bound = "approve:%s:%s" % (cur_hash, waiting_prompt)
            sev = "high" if verdict["level"] == "block" else verdict["severity"]
            if not confirm_token:
                tok = self.tokens.issue(s.id, bound)
                return {"ok": True, "needs_confirm": True, "token": tok, "level": "confirm", "severity": sev,
                        "reasons": list(verdict["reasons"]), "preview": waiting_prompt, "expires_in": self.tokens.ttl}
            if not self.tokens.redeem(confirm_token, s.id, bound):
                raise SessionError("bad_token", "Confirmation expired or does not match this prompt. Try again.", 409)
        if not self._audit("approve", s.id, text=waiting_prompt, level="confirm" if risky else "ok",
                           prompt_hash=cur_hash, rules=verdict["rules"] or None, severity=verdict["severity"]):
            raise SessionError("audit_failed", "Audit log could not be written; approve refused.", 500)
        if self.kill_switch.is_tripped():
            raise SessionError("kill_switch", "Kill switch is on.", 423)
        key = _approve_key_for_prompt(waiting_prompt, s.mode)
        try:
            s.proc.write(key)
        except (OSError, ValueError) as e:
            raise SessionError("write_failed", "Could not write to the session (%s)." % type(e).__name__, 409)
        return {"ok": True, "sent": True, "action": "approve"}

    def broadcast(self, sids, text, include_agents=False, preview_only=False, confirm_token=None, repo_lookup=None):
        """Send one command to up to 8 idle sessions (agents off by default; busy panes skipped, never queued)."""
        self._guard()
        if not isinstance(sids, list) or not (1 <= len(sids) <= BROADCAST_MAX_SIDS):
            raise SessionError("bad_request", "sids must be a list of 1 to %d session ids." % BROADCAST_MAX_SIDS, 400)
        if not isinstance(text, str) or len(text) > MAX_SEND_CHARS:
            raise SessionError("bad_input", "Input must be text up to 64 KB.", 400)
        if _CTRL_CHARS.search(text):
            raise SessionError("bad_input", "Control characters are not allowed in text.", 400)
        if not isinstance(include_agents, bool) or not isinstance(preview_only, bool):
            raise SessionError("bad_request", "include_agents and preview_only must be booleans.", 400)
        dedup = []
        seen = set()
        for sid in sids:
            if not isinstance(sid, str) or not SESSION_ID_RE.fullmatch(sid):
                raise SessionError("bad_session", "Bad session id.", 400)
            if sid not in seen:
                seen.add(sid)
                dedup.append(sid)
        targets = []
        for sid in dedup:
            with self._lock:
                s = self._sessions.get(sid)
            if s is None:
                targets.append({"sid": sid, "adapter": None, "repo": None, "status": "missing", "risk": None})
                continue
            st = self._status(s)
            repo = repo_lookup(s.cwd) if callable(repo_lookup) and s.cwd else None
            if st in ("exited", "error") or s.proc.poll() is not None:
                targets.append({"sid": sid, "adapter": s.adapter.id, "repo": repo, "status": "exited", "risk": None})
            elif s.adapter.kind == "agent" and not include_agents:
                targets.append({"sid": sid, "adapter": s.adapter.id, "repo": repo, "status": "skipped_agent", "risk": None})
            elif st != "idle" or s.input_pending:  # unsent typed input: the line would be pending + text
                targets.append({"sid": sid, "adapter": s.adapter.id, "repo": repo, "status": "skipped_busy", "risk": None})
            else:
                v = self.safety.classify_input(text, s.adapter.id, mode=getattr(s.adapter, "classify_mode", "strict"))
                targets.append({"sid": sid, "adapter": s.adapter.id, "repo": repo, "status": "ready",
                                "risk": v["level"], "_verdict": v, "_session": s})
        ready = [t for t in targets if t["status"] == "ready"]
        warnings = []
        has_win = any(t["adapter"] in _WIN_SHELL_ADAPTERS for t in ready)
        has_posix = any(t["adapter"] in _POSIX_SHELL_ADAPTERS for t in ready)
        low = text.lower()
        if has_win and has_posix and any(tok in low for tok in ("&&", "$env:", "|", ";")):
            warnings.append("Mixed Windows (PowerShell/cmd) and POSIX (bash/zsh) shells with shell-specific syntax.")
        worst_level, worst_sev, reasons, rules = "ok", "none", [], []
        for t in ready:
            v = t["_verdict"]
            if (self.safety.LEVELS.index(v["level"]), self.safety.SEVERITIES.index(v["severity"])) > (
                    self.safety.LEVELS.index(worst_level), self.safety.SEVERITIES.index(worst_sev)):
                worst_level, worst_sev = v["level"], v["severity"]
            for r in v["reasons"]:
                if r not in reasons:
                    reasons.append(r)
            for rl in v["rules"]:
                if rl not in rules:
                    rules.append(rl)
        pub_targets = [{k: t[k] for k in ("sid", "adapter", "repo", "status", "risk")} for t in targets]
        if worst_level == "block":
            if not preview_only:
                self._audit("blocked", ready[0]["_session"].id if ready else "*", text=text, level="block",
                            rules=rules, severity=worst_sev, via="broadcast")
            return {"ok": False, "error": "blocked", "level": "block", "severity": worst_sev,
                    "reasons": reasons, "rules": rules, "targets": pub_targets, "warnings": warnings}
        if preview_only:
            out = {"ok": True, "preview": True, "targets": pub_targets, "warnings": warnings,
                   "needs_confirm": worst_level == "confirm", "severity": worst_sev,
                   "reasons": reasons, "ready_count": len(ready)}
            if worst_level == "confirm":
                bound = json.dumps({"sids": sorted(t["sid"] for t in ready), "text": text,
                                    "include_agents": include_agents}, sort_keys=True)
                out["token"] = self.tokens.issue("broadcast", bound)
                out["expires_in"] = self.tokens.ttl
            return out
        if worst_level == "confirm":
            bound = json.dumps({"sids": sorted(t["sid"] for t in ready), "text": text,
                                "include_agents": include_agents}, sort_keys=True)
            if not confirm_token:
                tok = self.tokens.issue("broadcast", bound)
                return {"ok": True, "needs_confirm": True, "token": tok, "level": "confirm", "severity": worst_sev,
                        "reasons": reasons, "preview": self.safety.preview(text), "expires_in": self.tokens.ttl,
                        "targets": pub_targets, "warnings": warnings, "ready_count": len(ready)}
            if not self.tokens.redeem(confirm_token, "broadcast", bound):
                raise SessionError("bad_token", "Confirmation expired or does not match this broadcast. Try again.", 409)
        for t in ready:
            self._check_rate(t["_session"])
        broadcast_id = "bc_" + secrets.token_hex(5)
        if ready:
            audit_items = [("broadcast", {
                "session_id": t["_session"].id,
                "text": text,
                "level": t["_verdict"]["level"],
                "broadcast_id": broadcast_id,
                "rules": t["_verdict"]["rules"] or None,
                "severity": t["_verdict"]["severity"],
                "confirmed": bool(confirm_token),
            }) for t in ready]
            if not self._audit_many(audit_items):
                raise SessionError("audit_failed", "Audit log could not be written; broadcast refused.", 500)
        if self.kill_switch.is_tripped():
            raise SessionError("kill_switch", "Kill switch is on.", 423)
        results = []
        for t in targets:
            if t["status"] != "ready":
                results.append({"sid": t["sid"], "status": t["status"]})
                continue
            s = t["_session"]
            if self.kill_switch.is_tripped() or s.proc.poll() is not None:
                results.append({"sid": t["sid"], "status": "failed"})
                continue
            payload = text + ("\r" if s.mode == "pty" else "\n")
            try:
                s.proc.write(payload)
                s.input_pending = ""
                results.append({"sid": t["sid"], "status": "sent"})
            except (OSError, ValueError):
                results.append({"sid": t["sid"], "status": "failed"})
        return {"ok": True, "broadcast_id": broadcast_id, "results": results, "warnings": warnings}

    def _relay_commit_draft(self, cwd):
        try:
            p = subprocess.run(["git", "--no-optional-locks", "-C", cwd, "log", "-1", "--format=%h%x1f%s"],
                               capture_output=True, text=True, timeout=5, encoding="utf-8", errors="replace",
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            raise SessionError("git_error", "Could not read latest commit for this repository.", 400)
        out = (p.stdout or "").strip()
        if p.returncode != 0 or "\x1f" not in out:
            raise SessionError("git_error", "Could not read latest commit for this repository.", 400)
        sha, subj = out.split("\x1f", 1)
        sha = re.sub(r"[^0-9a-fA-F]", "", sha)[:16] or "HEAD"
        subj = self.safety.redact(re.sub(r"[\x00-\x1f\x7f]", " ", subj).strip())[:160]
        return "Review commit %s (%s) using git show %s and run tests. Report concrete bugs or pass/fail." % (sha, subj, sha)

    def _relay_findings_draft(self, src):
        src.flush()
        with src.lock:
            if src.screen is not None:
                view = src.screen_view()
                raw = "\n".join(ln for ln in (view["lines"] if view else []) if ln.strip())
            else:
                raw = src.tail
        clean = self.safety.redact(re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", raw)).strip()
        if len(clean) > RELAY_FINDINGS_MAX:
            clean = clean[-RELAY_FINDINGS_MAX:]
        return "Feedback from %s:\n%s" % (src.adapter.id, clean or "(no output yet)")

    def relay(self, from_sid, to_sid, mode="commit", preview_only=True, text=None, confirm_token=None, repo_lookup=None):
        """Opt-in Pane Relay: draft or send a commit review / findings handoff between two live panes in the same repo."""
        self._guard()
        if not (isinstance(from_sid, str) and SESSION_ID_RE.fullmatch(from_sid)
                and isinstance(to_sid, str) and SESSION_ID_RE.fullmatch(to_sid)):
            raise SessionError("bad_session", "Bad session id.", 400)
        if from_sid == to_sid:
            raise SessionError("bad_request", "Source and target sessions must be different.", 400)
        if mode not in ("commit", "findings"):
            raise SessionError("bad_request", "mode must be commit or findings.", 400)
        if not isinstance(preview_only, bool):
            raise SessionError("bad_request", "preview_only must be a boolean.", 400)
        if text is not None:
            if not isinstance(text, str) or len(text) > MAX_SEND_CHARS:
                raise SessionError("bad_input", "text must be a string of at most 64 KB.", 400)
            if _CTRL_CHARS.search(text):
                raise SessionError("bad_input", "Control characters are not allowed in text.", 400)
        src = self._get(from_sid)
        dst = self._get(to_sid)
        src_st = self._status(src)
        dst_st = self._status(dst)
        if src_st not in ("running", "idle", "waiting") or src.proc.poll() is not None:
            raise SessionError("not_running", "Source session is not live.", 400)
        if dst_st not in ("running", "idle", "waiting") or dst.proc.poll() is not None:
            raise SessionError("not_running", "Target session is not live.", 400)
        src_repo = repo_lookup(src.cwd) if callable(repo_lookup) and src.cwd else (_norm(src.cwd) if src.cwd else None)
        dst_repo = repo_lookup(dst.cwd) if callable(repo_lookup) and dst.cwd else (_norm(dst.cwd) if dst.cwd else None)
        if not src_repo or not dst_repo or src_repo != dst_repo:
            raise SessionError("different_repo", "Both sessions must share the same repository.", 400)
        if isinstance(text, str) and text.strip():
            payload_text = text
        else:
            payload_text = self._relay_commit_draft(src.cwd) if mode == "commit" else self._relay_findings_draft(src)
        verdict = self.safety.classify_input(payload_text, dst.adapter.id, mode=getattr(dst.adapter, "classify_mode", "strict"))
        if preview_only:
            return {"ok": True, "preview": True, "draft": payload_text, "to_status": dst_st,
                    "target_idle": dst_st == "idle", "needs_confirm": verdict["level"] != "ok",
                    "level": verdict["level"], "severity": verdict["severity"], "reasons": list(verdict["reasons"])}
        if dst_st != "idle":
            raise SessionError("target_busy", "Target pane must be idle before relaying.", 409)
        if dst.input_pending:
            raise SessionError("target_busy", "Target pane has typed input that was not sent; press Enter or Ctrl-C there first.", 409)
        now = self._clock()
        pair = (min(src.id, dst.id), max(src.id, dst.id))
        with self._lock:
            hist = self._relay_history.setdefault(pair, deque())
            while hist and now - hist[0] > RELAY_WINDOW_SECS:
                hist.popleft()
            if len(hist) >= RELAY_CAP:
                raise SessionError("relay_cap", "Relay round cap reached (max %d per pane pair in 10 minutes)." % RELAY_CAP, 429)
        level = verdict["level"]
        self._check_rate(dst, probe=level == "block" or (level == "confirm" and not confirm_token))
        if level == "block":
            self._audit("blocked", dst.id, text=payload_text, level="block", rules=verdict["rules"],
                        severity=verdict["severity"], from_session=src.id, via="relay")
            return {"ok": False, "error": "blocked", "level": "block", "severity": verdict["severity"],
                    "reasons": verdict["reasons"], "rules": verdict["rules"]}
        if level == "confirm":
            bound = "relay:%s:%s:%s" % (src.id, dst.id, payload_text)
            if not confirm_token:
                tok = self.tokens.issue(dst.id, bound)
                return {"ok": True, "needs_confirm": True, "token": tok, "level": "confirm",
                        "severity": verdict["severity"], "reasons": list(verdict["reasons"]),
                        "preview": self.safety.preview(payload_text), "expires_in": self.tokens.ttl}
            if not self.tokens.redeem(confirm_token, dst.id, bound):
                raise SessionError("bad_token", "Confirmation expired or does not match this relay. Try again.", 409)
        if not self._audit("relay", dst.id, text=payload_text, level=level, from_session=src.id, mode=mode,
                           rules=verdict["rules"] or None, severity=verdict["severity"]):
            raise SessionError("audit_failed", "Audit log could not be written; relay refused.", 500)
        if self.kill_switch.is_tripped():
            raise SessionError("kill_switch", "Kill switch is on.", 423)
        with self._lock:
            hist = self._relay_history.setdefault(pair, deque())
            while hist and now - hist[0] > RELAY_WINDOW_SECS:
                hist.popleft()
            if len(hist) >= RELAY_CAP:
                raise SessionError("relay_cap", "Relay round cap reached (max %d per pane pair in 10 minutes)." % RELAY_CAP, 429)
            hist.append(now)
        wire = payload_text + ("\r" if dst.mode == "pty" else "\n")
        try:
            dst.proc.write(wire)
        except (OSError, ValueError) as e:
            raise SessionError("write_failed", "Could not write to target session (%s)." % type(e).__name__, 409)
        dst.input_pending = ""
        return {"ok": True, "sent": True, "from_sid": src.id, "to_sid": dst.id, "mode": mode}

    # -- wrapped sessions (`paneboard wrap` loopback bridge) --
    def attach(self, label="wrap", cwd=None, cols=80, rows=24, command=None):
        """Register a wrapped CLI session backed by _WrappedProc. command: wrapped program basename (sets the
        classify mode; missing means strict)."""
        self._guard()
        cols = _int(cols, 20, 500, 80)
        rows = _int(rows, 5, 200, 24)
        real = resolve_cwd(cwd, self.settings.workspace_roots) if cwd else ""
        ad = _wrap_adapter_for_label(label, command)
        with self._lock:
            live = [s for s in self._sessions.values() if s.exit_code is None and s.error is None]
            if len(live) + self._reserved >= self.settings.max_sessions:
                raise SessionError("capacity", "Too many sessions (max %d)." % self.settings.max_sessions, 429)
            self._reserved += 1
            self._counter += 1
            sid = "wrap-%s-%d" % (BOOT_NONCE, self._counter)
        stored = False
        try:
            cwd_tag = (os.path.basename(mask_path(real).rstrip("\\/")) or "~") if real else ""
            if not self._audit("attach", sid, text="wrap " + ad.label, level="ok", adapter="wrap", cwd=cwd_tag):
                raise SessionError("audit_failed", "Audit log could not be written; attach refused.", 500)
            proc = _WrappedProc()
            s = _Session(sid, ad, real, proc, self.settings.buffer_bytes, cols, rows)
            s.exit_lock, s.exit_logged = threading.Lock(), False
            with self._lock:
                self._sessions[sid] = s
                self._reserved -= 1
                stored = True
                cancelled = self._closed or self.kill_switch.is_tripped() or not self._flag_on()
        finally:
            if not stored:
                with self._lock:
                    self._reserved -= 1
        if cancelled:
            self._stop(s, grace=0.05)
            raise SessionError("kill_switch", "Attach cancelled: kill switch is on, terminals are off or shut down.", 423)
        return self.info(sid)

    def _get_wrapped(self, session_id):
        if self._closed:
            raise SessionError("shutdown", "Session manager is shut down.", 503)
        if not self._flag_on():
            raise SessionError("disabled", "Managed terminals are off (PANEBOARD_TERMINALS).", 404)
        s = self._get(session_id)
        if not getattr(s.proc, "is_wrapped", False):
            raise SessionError("not_wrapped", "Session is not a wrapped bridge session.", 400)
        return s

    def push(self, session_id, data, encoding="utf-8"):
        """Feed child output from `paneboard wrap` through the standard redaction + vt_screen pipeline."""
        s = self._get_wrapped(session_id)
        if s.exit_code is not None or s.proc.poll() is not None:
            raise SessionError("not_running", "Session is not running.", 409)
        if not isinstance(data, str):
            raise SessionError("bad_input", "data must be a string.", 400)
        if encoding == "base64":
            if len(data) > (PUSH_MAX_BYTES * 4 // 3) + 16:
                raise SessionError("bad_input", "Push payload exceeds 16 KB limit.", 400)
            try:
                raw = base64.b64decode(data.encode("ascii"), validate=True)
            except (ValueError, UnicodeEncodeError):
                raise SessionError("bad_input", "Invalid base64 data.", 400)
        elif encoding == "utf-8":
            raw = data.encode("utf-8", "replace")
        else:
            raise SessionError("bad_input", "encoding must be utf-8 or base64.", 400)
        if len(raw) > PUSH_MAX_BYTES:
            raise SessionError("bad_input", "Push payload exceeds 16 KB limit.", 400)
        now = self._clock()
        with s.lock:
            while s.pushes and now - s.pushes[0] > 1.0:
                s.pushes.popleft()
            if len(s.pushes) >= PUSH_RATE:
                raise SessionError("rate_limited", "Too many output pushes per second.", 429)
            s.pushes.append(now)
        if raw:
            s.ingest(raw)
        return {"ok": True, "next_seq": s.seq}

    def poll_in(self, session_id):
        """Drain queued approved writes, pending resize, and kill signal for `paneboard wrap`."""
        s = self._get_wrapped(session_id)
        res = s.proc.drain_in()
        if self.kill_switch.is_tripped():
            res["kill"] = True
            res["writes"] = []
        return res

    def detach(self, session_id, exit_code=None):
        """Mark a wrapped session exited when `paneboard wrap` finishes."""
        s = self._get_wrapped(session_id)
        if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)):
            raise SessionError("bad_input", "exit_code must be an integer or null.", 400)
        code = 0 if exit_code is None else int(exit_code)
        s.proc.mark_exited(code)
        s.ingest(b"", final=True)
        self.tokens.drop_session(s.id)
        s.allowlist.clear()
        self._audit("detach", s.id, level="ok" if code == 0 else "error", exit_code=code)
        self._record_exit(s, code, reason="detached")
        return {"ok": True, "detached": True, "exit_code": s.exit_code}

    def deny(self, session_id, token):
        """User pressed Cancel on a confirm dialog: drop the token and record it. Honours the flag and the kill
        switch like send() (tripping the switch already dropped every token of every session)."""
        self._guard()
        s = self._get(session_id)
        # The token is dropped FIRST: a cancel always invalidates it, even when the audit row cannot be written
        # (the call then fails, but the cancelled input can no longer be confirmed).
        if isinstance(token, str):
            self.tokens.discard(token)
        if not self._audit("deny", s.id, level="confirm"):
            raise SessionError("audit_failed", "Audit log could not be written; cancel not recorded.", 500)
        return {"ok": True}

    def send_key(self, session_id, key):
        self._guard()
        s = self._get(session_id)
        if key not in KEYS:
            raise SessionError("bad_key", "Key is not on the allowlist.", 400)
        self._live(s)
        self._check_rate(s)
        with s.input_lock:
            # enter submits the typed line, ctrl-c discards it, backspace removes one character. Other keys
            # (arrows, tab, esc) leave the model as is: it stays a superset of what was typed, never less.
            if key in ("enter", "ctrl-c"):
                s.input_pending = ""
            elif key == "backspace":
                s.input_pending = s.input_pending[:-1]
        if key == "ctrl-c" and s.mode == "pipe":
            # Pipes do not turn \x03 into SIGINT: signal the process group instead. Not a kill: if the signal
            # cannot be delivered the caller is told (delivered=False) and can offer Kill; nothing is terminated.
            try:
                r = s.proc.interrupt()
            except Exception:  # noqa: BLE001
                r = False
            delivered = r is not False
            reason = None if delivered else "interrupt_unavailable"
            if not self._audit("key", s.id, text="<key:%s>" % key, level="ok" if delivered else "error",
                               key=key, delivered=delivered, reason=reason):
                raise SessionError("audit_failed", "Audit log could not be written after the key press.", 500)
            return {"ok": True, "sent": delivered, "delivered": delivered, "reason": reason}
        # The row is written AFTER the attempt so it records the truthful result (fail closed if it cannot be written).
        try:
            s.proc.write(KEYS[key])
        except (OSError, ValueError) as e:
            self._audit("key", s.id, text="<key:%s>" % key, level="error", key=key, delivered=False,
                        reason="write_failed")
            raise SessionError("write_failed", "Could not write to the session (%s)." % type(e).__name__, 409)
        if not self._audit("key", s.id, text="<key:%s>" % key, level="ok", key=key, delivered=True, reason=None):
            raise SessionError("audit_failed", "Audit log could not be written after the key press.", 500)
        return {"ok": True, "sent": True, "delivered": True, "reason": None}

    # -- control --
    # Policy: kill(), read(), resize(), info(), list() and forget() deliberately keep working while the kill
    # switch is on or the flag is off. Stopping a process and looking at its output must never be blocked by
    # the safety switch; resize only changes the window size. launch / send / send_key / deny are refused.
    def kill(self, session_id, reason="user"):
        s = self._get(session_id)
        self._audit("kill", s.id, level="ok", reason=reason)
        self._stop(s)
        return self.info(s.id)

    def _stop(self, s, grace=None, join=True):
        grace = self.settings.kill_grace if grace is None else grace
        s.stopping = True  # no query reply is written after this point (see _send_replies)
        lk = getattr(s, "reply_lock", None)
        if lk is not None and lk.acquire(timeout=1.0):  # wait out a reply write already in progress
            lk.release()
        if getattr(s.proc, "is_wrapped", False):
            try:
                s.proc.terminate()
            except Exception:  # noqa: BLE001
                pass
            self.tokens.drop_session(s.id)
            if hasattr(s, "allowlist"):
                s.allowlist.clear()
            if s.exit_code is None:
                code = s.proc.poll()
                self._record_exit(s, -15 if code is None else code, reason="killed")
            return
        if s.proc.poll() is None:
            try:
                s.proc.terminate()
            except Exception:  # noqa: BLE001
                pass
            if s.proc.wait(grace) is None:
                try:
                    s.proc.kill()
                except Exception:  # noqa: BLE001
                    pass
                s.proc.wait(2.0)
        self.tokens.drop_session(s.id)
        if hasattr(s, "allowlist"):
            s.allowlist.clear()
        if join and s.reader is not None and s.reader is not threading.current_thread():
            s.reader.join(3.0)

    KILL_POOL = 16  # parallel stoppers for kill_all()

    def kill_all(self, reason="kill switch", deadline=None):
        """Stop every live process in parallel (bounded pool) within a total deadline. Each process is sent
        terminate() FIRST and its "kill" row written right after (the "killsw" row already records the trip), so
        a slow audit disk cannot delay the kill. Returns the number of live sessions it acted on."""
        with self._lock:
            sess = list(self._sessions.values())
        live = [s for s in sess if s.proc.poll() is None]
        if not live:
            return 0
        end = time.monotonic() + (self.settings.kill_grace + 6.0 if deadline is None else float(deadline))
        # Returns once every process is dead and its "kill" row is written. The reader threads then write the
        # "exit" rows on their own (shutdown() and forget() wait for those); waiting for them here made a
        # 32-session kill switch take as long as 64 serial audit writes.
        self._stop_many(live, reason, end, join=False)
        return len(live)

    def _stop_many(self, live, reason, end, join=True):
        """Bounded pool: each worker terminates a session (TerminateJobObject / killpg / taskkill), writes its
        "kill" row, then waits for it. Terminating inside the pool (not in one serial loop up front) matters on
        Windows, where the taskkill fallback is a process start per session. Joins until `end`; threads still
        running after that stay in self._stoppers so shutdown() can wait for their audit rows."""
        todo, qlock = list(live), threading.Lock()

        def worker():
            while True:
                with qlock:
                    if not todo:
                        return
                    s = todo.pop(0)
                try:
                    s.proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
                self._stop(s, grace=max(0.05, min(self.settings.kill_grace, end - time.monotonic())), join=join)

        threads = [threading.Thread(target=worker, daemon=True, name="paneboard-kill-%d" % i)
                   for i in range(min(self.KILL_POOL, len(live)))]
        with self._lock:
            self._stoppers = [t for t in self._stoppers if t.is_alive()] + threads
        for t in threads:
            t.start()
        # One batched audit write for every "kill" row (about the cost of one row), written while the pool is
        # terminating. Falls back to one row per session when the audit object has no write_many().
        self._audit_many([("kill", {"session_id": s.id, "level": "ok", "reason": reason}) for s in live])
        for t in threads:
            t.join(max(0.0, end - time.monotonic()))

    def _on_kill_switch(self, reason):
        self._audit("killsw", "*", level="ok", reason=reason)
        self.kill_all("kill switch: %s" % reason)

    def resize(self, session_id, cols, rows):
        s = self._get(session_id)
        s.cols, s.rows = _int(cols, 20, 500, s.cols), _int(rows, 5, 200, s.rows)
        with s.lock:
            if s.screen is not None:
                try:
                    s.screen.resize(s.rows, s.cols)  # clamped to vt_screen.MAX_COLS (400) inside
                except Exception:  # noqa: BLE001
                    s.screen = None
        applied = False
        try:
            applied = bool(s.proc.resize(s.cols, s.rows))
        except Exception:  # noqa: BLE001
            applied = False
        return {"ok": True, "cols": s.cols, "rows": s.rows, "applied": applied}

    def read(self, session_id, since_seq=0, max_chunks=500):
        """Chunks with seq > since_seq, oldest first. truncated=True when the ring dropped some of them."""
        s = self._get(session_id)
        s.flush()
        since = _int(since_seq, 0, 1 << 62, 0)
        with s.lock:
            out = [{"seq": q, "data": t} for q, t, _ in s.chunks if q > since][: max(1, int(max_chunks))]
            truncated = since < s.dropped_through
            next_seq = out[-1]["seq"] if out else min(since, s.seq)
            screen, snap = s.screen_snapshot()
        if snap is not None:
            screen = s.finish_screen_view(snap)
        return {"session": s.id, "chunks": out, "next_seq": next_seq, "truncated": truncated, "status": self._status(s),
                "screen": screen}

    def _status_and_prompt(self, s):
        if s.error is not None:
            return "error", "", ""
        if s.exit_code is not None:
            return "exited", "", ""
        quiet = time.monotonic() - s.last_output >= min(0.5, self.settings.idle_after)
        if quiet and s.adapter.prompt_patterns:
            s.flush()
            with s.lock:
                if s.screen is not None:  # what is on screen now, not what scrolled past in the stream
                    hit, snippet, phash = s.screen_waiting_info(s.adapter.prompt_patterns)
                else:
                    tail = (s.tail + _tail_text(s.pending))[-2048:]
                    hit = any(p.search(tail) for p in s.adapter.prompt_patterns)
                    if hit:
                        snippet = _extract_prompt_snippet(tail.splitlines(), s.adapter.prompt_patterns)
                        phash = _prompt_hash(snippet)
                    else:
                        snippet, phash = "", ""
            if hit:
                return "waiting", snippet, phash
        if time.monotonic() - s.last_output < self.settings.idle_after:
            return "running", "", ""
        return "idle", "", ""

    def _status(self, s):
        return self._status_and_prompt(s)[0]

    def info(self, session_id):
        return self._info(self._get(session_id))

    def _info(self, s):
        st, wp, ph = self._status_and_prompt(s)
        return {"id": s.id, "adapter": s.adapter.id, "label": s.adapter.label, "kind": s.adapter.kind,
                # "cwd" stays the REAL path: serve.py's _term_view maps it to a repo id and never returns it to the
                # browser. "cwd_shown" is the masked form for anything that displays or logs it.
                "cwd": s.cwd, "cwd_shown": mask_path(s.cwd), "mode": s.mode, "pid": s.proc.pid, "status": st,
                "waiting_prompt": wp, "prompt_hash": ph, "started": s.started,
                "exit_code": s.exit_code, "cols": s.cols, "rows": s.rows, "next_seq": s.seq, "error": s.error}

    def list(self):
        with self._lock:  # snapshot the objects, not the ids: a concurrent forget() cannot break the listing
            sess = list(self._sessions.values())
        return [self._info(s) for s in sess]

    def forget(self, session_id):
        """Drop an exited session from the registry."""
        s = self._get(session_id)
        if s.exit_code is None:
            if s.proc.poll() is None:
                raise SessionError("not_exited", "Kill the session first.", 409)
            # The process ended but its "exit" row may not be written yet: wait for the reader to finish it.
            if s.reader is not None and s.reader is not threading.current_thread():
                s.reader.join(5.0)
            if s.exit_code is None:
                raise SessionError("not_exited", "Session is still finishing; try again.", 409)
        with self._lock:
            self._sessions.pop(s.id, None)
        return {"ok": True}

    def shutdown(self, timeout=None):
        """Kill every process (in parallel, bounded pool) and join every reader thread. Safe to call twice.
        Does not return while "kill" rows (its own or a kill switch's still in flight) are being written,
        up to an overall deadline of grace + 6 s."""
        self._closed = True
        self.kill_switch.remove_listener(self._on_kill_switch)
        grace = self.settings.kill_grace if timeout is None else float(timeout)
        end = time.monotonic() + grace + 6.0
        with self._lock:
            sess = list(self._sessions.values())
        live = [s for s in sess if s.proc.poll() is None]
        if live:
            self._stop_many(live, "shutdown", time.monotonic() + grace + 6.0)
        for s in sess:
            if s not in live:
                self._stop(s, grace=0.05)  # exited: drop tokens, join the reader
        with self._lock:
            pending = [t for t in self._stoppers if t.is_alive() and t is not threading.current_thread()]
        for t in pending:
            t.join(max(0.0, end - time.monotonic()))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.shutdown()
        return False


def _int(v, lo, hi, default):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))
