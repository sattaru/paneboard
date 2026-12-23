"""Package layout tests: CLI entry points, doctor output, data-folder resolution, package data from a zip.
Run: python -I -m unittest discover -s tests. Stdlib only. Child processes get a temporary HOME, data folder and a
missing config path, so they never read or write the real user data."""
import atexit
import http.client
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import zipapp
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import paneboard  # noqa: E402
from paneboard import config, resources  # noqa: E402

PKG_DIR = os.path.join(HERE, "paneboard")


def child_env(tmp, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PANEBOARD_", "DOCK_", "PYTHON"))}
    home = os.path.join(tmp, "home")
    os.makedirs(home, exist_ok=True)
    env.update(HOME=home, USERPROFILE=home, PANEBOARD_CONFIG=os.path.join(tmp, "missing.config.json"),
               PANEBOARD_DATA_DIR=os.path.join(tmp, "data"), PANEBOARD_AUTO_REPOS="0")
    env.update(extra)
    return env


def run(args, tmp, **kw):
    return subprocess.run([sys.executable] + args, cwd=kw.pop("cwd", HERE), env=kw.pop("env", child_env(tmp)),
                          capture_output=True, text=True, timeout=60, **kw)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http_get(port, path, timeout=3):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.request("GET", path, headers={"Host": "127.0.0.1"})
        r = c.getresponse()
        return r.status, r.read()
    finally:
        c.close()


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="paneboard-pkg-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_python_m_version(self):
        r = run(["-m", "paneboard", "--version"], self.tmp)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "paneboard " + paneboard.__version__)

    def test_doctor_masks_home_and_prints_no_secrets(self):
        env = child_env(self.tmp, PANEBOARD_DATA_DIR=os.path.join(self.tmp, "home", "pbdata"), ANTHROPIC_API_KEY="sk-ant-zzsecret")
        r = run(["-m", "paneboard", "doctor"], self.tmp, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout
        for needle in ("paneboard " + paneboard.__version__, "python ", "config file: none", "data dir: ~",
                       "from env", "managed terminals: disabled", "agent CLIs on PATH:"):
            self.assertIn(needle, out)
        self.assertNotIn(os.path.join(self.tmp, "home").lower(), out.lower())
        self.assertNotIn("zzsecret", out)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "home", "pbdata")), "doctor must not create folders")

    def test_mask_any_user_folder(self):
        from paneboard.cli import _mask  # noqa: PLC0415
        self.assertEqual(_mask("C:\\Users\\zzbob\\x"), "~\\x")
        self.assertEqual(_mask("/home/zzal/.local/share/paneboard"), "~/.local/share/paneboard")
        self.assertEqual(_mask("/srv/data"), "/srv/data")

    def test_host_must_be_loopback(self):
        r = run(["-m", "paneboard", "--host", "0.0.0.0", "--version"], self.tmp)
        self.assertNotEqual(r.returncode, 0)

    def test_serve_py_shim_is_small_and_uses_package(self):
        with open(os.path.join(HERE, "serve.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertLess(len([ln for ln in src.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]), 20)
        self.assertIn("server.main()", src)
        self.assertIn("CHECKOUT_MODE = True", src)


class DataDirMatrix(unittest.TestCase):
    """config.data_dir_candidates(): env > config dataDir > checkout (serve.py or legacy files) > platform folder."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="paneboard-dd-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "checkout")
        os.makedirs(self.root)
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("PANEBOARD_", "DOCK_"))}
        p = mock.patch.dict(os.environ, clean, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def first(self, cfg=None, root=None, checkout_mode=False):
        with mock.patch.object(config, "source_checkout_root", return_value=root):
            return config.data_dir_candidates(cfg or config.Config(), checkout_mode)[0]

    def test_env_wins(self):
        os.environ["PANEBOARD_DATA_DIR"] = os.path.join(self.tmp, "e")
        cfg = config.Config({"dataDir": os.path.join(self.tmp, "c")})
        self.assertEqual(self.first(cfg, self.root, True), (config._path(os.path.join(self.tmp, "e")), "env"))

    def test_legacy_dock_env_still_works(self):
        os.environ["DOCK_DATA_DIR"] = os.path.join(self.tmp, "d")
        self.assertEqual(self.first()[1], "env")

    def test_config_data_dir(self):
        cfg = config.Config({"dataDir": os.path.join(self.tmp, "c")})
        self.assertEqual(self.first(cfg, self.root, True), (cfg.data_dir, "config"))

    def test_checkout_with_legacy_files(self):
        for name in config.LEGACY_DATA_FILES:
            with open(os.path.join(self.root, name), "w") as fh:
                fh.write("{}")
            self.assertEqual(self.first(root=self.root), (self.root, "checkout"), name)
            os.remove(os.path.join(self.root, name))

    def test_checkout_started_with_serve_py(self):
        self.assertEqual(self.first(root=self.root, checkout_mode=True), (self.root, "checkout"))

    def test_fresh_checkout_via_paneboard_uses_platform_folder(self):
        self.assertEqual(self.first(root=self.root)[1], "platform")

    def test_installed_copy_uses_platform_folder(self):
        d, src = self.first(root=None, checkout_mode=True)
        self.assertEqual(src, "platform")
        self.assertFalse(os.path.abspath(d).lower().startswith(os.path.abspath(PKG_DIR).lower()))

    def test_platform_defaults(self):
        os.environ.update(LOCALAPPDATA=os.path.join(self.tmp, "lad"), XDG_DATA_HOME=os.path.join(self.tmp, "xdg"))
        cases = [("win32", os.path.join(self.tmp, "lad", "paneboard")),
                 ("darwin", os.path.join(os.path.expanduser("~"), "Library", "Application Support", "paneboard")),
                 ("linux", os.path.join(self.tmp, "xdg", "paneboard"))]
        for plat, want in cases:
            with mock.patch.object(config.sys, "platform", plat):
                self.assertEqual(config.platform_data_dir(), want, plat)
        del os.environ["XDG_DATA_HOME"]
        with mock.patch.object(config.sys, "platform", "linux"):
            self.assertEqual(config.platform_data_dir(), os.path.join(os.path.expanduser("~"), ".local", "share", "paneboard"))

    def test_uncreatable_env_dir_falls_through(self):
        blocker = os.path.join(self.tmp, "afile")
        with open(blocker, "w") as fh:
            fh.write("x")
        os.environ["PANEBOARD_DATA_DIR"] = os.path.join(blocker, "sub")
        with mock.patch.object(config, "source_checkout_root", return_value=self.root):
            self.assertEqual(config.resolve_data_dir(config.Config(), checkout_mode=True), (self.root, "checkout"))

    def test_resolve_creates_owner_only_folder(self):
        os.environ["PANEBOARD_DATA_DIR"] = os.path.join(self.tmp, "new", "data")
        d, src = config.resolve_data_dir(config.Config())
        self.assertEqual(src, "env")
        self.assertTrue(os.path.isdir(d))
        if os.name == "posix":
            self.assertEqual(os.stat(d).st_mode & 0o077, 0)


class PackageData(unittest.TestCase):
    def test_resources_on_disk(self):
        for parts in (("static", "index.html"), ("data", "toolbox_catalog.json"), ("data", "mcp_catalog.json")):
            p = resources.path(*parts)
            self.assertTrue(p and os.path.isfile(p), parts)
            self.assertTrue(resources.read_bytes(*parts))
        self.assertEqual(sorted(os.listdir(os.path.join(PKG_DIR, "static"))), ["index.html"])

    def test_static_allowlist_unchanged(self):
        if "PANEBOARD_DATA_DIR" not in os.environ:
            d = tempfile.mkdtemp(prefix="paneboard-test-data-")
            atexit.register(shutil.rmtree, d, True)
            os.environ["PANEBOARD_DATA_DIR"] = d
        from paneboard import server  # noqa: PLC0415
        self.assertEqual(server.STATIC_ALLOW, {"/": "/index.html", "/index.html": "/index.html"})
        self.assertEqual(server.STATIC_DIR, os.path.join(PKG_DIR, "static"))


class ZipApp(unittest.TestCase):
    """The package runs from a zip with no extraction: --version, then a real server serving index.html + catalogs."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="paneboard-zip-test-")
        src = os.path.join(cls.tmp, "src")
        shutil.copytree(PKG_DIR, os.path.join(src, "paneboard"), ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        cls.pyz = os.path.join(cls.tmp, "paneboard.pyz")
        zipapp.create_archive(src, cls.pyz, main="paneboard.cli:main")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def test_version_from_zip(self):
        r = run(["-I", self.pyz, "--version"], self.tmp, cwd=self.tmp)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "paneboard " + paneboard.__version__)

    def test_server_from_zip(self):
        p = None
        port = status = body = last_err = None
        for attempt in range(3):
            port = free_port()
            p = subprocess.Popen([sys.executable, "-I", self.pyz, "--port", str(port)], cwd=self.tmp, env=child_env(self.tmp),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            retry_port = False
            try:
                deadline, status, last_err = time.monotonic() + 60, None, None
                while time.monotonic() < deadline:
                    try:
                        status, body = http_get(port, "/index.html", timeout=5)
                        break
                    except (OSError, http.client.HTTPException) as exc:
                        last_err = exc
                        if p.poll() is not None:
                            err = p.stderr.read().decode("utf-8", "replace")[-500:]
                            if "already in use" in err and attempt < 2:
                                retry_port = True
                                break
                            self.fail("server exited (%s): %s" % (p.returncode, err))
                        time.sleep(0.2)
                if retry_port:
                    continue
                if status is None:
                    p.terminate()
                    try:
                        p.wait(5)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.wait(5)
                    err = p.stderr.read().decode("utf-8", "replace")[-500:]
                    self.fail("server did not respond on 127.0.0.1:%d (last_err=%r, stderr=%r)" % (port, last_err, err))
                self.assertEqual(status, 200)
                self.assertEqual(body, resources.read_bytes("static", "index.html"))
                self.assertEqual(http_get(port, "/")[0], 200)
                self.assertEqual(http_get(port, "/paneboard/server.py")[0], 404)
                self.assertEqual(http_get(port, "/static/index.html")[0], 404)
                for path in ("/api/mcp/catalog", "/api/toolbox"):
                    st, body = http_get(port, path, timeout=20)
                    self.assertEqual(st, 200, (path, body[:200]))
                self.assertFalse(any(n.endswith(".local.json") for n in os.listdir(self.tmp)), "nothing written next to the zip")
                return
            finally:
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(10)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.wait(10)
                if p.stderr:
                    p.stderr.close()


if __name__ == "__main__":
    unittest.main()
