"""Live view 'Hub & Spokes' scene: the pure layout helpers run in node."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = os.path.join(ROOT, "paneboard", "static", "index.html")


class LiveHubScenePureTest(unittest.TestCase):
    def _html(self):
        with open(HTML, encoding="utf-8") as fh:
            return fh.read()

    def test_scene_is_wired(self):
        html = self._html()
        for tok in (
            "b('hub','Hub &amp; Spokes')",
            "sc==='hub'",
            "id==='hub'",
            "lvScene()==='hub'",
            "function lvPaintHub(",
            "six scenes",
        ):
            self.assertIn(tok, html)
        self.assertNotIn("five scenes", html)

    def test_pure_layout_in_node(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        html = self._html()
        pure = html[html.index("/*HUB-PURE-START*/"):html.index("/*HUB-PURE-END*/")]
        code = pure + r"""
const bad=[];const chk=(c,m)=>{if(!c)bad.push(m)};
const mk=(n,leafN,heat)=>Array.from({length:n},(_,i)=>({name:'repo-'+i,heat:(heat&&heat(i))||'rest',leaves:Array.from({length:leafN(i)},(_,k)=>({label:'session number '+k,rank:k%4,src:{k}}))}));
const W=1000,H=640;
// empty data: only the hub, no nodes, no throw
let e=lvHubLayout([],W,H);
chk(e.nodes.length===0&&e.hub.r>0,'empty has only the hub');
// every repo gets a distinct angle, leaves never sit on the hub
[1,2,3,6,8,12,24,60].forEach(n=>{
  const L=lvHubLayout(mk(n,()=>5),W,H);
  chk(L.nodes.length===n,'node count '+n);
  const angs=new Set(L.nodes.map(x=>x.angle.toFixed(6)));
  chk(angs.size===n,'distinct angles for '+n);
  L.nodes.forEach(nd=>{
    chk(Math.hypot(nd.x-L.hub.x,nd.y-L.hub.y)>L.hub.r+nd.r,'node clear of hub '+n);
    nd.leaves.forEach(lf=>{
      chk(Math.hypot(lf.x-L.hub.x,lf.y-L.hub.y)>L.hub.r+4,'leaf clear of hub '+n);
      chk(lf.text.length<=24,'leaf label limit '+lf.text);
    });
    chk(nd.label.text.length<=18,'node label limit');
  });
});
// leaf cap with '+N more'
let L=lvHubLayout(mk(4,()=>9),W,H);
L.nodes.forEach(nd=>{
  chk(nd.leaves.length===4,'capped to 4: '+nd.leaves.length);
  const last=nd.leaves[nd.leaves.length-1];
  chk(last.more===6&&last.text==='+6 more','more leaf '+last.text+' '+last.more);
  chk(nd.leaves.filter(l=>l.more).length===1,'one more leaf');
});
L=lvHubLayout(mk(2,()=>3),W,H);
chk(L.nodes[0].leaves.length===3&&!L.nodes[0].leaves.some(l=>l.more),'under cap shows all');
chk(lvHubLayout(mk(30,()=>3),W,H).nodes[0].leaves.length===1,'crowded ring keeps 1 leaf');
// a very long name or label is clipped
L=lvHubLayout([{name:'x'.repeat(80),heat:'rest',leaves:[{label:'y'.repeat(200),rank:0,src:null}]}],W,H);
chk(L.nodes[0].label.text.length===18&&L.nodes[0].leaves[0].text.length===24,'long text clipped');
// filter / heat: matching nodes larger than the rest
chk(lvHubSize('need',true,6)>lvHubSize('work',true,6)&&lvHubSize('work',true,6)>lvHubSize('rest',true,6),'need>work>rest');
chk(lvHubSize('rest',false,6)>lvHubSize('rest',true,6),'rest shrinks only while something is hot');
L=lvHubLayout(mk(5,()=>1,i=>i===2?'need':'rest'),W,H);
chk(L.nodes[2].r>L.nodes[0].r,'matching node larger in layout');
// tiny canvas does not throw or produce NaN
L=lvHubLayout(mk(9,()=>4),320,240);
chk(L.nodes.every(nd=>isFinite(nd.x)&&isFinite(nd.y)&&nd.leaves.every(l=>isFinite(l.x)&&isFinite(l.y))),'finite on small canvas');
// detail tiers: active repos show more leaves than recent ones, old ones none; active repos spread around the ring
const tiered=mk(14,()=>8,i=>i<3?'work':'rest');
tiered.forEach((it,i)=>{it.tier=i<3?'active':i<7?'recent':'old'});
L=lvHubLayout(tiered,W,H);
chk(L.nodes[0].leaves.length>L.nodes[4].leaves.length,'active has more leaves than recent');
chk(L.nodes[4].leaves.length>=1&&L.nodes[4].leaves.length<=2,'recent keeps a couple');
chk(L.nodes[10].leaves.length===0,'old keeps none');
chk(new Set(L.nodes.map(x=>x.angle.toFixed(6))).size===14,'tiered angles distinct');
const aa=L.nodes.slice(0,3).map(x=>x.angle).sort((p,q)=>p-q);
chk(aa[1]-aa[0]>1&&aa[2]-aa[1]>1,'active spread apart: '+aa.join());
chk(L.nodes.every(nd=>nd.leaves.every(l=>Math.hypot(l.x-L.hub.x,l.y-L.hub.y)>L.hub.r+4)),'tiered leaves clear of hub');
console.log(JSON.stringify(bad));
"""
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [])


if __name__ == "__main__":
    unittest.main()
