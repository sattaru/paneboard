"""Audit tests for redact_patterns. All fixtures are fabricated and built from split pieces."""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from paneboard.redact_patterns import mask, secret_spans  # noqa: E402

R = "<R>"
J = "".join


def m(s):
    return mask(s, R)


GOOD = {
    "aws_akia": J(["AK", "IA", "Q" * 16]),
    "aws_asia": J(["AS", "IA", "Z" * 16]),
    "gh_classic": J(["gh", "p", "_", "x" * 36]),
    "gh_oauth": J(["gh", "o", "_", "y" * 36]),
    "gh_fine": J(["github", "_pat", "_", "a1" * 20]),
    "anthropic": J(["sk", "-ant-", "api03-", "b" * 40]),
    "openai": J(["sk", "-", "c" * 32]),
    "openai_proj": J(["sk", "-proj-", "d" * 40]),
    "slack_bot": J(["xo", "xb-", "1" * 11, "-", "e" * 12]),
    "slack_app": J(["xa", "pp-", "1-", "A" * 14, "-", "f" * 10]),
    "gitlab": J(["gl", "pat-", "g" * 20]),
    "google": J(["AI", "za", "h" * 35]),
    "hf": J(["h", "f", "_", "i" * 34]),
    "npm": J(["np", "m_", "j" * 36]),
    "stripe_sk": J(["sk", "_live_", "k" * 24]),
    "stripe_rk": J(["rk", "_live_", "l" * 24]),
    "stripe_wh": J(["wh", "sec_", "m" * 32]),
    "jwt": J(["ey", "Jhbgcioijiuzi1", ".", "ey", "Jzdwiioixmjm0", ".", "sig", "n" * 12]),
}


class TokenShapes(unittest.TestCase):
    def test_each_shape_masked(self):
        for name, tok in GOOD.items():
            with self.subTest(name):
                self.assertEqual(m("x " + tok + " y"), "x " + R + " y")

    def test_each_shape_masked_after_escaped_separator(self):
        for name, tok in GOOD.items():
            for esc in ("\\n", "\\t", "\\r"):
                with self.subTest(name=name, esc=esc):
                    self.assertEqual(m('"a' + esc + tok + esc + 'b"'), '"a' + esc + R + esc + 'b"')

    def test_pem_block(self):
        pem = J(["-----BEGIN RSA PRIV", "ATE KEY-----"]) + "\\nMIIEabc\\n" + J(["-----END RSA PRIV", "ATE KEY-----"])
        self.assertEqual(m("k: " + pem + " done"), "k: " + R + " done")
        self.assertEqual(m("-----BEGIN PUBLIC KEY----- abc"), "-----BEGIN PUBLIC KEY----- abc")

    def test_aws_secret_assignment(self):
        v = "wJalrXUtnFEMI/K7MDENG/bPxRfiCY" + "Z" * 10
        self.assertEqual(len(v), 40)
        self.assertEqual(m("aws_secret_access_key = " + v + " ok"), "aws_secret_access_key = " + R + " ok")
        self.assertEqual(m("AWS_SECRET_ACCESS_KEY=" + v), "AWS_SECRET_ACCESS_KEY=" + R)

    def test_bearer_and_authorization(self):
        v = "abc.DEF-123_xyz" * 2
        self.assertEqual(m("Authorization: Bearer " + v), "Authorization: Bearer " + R)
        self.assertEqual(m("curl -H 'authorization: bearer " + v + "'"), "curl -H 'authorization: bearer " + R + "'")
        self.assertEqual(m("a\\nBearer " + v + "\\nb"), "a\\nBearer " + R + "\\nb")
        self.assertEqual(m("Bearer short"), "Bearer short")

    def test_key_value_and_urls_keep_separators(self):
        self.assertEqual(m("https://h/p?user=bob&token=abc123def&x=1"), "https://h/p?user=bob&token=" + R + "&x=1")
        self.assertEqual(m("password=hunter22 next"), "password=" + R + " next")
        self.assertEqual(m("secret: abc12345"), "secret: " + R)
        self.assertEqual(m('{"a":"x\\npassword=hunter22\\nfoo"}'), '{"a":"x\\npassword=' + R + '\\nfoo"}')
        self.assertEqual(m("t\\ttoken=abc123def\\tz"), "t\\ttoken=" + R + "\\tz")
        self.assertEqual(m('{"password": "hunter22", "n": 1}'), '{"password": ' + R + ', "n": 1}')
        self.assertEqual(m('{"token":"abc123def456"}'), '{"token":' + R + '}')
        self.assertEqual(m('{"max_tokens": 4096, "ok": false}'), '{"max_tokens": 4096, "ok": false}')


class NotSecrets(unittest.TestCase):
    def test_identities_and_ids_untouched(self):
        for s in ("mail jane.doe@example.com now", "Jane Doe +1 415 555 0100", "user: jdoe",
                  "commit " + "a1b2c3d4e5" * 4 + " done", "id 123e4567-e89b-12d3-a456-426614174000"):
            with self.subTest(s):
                self.assertEqual(m(s), s)

    def test_lookalikes_untouched(self):
        for s in ("skin-care-routine-long-name", "task-abc-def-ghi-jkl-mno", "ghp_short", "AKIA alone",
                  "XAKIA" + "Q" * 16 + "Z", "hf_short", "mp3_" + "x" * 40,
                  "xapp-", "eyJ.abc", "np" + "m_short", "token: 4096", "api_key_found: false"):
            with self.subTest(s):
                self.assertEqual(m(s), s)

    def test_spans_api_unchanged(self):
        tok = GOOD["gh_classic"]
        self.assertEqual(secret_spans("a " + tok), [(2, 2 + len(tok))])
        self.assertEqual(mask("a " + tok + " b", R, start=2), R + " b")


class Perf(unittest.TestCase):
    def test_adversarial_inputs_fast(self):
        for s in ("a" * 200000, "sk-" * 70000, "\\n" * 100000, "password=" + "\\" * 100000, "Bearer " + "a" * 200000):
            t = time.time()
            m(s)
            self.assertLess(time.time() - t, 5.0, s[:12])  # linear in practice (~0.2 s); only a backtracking blow-up takes minutes


if __name__ == "__main__":
    unittest.main()
