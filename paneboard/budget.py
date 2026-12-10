"""Local token budget alerts (standard library only). Tokens only: no prices, no dollar amounts.

Optional config: {"budgets": {"dailyTokens": 2000000, "weeklyTokens": 10000000, "pauseOnCap": false}}. Absent (or empty) means the feature is
inactive and /api/budget answers {"configured": false}. Usage comes from the same per-day transcript entries that
/api/usage-summary reads (Claude Code, Antigravity, and subagent runs once read); nothing is parsed a second way.
A token count here is input + output + cache creation, the same definition as usage_summary.metric_value ("tokens").
The numbers are your local activity, not any plan's enforced limit.
"""
from datetime import date, datetime

from . import usage_summary

KEYS = {"dailyTokens": "daily", "weeklyTokens": "weekly"}
BOOL_KEYS = frozenset(("pauseOnCap",))
MAX_TOKENS = 10 ** 12
WARN_PCT = 80.0
OVER_PCT = 100.0


def parse_budgets(raw):
    """(budgets, problem). budgets is {key: int|bool} (possibly empty = inactive). Strict: any bad value, bad type or
    unknown key makes the whole feature inactive and returns a short problem text (no values echoed)."""
    if raw is None:
        return {}, None
    if not isinstance(raw, dict):
        return {}, "budgets must be an object; budgets ignored"
    out = {}
    for k, v in raw.items():
        if k in BOOL_KEYS:
            if not isinstance(v, bool):
                return {}, "budgets.%s must be a boolean; budgets ignored" % k
            out[k] = v
            continue
        if k not in KEYS:
            return {}, "budgets has an unknown key; budgets ignored"
        if isinstance(v, bool) or not isinstance(v, int) or not 0 < v <= MAX_TOKENS:
            return {}, "budgets.%s must be a whole number from 1 to %d; budgets ignored" % (k, MAX_TOKENS)
        out[k] = v
    return out, None


def _has_limits(budgets):
    return isinstance(budgets, dict) and any(k in budgets for k in KEYS)


def is_over(snapshot):
    """True when a compute()/current() payload is configured and daily or weekly usage is at or over 100%."""
    if not isinstance(snapshot, dict) or not snapshot.get("configured"):
        return False
    for key in ("daily", "weekly"):
        row = snapshot.get(key)
        if isinstance(row, dict) and row.get("level") == "over":
            return True
    return False


def level_for(pct):
    return "over" if pct >= OVER_PCT else "warn" if pct >= WARN_PCT else "ok"


def day_tokens(entries, include_sub=()):
    """{ISO day: tokens} summed over per-day entries (rows shaped like session_insights / agy_insights entries)."""
    out = {}
    for r in entries:
        for dk, d in r["days"].items():
            tot = sum(t[0] + t[1] + (t[3] if len(t) > 3 else 0) for t in d.get("models", {}).values())
            if tot:
                out[dk] = out.get(dk, 0) + tot
    for r in include_sub:
        for dk, d in r["days"].items():
            tot = sum(t[0] + t[1] + t[3] for t in d.get("side", {}).values())
            if tot:
                out[dk] = out.get(dk, 0) + tot
    return out


def _row(limit, used):
    pct = (used * 1000 // limit) / 10.0  # floored to 0.1 by integer math: 99.96 shows 99.9, never a rounded-up 100.0 while still "warn"
    return {"limit": limit, "used": used, "pct": pct, "level": level_for(100.0 * used / limit)}


def compute(budgets, per_day, today):
    """Pure. budgets {key: limit}; per_day {ISO day: tokens}; today a date. Day = local calendar day, week = Monday-Sunday."""
    if not _has_limits(budgets):
        return {"configured": False}
    wk = usage_summary.period_start(today, "week")
    wk_used = 0
    for dk, v in per_day.items():
        try:
            d = date.fromisoformat(dk)
        except ValueError:
            continue
        if wk <= d <= today:
            wk_used += v
    out = {"configured": True, "unit": "tokens", "day": today.isoformat(), "weekStart": wk.isoformat(),
           "pauseOnCap": bool(budgets.get("pauseOnCap", False))}
    if "dailyTokens" in budgets:
        out["daily"] = _row(budgets["dailyTokens"], per_day.get(today.isoformat(), 0))
    if "weeklyTokens" in budgets:
        out["weekly"] = _row(budgets["weeklyTokens"], wk_used)
    out["note"] = "Local activity from your own session logs, in tokens. Not your plan's enforced limit."
    return out


def current(budgets, usage, now=None):
    """Read-side wrapper over a usage_summary.UsageSummary (same entry sources as its build())."""
    if not _has_limits(budgets):
        return {"configured": False}
    now = now or datetime.now()
    age = usage_summary.MAX_AGE["week"]
    usage.claude.touch(age)
    usage.agy.touch(age)
    with usage.claude.lock:
        c_entries = [v[2] for v in usage.claude.cache.values()]
    a_entries, _hist = usage.agy.entries()
    sub = usage.claude.sub_entries() if getattr(usage.claude, "sub_state", None) == "ready" and hasattr(usage.claude, "sub_entries") else []
    out = compute(budgets, day_tokens(list(c_entries) + list(a_entries), sub), now.date())
    out["status"] = "ready" if all(bool(getattr(x, "ready", True)) and getattr(x, "covered", age) >= age
                                   for x in (usage.claude, usage.agy)) else "warming"
    return out
