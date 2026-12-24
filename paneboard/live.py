"""Live view data: what every recent session is doing right now. Stdlib only, read-only.

Reads the tail of Claude Code transcripts changed in the last 24 hours (plus the last few minutes of their subagent
files) and the agy session list. Titles and snippets pass through the server's redactor before leaving.
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from . import pathcheck
from . import repo_identity
from . import safety
from .stop_reason import classify as classify_stop, looks_like_error_reply

WINDOW_SECS = 24 * 3600
WORKING_SECS = 90
RATE_SECS = 60
TAIL_BYTES = 384 * 1024
MAX_SESSIONS = 60
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
REPLY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{7,200}$")
GROK_DESKTOP_SOURCES = ("grok-build", "cursor", "cursor-build", "cursor-bot")
REPLY_SOURCE_LABEL = {
    "claude": "Claude",
    "grok-build": "Grok Build",
    "cursor": "Cursor",
    "cursor-build": "Cursor Build",
    "cursor-bot": "Cursor Bot",
    "codex": "Codex",
}
FILE_KEYS = ("file_path", "notebook_path")
AGY_FILE_KEYS = (
    "Path", "FilePath", "TargetFile", "AbsolutePath", "ScriptPath",
    "path", "file_path", "target_file", "absolute_path", "notebook_path",
)
AGY_SOURCE_FOLDERS = {
    "agy-cli": "antigravity-cli",
    "agy-ide": "antigravity-ide",
    "antigravity": "antigravity",
}
AGY_SUBAGENT_TOOLS = frozenset(("invoke_subagent", "start_subagent", "browser_subagent", "Agent", "Task"))
AGY_META_TYPES = frozenset(("SYSTEM_MESSAGE", "CONVERSATION_HISTORY", "KNOWLEDGE_ARTIFACTS", "EPHEMERAL_MESSAGE"))
AGY_RUNNING_STATUSES = frozenset(("RUNNING", "IN_PROGRESS", "PENDING"))
AGY_ASKING_TOOLS = frozenset(("ask_question",))   # its result step is written only after the user answers
ASKING_TOOLS = ("AskUserQuestion", "ExitPlanMode")
WAITING_RE = re.compile(
    r"(?:"
    r"waiting\s+on\s+you|"
    r"waiting\s+for\s+(?:your|you)|"
    r"need\s+your\s+(?:answer|answers|approval|input|information|decision|choice|confirm|go-ahead)|"
    r"reply\s+[\"']|"
    r"\bsay\s+[\"'](?:merge|push|yes|go|signed\s+in)[\"']|"
    r"tell\s+me\s+to\s+|"
    r"go\s+with\s+that|"
    r"which\s+one\s+would\s+you|"
    r"decisions?\s+(?:i\s+)?need\s+from\s+you|"
    r"i\s+need\s+(?:from\s+you|your\s+(?:call|decisions?))"
    r")",
    re.I,
)
# A heading that introduces a numbered list of things the user must decide. It can sit well above the end of the message.
DECISIONS_HDR_RE = re.compile(
    r"(?:decisions?|questions?)\s+(?:i\s+)?need\s+(?:from\s+you|your\s+(?:answers?|decisions?|input))|"
    r"need\s+your\s+(?:answers?|decisions?|input)|waiting\s+on\s+you",
    re.I,
)
_DECISION_LINE_RE = re.compile(r"^\s*(\d{1,2})[.)]\s+(\S.*)$")


def decision_items(text, limit=4, max_chars=700):
    """Numbered decisions under a 'Decisions I need from you' style heading, each with its indented follow-up lines."""
    raw = str(text or "")
    m = None
    for m in DECISIONS_HDR_RE.finditer(raw):
        pass
    if m is None:
        return []
    items = []
    cur = None
    for line in raw[m.end():].splitlines():
        dm = _DECISION_LINE_RE.match(line)
        if dm:
            if cur is not None:
                items.append(cur)
            cur = [dm.group(2).strip()]
            continue
        if cur is None:
            continue
        stripped = line.strip()
        if not stripped:
            items.append(cur)
            cur = None
            if len(items) >= limit:
                break
            continue
        if line[:1] in (" ", "\t") or stripped[:1] in ("-", "*", "\u2022"):
            cur.append(stripped)
        else:
            items.append(cur)
            cur = None
    if cur is not None:
        items.append(cur)
    out = []
    for it in items[:limit]:
        body = re.sub(r"\s+", " ", " ".join(it)).strip()
        if body:
            out.append(body[:max_chars])
    return out
UNFINISHED_RE = re.compile(
    r"(?:"
    r"not\s+committed\s+yet|"
    r"has\s+not\s+passed|"
    r"didn['’]t\s+finish|"
    r"haven['’]t\s+checked|"
    r"not\s+deployed\s+yet|"
    r"uncommitted\s+(?:change|work|file)"
    r")",
    re.I,
)


def _ts(s):
    if isinstance(s, bool) or s is None:
        return 0.0
    if isinstance(s, (int, float)):
        x = float(s)
        return x / 1000.0 if x > 1e11 else (x if x > 0 else 0.0)
    try:
        st = str(s).strip()
        if not st:
            return 0.0
        if re.match(r"^\d+(\.\d+)?$", st):
            x = float(st)
            return x / 1000.0 if x > 1e11 else x
        return datetime.fromisoformat(st.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return 0.0


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else 0


def _agy_plain(v):
    """Unwrap an agy tool argument string (transcript.jsonl stores string args as JSON-encoded strings)."""
    if not isinstance(v, str) or len(v) >= 2048:
        return None
    s = v.strip()
    if len(s) > 1 and s[0] == '"' and s[-1] == '"':
        try:
            d = json.loads(s)
            if isinstance(d, str):
                return d
        except ValueError:
            return None
    return v


def _prefer_compact_transcript(path):
    """Prefer sibling transcript.jsonl over transcript_full.jsonl for bounded tail reads when it is fresh and non-empty.

    transcript_full.jsonl embeds full tool outputs that can push recent PLANNER_RESPONSE events outside TAIL_BYTES,
    while transcript.jsonl keeps PLANNER_RESPONSE token counts, tool calls, and assistant text intact.
    """
    if not path or os.path.basename(path) != "transcript_full.jsonl":
        return path
    compact = os.path.join(os.path.dirname(path), "transcript.jsonl")
    try:
        st_full = os.stat(path)
        st_compact = os.stat(compact)
        if st_compact.st_size > 0 and st_compact.st_mtime >= st_full.st_mtime - 5:
            return compact
    except OSError:
        pass
    return path


def _result_error_text(results):
    """Tail of the text of failed tool_result blocks (raw; only ever classified, never shown)."""
    parts = []
    for b in results:
        if not b.get("is_error"):
            continue
        c = b.get("content")
        if isinstance(c, list):
            c = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and isinstance(x.get("text"), str))
        if isinstance(c, str):
            parts.append(c[-1500:])
    return "\n".join(parts)[-1500:]


def stop_reason_for(status, info):
    """Label for why a not-working session stopped, from its last reply or failed tool result. None if unknown."""
    if status == "working" or not isinstance(info, dict):
        return None
    last = info.get("last")
    text = info.get("err") if last == "tool_result" else info.get("text") if last == "reply" else ""
    if last == "reply" and not looks_like_error_reply(text):
        return None
    hit = classify_stop(text or "")
    return hit["label"] if hit else None


def parse_tail(path, size):
    """Events from the end of one transcript. Text is raw here; the caller redacts what it returns."""
    off = max(0, size - TAIL_BYTES)
    with open(path, "rb") as fh:
        fh.seek(off)
        lines = fh.read(TAIL_BYTES).split(b"\n")
    if off:
        lines = lines[1:]  # first line is cut
    out = {"branch": "", "cwd": "", "title": "", "prompt": "", "calls": [], "tokens": {}, "files": set(), "last": "", "text": "", "ask_questions": []}
    pending = {}  # tool_use id -> tool name, until its result shows up
    ask_pending = {}  # tool_use id -> list of structured AskUserQuestion dicts
    for raw in lines:
        try:
            o = json.loads(raw)
        except ValueError:
            continue  # blank line or a partial live write
        if not isinstance(o, dict):
            continue
        out["cwd"] = str(o.get("cwd") or "") or out["cwd"]
        out["branch"] = str(o.get("gitBranch") or "") or out["branch"]
        kind = o.get("type")
        if kind == "ai-title":
            out["title"] = str(o.get("aiTitle") or "") or out["title"]
            continue
        m = o.get("message")
        if kind not in ("user", "assistant") or not isinstance(m, dict) or o.get("isSidechain") or o.get("isMeta"):
            continue
        content = m.get("content")
        blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
        blocks = [b for b in blocks if isinstance(b, dict)]
        text = "\n".join(b["text"] for b in blocks if b.get("type") == "text" and isinstance(b.get("text"), str)).strip()
        if kind == "user":
            results = [b for b in blocks if b.get("type") == "tool_result"]
            for b in results:
                tid = b.get("tool_use_id")
                pending.pop(tid, None)
                ask_pending.pop(tid, None)
            if text.startswith("[Request interrupted"):
                pending.clear()
                ask_pending.clear()
                out["last"] = "interrupted"
            elif results:
                out["last"] = "tool_result"
                out["err"] = _result_error_text(results)
            elif text and not text.startswith("<"):
                pending.clear()
                ask_pending.clear()
                out["last"], out["prompt"] = "prompt", text
            continue
        out["err"] = ""
        ts = _ts(o.get("timestamp"))
        usage = m.get("usage")
        if isinstance(usage, dict):  # one message spans several lines; the id keeps it counted once
            out["tokens"][m.get("id") or o.get("uuid")] = (ts, sum(_int(usage.get(k)) for k in (
                "input_tokens", "output_tokens", "cache_creation_input_tokens")))
        for b in blocks:
            if b.get("type") != "tool_use":
                continue
            pending[b.get("id")] = str(b.get("name") or "")
            out["calls"].append(ts)
            inp = b.get("input")
            if isinstance(inp, dict):
                out["files"].update(inp[k] for k in FILE_KEYS if isinstance(inp.get(k), str))
                if b.get("name") == "AskUserQuestion":
                    qs = inp.get("questions")
                    if isinstance(qs, list) and qs:
                        parsed_qs = []
                        for qobj in qs[:4]:
                            if not isinstance(qobj, dict):
                                continue
                            qtxt = str(qobj.get("question") or "").strip()
                            opts = []
                            details = []
                            for op in (qobj.get("options") or [])[:6]:
                                if isinstance(op, dict) and op.get("label"):
                                    opts.append(str(op.get("label")).strip())
                                    details.append({
                                        "label": str(op.get("label")).strip(),
                                        "description": str(op.get("description") or "").strip(),
                                    })
                            if qtxt:
                                parsed_qs.append({
                                    "question": qtxt, "options": opts, "optionDetails": details,
                                    "header": str(qobj.get("header") or "").strip(),
                                    "multi": bool(qobj.get("multiSelect")),
                                })
                        if parsed_qs:
                            ask_pending[b.get("id")] = parsed_qs
                            text = text or parsed_qs[0]["question"]
            out["last"] = "tool_use"
        if text:
            out["text"] = text
            if out["last"] != "tool_use" or not pending:
                out["last"] = "reply"
    out["pending"] = sorted(set(pending.values()))
    out["ask_questions"] = [q for qs in ask_pending.values() for q in qs]
    return out


AGY_WAIT_KEYS = ("CommandLine", "Command", "AbsolutePath", "TargetFile", "FilePath", "Path", "Url", "URL", "Query", "Prompt", "toolSummary", "toolAction")


def _agy_wait_summary(args):
    """One short line that says what an agy tool call wants to do (raw here; the caller passes it through safe_text)."""
    if not isinstance(args, dict):
        return ""
    for k in AGY_WAIT_KEYS:
        v = _agy_plain(args.get(k))
        if isinstance(v, str) and v.strip():
            return re.sub(r"\s+", " ", v.strip())[:300]
    return ""


def parse_agy_tail(path, size):
    """Events from the bounded tail of one Antigravity (agy) transcript.jsonl (read-only).

    Token accounting matches usage_summary.py / agy_insights.py / Claude parse_tail:
    - Real usage tokens: input_tokens + output_tokens + cache_creation_input_tokens (excluding cache_read_tokens so
      cached context re-reads do not dwarf active billed tokens). Checks top-level fields first, then nested `usage`.
    - Fallback estimate when a PLANNER_RESPONSE omits usage token counts: int(round(chars / 4)) over assistant text
      plus serialized tool_calls (matching token_efficiency.py's chars/4 heuristic; minimum 1 if chars > 0).
    Text is raw here; the caller must pass displayed snippets through safe_text() before returning.
    """
    out = {
        "calls": [],
        "tokens": {},
        "files": set(),
        "pending": [],
        "wait": {},
        "recent_tools": [],
        "last_tool_ts": 0.0,
        "last": "",
        "text": "",
    }
    if not size or size <= 0:
        return out
    off = max(0, size - TAIL_BYTES)
    with open(path, "rb") as fh:
        fh.seek(off)
        lines = fh.read(TAIL_BYTES).split(b"\n")
    if off:
        lines = lines[1:]  # first line is cut
    pending = []
    wait_last = {}
    recent_tools = []
    last_tool_ts = 0.0
    for idx, raw in enumerate(lines):
        if not raw.strip():
            continue
        try:
            o = json.loads(raw)
        except ValueError:
            continue  # blank line, corrupt JSON, or partial live write
        if not isinstance(o, dict):
            continue
        typ = o.get("type")
        if typ in AGY_META_TYPES:
            continue
        ts = _ts(o.get("created_at") if o.get("created_at") is not None else o.get("timestamp"))
        if typ == "USER_INPUT" or (o.get("source") == "USER_EXPLICIT" and typ is None):
            pending.clear()
            recent_tools = []
            out["last"] = "prompt"
            continue
        if typ == "PLANNER_RESPONSE":
            # 1. Real usage tokens (input + output + cache_creation; cache_read excluded)
            tok = (
                _int(o.get("input_tokens"))
                + _int(o.get("output_tokens"))
                + _int(o.get("cache_creation_input_tokens"))
            )
            if tok == 0 and isinstance(o.get("usage"), dict):
                u = o["usage"]
                tok = (
                    (_int(u.get("input_tokens")) or _int(u.get("prompt_tokens")))
                    + (_int(u.get("output_tokens")) or _int(u.get("completion_tokens")))
                    + _int(u.get("cache_creation_input_tokens"))
                )
            txt = o.get("content").strip() if isinstance(o.get("content"), str) else ""
            tcs = o.get("tool_calls")
            # 2. Fallback estimate (chars / 4) when usage token fields are absent
            if tok == 0:
                chars = len(txt)
                if isinstance(tcs, list) and tcs:
                    try:
                        chars += len(json.dumps(tcs, ensure_ascii=False))
                    except (TypeError, ValueError):
                        pass
                if chars > 0:
                    tok = max(1, int(round(chars / 4.0)))
            if tok > 0:
                key = o.get("step_index")
                tok_key = ("step", key) if isinstance(key, int) and not isinstance(key, bool) else ("line", idx)
                out["tokens"][tok_key] = (ts, tok)
            turn_tools = []
            wait_now = {}
            if isinstance(tcs, list):
                for tc in tcs:
                    if not isinstance(tc, dict):
                        continue
                    raw_name = tc.get("name")
                    if not isinstance(raw_name, str) or not raw_name.strip():
                        continue
                    tname = raw_name.strip()[:60]
                    out["calls"].append(ts)
                    turn_tools.append(tname)
                    args = tc.get("args")
                    if not isinstance(args, dict):
                        args = tc.get("input") if isinstance(tc.get("input"), dict) else tc.get("arguments")
                    wait_now[tname] = _agy_wait_summary(args)
                    if isinstance(args, dict):
                        for k in AGY_FILE_KEYS:
                            pv = _agy_plain(args.get(k))
                            if pv:
                                cleaned = pv.strip().replace("\\", "/").rstrip("/")
                                if cleaned:
                                    out["files"].add(cleaned)
            if turn_tools:
                wait_last = {k: v for k, v in wait_now.items() if v}
                pending = list(turn_tools)
                recent_tools = list(dict.fromkeys(turn_tools))
                last_tool_ts = ts
                out["last"] = "tool_use"
            if txt:
                out["text"] = txt
                if not turn_tools:
                    pending.clear()
                    out["last"] = "reply"
            continue
        # Tool result / execution step (e.g., GENERIC, RUN_COMMAND, etc.)
        step_status = str(o.get("status") or "").upper()
        if step_status in AGY_RUNNING_STATUSES:
            out["last"] = "tool_use"
        else:
            if pending:
                pending.pop(0)
            out["last"] = "tool_result"
    out["pending"] = list(dict.fromkeys(pending))
    out["wait"] = {k: v for k, v in wait_last.items() if k in out["pending"]}
    out["recent_tools"] = recent_tools
    out["last_tool_ts"] = last_tool_ts
    return out


def _extra_bits(content):
    """Pull visible text and tool names out of a Grok, Cursor, Codex, or Gemini content value."""
    texts, tools = [], []
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                texts.append(part)
            elif isinstance(part, dict):
                if part.get("type") == "tool_use":
                    name = str(part.get("name") or "").strip()
                    if name:
                        tools.append(name)
                txt = part.get("text") or part.get("content")
                if isinstance(txt, str):
                    texts.append(txt)
    elif isinstance(content, dict):
        txt = content.get("text") or content.get("content")
        if isinstance(txt, str):
            texts.append(txt)
    return "\n".join(t for t in texts if t).strip(), tools


def _extra_turn(obj):
    """Return (role, text, tool_names) for one extra-tool transcript line, or (None, '', [])."""
    if not isinstance(obj, dict):
        return None, "", []
    role = obj.get("role")
    msg = obj.get("message") if isinstance(obj.get("message"), dict) else None
    if role in ("user", "assistant"):
        content = msg.get("content") if msg else obj.get("content")
        text, tools = _extra_bits(content)
        return role, text, tools
    if role in ("model",) or (msg and msg.get("role") in ("model", "assistant")):
        content = msg.get("content") if msg else obj.get("content")
        text, tools = _extra_bits(content)
        return "assistant", text, tools
    typ = obj.get("type")
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
    if typ == "response_item":
        prole = payload.get("role")
        if prole in ("user", "assistant"):
            text, tools = _extra_bits(payload.get("content"))
            return prole, text, tools
        if payload.get("type") in ("function_call", "tool_call"):
            name = str(payload.get("name") or "").strip()
            return "assistant", "", [name] if name else []
    if typ == "event_msg":
        pt = payload.get("type")
        if pt == "user_message":
            return "user", str(payload.get("message") or payload.get("text") or ""), []
        if pt == "agent_message":
            return "assistant", str(payload.get("message") or payload.get("text") or ""), []
    if typ in ("user", "assistant") and msg:
        text, tools = _extra_bits(msg.get("content"))
        return typ, text, tools
    return None, "", []


def parse_extra_tail(path, tail_bytes=TAIL_BYTES):
    """Parse the tail of a Grok, Codex, Cursor, Gemini, or Copilot transcript into a status_of() info dict.

    Returns {} when the file has no recognizable turns, so callers keep the age-only status.
    """
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > tail_bytes:
                fh.seek(size - tail_bytes)
                fh.readline()
            raw = fh.read()
    except OSError:
        return {}
    pending = []
    out = {"last": "", "text": "", "pending": [], "ask_questions": [], "recent_tools": []}
    saw = False
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        role, text, tools = _extra_turn(obj)
        if role not in ("user", "assistant"):
            continue
        saw = True
        if role == "user":
            pending = []
            out["last"] = "prompt"
            continue
        if tools:
            pending = list(tools)
            out["recent_tools"] = list(dict.fromkeys(tools))
            out["last"] = "tool_use"
            for name in tools:
                if name in ASKING_TOOLS:
                    out["ask_questions"].append({"question": text or name, "options": []})
        if text:
            out["text"] = text
            if not tools:
                pending = []
                out["last"] = "reply"
    if not saw or not out["last"]:
        return {}
    out["pending"] = list(dict.fromkeys(pending))
    return out


_QUOTE_REPLY_RE = re.compile(
    r"""\b(?:say|reply|type|respond|answer)\s+(?:\*\*)?["'“]([^"'”\n]{1,40})["'”](?:\*\*)?""",
    re.I,
)
_NUMBERED_ITEM_RE = re.compile(r"(?:^|\n|\s)(\d{1,2})\.\s+(.+?)(?=(?:\s+\d{1,2}\.\s+|\n|$))")
_MD_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")


def _strip_md(s):
    s = _MD_BOLD_RE.sub(r"\1", str(s or ""))
    s = re.sub(r"`([^`]+)`", r"\1", s)
    return re.sub(r"\s+", " ", s).strip()


def build_asks(info, safe_text):
    """Full structured questions for the UI: each question with its own short header, options and multi-select flag."""
    out = []
    if not (info.get("ask_questions") or []):
        for n, item in enumerate(decision_items(info.get("text")), 1):
            out.append({"question": safe_text(_strip_md(item), 700), "header": "Decision %d" % n, "multi": False, "options": []})
        return out
    for q in (info.get("ask_questions") or [])[:4]:
        if not isinstance(q, dict):
            continue
        question = safe_text(re.sub(r"[ \t]+", " ", str(q.get("question") or "")).strip(), 700)
        if not question:
            continue
        details = q.get("optionDetails")
        if not isinstance(details, list):
            details = [{"label": o, "description": ""} for o in (q.get("options") or [])]
        out.append({
            "question": question,
            "header": safe_text(str(q.get("header") or ""), 40),
            "multi": bool(q.get("multi")),
            "options": [
                {"label": safe_text(str(d.get("label") or ""), 100), "description": safe_text(str(d.get("description") or ""), 260)}
                for d in details[:6] if isinstance(d, dict) and d.get("label")
            ],
        })
    return out


def extract_questions(info, safe_text):
    """Extract concise questions needing user input and explicit quick-reply suggestions."""
    questions = []
    suggestions = []
    seen_q = set()
    seen_s = set()

    def add_q(raw):
        cleaned = safe_text(_strip_md(raw), 190)
        if not cleaned or len(cleaned) < 4:
            return
        key = cleaned.lower()
        if key in seen_q or len(questions) >= 4:
            return
        seen_q.add(key)
        questions.append(cleaned)

    def add_s(raw):
        cleaned = safe_text(_strip_md(raw), 40).strip(" .,;:")
        if not cleaned or len(cleaned) < 2:
            return
        key = cleaned.lower()
        if key in seen_s or key in ("yes", "no", "go do it", "more info") or len(suggestions) >= 4:
            return
        seen_s.add(key)
        suggestions.append(cleaned)

    # 1. Structured AskUserQuestion tool calls take top priority
    for qobj in (info.get("ask_questions") or []):
        add_q(qobj.get("question"))
        for opt in (qobj.get("options") or []):
            add_s(opt)
    if questions:
        return questions, suggestions

    # 1b. A numbered "Decisions I need from you" list in the reply text
    for n, item in enumerate(decision_items(info.get("text")), 1):
        add_q("%d. %s" % (n, item))
    if questions:
        return questions, suggestions

    # 2. Extract from assistant reply text
    tail = str(info.get("text") or "").strip()[-1500:]
    if not tail:
        return questions, suggestions

    for m in _QUOTE_REPLY_RE.finditer(tail):
        add_s(m.group(1))

    # 2a. Check for an explicit "Waiting on you" / "need your answers" block with numbered items
    sec_m = re.search(
        r"(?:waiting\s+on\s+you|need\s+your\s+(?:answer|answers|approval|input|confirm|go-ahead)|before\s+prod,\s+i\s+need\s+your\s+answers)[:*\s]*([\s\S]{10,900})$",
        tail,
        re.I,
    )
    if sec_m:
        sec_txt = sec_m.group(1)
        for nm in _NUMBERED_ITEM_RE.finditer(sec_txt):
            item = nm.group(2).strip()
            # Stop numbered item at "My suggestion:" or "Reply " trailing summary
            item = re.split(r"\b(?:My suggestion:|Reply\s+[\"'])", item, maxsplit=1, flags=re.I)[0].strip()
            if item:
                add_q("%s. %s" % (nm.group(1), item))

    # 2b. Extract direct question sentences ending with '?'
    flat = re.sub(r"\s+", " ", tail)
    for sent in re.split(r"(?<=[.?!])\s+", flat):
        st = sent.strip()
        if "?" in st and len(st) >= 8:
            # Skip if already captured inside a numbered item
            low = _strip_md(st).lower()
            if not any(low in q.lower() or q.lower() in low for q in questions):
                add_q(st)

    # 2c. Fallback: extract sentence matching WAITING_RE (e.g. "tell me to rerun the tests...")
    if not questions:
        for sent in re.split(r"(?<=[.?!])\s+", flat):
            st = sent.strip()
            if WAITING_RE.search(st):
                add_q(st)

    return questions, suggestions


def status_of(age, info, outcome=None):
    """working | needs_you | unfinished | dormant."""
    if any(n in ASKING_TOOLS for n in info["pending"]):
        return "needs_you"
    tail = (info["text"] or "").strip()[-400:]
    asks = tail.endswith("?") or bool(WAITING_RE.search(tail)) or bool(decision_items(info["text"] or ""))
    if age <= WORKING_SECS:
        if info["last"] == "reply" and asks:
            return "needs_you"
        return "working"
    if info["last"] == "reply":
        if asks:
            return "needs_you"
        if UNFINISHED_RE.search(tail):
            return "unfinished"
        if outcome in ("uncommitted", "unmerged"):
            return "unfinished"
        return "dormant"
    if info["last"] in ("tool_use", "tool_result", "prompt"):
        return "unfinished"
    if outcome in ("uncommitted", "unmerged"):
        return "unfinished"
    return "dormant"


def progress_of(status, outcome=None, commits=0):
    """Return (percent_or_None, short_stage_label) from real session status and cached git outcome."""
    if outcome == "done_prod":
        return 100, "Shipped to prod"
    if outcome == "done_dev":
        return 85, "In dev"
    if outcome == "unmerged":
        if status == "needs_you":
            return 80, "Waiting on you · unmerged"
        return 75, "Committed · not merged"
    if outcome == "uncommitted":
        if status == "needs_you":
            return 85, "Waiting on you · uncommitted"
        return 70, "Uncommitted changes"
    if status == "needs_you":
        return 85, "Waiting on you"
    if status == "unfinished":
        return 60, "Needs follow-up"
    if status == "working":
        return 50, "In progress"
    if commits and commits > 0:
        return 100, "Committed"
    return None, ""


_orig_cache = {}
_orig_cache_lock = threading.Lock()


def _original_repo_name(cwd):
    """Name of the ORIGINAL repo when `cwd` is inside a linked worktree, else '' (cached 30 s, read-only)."""
    key = str(cwd or "")
    if not key or not os.path.isabs(key):
        return ""
    now = time.monotonic()
    with _orig_cache_lock:
        hit = _orig_cache.get(key)
    if hit and now - hit[0] < 30.0:
        return hit[1]
    try:
        name = repo_identity.original_name(key)
    except Exception:  # noqa: BLE001
        name = ""
    with _orig_cache_lock:
        if len(_orig_cache) > 300:
            _orig_cache.clear()
        _orig_cache[key] = (now, name)
    return name


def _repo_name(cwd, fallback="unknown", pdir=""):
    orig = _original_repo_name(cwd)
    if orig:
        return orig
    raw = str(cwd or "").rstrip("\\/")
    if raw:
        part = re.split(r"[\\/]", raw)[-1]
        if part:
            return part
    if pdir:
        base = os.path.basename(pdir)
        if base:
            return base
    return fallback


def _term_status(raw):
    s = str(raw or "").lower()
    if s == "waiting":
        return "needs_you"
    if s == "error":
        return "unfinished"
    if s == "exited":
        return "dormant"
    return "working"


# Repo inspect: last commits, contributors, path-matched agents, and token/cost.
# Dollar amounts are always API-equivalent estimates (same rates as impact_summary.py), never measured spend.
INSPECT_COMMITS = 10
INSPECT_HISTORY = 40
REPO_SCAN_WORKERS = 4  # concurrent git processes in one Live repo scan
INSPECT_RECENT_SECS = 2 * 3600
INSPECT_COMMIT_PAD_BEFORE = 600
INSPECT_COMMIT_PAD_AFTER = 1800
INSPECT_MSG_TOKENS = 500
INSPECT_COST_IN = 3.0
INSPECT_COST_OUT = 15.0
INSPECT_COST_READ = 0.30
INSPECT_COST_WRITE = 3.75
INSPECT_COST_BASIS = (
    "Estimated API-equivalent cost ($3/1M input, $15/1M output, "
    "$0.30/1M cache read, $3.75/1M cache write). Not measured spend."
)
INSPECT_CHAR_BASIS = (
    "Estimate: characters/4 over text in the recent transcript tail. No usage record was found."
)
INSPECT_MSG_BASIS = (
    "Estimate: message count from the transcript head times %d tokens. "
    "No usage record and no readable text in the scanned tail. "
    "%d is a rough per-message heuristic, not measured usage."
) % (INSPECT_MSG_TOKENS, INSPECT_MSG_TOKENS)
INSPECT_SPLIT_BASIS = (
    "Output share unknown; 80% of the total is treated as input and 20% as output "
    "(same fallback as the impact summary when only an aggregate token count exists)."
)
INSPECT_UNAVAILABLE = "Tokens and cost are unavailable for this agent."
INSPECT_COMMIT_UNAVAILABLE = "Tokens and cost are unavailable for this commit."
INSPECT_REPO_UNAVAILABLE = "Tokens and cost are unavailable for this repo."
PROVIDER_NAMES = {
    "claude": "Claude Code",
    "agy": "Antigravity",
    "codex": "Codex",
    "cursor": "Cursor AI",
    "cursor-bot": "Cursor Bot",
    "cursor-build": "Cursor Build",
    "grok-build": "Grok Build",
    "gemini": "Gemini CLI",
    "copilot": "GitHub Copilot",
}
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_SHORTSTAT_RE = re.compile(
    r"(\d+)\s+files?\s+changed(?:,\s*(\d+)\s+insertions?\(\+\))?(?:,\s*(\d+)\s+deletions?\(-\))?"
)
_CURSOR_ENC_RE = re.compile(r"[^A-Za-z0-9]+")
_USAGE_KEYS = (
    "input_tokens", "output_tokens", "prompt_tokens", "completion_tokens",
    "cache_read_input_tokens", "cache_read_tokens", "cache_creation_input_tokens",
    "cache_creation_tokens",
)


def redact_author(name):
    """Drop email addresses from a git author name. Names that are only an email become 'redacted'."""
    s = str(name or "").strip()
    if not s:
        return "unknown"
    s = _EMAIL_RE.sub(" ", s)
    s = re.sub(r"[<>]", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" ,;|")
    return s or "redacted"


def encode_cursor_project(path):
    """Encode a filesystem path the way Cursor names a project folder (non-alphanumerics become hyphens)."""
    s = str(path or "").strip().replace("\\", "/").rstrip("/")
    if not s:
        return ""
    return _CURSOR_ENC_RE.sub("-", s).strip("-")


def norm_repo_path(path):
    s = str(path or "").strip()
    if not s:
        return ""
    s = os.path.normpath(s)
    if os.name == "nt":
        return s.replace("/", "\\").rstrip("\\").lower()
    return s.rstrip("/")


def path_within(child, parent):
    if not child or not parent or child == parent:
        return False
    sep = "\\" if os.name == "nt" else "/"
    return child.startswith(parent + sep)


def path_label(path):
    s = str(path or "").replace("\\", "/").rstrip("/")
    parts = [p for p in s.split("/") if p and p != "."]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    return parts[-2] + "/" + parts[-1]


MAX_INSPECT_CHECKOUTS = 4  # git is run in at most this many checkouts of one repo (the rest are only counted)


def _pick_inspect(group, busy_cwds):
    """Which checkouts of one project to inspect: the primary, any with a busy session, then the newest."""
    cks = list(group["checkouts"])
    if len(cks) <= MAX_INSPECT_CHECKOUTS:
        return cks
    chosen = [group["primary"]]
    busy = []
    for cwd in busy_cwds or ():
        cn = norm_repo_path(cwd)
        for c in cks:
            cp = norm_repo_path(c)
            if c not in chosen and c not in busy and cn and cp and (cn == cp or path_within(cn, cp)):
                busy.append(c)
    chosen += busy[:MAX_INSPECT_CHECKOUTS - len(chosen)]
    rest = sorted((c for c in cks if c not in chosen), key=repo_identity._mtime, reverse=True)
    chosen += rest[:MAX_INSPECT_CHECKOUTS - len(chosen)]
    return chosen


def _merge_checkouts(group, by_path, safe_text):
    """One record per repo identity. Several checkouts (main + worktrees/clones) merge into the primary's record."""
    primary = group["primary"]
    order = group.get("_inspect") or group["checkouts"]
    pairs = [(c, by_path.get(c)) for c in order if by_path.get(c)]
    if not pairs:
        return None
    base = next((r for c, r in pairs if c == primary), None) or pairs[0][1]
    rec = dict(base)
    rec["origin"] = group["key"] if group["kind"] == "origin" else ""
    rec["ikey"] = group.get("ikey") or repo_identity.ignore_key_for(group["kind"], group["key"])  # ignore-list key; never a path
    rec["checkoutCount"] = len(group["checkouts"])
    if group.get("name"):
        rec["name"] = safe_text(group["name"], 60)  # always the ORIGINAL repo's name, never a worktree folder
    listed = [(c, r) for c, r in pairs] + [(c, None) for c in group["checkouts"] if c not in {p for p, _ in pairs}]
    shown = listed[:6]  # inspected ones first; the rest are counted (checkoutCount) but carry no branch
    rec["checkouts"] = [{"name": safe_text(os.path.basename(os.path.normpath(c)) or c, 40), "branch": (r or {}).get("branch") or "",
                         "dirty": int((r or {}).get("dirtyCount") or 0), "working": 0} for c, r in shown]
    rec["_checkout_paths"] = [c for c, _r in listed]  # ALL checkouts match sessions; the UI list above stays capped at 6
    if len(pairs) < 2:
        return rec
    known = [r.get("dirtyCount") for _c, r in pairs if r.get("dirtyCount") is not None]
    rec["dirtyCount"] = sum(int(x) for x in known) if known else None
    rec["active"] = any(r.get("active") for _c, r in pairs)
    rec["committingNow"] = any(r.get("committingNow") for _c, r in pairs)
    seen, merged = set(), []
    for _c, r in pairs:
        for cm in r.get("commits") or []:
            h = str(cm.get("sha") or "")[:7]
            if h and h in seen:
                continue
            seen.add(h)
            merged.append(cm)
    merged.sort(key=lambda cm: (cm.get("age") is None, cm.get("age") if cm.get("age") is not None else 0))
    rec["commits"] = merged[:INSPECT_COMMITS]
    counts = {}
    for _c, r in pairs:
        for row in r.get("contributors") or []:
            n = row.get("name")
            counts[n] = max(counts.get(n, 0), int(row.get("commits") or 0))  # shared history is not double counted
    rows = [{"name": n, "commits": k} for n, k in counts.items()]
    rows.sort(key=lambda row: (-row["commits"], str(row["name"]).lower()))
    rec["contributors"] = rows[:12]
    last = rec["commits"][0] if rec["commits"] else None
    rec["lastCommitAge"] = last.get("age") if last else None
    rec["lastAuthor"] = last.get("author", "") if last else ""
    rec["lastSubject"] = last.get("subject", "") if last else ""
    return rec


def _disambiguate_repo_names(repos, safe_text):
    """Ensure every discovered repo has a unique display name when two checkouts share a folder basename."""
    counts = {}
    for rec in repos or []:
        key = str(rec.get("name") or "").lower()
        counts[key] = counts.get(key, 0) + 1
    dup_keys = {k for k, n in counts.items() if n > 1}
    if not dup_keys:
        return
    # Expand colliding local paths by adding parent directory segments until unique.
    groups = {}
    for idx, rec in enumerate(repos):
        key = str(rec.get("name") or "").lower()
        if key in dup_keys:
            groups.setdefault(key, []).append(idx)
    for idxs in groups.values():
        depth = 2
        while depth <= 6:
            candidates = []
            for i in idxs:
                raw_path = str(repos[i].get("_path") or "").replace("\\", "/").rstrip("/")
                parts = [p for p in raw_path.split("/") if p and p != "." and not p.endswith(":")]
                if len(parts) >= depth:
                    cand = "/".join(parts[-depth:])
                elif parts:
                    cand = "/".join(parts)
                else:
                    cand = str(repos[i].get("name") or "")
                candidates.append(safe_text(cand, 60))
            if len({c.lower() for c in candidates}) == len(candidates):
                for i, cand in zip(idxs, candidates):
                    repos[i]["name"] = cand
                break
            depth += 1
        else:
            seen_local = {}
            for i in idxs:
                base = safe_text(path_label(repos[i].get("_path") or "") or repos[i].get("name") or "", 54)
                low = base.lower()
                n = seen_local.get(low, 0) + 1
                seen_local[low] = n
                repos[i]["name"] = base if n == 1 else safe_text("%s #%d" % (base, n), 60)
    # Final uniqueness guard across the full list (e.g. if a disambiguated name matched another repo).
    used = set()
    for rec in repos:
        name = str(rec.get("name") or "")
        low = name.lower()
        if low not in used:
            used.add(low)
            continue
        n = 2
        while True:
            cand = safe_text("%s #%d" % (name[:54], n), 60)
            if cand.lower() not in used:
                rec["name"] = cand
                used.add(cand.lower())
                break
            n += 1


def match_agent_to_repo(cwd, project_dir, repo_paths, owners=None):
    """Return (index, reason) or None.

    Matches only when the session has a real cwd or a Cursor-style project folder.
    A parent workspace that contains more than one discovered repo is left unmatched.
    """
    cwd_n = norm_repo_path(cwd) if cwd and os.path.isabs(str(cwd).strip()) else ""
    parent_reason = "this repo is the only repo inside the session workspace"
    hits = []
    if cwd_n:
        for i, raw in enumerate(repo_paths or []):
            rp = norm_repo_path(raw)
            if not rp:
                continue
            if cwd_n == rp:
                hits.append((len(rp), i, "cwd matches this repo"))
            elif path_within(cwd_n, rp):
                hits.append((len(rp), i, "cwd is inside this repo"))
            elif path_within(rp, cwd_n):
                hits.append((len(rp), i, parent_reason))
        specific = [h for h in hits if h[2] != parent_reason]
        if specific:
            specific.sort(key=lambda h: (-h[0], h[1]))
            return specific[0][1], specific[0][2]
        parents = [h for h in hits if h[2] == parent_reason]
        if owners:  # several checkouts of one repo inside a workspace are still ONE repo
            parents = list({owners[h[1]]: h for h in reversed(parents)}.values())
        if len(parents) == 1:
            return parents[0][1], parents[0][2]
        if len(parents) > 1:
            return None
    pdir = str(project_dir or "").strip()
    if pdir:
        pdir_l = pdir.lower()
        enc_hits = []
        for i, raw in enumerate(repo_paths or []):
            if not raw:
                continue
            enc = encode_cursor_project(raw).lower()
            if enc and enc == pdir_l:
                enc_hits.append(i)
        if len(enc_hits) == 1:
            return enc_hits[0], "cursor project folder encodes this repo path"
        if len(enc_hits) > 1:
            return None
    return None


def agent_status(age):
    try:
        age = float(age)
    except (TypeError, ValueError):
        age = 0
    if age <= WORKING_SECS:
        return "working"
    if age <= INSPECT_RECENT_SECS:
        return "recent"
    return "idle"


def estimate_inspect_cost(t_in, t_out, t_cr, t_cc):
    """API-equivalent USD estimate. None when every token bucket is empty."""
    inp, outp = max(0, int(t_in or 0)), max(0, int(t_out or 0))
    cr, cc = max(0, int(t_cr or 0)), max(0, int(t_cc or 0))
    if inp + outp + cr + cc <= 0:
        return None
    cost = (
        inp * INSPECT_COST_IN + outp * INSPECT_COST_OUT + cr * INSPECT_COST_READ + cc * INSPECT_COST_WRITE
    ) / 1000000.0
    rounded = round(cost, 4)
    if rounded == 0 and cost > 0:
        rounded = round(cost, 6)
    return rounded


def cost_from_aggregate(total):
    total = int(total or 0)
    if total <= 0:
        return None
    est_out = int(total * 0.2)
    est_in = max(0, total - est_out)
    return estimate_inspect_cost(est_in, est_out, 0, 0)


def _usage_parts(src):
    if not isinstance(src, dict):
        return (0, 0, 0, 0)
    inp = _int(src.get("input_tokens")) or _int(src.get("prompt_tokens"))
    outp = _int(src.get("output_tokens")) or _int(src.get("completion_tokens"))
    cr = _int(src.get("cache_read_input_tokens")) or _int(src.get("cache_read_tokens"))
    cc = _int(src.get("cache_creation_input_tokens")) or _int(src.get("cache_creation_tokens"))
    return (inp, outp, cr, cc)


def _usage_dict(obj):
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("usage"), dict):
        return obj["usage"]
    msg = obj.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
        return msg["usage"]
    if any(k in obj for k in _USAGE_KEYS):
        return obj
    return None


