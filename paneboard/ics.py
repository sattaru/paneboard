"""Paneboard calendar feeds: URL guard, ICS parser and safe fetcher. Python 3 stdlib only.

Read-only. Feed URLs are secrets: nothing in this module puts a URL into an exception message or a log line.
"""
import calendar
import ipaddress
import re
import socket
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone, tzinfo
from urllib.parse import urlsplit, urlunsplit

try:  # zoneinfo needs the tzdata package on Windows; degrade when absent
    from zoneinfo import ZoneInfo
except Exception:  # noqa: BLE001
    ZoneInfo = None

# ------------------------------------------------------------------ URL guard
ALLOWED_HOSTS = {"calendar.google.com", "outlook.live.com", "outlook.office365.com", "outlook.office.com"}
ALLOWED_SUFFIXES = (".office365.com", ".outlook.com")
MAX_REDIRECTS = 3
FETCH_TIMEOUT = 15
MAX_BODY = 5 * 1024 * 1024
MAX_URL = 2000


class FeedError(Exception):
    """Carries a stable code and a message that never contains the feed URL."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def host_allowed(host):
    h = (host or "").lower().rstrip(".")
    if not h:
        return False
    try:
        ipaddress.ip_address(h.strip("[]"))
        return False  # IP literals are never allowed
    except ValueError:
        pass
    if h == "localhost" or h.endswith(".localhost"):
        return False
    return h in ALLOWED_HOSTS or h.endswith(ALLOWED_SUFFIXES)


def normalize_url(raw):
    """Return the canonical https URL or raise FeedError. Never echoes the input."""
    if not isinstance(raw, str):
        raise FeedError("bad_url", "Enter the calendar link.")
    s = raw.strip()
    if not s or len(s) > MAX_URL or any(ord(c) < 33 or ord(c) == 127 for c in s):
        raise FeedError("bad_url", "That does not look like a calendar link. Paste the full secret iCal/ICS link.")
    if s[:9].lower() == "webcal://":
        s = "https://" + s[9:]
    try:
        p = urlsplit(s)
        port = p.port
        host = p.hostname
    except ValueError:
        raise FeedError("bad_url", "That does not look like a valid link.") from None
    if p.scheme.lower() != "https":
        raise FeedError("bad_url", "Only https:// or webcal:// links are accepted.")
    if "@" in p.netloc:
        raise FeedError("blocked_host", "Links with a user name or password in them are not accepted.")
    if port not in (None, 443):
        raise FeedError("blocked_host", "Only the standard HTTPS port is accepted.")
    if not host_allowed(host):
        raise FeedError("blocked_host", "Only Google Calendar and Outlook / Microsoft 365 links are accepted.")
    if host.lower() == "calendar.google.com" and (p.path or "").lower().startswith(("/calendar/embed", "/calendar/u/", "/calendar/r")):
        raise FeedError("bad_url", "That is a Google Calendar web/embed link, not an iCal (.ics) feed. In Google Calendar Settings > Integrate calendar, copy 'Secret address in iCal format' (it ends in .ics).")
    if p.fragment:
        p = p._replace(fragment="")
    return urlunsplit((p.scheme.lower(), host.lower(), p.path or "/", p.query, ""))


def mask_url(url):
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        host = ""
    return "https://%s/…%s" % (host, url[-6:])


def _private_addr(a):
    try:
        ip = ipaddress.ip_address(a.split("%")[0])
    except ValueError:
        return True
    return not ip.is_global


def _check_dns(host):
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise FeedError("network", "Could not look up the calendar server. Check your internet connection.") from None
    for inf in infos:
        if _private_addr(inf[4][0]):
            raise FeedError("blocked_host", "That host resolves to a private address, so it was blocked.")


class _Redirects(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            clean = normalize_url(newurl)  # follow the CHECKED form (https, lower-case host, no fragment)
            _check_dns(urlsplit(clean).hostname)
        except FeedError:
            raise FeedError("blocked_host", "The calendar server redirected somewhere that is not allowed.") from None
        return super().redirect_request(req, fp, code, msg, headers, clean)


def fetch_ics(url, opener=None):
    """Fetch an already normalized URL. Returns text. Raises FeedError (never with the URL in it)."""
    url = normalize_url(url)
    _check_dns(urlsplit(url).hostname)
    # ProxyHandler({}): ignore HTTPS_PROXY / ALL_PROXY env vars, so the connection goes to the host _check_dns() vetted
    op = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), _Redirects())
    req = urllib.request.Request(url, headers={"User-Agent": "Paneboard-calendar/1.0", "Accept": "text/calendar, text/plain"})
    deadline = time.time() + FETCH_TIMEOUT
    try:
        with op.open(req, timeout=FETCH_TIMEOUT) as r:
            ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype not in ("text/calendar", "text/plain"):
                raise FeedError("bad_feed", "That link did not return a calendar (got %s). Check you copied the secret iCal/ICS address."
                                % (ctype[:40] or "no content type"))
            buf, total = [], 0
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BODY:
                    raise FeedError("too_large", "The calendar is larger than 5 MB, so it was not imported.")
                buf.append(chunk)
                if time.time() > deadline:
                    raise FeedError("timeout", "The calendar server took longer than 15 seconds.")
            raw = b"".join(buf)
    except FeedError:
        raise
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 404, 410):
            raise FeedError("bad_feed", "The calendar server refused the link (HTTP %d). It may be wrong, or the secret address was reset." % e.code) from None
        raise FeedError("network", "The calendar server answered with an error (HTTP %d). Try again later." % e.code) from None
    except (socket.timeout, TimeoutError):
        raise FeedError("timeout", "The calendar server took longer than 15 seconds.") from None
    except urllib.error.URLError as e:
        if isinstance(getattr(e, "reason", None), (socket.timeout, TimeoutError)):
            raise FeedError("timeout", "The calendar server took longer than 15 seconds.") from None
        raise FeedError("network", "Could not reach the calendar server. Check your internet connection.") from None
    except Exception:  # noqa: BLE001
        raise FeedError("network", "Could not read the calendar.") from None
    for enc in ("utf-8-sig", "utf-16", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeError:
            continue
    return raw.decode("utf-8", "replace")


# ----------------------------------------------------------------- tz support
WIN_TZ = {  # Windows/Outlook name -> (IANA, standard offset hours)
    "pacific standard time": ("America/Los_Angeles", -8), "mountain standard time": ("America/Denver", -7),
    "us mountain standard time": ("America/Phoenix", -7), "central standard time": ("America/Chicago", -6),
    "eastern standard time": ("America/New_York", -5), "atlantic standard time": ("America/Halifax", -4),
    "alaskan standard time": ("America/Anchorage", -9), "hawaiian standard time": ("Pacific/Honolulu", -10),
    "utc": ("UTC", 0), "gmt standard time": ("Europe/London", 0), "greenwich standard time": ("Atlantic/Reykjavik", 0),
    "w. europe standard time": ("Europe/Berlin", 1), "central europe standard time": ("Europe/Budapest", 1),
    "central european standard time": ("Europe/Warsaw", 1), "romance standard time": ("Europe/Paris", 1),
    "e. europe standard time": ("Europe/Chisinau", 2), "fle standard time": ("Europe/Kiev", 2),
    "gtb standard time": ("Europe/Bucharest", 2), "russian standard time": ("Europe/Moscow", 3),
    "india standard time": ("Asia/Kolkata", 5.5), "china standard time": ("Asia/Shanghai", 8),
    "singapore standard time": ("Asia/Singapore", 8), "tokyo standard time": ("Asia/Tokyo", 9),
    "korea standard time": ("Asia/Seoul", 9), "aus eastern standard time": ("Australia/Sydney", 10),
    "new zealand standard time": ("Pacific/Auckland", 12), "arabian standard time": ("Asia/Dubai", 4),
    "w. australia standard time": ("Australia/Perth", 8), "e. south america standard time": ("America/Sao_Paulo", -3),
}
IANA_STD = {  # small fallback when tzdata is missing
    "America/Los_Angeles": -8, "America/Denver": -7, "America/Phoenix": -7, "America/Chicago": -6,
    "America/New_York": -5, "America/Toronto": -5, "America/Halifax": -4, "America/Anchorage": -9,
    "Pacific/Honolulu": -10, "Europe/London": 0, "Europe/Dublin": 0, "Europe/Lisbon": 0, "Europe/Paris": 1,
    "Europe/Berlin": 1, "Europe/Madrid": 1, "Europe/Rome": 1, "Europe/Amsterdam": 1, "Europe/Zurich": 1,
    "Europe/Stockholm": 1, "Europe/Warsaw": 1, "Europe/Athens": 2, "Europe/Helsinki": 2, "Europe/Istanbul": 3,
    "Europe/Moscow": 3, "Asia/Dubai": 4, "Asia/Kolkata": 5.5, "Asia/Calcutta": 5.5, "Asia/Singapore": 8,
    "Asia/Shanghai": 8, "Asia/Hong_Kong": 8, "Asia/Tokyo": 9, "Asia/Seoul": 9, "Australia/Sydney": 10,
    "Australia/Melbourne": 10, "Pacific/Auckland": 12, "UTC": 0, "Etc/UTC": 0, "GMT": 0,
}


US_RULE = {"America/Los_Angeles", "America/Denver", "America/Chicago", "America/New_York", "America/Toronto",
           "America/Halifax", "America/Anchorage"}
EU_RULE = {"Europe/London", "Europe/Dublin", "Europe/Lisbon", "Europe/Paris", "Europe/Berlin", "Europe/Madrid", "Europe/Rome",
           "Europe/Amsterdam", "Europe/Zurich", "Europe/Stockholm", "Europe/Warsaw", "Europe/Athens", "Europe/Helsinki",
           "Europe/Budapest", "Europe/Bucharest", "Europe/Kiev", "Europe/Chisinau"}
NO_DST = {"America/Phoenix", "Pacific/Honolulu", "Asia/Kolkata", "Asia/Calcutta", "Asia/Shanghai", "Asia/Singapore",
          "Asia/Hong_Kong", "Asia/Tokyo", "Asia/Seoul", "Asia/Dubai", "Europe/Moscow", "Europe/Istanbul",
          "Atlantic/Reykjavik", "America/Sao_Paulo", "UTC", "Etc/UTC", "GMT"}


def _nth_sunday(y, mo, n):
    d = _nth_weekday(y, mo, 6, n)
    return date(y, mo, d)


class RuleTZ(tzinfo):
    """US or EU daylight-saving rules without tzdata. Exact except inside the one-hour switch windows."""

    def __init__(self, std_hours, rule):
        self.std, self.rule = timedelta(hours=std_hours), rule

    def _dst(self, dt):
        y = dt.year
        if self.rule == "US":
            s = datetime.combine(_nth_sunday(y, 3, 2), datetime.min.time()) + timedelta(hours=2)
            e = datetime.combine(_nth_sunday(y, 11, 1), datetime.min.time()) + timedelta(hours=1)  # 2:00 DST wall = 1:00 std
            return s <= dt.replace(tzinfo=None) < e
        s = datetime.combine(_nth_sunday(y, 3, -1), datetime.min.time()) + timedelta(hours=1) + self.std
        e = datetime.combine(_nth_sunday(y, 10, -1), datetime.min.time()) + timedelta(hours=1) + self.std
        return s <= dt.replace(tzinfo=None) < e

    def utcoffset(self, dt):
        return self.std + (timedelta(hours=1) if dt is not None and self._dst(dt) else timedelta(0))

    def dst(self, dt):
        return timedelta(hours=1) if dt is not None and self._dst(dt) else timedelta(0)

    def tzname(self, dt):
        return "Rule"


def resolve_tz(tzid, vtz_std=None):
    """Return (tzinfo or None, approx). None means 'treat as local floating time'."""
    name = (tzid or "").strip().strip('"')
    if not name:
        return None, True
    low = name.lower()
    if low in ("utc", "gmt", "z", "etc/utc"):
        return timezone.utc, False
    iana = WIN_TZ[low][0] if low in WIN_TZ else name
    if ZoneInfo is not None:
        try:
            return ZoneInfo(iana), False
        except Exception:  # noqa: BLE001
            pass
    off = IANA_STD.get(iana)
    if off is None and low in WIN_TZ:
        off = WIN_TZ[low][1]
    if off is not None:
        if iana in US_RULE:
            return RuleTZ(off, "US"), False
        if iana in EU_RULE:
            return RuleTZ(off, "EU"), False
        if iana in NO_DST:
            return timezone(timedelta(hours=off)), False
    if off is None:
        off = vtz_std
    if off is None:
        return None, True
    return timezone(timedelta(hours=off)), True


# -------------------------------------------------------------------- parsing
def unfold(text):
    lines = []
    for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if ln[:1] in (" ", "\t") and lines:
            lines[-1] += ln[1:]
        else:
            lines.append(ln)
    return lines


def parse_prop(line):
    """'NAME;P=V;P2="a:b":value' -> (NAME, {P: V}, value) or None."""
    i, q = 0, False
    while i < len(line):
        c = line[i]
        if c == '"':
            q = not q
        elif c == ":" and not q:
            break
        i += 1
    else:
        return None
    head, value = line[:i], line[i + 1:]
    parts, cur, q = [], "", False
    for c in head:
        if c == '"':
            q = not q
            cur += c
        elif c == ";" and not q:
            parts.append(cur)
            cur = ""
        else:
            cur += c
    parts.append(cur)
    name = parts[0].strip().upper()
    if not name:
        return None
    params = {}
    for p in parts[1:]:
        if "=" in p:
            k, v = p.split("=", 1)
            params[k.strip().upper()] = v.strip().strip('"')
    return name, params, value


def unescape(v):
    return re.sub(r"\\([nN,;\\])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), v or "")


def _to_local(dt_naive, tz):
    """Wall time in tz -> naive datetime in the machine's local zone."""
    if tz is None:
        return dt_naive
    try:
        return dt_naive.replace(tzinfo=tz).astimezone().replace(tzinfo=None)
    except (OverflowError, OSError, ValueError):
        return dt_naive


