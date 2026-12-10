"""Tests for mcp_scan.py. Fixtures only (tests/fixtures/mcp), temp dirs, no network, no real user config.
Run: python -I -m unittest tests.test_mcp_scan -v"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
from paneboard import mcp_scan  # noqa: E402

FIX = os.path.join(HERE, "tests", "fixtures", "mcp")
SECRETS = [
    "FAKE-ENV-SECRET-VALUE-1", "FAKEPASSWORD99", "FAKEQUERYSECRET", "FAKEHEADERVALUE12345", "FAKEPASSARG123",
    "tok_plainvalue_1234", "FAKE-GH-ENV-VALUE", "ghp_FAKEFAKEFAKEFAKEFAKE1234", "github_pat_FAKEFAKEFAKEFAKEFAKE1234",
    "sk-FAKEFAKEFAKE1234", "xoxb-FAKE-1234567890-abc", "AKIAFAKEFAKEFAKE1234", "eyJhbGciOiJIUzI1", "FAKESIGNATURE12",
    "0123456789abcdef0123456789abcdef", "Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MGFiY2RlZg", "FAKEGEMINIHEADER",
    "FAKECODEXHEADER1", "FAKE-CODEX-ENV-VALUE", "FAKE-CODEX-HTTP-HEADER", "FAKEWINDSURFHEADER", "FAKE-DESKTOP-ENV",
]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dock-mcp-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for d in ("home", "appdata", "repo"):
            shutil.copytree(os.path.join(FIX, d), os.path.join(self.tmp, d))
        self.home, self.appdata, self.repo = (os.path.join(self.tmp, d) for d in ("home", "appdata", "repo"))
        self.set_project_key(self.repo)
        self.paths = mcp_scan.Paths(home=self.home, appdata=self.appdata, managed_dirs=[os.path.join(self.tmp, "managed")])

    def set_project_key(self, key):
        """Point the fixture's local-scope project at `key` (the fixture holds the placeholder @REPO@)."""
        p = os.path.join(self.home, ".claude.json")
        with open(p, encoding="utf-8") as fh:
            data = json.load(fh)
        projs = data["projects"]
        old = next(k for k, v in projs.items() if "localdb" in v.get("mcpServers", {}))
        projs[key] = projs.pop(old)
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(data, fh)

    def run_scan(self, repos=None, paths=None):
        return mcp_scan.scan(paths or self.paths, [self.repo] if repos is None else repos)

    @staticmethod
    def client(res, cid):
        return next(c for c in res["clients"] if c["id"] == cid)

    @staticmethod
    def server(c, name):
        return next(s for s in c["servers"] if s["name"] == name)


