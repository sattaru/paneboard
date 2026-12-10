"""Paneboard read-only Jira integration.

Config lives in jira.local.json: {site, email, tokenEnc (DPAPI base64), enc, jql, createdAt, lastSync, lastError}.
The API token is encrypted with DPAPI (current user) when possible, decrypted in memory for one fetch, and is never
logged, returned, or placed in an error message. Only GET /rest/api/3/search/jql is ever called, and only these fields are
read back: summary, status, priority, issuetype, updated, duedate (plus the key). Nothing else is kept or returned.

DOCK_JIRA_BASE=http://127.0.0.1:<port> replaces scheme and host for a local mock server. TESTING ONLY: it is read once at
server start, must point at localhost, and is never persisted.
"""
import base64
import http.client
import json
import os
import re
import threading
import time
from collections import deque
from urllib.parse import urlencode, urlparse

from . import calfeeds

DEFAULT_JQL = "assignee = currentUser() AND statusCategory != Done ORDER BY priority DESC, updated DESC"
FIELDS = "summary,status,priority,issuetype,updated,duedate"
PAGE = 100
CAP = 300
MAX_PAGES = 6
TIMEOUT = 15
MAX_RESPONSE = 5 * 1024 * 1024
TTL = 5 * 60
ERR_RETRY = 60
WRITE_LIMIT, WRITE_WINDOW = 10, 60
ENTROPY = b"dock.jira.v1"

SITE_RE = re.compile(r"^[a-z0-9][a-z0-9-]*\.atlassian\.net$")
KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]+-\d+$")
EMAIL_RE = re.compile(r"^[^@\s:\x00-\x1f]{1,64}@[A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]{2,}$")
TOKEN_RE = re.compile(r"^[\x21-\x7e]{8,1024}$")
DUE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CATEGORIES = ("new", "indeterminate", "done")

UNREADABLE = "The saved token was written by a different Windows account or computer and cannot be read. Remove it and add it again."
MSG = {
    "auth": "Atlassian rejected the email or token. Check both and that the token was created for this account.",
    "forbidden": "This token cannot read those issues (permission).",
    "not_found": "That Atlassian site was not found. Use the name before .atlassian.net.",
    "rate_limited": "Atlassian is rate limiting requests. Paneboard will retry later.",
    "timeout": "Atlassian did not answer within 15 seconds. Paneboard will retry later.",
    "network": "Could not reach Atlassian. Check your internet connection.",
    "bad_json": "Atlassian sent a reply Paneboard could not read.",
    "bad_type": "Atlassian sent an unexpected kind of reply.",
    "too_large": "Atlassian's reply was too large for Paneboard to read.",
    "redirect": "Atlassian answered with a redirect, which Paneboard does not follow. Check the site name.",
    "bad_jql": "Jira rejected the JQL query. Check the Advanced JQL field.",
    "server": "Atlassian is having problems. Paneboard will retry later.",
    "unreadable": UNREADABLE,
}


class JiraError(Exception):
    """User-facing error. The message never carries a token, header or URL."""

    def __init__(self, code, message=None):
        super().__init__(message or MSG.get(code, "Jira error."))
        self.code = code
        self.message = message or MSG.get(code, "Jira error.")


# -------------------------------------------------------------- validation
def normalize_site(value):
    """'example', 'example.atlassian.net' or a pasted https URL on that host -> 'example.atlassian.net'. Raises JiraError."""
    bad = JiraError("bad_request", "Enter your Atlassian site, like example.atlassian.net.")
    if not isinstance(value, str):
        raise bad
    s = value.strip()
    if not s or len(s) > 300 or any(ord(c) < 33 or ord(c) > 126 for c in s):
        raise bad
    if "://" in s:
        u = urlparse(s)
        if u.scheme != "https" or u.username is not None or u.password is not None or "@" in u.netloc:
            raise bad
        try:
            if u.port is not None:
                raise bad
        except ValueError:
            raise bad from None
        host = u.netloc
    else:
        host = s.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        if "@" in host or ":" in host:
            raise bad
    if host != host.lower() or not SITE_RE.fullmatch(host) or len(host) > 80:
        raise bad
    return host


def validate_email(value):
    if not isinstance(value, str) or len(value) > 254 or not EMAIL_RE.fullmatch(value.strip()):
        raise JiraError("bad_request", "Enter the email address of your Atlassian account.")
    return value.strip()


def validate_token(value):
    if not isinstance(value, str) or not TOKEN_RE.fullmatch(value.strip()):
        raise JiraError("bad_request", "Paste the API token (it has no spaces).")
    return value.strip()