DT_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})?(Z)?)?$", re.I)


def parse_dt(value, params, vtz):
    """Return dict {wall: naive wall datetime, tz, allday, approx} or None."""
    v = (value or "").strip()
    m = DT_RE.match(v)
    if not m:
        return None
    y, mo, d, hh, mm, ss, z = m.groups()
    try:
        if hh is None:
            return {"wall": datetime(int(y), int(mo), int(d)), "tz": None, "allday": True, "approx": False}
        wall = datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss or 0))
    except ValueError:
        return None
    if z:
        return {"wall": wall, "tz": timezone.utc, "allday": False, "approx": False}
    if params.get("VALUE", "").upper() == "DATE":
        return {"wall": wall.replace(hour=0, minute=0), "tz": None, "allday": True, "approx": False}
    tzid = params.get("TZID")
    if not tzid:
        return {"wall": wall, "tz": None, "allday": False, "approx": False}  # floating = local by definition
    tz, approx = resolve_tz(tzid, vtz.get(tzid))
    return {"wall": wall, "tz": tz, "allday": False, "approx": approx or tz is None}


def parse_duration(v):
    m = re.match(r"^([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$", (v or "").strip(), re.I)
    if not m:
        return None
    sign, w, d, h, mi, s = m.groups()
    td = timedelta(weeks=int(w or 0), days=int(d or 0), hours=int(h or 0), minutes=int(mi or 0), seconds=int(s or 0))
    return -td if sign == "-" else td


DAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


def parse_rrule(v):
    r = {}
    for part in (v or "").split(";"):
        if "=" in part:
            k, val = part.split("=", 1)
            r[k.strip().upper()] = val.strip().upper()
    return r


def rrule_supported(r):
    """True when expand_rrule can handle it exactly."""
    f = r.get("FREQ")
    if f not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY"):
        return False
    allowed = {"FREQ", "INTERVAL", "COUNT", "UNTIL", "WKST"}
    if f == "WEEKLY":
        allowed |= {"BYDAY"}
    if f == "MONTHLY":
        allowed |= {"BYDAY", "BYMONTHDAY"}
    if set(r) - allowed:
        return False
    try:
        if int(r.get("INTERVAL", "1")) < 1:
            return False
        if "COUNT" in r and int(r["COUNT"]) < 1:
            return False
    except ValueError:
        return False
    bd = r.get("BYDAY")
    if bd:
        for tok in bd.split(","):
            m = re.match(r"^([+-]?\d{1,2})?(MO|TU|WE|TH|FR|SA|SU)$", tok)
            if not m:
                return False
            if m.group(1) and f != "MONTHLY":
                return False
    if "BYMONTHDAY" in r:
        try:
            if any(not (1 <= abs(int(x)) <= 31) for x in r["BYMONTHDAY"].split(",")):
                return False
        except ValueError:
            return False
    if "BYDAY" in r and "BYMONTHDAY" in r:
        return False
    return True


