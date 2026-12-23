"""Paneboard read-only Brain / Knowledge Vault (Obsidian / Markdown / RAG) backend.

Python 3 stdlib only, cross-platform (Windows/macOS/Linux), 100% read-only on the user's vault.
Config is stored atomically in a gitignored local JSON file (paneboard-brain.local.json, 0o600):
  {"path": "...", "label": "...", "kind": "obsidian|markdown|custom"}

Vault contents are never logged, and all returned titles/snippets are masked via redact_patterns.
"""
from collections import Counter
from datetime import datetime, timezone
import json
import os
import re
import threading

from . import io_util
from . import pathcheck
from . import redact_patterns

VALID_KINDS = ("obsidian", "markdown", "custom")
NOTE_EXTS = (".md", ".markdown", ".txt")
SKIP_DIRS = frozenset({".git", "node_modules", ".obsidian", ".trash", ".venv", "__pycache__"})

MAX_PATH_LEN = 500
MAX_LABEL_LEN = 120
MAX_QUERY_LEN = 200
MAX_SCAN_FILES = 2500
MAX_STATUS_READ_BYTES = 64 * 1024
MAX_SEARCH_READ_BYTES = 256 * 1024
MAX_RECENT_NOTES = 8
MAX_TOP_TAGS = 10
DEFAULT_SEARCH_LIMIT = 12
MAX_SEARCH_LIMIT = 12
SNIPPET_MAX_LEN = 220
TITLE_MAX_LEN = 160
REDACT_LABEL = "[redacted]"

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_INLINE_TAG_RE = re.compile(r"(?:^|[\s(\[,;])#([A-Za-z][A-Za-z0-9_/-]{0,63})(?=$|[\s.,;:!?)\]}])")
_WIKILINK_RE = re.compile(r"\[\[([^\[\]\n|#]+?)(?:#[^\[\]\n|]*)?(?:\|([^\[\]\n]+?))?\]\]")
_TAG_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_/-]{0,63}$")
_HEX_COLOR_RE = re.compile(r"^[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?(?:[0-9a-fA-F]{2})?$")
_WS_RE = re.compile(r"\s+")
_HOME_PREFIX_RE = re.compile(
    r"^(?:[A-Za-z]:)?[\\/](?:Users|home)[\\/][^\\/]+(?=[\\/]|$)|^/root(?=[\\/]|$)",
    re.I,
)
_UNC_MASK_RE = re.compile(r"^(?:\\\\|//)[^\\/\s]+(?:[\\/][^\\/\s]+){0,2}")
_MASK_CHAR = "\u2022"


def _mask_unc(match):
    sep = match.group(0)[0]
    parts = [p for p in re.split(r"[\\/]", match.group(0)) if p]
    return sep * 2 + sep.join([_MASK_CHAR] * len(parts))


def mask_home_path(path, home=None):
    """Mask the user's home directory prefix (and generic /Users/<x>, /home/<x>, C:\\Users\\<x>, /root, UNC host/share).

    Preserves non-home local paths, URLs, and GitHub slugs untouched. Never touches the filesystem.
    """
    if not isinstance(path, str) or not path:
        return path
    if path.startswith(("http://", "https://", "git@", "ssh://")):
        return path
    out = path
    h = os.path.expanduser("~") if home is None else home
    if isinstance(h, str) and h and h != "~" and len(h) > 3:
        h_clean = h.rstrip("\\/")
        for variant in (h_clean, h_clean.replace("\\", "/"), h_clean.replace("/", "\\")):
            if not variant:
                continue
            m = re.match(r"^" + re.escape(variant) + r"(?=[\\/]|$)", out, flags=re.I)
            if m:
                out = "~" + out[m.end():]
                break
    out = _UNC_MASK_RE.sub(_mask_unc, out)
    out = _HOME_PREFIX_RE.sub("~", out)
    return out


class BrainVaultError(Exception):
    """User-facing validation or vault error with an HTTP status code."""

    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = int(status)