def validate_jql(value):
    if value is None or value == "":
        return DEFAULT_JQL
    if not isinstance(value, str) or len(value) > 1000 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise JiraError("bad_request", "The JQL must be plain text of at most 1000 characters.")
    return value.strip() or DEFAULT_JQL


def mask_email(e):
    local, _, dom = (e or "").partition("@")
    if not dom:
        return "***"
    return (local[:3] if len(local) > 3 else local[:1]) + "***@" + dom


def valid_key(k):
    return isinstance(k, str) and bool(KEY_RE.fullmatch(k))


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) if ts else None


def _clip(v, n):
    return v.strip()[:n] if isinstance(v, str) else ""


# ------------------------------------------------------------------- fetch
def _test_base():
    b = (os.environ.get("PANEBOARD_JIRA_BASE") or os.environ.get("DOCK_JIRA_BASE"))  # TESTING ONLY
    if not b:
        return None
    u = urlparse(b)
    if u.scheme != "http" or u.hostname not in ("127.0.0.1", "localhost") or not u.port:
        return None
    return (u.hostname, u.port)


BASE = _test_base()


def parse_issue(raw, site):
    """Whitelist one issue. Returns None for anything malformed (never raises)."""
    if not isinstance(raw, dict) or not valid_key(raw.get("key")):
        return None
    f = raw.get("fields") if isinstance(raw.get("fields"), dict) else {}
    st = f.get("status") if isinstance(f.get("status"), dict) else {}
    cat = st.get("statusCategory") if isinstance(st.get("statusCategory"), dict) else {}
    pr = f.get("priority") if isinstance(f.get("priority"), dict) else {}
    ty = f.get("issuetype") if isinstance(f.get("issuetype"), dict) else {}
    due = f.get("duedate")
    return {
        "key": raw["key"],
        "summary": _clip(f.get("summary"), 300),
        "status": _clip(st.get("name"), 60),
        "statusCategory": cat.get("key") if cat.get("key") in CATEGORIES else "",
        "priority": _clip(pr.get("name"), 40),
        "type": _clip(ty.get("name"), 40),
        "updated": _clip(f.get("updated"), 40),
        "dueDate": due if isinstance(due, str) and DUE_RE.fullmatch(due) else None,
        "url": "https://%s/browse/%s" % (site, raw["key"]),
    }


def _get(site, path, auth, base):
    """One GET. Returns parsed JSON. No redirects, 15 s timeout, 5 MB cap, JSON only."""
    conn = None
    try:
        if base:
            conn = http.client.HTTPConnection(base[0], base[1], timeout=TIMEOUT)
        else:
            conn = http.client.HTTPSConnection(site, 443, timeout=TIMEOUT)
        conn.request("GET", path, headers={"Authorization": auth, "Accept": "application/json", "User-Agent": "Paneboard-readonly/1"})
        r = conn.getresponse()
        code = r.status
        if code in (301, 302, 303, 307, 308) or 300 <= code < 400:
            raise JiraError("redirect")
        if code == 401:
            raise JiraError("auth")
        if code == 403:
            raise JiraError("forbidden")
        if code == 404:
            raise JiraError("not_found")
        if code == 429:
            raise JiraError("rate_limited")
        if code == 400:
            raise JiraError("bad_jql")
        if code >= 500:
            raise JiraError("server")
        if code != 200:
            raise JiraError("bad_type")
        if not (r.getheader("Content-Type") or "").lower().startswith("application/json"):
            raise JiraError("bad_type")
        cl = r.getheader("Content-Length")
        if cl and cl.isdigit() and int(cl) > MAX_RESPONSE:
            raise JiraError("too_large")
        data = r.read(MAX_RESPONSE + 1)
        if len(data) > MAX_RESPONSE:
            raise JiraError("too_large")
        try:
            obj = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise JiraError("bad_json") from None
        if not isinstance(obj, dict):
            raise JiraError("bad_json")
        return obj
    except JiraError:
        raise
    except TimeoutError:
        raise JiraError("timeout") from None
    except Exception as e:  # noqa: BLE001  (exception text is dropped on purpose)
        if "timed out" in str(e).lower():
            raise JiraError("timeout") from None
        raise JiraError("network") from None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def fetch_issues(site, email, token, jql, base=None):
    """-> (items, truncated). Paginates with nextPageToken up to CAP issues."""
    if not SITE_RE.fullmatch(site or ""):
        raise JiraError("bad_request", "Enter your Atlassian site, like example.atlassian.net.")
    auth = "Basic " + base64.b64encode(("%s:%s" % (email, token)).encode("utf-8")).decode("ascii")
    items, nxt, truncated = [], None, False
    for _ in range(MAX_PAGES):
        q = [("jql", jql), ("fields", FIELDS), ("maxResults", str(PAGE))]
        if nxt:
            q.append(("nextPageToken", nxt))
        obj = _get(site, "/rest/api/3/search/jql?" + urlencode(q), auth, base)
        issues = obj.get("issues")
        if not isinstance(issues, list):
            raise JiraError("bad_json")
        for raw in issues:
            it = parse_issue(raw, site)
            if it:
                items.append(it)
        nxt = obj.get("nextPageToken") if isinstance(obj.get("nextPageToken"), str) and obj.get("nextPageToken") else None
        if obj.get("isLast") is True:
            nxt = None
        if len(items) >= CAP:
            truncated = len(items) > CAP or bool(nxt)
            items = items[:CAP]
            break
        if not nxt:
            break
    else:
        truncated = True
    return items, truncated