def _nth_weekday(y, mo, wd, n):
    last = calendar.monthrange(y, mo)[1]
    days = [d for d in range(1, last + 1) if date(y, mo, d).weekday() == wd]
    try:
        return days[n - 1] if n > 0 else days[n]
    except IndexError:
        return None


def expand_rrule(r, start, until_limit, max_iter=20000):
    """Yield naive wall datetimes of occurrences (including start) up to until_limit (naive wall)."""
    f, step = r["FREQ"], int(r.get("INTERVAL", "1"))
    count = int(r["COUNT"]) if "COUNT" in r else None
    until = None
    if "UNTIL" in r:
        m = DT_RE.match(r["UNTIL"])
        if m:
            try:
                until = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4) or 23),
                                 int(m.group(5) or 59), int(m.group(6) or 59))
            except ValueError:
                until = None
    out, n, it = [], 0, 0
    t = start.time()

    def emit(d):
        nonlocal n
        cand = datetime.combine(d, t)
        if cand < start:
            return True
        if until and cand > until:
            return False
        if count is not None and n >= count:
            return False
        if cand > until_limit:
            return False
        n += 1
        out.append(cand)
        return True

    if f == "DAILY":
        d = start.date()
        while it < max_iter and emit(d):
            d += timedelta(days=step)
            it += 1
    elif f == "WEEKLY":
        wds = sorted({DAYS.index(re.sub(r"[^A-Z]", "", x)) for x in r["BYDAY"].split(",")}) if r.get("BYDAY") else [start.weekday()]
        wk0 = start.date() - timedelta(days=start.weekday())  # Monday-based weeks
        go = True
        while go and it < max_iter:
            for wd in wds:
                if not emit(wk0 + timedelta(days=wd)):
                    go = False
                    break
            wk0 += timedelta(weeks=step)
            it += 1
    elif f == "MONTHLY":
        y, mo = start.year, start.month
        while it < max_iter:
            days = []
            if r.get("BYDAY"):
                for tok in r["BYDAY"].split(","):
                    m = re.match(r"^([+-]?\d{1,2})?(MO|TU|WE|TH|FR|SA|SU)$", tok)
                    wd = DAYS.index(m.group(2))
                    if m.group(1):
                        dd = _nth_weekday(y, mo, wd, int(m.group(1)))
                        if dd:
                            days.append(dd)
                    else:
                        days += [d for d in range(1, calendar.monthrange(y, mo)[1] + 1) if date(y, mo, d).weekday() == wd]
            elif r.get("BYMONTHDAY"):
                last = calendar.monthrange(y, mo)[1]
                for x in r["BYMONTHDAY"].split(","):
                    x = int(x)
                    dd = x if x > 0 else last + 1 + x
                    if 1 <= dd <= last:
                        days.append(dd)
            else:
                if start.day <= calendar.monthrange(y, mo)[1]:
                    days.append(start.day)
            stop = False
            for dd in sorted(set(days)):
                d = date(y, mo, dd)
                cand = datetime.combine(d, t)
                if cand < start:
                    continue
                if (until and cand > until) or (count is not None and n >= count) or cand > until_limit:
                    stop = True
                    break
                emit(d)
            if stop or datetime(y, mo, 1) > until_limit:
                break
            mo += step
            y += (mo - 1) // 12
            mo = (mo - 1) % 12 + 1
            it += 1
    else:  # YEARLY
        y = start.year
        while it < max_iter:
            if start.month == 2 and start.day == 29 and not calendar.isleap(y):
                pass
            else:
                try:
                    if not emit(date(y, start.month, start.day)):
                        break
                except ValueError:
                    pass
            if datetime(y, 1, 1) > until_limit:
                break
            y += step
            it += 1
    return out


