"""Weekly / monthly LOCAL usage summary for Paneboard. Stdlib only, read-only.

Built purely from the per-day counters that session_insights.py (Claude) and agy_insights.py (Antigravity) already keep in
memory: counts, minutes, token totals, model names. No message text, no network, no credentials. This is local activity,
not the plan limit that Anthropic or Google enforce.

The "tokens" metric used for personal best / pctOfBest is input + output + cache_creation (Claude) or input + output (agy,
which has no cache_creation field). Cache READS are reported separately and are NOT part of that total, because they are
re-reads of context that is billed at a small fraction and would dwarf everything else.
"""
import threading
import time
from datetime import date, datetime, timedelta, timezone

PERIODS = ("week", "month")
MAX_AGE = {"week": 121, "month": 400}   # days of transcript history each period view needs (12 completed periods)
HISTORY = 12
NOTE = ("This is your local activity, not your plan's enforced limit. The real limit is tracked by Anthropic and Google; "
        "check Claude's /usage or your account page and agy's own quota screen. "
        "Projected totals are rough estimates that assume the rest of the period looks like the part so far.")
SUB_NOTE_ON = ("Totals include subagent runs, read from the subagent transcripts (tokens only). If your numbers went up, "
               "that is why: subagent runs are now counted. Cache reads stay separate.")
SUB_NOTE_PARTIAL = ("Reading subagent runs in the background. Totals do not include them yet and will go up when that "
                    "finishes; the subagent slice shows what has been read so far.")
SUB_NOTE_OFF = "Subagent tokens are not included: no subagent runs were read in this window."
PROJECT_MIN_DAYS = 1.0     # no projection before one full day has elapsed
PROJECT_CAP_DAYS = 2.0     # below this many elapsed days the projection is capped at PROJECT_CAP_X times the current value
PROJECT_CAP_X = 3.0


def period_start(d, period):
    """First day of the calendar week (Monday) or month containing date d."""
    return d - timedelta(days=d.weekday()) if period == "week" else d.replace(day=1)


def next_start(start, period):
    if period == "week":
        return start + timedelta(days=7)
    return date(start.year + 1, 1, 1) if start.month == 12 else date(start.year, start.month + 1, 1)


def prev_start(start, period):
    if period == "week":
        return start - timedelta(days=7)
    return date(start.year - 1, 12, 1) if start.month == 1 else date(start.year, start.month - 1, 1)


def label(start, period):
    return ("Week of %s %d" % (start.strftime("%b"), start.day)) if period == "week" else start.strftime("%b %Y")


def _empty():
    return {"sessions": 0, "userMessages": 0, "activeMinutes": 0.0, "toolCalls": 0, "tokIn": 0, "tokOut": 0, "tokCache": 0, "tokCC": 0,
            "hasTokens": False, "models": {}, "sub": [0, 0, 0, 0]}


def _fold_sub(buckets, sub_entries, period, include):
    """Subagent tokens (from the separate subagent transcripts) per period. Always kept in b["sub"]; added to the main
    token totals only when `include` is true (the background pass is ready). Never adds sessions, messages or minutes."""
    for r in sub_entries:
        for dk, d in r["days"].items():
            try:
                b = buckets.get(period_start(date.fromisoformat(dk), period))
            except ValueError:
                continue
            if b is None:
                continue
            for mdl, t in d.get("side", {}).items():
                for i in range(4):
                    b["sub"][i] += t[i]
                if include:
                    b["hasTokens"] = True
                    b["tokIn"] += t[0]
                    b["tokOut"] += t[1]
                    b["tokCache"] += t[2]
                    b["tokCC"] += t[3]
                    m = b["models"].setdefault(mdl, [0, 0, 0, 0])
                    for i in range(4):
                        m[i] += t[i]


