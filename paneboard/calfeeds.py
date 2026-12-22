"""Paneboard calendar feeds: persisted feed list (calendars.local.json), per-feed stale-while-revalidate cache, merged events.

Feed URLs live only in the JSON file and in memory. No function here returns or logs a URL.
On Windows each URL is encrypted with DPAPI (current user) before it is written; elsewhere it is stored in plain text
(0o600 best effort) and storage() says so.
"""
import base64
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

from . import ics
from . import pathcheck

TTL = 15 * 60          # per-feed cache lifetime
DESKTOP_TTL = 60 * 60  # gentler auto-refresh cadence for local desktop COM/AppleScript
ERR_RETRY = 60         # do not hammer a feed that just failed
_DESKTOP_LOCK = threading.Lock()
MAX_FEEDS = 10
MAX_ICS_UPLOAD = 2 * 1024 * 1024
ADD_LIMIT, ADD_WINDOW = 10, 60
COLORS = ["#7c9cff", "#5eead4", "#ffb86b", "#ff7a90", "#c4a1ff", "#8be0a4"]
HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
FIXTURE_ID = "fixture"
LOCAL_DESKTOP_ID = "local_desktop"


_WIN_OUTLOOK_PS = r"""
$ErrorActionPreference = 'Stop'
$ol = $null
$attached = $false
try {
    $ol = [Runtime.InteropServices.Marshal]::GetActiveObject('Outlook.Application')
    $attached = $true
} catch {
    try {
        $ol = New-Object -ComObject Outlook.Application
    } catch {
        Write-Error 'OUTLOOK_COM_UNAVAILABLE'
        exit 2
    }
}
try {
    $ns = $ol.GetNamespace('MAPI')
    if (-not $attached) {
        try { $ns.Logon('', '', $false, $false) } catch {}
    }
    $cal = $ns.GetDefaultFolder(9)
    $items = $cal.Items
    $items.Sort('[Start]')
    $items.IncludeRecurrences = $true
    $ci = [Globalization.CultureInfo]::InvariantCulture
    $from = (Get-Date).AddDays(-7).Date
    $to = (Get-Date).AddDays(45).Date
    $filter = "[End] >= '" + $from.ToString('MM/dd/yyyy hh:mm tt', $ci) + "' AND [Start] <= '" + $to.ToString('MM/dd/yyyy hh:mm tt', $ci) + "'"
    $restricted = $items.Restrict($filter)
} catch {
    Write-Error ('OUTLOOK_READ_ERR: ' + $_.Exception.Message)
    exit 3
}
$out = New-Object System.Collections.Generic.List[object]
$seen = 0
$it = $restricted.GetFirst()
while ($null -ne $it) {
    $seen++
    if ($seen -gt 1500 -or $out.Count -ge 400) { break }
    try {
        $s = [datetime]$it.Start
        if ($s -gt $to) { break }
        $e = [datetime]$it.End
        if ($e -ge $from) {
            $all = [bool]$it.AllDayEvent
            $out.Add([pscustomobject]@{
                title = [string]$it.Subject
                start = if ($all) { $s.ToString('yyyy-MM-dd') } else { $s.ToString('yyyy-MM-ddTHH:mm:ss') }
                end = if ($all) { $e.ToString('yyyy-MM-dd') } else { $e.ToString('yyyy-MM-ddTHH:mm:ss') }
                allDay = $all
                location = [string]$it.Location
            })
        }
    } catch {}
    try { $it = $restricted.GetNext() } catch { break }
}
try { [Runtime.InteropServices.Marshal]::ReleaseComObject($restricted) | Out-Null } catch {}
try { [Runtime.InteropServices.Marshal]::ReleaseComObject($items) | Out-Null } catch {}
try { [Runtime.InteropServices.Marshal]::ReleaseComObject($cal) | Out-Null } catch {}
try { [Runtime.InteropServices.Marshal]::ReleaseComObject($ns) | Out-Null } catch {}
try { [Runtime.InteropServices.Marshal]::ReleaseComObject($ol) | Out-Null } catch {}
ConvertTo-Json -InputObject @($out.ToArray()) -Depth 3 -Compress
"""

