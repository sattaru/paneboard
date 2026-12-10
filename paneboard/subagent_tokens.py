"""Subagent token scanner for Paneboard. Stdlib only, read-only.

Claude Code writes subagent runs to <projects>/<project>/<session-uuid>/subagents/agent-*.jsonl. This module reads those
files for TOKENS ONLY: per assistant message it keeps the message id (for de-duplication), the model name, the four
usage numbers and the local hour bucket. Message text, prompts, tool inputs and tool outputs are never kept; lines that
cannot be an assistant message with usage are skipped after a cheap byte test, without being parsed.
"""
import json
import os
import re
import time
from datetime import datetime

UUID_STRICT = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
HUGE_LINE = 2 * 1024 * 1024
MAX_FILE_BYTES = 64 * 1024 * 1024
YIELD_EVERY = 500            # lines between time.sleep(0) so the server threads get the GIL
KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")

RX_TYPE = re.compile(rb'"type"\s*:\s*"(user|assistant)"')
RX_TS = re.compile(rb'"timestamp"\s*:\s*"([^"]+)"')
RX_MODEL = re.compile(rb'"model"\s*:\s*"([^"]+)"')
RX_ID = re.compile(rb'"id"\s*:\s*"(msg_[^"]{1,100})"')
RX_TOK = [re.compile(rb'"%s"\s*:\s*(\d+)' % k.encode()) for k in KEYS]


def _ts(s):
    try:
        if isinstance(s, bytes):
            s = s.decode("ascii", "replace")
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, AttributeError):
        return None


def _is_inside(path, root_real):
    try:
        rp = os.path.realpath(path)
        return os.path.commonpath([rp, root_real]) == root_real
    except (ValueError, OSError):
        return False


def discover(root, max_age_days):
    """[(path, projectDir, sessionId, size, mtime_ns)] of agent-*.jsonl files modified inside the window, newest first.
    Only <root>/<dir>/<uuid>/subagents/agent-*.jsonl; symlinks and anything resolving outside root are ignored."""
    out = []
    cutoff = time.time() - max_age_days * 86400
    try:
        root_real = os.path.realpath(root)
        pds = list(os.scandir(root))
    except OSError:
        return out
    for pe in pds:
        try:
            if pe.is_symlink() or not pe.is_dir(follow_symlinks=False):
                continue
            ses = list(os.scandir(pe.path))
        except OSError:
            continue
        for se in ses:
            try:
                if not UUID_STRICT.match(se.name) or se.is_symlink() or not se.is_dir(follow_symlinks=False):
                    continue
                sub = os.path.join(se.path, "subagents")
                if os.path.islink(sub) or not os.path.isdir(sub) or not _is_inside(sub, root_real):
                    continue
                fes = list(os.scandir(sub))
            except OSError:
                continue
            for fe in fes:
                n = fe.name
                try:
                    if not (n.startswith("agent-") and n.endswith(".jsonl")) or fe.is_symlink() or not fe.is_file(follow_symlinks=False):
                        continue
                    st = fe.stat()
                except OSError:
                    continue
                if st.st_size and st.st_mtime >= cutoff and _is_inside(fe.path, root_real):
                    out.append((fe.path, pe.name, se.name, st.st_size, st.st_mtime_ns))
    out.sort(key=lambda x: -x[4])
    return out


def parse_file(path):
    """Stream one agent file. Returns {"msgs": {idhash: (dayKey, hourKey, model, in, out, cacheRead, cacheCreation)},
    "anon": [same tuples for lines without a message id], "lines": n}. Tokens, model and time only."""
    msgs, anon = {}, []
    n = 0

    def add(mid, ts, model, vals):
        if not model or model.startswith("<") or not any(vals):
            return
        d = datetime.fromtimestamp(ts)
        row = (d.strftime("%Y-%m-%d"), d.strftime("%Y-%m-%dT%H"), model, vals[0], vals[1], vals[2], vals[3])
        if mid:
            msgs.setdefault(hash(mid), row)          # first copy of a message id wins
        else:
            anon.append(row)

    with open(path, "rb") as f:
        for raw in f:
            n += 1
            if n % YIELD_EVERY == 0:
                time.sleep(0)
            if len(raw) > HUGE_LINE:
                mt = RX_TYPE.search(raw[:4096]) or RX_TYPE.search(raw)
                tss = RX_TS.findall(raw)
                ts = _ts(tss[-1]) if tss else None
                if not mt or mt.group(1) != b"assistant" or ts is None:
                    continue
                mm = RX_MODEL.search(raw)
                vals = []
                for rx in RX_TOK:
                    m = rx.search(raw)
                    vals.append(int(m.group(1)) if m else 0)
                mi = RX_ID.search(raw[:8192])
                if mm:
                    add(mi.group(1).decode("utf-8", "replace") if mi else None, ts, mm.group(1).decode("utf-8", "replace"), vals)
                continue
            if b'"usage"' not in raw or b'"assistant"' not in raw:
                continue
            try:
                o = json.loads(raw)
            except ValueError:
                continue                              # partial last line or garbage
            if not isinstance(o, dict) or o.get("type") != "assistant":
                continue
            ts = _ts(o.get("timestamp"))
            m = o.get("message")
            if ts is None or not isinstance(m, dict):
                continue
            u, mdl = m.get("usage"), m.get("model")
            if not isinstance(u, dict) or not isinstance(mdl, str):
                continue
            vals = []
            for k in KEYS:
                v = u.get(k)
                vals.append(v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0)
            mid = m.get("id")
            add(mid if isinstance(mid, str) and mid else None, ts, mdl, vals)
    return {"msgs": msgs, "anon": anon, "lines": n}


def aggregate(results):
    """Combine the parsed files of ONE session (in a stable order) into {dayKey: {"hrSide": {hour: [4]}, "side": {model: [4]}}}.
    A message id seen in an earlier file of the same session is not counted again."""
    days, seen = {}, set()

    def put(row):
        dk, hk, mdl = row[0], row[1], row[2]
        d = days.setdefault(dk, {"hrSide": {}, "side": {}})
        t = d["side"].setdefault(mdl, [0, 0, 0, 0])
        h = d["hrSide"].setdefault(hk, [0, 0, 0, 0])
        for i in range(4):
            t[i] += row[3 + i]
            h[i] += row[3 + i]

    for r in results:
        for k, row in r["msgs"].items():
            if k in seen:
                continue
            seen.add(k)
            put(row)
        for row in r["anon"]:
            put(row)
    return days
