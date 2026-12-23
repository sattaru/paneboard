"""Antigravity (agy) conversations for the Paneboard Sessions page. Stdlib only, read-only.

Reads ONLY (under ~/.gemini):
  antigravity-cli/history.jsonl                                   (prompt text, timestamp, workspace, conversationId)
  <source>/brain/<uuid>/.system_generated/logs/transcript_full.jsonl, else transcript.jsonl
  antigravity-cli/log/cli-*.log    (bounded tail of recently written logs; only the conversation id and step number of
                                    agy's "updatePendingApprovalsQueue" lines are kept, every other byte is discarded)
for <source> in antigravity-cli, antigravity-ide, antigravity. The *.db / *.db-wal / *.db-shm files, chunks/, images
and every other file are never opened. Nothing is ever written, and agy is never run.

Text that leaves this module (first prompt, turn text, tool summaries) goes through the redactor passed in by serve.py.
Tool outputs are never returned: only a marker with the output size.
"""
import json
import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone

from . import agy_insights as ai

SOURCE_FOLDERS = {label: folder for folder, label in ai.SOURCES}   # 'agy-cli' -> 'antigravity-cli'
SOURCE_IDS = tuple(SOURCE_FOLDERS)                                  # the allowlist for &source=
SID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
TRANSCRIPTS = ("transcript_full.jsonl", "transcript.jsonl")
HEAD_BYTES = 96 * 1024
TAIL_BYTES = 8 * 1024
HUGE = 2 * 1024 * 1024
TURN_CAP = 400
TURN_TEXT = 4000
TOOL_SUMMARY = 200
TOOLS_PER_TURN = 60
RX_KIND = re.compile(rb'"type"\s*:\s*"(USER_INPUT|PLANNER_RESPONSE)"')
RX_CREATED = re.compile(rb'"created_at"\s*:\s*"([^"]+)"')
# agy writes one line when a tool call starts waiting for the user's approval and one when it leaves the queue
# (approved, denied or timed out), e.g. "updatePendingApprovalsQueue: added to queue and marked seen: <cid> step 271"
# and "updatePendingApprovalsQueue: adding to removed list: <cid> step 271".
RX_APPROVAL = re.compile(rb"updatePendingApprovalsQueue: (added to queue|adding to removed list)[^:\r\n]*: "
                         rb"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}) step (\d+)")
# Newer agy builds ask for a tool permission through the tool-confirmation manager instead of the queue above:
# 'Surfacing tool confirmation: "Bash" at step 977' opens it (no conversation id on that line); the answer is logged as
# "Responding to tool confirmation: convID=<cid>, stepIdx=977, approved=..." and "Tool confirmation for conversation <cid> step 977".
# One agy process writes one log, so an open step belongs to the conversation that log mentioned last.
_CID = rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
RX_CONFIRM = re.compile(
    rb'(?:Surfacing tool confirmation: "[^"\r\n]{0,80}" at step (?P<open>\d+))'
    rb"|(?:Responding to tool confirmation: convID=(?P<rc>" + _CID + rb"), stepIdx=(?P<rs>\d+))"
    rb"|(?:Tool confirmation for conversation (?P<dc>" + _CID + rb") step (?P<ds>\d+))"
    rb"|(?:Starting conversation update stream for (?P<sc>" + _CID + rb"))")
LOG_TAIL = 512 * 1024
LOG_FRESH_SECS = 900       # a log not written for 15 min belongs to an exited agy process: its open entries are stale
SUMMARY_KEYS = ("CommandLine", "Command", "AbsolutePath", "TargetFile", "FilePath", "Path", "SearchPath", "DirectoryPath",
                "Query", "Pattern", "SearchTerm", "Url", "URL", "Cwd", "Prompt", "TaskName", "toolSummary", "toolAction")


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds") if ts else ""