def _event_text(obj):
    if not isinstance(obj, dict):
        return ""
    msg = obj.get("message")
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, dict) and isinstance(block.get("text"), str):
                    parts.append(block["text"])
            return "\n".join(parts)
    if isinstance(obj.get("content"), str):
        return obj["content"]
    if isinstance(msg, str):
        return msg
    return ""


def scan_usage_tail(path, size=None):
    """Sum recorded usage in the tail of a transcript. Also counts text characters for a chars/4 fallback."""
    try:
        if size is None:
            size = os.path.getsize(path)
        size = int(size or 0)
    except (TypeError, ValueError, OSError):
        return None
    if size <= 0:
        return None
    off = max(0, size - TAIL_BYTES)
    try:
        with open(path, "rb") as fh:
            fh.seek(off)
            data = fh.read(TAIL_BYTES)
    except OSError:
        return None
    lines = data.split(b"\n")
    if off:
        lines = lines[1:]
    by_key = {}
    anon_i = 0
    chars = 0
    for raw in lines:
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        text = _event_text(obj)
        if text:
            chars += len(text)
        src = _usage_dict(obj)
        parts = _usage_parts(src)
        if not any(parts):
            continue
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        mid = msg.get("id") or obj.get("uuid") or obj.get("id")
        step = obj.get("step_index")
        if mid:
            by_key[("id", str(mid))] = parts
        elif isinstance(step, int) and not isinstance(step, bool):
            by_key[("step", step)] = parts
        else:
            anon_i += 1
            by_key[("line", anon_i)] = parts
    acc = {
        "input": 0,
        "output": 0,
        "cache_read": 0,
        "cache_write": 0,
        "text_chars": chars,
        "partial": bool(off > 0),
        "recorded": False,
    }
    for inp, outp, cr, cc in by_key.values():
        acc["input"] += inp
        acc["output"] += outp
        acc["cache_read"] += cr
        acc["cache_write"] += cc
    acc["recorded"] = (acc["input"] + acc["output"] + acc["cache_write"]) > 0
    return acc