def _fmt(dt, allday):
    return dt.strftime("%Y-%m-%d") if allday else dt.strftime("%Y-%m-%dT%H:%M:%S")


def parse_ics(text, today=None, back_days=30, fwd_days=120, max_events=2000):
    """Parse ICS text into a list of event dicts inside the window. Never raises."""
    try:
        return _parse_ics(text, today, back_days, fwd_days, max_events)
    except Exception:  # noqa: BLE001
        return []


def _parse_ics(text, today, back_days, fwd_days, max_events):
    today = today or date.today()
    win_start = datetime.combine(today - timedelta(days=back_days), datetime.min.time())
    win_end = datetime.combine(today + timedelta(days=fwd_days + 1), datetime.min.time())
    vtz, events = {}, []
    cur, stack, cur_tz = None, [], None
    for line in unfold(text or ""):
        pp = parse_prop(line)
        if not pp:
            continue
        name, params, value = pp
        if name == "BEGIN":
            stack.append(value.strip().upper())
            if value.strip().upper() == "VEVENT":
                cur = {"props": []}
            elif value.strip().upper() == "VTIMEZONE":
                cur_tz = {"id": None, "std": None, "in_std": False}
            elif value.strip().upper() == "STANDARD" and cur_tz is not None:
                cur_tz["in_std"] = True
            continue
        if name == "END":
            kind = value.strip().upper()
            if stack and stack[-1] == kind:
                stack.pop()
            if kind == "VEVENT" and cur is not None:
                events.append(cur)
                cur = None
            elif kind == "STANDARD" and cur_tz is not None:
                cur_tz["in_std"] = False
            elif kind == "VTIMEZONE" and cur_tz is not None:
                if cur_tz["id"] and cur_tz["std"] is not None:
                    vtz[cur_tz["id"]] = cur_tz["std"]
                cur_tz = None
            continue
        if cur is not None and stack and stack[-1] == "VEVENT":
            cur["props"].append((name, params, value))
        elif cur_tz is not None:
            if name == "TZID" and stack and stack[-1] == "VTIMEZONE":
                cur_tz["id"] = value.strip()
            elif name == "TZOFFSETTO" and cur_tz["in_std"]:
                m = re.match(r"^([+-])(\d{2})(\d{2})", value.strip())
                if m:
                    cur_tz["std"] = (1 if m.group(1) == "+" else -1) * (int(m.group(2)) + int(m.group(3)) / 60)

    # Build raw events
    raw, overrides = [], {}
    for ev in events:
        try:
            r = _build(ev["props"], vtz)
        except Exception:  # noqa: BLE001
            r = None
        if not r:
            continue
        if r["recid"] is not None:
            overrides[(r["uid"], r["recid"])] = r
        else:
            raw.append(r)

    out = []

    def add(title, loc, s_wall, dur, base, uid_key=None):
        s_loc = _to_local(s_wall, base["tz"]) if not base["allday"] else s_wall
        e_loc = s_loc + dur
        if base["allday"]:
            e_loc = max(e_loc - timedelta(days=1), s_loc)  # inclusive last day
            if s_loc >= win_end or e_loc + timedelta(days=1) <= win_start:
                return
        else:
            if s_loc >= win_end or max(e_loc, s_loc + timedelta(seconds=1)) <= win_start:
                return
        out.append({"title": title or "(No title)", "start": _fmt(s_loc, base["allday"]), "end": _fmt(e_loc, base["allday"]),
                    "allDay": base["allday"], "location": loc, "approx": bool(base["approx"] or base.get("rr_approx")),
                    "approxNote": base.get("note", "")})

    for b in raw:
        if len(out) >= max_events:
            break
        approx_note = []
        if b["approx_tz"]:
            approx_note.append("time zone approximated")
        b["approx"] = b["approx_tz"]
        b["note"] = ""
        dur = b["dur"]
        if b["rrule"]:
            rr = b["rrule"]
            if rrule_supported(rr):
                lim = win_end + timedelta(days=2)
                occ = expand_rrule(rr, b["wall"], lim)
                for o in occ:
                    if len(out) >= max_events:
                        break
                    key = _key(o, b)
                    if key in b["exdates"]:
                        continue
                    ov = overrides.get((b["uid"], key))
                    if ov is not None:
                        continue  # the override is emitted below
                    add(b["title"], b["loc"], o, dur, b)
            else:
                b["rr_approx"] = True
                b["approx"] = True
                approx_note.append("repeat rule not fully supported; showing first occurrence")
                b["note"] = "; ".join(approx_note)
                add(b["title"], b["loc"], b["wall"], dur, b)
                continue
        else:
            add(b["title"], b["loc"], b["wall"], dur, b)
    for ov in overrides.values():
        if len(out) >= max_events:
            break
        if ov["cancelled"]:
            continue
        ov["approx"] = ov["approx_tz"]
        ov["note"] = ""
        add(ov["title"], ov["loc"], ov["wall"], ov["dur"], ov)
    out.sort(key=lambda e: (e["start"], e["title"]))
    for e in out:
        if e["approx"] and not e["approxNote"]:
            e["approxNote"] = "time zone approximated"
    return out[:max_events]