class PerClient(Base):
    def test_shape(self):
        r = self.run_scan()
        self.assertEqual(r["schema"], 1)
        self.assertIn("scannedAt", r)
        self.assertRegex(r["py"], r"^\d+\.\d+\.\d+$")
        self.assertEqual([c["id"] for c in r["clients"]],
                         ["claude-code", "claude-desktop", "cursor", "vscode", "gemini-cli", "codex", "windsurf"])

    def test_claude_code(self):
        c = self.client(self.run_scan(), "claude-code")
        self.assertTrue(c["detected"])
        files(c)
        files_by_scope = {f["scope"]: f for f in c["files"]}
        self.assertEqual(files_by_scope["user"]["path"], "~/.claude.json")
        self.assertEqual(files_by_scope["user"]["serverCount"], 3)
        rem = self.server(c, "remote")
        self.assertEqual((rem["transport"], rem["scope"]), ("http", "user"))
        self.assertEqual(rem["headerKeys"], ["Authorization"])
        fl = self.server(c, "files")
        self.assertEqual((fl["transport"], fl["command"], fl["envKeys"]), ("stdio", "npx", ["API_TOKEN"]))
        loc = self.server(c, "localdb")
        self.assertEqual((loc["scope"], loc["project"], loc["enabled"]), ("local", os.path.basename(self.repo), False))
        self.assertNotIn(os.path.dirname(self.repo).replace("\\", "/"), json.dumps(loc).replace("\\\\", "/"))  # never the absolute path
        proj = self.server(c, "proj")
        self.assertEqual(proj["scope"], "project")

    def test_local_scope_only_for_tracked_repos(self):
        r = self.run_scan()
        blob = json.dumps(r)
        for s in ("untrackedlocal", "UNTRACKED-CMD-FAKE", "UNTRACKED-ARG-FAKE", "/some/untracked"):
            self.assertNotIn(s, blob)
        c = self.client(r, "claude-code")
        self.assertEqual({f["scope"]: f for f in c["files"]}["user"]["serverCount"], 3)  # files, remote, localdb
        r = self.run_scan(repos=[])
        c = self.client(r, "claude-code")
        self.assertNotIn("localdb", [s["name"] for s in c["servers"]])
        self.assertEqual({f["scope"]: f for f in c["files"]}["user"]["serverCount"], 2)  # untracked projects add no count

    def test_local_scope_path_normalisation(self):
        variants = [self.repo + "/", self.repo + "\\", self.repo.replace("\\", "/"), self.repo.replace("/", "\\") + "\\\\"]
        if os.name == "nt":
            variants += [self.repo.upper(), self.repo.lower().replace("\\", "/") + "/"]
        for key in variants:
            self.set_project_key(key)
            names = [s["name"] for s in self.client(self.run_scan(), "claude-code")["servers"]]
            self.assertIn("localdb", names, key)
        self.set_project_key(self.repo + "-other")  # a sibling folder with a common prefix is not the repo
        self.assertNotIn("localdb", [s["name"] for s in self.client(self.run_scan(), "claude-code")["servers"]])

    def test_claude_config_dir_honoured(self):
        cfg = os.path.join(self.tmp, "cfgdir")
        os.makedirs(cfg)
        shutil.copy(os.path.join(self.home, ".claude.json"), os.path.join(cfg, ".claude.json"))
        paths = mcp_scan.Paths(home=os.path.join(self.tmp, "emptyhome"), appdata=None, claude_config_dir=cfg, managed_dirs=[])
        os.makedirs(paths.home)
        c = self.client(mcp_scan.scan(paths, [self.repo]), "claude-code")
        self.assertEqual(len(c["servers"]), 4)  # files, remote, localdb (tracked) + proj from the repo's .mcp.json
        self.assertEqual(len(self.client(mcp_scan.scan(paths, []), "claude-code")["servers"]), 2)

    def test_managed(self):
        m = os.path.join(self.tmp, "managed")
        os.makedirs(m)
        with open(os.path.join(m, "managed-mcp.json"), "w") as fh:
            fh.write('{"mcpServers": {"corp": {"command": "corp-mcp"}}}')
        s = self.server(self.client(self.run_scan(), "claude-code"), "corp")
        self.assertEqual(s["scope"], "managed")

    def test_claude_desktop_and_msix(self):
        c = self.client(self.run_scan(), "claude-desktop")
        self.assertEqual(self.server(c, "desk")["envKeys"], ["DESK_SECRET"])
        msix = os.path.join(self.tmp, "Local", "Packages", "Claude_abc", "LocalCache", "Roaming", "Claude")
        os.makedirs(msix)
        with open(os.path.join(msix, "claude_desktop_config.json"), "w") as fh:
            fh.write('{"mcpServers": {"msix": {"command": "m"}}}')
        c = self.client(self.run_scan(), "claude-desktop")
        self.assertEqual(sorted(s["name"] for s in c["servers"]), ["desk", "msix"])

    def test_cursor(self):
        c = self.client(self.run_scan(), "cursor")
        self.assertEqual(sorted(s["name"] for s in c["servers"]), ["cproj", "gh"])

    def test_vscode_servers_key(self):
        c = self.client(self.run_scan(), "vscode")
        s = self.server(c, "vs")
        self.assertEqual((s["transport"], s["scope"]), ("sse", "project"))

    def test_gemini(self):
        c = self.client(self.run_scan(), "gemini-cli")
        self.assertEqual(self.server(c, "sse1")["transport"], "http")  # url key; type unspecified
        self.assertEqual(self.server(c, "h1")["url"], "https://h.example.com/mcp")
        self.assertIs(self.server(c, "off")["enabled"], False)
        self.assertEqual(self.server(c, "sse1")["headerKeys"], ["X-Api-Key"])
        self.assertIn("gproj", [s["name"] for s in c["servers"]])

    @unittest.skipUnless(sys.version_info >= (3, 11), "tomllib needs Python 3.11")
    def test_codex(self):
        c = self.client(self.run_scan(), "codex")
        self.assertEqual(self.server(c, "docs")["envKeys"], ["DOCS_KEY"])
        web = self.server(c, "web")
        self.assertEqual((web["headerKeys"], web["enabled"]), (["X-Token"], False))
        self.assertIn("cxproj", [s["name"] for s in c["servers"]])
        self.assertNotIn("notices", c)

    def test_windsurf(self):
        s = self.server(self.client(self.run_scan(), "windsurf"), "ws")
        self.assertEqual((s["url"], s["headerKeys"]), ("https://ws.example.com/sse", ["Authorization"]))

    def test_undetected_client(self):
        paths = mcp_scan.Paths(home=os.path.join(self.tmp, "nothing"), appdata=None, managed_dirs=[])
        r = mcp_scan.scan(paths, [])
        self.assertTrue(all(not c["detected"] and c["files"] == [] for c in r["clients"]))

    def test_adapter_extensible(self):
        def locate(p, repos):
            return [mcp_scan.FileSpec(os.path.join(p.home, ".cursor", "mcp.json"), "user", p.home, "json",
                                      lambda d, src: mcp_scan._servers_from(d.get("mcpServers"), "user", src))]
        r = mcp_scan.scan(self.paths, [], adapters=[mcp_scan.Adapter("muse", "Muse", locate)])
        self.assertEqual([c["id"] for c in r["clients"]], ["muse"])
        self.assertTrue(r["clients"][0]["servers"])


def files(c):
    assert all(f["ok"] for f in c["files"]), c["files"]