def _positive_count(v):
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 0
    return n if n > 0 else 0


def usage_from_scan(scan, message_count=0):
    """Prefer recorded usage, then a chars/4 estimate, then a labeled message-count heuristic."""
    unavailable = {
        "tokens": None,
        "tokensEstimated": False,
        "tokenBasis": INSPECT_UNAVAILABLE,
        "costUsd": None,
        "costEstimated": False,
        "costBasis": INSPECT_UNAVAILABLE,
        "split": None,
    }
    if scan and scan.get("recorded"):
        inp = int(scan.get("input") or 0)
        outp = int(scan.get("output") or 0)
        cr = int(scan.get("cache_read") or 0)
        cc = int(scan.get("cache_write") or 0)
        total = inp + outp + cc
        if total > 0:
            partial = bool(scan.get("partial"))
            if partial:
                basis = "Partial recorded usage from the recent 384KB transcript tail (input + output + cache write; cache read excluded). Older history is not included."
            else:
                basis = "Recorded usage in transcript (input + output + cache write; cache read excluded)."
            return {
                "tokens": total,
                "tokensEstimated": partial,
                "tokenBasis": basis,
                "costUsd": estimate_inspect_cost(inp, outp, cr, cc),
                "costEstimated": True,
                "costBasis": INSPECT_COST_BASIS,
                "split": {"input": inp, "output": outp, "cache_read": cr, "cache_write": cc},
            }
    chars = int(scan.get("text_chars") or 0) if isinstance(scan, dict) else 0
    if chars > 0:
        est = max(1, int(round(chars / 4.0)))
        return {
            "tokens": est,
            "tokensEstimated": True,
            "tokenBasis": INSPECT_CHAR_BASIS,
            "costUsd": cost_from_aggregate(est),
            "costEstimated": True,
            "costBasis": INSPECT_SPLIT_BASIS + " " + INSPECT_COST_BASIS,
            "split": None,
        }
    messages = _positive_count(message_count)
    if messages > 0:
        est = messages * INSPECT_MSG_TOKENS
        return {
            "tokens": est,
            "tokensEstimated": True,
            "tokenBasis": INSPECT_MSG_BASIS,
            "costUsd": cost_from_aggregate(est),
            "costEstimated": True,
            "costBasis": INSPECT_SPLIT_BASIS + " " + INSPECT_COST_BASIS,
            "split": None,
        }
    return unavailable


