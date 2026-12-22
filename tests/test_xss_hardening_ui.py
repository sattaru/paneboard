"""Stored DOM XSS hardening (review item 1.1): core state validators run in node, plus static sink checks."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML_PATH = os.path.join(ROOT, "paneboard", "static", "index.html")
with open(HTML_PATH, encoding="utf-8") as fh:
    HTML = fh.read()


def pure():
    return HTML[HTML.index("/*XSS-PURE-START*/"):HTML.index("/*XSS-PURE-END*/")]


class XssStaticTest(unittest.TestCase):
    def test_normalize_runs_core_cleaner(self):
        n = HTML[HTML.index("function normalize(s){"):]
        n = n[:n.index("\n")]
        self.assertIn("pbCleanCore(s);", n)
        # the pure block sits before normalize and uses hoisted function declarations only
        self.assertLess(HTML.index("/*XSS-PURE-END*/"), HTML.index("function normalize(s){"))
        self.assertNotRegex(pure(), r"(?m)^(const|let|var) ")

    def test_donut_and_user_card_escape(self):
        self.assertIn("aria-label=\"Tasks by project: '+esc(rawTot?counts.map(", HTML)
        self.assertIn("stroke=\"'+esc(x.p.color)+'\"", HTML)
        self.assertIn("style=\"--c:'+esc(x.p.color)+'\"", HTML)
        self.assertNotIn("'+x.p.color+'", HTML)
        self.assertIn("'+esc(initials(S.user.name||'?'))+'", HTML)

    def test_no_raw_id_or_colour_sinks(self):
        for raw in ("'+p.id+'", "'+t.id+'", "'+p.color+'", "'+nx.id+'", "'+i.line+'"):
            self.assertNotIn(raw, HTML, raw)
        self.assertNotIn("t.priority[0]", HTML)
        self.assertIn("'<div class=\"ev '+esc(e.kind)+'\"", HTML)

    def test_dynamic_selectors_use_css_escape(self):
        # every [attr="'+x+'"] selector built from a variable goes through CSS.escape
        for m in re.finditer(r"\[data-[a-z-]+=\"'\+([^+]+)\+'\"\]", HTML):
            arg = m.group(1)
            if arg.startswith("(add?"):
                continue  # constant ternary of two literal action names
            self.assertTrue(arg.startswith("CSS.escape("), m.group(0))

    def test_session_hrefs_encode_id(self):
        ss = HTML[HTML.index("function ssHref(s){"):HTML.index("function ssFilter(")]
        self.assertNotIn("+s.id", ss.replace("encodeURIComponent(s.id)", ""))
        lv = HTML[HTML.index("function lvHref(s){"):]
        lv = lv[:lv.index("\n")]
        self.assertEqual(lv.count("encodeURIComponent(s.id)"), 2)

    def test_checkouts_line_has_no_empty_parens(self):
        self.assertIn("return meta?c.name+' ('+meta+')':c.name", HTML)
        self.assertNotIn("c.name+' ('+[c.branch", HTML)

    def test_busy_messages(self):
        self.assertIn("Another preview is running, try again in a moment", HTML)
        self.assertIn("Please wait a few seconds and try again", HTML)
        w = HTML[HTML.index("function wrAdd(){"):HTML.index("function wrAddNow(")]
        # a busy preview stops before the direct add
        self.assertLess(w.index("r.status===429"), w.index("wrAddNow(t)"))
        self.assertIn("WR.err=pbBusyMsg(r,'preview')||", HTML)
        self.assertIn("const msg=pbBusyMsg(r,'wait')||", HTML)
        self.assertIn("RA.err=pbBusyMsg(r,'wait')||", HTML)

    def test_contrast_overrides_use_existing_vars(self):
        self.assertIn(':root[data-theme="sand"] .cls.ss-live{color:color-mix(in srgb,var(--mint) 80%,var(--text))}', HTML)
        self.assertIn(':root[data-theme="light"] .rr-list .ra-badge.warn{color:color-mix(in srgb,var(--amber) 85%,var(--text))}', HTML)

    def test_no_personal_strings(self):
        self.assertNotRegex(pure(), "(?i)" + "|".join(["pra" + "veen", "imer" + "zn", "sat" + "ta"]))


class XssPureNodeTest(unittest.TestCase):
    def test_validators_in_node(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        esc_line = re.search(r"(?m)^const esc=.*$", HTML).group(0)
        code = esc_line + "\n" + pure() + r"""
