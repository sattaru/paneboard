"""Secret shapes added in the one-list redaction move (server.redact -> redact_patterns.mask), plus memory /
worktree output redaction, error-text scrubbing, ics client hardening and kill-switch persistence errors.

Every fake secret is built from split pieces so the repository secret scan stays clean. Names and emails are
NOT secrets and must stay readable.
"""
import atexit
import os
import shutil
import sys
import tempfile
import time
import unittest
import urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

_TMP_DATA = tempfile.mkdtemp(prefix="paneboard-test-data-")
atexit.register(shutil.rmtree, _TMP_DATA, True)
os.environ.setdefault("PANEBOARD_DATA_DIR", _TMP_DATA)
from paneboard import ics, redact_patterns, safety  # noqa: E402
from paneboard import server  # noqa: E402

R = "[redacted]"
J = "".join


def m(s):
    return redact_patterns.mask(s, R)


# (name, text, secret part that must disappear)
POSITIVE = [
    ("hf", J(["token ", "h", "f_", "A1b2" * 9]), J(["h", "f_", "A1b2" * 9])),
    ("xapp", J(["xa", "pp-", "1-", "A0B1C2D3E4F5", "-", "9" * 12]), J(["xa", "pp-", "1-", "A0B1C2D3E4F5"])),
    ("glpat", J(["gl", "pat-", "q" * 20]), J(["gl", "pat-", "q" * 20])),
    ("npm", J(["np", "m_", "r" * 36]), J(["np", "m_", "r" * 36])),
    ("pypi", J(["py", "pi-", "AgEIcHlwaS5vcmc", "s" * 20]), J(["py", "pi-", "AgEIcHlwaS5vcmc"])),
    ("whsec", J(["wh", "sec_", "t" * 32]), J(["wh", "sec_", "t" * 32])),
    ("url_pw", J(["postgres://app:", "Pa55", "word9@db.local:5432/x"]), J(["Pa55", "word9"])),
    ("url_pw_empty_user", J(["redis://:", "s3cr", "etRedis@cache:6379"]), J(["s3cr", "etRedis"])),
    ("auth_basic", J(["Authorization: Basic ", "dXNlcjpw", "YXNzd29yZA=="]), J(["dXNlcjpw", "YXNzd29yZA=="])),
    ("auth_token", J(["authorization: token ", "abcd", "ef0123456789"]), J(["abcd", "ef0123456789"])),
    ("flag_password", J(["mytool --password ", "Hun", "ter2xyz"]), J(["Hun", "ter2xyz"])),
    ("flag_token_eq", J(["mytool --token=", "tok", "VAL12345"]), J(["tok", "VAL12345"])),
    ("flag_api_key", J(["mytool --api-key ", "key", "VAL12345"]), J(["key", "VAL12345"])),
    ("flag_access_token", J(["gh --access-token ", "acc", "VAL12345"]), J(["acc", "VAL12345"])),
    ("flag_private_key", J(["tool --private-key=", "MIIEvQIB", "ADANBgkqhkiG"]), J(["MIIEvQIB", "ADANBgkqhkiG"])),
    ("curl_u", J(["curl -s -u alice:", "S3cret", "Pass https://api.example/x"]), J(["S3cret", "Pass"])),
    ("curl_user_eq", J(["curl --user=alice:", "S3cret", "Pass https://api.example/x"]), J(["S3cret", "Pass"])),
    ("atlassian", J(["ATA", "TT3", "xFfGF0", "u" * 40]), J(["ATA", "TT3", "xFfGF0"])),
    ("curl_u_quoted_space", J(['curl -u "admin:', "pa ", 'ss99" https://api.example/x']), J(["pa ", "ss99"])),
    ("curl_u_single_quoted", J(["curl --user='admin:", "my se", "cret' https://x"]), J(["my se", "cret"])),
    ("azure_account_key", J(["DefaultEndpointsProtocol=https;AccountName=demo;Account", "Key=", "Zm9vYmFy" * 8, "==;"]),
     J(["Zm9vYmFy" * 8])),
    ("sendgrid", J(["key ", "S", "G.", "a1B2c3D4e5F6g7H8i9J0kL", ".", "m1N2o3P4q5R6s7T8u9V0w1X2y3Z4a5B6c7D8e9F0g1H"]),
     J(["a1B2c3D4e5F6g7H8i9J0kL", ".", "m1N2o3P4q5R6s7T8u9V0w1X2y3Z4a5B6c7D8e9F0g1H"])),
    ("slack_webhook", J(["https://hooks.", "slack.com/services/", "T0ABC1234", "/", "B0DEF5678", "/", "aB3dE6gH9jK2mN5pQ8sT1vW4"]),
     J(["T0ABC1234", "/", "B0DEF5678", "/", "aB3dE6gH9jK2mN5pQ8sT1vW4"])),
    ("do_pat", J(["export DO=", "do", "p_v1_", "0a1b2c3d" * 8]), J(["do", "p_v1_", "0a1b2c3d" * 8])),
    ("do_oauth", J(["do", "o_v1_", "f9e8d7c6" * 8]), J(["do", "o_v1_", "f9e8d7c6" * 8])),
    ("grafana_sa", J(["gl", "sa_", "Q" * 16, "w" * 16, "_", "0a1b2c3d"]), J(["gl", "sa_", "Q" * 16, "w" * 16])),
    ("pgp_block", J(["-----BEGIN PGP ", "PRIVATE KEY BLOCK-----\n", "lQOYBF", "v" * 30,
                     "\n-----END PGP ", "PRIVATE KEY BLOCK-----"]), J(["lQOYBF", "v" * 30])),
]