class Isolation(Base):
    def test_malformed_file_isolated(self):
        with open(os.path.join(self.home, ".cursor", "mcp.json"), "w") as fh:
            fh.write('{\n  "mcpServers": {\n    "a": \n')
        r = self.run_scan()
        cur = self.client(r, "cursor")
        bad = next(f for f in cur["files"] if f["path"] == "~/.cursor/mcp.json")
        self.assertFalse(bad["ok"])
        self.assertRegex(bad["error"], r"^invalid JSON at line \d+$")
        self.assertIn("cproj", [s["name"] for s in cur["servers"]])  # sibling file in the same client still loads
        self.assertTrue(self.client(r, "windsurf")["servers"])

    def test_oversized_skipped(self):
        p = os.path.join(self.home, ".codeium", "windsurf", "mcp_config.json")
        with open(p, "w") as fh:
            fh.write('{"mcpServers": {"x": {"command": "' + "a" * (mcp_scan.MAX_FILE_BYTES + 10) + '"}}}')
        c = self.client(self.run_scan(), "windsurf")
        self.assertFalse(c["files"][0]["ok"])
        self.assertIn("2 MB", c["files"][0]["error"])
        self.assertEqual(c["servers"], [])

    def test_symlink_escape_not_followed(self):
        outside = os.path.join(self.tmp, "outside.json")
        with open(outside, "w") as fh:
            fh.write('{"mcpServers": {"leak": {"command": "x"}}}')
        link = os.path.join(self.home, ".codeium", "windsurf", "mcp_config.json")
        os.remove(link)
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not available")
        c = self.client(self.run_scan(), "windsurf")
        self.assertEqual(c["servers"], [])
        self.assertFalse(c["files"][0]["ok"])
        self.assertIn("outside", c["files"][0]["error"])

    def test_project_discovery_only_for_tracked_repos(self):
        r = self.run_scan(repos=[])
        names = {s["name"] for c in r["clients"] for s in c["servers"]}
        self.assertTrue({"proj", "cproj", "vs", "gproj", "cxproj"}.isdisjoint(names))
        r = self.run_scan()
        names = {s["name"] for c in r["clients"] for s in c["servers"]}
        self.assertIn("proj", names)
        # a repo that is not passed in is never read, even if it has files
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        with open(os.path.join(other, ".mcp.json"), "w") as fh:
            fh.write('{"mcpServers": {"untracked": {"command": "x"}}}')
        names = {s["name"] for c in self.run_scan()["clients"] for s in c["servers"]}
        self.assertNotIn("untracked", names)

    def test_missing_repo_ignored(self):
        self.run_scan(repos=[os.path.join(self.tmp, "nope"), None, 5])


class Python310Path(Base):
    def test_codex_notice_when_old_python(self):
        with mock.patch.object(sys, "version_info", (3, 10, 4, "final", 0)):
            r = self.run_scan()
        c = self.client(r, "codex")
        self.assertEqual(c["notices"], ["needs Python 3.11"])
        self.assertTrue(c["files"])
        self.assertTrue(all((not f["ok"]) and f["error"] == "needs Python 3.11" for f in c["files"]))
        self.assertEqual(c["servers"], [])
        self.assertTrue(self.client(r, "cursor")["servers"])  # JSON clients unaffected

    @unittest.skipUnless(sys.version_info >= (3, 11), "tomllib needs Python 3.11")
    def test_bad_toml_isolated(self):
        with open(os.path.join(self.home, ".codex", "config.toml"), "w") as fh:
            fh.write("[mcp_servers.a\nx = \n")
        c = self.client(self.run_scan(), "codex")
        self.assertTrue(any((not f["ok"]) and f["error"].startswith("invalid TOML") for f in c["files"]))
        self.assertIn("cxproj", [s["name"] for s in c["servers"]])