def _iso_utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clip(text, limit):
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    return s[: max(1, limit - 1)].rstrip() + "\u2026"


def _mask(text):
    if not text:
        return ""
    return redact_patterns.mask(text, REDACT_LABEL)


def _resolved_is_inside(root, target):
    """True when two already-resolved paths are the same folder or the target is inside it.

    A trailing separator is required so a sibling such as vault-evil is not treated as vault.
    normpath and normcase make the comparison the same on macOS and Windows.
    """
    root_n = os.path.normcase(os.path.normpath(root))
    target_n = os.path.normcase(os.path.normpath(target))
    if not root_n or not target_n:
        return False
    if target_n == root_n:
        return True
    prefix = root_n if root_n.endswith(os.sep) else root_n + os.sep
    return target_n.startswith(prefix)


def _is_within_root(target_path, resolved_root):
    """Return True iff target_path resolves inside resolved_root (never escaping via symlinks).

    Both sides are realpath'd first. That folds macOS prefixes such as /tmp -> /private/tmp
    and Windows 8.3 short names into one canonical path before the containment check.
    """
    try:
        root = os.path.realpath(resolved_root)
        real = os.path.realpath(target_path)
    except OSError:
        return False
    return _resolved_is_inside(root, real)


def _is_note_file(name):
    low = name.lower()
    return low.endswith(NOTE_EXTS)


def _clean_tag(raw):
    if not isinstance(raw, str):
        return ""
    t = raw.strip().strip('"').strip("'").lstrip("#").strip()
    if not t or not _TAG_TOKEN_RE.fullmatch(t):
        return ""
    if _HEX_COLOR_RE.fullmatch(t):
        return ""
    if redact_patterns.secret_spans(t):
        return ""
    return t.lower()


