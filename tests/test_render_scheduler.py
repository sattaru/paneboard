"""Structure checks for the Insights render coalescing (no browser needed)."""
import os
import re
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = open(os.path.join(HERE, "paneboard", "static", "index.html"), encoding="utf-8").read()


class RenderScheduler(unittest.TestCase):
    def test_scheduler_exists_and_render_cancels_pending(self):
        self.assertRegex(SRC, r"function renderSoon\(\)\{if\(renderT\)return;renderT=setTimeout")
        m = re.search(r"function render\(keepFocus\)\{\s*if\(renderT\)\{clearTimeout\(renderT\)", SRC)
        self.assertIsNotNone(m, "render() must cancel a pending coalesced render")

    def test_insights_fetches_do_not_render_directly(self):
        # the three Insights fetch completions (Claude, agy, repo) share one rebuild
        done = re.findall(r"\.finally\(\(\)=>\{clearTimeout\(to\);if\(seq===(\w+)\.seq\)\{\1\.loading=false;if\(route\(\)==='insights'\)(\w+)\(\)\}\}\)", SRC)
        self.assertEqual(len(done), 2, "insFetch and insLoad completions")
        for _, fn in done:
            self.assertEqual(fn, "renderSoon")


if __name__ == "__main__":
    unittest.main()