_MAC_CAL_JXA = r"""
const app = Application('Calendar');
const now = new Date();
const from = new Date(now.getTime() - 7 * 86400000);
const to = new Date(now.getTime() + 60 * 86400000);
const pad = n => String(n).padStart(2, '0');
const fmtDate = d => `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}`;
const fmtDT = d => `${fmtDate(d)}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
const out = [];
for (const cal of app.calendars()) {
  if (out.length >= 400) break;
  try {
    const evs = cal.events.whose({ startDate: { _greaterThanEquals: from }, startDate: { _lessThanEquals: to } })();
    for (const ev of evs) {
      if (out.length >= 400) break;
      try {
        const s = ev.startDate();
        const e = ev.endDate() || s;
        const all = !!ev.alldayEvent();
        out.push({
          title: String(ev.summary() || '(No title)'),
          start: all ? fmtDate(s) : fmtDT(s),
          end: all ? fmtDate(e) : fmtDT(e),
          allDay: all,
          location: String(ev.location() || '')
        });
      } catch (e) {}
    }
  } catch (e) {}
}
JSON.stringify(out);
"""


def fetch_local_desktop_events():
    """Read upcoming meetings (read-only) from local Classic Outlook (Windows) or Apple Calendar (macOS)."""
    with _DESKTOP_LOCK:
        return _fetch_local_desktop_events_unlocked()


def _fetch_local_desktop_events_unlocked():
    if sys.platform == "win32":
        kw = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "stdin": subprocess.DEVNULL,
            "timeout": 45,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        }
        try:
            r = subprocess.run(["powershell", "-Sta", "-NoProfile", "-NonInteractive", "-Command", _WIN_OUTLOOK_PS], **kw)
        except subprocess.TimeoutExpired:
            raise ics.FeedError("timeout", "Reading local Outlook timed out after 45s. Open Classic Outlook once so it finishes syncing, or use a local .ics file.") from None
        except OSError:
            raise ics.FeedError("desktop_unavailable", "PowerShell is not available to read local Outlook. Use the Local .ics file tab instead.") from None
        if r.returncode != 0:
            if r.returncode == 3:
                raise ics.FeedError(
                    "desktop_unavailable",
                    "Classic Outlook blocked or failed to open the default calendar folder. Make sure you are signed into Classic Outlook (not only New Outlook) or use the Local .ics file tab.",
                )
            raise ics.FeedError(
                "desktop_unavailable",
                "Classic Outlook desktop COM is not available (New Outlook for Windows does not expose a local COM API). Export a .ics file and use the Local .ics file tab instead.",
            )
        raw = (r.stdout or "").strip()
    elif sys.platform == "darwin":
        try:
            r = subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", _MAC_CAL_JXA],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                timeout=15, text=True, encoding="utf-8", errors="replace",
            )
        except subprocess.TimeoutExpired:
            raise ics.FeedError("timeout", "Reading Apple Calendar timed out. Grant Calendar automation permission or use a local .ics file.") from None
        except OSError:
            raise ics.FeedError("desktop_unavailable", "Apple Calendar sync is unavailable on this Mac. Use the Local .ics file tab instead.") from None
        if r.returncode != 0:
            raise ics.FeedError(
                "desktop_unavailable",
                "Could not read Apple Calendar. Allow Terminal/Python under System Settings > Privacy & Security > Automation > Calendar, or use the Local .ics file tab.",
            )
        raw = (r.stdout or "").strip()
    else:
        raise ics.FeedError("desktop_unavailable", "Local desktop calendar sync is supported on Windows (Classic Outlook) and macOS (Apple Calendar). Use the Local .ics file tab instead.")

    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise ics.FeedError("bad_ics", "Local desktop calendar returned unexpected data.") from None
    if isinstance(parsed, dict):
        parsed = [parsed]
    if not isinstance(parsed, list):
        return []
    evs = []
    for item in parsed[:400]:
        if not isinstance(item, dict):
            continue
        start = str(item.get("start") or "").strip()
        end = str(item.get("end") or start).strip()
        if len(start) < 10:
            continue
        title = str(item.get("title") or "").strip() or "(No title)"
        evs.append({
            "title": title[:200],
            "start": start[:19],
            "end": (end[:19] if len(end) >= 10 else start[:19]),
            "allDay": bool(item.get("allDay")),
            "location": str(item.get("location") or "").strip()[:200],
            "approx": False,
            "approxNote": "",
        })
    return evs


