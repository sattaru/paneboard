"""Regression tests for holistic review fixes (Batches 1-3 + cd35ba3 regressions). Stdlib only."""
import atexit
import http.client
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

_TMP_DATA = tempfile.mkdtemp(prefix="paneboard-holistic-")
atexit.register(shutil.rmtree, _TMP_DATA, True)
os.environ.setdefault("PANEBOARD_DATA_DIR", _TMP_DATA)

from paneboard import agy_sessions, cli, config, extra_sessions, io_util, live, safety, server, statestore, wrap  # noqa: E402
from tests.test_watched_ignore import _Http  # noqa: E402

CID1 = "11111111-1111-4111-8111-111111111111"
CID2 = "22222222-2222-4222-8222-222222222222"


class IoUtilAndStateStoreTests(unittest.TestCase):
    def test_atomic_write_preserves_exact_lf_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "sub", "data.json")
            payload = b'{"a": 1}\n{"b": 2}\n'
            io_util.atomic_write_bytes(p, payload, mode=0o600, fsync=True)
            with open(p, "rb") as fh:
                self.assertEqual(fh.read(), payload)
            self.assertEqual([n for n in os.listdir(os.path.dirname(p)) if n.endswith(".tmp")], [])

    def test_corrupt_primary_recovers_from_backup_and_preserves_bak1(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "dock-data.local.json")
            st = statestore.StateStore(p, backup_interval=0)
            s1 = {"tasks": [{"id": "t1", "title": "keep"}], "ui": {}}
            rev1, _ = st.put(0, s1)
            s2 = {"tasks": [{"id": "t1", "title": "keep"}, {"id": "t2", "title": "second"}], "ui": {}}
            rev2, _ = st.put(rev1, s2)
            self.assertEqual(rev2, 2)
            # Corrupt the primary file on disk
            with open(p, "wb") as fh:
                fh.write(b"{corrupt json")
            # Reading must recover from .bak1 (rev 1) instead of resetting to rev 0
            got = st.get()
            self.assertEqual(got["rev"], 1)
            self.assertEqual(got["state"]["tasks"][0]["id"], "t1")
            # Saving a new state at rev 1 must NOT rotate the corrupted primary over .bak1
            rev3, _ = st.put(1, {"tasks": [{"id": "t3", "title": "recovered"}], "ui": {}})
            self.assertEqual(rev3, 2)
            with open(p + ".bak1", "rb") as fh:
                bak = json.loads(fh.read().decode("utf-8"))
            self.assertEqual(bak["rev"], 1)


class AgyConfirmationRegressionTests(unittest.TestCase):
    def test_stream_switch_does_not_misattribute_or_collide_steps(self):
        surf = lambda n: ("I1222 00:16:31.000 1 tool_confirmation_manager.go:299] Surfacing tool confirmation: \"Bash\" at step %d\n" % n).encode()
        resp = lambda c, n: ("I1222 00:16:32.000 1 input_loop.go:1310] Responding to tool confirmation: convID=%s, stepIdx=%d, approved=true\n" % (c, n)).encode()
        start = lambda c: ("I1222 00:16:33.000 1 server.go:1609] Starting conversation update stream for %s\n" % c).encode()

        # Bug A: CID1 answered step 50, then stream switched to CID2, then step 60 surfaced -> belongs to CID2
        data_a = start(CID1) + resp(CID1, 50) + start(CID2) + surf(60)
        self.assertEqual(agy_sessions.AgySessions._open_confirmations(data_a), {CID2})

        # Bug B: CID1 and CID2 both open step 10; CID2 answers step 10 -> CID1's step 10 must stay open
        data_b = start(CID1) + surf(10) + start(CID2) + surf(10) + resp(CID2, 10)
        self.assertEqual(agy_sessions.AgySessions._open_confirmations(data_b), {CID1})


class LiveIgnoreAndUncTests(unittest.TestCase):
    def test_explicit_child_under_watched_parent_is_not_ignorable(self):
        with tempfile.TemporaryDirectory() as td:
            td = os.path.realpath(td)
            ws = os.path.join(td, "ws")
            app = os.path.join(ws, "app")
            os.makedirs(os.path.join(app, ".git"))
            with open(os.path.join(app, ".git", "HEAD"), "w", encoding="utf-8") as fh:
                fh.write("ref: refs/heads/main\n")
            feed = live.LiveFeed(td, list, lambda s, n: str(s)[:n], repo_paths=lambda: [ws, app])
            feed._git_ro = lambda repo, args, timeout=3: "main\n" if args[0] == "rev-parse" else ""
            recs = feed._collect_repo_activity(1_700_000_000)
            self.assertEqual(len(recs), 1)
            self.assertFalse(recs[0]["ignorable"])

    def test_live_repo_scan_skips_unc_targets_before_isdir(self):
        with tempfile.TemporaryDirectory() as td:
            unc = r"\\evil.invalid\share\repo"
            seen_isdir = []
            real_isdir = os.path.isdir

            def spy_isdir(p):
                seen_isdir.append(str(p))
                return real_isdir(p)

            feed = live.LiveFeed(td, list, lambda s, n: str(s)[:n], repo_paths=lambda: [unc])
            with mock.patch("os.path.isdir", side_effect=spy_isdir):
                recs = feed._collect_repo_activity(1_700_000_000)
            self.assertEqual(recs, [])
            self.assertFalse(any("evil.invalid" in p for p in seen_isdir))