def _parse_frontmatter(text):
    """Parse lightweight YAML frontmatter for title and tags without external deps.

    Returns (title_or_empty, list_of_clean_tags, body_text).
    """
    if not text or not text.startswith("---"):
        return "", [], text
    first_nl = text.find("\n")
    if first_nl < 0:
        return "", [], text
    if text[:first_nl].strip() != "---":
        return "", [], text
    lines = text[first_nl + 1 :].splitlines()
    end_idx = None
    for idx, line in enumerate(lines):
        if line.strip() in ("---", "..."):
            end_idx = idx
            break
    if end_idx is None:
        return "", [], text
    fm_lines = lines[:end_idx]
    body = "\n".join(lines[end_idx + 1 :])

    title = ""
    tags = []
    in_tags_list = False
    for line in fm_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if in_tags_list:
            if stripped.startswith("- "):
                val = stripped[2:].strip()
                t = _clean_tag(val)
                if t:
                    tags.append(t)
                continue
            if line[0] in (" ", "\t"):
                continue
            in_tags_list = False

        m = re.match(r"^\s*([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not m:
            continue
        key = m.group(1).lower()
        val = m.group(2).strip()
        if key == "title" and not title:
            title = val.strip('"').strip("'").strip()
        elif key in ("tags", "tag"):
            if not val:
                in_tags_list = True
            elif val.startswith("[") and val.endswith("]"):
                inner = val[1:-1]
                for part in inner.split(","):
                    t = _clean_tag(part)
                    if t:
                        tags.append(t)
            else:
                for part in re.split(r"[,\s]+", val):
                    t = _clean_tag(part)
                    if t:
                        tags.append(t)
    return title, tags, body


def _extract_note_meta(text, fallback_title):
    """Extract (title, headings, tags, wikilinks, body) from markdown/text content."""
    fm_title, fm_tags, body = _parse_frontmatter(text)
    headings = []
    h1_title = ""
    tag_set = []
    seen_tags = set()
    for t in fm_tags:
        if t not in seen_tags:
            seen_tags.add(t)
            tag_set.append(t)

    wikilinks = []
    seen_links = set()
    in_fence = False
    for line in body.splitlines():
        s = line.lstrip()
        if s.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        hm = _HEADING_RE.match(line)
        if hm:
            lvl = len(hm.group(1))
            htxt = hm.group(2).strip()
            if htxt:
                headings.append(htxt)
                if lvl == 1 and not h1_title:
                    h1_title = htxt
            continue
        clean_line = _INLINE_CODE_RE.sub(" ", line)
        for tm in _INLINE_TAG_RE.finditer(clean_line):
            t = _clean_tag(tm.group(1))
            if t and t not in seen_tags:
                seen_tags.add(t)
                tag_set.append(t)
        for wm in _WIKILINK_RE.finditer(clean_line):
            target = (wm.group(1) or "").strip()
            alias = (wm.group(2) or "").strip()
            for item in (target, alias):
                if item:
                    key = item.lower()
                    if key not in seen_links:
                        seen_links.add(key)
                        wikilinks.append(item)

    raw_title = fm_title or h1_title or fallback_title
    safe_title = _clip(_mask(_WS_RE.sub(" ", raw_title)), TITLE_MAX_LEN)
    return safe_title, headings, tag_set, wikilinks, body


def _read_text_bounded(path, max_bytes):
    try:
        with open(path, "rb") as fh:
            raw = fh.read(max_bytes)
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _build_snippet(redacted_body, terms, full_phrase):
    """Build a short redacted snippet around the best match in redacted_body."""
    flat = _WS_RE.sub(" ", redacted_body or "").strip()
    if not flat:
        return ""
    low = flat.lower()
    pos = -1
    if full_phrase:
        pos = low.find(full_phrase)
    if pos < 0:
        for t in terms:
            cand = low.find(t)
            if cand >= 0 and (pos < 0 or cand < pos):
                pos = cand
            if t.startswith("#") and len(t) > 1:
                cand2 = low.find(t[1:])
                if cand2 >= 0 and (pos < 0 or cand2 < pos):
                    pos = cand2
    if pos < 0:
        return _clip(_mask(flat), SNIPPET_MAX_LEN)

    half = SNIPPET_MAX_LEN // 2
    start = max(0, pos - half + 20)
    end = min(len(flat), start + SNIPPET_MAX_LEN)
    if end - start < SNIPPET_MAX_LEN and start > 0:
        start = max(0, end - SNIPPET_MAX_LEN)

    if start > 0:
        sp = flat.find(" ", start, min(len(flat), start + 24))
        if sp > 0 and sp < pos:
            start = sp + 1
    if end < len(flat):
        sp = flat.rfind(" ", max(start, end - 24), end)
        if sp > pos:
            end = sp

    frag = flat[start:end].strip()
    prefix = "\u2026" if start > 0 else ""
    suffix = "\u2026" if end < len(flat) else ""
    return _mask(prefix + frag + suffix)


def _validate_path(raw_path):
    if not isinstance(raw_path, str):
        raise BrainVaultError("bad_path", "Vault path must be a text string.", status=400)
    if "\x00" in raw_path or "\r" in raw_path or "\n" in raw_path:
        raise BrainVaultError("bad_path", "Vault path contains invalid characters.", status=400)
    if len(raw_path) > MAX_PATH_LEN:
        raise BrainVaultError("bad_path", "Vault path must be at most %d characters." % MAX_PATH_LEN, status=400)
    cleaned = raw_path.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] == '"':
        cleaned = cleaned[1:-1].strip()
    if not cleaned:
        raise BrainVaultError("bad_path", "Enter a local folder path for your knowledge vault.", status=400)
    if len(cleaned) > MAX_PATH_LEN:
        raise BrainVaultError("bad_path", "Vault path must be at most %d characters." % MAX_PATH_LEN, status=400)
    try:
        abs_path = pathcheck.check_local_path(cleaned)  # before any exists/isdir: no SMB lookups for UNC paths
    except pathcheck.UnsafePath as e:
        raise BrainVaultError("bad_path", e.message, status=400) from None
    if not os.path.exists(abs_path):
        raise BrainVaultError("not_found", "That folder does not exist on this machine.", status=404)
    if not os.path.isdir(abs_path):
        raise BrainVaultError("not_a_directory", "Vault path must be a folder, not a file.", status=400)
    try:
        os.listdir(abs_path)
    except OSError:
        raise BrainVaultError("unreadable", "Vault folder could not be read. Check folder permissions.", status=400) from None
    return os.path.realpath(abs_path)