# ------------------------------------------------------------------- store
class Store:
    def __init__(self, path, fetch=None, now=time.time, crypto=None, base=BASE):
        self.path, self.now, self.base = path, now, base
        self.crypto = crypto if crypto is not None else calfeeds.DpapiCrypto(entropy=ENTROPY)
        self.fetch = fetch or (lambda site, email, token, jql: fetch_issues(site, email, token, jql, base=self.base))
        self.lock = threading.RLock()
        self._ign = [(0, False)]
        self.writes = deque()
        self.cfg = None
        self.cache = None          # {"items","truncated","at","generatedAt"}
        self.error = None          # {"message","code","at"}
        self.ev = None             # in-flight fetch
        self._load()

    # persistence
    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                d = json.load(fh)
            ok = isinstance(d, dict) and d.get("site") and d.get("email") and (d.get("tokenEnc") or d.get("token"))
            self.cfg = d if ok else None
        except (OSError, ValueError):
            self.cfg = None
        if self.cfg and self.cfg.get("token") and not self.cfg.get("tokenEnc") and self.crypto.available():
            if self._seal(self.cfg, self.cfg["token"]):
                try:
                    self._save()
                except OSError:
                    pass

    def _seal(self, cfg, token):
        if not self.crypto.available():
            return False
        try:
            blob = self.crypto.encrypt(token.encode("utf-8"))
        except Exception:  # noqa: BLE001
            return False
        cfg["tokenEnc"] = base64.b64encode(blob).decode("ascii")
        cfg["enc"] = self.crypto.method
        cfg.pop("token", None)
        return True

    def _token(self, cfg):
        """Clear token, in memory only. Raises JiraError('unreadable')."""
        if cfg.get("tokenEnc"):
            if cfg.get("enc") != "dpapi" or not self.crypto.available():
                raise JiraError("unreadable")
            try:
                return self.crypto.decrypt(base64.b64decode(cfg["tokenEnc"], validate=True)).decode("utf-8")
            except Exception:  # noqa: BLE001
                raise JiraError("unreadable") from None
        return cfg.get("token", "")

    def _save(self):
        tmp = self.path + ".tmp"
        data = json.dumps(self.cfg, indent=2).encode("utf-8")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self.path)

    def storage(self):
        with self.lock:
            plain = bool(self.cfg and self.cfg.get("token"))
        s = calfeeds.storage_status(self.crypto, self.path, plain, self._ign)
        s["file"] = "jira.local.json"
        return s

    # views
    def public(self):
        with self.lock:
            c = self.cfg
            n = len(self.cache["items"]) if self.cache else 0
            if not c:
                return {"configured": False, "site": None, "email": None, "tokenMasked": None, "jql": DEFAULT_JQL, "defaultJql": DEFAULT_JQL,
                        "lastSync": None, "lastError": None, "issueCount": 0, "storage": self.storage()}
            return {"configured": True, "site": c["site"], "email": mask_email(c["email"]), "tokenMasked": "\u2022\u2022\u2022\u2022",
                    "jql": c.get("jql") or DEFAULT_JQL, "defaultJql": DEFAULT_JQL, "lastSync": c.get("lastSync"),
                    "lastError": c.get("lastError"), "issueCount": n, "storage": self.storage()}

    def _rate(self):
        t = self.now()
        while self.writes and t - self.writes[0] > WRITE_WINDOW:
            self.writes.popleft()
        if len(self.writes) >= WRITE_LIMIT:
            raise JiraError("rate_limited", "Too many attempts. Wait a minute and try again.")
        self.writes.append(t)

    # mutations
    def configure(self, site, email, token, jql):
        """Validate, save, then test with one fetch. Returns {'ok': bool, 'message': str|None}."""
        with self.lock:
            self._rate()
            site = normalize_site(site)
            email = validate_email(email)
            jql = validate_jql(jql)
            if token is None or token == "":
                if not self.cfg:
                    raise JiraError("bad_request", "Paste the API token (it has no spaces).")
                token = None  # keep the stored one
            else:
                token = validate_token(token)
            cfg = {"site": site, "email": email, "jql": jql, "createdAt": _iso(self.now()), "lastSync": None, "lastError": None}
            if token is None:
                old = self.cfg
                for k in ("tokenEnc", "enc", "token"):
                    if k in old:
                        cfg[k] = old[k]
            elif not self._seal(cfg, token):
                cfg["token"] = token  # DPAPI unavailable: plain 0o600 file, storage() reports encrypted:false
            self.cfg = cfg
            self.cache, self.error = None, None
            self._save()
        return self.refresh(wait=20)

    def delete(self):
        with self.lock:
            self.cfg, self.cache, self.error = None, None, None
            try:
                os.remove(self.path)
            except FileNotFoundError:
                pass

    # fetching
    def refresh(self, wait=20):
        """Force a refetch (joins one already in flight). Returns {'ok', 'message'}."""
        self._kick(wait)
        with self.lock:
            e = self.error
            return {"ok": e is None and self.cache is not None, "message": e["message"] if e else None}

    def _kick(self, wait):
        with self.lock:
            if not self.cfg:
                return None
            mine = self.ev is None
            if mine:
                self.ev = threading.Event()
            ev = self.ev
        if mine:
            threading.Thread(target=self._work, args=(ev,), daemon=True).start()
        if wait:
            ev.wait(wait)
        return ev

    def _work(self, ev):
        try:
            with self.lock:
                cfg = dict(self.cfg or {})
            if not cfg:
                return
            try:
                token = self._token(cfg)
                items, trunc = self.fetch(cfg["site"], cfg["email"], token, cfg.get("jql") or DEFAULT_JQL)
                del token
                with self.lock:
                    if self.cfg is None or self.cfg.get("createdAt") != cfg.get("createdAt"):
                        return  # removed or reconfigured meanwhile
                    t = self.now()
                    self.cache = {"items": items, "truncated": bool(trunc), "at": t, "generatedAt": _iso(t)}
                    self.error = None
                    self._note(_iso(t), None)
            except JiraError as e:
                self._fail(cfg, e.code, e.message)
            except Exception:  # noqa: BLE001  (text dropped: it could name the host)
                self._fail(cfg, "network", MSG["network"])
        finally:
            with self.lock:
                self.ev = None
            ev.set()

    def _fail(self, cfg, code, msg):
        with self.lock:
            if self.cfg is None or self.cfg.get("createdAt") != cfg.get("createdAt"):
                return
            self.error = {"message": msg, "code": code, "at": self.now()}
            self._note(self.cfg.get("lastSync"), msg)

    def _note(self, last_sync, err):
        self.cfg["lastSync"], self.cfg["lastError"] = last_sync, err
        try:
            self._save()
        except OSError:
            pass

    def issues(self, wait=3):
        """Stale-while-revalidate view for the page."""
        with self.lock:
            if not self.cfg:
                return {"status": "not_configured", "generatedAt": None, "site": None, "items": [], "total": 0, "truncated": False}
            site, c, e = self.cfg["site"], self.cache, self.error
            now = self.now()
            need = c is None and (e is None or now - e["at"] >= ERR_RETRY)
            if c is not None:
                need = now - c["at"] >= TTL and (e is None or now - e["at"] >= ERR_RETRY)
        if need:
            self._kick(wait if c is None else 0)
            with self.lock:
                c, e = self.cache, self.error
        out = {"generatedAt": c["generatedAt"] if c else None, "site": site, "items": list(c["items"]) if c else [],
               "total": len(c["items"]) if c else 0, "truncated": bool(c and c["truncated"])}
        if c is None:
            if e:
                out.update(status="error", error=e["message"])
            else:
                out["status"] = "warming"
        else:
            out["status"] = "ok"
            if e:
                out.update(error=e["message"], stale=True)
        return out
