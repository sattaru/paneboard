"""Provider table: derived recognition, exact-name matching, weak entries."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from paneboard import external_terminals as et  # noqa: E402
from paneboard import providers  # noqa: E402


def row(pid, ppid, name):
    return {"pid": pid, "ppid": ppid, "name": name, "owned": True, "ageSecs": 5, "title": ""}


def listed(procs):
    return [(i["name"], i["kind"]) for i in et.filter_and_format(procs, self_pid=999999)]


class TableShape(unittest.TestCase):
    def test_keys_unique(self):
        keys = [p["key"] for p in providers.PROVIDERS]
        self.assertEqual(len(keys), len(set(keys)))

    def test_commands_lowercase_and_unique(self):
        cmds = [c for p in providers.PROVIDERS for c in p["commands"]]
        self.assertEqual(len(cmds), len(set(cmds)))
        for c in cmds:
            self.assertEqual(c, c.lower())
            self.assertFalse(c.endswith(".exe"))
            self.assertEqual(c, c.strip())

    def test_seed_entries_unchanged(self):
        for cmd, label in (("claude", "Claude Code"), ("codex", "Codex"),
                           ("gemini", "Gemini CLI"), ("agy", "agy")):
            self.assertEqual(et.RECOGNISED[cmd], (label, "agent"))

    def test_derived_sets(self):
        for cmd in providers.agent_commands():
            self.assertIn(cmd, et._AGENTS)
            self.assertIn(cmd, et.HELPER_PARENTS)
        self.assertEqual(et._WEAK_AGENTS, frozenset({"amp", "droid", "kimi"}))


class Recognition(unittest.TestCase):
    def test_every_command_listed_once(self):
        for cmd in providers.agent_commands():
            with self.subTest(cmd=cmd):
                procs = [row(10, 1, "bash"), row(11, 10, cmd)]
                self.assertEqual(listed(procs), [(cmd, "agent")])

    def test_exe_suffix_and_case(self):
        self.assertEqual(listed([row(10, 1, "bash"), row(11, 10, "Qwen.EXE")]), [("qwen", "agent")])

    def test_near_names_not_matched(self):
        for name in ("amp-helper", "ampere", "qwenx", "amplify", "example", "xamp", "cursor", "kiro"):
            with self.subTest(name=name):
                self.assertEqual(listed([row(10, 1, "bash"), row(11, 10, name)]), [("bash", "shell")])


class WeakEntries(unittest.TestCase):
    def test_weak_listed_under_shell(self):
        for cmd in ("amp", "droid", "kimi"):
            self.assertEqual(listed([row(10, 1, "zsh"), row(11, 10, cmd)]), [(cmd, "agent")])

    def test_weak_listed_under_shell_via_node(self):
        self.assertEqual(listed([row(10, 1, "bash"), row(12, 10, "node"), row(11, 12, "amp")]),
                         [("amp", "agent")])

    def test_weak_hidden_under_editor_or_browser(self):
        for parent in ("code", "chrome", "electron"):
            with self.subTest(parent=parent):
                self.assertEqual(listed([row(10, 1, parent), row(11, 10, "amp")]), [])

    def test_weak_hidden_when_orphan(self):
        self.assertEqual(listed([row(11, 1, "droid")]), [])

    def test_strong_still_listed_without_shell(self):
        self.assertEqual(listed([row(10, 1, "code"), row(11, 10, "qwen")]), [("qwen", "agent")])

    def test_agent_under_agent_hidden(self):
        self.assertEqual(listed([row(10, 1, "bash"), row(11, 10, "claude"), row(12, 11, "amp")]),
                         [("claude", "agent")])


if __name__ == "__main__":
    unittest.main()