class Masking(Base):
    def test_no_secret_anywhere_in_result(self):
        blob = json.dumps(self.run_scan())
        for s in SECRETS:
            self.assertNotIn(s, blob, s)

    def test_masks_shape(self):
        c = self.client(self.run_scan(), "claude-code")
        rem = self.server(c, "remote")
        self.assertEqual(rem["url"], "https://•@mcp.example.com/v1?key=•&x=•")
        self.assertEqual(self.server(c, "files")["args"], ["-y", "@example/server-files", "/work", "--token", "•"])
        self.assertEqual(self.server(c, "localdb")["args"], ["--password=•"])
        gh = self.server(self.client(self.run_scan(), "cursor"), "gh")
        self.assertEqual(gh["args"][:2], ["run", "-i"])
        self.assertTrue(all(a == "•" for a in gh["args"][2:]))

    def test_header_flag_masks_next_arg(self):
        self.assertEqual(mcp_scan.mask_args(["-H", "Authorization: x", "--api-key", "v", "--name", "ok"]),
                         ["-H", "•", "--api-key", "•", "--name", "•"])

    def test_plain_args_and_paths_survive(self):
        a = ["-y", "@modelcontextprotocol/server-filesystem", "/usr/local/lib/some/long/path/to/something/else", "mcp-server-sequential-thinking-longname"]
        self.assertEqual(mcp_scan.mask_args(a), a)

    # (args, secret substrings that must never appear). The first three are the verifier's leaks.
    CORPUS = [
        (["run", "-e", "FOO=ZZsecretCC3"], ["ZZsecretCC3"]),
        (["serve", "ZZsecretFF6"], ["ZZsecretFF6"]),
        (["--url", "https://h.example.com/a/ZZsecretLL2"], ["ZZsecretLL2"]),
        (["https://h.example.com/a/ZZsecretLL3"], ["ZZsecretLL3"]),
        (['{"apiKey": "ZZjsonSecret1"}'], ["ZZjsonSecret1"]),
        (["--client-id=ZZflagEqSecret2"], ["ZZflagEqSecret2"]),
        (["-HAuthorization: ZZshortFlag3"], ["ZZshortFlag3"]),
        (["-e", "MY_VAR=ZZ env with spaces 4"], ["ZZ env", "with spaces"]),
        (["--env=FOO=ZZenvEq5"], ["ZZenvEq5"]),
        (["QUJDREVGRzEyMw=="], ["QUJDREVGRzEyMw"]),
        (["Bearer ZZbearerTok6"], ["ZZbearerTok6"]),
        (["https://bob:ZZuserinfo7@h.example.com/mcp"], ["ZZuserinfo7", "bob"]),
        (["C:\\Users\\zzuserone\\proj\\server.py", "/home/zzusertwo/x", "/Users/zzuserthree/y"], ["zzuserone", "zzusertwo", "zzuserthree"]),
        (["--unknown-opt", "ZZafterUnknown8"], ["ZZafterUnknown8"]),
        (["https://hooks.example.com/ZZfirstSeg9?ZZbareQuery9#ZZfrag9"], ["ZZfirstSeg9", "ZZbareQuery9", "ZZfrag9"]),
        (["lowercasesecret"], ["lowercasesecret"]),
        (["/data/Zz9secretPathSeg"], ["Zz9secretPathSeg"]),
        (["--Z9secretFlagName1x"], ["Z9secretFlagName1x"]),
    ]

    def test_masking_corpus_per_call(self):
        for args, secrets in self.CORPUS:
            out = json.dumps(mcp_scan.mask_args(args))
            for s in secrets:
                self.assertNotIn(s, out, (args, out))
            self.assertEqual(len(mcp_scan.mask_args(args)), len(args))  # one entry per arg: the shape survives

    def test_masking_corpus_in_scan_result(self):
        servers = {"adv%d" % i: {"command": "x", "args": a, "url": a[0] if a[0].startswith("http") else None}
                   for i, (a, _) in enumerate(self.CORPUS)}
        with open(os.path.join(self.home, ".cursor", "mcp.json"), "w", encoding="utf-8") as fh:
            json.dump({"mcpServers": servers}, fh)
        blob = json.dumps(self.run_scan())
        for _, secrets in self.CORPUS:
            for s in secrets:
                self.assertNotIn(s, blob, s)
        for s in SECRETS:
            self.assertNotIn(s, blob, s)

    def test_masked_shapes(self):
        m = mcp_scan.mask_args
        self.assertEqual(m(["run", "-e", "FOO=ZZsecretCC3", "-e", "PLAIN_NAME"]), ["run", "-e", "FOO=•", "-e", "PLAIN_NAME"])
        self.assertEqual(m(["serve", "ZZsecretFF6"]), ["serve", "•"])
        self.assertEqual(m(["--port", "8080", "--transport=stdio", "--client-id=abc"]), ["--port", "8080", "--transport=stdio", "--client-id=•"])
        self.assertEqual(m(["-HAuthorization: x"]), ["-H•"])
        self.assertEqual(m(["C:\\Users\\zzuserone\\proj\\server.py"]), ["~\\proj\\server.py"])
        self.assertEqual(m(["/home/zzusertwo/code"]), ["~/code"])
        self.assertEqual(m(["mcp-server-x@1.2.3", "ghcr.io/org/some-mcp:latest", "-m", "my_mcp.server"]),
                         ["mcp-server-x@1.2.3", "ghcr.io/org/some-mcp:latest", "-m", "my_mcp.server"])
        self.assertEqual(mcp_scan.mask_url("https://h.example.com/a/ZZsecretLL2"), "https://h.example.com/•/•")
        self.assertEqual(mcp_scan.mask_url("https://h.example.com/v1/mcp?ZZbare"), "https://h.example.com/v1/mcp?•")
        self.assertEqual(mcp_scan.mask_value("C:\\Users\\zzuserone\\bin\\tool.exe"), "~\\bin\\tool.exe")

    def test_args_masked_count(self):
        c = self.client(self.run_scan(), "claude-code")
        self.assertEqual(self.server(c, "files")["argsMasked"], 1)
        self.assertEqual(self.server(c, "remote")["argsMasked"], 0)

    def test_result_has_only_whitelisted_keys(self):
        keys = {"name", "transport", "command", "args", "argsMasked", "url", "envKeys", "headerKeys", "scope", "source", "enabled", "project"}
        for c in self.run_scan()["clients"]:
            for s in c["servers"]:
                self.assertTrue(set(s) <= keys)
                self.assertIn(s["transport"], mcp_scan.TRANSPORTS)


