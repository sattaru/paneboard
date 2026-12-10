"""Token-efficiency metrics for Paneboard. Stdlib only, read-only, localhost.

PRIVACY: everything here is counts, sizes and timestamps. The inputs are the hourly token buckets and the per-model /
per-tool counters that session_insights.py and agy_insights.py already keep in memory. The context-overhead section reads
file SIZES (and counts newlines) of a few local instruction files, but never returns file content, file names or paths:
the response carries fixed labels only. Nothing is sent anywhere and nothing is written.

Everything is an ESTIMATE. The 5-hour blocks are built from hourly buckets, so a block start is the start of the first hour
that had tokens, not the exact time of the first message, and Anthropic's real rolling window may differ. No plan limits are
hard-coded.
"""
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

BLOCK_HOURS = 5
P90_WINDOW_HOURS = 192          # completed blocks in the last 8 days feed the personal P90 (Usage Monitor "custom" idea)
P90_MIN_BLOCKS = 3
AMBER_AT = 0.7
RED_AT = 1.0
EARLY_MINUTES = 30
EARLY_CAP_X = 3.0
BURN_WINDOW_MIN = 60
NOTE = ("Estimate only: blocks are built from hourly token buckets, so a block starts at the beginning of the first hour with "
        "activity (not the exact first message), and Anthropic's real rolling window may differ. No plan limits are known to Paneboard; "
        "use Claude's /usage for the enforced numbers.")
OVERHEAD_CAVEAT = ("Upper bound only. Most of this fixed context is served from the prompt cache (cache reads), so the real cost "
                   "is far lower than the token count suggests. Characters / 4 is a rough token estimate.")
PRIVACY = "Counts, sizes and timestamps only. No message text, tool input, file content, file names or paths are read into this response."
INDEX_LINE = re.compile(r"^\s*-\s*\[")

# Default local files measured for context overhead (sizes only). Tests inject their own paths.
# Only the standard per-user file is a default. Project instruction files and the memory folder are off unless the caller
# passes them (serve.py takes the memory folder from paneboard.config.json).
DEFAULT_GLOBAL_MD = os.path.join(os.path.expanduser("~"), ".claude", "CLAUDE.md").replace("\\", "/")
DEFAULT_PROJECT_MDS = ()
DEFAULT_MEMORY_DIR = None


SUB_NOTE_ON = ("Totals include subagent runs, read from the subagent transcripts (tokens only). If your numbers went up, "
               "that is why: subagent runs are now counted. Cache reads stay separate.")
SUB_NOTE_PARTIAL = ("Reading subagent runs in the background. Totals below do not include them yet and will go up when "
                    "that finishes; the subagent slice shows what has been read so far.")


def _parse_hour(hk):
    try:
        return datetime.strptime(hk, "%Y-%m-%dT%H")
    except (ValueError, TypeError):
        return None


def _side(row):
    return row.get("subagent") or {}


def _tok(row):
    """Block tokens: input + output + cache creation (+ subagent equivalents). Cache reads are reported separately."""
    s = _side(row)
    return row["input"] + row["output"] + row["cacheCreation"] + s.get("input", 0) + s.get("output", 0) + s.get("cacheCreation", 0)


def _cread(row):
    return row["cacheRead"] + _side(row).get("cacheRead", 0)


def build_blocks(rows, tool):
    """rows: hourly_tokens() output. A block starts at the first hour bucket with any tokens at or after the previous block's
    end and lasts 5 h from that hour start (a bucket exactly at the end starts a new block)."""
    parsed = []
    for r in rows:
        h = _parse_hour(r.get("hour"))
        if h is not None and (_tok(r) or _cread(r)):
            parsed.append((h, r))
    parsed.sort(key=lambda x: x[0])
    blocks, cur = [], None
    for h, r in parsed:
        if cur is None or h >= cur["end"]:
            cur = {"start": h, "end": h + timedelta(hours=BLOCK_HOURS), "tokens": 0, "cacheRead": 0, "last": h, "buckets": [],
                   "tool": tool}
            blocks.append(cur)
        cur["tokens"] += _tok(r)
        cur["cacheRead"] += _cread(r)
        cur["last"] = h
        cur["buckets"].append((h, _tok(r)))
    return blocks


