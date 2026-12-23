"""Shared local-path check (paneboard.pathcheck) and the HTTP routes that use it. Temp files only.

A UNC path must be refused BEFORE any exists / isdir / isfile / git call: on Windows those calls open an SMB
connection and send the user's NTLM credentials to the named host.
"""
import atexit
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

_TMP_DATA = tempfile.mkdtemp(prefix="paneboard-test-data-")
atexit.register(shutil.rmtree, _TMP_DATA, True)
os.environ.setdefault("PANEBOARD_DATA_DIR", _TMP_DATA)
from paneboard import brain_rag, calfeeds, pathcheck, repo_insights  # noqa: E402
from paneboard import server  # noqa: E402
from tests.test_watched_ignore import _Http  # noqa: E402

BS = "\\"
UNC_PATHS = (
    BS * 2 + "attacker.example" + BS + "share",
    "//attacker.example/share",
    "/" + BS + "attacker.example/share",
    BS * 2 + "?" + BS + "UNC" + BS + "attacker.example" + BS + "share",
    BS * 2 + "?" + BS + "C:" + BS + "Users",
    BS * 2 + "." + BS + "pipe" + BS + "x",
    "  //attacker.example/share  ",
    '"//attacker.example/share"',
)


def _is_unc(p):
    s = os.fspath(p) if isinstance(p, (str, bytes, os.PathLike)) else ""
    if isinstance(s, bytes):
        s = s.decode("utf-8", "replace")
    s = s.strip().strip('"')
    return s[:2] in ("//", BS * 2, "/" + BS, BS + "/")


class _FsSpy:
    """Wrap os.path.exists/isdir/isfile/realpath and subprocess.run; record any call that names a UNC path."""

    def __init__(self):
        self.unc_calls = []
        self._patches = []

    def _wrap(self, name, orig):
        def fn(p, *a, **kw):
            if _is_unc(p):
                self.unc_calls.append((name, p))
            return orig(p, *a, **kw)
        return fn

    def __enter__(self):
        for name in ("exists", "isdir", "isfile", "realpath"):
            orig = getattr(os.path, name)
            p = mock.patch("os.path." + name, self._wrap(name, orig))
            p.start()
            self._patches.append(p)
        import subprocess
        orig_run = subprocess.run

        def run(args, *a, **kw):
            if isinstance(args, (list, tuple)) and any(_is_unc(x) for x in args if isinstance(x, str)):
                self.unc_calls.append(("subprocess.run", args))
            return orig_run(args, *a, **kw)
        p = mock.patch("subprocess.run", run)
        p.start()
        self._patches.append(p)
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        return False


def _repo_dir(root, name):
    d = os.path.join(root, name)
    os.makedirs(os.path.join(d, ".git"))
    return d


class CheckLocalPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pb-pathcheck-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_unc_and_device_paths_refused(self):
        for p in UNC_PATHS:
            with self.assertRaises(pathcheck.UnsafePath, msg=repr(p)) as cm:
                pathcheck.check_local_path(p)
            self.assertEqual(cm.exception.code, "network_path", repr(p))
            self.assertFalse(pathcheck.is_safe_local_path(p))

    def test_control_chars_refused(self):
        for p in (self.tmp + "\x00", self.tmp + "\n", "a\x07b", self.tmp + "\x7f"):
            with self.assertRaises(pathcheck.UnsafePath) as cm:
                pathcheck.check_local_path(p)
            self.assertEqual(cm.exception.code, "bad_path")

    def test_bad_types_and_empty_refused(self):
        for p in (None, 5, b"/tmp", "", "   ", '""', "x" * (pathcheck.MAX_LEN + 1)):
            self.assertFalse(pathcheck.is_safe_local_path(p), repr(p))

    def test_roots_and_sensitive_folders_refused(self):
        home = os.path.join(self.tmp, "home")
        bad = ["/", "C:" + BS, "c:/",
               os.path.join(home, ".ssh"), os.path.join(home, ".ssh", "id_ed25519"),
               os.path.join(home, ".gnupg"), os.path.join(home, ".aws", "credentials")]
        if os.name == "nt":
            bad += ["C:" + BS + "Windows", "c:/windows/System32"]
        else:  # "/etc" on Windows is C:\\etc, not a system folder
            bad = [b for b in bad if not b.lower().startswith("c:")] + ["/etc", "/etc/passwd"]
        for p in bad:
            with self.assertRaises(pathcheck.UnsafePath, msg=repr(p)) as cm:
                pathcheck.check_local_path(p, home=home)
            self.assertEqual(cm.exception.code, "sensitive_path", repr(p))

    def test_look_alikes_and_normal_folders_allowed(self):
        home = os.path.join(self.tmp, "home")
        ok = [self.tmp, os.path.join(home, "code", "app"), os.path.join(home, ".sshkeys-notes"),
              os.path.join(home, "etc"), os.path.join(self.tmp, "Windows-notes"), "relative/folder", "~/projects"]
        if os.name != "nt":
            ok += ["/etcetera/x", "/srv/etc"]
        for p in ok:
            self.assertTrue(pathcheck.is_safe_local_path(p, home=home), repr(p))
        self.assertEqual(pathcheck.check_local_path(" %s " % self.tmp), os.path.abspath(self.tmp))
        self.assertEqual(pathcheck.check_local_path('"%s"' % self.tmp), os.path.abspath(self.tmp))

    def _home_with_secret_dir(self):
        home = os.path.join(self.tmp, "home")
        sec = os.path.join(home, ".ssh")  # a temp folder named like a sensitive root; the real ~/.ssh is never used
        os.makedirs(sec)
        return home, sec

    @unittest.skipUnless(os.name == "nt", "NTFS stream names are Windows only")
    def test_ntfs_stream_forms_refused(self):
        home, sec = self._home_with_secret_dir()
        for p in (sec + "::$INDEX_ALLOCATION", sec + ":$I30:$INDEX_ALLOCATION",
                  os.path.join(home, "code") + "::$DATA", "C:" + BS + "x" + BS + "y:z"):
            with self.assertRaises(pathcheck.UnsafePath, msg=repr(p)) as cm:
                pathcheck.check_local_path(p, home=home)
            self.assertEqual(cm.exception.code, "sensitive_path", repr(p))

    @unittest.skipUnless(os.name == "nt", "8.3 short names are Windows only")
    def test_short_name_into_sensitive_folder_refused(self):
        import ctypes
        home, sec = self._home_with_secret_dir()
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.windll.kernel32.GetShortPathNameW(sec, buf, 1024)
        short = buf.value if n else ""
        if not short or os.path.basename(short).lower() == ".ssh":
            self.skipTest("8.3 short names are disabled on this volume")
        for p in (short, os.path.join(short, "id_ed25519")):
            with self.assertRaises(pathcheck.UnsafePath, msg=repr(p)) as cm:
                pathcheck.check_local_path(p, home=home)
            self.assertEqual(cm.exception.code, "sensitive_path", repr(p))

    def test_link_into_sensitive_folder_refused(self):
        home, sec = self._home_with_secret_dir()
        link = os.path.join(self.tmp, "innocent")
        if os.name == "nt":
            import subprocess
            r = subprocess.run(["cmd", "/c", "mklink", "/J", link, sec], capture_output=True)
            if r.returncode != 0:
                self.skipTest("could not create a junction")
        else:
            os.symlink(sec, link)
        try:
            self.assertTrue(pathcheck.is_safe_local_path(os.path.join(self.tmp, "other"), home=home))
            for p in (link, os.path.join(link, "id_ed25519")):
                with self.assertRaises(pathcheck.UnsafePath, msg=repr(p)) as cm:
                    pathcheck.check_local_path(p, home=home)
                self.assertEqual(cm.exception.code, "sensitive_path", repr(p))
        finally:
            if os.name == "nt":
                os.rmdir(link)  # removes the junction only, never the target
            else:
                os.unlink(link)

    def test_posix_aliases_of_etc_refused(self):
        if os.name == "nt":
            self.skipTest("POSIX paths")
        for p in ("/private/etc", "/private/etc/passwd", "/proc/self/root/etc", "/proc/1/root"):
            with self.assertRaises(pathcheck.UnsafePath, msg=repr(p)) as cm:
                pathcheck.check_local_path(p)
            self.assertEqual(cm.exception.code, "sensitive_path", repr(p))

    def test_sensitive_roots_compare_case_insensitively_where_the_fs_does(self):
        home = os.path.join(self.tmp, "home")
        with mock.patch.object(pathcheck, "_FOLD_CASE", True):
            self.assertFalse(pathcheck.is_safe_local_path(os.path.join(home, ".SSH", "x"), home=home))
            self.assertIn("/private/etc", pathcheck._sensitive_roots(home))
        self.assertFalse(pathcheck.is_safe_local_path(os.path.join(home, ".ssh"), home=home))

    def test_check_never_touches_the_file_system(self):
        with _FsSpy() as spy, mock.patch("os.path.exists", side_effect=AssertionError("fs")), \
                mock.patch("os.path.isdir", side_effect=AssertionError("fs")):
            for p in UNC_PATHS + (self.tmp, "/etc", "~/x"):
                pathcheck.is_safe_local_path(p)
        self.assertEqual(spy.unc_calls, [])


class ModuleGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pb-pathcheck-mod-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_brain_configure_refuses_unc_without_fs_calls(self):
        store = brain_rag.BrainVaultStore(os.path.join(self.tmp, "brain.json"))
        for p in UNC_PATHS:
            with _FsSpy() as spy, self.assertRaises(brain_rag.BrainVaultError) as cm:
                store.configure(p, "", "obsidian")
            self.assertEqual(cm.exception.code, "bad_path", repr(p))
            self.assertEqual(spy.unc_calls, [], repr(p))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "brain.json")))

    def test_brain_hand_edited_unc_config_is_not_configured(self):
        cfg = os.path.join(self.tmp, "brain.json")
        with open(cfg, "w", encoding="utf-8") as fh:
            json.dump({"path": UNC_PATHS[0], "label": "x", "kind": "obsidian"}, fh)
        store = brain_rag.BrainVaultStore(cfg)
        with _FsSpy() as spy:
            st = store.status()
            store.search("anything")
        self.assertFalse(st.get("configured"))
        self.assertEqual(spy.unc_calls, [])

    def test_calendar_local_file_refuses_unc_without_fs_calls(self):
        cal = calfeeds.Store(os.path.join(self.tmp, "cal.json"), crypto=calfeeds.NoCrypto())
        for p in (UNC_PATHS[0] + BS + "cal.ics", "//attacker.example/share/cal.ics"):
            with _FsSpy() as spy, self.assertRaises(calfeeds.ics.FeedError):
                cal.add("x", None, "#ffffff", kind="ics_file", file_path=p)
            self.assertEqual(spy.unc_calls, [], repr(p))

    def test_repo_insights_refuses_unc_without_fs_or_git_calls(self):
        for p in UNC_PATHS:
            with _FsSpy() as spy, self.assertRaises(repo_insights.RepoInsightsError) as cm:
                repo_insights.resolve_target(p)
            self.assertEqual(cm.exception.code, "bad_request", repr(p))
            self.assertEqual(spy.unc_calls, [], repr(p))

    def test_repo_insights_slug_still_works(self):
        local, slug = repo_insights.resolve_target("https://github.com/octo/demo", known_repos=[])
        self.assertEqual((local, slug), ([], "octo/demo"))


