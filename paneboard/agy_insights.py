"""Antigravity (agy) insights for Paneboard: counts and timestamps from agy transcripts. Stdlib only, read-only.

Reads ONLY (under ~/.gemini):
  antigravity-cli/history.jsonl                      (timestamp, workspace, conversationId; never `display`)
  <source>/brain/<uuid>/.system_generated/logs/transcript_full.jsonl, else transcript.jsonl
for <source> in antigravity-cli, antigravity, antigravity-ide. The *.db / *.db-wal / *.db-shm files, chunks/,
images, recordings and every other file are never opened.

Privacy: prompts, model text, tool inputs and outputs are parsed in memory only to be counted (and, for tool
arguments, to vote for a repo folder). The only strings that leave this module are repo folder names, a repo's parent
folder name, conversation ids (first 8 characters), tool names and model names.
"""
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

GAP_SECS = 30 * 60
MAX_AGE_DAYS = 121
HUGE_LINE = 4 * 1024 * 1024
UUID_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")
SOURCES = (("antigravity-cli", "agy-cli"), ("antigravity-ide", "agy-ide"), ("antigravity", "antigravity"))
SUBAGENT_TOOLS = ("invoke_subagent", "start_subagent", "browser_subagent", "Agent", "Task")
PATH_RE = re.compile(r"^([A-Za-z]:[\\/]|/)")
# A Cwd whose last segment ends in one of these extensions is a file path, not a folder, so it never names a repo.
# Dotted folder names (my.app, site.com, v1.2) are not on the list and are still named.
FILE_EXT_RE = re.compile(r"(?i)\.(?:js|ts|tsx|jsx|py|md|json|txt|html|css|yml|yaml|toml|sh|ps1|log|env|pem|key)$")
MATCH_SLACK = 120  # seconds around a conversation when matching a history line that has no conversationId


# ------------------------------------------------------------------ repo names
# Repo names come from the git repos set in paneboard.config.json (sources.git.repos). The folder that holds a configured repo
# is a "workspace root": a path under it is credited to the first folder below the root, and the root's name is the
# parent. Paths outside every root count by their last folder name (parent = the folder above it). With no repos
# configured, tool-argument paths are not credited to any repo.
_ROOTS = []  # list of (segments, display parent) for each workspace root
_ENC_ROOTS = []  # (Claude project-folder prefix, display parent) for each workspace root


def _segs(path):
    p = path.replace("\\", "/")
    m = re.match(r"^[A-Za-z]:", p)
    if m:
        p = p[2:]
    return [x for x in p.split("/") if x]