def parse_inspect_log(raw, now):
    """Parse `git log --pretty=format:%h%x1f%an%x1f%at%x1f%s --shortstat` into commit dicts."""
    commits = []
    cur = None

    def flush(stats_line=None):
        nonlocal cur
        if not cur:
            return
        if stats_line:
            matched = _SHORTSTAT_RE.search(stats_line)
            if matched:
                cur["files"] = int(matched.group(1))
                cur["insertions"] = int(matched.group(2) or 0)
                cur["deletions"] = int(matched.group(3) or 0)
        commits.append(cur)
        cur = None

    for ln in str(raw or "").splitlines():
        if "\x1f" in ln:
            if cur:
                flush()
            parts = ln.split("\x1f")
            if len(parts) < 4:
                cur = None
                continue
            sha, author, cts_s, subj = parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3].strip()
            try:
                cts = float(cts_s)
            except ValueError:
                cts = 0.0
            cur = {
                "sha": sha[:12],
                "author": redact_author(author),
                "age": int(max(0, now - cts)) if cts > 0 else None,
                "at": int(cts) if cts > 0 else None,
                "subject": subj,
                "files": None,
                "insertions": None,
                "deletions": None,
            }
        elif cur and ln.strip():
            flush(ln)
    if cur:
        flush()
    return commits[:INSPECT_HISTORY]


def contributor_rows(commits):
    counts = {}
    for commit in commits:
        name = str(commit.get("author") or "").strip() or "unknown"
        counts[name] = counts.get(name, 0) + 1
    rows = [{"name": name, "commits": count} for name, count in counts.items()]
    rows.sort(key=lambda row: (-row["commits"], row["name"].lower()))
    return rows[:12]


def usage_rollup(agents):
    real = est = 0
    cost = 0.0
    any_cost = any_real = any_est = False
    for agent in agents or []:
        tok = agent.get("tokens")
        if tok is None:
            continue
        if agent.get("tokensEstimated"):
            est += int(tok)
            any_est = True
        else:
            real += int(tok)
            any_real = True
        if agent.get("costUsd") is not None:
            cost += float(agent["costUsd"])
            any_cost = True
    if not any_real and not any_est:
        return {
            "tokens": None,
            "tokensEstimated": False,
            "tokenBasis": INSPECT_REPO_UNAVAILABLE,
            "costUsd": None,
            "costEstimated": False,
            "costBasis": INSPECT_REPO_UNAVAILABLE,
        }
    if any_real and any_est:
        basis = "Mix of recorded transcript usage (%d tokens) and estimates (%d tokens)." % (real, est)
        estimated = True
    elif any_est:
        basis = "Estimate only. Each linked agent lists the basis."
        estimated = True
    else:
        basis = "Sum of recorded usage in linked agents' recent transcript tails."
        estimated = False
    rounded = round(cost, 4) if any_cost else None
    return {
        "tokens": real + est,
        "tokensEstimated": estimated,
        "tokenBasis": basis,
        "costUsd": rounded,
        "costEstimated": bool(any_cost),
        "costBasis": INSPECT_COST_BASIS if any_cost else INSPECT_REPO_UNAVAILABLE,
    }


def attribute_commit_usage(commits, agents):
    """Evenly split each agent's tokens across commits inside that session's time window.

    The split is always an estimate, even when the agent's own token total was recorded.
    """
    shares = [{"tokens": 0.0, "in": 0.0, "out": 0.0, "cr": 0.0, "cc": 0.0, "parts": []} for _ in commits]
    for agent in agents or []:
        tok = agent.get("tokens")
        if not tok:
            continue
        try:
            last = float(agent.get("_last") or 0)
        except (TypeError, ValueError):
            last = 0.0
        if last <= 0:
            continue
        try:
            start = float(agent.get("_started") or 0)
        except (TypeError, ValueError):
            start = 0.0
        if start <= 0 or start > last:
            start = last - INSPECT_RECENT_SECS
        win_lo = start - INSPECT_COMMIT_PAD_BEFORE
        win_hi = last + INSPECT_COMMIT_PAD_AFTER
        idxs = [i for i, commit in enumerate(commits) if commit.get("at") and win_lo <= commit["at"] <= win_hi]
        if not idxs:
            continue
        n = len(idxs)
        split = agent.get("_split") if isinstance(agent.get("_split"), dict) else None
        split_total = 0
        if split:
            split_total = int(split.get("input") or 0) + int(split.get("output") or 0) + int(split.get("cache_read") or 0) + int(split.get("cache_write") or 0)
        kind = "estimated" if agent.get("tokensEstimated") or not split_total else "recorded"
        note = "even split of %s tokens across %d commits in the session window" % (kind, n)
        for i in idxs:
            shares[i]["tokens"] += float(tok) / n
            shares[i]["parts"].append(note)
            if split_total:
                shares[i]["in"] += float(split.get("input") or 0) / n
                shares[i]["out"] += float(split.get("output") or 0) / n
                shares[i]["cr"] += float(split.get("cache_read") or 0) / n
                shares[i]["cc"] += float(split.get("cache_write") or 0) / n
    for commit, share in zip(commits, shares):
        if share["tokens"] <= 0:
            commit["tokens"] = None
            commit["tokensEstimated"] = False
            commit["tokenBasis"] = INSPECT_COMMIT_UNAVAILABLE
            commit["costUsd"] = None
            commit["costEstimated"] = False
            commit["costBasis"] = INSPECT_COMMIT_UNAVAILABLE
            continue
        ntok = int(round(share["tokens"]))
        commit["tokens"] = ntok
        commit["tokensEstimated"] = True
        commit["tokenBasis"] = "Estimate: " + "; ".join(dict.fromkeys(share["parts"]))
        if share["in"] + share["out"] + share["cr"] + share["cc"] > 0:
            commit["costUsd"] = estimate_inspect_cost(round(share["in"]), round(share["out"]), round(share["cr"]), round(share["cc"]))
            commit["costBasis"] = "Estimate: recorded token split divided across commits in the session window. " + INSPECT_COST_BASIS
        else:
            commit["costUsd"] = cost_from_aggregate(ntok)
            commit["costBasis"] = "Estimate: " + INSPECT_SPLIT_BASIS + " " + INSPECT_COST_BASIS
        commit["costEstimated"] = commit["costUsd"] is not None


REPO_SCAN_CAP = 600  # checkout folders collected per scan (worktrees count); projects are capped after grouping
REPO_SCAN_BUDGET = 3.0
REPO_SCAN_MIN_SLICE = 0.4  # every watched folder gets at least this many seconds, whatever the total budget
MAX_REPO_PROJECTS = 40
MAX_FULL_INSPECT_PROJECTS = 12  # newest projects get the git read; older ones a cheap HEAD-mtime read


