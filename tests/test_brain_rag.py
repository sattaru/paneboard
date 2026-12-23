"""Unit and HTTP endpoint tests for paneboard.brain_rag. Stdlib only."""
import types
import posixpath
import ntpath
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
from urllib.parse import urlencode

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

_boot_tmp = tempfile.mkdtemp(prefix="pb-brain-boot-")
os.environ.setdefault("PANEBOARD_DATA_DIR", _boot_tmp)
os.environ.setdefault("PANEBOARD_BRAIN_FILE", os.path.join(_boot_tmp, "paneboard-brain.local.json"))

from paneboard import brain_rag  # noqa: E402
from paneboard import server as serve  # noqa: E402


class _TestServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


def _write(path, text, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


class BrainVaultStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pb-brain-test-")
        self.cfg_path = os.path.join(self.tmp, "paneboard-brain.local.json")
        self.store = brain_rag.BrainVaultStore(self.cfg_path)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_unconfigured_status_and_search(self):
        st = self.store.status()
        self.assertFalse(st["configured"])
        self.assertEqual(st["path"], "")
        self.assertFalse(st["exists"])
        self.assertFalse(st["isObsidian"])
        self.assertEqual(st["noteCount"], 0)
        self.assertEqual(st["folderCount"], 0)
        self.assertEqual(st["totalBytes"], 0)
        self.assertEqual(st["recentNotes"], [])
        self.assertEqual(st["topTags"], [])
        self.assertIsNone(st["error"])

        res = self.store.search("architecture")
        self.assertEqual(res, {"configured": False, "query": "architecture", "hits": []})

    def test_obsidian_detection_stats_tags_and_skipped_dirs(self):
        vault = os.path.join(self.tmp, "sample-obsidian")
        os.makedirs(os.path.join(vault, ".obsidian"))
        os.makedirs(os.path.join(vault, ".git"))
        os.makedirs(os.path.join(vault, "node_modules", "pkg"))
        os.makedirs(os.path.join(vault, ".trash"))
        os.makedirs(os.path.join(vault, ".venv"))
        os.makedirs(os.path.join(vault, "__pycache__"))

        # Ignored files inside skipped dirs must never be counted or indexed.
        _write(os.path.join(vault, ".obsidian", "workspace.md"), "# Secret workspace #ignoredtag")
        _write(os.path.join(vault, ".git", "HEAD.md"), "# Git internal #ignoredtag")
        _write(os.path.join(vault, "node_modules", "pkg", "README.md"), "# Vendor #ignoredtag")
        _write(os.path.join(vault, ".trash", "old.md"), "# Deleted #ignoredtag")
        _write(os.path.join(vault, ".venv", "note.txt"), "venv #ignoredtag")
        _write(os.path.join(vault, "__pycache__", "note.txt"), "cache #ignoredtag")

        now = time.time()
        for i in range(10):
            sub = "projects" if i % 2 == 0 else "guides/deep"
            ext = ".md" if i < 8 else (".markdown" if i == 8 else ".txt")
            body = (
                "---\n"
                "title: Note Number %d\n"
                "tags:\n"
                "  - rag\n"
                "  - topic-%d\n"
                "---\n"
                "# Heading %d\n\n"
                "Body content with #architecture and #notes/daily.\n"
                "```python\n"
                "#not_a_tag_in_fence\n"
                "```\n"
                "Inline `#not_a_tag_inline` and color #ff00aa.\n"
            ) % (i, i % 3, i)
            _write(os.path.join(vault, sub, "note-%02d%s" % (i, ext)), body, mtime=now - (10 - i) * 60)

        # Non-note file should not be counted as a note.
        _write(os.path.join(vault, "projects", "diagram.svg"), "<svg/>")

        st = self.store.configure(vault, label="Team Knowledge", kind="obsidian")
        self.assertTrue(st["configured"])
        self.assertTrue(st["exists"])
        self.assertTrue(st["isObsidian"])
        self.assertEqual(st["label"], "Team Knowledge")
        self.assertEqual(st["kind"], "obsidian")
        self.assertEqual(st["noteCount"], 10)
        self.assertEqual(st["folderCount"], 3)  # projects, guides, guides/deep
        self.assertGreater(st["totalBytes"], 0)
        self.assertIsNone(st["error"])

        # Recent notes capped at 8, sorted by mtime desc.
        self.assertEqual(len(st["recentNotes"]), 8)
        self.assertEqual(st["recentNotes"][0]["title"], "Note Number 9")
        self.assertEqual(st["recentNotes"][0]["relPath"], "guides/deep/note-09.txt")
        self.assertTrue(st["recentNotes"][0]["mtime"].endswith("Z"))

        # Top tags include frontmatter + inline tags, exclude code-fence/inline-code/hex/skipped dirs.
        tags_map = {t["tag"]: t["count"] for t in st["topTags"]}
        self.assertEqual(tags_map.get("rag"), 10)
        self.assertEqual(tags_map.get("architecture"), 10)
        self.assertEqual(tags_map.get("notes/daily"), 10)
        self.assertNotIn("ignoredtag", tags_map)
        self.assertNotIn("not_a_tag_in_fence", tags_map)
        self.assertNotIn("not_a_tag_inline", tags_map)
        self.assertNotIn("ff00aa", tags_map)
        self.assertLessEqual(len(st["topTags"]), 10)

        # Config file persisted atomically with expected minimal keys only.
        self.assertTrue(os.path.isfile(self.cfg_path))
        with open(self.cfg_path, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(set(saved.keys()), {"path", "label", "kind"})
        self.assertEqual(saved["label"], "Team Knowledge")
        self.assertEqual(saved["kind"], "obsidian")
        if os.name == "posix":
            mode = os.stat(self.cfg_path).st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_plain_markdown_folder_not_obsidian(self):
        vault = os.path.join(self.tmp, "plain-notes")
        _write(os.path.join(vault, "readme.md"), "# Plain Folder\nJust markdown notes.")
        st = self.store.configure(vault, label="", kind="markdown")
        self.assertTrue(st["configured"])
        self.assertFalse(st["isObsidian"])
        self.assertEqual(st["kind"], "markdown")
        self.assertEqual(st["label"], "plain-notes")
        self.assertEqual(st["noteCount"], 1)

    def test_search_matching_and_scoring(self):
        vault = os.path.join(self.tmp, "search-vault")
        _write(
            os.path.join(vault, "vector-index.md"),
            "---\ntags: [retrieval, embeddings]\n---\n"
            "# Vector Index Design\n\n"
            "## Hybrid Retrieval\n"
            "Combine BM25 with [[Semantic Chunking|chunking strategy]] for fast local search.\n",
        )
        _write(
            os.path.join(vault, "journal.markdown"),
            "# Daily Log\n\nMentions retrieval once in passing. #journal\n",
        )
        _write(
            os.path.join(vault, "runbook.txt"),
            "Deployment checklist for local search service. See [[Vector Index]] for details.\n",
        )
        self.store.configure(vault, kind="markdown")

        # Multi-term search ranks note matching all terms + heading + phrase highest.
        res = self.store.search("hybrid retrieval")
        self.assertTrue(res["configured"])
        self.assertEqual(res["query"], "hybrid retrieval")
        self.assertGreaterEqual(len(res["hits"]), 2)
        self.assertEqual(res["hits"][0]["relPath"], "vector-index.md")
        self.assertGreater(res["hits"][0]["score"], res["hits"][1]["score"])
        self.assertIn("retrieval", res["hits"][0]["tags"])

        # Tag search (#embeddings)
        tag_res = self.store.search("#embeddings")
        self.assertEqual(len(tag_res["hits"]), 1)
        self.assertEqual(tag_res["hits"][0]["relPath"], "vector-index.md")

        # Wikilink target and alias search
        wl_res = self.store.search("[[Semantic Chunking]]")
        self.assertEqual(len(wl_res["hits"]), 1)
        self.assertEqual(wl_res["hits"][0]["relPath"], "vector-index.md")

        # Plain .txt search
        txt_res = self.store.search("deployment checklist")
        self.assertEqual(len(txt_res["hits"]), 1)
        self.assertEqual(txt_res["hits"][0]["relPath"], "runbook.txt")

        # Empty query returns empty hits.
        empty_res = self.store.search("   ")
        self.assertEqual(empty_res, {"configured": True, "query": "", "hits": []})

    def test_search_limit_capped_at_twelve(self):
        vault = os.path.join(self.tmp, "many-notes")
        for i in range(18):
            _write(os.path.join(vault, "doc-%02d.md" % i), "# Doc %d\nShared keyword alphaquery." % i)
        self.store.configure(vault, kind="markdown")
        res = self.store.search("alphaquery", limit=50)
        self.assertEqual(len(res["hits"]), 12)
        res_small = self.store.search("alphaquery", limit=3)
        self.assertEqual(len(res_small["hits"]), 3)

    def test_secret_redaction_in_titles_and_snippets(self):
        vault = os.path.join(self.tmp, "secret-vault")
        fake_ant = "sk-ant-TESTDUMMY0000111122223333"
        fake_ghp = "ghp_TESTDUMMY00001111222233334444"
        fake_pw = "super_secret_pw_98765"
        _write(
            os.path.join(vault, "creds.md"),
            "# Deploy notes " + fake_ant + "\n\n"
            "Setup guide for gateway integration: token=" + fake_ghp + " and password=" + fake_pw + " done.\n",
        )
        st = self.store.configure(vault, kind="markdown")
        self.assertEqual(len(st["recentNotes"]), 1)
        title = st["recentNotes"][0]["title"]
        self.assertNotIn(fake_ant, title)
        self.assertIn("[redacted]", title)

        res = self.store.search("gateway integration")
        self.assertEqual(len(res["hits"]), 1)
        hit = res["hits"][0]
        self.assertNotIn(fake_ant, hit["title"])
        self.assertNotIn(fake_ghp, hit["snippet"])
        self.assertNotIn(fake_pw, hit["snippet"])
        self.assertIn("[redacted]", hit["snippet"])

        # Searching directly for a secret value does not leak or match it.
        leak = self.store.search(fake_ghp)
        self.assertEqual(leak["hits"], [])

    def test_symlink_traversal_protection(self):
        vault = os.path.join(self.tmp, "safe-vault")
        outside = os.path.join(self.tmp, "outside-dir")
        _write(os.path.join(vault, "inside.md"), "# Inside Note\nSafe local text.")
        outside_file = os.path.join(outside, "private.md")
        _write(outside_file, "# Outside Secret\nTopsecret outsideword should never appear.")

        # Direct containment check works on all platforms.
        resolved_vault = os.path.realpath(vault)
        self.assertTrue(brain_rag._is_within_root(os.path.join(vault, "inside.md"), resolved_vault))
        self.assertFalse(brain_rag._is_within_root(outside_file, resolved_vault))

        # Real symlink skipping when the OS permits it (typical on macOS, optional on Windows).
        file_link = os.path.join(vault, "escape-file.md")
        dir_link = os.path.join(vault, "escape-dir")
        try:
            os.symlink(outside_file, file_link)
            os.symlink(outside, dir_link, target_is_directory=True)
        except (OSError, NotImplementedError):
            pass
        else:
            st = self.store.configure(vault, kind="markdown")
            self.assertEqual(st["noteCount"], 1)
            self.assertEqual([n["relPath"] for n in st["recentNotes"]], ["inside.md"])
            res = self.store.search("outsideword")
            self.assertEqual(res["hits"], [])

        # Escaped realpath, including Windows 8.3 names and macOS /tmp -> /private/tmp.
        # This runs on every OS, whether or not creating a symlink is allowed.
        self._assert_escaped_realpath_is_excluded()

    def _assert_escaped_realpath_is_excluded(self):
        vault = os.path.join(self.tmp, "mock-vault")
        outside = os.path.join(self.tmp, "mock-outside")
        _write(os.path.join(vault, "inside.md"), "# Inside Note\nSafe local text.")
        outside_file = os.path.join(outside, "private.md")
        _write(outside_file, "# Outside Secret\nTopsecret outsideword should never appear.")
        fake_escaped = os.path.join(vault, "escaped.md")
        _write(fake_escaped, "# Escaped\noutsideword")
        orig_realpath = os.path.realpath

        def fake_realpath(p):
            try:
                same = os.path.samefile(p, fake_escaped)
            except OSError:
                same = os.path.normcase(os.path.basename(str(p))) == os.path.normcase("escaped.md")
            if same:
                return orig_realpath(outside_file)
            return orig_realpath(p)

        with mock.patch("paneboard.brain_rag.os.path.realpath", side_effect=fake_realpath):
            st = self.store.configure(vault, kind="markdown")
            self.assertEqual(st["noteCount"], 1)
            self.assertEqual([n["relPath"] for n in st["recentNotes"]], ["inside.md"])
            res = self.store.search("outsideword")
            self.assertEqual(res["hits"], [])

    def test_within_root_macos_and_windows_canonical_paths(self):
        # Already-resolved paths. Each block swaps in that platform's path rules, so
        # both are checked on every OS. Both must reject a sibling prefix.
        def rules(mod):
            return mock.patch.object(brain_rag, "os", types.SimpleNamespace(path=mod, sep=mod.sep))

        def resolver(table):
            def fake_realpath(p):
                if p not in table:
                    raise AssertionError("unexpected path %r" % (p,))
                return table[p]
            return fake_realpath

        with rules(posixpath):
            self.assertTrue(brain_rag._resolved_is_inside("/private/tmp/vault", "/private/tmp/vault/inside.md"))
            self.assertFalse(brain_rag._resolved_is_inside("/private/tmp/vault", "/private/tmp/outside/secret.md"))
            self.assertFalse(brain_rag._resolved_is_inside("/private/tmp/vault", "/private/tmp/vault-evil/note.md"))

        with rules(ntpath):
            self.assertTrue(brain_rag._resolved_is_inside(
                r"C:\Users\sample.user\vault",
                r"C:\Users\sample.user\vault\inside.md",
            ))
            self.assertFalse(brain_rag._resolved_is_inside(
                r"C:\Users\sample.user\vault",
                r"C:\Users\sample.user\vault-evil\note.md",
            ))
            self.assertFalse(brain_rag._resolved_is_inside(
                r"C:\Users\sample.user\vault",
                r"D:\secret\note.md",
            ))

        mac = resolver({
            "/tmp/vault": "/private/tmp/vault",
            "/tmp/vault/inside.md": "/private/tmp/vault/inside.md",
            "/tmp/outside/secret.md": "/private/tmp/outside/secret.md",
        })
        with rules(posixpath), mock.patch.object(posixpath, "realpath", side_effect=mac):
            self.assertTrue(brain_rag._is_within_root("/tmp/vault/inside.md", "/tmp/vault"))
            self.assertFalse(brain_rag._is_within_root("/tmp/outside/secret.md", "/tmp/vault"))

        win = resolver({
            r"C:\Users\SAMPLE~1\vault": r"C:\Users\sample.user\vault",
            r"C:\Users\SAMPLE~1\vault\inside.md": r"C:\Users\sample.user\vault\inside.md",
            r"C:\Users\SAMPLE~1\vault\escaped.md": r"D:\secret\note.md",
        })
        with rules(ntpath), mock.patch.object(ntpath, "realpath", side_effect=win):
            self.assertTrue(brain_rag._is_within_root(
                r"C:\Users\SAMPLE~1\vault\inside.md",
                r"C:\Users\SAMPLE~1\vault",
            ))
            self.assertFalse(brain_rag._is_within_root(
                r"C:\Users\SAMPLE~1\vault\escaped.md",
                r"C:\Users\SAMPLE~1\vault",
            ))

    def test_validation_errors_and_missing_vault(self):
        # Empty / non-string / NUL / overly long path -> 400
        for bad in ("", "   ", None, 123, "bad\x00path", "bad\npath", "a" * 501):
            with self.assertRaises(brain_rag.BrainVaultError) as ctx:
                self.store.configure(bad)
            self.assertEqual(ctx.exception.status, 400)

        # Missing directory -> 404
        missing = os.path.join(self.tmp, "does-not-exist")
        with self.assertRaises(brain_rag.BrainVaultError) as ctx:
            self.store.configure(missing)
        self.assertEqual(ctx.exception.status, 404)

        # Regular file instead of directory -> 400
        a_file = os.path.join(self.tmp, "single.md")
        _write(a_file, "# Just a file")
        with self.assertRaises(brain_rag.BrainVaultError) as ctx:
            self.store.configure(a_file)
        self.assertEqual(ctx.exception.status, 400)

        # Invalid kind and label -> 400
        vault = os.path.join(self.tmp, "valid-vault")
        os.makedirs(vault)
        with self.assertRaises(brain_rag.BrainVaultError) as ctx:
            self.store.configure(vault, kind="invalid-kind")
        self.assertEqual(ctx.exception.status, 400)
        with self.assertRaises(brain_rag.BrainVaultError) as ctx:
            self.store.configure(vault, label="x" * 121)
        self.assertEqual(ctx.exception.status, 400)

        # Vault deleted after configuration -> status reports exists=False and error, search returns empty hits.
        self.store.configure(vault, label="Temp Vault")
        shutil.rmtree(vault)
        st = self.store.status()
        self.assertTrue(st["configured"])
        self.assertFalse(st["exists"])
        self.assertIsNotNone(st["error"])
        self.assertEqual(self.store.search("anything")["hits"], [])

    def test_delete_resets_configuration(self):
        vault = os.path.join(self.tmp, "del-vault")
        _write(os.path.join(vault, "a.md"), "# A")
        self.store.configure(vault)
        self.assertTrue(os.path.isfile(self.cfg_path))

        st = self.store.delete()
        self.assertFalse(st["configured"])
        self.assertEqual(st["noteCount"], 0)
        self.assertFalse(os.path.exists(self.cfg_path))

        # Idempotent when already deleted.
        st2 = self.store.delete()
        self.assertFalse(st2["configured"])

    def test_bounded_scan_limit(self):
        vault = os.path.join(self.tmp, "bounded-vault")
        for i in range(12):
            _write(os.path.join(vault, "n%02d.md" % i), "# Note %d" % i)
        with mock.patch.object(brain_rag, "MAX_SCAN_FILES", 5):
            st = self.store.configure(vault)
            self.assertEqual(st["noteCount"], 5)

    def test_mask_home_path_and_status_masks_home_but_keeps_raw_storage(self):
        m = brain_rag.mask_home_path
        self.assertEqual(m(r"C:\Users\alice\Obsidian", home=r"C:\Users\alice"), r"~\Obsidian")
        self.assertEqual(m("C:/Users/alice/Obsidian", home=r"C:\Users\alice"), "~/Obsidian")
        self.assertEqual(m(r"C:\Users\alice", home=r"C:\Users\alice"), "~")
        self.assertEqual(m(r"C:\Users\alice-other\vault", home=r"C:\Users\alice"), r"~\vault")
        self.assertEqual(m("/Users/bob/notes", home="/Users/alice"), "~/notes")
        self.assertEqual(m("/home/bob/notes", home="/home/alice"), "~/notes")
        self.assertEqual(m("/root/notes", home="/home/alice"), "~/notes")
        self.assertEqual(m("/tmp/customhome/vault", home="/tmp/customhome"), "~/vault")
        self.assertEqual(m("C:/Repo/demo", home=r"C:\Users\alice"), "C:/Repo/demo")
        self.assertEqual(m("https://github.com/octo/demo", home=r"C:\Users\alice"), "https://github.com/octo/demo")
        self.assertEqual(m("octo/demo", home=r"C:\Users\alice"), "octo/demo")
        self.assertNotIn("attacker", m(r"\\attacker.example\share\vault", home=r"C:\Users\alice"))

        # Vault under mocked home dir: returned status masks home with ~ while config file & configured_path keep raw path.
        fake_home = os.path.realpath(self.tmp)
        vault = os.path.join(fake_home, "my-vault")
        _write(os.path.join(vault, "note.md"), "# Hello")
        with mock.patch("os.path.expanduser", side_effect=lambda p: fake_home if p == "~" else (fake_home + p[1:] if p.startswith(("~/", "~\\")) else p)):
            st = self.store.configure(vault, label="My Vault", kind="markdown")
            self.assertTrue(st["path"].startswith("~"), st["path"])
            self.assertNotIn(fake_home, st["path"])
            st2 = self.store.status()
            self.assertEqual(st2["path"], st["path"])
            # Raw path stays in config JSON and configured_path()
            self.assertEqual(os.path.normcase(self.store.configured_path()), os.path.normcase(os.path.realpath(vault)))
            with open(self.cfg_path, encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertEqual(os.path.normcase(saved["path"]), os.path.normcase(os.path.realpath(vault)))
            # Re-saving using the masked ~ path works seamlessly
            st3 = self.store.configure(st["path"], label="Renamed", kind="markdown")
            self.assertEqual(st3["label"], "Renamed")
            self.assertEqual(st3["path"], st["path"])
            # Deleted vault still masks path in missing-vault status
            shutil.rmtree(vault)
            st4 = self.store.status()
            self.assertFalse(st4["exists"])
            self.assertTrue(st4["path"].startswith("~"))
            self.assertNotIn(fake_home, st4["path"])


class BrainHttpEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pb-brain-http-")
        cls.cfg_path = os.path.join(cls.tmp, "paneboard-brain.local.json")
        cls.vault = os.path.join(cls.tmp, "http-vault")
        os.makedirs(os.path.join(cls.vault, ".obsidian"))
        _write(
            os.path.join(cls.vault, "architecture.md"),
            "---\ntitle: RAG Pipeline\ntags: [rag, local]\n---\n"
            "# RAG Pipeline\nUses [[Knowledge Graph]] with key=sk-ant-HTTPDUMMY1234567890.\n",
        )
        cls._old = (
            serve.BRAIN,
            serve.VAULT,
            serve.MEMORY_DIR,
            list(serve.REPOS),
            serve.TOOLBOX_PATHS.vault_plugins,
            set(serve.ALLOWED_ORIGINS),
            serve.log,
        )
        serve.BRAIN = brain_rag.BrainVaultStore(cls.cfg_path)
        serve.VAULT = None
        serve.MEMORY_DIR = None
        serve.REPOS = []
        serve.TOOLBOX_PATHS.vault_plugins = None
        serve.invalidate_items_cache()
        serve.log = lambda msg: None
        cls.srv = _TestServer(("127.0.0.1", 0), serve.Handler)
        cls.port = cls.srv.server_address[1]
        serve.ALLOWED_ORIGINS.update({"http://127.0.0.1:%d" % cls.port, "http://localhost:%d" % cls.port})
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "srv", None) is not None:
            cls.srv.shutdown()
            cls.srv.server_close()
            cls.thread.join(5)
        (
            serve.BRAIN,
            serve.VAULT,
            serve.MEMORY_DIR,
            old_repos,
            serve.TOOLBOX_PATHS.vault_plugins,
            serve.ALLOWED_ORIGINS,
            serve.log,
        ) = cls._old
        serve.REPOS = old_repos
        serve.invalidate_items_cache()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _req(self, method, path, body=None, token=None, extra_headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {
            "Host": "127.0.0.1:%d" % self.port,
            "Origin": "http://127.0.0.1:%d" % self.port,
            "Sec-Fetch-Site": "same-origin",
        }
        if token is not None:
            headers["X-Paneboard-Token"] = token
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        conn.close()
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except ValueError:
            parsed = raw
        return resp.status, parsed

    def _csrf(self):
        code, data = self._req("GET", "/api/csrf")
        self.assertEqual(code, 200)
        return data["token"]

    def test_full_brain_api_lifecycle_and_security(self):
        tok = self._csrf()

        # 1. Cross-site GET refused.
        code, _ = self._req("GET", "/api/brain", extra_headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(code, 403)
        code, _ = self._req("GET", "/api/brain/search?q=rag", extra_headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(code, 403)

        # 2. Unconfigured GET /api/brain -> 200
        code, data = self._req("GET", "/api/brain")
        self.assertEqual(code, 200)
        self.assertFalse(data["configured"])

        # 3. POST without CSRF token -> 403
        code, _ = self._req("POST", "/api/brain", body={"path": self.vault})
        self.assertEqual(code, 403)

        # 4. POST with missing path -> 404; bad path -> 400
        code, err = self._req("POST", "/api/brain", body={"path": os.path.join(self.tmp, "nope")}, token=tok)
        self.assertEqual(code, 404)
        self.assertEqual(err["error"], "not_found")
        code, err = self._req("POST", "/api/brain", body={"path": ""}, token=tok)
        self.assertEqual(code, 400)
        self.assertEqual(err["error"], "bad_path")

        # 5. POST valid vault -> 200 {ok: True, ...status}
        code, res = self._req(
            "POST",
            "/api/brain",
            body={"path": self.vault, "label": "Local Vault", "kind": "obsidian"},
            token=tok,
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertTrue(res["configured"])
        self.assertTrue(res["isObsidian"])
        self.assertEqual(res["noteCount"], 1)

        # 6. GET /api/brain reflects persisted vault
        code, st = self._req("GET", "/api/brain")
        self.assertEqual(code, 200)
        self.assertTrue(st["configured"])
        self.assertEqual(st["label"], "Local Vault")

        # 7. GET /api/brain/search returns redacted hits
        qs = urlencode({"q": "Knowledge Graph", "limit": "5"})
        code, sres = self._req("GET", "/api/brain/search?" + qs)
        self.assertEqual(code, 200)
        self.assertTrue(sres["configured"])
        self.assertEqual(len(sres["hits"]), 1)
        self.assertEqual(sres["hits"][0]["title"], "RAG Pipeline")
        self.assertNotIn("sk-ant-HTTPDUMMY1234567890", sres["hits"][0]["snippet"])
        self.assertIn("[redacted]", sres["hits"][0]["snippet"])

        # 8. Method restrictions & static file protection
        code, _ = self._req("POST", "/api/brain/search", body={}, token=tok)
        self.assertEqual(code, 405)
        code, _ = self._req("GET", "/paneboard-brain.local.json")
        self.assertEqual(code, 404)

        # 9. DELETE without CSRF token -> 403
        code, _ = self._req("DELETE", "/api/brain")
        self.assertEqual(code, 403)

        # 10. DELETE with CSRF token -> 200 {ok: True, configured: False, ...}
        code, dres = self._req("DELETE", "/api/brain", token=tok)
        self.assertEqual(code, 200)
        self.assertTrue(dres["ok"])
        self.assertFalse(dres["configured"])

    def test_brain_vault_feeds_open_items_and_invalidates_cache(self):
        tok = self._csrf()
        vault = os.path.join(self.tmp, "tasks-vault")
        os.makedirs(os.path.join(vault, ".obsidian", "plugins", "sample-plugin"))
        os.makedirs(os.path.join(vault, ".trash"))

        # Ignored task inside .trash must not appear.
        _write(os.path.join(vault, ".trash", "discarded.md"), "- [ ] Should not appear\n")

        # Regular note (not named todo/status board/PROJECT.md) with various checkbox styles,
        # a fenced code block checkbox (ignored), and a secret (redacted).
        _write(
            os.path.join(vault, "daily", "sprint-notes.md"),
            "# Sprint Plan sk-ant-HEADINGDUMMY12345678\n\n"
            "- [ ] Review caching strategy with token=ghp_DUMMYTASKTOKEN1234567890\n"
            "* [ ] Benchmark incremental scan\n"
            "1. [ ] Document fallback behavior\n"
            "- [x] Ship initial endpoint\n"
            "```md\n"
            "- [ ] Inside code fence should be ignored\n"
            "```\n",
        )
        # Priority TODO note should be prioritized first in files/items ordering.
        _write(
            os.path.join(vault, "TODO.md"),
            "# Backlog\n- [ ] Wire Brain vault into Open Items\n- [X] Done item\n",
        )
        # Plain note with no checkboxes should not clutter files list.
        _write(os.path.join(vault, "reference.markdown"), "# Reference\nNo tasks here.\n")

        # 1. Prime /api/items cache while unconfigured.
        serve.BRAIN.delete()
        serve.invalidate_items_cache()
        code, before = self._req("GET", "/api/items")
        self.assertEqual(code, 200)
        self.assertEqual(before["obsidian"]["status"], "not_configured")
        self.assertFalse(before["obsidian"]["configured"])

        # 2. Configure vault via POST /api/brain -> immediately invalidates /api/items cache & updates toolbox path.
        code, cfg_res = self._req(
            "POST",
            "/api/brain",
            body={"path": vault, "label": "Engineering Vault", "kind": "obsidian"},
            token=tok,
        )
        self.assertEqual(code, 200)
        self.assertTrue(cfg_res["ok"])
        self.assertTrue(
            serve.TOOLBOX_PATHS.vault_plugins
            and serve.TOOLBOX_PATHS.vault_plugins.endswith(os.path.join(".obsidian", "plugins"))
        )

        # 3. GET /api/items WITHOUT ?refresh=1 immediately reflects tasks from both TODO.md and regular notes.
        code, after = self._req("GET", "/api/items")
        self.assertEqual(code, 200)
        obs = after["obsidian"]
        self.assertTrue(obs["configured"])
        self.assertEqual(obs["vaultLabel"], "Engineering Vault")
        self.assertNotIn(self.tmp, json.dumps(obs))  # never leaks full local path
        self.assertEqual(obs["openCount"], 4)
        self.assertEqual(obs["doneCount"], 2)
        self.assertEqual([f["file"] for f in obs["files"]], ["TODO.md", "daily/sprint-notes.md"])
        self.assertEqual(obs["items"][0]["file"], "TODO.md")
        texts = [it["text"] for it in obs["items"]]
        self.assertIn("Wire Brain vault into Open Items", texts)
        self.assertIn("Benchmark incremental scan", texts)
        self.assertIn("Document fallback behavior", texts)
        self.assertFalse(any("code fence" in t for t in texts))
        self.assertFalse(any("Should not appear" in t for t in texts))

        # Secrets in heading and task text are redacted.
        sprint_items = [it for it in obs["items"] if it["file"] == "daily/sprint-notes.md"]
        self.assertEqual(len(sprint_items), 3)
        self.assertNotIn("sk-ant-HEADINGDUMMY12345678", sprint_items[0]["heading"])
        self.assertIn("[redacted]", sprint_items[0]["heading"])
        self.assertNotIn("ghp_DUMMYTASKTOKEN1234567890", sprint_items[0]["text"])
        self.assertIn("[redacted]", sprint_items[0]["text"])

        # 4. DELETE /api/brain immediately clears cache back to not_configured (no ?refresh=1 needed).
        code, del_res = self._req("DELETE", "/api/brain", token=tok)
        self.assertEqual(code, 200)
        self.assertTrue(del_res["ok"])
        self.assertIsNone(serve.TOOLBOX_PATHS.vault_plugins)

        code, cleared = self._req("GET", "/api/items")
        self.assertEqual(code, 200)
        self.assertEqual(cleared["obsidian"]["status"], "not_configured")
        self.assertFalse(cleared["obsidian"]["configured"])


if __name__ == "__main__":
    unittest.main()