def _validate_label(raw_label):
    if raw_label is None:
        return ""
    if not isinstance(raw_label, str):
        raise BrainVaultError("bad_label", "Label must be a text string.", status=400)
    if "\x00" in raw_label:
        raise BrainVaultError("bad_label", "Label contains invalid characters.", status=400)
    cleaned = _WS_RE.sub(" ", _CTRL_RE.sub(" ", raw_label)).strip()
    if len(cleaned) > MAX_LABEL_LEN:
        raise BrainVaultError("bad_label", "Label must be at most %d characters." % MAX_LABEL_LEN, status=400)
    return cleaned


def _validate_kind(raw_kind):
    if raw_kind is None or raw_kind == "":
        return "obsidian"
    if not isinstance(raw_kind, str):
        raise BrainVaultError("bad_kind", "Vault kind must be obsidian, markdown, or custom.", status=400)
    k = raw_kind.strip().lower()
    if k not in VALID_KINDS:
        raise BrainVaultError("bad_kind", "Vault kind must be obsidian, markdown, or custom.", status=400)
    return k


class BrainVaultStore:
    """Stores a single read-only local knowledge vault path and scans/searches it safely."""

    def __init__(self, config_path):
        self.config_path = config_path
        self._lock = threading.Lock()

    def _read_config(self):
        try:
            with open(self.config_path, "rb") as fh:
                data = json.loads(fh.read().decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        path = data.get("path")
        if not isinstance(path, str) or not path.strip() or "\x00" in path or len(path) > MAX_PATH_LEN:
            return None
        if not pathcheck.is_safe_local_path(path):
            return None  # a hand-edited UNC / sensitive path is treated as not configured (never touched)
        label = data.get("label") if isinstance(data.get("label"), str) else ""
        kind = data.get("kind") if isinstance(data.get("kind"), str) and data.get("kind") in VALID_KINDS else "obsidian"
        return {"path": path.strip(), "label": label.strip()[:MAX_LABEL_LEN], "kind": kind}

    def _atomic_write_config(self, payload):
        raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        io_util.atomic_write_bytes(self.config_path, raw, mode=0o600, fsync=True)

    def _unconfigured_status(self):
        return {
            "configured": False,
            "path": "",
            "label": "",
            "kind": "obsidian",
            "exists": False,
            "isObsidian": False,
            "noteCount": 0,
            "folderCount": 0,
            "totalBytes": 0,
            "recentNotes": [],
            "topTags": [],
            "error": None,
        }

    def _walk_notes(self, vault_root):
        """Yield (full_path, rel_path, stat_result) for bounded safe note files, plus folder_count."""
        notes = []
        folder_count = 0
        files_seen = 0
        seen_real = set()

        for root, dirs, names in os.walk(vault_root, followlinks=False):
            kept_dirs = []
            for d in dirs:
                if d.lower() in SKIP_DIRS:
                    continue
                full_d = os.path.join(root, d)
                if os.path.islink(full_d):
                    continue
                if not _is_within_root(full_d, vault_root):
                    continue
                kept_dirs.append(d)
            kept_dirs.sort(key=str.lower)
            dirs[:] = kept_dirs
            folder_count += len(kept_dirs)

            for name in names:
                if files_seen >= MAX_SCAN_FILES:
                    return notes, folder_count
                files_seen += 1
                if not _is_note_file(name):
                    continue
                full_path = os.path.join(root, name)
                if not _is_within_root(full_path, vault_root):
                    continue
                try:
                    real = os.path.realpath(full_path)
                except OSError:
                    continue
                norm_real = os.path.normcase(real)
                if norm_real in seen_real:
                    continue
                seen_real.add(norm_real)
                try:
                    if not os.path.isfile(real):
                        continue
                    st = os.stat(real)
                except OSError:
                    continue
                rel = os.path.relpath(full_path, vault_root).replace("\\", "/")
                notes.append((real, rel, st))
        return notes, folder_count

    def _has_obsidian_dir(self, vault_root):
        obs = os.path.join(vault_root, ".obsidian")
        return os.path.isdir(obs) and not os.path.islink(obs) and _is_within_root(obs, vault_root)

    def _build_status(self, cfg):
        if not cfg:
            return self._unconfigured_status()
        raw_path = cfg["path"]
        shown_path = mask_home_path(raw_path)
        label = cfg["label"] or os.path.basename(raw_path.rstrip("/\\")) or shown_path
        kind = cfg["kind"]
        if not os.path.isdir(raw_path):
            return {
                "configured": True,
                "path": shown_path,
                "label": label,
                "kind": kind,
                "exists": False,
                "isObsidian": False,
                "noteCount": 0,
                "folderCount": 0,
                "totalBytes": 0,
                "recentNotes": [],
                "topTags": [],
                "error": "Configured vault folder was not found on disk.",
            }
        vault_root = os.path.realpath(raw_path)
        is_obsidian = self._has_obsidian_dir(vault_root)
        notes, folder_count = self._walk_notes(vault_root)

        total_bytes = 0
        tag_counts = Counter()
        note_rows = []
        for real_path, rel_path, st in notes:
            total_bytes += st.st_size
            stem = os.path.splitext(os.path.basename(rel_path))[0]
            text = _read_text_bounded(real_path, MAX_STATUS_READ_BYTES)
            title, _headings, tags, _links, _body = _extract_note_meta(text, stem)
            for t in tags:
                tag_counts[t] += 1
            note_rows.append((st.st_mtime, rel_path, title or stem, st.st_size))

        note_rows.sort(key=lambda r: (-r[0], r[1].lower()))
        recent_notes = [
            {
                "relPath": rel,
                "title": title,
                "mtime": _iso_utc(mt),
                "size": sz,
            }
            for mt, rel, title, sz in note_rows[:MAX_RECENT_NOTES]
        ]
        top_tags = [
            {"tag": tag, "count": count}
            for tag, count in sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_TOP_TAGS]
        ]
        return {
            "configured": True,
            "path": shown_path,
            "label": label,
            "kind": kind,
            "exists": True,
            "isObsidian": is_obsidian,
            "noteCount": len(notes),
            "folderCount": folder_count,
            "totalBytes": total_bytes,
            "recentNotes": recent_notes,
            "topTags": top_tags,
            "error": None,
        }

    def configure(self, path, label="", kind="obsidian"):
        norm_path = _validate_path(path)
        clean_label = _validate_label(label)
        clean_kind = _validate_kind(kind)
        if not clean_label:
            clean_label = os.path.basename(norm_path.rstrip("/\\")) or norm_path
        cfg = {"path": norm_path, "label": clean_label, "kind": clean_kind}
        with self._lock:
            self._atomic_write_config(cfg)
        return self._build_status(cfg)

    def delete(self):
        with self._lock:
            try:
                os.unlink(self.config_path)
            except FileNotFoundError:
                pass
        return self._unconfigured_status()

    def status(self):
        with self._lock:
            cfg = self._read_config()
        return self._build_status(cfg)

    def configured_meta(self):
        """Return (path, label) when a vault is configured and exists on disk, else (None, '')."""
        with self._lock:
            cfg = self._read_config()
        if not cfg:
            return None, ""
        raw_path = cfg["path"]
        if not os.path.isdir(raw_path):
            return None, ""
        label = cfg["label"] or os.path.basename(raw_path.rstrip("/\\")) or raw_path
        return raw_path, label

    def configured_path(self):
        """Return configured vault directory path if it exists on disk, else None."""
        path, _label = self.configured_meta()
        return path

    def search(self, query, limit=DEFAULT_SEARCH_LIMIT):
        with self._lock:
            cfg = self._read_config()
        q_raw = query if isinstance(query, str) else ""
        q_clean = _WS_RE.sub(" ", _CTRL_RE.sub(" ", q_raw)).strip()[:MAX_QUERY_LEN]
        try:
            lim = int(limit)
        except (TypeError, ValueError):
            lim = DEFAULT_SEARCH_LIMIT
        lim = max(1, min(MAX_SEARCH_LIMIT, lim))

        if not cfg:
            return {"configured": False, "query": q_clean, "hits": []}
        if not q_clean or not os.path.isdir(cfg["path"]):
            return {"configured": True, "query": q_clean, "hits": []}

        q_low = q_clean.lower()
        terms = []
        seen_terms = set()
        for tok in q_low.split():
            if tok and tok not in seen_terms:
                seen_terms.add(tok)
                terms.append(tok)
            if len(terms) >= 12:
                break
        if not terms:
            return {"configured": True, "query": q_clean, "hits": []}

        vault_root = os.path.realpath(cfg["path"])
        notes, _folder_count = self._walk_notes(vault_root)
        scored = []

        for real_path, rel_path, st in notes:
            stem = os.path.splitext(os.path.basename(rel_path))[0]
            rel_low = rel_path.lower()
            stem_low = stem.lower()

            raw_text = _read_text_bounded(real_path, MAX_SEARCH_READ_BYTES)
            # Fast pre-filter before redaction/parsing: at least one term (or stripped tag/wikilink) must appear.
            raw_low = raw_text.lower()
            possible = False
            for t in terms:
                t_plain = t.lstrip("#").strip("[]")
                if t in rel_low or t in raw_low or (t_plain and (t_plain in rel_low or t_plain in raw_low)):
                    possible = True
                    break
            if not possible:
                continue

            # Mask secrets before scoring and snippet generation so secrets are never matched or returned.
            safe_text = _mask(raw_text)
            title, headings, tags, wikilinks, body = _extract_note_meta(safe_text, stem)
            title_low = title.lower()
            headings_low = [h.lower() for h in headings]
            links_low = [w.lower() for w in wikilinks]
            body_low = body.lower()

            score = 0
            matched_terms = 0
            for t in terms:
                t_tag = t.lstrip("#")
                t_link = t.strip("[]")
                term_score = 0

                if t == stem_low or (t_link and t_link == stem_low):
                    term_score += 12
                elif t in rel_low or (t_link and t_link in rel_low):
                    term_score += 8

                if t in title_low or (t_link and t_link in title_low):
                    term_score += 10

                if any(t in h for h in headings_low):
                    term_score += 6

                if t_tag:
                    if t_tag in tags:
                        term_score += 9
                    elif any(t_tag in tg for tg in tags):
                        term_score += 6

                if t_link and any(t_link in wl for wl in links_low):
                    term_score += 6

                body_hits = body_low.count(t)
                if body_hits == 0 and t.startswith("#") and len(t) > 1:
                    body_hits = body_low.count(t[1:])
                if body_hits > 0:
                    term_score += 3 + min(3, body_hits - 1)

                if term_score > 0:
                    matched_terms += 1
                    score += term_score

            if score <= 0:
                continue

            if len(terms) > 1:
                if matched_terms == len(terms):
                    score += 6
                if q_low in title_low or any(q_low in h for h in headings_low) or q_low in body_low:
                    score += 8

            snippet = _build_snippet(body, terms, q_low if len(terms) > 1 else terms[0])
            if not snippet and headings:
                snippet = _clip(_mask(" \u00b7 ".join(headings[:3])), SNIPPET_MAX_LEN)

            scored.append((
                -score,
                -st.st_mtime,
                rel_low,
                {
                    "relPath": rel_path,
                    "title": title or stem,
                    "snippet": snippet,
                    "tags": tags[:8],
                    "mtime": _iso_utc(st.st_mtime),
                    "score": score,
                },
            ))

        scored.sort(key=lambda row: (row[0], row[1], row[2]))
        return {
            "configured": True,
            "query": q_clean,
            "hits": [row[3] for row in scored[:lim]],
        }
