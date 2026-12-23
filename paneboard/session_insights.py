"""Session insights for Paneboard: counts and timestamps from Claude Code JSONL transcripts. Stdlib only, read-only.

Privacy: message text, prompts, tool inputs and tool outputs are parsed in memory only to be counted; nothing of
them is stored or returned. The only strings that leave this module are the decoded project folder name, the raw
project folder name (used by the existing sessions viewer links), session ids, tool names and model names.
"""
import json
import os
import re
import threading
import time
from . import subagent_tokens
from datetime import datetime, timedelta, timezone

UUID_RE = re.compile(r"^[0-9a-f-]{36}$")
HUGE_LINE = 2 * 1024 * 1024
GAP_SECS = 30 * 60          # gaps longer than this are idle time and are not counted
MAX_AGE_DAYS = 121          # files not written for longer than this cannot hold events in range
SUBAGENT_TOOLS = ("Agent", "Task")
WRAPPER_START = ("<command-", "<local-command", "<system-reminder", "Caveat:", "[Request interrupted",
                 "<user-prompt-submit-hook", "<ide_", "<task-notification", "<bash-")

RX_TYPE = re.compile(rb'"type"\s*:\s*"(user|assistant)"')
RX_TS = re.compile(rb'"timestamp"\s*:\s*"([^"]+)"')
RX_MODEL = re.compile(rb'"model"\s*:\s*"([^"]+)"')
RX_TOOLRES = re.compile(rb'"type"\s*:\s*"tool_result"')
RX_SIDE = re.compile(rb'"isSidechain"\s*:\s*true')
RX_TOOLID = re.compile(rb'"tool_use_id"\s*:\s*"([^"]{1,80})"')
RX_TOK = {k: re.compile(rb'"%s"\s*:\s*(\d+)' % k.encode()) for k in
          ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")}


def decode_project(name):
    m = re.match(r"^([A-Za-z])--(.*)$", name)
    if m:
        return m.group(1).upper() + ":/" + m.group(2).replace("-", "/")
    return name.replace("-", "/")


def parse_ts(s):
    """ISO timestamp (str or bytes) to epoch seconds, or None."""
    try:
        if isinstance(s, bytes):
            s = s.decode("ascii", "replace")
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, AttributeError):
        return None


def _new_day():
    # hr / hrSide: {hourKey 'YYYY-MM-DDTHH' (local): [in, out, cache_read, cache_creation]}, only hours that hold tokens.
    # side: {model: [..4]} subagent (sidechain) tokens. trs: {tool: [results, chars]} tool_result sizes (never content).
    return {"u": 0, "a": 0, "act": 0.0, "hu": [0] * 24, "tools": {}, "sub": 0, "models": {},
            "hr": {}, "hrSide": {}, "side": {}, "trs": {}, "trImg": 0, "trApprox": 0}


def _is_real_user(o):
    """A typed prompt (not a tool result, meta or wrapper line). Looks at the text only to classify it."""
    if o.get("isSidechain") or o.get("isMeta"):
        return False
    m = o.get("message")
    c = m.get("content") if isinstance(m, dict) else None
    if isinstance(c, str):
        t = c.lstrip()
        return bool(t) and not t.startswith(WRAPPER_START)
    if isinstance(c, list):
        for b in c:
            if isinstance(b, dict) and b.get("type") in ("text", "image"):
                if b.get("type") == "image":
                    return True
                t = (b.get("text") or "").lstrip() if isinstance(b.get("text"), str) else ""
                if t and not t.startswith(WRAPPER_START):
                    return True
    return False


def _result_chars(c):
    """(characters, images) of one tool_result content value. Only lengths are kept, never the text."""
    if isinstance(c, str):
        return len(c), 0
    n = img = 0
    if isinstance(c, list):
        for b in c:
            if isinstance(b, dict):
                if b.get("type") == "image":
                    img += 1
                elif isinstance(b.get("text"), str):
                    n += len(b["text"])
    return n, img