const bad=[];const chk=(c,m)=>{if(!c)bad.push(m)};
const P='"><svg/onload=1>';
// hex colours
['#7c9cff','#abc','#ABCD','#11223344'].forEach(c=>chk(pbSafeHex(c,'#000')===c,'hex keeps '+c));
[P,'red','#12','#12345','#ggg','url(x)','#fff;background:red',null,7,'#7c9cff"'].forEach(c=>chk(pbSafeHex(c,'#000')==='#000','hex rejects '+c));
// ids
['p1','t1712345678901','m3','e_a-b','p'+'x'.repeat(79)].forEach(v=>chk(pbSafeId(v)===v,'id keeps '+v));
chk(pbSafeId(42)==='42','numeric id becomes string');
[P,'','a b','a"b',"a'b",'a<b','x'.repeat(81),null,{},NaN,Infinity].forEach(v=>chk(pbSafeId(v)==='','id rejects '+String(v)));
// enums
['urgent','high','normal'].forEach(v=>chk(pbPriority(v)===v,'priority '+v));
['',P,null,undefined,'URGENT',0].forEach(v=>chk(pbPriority(v)==='normal','priority fallback '+String(v)));
chk(pbPriLabel('')==='Normal'&&pbPriLabel('high')==='High','priority label never throws');
['meeting','focus','task'].forEach(v=>chk(pbEvKind(v)===v,'kind '+v));
['',P,null,'Meeting'].forEach(v=>chk(pbEvKind(v)==='meeting','kind fallback '+String(v)));
// dur
chk(pbDur(15)===15&&pbDur('45')===45&&pbDur(0)===0,'dur keeps numbers');
[P,'',null,undefined,-5,NaN,Infinity,{}].forEach(v=>chk(pbDur(v)===30,'dur fallback '+String(v)));
chk(pbTime('09:30')==='09:30'&&pbTime(P)==='00:00'&&pbTime(930)==='00:00','time');
// escaping of a payload name
chk(esc(P).indexOf('<')<0&&esc(P).indexOf('"')<0,'esc payload');
// 429 messages
chk(pbBusyMsg({status:429},'preview')==='Another preview is running, try again in a moment','busy preview');
chk(pbBusyMsg({status:429},'wait')==='Please wait a few seconds and try again','busy wait');
chk(pbBusyMsg({status:500},'wait')===''&&pbBusyMsg(null,'wait')==='','not busy');
// valid state is untouched
const good=()=>({user:{name:'Sam Example'},projects:[{id:'p1',name:'Alpha',color:'#7c9cff',status:'On track',pinned:true}],
  tasks:[{id:'t1',title:'One',project:'p1',priority:'high',due:'2026-01-02',done:false,doneAt:null,assignee:'m1'},{id:'t2',title:'Two',project:'',priority:'normal',due:'',done:true,doneAt:'2026-01-01',assignee:''}],
  events:[{id:'eabc12',title:'Standup',date:'2026-01-02',time:'09:30',dur:15,kind:'meeting',who:'Team'}],
  team:[{id:'m1',name:'Kai Doe',role:'',status:'online',note:'',color:'#5eead4'}],ui:{}});
const g=good(),g0=JSON.stringify(g);pbCleanCore(g);
chk(JSON.stringify(g)===g0,'valid state unchanged');
// hostile state is defanged
const h={user:{name:P},projects:[{id:P,name:P,color:P},{id:'p2',name:'Ok',color:'#fff"><x>'}],
  tasks:[{id:P,title:P,project:P,priority:'',due:P,assignee:'"x'},null,'junk',{id:'t9',title:7,project:'p2',priority:P}],
  events:[{id:P,title:P,date:'2026-01-01',time:P,dur:P,kind:P,who:P},5],team:[{id:P,name:'Eve',color:P},{name:'NoId'}],ui:{}};
pbCleanCore(h);
chk(h.projects.length===2&&/^[A-Za-z0-9_-]+$/.test(h.projects[0].id)&&h.projects[0].color==='#9aa3b8'&&h.projects[1].color==='#9aa3b8','projects cleaned');
chk(h.tasks.length===2&&h.tasks[0].project===h.projects[0].id,'task project remapped to fresh id');
chk(h.tasks[0].priority==='normal'&&h.tasks[0].due===''&&h.tasks[0].assignee===''&&/^[A-Za-z0-9_-]+$/.test(h.tasks[0].id),'task cleaned');
chk(h.tasks[1].title==='7'&&h.tasks[1].priority==='normal'&&h.tasks[1].project==='p2','task coerced');
chk(h.events.length===1&&h.events[0].kind==='meeting'&&h.events[0].dur===30&&h.events[0].time==='00:00'&&/^[A-Za-z0-9_-]+$/.test(h.events[0].id),'event cleaned');
chk(/^[A-Za-z0-9_-]+$/.test(h.team[0].id)&&h.team[0].color===''&&h.team[1].id===undefined,'team cleaned, missing id left for migTeam');
chk(h.user.name===P,'user name kept as text (escaped at sinks)');
// legacy shapes still load: numeric ids, no user, null due, no events/team arrays, missing priority
const L={tasks:[{id:3,title:'Old',project:2,done:false,due:null},{id:'t5',title:'Older',project:'p9',priority:'urgent'}],projects:[{id:2,name:'Legacy',color:'#c4a1ff'}],ui:{filter:'all'}};
let threw=false;try{pbCleanCore(L)}catch(e){threw=true}
chk(!threw,'legacy does not throw');
chk(L.user&&L.user.name===''&&Array.isArray(L.events)&&Array.isArray(L.team),'legacy defaults');
chk(L.projects[0].id==='2'&&L.tasks[0].id==='3'&&L.tasks[0].project==='2'&&L.tasks[0].due===null&&L.tasks[0].priority==='normal','legacy numeric ids kept as strings');
chk(L.tasks[1].project==='p9'&&L.tasks[1].priority==='urgent','legacy dangling project ref kept');
// (a) dates / times stored with extra precision keep their valid prefix instead of being wiped
const D={projects:[],team:[],tasks:[{id:'t1',title:'A',due:'2026-03-04T10:00:00.000Z'},{id:'t2',title:'B',due:'2026-03-05 09:00'},
  {id:'t3',title:'C',due:'not a date'},{id:'t4',title:'D',due:{}},{id:'t5',title:'E',due:''}],
  events:[{id:'e1',title:'x',date:'2026-03-04T10:00:00Z',time:'09:30:00'},{id:'e2',title:'y',date:'2026-03-05',time:'2026-03-05T14:15:00Z'}],ui:{}};