class ConfigAnchorCliAndBridgeTests(unittest.TestCase):
    def test_config_audit_anchor_path_and_file_anchor(self):
        with tempfile.TemporaryDirectory() as td:
            ap = os.path.join(td, "anchor.json")
            cfg = config.Config({"audit": {"anchorPath": ap}})
            self.assertIsNotNone(cfg.audit_anchor_path)
            anc = safety.anchor_from_config(cfg)
            self.assertIsNotNone(anc)
            anc(3, "deadbeef")
            self.assertEqual(anc.read(), (3, "deadbeef"))
            # UNC anchorPath is rejected
            bad = config.Config({"audit": {"anchorPath": r"\\evil.invalid\share\a.json"}})
            self.assertIsNone(bad.audit_anchor_path)

    def test_auto_repos_flag_accepts_false_off_no(self):
        for val in ("0", "false", "FALSE", "off", "no"):
            with mock.patch.dict(os.environ, {"PANEBOARD_AUTO_REPOS": val}):
                self.assertFalse(server._auto_repos_enabled(), val)
        for val in ("1", "true", ""):
            with mock.patch.dict(os.environ, {"PANEBOARD_AUTO_REPOS": val}):
                self.assertTrue(server._auto_repos_enabled(), val)

    def test_doctor_respects_host_arg(self):
        buf = io.StringIO()
        cli.doctor(out=buf, host="localhost")
        self.assertIn("bind: localhost:", buf.getvalue())

    def test_bridge_file_verify_pid_rejects_dead_pid(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, wrap.BRIDGE_FILENAME)
            with open(p, "w", encoding="utf-8") as fh:
                json.dump({"port": 8765, "token": "abc-123", "pid": 99999999}, fh)
            self.assertIsNotNone(wrap._load_bridge_file(p, verify_pid=False))
            self.assertIsNone(wrap._load_bridge_file(p, verify_pid=True))
            # Current process PID passes
            with open(p, "w", encoding="utf-8") as fh:
                json.dump({"port": 8765, "token": "abc-123", "pid": os.getpid()}, fh)
            self.assertIsNotNone(wrap._load_bridge_file(p, verify_pid=True))


class ExtraSessionsSqliteAndCacheTests(unittest.TestCase):
    def test_codex_sqlite_and_cursor_vscdb_with_spaces_in_path(self):
        with tempfile.TemporaryDirectory() as td:
            base = os.path.join(td, "dir with spaces")
            codex = os.path.join(base, ".codex")
            cursor = os.path.join(base, ".cursor")
            os.makedirs(codex)
            os.makedirs(cursor)
            # Codex state_5.sqlite
            cdb = os.path.join(codex, "state_5.sqlite")
            con = sqlite3.connect(cdb)
            try:
                con.execute(
                    "CREATE TABLE threads (id TEXT, rollout_path TEXT, created_at REAL, updated_at REAL, "
                    "cwd TEXT, title TEXT, git_branch TEXT, first_user_message TEXT, archived INT)"
                )
                now = time.time()
                con.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    ("11111111-1111-4111-8111-111111111111", "", now - 60, now - 10, os.path.join(td, "demo"), "Fix bug", "main", "fix it"),
                )
                con.commit()
            finally:
                con.close()
            # Cursor state.vscdb
            vdb = os.path.join(cursor, "state.vscdb")
            con2 = sqlite3.connect(vdb)
            try:
                con2.execute("CREATE TABLE composerHeaders (composerId TEXT, createdAt REAL, lastUpdatedAt REAL, subagentTypeName TEXT, value TEXT)")
                con2.execute("INSERT INTO composerHeaders VALUES (?, ?, ?, ?, ?)", ("cid-1", 1, 2, "", json.dumps({"name": "Hello"})))
                con2.commit()
            finally:
                con2.close()

            es = extra_sessions.ExtraSessions(codex, cursor, lambda s, n: str(s)[:n], cursor_vscdb=vdb, grok_root=os.path.join(td, "nogrok"))
            rows1 = [r for r in es.list_rows() if r["source"] == "codex"]
            self.assertEqual(len(rows1), 1)
            self.assertEqual(rows1[0]["source"], "codex")
            self.assertEqual(rows1[0]["title"], "Fix bug")
            self.assertEqual(es._cursor_headers().get("cid-1", {}).get("name"), "Hello")
            # Second call hits stat cache cleanly
            rows2 = [r for r in es.list_rows() if r["source"] == "codex"]
            self.assertEqual(len(rows2), 1)