def parse_file(path, pdir, sid):
    """Stream one transcript and return counts only."""
    days = {}
    tool_names = {}          # tool_use_id -> tool name (this file only)
    first = last = None
    seen_msg = set()
    prev = None
    n_lines = 0

    def day_of(ts):
        d = datetime.fromtimestamp(ts)
        key = d.strftime("%Y-%m-%d")
        return days.setdefault(key, _new_day()), d.hour, "%sT%02d" % (key, d.hour)

    def tick(ts):
        nonlocal prev, first, last
        first = ts if first is None or ts < first else first
        last = ts if last is None or ts > last else last
        if prev is not None and 0 < ts - prev <= GAP_SECS:
            days.setdefault(datetime.fromtimestamp(ts).strftime("%Y-%m-%d"), _new_day())["act"] += ts - prev
        prev = ts if prev is None or ts > prev else prev

    def tokens(day, model, vals, hk, side=False):
        if not model or model.startswith("<"):
            return
        t = (day["side"] if side else day["models"]).setdefault(model, [0, 0, 0, 0])
        h = (day["hrSide"] if side else day["hr"]).setdefault(hk, [0, 0, 0, 0])
        for i in range(4):
            t[i] += vals[i]
            h[i] += vals[i]

    def tool_result_size(day, name, chars, img=0):
        r = day["trs"].setdefault(name, [0, 0])
        r[0] += 1
        r[1] += chars
        day["trImg"] += img

    with open(path, "rb") as f:
        for raw in f:
            n_lines += 1
            if len(raw) > HUGE_LINE:
                mt = RX_TYPE.search(raw[:4096]) or RX_TYPE.search(raw)
                tss = RX_TS.findall(raw)
                ts = parse_ts(tss[-1]) if tss else None
                if not mt or ts is None:
                    continue
                kind = mt.group(1)
                day, hour, hk = day_of(ts)
                side = bool(RX_SIDE.search(raw[:4096]))
                if not side:
                    tick(ts)
                if kind == b"user":
                    if side:
                        continue
                    if not RX_TOOLRES.search(raw[:4096]):
                        day["u"] += 1
                        day["hu"][hour] += 1
                    else:
                        # approximation: the whole raw line length stands in for the result size
                        mi = RX_TOOLID.search(raw[:8192])
                        nm = tool_names.get(mi.group(1).decode("utf-8", "replace"), "(unknown)") if mi else "(unknown)"
                        tool_result_size(day, nm, len(raw))
                        day["trApprox"] += 1
                else:
                    if not side:
                        day["a"] += 1
                    mm = RX_MODEL.search(raw)
                    vals = []
                    for k in RX_TOK:
                        mk = RX_TOK[k].search(raw)
                        vals.append(int(mk.group(1)) if mk else 0)
                    if mm and any(vals):
                        tokens(day, mm.group(1).decode("utf-8", "replace"), vals, hk, side)
                continue
            try:
                o = json.loads(raw)
            except ValueError:
                continue  # partial last line or garbage
            if not isinstance(o, dict):
                continue
            typ = o.get("type")
            if typ not in ("user", "assistant"):
                continue
            side = bool(o.get("isSidechain"))
            if side and typ != "assistant":
                continue
            ts = parse_ts(o.get("timestamp"))
            if ts is None:
                continue
            day, hour, hk = day_of(ts)
            if not side:      # sidechain lines add tokens only: no turn, tool, active-time or tool-result counts
                tick(ts)
            m = o.get("message")
            if not isinstance(m, dict):
                m = {}
            if typ == "user":
                c = m.get("content")
                if isinstance(c, list):
                    for b in c:
                        if isinstance(b, dict) and b.get("type") == "tool_result":
                            tid = b.get("tool_use_id")
                            nm = tool_names.get(tid, "(unknown)") if isinstance(tid, str) else "(unknown)"
                            n, img = _result_chars(b.get("content"))
                            tool_result_size(day, nm, n, img)
                if _is_real_user(o):
                    day["u"] += 1
                    day["hu"][hour] += 1
                continue
            mid = m.get("id")
            fresh = True
            if isinstance(mid, str) and mid:
                fresh = mid not in seen_msg
                seen_msg.add(mid)
            if fresh:
                if not side:
                    day["a"] += 1
                u = m.get("usage")
                mdl = m.get("model")
                if isinstance(u, dict) and isinstance(mdl, str):
                    def iv(k):
                        v = u.get(k)
                        return v if isinstance(v, int) and v >= 0 else 0
                    tokens(day, mdl, [iv("input_tokens"), iv("output_tokens"), iv("cache_read_input_tokens"),
                                      iv("cache_creation_input_tokens")], hk, side)
            c = m.get("content")
            if isinstance(c, list):
                for b in c:
                    if isinstance(b, dict) and b.get("type") == "tool_use" and isinstance(b.get("name"), str):
                        nm = b["name"][:60]
                        if isinstance(b.get("id"), str):
                            tool_names[b["id"][:80]] = nm
                        if side:
                            continue
                        day["tools"][nm] = day["tools"].get(nm, 0) + 1
                        if nm in SUBAGENT_TOOLS:
                            day["sub"] += 1
    return {"id": sid, "projectDir": pdir, "project": decode_project(pdir), "days": days, "first": first,
            "last": last}