class RouteTests(_Http):
    def j(self, method, path, body=None):
        s, raw = self.req(method, path, body)
        try:
            return s, json.loads(raw)
        except ValueError:
            return s, {}

    def test_watched_repos_add_and_preview_refuse_unc(self):
        for p in UNC_PATHS:
            with _FsSpy() as spy:
                s1, _ = self.j("POST", "/api/watched-repos", {"target": p})
                s2, _ = self.j("POST", "/api/watched-repos/preview", {"path": p})
            self.assertEqual((s1, s2), (400, 400), repr(p))
            self.assertEqual(spy.unc_calls, [], repr(p))
        self.assertEqual(server._load_watched_repos(), [])

    def test_watched_repos_refuse_root_and_sensitive_folders(self):
        for p in ("/", "/etc", os.path.join(os.path.expanduser("~"), ".ssh")):
            s, _ = self.j("POST", "/api/watched-repos", {"target": p})
            self.assertEqual(s, 400, p)

    def test_watched_repos_still_accept_a_local_folder_and_github(self):
        s, b = self.j("POST", "/api/watched-repos", {"target": self.root})
        self.assertEqual(s, 200, b)
        s, b = self.j("POST", "/api/watched-repos", {"target": "octo/demo"})
        self.assertEqual(s, 200, b)

    def test_stored_unc_watched_target_is_never_touched(self):
        with open(self.watched, "w", encoding="utf-8") as fh:
            json.dump([UNC_PATHS[0], UNC_PATHS[1]], fh)
        with _FsSpy() as spy:
            s, b = self.j("GET", "/api/watched-repos")
            server._team_repo_paths(limit=5)
        self.assertEqual(s, 200)
        self.assertTrue(all(it["kind"] == "missing" for it in b["items"]))
        self.assertEqual(spy.unc_calls, [])

    def test_repo_analyze_refuses_unc_and_does_not_add_extra_repo(self):
        for p in UNC_PATHS[:3]:
            with _FsSpy() as spy, mock.patch.object(server.ROUTE_GATES["repo_analyze"], "min_interval", 0):
                s, b = self.j("POST", "/api/insights/repo-analyze", {"target": p, "days": 7})
            self.assertEqual(s, 400, (p, b))
            self.assertEqual(spy.unc_calls, [], repr(p))
        self.assertEqual(server._insights_extra_repos, [])

    def test_repo_analyze_extra_repos_capped_at_twenty(self):
        self.assertEqual(server.INSIGHTS_EXTRA_REPOS_CAP, 20)
        dirs = [_repo_dir(self.tmp, "r%02d" % i) for i in range(25)]
        with mock.patch.object(server.repo_insights, "analyze", lambda *a, **k: {"ok": True}), \
                mock.patch.object(server, "_live_invalidate", lambda: None), \
                mock.patch.object(server.ROUTE_GATES["repo_analyze"], "min_interval", 0):
            for d in dirs:
                s, b = self.j("POST", "/api/insights/repo-analyze", {"target": d, "days": 7})
                self.assertEqual(s, 200, b)
        extra = server._insights_extra_repos
        self.assertEqual(len(extra), 20)
        self.assertEqual(extra[-1], os.path.normpath(dirs[-1]))
        self.assertNotIn(os.path.normpath(dirs[0]), extra)

    def test_api_gets_refuse_cross_site_uniformly(self):
        import http.client
        for path in ("/api/items", "/api/sessions", "/api/watched-repos", "/api/brain", "/api/live", "/api/csrf"):
            for hdr in ({"Origin": "http://evil.example"}, {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}):
                c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
                c.request("GET", path, headers=dict(hdr, Host="127.0.0.1:%d" % self.port))
                r = c.getresponse()
                body = json.loads(r.read() or b"{}")
                c.close()
                self.assertEqual((r.status, body.get("error")), (403, "forbidden"), (path, hdr))
        s, _ = self.req("GET", "/api/watched-repos")  # same-origin / no-header callers still work
        self.assertEqual(s, 200)

    def test_brain_route_refuses_unc(self):
        with _FsSpy() as spy:
            s, b = self.j("POST", "/api/brain", {"path": UNC_PATHS[1], "label": "x", "kind": "obsidian"})
        self.assertEqual(s, 400, b)
        self.assertEqual(b.get("error"), "bad_path")
        self.assertEqual(spy.unc_calls, [])

    def test_calendar_import_route_refuses_unc(self):
        with _FsSpy() as spy:
            s, b = self.j("POST", "/api/calendars", {"name": "x", "kind": "ics_file", "color": "#ffffff",
                                                     "filePath": "//attacker.example/share/cal.ics"})
        self.assertEqual(s, 400, b)
        self.assertEqual(spy.unc_calls, [])


if __name__ == "__main__":
    unittest.main()
