"""Static + Node.js checks for the Sessions page (Transcripts + Outcomes tracker) in index.html."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
HTML = open(os.path.join(os.path.dirname(HERE), "paneboard", "static", "index.html"), encoding="utf-8").read()


class SessionsUiStatic(unittest.TestCase):
    def test_source_chip_handlers(self):
        self.assertIn("data-act=\"ssSrc\"", HTML)
        self.assertIn("case 'ssSrc':SS.src=", HTML)
        for label in ("'All'", "'Claude'", "'agy'"):
            self.assertIn("mk(", HTML)
            self.assertIn(label, HTML)

    def test_route_parser_sources_and_legacy(self):
        m = re.search(r"const SS_SRC=\{[^}]*\}", HTML)
        self.assertTrue(m)
        for src in ("claude", "'agy-cli'", "'agy-ide'", "antigravity"):
            self.assertIn(src, m.group(0))
        self.assertIn("function ssParse(", HTML)
        self.assertIn("return {source:'claude',project:dec(p[1]),id:cl(p[2])}", HTML)  # legacy #/sessions/<project>/<id>
        self.assertIn("function ssRoute(){return ssParse(location.hash)}", HTML)

    def test_detail_fetch_passes_source(self):
        self.assertIn("'/api/session?source='+encodeURIComponent(r.source)", HTML)
        self.assertIn("'/api/session?project='+encodeURIComponent(r.project)", HTML)

    def test_badge_is_escaped(self):
        m = re.search(r"function ssBadge\(s\)\{.*?\}\n", HTML)
        self.assertTrue(m)
        self.assertIn("esc(SS_SRC[k])", m.group(0))
        self.assertIn("esc(k)", m.group(0))

    def test_no_invented_agy_resume_flag(self):
        self.assertIn("Paneboard never runs agy. Open this workspace in agy to continue.", HTML)
        self.assertIn("Copy id", HTML)
        self.assertIsNone(re.search(r"agy\s+(--resume|--continue|resume|-r)\b", HTML))
        self.assertGreaterEqual(len(re.findall(r"claude --resume", HTML)), 1)

    def test_graceful_degradation_and_perf(self):
        self.assertIn("Restart serve.py to see agy conversations.", HTML)
        self.assertIn("content-visibility:auto", HTML)
        self.assertIn("contain-intrinsic-size", HTML)
        m = re.search(r"\.ss-src[^{]*\{[^}]*\}", HTML)
        self.assertNotIn("backdrop-filter", m.group(0))

    def test_home_card_breakdown(self):
        self.assertIn("['claude','Claude'],['agy','agy'],['grok-build','Grok Build'],['codex','Codex']", HTML)
        self.assertRegex(HTML, r"Claude '\+t\.claude,'agy '\+t\.agy")


class OutcomesUiStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        s = HTML.index("/* ---------- Sessions: Outcomes tracker")
        e = HTML.index("/* ---------- Insights: Claude sessions", s)
        cls.OC = HTML[s:e]

    def test_subtabs_and_lazy_fetch(self):
        self.assertIn('data-act="ssTab"', HTML)
        self.assertIn(">Transcripts</button>", HTML)
        self.assertIn(">Outcomes tracker</button>", HTML)
        self.assertIn("'/api/sessions/outcomes?days='+encodeURIComponent(days)+(refresh?'&refresh=1':'')", self.OC)
        self.assertIn("days:7,", self.OC)
        self.assertIn("cache:'no-store'", self.OC)
        self.assertIn("AbortController", self.OC)
        # Lazy load only when Outcomes tab is opened, never during boot()
        boot = HTML[HTML.index("function boot(){"):HTML.index("/* ---------- local data file")]
        self.assertNotIn("ocFetch", boot)
        self.assertNotIn("ocEnsure", boot)
        # Read-only fetch: zero write endpoints for outcomes
        self.assertNotRegex(self.OC, r"method\s*:\s*['\"](POST|PUT|DELETE|PATCH)")

    def test_resolution_labels_controls_and_states(self):
        for label in (
            "Done in prod",
            "Done in dev",
            "Not merged",
            "Uncommitted",
            "No commits",
            "Untracked",
            "Auto (git)",
            "In review",
            "Parked",
            "Dropped",
            "Override",
            "Open transcript",
        ):
            self.assertIn(label, self.OC, label)
        for act in ("ocDays", "ocRefresh", "ocRetry", "ocStatus", "ocSrc", "ocClear", "ocCopy", "ocOpen", "ocTag"):
            self.assertIn(act, HTML, act)
        self.assertIn("This server has no /api/sessions/outcomes.", self.OC)
        self.assertIn("No matching outcomes", self.OC)
        self.assertIn("Analyzing session outcomes", self.OC)
        # Manual override persists in S.outcomeTags via existing save() and normalize()
        self.assertIn("s.outcomeTags=ocCleanTags(s.outcomeTags);", HTML)
        self.assertIn("if(ocSetTag(S,t.dataset.id||'',t.value)){save();", HTML)
        # Open transcript switches back to Transcripts tab and navigates
        self.assertIn("case 'ocOpen':{const h=b.dataset.href||'';if(h&&h.startsWith('#/sessions/')){SS.tab='transcripts';location.hash=h}break}", HTML)

    def test_css_tokens_and_perf(self):
        s = HTML.index("/* sessions: outcomes tracker")
        e = HTML.index("@media (max-width:1180px)", s)
        css = HTML[s:e]
        self.assertNotIn("backdrop-filter", css)
        self.assertNotRegex(css, r"#[0-9a-fA-F]{3,6}\b")
        self.assertIn("content-visibility:auto", css)
        self.assertIn("contain-intrinsic-size", css)
        for px in re.findall(r"font-size:(\d+(?:\.\d+)?)px", css):
            self.assertGreaterEqual(float(px), 11)

    def test_zero_inline_event_handlers_in_index_html(self):
        hits = [m.group(0)[:80] for m in re.finditer(r"<[a-z][^>]*\bon[a-z]{2,20}\s*=", HTML, re.I)]
        self.assertEqual(hits, [])

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_embedded_script_node_check(self):
        scripts = re.findall(r"<script>(.*?)</script>", HTML, re.S)
        self.assertEqual(len(scripts), 1)
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "inline.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(scripts[0])
            r = subprocess.run(["node", "--check", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_outcomes_pure_helpers_and_xss_escaping(self):
        ss_pure = HTML[HTML.index("/*SSPURE*/"):HTML.index("/*SSPURE-END*/")]
        oc_pure = HTML[HTML.index("/*OCPURE*/"):HTML.index("/*OCPURE-END*/")]
        badge_fn = re.search(r"function ssBadge\(s\)\{.*?\}\n", HTML).group(0)
        rel_fn = HTML[HTML.index("function ssRel("):HTML.index("function ssSize(")]
        esc_line = re.search(r"const esc=.*\n", HTML).group(0)
        code = esc_line + ss_pure + "\n" + badge_fn + rel_fn + "\n" + oc_pure + r"""
