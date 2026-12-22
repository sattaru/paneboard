"""Help & features page (#/help): the HELP_ITEMS data must match the real routes and keyboard code."""
import json
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML_PATH = os.path.join(ROOT, "paneboard", "static", "index.html")
with open(HTML_PATH, encoding="utf-8") as fh:
    HTML = fh.read()

# Routes that need no help card. Empty on purpose: every route has one.
EXCLUDED_ROUTES = set()
BLOCKED_WORDS = ["revolutionary", "seamless", "cutting-edge", "game-changing", "powerful", "blazing",
                 "effortless", "best-in-class", "world-class", "supercharge", "unleash", "leverage"]


def _items():
    start = HTML.index("const HELP_ITEMS=[")
    end = HTML.index("\n];", start)
    body = HTML[start + len("const HELP_ITEMS="):end + 2]
    # The array is written as JS object literals; quote bare keys and convert to JSON.
    body = re.sub(r"(?m)(\{|,)(kind|id|route|title|needs|note|text|keys|handler):", r'\1"\2":', body)
    out = []
    for m in re.finditer(r"\{.*\}(?=,?\r?\n|\r?\n?\])", body):
        line = m.group(0)
        line = re.sub(r":'((?:[^'\\]|\\.)*)'", lambda k: ":" + json.dumps(k.group(1).replace("\\'", "'")), line)
        out.append(json.loads(line))
    return out


def _routes():
    first = re.search(r"const ROUTES=\{(.*?)\};", HTML).group(1)
    keys = set(re.findall(r"([\w-]+):\['[^']+',\w+,'\w+'\]", first))
    for a, b in re.findall(r"ROUTES(?:\.(\w+)|\['([\w-]+)'\])=\[", HTML):
        keys.add(a or b)
    return keys


class HelpPageTest(unittest.TestCase):
    def test_items_parse(self):
        items = _items()
        self.assertGreater(len(items), 25)
        ids = [i["id"] for i in items]
        self.assertEqual(len(ids), len(set(ids)), "duplicate ids")

    def test_every_route_has_a_page_card(self):
        pages = {i["route"] for i in _items() if i["kind"] == "page"}
        missing = _routes() - pages - EXCLUDED_ROUTES
        self.assertFalse(missing, "routes without a help card: %s" % sorted(missing))

    def test_open_links_point_to_existing_routes(self):
        routes = _routes()
        for i in _items():
            if i["kind"] == "page":
                self.assertIn(i["route"], routes, i["id"])
                self.assertIn(i["needs"], ("offline", "server", "mixed"), i["id"])

    def test_help_route_is_in_the_sidebar_footer(self):
        self.assertIn("ROUTES.help=['Help & features',vHelp,'help']", HTML)
        self.assertIn("const NAV_FOOT=['settings','help'];", HTML)
        self.assertIn("if(r==='help')return", HTML)
        self.assertIn(" help:'<circle", HTML)

    def test_every_shortcut_has_a_handler_in_the_code(self):
        start = HTML.index("const HELP_ITEMS=[")
        rest = HTML[:start] + HTML[HTML.index("\n];", start):]
        keys = [i for i in _items() if i["kind"] == "key"]
        self.assertGreaterEqual(len(keys), 8)
        for i in keys:
            self.assertTrue(i.get("handler"), i["id"])
            self.assertIn(i["handler"], rest, "no handler for %s" % i["id"])

    def test_no_blocked_words(self):
        text = " ".join(" ".join(str(v) for v in i.values()) for i in _items()).lower()
        for w in BLOCKED_WORDS:
            self.assertNotIn(w, text)

    def test_rendering_escapes_and_search_is_labelled(self):
        self.assertIn('<label for="hpQ">Search help</label>', HTML)
        block = HTML[HTML.index("function helpCard("):HTML.index("ROUTES.help=")]
        self.assertNotIn("innerHTML=it.", block)
        self.assertNotRegex(block, r"\+it\.(title|text|keys|note|route)\+")

    def test_readme_lists_the_page(self):
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as fh:
            self.assertIn("| Help & features |", fh.read())


if __name__ == "__main__":
    unittest.main()
