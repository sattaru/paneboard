"""Run: python -m unittest discover -s tests -v   (from the Paneboard folder). Stdlib only, no network."""
import atexit
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.request
from datetime import date, datetime, timezone
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

TEST_PORT = 0  # ephemeral: set to the real bound port in setUpClass
_tmp = tempfile.mkdtemp(prefix="dock-test-")
atexit.register(shutil.rmtree, _tmp, True)
FIXTURE = os.path.join(_tmp, "fx.ics")
os.environ["DOCK_PORT"] = "8791"  # only serve.py import-time default; the test server binds an ephemeral port
os.environ["DOCK_CAL_FILE"] = os.path.join(_tmp, "calendars.local.json")
os.environ["DOCK_ICS_FIXTURE"] = FIXTURE

TODAY = date(2026, 12, 2)


def vcal(*events):
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n" + "".join("BEGIN:VEVENT\r\n" + e.strip("\r\n").replace("\n", "\r\n") + "\r\nEND:VEVENT\r\n" for e in events) + "END:VCALENDAR\r\n"


with open(FIXTURE, "w", encoding="utf-8") as fh:
    fh.write(vcal("UID:f1\nSUMMARY:Fixture event\nDTSTART;VALUE=DATE:20261203\nDTEND;VALUE=DATE:20261204"))

from paneboard import ics  # noqa: E402
if "PANEBOARD_DATA_DIR" not in os.environ:
    _DATA_TMP = tempfile.mkdtemp(prefix="paneboard-test-data-")  # never the checkout or the real data folder
    atexit.register(shutil.rmtree, _DATA_TMP, True)
    os.environ["PANEBOARD_DATA_DIR"] = _DATA_TMP
from paneboard import server as serve  # noqa: E402


def local_of_utc(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc).astimezone().replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:%S")


def parse(*events, **kw):
    return ics.parse_ics(vcal(*events), today=TODAY, **kw)