const bad=[];const chk=(c,m)=>{if(!c)bad.push(m)};

// 1. Tag persistence & sanitization
chk(JSON.stringify(ocCleanTags(undefined))==='{}','undefined -> {}');
chk(JSON.stringify(ocCleanTags(['bad']))==='{}','array -> {}');
const dirty={ok1:'in_prod',ok2:'parked',badVal:'evil','__proto__':'in_prod',constructor:'in_dev',prototype:'dropped','':'in_prod'};
const cleaned=ocCleanTags(dirty);
chk(cleaned.ok1==='in_prod'&&cleaned.ok2==='parked','keeps valid tags');
chk(!('badVal' in cleaned),'drops invalid value');
chk(!Object.prototype.hasOwnProperty.call(cleaned,'__proto__')&&!Object.prototype.hasOwnProperty.call(cleaned,'constructor'),'drops proto keys');

const st={tasks:[],ui:{}};
chk(ocSetTag(st,'claude:p:1','in_review')===true,'set valid tag');
chk(st.outcomeTags['claude:p:1']==='in_review','stored in state.outcomeTags');
chk(ocSetTag(st,'claude:p:1','nope')===false,'rejects invalid tag');
chk(ocSetTag(st,'__proto__','in_prod')===false,'rejects proto key');
chk(ocSetTag(st,'claude:p:1','')===true,'clears tag on empty');
chk(!('claude:p:1' in st.outcomeTags),'deleted when set back to Auto');

