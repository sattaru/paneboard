"""find_cli: PATH first, then the usual install folders, never a folder other users can write to."""
import os
import stat
import tempfile
import unittest

from paneboard import live


class FindCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def _make(self, *parts, mode=0o755):
        path = os.path.join(self.tmp, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write("x")
        os.chmod(path, mode)
        return path

    def test_path_wins(self):
        self.assertEqual(live.find_cli("claude", which=lambda n: "/somewhere/claude", home=self.tmp, env={}), "/somewhere/claude")

    def test_windows_finds_npm_shim_when_path_misses_it(self):
        shim = self._make("Roaming", "npm", "claude.cmd")
        got = live.find_cli("claude", which=lambda n: None, home=self.tmp,
                            env={"APPDATA": os.path.join(self.tmp, "Roaming")}, is_windows=True)
        self.assertEqual(got, shim)

    def test_windows_nvm_symlink_folder(self):
        shim = self._make("nvm", "nodejs", "claude.cmd")
        got = live.find_cli("claude", which=lambda n: None, home=self.tmp,
                            env={"NVM_SYMLINK": os.path.join(self.tmp, "nvm", "nodejs")}, is_windows=True)
        self.assertEqual(got, shim)

    def test_not_found_is_none(self):
        self.assertIsNone(live.find_cli("claude", which=lambda n: None, home=self.tmp, env={}, is_windows=True))

    def test_only_the_exact_name_is_used(self):
        self._make("Roaming", "npm", "claude-helper.cmd")
        self._make("Roaming", "npm", "claudex.cmd")
        got = live.find_cli("claude", which=lambda n: None, home=self.tmp,
                            env={"APPDATA": os.path.join(self.tmp, "Roaming")}, is_windows=True)
        self.assertIsNone(got)

    def test_a_directory_with_the_name_is_not_a_tool(self):
        os.makedirs(os.path.join(self.tmp, "Roaming", "npm", "claude.cmd"))
        got = live.find_cli("claude", which=lambda n: None, home=self.tmp,
                            env={"APPDATA": os.path.join(self.tmp, "Roaming")}, is_windows=True)
        self.assertIsNone(got)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_posix_local_bin_and_world_writable_dir_refused(self):
        exe = self._make(".local", "bin", "claude")
        self.assertEqual(live.find_cli("claude", which=lambda n: None, home=self.tmp, env={}, is_windows=False), exe)
        os.chmod(os.path.dirname(exe), os.stat(os.path.dirname(exe)).st_mode | stat.S_IWOTH)
        self.assertIsNone(live.find_cli("claude", which=lambda n: None, home=self.tmp, env={}, is_windows=False))

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_posix_non_executable_refused(self):
        self._make(".local", "bin", "claude", mode=0o644)
        self.assertIsNone(live.find_cli("claude", which=lambda n: None, home=self.tmp, env={}, is_windows=False))

    def test_reply_manager_uses_the_fallback_by_default(self):
        import inspect
        self.assertIn("which or find_cli", inspect.getsource(live.LiveReply.__init__)
                      if hasattr(live, "LiveReply") else inspect.getsource(live))


if __name__ == "__main__":
    unittest.main()