class ParserTests(unittest.TestCase):
    def test_utc_event(self):
        ev = parse("UID:1\nSUMMARY:Standup\nDTSTART:20261203T170000Z\nDTEND:20261203T173000Z\nLOCATION:Room 4")
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["title"], "Standup")
        self.assertEqual(ev[0]["start"], local_of_utc(2026, 12, 3, 17, 0))
        self.assertEqual(ev[0]["end"], local_of_utc(2026, 12, 3, 17, 30))
        self.assertEqual(ev[0]["location"], "Room 4")
        self.assertFalse(ev[0]["allDay"])
        self.assertFalse(ev[0]["approx"])

    def test_floating_event_is_local(self):
        ev = parse("UID:1\nSUMMARY:Float\nDTSTART:20261203T090000\nDURATION:PT45M")
        self.assertEqual(ev[0]["start"], "2026-12-03T09:00:00")
        self.assertEqual(ev[0]["end"], "2026-12-03T09:45:00")

    def test_tzid_event(self):
        ev = parse("UID:1\nSUMMARY:Tz\nDTSTART;TZID=Pacific Standard Time:20261203T090000\nDTEND;TZID=Pacific Standard Time:20261203T100000")
        self.assertEqual(len(ev), 1)
        # 09:00 PST in December is 17:00 UTC whether resolved by zoneinfo or by the fixed-offset fallback
        self.assertEqual(ev[0]["start"], local_of_utc(2026, 12, 3, 17, 0))
        self.assertEqual(ev[0]["end"], local_of_utc(2026, 12, 3, 18, 0))

    def test_tzid_daylight_saving_without_tzdata(self):
        ev = parse("UID:1\nSUMMARY:Summer\nDTSTART;TZID=Pacific Standard Time:20260701T090000\nDURATION:PT1H")
        self.assertEqual(ev, [])  # outside the window; check the zone rule directly
        tz, approx = ics.resolve_tz("Pacific Standard Time")
        self.assertEqual(tz.utcoffset(datetime(2026, 7, 1, 9)).total_seconds(), -7 * 3600)
        self.assertEqual(tz.utcoffset(datetime(2026, 12, 1, 9)).total_seconds(), -8 * 3600)
        eu, _ = ics.resolve_tz("W. Europe Standard Time")
        self.assertEqual(eu.utcoffset(datetime(2026, 7, 1, 9)).total_seconds(), 2 * 3600)
        self.assertEqual(eu.utcoffset(datetime(2026, 12, 1, 9)).total_seconds(), 3600)

    def test_unknown_tzid_is_approx(self):
        ev = parse("UID:1\nSUMMARY:Odd\nDTSTART;TZID=Mars/Olympus:20261203T090000\nDURATION:PT1H")
        self.assertTrue(ev[0]["approx"])
        self.assertEqual(ev[0]["start"], "2026-12-03T09:00:00")

    def test_vtimezone_fallback_offset(self):
        text = ("BEGIN:VCALENDAR\r\nBEGIN:VTIMEZONE\r\nTZID:Custom Zone\r\nBEGIN:STANDARD\r\nTZOFFSETFROM:-0500\r\nTZOFFSETTO:-0500\r\nEND:STANDARD\r\nEND:VTIMEZONE\r\n"
                "BEGIN:VEVENT\r\nUID:1\r\nSUMMARY:C\r\nDTSTART;TZID=Custom Zone:20261203T090000\r\nDURATION:PT1H\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
        ev = ics.parse_ics(text, today=TODAY)
        self.assertEqual(ev[0]["start"], local_of_utc(2026, 12, 3, 14, 0))
        self.assertTrue(ev[0]["approx"])

    def test_all_day(self):
        ev = parse("UID:1\nSUMMARY:Holiday\nDTSTART;VALUE=DATE:20261210\nDTEND;VALUE=DATE:20261212")
        self.assertTrue(ev[0]["allDay"])
        self.assertEqual((ev[0]["start"], ev[0]["end"]), ("2026-12-10", "2026-12-11"))  # inclusive last day

    def test_all_day_single_without_dtend(self):
        ev = parse("UID:1\nSUMMARY:One\nDTSTART;VALUE=DATE:20261210")
        self.assertEqual((ev[0]["start"], ev[0]["end"]), ("2026-12-10", "2026-12-10"))

    def test_weekly_byday_count(self):
        ev = parse("UID:w\nSUMMARY:Gym\nDTSTART:20261201T100000\nDURATION:PT1H\nRRULE:FREQ=WEEKLY;BYDAY=MO,WE;COUNT=4")
        # 1 Dec 2026 is a Tuesday -> first Mon/Wed on or after: Wed 2, Mon 7, Wed 9, Mon 14
        self.assertEqual([e["start"][:10] for e in ev], ["2026-12-02", "2026-12-07", "2026-12-09", "2026-12-14"])

    def test_weekly_interval_until(self):
        ev = parse("UID:w\nSUMMARY:Biweekly\nDTSTART:20261201T100000\nRRULE:FREQ=WEEKLY;INTERVAL=2;UNTIL=20261231T000000Z")
        self.assertEqual([e["start"][:10] for e in ev], ["2026-12-01", "2026-12-15", "2026-12-29"])

    def test_daily_and_monthly_and_yearly(self):
        d = parse("UID:d\nSUMMARY:D\nDTSTART:20261201T080000\nRRULE:FREQ=DAILY;COUNT=3")
        self.assertEqual(len(d), 3)
        m = parse("UID:m\nSUMMARY:M\nDTSTART:20261215T080000\nRRULE:FREQ=MONTHLY;COUNT=3")
        self.assertEqual([e["start"][:10] for e in m], ["2026-12-15", "2027-01-15", "2027-02-15"])
        y = parse("UID:y\nSUMMARY:Y\nDTSTART;VALUE=DATE:20261220\nRRULE:FREQ=YEARLY")
        self.assertEqual([e["start"] for e in y], ["2026-12-20"])  # next one is beyond +120 days

    def test_monthly_nth_weekday(self):
        m = parse("UID:m\nSUMMARY:M\nDTSTART:20261208T080000\nRRULE:FREQ=MONTHLY;BYDAY=2TU;COUNT=3")
        self.assertEqual([e["start"][:10] for e in m], ["2026-12-08", "2027-01-12", "2027-02-09"])

    def test_exdate(self):
        ev = parse("UID:x\nSUMMARY:X\nDTSTART:20261201T100000\nRRULE:FREQ=DAILY;COUNT=4\nEXDATE:20261202T100000")
        self.assertEqual([e["start"][:10] for e in ev], ["2026-12-01", "2026-12-03", "2026-12-04"])

    def test_exdate_utc_series(self):
        ev = parse("UID:x\nSUMMARY:X\nDTSTART:20261201T100000Z\nRRULE:FREQ=DAILY;COUNT=3\nEXDATE:20261202T100000Z")
        self.assertEqual(len(ev), 2)

    def test_recurrence_id_override_and_cancel(self):
        master = "UID:r\nSUMMARY:Series\nDTSTART:20261201T100000\nRRULE:FREQ=DAILY;COUNT=3"
        moved = "UID:r\nSUMMARY:Moved\nRECURRENCE-ID:20261202T100000\nDTSTART:20261202T150000"
        cancelled = "UID:r\nSUMMARY:Gone\nRECURRENCE-ID:20261203T100000\nDTSTART:20261203T100000\nSTATUS:CANCELLED"
        ev = parse(master, moved, cancelled)
        self.assertEqual([(e["title"], e["start"]) for e in ev],
                         [("Series", "2026-12-01T10:00:00"), ("Moved", "2026-12-02T15:00:00")])

    def test_cancelled_skipped(self):
        self.assertEqual(parse("UID:1\nSUMMARY:No\nDTSTART:20261203T100000\nSTATUS:CANCELLED"), [])

    def test_unsupported_rrule_degrades(self):
        ev = parse("UID:u\nSUMMARY:Odd\nDTSTART:20261201T100000\nRRULE:FREQ=MONTHLY;BYSETPOS=-1;BYDAY=MO,TU,WE,TH,FR")
        self.assertEqual(len(ev), 1)
        self.assertTrue(ev[0]["approx"])
        ev = parse("UID:u\nSUMMARY:Odd\nDTSTART:20261201T100000\nRRULE:FREQ=HOURLY")
        self.assertEqual(len(ev), 1)
        self.assertTrue(ev[0]["approx"])

    def test_line_folding_and_escapes(self):
        text = "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:1\r\nSUMMARY:A very long\r\n  title that is folded\\, with comma\r\nDTSTART:20261203T100000\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        ev = ics.parse_ics(text, today=TODAY)
        self.assertEqual(ev[0]["title"], "A very long title that is folded, with comma")

    def test_window_and_cap(self):
        far = parse("UID:1\nSUMMARY:Far\nDTSTART:20270601T100000", )
        self.assertEqual(far, [])
        old = parse("UID:1\nSUMMARY:Old\nDTSTART:20260101T100000")
        self.assertEqual(old, [])
        many = parse("UID:1\nSUMMARY:Many\nDTSTART:20261101T000000\nRRULE:FREQ=DAILY", max_events=50)
        self.assertEqual(len(many), 50)

    def test_malformed_never_raises(self):
        for bad in ["", "garbage", "BEGIN:VEVENT\nDTSTART:notadate\nEND:VEVENT", "BEGIN:VEVENT\nSUMMARY\nEND:VEVENT",
                    "BEGIN:VEVENT\nDTSTART:20261303T250000Z\nEND:VEVENT", "END:VEVENT\nEND:VEVENT", "\x00\x01:::;;;",
                    "BEGIN:VEVENT\nDTSTART:20261203T100000\nRRULE:FREQ=DAILY;COUNT=abc\nEND:VEVENT",
                    "BEGIN:VEVENT\nDTSTART:20261203T100000\nRRULE:FREQ=DAILY;INTERVAL=0\nEND:VEVENT",
                    "BEGIN:VEVENT\nDTSTART:20261203T100000\nDURATION:xx\nEND:VEVENT", None]:
            self.assertIsInstance(ics.parse_ics(bad, today=TODAY), list)

    def test_no_description_or_attendees_leak(self):
        ev = parse("UID:1\nSUMMARY:S\nDTSTART:20261203T100000\nDESCRIPTION:secret notes\nATTENDEE:mailto:a@b.com\nORGANIZER:mailto:o@b.com")
        self.assertEqual(set(ev[0]), {"title", "start", "end", "allDay", "location", "approx", "approxNote"})


class UrlGuardTests(unittest.TestCase):
    ok = ["https://calendar.google.com/calendar/ical/x%40gmail.com/private-abc123/basic.ics",
          "https://outlook.live.com/owa/calendar/abc/def/calendar.ics",
          "https://outlook.office365.com/owa/calendar/abc/def/calendar.ics",
          "https://outlook.office.com/owa/calendar/abc/calendar.ics",
          "https://eu.outlook.office365.com/owa/calendar/a/calendar.ics",
          "https://something.outlook.com/x.ics",
          "https://calendar.google.com:443/calendar/ical/a/basic.ics"]
    bad = ["http://calendar.google.com/a.ics", "https://localhost/a.ics", "https://127.0.0.1/a.ics", "https://[::1]/a.ics",
           "https://10.0.0.5/a.ics", "https://2130706433/a.ics", "https://user:pass@calendar.google.com/a.ics",
           "https://calendar.google.com@evil.com/a.ics", "https://calendar.google.com:8443/a.ics", "https://evil.com/a.ics",
           "https://calendar.google.com.evil.com/a.ics", "https://evilcalendar.google.com.attacker.io/a.ics",
           "https://notoutlook.com/a.ics", "https://outlook.com.evil.io/a.ics", "ftp://calendar.google.com/a.ics",
           "file:///etc/passwd", "javascript:alert(1)", "", "   ", "https://", "calendar.google.com/a.ics", None, 5,
           "https://foo.localhost/a.ics", "https://calendar.google.com/a b.ics"]

    def test_allowed(self):
        for u in self.ok:
            self.assertTrue(ics.normalize_url(u).startswith("https://"), u)

    def test_rejected(self):
        for u in self.bad:
            with self.assertRaises(ics.FeedError, msg=repr(u)):
                ics.normalize_url(u)

    def test_webcal_converted(self):
        self.assertEqual(ics.normalize_url("webcal://calendar.google.com/calendar/ical/a/basic.ics"),
                         "https://calendar.google.com/calendar/ical/a/basic.ics")
        with self.assertRaises(ics.FeedError):
            ics.normalize_url("webcal://evil.com/a.ics")

    def test_error_text_never_contains_url(self):
        secret = "SECRETTOKEN123456"
        for u in ["https://evil.com/%s.ics" % secret, "http://calendar.google.com/%s.ics" % secret,
                  "https://user:%s@calendar.google.com/a.ics" % secret]:
            with self.assertRaises(ics.FeedError) as cm:
                ics.normalize_url(u)
            self.assertNotIn(secret, cm.exception.message)
            self.assertNotIn(secret, str(cm.exception))

    def test_mask(self):
        m = ics.mask_url("https://calendar.google.com/calendar/ical/x/private-abc/basic.c0ffee")
        self.assertEqual(m, "https://calendar.google.com/…c0ffee")

    def test_redirect_out_rejected(self):
        h = ics._Redirects()
        req = urllib.request.Request("https://calendar.google.com/a.ics")
        for target in ["https://evil.com/a.ics", "http://calendar.google.com/a.ics", "https://127.0.0.1/a.ics",
                       "https://localhost/a.ics", "https://user@calendar.google.com/a.ics"]:
            with self.assertRaises(ics.FeedError, msg=target):
                h.redirect_request(req, None, 302, "Found", {}, target)

    def test_redirect_limit_is_three(self):
        self.assertEqual(ics._Redirects.max_redirections, 3)


class FakeResp:
    def __init__(self, body, ctype):
        self.body, self.headers, self.pos = body, {"Content-Type": ctype}, 0

    def read(self, n):
        c, self.pos = self.body[self.pos:self.pos + n], self.pos + n
        return c

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    def __init__(self, resp):
        self.resp = resp

    def open(self, req, timeout=None):
        return self.resp


class FetchTests(unittest.TestCase):
    def setUp(self):
        self._dns = ics._check_dns
        ics._check_dns = lambda h: None

    def tearDown(self):
        ics._check_dns = self._dns

    URL = "https://calendar.google.com/calendar/ical/a/basic.ics"

    def test_ok(self):
        self.assertIn("VCALENDAR", ics.fetch_ics(self.URL, FakeOpener(FakeResp(b"BEGIN:VCALENDAR\r\nEND:VCALENDAR", "text/calendar; charset=utf-8"))))

    def test_wrong_content_type(self):
        with self.assertRaises(ics.FeedError) as cm:
            ics.fetch_ics(self.URL, FakeOpener(FakeResp(b"<html>", "text/html")))
        self.assertEqual(cm.exception.code, "bad_feed")

    def test_too_large(self):
        with self.assertRaises(ics.FeedError) as cm:
            ics.fetch_ics(self.URL, FakeOpener(FakeResp(b"x" * (ics.MAX_BODY + 10), "text/plain")))
        self.assertEqual(cm.exception.code, "too_large")


# ------------------------------------------------------------- server tests
class _TestServer(ThreadingHTTPServer):
    # Windows: SO_REUSEADDR lets a second process bind the same port; tests bind port 0 and never share listeners.
    allow_reuse_address = False
    daemon_threads = True


class ServerTests(unittest.TestCase):
    srv = None
    thread = None
    _old_ao = None

    @classmethod
    def setUpClass(cls):
        global TEST_PORT
        try:
            cls.srv = _TestServer(("127.0.0.1", 0), serve.Handler)
            TEST_PORT = cls.srv.server_address[1]
            cls._old_ao = set(serve.ALLOWED_ORIGINS)
            serve.ALLOWED_ORIGINS.update({"http://127.0.0.1:%d" % TEST_PORT, "http://localhost:%d" % TEST_PORT})
            cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
            cls.thread.start()
            cls.token = cls.call("GET", "/api/csrf")[2]["token"]
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        if cls.srv is not None:
            if cls.thread is not None:
                cls.srv.shutdown()
            cls.srv.server_close()
            if cls.thread is not None:
                cls.thread.join(5)
        if cls._old_ao is not None:
            serve.ALLOWED_ORIGINS.clear()
            serve.ALLOWED_ORIGINS.update(cls._old_ao)

    @classmethod
    def call(cls, method, path, body=None, headers=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", TEST_PORT, timeout=10)
        h = dict(headers or {})
        data = None
        if body is not None:
            data = body if isinstance(body, (bytes, str)) else json.dumps(body)
            h.setdefault("Content-Type", "application/json")
        if host:
            h["Host"] = host
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            return r.status, dict(r.getheaders()), json.loads(raw.decode("utf-8"))
        except ValueError:
            return r.status, dict(r.getheaders()), raw

    def tok(self, **extra):
        h = {"X-Dock-Token": self.token}
        h.update(extra)
        return h

    def test_csrf_endpoint(self):
        s, _, b = self.call("GET", "/api/csrf")
        self.assertEqual(s, 200)
        self.assertGreater(len(b["token"]), 20)
        s, _, _ = self.call("GET", "/api/csrf", headers={"Origin": "http://evil.example"})
        self.assertEqual(s, 403)
        s, _, _ = self.call("GET", "/api/csrf", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(s, 403)
        s, _, _ = self.call("GET", "/api/csrf", host="evil.example")
        self.assertEqual(s, 403)

    def test_token_not_in_static_files(self):
        for p in ("/index.html", "/serve.py", "/ics.py"):
            s, _, b = self.call("GET", p)
            text = b if isinstance(b, bytes) else json.dumps(b).encode()
            self.assertNotIn(self.token.encode(), text)

    def test_write_without_token_403(self):
        good = {"name": "x", "url": "https://calendar.google.com/calendar/ical/a/basic.ics"}
        for m, p, b in [("POST", "/api/calendars", good), ("POST", "/api/calendars/refresh", None),
                        ("PATCH", "/api/calendars/c1", {"enabled": False}), ("DELETE", "/api/calendars/c1", None)]:
            self.assertEqual(self.call(m, p, b)[0], 403, (m, p))
            self.assertEqual(self.call(m, p, b, headers={"X-Dock-Token": "wrong"})[0], 403, (m, p))

    def test_write_bad_origin_403_even_with_token(self):
        s, _, _ = self.call("POST", "/api/calendars/refresh", None, headers=self.tok(Origin="http://evil.example"))
        self.assertEqual(s, 403)
        s, _, _ = self.call("POST", "/api/calendars/refresh", None, headers=self.tok(Origin="null"))
        self.assertEqual(s, 403)
        s, _, _ = self.call("POST", "/api/calendars/refresh", None, headers=self.tok(Origin="http://127.0.0.1:1"))
        self.assertEqual(s, 403)

    def test_good_origin_ok(self):
        for o in ("http://127.0.0.1:%d" % TEST_PORT, "http://localhost:%d" % TEST_PORT):
            s, _, _ = self.call("POST", "/api/calendars/refresh", None, headers=self.tok(Origin=o))
            self.assertEqual(s, 200, o)

    def test_bad_host_403(self):
        s, _, _ = self.call("POST", "/api/calendars/refresh", None, headers=self.tok(), host="evil.example")
        self.assertEqual(s, 403)

    def test_body_too_large_413(self):
        s, _, _ = self.call("POST", "/api/calendars", "x" * 5000, headers=self.tok())
        self.assertEqual(s, 413)

    def test_other_paths_and_methods_405(self):
        for m, p in [("POST", "/index.html"), ("POST", "/api/items"), ("PUT", "/api/calendars"), ("DELETE", "/api/items"),
                     ("PATCH", "/"), ("POST", "/api/calendars/c1"), ("DELETE", "/api/calendars"), ("GET_", "/x")]:
            if m == "GET_":
                continue
            self.assertEqual(self.call(m, p, None, headers=self.tok())[0], 405, (m, p))

    def test_blocked_host_rejected_with_message_and_no_echo(self):
        secret = "SECRETTOKEN123456"
        s, _, b = self.call("POST", "/api/calendars", {"name": "x", "url": "https://evil.example.com/%s.ics" % secret}, headers=self.tok())
        self.assertEqual(s, 400)
        self.assertEqual(b["error"], "blocked_host")
        self.assertNotIn(secret, json.dumps(b))
        for u in ("http://calendar.google.com/a.ics", "https://127.0.0.1/a.ics", "https://localhost/a.ics",
                  "https://u:p@calendar.google.com/a.ics"):
            s, _, b = self.call("POST", "/api/calendars", {"name": "x", "url": u}, headers=self.tok())
            self.assertEqual(s, 400, u)

    def test_feed_file_not_served(self):
        for p in ("/calendars.local.json", "/CALENDARS.LOCAL.JSON", "/calendars%2Elocal%2Ejson", "/ics.py", "/calfeeds.py"):
            self.assertEqual(self.call("GET", p)[0], 404, p)

    def test_fixture_feed_and_events(self):
        s, _, b = self.call("GET", "/api/calendars")
        fx = [f for f in b["feeds"] if f["id"] == "fixture"]
        self.assertEqual(len(fx), 1)
        self.assertNotIn("url", fx[0])
        s, _, b = self.call("GET", "/api/calendar-events?from=2026-12-01&to=2026-12-31")
        self.assertEqual(s, 200)
        self.assertEqual([e["title"] for e in b["events"]], ["Fixture event"])
        self.assertEqual(b["events"][0]["feedName"], "Test fixture")
        self.assertEqual(self.call("GET", "/api/calendar-events?from=nope&to=2026-12-31")[0], 400)
        s, _, b = self.call("GET", "/api/calendar-events?from=2027-03-01&to=2027-03-02")
        self.assertEqual(b["events"], [])
        # fixture can be switched off and the response never contains feed urls
        s, _, b = self.call("PATCH", "/api/calendars/fixture", {"enabled": False}, headers=self.tok())
        self.assertEqual(s, 200)
        self.assertEqual(self.call("GET", "/api/calendar-events?from=2026-12-01&to=2026-12-31")[2]["events"], [])
        self.call("PATCH", "/api/calendars/fixture", {"enabled": True}, headers=self.tok())
        self.assertEqual(self.call("DELETE", "/api/calendars/fixture", None, headers=self.tok())[0], 400)

    def test_add_stores_feed_without_leaking_url(self):
        secret = "ZZSECRET987654"
        real_fetch = serve.CAL.fetch
        serve.CAL.fetch = lambda url: vcal("UID:q\nSUMMARY:Net event\nDTSTART:20261205T100000")
        try:
            s, _, b = self.call("POST", "/api/calendars", {"name": "Work", "url": "webcal://outlook.office365.com/owa/calendar/%s/calendar.ics" % secret,
                                                           "color": "#ff7a90"}, headers=self.tok())
            self.assertEqual(s, 201, b)
            self.assertNotIn(secret, json.dumps(b))
            self.assertEqual(b["feed"]["eventCount"], 1)
            fid = b["feed"]["id"]
            self.assertNotIn(secret, json.dumps(self.call("GET", "/api/calendars")[2]))
            self.assertNotIn(secret, json.dumps(self.call("GET", "/api/calendar-events?from=2026-12-01&to=2026-12-31")[2]))
            with open(os.environ["DOCK_CAL_FILE"], "rb") as fh:
                raw = fh.read()
            if serve.CAL.storage()["encrypted"]:
                self.assertNotIn(secret.encode(), raw)  # DPAPI: not in clear on disk
                self.assertIn(b"url_enc", raw)
            else:
                self.assertIn(secret.encode(), raw)  # plain fallback: stored only here
            s, _, b = self.call("POST", "/api/calendars", {"name": "Dup", "url": "https://outlook.office365.com/owa/calendar/%s/calendar.ics" % secret}, headers=self.tok())
            self.assertEqual(s, 409)
            self.assertEqual(self.call("PATCH", "/api/calendars/" + fid, {"name": "Renamed", "enabled": False}, headers=self.tok())[0], 200)
            self.assertEqual(self.call("PATCH", "/api/calendars/" + fid, {"url": "https://evil.com/x"}, headers=self.tok())[0], 400)
            self.assertEqual(self.call("DELETE", "/api/calendars/" + fid, None, headers=self.tok())[0], 200)
            self.assertEqual(self.call("DELETE", "/api/calendars/" + fid, None, headers=self.tok())[0], 404)
        finally:
            serve.CAL.fetch = real_fetch

    def test_api_reports_storage_info(self):
        s, _, b = self.call("GET", "/api/calendars")
        self.assertEqual(s, 200)
        st = b["storage"]
        self.assertEqual(set(st), {"encrypted", "method", "file", "gitignored"})
        self.assertEqual(st["file"], "calendars.local.json")
        self.assertEqual(st["method"], "dpapi" if st["encrypted"] else "none")
        self.assertIsInstance(st["gitignored"], bool)
        self.assertNotIn("url", json.dumps(b["feeds"]).replace("urlMasked", ""))

    def test_failing_feed_does_not_break_others(self):
        real = serve.CAL.fetch

        def boom(url):
            raise ics.FeedError("timeout", "The calendar server took longer than 15 seconds.")
        serve.CAL.fetch = boom
        try:
            s, _, b = self.call("POST", "/api/calendars", {"name": "Slow", "url": "https://calendar.google.com/calendar/ical/slow/basic.ics"}, headers=self.tok())
            self.assertEqual(s, 201)
            self.assertEqual(b["feed"]["errorCode"], "timeout")
            s, _, ev = self.call("GET", "/api/calendar-events?from=2026-12-01&to=2026-12-31")
            self.assertEqual([e["title"] for e in ev["events"]], ["Fixture event"])
            self.assertEqual(ev["errors"][0]["code"], "timeout")
            self.call("DELETE", "/api/calendars/" + b["feed"]["id"], None, headers=self.tok())
        finally:
            serve.CAL.fetch = real

    def test_add_rate_limit(self):
        st = serve.CAL
        st.adds.clear()
        codes = [self.call("POST", "/api/calendars", {"name": "x", "url": "https://evil.com/a"}, headers=self.tok())[0] for _ in range(12)]
        self.assertEqual(codes[:10], [400] * 10)
        self.assertEqual(codes[10:], [429, 429])
        st.adds.clear()


if __name__ == "__main__":
    unittest.main()