class SessionInsights:
    def __init__(self, root, ttl=60, max_age_days=MAX_AGE_DAYS, subagents=True, sub_ttl=300, max_file_bytes=subagent_tokens.MAX_FILE_BYTES):
        self.root, self.ttl, self.max_age_days = root, ttl, max_age_days
        # subagent token pass (separate files, own thread, never blocks the main status)
        self.subagents, self.sub_ttl, self.max_file_bytes = subagents, sub_ttl, max_file_bytes
        self.sub_cache = {}        # path -> (size, mtime_ns, sessionKey, parsed)
        self.sub_agg = []          # per-session results shaped like parse_file output, tokens only
        self.sub_state = "off"     # off | warming | ready
        self.sub_done = self.sub_total = self.sub_bytes = self.sub_skipped = self.sub_errors = 0
        self.sub_covered = 0
        self.sub_at = 0.0
        self.sub_scanning = False
        self.sub_scan_lock = threading.Lock()
        self.want = max_age_days   # widest window any caller asked for (sticky; the default is the normal window)
        self.hi = max_age_days     # widest window listed so far: cached files inside it are kept, not evicted
        self.covered = 0           # widest window a finished scan has parsed
        self.cache = {}            # path -> (size, mtime_ns, result)
        self.sizes = {}            # path -> size
        self.lock = threading.Lock()
        self.scan_lock = threading.Lock()
        self.scanning = False
        self.ready = False
        self.at = 0.0
        self.done = self.total = 0
        self.errors = 0
        self.last_scan_ms = 0

    # ---- discovery
    def files(self, max_age_days=None):
        out = []
        try:
            dirs = os.listdir(self.root)
        except OSError:
            return out
        cutoff = time.time() - (max_age_days or self.max_age_days) * 86400
        for pdir in dirs:
            pp = os.path.join(self.root, pdir)
            if not os.path.isdir(pp):
                continue
            try:
                names = [n for n in os.listdir(pp) if n.endswith(".jsonl") and UUID_RE.match(n[:-6])]
            except OSError:
                continue
            for n in names:
                p = os.path.join(pp, n)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if st.st_size and st.st_mtime >= cutoff:
                    out.append((p, pdir, n[:-6], st.st_size, st.st_mtime_ns))
        return out

    def scan(self, max_age_days=None):
        """Parse changed files inside the window only (default self.max_age_days). Files outside the window that an
        earlier, wider scan already parsed stay cached and are reused. Safe from any thread; one scan at a time."""
        window = max_age_days or self.max_age_days
        with self.scan_lock:
            t0 = time.time()
            self.scanning = True
            try:
                self.hi = max(self.hi, window)
                every = self.files(self.hi)
                cutoff_ns = (time.time() - window * 86400) * 1e9
                fl = [x for x in every if x[4] >= cutoff_ns]
                self.total, self.done = len(fl), 0
                live = {x[0] for x in every}
                errs = 0
                # parse small files first so partial results show up quickly
                for p, pdir, sid, size, mt in sorted(fl, key=lambda x: x[3]):
                    hit = self.cache.get(p)
                    if not (hit and hit[0] == size and hit[1] == mt):
                        try:
                            res = parse_file(p, pdir, sid)
                            with self.lock:
                                self.cache[p] = (size, mt, res)
                                self.sizes[p] = size
                        except OSError:
                            errs += 1
                    self.done += 1
                with self.lock:
                    for p in [k for k in self.cache if k not in live]:
                        self.cache.pop(p, None)
                        self.sizes.pop(p, None)
                    self.errors = errs
                    self.ready = True
                    self.covered = max(self.covered, window) if self.covered else window
                    self.at = time.time()
                self.last_scan_ms = int((time.time() - t0) * 1000)
            finally:
                self.scanning = False

    def kick(self, max_age_days=None):
        with self.lock:
            if max_age_days and max_age_days > self.want:
                self.want = max_age_days
            if self.scanning:
                return
            self.scanning = True
        threading.Thread(target=self._safe_scan, daemon=True).start()

    def _safe_scan(self):
        try:
            self.scan(self.want)
            while self.covered < self.want:      # a wider window was requested while this scan ran
                self.scan(self.want)
        except Exception:  # noqa: BLE001  never take the server down
            self.scanning = False

    # ---- subagent token pass
    def _sub_rebuild(self):
        groups = {}
        with self.lock:
            for p in sorted(self.sub_cache):
                size, mt, key, parsed = self.sub_cache[p]
                groups.setdefault(key, []).append(parsed)
        out = []
        for (pdir, sid), parsed in groups.items():
            dd = subagent_tokens.aggregate(parsed)
            days = {}
            for dk, d in dd.items():
                x = _new_day()
                x["hrSide"], x["side"] = d["hrSide"], d["side"]
                days[dk] = x
            out.append({"id": sid, "projectDir": pdir, "project": decode_project(pdir), "days": days, "first": None, "last": None})
        with self.lock:
            self.sub_agg = out

    def scan_subagents(self, max_age_days=None):
        """Read agent-*.jsonl files (tokens only), newest first, one file at a time. Safe from any thread."""
        window = max_age_days or self.max_age_days
        with self.sub_scan_lock:
            self.sub_scanning = True
            try:
                if self.sub_covered < window:
                    self.sub_state = "warming"
                every = subagent_tokens.discover(self.root, max(window, self.hi))
                cutoff_ns = (time.time() - window * 86400) * 1e9
                fl = [x for x in every if x[4] >= cutoff_ns]
                self.sub_total, self.sub_done, self.sub_bytes = len(fl), 0, 0
                skipped = errs = 0
                changed = 0
                for p, pdir, sid, size, mt in fl:
                    hit = self.sub_cache.get(p)
                    if size > self.max_file_bytes:
                        skipped += 1
                    elif not (hit and hit[0] == size and hit[1] == mt):
                        try:
                            parsed = subagent_tokens.parse_file(p)
                            with self.lock:
                                self.sub_cache[p] = (size, mt, (pdir, sid), parsed)
                            self.sub_bytes += size
                            changed += 1
                        except OSError:
                            errs += 1
                        time.sleep(0.002)
                        if changed and changed % 50 == 0:
                            self._sub_rebuild()
                    self.sub_done += 1
                live = {x[0] for x in every}
                with self.lock:
                    drop = [k for k in self.sub_cache if k not in live or self.sub_cache[k][0] > self.max_file_bytes]
                    for k in drop:
                        self.sub_cache.pop(k, None)
                self._sub_rebuild()
                self.sub_skipped, self.sub_errors = skipped, errs
                self.sub_covered = max(self.sub_covered, window)
                self.sub_at = time.time()
                self.sub_state = "ready"
            finally:
                self.sub_scanning = False

    def kick_subagents(self):
        if not self.subagents or self.sub_scanning:
            return
        self.sub_scanning = True
        threading.Thread(target=self._safe_sub, daemon=True).start()

    def _safe_sub(self):
        try:
            waited = 0.0
            while not self.ready and waited < 600:        # let the main transcripts finish first
                time.sleep(0.25)
                waited += 0.25
            self.scan_subagents(self.want)
            while self.sub_covered < self.want:
                self.scan_subagents(self.want)
        except Exception:  # noqa: BLE001  never take the server down
            self.sub_scanning = False

    def sub_entries(self):
        with self.lock:
            return list(self.sub_agg)

    def sub_status(self):
        return {"subagentStatus": self.sub_state,
                "subagentProgress": {"done": self.sub_done, "total": self.sub_total, "bytes": self.sub_bytes,
                                     "skippedLarge": self.sub_skipped}}

    # ---- request path
    def get(self, days=30, max_age_days=None):
        days = max(1, min(120, days))
        self.touch(max_age_days)
        return self.build(days, max_age_days=max_age_days)

    def touch(self, max_age_days=None):
        if max_age_days and max_age_days > self.want:
            self.want = max_age_days
        if not self.ready or time.time() - self.at >= self.ttl or self.covered < self.want:
            self.kick(max_age_days)
        if self.subagents and not self.sub_scanning and (self.sub_state == "off" or self.sub_covered < self.want
                                                         or time.time() - self.sub_at >= self.sub_ttl):
            self.kick_subagents()

    def hourly_tokens(self, days, today=None):
        """Per local hour token totals inside the last `days` days, ascending, from the cache (no file reads):
        [{hour:'YYYY-MM-DDTHH', input, output, cacheRead, cacheCreation, subagent:{input, output, cacheRead, cacheCreation}}].
        `input`..`cacheCreation` are main-session tokens; `subagent` is the separate sidechain total."""
        days = max(1, min(400, days))
        today = today or datetime.now().date()
        kset = {(today - timedelta(days=i)).isoformat() for i in range(days)}
        with self.lock:
            entries = [v[2] for v in self.cache.values()] + list(self.sub_agg)
        acc = {}
        for r in entries:
            for dk, d in r["days"].items():
                if dk not in kset:
                    continue
                for key, off in (("hr", 0), ("hrSide", 4)):
                    for hk, t in d.get(key, {}).items():
                        a = acc.setdefault(hk, [0] * 8)
                        for i in range(4):
                            a[off + i] += t[i]
        return [{"hour": hk, "input": a[0], "output": a[1], "cacheRead": a[2], "cacheCreation": a[3],
                 "subagent": {"input": a[4], "output": a[5], "cacheRead": a[6], "cacheCreation": a[7]}}
                for hk, a in sorted(acc.items())]

    def session_rows(self, days, today=None):
        """Per-session counts inside the range, for the by-repo comparison: [{projectDir, u, act, last}]."""
        today = today or datetime.now().date()
        kset = {(today - timedelta(days=i)).isoformat() for i in range(days)}
        with self.lock:
            entries = [v[2] for v in self.cache.values()]
        rows = []
        for r in entries:
            u = 0
            act = 0.0
            hit = False
            for dk, d in r["days"].items():
                if dk in kset and (d["u"] or d["a"]):
                    hit = True
                    u += d["u"]
                    act += d["act"]
            if hit:
                rows.append({"projectDir": r["projectDir"], "u": u, "act": act, "last": r["last"]})
        return rows

    def build(self, days, today=None, max_age_days=None):
        today = today or datetime.now().date()
        with self.lock:
            entries = [(v[2], self.sizes.get(k, 0)) for k, v in self.cache.items()] + [(r, 0) for r in self.sub_agg]
            status = "ready" if self.ready and self.covered >= (max_age_days or self.max_age_days) else "warming"
            done, total = self.done, self.total
        keys = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
        kset = set(keys)
        wk = {}
        for i in range(14):
            wk[(today - timedelta(days=i)).isoformat()] = 0 if i < 7 else 1  # 0 = this week, 1 = last week
        per_day = {k: {"date": k, "sessions": 0, "userTurns": 0, "assistantTurns": 0, "activeMinutes": 0.0} for k in keys}
        by_hour = [0] * 24
        by_wd = [0] * 7
        proj, tools, models = {}, {}, {}
        side_tot = [0, 0, 0, 0]
        tr, tr_tot = {}, {"results": 0, "chars": 0}
        weeks = [{"s": 0, "u": 0, "act": 0.0}, {"s": 0, "u": 0, "act": 0.0}]
        tot = {"sessions": 0, "userTurns": 0, "assistantTurns": 0, "act": 0.0, "toolCalls": 0, "subagents": 0}
        sess = []
        for r, size in entries:
            u = a = 0
            act = 0.0
            in_range = False
            wk_hit = [False, False]
            for dk, d in r["days"].items():
                if dk in kset:
                    for mdl, t in d["side"].items():
                        m = models.setdefault(mdl, {"model": mdl, "ids": set(), "inputTokens": 0, "outputTokens": 0, "cacheReadTokens": 0,
                                                    "cc": 0, "sub": [0, 0, 0, 0]})
                        for i in range(4):
                            m["sub"][i] += t[i]
                            side_tot[i] += t[i]
                    for nm, (n, ch) in d["trs"].items():
                        x = tr.setdefault(nm, [0, 0])
                        x[0] += n
                        x[1] += ch
                        tr_tot["results"] += n
                        tr_tot["chars"] += ch
                    tr_tot["images"] = tr_tot.get("images", 0) + d["trImg"]
                    tr_tot["approx"] = tr_tot.get("approx", 0) + d["trApprox"]
                if dk in wk:
                    w = wk[dk]
                    weeks[w]["u"] += d["u"]
                    weeks[w]["act"] += d["act"]
                    if d["u"] or d["a"]:
                        wk_hit[w] = True
                if dk not in kset:
                    continue
                if not (d["u"] or d["a"]):
                    continue
                in_range = True
                pd = per_day[dk]
                pd["sessions"] += 1
                pd["userTurns"] += d["u"]
                pd["assistantTurns"] += d["a"]
                pd["activeMinutes"] += d["act"] / 60
                u += d["u"]
                a += d["a"]
                act += d["act"]
                wd = datetime.strptime(dk, "%Y-%m-%d").weekday()
                by_wd[wd] += d["u"]
                for h in range(24):
                    by_hour[h] += d["hu"][h]
                for nm, c in d["tools"].items():
                    tools[nm] = tools.get(nm, 0) + c
                    tot["toolCalls"] += c
                tot["subagents"] += d["sub"]
                for mdl, t in d["models"].items():
                    m = models.setdefault(mdl, {"model": mdl, "ids": set(), "inputTokens": 0, "outputTokens": 0, "cacheReadTokens": 0,
                                                "cc": 0, "sub": [0, 0, 0, 0]})
                    m["ids"].add(r["id"])
                    m["inputTokens"] += t[0]
                    m["outputTokens"] += t[1]
                    m["cacheReadTokens"] += t[2]
                    m["cc"] += t[3]
            for i in (0, 1):
                if wk_hit[i]:
                    weeks[i]["s"] += 1
            if not in_range:
                continue
            tot["sessions"] += 1
            tot["userTurns"] += u
            tot["assistantTurns"] += a
            tot["act"] += act
            p = proj.setdefault(r["project"], {"project": r["project"], "projectDir": r["projectDir"], "sessions": 0, "userTurns": 0, "act": 0.0})
            p["sessions"] += 1
            p["userTurns"] += u
            p["act"] += act
            last_ts = r["last"]
            sess.append({"id": r["id"], "project": r["project"], "projectDir": r["projectDir"], "turns": u,
                         "activeMinutes": round(act / 60, 1), "sizeBytes": size,
                         "lastActivity": datetime.fromtimestamp(last_ts, timezone.utc).isoformat(timespec="seconds") if last_ts else None})
        turns = sorted(s["turns"] for s in sess)

        def pct(q):
            if not turns:
                return 0
            return turns[min(len(turns) - 1, int(round(q * (len(turns) - 1))))]
        med = 0
        if turns:
            n = len(turns)
            med = turns[n // 2] if n % 2 else (turns[n // 2 - 1] + turns[n // 2]) / 2
        for pd in per_day.values():
            pd["activeMinutes"] = round(pd["activeMinutes"], 1)
        mlist = sorted(({"model": m["model"], "sessions": len(m["ids"]), "inputTokens": m["inputTokens"],
                         "outputTokens": m["outputTokens"], "cacheReadTokens": m["cacheReadTokens"],
                         "cacheCreationTokens": m["cc"],
                         "subagent": {"input": m["sub"][0], "output": m["sub"][1], "cacheRead": m["sub"][2],
                                      "cacheCreation": m["sub"][3]}}
                        for m in models.values()), key=lambda m: -(m["inputTokens"] + m["outputTokens"] + m["cacheReadTokens"]))
        tout = [{"name": k, "results": v[0], "chars": v[1]} for k, v in sorted(tr.items(), key=lambda kv: (-kv[1][1], kv[0]))[:12]]
        wrow = lambda w: {"sessions": w["s"], "userTurns": w["u"], "activeMinutes": round(w["act"] / 60, 1)}
        return {
            "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "days": days,
            "status": status,
            "progress": {"done": done, "total": total},
            **self.sub_status(),
            "estimate": "Active time sums gaps of up to 30 minutes between events; longer gaps count as idle.",
            "totals": {"sessions": tot["sessions"], "userTurns": tot["userTurns"], "assistantTurns": tot["assistantTurns"],
                       "activeMinutes": round(tot["act"] / 60, 1), "toolCalls": tot["toolCalls"], "subagents": tot["subagents"]},
            "perDay": [per_day[k] for k in keys],
            "byHour": by_hour,
            "byWeekday": by_wd,
            "byProject": [{"project": p["project"], "projectDir": p["projectDir"], "sessions": p["sessions"],
                           "userTurns": p["userTurns"], "activeMinutes": round(p["act"] / 60, 1)}
                          for p in sorted(proj.values(), key=lambda p: (-p["userTurns"], p["project"]))[:10]],
            "tools": [{"name": k, "count": v} for k, v in sorted(tools.items(), key=lambda kv: (-kv[1], kv[0]))[:12]],
            "longest": sorted(sess, key=lambda s: (-s["activeMinutes"], -s["turns"]))[:5],
            "sessionLength": {"medianTurns": med, "p90Turns": pct(0.9)},
            "models": mlist,
            "subagentTokens": {"input": side_tot[0], "output": side_tot[1], "cacheRead": side_tot[2], "cacheCreation": side_tot[3]},
            "toolOutput": tout,
            "toolOutputTotals": {"results": tr_tot["results"], "chars": tr_tot["chars"], "images": tr_tot.get("images", 0),
                                 "approximate": tr_tot.get("approx", 0)},
            "weekOverWeek": {"thisWeek": wrow(weeks[0]), "lastWeek": wrow(weeks[1])},
        }
