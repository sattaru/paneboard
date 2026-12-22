"""Projects board: pure helpers (status, move, breakdown, pace, forecast) run in node."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = os.path.join(ROOT, "paneboard", "static", "index.html")


class ProjectsBoardPureTest(unittest.TestCase):
    def test_pure_helpers_in_node(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        with open(HTML, encoding="utf-8") as fh:
            html = fh.read()
        pure = html[html.index("/*PB-PURE-START*/"):html.index("/*PB-PURE-END*/")]
        code = pure + r"""
const bad=[];const chk=(c,m)=>{if(!c)bad.push(m)};
const T='2026-12-21';
// legacy tasks without status
chk(taskStatus({done:false})==='todo','legacy open -> todo');
chk(taskStatus({done:true})==='done','legacy done -> done');
chk(taskStatus({status:'doing',done:false})==='doing','explicit doing');
chk(taskStatus({status:'doing',done:true})==='done','done flag wins over stale status');
chk(taskStatus({status:'done',done:false})==='todo','stale done status without done flag -> todo');
chk(taskStatus({status:'bogus'})==='todo','unknown status -> todo');
// moves keep done/doneAt in step
const t={id:'a',project:'p',done:false,doneAt:null};
moveTask(t,'doing',T);
chk(t.status==='doing'&&t.done===false&&t.doneAt===null,'to doing');
moveTask(t,'done',T);
chk(t.status==='done'&&t.done===true&&t.doneAt===T,'to done sets flags');
moveTask(t,'review',T);
chk(t.status==='review'&&t.done===false&&t.doneAt===null,'out of done clears flags');
moveTask(t,'nope',T);
chk(t.status==='review','invalid status ignored');
// breakdown
chk(JSON.stringify(projBreakdown([],'p',T))===JSON.stringify({counts:{backlog:0,todo:0,doing:0,review:0,done:0},total:0,overdue:0,open:0,pct:0}),'empty project');
const ts=[
 {project:'p',done:false,due:'2026-12-20'},
 {project:'p',done:false,status:'doing',due:'2026-12-21'},
 {project:'p',done:false,status:'backlog'},
 {project:'p',done:true,doneAt:'2026-12-19',due:'2026-12-01'},
 {project:'q',done:false,due:'2020-01-01'}
];
const b=projBreakdown(ts,'p',T);
chk(b.total===4&&b.counts.todo===1&&b.counts.doing===1&&b.counts.backlog===1&&b.counts.done===1,'counts '+JSON.stringify(b));
chk(b.overdue===1,'overdue excludes done and today: '+b.overdue);
chk(b.pct===25&&b.open===3,'pct/open');
chk(projBreakdown([{project:'p',done:true},{project:'p',done:true}],'p',T).pct===100,'all done');
// pace
const pc=weeklyPace([
 {project:'p',done:true,doneAt:'2026-12-21'},
 {project:'p',done:true,doneAt:'2026-12-15'},
 {project:'p',done:true,doneAt:'2026-12-14'},
 {project:'p',done:true,doneAt:'2026-11-24'},
 {project:'p',done:true,doneAt:'2026-11-23'},
 {project:'p',done:true,doneAt:'2026-12-22'},
 {project:'q',done:true,doneAt:'2026-12-21'},
 {project:'p',done:false,doneAt:'2026-12-21'}
],'p',T);
chk(JSON.stringify(pc)==='[1,0,1,2]','pace '+JSON.stringify(pc));
chk(JSON.stringify(weeklyPace([],'p',T))==='[0,0,0,0]','pace empty');
// forecast
chk(forecast(10,0,T)===null,'zero pace -> null');
chk(forecast(0,0,T)===T,'nothing open -> today');
chk(forecast(7,7,T)==='2026-12-28','one week');
chk(forecast(3,2,T)==='2027-01-01','ceil(10.5)=11 days: '+forecast(3,2,T));
chk(forecast(14,7,'2026-12-30')==='2027-01-13','year rollover');
chk(forecast(4,undefined,T)===null,'undefined pace');
console.log(JSON.stringify(bad));
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "pb_pure.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [])


if __name__ == "__main__":
    unittest.main()
