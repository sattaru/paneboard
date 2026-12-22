import os
import re
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(HERE, "paneboard", "static", "index.html"), encoding="utf-8", newline="") as _f:
    HTML = _f.read().replace("\r\n", "\n")


class AgyWaitingUiTests(unittest.TestCase):
    def test_detail_and_card_show_what_agy_waits_on_escaped(self):
        self.assertIn("row('Waiting for your OK',s.waitingOn?", HTML)
        self.assertIn("Waiting for your OK: '+esc(", HTML)
        self.assertRegex(HTML, r"Cannot|cannot answer agy prompts")


if __name__ == "__main__":
    unittest.main()
