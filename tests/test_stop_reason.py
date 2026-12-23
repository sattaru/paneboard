import os
import sys
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from paneboard.stop_reason import classify  # noqa: E402


class StopReasonTest(unittest.TestCase):
    def key(self, text):
        r = classify(text)
        return r["reason"] if r else None

    def test_each_reason(self):
        cases = {
            "API Error: 429 Too Many Requests": "rate_limited",
            "529 overloaded_error": "rate_limited",
            "You hit the rate limit": "rate_limited",
            "HTTP 401 Unauthorized": "login_expired",
            "Invalid API key provided": "login_expired",
            "status 403": "login_expired",
            "Error 402: credit balance is too low": "quota",
            "Usage limit reached for this plan": "quota",
            "prompt is too long: context length exceeded": "context_full",
            "API Error 503 service unavailable": "provider_error",
            "500 Internal Server Error": "provider_error",
            "read ECONNRESET": "network",
            "connect ETIMEDOUT 10.0.0.1:443": "network",
        }
        for text, want in cases.items():
            self.assertEqual(self.key(text), want, text)

    def test_labels(self):
        self.assertEqual(classify("429")["label"], "Rate limited, retry later")
        self.assertEqual(classify("ETIMEDOUT")["label"], "Network problem")

    def test_no_match_for_embedded_numbers(self):
        for text in ("commit c429f4b merged", "took 1500ms", "used 402913 tokens",
                     "exit status 4030", "upgraded to v1.5.0", "4290 rows", "build 5030x", "version 2.4.29"):
            self.assertIsNone(classify(text), text)

    def test_empty_and_bad_input(self):
        for bad in ("", None, 42, "All done, tests pass."):
            self.assertIsNone(classify(bad))

    def test_only_last_4000_chars_and_specific_first(self):
        self.assertIsNone(classify("429 rate limit" + "x" * 4500))
        self.assertEqual(self.key("context length exceeded after 429"), "context_full")


if __name__ == "__main__":
    unittest.main()


class ReplyGuardTests(unittest.TestCase):
    def test_long_normal_answer_is_not_a_failure(self):
        from paneboard import live
        talk = "I fixed the rate limit handling and the 429 retry path. " * 20
        self.assertIsNone(live.stop_reason_for("dormant", {"last": "reply", "text": talk}))

    def test_short_error_reply_is_a_failure(self):
        from paneboard import live
        self.assertEqual(live.stop_reason_for("dormant", {"last": "reply", "text": "API Error: 429 rate limit exceeded"}), "Rate limited, retry later")

    def test_failed_tool_result_still_classified(self):
        from paneboard import live
        self.assertEqual(live.stop_reason_for("dormant", {"last": "tool_result", "err": "connect ECONNRESET"}), "Network problem")