def _enc(path):
    """Claude names a project folder after its path with every non-alphanumeric character replaced by '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", path.replace("\\", "/").rstrip("/"))


def configure(repos):
    """Set the workspace roots from the configured git repo paths (the parent folder of each repo)."""
    roots, enc, seen = [], [], set()
    for r in repos or []:
        if not isinstance(r, str):
            continue
        parent = os.path.dirname(r.replace("\\", "/").rstrip("/"))
        sg = _segs(parent)
        key = tuple(x.lower() for x in sg)
        if not sg or key in seen:
            continue
        seen.add(key)
        roots.append((key, sg[-1]))
        enc.append((_enc(parent).lower(), sg[-1]))
    roots.sort(key=lambda x: -len(x[0]))  # most specific root first
    enc.sort(key=lambda x: -len(x[0]))
    _ROOTS[:] = roots
    _ENC_ROOTS[:] = enc


def repo_of(path, tool=False):
    """(repo, parent) for an absolute path, or None.

    A path under a workspace root (see configure) is credited to the first folder below it; a file directly inside the
    root is credited to the root itself. Other paths count by their last folder, except with tool=True (a path found
    inside a tool argument), where only paths under a workspace root count.
    """
    if not isinstance(path, str) or not PATH_RE.match(path):
        return None
    segs = _segs(path)
    low = tuple(x.lower() for x in segs)
    for key, rname in _ROOTS:
        if low[:len(key)] == key:
            rest = segs[len(key):]
            if not rest:
                return None if tool else (rname, segs[-2] if len(segs) > 1 else "")
            if len(rest) == 1 and "." in rest[0]:
                return (rname, segs[len(key) - 2] if len(key) > 1 else "")
            return (rest[0], rname)
    if tool or not segs:
        return None
    return (segs[-1], segs[-2] if len(segs) > 1 else "")


def workspace_repo(path):
    """Repo for a history.jsonl workspace folder (last path segment when it is not under a workspace root)."""
    r = repo_of(path)
    if r:
        return r
    if isinstance(path, str) and path.strip():
        segs = [s for s in path.replace("\\", "/").split("/") if s and not s.endswith(":")]
        if segs:
            return (segs[-1], segs[-2] if len(segs) > 1 else "")
    return None


def claude_repo(project_dir):
    """Repo name from a Claude projects folder name (the project path with '-' for every odd character).

    Only folders under a configured workspace root are named; everything else is 'other'.
    """
    d = (project_dir or "").lower()
    for prefix, _parent in _ENC_ROOTS:
        if d.startswith(prefix + "-") and len(d) > len(prefix) + 1:
            rest = (project_dir or "")[len(prefix) + 1:]
            return re.sub(r"-20(?=[A-Z])", " ", rest)
    return "other"


# ------------------------------------------------------------------ parsing
def parse_ts(v):
    """created_at / timestamp (ISO string, epoch seconds or epoch ms) to epoch seconds, or None."""
    try:
        if isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            x = float(v)
            return x / 1000.0 if x > 1e11 else x
        if isinstance(v, str):
            s = v.strip()
            if not s:
                return None
            if re.match(r"^\d+(\.\d+)?$", s):
                return parse_ts(float(s))
            return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return None
    return None


def _new_day():
    # hr: {hourKey 'YYYY-MM-DDTHH' (local): [in, out, cache_read, cache_creation]}; agy has no cache_creation (always 0)
    return {"u": 0, "a": 0, "act": 0.0, "hu": [0] * 24, "tools": {}, "sub": 0, "models": {}, "hr": {}}


def _iv(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def _plain(v):
    """A tool argument as a plain short string. transcript.jsonl stores values as JSON text ("C:\\Repo...")."""
    if not isinstance(v, str) or len(v) >= 1024:
        return None
    if len(v) > 1 and v[0] == '"' and v[-1] == '"':
        try:
            d = json.loads(v)
            if isinstance(d, str):
                return d
        except ValueError:
            return None
    return v


def parse_file(path, cid, source):
    """Stream one transcript and return counts only."""
    days = {}
    first = last = prev = None
    votes = {}
    n = 0

    def tick(ts):
        nonlocal prev, first, last
        first = ts if first is None or ts < first else first
        last = ts if last is None or ts > last else last
        if prev is not None and 0 < ts - prev <= GAP_SECS:
            days.setdefault(datetime.fromtimestamp(ts).strftime("%Y-%m-%d"), _new_day())["act"] += ts - prev
        prev = ts if prev is None or ts > prev else prev

    with open(path, "rb") as f:
        for raw in f:
            if len(raw) > HUGE_LINE:
                # too big to hold as an object: read only the timestamp and kind with regexes
                mt = re.search(rb'"created_at"\s*:\s*"([^"]+)"', raw[:8192]) or re.search(rb'"created_at"\s*:\s*"([^"]+)"', raw[-8192:])
                ts = parse_ts(mt.group(1).decode("ascii", "replace")) if mt else None
                if ts is None:
                    continue
                d = datetime.fromtimestamp(ts)
                day = days.setdefault(d.strftime("%Y-%m-%d"), _new_day())
                tick(ts)
                n += 1
                if b'"USER_INPUT"' in raw[:8192]:
                    day["u"] += 1
                    day["hu"][d.hour] += 1
                elif b'"PLANNER_RESPONSE"' in raw[:8192]:
                    day["a"] += 1
                continue
            try:
                o = json.loads(raw)
            except ValueError:
                continue  # partial last line (file being appended to) or garbage
            if not isinstance(o, dict):
                continue
            ts = parse_ts(o.get("created_at", o.get("timestamp")))
            if ts is None:
                continue
            n += 1
            d = datetime.fromtimestamp(ts)
            day = days.setdefault(d.strftime("%Y-%m-%d"), _new_day())
            tick(ts)
            typ = o.get("type")
            if typ == "USER_INPUT" or (o.get("source") == "USER_EXPLICIT" and typ is None):
                day["u"] += 1
                day["hu"][d.hour] += 1
                continue
            if typ != "PLANNER_RESPONSE":
                continue
            day["a"] += 1
            mdl = o.get("model")
            if isinstance(mdl, str) and mdl and not mdl.startswith("<"):
                t = day["models"].setdefault(mdl[:80], [0, 0, 0])
                vals = (_iv(o.get("input_tokens")), _iv(o.get("output_tokens")), _iv(o.get("cache_read_tokens")))
                h = day["hr"].setdefault(d.strftime("%Y-%m-%dT%H"), [0, 0, 0, 0])
                for i in range(3):
                    t[i] += vals[i]
                    h[i] += vals[i]
            tcs = o.get("tool_calls")
            if isinstance(tcs, list):
                for tc in tcs:
                    if not isinstance(tc, dict) or not isinstance(tc.get("name"), str):
                        continue
                    nm = tc["name"][:60]
                    day["tools"][nm] = day["tools"].get(nm, 0) + 1
                    if nm in SUBAGENT_TOOLS:
                        day["sub"] += 1
                    args = tc.get("args")
                    if isinstance(args, dict):
                        for k, v in args.items():
                            v = _plain(v)
                            if v and PATH_RE.match(v):
                                r = repo_of(v, tool=True)
                                if (not r and k == "Cwd" and "/.gemini" not in v.replace("\\", "/").lower()
                                        and not FILE_EXT_RE.search(v.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1])):
                                    r = workspace_repo(v)  # a working folder outside every workspace root counts by its last segment
                                if r:
                                    votes[r] = votes.get(r, 0) + 1
    return {"id": cid, "source": source, "days": days, "first": first, "last": last, "votes": votes, "events": n}


def parse_history(path):
    """history.jsonl -> [{ts, workspace, cid}] (the prompt text field is never read into the result)."""
    out = []
    with open(path, "rb") as f:
        for raw in f:
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(o, dict):
                continue
            ts = parse_ts(o.get("timestamp"))
            ws = o.get("workspace")
            cid = o.get("conversationId")
            out.append({"ts": ts, "workspace": ws if isinstance(ws, str) else "",
                        "cid": cid if isinstance(cid, str) else ""})
    return out


class AgyInsights:
    def __init__(self, root, ttl=60, max_age_days=MAX_AGE_DAYS):
        self.root, self.ttl, self.max_age_days = root, ttl, max_age_days
        self.want = max_age_days   # widest window any caller asked for (sticky; the default is the normal window)
        self.hi = max_age_days     # widest window listed so far: cached files inside it are kept, not evicted
        self.covered = 0           # widest window a finished scan has parsed
        self.cache = {}            # path -> (size, mtime_ns, result)
        self.hist = None           # (size, mtime_ns, rows)
        self.lock = threading.Lock()
        self.scan_lock = threading.Lock()
        self.scanning = False
        self.ready = False
        self.at = 0.0
        self.done = self.total = 0
        self.errors = 0
        self.last_scan_ms = 0

    def available(self):
        j = os.path.join
        return {"cli": os.path.isdir(j(self.root, "antigravity-cli")), "ide": os.path.isdir(j(self.root, "antigravity-ide")),
                "antigravity": os.path.isdir(j(self.root, "antigravity"))}

    def files(self, max_age_days=None):
        out = []
        cutoff = time.time() - (max_age_days or self.max_age_days) * 86400
        for folder, label in SOURCES:
            brain = os.path.join(self.root, folder, "brain")
            try:
                ids = os.listdir(brain)
            except OSError:
                continue
            for cid in ids:
                if not UUID_RE.match(cid):
                    continue
                logs = os.path.join(brain, cid, ".system_generated", "logs")
                for name in ("transcript_full.jsonl", "transcript.jsonl"):
                    p = os.path.join(logs, name)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    if st.st_size and st.st_mtime >= cutoff:
                        out.append((p, cid, label, st.st_size, st.st_mtime_ns))
                    break  # prefer transcript_full.jsonl; fall back to transcript.jsonl only if it is absent
        return out

    def scan(self, max_age_days=None):
        """Parse changed files inside the window only (default self.max_age_days); wider-window files parsed earlier stay cached."""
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
                live, errs = {x[0] for x in every}, 0
                for p, cid, label, size, mt in sorted(fl, key=lambda x: x[3]):
                    hit = self.cache.get(p)
                    if not (hit and hit[0] == size and hit[1] == mt):
                        try:
                            res = parse_file(p, cid, label)
                            with self.lock:
                                self.cache[p] = (size, mt, res)
                        except OSError:
                            errs += 1
                    self.done += 1
                hp = os.path.join(self.root, "antigravity-cli", "history.jsonl")
                try:
                    st = os.stat(hp)
                    if not (self.hist and self.hist[0] == st.st_size and self.hist[1] == st.st_mtime_ns):
                        rows = parse_history(hp)
                        with self.lock:
                            self.hist = (st.st_size, st.st_mtime_ns, rows)
                except OSError:
                    with self.lock:
                        self.hist = None
                with self.lock:
                    for p in [k for k in self.cache if k not in live]:
                        self.cache.pop(p, None)
                    self.errors = errs
                    self.ready = True
                    self.covered = max(self.covered, window)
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

    def touch(self, max_age_days=None):
        if max_age_days and max_age_days > self.want:
            self.want = max_age_days
        if not self.ready or time.time() - self.at >= self.ttl or self.covered < self.want:
            self.kick(max_age_days)

    def get(self, days=30, max_age_days=None):
        days = max(1, min(120, days))
        self.touch(max_age_days)
        return self.build(days, max_age_days=max_age_days)

    def hourly_tokens(self, days, today=None):
        """Per local hour token totals for the last `days` days, ascending, from the cache (no file reads). Same shape as
        SessionInsights.hourly_tokens; agy has no cache_creation or subagent token split, so those are 0."""
        days = max(1, min(400, days))
        today = today or datetime.now().date()
        kset = {(today - timedelta(days=i)).isoformat() for i in range(days)}
        ents, _ = self.entries()
        acc = {}
        for r in ents:
            for dk, d in r["days"].items():
                if dk not in kset:
                    continue
                for hk, t in d.get("hr", {}).items():
                    a = acc.setdefault(hk, [0, 0, 0])
                    for i in range(3):
                        a[i] += t[i]
        zero = {"input": 0, "output": 0, "cacheRead": 0, "cacheCreation": 0}
        return [{"hour": hk, "input": a[0], "output": a[1], "cacheRead": a[2], "cacheCreation": 0, "subagent": dict(zero)}
                for hk, a in sorted(acc.items())]

    # ---- conversation -> repo
    def resolve(self, entries, hist):
        """Return {path_or_id: (repo, parent, how)} using history ids, history time windows, then tool-path votes."""
        by_id, loose = {}, []
        for h in hist:
            r = workspace_repo(h["workspace"])
            if not r:
                continue
            if h["cid"]:
                by_id.setdefault(h["cid"], {})
                by_id[h["cid"]][r] = by_id[h["cid"]].get(r, 0) + 1
            elif h["ts"] is not None:
                loose.append((h["ts"], r))
        out = {}
        for r in entries:
            key = r["id"] + "|" + r["source"]
            pick = None
            if r["source"] == "agy-cli" and r["id"] in by_id:
                c = by_id[r["id"]]
                pick = (max(c, key=lambda k: c[k]), "history")
            elif r["source"] == "agy-cli" and r["first"] is not None:
                best = None
                for ts, rp in loose:
                    if r["first"] - MATCH_SLACK <= ts <= r["last"] + MATCH_SLACK:
                        dist = abs(ts - r["first"])
                        if best is None or dist < best[0]:
                            best = (dist, rp)
                if best:
                    pick = (best[1], "history-time")
            out[key] = (pick[0][0], pick[0][1], pick[1]) if pick else None
        # a CLI conversation with no typed prompt of its own that runs inside the time window of exactly one
        # history-mapped conversation is a subagent run: it inherits that conversation's workspace
        mapped = [r for r in entries if out[r["id"] + "|" + r["source"]] and r["source"] == "agy-cli"]
        for r in entries:
            key = r["id"] + "|" + r["source"]
            if out[key] or r["source"] != "agy-cli" or r["first"] is None or sum(d["u"] for d in r["days"].values()):
                continue
            par = [m for m in mapped if m is not r and m["first"] is not None and m["first"] <= r["first"] and r["last"] <= m["last"] + MATCH_SLACK]
            if len({out[m["id"] + "|" + m["source"]][:2] for m in par}) == 1:
                o = out[par[0]["id"] + "|" + par[0]["source"]]
                out[key] = (o[0], o[1], "history-parent")
        for r in entries:
            key = r["id"] + "|" + r["source"]
            if not out[key]:
                v = r["votes"]
                out[key] = (max(sorted(v), key=lambda k: v[k])[0], max(sorted(v), key=lambda k: v[k])[1], "tool-paths") if v else ("unknown", "", "none")
        return out

    def entries(self):
        with self.lock:
            return [v[2] for v in self.cache.values()], (self.hist[2] if self.hist else [])

    # ---- per-conversation rows within range (also used by repo-insights)
    def conv_rows(self, days, today=None):
        today = today or datetime.now().date()
        kset = {(today - timedelta(days=i)).isoformat() for i in range(days)}
        ents, hist = self.entries()
        mapping = self.resolve(ents, hist)
        rows = []
        for r in ents:
            u = a = tc = 0
            act = 0.0
            hit = False
            for dk, d in r["days"].items():
                if dk in kset and (d["u"] or d["a"]):
                    hit = True
                    u += d["u"]
                    a += d["a"]
                    act += d["act"]
                    tc += sum(d["tools"].values())
            if not hit:
                continue
            repo, parent, how = mapping[r["id"] + "|" + r["source"]]
            rows.append({"id": r["id"], "source": r["source"], "repo": repo, "parent": parent, "how": how,
                         "u": u, "a": a, "tc": tc, "act": act, "last": r["last"]})
        return rows

    def build(self, days, today=None, max_age_days=None):
        today = today or datetime.now().date()
        ents, hist = self.entries()
        with self.lock:
            status = "ready" if self.ready and self.covered >= (max_age_days or self.max_age_days) else "warming"
            done, total = self.done, self.total
        mapping = self.resolve(ents, hist)
        keys = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
        kset = set(keys)
        wk = {(today - timedelta(days=i)).isoformat(): (0 if i < 7 else 1) for i in range(14)}
        per_day = {k: {"date": k, "conversations": 0, "userTurns": 0, "assistantTurns": 0, "toolCalls": 0, "activeMinutes": 0.0} for k in keys}
        by_hour, by_wd = [0] * 24, [0] * 7
        repos, tools, models, srcs = {}, {}, {}, {}
        weeks = [{"c": 0, "u": 0, "act": 0.0}, {"c": 0, "u": 0, "act": 0.0}]
        tot = {"c": 0, "u": 0, "a": 0, "tc": 0, "sub": 0, "act": 0.0, "unk": 0}
        convs = []
        for r in ents:
            u = a = tc = 0
            act = 0.0
            in_range = False
            wk_hit = [False, False]
            for dk, d in r["days"].items():
                if dk in wk:
                    w = wk[dk]
                    weeks[w]["u"] += d["u"]
                    weeks[w]["act"] += d["act"]
                    if d["u"] or d["a"]:
                        wk_hit[w] = True
                if dk not in kset or not (d["u"] or d["a"]):
                    continue
                in_range = True
                pd = per_day[dk]
                n_tc = sum(d["tools"].values())
                pd["conversations"] += 1
                pd["userTurns"] += d["u"]
                pd["assistantTurns"] += d["a"]
                pd["toolCalls"] += n_tc
                pd["activeMinutes"] += d["act"] / 60
                u += d["u"]
                a += d["a"]
                tc += n_tc
                act += d["act"]
                by_wd[datetime.strptime(dk, "%Y-%m-%d").weekday()] += d["u"]
                for h in range(24):
                    by_hour[h] += d["hu"][h]
                for nm, c in d["tools"].items():
                    tools[nm] = tools.get(nm, 0) + c
                tot["sub"] += d["sub"]
                for mdl, t in d["models"].items():
                    m = models.setdefault(mdl, {"ids": set(), "i": 0, "o": 0, "c": 0})
                    m["ids"].add(r["id"] + r["source"])
                    m["i"] += t[0]
                    m["o"] += t[1]
                    m["c"] += t[2]
            for i in (0, 1):
                if wk_hit[i]:
                    weeks[i]["c"] += 1
            if not in_range:
                continue
            repo, parent, how = mapping[r["id"] + "|" + r["source"]]
            tot["c"] += 1
            tot["u"] += u
            tot["a"] += a
            tot["tc"] += tc
            tot["act"] += act
            if repo == "unknown":
                tot["unk"] += 1
            rp = repos.setdefault(repo, {"repo": repo, "parent": parent, "conversations": 0, "userTurns": 0, "toolCalls": 0, "act": 0.0, "last": None})
            rp["conversations"] += 1
            rp["userTurns"] += u
            rp["toolCalls"] += tc
            rp["act"] += act
            rp["last"] = max(rp["last"] or 0, r["last"] or 0) or None
            s = srcs.setdefault(r["source"], {"source": r["source"], "conversations": 0, "first": None, "last": None})
            s["conversations"] += 1
            s["first"] = min(x for x in (s["first"], r["first"]) if x is not None) if (s["first"] is not None or r["first"] is not None) else None
            s["last"] = max(x for x in (s["last"], r["last"]) if x is not None) if (s["last"] is not None or r["last"] is not None) else None
            convs.append({"id": r["id"][:8], "source": r["source"], "repo": repo, "turns": u,
                          "activeMinutes": round(act / 60, 1), "lastActivity": iso(r["last"])})
        for pd in per_day.values():
            pd["activeMinutes"] = round(pd["activeMinutes"], 1)
        wrow = lambda w: {"conversations": w["c"], "userTurns": w["u"], "activeMinutes": round(w["act"] / 60, 1)}
        by_repo = sorted(repos.values(), key=lambda p: (-p["userTurns"], -p["conversations"], p["repo"]))
        return {
            "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "days": days,
            "status": status,
            "progress": {"done": done, "total": total},
            "available": self.available(),
            "estimate": "Active time sums gaps of up to 30 minutes between events; longer gaps count as idle.",
            "totals": {"conversations": tot["c"], "userTurns": tot["u"], "assistantTurns": tot["a"], "toolCalls": tot["tc"],
                       "subagents": tot["sub"], "estActiveMinutes": round(tot["act"] / 60, 1), "unmappedConversations": tot["unk"]},
            "perDay": [per_day[k] for k in keys],
            "byHour": by_hour,
            "byWeekday": by_wd,
            "byRepo": [{"repo": p["repo"], "parent": p["parent"], "conversations": p["conversations"], "userTurns": p["userTurns"],
                        "toolCalls": p["toolCalls"], "estActiveMinutes": round(p["act"] / 60, 1), "lastActivity": iso(p["last"])}
                       for p in by_repo[:12]],
            "tools": [{"name": k, "count": v} for k, v in sorted(tools.items(), key=lambda kv: (-kv[1], kv[0]))[:12]],
            "models": sorted(({"model": k, "conversations": len(m["ids"]), "inputTokens": m["i"], "outputTokens": m["o"], "cacheReadTokens": m["c"]}
                              for k, m in models.items()), key=lambda m: -(m["inputTokens"] + m["outputTokens"] + m["cacheReadTokens"])),
            "sources": [{"source": s["source"], "conversations": s["conversations"], "firstActivity": iso(s["first"]), "lastActivity": iso(s["last"])}
                        for s in sorted(srcs.values(), key=lambda s: s["source"])],
            "longest": sorted(convs, key=lambda s: (-s["activeMinutes"], -s["turns"]))[:5],
            "weekOverWeek": {"thisWeek": wrow(weeks[0]), "lastWeek": wrow(weeks[1])},
        }


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else None


def repo_insights(claude, agy, days):
    """Merge Claude sessions and agy conversations by repo. `claude` is a SessionInsights, `agy` an AgyInsights."""
    days = max(1, min(120, days))
    claude.touch() if hasattr(claude, "touch") else None
    agy.touch()
    rows = {}

    def slot(name, parent=""):
        k = name.lower()
        r = rows.get(k)
        if not r:
            r = rows[k] = {"repo": name, "parent": parent, "claude": {"sessions": 0, "userTurns": 0, "estActiveMinutes": 0.0},
                           "agy": {"conversations": 0, "userTurns": 0, "estActiveMinutes": 0.0}, "last": 0.0}
        return r

    for s in claude.session_rows(days):
        r = slot(claude_repo(s["projectDir"]))
        r["claude"]["sessions"] += 1
        r["claude"]["userTurns"] += s["u"]
        r["claude"]["estActiveMinutes"] += s["act"] / 60
        r["last"] = max(r["last"], s["last"] or 0)
    for s in agy.conv_rows(days):
        r = slot(s["repo"] if s["repo"] != "unknown" else "other", s["parent"])
        if not r["parent"]:
            r["parent"] = s["parent"]
        r["agy"]["conversations"] += 1
        r["agy"]["userTurns"] += s["u"]
        r["agy"]["estActiveMinutes"] += s["act"] / 60
        r["last"] = max(r["last"], s["last"] or 0)
    out = []
    for r in rows.values():
        r["claude"]["estActiveMinutes"] = round(r["claude"]["estActiveMinutes"], 1)
        r["agy"]["estActiveMinutes"] = round(r["agy"]["estActiveMinutes"], 1)
        out.append({"repo": r["repo"], "parent": r["parent"], "claude": r["claude"], "agy": r["agy"], "lastActivity": iso(r["last"])})
    out.sort(key=lambda r: (-(r["claude"]["userTurns"] + r["agy"]["userTurns"]), r["repo"]))
    ready = bool(getattr(claude, "ready", True)) and agy.ready
    return {"generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"), "days": days,
            "status": "ready" if ready else "warming", "repos": out[:20],
            "totals": {"claude": {"sessions": sum(r["claude"]["sessions"] for r in out), "userTurns": sum(r["claude"]["userTurns"] for r in out)},
                       "agy": {"conversations": sum(r["agy"]["conversations"] for r in out), "userTurns": sum(r["agy"]["userTurns"] for r in out)}},
            "estimate": "Active time sums gaps of up to 30 minutes between events; longer gaps count as idle."}
