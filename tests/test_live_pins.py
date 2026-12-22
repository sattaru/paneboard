"""Live view drag-to-pin: pure helpers run in node, plus static wiring checks."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = os.path.join(ROOT, "paneboard", "static", "index.html")


class LivePinsTest(unittest.TestCase):
    def _html(self):
        with open(HTML, encoding="utf-8") as fh:
            return fh.read()

    def test_static_wiring(self):
        html = self._html()
        for tok in (
            "paneboard.lvPins.v1",
            "LV_PIN_MAX=200",
            "LV_PIN_SCENES=['hub','synapse']",
            "id=\"lvPinReset\"",
            "data-lv=\"pinReset\"",
            "act==='pinReset'",
            "act==='unpin'",
            "toastUndo('Layout reset'",
            "setPointerCapture",
            "lvPinShiftHubNode(nd,",
            "pin:{sc:'hub'",
            "pin:{sc:'synapse'",
            "cv.addEventListener('touchmove'",
            "lvPinGlyph(",
        ):
            self.assertIn(tok, html)
        # the reset button is hidden until the scene has pins
        self.assertIn("#lvPinReset[hidden]{display:none}", html)
        # the pure block lives between its markers
        self.assertLess(html.index("/*PIN-PURE-START*/"), html.index("/*PIN-PURE-END*/"))

    def test_pure_helpers_in_node(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        html = self._html()
        pure = html[html.index("/*PIN-PURE-START*/"):html.index("/*PIN-PURE-END*/")]
        code = pure + r"""
const bad=[];const chk=(c,m)=>{if(!c)bad.push(m)};
const J=x=>JSON.stringify(x);
// parse: garbage in, empty out
['','null','[]','"x"','{','42','{"hub":[]}','{"hub":{"a":1}}','{"hub":{"a":{"dx":"3","dy":2}}}','{"hub":{"a":{"dx":null,"dy":2}}}','{"hub":{"":{"dx":1,"dy":2}}}','{"HUB":{"a":{"dx":1,"dy":2}}}']
  .forEach(t=>chk(lvPinCount(lvPinParse(t))===0,'rejects '+t));
chk(lvPinCount(lvPinParse('{"hub":{"a":{"dx":1e999,"dy":2}}}'))===0,'rejects Infinity');
// NaN cannot come from JSON, but the number guard must reject it
chk(lvPinNum(NaN)===null&&lvPinNum(Infinity)===null&&lvPinNum('3')===null,'num guard');
chk(lvPinNum(99999)===LV_PIN_LIM&&lvPinNum(-99999)===-LV_PIN_LIM,'num limit');
// a good value round-trips; zero nudge is dropped
let m=lvPinParse('{"hub":{"a":{"dx":5,"dy":-7},"z":{"dx":0,"dy":0}},"synapse":{"b":{"dx":1.5,"dy":2}}}');
chk(lvPinCount(m)===2&&m.hub.a.dx===5&&m.hub.a.dy===-7&&m.synapse.b.dx===1.5,'parse good');
chk(J(lvPinParse(lvPinSerialise(m)))===J(m),'round trip');
// prototype-ish keys are plain data, never touch Object.prototype
m=lvPinParse('{"hub":{"__proto__":{"dx":1,"dy":1},"constructor":{"dx":2,"dy":2}}}');
chk(({}).dx===undefined&&lvPinCount(m,'hub')===2,'proto keys harmless');
// cap enforced on parse and on set
const big={hub:{}};for(let i=0;i<500;i++)big.hub['r'+i]={dx:1,dy:1};
chk(lvPinCount(lvPinParse(J(big)))===LV_PIN_MAX,'parse cap '+lvPinCount(lvPinParse(J(big))));
m=Object.create(null);let ok=0;for(let i=0;i<LV_PIN_MAX+5;i++)if(lvPinSet(m,'hub','r'+i,1,1))ok++;
chk(ok===LV_PIN_MAX&&lvPinCount(m)===LV_PIN_MAX,'set cap');
chk(lvPinSet(m,'hub','r0',9,9)===true,'existing pin still editable at cap');
chk(lvPinSet(m,'hub','r1',0,0)===true&&lvPinCount(m)===LV_PIN_MAX-1,'zero nudge unpins');
chk(lvPinSet(m,'hub','',1,1)===false&&lvPinSet(m,'hub','x',NaN,1)===false,'set rejects bad input');
// prune stale ids
m=Object.create(null);lvPinSet(m,'hub','a',1,1);lvPinSet(m,'hub','b',2,2);lvPinSet(m,'synapse','b',3,3);
chk(lvPinPrune(m,'hub',['a'])===1&&!m.hub.b&&m.hub.a&&m.synapse.b,'prune only that scene');
chk(lvPinPrune(m,'hub',[])===1&&!m.hub,'prune empties the scene');
chk(lvPinPrune(m,'radar',['a'])===0,'prune missing scene');
// clamp keeps the node inside the canvas (top clears the title bar)
let c=lvPinClamp(9999,9999,100,100,800,500,24,48);
chk(100+c.dx===776&&100+c.dy===476,'clamp max');
c=lvPinClamp(-9999,-9999,100,100,800,500,24,48);
chk(100+c.dx===24&&100+c.dy===48,'clamp min');
c=lvPinClamp(10,-5,100,100,800,500,24,48);
chk(c.dx===10&&c.dy===-5,'clamp inside untouched');
// click vs drag
chk(!lvPinIsDrag(0,0)&&!lvPinIsDrag(4,100)&&lvPinIsDrag(4.1,10),'distance threshold');
chk(!lvPinIsDrag(1,900)&&lvPinIsDrag(2,300)&&!lvPinIsDrag(2,100),'hold threshold');
// offsets survive zoom: the same finger travel at 2x moves the node half as far in world units
const a=lvPinWorld(60,-30,1),b=lvPinWorld(60,-30,2);
chk(a.dx===60&&b.dx===30&&b.dy===-15,'world units');
chk(lvPinWorld(10,10,0).dx===10,'zero zoom guard');
// reset clears only the current scene
m=Object.create(null);lvPinSet(m,'hub','a',1,1);lvPinSet(m,'hub','b',1,1);lvPinSet(m,'synapse','a',1,1);
chk(lvPinClearScene(m,'hub')===2&&!m.hub&&lvPinCount(m,'synapse')===1,'reset only hub');
chk(lvPinClearScene(m,'hub')===0,'reset twice is a no-op');
// hub node shift moves node, label, leaves and anchors together
const nd={x:10,y:20,label:{x:1,y:2},leaves:[{x:5,y:6,anchor:{x:7,y:8}}]};
lvPinShiftHubNode(nd,3,-4);
chk(nd.x===13&&nd.y===16&&nd.label.x===4&&nd.label.y===-2&&nd.leaves[0].x===8&&nd.leaves[0].y===2&&nd.leaves[0].anchor.x===10&&nd.leaves[0].anchor.y===4,'shift unit');
console.log(JSON.stringify(bad));
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "t.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [], r.stdout)


if __name__ == "__main__":
    unittest.main()