UNREADABLE = "This link was saved by a different Windows account or computer and cannot be read. Remove it and add it again."
ENTROPY = b"dock.calfeeds.v1"


class CryptError(Exception):
    """Raised by a crypto backend. Never carries URL text."""


class DpapiCrypto:
    """Windows DPAPI (CryptProtectData / CryptUnprotectData), current-user scope, via ctypes (stdlib)."""
    method = "dpapi"
    UI_FORBIDDEN = 0x1

    def __init__(self, entropy=ENTROPY):
        self.entropy = entropy
        self.ok = False
        if sys.platform != "win32" or (os.environ.get("PANEBOARD_FORCE_NO_DPAPI") or os.environ.get("DOCK_FORCE_NO_DPAPI")):  # env hook is for tests only
            return
        try:
            import ctypes
            from ctypes import wintypes

            class BLOB(ctypes.Structure):
                _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

            self._ct, self._BLOB = ctypes, BLOB
            self._crypt = ctypes.WinDLL("crypt32", use_last_error=True)
            self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            self._kernel.LocalFree.argtypes = [ctypes.c_void_p]
            self._kernel.LocalFree.restype = ctypes.c_void_p
            ptr = ctypes.POINTER(BLOB)
            self._crypt.CryptProtectData.argtypes = [ptr, wintypes.LPCWSTR, ptr, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ptr]
            self._crypt.CryptUnprotectData.argtypes = [ptr, ctypes.c_void_p, ptr, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ptr]
            self._crypt.CryptProtectData.restype = self._crypt.CryptUnprotectData.restype = wintypes.BOOL
            self.ok = self.decrypt(self.encrypt(b"dock-probe")) == b"dock-probe"
        except Exception:  # noqa: BLE001
            self.ok = False

    def available(self):
        return bool(self.ok)

    def _blob(self, data):
        buf = self._ct.create_string_buffer(data, len(data))
        return self._BLOB(len(data), self._ct.cast(buf, self._ct.POINTER(self._ct.c_char))), buf

    def _run(self, protect, data):
        src, keep = self._blob(data)
        ent, keep2 = self._blob(self.entropy)
        out = self._BLOB()
        if protect:
            okc = self._crypt.CryptProtectData(self._ct.byref(src), "Paneboard calendar link", self._ct.byref(ent), None, None, self.UI_FORBIDDEN, self._ct.byref(out))
        else:
            okc = self._crypt.CryptUnprotectData(self._ct.byref(src), None, self._ct.byref(ent), None, None, self.UI_FORBIDDEN, self._ct.byref(out))
        del keep, keep2
        if not okc:
            raise CryptError("dpapi call failed")
        try:
            return self._ct.string_at(out.pbData, out.cbData)
        finally:
            self._kernel.LocalFree(self._ct.cast(out.pbData, self._ct.c_void_p))

    def encrypt(self, data):
        return self._run(True, data)

    def decrypt(self, data):
        return self._run(False, data)


class NoCrypto:
    method = "none"

    def available(self):
        return False


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ts else None


def git_ignored(path):
    """True when git check-ignore says the file is ignored (shared by the calendar and Jira stores)."""
    try:
        kw = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if sys.platform == "win32" else {}
        r = subprocess.run(["git", "check-ignore", "-q", os.path.basename(path)], cwd=os.path.dirname(os.path.abspath(path)),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, **kw)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def storage_status(crypto, path, plain_present, cache):
    """Storage info dict shared by calendar and Jira. cache is a one-item list [(checked_at, ignored)] for the 30 s git cache."""
    enc = bool(crypto.available()) and not plain_present
    t = time.time()
    if t - cache[0][0] > 30:
        cache[0] = (t, git_ignored(path))
    return {"encrypted": enc, "method": crypto.method if enc else "none", "file": os.path.basename(path), "gitignored": cache[0][1]}


