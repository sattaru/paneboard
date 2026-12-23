"""Tests for the local Paneboard data file (GET/PUT /api/state). Run: python -m unittest discover -s tests -v. Stdlib only."""
import atexit
import glob
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

PORT = 0  # ephemeral: set to the real bound port in setUpClass
_tmp = tempfile.mkdtemp(prefix="dock-state-test-")
atexit.register(shutil.rmtree, _tmp, True)
os.environ.setdefault("DOCK_PORT", "8792")  # only serve.py import-time default
os.environ.setdefault("DOCK_DATA_FILE", os.path.join(_tmp, "dock-data.local.json"))  # never the real file

if "PANEBOARD_DATA_DIR" not in os.environ:
    _DATA_TMP = tempfile.mkdtemp(prefix="paneboard-test-data-")  # never the checkout or the real data folder
    atexit.register(shutil.rmtree, _DATA_TMP, True)
    os.environ["PANEBOARD_DATA_DIR"] = _DATA_TMP

from paneboard import server as serve  # noqa: E402
from paneboard import statestore  # noqa: E402

SECRET = "ZX-SECRET-TASK-TITLE-91"


def mk(title="a", n=1):
    return {"user": {"name": "T"}, "theme": "dark", "tasks": [{"id": "t%d" % i, "title": title} for i in range(n)],
            "ui": {"filter": "all"}}


class _TestServer(ThreadingHTTPServer):
    # Windows: SO_REUSEADDR lets a second process bind the same port; tests bind port 0 and never share listeners.
    allow_reuse_address = False
    daemon_threads = True


