"""Live view Metro scene: rows that share a name (a long folder is split) get numbered labels."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = os.path.join(ROOT, "paneboard", "static", "index.html")


def _run(expr):
    with open(HTML, encoding="utf-8") as fh:
        html = fh.read().replace("\r\n", "\n")
    start = html.index("function lvMetroSplit(line){")
    end = html.index("/*HUB-PURE-START*/")
    code = (html[start:end] + "\nconst lvActiveCommit=()=>false,lvWorkingAgentCount=()=>0;\n"
            "console.log(JSON.stringify(" + expr + "));")
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "m.js")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(code)
        out = subprocess.run(["node", p], capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class MetroLabelTests(unittest.TestCase):
    def test_one_long_folder_becomes_numbered_rows(self):
        repos = "Array.from({length:30},(_,i)=>({name:'r'+i,git:{folder:'Repo'},need:0}))"
        # a second folder so the folder grouping applies
        repos = repos[:-1] + ").concat([{name:'x',git:{folder:'Other'},need:0},{name:'y',git:{folder:'Other'},need:0}])"
        rows = _run("lvMetroLines(" + repos + ").map(l=>[l.name,l.part||0,l.parts||0,l.items.length])")
        repo_rows = [r for r in rows if r[0] == "Repo"]
        self.assertEqual([(r[1], r[2]) for r in repo_rows], [(1, 3), (2, 3), (3, 3)])
        self.assertEqual(sum(r[3] for r in repo_rows), 30)
        other = [r for r in rows if r[0] == "Other"]
        self.assertEqual([(r[1], r[2]) for r in other], [(0, 0)])  # a single row stays unnumbered

    def test_quiet_split_rows_are_numbered_too(self):
        repos = "Array.from({length:8},(_,i)=>({name:'q'+i,need:0}))"
        rows = _run("lvMetroLines(" + repos + ").map(l=>[l.name,l.part||0,l.parts||0])")
        self.assertEqual(rows, [["Quiet", 1, 2], ["Quiet", 2, 2]])


if __name__ == "__main__":
    unittest.main()