def _key(wall, base):
    """Comparable key for an occurrence: local start (naive), or the date for all-day."""
    return wall.date() if base["allday"] else _to_local(wall, base["tz"])


def _build(props, vtz):
    d = {}
    exd, rid = [], None
    for name, params, value in props:
        if name in ("SUMMARY", "LOCATION", "UID", "STATUS", "DTSTART", "DTEND", "DURATION", "RRULE"):
            d.setdefault(name, (params, value))
        elif name == "EXDATE":
            exd.append((params, value))
        elif name == "RECURRENCE-ID":
            rid = (params, value)
    if "DTSTART" not in d:
        return None
    if d.get("STATUS", ({}, ""))[1].strip().upper() == "CANCELLED":
        if rid is None:
            return None
    st = parse_dt(d["DTSTART"][1], d["DTSTART"][0], vtz)
    if not st:
        return None
    dur = None
    if "DTEND" in d:
        en = parse_dt(d["DTEND"][1], d["DTEND"][0], vtz)
        if en:
            if st["allday"]:
                dur = en["wall"] - st["wall"]
            else:
                a = _to_local(st["wall"], st["tz"])
                b = _to_local(en["wall"], en["tz"])
                dur = b - a
    if dur is None and "DURATION" in d:
        dur = parse_duration(d["DURATION"][1])
    if dur is None or dur < timedelta(0):
        dur = timedelta(days=1) if st["allday"] else timedelta(0)
    if st["allday"] and dur < timedelta(days=1):
        dur = timedelta(days=1)
    base = {"uid": d.get("UID", ({}, ""))[1].strip() or None, "title": unescape(d.get("SUMMARY", ({}, ""))[1]).strip()[:200],
            "loc": unescape(d.get("LOCATION", ({}, ""))[1]).strip()[:200], "wall": st["wall"], "tz": st["tz"],
            "allday": st["allday"], "approx_tz": st["approx"], "dur": dur, "recid": None,
            "rrule": parse_rrule(d["RRULE"][1]) if "RRULE" in d else None, "exdates": set(),
            "cancelled": d.get("STATUS", ({}, ""))[1].strip().upper() == "CANCELLED"}
    for params, value in exd:
        for v in value.split(","):
            x = parse_dt(v, params, vtz)
            if x:
                base["exdates"].add(x["wall"].date() if st["allday"] else _to_local(x["wall"], x["tz"]))
    if rid is not None:
        x = parse_dt(rid[1], rid[0], vtz)
        if not x:
            return None
        base["recid"] = x["wall"].date() if x["allday"] else _to_local(x["wall"], x["tz"])
        base["rrule"] = None
    return base
