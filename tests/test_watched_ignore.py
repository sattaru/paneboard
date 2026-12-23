"""Ignore list for repos found inside a watched folder, plus the folder preview. Temp files only."""
import atexit
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

_TMP_DATA = tempfile.mkdtemp(prefix="paneboard-test-data-")
atexit.register(shutil.rmtree, _TMP_DATA, True)
os.environ.setdefault("PANEBOARD_DATA_DIR", _TMP_DATA)
from paneboard import live, repo_identity  # noqa: E402
from paneboard import server  # noqa: E402


class _Srv(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


def _repo(root, rel, origin=None, age=None):
    d = os.path.join(root, *rel.split("/"))
    git = os.path.join(d, ".git")
    os.makedirs(git)
    head = os.path.join(git, "HEAD")
    with open(head, "w", encoding="utf-8") as fh:
        fh.write("ref: refs/heads/main\n")
    if origin:
        with open(os.path.join(git, "config"), "w", encoding="utf-8") as fh:
            fh.write('[remote "origin"]\n\turl = https://github.com/%s.git\n' % origin)
    if age is not None:
        t = time.time() - age
        os.utime(head, (t, t))
    return d


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pb-ign-")
        self.root = os.path.join(self.tmp, "ws")
        os.makedirs(self.root)
        self.ign = os.path.join(self.tmp, "ignored.json")
        self.watched = os.path.join(self.tmp, "watched.json")
        self._p = [mock.patch.object(server, "WATCHED_IGNORED_FILE", self.ign),
                   mock.patch.object(server, "WATCHED_REPOS_FILE", self.watched),
                   mock.patch.object(server, "REPOS", []),
                   mock.patch.object(server, "_insights_extra_repos", [])]
        for p in self._p:
            p.start()

    def tearDown(self):
        for p in self._p:
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def names(self):
        return sorted(os.path.basename(p) for p in server._team_repo_paths(limit=50))


class IgnoreStoreTests(Base):
    def test_round_trip_and_cap(self):
        self.assertEqual(server._load_ignored(), [])
        server._save_ignored([{"key": "acme/app", "label": "app"}])
        self.assertTrue(server._is_ignored("acme/app"))
        self.assertFalse(server._is_ignored("acme/other"))
        self.assertFalse(os.path.exists(self.ign + ".tmp"))
        server._save_ignored([])
        self.assertFalse(server._is_ignored("acme/app"))
        saved = server._save_ignored([{"key": "o/r%d" % i, "label": "x"} for i in range(600)])
        self.assertEqual(len(saved), 500)

    def test_malformed_file_is_empty(self):
        with open(self.ign, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertEqual(server._load_ignored(), [])


class DiscoveryTests(Base):
    def test_ignored_repo_leaves_team_paths_siblings_stay(self):
        _repo(self.root, "alpha", "acme/alpha")
        _repo(self.root, "beta", "acme/beta")
        server._save_ignored([{"key": "acme/alpha", "label": "alpha"}])
        with mock.patch.object(server, "_load_watched_repos", lambda: [self.root]):
            self.assertEqual(self.names(), ["beta"])

    def test_worktree_with_same_origin_is_dropped_too(self):
        _repo(self.root, "alpha", "acme/alpha")
        _repo(self.root, "alpha-feat", "acme/alpha")
        _repo(self.root, "beta", "acme/beta")
        server._save_ignored([{"key": "acme/alpha", "label": "alpha"}])
        with mock.patch.object(server, "_load_watched_repos", lambda: [self.root]):
            self.assertEqual(self.names(), ["beta"])

    def test_path_keyed_repo_without_origin(self):
        a = _repo(self.root, "alpha")
        _repo(self.root, "beta")
        server._save_ignored([{"key": repo_identity.ignore_key(a), "label": "alpha"}])
        with mock.patch.object(server, "_load_watched_repos", lambda: [self.root]):
            self.assertEqual(self.names(), ["beta"])

    def test_explicit_repo_path_beats_ignore(self):
        a = _repo(self.root, "alpha", "acme/alpha")
        server._save_ignored([{"key": "acme/alpha", "label": "alpha"}])
        with mock.patch.object(server, "_load_watched_repos", lambda: [a]):
            self.assertEqual(self.names(), ["alpha"])

    def test_only_repo_ignored_does_not_turn_folder_into_project(self):
        _repo(self.root, "alpha", "acme/alpha")
        server._save_ignored([{"key": "acme/alpha", "label": "alpha"}])
        with mock.patch.object(server, "_load_watched_repos", lambda: [self.root]):
            self.assertEqual(self.names(), [])

    def test_live_scan_drops_ignored_and_keeps_siblings(self):
        _repo(self.root, "alpha", "acme/alpha")
        _repo(self.root, "beta", "acme/beta")
        feed = live.LiveFeed(self.tmp, lambda: [], lambda s, n=0: str(s), repo_paths=lambda: [self.root],
                             ignored_keys=lambda: {"acme/alpha"})
        with mock.patch.object(feed, "_git_ro", return_value="main"):
            res = feed._collect_repo_activity(time.time())
        got = sorted(r["name"] for r in (res or []))
        self.assertNotIn("alpha", got)
        self.assertIn("beta", got)


class _Http(Base):
    def setUp(self):
        super().setUp()
        self.srv = _Srv(("127.0.0.1", 0), server.Handler)
        self.port = self.srv.server_address[1]
        server.ALLOWED_ORIGINS.add("http://127.0.0.1:%d" % self.port)
        self._log = mock.patch.object(server, "log", lambda m: None)
        self._log.start()
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        _, raw = self.req("GET", "/api/csrf")
        self.token = json.loads(raw)["token"]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self._log.stop()
        server.ALLOWED_ORIGINS.discard("http://127.0.0.1:%d" % self.port)
        for g in server.ROUTE_GATES.values():  # a run in one test must not rate-limit the next test
            g._last = None
        super().tearDown()

    def req(self, method, path, body=None, token=True, raw_body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": "127.0.0.1:%d" % self.port}
        data = raw_body
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        if data is not None:
            h["Content-Type"] = "application/json"
        if token and hasattr(self, "token"):
            h["X-Paneboard-Token"] = self.token
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = r.read()
        c.close()
        return r.status, out


class RouteTests(_Http):
    def j(self, method, path, body=None, **kw):
        s, raw = self.req(method, path, body, **kw)
        try:
            return s, json.loads(raw)
        except ValueError:
            return s, {}

    def test_ignore_restore_round_trip_and_get_shape(self):
        s, d = self.j("POST", "/api/watched-repos/ignore", {"items": [{"key": "acme/alpha", "label": "alpha"}]})
        self.assertEqual(s, 200)
        self.assertEqual([x["key"] for x in d["ignored"]], ["acme/alpha"])
        self.assertIn("items", d)
        s, d = self.j("GET", "/api/watched-repos")
        self.assertEqual(d["ignored"][0]["label"], "alpha")
        s, d = self.j("DELETE", "/api/watched-repos/ignore", {"keys": ["acme/alpha"]})
        self.assertEqual(d["ignored"], [])
        self.j("POST", "/api/watched-repos/ignore", {"items": [{"key": "a/b", "label": ""}]})
        s, d = self.j("DELETE", "/api/watched-repos/ignore", {"all": True})
        self.assertEqual((s, d["ignoredCount"]), (200, 0))

    def test_token_required(self):
        for m, p, b in (("POST", "/api/watched-repos/ignore", {"items": [{"key": "a/b"}]}),
                        ("DELETE", "/api/watched-repos/ignore", {"all": True}),
                        ("POST", "/api/watched-repos/preview", {"path": self.root})):
            s, _ = self.j(m, p, b, token=False)
            self.assertIn(s, (401, 403), p)
        self.assertEqual(server._load_ignored(), [])

    def test_bad_input_400(self):
        for b in ({}, {"items": []}, {"items": "x"}, {"items": [{"label": "x"}]}, {"items": [{"key": "bad key!"}]},
                  {"items": ["a/b"]}):
            self.assertEqual(self.j("POST", "/api/watched-repos/ignore", b)[0], 400, b)
        self.assertEqual(self.j("DELETE", "/api/watched-repos/ignore", {})[0], 400)
        self.assertEqual(self.j("POST", "/api/watched-repos/preview", {"path": os.path.join(self.tmp, "nope")})[0], 400)
        self.assertEqual(self.j("POST", "/api/watched-repos/preview", {})[0], 400)

    def test_bulk_200_ok_201_rejected(self):
        ok = [{"key": "o/r%d" % i, "label": "r"} for i in range(200)]
        s, d = self.j("POST", "/api/watched-repos/ignore", {"items": ok})
        self.assertEqual((s, d["ignoredCount"]), (200, 200))
        s, _ = self.j("POST", "/api/watched-repos/ignore", {"items": ok + [{"key": "o/extra", "label": "r"}]})
        self.assertEqual(s, 400)
        self.assertEqual(len(server._load_ignored()), 200)

    def test_explicit_add_clears_ignore(self):
        a = _repo(self.root, "alpha", "acme/alpha")
        self.j("POST", "/api/watched-repos/ignore", {"items": [{"key": "acme/alpha", "label": "alpha"}]})
        s, d = self.j("POST", "/api/watched-repos", {"target": a})
        self.assertEqual(s, 200)
        self.assertEqual(d["ignored"], [])

    def test_preview_shape_no_paths_truncation_and_idle(self):
        _repo(self.root, "alpha", "acme/alpha", age=10 * 86400 + 60)
        _repo(self.root, "alpha-feat", "acme/alpha", age=5)
        _repo(self.root, "beta", None, age=3)
        server._save_ignored([{"key": "acme/beta", "label": "x"}])
        s, raw = self.req("POST", "/api/watched-repos/preview", {"path": self.root})
        self.assertEqual(s, 200)
        text = raw.decode("utf-8")
        self.assertNotIn(self.tmp, text)
        self.assertNotIn(self.tmp.replace("\\", "\\\\"), text)
        self.assertNotIn("github.com", text)
        d = json.loads(text)
        self.assertEqual(d["folder"], "ws")
        self.assertFalse(d["truncated"])
        by = {r["key"]: r for r in d["repos"]}
        self.assertEqual(by["acme/alpha"]["checkouts"], 2)
        self.assertEqual(len([k for k in by if k.startswith("p:")]), 1)
        self.assertLessEqual(by["acme/alpha"]["lastActivityAge"], 10)  # newest checkout wins
        self.assertFalse(by["acme/alpha"]["ignored"])
        with mock.patch.object(server, "_PREVIEW_CAP", 1):
            _, d2 = self.j("POST", "/api/watched-repos/preview", {"path": self.root})
        self.assertTrue(d2["truncated"])
        self.assertEqual(len(d2["repos"]), 1)

    def test_preview_idle_days_from_old_head(self):
        _repo(self.root, "old", "acme/old", age=40 * 86400 + 100)
        _, d = self.j("POST", "/api/watched-repos/preview", {"path": self.root})
        self.assertEqual(d["repos"][0]["idleDays"], 40)

    def test_preview_reads_age_even_when_the_budget_is_spent(self):
        _repo(self.root, "old", "acme/old", age=40 * 86400 + 100)
        real_group, real_mono, skew = server._group_within_deadline, time.monotonic, [0.0]

        def group_then_expire(*a, **k):
            out = real_group(*a, **k)
            skew[0] = 1e6  # the budget is gone by the time ages are read
            return out

        with mock.patch.object(server, "_group_within_deadline", group_then_expire), \
                mock.patch.object(server.time, "monotonic", lambda: real_mono() + skew[0]):
            _, d = self.j("POST", "/api/watched-repos/preview", {"path": self.root})
        self.assertEqual(d["repos"][0]["idleDays"], 40)  # still known, not "no activity info"

    def test_preview_flags_ignored_and_watched(self):
        a = _repo(self.root, "alpha", "acme/alpha")
        _repo(self.root, "beta", "acme/beta")
        server._save_ignored([{"key": "acme/beta", "label": "beta"}])
        server._save_watched_repos([a])
        _, d = self.j("POST", "/api/watched-repos/preview", {"path": self.root})
        by = {r["name"]: r for r in d["repos"]}
        self.assertTrue(by["beta"]["ignored"])
        self.assertTrue(by["alpha"]["alreadyWatched"])
        self.assertFalse(by["beta"]["alreadyWatched"])


class PreviewShapeOfRealFolderTests(_Http):
    def _tree(self):
        for n in ("fe", "be", "ap", "social", "ai"):
            _repo(self.root, n, "acme/" + n, age=100)
        _repo(self.root, "ap-wt/x0", "acme/ap")
        for i in range(10):
            _repo(self.root, "_wt/ap-w%d" % i, "acme/ap", age=50)
        big = os.path.join(self.root, "downloads")
        for i in range(8):
            for j in range(8):
                os.makedirs(os.path.join(big, "d%d" % i, "e%d" % j, "f", "g"))
        for i in range(200):
            open(os.path.join(self.root, "file%d.txt" % i), "w").close()

    def test_depth_one_repos_all_found_and_fast(self):
        self._tree()
        d = server._preview_folder(self.root)
        self.assertFalse(d["truncated"])
        keys = {r["key"] for r in d["repos"]}
        self.assertEqual(keys, {"acme/fe", "acme/be", "acme/ap", "acme/social", "acme/ai"})
        ap = [r for r in d["repos"] if r["key"] == "acme/ap"][0]
        self.assertEqual(ap["checkouts"], 11 + 1 - 0)

    def test_tiny_budget_returns_partial_truncated(self):
        self._tree()
        with mock.patch.object(server, "_PREVIEW_BUDGET", -1.0):
            d = server._preview_folder(self.root)
        self.assertTrue(d["truncated"])
        self.assertIsInstance(d["repos"], list)
        self.assertLess(len(d["repos"]), 5)

    def test_cap_sets_truncated_only_when_hit(self):
        self._tree()
        with mock.patch.object(server, "_PREVIEW_CAP", 2):
            d = server._preview_folder(self.root)
        self.assertTrue(d["truncated"])
        self.assertLessEqual(len(d["repos"]), 2)


class ScanCrowdingTests(Base):
    def test_sixty_worktrees_do_not_crowd_out_real_repos(self):
        for i in range(60):
            _repo(self.root, "aaa-wt%02d" % i, "acme/main")
        for n in ("real1", "real2", "real3"):
            _repo(self.root, n, "acme/" + n)
        feed = live.LiveFeed(self.tmp, lambda: [], lambda s, n=0: str(s), repo_paths=lambda: [self.root])
        with mock.patch.object(feed, "_git_ro", return_value="main"):
            res = feed._collect_repo_activity(time.time())
        origins = sorted(r.get("origin") for r in res)
        self.assertEqual(origins, ["acme/main", "acme/real1", "acme/real2", "acme/real3"])
        self.assertEqual(sorted(r["ikey"] for r in res), origins)
        self.assertNotIn(self.tmp, json.dumps([{k: v for k, v in r.items() if not k.startswith("_")} for r in res]))
        main = [r for r in res if r.get("origin") == "acme/main"][0]
        self.assertEqual(main["checkoutCount"], 60)
        with mock.patch.object(server, "_load_watched_repos", lambda: [self.root]):
            pv = server._preview_folder(self.root)
        self.assertEqual({r["key"]: r["checkouts"] for r in pv["repos"]}["acme/main"], 60)  # preview and Live agree


class InstantHideTests(Base):
    def test_ignored_repo_leaves_snapshot_before_next_scan(self):
        rows = [{"name": "acme-a", "ikey": "acme/a", "ignorable": True},
                {"name": "acme-b", "ikey": "acme/b", "ignorable": True},
                {"name": "acme-c", "ikey": "acme/c", "ignorable": False}]
        hidden = {"acme/a", "acme/c"}
        feed = live.LiveFeed(self.tmp, lambda: [], lambda s, n=0: str(s), repo_paths=lambda: [self.root],
                             repo_scan_async=True, ignored_keys=lambda: hidden)
        feed._repo_cache = (time.time(), rows)
        names = sorted(r["name"] for r in feed.snapshot(time.time())["repos"])
        self.assertEqual(names, ["acme-b", "acme-c"])   # explicit (not ignorable) acme-c stays even with its key listed


class IkeyTests(Base):
    def test_path_keyed_and_remote_records_carry_ikey(self):
        _repo(self.root, "solo")
        feed = live.LiveFeed(self.tmp, lambda: [], lambda s, n=0: str(s), repo_paths=lambda: [self.root, "acme/remote"])
        fake = {"name": "acme/remote", "branch": "remote", "_path": ""}
        with mock.patch.object(feed, "_git_ro", return_value="main"), \
             mock.patch.object(feed, "_gh_commits", return_value=fake):
            res = feed._collect_repo_activity(time.time())
        by = {r["name"]: r for r in res}
        self.assertEqual(by["acme/remote"]["ikey"], "acme/remote")
        solo = by["solo"]
        self.assertTrue(solo["ikey"].startswith("p:"))
        self.assertNotIn(self.tmp, solo["ikey"])
        # GitHub links cannot be hidden by the ignore list
        self.assertFalse(by["acme/remote"]["ignorable"])
        self.assertTrue(solo["ignorable"])  # found inside the watched folder

    def test_ignorable_only_for_repos_found_by_folder_walk(self):
        _repo(self.root, "inner")
        explicit = _repo(self.tmp, "explicit")
        feed = live.LiveFeed(self.tmp, lambda: [], lambda s, n=0: str(s), repo_paths=lambda: [self.root, explicit])
        with mock.patch.object(feed, "_git_ro", return_value="main"):
            res = feed._collect_repo_activity(time.time())
        by = {r["name"]: r for r in res}
        self.assertTrue(by["inner"]["ignorable"])
        self.assertFalse(by["explicit"]["ignorable"])


class ScanBudgetTests(Base):
    def _feed(self, targets):
        return live.LiveFeed(self.tmp, lambda: [], lambda s, n=0: str(s), repo_paths=lambda: targets)

    def test_expired_walk_never_appends_folder_as_project(self):
        _repo(self.root, "a")
        _repo(self.root, "b")
        feed = self._feed([self.root])
        with mock.patch.object(live, "REPO_SCAN_BUDGET", 0.0), mock.patch.object(live, "REPO_SCAN_MIN_SLICE", 0.0), \
             mock.patch.object(feed, "_git_ro", return_value="main"):
            res = feed._collect_repo_activity(time.time())
        self.assertFalse([r for r in res if r.get("nonGit")])

    def test_each_folder_gets_its_own_slice(self):
        other = os.path.join(self.tmp, "ws2")
        os.makedirs(other)
        _repo(self.root, "a")
        _repo(other, "b")
        feed = self._feed([self.root, other])
        real = os.scandir
        clock = [0.0]

        def slow_scandir(path):
            if os.path.normpath(path) == os.path.normpath(self.root):
                clock[0] += 100.0  # the first folder burns far more than the whole budget
            return real(path)

        with mock.patch.object(live.time, "monotonic", lambda: clock[0]), mock.patch.object(live.os, "scandir", slow_scandir), \
             mock.patch.object(feed, "_git_ro", return_value="main"):
            res = feed._collect_repo_activity(time.time())
        names = {r["name"] for r in res}
        self.assertIn("b", names)
        self.assertFalse([r for r in res if r.get("nonGit")])

    def test_cap_keeps_busy_repo_that_sorts_last(self):
        for i in range(49):
            _repo(self.root, "r%02d" % i, age=86400 * 30)
        busy = _repo(self.root, "zz-active", age=86400 * 30)
        feed = self._feed([self.root])
        feed._busy_cwds = [busy]
        with mock.patch.object(feed, "_git_ro", return_value="main"):
            res = feed._collect_repo_activity(time.time())
        self.assertEqual(len(res), live.MAX_REPO_PROJECTS)
        self.assertIn("zz-active", {r["name"] for r in res})

    def test_cap_keeps_newest_repo_that_sorts_last(self):
        for i in range(49):
            _repo(self.root, "r%02d" % i, age=86400 * 30)
        _repo(self.root, "zz-new", age=5)
        feed = self._feed([self.root])
        with mock.patch.object(feed, "_git_ro", return_value="main"):
            res = feed._collect_repo_activity(time.time())
        self.assertIn("zz-new", {r["name"] for r in res})

    def test_light_non_git_folder_has_no_branch_and_no_fake_dirty(self):
        for i in range(14):
            _repo(self.root, "g%02d" % i, age=60 + i)
        plain = os.path.join(self.tmp, "plain")
        os.makedirs(plain)
        old = time.time() - 86400 * 90
        os.utime(plain, (old, old))
        feed = self._feed([self.root, plain])
        with mock.patch.object(feed, "_git_ro", return_value="main"):
            res = feed._collect_repo_activity(time.time())
        pl = [r for r in res if r["name"] == "plain"][0]
        self.assertTrue(pl.get("light"))
        self.assertTrue(pl.get("nonGit"))
        self.assertEqual(pl["branch"], "")
        self.assertIsNone(pl["dirtyCount"])


class IgnoreRaceAndPreviewLimitTests(_Http):
    """Alex review: atomic ignore-list writes, preview grouping inside the time budget, one preview at a time."""

    def j(self, method, path, body=None, **kw):
        s, raw = self.req(method, path, body, **kw)
        try:
            return s, json.loads(raw)
        except ValueError:
            return s, {}

    def test_two_threads_ignoring_different_keys_both_survive(self):
        real_load = server._load_ignored
        gate = threading.Barrier(2, timeout=5)

        def slow_load():
            cur = real_load()
            try:
                gate.wait()  # without the held lock both threads read the same old list here
            except threading.BrokenBarrierError:
                pass  # with the lock the second thread cannot reach the barrier until the first one saved
            return cur
        results = []
        with mock.patch.object(server, "_load_ignored", slow_load), mock.patch.object(server, "_bust_repo_caches", lambda: None):
            ts = [threading.Thread(target=lambda k=k: results.append(
                self.j("POST", "/api/watched-repos/ignore", {"items": [{"key": k, "label": k}]})[0]))
                for k in ("acme/one", "acme/two")]
            for t in ts:
                t.start()
            for t in ts:
                t.join(15)
        self.assertEqual(sorted(results), [200, 200])
        self.assertEqual(sorted(x["key"] for x in server._load_ignored()), ["acme/one", "acme/two"])

    def test_mutate_ignored_none_leaves_file_alone(self):
        server._save_ignored([{"key": "a/b", "label": ""}])
        before = os.path.getmtime(self.ign)
        self.assertIsNone(server._mutate_ignored(lambda cur: None))
        self.assertEqual(os.path.getmtime(self.ign), before)

    def test_ignore_key_up_to_500_chars(self):
        k = "host.example/" + "a" * 487
        self.assertEqual(len(k), 500)
        s, d = self.j("POST", "/api/watched-repos/ignore", {"items": [{"key": k, "label": "long"}]})
        self.assertEqual(s, 200, d)
        self.assertEqual(self.j("POST", "/api/watched-repos/ignore", {"items": [{"key": k + "a"}]})[0], 400)

    def test_preview_grouping_stops_at_deadline(self):
        for i in range(60):
            _repo(self.root, "r%02d" % i)
        real = repo_identity.group_checkouts
        seen = []

        def slow_group(paths):
            seen.append(len(paths))
            time.sleep(0.25)
            return real(paths)
        with mock.patch.object(server, "_PREVIEW_BUDGET", 0.4), \
                mock.patch.object(server.repo_identity, "group_checkouts", slow_group):
            t0 = time.monotonic()
            res = server._preview_folder(self.root)
            took = time.monotonic() - t0
        self.assertTrue(res["truncated"])
        self.assertLess(sum(seen), 60)  # grouping stopped part way, it did not group all 60 in one go
        self.assertLess(len(res["repos"]), 60)
        self.assertLess(took, 2.0)

    def test_preview_chunked_grouping_matches_one_shot(self):
        for i in range(30):
            _repo(self.root, "x%02d" % i, origin="acme/x%02d" % (i % 3))  # 3 origins split across chunks
        found = sorted(os.path.join(self.root, n) for n in os.listdir(self.root))
        state = {"truncated": False}
        got = server._group_within_deadline(found, time.monotonic() + 30, state)
        want = repo_identity.group_checkouts(found)
        self.assertFalse(state["truncated"])
        self.assertEqual([(g["key"], sorted(g["checkouts"]), g["primary"]) for g in got],
                         [(g["key"], sorted(g["checkouts"]), g["primary"]) for g in want])

    def test_second_preview_while_one_runs_gets_429(self):
        started, release = threading.Event(), threading.Event()

        def slow_preview(folder):
            started.set()
            release.wait(10)
            return {"folder": "ws", "repos": [], "truncated": False}
        out = {}
        with mock.patch.object(server, "_preview_folder", slow_preview):
            t = threading.Thread(target=lambda: out.setdefault("first", self.j("POST", "/api/watched-repos/preview", {"path": self.root})))
            t.start()
            self.assertTrue(started.wait(10))
            s, d = self.j("POST", "/api/watched-repos/preview", {"path": self.root})
            release.set()
            t.join(10)
        self.assertEqual((s, d.get("error")), (429, "busy"))
        self.assertEqual(out["first"][0], 200)
        with mock.patch.object(server, "_preview_folder", lambda f: {"folder": "ws", "repos": [], "truncated": False}):
            self.assertEqual(self.j("POST", "/api/watched-repos/preview", {"path": self.root})[0], 200)  # lock released


if __name__ == "__main__":
    unittest.main()
