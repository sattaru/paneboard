"""Read-only Jira integration tests. Everything runs against a local mock server with a FAKE token; Atlassian is never called.
Run: python -m unittest discover -s tests"""
import atexit
import base64
import http.client
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "tests"))

PORT = MOCK_PORT = 0  # both are ephemeral: set to the real bound port in setUpClass (fixed ports collide across concurrent runs on Windows)
_tmp = tempfile.mkdtemp(prefix="dock-jira-test-")
atexit.register(shutil.rmtree, _tmp, True)
os.environ.setdefault("DOCK_PORT", "8793")  # only serve.py import-time default; test servers bind ephemeral ports
os.environ.setdefault("DOCK_JIRA_FILE", os.path.join(_tmp, "jira.local.json"))  # never the real file
os.environ.setdefault("DOCK_DATA_FILE", os.path.join(_tmp, "dock-data.local.json"))
os.environ.setdefault("DOCK_CAL_FILE", os.path.join(_tmp, "calendars.local.json"))

from paneboard import calfeeds  # noqa: E402
from paneboard import jira_feed  # noqa: E402
import mock_jira  # noqa: E402
if "PANEBOARD_DATA_DIR" not in os.environ:
    _DATA_TMP = tempfile.mkdtemp(prefix="paneboard-test-data-")  # never the checkout or the real data folder
    atexit.register(shutil.rmtree, _DATA_TMP, True)
    os.environ["PANEBOARD_DATA_DIR"] = _DATA_TMP
from paneboard import server as serve  # noqa: E402
from paneboard.jira_feed import JiraError  # noqa: E402

FAKE = "FAKETOKEN-zq81xk-UNIQUE-7f3a9c"
FRAGS = (FAKE, "FAKETOKEN", "zq81xk", "7f3a9c")
EMAIL = "user@example.com"
SITE = "example.atlassian.net"
BASE = ("127.0.0.1", MOCK_PORT)
WIN = sys.platform == "win32"
BASIC = "Basic " + base64.b64encode(("%s:%s" % (EMAIL, FAKE)).encode()).decode()


def many(n):
    return [mock_jira.make_issue(i) for i in range(1, n + 1)]


class MockCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global MOCK_PORT, BASE
        cls.msrv, cls.mst = mock_jira.start(0, many(5))
        MOCK_PORT = cls.msrv.server_address[1]
        BASE = ("127.0.0.1", MOCK_PORT)

    @classmethod
    def tearDownClass(cls):
        cls.msrv.shutdown()
        cls.msrv.server_close()

    def setUp(self):
        self.mst.mode, self.mst.delay = "ok", 0
        self.mst.issues = many(5)
        self.mst.requests.clear()


def wait_idle(store, secs=5):
    end = time.time() + secs
    while time.time() < end and store.ev is not None:
        time.sleep(0.05)