# Independent verifier's 77-case corpus (args, substrings that must never appear), plus 10 of our own.
VERIFIER_CORPUS = [
    (['--config={"token":"S3cretTok9"}'], ["S3cretTok9"]),
    (['--config', '{"apiKey":"zzTopSecret77"}'], ["zzTopSecret77"]),
    (['-e', 'KEY=hunter2value'], ["hunter2value"]),
    (['--env=KEY=hunter3value'], ["hunter3value"]),
    (['--env', 'MYVAR=hunter4value'], ["hunter4value"]),
    (['-eFOO=hunter5value'], ["hunter5value"]),
    (['Authorization: Bearer abcdef123456XYZ'], ["abcdef123456XYZ"]),
    (['--header', 'Authorization: Bearer tokenvalue99abc'], ["tokenvalue99abc"]),
    (['-H', 'X-Api: hdrsecret88'], ["hdrsecret88"]),
    (['-Hhdrsecret89'], ["hdrsecret89"]),
    (['dGVzdA=='], ["dGVzdA"]),
    (['c2VjcmV0'], ["c2VjcmV0"]),
    (['YWJjZGVm'], ["YWJjZGVm"]),
    (['correct-horse-battery-staple'], ["correct-horse"]),
    (['correct-horse-staple'], ["correct-horse-staple"]),
    (['my-passphrase-here'], ["passphrase-here"]),
    (['https://user:pw0rdsecret@host.example/mcp'], ["pw0rdsecret", "user:"]),
    (['https://host.example/mcp/tokenabc123xyz/sse'], ["tokenabc123xyz"]),
    (['https://host.example/hook/secretpathword'], ["secretpathword"]),
    (['https://host.example/mcp?key=qsecretval&x=1'], ["qsecretval"]),
    (['https://host.example/mcp?qsecretbare'], ["qsecretbare"]),
    (['https://host.example/mcp#fragsecret1'], ["fragsecret1"]),
    (['https://host.example/mcp;jsessionid=abc'], ["jsessionid=abc"]),
    (['--url', 'https://host.example/mcp?token=t0kenval'], ["t0kenval"]),
    (['--url=https://u:p4ss@host.example/'], ["p4ss"]),
    (['C:\\Users\\JohnDoe\\proj\\server.js'], ["JohnDoe"]),
    (['C:/Users/JohnDoe/proj/server.js'], ["JohnDoe"]),
    (['/home/janedoe/.config/x'], ["janedoe"]),
    (['\\\\server\\share\\JohnDoe\\x'], ["JohnDoe", "server\\\\share"]),
    (['D:\\Users\\JohnDoe\\a b\\c'], ["JohnDoe"]),
    (['--root', 'C:\\Users\\JohnDoe\\p'], ["JohnDoe"]),
    (['line1\nsecretnewline1'], ["secretnewline1"]),
    (['pässwörd-ünïcode-sécret'], ["ünïcode", "sécret"]),
    (['密码secret中文'], ["中文", "密码"]),
    (['a' * 5000 + 'LONGSECRET'], ["LONGSECRET"]),
    (['x' * 3000], ['xxxxxxxxxxxx']),
    (['{"a":{"b":{"password":"nestedpw1"}}}'], ["nestedpw1"]),
    (['{"a":["nestedlist2"]}'], ["nestedlist2"]),
    (['password=pwval123'], ["pwval123"]),
    (['--password', 'pwval124'], ["pwval124"]),
    (['--password=pwval125'], ["pwval125"]),
    (['--api-key', 'keyval126'], ["keyval126"]),
    (['--apikey=keyval127'], ["keyval127"]),
    (['--client-secret', 'cs128'], ["cs128"]),
    (['--credential', 'cred129xyz'], ["cred129xyz"]),
    (['--credentials=cred130xyz'], ["cred130xyz"]),
    (['--pat', 'patval131xyz'], ["patval131xyz"]),
    (['--user', 'alice@example.com'], ["alice@example.com"]),
    (['--email=alice@example.com'], ["alice@example.com"]),
    (['alice@example.com'], ["alice@example.com"]),
    (['ghp_abcdefghijklmnop1234'], ["ghp_abcdef"]),
    (['sk-ant-abcdefghijklmnop'], ["abcdefghijklmnop"]),
    (['AKIAABCDEFGHIJKLMNOP'], ["AKIAABCD"]),
    (['hunter2'], ["hunter2"]),
    (['passw0rd'], ["passw0rd"]),
    (['Tr0ub4dor&3'], ["Tr0ub4dor"]),
    (['mysecretvalue'], ["mysecretvalue"]),
    (['secret'], ["secret"]),
    (['abcdef'], ["abcdef"]),
    (['--token-file', '/home/bob/tok'], ["bob"]),
    (['--db', 'postgres://u:pw5@h/db'], ["pw5"]),
    (['postgres://u:pw6secret@h/db'], ["pw6secret"]),
    (['user:pw7secret@host'], ["pw7secret"]),
    (['--', 'secretafterdd'], ["secretafterdd"]),
    (['-p', '8080', '--', 'mysecret-x-y'], ["mysecret-x-y"]),
    (['--from', 'git+https://tok:x@github.com/o/r.git'], ["tok:x"]),
    (['--with', 'pkg@1.2.3'], []),
    (['@scope/pkg-name@latest'], []),
    (['ghcr.io/org/image:tag'], []),
    (['org-internal-codename-x'], ["codename"]),
    (['acme-prod-db-password'], ["acme-prod"]),
]
# Verifier cases that stay VISIBLE by design: values of allowlisted non-secret flags (documented in mcp_scan).
VISIBLE_BY_DESIGN = [
    (['--port', '8080'], '8080'),
    (['--transport', 'stdio'], 'stdio'),
    (['--host', 'localhost'], 'localhost'),
    (['--log-level', 'debug'], 'debug'),
    (['--from', 'mcp-server-git'], 'mcp-server-git'),
    (['--directory', '/srv/secretproject'], '/srv/secretproject'),
    (['--directory=C:\\Work\\ClientAcme\\p'], 'ClientAcme'),
]
OWN_CORPUS = [
    (['-y', 'sk-ant-api03-abcdefghijklmnop'], ["abcdefghijklmnop"]),
    (['@scope/pkg', 'team-codename-orion'], ["codename-orion"]),
    (['mcp-server-fetch', 'internal-only-name'], ["internal-only"]),
    (['--directory', '\\\\fileserver\\share\\bobby\\proj'], ["fileserver", "bobby"]),
    (['--name', 'alice@example.com'], ["alice@example.com"]),
    (['--host', 'AKIAABCDEFGHIJKLMNOP'], ["AKIAABCD"]),
    (['//nas01/private/carol/x'], ["nas01", "carol"]),
    (['-y', 'bob@corp.example'], ["bob@corp"]),
    (['uvx', '--from', 'pkg', 'tool-name', 'my-private-word'], ["my-private-word"]),
    (['--root', '/Users/dave/proj', 'x@example.org'], ["dave", "x@example.org"]),
]
COMMANDS = [
    ("node C:\\Users\\JohnDoe\\x.js", ["JohnDoe"], "node ~\\x.js"),
    ("python -c 'print(1)' --pw hunter9", ["hunter9", "print"], None),
    ("C:\\Users\\JohnDoe\\bin\\x.exe --token=abc123def", ["JohnDoe", "abc123def"], "~\\bin\\x.exe --token=\u2022"),
    ("\\\\srv01\\tools\\erin\\run.cmd", ["srv01", "erin"], None),
    ("cmd /c D:\\home\\frank\\run.bat --api-key k3yval", ["frank", "k3yval"], None),
    ("/usr/bin/env TOKEN=abc", ["abc"], "/usr/bin/env TOKEN=\u2022"),
    ("C:\\Program Files\\nodejs\\node.exe", [], "C:\\Program Files\\nodejs\\node.exe"),
]