def _fold(buckets, entries, history_rows, period):
    """Add per-day counters of `entries` into period buckets {start: metrics}."""
    for r in entries:
        seen = set()
        for dk, d in r["days"].items():
            if not (d["u"] or d["a"] or d["act"]):
                continue
            try:
                start = period_start(date.fromisoformat(dk), period)
            except ValueError:
                continue
            b = buckets.get(start)
            if b is None:
                continue
            if start not in seen:
                seen.add(start)
                b["sessions"] += 1
            b["userMessages"] += d["u"]
            b["activeMinutes"] += d["act"] / 60
            b["toolCalls"] += sum(d["tools"].values())
            for mdl, t in d["models"].items():
                b["hasTokens"] = True
                b["tokIn"] += t[0]
                b["tokOut"] += t[1]
                b["tokCache"] += t[2]
                cc = t[3] if len(t) > 3 else 0          # agy rows have 3 fields, Claude rows 4
                b["tokCC"] += cc
                m = b["models"].setdefault(mdl, [0, 0, 0, 0])
                m[0] += t[0]
                m[1] += t[1]
                m[2] += t[2]
                m[3] += cc
    for ts in history_rows:  # prompts that only history.jsonl records (typed in the agy CLI)
        b = buckets.get(period_start(datetime.fromtimestamp(ts).date(), period))
        if b is not None:
            b["userMessages"] += 1


def _public(b, start=None, period=None, has_cc=True):
    out = {"sessions": b["sessions"], "userMessages": b["userMessages"], "activeMinutes": round(b["activeMinutes"], 1),
           "toolCalls": b["toolCalls"],
           "tokens": {"input": b["tokIn"], "output": b["tokOut"], "cacheRead": b["tokCache"],
                      "cacheCreation": b["tokCC"] if has_cc else None} if b["hasTokens"] else None}
    out["subagent"] = {"input": b["sub"][0], "output": b["sub"][1], "cacheRead": b["sub"][2],
                       "cacheCreation": b["sub"][3] if has_cc else None}
    if start is not None:
        out["start"] = start.isoformat()
        out["label"] = label(start, period)
    return out


def metric_value(b, metric):
    if metric == "tokens":
        return (b["tokIn"] + b["tokOut"] + b["tokCC"]) if b["hasTokens"] else None
    return b["userMessages"] if metric == "userMessages" else b["activeMinutes"]


def tool_block(entries, history_rows, period, now, has_cc=True, sub_entries=(), include_sub=False):
    today = now.date()
    cur = period_start(today, period)
    starts = [cur]
    for _ in range(HISTORY):
        starts.append(prev_start(starts[-1], period))
    buckets = {s: _empty() for s in starts}
    _fold(buckets, entries, history_rows, period)
    _fold_sub(buckets, sub_entries, period, include_sub)
    prev = [s for s in reversed(starts[1:])]                      # oldest first, 12 completed periods
    best, pct, above, pace = {}, {}, {}, None
    elapsed = (now - datetime(cur.year, cur.month, cur.day)).total_seconds() / 86400
    span = (next_start(cur, period) - cur).days
    for metric in ("activeMinutes", "userMessages", "tokens"):
        vals = [metric_value(buckets[s], metric) for s in prev]
        vals = [v for v in vals if v is not None]
        mx = max(vals) if vals else 0
        best[metric] = (round(mx, 1) if metric == "activeMinutes" else mx) if mx else None   # no history -> null
        cv = metric_value(buckets[cur], metric)
        pct[metric] = round(100.0 * cv / mx, 1) if (mx and cv is not None) else None        # never divides by zero
        above[metric] = bool(mx and cv is not None and cv > mx)                              # may exceed 100 on purpose
    if elapsed >= PROJECT_MIN_DAYS:
        proj = {}
        frac = min(1.0, max(elapsed, PROJECT_MIN_DAYS) / span)
        for metric in ("activeMinutes", "userMessages", "tokens"):
            cv = metric_value(buckets[cur], metric)
            if cv is None:
                proj[metric] = None
                continue
            v = cv / frac
            if elapsed < PROJECT_CAP_DAYS:
                v = min(v, cv * PROJECT_CAP_X)
            v = max(v, cv)
            proj[metric] = round(v, 1) if metric == "activeMinutes" else int(round(v))
        pace = {"elapsedDays": round(elapsed, 2), "daysInPeriod": span, "projected": proj, "estimate": True,
                "note": "Estimate only: current total scaled by the elapsed share of the period (capped at 3x in the first 2 days)."}
    cb = buckets[cur]
    models = sorted(({"model": k, "input": v[0], "output": v[1], "cacheRead": v[2], "cacheCreation": v[3] if has_cc else None}
                     for k, v in cb["models"].items()),
                    key=lambda m: -(m["input"] + m["output"] + m["cacheRead"] + (m["cacheCreation"] or 0)))
    return {"current": _public(cb, cur, period, has_cc), "previous": [_public(buckets[s], s, period, has_cc) for s in prev],
            "personalBest": best, "pctOfBest": pct, "aboveBest": any(above.values()), "aboveBestBy": above, "pace": pace, "tokensByModel": models,
            "tokensAvailable": any(buckets[s]["hasTokens"] for s in starts)}