class Validation(unittest.TestCase):
    def test_site_valid(self):
        for s in ("example.atlassian.net", "a-b1.atlassian.net", "  example.atlassian.net  "):
            self.assertEqual(jira_feed.normalize_site(s), s.strip())

    def test_pasted_url_normalised(self):
        for s in ("https://example.atlassian.net/jira/software/projects/PROJ/boards/1", "https://example.atlassian.net/",
                  "https://example.atlassian.net", "example.atlassian.net/jira/your-work", "https://example.atlassian.net/browse/PROJ-1?x=1#y"):
            self.assertEqual(jira_feed.normalize_site(s), "example.atlassian.net", s)

    def test_site_rejected(self):
        for s in ("127.0.0.1", "https://127.0.0.1/", "localhost", "https://localhost", "https://u:p@example.atlassian.net",
                  "u@example.atlassian.net", "https://example.atlassian.net:8443", "example.atlassian.net:443", "evil.com",
                  "example.atlassian.net.evil.com", "evilatlassian.net", "http://example.atlassian.net", "EXAMPLE.atlassian.net",
                  "https://Example.Atlassian.net", "example.atlassian.net.", "https://example.atlassian.net./x", "", " ", None, 5, [],
                  "-bad.atlassian.net", ".atlassian.net", "a b.atlassian.net", "[::1]", "0x7f000001", "ftp://example.atlassian.net",
                  "example.atlassian.net\r\nX: y", "https://evil.com#@example.atlassian.net", "https://evil.com\\@example.atlassian.net"):
            with self.assertRaises(JiraError, msg=repr(s)) as cm:
                jira_feed.normalize_site(s)
            self.assertEqual(cm.exception.code, "bad_request")

    def test_email_and_token(self):
        self.assertEqual(jira_feed.validate_email(" a@b.co "), "a@b.co")
        for e in ("", "a", "a@b", "a:b@c.com", "a b@c.com", None, "a@b.c"):
            with self.assertRaises(JiraError):
                jira_feed.validate_email(e)
        for t in ("short", "has space in it 12345", "tab\t12345678", None, 5, "x" * 1025, "naïve-token-12345"):
            with self.assertRaises(JiraError):
                jira_feed.validate_token(t)
        self.assertEqual(jira_feed.validate_token(FAKE), FAKE)

    def test_jql(self):
        self.assertEqual(jira_feed.validate_jql(None), jira_feed.DEFAULT_JQL)
        self.assertEqual(jira_feed.validate_jql(""), jira_feed.DEFAULT_JQL)
        self.assertEqual(jira_feed.validate_jql("project = PROJ"), "project = PROJ")
        for j in ("x" * 1001, "a\nb", "a\x00b", "a\x7fb", 5, ["a"], {"a": 1}):
            with self.assertRaises(JiraError):
                jira_feed.validate_jql(j)
        self.assertEqual(len(jira_feed.validate_jql("x" * 1000)), 1000)

    def test_issue_key(self):
        for k in ("PROJ-1", "AB_C1-23", "A1-9"):
            self.assertTrue(jira_feed.valid_key(k), k)
        for k in ("proj-1", "PROJ-", "PROJ-1/../x", "-1", "I-1", "PROJ-1 ", "PROJ-1\n", "PROJ 1", "<b>-1", None, 5, "PROJ-1;x"):
            self.assertFalse(jira_feed.valid_key(k), repr(k))

    def test_parse_issue_whitelist(self):
        self.assertIsNone(jira_feed.parse_issue({"key": "bad key", "fields": {}}, SITE))
        self.assertIsNone(jira_feed.parse_issue("x", SITE))
        it = jira_feed.parse_issue(mock_jira.make_issue(7, duedate="2026-12-31"), SITE)
        self.assertEqual(it["url"], "https://example.atlassian.net/browse/PROJ-7")
        self.assertEqual(it["dueDate"], "2026-12-31")
        self.assertEqual(set(it), {"key", "summary", "status", "statusCategory", "priority", "type", "updated", "dueDate", "url"})
        self.assertIsNone(jira_feed.parse_issue(mock_jira.make_issue(8, duedate="soon"), SITE)["dueDate"])
        self.assertEqual(jira_feed.parse_issue(mock_jira.make_issue(9, status={"name": "X", "statusCategory": {"key": "evil"}}), SITE)["statusCategory"], "")

    def test_mask_email(self):
        self.assertEqual(jira_feed.mask_email("user@example.com"), "use***@example.com")
        self.assertEqual(jira_feed.mask_email("ab@x.com"), "a***@x.com")