def _public_block(b):
    span = min(b["end"], b["last"] + timedelta(hours=1)) - b["start"]
    return {"start": b["start"].isoformat(timespec="minutes"), "end": b["end"].isoformat(timespec="minutes"),
            "tokens": b["tokens"], "cacheRead": b["cacheRead"], "minutes": int(span.total_seconds() // 60), "tool": b["tool"]}


def percentile90(values):
    v = sorted(values)
    return v[min(len(v) - 1, int(round(0.9 * (len(v) - 1))))] if v else None


def band_for(ratio):
    if ratio is None:
        return None
    return "green" if ratio < AMBER_AT else ("amber" if ratio <= RED_AT else "red")


def burn_rate(block, now, window_min=BURN_WINDOW_MIN):
    """Tokens per minute over the last `window_min` minutes (shorter if the block is younger). Each hour bucket is assumed
    evenly spread over [hour start, min(hour end, now)]; hour granularity makes this an estimate."""
    elapsed = (now - block["start"]).total_seconds() / 60
    window = min(window_min, elapsed)
    if window < 1:
        return None
    w0 = now - timedelta(minutes=window)
    total = 0.0
    for h, t in block["buckets"]:
        e = min(h + timedelta(hours=1), now)
        span = (e - h).total_seconds()
        if span <= 0 or t <= 0:
            continue
        ov = (e - max(h, w0)).total_seconds()
        if ov > 0:
            total += t * ov / span
    return total / window


def current_block(blocks, now):
    """blocks: internal block dicts ascending. Returns the current-block summary (estimate)."""
    last = blocks[-1] if blocks else None
    if last is None or not (last["start"] <= now < last["end"]):
        return {"active": False, "estimate": True}
    done = [b for b in blocks[:-1] if b["end"] <= now and b["start"] >= now - timedelta(hours=P90_WINDOW_HOURS)]
    elapsed = (now - last["start"]).total_seconds() / 60
    remaining = (last["end"] - now).total_seconds() / 60
    rate = burn_rate(last, now)
    proj = None
    if rate is not None:
        proj = last["tokens"] + rate * remaining
        if elapsed < EARLY_MINUTES:
            proj = min(proj, last["tokens"] * EARLY_CAP_X)
        proj = int(round(max(proj, last["tokens"])))
    p90 = percentile90([b["tokens"] for b in done]) if len(done) >= P90_MIN_BLOCKS else None
    ratio = round(last["tokens"] / p90, 3) if p90 else None
    return {"active": True, "estimate": True, "start": last["start"].isoformat(timespec="minutes"),
            "endsAt": last["end"].isoformat(timespec="minutes"), "tokens": last["tokens"], "cacheRead": last["cacheRead"],
            "elapsedMinutes": int(elapsed), "remainingMinutes": int(remaining),
            "burnRateTokensPerMin": round(rate, 1) if rate is not None else None,
            "burnRateNote": "Estimate: hourly buckets are assumed evenly spread within each hour.",
            "projectedBlockTokens": proj, "completedBlocksForP90": len(done), "p90Tokens": p90,
            "vsP90": ratio, "band": band_for(ratio)}


def tool_blocks(rows, tool, days, now):
    blocks = build_blocks(rows, tool)
    cutoff = datetime.combine(now.date() - timedelta(days=days - 1), datetime.min.time())
    return {"blocks": [_public_block(b) for b in blocks if b["start"] >= cutoff], "currentBlock": current_block(blocks, now)}


def _rate(den, num):
    return round(num / den, 4) if den else None


def cache_efficiency(rows, models=None, has_cc=True):
    """hitRate = cacheRead / (cacheRead + cacheCreation + input); null on a zero denominator. rows are hourly buckets.
    For agy (no cache_creation) it is cacheRead / (cacheRead + input)."""
    per_day = {}
    for r in rows:
        d = per_day.setdefault((r.get("hour") or "")[:10], [0, 0, 0])
        d[0] += r["input"]
        d[1] += r["cacheRead"]
        d[2] += r["cacheCreation"] if has_cc else 0
    days = [{"date": k, "input": v[0], "cacheRead": v[1], "cacheCreation": v[2] if has_cc else None,
             "hitRate": _rate(v[0] + v[1] + v[2], v[1])} for k, v in sorted(per_day.items()) if k]
    ti = sum(v[0] for v in per_day.values())
    tr = sum(v[1] for v in per_day.values())
    tc = sum(v[2] for v in per_day.values())
    out = {"overall": {"input": ti, "cacheRead": tr, "cacheCreation": tc if has_cc else None, "hitRate": _rate(ti + tr + tc, tr)},
           "perDay": days}
    if models is not None:
        out["perModel"] = [{"model": m["model"], "input": m["inputTokens"], "cacheRead": m["cacheReadTokens"],
                            "cacheCreation": m["cacheCreationTokens"],
                            "hitRate": _rate(m["inputTokens"] + m["cacheReadTokens"] + m["cacheCreationTokens"], m["cacheReadTokens"])}
                           for m in models]
    return out


def tool_output(rows, totals):
    """Characters per tool with share of the total; an 'other' row carries tools beyond the top list so shares sum to 100."""
    totals = totals or {}
    listed = sum(r["chars"] for r in rows)
    total = max(int(totals.get("chars", 0)), listed)
    out = [{"name": r["name"], "results": r["results"], "chars": r["chars"],
            "sharePct": round(100.0 * r["chars"] / total, 1) if total else 0.0} for r in rows]
    if total > listed:
        out.append({"name": "other", "results": max(0, int(totals.get("results", 0)) - sum(r["results"] for r in rows)),
                    "chars": total - listed, "sharePct": round(100.0 * (total - listed) / total, 1)})
    if out:   # absorb rounding drift in the largest row so the shares sum to exactly 100.0
        big = max(out, key=lambda r: r["chars"])
        big["sharePct"] = round(big["sharePct"] + round(100.0 - sum(r["sharePct"] for r in out), 1), 1)
    res = {"unit": "characters", "totalChars": total, "results": int(totals.get("results", 0)),
           "images": int(totals.get("images", 0)), "tools": out}
    if totals.get("approximate"):
        res["approx"] = "Some very large transcript lines were measured approximately, so these sizes are not exact."
    return res


def _measure(path):
    """(bytes, lines, chars, indexedEntries) of one file, or None. Content is counted and discarded."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except (OSError, TypeError):
        return None
    text = data.decode("utf-8", "replace")
    lines = text.splitlines()
    return len(data), len(lines), len(text), sum(1 for ln in lines if INDEX_LINE.match(ln))


def context_overhead(global_md=DEFAULT_GLOBAL_MD, project_mds=DEFAULT_PROJECT_MDS, memory_dir=DEFAULT_MEMORY_DIR, assistant_turns=0):
    items = []

    def add(label, b, lines, chars, always, note=None, **extra):
        it = {"label": label, "bytes": b, "lines": lines, "estTokens": int(round(chars / 4)), "alwaysLoaded": always}
        if note:
            it["note"] = note
        it.update(extra)
        items.append(it)

    m = _measure(global_md)
    if m:
        add("Global CLAUDE.md", m[0], m[1], m[2], True)
    pb = pl = pc = n = 0
    for p in project_mds:
        m = _measure(p)
        if m:
            pb, pl, pc, n = pb + m[0], pl + m[1], pc + m[2], n + 1
    if n:
        add("Project CLAUDE.md", pb, pl, pc, True, files=n,
            note="Loaded when a session starts inside that project folder; counted as always loaded here (upper bound).")
    m = _measure(os.path.join(memory_dir, "MEMORY.md")) if memory_dir else None
    if m:
        add("Memory index", m[0], m[1], m[2], True, indexedEntries=m[3])
    count = tb = 0
    try:
        for e in (os.scandir(memory_dir) if memory_dir else ()):
            if e.is_file() and e.name.lower().endswith(".md") and e.name != "MEMORY.md":
                count += 1
                tb += e.stat().st_size
    except (OSError, TypeError):
        pass
    if count:
        add("Memory topic files (%d)" % count, tb, None, tb, False, files=count,
            note="Loaded only when a session reads them, so they are not part of the always-loaded total.")
    always = sum(i["estTokens"] for i in items if i["alwaysLoaded"])
    return {"items": items, "totalEstTokens": sum(i["estTokens"] for i in items), "alwaysLoadedEstTokens": always,
            "assistantTurns": assistant_turns, "fixedInputTokensUpperBound": always * assistant_turns,
            "caveat": OVERHEAD_CAVEAT, "estimate": True}


class TokenEfficiency:
    def __init__(self, claude, agy, ttl=30, global_md=DEFAULT_GLOBAL_MD, project_mds=DEFAULT_PROJECT_MDS, memory_dir=DEFAULT_MEMORY_DIR):
        self.claude, self.agy, self.ttl = claude, agy, ttl
        self.paths = (global_md, project_mds, memory_dir)
        self._cache = {}
        self._busy = set()
        self._lock = threading.Lock()

    def touch(self):
        self.claude.touch()
        self.agy.touch()

    def kick(self, days=30):
        """Rebuild in the background (never raises); the next get() serves the fresh result."""
        with self._lock:
            if days in self._busy:
                return
            self._busy.add(days)

        def run():
            try:
                self._store(days, self.build(days))
            except Exception:  # noqa: BLE001  never take the server down
                pass
            finally:
                with self._lock:
                    self._busy.discard(days)
        threading.Thread(target=run, daemon=True).start()

    def _store(self, days, data):
        with self._lock:
            self._cache[days] = (time.time(), data)

    def peek(self, days=30):
        """The cached payload (any age) or None. Never scans, never starts a thread."""
        hit = self._cache.get(days)
        return hit[1] if hit else None

    def get(self, days=30, now=None):
        days = max(1, min(120, days))
        if now is not None:
            return self.build(days, now)
        hit = self._cache.get(days)
        if hit:
            if time.time() - hit[0] >= self.ttl:
                self.kick(days)          # stale-while-revalidate: serve the old answer now
            return hit[1]
        data = self.build(days)
        self._store(days, data)
        return data

    def build(self, days, now=None):
        now = now or datetime.now()
        self.touch()
        span = max(days, P90_WINDOW_HOURS // 24 + 1)
        c_rows = self.claude.hourly_tokens(span)
        a_rows = self.agy.hourly_tokens(span)
        c = self.claude.build(days)
        sst = c.get("subagentStatus")        # None for sources that do not track it: fall back to the data-driven rule
        if sst is not None and sst != "ready":     # totals switch to "included" only once the background pass is ready
            zero = {"input": 0, "output": 0, "cacheRead": 0, "cacheCreation": 0}
            c_rows = [dict(r, subagent=dict(zero)) for r in c_rows]
        keys = {(now.date() - timedelta(days=i)).isoformat() for i in range(days)}
        if sst is None:
            side = any(sum(_side(r).values()) > 0 for r in c_rows) or any(sum((m.get("subagent") or {}).values()) > 0 for m in c.get("models", []))
            included = bool(side)
        else:
            tot = c.get("subagentTokens") or {}
            included = True if (sst == "ready" and sum(tot.values()) > 0) else ("partial" if sst == "warming" and sum(tot.values()) > 0 else False)
        c_in = [r for r in c_rows if (r["hour"] or "")[:10] in keys]
        a_in = [r for r in a_rows if (r["hour"] or "")[:10] in keys]
        status = "ready" if c.get("status") == "ready" and bool(getattr(self.agy, "ready", True)) else "warming"
        cb = tool_blocks(c_rows, "claude", days, now)
        ab = tool_blocks(a_rows, "agy", days, now)
        claude = {"blocks": cb["blocks"], "currentBlock": cb["currentBlock"],
                  "cache": cache_efficiency(c_in, c.get("models", [])),
                  "toolOutput": tool_output(c.get("toolOutput", []), c.get("toolOutputTotals")),
                  "subagentTokensIncluded": included}
        if sst is not None:
            claude["subagentStatus"] = sst
            claude["subagentProgress"] = c.get("subagentProgress")
            claude["subagent"] = c.get("subagentTokens") or {"input": 0, "output": 0, "cacheRead": 0, "cacheCreation": 0}
        if sst is not None and included is True:
            claude["subagentNote"] = SUB_NOTE_ON
        elif sst is not None and included == "partial":
            claude["subagentNote"] = SUB_NOTE_PARTIAL
        elif not included:
            claude["subagentNote"] = ("Subagent tokens are not included: subagent transcripts are not read yet, or none were "
                                      "recorded in this window.")
        return {"generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"), "days": days, "status": status,
                "estimate": True, "note": NOTE, "claude": claude,
                "agy": {"blocks": ab["blocks"], "currentBlock": ab["currentBlock"], "cache": cache_efficiency(a_in, None, has_cc=False)},
                "contextOverhead": context_overhead(self.paths[0], self.paths[1], self.paths[2],
                                                    int(c.get("totals", {}).get("assistantTurns", 0))),
                "privacy": PRIVACY}