class UsageSummary:
    def __init__(self, claude, agy, ttl=30):
        self.claude, self.agy, self.ttl = claude, agy, ttl
        self._cache = {}
        self._lock = threading.Lock()

    def get(self, period, now=None):
        if period not in PERIODS:
            period = "week"
        if now is None:
            hit = self._cache.get(period)
            if hit and time.time() - hit[0] < self.ttl:
                return hit[1]
        data = self.build(period, now or datetime.now())
        if now is None:
            with self._lock:
                self._cache[period] = (time.time(), data)
        return data

    def build(self, period, now):
        age = MAX_AGE.get(period, 121)
        self.claude.touch(age)
        self.agy.touch(age)
        with self.claude.lock:
            c_entries = [v[2] for v in self.claude.cache.values()]
        a_entries, hist = self.agy.entries()
        typed = {r["id"] for r in a_entries if sum(d["u"] for d in r["days"].values()) > 0}
        hist_ts = [h["ts"] for h in hist if h["ts"] is not None and (not h["cid"] or h["cid"] not in typed)]
        cur = period_start(now.date(), period)
        nxt = next_start(cur, period)
        sst = getattr(self.claude, "sub_state", None)
        sub_entries = self.claude.sub_entries() if hasattr(self.claude, "sub_entries") else []
        sub_total = sum(sum(t) for r in sub_entries for d in r["days"].values() for t in d.get("side", {}).values())
        included = True if (sst == "ready" and sub_total > 0) else ("partial" if sst == "warming" and sub_total > 0 else False)
        ready = all(bool(getattr(x, "ready", True)) and getattr(x, "covered", age) >= age for x in (self.claude, self.agy))
        return {
            "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "period": period,
            "status": "ready" if ready else "warming",
            "note": NOTE,
            "periodStart": cur.isoformat(),
            "periodEnd": (nxt - timedelta(days=1)).isoformat(),
            "resets": "Monday" if period == "week" else "the 1st",
            "estimate": "Active time sums gaps of up to 30 minutes between events; longer gaps count as idle.",
            "claude": dict(tool_block(c_entries, [], period, now, sub_entries=sub_entries, include_sub=(included is True)),
                           subagentTokensIncluded=included, subagentStatus=sst or "off",
                           subagentProgress=self.claude.sub_status().get("subagentProgress") if hasattr(self.claude, "sub_status") else None,
                           subagentNote=(SUB_NOTE_ON if included is True else SUB_NOTE_PARTIAL if included == "partial" else SUB_NOTE_OFF)),
            "agy": tool_block(a_entries, hist_ts, period, now, has_cc=False),
        }