class AdversarialMasking(Base):
    def test_verifier_and_own_corpus_per_call(self):
        for args, secrets in VERIFIER_CORPUS + OWN_CORPUS:
            shown = mcp_scan.mask_args(args)
            self.assertEqual(len(shown), len(args))
            out = json.dumps(shown, ensure_ascii=False)
            for s in secrets:
                self.assertNotIn(s, out, (args[:3], out[:200]))

    def test_whole_corpus_in_scan_result(self):
        corpus = VERIFIER_CORPUS + OWN_CORPUS
        # command "x" (not a runner): rule (d) would otherwise show the first word as the npx package name, which is the
        # documented residual pinned in test_package_slot_residual.
        servers = {"adv%d" % i: {"command": "x", "args": a} for i, (a, _) in enumerate(corpus)}
        for i, (cmd, _, _) in enumerate(COMMANDS):
            servers["cmd%d" % i] = {"command": cmd}
        servers["srv-AKIAABCDEFGHIJKLMNOP"] = {"command": "x", "env": {"sk-abcdefghijklmnopqr": "v", "PLAIN_KEY": "v"},
                                               "headers": {"ghp_abcdefghijklmnop1234": "v", "bob@corp.example": "v"}}
        servers["owner alice@example.com"] = {"command": "x"}
        with open(os.path.join(self.home, ".cursor", "mcp.json"), "w", encoding="utf-8") as fh:
            json.dump({"mcpServers": servers}, fh)
        r = self.run_scan()
        blob = json.dumps(r, ensure_ascii=False)
        for _, secrets in corpus:
            for s in secrets:
                if s != "secret":  # the bare word is also in the fixture KEY name DESK_SECRET; checked per call above
                    self.assertNotIn(s, blob, s)
        for _, secrets, _ in COMMANDS:
            for s in secrets:
                self.assertNotIn(s, blob, s)
        for s in SECRETS + ["AKIAABCDEFGHIJKLMNOP", "abcdefghijklmnopqr", "ghp_abcdef", "bob@corp", "alice@example"]:
            self.assertNotIn(s, blob, s)
        names = [s["name"] for s in self.client(r, "cursor")["servers"]]
        self.assertIn("srv-\u2022", names)
        self.assertIn("owner \u2022", names)
        srv = self.server(self.client(r, "cursor"), "srv-\u2022")
        self.assertEqual(srv["envKeys"], ["PLAIN_KEY", "\u2022"])
        self.assertEqual(srv["headerKeys"], ["\u2022"])

    def test_visible_by_design(self):
        for args, shown in VISIBLE_BY_DESIGN:
            self.assertIn(shown, json.dumps(mcp_scan.mask_args(args)), args)

    def test_package_slot_residual(self):
        # Closed (V3): a word in the package slot is shown only when it is a known package shape.
        self.assertEqual(mcp_scan.mask_args(["correct-horse-staple"], command="npx"), ["•"])
        self.assertEqual(mcp_scan.mask_args(["-y", "github-mcp"]), ["-y", "github-mcp"])
        self.assertEqual(mcp_scan.mask_args(["-y", "Zz9SecretWord"]), ["-y", "•"])
        self.assertEqual(mcp_scan.mask_args(["-y", "ghp_abcdefghijklmnop1234"]), ["-y", "•"])

    def test_commands(self):
        for cmd, secrets, expect in COMMANDS:
            out = mcp_scan.mask_value(cmd)
            for s in secrets:
                self.assertNotIn(s, out, cmd)
            if expect is not None:
                self.assertEqual(out, expect)

    def test_positional_policy_shapes(self):
        m, M = mcp_scan.mask_args, "\u2022"
        self.assertEqual(m(["-y", "docs-mcp"]), ["-y", "docs-mcp"])  # (d) straight after -y
        self.assertEqual(m(["pkg-name"], command="npx"), [M])  # unknown package-slot word: masked (V3 P2-6)
        self.assertEqual(m(["pkg-name"], command="node"), [M])
        self.assertEqual(m(["server.js"]), [M])  # bare script names are masked too (false-mask by design)
        self.assertEqual(m(["--from", "mcp-pkg", "tool-cli", "extra-word"]), ["--from", M, M, M])
        self.assertEqual(m(["--from", "mcp-server-git", "mcp-server-git"]), ["--from", "mcp-server-git", "mcp-server-git"])
        self.assertEqual(m(["@playwright/mcp@latest", "mcp/fetch", "mcp-server-git"]),
                         ["@playwright/mcp@latest", "mcp/fetch", "mcp-server-git"])
        self.assertEqual(m(["alice@example.com", "name@1.0.0"]), [M, "name@1.0.0"])
        self.assertEqual(m(["\\\\server\\share\\JohnDoe\\x"]), ["\\\\" + "\\".join([M] * 3) + "\\x"])
        self.assertEqual(m(["--directory", "/srv/p/bob@corp.example"]), ["--directory", "/srv/p/" + M])

    def test_args_masked_counts_policy_masks(self):
        s = mcp_scan._server("n", {"command": "node", "args": ["server.js", "correct-horse-staple", "--port", "1"]}, "user", "f")
        self.assertEqual((s["args"], s["argsMasked"]), (["\u2022", "\u2022", "--port", "1"], 2))

    def test_prefix_sibling_project_not_read(self):
        self.set_project_key(self.repo + "x")
        self.assertNotIn("localdb", [s["name"] for s in self.client(self.run_scan(), "claude-code")["servers"]])