class FetchTests(MockCase):
    def test_auth_header_and_query(self):
        items, tr = jira_feed.fetch_issues(SITE, EMAIL, FAKE, jira_feed.DEFAULT_JQL, base=BASE)
        self.assertEqual(len(items), 5)
        self.assertFalse(tr)
        path, auth = self.mst.requests[0]
        self.assertEqual(auth, BASIC)
        self.assertTrue(path.startswith("/rest/api/3/search/jql?"))
        q = parse_qs(urlparse(path).query)
        self.assertEqual(q["jql"], [jira_feed.DEFAULT_JQL])
        self.assertEqual(q["fields"], ["summary,status,priority,issuetype,updated,duedate"])
        self.assertEqual(q["maxResults"], ["100"])
        self.assertNotIn("nextPageToken", q)
        self.assertEqual(len(self.mst.requests), 1)

    def test_pagination(self):
        self.mst.issues = many(250)
        items, tr = jira_feed.fetch_issues(SITE, EMAIL, FAKE, "x", base=BASE)
        self.assertEqual((len(items), tr), (250, False))
        self.assertEqual(len(self.mst.requests), 3)
        self.assertIn("nextPageToken=t100", self.mst.requests[1][0])
        self.assertIn("nextPageToken=t200", self.mst.requests[2][0])

    def test_cap_300_truncated(self):
        self.mst.issues = many(450)
        items, tr = jira_feed.fetch_issues(SITE, EMAIL, FAKE, "x", base=BASE)
        self.assertEqual(len(items), 300)
        self.assertTrue(tr)
        self.assertEqual(len(self.mst.requests), 3)

    def test_exactly_300_not_truncated(self):
        self.mst.issues = many(300)
        items, tr = jira_feed.fetch_issues(SITE, EMAIL, FAKE, "x", base=BASE)
        self.assertEqual((len(items), tr), (300, False))

    def test_only_whitelisted_fields_survive(self):
        items, _ = jira_feed.fetch_issues(SITE, EMAIL, FAKE, "x", base=BASE)
        blob = json.dumps(items)
        self.assertNotIn("CANARY", blob)
        self.assertNotIn("example.com", blob)
        self.assertNotIn("avatar", blob.lower())

    def test_error_mapping_exact_messages(self):
        want = {"401": "Atlassian rejected the email or token. Check both and that the token was created for this account.",
                "403": "This token cannot read those issues (permission).",
                "404": "That Atlassian site was not found. Use the name before .atlassian.net.",
                "429": "Atlassian is rate limiting requests. Paneboard will retry later."}
        for mode, msg in want.items():
            self.mst.mode = mode
            with self.assertRaises(JiraError) as cm:
                jira_feed.fetch_issues(SITE, EMAIL, FAKE, "x", base=BASE)
            self.assertEqual(cm.exception.message, msg, mode)
            self.assertNotIn("CANARY", cm.exception.message)
            self.assertNotIn(FAKE, repr(cm.exception))
        for mode, code in (("badjson", "bad_json"), ("html", "bad_type"), ("redirect", "redirect"), ("400", "bad_jql"), ("500", "server"), ("big", "too_large")):
            self.mst.mode = mode
            with self.assertRaises(JiraError) as cm:
                jira_feed.fetch_issues(SITE, EMAIL, FAKE, "x", base=BASE)
            self.assertEqual(cm.exception.code, code, mode)

    def test_redirect_not_followed(self):
        self.mst.mode = "redirect"
        with self.assertRaises(JiraError):
            jira_feed.fetch_issues(SITE, EMAIL, FAKE, "x", base=BASE)
        self.assertEqual(len(self.mst.requests), 1)

    def test_network_error(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        with self.assertRaises(JiraError) as cm:
            jira_feed.fetch_issues(SITE, EMAIL, FAKE, "x", base=("127.0.0.1", port))
        self.assertEqual(cm.exception.code, "network")
        self.assertNotIn("127.0.0.1", cm.exception.message)

    def test_timeout(self):
        old = jira_feed.TIMEOUT
        jira_feed.TIMEOUT = 0.3
        self.mst.delay = 1.2
        try:
            with self.assertRaises(JiraError) as cm:
                jira_feed.fetch_issues(SITE, EMAIL, FAKE, "x", base=BASE)
        finally:
            jira_feed.TIMEOUT = old
        self.assertEqual(cm.exception.code, "timeout")
        self.assertEqual(jira_feed.TIMEOUT, 15)

    def test_bad_site_never_fetched(self):
        with self.assertRaises(JiraError):
            jira_feed.fetch_issues("127.0.0.1", EMAIL, FAKE, "x", base=BASE)
        self.assertEqual(self.mst.requests, [])

    def test_test_base_must_be_localhost(self):
        old = os.environ.get("DOCK_JIRA_BASE")
        try:
            for v, ok in (("http://127.0.0.1:9", True), ("http://evil.com:9", False), ("https://127.0.0.1:9", False), ("http://127.0.0.1", False)):
                os.environ["DOCK_JIRA_BASE"] = v
                self.assertEqual(jira_feed._test_base() is not None, ok, v)
        finally:
            if old is None:
                os.environ.pop("DOCK_JIRA_BASE", None)
            else:
                os.environ["DOCK_JIRA_BASE"] = old


def new_store(crypto=None, now=time.time, fetch=None):
    d = tempfile.mkdtemp(prefix="dock-jira-store-", dir=_tmp)
    return jira_feed.Store(os.path.join(d, "jira.local.json"), crypto=crypto, now=now, fetch=fetch, base=BASE)


def raw(s):
    with open(s.path, "rb") as fh:
        return fh.read()


class StoreTests(MockCase):
    def test_configure_saves_tests_and_never_echoes_token(self):
        s = new_store()
        res = s.configure("https://example.atlassian.net/jira/x", EMAIL, FAKE, None)
        self.assertTrue(res["ok"])
        pub = s.public()
        blob = json.dumps(pub) + json.dumps(res)
        for f in FRAGS:
            self.assertNotIn(f, blob)
        self.assertEqual(pub["site"], SITE)
        self.assertEqual(pub["email"], "use***@example.com")
        self.assertEqual(pub["issueCount"], 5)
        self.assertEqual(pub["jql"], jira_feed.DEFAULT_JQL)
        self.assertIsNotNone(pub["lastSync"])
        self.assertIsNone(pub["lastError"])
        self.assertEqual(pub["storage"]["file"], "jira.local.json")

    @unittest.skipUnless(WIN, "DPAPI is Windows only")
    def test_dpapi_file_has_no_token_and_round_trips(self):
        s = new_store()
        s.configure(SITE, EMAIL, FAKE, None)
        data = raw(s)
        for f in FRAGS:
            self.assertNotIn(f.encode(), data)
        d = json.loads(data)
        self.assertEqual(d["enc"], "dpapi")
        self.assertNotIn("token", d)
        self.assertTrue(s.storage()["encrypted"])
        self.assertEqual(s.storage()["method"], "dpapi")
        s2 = jira_feed.Store(s.path, base=BASE)
        self.assertEqual(s2._token(s2.cfg), FAKE)
        self.mst.requests.clear()
        self.assertTrue(s2.refresh()["ok"])
        self.assertEqual(self.mst.requests[0][1], BASIC)

    def test_dpapi_unavailable_falls_back_and_says_so(self):
        os.environ["DOCK_FORCE_NO_DPAPI"] = "1"
        try:
            crypto = calfeeds.DpapiCrypto(entropy=jira_feed.ENTROPY)
        finally:
            del os.environ["DOCK_FORCE_NO_DPAPI"]
        self.assertFalse(crypto.available())
        s = new_store(crypto=crypto)
        self.assertTrue(s.configure(SITE, EMAIL, FAKE, None)["ok"])
        st = s.storage()
        self.assertFalse(st["encrypted"])
        self.assertEqual(st["method"], "none")
        self.assertEqual(json.loads(raw(s))["token"], FAKE)  # plain by necessity, and reported as such
        self.assertNotIn(FAKE, json.dumps(s.public()))

    @unittest.skipUnless(WIN, "DPAPI is Windows only")
    def test_unreadable_blob(self):
        s = new_store()
        s.configure(SITE, EMAIL, FAKE, None)
        s.cfg["tokenEnc"] = base64.b64encode(b"garbage").decode()
        r = s.refresh()
        self.assertFalse(r["ok"])
        self.assertIn("different Windows account", r["message"])

    def test_error_states_and_no_leaks(self):
        s = new_store()
        self.mst.mode = "401"
        r = s.configure(SITE, EMAIL, FAKE, None)
        self.assertFalse(r["ok"])
        self.assertEqual(r["message"], jira_feed.MSG["auth"])
        self.assertEqual(s.public()["lastError"], jira_feed.MSG["auth"])
        self.assertTrue(s.public()["configured"])  # saved so the user can fix and retry
        iss = s.issues()
        self.assertEqual(iss["status"], "error")
        text = json.dumps(iss) + json.dumps(s.public())
        self.assertNotIn("CANARY", text)
        for f in FRAGS:
            self.assertNotIn(f, text)

    def test_token_kept_when_omitted(self):
        s = new_store()
        s.configure(SITE, EMAIL, FAKE, None)
        self.mst.requests.clear()
        self.assertTrue(s.configure(SITE, EMAIL, "", "project = PROJ")["ok"])
        self.assertEqual(self.mst.requests[0][1], BASIC)
        self.assertEqual(s.public()["jql"], "project = PROJ")
        with self.assertRaises(JiraError):
            new_store().configure(SITE, EMAIL, "", None)

    def test_delete_removes_file(self):
        s = new_store()
        s.configure(SITE, EMAIL, FAKE, None)
        self.assertTrue(os.path.exists(s.path))
        s.delete()
        self.assertFalse(os.path.exists(s.path))
        self.assertFalse(s.public()["configured"])
        self.assertEqual(s.issues()["status"], "not_configured")
        s.delete()  # idempotent

    def test_no_tmp_left_behind(self):
        s = new_store()
        s.configure(SITE, EMAIL, FAKE, None)
        self.assertEqual(sorted(os.listdir(os.path.dirname(s.path))), ["jira.local.json"])

    def test_issues_whitelist_and_shape(self):
        s = new_store()
        s.configure(SITE, EMAIL, FAKE, None)
        out = s.issues()
        self.assertEqual(out["status"], "ok")
        self.assertEqual((out["total"], out["truncated"], out["site"]), (5, False, SITE))
        self.assertEqual(set(out["items"][0]), {"key", "summary", "status", "statusCategory", "priority", "type", "updated", "dueDate", "url"})
        self.assertNotIn("CANARY", json.dumps(out))

    def test_stale_while_revalidate(self):
        clock = [1000.0]
        s = new_store(now=lambda: clock[0])
        s.configure(SITE, EMAIL, FAKE, None)
        n = len(self.mst.requests)
        s.issues()
        s.issues()
        self.assertEqual(len(self.mst.requests), n)  # fresh cache: no refetch
        clock[0] += jira_feed.TTL + 1
        self.mst.issues = many(7)
        self.mst.delay = 0.3
        out = s.issues()
        self.assertEqual(out["total"], 5)  # stale data returned immediately
        wait_idle(s)
        self.assertEqual(s.issues()["total"], 7)

    def test_stale_data_kept_when_refresh_fails(self):
        clock = [1000.0]
        s = new_store(now=lambda: clock[0])
        s.configure(SITE, EMAIL, FAKE, None)
        clock[0] += jira_feed.TTL + 1
        self.mst.mode = "429"
        s.issues()
        wait_idle(s)
        out = s.issues()
        self.assertEqual((out["status"], out["total"], out["stale"]), ("ok", 5, True))
        self.assertEqual(out["error"], jira_feed.MSG["rate_limited"])

    def test_one_inflight_fetch(self):
        calls, gate = [], threading.Event()

        def slow(site, email, token, jql):
            calls.append(1)
            gate.wait(5)
            return [], False
        s = new_store(fetch=slow)
        s.cfg = {"site": SITE, "email": EMAIL, "token": FAKE, "jql": "x", "createdAt": "t"}
        threads = [threading.Thread(target=s.refresh, kwargs={"wait": 5}) for _ in range(6)]
        for t in threads:
            t.start()
        time.sleep(0.4)
        self.assertEqual(len(calls), 1)
        gate.set()
        for t in threads:
            t.join(5)
        self.assertEqual(len(calls), 1)

    def test_error_retry_backoff(self):
        clock = [1000.0]
        s = new_store(now=lambda: clock[0])
        self.mst.mode = "500"
        s.configure(SITE, EMAIL, FAKE, None)
        n = len(self.mst.requests)
        for _ in range(3):
            self.assertEqual(s.issues()["status"], "error")
        self.assertEqual(len(self.mst.requests), n)
        clock[0] += jira_feed.ERR_RETRY + 1
        s.issues()
        self.assertEqual(len(self.mst.requests), n + 1)

    def test_configure_rate_limited(self):
        s = new_store()
        res = []
        for _ in range(12):
            try:
                s.configure("evil.com", EMAIL, FAKE, None)
            except JiraError as e:
                res.append(e.code)
        self.assertEqual(res[:10], ["bad_request"] * 10)
        self.assertEqual(res[10:], ["rate_limited"] * 2)

    def test_bad_input_not_saved(self):
        s = new_store()
        for args in (("evil.com", EMAIL, FAKE, None), (SITE, "nope", FAKE, None), (SITE, EMAIL, "sh ort", None), (SITE, EMAIL, FAKE, "a\nb")):
            with self.assertRaises(JiraError):
                s.configure(*args)
        self.assertFalse(os.path.exists(s.path))
        self.assertEqual(self.mst.requests, [])


class ServerTests(MockCase):
    GOOD = {"site": SITE, "email": EMAIL, "token": FAKE}

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._old = (serve.JIRA, set(serve.ALLOWED_ORIGINS), serve.LOG_FILE, serve.LOG_TO_FILE)
        global PORT
        cls.srv = mock_jira.MockServer(("127.0.0.1", 0), serve.Handler)
        PORT = cls.srv.server_address[1]
        serve.ALLOWED_ORIGINS.update({"http://127.0.0.1:%d" % PORT, "http://localhost:%d" % PORT})
        cls.logf = os.path.join(_tmp, "dock-test.log")
        serve.LOG_FILE, serve.LOG_TO_FILE = cls.logf, True
        cls.jpath = os.path.join(_tmp, "srv-jira.local.json")
        serve.JIRA = jira_feed.Store(cls.jpath, base=BASE)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.token = cls.call("GET", "/api/csrf")[2]["token"]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        serve.JIRA, ao, serve.LOG_FILE, serve.LOG_TO_FILE = cls._old
        serve.ALLOWED_ORIGINS.clear()
        serve.ALLOWED_ORIGINS.update(ao)
        super().tearDownClass()

    @classmethod
    def call(cls, method, path, body=None, headers=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=15)
        h = dict(headers or {})
        data = None
        if body is not None:
            data = body if isinstance(body, (bytes, str)) else json.dumps(body)
            h.setdefault("Content-Type", "application/json")
        if host:
            h["Host"] = host
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        try:
            return r.status, dict(r.getheaders()), json.loads(data.decode("utf-8"))
        except ValueError:
            return r.status, dict(r.getheaders()), data

    def tok(self, **extra):
        h = {"X-Dock-Token": self.token}
        h.update(extra)
        return h

    def setUp(self):
        super().setUp()
        serve.JIRA.delete()
        serve.JIRA.writes.clear()

    def test_get_unconfigured(self):
        s, _, b = self.call("GET", "/api/jira")
        self.assertEqual(s, 200)
        self.assertFalse(b["configured"])
        self.assertEqual(b["storage"]["file"], "jira.local.json")
        s, _, b = self.call("GET", "/api/jira-issues")
        self.assertEqual((s, b["status"], b["items"]), (200, "not_configured", []))

    def test_gitignore_rule(self):
        import subprocess
        r = subprocess.run(["git", "check-ignore", "-q", "jira.local.json"], cwd=HERE)
        self.assertEqual(r.returncode, 0)

    def test_save_test_read_refresh_delete(self):
        s, _, b = self.call("POST", "/api/jira", self.GOOD, headers=self.tok())
        self.assertEqual(s, 200)
        self.assertTrue(b["ok"])
        self.assertTrue(b["jira"]["configured"])
        self.assertEqual(b["jira"]["issueCount"], 5)
        self.assertEqual(b["jira"]["email"], "use***@example.com")
        s, _, b = self.call("GET", "/api/jira-issues")
        self.assertEqual((b["status"], b["total"]), ("ok", 5))
        self.mst.issues = many(8)
        s, _, b = self.call("POST", "/api/jira/refresh", None, headers=self.tok())
        self.assertEqual((s, b["ok"], b["jira"]["issueCount"]), (200, True, 8))
        self.assertEqual(self.call("GET", "/api/jira-issues")[2]["total"], 8)
        s, _, b = self.call("DELETE", "/api/jira", None, headers=self.tok())
        self.assertEqual(s, 200)
        self.assertFalse(os.path.exists(self.jpath))
        self.assertFalse(self.call("GET", "/api/jira")[2]["configured"])

    def test_token_never_in_any_response_log_or_encrypted_file(self):
        seen = []
        for m, p, body in (("POST", "/api/jira", self.GOOD), ("GET", "/api/jira", None), ("GET", "/api/jira-issues", None),
                           ("POST", "/api/jira/refresh", None)):
            s, h, b = self.call(m, p, body, headers=self.tok())
            seen.append(json.dumps(b) + json.dumps(h))
        self.mst.mode = "401"
        seen.append(json.dumps(self.call("POST", "/api/jira", self.GOOD, headers=self.tok())[2]))
        seen.append(json.dumps(self.call("GET", "/api/jira-issues")[2]))
        seen.append(json.dumps(self.call("POST", "/api/jira", dict(self.GOOD, token="  "), headers=self.tok())[2]))
        seen.append(json.dumps(self.call("POST", "/api/jira", dict(self.GOOD, site="evil.com"), headers=self.tok())[2]))
        if serve.JIRA.storage()["encrypted"]:
            with open(self.jpath, "rb") as fh:
                seen.append(fh.read().decode("latin-1"))
        if os.path.exists(self.logf):
            with open(self.logf, encoding="utf-8", errors="replace") as fh:
                seen.append(fh.read())
        self.assertGreaterEqual(len(seen), 8)
        for t in seen:
            for frag in FRAGS:
                self.assertNotIn(frag, t)

    def test_error_response_has_mapped_message_only(self):
        self.mst.mode = "403"
        s, _, b = self.call("POST", "/api/jira", self.GOOD, headers=self.tok())
        self.assertEqual(s, 200)
        self.assertFalse(b["ok"])
        self.assertEqual(b["message"], "This token cannot read those issues (permission).")
        self.assertEqual(b["jira"]["lastError"], b["message"])
        self.assertNotIn("CANARY", json.dumps(b))

    def test_bad_input_400_no_echo(self):
        s, _, b = self.call("POST", "/api/jira", dict(self.GOOD, site="https://evil.example.com/SECRETPATH"), headers=self.tok())
        self.assertEqual(s, 400)
        self.assertNotIn("SECRETPATH", json.dumps(b))
        self.assertEqual(self.mst.requests, [])
        self.assertEqual(self.call("POST", "/api/jira", dict(self.GOOD, jql="a" * 1001), headers=self.tok())[0], 400)

    def test_write_without_token_403(self):
        for m, p, b in (("POST", "/api/jira", self.GOOD), ("DELETE", "/api/jira", None), ("POST", "/api/jira/refresh", None)):
            self.assertEqual(self.call(m, p, b)[0], 403, (m, p))
            self.assertEqual(self.call(m, p, b, headers={"X-Dock-Token": "wrong"})[0], 403, (m, p))
        self.assertEqual(self.mst.requests, [])

    def test_bad_origin_and_host(self):
        for o in ("http://evil.example", "null", "http://127.0.0.1:1"):
            self.assertEqual(self.call("POST", "/api/jira/refresh", None, headers=self.tok(Origin=o))[0], 403, o)
        for o in ("http://127.0.0.1:%d" % PORT, "http://localhost:%d" % PORT):
            self.assertEqual(self.call("POST", "/api/jira/refresh", None, headers=self.tok(Origin=o))[0], 200, o)
        self.assertEqual(self.call("POST", "/api/jira/refresh", None, headers=self.tok(), host="evil.example")[0], 403)
        self.assertEqual(self.call("GET", "/api/jira", host="evil.example")[0], 403)
        self.assertEqual(self.call("GET", "/api/jira-issues", host="evil.example")[0], 403)

    def test_get_cross_site_refused(self):
        for p in ("/api/jira", "/api/jira-issues"):
            self.assertEqual(self.call("GET", p, headers={"Origin": "http://evil.example"})[0], 403)
            self.assertEqual(self.call("GET", p, headers={"Sec-Fetch-Site": "cross-site"})[0], 403)

    def test_body_size_limit(self):
        self.assertEqual(self.call("POST", "/api/jira", "x" * 20000, headers=self.tok())[0], 413)
        self.assertEqual(self.call("POST", "/api/jira", dict(self.GOOD, jql="é" * 900), headers=self.tok())[0], 200)

    def test_bad_body(self):
        self.assertEqual(self.call("POST", "/api/jira", "[1]", headers=self.tok())[0], 400)
        self.assertEqual(self.call("POST", "/api/jira", "{nope", headers=self.tok())[0], 400)
        self.assertEqual(self.call("POST", "/api/jira", "{}", headers=self.tok(**{"Content-Type": "text/plain"}))[0], 415)

    def test_methods_405(self):
        for m, p in (("PUT", "/api/jira"), ("PATCH", "/api/jira"), ("DELETE", "/api/jira/refresh"), ("POST", "/api/jira-issues"),
                     ("PUT", "/api/jira-issues"), ("DELETE", "/api/jira-issues"), ("POST", "/api/jira/other"), ("PATCH", "/api/jira/refresh")):
            self.assertEqual(self.call(m, p, None, headers=self.tok())[0], 405, (m, p))

    def test_rate_limit(self):
        codes = [self.call("POST", "/api/jira", dict(self.GOOD, site="evil.com"), headers=self.tok())[0] for _ in range(12)]
        self.assertEqual(codes[:10], [400] * 10)
        self.assertEqual(codes[10:], [429, 429])

    def test_file_not_served(self):
        for p in ("/jira.local.json", "/JIRA.LOCAL.JSON", "/jira%2Elocal%2Ejson", "/jira_feed.py"):
            self.assertEqual(self.call("GET", p)[0], 404, p)


if __name__ == "__main__":
    unittest.main()