pbCleanCore(D);
chk(D.tasks[0].due==='2026-03-04'&&D.tasks[1].due==='2026-03-05','ISO due truncated to the day, not wiped');
chk(D.tasks[2].due===''&&D.tasks[3].due===''&&D.tasks[4].due==='','junk due still cleared');
chk(D.events[0].date==='2026-03-04'&&D.events[0].time==='09:30'&&D.events[1].time==='14:15','event date/time keep a valid prefix');
chk(pbTime('7:05 pm')==='7:05'&&pbTime('2026-01-02T23:59:59')==='23:59','time prefix');
// (b) two projects with the SAME bad id each get their own fresh id; refs by that id go to the FIRST one
const B={projects:[{id:'bad id',name:'First',color:'#111111'},{id:'bad id',name:'Second',color:'#222222'},{id:'p1',name:'Ok',color:'#333333'}],
  team:[],tasks:[{id:'t1',title:'one',project:'bad id'},{id:'t2',title:'two',project:'p1'}],events:[],ui:{project:'bad id'}};
pbCleanCore(B);
chk(B.projects.length===3&&B.projects[0].id!==B.projects[1].id,'duplicate bad ids become two distinct ids');
chk(B.projects[0].name==='First'&&B.projects[1].name==='Second','both projects kept');
chk(B.tasks[0].project===B.projects[0].id&&B.tasks[1].project==='p1','task keeps pointing to the first project with that id');
chk(B.ui.project===B.projects[0].id,'ui.project remapped');
// (c) ui.assignee and m.prevTasks follow remapped ids
const C={projects:[],team:[{id:'bad member',name:'Kai'},{id:'m2',name:'Lee',prevTasks:['bad task','t2',7,'gone!']}],
  tasks:[{id:'bad task',title:'x',assignee:'bad member'},{id:'t2',title:'y',assignee:'m2'},{id:7,title:'z'}],events:[],
  ui:{assignee:'bad member'}};
pbCleanCore(C);
const mid=C.team[0].id,tid=C.tasks[0].id;
chk(/^[A-Za-z0-9_-]+$/.test(mid)&&mid!=='bad member'&&C.tasks[0].assignee===mid,'task assignee remapped');
chk(C.ui.assignee===mid,'ui.assignee remapped');
chk(JSON.stringify(C.team[1].prevTasks)===JSON.stringify([tid,'t2','7']),'prevTasks remapped, dangling bad ids dropped');
const U={projects:[],team:[],tasks:[],events:[],ui:{assignee:'_none'}};pbCleanCore(U);
chk(U.ui.assignee==='_none','ui.assignee _none kept');
// legacy export with numeric member ids keeps every assignment (task and filter)
const N={projects:[{id:2,name:'P',color:'#111111'}],team:[{id:3,name:'Kai'}],tasks:[{id:4,title:'x',project:2,assignee:3}],
  events:[],ui:{assignee:3,project:2}};
pbCleanCore(N);
chk(N.team[0].id==='3'&&N.tasks[0].assignee==='3'&&N.ui.assignee==='3'&&N.ui.project==='2'&&N.tasks[0].project==='2','numeric ids keep assignees');
// a project with id '' does not capture tasks whose project is '' (none)
const Z={projects:[{id:'',name:'Blank',color:'#111111'}],team:[],tasks:[{id:'t1',title:'orphan',project:''},{id:'t2',title:'x'}],
  events:[],ui:{project:''}};
pbCleanCore(Z);
chk(Z.projects[0].id!==''&&Z.tasks[0].project===''&&Z.tasks[1].project===undefined&&Z.ui.project==='','id "" project captures nothing');
// epoch-ms due is kept as its day; out-of-range numbers are cleared
const E={projects:[],team:[],tasks:[{id:'t1',title:'a',due:Date.UTC(2026,2,4,12)},{id:'t2',title:'b',due:1e20},{id:'t3',title:'c',due:NaN}],events:[],ui:{}};
pbCleanCore(E);
chk(E.tasks[0].due==='2026-03-04'&&E.tasks[1].due===''&&E.tasks[2].due==='','epoch due kept');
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