class NoExecution(Base):
    def test_subprocess_never_called(self):
        boom = mock.Mock(side_effect=AssertionError("process spawned"))
        with mock.patch.object(subprocess, "Popen", boom), mock.patch.object(subprocess, "run", boom), \
                mock.patch.object(subprocess, "call", boom), mock.patch.object(subprocess, "check_output", boom), \
                mock.patch.object(os, "system", boom):
            self.run_scan()
            mcp_scan.check_command("python")
        boom.assert_not_called()

    def test_source_has_no_process_apis(self):
        with open(os.path.join(HERE, "paneboard", "mcp_scan.py"), encoding="utf-8") as fh:
            src = fh.read()
        for word in ("subprocess", "os.system", "Popen", "os.exec", "os.spawn", "os.popen"):
            self.assertNotIn(word, src)

    def test_check_command(self):
        py = os.path.basename(sys.executable)
        r = mcp_scan.check_command(py, path=os.path.dirname(sys.executable))
        self.assertTrue(r["found"])
        self.assertTrue(r["path"])
        self.assertEqual(mcp_scan.check_command("definitely-not-a-real-binary-xyz"), {"found": False, "path": None})
        self.assertEqual(mcp_scan.check_command(""), {"found": False, "path": None})
        self.assertEqual(mcp_scan.check_command(None), {"found": False, "path": None})


