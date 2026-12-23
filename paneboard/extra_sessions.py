"""Codex, Cursor AI, Cursor Bot, and Cursor Build conversations for Paneboard. Stdlib only, read-only.

Reads ONLY local session/transcript files under:
  - ~/.codex/sessions/**/*.jsonl, ~/.codex/archived_sessions/**/*.jsonl, and (read-only) ~/.codex/state_5.sqlite
  - ~/.cursor/projects/<project>/agent-transcripts/<id>/<id>.jsonl (or <id>.jsonl)
  - Optional read-only metadata from Cursor globalStorage/state.vscdb (composerHeaders) for titles/classification

Nothing is ever written, and no CLI is ever executed. Text leaving this module passes through `safe_text`.
Tool outputs are never returned: only tool names and short redacted summaries.
"""
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
from collections import deque
from datetime import datetime, timezone

SOURCE_IDS = ("codex", "cursor", "cursor-bot", "cursor-build", "grok-build", "gemini", "copilot")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,128}$")
HEAD_BYTES = 96 * 1024
TAIL_BYTES = 16 * 1024
HUGE = 2 * 1024 * 1024
TURN_CAP = 400
TURN_TEXT = 4000
TOOL_SUMMARY = 200
TOOLS_PER_TURN = 60
SUMMARY_KEYS = (
    "command", "CommandLine", "Command", "file_path", "path", "AbsolutePath",
    "TargetFile", "FilePath", "pattern", "glob_pattern", "query", "url", "URL",
    "description", "prompt", "working_directory",
)
_USER_QUERY_RE = re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.S | re.I)
_XML_TAG_RE = re.compile(r"<(?:open_and_recently_viewed_files|system_reminder|system_notification|user_info|agent_transcripts|available_subagent_types|available_subagent_models|agent_skills|dynamic_tool_catalog|attached_files|timestamp|message_address)\b[^>]*>.*?</(?:open_and_recently_viewed_files|system_reminder|system_notification|user_info|agent_transcripts|available_subagent_types|available_subagent_models|agent_skills|dynamic_tool_catalog|attached_files|timestamp|message_address)>", re.S | re.I)


def iso(ts):
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OSError, OverflowError):
        return ""


def _parse_ts(v):
    if isinstance(v, bool) or v is None:
        return 0.0
    if isinstance(v, (int, float)):
        x = float(v)
        return x / 1000.0 if x > 1e11 else (x if x > 0 else 0.0)
    try:
        s = str(v).strip()
        if not s:
            return 0.0
        if re.match(r"^\d+(\.\d+)?$", s):
            x = float(s)
            return x / 1000.0 if x > 1e11 else x
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (ValueError, OSError, OverflowError):
        return 0.0


def _clean_prompt(text):
    if not isinstance(text, str):
        return ""
    m = _USER_QUERY_RE.search(text)
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip()
    cleaned = _XML_TAG_RE.sub(" ", text)
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, str):
                parts.append(b)
            elif isinstance(b, dict):
                t = b.get("text")
                if isinstance(t, str) and t.strip():
                    parts.append(t)
        return "\n".join(parts)
    return ""


def _tool_summary(inp):
    if not isinstance(inp, dict):
        return ""
    for k in SUMMARY_KEYS:
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            return re.sub(r"\s+", " ", v[:600])
    for v in inp.values():
        if isinstance(v, str) and v.strip():
            return re.sub(r"\s+", " ", v[:600])
    return ""


def _project_label(raw):
    s = str(raw or "").strip().replace("\\", "/").rstrip("/")
    if not s:
        return "unknown"
    if "/" in s:
        return s.rsplit("/", 1)[-1] or "unknown"
    # Cursor project folder encoding: c-Users-name-Documents-repo -> last meaningful segment
    if re.match(r"^[A-Za-z]-Users-", s) or s.startswith("-Users-"):
        parts = [p for p in s.split("-") if p]
        if parts:
            return parts[-1]
    return s


def _default_cursor_vscdb():
    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
    elif sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "Cursor", "User", "globalStorage", "state.vscdb")