# look-alikes that must NOT be masked (whole text stays)
NEGATIVE = [
    "the hf_ prefix is Hugging Face",
    "chf_abc and shf_xyz are not tokens",
    "a glpat- prefix alone",
    "npm_config_cache=/tmp/npm",
    "pip install pypi-simple",
    "webhook secret goes in whsec_ (short)",
    "http://localhost:8080/path and https://example.com:443/x",
    "ssh://git@github.com/owner/repo.git",
    "mailto:someone@example.com",
    "Authorization header is missing",
    "--password-file ./pw.txt",
    "--private-key ~/.ssh/id_ed25519",
    "--private-key ./keys/deploy.pem",
    "curl -u alice https://api.example/x",
    "curl -o out.txt https://example.com/a:b@c",
    "ATATT3 is a token prefix",
    "-----BEGIN PGP PUBLIC KEY BLOCK-----",
    "-----BEGIN PGP SIGNATURE-----",
    "contact jane.doe@example.com or Jane Doe",
    "max_tokens=4096 tokens: 1234",
    "PWD=/c/Repo/app",
    'curl -u "alice" https://api.example/x',
    "AccountKey is set in the portal",
    "AccountKey=short",
    J(["S", "G.too.short"]),
    J(["S", "G.", "a" * 21, ".", "b" * 43]),
    "https://hooks.slack.com/services/ is the base URL",
    J(["https://hooks.", "slack.com/services/T123/B456/short"]),
    J(["do", "p_v1_", "notHex" * 11]),
    J(["do", "p_v1_", "0a1b" * 15]),
    J(["gl", "sa_", "Q" * 31, "_", "0a1b2c3d"]),
    J(["gl", "sa_", "Q" * 32, "_", "zzzz0000"]),
    "the glsa_ prefix marks a Grafana token",
]