_RX_DROP = re.compile(r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?(?:</\1>|\Z)", re.S | re.I)
_RX_REQ = re.compile(r"</?USER_REQUEST>", re.I)


def clean_user_text(text):
    """Display only: unwrap <USER_REQUEST>, drop <ADDITIONAL_METADATA> and <USER_SETTINGS_CHANGE> blocks (an unclosed
    block is dropped to the end). Empty result -> placeholder. Redaction is applied by the caller afterwards."""
    t = _RX_REQ.sub("", _RX_DROP.sub("", text if isinstance(text, str) else "")).strip()
    return t or "(no prompt text)"


def human_size(n):
    return "%d B" % n if n < 1024 else "%.1f KB" % (n / 1024) if n < 1048576 else "%.1f MB" % (n / 1048576)


def tool_summary(args):
    """A short one-line description of a tool call's arguments (plain text, redacted and clipped by the caller)."""
    if not isinstance(args, dict):
        return ""
    for k in SUMMARY_KEYS:
        v = ai._plain(args.get(k))
        if isinstance(v, str) and v.strip():
            return re.sub(r"\s+", " ", v[:600])
    for k, v in args.items():
        v = ai._plain(v)
        if isinstance(v, str) and v.strip():
            return re.sub(r"\s+", " ", v[:600])
    return ""


class AgySessions:
    def __init__(self, root, safe_text, insights=None, active_secs=120):
        self.root, self.safe, self.insights, self.active_secs = root, safe_text, insights, active_secs
        self._hist = None          # (size, mtime_ns, rows)
        self._lock = threading.Lock()
        self._head = {}            # path -> (size, result)
        self._approvals = {}       # log path -> (size, mtime_ns, frozenset of cids)

    # ---------------------------------------------------------------- files
    def brain(self, source):
        return os.path.join(self.root, SOURCE_FOLDERS[source], "brain")

    def transcript_path(self, source, cid):
        """The transcript file for a conversation, or None. cid and source are validated here as well."""
        if source not in SOURCE_FOLDERS or not isinstance(cid, str) or not SID_RE.match(cid):
            return None
        brain = os.path.realpath(self.brain(source))
        logs = os.path.join(brain, cid, ".system_generated", "logs")
        for name in TRANSCRIPTS:
            p = os.path.realpath(os.path.join(logs, name))
            if not p.startswith(brain + os.sep):
                return None
            if os.path.isfile(p):
                return p
        return None

    def history(self):
        """history.jsonl rows [{ts, display, workspace, cid}], cached on (size, mtime)."""
        hp = os.path.join(self.root, "antigravity-cli", "history.jsonl")
        try:
            st = os.stat(hp)
        except OSError:
            return []
        with self._lock:
            h = self._hist
            if h and h[0] == st.st_size and h[1] == st.st_mtime_ns:
                return h[2]
        rows = []
        try:
            with open(hp, "rb") as f:
                for raw in f:
                    try:
                        o = json.loads(raw)
                    except ValueError:
                        continue  # partial last line
                    if not isinstance(o, dict):
                        continue
                    ws, cid, dp = o.get("workspace"), o.get("conversationId"), o.get("display")
                    rows.append({"ts": ai.parse_ts(o.get("timestamp")), "display": dp if isinstance(dp, str) else "",
                                 "workspace": ws if isinstance(ws, str) else "", "cid": cid if isinstance(cid, str) else ""})
        except OSError:
            with self._lock:
                return self._hist[2] if self._hist else []
        with self._lock:
            self._hist = (st.st_size, st.st_mtime_ns, rows)
        return rows

    @staticmethod
    def _open_confirmations(data):
        """Conversation ids that have a tool-confirmation prompt open in this log tail (see RX_CONFIRM).

        Each surfaced step records the active stream conversation and sequence number at the moment it appeared:
        - Responding/completing a step only closes an open entry that matches that conversation (or has none yet),
          preventing two conversations sharing a step number from cancelling each other.
        - Attribution prefers the conversation whose answered step is closest below `n`, unless a newer
          `Starting conversation update stream` explicitly switched to a different conversation after that answer."""
        open_entries = []  # list of (step, stream_cid_at_open, stream_seq_at_open, open_seq)
        last_step = {}     # cid -> (max_step, seq)
        stream_cid, stream_seq, seq = None, 0, 0
        for m in RX_CONFIRM.finditer(data):
            seq += 1
            if m.group("open") is not None:
                n = int(m.group("open"))
                # Avoid duplicate open entries for the exact same (step, stream_cid)
                if not any(e[0] == n and e[1] == stream_cid for e in open_entries):
                    open_entries.append((n, stream_cid, stream_seq, seq))
            elif m.group("rc") is not None or m.group("dc") is not None:
                cid = (m.group("rc") or m.group("dc")).decode("ascii")
                n = int(m.group("rs") or m.group("ds"))
                # Prefer removing an open entry for (n, cid), else an unattributed/single matching step n
                idx = next((i for i, e in enumerate(open_entries) if e[0] == n and e[1] == cid), None)
                if idx is None:
                    idx = next((i for i, e in enumerate(open_entries) if e[0] == n and (e[1] is None or e[1] not in last_step)), None)
                if idx is not None:
                    open_entries.pop(idx)
                prev = last_step.get(cid)
                if prev is None or n >= prev[0]:
                    last_step[cid] = (n, seq)
            else:
                stream_cid = m.group("sc").decode("ascii")
                stream_seq = seq
        out = set()
        for n, sc, s_seq, _o_seq in open_entries:
            best = None
            for cid, (k, sq) in last_step.items():
                if k < n and (best is None or (k, sq) > best[0]):
                    best = ((k, sq), cid)
            if best:
                best_sq, best_cid = best[0][1], best[1]
                # If a different conversation explicitly started streaming AFTER best_cid's last answer,
                # attribute this newly surfaced step to the active stream conversation instead of best_cid.
                if sc and sc != best_cid and s_seq > best_sq:
                    out.add(sc)
                else:
                    out.add(best_cid)
            elif sc:
                out.add(sc)
            elif stream_cid:
                out.add(stream_cid)
        return out

    def pending_approvals(self, now=None):
        """Conversation ids with a tool call waiting for the user's approval, from agy's own CLI logs.

        Reads only the last LOG_TAIL bytes of cli-*.log files written in the last LOG_FRESH_SECS. Keeps only the
        (conversation id, step) pairs of RX_APPROVAL lines: an "added" pair stays open until its "removed" line."""
        d = os.path.join(self.root, "antigravity-cli", "log")
        now = time.time() if now is None else now
        try:
            names = os.listdir(d)
        except OSError:
            return set()
        out = set()
        fresh_paths = set()
        for name in names:
            if not (name.startswith("cli-") and name.endswith(".log")):
                continue
            p = os.path.join(d, name)
            try:
                if os.path.islink(p):
                    continue
                st = os.stat(p)
            except OSError:
                continue
            if not os.path.isfile(p) or now - st.st_mtime > LOG_FRESH_SECS:
                continue
            fresh_paths.add(p)
            with self._lock:
                c = self._approvals.get(p)
            if c and c[0] == st.st_size and c[1] == st.st_mtime_ns:
                out |= c[2]
                continue
            try:
                with open(p, "rb") as f:
                    f.seek(max(0, st.st_size - LOG_TAIL))
                    data = f.read(LOG_TAIL)
            except OSError:
                continue
            open_steps = set()
            for m in RX_APPROVAL.finditer(data):
                key = (m.group(2).decode("ascii"), int(m.group(3)))
                if m.group(1) == b"added to queue":
                    open_steps.add(key)
                else:
                    open_steps.discard(key)
            ids = set(k[0] for k in open_steps)
            ids |= self._open_confirmations(data)
            ids = frozenset(ids)
            with self._lock:
                self._approvals[p] = (st.st_size, st.st_mtime_ns, ids)
            out |= ids
        with self._lock:
            if len(self._approvals) > len(fresh_paths):
                self._approvals = {p: v for p, v in self._approvals.items() if p in fresh_paths}
        return out

    # ---------------------------------------------------------------- list
    def _head_info(self, path, size):
        with self._lock:
            c = self._head.get(path)
        if c and c[0] == size:
            return c[1]
        res = {"started": None, "prompt": "", "count": 0, "sample": 0}
        with open(path, "rb") as f:
            data = f.read(HEAD_BYTES)
            res["sample"] = len(data)
            res["count"] = len(RX_KIND.findall(data))
            lines = data.split(b"\n")
            complete = len(data) >= size or data.endswith(b"\n")
            for i, raw in enumerate(lines):
                if not raw.strip() or (i == len(lines) - 1 and not complete):
                    continue
                if len(raw) > HUGE:
                    continue
                try:
                    o = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(o, dict):
                    continue
                if res["started"] is None:
                    res["started"] = ai.parse_ts(o.get("created_at", o.get("timestamp")))
                if not res["prompt"] and o.get("type") == "USER_INPUT" and isinstance(o.get("content"), str):
                    res["prompt"] = o["content"]
                if res["started"] is not None and res["prompt"]:
                    break
        with self._lock:
            if len(self._head) >= 500:
                for old in list(self._head)[:100]:
                    self._head.pop(old, None)
            self._head[path] = (size, res)
        return res

    def list_rows(self):
        hist = self.history()
        by_cid = {}
        for h in hist:
            if h["cid"]:
                by_cid.setdefault(h["cid"], []).append(h)
        mapping = {}
        if self.insights is not None and getattr(self.insights, "ready", False):
            try:
                ents, hh = self.insights.entries()
                mapping = self.insights.resolve(ents, hh)
            except Exception:  # noqa: BLE001
                mapping = {}
        try:
            approvals = self.pending_approvals()
        except Exception:  # noqa: BLE001  a log problem must never hide the session list
            approvals = set()
        out = []
        for source in SOURCE_IDS:
            try:
                ids = os.listdir(self.brain(source))
            except OSError:
                continue
            for cid in ids:
                path = self.transcript_path(source, cid)
                if not path:
                    continue
                try:
                    st = os.stat(path)
                    if not st.st_size:
                        continue
                    head = self._head_info(path, st.st_size)
                except OSError:
                    continue
                hs = sorted(by_cid.get(cid, []), key=lambda h: h["ts"] or 0)
                ws = next((h["workspace"] for h in hs if h["workspace"]), "")
                repo = None
                m = mapping.get(cid + "|" + source)
                if m and m[0] != "unknown":
                    repo = m[0]
                if not repo and ws:
                    r = ai.workspace_repo(ws)
                    repo = r[0] if r else None
                prompt = hs[0]["display"] if hs and hs[0]["display"] else head["prompt"]
                sample = head["sample"]
                est = head["count"] if sample >= st.st_size else head["count"] * st.st_size / max(1, sample)
                if source == "agy-cli" and not head["prompt"]:
                    est += len(hs)          # typed prompts only in history.jsonl (the transcript has no USER_INPUT)
                started = head["started"] or (hs[0]["ts"] if hs else None) or st.st_mtime
                out.append({
                    "id": cid, "source": source, "project": repo or "unknown", "projectDir": "", "workspace": ws, "cwd": ws,
                    "gitBranch": "", "firstPrompt": self.safe(re.sub(r"\s+", " ", clean_user_text(prompt)), 160), "title": "",
                    "lastActivity": iso(st.st_mtime), "startedAt": iso(started), "sizeBytes": st.st_size,
                    "messageCount": int(round(est)), "active": (time.time() - st.st_mtime) <= self.active_secs,
                    "awaitingApproval": source == "agy-cli" and cid in approvals,
                })
        self._rows = {(r["source"], r["id"]): r for r in out}
        return out

    # ---------------------------------------------------------------- detail
    def read_transcript(self, path, source, cid):
        turns = deque(maxlen=TURN_CAP)
        total = 0
        saw_user = False
        model = ""
        with open(path, "rb") as f:
            while True:
                raw = f.readline(HUGE + 1)       # bounded read: a giant line never sits in memory whole
                if not raw:
                    break
                if len(raw) > HUGE and not raw.endswith(b"\n"):
                    while True:                  # discard the rest of the giant line in bounded chunks
                        rest = f.readline(1 << 20)
                        if not rest or rest.endswith(b"\n"):
                            break
                if not raw.strip():
                    continue
                if len(raw) > HUGE:
                    mk, mt = RX_KIND.search(raw[:8192]), RX_CREATED.search(raw[:8192])
                    ts = ai.parse_ts(mt.group(1).decode("ascii", "replace")) if mt else None
                    if mk and mk.group(1) == b"USER_INPUT":
                        total += 1
                        turns.append({"role": "user", "ts": iso(ts), "_text": ["[very large message omitted]"], "tools": []})
                        saw_user = True
                    elif turns and turns[-1]["role"] == "assistant":
                        turns[-1]["tools"].append({"name": "tool result", "summary": human_size(len(raw))})
                    continue
                try:
                    o = json.loads(raw)
                except ValueError:
                    continue  # partial last line (live write) or garbage
                if not isinstance(o, dict):
                    continue
                typ = o.get("type")
                ts = iso(ai.parse_ts(o.get("created_at", o.get("timestamp"))))
                if typ == "USER_INPUT":
                    t = o.get("content")
                    t = t.strip() if isinstance(t, str) else ""
                    if t:
                        total += 1
                        saw_user = True
                        turns.append({"role": "user", "ts": ts, "_text": [t], "tools": []})
                    continue
                if typ == "PLANNER_RESPONSE":
                    mdl = o.get("model")
                    tmodel = ""
                    if isinstance(mdl, str) and mdl and not mdl.startswith("<"):
                        model = tmodel = mdl[:80]
                    text = o.get("content") if isinstance(o.get("content"), str) else ""
                    tools = []
                    tcs = o.get("tool_calls")
                    for tc in tcs if isinstance(tcs, list) else []:
                        if isinstance(tc, dict) and isinstance(tc.get("name"), str):
                            tools.append({"name": tc["name"][:60], "summary": tool_summary(tc.get("args"))})
                    if not text.strip() and not tools:
                        continue
                    if turns and turns[-1]["role"] == "assistant":
                        if text.strip():
                            turns[-1]["_text"].append(text.strip())
                        turns[-1]["tools"].extend(tools)
                    else:
                        total += 1
                        turns.append({"role": "assistant", "ts": ts, "_text": [text.strip()] if text.strip() else [], "tools": tools,
                                      "model": tmodel})
                    continue
                if typ in ("CONVERSATION_HISTORY", "KNOWLEDGE_ARTIFACTS", "EPHEMERAL_MESSAGE"):
                    continue
                # any other step is a tool result or system step: marker only, never the content
                if turns and turns[-1]["role"] == "assistant":
                    c = o.get("content")
                    n = len(c) if isinstance(c, str) else len(json.dumps(c)) if c is not None else 0
                    label = (str(typ or "step").lower().replace("_", " "))[:40]
                    turns[-1]["tools"].append({"name": "tool result" if typ in ("GENERIC", None) else label,
                                               "summary": human_size(n) + (" (error)" if o.get("error") else "")})
        out = [dict(t) for t in turns]
        if source == "agy-cli" and not saw_user:
            for h in self.history():
                if h["cid"] == cid and h["display"].strip():
                    total += 1
                    out.append({"role": "user", "ts": iso(h["ts"]), "_text": [h["display"].strip()], "tools": []})
            out.sort(key=lambda t: t["ts"] or "")
            out = out[-TURN_CAP:]
        res = []
        for tr in out:
            extra = max(0, len(tr["tools"]) - TOOLS_PER_TURN)
            tools = [{"name": x["name"], "summary": self.safe(x["summary"], TOOL_SUMMARY)} for x in tr["tools"][:TOOLS_PER_TURN]]
            if extra:
                tools.append({"name": "+%d more" % extra, "summary": ""})
            body = "\n\n".join(tr["_text"]).strip()
            if tr["role"] == "user":
                body = clean_user_text(body)
            row = {"role": tr["role"], "ts": tr["ts"], "text": self.safe(body, TURN_TEXT), "tools": tools}
            if tr.get("model"):
                row["model"] = tr["model"]
            res.append(row)
        return res, total, model

    def detail(self, source, cid):
        """(status, payload). Strict validation: source allowlist, uuid pattern, resolved path inside the brain folder."""
        if source not in SOURCE_FOLDERS:
            return 400, {"error": "unknown source"}
        if not isinstance(cid, str) or not SID_RE.match(cid):
            return 400, {"error": "bad session id"}
        path = self.transcript_path(source, cid)
        if not path:
            return 404, {"error": "session not found"}
        t0 = time.time()
        turns, total, model = self.read_transcript(path, source, cid)
        meta = None
        try:
            meta = dict((getattr(self, "_rows", {}) or {}).get((source, cid)) or {})
            if not meta:
                meta = next((r for r in self.list_rows() if r["id"] == cid and r["source"] == source), {})
        except Exception:  # noqa: BLE001
            meta = {}
        meta.pop("firstPrompt", None)
        meta["model"] = model
        return 200, {"session": meta, "turns": turns, "totalTurns": total, "truncated": total > len(turns),
                     "elapsedMs": int((time.time() - t0) * 1000)}