// 2. Effective status, counts with overrides, filtering, open hrefs
const items=[
  {id:'claude:C--Repo-app:s1',source:'claude',sid:'s1',pdir:'C--Repo-app',problem:'Fix auth login bug',repo:'app',branch:'feat/auth',
   updatedAt:'2026-12-09T18:00:00Z',resolution:'unmerged',resolutionDetail:'On feat/auth (a1b2c3d)',
   commits:[{sha:'a1b2c3d',fullSha:'a1b2c3d4e5f6',subject:'Fix token refresh',source:'transcript',resolution:'unmerged',branches:['feat/auth']}]},
  {id:'agy:r1:s2',source:'agy-cli',sid:'s2',pdir:'',problem:'Add dark mode toggle',repo:'web',branch:'main',
   updatedAt:'2026-12-09T17:00:00Z',resolution:'in_prod',resolutionDetail:'In main (deadbee)',
   commits:[{sha:'deadbee',fullSha:'deadbeef0000',subject:'Add theme CSS',source:'git_window',resolution:'in_prod',branches:['main']}]},
  {id:'claude:C--Repo-x:s3',source:'claude',sid:'s3',pdir:'C--Repo-x',problem:'Investigate perf',repo:'x',branch:'dev',
   updatedAt:'2026-12-09T16:00:00Z',resolution:'uncommitted',resolutionDetail:'',uncommittedCount:3,commits:[]}
];
const data={counts:{total:3,in_prod:1,in_dev:0,unmerged:1,uncommitted:1,no_commits:0,unknown:0},items};
const tags={'claude:C--Repo-app:s1':'in_review'};
const ct=ocCounts(data,tags);
chk(ct.status.total===3&&ct.status.unmerged===0&&ct.status.in_review===1&&ct.status.in_prod===1,'counts adjust for override');
chk(ct.src.claude===2&&ct.src.agy===1,'source counts');
chk(ocFilter(items,'in_review','','',tags).length===1,'filter by overridden status');
chk(ocFilter(items,'','agy','',tags).length===1,'filter by agy source');
chk(ocFilter(items,'','','a1b2c3d',tags).length===1,'search by commit sha');
chk(ocFilter(items,'','','token refresh',tags).length===1,'search by commit subject');
chk(ocFilter(items,'','','feat/auth',tags).length===1,'search by branch');
chk(ocOpenHref(items[0])==='#/sessions/C--Repo-app/s1','claude href');
chk(ocOpenHref(items[1])==='#/sessions/agy-cli/web/s2','agy href');
chk(ocOpenHref({source:'claude',sid:'s1',pdir:''})==='','claude missing pdir -> empty href');