class NewShapes(unittest.TestCase):
    def test_positive_masked(self):
        for name, text, secret in POSITIVE:
            out = m(text)
            self.assertNotIn(secret, out, name)
            self.assertIn(R, out, name)

    def test_negative_look_alikes_untouched(self):
        for text in NEGATIVE:
            self.assertEqual(m(text), text, text)

    def test_key_names_and_users_stay_visible(self):
        self.assertTrue(m(POSITIVE[[p[0] for p in POSITIVE].index("curl_u")][1]).startswith("curl -s -u alice:"))
        self.assertTrue(m(J(["redis://:", "s3cr", "etRedis@cache"])).startswith("redis://:"))
        self.assertTrue(m(J(["gh --access-token ", "acc", "VAL12345"])).startswith("gh --access-token "))

    def test_streaming_prefixes_know_new_shapes(self):
        self.assertTrue(redact_patterns.SECRET_PREFIX.search(J(["x ", "ATA", "TT3"])))
        for lead in ("--access-token ", "--private-key "):
            self.assertTrue(redact_patterns.SECRET_LEAD.search("tool " + lead), lead)

    def test_new_shapes_keep_names_visible(self):
        self.assertTrue(m(J(['curl -u "admin:', 'pa ss" x'])).startswith('curl -u "admin:'))
        self.assertIn("AccountName=demo;AccountKey=", m(J(["AccountName=demo;Account", "Key=", "Zm9vYmFy" * 8])))
        self.assertIn("hooks.slack.com/services/", m(J(["https://hooks.", "slack.com/services/", "T0ABC1234/B0DEF5678/",
                                                       "aB3dE6gH9jK2mN5pQ8sT1vW4"])))

    def test_streaming_prefixes_know_newest_shapes(self):
        for t in (J(["x ", "S", "G."]), J(["x ", "do", "p_v1_"]), J(["x ", "gl", "sa_"])):
            self.assertTrue(redact_patterns.SECRET_PREFIX.search(t), t)

    def test_new_patterns_stay_fast_on_adversarial_input(self):
        n = 100000
        cases = (
            'curl -u "' + "a" * n, "curl -u '" + "a" * n, "curl " + '-u "x:' * (n // 6),
            ("curl " + '-u "' * 30 + "x") * (n // 100),
            "AccountKey=" * (n // 11), "AccountKey=" + "A" * n,
            J(["S", "G."]) * (n // 3), J(["S", "G.", "a" * 22, "."]) * (n // 30), J(["S", "G.", "a" * n]),
            J(["do", "p_v1_"]) * (n // 7), J(["do", "p_v1_", "a" * n]),
            J(["gl", "sa_"]) * (n // 5), J(["gl", "sa_", "a" * n]),
            "hooks.slack.com/services/T" * (n // 26), "hooks.slack.com/services/T" + "A" * n,
            J(["hooks.slack.com/services/T", "A" * 10, "/B"]) * (n // 40),
        )
        # Each NEW pattern alone must scan 100k adversarial chars in < 0.2 s (the whole list is ~30 linear scans).
        marks = ("SG\\.", "do[opr]_v1_", "glsa_", "hooks\\.slack", "AccountKey", "(\\\"[^:", "('[^:")
        new_rx = [rx for rx, _ in redact_patterns.SECRET_RES if any(k in rx.pattern for k in marks)]
        self.assertEqual(len(new_rx), 7)
        for rx in new_rx:
            for s in cases:
                t = time.thread_time()
                list(rx.finditer(s))
                self.assertLess(time.thread_time() - t, 0.2, (rx.pattern[:40], s[:40]))

    def test_curl_pattern_is_linear(self):
        for s in ("curl " + ("-x " * 20000), "curl " * 40000):
            t = time.thread_time()
            m(s)
            self.assertLess(time.thread_time() - t, 2.0)


class ServerUsesOneList(unittest.TestCase):
    def test_duplicate_lists_gone(self):
        self.assertFalse(hasattr(server, "REDACTIONS"))
        self.assertFalse(hasattr(server, "KV_SECRET"))

    def test_redact_matches_redact_patterns(self):
        for _name, text, _secret in POSITIVE:
            self.assertEqual(server.redact(text), redact_patterns.mask(text, R))
        for text in NEGATIVE:
            self.assertEqual(server.redact(text), text)
        self.assertEqual(server.redact(""), "")
        self.assertEqual(server.redact(None), "")

    def test_safe_text_redacts_then_clips(self):
        tok = J(["gh", "p_", "Z" * 36])
        out = server.safe_text("deploy with " + tok + " now", 400)
        self.assertNotIn(tok, out)
        self.assertIn(R, out)


class MemoryAndWorktreeOutput(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pb-redact-gaps-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_scan_memory_masks_title_hook_and_open_lines(self):
        tok = J(["gl", "pat-", "w" * 22])
        pw = J(["Pa", "ss", "word77"])
        with open(os.path.join(self.tmp, "MEMORY.md"), "w", encoding="utf-8") as fh:
            fh.write("- [Deploy key %s blocked](note.md) - TODO rotate password=%s\n" % (tok, pw))
        with open(os.path.join(self.tmp, "note.md"), "w", encoding="utf-8") as fh:
            fh.write("---\ntype: project\n---\nStill OPEN:\n- rotate %s owner jane.doe@example.com\n" % tok)
        with mock.patch.object(server, "MEMORY_DIR", self.tmp):
            res = server.scan_memory()
        blob = repr(res)
        self.assertTrue(res["items"], res)
        self.assertNotIn(tok, blob)
        self.assertNotIn(pw, blob)
        self.assertIn("jane.doe@example.com", blob)  # emails stay searchable

    def test_inspect_masks_last_subject(self):
        tok = J(["sk", "-ant-", "api03-", "k" * 30])
        os.makedirs(os.path.join(self.tmp, "wt"))
        replies = {"status": (0, "# branch.ab +0 -0"),
                   "log": (0, "fix: rotate %s for Jane Doe\x1f2 hours ago\x1f1700000000" % tok)}

        def fake_git(path, *args):
            return replies.get(args[0], (1, ""))
        with mock.patch.object(server, "git", fake_git):
            item = server.inspect("repo", {"worktree": os.path.join(self.tmp, "wt"), "branch": "refs/heads/x"}, False)
        self.assertNotIn(tok, item["lastSubject"])
        self.assertIn("Jane Doe", item["lastSubject"])

    def test_inspect_error_text_is_masked(self):
        tok = J(["gh", "p_", "E" * 36])
        os.makedirs(os.path.join(self.tmp, "wt"))
        with mock.patch.object(server, "git", side_effect=RuntimeError("boom " + tok)):
            item = server.inspect("repo", {"worktree": os.path.join(self.tmp, "wt")}, False)
        self.assertNotIn(tok, item["error"])


class ErrorText(unittest.TestCase):
    def test_build_error_has_type_but_no_message(self):
        secret_path = os.path.join(self.id(), "private", "dir")

        def boom():
            raise FileNotFoundError(secret_path)
        logged = []
        with mock.patch.object(server, "scan_obsidian", boom), \
                mock.patch.object(server, "scan_memory", lambda: {"items": []}), \
                mock.patch.object(server, "scan_worktrees", lambda: {"items": []}), \
                mock.patch.object(server, "log", logged.append):
            out = server.build()
        self.assertIn("FileNotFoundError", out["obsidian"]["error"])
        self.assertNotIn(secret_path, out["obsidian"]["error"])
        self.assertTrue(any(secret_path in x for x in logged))  # the detail goes to the local log

    def test_error_text_log_is_scrubbed(self):
        tok = J(["gh", "p_", "L" * 36])
        logged = []
        with mock.patch.object(server, "log", logged.append):
            msg = server._error_text("Thing", ValueError("bad " + tok))
        self.assertNotIn(tok, msg)
        self.assertNotIn(tok, "".join(logged))


class IcsClient(unittest.TestCase):
    def test_default_opener_ignores_env_proxies(self):
        built = []
        real = urllib.request.build_opener

        def spy(*handlers):
            built.append(handlers)
            raise ics.FeedError("network", "stop here")
        with mock.patch.object(ics, "_check_dns", lambda h: None), \
                mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9"}), \
                mock.patch.object(urllib.request, "build_opener", spy):
            with self.assertRaises(ics.FeedError):
                ics.fetch_ics("https://calendar.google.com/calendar/ical/x/basic.ics")
        self.assertTrue(built)
        proxies = [h for h in built[0] if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual(len(proxies), 1)
        self.assertEqual(proxies[0].proxies, {})
        self.assertIs(real, urllib.request.build_opener)

    def test_redirect_follows_the_normalized_url(self):
        seen = {}

        def parent(self, req, fp, code, msg, headers, newurl):
            seen["url"] = newurl
            return None
        h = ics._Redirects()
        with mock.patch.object(ics, "_check_dns", lambda host: None), \
                mock.patch.object(urllib.request.HTTPRedirectHandler, "redirect_request", parent):
            h.redirect_request(None, None, 302, "Found", {}, "webcal://CALENDAR.google.com/calendar/ical/x/basic.ics#frag")
        self.assertEqual(seen["url"], "https://calendar.google.com/calendar/ical/x/basic.ics")

    def test_redirect_to_blocked_host_refused(self):
        h = ics._Redirects()
        with self.assertRaises(ics.FeedError):
            h.redirect_request(None, None, 302, "Found", {}, "https://evil.example/x.ics")


class KillSwitchPersistErrors(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pb-ks-")
        self._acl = safety.RESTRICT_KEY_ACL
        safety.RESTRICT_KEY_ACL = False

    def tearDown(self):
        safety.RESTRICT_KEY_ACL = self._acl
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_save_error_is_surfaced_but_trip_still_works(self):
        ks = safety.KillSwitch(persist_path=os.path.join(self.tmp, "ks.json"))
        fired = []
        ks.add_listener(fired.append)
        with mock.patch.object(safety, "_atomic_write_private", side_effect=PermissionError("denied")), \
                mock.patch.object(safety, "_warn") as warn:
            ks.trip("test")
        self.assertTrue(ks.is_tripped())
        self.assertEqual(fired, ["test"])
        self.assertIn("could not be saved", ks.state()["persistError"])
        self.assertEqual(ks.persist_error(), ks.state()["persistError"])
        warn.assert_called_once()

    def test_clean_state_has_no_error_key(self):
        ks = safety.KillSwitch(persist_path=os.path.join(self.tmp, "ks.json"))
        ks.trip("x")
        self.assertNotIn("persistError", ks.state())
        ks.reset()
        self.assertEqual(ks.state(), {"tripped": False, "reason": None, "since": None})

    def test_audit_atomic_write_fsyncs(self):
        log = safety.AuditLog(os.path.join(self.tmp, "a.jsonl"))
        calls = []
        real = os.fsync

        def spy(fd):
            calls.append(fd)
            return real(fd)
        with mock.patch.object(safety.os, "fsync", spy):
            log._atomic_write(os.path.join(self.tmp, "head.json"), b"{}")
        self.assertTrue(calls)


if __name__ == "__main__":
    unittest.main()