class Store:
    def __init__(self, path, fixture=None, fetch=None, now=time.time, crypto=None, desktop_fetch=None):
        self.path, self.fixture, self.now = path, fixture, now
        self.crypto = crypto if crypto is not None else DpapiCrypto()
        self._ign = (0, False)
        self.fetch = fetch or ics.fetch_ics
        self.desktop_fetch = desktop_fetch or fetch_local_desktop_events
        self.lock = threading.RLock()
        self.feeds = []
        self.state = {}
        self.adds = deque()
        self.fixture_enabled = True
        self._load()

    def _ics_dir(self):
        return os.path.join(os.path.dirname(os.path.abspath(self.path)), "calendars_ics")

    def _desktop_cache_path(self, fid):
        return os.path.join(self._ics_dir(), "%s.desktop.json" % fid)

    def _save_desktop_cache(self, fid, evs, synced_at):
        try:
            os.makedirs(self._ics_dir(), exist_ok=True)
            dest = self._desktop_cache_path(fid)
            tmp = dest + ".tmp"
            data = json.dumps({"syncedAt": float(synced_at or 0), "events": evs}).encode("utf-8")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
            os.replace(tmp, dest)
        except OSError:
            pass

    def _load_desktop_cache(self, fid):
        try:
            with open(self._desktop_cache_path(fid), encoding="utf-8") as fh:
                d = json.load(fh)
            if isinstance(d, dict) and isinstance(d.get("events"), list):
                st = self._st(fid)
                ts = float(d.get("syncedAt") or 0)
                st.update(events=d["events"], lastSync=ts, at=ts)
        except (OSError, ValueError, TypeError):
            pass

    def _feed_kind(self, f):
        k = f.get("kind")
        return k if k in ("web", "ics_file", "local_desktop") else "web"

    # ------------------------------------------------------------ persistence
    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                d = json.load(fh)
            fs = d.get("feeds") if isinstance(d, dict) else None
            self.feeds = [
                f for f in (fs or [])
                if isinstance(f, dict) and f.get("id") and (
                    f.get("url") or f.get("url_enc")
                    or (f.get("kind") == "ics_file" and f.get("filePath"))
                    or f.get("kind") == "local_desktop"
                )
            ]
        except (OSError, ValueError):
            self.feeds = []
        migrated = False
        for f in self.feeds:
            kind = self._feed_kind(f)
            if kind == "local_desktop":
                self._load_desktop_cache(f["id"])
                continue
            if kind != "web":
                continue
            if f.get("url") and not f.get("url_enc") and self.crypto.available():
                if self._seal(f, f["url"]):
                    migrated = True
            if f.get("url_enc"):
                try:
                    self._url(f)
                except CryptError:
                    self._st(f["id"])["error"] = UNREADABLE
                    self._st(f["id"])["code"] = "unreadable"
        if migrated:
            try:
                self._save()
            except OSError:
                pass

    def _seal(self, f, url):
        """Encrypt url into f (url_enc + enc) and drop the clear copy. False when encryption is not possible."""
        if not self.crypto.available():
            return False
        try:
            blob = self.crypto.encrypt(url.encode("utf-8"))
        except Exception:  # noqa: BLE001
            return False
        f["url_enc"] = base64.b64encode(blob).decode("ascii")
        f["enc"] = self.crypto.method
        f.pop("url", None)
        return True

    def _url(self, f):
        """The clear URL, in memory only. Raises CryptError when it cannot be read."""
        if f.get("url_enc"):
            if f.get("enc") != "dpapi" or not self.crypto.available():
                raise CryptError("unreadable")
            try:
                return self.crypto.decrypt(base64.b64decode(f["url_enc"], validate=True)).decode("utf-8")
            except Exception:  # noqa: BLE001
                raise CryptError("unreadable") from None
        return f.get("url", "")

    def storage(self):
        enc = bool(self.crypto.available()) and not any(f.get("url") for f in self.feeds)
        t = time.time()
        if t - self._ign[0] > 30:
            self._ign = (t, self._git_ignored())
        return {"encrypted": enc, "method": self.crypto.method if enc else "none", "file": "calendars.local.json",
                "gitignored": self._ign[1]}

    def _git_ignored(self):
        return git_ignored(self.path)

    def _save(self):
        tmp = self.path + ".tmp"
        data = json.dumps({"feeds": self.feeds}, indent=2).encode("utf-8")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self.path)

    # ----------------------------------------------------------------- views
    def _st(self, fid):
        return self.state.setdefault(fid, {"at": 0, "events": None, "lastSync": 0, "error": None, "code": None,
                                           "errAt": 0, "building": False, "lock": threading.Lock()})

    def _public(self, f, fixture=False):
        st = self._st(f["id"])
        kind = self._feed_kind(f)
        if fixture:
            masked = "local test fixture file"
        elif kind == "local_desktop":
            masked = "local desktop calendar (read-only)"
        elif kind == "ics_file":
            base = os.path.basename(str(f.get("filePath") or "")) or "calendar.ics"
            masked = "uploaded .ics file" if f.get("managed") else ("local .ics file (%s)" % base)
        else:
            try:
                masked = ics.mask_url(self._url(f))
            except CryptError:
                masked = "link cannot be read"
        return {"id": f["id"], "name": f["name"], "color": f["color"], "enabled": bool(f.get("enabled", True)),
                "kind": "fixture" if fixture else kind,
                "urlMasked": masked,
                "readOnly": bool(fixture), "lastSync": _iso(st["lastSync"]), "lastError": st["error"], "errorCode": st["code"],
                "eventCount": len(st["events"]) if st["events"] is not None else 0, "loaded": st["events"] is not None}

    def _fixture_feed(self):
        return {"id": FIXTURE_ID, "name": "Test fixture", "color": "#c4a1ff", "enabled": self.fixture_enabled, "url": ""}

    def list_public(self):
        with self.lock:
            out = [self._public(f) for f in self.feeds]
            if self.fixture:
                out.append(self._public(self._fixture_feed(), True))
            return out

    # ------------------------------------------------------------ mutations
    def _find(self, fid):
        for f in self.feeds:
            if f["id"] == fid:
                return f
        return None

    def add(self, name, url, color, kind="web", file_path=None, ics_text=None):
        """Returns public feed. Raises ics.FeedError for bad input."""
        with self.lock:
            t = self.now()
            while self.adds and t - self.adds[0] > ADD_WINDOW:
                self.adds.popleft()
            if len(self.adds) >= ADD_LIMIT:
                raise ics.FeedError("rate_limited", "Too many add attempts. Wait a minute and try again.")
            self.adds.append(t)
            if len(self.feeds) >= MAX_FEEDS:
                raise ics.FeedError("limit", "You can add up to %d calendars. Remove one first." % MAX_FEEDS)
            name = (name or "").strip() if isinstance(name, str) else ""
            if not name or len(name) > 60:
                raise ics.FeedError("bad_name", "Enter a name of 1 to 60 characters.")
            kind = str(kind or "web").strip().lower()
            if kind == "url":
                kind = "web"
            if kind not in ("web", "ics_file", "local_desktop"):
                raise ics.FeedError("bad_request", "Unsupported calendar source type.")
            if not (isinstance(color, str) and HEX.match(color)):
                color = COLORS[len(self.feeds) % len(COLORS)]
            fid = "c" + secrets.token_hex(4)
            f = {"id": fid, "name": name, "color": color.lower(), "enabled": True, "createdAt": _iso(t)}
            if kind == "web":
                norm = ics.normalize_url(url)
                for g in self.feeds:
                    if self._feed_kind(g) != "web":
                        continue
                    try:
                        if self._url(g) == norm:
                            raise ics.FeedError("duplicate", "That calendar is already added.")
                    except CryptError:
                        continue
                if not self._seal(f, norm):
                    f["url"] = norm  # fallback: DPAPI unavailable, plain file (storage() reports it)
            elif kind == "local_desktop":
                if any(self._feed_kind(g) == "local_desktop" for g in self.feeds):
                    raise ics.FeedError("duplicate", "Local desktop calendar sync is already added.")
                f["kind"] = "local_desktop"
            else:
                f["kind"] = "ics_file"
                if isinstance(ics_text, str) and ics_text.strip():
                    raw_bytes = ics_text.encode("utf-8")
                    if len(raw_bytes) > MAX_ICS_UPLOAD:
                        raise ics.FeedError("too_large", "That .ics file is larger than 2 MB.")
                    # Validate ICS parses before persisting
                    ics.parse_ics(ics_text)
                    ics_dir = self._ics_dir()
                    os.makedirs(ics_dir, exist_ok=True)
                    dest = os.path.join(ics_dir, fid + ".ics")
                    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    try:
                        os.write(fd, raw_bytes)
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                    f["filePath"] = dest
                    f["managed"] = True
                else:
                    fp = str(file_path or "").strip()
                    if not fp:
                        raise ics.FeedError("bad_file", "Choose a .ics file to upload or enter the path to a local .ics file.")
                    try:
                        fp = pathcheck.check_local_path(fp)  # before isfile: no SMB lookups for UNC paths
                    except pathcheck.UnsafePath as e:
                        raise ics.FeedError("bad_file", e.message) from None
                    if not fp.lower().endswith(".ics") or not os.path.isfile(fp):
                        raise ics.FeedError("bad_file", "That local .ics file could not be found. Make sure the path ends with .ics.")
                    if os.path.getsize(fp) > ics.MAX_BODY:
                        raise ics.FeedError("too_large", "That .ics file is too large to read.")
                    for g in self.feeds:
                        if self._feed_kind(g) == "ics_file" and not g.get("managed"):
                            if os.path.normcase(str(g.get("filePath") or "")) == os.path.normcase(fp):
                                raise ics.FeedError("duplicate", "That local .ics file is already added.")
                    f["filePath"] = fp
                    f["managed"] = False
            self.feeds.append(f)
            self._save()
        self.refresh_one(f["id"])
        with self.lock:
            return self._public(f)

    def patch(self, fid, body):
        with self.lock:
            if fid == FIXTURE_ID and self.fixture:
                if set(body) - {"enabled"} or not isinstance(body.get("enabled"), bool):
                    raise ics.FeedError("read_only", "The test fixture feed can only be switched on or off.")
                self.fixture_enabled = body["enabled"]
                return self._public(self._fixture_feed(), True)
            f = self._find(fid)
            if not f:
                raise ics.FeedError("not_found", "No such calendar.")
            if set(body) - {"name", "color", "enabled"} or not body:
                raise ics.FeedError("bad_request", "Only name, color and enabled can be changed.")
            if "name" in body:
                n = body["name"].strip() if isinstance(body["name"], str) else ""
                if not n or len(n) > 60:
                    raise ics.FeedError("bad_name", "Enter a name of 1 to 60 characters.")
                f["name"] = n
            if "color" in body:
                if not (isinstance(body["color"], str) and HEX.match(body["color"])):
                    raise ics.FeedError("bad_request", "Color must look like #7c9cff.")
                f["color"] = body["color"].lower()
            if "enabled" in body:
                if not isinstance(body["enabled"], bool):
                    raise ics.FeedError("bad_request", "enabled must be true or false.")
                f["enabled"] = body["enabled"]
            self._save()
            return self._public(f)

    def delete(self, fid):
        with self.lock:
            if fid == FIXTURE_ID and self.fixture:
                raise ics.FeedError("read_only", "The test fixture feed cannot be removed.")
            f = self._find(fid)
            if not f:
                raise ics.FeedError("not_found", "No such calendar.")
            kind = self._feed_kind(f)
            managed_path = (
                f.get("filePath") if (kind == "ics_file" and f.get("managed"))
                else self._desktop_cache_path(fid) if kind == "local_desktop"
                else None
            )
            self.feeds.remove(f)
            self.state.pop(fid, None)
            self._save()
        if managed_path:
            try:
                if os.path.isfile(managed_path):
                    os.remove(managed_path)
            except OSError:
                pass

    # --------------------------------------------------------------- fetching
    def _active(self):
        with self.lock:
            fs = [f for f in self.feeds if f.get("enabled", True)]
            if self.fixture and self.fixture_enabled:
                fs.append(self._fixture_feed())
            return fs

    def refresh_one(self, fid):
        with self.lock:
            f = self._find(fid)
            if f is None and fid == FIXTURE_ID and self.fixture:
                f = self._fixture_feed()
            if f is None:
                return
            f = dict(f)
            st = self._st(fid)
        with st["lock"]:
            try:
                kind = self._feed_kind(f)
                if fid == FIXTURE_ID and self.fixture:
                    with open(self.fixture, encoding="utf-8", errors="replace") as fh:
                        text = fh.read()
                    evs = ics.parse_ics(text)
                elif kind == "local_desktop":
                    evs = self.desktop_fetch()
                elif kind == "ics_file":
                    fp = str(f.get("filePath") or "")
                    if not fp or not pathcheck.is_safe_local_path(fp) or not os.path.isfile(fp):
                        raise ics.FeedError("bad_file", "The local .ics file could not be found.")
                    if os.path.getsize(fp) > ics.MAX_BODY:
                        raise ics.FeedError("too_large", "The local .ics file is too large.")
                    with open(fp, encoding="utf-8", errors="replace") as fh:
                        text = fh.read()
                    evs = ics.parse_ics(text)
                else:
                    text = self.fetch(self._url(f))
                    evs = ics.parse_ics(text)
                now_ts = self.now()
                with self.lock:
                    st.update(events=evs, at=now_ts, lastSync=now_ts, error=None, code=None, errAt=0)
                if kind == "local_desktop":
                    self._save_desktop_cache(fid, evs, now_ts)
            except ics.FeedError as e:
                self._fail(st, e.code, e.message)
            except CryptError:
                self._fail(st, "unreadable", UNREADABLE)
            except OSError:
                self._fail(st, "network", "Could not read the calendar.")
            except Exception:  # noqa: BLE001  (message could carry the URL, so it is dropped)
                self._fail(st, "network", "Could not read the calendar.")
            finally:
                st["building"] = False

    def _fail(self, st, code, msg):
        with self.lock:
            st.update(error=msg, code=code, errAt=self.now(), at=self.now() if st["events"] is not None else 0)

    def refresh_all(self):
        ids = [f["id"] for f in self._active()]
        with ThreadPoolExecutor(max_workers=max(1, min(5, len(ids)))) as ex:
            list(ex.map(self.refresh_one, ids))
        return self.list_public()

    def _ensure(self, fid):
        """Stale-while-revalidate for one feed."""
        with self.lock:
            f = self._find(fid)
            ttl = DESKTOP_TTL if (f is not None and self._feed_kind(f) == "local_desktop") else TTL
        st = self._st(fid)
        age = self.now() - st["at"]
        if st["events"] is None:
            if self.now() - st["errAt"] >= ERR_RETRY or not st["errAt"]:
                self.refresh_one(fid)
        elif age >= ttl and not st["building"]:
            st["building"] = True
            threading.Thread(target=self.refresh_one, args=(fid,), daemon=True).start()

    def events(self, frm, to):
        feeds = self._active()
        ids = [f["id"] for f in feeds]
        with ThreadPoolExecutor(max_workers=max(1, min(5, len(ids)))) as ex:
            list(ex.map(self._ensure, ids))
        evs, errors = [], []
        for f in feeds:
            st = self._st(f["id"])
            with self.lock:
                data, err, code = st["events"], st["error"], st["code"]
            if err:
                errors.append({"feedId": f["id"], "feedName": f["name"], "error": err, "code": code, "showingCached": data is not None})
            for e in data or []:
                s = e["start"][:10]
                last = e["end"][:10]
                if not e["allDay"] and e["end"] > e["start"] and e["end"][11:] == "00:00:00":
                    last = (date.fromisoformat(last) - timedelta(days=1)).isoformat()
                if s <= to and last >= frm:
                    evs.append({"feedId": f["id"], "feedName": f["name"], "color": f["color"], "title": e["title"],
                                "start": e["start"], "end": e["end"], "allDay": bool(e.get("allDay")),
                                "location": e.get("location", ""),
                                "approx": bool(e.get("approx", False)), "approxNote": e.get("approxNote", "")})
        evs.sort(key=lambda e: (e["start"], e["title"]))
        return {"events": evs, "errors": errors, "feeds": self.list_public()}