class MissingHttpRoutesTests(_Http):
    def j(self, method, path, body=None, **kw):
        s, raw = self.req(method, path, body, **kw)
        try:
            return s, json.loads(raw)
        except ValueError:
            return s, {}

    def test_delete_watched_repo_and_read_insights_routes(self):
        # POST then DELETE /api/watched-repos
        st, body = self.j("POST", "/api/watched-repos", {"target": "octo/demo"})
        self.assertEqual(st, 200, body)
        self.assertTrue(any(it["target"] == "octo/demo" for it in body["items"]))
        st, body = self.j("DELETE", "/api/watched-repos", {"target": "octo/demo"})
        self.assertEqual(st, 200, body)
        self.assertFalse(any(it["target"] == "octo/demo" for it in body["items"]))

        # GET insights read routes return 200 JSON on same-origin and 403 on cross-site
        for route in ("/api/session-insights", "/api/agy-insights", "/api/usage-summary"):
            st, body = self.j("GET", route)
            self.assertEqual(st, 200, (route, body))
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            c.request("GET", route, headers={"Host": "127.0.0.1:%d" % self.port, "Sec-Fetch-Site": "cross-site"})
            r = c.getresponse()
            r.read()
            c.close()
            self.assertEqual(r.status, 403, route)

        # POST /api/calendars/import rejects invalid body with 400 (and 403 without token) and accepts valid ICS
        st_nt, _ = self.j("POST", "/api/calendars/import", {"name": "x"}, token=False)
        self.assertEqual(st_nt, 403)
        st_bad, _ = self.j("POST", "/api/calendars/import", {"name": "Bad", "icsText": "not-ics"})
        self.assertEqual(st_bad, 400)
        valid_ics = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nSUMMARY:Hi\r\nDTSTART:20261222T100000Z\r\nDTEND:20261222T110000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        st_ok, body_ok = self.j("POST", "/api/calendars/import", {"name": "Uploaded", "icsText": valid_ics})
        self.assertEqual(st_ok, 201, body_ok)
        fid = body_ok["feed"]["id"]
        st_del, _ = self.j("DELETE", "/api/calendars/" + fid)
        self.assertEqual(st_del, 200)

    def test_home_path_masking_on_watched_repos_items_and_sessions(self):
        # 1. GET/POST/DELETE /api/watched-repos and POST /api/watched-repos/preview with home masking + opaque id
        fake_home = os.path.realpath(self.tmp)
        ws = os.path.join(fake_home, "ws")
        app = os.path.join(ws, "alpha")
        os.makedirs(os.path.join(app, ".git"), exist_ok=True)
        with open(os.path.join(app, ".git", "HEAD"), "w", encoding="utf-8") as fh:
            fh.write("ref: refs/heads/main\n")

        def _fake_expand(p):
            if p == "~":
                return fake_home
            if isinstance(p, str) and (p.startswith("~/") or p.startswith("~\\")):
                return fake_home + p[1:]
            return p

        with mock.patch("os.path.expanduser", side_effect=_fake_expand):
            # Add folder under home -> response masks target with ~ and includes 12-hex id
            st, body = self.j("POST", "/api/watched-repos", {"target": ws})
            self.assertEqual(st, 200, body)
            self.assertEqual(len(body["items"]), 1)
            item = body["items"][0]
            self.assertRegex(item["id"], r"^[0-9a-f]{12}$")
            self.assertTrue(item["target"].startswith("~"), item["target"])
            self.assertNotIn(fake_home, item["target"])
            self.assertEqual(item["kind"], "folder")

            # Preview works with masked path AND with opaque id
            st_p1, b_p1 = self.j("POST", "/api/watched-repos/preview", {"path": item["target"]})
            self.assertEqual(st_p1, 200, b_p1)
            self.assertEqual(b_p1["folder"], "ws")
            st_p2, b_p2 = self.j("POST", "/api/watched-repos/preview", {"id": item["id"]})
            self.assertEqual(st_p2, 200, b_p2)
            self.assertEqual(b_p2["folder"], "ws")

            # DELETE by opaque id
            st_d1, b_d1 = self.j("DELETE", "/api/watched-repos", {"id": item["id"]})
            self.assertEqual(st_d1, 200, b_d1)
            self.assertEqual(b_d1["items"], [])

            # Re-add using masked ~ target -> DELETE by masked target
            st_a2, b_a2 = self.j("POST", "/api/watched-repos", {"target": item["target"]})
            self.assertEqual(st_a2, 200, b_a2)
            self.assertEqual(b_a2["items"][0]["id"], item["id"])
            st_d2, b_d2 = self.j("DELETE", "/api/watched-repos", {"target": item["target"]})
            self.assertEqual(st_d2, 200, b_d2)
            self.assertEqual(b_d2["items"], [])

            # Re-add raw path -> DELETE by raw path (backward compatibility)
            st_a3, _ = self.j("POST", "/api/watched-repos", {"target": ws})
            self.assertEqual(st_a3, 200)
            st_d3, b_d3 = self.j("DELETE", "/api/watched-repos", {"target": ws})
            self.assertEqual(st_d3, 200, b_d3)
            self.assertEqual(b_d3["items"], [])

            # 2. GET /api/items worktrees[].path masks home directory prefix
            wt_item = server.inspect("alpha", {"worktree": app, "branch": "refs/heads/main"}, True)
            self.assertTrue(wt_item["path"].startswith("~"), wt_item["path"])
            self.assertNotIn(fake_home, wt_item["path"])

            # 3. GET /api/sessions masks cwd & project while keeping projectDir intact for GET /api/session lookup
            proj_root = os.path.join(self.tmp, "claude-projects")
            pdir = "C--Users-alice-ws-alpha"
            os.makedirs(os.path.join(proj_root, pdir), exist_ok=True)
            with open(os.path.join(proj_root, pdir, CID1 + ".jsonl"), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "type": "user",
                    "timestamp": "2026-12-22T10:00:00Z",
                    "cwd": os.path.join(fake_home, "ws", "alpha"),
                    "message": {"role": "user", "content": "hello world"},
                }) + "\n")
            fake_agy = type("_FakeAgy", (), {
                "list_rows": staticmethod(lambda: [{
                    "id": CID2, "source": "agy-cli",
                    "project": "C:/Users/alice/ws/alpha", "projectDir": "",
                    "cwd": os.path.join(fake_home, "ws", "alpha"),
                    "gitBranch": "main", "firstPrompt": "hi", "title": "",
                    "lastActivity": "2026-12-22T10:01:00+00:00", "startedAt": "",
                    "sizeBytes": 100, "messageCount": 1, "active": False,
                }]),
                "detail": staticmethod(lambda src, cid: (200, {
                    "session": {
                        "id": cid, "source": src,
                        "project": "/Users/alice/ws/alpha",
                        "cwd": os.path.join(fake_home, "ws", "alpha"),
                    },
                    "turns": [], "totalTurns": 0, "truncated": False, "elapsedMs": 1,
                })),
            })()
            fake_extra = type("_FakeExtra", (), {"list_rows": staticmethod(lambda: [])})()
            with mock.patch.object(server, "PROJECTS_ROOT", proj_root), \
                    mock.patch.object(server, "agy_sess", fake_agy), \
                    mock.patch.object(server, "extra_sess", fake_extra):
                st_s, s_body = self.j("GET", "/api/sessions?refresh=1")
                self.assertEqual(st_s, 200, s_body)
                by_id = {x["id"]: x for x in s_body["items"]}
                cl = by_id[CID1]
                self.assertEqual(cl["projectDir"], pdir)
                self.assertTrue(cl["project"].startswith("~/"), cl["project"])
                self.assertNotIn("alice", cl["project"])
                self.assertTrue(cl["cwd"].startswith("~"), cl["cwd"])
                self.assertNotIn(fake_home, cl["cwd"])

                ag = by_id[CID2]
                self.assertTrue(ag["project"].startswith("~/"), ag["project"])
                self.assertNotIn("alice", ag["project"])
                self.assertTrue(ag["cwd"].startswith("~"), ag["cwd"])
                self.assertNotIn(fake_home, ag["cwd"])

                # Lookup via GET /api/session?project=<projectDir>&id=<id> still works and masks cwd/project
                st_d, d_body = self.j("GET", "/api/session?project=%s&id=%s" % (pdir, CID1))
                self.assertEqual(st_d, 200, d_body)
                self.assertEqual(d_body["session"]["projectDir"], pdir)
                self.assertTrue(d_body["session"]["cwd"].startswith("~"))
                self.assertNotIn(fake_home, d_body["session"]["cwd"])
                self.assertNotIn("alice", d_body["session"]["project"])

                # Agy detail via GET /api/session also masks session cwd/project
                st_ad, ad_body = self.j("GET", "/api/session?source=agy-cli&id=%s" % CID2)
                self.assertEqual(st_ad, 200, ad_body)
                self.assertTrue(ad_body["session"]["cwd"].startswith("~"))
                self.assertNotIn("alice", ad_body["session"]["project"])


if __name__ == "__main__":
    unittest.main()