class StateServerTests(unittest.TestCase):
    srv = None
    thread = None
    _old = None

    @classmethod
    def setUpClass(cls):
        try:
            cls._setup()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def _setup(cls):
        global PORT
        cls.dir = tempfile.mkdtemp(prefix="dock-state-srv-")
        cls.path = os.path.join(cls.dir, "dock-data.local.json")
        cls._old = (serve.STATE, set(serve.ALLOWED_ORIGINS), serve.LOG_FILE, serve.LOG_TO_FILE)
        serve.STATE = statestore.StateStore(cls.path, backup_interval=0)
        serve.LOG_FILE = os.path.join(cls.dir, "dock.log")
        serve.LOG_TO_FILE = True
        cls.srv = _TestServer(("127.0.0.1", 0), serve.Handler)
        PORT = cls.srv.server_address[1]
        serve.ALLOWED_ORIGINS.update({"http://127.0.0.1:%d" % PORT, "http://localhost:%d" % PORT})
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.token = cls.call("GET", "/api/csrf")[2]["token"]

    @classmethod
    def tearDownClass(cls):
        if cls.srv is not None:
            if cls.thread is not None:
                cls.srv.shutdown()
            cls.srv.server_close()
            if cls.thread is not None:
                cls.thread.join(5)
        if cls._old is not None:
            serve.STATE, ao, serve.LOG_FILE, serve.LOG_TO_FILE = cls._old
            serve.ALLOWED_ORIGINS.clear()
            serve.ALLOWED_ORIGINS.update(ao)

    def setUp(self):
        for f in glob.glob(self.path + "*"):
            os.remove(f)
        serve.STATE._ign = (0.0, False)

    @classmethod
    def call(cls, method, path, body=None, headers=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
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

    def put(self, base, state, headers=None, host=None):
        h = {"X-Dock-Token": self.token}
        h.update(headers or {})
        return self.call("PUT", "/api/state", {"baseRev": base, "state": state}, headers=h, host=host)

    # ---- reads
    def test_get_before_file(self):
        s, _, b = self.call("GET", "/api/state")
        self.assertEqual(s, 200)
        self.assertEqual((b["rev"], b["state"]), (0, None))
        self.assertEqual(b["storage"]["file"], "dock-data.local.json")
        self.assertEqual(self.call("GET", "/api/state/rev")[2], {"rev": 0})

    def test_first_write_and_rev_increments(self):
        s, _, b = self.put(0, mk("one"))
        self.assertEqual((s, b["rev"]), (200, 1))
        s, _, b = self.put(1, mk("two"))
        self.assertEqual((s, b["rev"]), (200, 2))
        g = self.call("GET", "/api/state")[2]
        self.assertEqual(g["rev"], 2)
        self.assertEqual(g["state"]["tasks"][0]["title"], "two")
        self.assertTrue(g["updatedAt"])
        self.assertEqual(self.call("GET", "/api/state/rev")[2], {"rev": 2})
        with open(self.path, encoding="utf-8") as fh:
            f = json.load(fh)
        self.assertEqual((f["version"], f["rev"]), (1, 2))

    def test_stale_base_rev_409_returns_current(self):
        self.put(0, mk("one"))
        self.put(1, mk("two"))
        s, _, b = self.put(1, mk("stale"))
        self.assertEqual(s, 409)
        self.assertEqual(b["rev"], 2)
        self.assertEqual(b["state"]["tasks"][0]["title"], "two")
        self.assertEqual(self.call("GET", "/api/state/rev")[2], {"rev": 2})  # unchanged
        self.assertEqual(self.put(0, mk("x"))[0], 409)  # first-write claim against an existing file

    # ---- protection
    def test_token_required(self):
        body = {"baseRev": 0, "state": mk()}
        self.assertEqual(self.call("PUT", "/api/state", body)[0], 403)
        self.assertEqual(self.call("PUT", "/api/state", body, headers={"X-Dock-Token": "nope"})[0], 403)
        self.assertFalse(os.path.exists(self.path))

    def test_origin_and_host_enforced(self):
        self.assertEqual(self.put(0, mk(), headers={"Origin": "http://evil.example"})[0], 403)
        self.assertFalse(os.path.exists(self.path))
        self.assertEqual(self.put(0, mk(), headers={"Origin": "http://127.0.0.1:%d" % PORT})[0], 200)
        self.assertEqual(self.put(1, mk(), host="evil.example")[0], 403)
        self.assertEqual(self.call("GET", "/api/state", host="evil.example")[0], 403)
        self.assertEqual(self.call("GET", "/api/state", headers={"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(self.call("GET", "/api/state", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)

    def test_other_methods_still_405(self):
        for m in ("POST", "PATCH", "DELETE"):
            self.assertEqual(self.call(m, "/api/state", {}, headers={"X-Dock-Token": self.token})[0], 405)
        self.assertEqual(self.call("PUT", "/api/other", {}, headers={"X-Dock-Token": self.token})[0], 405)

    def test_data_file_not_served_statically(self):
        self.put(0, mk())
        self.assertEqual(self.call("GET", "/dock-data.local.json")[0], 404)
        self.assertEqual(self.call("GET", "/dock-data.local.json.bak1")[0], 404)

    # ---- limits and schema
    def test_size_limit(self):
        big = mk()
        big["pad"] = "x" * (2 * 1024 * 1024 + 10)
        self.assertEqual(self.put(0, big)[0], 413)
        self.assertFalse(os.path.exists(self.path))

    def test_schema_rejection(self):
        for bad in ([], "str", None, {"tasks": [], "ui": []}, {"tasks": {}, "ui": {}}, {"ui": {}}, {"tasks": []}):
            self.assertEqual(self.put(0, bad)[0], 400, bad)
        for base in ("0", -1, 1.5, None, True):
            self.assertEqual(self.put(base, mk())[0], 400, base)
        self.assertEqual(self.call("PUT", "/api/state", "[1]", headers={"X-Dock-Token": self.token})[0], 400)
        self.assertEqual(self.call("PUT", "/api/state", "{not json", headers={"X-Dock-Token": self.token})[0], 400)
        self.assertFalse(os.path.exists(self.path))

    def test_all_six_theme_values_round_trip(self):
        rev = 0
        for theme in ("auto", "light", "dark", "dusk", "midnight", "sand"):
            st = mk("theme-" + theme)
            st["theme"] = theme
            self.assertTrue(statestore.valid_state(st), theme)
            code, _, body = self.put(rev, st)
            self.assertEqual(code, 200, (theme, body))
            rev = body["rev"]
            got = self.call("GET", "/api/state")[2]
            self.assertEqual(got["state"]["theme"], theme)

    # ---- storage behaviour
    def test_atomic_write_leaves_no_partial_file(self):
        for i in range(4):
            self.assertEqual(self.put(i, mk("v%d" % i, 50))[0], 200)
            self.assertFalse(os.path.exists(self.path + ".tmp"))
            with open(self.path, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["rev"], i + 1)

    def test_failed_replace_keeps_old_file(self):
        self.put(0, mk("keep"))
        real = os.replace

        def boom(*a):
            raise OSError("boom")

        os.replace = boom
        try:
            with self.assertRaises(OSError):
                serve.STATE.put(1, mk("lost"))
        finally:
            os.replace = real
        with open(self.path, encoding="utf-8") as fh:
            f = json.load(fh)
        self.assertEqual((f["rev"], f["state"]["tasks"][0]["title"]), (1, "keep"))

    def test_corrupt_file_reads_as_empty(self):
        with open(self.path, "w") as fh:
            fh.write("{broken")
        self.assertEqual(self.call("GET", "/api/state")[2]["state"], None)

    def test_backup_rotation_keeps_three(self):
        for i in range(6):
            self.put(i, mk("v%d" % i))
        titles = {}
        for n in (1, 2, 3):
            with open("%s.bak%d" % (self.path, n), encoding="utf-8") as fh:
                titles[n] = json.load(fh)["state"]["tasks"][0]["title"]
        self.assertEqual(titles, {1: "v4", 2: "v3", 3: "v2"})
        self.assertFalse(os.path.exists(self.path + ".bak4"))

    def test_backup_rotates_at_most_once_per_interval(self):
        st = statestore.StateStore(self.path, backup_interval=300)
        st.put(0, mk("a"))
        st.put(1, mk("b"))  # creates bak1 (= a)
        st.put(2, mk("c"))  # within 5 minutes: no rotation
        with open(self.path + ".bak1", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["state"]["tasks"][0]["title"], "a")
        self.assertFalse(os.path.exists(self.path + ".bak2"))
        old = time.time() - 400
        os.utime(self.path + ".bak1", (old, old))
        st.put(3, mk("d"))
        with open(self.path + ".bak1", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["state"]["tasks"][0]["title"], "c")
        self.assertTrue(os.path.exists(self.path + ".bak2"))

    def test_state_never_in_logs(self):
        buf = io.StringIO()
        with redirect_stderr(buf):
            self.put(0, mk(SECRET))
            self.put(0, mk(SECRET))  # 409 path
            self.call("GET", "/api/state")
            self.put(1, "bad")
            self.call("GET", "/nope-" + SECRET)
        logs = buf.getvalue()
        if os.path.exists(serve.LOG_FILE):
            with open(serve.LOG_FILE, encoding="utf-8") as fh:
                logs += fh.read()
        self.assertNotIn(SECRET, logs)
        self.assertNotIn("/api/state", logs)
        self.assertNotIn(self.token, logs)
        self.assertIn("PUT 200", logs)


class GitIgnoreTest(unittest.TestCase):
    def test_data_file_is_gitignored(self):
        for name in ("dock-data.local.json", "dock-data.local.json.bak1", "dock-data.local.json.bak3", "dock.log"):
            r = subprocess.run(["git", "check-ignore", "-q", name], cwd=HERE)
            self.assertEqual(r.returncode, 0, name)


if __name__ == "__main__":
    unittest.main()