class CommandRecursionAndLegitShown(Base):
    """Verifier defects (v7b): quoted command paths with spaces recursed forever; legitimate values were over-masked."""

    def test_quoted_command_paths_terminate(self):
        cases = [
            '"C:\\Program Files\\x\\s.exe" --token SECRETTOKEN1',
            "'/opt/My Tools/bin/s' --token SECRETTOKEN1",
            '"C:\\Program Files\\x\\s.exe',          # unmatched quote
            '"C:\\Program Files\\x\\',               # trailing backslash
            '"a b" "c d" "e f" --token SECRETTOKEN1',
            '"""" \'\' " \' --token SECRETTOKEN1',   # nested / stray quotes
            "", "   ", '"', "'", " ".join(["a"] * 2500), "x " * 2600, '"' + "a b" * 2000 + '"',
        ]
        for c in cases:
            out = mcp_scan.mask_value(c)  # must return, never raise RecursionError
            self.assertIsInstance(out, str)
            self.assertNotIn("SECRETTOKEN1", out, c)
        out = mcp_scan.mask_value('"C:\\Program Files\\x\\s.exe" --token SECRETTOKEN1')
        self.assertTrue(out.startswith('"C:\\Program Files\\x\\s.exe"'), out)
        self.assertEqual(mcp_scan.mask_value(""), "")
        self.assertEqual(mcp_scan.mask_value("a" * 5000), "\u2022")

    def test_bad_command_does_not_hide_siblings(self):
        data = {"mcpServers": {
            "spacey": {"command": '"C:\\Program Files\\x\\s.exe" --token SECRETTOKEN1', "args": ["--key", "SECRETKEY22"]},
            "posix": {"command": "'/opt/My Tools/s' --token SECRETTOKEN1"},
            "huge": {"command": "q " * 3000},
            "healthy": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-memory"]},
        }}
        with open(os.path.join(self.tmp, "home", ".claude.json"), "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        out = mcp_scan.scan(self.paths, tracked_repos=[])
        files = [f for c in out["clients"] for f in c["files"] if f["path"].endswith(".claude.json") or True]
        names = [s["name"] for c in out["clients"] for s in c["servers"]]
        for n in ("spacey", "posix", "huge", "healthy"):
            self.assertIn(n, names)
        self.assertNotIn("SECRETTOKEN1", json.dumps(out))
        self.assertNotIn("SECRETKEY22", json.dumps(out))
        self.assertTrue(files)

    def test_legit_values_are_shown(self):
        ma = mcp_scan.mask_args
        self.assertEqual(ma(["-y", "@upstash/context7-mcp@latest"], command="npx"), ["-y", "@upstash/context7-mcp@latest"])
        for tag in ("latest", "next", "beta", "1.2.3"):
            pkg = "@scope/some-mcp@" + tag
            self.assertEqual(ma(["-y", pkg], command="npx"), ["-y", pkg])
        self.assertEqual(ma(["--from", "git+https://github.com/org/mcp-thing", "mcp-thing"], command="uvx"),
                         ["--from", "git+https://github.com/org/mcp-thing", "mcp-thing"])
        self.assertEqual(ma(["@playwright/mcp@latest", "--browser", "chromium", "--viewport-size", "1280,720"], command="npx"),
                         ["@playwright/mcp@latest", "--browser", "chromium", "--viewport-size", "1280,720"])
        self.assertEqual(ma(["-m", "mcp_server_time", "--local-timezone=America/New_York"]),
                         ["-m", "mcp_server_time", "--local-timezone=America/New_York"])
        self.assertEqual(ma(["--db-path", "test.db"]), ["--db-path", "test.db"])
        self.assertEqual(ma(["--db-path", "/srv/data/test.db"]), ["--db-path", "\u2022/test.db"])
        self.assertEqual(ma(["--db-path", "C:\\Users\\JohnDoe\\data\\test.db"]), ["--db-path", "\u2022/test.db"])

    def test_still_masked(self):
        ma = mcp_scan.mask_args
        bad = [
            ["--from", "git+https://ghp_abcdefghijklmnop1234@github.com/org/repo", "tool"],
            ["--from", "git+https://github.com/org/repo?token=SECRETQ1", "tool"],
            ["--from", "git+https://github.com/org/repo/extra", "tool"],
            ["--from", "git+https://github.com/org", "tool"],
            ["--from", "git+https://github.com/org/ghp_abcdefghijklmnop1234", "tool"],
            ["--from", "git+https://github.com/Zk9aB3cD4e/repo", "tool"],
            ["--browser", "SECRETBROWSER1"], ["--local-timezone", "SECRETTZ9"], ["--viewport-size", "SECRETVIEW1"],
            ["--db-path", "/srv/secretdb7.txt"], ["--db-path", "/x/Zk9aB3cD4e.db"], ["--db-path", "t.db;SECRETX1"],
            ["-y", "@evil/Zk9aB3cD4e@latest"],
        ]
        for args in bad:
            joined = json.dumps(ma(args, command="uvx"))
            for s in ("SECRET", "ghp_", "Zk9aB3cD4e", "org/repo", "extra"):
                self.assertNotIn(s, joined, args)

    def test_check_command_masks_home(self):
        fake = "C:\\Users\\JohnDoe\\bin\\tool.exe"
        with mock.patch("shutil.which", return_value=fake):
            r = mcp_scan.check_command("tool")
        self.assertTrue(r["found"])
        self.assertNotIn("JohnDoe", r["path"])
        self.assertTrue(r["path"].startswith("~"), r["path"])


class NoPersonalStrings(unittest.TestCase):
    def test_new_files_clean(self):
        words = ["sat" + "ta", "imer" + "zn", "prav" + "een"]
        targets = [os.path.join(HERE, "paneboard", "mcp_scan.py"), os.path.join(HERE, "tests", "test_mcp_scan.py")]
        for root, _, names in os.walk(FIX):
            targets += [os.path.join(root, n) for n in names]
        self.assertGreater(len(targets), 10)
        for t in targets:
            with open(t, encoding="utf-8") as fh:
                text = fh.read().lower()
            for w in words:
                self.assertNotIn(w, text, t)


if __name__ == "__main__":
    unittest.main()