// 3. XSS escaping on hostile problem, branch, repo, commit subject, sha, resolutionDetail
const evil={
  id:'claude:p"onmouseover="x:1',
  source:'claude',
  sid:'s<1>',
  pdir:'p"x',
  problem:'<img src=x onerror=alert(1)> "quoted" &amp;',
  repo:'<b>repo</b>',
  branch:'feat/<script>x</script>',
  updatedAt:'2026-12-09T18:00:00Z',
  resolution:'in_dev',
  resolutionDetail:'<svg onload=alert(2)>',
  commits:[{sha:'abc"123',fullSha:'abc"123<script>',subject:'fix <img src=x onerror=9>',source:'<t>',resolution:'in_dev',branches:['dev<1>']}]
};
const html=ocCard(evil,{'claude:p"onmouseover="x:1':'parked'},0);
chk(!html.includes('<img')&&!html.includes('<script>')&&!html.includes('<svg')&&!html.includes('<b>repo</b>'),'no raw html tags');
const strippedTags=(html.match(/<[a-z][^>]*>/gi)||[]).map(t=>t.replace(/"[^"]*"/g,'""'));
chk(!strippedTags.some(t=>/\bon[a-z]{2,20}\s*=/i.test(t)),'no inline event handlers in rendered card');
chk(html.includes('&lt;img src=x onerror=alert(1)&gt;'),'escaped problem text present');
chk(html.includes('&quot;onmouseover=&quot;'),'escaped attribute breakout attempt');
chk(html.includes('Override'),'override badge shown');
chk(html.includes('Open transcript'),'open transcript button shown');
console.log(JSON.stringify(bad));
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "oc.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [])


class OwnerReviewQueueUiStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        s = HTML.index("/* ---------- Tasks: Owner Review Queue")
        e = HTML.index("let calM=", s)
        cls.ORQ = HTML[s:e]

    def test_tasks_placement_shared_oc_and_controls(self):
        v_tasks = HTML[HTML.index("function vTasks()"):HTML.index("/* ---------- Tasks: Owner Review Queue")]
        self.assertIn("orqSection()", v_tasks)
        self.assertLess(v_tasks.index("orqSection()"), v_tasks.index('id="taskList"'))
        self.assertIn("ocEnsure();", self.ORQ)
        self.assertNotRegex(self.ORQ, r"method\s*:\s*['\"](POST|PUT|DELETE|PATCH)")
        for tok in (
            "Owner Review Queue",
            "Add to My Tasks",
            "Open session",
            'data-act="orqStatus"',
            'data-act="orqOrigin"',
            'data-act="orqStatusSel"',
            'data-act="orqAddTask"',
            'id="orqQ"',
        ):
            self.assertIn(tok, self.ORQ, tok)
        for act in ("orqStatus", "orqOrigin", "orqClear", "orqAddTask", "orqGoOc"):
            self.assertIn("case '" + act + "'", HTML, act)
        self.assertIn("t.dataset.act==='orqStatusSel'", HTML)
        # Wave 7 CSS uses tokens only (no raw hex, no backdrop-filter, font-size >= 11px)
        w7_css = HTML[HTML.index("/* wave 7:"):HTML.index("</style>")]
        self.assertNotIn("backdrop-filter", w7_css)
        self.assertNotRegex(w7_css, r"#[0-9a-fA-F]{3,6}\b")
        for px in re.findall(r"font-size:(\d+(?:\.\d+)?)px", w7_css):
            self.assertGreaterEqual(float(px), 11)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_owner_review_queue_helpers_dedup_override_and_xss(self):
        ss_pure = HTML[HTML.index("/*SSPURE*/"):HTML.index("/*SSPURE-END*/")]
        oc_pure = HTML[HTML.index("/*OCPURE*/"):HTML.index("/*OCPURE-END*/")]
        orq_pure = self.ORQ[self.ORQ.index("/*ORQ-PURE-START*/"):self.ORQ.index("/*ORQ-PURE-END*/")]
        badge_fn = re.search(r"function ssBadge\(s\)\{.*?\}\n", HTML).group(0)
        rel_fn = HTML[HTML.index("function ssRel("):HTML.index("function ssSize(")]
        esc_line = re.search(r"const esc=.*\n", HTML).group(0)
        code = esc_line + ss_pure + "\n" + badge_fn + rel_fn + "\n" + oc_pure + "\n" + orq_pure + r"""
const bad=[];const chk=(c,m)=>{if(!c)bad.push(m)};
const hasInlineOn=h=>(h.match(/<[a-z][^>]*>/gi)||[]).map(t=>t.replace(/"[^"]*"/g,'""')).some(t=>/\bon[a-z]{2,20}\s*=/i.test(t));

const items=[
  {
    id:'claude:C--Repo-app:s1',source:'claude',sid:'s1',pdir:'C--Repo-app',
    problem:'Fix PROJ-123 checkout timeout on Safari',repo:'app',branch:'feat/PROJ-123',
    updatedAt:'2026-12-10T00:00:00Z',resolution:'in_dev',devDone:true,prodDone:false,ownerStatus:'pending',
    jiraKeys:['PROJ-123'],jira:{key:'PROJ-123',summary:'Checkout timeout on mobile Safari',status:'In Progress',url:'https://jira.example/browse/PROJ-123'},
    causeType:'jira',causeLabel:'Jira PROJ-123',
    commits:[{sha:'a1b2c3d',fullSha:'a1b2c3d4e5f6',subject:'Fix Safari fetch timeout',resolution:'in_dev',branches:['dev']}]
  },
  {
    id:'claude:C--Repo-app:s2',source:'claude',sid:'s2',pdir:'C--Repo-app',
    problem:'Customer reported 500 error in webhook handler',repo:'app',branch:'fix/webhook',
    updatedAt:'2026-12-09T23:00:00Z',resolution:'uncommitted',uncommittedCount:2,devDone:false,prodDone:false,ownerStatus:'open',
    jiraKeys:[],jira:null,causeType:'error_fix',causeLabel:'Ad-hoc \u00b7 Error fix',commits:[]
  },
  {
    id:'agy:r1:s3',source:'agy-cli',sid:'s3',pdir:'',
    problem:'Screenshot shows overlap on sidebar badges',repo:'web',branch:'main',
    updatedAt:'2026-12-09T22:00:00Z',resolution:'in_prod',devDone:true,prodDone:true,ownerStatus:'closed',
    jiraKeys:[],jira:null,causeType:'screenshot',causeLabel:'Ad-hoc \u00b7 Screenshot / UI',
    commits:[{sha:'deadbee',fullSha:'deadbeef0000',subject:'Fix sidebar badge spacing',resolution:'in_prod',branches:['main']}]
  },
  {
    id:'claude:C--Repo-app:s4',source:'claude',sid:'s4',pdir:'C--Repo-app',
    problem:'Customer observation: add export button',repo:'app',branch:'feat/export',
    updatedAt:'2026-12-09T20:00:00Z',resolution:'no_commits',devDone:false,prodDone:false,ownerStatus:'open',
    jiraKeys:[],jira:null,causeType:'customer_obs',causeLabel:'Ad-hoc \u00b7 Customer observation',commits:[]
  }
];

// 1. Counts & filtering (Open / Pending / Closed + Jira / Ad-hoc + search)
const ct0=orqCounts({items},{});
chk(ct0.status.all===4&&ct0.status.open===2&&ct0.status.pending===1&&ct0.status.closed===1,'auto status counts');
chk(ct0.origin.jira===1&&ct0.origin.adhoc===3,'origin counts (Jira vs Ad-hoc)');
chk(orqFilter(items,'open','','',{}).length===2,'filter open');
chk(orqFilter(items,'pending','','',{}).length===1,'filter pending');
chk(orqFilter(items,'closed','','',{}).length===1,'filter closed');
chk(orqFilter(items,'','jira','',{}).length===1,'filter jira origin');
chk(orqFilter(items,'','adhoc','',{}).length===3,'filter adhoc origin');
chk(orqFilter(items,'','','PROJ-123',{}).length===1,'search by jira key');
chk(orqFilter(items,'','','Safari',{}).length===1,'search by jira summary');
chk(orqFilter(items,'','','deadbee',{}).length===1,'search by commit sha');

// 2. Manual status override in S.outcomeTags (open/pending/closed + backward compat with sessions tags)
const st={tasks:[],outcomeTags:{}};
chk(ocSetTag(st,items[1].id,'closed')===true,'set owner override closed');
chk(st.outcomeTags[items[1].id]==='closed','stored in outcomeTags');
chk(orqEffStatus(items[1],st.outcomeTags).status==='closed','effective status respects closed override');
chk(orqEffStatus(items[1],st.outcomeTags).override==='closed','override flag set');
const ct1=orqCounts({items},st.outcomeTags);
chk(ct1.status.open===1&&ct1.status.closed===2,'counts update with manual override');
chk(ocSetTag(st,items[1].id,'')===true,'clearing returns to auto');
chk(orqEffStatus(items[1],st.outcomeTags).status==='open','reverts to auto open');
chk(orqEffStatus(items[1],{[items[1].id]:'in_review'}).status==='pending','maps sessions in_review tag to pending');
chk(orqEffStatus(items[1],{[items[1].id]:'in_prod'}).status==='closed','maps sessions in_prod tag to closed');

// 3. Delivery trail labels
chk(orqDeliveryTrail(items[0]).text==='Dev \u2713 / Prod \u23F3','in_dev trail');
chk(orqDeliveryTrail(items[2]).text==='Dev \u2713 / Prod \u2713','in_prod trail');
chk(orqDeliveryTrail(items[1]).text==='Uncommitted (2)','uncommitted trail');
chk(orqDeliveryTrail(items[3]).text==='No commits yet','no_commits trail');
chk(orqDeliveryTrail({resolution:'unmerged'}).text==='Not merged','unmerged trail');

// 4. Add to My Tasks + deduplication by sourceId
const r1=orqAddToTasks(st,items[0],'p1','2026-12-10');
chk(r1==='added'&&st.tasks.length===1,'adds task to S.tasks');
chk(st.tasks[0].sourceId===items[0].id,'stores sourceId');
chk(st.tasks[0].title.includes('PROJ-123')&&st.tasks[0].title.includes('a1b2c3d'),'pre-fills jira key + commit sha');
chk(st.tasks[0].jiraKey==='PROJ-123'&&st.tasks[0].commitSha==='a1b2c3d','stores metadata');
const r2=orqAddToTasks(st,items[0],'p1','2026-12-10');
chk(r2==='exists'&&st.tasks.length===1,'deduplicates by sourceId on second click');

// 5. Card render: Jira + Ad-hoc labels, disabled button after add, Open session, XSS escaping
const c0=orqCard(items[0],st.outcomeTags,st.tasks,0);
chk(c0.includes('Jira PROJ-123')&&c0.includes('Checkout timeout on mobile Safari')&&c0.includes('In My Tasks \u2713')&&c0.includes('Open session'),'renders jira card + deduped button + open session');
chk(!hasInlineOn(c0),'zero inline handlers in jira card');

const c1=orqCard(items[1],st.outcomeTags,st.tasks,1);
chk(c1.includes('Ad-hoc \u00b7 Error fix')&&c1.includes('Add to My Tasks'),'renders ad-hoc error fix card');

const evil={
  id:'claude:p"onmouseover="x:9',source:'claude',sid:'s<9>',pdir:'p"x',
  problem:'<img src=x onerror=alert(1)> hostile ask',repo:'<b>repo</b>',branch:'feat/<script>1</script>',
  updatedAt:'2026-12-10T00:00:00Z',resolution:'unmerged',ownerStatus:'pending',
  causeType:'jira',causeLabel:'Jira <svg onload=alert(2)>',
  jira:{key:'EVIL-1',summary:'<script>steal()</script>',status:'<b>Open</b>',url:'javascript:alert(9)'},
  commits:[{sha:'abc"123',fullSha:'abc"123<script>',subject:'fix <img src=x onerror=9>'}]
};
const cx=orqCard(evil,{[evil.id]:'open'},[],9);
chk(!cx.includes('<img')&&!cx.includes('<script>')&&!cx.includes('<svg')&&!cx.includes('javascript:alert'),'no raw tags or javascript: links');
chk(!hasInlineOn(cx),'no inline handlers on hostile card');
chk(cx.includes('&lt;img src=x onerror=alert(1)&gt;'),'escaped problem text');
chk(cx.includes('&quot;onmouseover=&quot;'),'escaped attribute breakout');
chk(cx.includes('Override'),'override badge shown');

console.log(JSON.stringify(bad));
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "orq.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [])


if __name__ == "__main__":
    unittest.main()