def _classify_cursor_source(sid, raw_head, meta):
    """Classify a Cursor transcript into cursor-bot, cursor-build, or cursor."""
    sid_l = str(sid or "").lower()
    if sid_l.startswith("bc-"):
        return "cursor-bot"
    if isinstance(meta, dict):
        stype = str(meta.get("subagentTypeName") or "").lower()
        name = str(meta.get("name") or "").lower()
        if "bot" in stype or "bugbot" in name or "cursor bot" in name:
            return "cursor-bot"
        if "build" in stype or "cursor build" in name or "grok build" in name:
            return "cursor-build"
    if isinstance(raw_head, (bytes, bytearray)):
        low = raw_head[:16384].lower()
        if b"<user_query>" in low or b"grok build" in low or b"cursor build" in low:
            return "cursor-build"
    return "cursor"


class ExtraSessions:
    def __init__(self, codex_root, cursor_root, safe_text, active_secs=120, cursor_vscdb=None, grok_root=None):
        self.codex_root = codex_root
        self.cursor_root = cursor_root
        self.grok_root = grok_root if grok_root is not None else os.path.join(os.path.expanduser("~"), ".grok")
        self.safe = safe_text
        self.active_secs = active_secs
        self.cursor_vscdb = cursor_vscdb if cursor_vscdb is not None else _default_cursor_vscdb()
        self._lock = threading.Lock()
        self._index = {}  # (source, id) -> path
        self._head_cache = {}  # path -> (size, mtime_ns, head_dict)
        self._cursor_hdr_cache = None  # (stat_sig, headers_dict)
        self._codex_db_cache = None    # (stat_sig, rows_list)

    @staticmethod
    def _sqlite_ro_uri(path):
        norm = os.path.abspath(path).replace("\\", "/")
        if not norm.startswith("/"):
            norm = "/" + norm
        return "file://" + urllib.parse.quote(norm, safe="/:") + "?mode=ro"

    @staticmethod
    def _db_sig(path):
        sig = []
        for cand in (path, path + "-wal"):
            try:
                st = os.stat(cand)
                sig.append((st.st_size, st.st_mtime_ns))
            except OSError:
                sig.append(None)
        return tuple(sig)

    # ------------------------------------------------------------------ helpers
    def _cursor_headers(self):
        """Read-only lookup of Cursor composerHeaders keyed by composerId (stat-cached)."""
        p = self.cursor_vscdb
        if not p or not os.path.isfile(p):
            return {}
        sig = self._db_sig(p)
        with self._lock:
            hit = self._cursor_hdr_cache
            if hit and hit[0] == sig:
                return hit[1]
        out = {}
        try:
            uri = self._sqlite_ro_uri(p)
            con = sqlite3.connect(uri, uri=True, timeout=0.5)
            try:
                cur = con.execute("SELECT composerId, createdAt, lastUpdatedAt, subagentTypeName, value FROM composerHeaders")
                for cid, created, updated, stype, val in cur.fetchall():
                    if not cid:
                        continue
                    rec = {"createdAt": created, "lastUpdatedAt": updated, "subagentTypeName": stype or ""}
                    if isinstance(val, str) and val:
                        try:
                            o = json.loads(val)
                            if isinstance(o, dict):
                                rec["name"] = o.get("name") or ""
                                rec["subtitle"] = o.get("subtitle") or ""
                                rec["unifiedMode"] = o.get("unifiedMode") or ""
                        except ValueError:
                            pass
                    out[str(cid)] = rec
            finally:
                con.close()
        except Exception:  # noqa: BLE001
            return {}
        with self._lock:
            self._cursor_hdr_cache = (sig, out)
        return out

    def _scan_jsonl_head(self, path, size):
        mtime_ns = 0
        try:
            st = os.stat(path)
            size, mtime_ns = st.st_size, st.st_mtime_ns
        except OSError:
            pass
        with self._lock:
            hit = self._head_cache.get(path)
            if hit and hit[0] == size and hit[1] == mtime_ns:
                return hit[2]
        res = {"prompt": "", "started": 0.0, "cwd": "", "branch": "", "count": 0, "raw": b""}
        try:
            with open(path, "rb") as f:
                data = f.read(HEAD_BYTES)
        except OSError:
            return res
        res["raw"] = data[:16384]
        for raw in data.split(b"\n"):
            if not raw.strip() or len(raw) > HUGE:
                continue
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(o, dict):
                continue
            if not res["started"]:
                res["started"] = _parse_ts(o.get("timestamp") or o.get("created_at"))
            # Codex session_meta
            if o.get("type") == "session_meta" and isinstance(o.get("payload"), dict):
                pl = o["payload"]
                res["cwd"] = res["cwd"] or str(pl.get("cwd") or "")
                git = pl.get("git") if isinstance(pl.get("git"), dict) else {}
                res["branch"] = res["branch"] or str(git.get("branch") or "")
                res["started"] = res["started"] or _parse_ts(pl.get("timestamp"))
                continue
            role, text = self._extract_turn_brief(o)
            if role in ("user", "assistant"):
                res["count"] += 1
            if role == "user" and not res["prompt"] and text:
                res["prompt"] = _clean_prompt(text)
        with self._lock:
            if len(self._head_cache) >= 500:
                for old in list(self._head_cache)[:100]:
                    self._head_cache.pop(old, None)
            self._head_cache[path] = (size, mtime_ns, res)
        return res

    def _extract_turn_brief(self, o):
        # Format 1: Cursor agent-transcripts {"role": "user"|"assistant", "message": {"content": [...]}}
        role = o.get("role")
        if role in ("user", "assistant"):
            msg = o.get("message")
            content = msg.get("content") if isinstance(msg, dict) else o.get("content")
            return role, _extract_text(content)
        # Format 2: Codex response_item / event_msg
        t = o.get("type")
        pl = o.get("payload") if isinstance(o.get("payload"), dict) else {}
        if t == "response_item":
            pr = pl.get("role")
            if pr in ("user", "assistant"):
                return pr, _extract_text(pl.get("content"))
        if t == "event_msg":
            pt = pl.get("type")
            if pt == "user_message":
                return "user", str(pl.get("message") or pl.get("text") or "")
            if pt == "agent_message":
                return "assistant", str(pl.get("message") or pl.get("text") or "")
        # Format 3: Generic {"type": "user"|"assistant", "message": {"content": ...}}
        if t in ("user", "assistant") and isinstance(o.get("message"), dict):
            return t, _extract_text(o["message"].get("content"))
        return None, ""

    # ------------------------------------------------------------------ list
    def _list_codex(self, now, idx):
        rows = []
        seen_ids = set()
        root = self.codex_root
        if not root or not os.path.isdir(root):
            return rows

        # 1. Walk ~/.codex/sessions and ~/.codex/archived_sessions
        for sub in ("sessions", "archived_sessions"):
            base = os.path.join(root, sub)
            if not os.path.isdir(base):
                continue
            for dirpath, _dirs, files in os.walk(base):
                for fn in files:
                    if not fn.endswith(".jsonl"):
                        continue
                    sid = fn[:-6]
                    if not SAFE_ID_RE.match(sid) or sid in seen_ids:
                        continue
                    p = os.path.join(dirpath, fn)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    if st.st_size <= 0:
                        continue
                    seen_ids.add(sid)
                    idx[("codex", sid)] = p
                    head = self._scan_jsonl_head(p, st.st_size)
                    cwd = head["cwd"]
                    rows.append({
                        "id": sid,
                        "source": "codex",
                        "project": _project_label(cwd) if cwd else "codex",
                        "projectDir": "",
                        "cwd": cwd,
                        "gitBranch": self.safe(head["branch"], 60),
                        "firstPrompt": self.safe(head["prompt"], 160),
                        "title": "",
                        "lastActivity": iso(st.st_mtime),
                        "startedAt": iso(head["started"] or st.st_mtime),
                        "sizeBytes": st.st_size,
                        "messageCount": head["count"],
                        "active": (now - st.st_mtime) <= self.active_secs,
                    })

        # 2. Read-only fallback from ~/.codex/state_5.sqlite threads table (stat-cached)
        db_path = os.path.join(root, "state_5.sqlite")
        if os.path.isfile(db_path):
            sig = self._db_sig(db_path)
            db_rows = None
            with self._lock:
                hit = self._codex_db_cache
                if hit and hit[0] == sig:
                    db_rows = hit[1]
            if db_rows is None:
                db_rows = []
                try:
                    uri = self._sqlite_ro_uri(db_path)
                    con = sqlite3.connect(uri, uri=True, timeout=0.5)
                    try:
                        cur = con.execute(
                            "SELECT id, rollout_path, created_at, updated_at, cwd, title, git_branch, first_user_message "
                            "FROM threads WHERE archived = 0 ORDER BY updated_at DESC LIMIT 200"
                        )
                        db_rows = cur.fetchall()
                    finally:
                        con.close()
                except Exception:  # noqa: BLE001
                    db_rows = []
                with self._lock:
                    self._codex_db_cache = (sig, db_rows)
            for sid, rpath, created, updated, cwd, title, branch, first_msg in db_rows:
                sid = str(sid or "")
                if not SAFE_ID_RE.match(sid) or sid in seen_ids:
                    continue
                seen_ids.add(sid)
                ts_u = _parse_ts(updated) or _parse_ts(created)
                ts_c = _parse_ts(created) or ts_u
                size = 0
                if isinstance(rpath, str) and rpath and os.path.isfile(rpath):
                    idx[("codex", sid)] = rpath
                    try:
                        size = os.path.getsize(rpath)
                    except OSError:
                        size = 0
                rows.append({
                    "id": sid,
                    "source": "codex",
                    "project": _project_label(cwd) if cwd else "codex",
                    "projectDir": "",
                    "cwd": str(cwd or ""),
                    "gitBranch": self.safe(str(branch or ""), 60),
                    "firstPrompt": self.safe(_clean_prompt(str(first_msg or "")), 160),
                    "title": self.safe(str(title or ""), 120),
                    "lastActivity": iso(ts_u),
                    "startedAt": iso(ts_c),
                    "sizeBytes": size,
                    "messageCount": 0,
                    "active": ts_u > 0 and (now - ts_u) <= self.active_secs,
                })
        return rows

    def _grok_session_meta(self):
        """Read-only lookup of Grok Build daemon session metadata (meta.json + live sqlite WAL mtimes)."""
        out = {}
        root = self.grok_root
        if not root:
            return out
        sdir = os.path.join(root, "agent-host-daemon", "sessions")
        if not os.path.isdir(sdir):
            return out
        try:
            entries = os.listdir(sdir)
        except OSError:
            return out
        for sid in entries:
            if not SAFE_ID_RE.match(sid):
                continue
            sp = os.path.join(sdir, sid)
            if not os.path.isdir(sp):
                continue
            mp = os.path.join(sp, "meta.json")
            data = {}
            live_mt = 0.0
            if os.path.isfile(mp):
                try:
                    with open(mp, "rb") as f:
                        o = json.loads(f.read(65536))
                    if isinstance(o, dict):
                        data = o
                except Exception:  # noqa: BLE001
                    data = {}
            updated = _parse_ts(data.get("updatedAtMs") or data.get("updatedAt"))
            if updated:
                live_mt = updated
            else:
                try:
                    live_mt = os.path.getmtime(mp)
                except OSError:
                    pass
            wal = os.path.join(sp, "session.sqlite-wal")
            try:
                wst = os.stat(wal)
                if wst.st_size > 0:
                    live_mt = max(live_mt, wst.st_mtime)
            except OSError:
                pass
            ws = data.get("workspacePaths")
            cwd = ""
            if isinstance(ws, list):
                for item in ws:
                    if isinstance(item, str) and item.strip():
                        cwd = item.strip()
                        break
            out[sid] = {
                "title": str(data.get("title") or "").strip(),
                "cwd": cwd,
                "createdAt": _parse_ts(data.get("createdAtMs") or data.get("createdAt")),
                "updatedAt": updated,
                "liveMtime": live_mt,
                "isArchived": bool(data.get("isArchived")),
            }
        return out

    def _cursor_transcript_map(self):
        """Map session id -> (pdir, path, stat) under ~/.cursor/projects/*/agent-transcripts."""
        out = {}
        root = self.cursor_root
        if not root or not os.path.isdir(root):
            return out
        projects_dir = os.path.join(root, "projects")
        if not os.path.isdir(projects_dir):
            return out
        try:
            pdirs = os.listdir(projects_dir)
        except OSError:
            return out
        for pdir in pdirs:
            tdir = os.path.join(projects_dir, pdir, "agent-transcripts")
            if not os.path.isdir(tdir):
                continue
            try:
                entries = os.listdir(tdir)
            except OSError:
                continue
            for entry in entries:
                ep = os.path.join(tdir, entry)
                if os.path.isdir(ep):
                    sid = entry
                    p = os.path.join(ep, sid + ".jsonl")
                elif entry.endswith(".jsonl"):
                    sid = entry[:-6]
                    p = ep
                else:
                    continue
                if not SAFE_ID_RE.match(sid) or not os.path.isfile(p):
                    continue
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if st.st_size <= 0:
                    continue
                prev = out.get(sid)
                if prev is None or st.st_mtime > prev[2].st_mtime:
                    out[sid] = (pdir, p, st)
        return out

    def _list_cursor(self, now, idx, seen_grok_ids=None, headers=None, cursor_map=None):
        rows = []
        seen_grok = seen_grok_ids or set()
        if cursor_map is None:
            cursor_map = self._cursor_transcript_map()
        if not cursor_map:
            return rows
        if headers is None:
            headers = self._cursor_headers()
        for sid, (pdir, p, st) in cursor_map.items():
            if sid in seen_grok:
                continue
            head = self._scan_jsonl_head(p, st.st_size)
            meta = headers.get(sid) or {}
            src = _classify_cursor_source(sid, head["raw"], meta)
            idx[(src, sid)] = p
            last_ts = max(st.st_mtime, _parse_ts(meta.get("lastUpdatedAt")))
            start_ts = _parse_ts(meta.get("createdAt")) or head["started"] or st.st_mtime
            rows.append({
                "id": sid,
                "source": src,
                "project": _project_label(pdir),
                "projectDir": pdir,
                "cwd": "",
                "gitBranch": self.safe(head["branch"], 60),
                "firstPrompt": self.safe(head["prompt"], 160),
                "title": self.safe(str(meta.get("name") or ""), 120),
                "lastActivity": iso(last_ts),
                "startedAt": iso(start_ts),
                "sizeBytes": st.st_size,
                "messageCount": head["count"],
                "active": (now - last_ts) <= self.active_secs,
            })
        return rows

    def _list_grok_build(self, now, idx, seen_cursor_ids=None, headers=None, cursor_map=None):
        rows = []
        root = self.grok_root
        if not root or not os.path.isdir(root):
            return rows
        seen_cursor = seen_cursor_ids or set()
        if headers is None:
            headers = self._cursor_headers()
        if cursor_map is None:
            cursor_map = self._cursor_transcript_map()
        daemon_meta = self._grok_session_meta()
        by_sid = {}  # sid -> (pdir, path, st)

        base = os.path.join(root, "agent-host-daemon", "projects")
        if os.path.isdir(base):
            try:
                pdirs = os.listdir(base)
            except OSError:
                pdirs = []
            for pdir in pdirs:
                tdir = os.path.join(base, pdir, "agent-transcripts")
                if not os.path.isdir(tdir):
                    continue
                try:
                    entries = os.listdir(tdir)
                except OSError:
                    continue
                for entry in entries:
                    ep = os.path.join(tdir, entry)
                    if os.path.isdir(ep):
                        sid = entry
                        p = os.path.join(ep, sid + ".jsonl")
                    elif entry.endswith(".jsonl"):
                        sid = entry[:-6]
                        p = ep
                    else:
                        continue
                    if not SAFE_ID_RE.match(sid) or sid in seen_cursor or not os.path.isfile(p):
                        continue
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    if st.st_size <= 0:
                        continue
                    prev = by_sid.get(sid)
                    if prev is None or st.st_mtime > prev[2].st_mtime:
                        by_sid[sid] = (pdir, p, st)

        # Include live or titled Grok Build sessions present in agent-host-daemon/sessions
        # even before their .jsonl flushes under ~/.grok/.../projects (or when only mirrored in ~/.cursor).
        for sid, gm in daemon_meta.items():
            if sid in by_sid or sid in seen_cursor:
                continue
            if gm.get("isArchived"):
                continue
            cm = cursor_map.get(sid)
            if cm is not None:
                by_sid[sid] = cm
                continue
            is_live = gm.get("liveMtime", 0.0) > 0 and (now - gm["liveMtime"]) <= self.active_secs
            if gm.get("title") or is_live:
                by_sid[sid] = ("", "", None)

        for sid, (pdir, p, st) in by_sid.items():
            gm = daemon_meta.get(sid) or {}
            cm = cursor_map.get(sid)
            # Prefer the freshest transcript mirror if both ~/.grok and ~/.cursor hold this sid.
            best_p, best_st = p, st
            if cm is not None:
                _, cp, cst = cm
                if best_st is None or cst.st_mtime > best_st.st_mtime:
                    best_p, best_st = cp, cst
                if not pdir:
                    pdir = cm[0]
            head = self._scan_jsonl_head(best_p, best_st.st_size) if (best_p and best_st) else {
                "prompt": "", "started": 0.0, "cwd": "", "branch": "", "count": 0, "raw": b"",
            }
            if best_p:
                idx[("grok-build", sid)] = best_p
            meta = headers.get(sid) or {}
            cwd = gm.get("cwd") or head["cwd"] or ""
            title = gm.get("title") or str(meta.get("name") or "")
            last_ts = max(
                best_st.st_mtime if best_st else 0.0,
                st.st_mtime if st else 0.0,
                gm.get("updatedAt") or 0.0,
                gm.get("liveMtime") or 0.0,
                _parse_ts(meta.get("lastUpdatedAt")),
            )
            start_ts = gm.get("createdAt") or _parse_ts(meta.get("createdAt")) or head["started"] or last_ts
            proj = _project_label(cwd) if cwd else _project_label(pdir)
            rows.append({
                "id": sid,
                "source": "grok-build",
                "project": proj,
                "projectDir": pdir,
                "cwd": cwd,
                "gitBranch": self.safe(head["branch"], 60),
                "firstPrompt": self.safe(head["prompt"] or title, 160),
                "title": self.safe(title, 120),
                "lastActivity": iso(last_ts),
                "startedAt": iso(start_ts),
                "sizeBytes": best_st.st_size if best_st else 0,
                "messageCount": head["count"],
                "active": last_ts > 0 and (now - last_ts) <= self.active_secs,
            })
        return rows

    def _list_gemini(self, now, idx):
        rows = []
        base = os.path.join(os.path.expanduser("~"), ".gemini", "tmp")
        if not os.path.isdir(base):
            return rows
        for dirpath, _dirs, files in os.walk(base):
            if os.path.basename(dirpath) != "chats":
                continue
            for fn in files:
                if not fn.endswith(".json"):
                    continue
                sid = fn[:-5]
                if not SAFE_ID_RE.match(sid):
                    continue
                p = os.path.join(dirpath, fn)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if st.st_size <= 0 or st.st_size > 20 * 1024 * 1024:
                    continue
                prompt, msg_count = "", 0
                try:
                    with open(p, "rb") as f:
                        o = json.loads(f.read(HEAD_BYTES))
                    if isinstance(o, dict) and isinstance(o.get("messages"), list):
                        msg_count = len(o["messages"])
                        for m in o["messages"]:
                            if isinstance(m, dict) and m.get("type") == "user":
                                prompt = _clean_prompt(_extract_text(m.get("content")))
                                if prompt:
                                    break
                except Exception:  # noqa: BLE001
                    pass
                idx[("gemini", sid)] = p
                rows.append({
                    "id": sid,
                    "source": "gemini",
                    "project": "gemini",
                    "projectDir": "",
                    "cwd": "",
                    "gitBranch": "",
                    "firstPrompt": self.safe(prompt, 160),
                    "title": "",
                    "lastActivity": iso(st.st_mtime),
                    "startedAt": iso(st.st_mtime),
                    "sizeBytes": st.st_size,
                    "messageCount": msg_count,
                    "active": (now - st.st_mtime) <= self.active_secs,
                })
        return rows

    def _list_copilot(self, now, idx):
        rows = []
        base = os.path.join(os.path.expanduser("~"), ".copilot", "session-state")
        if not os.path.isdir(base):
            return rows
        try:
            files = os.listdir(base)
        except OSError:
            return rows
        for fn in files:
            if not fn.endswith(".jsonl"):
                continue
            sid = fn[:-6]
            if not SAFE_ID_RE.match(sid):
                continue
            p = os.path.join(base, fn)
            try:
                st = os.stat(p)
            except OSError:
                continue
            if st.st_size <= 0:
                continue
            head = self._scan_jsonl_head(p, st.st_size)
            idx[("copilot", sid)] = p
            rows.append({
                "id": sid,
                "source": "copilot",
                "project": _project_label(head["cwd"]) if head["cwd"] else "copilot",
                "projectDir": "",
                "cwd": head["cwd"],
                "gitBranch": self.safe(head["branch"], 60),
                "firstPrompt": self.safe(head["prompt"], 160),
                "title": "",
                "lastActivity": iso(st.st_mtime),
                "startedAt": iso(head["started"] or st.st_mtime),
                "sizeBytes": st.st_size,
                "messageCount": head["count"],
                "active": (now - st.st_mtime) <= self.active_secs,
            })
        return rows

    def list_rows(self):
        now = time.time()
        idx = {}
        headers = self._cursor_headers()
        cursor_map = self._cursor_transcript_map()
        grok_rows = self._list_grok_build(now, idx, headers=headers, cursor_map=cursor_map)
        seen_grok = {r["id"] for r in grok_rows}
        cursor_rows = self._list_cursor(now, idx, seen_grok_ids=seen_grok, headers=headers, cursor_map=cursor_map)
        rows = (
            self._list_codex(now, idx)
            + grok_rows
            + cursor_rows
            + self._list_gemini(now, idx)
            + self._list_copilot(now, idx)
        )
        with self._lock:
            self._index = idx
        return rows

    def transcript_path(self, source, sid):
        """Absolute transcript path for a listed session, or None. Not for API responses."""
        if source not in SOURCE_IDS or not isinstance(sid, str) or not SAFE_ID_RE.match(sid):
            return None
        with self._lock:
            path = self._index.get((source, sid))
        if path and os.path.isfile(path):
            return path
        return None

    # ------------------------------------------------------------------ detail
    def _read_turns(self, path):
        turns = deque(maxlen=TURN_CAP)
        total = 0
        with open(path, "rb") as f:
            while True:
                raw = f.readline(HUGE + 1)
                if not raw:
                    break
                if len(raw) > HUGE:
                    # Skip the rest of an oversized single line without buffering it into RAM.
                    while raw and not raw.endswith(b"\n"):
                        raw = f.readline(HUGE + 1)
                    continue
                if not raw.strip():
                    continue
                try:
                    o = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(o, dict):
                    continue
                role, text = self._extract_turn_brief(o)
                tools = []
                # Extract tool_use blocks when present in message.content
                msg = o.get("message") if isinstance(o.get("message"), dict) else {}
                content = msg.get("content") if isinstance(msg.get("content"), list) else (
                    o.get("content") if isinstance(o.get("content"), list) else []
                )
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        tools.append({
                            "name": str(b.get("name") or "tool")[:60],
                            "summary": _tool_summary(b.get("input")),
                        })
                if role == "user":
                    text = _clean_prompt(text)
                if role not in ("user", "assistant") or (not text.strip() and not tools):
                    continue
                ts = iso(_parse_ts(o.get("timestamp") or o.get("created_at")))
                if role == "assistant" and turns and turns[-1]["role"] == "assistant":
                    if text.strip():
                        turns[-1]["_text"].append(text.strip())
                    turns[-1]["tools"].extend(tools)
                else:
                    total += 1
                    turns.append({"role": role, "ts": ts, "_text": [text.strip()] if text.strip() else [], "tools": tools})
        out = []
        for tr in turns:
            extra = max(0, len(tr["tools"]) - TOOLS_PER_TURN)
            tools = [{"name": x["name"], "summary": self.safe(x["summary"], TOOL_SUMMARY)} for x in tr["tools"][:TOOLS_PER_TURN]]
            if extra:
                tools.append({"name": "+%d more" % extra, "summary": ""})
            out.append({
                "role": tr["role"],
                "ts": tr["ts"],
                "text": self.safe("\n\n".join(tr["_text"]).strip(), TURN_TEXT),
                "tools": tools,
            })
        return out, total

    def detail(self, source, sid):
        if source not in SOURCE_IDS or not isinstance(sid, str) or not SAFE_ID_RE.match(sid):
            return 400, {"error": "bad session id"}
        with self._lock:
            path = self._index.get((source, sid))
        if not path or not os.path.isfile(path):
            self.list_rows()
            with self._lock:
                path = self._index.get((source, sid))
        if not path or not os.path.isfile(path):
            return 404, {"error": "session not found"}
        t0 = time.time()
        try:
            st = os.stat(path)
            turns, total = self._read_turns(path)
        except OSError:
            return 404, {"error": "session not found"}
        meta = {
            "id": sid,
            "source": source,
            "project": _project_label(os.path.basename(os.path.dirname(os.path.dirname(path)))),
            "lastActivity": iso(st.st_mtime),
            "sizeBytes": st.st_size,
            "active": (time.time() - st.st_mtime) <= self.active_secs,
        }
        return 200, {
            "session": meta,
            "turns": turns,
            "totalTurns": total,
            "truncated": total > len(turns),
            "elapsedMs": int((time.time() - t0) * 1000),
        }