class LiveFeed:
    def __init__(self, projects_root, agy_rows, safe_text, terminal_rows=None, external_rows=None,
                 outcome_map=None, repo_matcher=None, reply_states=None, can_reply=None,
                 agy_transcript_path=None, extra_rows=None, repo_paths=None, extra_transcript_path=None,
                 reply_sources=None, repo_scan_async=False, ignored_keys=None):
        self.root, self.agy_rows, self.safe_text = projects_root, agy_rows, safe_text
        self.repo_scan_async = bool(repo_scan_async)  # True: repo git scan runs in the background, never inside snapshot()
        self._repo_scan_lock = threading.Lock()
        self._repo_scanning = False
        self.terminal_rows = terminal_rows
        self.external_rows = external_rows
        self.outcome_map = outcome_map
        self.repo_matcher = repo_matcher
        self.reply_states = reply_states
        self.can_reply = can_reply
        self.agy_transcript_path = agy_transcript_path
        self.extra_rows = extra_rows
        self.repo_paths = repo_paths
        self.ignored_keys = ignored_keys  # optional callable -> set of repo_identity ignore keys (repos hidden from a watched folder)
        self.extra_transcript_path = extra_transcript_path
        self.reply_sources = reply_sources
        self._cache = {}  # path -> (size, mtime_ns, parsed)
        self._repo_cache = (0.0, [])  # (ts, repos_list)
        self._usage_cache = {}
        self._lock = threading.Lock()

    def _git_ro(self, repo_path, args, timeout=3):
        """Run a read-only git command with --no-optional-locks and bounded timeout."""
        kw = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
            "timeout": timeout,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        try:
            res = subprocess.run(["git", "--no-optional-locks", "-C", repo_path] + list(args), **kw)
            return res.stdout if res.returncode == 0 else ""
        except Exception:  # noqa: BLE001
            return ""

    def _publish_history(self, parsed):
        """Safe-text the recent history, keep 10 commits for the panel, and roll up contributors."""
        history = []
        for commit in (parsed or [])[:INSPECT_HISTORY]:
            history.append({
                "sha": str(commit.get("sha") or "")[:12],
                "author": self.safe_text(commit.get("author") or "unknown", 48),
                "age": commit.get("age"),
                "at": commit.get("at"),
                "subject": self.safe_text(commit.get("subject") or "", 140),
                "files": commit.get("files"),
                "insertions": commit.get("insertions"),
                "deletions": commit.get("deletions"),
            })
        shown = []
        for commit in history[:INSPECT_COMMITS]:
            item = dict(commit)
            item.update({
                "tokens": None,
                "tokensEstimated": False,
                "tokenBasis": INSPECT_COMMIT_UNAVAILABLE,
                "costUsd": None,
                "costEstimated": False,
                "costBasis": INSPECT_COMMIT_UNAVAILABLE,
            })
            shown.append(item)
        return shown, contributor_rows(history)

    def _usage_cached(self, path):
        try:
            st = os.stat(path)
        except OSError:
            return None
        key = (st.st_size, getattr(st, "st_mtime_ns", st.st_mtime))
        hit = self._usage_cache.get(path)
        if hit and hit[0] == key:
            return hit[1]
        rec = scan_usage_tail(path, st.st_size)
        self._usage_cache[path] = (key, rec)
        if len(self._usage_cache) > 80:
            for old in list(self._usage_cache)[:20]:
                self._usage_cache.pop(old, None)
        return rec

    def _public_agent(self, agent, reason, repo_path):
        path = str(agent.get("transcript") or "")
        if (not path or not os.path.isfile(path)) and callable(self.extra_transcript_path):
            try:
                found = self.extra_transcript_path(agent.get("provider") or "", agent.get("id") or "")
            except Exception:  # noqa: BLE001
                found = None
            if isinstance(found, str):
                path = found
        scan = self._usage_cached(path) if path and os.path.isfile(path) else None
        usage = usage_from_scan(scan, agent.get("messageCount") or 0)
        cwd = str(agent.get("cwd") or "")
        label = path_label(cwd) if cwd and os.path.isabs(cwd) else path_label(repo_path)
        provider = str(agent.get("provider") or "")
        return {
            "provider": self.safe_text(provider, 40),
            "providerName": PROVIDER_NAMES.get(provider, self.safe_text(provider or "Agent", 40)),
            "status": agent_status(agent.get("age") or 0),
            "title": self.safe_text(agent.get("title") or "", 140),
            "matchReason": reason,
            "pathLabel": self.safe_text(label, 80),
            "tokens": usage["tokens"],
            "tokensEstimated": usage["tokensEstimated"],
            "tokenBasis": self.safe_text(usage["tokenBasis"], 480),
            "costUsd": usage["costUsd"],
            "costEstimated": usage["costEstimated"],
            "costBasis": self.safe_text(usage["costBasis"], 480),
            "_split": usage.get("split"),
            "_last": agent.get("lastActivity") or 0,
            "_started": agent.get("startedAt") or 0,
        }

    def _decorate_repos(self, repos, agents, now):
        """Copy cached repo rows and attach path-matched agents, usage, and per-commit estimates."""
        del now  # commit timestamps are already absolute
        fresh = []
        paths = []
        owners = []  # index into `fresh` for every entry of `paths` (a repo can own several checkout paths)
        slots = []   # index into rec["checkouts"] for every entry of `paths` (None for a plain repo)
        for repo in repos or []:
            if not isinstance(repo, dict):
                continue
            rec = dict(repo)
            rec["commits"] = [dict(c) for c in (repo.get("commits") or [])[:INSPECT_COMMITS]]
            rec["contributors"] = list(repo.get("contributors") or [])
            if isinstance(repo.get("checkouts"), list):
                rec["checkouts"] = [dict(c) if isinstance(c, dict) else c for c in repo["checkouts"]]
            cps = [c for c in (rec.get("_checkout_paths") or []) if c]
            if len(cps) < 2:
                cps = [rec.get("_path") or ""]
            for j, cp in enumerate(cps):
                paths.append(cp)
                owners.append(len(fresh))
                slots.append(j if len(cps) > 1 else None)
            fresh.append(rec)
        grouped = [[] for _ in fresh]
        for agent in agents or []:
            if not isinstance(agent, dict):
                continue
            hit = match_agent_to_repo(agent.get("cwd") or "", agent.get("projectDir") or "", paths, owners)
            if not hit:
                continue
            idx, reason = hit
            pub = self._public_agent(agent, reason, paths[idx])
            grouped[owners[idx]].append(pub)
            slot = slots[idx]
            cks = fresh[owners[idx]].get("checkouts")
            if slot is not None and pub.get("status") == "working" and isinstance(cks, list) and slot < len(cks):
                cks[slot]["working"] = cks[slot].get("working", 0) + 1
        order = {"working": 0, "recent": 1, "idle": 2}
        for rec, group in zip(fresh, grouped):
            group.sort(key=lambda item: (order.get(item.get("status"), 9), item.get("providerName") or ""))
            group = group[:12]
            attribute_commit_usage(rec["commits"], group)
            rec["agents"] = [{k: v for k, v in item.items() if not str(k).startswith("_")} for item in group]
            rec["usage"] = usage_rollup(group)
            rec.pop("_path", None)
            rec.pop("_checkout_paths", None)
        return fresh

    def _gh_commits(self, slug, now):
        """Read-only GitHub commits heartbeat via `gh api` (cached 60s, zero writes)."""
        cache = getattr(self, "_gh_cache", None)
        if cache is None:
            cache = self._gh_cache = {}
        hit = cache.get(slug)
        if hit and now - hit[0] < 60.0:
            return hit[1]
        if not shutil.which("gh"):
            return None
        kw = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
            "timeout": 6,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        try:
            res = subprocess.run(["gh", "api", "repos/%s/commits?per_page=%d" % (slug, INSPECT_COMMITS)], **kw)
            if res.returncode != 0 or not res.stdout.strip():
                return None
            data = json.loads(res.stdout)
            if not isinstance(data, list):
                return None
        except Exception:  # noqa: BLE001
            return None
        parsed = []
        for item in data[:INSPECT_COMMITS]:
            if not isinstance(item, dict):
                continue
            sha = str(item.get("sha") or "")[:12]
            cm = item.get("commit") if isinstance(item.get("commit"), dict) else {}
            au = cm.get("author") if isinstance(cm.get("author"), dict) else {}
            author = str(au.get("name") or (item.get("author") or {}).get("login") or "unknown")
            cts = _ts(au.get("date"))
            age_s = int(max(0, now - cts)) if cts > 0 else None
            subj = str(cm.get("message") or "").splitlines()[0] if cm.get("message") else ""
            parsed.append({
                "sha": sha,
                "author": redact_author(author),
                "age": age_s,
                "at": int(cts) if cts > 0 else None,
                "subject": subj,
                "files": None,
                "insertions": None,
                "deletions": None,
            })
        commits, contributors = self._publish_history(parsed)
        last = commits[0] if commits else None
        last_age = last["age"] if last else None
        committing_now = bool(last_age is not None and last_age <= 7200)
        active = bool(committing_now or (last_age is not None and last_age <= WINDOW_SECS))
        rec = {
            "name": self.safe_text(slug, 60),
            "branch": "remote",
            "dirtyCount": 0,
            "active": active,
            "committingNow": committing_now,
            "lastCommitAge": last_age,
            "lastAuthor": last["author"] if last else "",
            "lastSubject": last["subject"] if last else "",
            "commits": commits,
            "contributors": contributors,
            "_path": "",
        }
        if len(cache) >= 64:
            for old in list(cache)[:16]:
                cache.pop(old, None)
        cache[slug] = (now, rec)
        return rec

    def _scan_repo_activity(self, now):
        """Inspect tracked git repos, folders of repos, and GitHub URLs for recent commits (cached 15s, read-only)."""
        if not callable(self.repo_paths):
            return []
        if now - self._repo_cache[0] < 15.0:
            return self._repo_cache[1]
        out = self._collect_repo_activity(now)
        if out is None:
            return self._repo_cache[1]
        self._repo_cache = (now, out)
        return out

    def _repo_activity_nowait(self, now):
        """Async mode: return the last repo scan at once and refresh it in a background thread when stale.

        The scan runs about 3 git commands per repo (15-20 s for 40 repos on Windows); keeping it out of
        snapshot() stops it from holding /api/live and every SWR rebuild. Repos are [] until the first scan ends.
        """
        if not callable(self.repo_paths):
            return []
        ts, data = self._repo_cache
        if now - ts >= 15.0:
            with self._repo_scan_lock:
                start = not self._repo_scanning
                if start:
                    self._repo_scanning = True
            if start:
                threading.Thread(target=self._repo_scan_bg, name="live-repo-scan", daemon=True).start()
        return data

    def _repo_scan_bg(self):
        try:
            seen = self._repo_cache
            out = self._collect_repo_activity(time.time())
            if out is not None:
                # A reset during the scan (watched repo added/removed) keeps the result but marks it stale.
                ts = time.time() if self._repo_cache is seen else 0.0
                self._repo_cache = (ts, out)
        except Exception:  # noqa: BLE001  never let the scan thread take the feed down
            pass
        finally:
            with self._repo_scan_lock:
                self._repo_scanning = False

    def _repo_from_sessions(self, cwd, sessions, max_age=1800):
        """Best guess of the repo an agent terminal is working in: the repo of the most recently active
        Claude Code session that runs in the same folder (its project folder name is the folder path with
        every other character turned into '-'). Empty when no recent session matches."""
        if not cwd:
            return ""
        enc = re.sub(r"[^A-Za-z0-9]", "-", cwd.rstrip("\\/"))
        best = None
        for s in sessions:
            if s.get("source") != "claude" or s.get("dir") != enc:
                continue
            if s.get("repo") in ("", "unknown") or s.get("age", 1e9) > max_age:
                continue
            if best is None or s["age"] < best["age"]:
                best = s
        return self.safe_text(best["repo"], 80) if best else ""

    def _collect_repo_activity(self, now):
        """One uncached repo scan. None means the target list could not be read (keep the previous result)."""
        try:
            raw_targets = list(self.repo_paths() or [])
        except Exception:  # noqa: BLE001
            return None
        gh_url_re = re.compile(r"^(?:https?://github\.com/|git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100})(?:\.git)?/?$")
        gh_slug_re = re.compile(r"^([A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100})$")
        skip_dirs = frozenset(("node_modules", ".git", ".venv", "venv", "dist", "build", "__pycache__", "target", ".next", ".cache"))
        local_paths = []
        gh_slugs = []
        try:
            ignored = set(self.ignored_keys() or ()) if callable(self.ignored_keys) else set()
        except Exception:  # noqa: BLE001
            ignored = set()
        skipped = [0]  # repos inside a folder dropped by the ignore list (the folder is not a project then)

        walked = set()  # checkouts found by walking inside a folder (only these can be hidden by the ignore list)
        explicit_roots = set()  # depth-0 targets explicitly watched (never ignorable even if also under a watched parent)

        def _walk_repos(root, budget):
            """Breadth-first: repos at depth 1 are found before descending; never enter a repo; each folder has its own time slice."""
            scan_deadline = time.monotonic() + budget
            truncated = False
            root_git = os.path.exists(os.path.join(root, ".git"))
            before = len(local_paths)
            skipped_before = skipped[0]
            queue = [(root, 0)]
            qi = 0
            while qi < len(queue):
                if len(local_paths) >= REPO_SCAN_CAP or time.monotonic() >= scan_deadline:
                    truncated = True
                    break
                cur, depth = queue[qi]
                qi += 1
                try:
                    entries = list(os.scandir(cur))
                except OSError:
                    continue
                for entry in entries:
                    if len(local_paths) >= REPO_SCAN_CAP or time.monotonic() >= scan_deadline:
                        truncated = True
                        break
                    try:
                        if not entry.is_dir(follow_symlinks=False) or entry.name in skip_dirs or entry.name.startswith("."):
                            continue
                        if os.path.exists(os.path.join(entry.path, ".git")):
                            if ignored and repo_identity.ignore_key(entry.path) in ignored:
                                skipped[0] += 1  # explicit targets are the walk root and never reach this check
                            else:
                                local_paths.append(entry.path)
                                walked.add(os.path.normpath(entry.path))
                        elif depth + 1 < 3:  # repos sit at depth 1..3
                            queue.append((entry.path, depth + 1))
                    except OSError:
                        continue
            inside = len(local_paths) - before
            if not root_git and inside == 0 and skipped[0] == skipped_before and not truncated:  # a cut-off walk proves nothing
                local_paths.append(root)  # no repo inside: the folder itself is the project (a non-git project)
                explicit_roots.add(os.path.normpath(root))
            if root_git and len(local_paths) < REPO_SCAN_CAP and (inside == 0 or (inside < 2 and os.path.isfile(os.path.join(root, ".git", "HEAD")))):
                local_paths.append(root)  # inside 2+ means a workspace folder, not a project
                explicit_roots.add(os.path.normpath(root))

        def _safe_dir(p):
            return pathcheck.is_safe_local_path(p) and os.path.isdir(p)

        n_dirs = sum(1 for t in raw_targets if isinstance(t, str) and t.strip() and _safe_dir(t.strip()))
        slice_s = max(REPO_SCAN_MIN_SLICE, REPO_SCAN_BUDGET / max(1, n_dirs))
        for t in raw_targets:
            if not isinstance(t, str) or not t.strip():
                continue
            s = t.strip()
            m = gh_url_re.match(s) or gh_slug_re.match(s)
            if m and not _safe_dir(s):
                slug = m.group(1).removesuffix(".git")
                if slug not in gh_slugs:
                    gh_slugs.append(slug)
                continue
            if _safe_dir(s):
                _walk_repos(s, slice_s)
        seen = set()
        norms = []
        for rp in local_paths[:REPO_SCAN_CAP]:
            norm = os.path.normpath(rp)
            if norm.lower() in seen:
                continue
            seen.add(norm.lower())
            norms.append(norm)
        # identity = git origin: worktrees / second clones of one repo become ONE record
        groups = repo_identity.group_checkouts(norms)
        with self._repo_scan_lock:
            busy = list(getattr(self, "_busy_cwds", ()) or ())
        busy_n = [norm_repo_path(c) for c in busy]
        recency = {}
        busy_g = {}
        for g in groups:
            recency[id(g)] = max((repo_identity._mtime(c) for c in g["checkouts"]), default=0.0)
            busy_g[id(g)] = any(bn and (norm_repo_path(c) == bn or path_within(bn, norm_repo_path(c))) for c in g["checkouts"] for bn in busy_n)
        # the 40-project cap counts projects, never worktrees; busy and newest projects survive it
        groups = sorted(groups, key=lambda x: (not busy_g[id(x)], -recency[id(x)]))[:MAX_REPO_PROJECTS]
        hot = {id(g) for g in sorted(groups, key=lambda x: recency[id(x)], reverse=True)[:MAX_FULL_INSPECT_PROJECTS]}
        light = set()  # checkouts read cheaply (HEAD mtime, no git); they turn full once they rank in the newest projects
        for g in groups:
            is_busy = any(bn and (norm_repo_path(c) == bn or path_within(bn, norm_repo_path(c))) for c in g["checkouts"] for bn in busy_n)
            if id(g) in hot or is_busy:
                g["_inspect"] = _pick_inspect(g, busy)
                busy_set = {c for c in g["_inspect"] if c != g["primary"] and any(
                    bn and (norm_repo_path(c) == bn or path_within(bn, norm_repo_path(c))) for bn in busy_n)}
                light.update(c for c in g["_inspect"] if c != g["primary"] and c not in busy_set and len(g["_inspect"]) > 2)
            else:
                g["_inspect"] = [g["primary"]]
                light.add(g["primary"])
        flat = [c for g in groups for c in g["_inspect"]]

        def _light(norm):
            non_git = not os.path.exists(os.path.join(norm, ".git"))
            head = ""
            if not non_git:
                try:
                    head = repo_identity._read(os.path.join(repo_identity._git_dirs(norm)[0], "HEAD"), 512).strip()
                except Exception:  # noqa: BLE001
                    head = ""
            branch = head[16:] if head.startswith("ref: refs/heads/") else head[:7]
            mt = repo_identity._mtime(norm)
            age = max(0, int(now - mt)) if mt else None
            return {
                "name": self.safe_text(os.path.basename(norm) or norm, 60),
                "folder": self.safe_text(os.path.basename(os.path.dirname(norm)) or "", 60),
                "branch": self.safe_text(branch, 60), "dirtyCount": None,  # unknown: no git status was run
                "active": bool(age is not None and age <= WINDOW_SECS), "committingNow": False,
                "lastCommitAge": age, "ageIsActivity": True,  # folder activity, not a commit age
                "lastAuthor": "", "lastSubject": "", "commits": [], "contributors": [],
                "light": True, "_path": norm,
                **({"nonGit": True} if non_git else {}),
            }

        def _inspect(norm):
            if norm in light:
                return _light(norm)
            name = os.path.basename(norm) or norm
            parent_folder = os.path.basename(os.path.dirname(norm)) or ""
            if not os.path.exists(os.path.join(norm, ".git")):
                # a folder with no git repo: still a project, just without commits (a non-git project)
                try:
                    age = max(0, int(now - os.stat(norm).st_mtime))
                except OSError:
                    age = None
                return {
                    "name": self.safe_text(name, 60), "folder": self.safe_text(parent_folder, 60), "branch": "",
                    "dirtyCount": 0, "active": bool(age is not None and age <= WINDOW_SECS), "committingNow": False,
                    "lastCommitAge": None, "lastAuthor": "", "lastSubject": "", "commits": [], "contributors": [],
                    "nonGit": True, "_path": norm,
                }
            branch = self._git_ro(norm, ["rev-parse", "--abbrev-ref", "HEAD"]).strip()
            if not branch:
                return None
            status_raw = self._git_ro(norm, ["status", "--porcelain"])
            dirty_count = sum(1 for ln in status_raw.splitlines() if ln.strip())
            log_raw = self._git_ro(
                norm,
                ["log", "-n", str(INSPECT_HISTORY), "--pretty=format:%h%x1f%an%x1f%at%x1f%s", "--shortstat"],
            )
            commits, contributors = self._publish_history(parse_inspect_log(log_raw, now))
            last = commits[0] if commits else None
            last_age = last["age"] if last else None
            # uncommitted files are not commits: a repo left dirty for months is not "committing now"
            committing_now = bool(last_age is not None and last_age <= 7200)
            active = bool(committing_now or (last_age is not None and last_age <= WINDOW_SECS))
            return {
                "name": self.safe_text(name, 60),
                "folder": self.safe_text(parent_folder, 60),
                "branch": self.safe_text(branch, 60),
                "dirtyCount": dirty_count,
                "active": active,
                "committingNow": committing_now,
                "lastCommitAge": last_age,
                "lastAuthor": last["author"] if last else "",
                "lastSubject": last["subject"] if last else "",
                "commits": commits,
                "contributors": contributors,
                "_path": norm,
            }

        # At most REPO_SCAN_WORKERS git processes at once; map() keeps the original repo order.
        if len(flat) > 1:
            with ThreadPoolExecutor(max_workers=REPO_SCAN_WORKERS, thread_name_prefix="live-git") as pool:
                recs = list(pool.map(_inspect, flat))
        else:
            recs = [_inspect(n) for n in flat]
        by_path = dict(zip(flat, recs))
        out = []
        origin_rec = {}
        for g in groups:
            rec = _merge_checkouts(g, by_path, self.safe_text)
            if rec:
                rec["ignorable"] = bool(g["checkouts"]) and all(c in walked and c not in explicit_roots for c in g["checkouts"])
                out.append(rec)
                if g["kind"] == "origin":
                    origin_rec[g["key"]] = rec
        for slug in gh_slugs[:10]:
            key = repo_identity.canonical_origin(slug)
            if key and key in origin_rec:
                origin_rec[key]["remote"] = self.safe_text(slug, 60)  # the local clone wins; no second record
                continue
            rec = self._gh_commits(slug, now)
            if rec:
                rec["ikey"] = key or ""
                rec["ignorable"] = False
                out.append(rec)
        _disambiguate_repo_names(out, self.safe_text)
        return out

    def _parse(self, path, st):
        c = self._cache.get(path)
        if not c or c[:2] != (st.st_size, st.st_mtime_ns):
            c = (st.st_size, st.st_mtime_ns, parse_tail(path, st.st_size))
            self._cache[path] = c
        return c[2]

    def _parse_agy(self, path, st):
        c = self._cache.get(path)
        if not c or c[:2] != (st.st_size, st.st_mtime_ns):
            c = (st.st_size, st.st_mtime_ns, parse_agy_tail(path, st.st_size))
            self._cache[path] = c
        return c[2]

    def _parse_extra(self, path, st):
        c = self._cache.get(path)
        if not c or c[:2] != (st.st_size, st.st_mtime_ns):
            c = (st.st_size, st.st_mtime_ns, parse_extra_tail(path) or {})
            self._cache[path] = c
        return c[2]

    def _resolve_agy_transcript(self, row, aid, agy_source):
        """Resolve an agy session's transcript path from the row dict or self.agy_transcript_path (read-only)."""
        direct = row.get("transcriptPath") or row.get("path")
        if isinstance(direct, str) and direct.strip() and os.path.isfile(direct):
            return _prefer_compact_transcript(direct)
        resolver = self.agy_transcript_path
        if not resolver or not isinstance(aid, str) or not UUID_RE.match(aid):
            return None
        if callable(resolver):
            try:
                p = resolver(agy_source, aid)
            except Exception:  # noqa: BLE001
                return None
            if isinstance(p, str) and p.strip() and os.path.isfile(p):
                return _prefer_compact_transcript(p)
            return None
        if isinstance(resolver, str) and resolver.strip():
            # Accept either a direct brain/ folder (<root>/<id>/.system_generated/logs/...)
            # or a gemini root (<root>/<source_folder>/brain/<id>/.system_generated/logs/...).
            bases = [resolver]
            folder = AGY_SOURCE_FOLDERS.get(agy_source)
            if folder:
                bases.append(os.path.join(resolver, folder, "brain"))
            for base in bases:
                real_base = os.path.realpath(base)
                logs = os.path.join(real_base, aid, ".system_generated", "logs")
                for name in ("transcript.jsonl", "transcript_full.jsonl"):
                    cand = os.path.realpath(os.path.join(logs, name))
                    if cand.startswith(real_base + os.sep) and os.path.isfile(cand):
                        return cand
        return None

    def _recent(self, now):
        found = []
        try:
            projects = list(os.scandir(self.root))
        except OSError:
            return found
        for p in projects:
            try:
                for e in os.scandir(p.path):
                    if e.name.endswith(".jsonl") and UUID_RE.match(e.name[:-6]):
                        st = os.stat(e.path)
                        if st.st_size and now - st.st_mtime <= WINDOW_SECS:
                            found.append((st.st_mtime, e.path, e.name[:-6], p.path, st))
            except OSError:
                continue
        found.sort(key=lambda x: -x[0])
        return found[:MAX_SESSIONS]

    def _subagents(self, pdir, sid, now, live_paths=None):
        """(running count, parsed tails) for subagent files written in the last few minutes."""
        running, parsed = 0, []
        try:
            entries = list(os.scandir(os.path.join(pdir, sid, "subagents")))
        except OSError:
            return 0, parsed
        for e in entries:
            if not (e.name.startswith("agent-") and e.name.endswith(".jsonl")):
                continue
            try:
                st = os.stat(e.path)
                if now - st.st_mtime <= 300:
                    if live_paths is not None:
                        live_paths.add(e.path)
                    parsed.append(self._parse(e.path, st))
                    running += now - st.st_mtime <= WORKING_SECS
            except OSError:
                continue
        return running, parsed

    def snapshot(self, now=None):
        with self._lock:
            now = now or time.time()
            sessions, calls, tokens, files, errors = [], 0, 0, set(), 0
            inspect_agents = []
            live_paths = set()
            outcomes = {}
            if self.outcome_map:
                try:
                    outcomes = self.outcome_map() or {}
                except Exception:  # noqa: BLE001
                    errors += 1
            match_repo = self.repo_matcher
            def _match(cwd, name):
                if not match_repo:
                    return ""
                try:
                    return str(match_repo(cwd, name) or "")
                except Exception:  # noqa: BLE001
                    return ""
            for mtime, path, sid, pdir, st in self._recent(now):
                live_paths.add(path)
                try:
                    info = self._parse(path, st)
                    subs, sub_info = self._subagents(pdir, sid, now, live_paths=live_paths)
                except Exception:  # noqa: BLE001  one bad file must not blank the page
                    errors += 1
                    continue
                every = [info] + sub_info
                n_calls = sum(1 for i in every for t in i["calls"] if now - t <= RATE_SECS)
                n_tok = sum(v for i in every for t, v in i["tokens"].values() if now - t <= RATE_SECS)
                touched = set().union(*(i["files"] for i in every))
                age = 0 if subs else max(0, now - mtime)
                oc = outcomes.get(sid) or {}
                oc_res = str(oc.get("status") or "")
                oc_commits = int(oc.get("commits") or 0)
                status = status_of(age, info, outcome=oc_res)
                pct, stage = progress_of(status, outcome=oc_res, commits=oc_commits)
                qs, sugs = extract_questions(info, self.safe_text) if status == "needs_you" else ([], [])
                asks = build_asks(info, self.safe_text) if status == "needs_you" else []
                repo_label = self.safe_text(_repo_name(info["cwd"], "unknown", pdir), 60)
                rid = _match(info["cwd"], repo_label)
                calls, tokens = calls + n_calls, tokens + n_tok
                files |= touched
                sessions.append({
                    "id": sid, "source": "claude", "dir": os.path.basename(pdir),
                    "repo": repo_label, "repoId": rid,
                    "title": self.safe_text(re.sub(r"\s+", " ", info["title"] or info["prompt"] or "(untitled)"), 80),
                    "note": self.safe_text(re.sub(r"\s+", " ", info["text"])[-600:], 600),
                    "questions": qs, "suggestions": sugs, "asks": asks,
                    "status": status, "age": int(age), "branch": self.safe_text(info["branch"], 60),
                    "prompt": self.safe_text(re.sub(r"\s+", " ", info["prompt"]), 300),
                    "fileNames": sorted({self.safe_text(re.split(r"[\\/]", f)[-1], 60) for f in touched})[:12], "calls": n_calls, "tokens": n_tok,
                    "files": len(touched), "subagents": subs, "tool": ", ".join(info["pending"])[:60],
                    "progress": pct, "stage": stage, "outcome": oc_res, "commits": oc_commits,
                })
                sr = stop_reason_for(status, info)
                if sr:
                    sessions[-1]["stopReason"] = sr
                inspect_agents.append({
                    "id": sid, "provider": "claude", "title": sessions[-1]["title"],
                    "cwd": str(info.get("cwd") or ""), "projectDir": "",
                    "age": int(age), "lastActivity": float(mtime), "startedAt": 0.0,
                    "messageCount": 0, "transcript": path,
                })
            try:
                agy = self.agy_rows()
            except Exception:  # noqa: BLE001
                agy, errors = [], errors + 1
            for r in agy:
                age = now - _ts(r.get("lastActivity"))
                if age > WINDOW_SECS or len(sessions) >= MAX_SESSIONS:
                    continue
                aid = str(r["id"])
                agy_source = r.get("source") or "agy-cli"
                oc = outcomes.get(aid) or {}
                oc_res = str(oc.get("status") or "")
                oc_commits = int(oc.get("commits") or 0)
                st = "working" if age <= WORKING_SECS else ("unfinished" if oc_res in ("uncommitted", "unmerged") else "dormant")
                if r.get("awaitingApproval") is True:   # agy's own approval queue holds a step of this conversation
                    st = "needs_you"
                raw_cwd = str(r.get("cwd") or r.get("project") or "")
                repo_label = self.safe_text(_repo_name(raw_cwd, "agy"), 60)
                rid = _match(raw_cwd, repo_label)
                n_calls, n_tok, touched, a_subs, a_tool, a_note = 0, 0, set(), 0, "", ""
                a_wait = None
                ainfo_last = None
                agy_path = self._resolve_agy_transcript(r, aid, agy_source)
                if agy_path:
                    live_paths.add(agy_path)
                    try:
                        fst = os.stat(agy_path)
                        if fst.st_size > 0:
                            ainfo = self._parse_agy(agy_path, fst)
                            n_calls = sum(1 for t in ainfo["calls"] if t > 0 and now - t <= RATE_SECS)
                            n_tok = sum(v for t, v in ainfo["tokens"].values() if t > 0 and now - t <= RATE_SECS)
                            touched = set(ainfo["files"])
                            if any(n in AGY_ASKING_TOOLS for n in ainfo["pending"]):
                                st = "needs_you"
                            if st in ("working", "needs_you"):
                                a_subs = sum(1 for n in ainfo["pending"] if n in AGY_SUBAGENT_TOOLS)
                                if ainfo["pending"]:
                                    a_tool = self.safe_text(", ".join(ainfo["pending"]), 60)
                                elif ainfo["recent_tools"] and (
                                    ainfo["last"] in ("tool_use", "tool_result")
                                    or (ainfo["last_tool_ts"] > 0 and now - ainfo["last_tool_ts"] <= RATE_SECS)
                                ):
                                    a_tool = self.safe_text(", ".join(ainfo["recent_tools"]), 60)
                            if st == "needs_you" and ainfo.get("wait"):
                                w_tool, w_sum = next(iter(ainfo["wait"].items()))
                                a_wait = {"tool": self.safe_text(w_tool, 60), "summary": self.safe_text(w_sum, 300)}
                            ainfo_last = {"last": ainfo["last"], "text": ainfo["text"] if ainfo["last"] == "reply" else ""}
                            if ainfo["text"]:
                                a_note = self.safe_text(re.sub(r"\s+", " ", ainfo["text"])[-600:], 600)
                    except Exception:  # noqa: BLE001  one bad agy file must not hide the row
                        errors += 1
                pct, stage = progress_of(st, outcome=oc_res, commits=oc_commits)
                calls, tokens = calls + n_calls, tokens + n_tok
                files |= touched
                sessions.append({
                    "id": aid, "source": "agy", "agySource": agy_source,
                    "repo": repo_label, "repoId": rid,
                    "title": self.safe_text(r.get("title") or r.get("firstPrompt") or "(untitled)", 80),
                    "note": a_note, "status": st, "age": int(max(0, age)),
                    "fileNames": sorted({self.safe_text(re.split(r"[\\/]", f)[-1], 60) for f in touched if f})[:12],
                    "calls": n_calls, "tokens": n_tok, "files": len(touched), "subagents": a_subs, "tool": a_tool,
                    "progress": pct, "stage": stage, "outcome": oc_res, "commits": oc_commits,
                })
                if a_wait:
                    sessions[-1]["waitingOn"] = a_wait
                sr = stop_reason_for(st, ainfo_last) if ainfo_last else None
                if sr:
                    sessions[-1]["stopReason"] = sr
                inspect_agents.append({
                    "id": aid, "provider": "agy", "title": sessions[-1]["title"],
                    "cwd": str(r.get("cwd") or ""), "projectDir": "",
                    "age": int(max(0, age)), "lastActivity": float(_ts(r.get("lastActivity"))),
                    "startedAt": float(_ts(r.get("startedAt"))),
                    "messageCount": _positive_count(r.get("messageCount")), "transcript": agy_path or "",
                })
            if callable(self.extra_rows):
                try:
                    ex_rows = self.extra_rows() or []
                except Exception:  # noqa: BLE001
                    ex_rows, errors = [], errors + 1
                for r in ex_rows:
                    age = now - _ts(r.get("lastActivity"))
                    if age > WINDOW_SECS or len(sessions) >= MAX_SESSIONS:
                        continue
                    eid = str(r.get("id") or "")
                    esrc = str(r.get("source") or "cursor")
                    info = {}
                    tp = ""
                    if callable(self.extra_transcript_path) and eid:
                        try:
                            tp = self.extra_transcript_path(esrc, eid) or ""
                        except Exception:  # noqa: BLE001
                            tp, errors = "", errors + 1
                        if tp and os.path.isfile(tp):
                            try:
                                live_paths.add(tp)
                                info = self._parse_extra(tp, os.stat(tp))
                            except OSError:
                                info = {}
                    if info.get("last"):
                        st = status_of(age, info)
                        qs, sugs = extract_questions(info, self.safe_text)
                        asks = build_asks(info, self.safe_text) if st == "needs_you" else []
                        note = self.safe_text(re.sub(r"\s+", " ", info.get("text") or ""), 200)
                        tool = self.safe_text((info.get("recent_tools") or [""])[0], 40)
                    else:
                        st = "working" if age <= WORKING_SECS else "dormant"
                        qs, sugs, note, tool = [], [], "", ""
                        asks = []
                    pct, stage = progress_of(st)
                    raw_cwd = str(r.get("cwd") or r.get("project") or "")
                    repo_label = self.safe_text(_repo_name(raw_cwd, esrc), 60)
                    rid = _match(raw_cwd, repo_label)
                    sessions.append({
                        "id": eid, "source": esrc,
                        "repo": repo_label, "repoId": rid,
                        "title": self.safe_text(r.get("title") or r.get("firstPrompt") or "(untitled)", 80),
                        "note": note, "status": st, "age": int(max(0, age)),
                        "fileNames": [], "calls": 0, "tokens": 0, "files": 0, "subagents": 0, "tool": tool,
                        "progress": pct, "stage": stage, "outcome": "", "commits": 0,
                        "questions": qs, "suggestions": sugs, "asks": asks,
                    })
                    sr = stop_reason_for(st, info) if info.get("last") else None
                    if sr:
                        sessions[-1]["stopReason"] = sr
                    inspect_agents.append({
                        "id": eid, "provider": esrc, "title": sessions[-1]["title"],
                        "cwd": str(r.get("cwd") or ""), "projectDir": str(r.get("projectDir") or ""),
                        "age": int(max(0, age)), "lastActivity": float(_ts(r.get("lastActivity"))),
                        "startedAt": float(_ts(r.get("startedAt"))),
                        "messageCount": _positive_count(r.get("messageCount")), "transcript": tp or "",
                    })
            terminals = []
            if self.terminal_rows:
                try:
                    trows = self.terminal_rows() or []
                except Exception:  # noqa: BLE001
                    trows, errors = [], errors + 1
                for t in trows:
                    if not isinstance(t, dict):
                        continue
                    raw_st = str(t.get("status") or "running")
                    created = t.get("created")
                    age = max(0, now - float(created)) if isinstance(created, (int, float)) and created > 0 else 0
                    pid = t.get("pid")
                    terminals.append({
                        "id": str(t.get("id") or ""),
                        "kind": "wrapped" if t.get("wrapped") else "managed",
                        "adapter": self.safe_text(t.get("adapter") or "", 40),
                        "label": self.safe_text(t.get("name") or t.get("label") or t.get("adapter") or "Terminal", 60),
                        "procKind": self.safe_text(t.get("procKind") or "terminal", 20),
                        "repo": self.safe_text(_repo_name(t.get("repoName") or t.get("repo"), "terminals"), 60),
                        "status": _term_status(raw_st),
                        "rawStatus": self.safe_text(raw_st, 24),
                        "age": int(age),
                        "note": self.safe_text(re.sub(r"\s+", " ", str(t.get("waitingPrompt") or "")), 200),
                        "pid": pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None,
                        "exitCode": t.get("exit_code"),
                    })
            if self.external_rows:
                try:
                    erows = self.external_rows() or []
                except Exception:  # noqa: BLE001
                    erows, errors = [], errors + 1
                for e in erows:
                    if not isinstance(e, dict):
                        continue
                    pid = e.get("pid")
                    if not (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0):
                        continue
                    age_s = e.get("ageSecs")
                    work_repo = self.safe_text(str(e.get("workRepo") or ""), 80)
                    guess = ""
                    if not work_repo and str(e.get("kind") or "") == "agent":
                        guess = self._repo_from_sessions(str(e.get("workCwd") or ""), sessions)
                    terminals.append({
                        "id": "ext-%d" % pid,
                        "kind": "external",
                        "adapter": self.safe_text(e.get("name") or "", 40),
                        "label": self.safe_text(e.get("label") or e.get("name") or "Terminal", 60),
                        "procKind": self.safe_text(e.get("kind") or "shell", 20),
                        "repo": work_repo or guess or "local terminals",
                        "status": "external",
                        "rawStatus": "external",
                        "age": int(max(0, age_s)) if isinstance(age_s, (int, float)) else 0,
                        "note": self.safe_text(re.sub(r"\s+", " ", str(e.get("title") or "")), 200),
                        "pid": pid,
                        "exitCode": None,
                        "workDir": self.safe_text(str(e.get("workDir") or ""), 200),
                        "workRepo": work_repo,
                        "workSpace": self.safe_text(str(e.get("workSpace") or ""), 80),
                        "workRepos": self.safe_text(str(e.get("workRepos") or ""), 200),
                        "workGuess": guess,
                        "workTree": self.safe_text(str(e.get("workTree") or ""), 60),
                    })
            self._cache = {p: c for p, c in self._cache.items() if p in live_paths}
            replies = {}
            if self.reply_states:
                try:
                    replies = self.reply_states() or {}
                except Exception:  # noqa: BLE001
                    errors += 1
            can_reply = bool(self.can_reply()) if callable(self.can_reply) else bool(find_cli("claude"))
            if callable(self.reply_sources):
                try:
                    reply_sources = [str(s) for s in (self.reply_sources() or [])]
                except Exception:  # noqa: BLE001
                    reply_sources, errors = [], errors + 1
            else:
                reply_sources = ["claude"] if can_reply else []
            busy_now = [a["cwd"] for a in inspect_agents if a.get("cwd") and a.get("age", 1e9) <= 600]
            with self._repo_scan_lock:
                self._busy_cwds = busy_now
            repo_rows = self._repo_activity_nowait(now) if self.repo_scan_async else self._scan_repo_activity(now)
            if callable(self.ignored_keys):   # a repo hidden a moment ago leaves the page at once, before the next scan
                try:
                    hidden = set(self.ignored_keys() or ())
                except Exception:  # noqa: BLE001
                    hidden = set()
                if hidden:
                    repo_rows = [r for r in repo_rows if not (r.get("ignorable") and r.get("ikey") in hidden)]
            repos_act = self._decorate_repos(repo_rows, inspect_agents, now)
            return {"sessions": sessions, "terminals": terminals, "repos": repos_act, "callsPerMin": calls, "tokensPerMin": tokens,
                    "files": len(files), "skipped": errors, "replies": replies, "canReply": can_reply,
                    "replySources": reply_sources}


