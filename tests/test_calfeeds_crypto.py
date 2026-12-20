"""Encryption-at-rest tests for calfeeds (Windows DPAPI). Run: python -m unittest discover -s tests"""
import base64
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from paneboard import calfeeds  # noqa: E402
from paneboard import ics  # noqa: E402

URL = "https://calendar.google.com/calendar/ical/test%40example.com/private-0123456789abcdef/basic.ics"
ICS = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
WIN = sys.platform == "win32"


def store(path, crypto=None):
    return calfeeds.Store(path, fetch=lambda u: ICS, crypto=crypto)


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="dock-crypto-")
        self.path = os.path.join(self.d, "calendars.local.json")

    def raw(self):
        with open(self.path, "rb") as fh:
            return fh.read()


@unittest.skipUnless(WIN, "DPAPI is Windows only")
class DpapiTests(Base):
    def test_round_trip(self):
        c = calfeeds.DpapiCrypto()
        self.assertTrue(c.available())
        blob = c.encrypt(URL.encode())
        self.assertNotIn(b"calendar.google.com", blob)
        self.assertEqual(c.decrypt(blob).decode(), URL)

    def test_file_has_no_url_in_clear(self):
        s = store(self.path)
        s.add("G", URL, "#7c9cff")
        raw = self.raw()
        for frag in (b"calendar.google.com", b"private-0123456789abcdef", b"example.com", b"basic.ics", b"ical"):
            self.assertNotIn(frag, raw)
        feed = json.loads(raw)["feeds"][0]
        self.assertEqual(feed["enc"], "dpapi")
        self.assertNotIn("url", feed)
        self.assertEqual(s.storage()["method"], "dpapi")
        self.assertTrue(s.storage()["encrypted"])

    def test_reload_decrypts_and_public_view_is_masked(self):
        store(self.path).add("G", URL, "#7c9cff")
        s2 = store(self.path)
        self.assertEqual(len(s2.feeds), 1)
        pub = s2.list_public()[0]
        self.assertNotIn("private-0123456789abcdef", json.dumps(pub))
        self.assertTrue(pub["urlMasked"].endswith("ic.ics") or pub["urlMasked"].endswith("sic.ics"))
        self.assertEqual(s2._url(s2.feeds[0]), ics.normalize_url(URL))

    def test_wrong_entropy_is_graceful(self):
        store(self.path).add("G", URL, "#7c9cff")
        s2 = store(self.path, crypto=calfeeds.DpapiCrypto(entropy=b"other"))
        pub = s2.list_public()[0]
        self.assertEqual(pub["lastError"], calfeeds.UNREADABLE)
        s2.refresh_one(s2.feeds[0]["id"])  # must not raise
        self.assertEqual(s2.list_public()[0]["lastError"], calfeeds.UNREADABLE)
        self.assertEqual(s2.events("2026-01-01", "2026-12-31")["errors"][0]["error"], calfeeds.UNREADABLE)

    def test_corrupt_blob_is_graceful(self):
        s = store(self.path)
        s.add("G", URL, "#7c9cff")
        d = json.loads(self.raw())
        blob = bytearray(base64.b64decode(d["feeds"][0]["url_enc"]))
        blob[len(blob) // 2] ^= 0xFF
        d["feeds"][0]["url_enc"] = base64.b64encode(bytes(blob)).decode()
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
        s2 = store(self.path)
        self.assertEqual(s2.list_public()[0]["lastError"], calfeeds.UNREADABLE)
        d["feeds"][0]["url_enc"] = "!!not base64!!"
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
        self.assertEqual(store(self.path).list_public()[0]["lastError"], calfeeds.UNREADABLE)

    def test_legacy_plaintext_is_migrated(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump({"feeds": [{"id": "c1", "name": "Old", "color": "#7c9cff", "url": ics.normalize_url(URL), "enabled": True}]}, fh)
        s = store(self.path)
        raw = self.raw()
        self.assertNotIn(b"private-0123456789abcdef", raw)
        self.assertIn(b"url_enc", raw)
        self.assertEqual(s._url(s.feeds[0]), ics.normalize_url(URL))
        self.assertTrue(s.storage()["encrypted"])


class FallbackTests(Base):
    def test_fallback_reports_not_encrypted(self):
        s = store(self.path, crypto=calfeeds.NoCrypto())
        s.add("G", URL, "#7c9cff")
        st = s.storage()
        self.assertFalse(st["encrypted"])
        self.assertEqual(st["method"], "none")
        self.assertEqual(st["file"], "calendars.local.json")
        self.assertIsInstance(st["gitignored"], bool)
        self.assertIn(b"private-0123456789abcdef", self.raw())  # plain, as reported
        self.assertEqual(json.loads(self.raw())["feeds"][0].get("enc"), None)

    def test_dpapi_failure_at_runtime_falls_back(self):
        class Broken:
            method = "dpapi"

            def available(self):
                return True

            def encrypt(self, b):
                raise calfeeds.CryptError("x")

        s = store(self.path, crypto=Broken())
        s.add("G", URL, "#7c9cff")
        self.assertFalse(s.storage()["encrypted"])
        self.assertEqual(s.storage()["method"], "none")

    def test_env_hook_disables_dpapi(self):
        os.environ["DOCK_FORCE_NO_DPAPI"] = "1"
        try:
            self.assertFalse(calfeeds.DpapiCrypto().available())
        finally:
            del os.environ["DOCK_FORCE_NO_DPAPI"]

    def test_plain_feed_with_encrypted_blob_unreadable_without_crypto(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump({"feeds": [{"id": "c1", "name": "X", "color": "#7c9cff", "url_enc": "AAAA", "enc": "dpapi"}]}, fh)
        s = store(self.path, crypto=calfeeds.NoCrypto())
        self.assertEqual(s.list_public()[0]["lastError"], calfeeds.UNREADABLE)


SAMPLE_ICS = (
    "BEGIN:VCALENDAR\r\n"
    "VERSION:2.0\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:evt-1@paneboard\r\n"
    "DTSTART:20261220T170000Z\r\n"
    "DTEND:20261220T180000Z\r\n"
    "SUMMARY:Sprint Review\r\n"
    "LOCATION:Room 4B\r\n"
    "END:VEVENT\r\n"
    "END:VCALENDAR\r\n"
)


class LocalCalendarTests(Base):
    def test_ics_file_upload_persists_parses_and_cleans_up_on_delete(self):
        s = calfeeds.Store(self.path, fetch=lambda u: ICS, crypto=calfeeds.NoCrypto())
        pub = s.add("Work Export", None, "#7c9cff", kind="ics_file", file_path="work.ics", ics_text=SAMPLE_ICS)
        self.assertEqual(pub["kind"], "ics_file")
        self.assertEqual(pub["eventCount"], 1)
        self.assertEqual(pub["urlMasked"], "uploaded .ics file")
        ev = s.events("2026-12-01", "2026-12-31")["events"]
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["title"], "Sprint Review")

        # Managed file exists on disk and survives reload
        managed_path = s.feeds[0]["filePath"]
        self.assertTrue(os.path.isfile(managed_path))
        s2 = calfeeds.Store(self.path, fetch=lambda u: ICS, crypto=calfeeds.NoCrypto())
        self.assertEqual(len(s2.feeds), 1)
        self.assertEqual(s2.feeds[0]["kind"], "ics_file")
        self.assertEqual(len(s2.events("2026-12-01", "2026-12-31")["events"]), 1)

        # Deleting removes managed uploaded .ics copy
        s2.delete(pub["id"])
        self.assertFalse(os.path.exists(managed_path))

    def test_watched_local_ics_path_refreshes_and_does_not_delete_user_file(self):
        user_ics = os.path.join(self.d, "outlook_export.ics")
        with open(user_ics, "w", encoding="utf-8") as fh:
            fh.write(SAMPLE_ICS)
        s = calfeeds.Store(self.path, fetch=lambda u: ICS, crypto=calfeeds.NoCrypto())
        pub = s.add("Watched Outlook", None, "#36c98e", kind="ics_file", file_path=user_ics)
        self.assertEqual(pub["eventCount"], 1)

        # Duplicate watched path rejected
        with self.assertRaises(ics.FeedError) as cm:
            s.add("Dup", None, "#36c98e", kind="ics_file", file_path=user_ics)
        self.assertEqual(cm.exception.code, "duplicate")

        # Deleting watched feed leaves user's file untouched
        s.delete(pub["id"])
        self.assertTrue(os.path.isfile(user_ics))

    def test_local_desktop_sync_reads_mocked_events_and_rejects_duplicate(self):
        sample_ev = [{
            "uid": "desk-1",
            "title": "1:1 with Manager",
            "start": "2026-12-20T18:00:00Z",
            "end": "2026-12-20T18:30:00Z",
            "allDay": False,
            "location": "Teams",
        }]
        s = calfeeds.Store(
            self.path,
            fetch=lambda u: ICS,
            crypto=calfeeds.NoCrypto(),
            desktop_fetch=lambda: list(sample_ev),
        )
        pub = s.add("Outlook Desktop", None, "#a98bff", kind="local_desktop")
        self.assertEqual(pub["kind"], "local_desktop")
        self.assertEqual(pub["eventCount"], 1)
        self.assertEqual(pub["urlMasked"], "local desktop calendar (read-only)")
        evs = s.events("2026-12-01", "2026-12-31")["events"]
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["title"], "1:1 with Manager")
        self.assertEqual(evs[0]["feedId"], pub["id"])

        with self.assertRaises(ics.FeedError) as cm:
            s.add("Second Desktop", None, "#a98bff", kind="local_desktop")
        self.assertEqual(cm.exception.code, "duplicate")


if __name__ == "__main__":
    unittest.main()