REPLY_MAX_TEXT = 8000
REPLY_MAX_CONCURRENT = 4
REPLY_TIMEOUT = 180
REPLY_RETAIN_SECS = 600


class LiveReplyError(Exception):
    def __init__(self, code, message, status=400, extra=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra or {}


def _find_session_cwd(projects_root, sid):
    """Return the verified transcript's recorded cwd (must exist on disk) for a Claude session UUID, or None."""
    if not (isinstance(sid, str) and UUID_RE.fullmatch(sid)):
        return None
    try:
        projects = list(os.scandir(projects_root))
    except OSError:
        return None
    target_name = sid + ".jsonl"
    for p in projects:
        cand = os.path.join(p.path, target_name)
        if not os.path.isfile(cand):
            continue
        try:
            st = os.stat(cand)
            info = parse_tail(cand, st.st_size)
        except OSError:
            return None
        cwd = str(info.get("cwd") or "").strip()
        # pathcheck BEFORE isdir: isdir on a UNC path would open an SMB connection (NTLM leak on Windows)
        if cwd and pathcheck.is_safe_local_path(cwd) and os.path.isdir(cwd):
            return cwd
        # Fallback: scan the start of the transcript in case the tail had no cwd entry
        try:
            with open(cand, "rb") as fh:
                head = fh.read(64 * 1024).split(b"\n")
            for raw in head:
                try:
                    o = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(o, dict):
                    c2 = str(o.get("cwd") or "").strip()
                    if c2 and pathcheck.is_safe_local_path(c2) and os.path.isdir(c2):
                        return c2
        except OSError:
            pass
        return None
    return None


# Characters cmd.exe treats specially when a .cmd / .bat shim re-parses its arguments.
_CMD_META = re.compile(r'[\x00-\x1f"%!^&|<>]')


def _reply_env(source, extra_keys=()):
    """Minimal child environment for a reply process: sessions.build_env() base keys plus the adapter's own
    allowlisted keys (API key, base URL, config dir) plus terminals.envAllow.<source> from the config file.
    Never the full os.environ (other tools' tokens and secrets stay out of the child)."""
    from . import sessions as _sessions  # noqa: PLC0415  (lazy: sessions is large and only needed here)
    adapter_id = "claude" if source == "claude" else "codex" if source == "codex" else None
    keys = ()
    if adapter_id:
        ad = _sessions.builtin_adapters().get(adapter_id)
        keys = tuple(getattr(ad, "env_allow", ()) or ()) if ad is not None else ()
    return _sessions.build_env(adapter_keys=keys, extra_keys=tuple(extra_keys or ()), pipe_mode=True)


def _default_claude_reply_runner(exe, sid, text, cwd, timeout=REPLY_TIMEOUT, env=None):
    """Run `claude --resume <sid> -p` with prompt on stdin in the session's verified folder (no console window)."""
    if env is None:
        env = _reply_env("claude")
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        [exe, "--resume", sid, "-p"],
        input=text,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        env=env,
        timeout=timeout,
        **kw,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _hidden_run(argv, text, timeout, cwd=None, env=None):
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        argv,
        input=text,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        env=env,
        timeout=timeout,
        **kw,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _grok_argv(exe, sid, text):
    """argv for `grok-build desktop send`. "--" ends option parsing so text that starts with "-" stays text.
    A Windows .cmd / .bat shim re-parses argv through cmd.exe, so there text with cmd metacharacters is refused."""
    if os.name == "nt" and str(exe).lower().endswith((".cmd", ".bat")) and _CMD_META.search(text):
        raise LiveReplyError(
            "bad_input",
            "This Grok Build install cannot take quotes, %, !, ^, &, |, <, > or line breaks in a reply. "
            "Remove them or answer in Grok Build.",
            400,
        )
    return [exe, "desktop", "send", "--", sid, text]


def _default_grok_reply_runner(exe, sid, text, cwd, timeout=45, env=None):
    """Send text to a running Grok Build / Cursor desktop thread. Does not launch the GUI."""
    return _hidden_run(_grok_argv(exe, sid, text), None, min(int(timeout or 45), 45), None,
                       env if env is not None else _reply_env("grok-build"))


def _cli_fallback_dirs(home, env, is_windows):
    """Folders where npm / the vendor installer put command-line tools, for a server whose PATH misses them."""
    dirs = []
    if is_windows:
        for var, sub in (("APPDATA", "npm"), ("LOCALAPPDATA", os.path.join("Programs", "claude"))):
            if env.get(var):
                dirs.append(os.path.join(env[var], sub))
        if env.get("NVM_SYMLINK"):  # nvm-windows keeps the active node (and its global tools) here
            dirs.append(env["NVM_SYMLINK"])
    else:
        dirs += ["/usr/local/bin", "/opt/homebrew/bin"]
        nvm = os.path.join(home, ".nvm", "versions", "node")
        try:
            dirs += [os.path.join(nvm, v, "bin") for v in sorted(os.listdir(nvm), reverse=True)[:5]]
        except OSError:
            pass
    dirs += [os.path.join(home, ".claude", "local"), os.path.join(home, ".local", "bin"),
             os.path.join(home, ".npm-global", "bin")]
    return dirs


def find_cli(name, which=None, home=None, env=None, is_windows=None):
    """Path of a CLI: PATH first, then the usual install folders (a server started from a menu, a service or a
    task has a shorter PATH than your terminal). Only a plain file with the exact tool name is returned, and never
    one in a folder other users can write to."""
    exe = (which or shutil.which)(name)
    if exe:
        return exe
    home = home or os.path.expanduser("~")
    env = os.environ if env is None else env
    win = (os.name == "nt") if is_windows is None else is_windows
    names = [name + ext for ext in (".cmd", ".exe", ".bat")] if win else [name]
    for d in _cli_fallback_dirs(home, env, win):
        for fn in names:
            cand = os.path.join(d, fn)
            try:
                if not os.path.isfile(cand):
                    continue
                if not win and (os.stat(d).st_mode & 0o002 or not os.access(cand, os.X_OK)):
                    continue
            except OSError:
                continue
            return cand
    return None


def _default_codex_reply_runner(exe, sid, text, cwd, timeout=REPLY_TIMEOUT, env=None):
    """Resume a Codex session non-interactively and pass the reply on stdin."""
    return _hidden_run([exe, "exec", "resume", sid], text, timeout, cwd if cwd and os.path.isdir(cwd) else None,
                       env if env is not None else _reply_env("codex"))


def check_reply_cwd(cwd, roots=()):
    """Real path of a reply working folder, or LiveReplyError. Refuses UNC / device paths, roots and sensitive
    folders (pathcheck) before touching the disk, then, when workspace roots are configured, anything outside
    them."""
    try:
        full = pathcheck.check_local_path(cwd)
    except pathcheck.UnsafePath:
        raise LiveReplyError("bad_cwd", "That session's working folder is not an allowed local folder.", 403)
    if not os.path.isdir(full):
        raise LiveReplyError("not_found", "Could not locate that Claude session's working folder on disk.", 404)
    real = os.path.realpath(full)
    good_roots = [r for r in (roots or ()) if isinstance(r, str) and r.strip() and pathcheck.is_safe_local_path(r)]
    if not good_roots:
        return real
    for r in good_roots:
        rr = os.path.realpath(os.path.abspath(os.path.expanduser(r)))
        try:
            if os.path.normcase(os.path.commonpath([rr, real])) == os.path.normcase(rr):
                return real
        except ValueError:  # different drives
            continue
    raise LiveReplyError("cwd_outside_workspace",
                         "That session's working folder is outside the tracked repos and workspace roots.", 403)


class LiveReplyManager:
    """Safely send follow-up replies to Claude Code sessions directly from the Live browser panel."""

    def __init__(self, projects_root, safe_text, on_change=None, runner=None, which=None, kill_check=None,
                 grok_runner=None, codex_runner=None, enabled=None, audit=None, roots=None, env_extra=None):
        """enabled: callable, False turns browser replies off (liveReply setting). audit: callable returning the
        safety.AuditLog (or None); every reply is written there BEFORE the process starts and is refused when
        it cannot be. roots: callable returning the workspace roots a reply cwd must sit in (empty = any safe
        local folder). env_extra: callable returning {source: [extra env keys]} (terminals.envAllow)."""
        self.root = projects_root
        self.safe_text = safe_text
        self.on_change = on_change
        self._runner = runner or (lambda exe, sid, text, cwd, timeout: _default_claude_reply_runner(
            exe, sid, text, cwd, timeout, env=self._child_env("claude")))
        self._grok_runner = grok_runner or (lambda exe, sid, text, cwd, timeout: _default_grok_reply_runner(
            exe, sid, text, cwd, timeout, env=self._child_env("grok-build")))
        self._codex_runner = codex_runner or (lambda exe, sid, text, cwd, timeout: _default_codex_reply_runner(
            exe, sid, text, cwd, timeout, env=self._child_env("codex")))
        self._which = which or find_cli
        self._kill_check = kill_check
        self._enabled = enabled
        self._audit_get = audit
        self._roots = roots
        self._env_extra = env_extra
        self._confirms = safety.ConfirmTokens()
        self._lock = threading.Lock()
        self._states = {}  # sid -> dict

    def enabled(self):
        if not callable(self._enabled):
            return True
        try:
            return bool(self._enabled())
        except Exception:  # noqa: BLE001
            return False

    def _child_env(self, source):
        extra = ()
        if callable(self._env_extra):
            try:
                m = self._env_extra() or {}
                key = "claude" if source == "claude" else "codex" if source == "codex" else source
                extra = tuple(k for k in (m.get(key) or ()) if isinstance(k, str))
            except Exception:  # noqa: BLE001
                extra = ()
        return _reply_env(source, extra)

    def _write_audit(self, action, sid, text, level, **extra):
        """Fail closed: True only when the row is on disk."""
        if not callable(self._audit_get):
            return False
        try:
            log = self._audit_get()
            if log is None:
                return False
            log.write(action, session_id=sid, text=text, level=level, via="live_reply", **extra)
            return True
        except Exception:  # noqa: BLE001  (AuditError or anything else: refuse)
            return False

    def available(self):
        return self.enabled() and bool(self._which("claude"))

    def sources(self):
        """Tools that can take a reply typed in Paneboard."""
        if not self.enabled():
            return []
        out = []
        if self._which("claude"):
            out.append("claude")
        if self._which("grok-build"):
            out.extend(GROK_DESKTOP_SOURCES)
        if self._which("codex"):
            out.append("codex")
        return out

    def states(self):
        now = time.time()
        with self._lock:
            stale = [k for k, v in self._states.items()
                     if v.get("status") != "running" and now - float(v.get("finishedAt") or 0) > REPLY_RETAIN_SECS]
            for k in stale:
                del self._states[k]
            return {k: dict(v) for k, v in self._states.items()}

    def _notify(self):
        if callable(self.on_change):
            try:
                self.on_change()
            except Exception:  # noqa: BLE001
                pass

    def submit(self, sid, text, confirm_token=None, source="claude"):
        """Validate, classify, and start a background reply. Returns a JSON-ready dict."""
        if not self.enabled():
            raise LiveReplyError("reply_disabled",
                                 "Replies from Paneboard are off (liveReply setting). Answer in the tool itself.", 403)
        if self._tripped():
            raise LiveReplyError("kill_switch", "Kill switch is tripped; reset it before sending replies.", 403)
        source = str(source or "claude").strip().lower()
        raw_sid = str(sid or "").strip()
        if source == "claude":
            sid = raw_sid.lower()
            if not UUID_RE.fullmatch(sid):
                raise LiveReplyError("bad_session", "Only Claude Code session UUIDs can receive browser replies.", 400)
        elif source in GROK_DESKTOP_SOURCES:
            sid = raw_sid.lower()
            if not UUID_RE.fullmatch(sid):
                raise LiveReplyError("bad_session", "That Grok / Cursor thread id is not a session UUID.", 400)
        elif source == "codex":
            sid = raw_sid
            if not (UUID_RE.fullmatch(sid.lower()) or REPLY_ID_RE.fullmatch(sid)):
                raise LiveReplyError("bad_session", "That Codex session id cannot receive a browser reply.", 400)
        else:
            label = REPLY_SOURCE_LABEL.get(source) or source or "This tool"
            raise LiveReplyError(
                "bad_session",
                "%s has no Paneboard reply path. Open that app and answer there." % label,
                400,
            )
        if not isinstance(text, str) or not text.strip() or len(text) > REPLY_MAX_TEXT:
            raise LiveReplyError("bad_input", "Message must be non-empty text of at most 8 KB.", 400)
        if confirm_token is not None and not (isinstance(confirm_token, str) and len(confirm_token) <= 200):
            raise LiveReplyError("bad_request", "confirm_token must be a short string.", 400)

        verdict = safety.classify_input(text, source, mode="heuristic")
        level = verdict.get("level")
        reasons = list(verdict.get("reasons") or [])
        if level == "block":
            self._write_audit("blocked", sid, text, "block", source=source, rules=verdict.get("rules") or None)
            raise LiveReplyError("blocked", "Paneboard blocked this input.", 403, {"reasons": reasons})
        if level == "confirm":
            if not (confirm_token and self._confirms.redeem(confirm_token, sid, text)):
                tok = self._confirms.issue(sid, text)
                return {
                    "needs_confirm": True,
                    "token": tok,
                    "level": "confirm",
                    "severity": verdict.get("severity") or "medium",
                    "reasons": reasons,
                    "preview": safety.preview(text),
                    "expires_in": int(self._confirms.ttl),
                }

        label = REPLY_SOURCE_LABEL.get(source, source)
        if source == "claude":
            exe = self._which("claude")
            runner = self._runner
            timeout = REPLY_TIMEOUT
            if not exe:
                raise LiveReplyError("unavailable", "Claude Code CLI (`claude`) was not found on PATH.", 503)
            cwd = _find_session_cwd(self.root, sid)
            if not cwd:
                raise LiveReplyError("not_found", "Could not locate that Claude session's working folder on disk.", 404)
            roots = ()
            if callable(self._roots):
                try:
                    roots = tuple(self._roots() or ())
                except Exception:  # noqa: BLE001
                    raise LiveReplyError("unavailable", "Could not check the session's working folder.", 503)
            cwd = check_reply_cwd(cwd, roots)
        elif source in GROK_DESKTOP_SOURCES:
            exe = self._which("grok-build")
            runner = self._grok_runner
            timeout = 45
            cwd = None
            if not exe:
                raise LiveReplyError("unavailable", "Grok Build CLI (`grok-build`) was not found on PATH. Open Grok Build and answer there.", 503)
            _grok_argv(exe, sid, text)  # refuse text a .cmd shim would re-parse, before anything is queued
        else:
            exe = self._which("codex")
            runner = self._codex_runner
            timeout = REPLY_TIMEOUT
            cwd = None
            if not exe:
                raise LiveReplyError("unavailable", "Codex CLI (`codex`) was not found on PATH.", 503)

        now = time.time()
        with self._lock:
            cur = self._states.get(sid)
            if cur and cur.get("status") == "running":
                raise LiveReplyError("already_running", "A reply is already running for this session.", 409)
            active_n = sum(1 for v in self._states.values() if v.get("status") == "running")
            if active_n >= REPLY_MAX_CONCURRENT:
                raise LiveReplyError("busy", "Too many replies running at once (%d max). Wait a moment." % REPLY_MAX_CONCURRENT, 429)
            self._states[sid] = {
                "status": "running",
                "sent": self.safe_text(safety.preview(text, 120), 120),
                "reply": "",
                "error": "",
                "startedAt": int(now),
                "finishedAt": 0,
            }

        def _refuse(code, message, status):
            with self._lock:
                self._states.pop(sid, None)
            raise LiveReplyError(code, message, status)

        # Audit row BEFORE the process starts; no row, no reply (fail closed).
        cwd_tag = os.path.basename(os.path.normpath(cwd)) if cwd else None
        if not self._write_audit("confirm" if level == "confirm" else "send", sid, text,
                                 "confirm" if level == "confirm" else "ok", source=source, cwd=cwd_tag,
                                 rules=verdict.get("rules") or None):
            _refuse("audit_failed", "Audit log could not be written; reply refused.", 503)
        if self._tripped():  # tripped while we were checking
            _refuse("kill_switch", "Kill switch is tripped; reset it before sending replies.", 403)
        self._notify()

        def _worker():
            try:
                rc, out, err = runner(exe, sid, text, cwd, timeout)
                raw_out = re.sub(r"\r\n?", "\n", safety.redact(out)).strip()
                red_out = self.safe_text(raw_out, 2000)
                red_err = self.safe_text(re.sub(r"\s+", " ", safety.redact(err)).strip(), 320)
                with self._lock:
                    st = self._states.get(sid)
                    if st is not None:
                        if rc == 0:
                            st["status"] = "done"
                            st["reply"] = red_out or ("Reply delivered to %s." % label)
                            st["error"] = ""
                        else:
                            st["status"] = "error"
                            st["error"] = red_err or ("%s exited with code %d." % (label, rc))
                        st["finishedAt"] = int(time.time())
            except subprocess.TimeoutExpired:
                with self._lock:
                    st = self._states.get(sid)
                    if st is not None:
                        st["status"] = "error"
                        st["error"] = "%s took longer than %ds (it may still be running)." % (label, timeout)
                        st["finishedAt"] = int(time.time())
            except LiveReplyError as exc:  # our own message, written for the user
                with self._lock:
                    st = self._states.get(sid)
                    if st is not None:
                        st["status"] = "error"
                        st["error"] = self.safe_text(exc.message, 200)
                        st["finishedAt"] = int(time.time())
            except Exception:  # noqa: BLE001  (never echo raw exception text: it can hold paths or secrets)
                with self._lock:
                    st = self._states.get(sid)
                    if st is not None:
                        st["status"] = "error"
                        st["error"] = "%s could not be started. Check that it is installed and try again." % label
                        st["finishedAt"] = int(time.time())
            finally:
                self._notify()

        threading.Thread(target=_worker, name="pb-live-reply", daemon=True).start()
        return {"ok": True, "queued": True, "sessionId": sid, "source": source, "status": "running"}

    def _tripped(self):
        """Kill switch check; an error reading it counts as tripped (fail closed)."""
        if not callable(self._kill_check):
            return False
        try:
            return bool(self._kill_check())
        except Exception:  # noqa: BLE001
            return True
