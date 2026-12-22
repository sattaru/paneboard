"""Static + Node.js checks for Team & TPM Insights (#/team) and Paneboard debranding in index.html."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
HTML = open(os.path.join(ROOT, "paneboard", "static", "index.html"), encoding="utf-8").read()


class TeamManagerUiStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        s = HTML.index("/* ---------- Team & TPM Insights")
        e = HTML.index("let memEditId=null;", s)
        cls.TMI = HTML[s:e]

    def test_lazy_fetch_endpoint_and_controls(self):
        self.assertIn("'/api/team/insights?days='+encodeURIComponent(days)+(refresh?'&refresh=1':'')", self.TMI)
        self.assertIn("cache:'no-store'", self.TMI)
        self.assertIn("AbortController", self.TMI)
        self.assertNotRegex(self.TMI, r"method\s*:\s*['\"](POST|PUT|DELETE|PATCH)")
        # Never fetched on boot; only lazy-loaded when visiting #/team
        boot = HTML[HTML.index("function boot(){"):HTML.index("/* ---------- local data file")]
        self.assertNotIn("tmiFetch", boot)
        self.assertNotIn("tmiEnsure", boot)
        self.assertIn("tmiEnsure();", self.TMI)
        self.assertIn("if(route()==='team'&&!TMI.loading&&!TMI.err)tmiFetch(false)", self.TMI)

        for tok in (
            "Team &amp; TPM Insights",
            "Engineering Managers &amp; TPMs",
            "Team Members",
            "Total Commits",
            "Jira Issues Linked",
            "Open Manual Tasks",
            "Shipped to prod",
            "In dev / Pending",
            "Assigned Tasks",
            "+ Assign task",
            "Linked Jira Issues",
            "Recent Commit Insights &amp; Wins",
            "New Features",
            "SEO & Marketing",
            "Performance",
            "CI/CD",
            "Security & Quality",
            'id="tmiQ"',
            'id="tmiBody"',
            'data-act="newMem"',
            'data-act="tmiRefresh"',
            'data-act="tmiDays"',
            'data-act="tmiAssign"',
            'data-act="editMem"',
            'data-act="mdAsk"',
            'data-act="memArchive"',
            'data-act="memUnarchive"',
            'data-act="memUndelete"',
            'data-act="mdPurgeAsk"',
            'data-act="tmiView"',
            'data-act="tmiAddSug"',
            'data-act="tmiAddAllSug"',
            'data-act="tmiDisSug"',
            'data-act="tmiDisAllSug"',
            "Can I add these repo committers to your team?",
        ):
            self.assertIn(tok, self.TMI, tok)

        for act in ("tmiDays", "tmiView", "tmiRefresh", "tmiRetry", "tmiClear", "tmiAssign",
                    "tmiAddSug", "tmiAddAllSug", "tmiDisSug", "tmiDisAllSug",
                    "memArchive", "memUnarchive", "memUndelete", "mdPurgeAsk", "mdPurgeYes", "mdPurgeNo"):
            self.assertIn("case '" + act + "'", HTML, act)

        # Task dialog supports pre-selecting assignee from + Assign task
        self.assertIn("function openDlg(id,preAsg){", HTML)
        self.assertIn("fillAsg(t,preAsg);", HTML)
        self.assertIn("openDlg(null,mid);", HTML)
        # Search input stays wired to live filter and focus preservation
        self.assertIn("if(e.target.id==='tmiQ'){TMI.q=e.target.value;", HTML)
        self.assertIn("selId==='tmiQ'", HTML)

    def test_team_css_tokens_perf_and_zero_inline_handlers(self):
        s = HTML.index("/* team & tpm insights")
        e = HTML.index("</style>", s)
        css = re.sub(r"/\*.*?\*/", "", HTML[s:e], flags=re.S)
        self.assertNotIn("backdrop-filter", css)
        self.assertNotIn("transition", css)
        self.assertNotIn("animation", css)
        self.assertNotRegex(css, r"#[0-9a-fA-F]{3,6}\b")
        self.assertIn("content-visibility:auto", css)
        self.assertIn("contain-intrinsic-size", css)
        for px in re.findall(r"font-size:(\d+(?:\.\d+)?)px", css):
            self.assertGreaterEqual(float(px), 11)
        hits = [m.group(0)[:80] for m in re.finditer(r"<[a-z][^>]*\bon[a-z]{2,20}\s*=", HTML, re.I)]
        self.assertEqual(hits, [])

    def test_no_user_facing_dock_strings_in_index_html(self):
        self.assertNotIn("dock-data.local.json", HTML)
        self.assertNotIn("dock.log", HTML)
        self.assertNotIn("dock-favourites.json", HTML)
        self.assertIn("your local Paneboard data file", HTML)
        self.assertIn("paneboard-favourites.json", HTML)
        # Visible HTML markup outside <script> and <style> must not mention Dock
        markup = re.sub(r"<style>.*?</style>", "", HTML, flags=re.S)
        markup = re.sub(r"<script>.*?</script>", "", markup, flags=re.S)
        self.assertIsNone(re.search(r"\bdock\b", markup, re.I), markup)
        # Every remaining 'dock' match inside <script> must be an internal compat token only
        script = re.search(r"<script>(.*?)</script>", HTML, re.S).group(1)
        allowed_ctx = (
            "KEY='dock.v1'",
            "REVKEY='dock.rev'",
            "X-Dock-Token",
            "dock-favourites",
            "window.Paneboard=window.Dock=",
            "Shipping Harbor &amp; Docks",
            "Click a dock or ship to inspect",
            "Shipping Harbor & Docks, Neural Synapse Graph",  # Help page text naming the Live scene
        )
        for m in re.finditer(r"dock", script, re.I):
            line_start = script.rfind("\n", 0, m.start()) + 1
            line_end = script.find("\n", m.end())
            line = script[line_start:line_end if line_end > 0 else len(script)]
            self.assertTrue(any(tok in line for tok in allowed_ctx), "Unexpected dock reference: %s" % line.strip())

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
    def test_team_pure_merge_filter_render_and_xss(self):
        esc_line = re.search(r"const esc=.*\n", HTML).group(0)
        pure = self.TMI[self.TMI.index("/*TEAM-PURE-START*/"):self.TMI.index("/*TEAM-PURE-END*/")]
        code = esc_line + pure + r"""
const bad=[];const chk=(c,m)=>{if(!c)bad.push(m)};
const hasInlineOn=h=>(h.match(/<[a-z][^>]*>/gi)||[]).map(t=>t.replace(/"[^"]*"/g,'""')).some(t=>/\bon[a-z]{2,20}\s*=/i.test(t));

// 1. Payload validation & URL safety
chk(teamValid({days:14,summary:{membersCount:1},members:[]})===true,'accepts valid payload');
chk(teamValid(null)===false&&teamValid({})===false&&teamValid({members:'nope'})===false,'rejects invalid payloads');
chk(teamSafeUrl('https://acme.atlassian.net/browse/PROJ-101')==='https://acme.atlassian.net/browse/PROJ-101','allows https');
chk(teamSafeUrl('http://localhost:8080/browse/PROJ-1')==='http://localhost:8080/browse/PROJ-1','allows http');
[
  'javascript:alert(1)',
  'JaVaScRiPt:alert(1)',
  'data:text/html,<script>alert(1)</script>',
  'vbscript:msgbox(1)',
  'file:///etc/passwd',
  'https://user:pass@example.com/browse/PROJ-1',
  'https://example.com/" onclick="alert(1)',
  'ftp://example.com/x',
  ''
].forEach(u=>chk(teamSafeUrl(u)==='','rejects unsafe url: '+u));

// 2. Merge manual S.team + live /api/team/insights + S.tasks
const manualTeam=[
  {id:'m1',name:'Alex Rivera',role:'Staff Engineer',status:'online',note:'Shipping API v2',email:'alex@example.com',color:'#7c9cff'},
  {id:'m2',name:'Priya Nambiar',role:'TPM',status:'meeting',note:'Sprint triage',color:'#5eead4'},
  {id:'m3',name:'Sam Chen',role:'Frontend',status:'focus',note:'',color:'#ffb86b'},
  {id:'m4',name:'Sam Patel',role:'Backend',status:'away',note:'',color:'#ff7a90'}
];
const insights={
  generatedAt:'2026-12-10T16:00:00+00:00',
  days:14,
  summary:{membersCount:3,totalCommits:24,jiraLinkedCount:3,activeReposCount:2},
  members:[
    {
      id:'m_alex',name:'Alex Rivera',handle:'alex',sources:['git','jira'],
      commitsCount:18,shippedProd:10,inDev:5,pendingMerge:3,
      repos:['web-app','api'],jiraKeys:['PROJ-101','PROJ-104'],
      jiraIssues:[
        {key:'PROJ-101',summary:'Stabilize checkout webhooks',status:'In Progress',statusCategory:'indeterminate',url:'https://acme.atlassian.net/browse/PROJ-101'}
      ],
      recentWins:[
        {title:'Add idempotency keys to webhook retries',repo:'api',sha:'a1b2c3d',stageLabel:'Shipped to prod',resolution:'in_prod',jiraKey:'PROJ-101',category:'New Features',updatedAt:'2026-12-10T15:30:00+00:00'}
      ],
      categories:{features:6,marketing_seo:2,performance:4,cicd:2,security_quality:4},
      lastActiveAt:'2026-12-10T15:30:00+00:00'
    },
    {
      id:'m_jordan',name:'Jordan Lee',handle:'jlee',sources:['git'],
      commitsCount:6,shippedProd:2,inDev:3,pendingMerge:1,
      repos:['web-app'],jiraKeys:['PROJ-202'],jiraIssues:[],
      recentWins:[
        {title:'Optimize bundle splitting on checkout',repo:'web-app',sha:'deadbee',stageLabel:'In dev',resolution:'in_dev',jiraKey:'PROJ-202',category:'Performance',updatedAt:'2026-12-10T14:00:00+00:00'}
      ],
      categories:{features:1,marketing_seo:0,performance:5,cicd:0,security_quality:0},
      lastActiveAt:'2026-12-10T14:00:00+00:00'
    },
    {
      id:'m_sam_ambig',name:'sam',handle:'sam',sources:['git'],
      commitsCount:2,shippedProd:1,inDev:1,pendingMerge:0,
      repos:['api'],jiraKeys:[],jiraIssues:[],recentWins:[],
      categories:{features:2,marketing_seo:0,performance:0,cicd:0,security_quality:0},
      lastActiveAt:'2026-12-10T12:00:00+00:00'
    }
  ]
};
const tasks=[
  {id:'t1',title:'Review PROJ-101 rollout checklist',assignee:'m1',priority:'high',due:'2026-12-12',done:false},
  {id:'t2',title:'Archive old flags',assignee:'m1',priority:'normal',due:'2026-12-09',done:true},
  {id:'t3',title:'Publish Q4 TPM milestone update',assignee:'m2',priority:'urgent',due:'2026-12-11',done:false}
];

const merged=teamMergeMembers(manualTeam,insights,tasks);
chk(merged.length===6,'4 manual + 2 unmatched live contributors = 6 (Alex merged, ambiguous sam stays separate)');
const alex=merged.find(m=>m.manualId==='m1');
chk(alex&&alex.commitsCount===18&&alex.shippedProd===10&&alex.inDev===5&&alex.pendingMerge===3,'Alex merged live git stats');
chk(alex.sources.join(',')==='manual,git,jira','Alex has manual,git,jira sources');
chk(alex.openTasks.length===1&&alex.tasks.length===2,'Alex has assigned tasks attached');
chk(alex.jiraIssues.length===1&&alex.jiraKeys.length===2,'Alex has linked Jira issues + extra key');
const jordan=merged.find(m=>m.insightId==='m_jordan');
chk(jordan&&!jordan.manualId&&jordan.sources.join(',')==='git'&&jordan.commitsCount===6,'Jordan auto-discovered card created');

// Summary KPIs
const sum=teamSummary(merged,insights);
chk(sum.membersCount===6&&sum.totalCommits===26&&sum.jiraLinkedCount===3&&sum.openTasksCount===2&&sum.activeReposCount===2,'summary KPIs computed: '+JSON.stringify(sum));

// Filtering by member name, repo, Jira key, task title
chk(teamFilterMembers(merged,'Alex').length===1,'filter by member name');
chk(teamFilterMembers(merged,'web-app').length===2,'filter by repo');
chk(teamFilterMembers(merged,'PROJ-202').length===1,'filter by Jira key');
chk(teamFilterMembers(merged,'milestone').length===1,'filter by manual task title');
chk(teamFilterMembers(merged,'no-such-match-xyz').length===0,'no match returns empty');

// Rendering full page inner HTML
const html=teamPageInnerHtml(manualTeam,insights,tasks,'','',()=>'1 h ago');
chk(html.includes('Team Members')&&html.includes('Total Commits')&&html.includes('Jira Issues Linked')&&html.includes('Open Manual Tasks'),'renders KPI strip');
chk(html.includes('Alex Rivera')&&html.includes('Staff Engineer')&&html.includes('Jordan Lee'),'renders merged + auto-discovered cards');
chk(html.includes('Review PROJ-101 rollout checklist')&&html.includes('data-act="tmiAssign"'),'renders assigned tasks + 1-click Assign task');
chk(html.includes('href="https://acme.atlassian.net/browse/PROJ-101"')&&html.includes('rel="noopener noreferrer"'),'renders safe Jira link');
chk(html.includes('PROJ-104'),'renders extra Jira key pill');
chk(html.includes('Add idempotency keys to webhook retries')&&html.includes('a1b2c3d')&&html.includes('data-act="ocCopy"'),'renders recent commit wins + SHA copy');
chk(html.includes('New Features')&&html.includes('SEO &amp; Marketing')&&html.includes('Performance')&&html.includes('CI/CD')&&html.includes('Security &amp; Quality'),'renders category breakdown');
chk(html.includes('data-act="editMem"')&&html.includes('data-act="mdAsk"'),'renders manual member CRUD');
chk(!hasInlineOn(html),'zero inline handlers in rendered HTML');

// Delete arm inline confirmation + no-match clear button
const delHtml=teamCardHtml(alex,'m1',()=>'now');
chk(delHtml.includes('data-act="mdYes"')&&delHtml.includes('data-act="mdNo"'),'renders inline delete confirm');
const emptyHtml=teamListHtml(merged,'zzz-nope','',()=>'now');
chk(emptyHtml.includes('No matching team members')&&emptyHtml.includes('data-act="tmiClear"'),'renders no-match clear button');

// 3. Hostile XSS escaping across every single field + unsafe Jira URL stripping
const hostileMan=[{
  id:'m"x',name:'<img src=x onerror=alert(1)>',role:'<b>Lead</b>',status:'online',
  note:'<svg onload=alert(2)>',color:'red;background:url(javascript:alert(3))'
}];
const hostileIns={
  days:14,
  summary:{membersCount:1,totalCommits:1,jiraLinkedCount:1,activeReposCount:1},
  members:[{
    id:'i1',name:'<img src=x onerror=alert(1)>',handle:'<script>h()</script>',sources:['git','jira'],
    commitsCount:1,shippedProd:1,inDev:0,pendingMerge:0,
    repos:['"onmouseover="alert(4)'],
    jiraKeys:['<b onclick=x()>KEY-1</b>'],
    jiraIssues:[
      {key:'<img src=x>J-1',summary:'<script>bad()</script>',status:'<b>Open</b>',statusCategory:'indeterminate',url:'javascript:alert(5)'},
      {key:'J-2',summary:'Data url',status:'Done',statusCategory:'done',url:'data:text/html,<svg onload=alert(6)>'}
    ],
    recentWins:[{
      title:'<svg onload=alert(7)> win',repo:'<b>repo</b>',sha:'abc"><script>',
      stageLabel:'<img src=x>Prod',resolution:'in_prod',jiraKey:'<script>k</script>',category:'<i>Cat</i>'
    }],
    categories:{features:1,marketing_seo:0,performance:0,cicd:0,security_quality:0},
    lastActiveAt:'2026-12-10T15:00:00Z'
  }]
};
const hostileTasks=[{id:'t"1',title:'<img src=x onerror=alert(8)> task',assignee:'m"x',priority:'high',due:'<script>d</script>',done:false}];
const hx=teamPageInnerHtml(hostileMan,hostileIns,hostileTasks,'','',()=>'<script>t</script>');
chk(!hx.includes('<img')&&!hx.includes('<script>')&&!hx.includes('<svg')&&!hx.includes('<b>Lead</b>')&&!hx.includes('<i>Cat</i>'),'no raw HTML tags in hostile render');
chk(!hasInlineOn(hx),'zero inline event handlers in hostile render');
chk(!/href="javascript:/i.test(hx)&&!/href="data:/i.test(hx),'unsafe Jira URLs never become href links');
chk(hx.includes('&lt;img src=x onerror=alert(1)&gt;'),'escaped member name present');
chk(hx.includes('&quot;onmouseover=&quot;'),'escaped attribute breakout present');
chk(hx.includes('&lt;script&gt;bad()&lt;/script&gt;'),'escaped Jira summary present');
chk(hx.includes('&lt;svg onload=alert(7)&gt;'),'escaped commit win title present');

// No-match XSS escaping on search query
const qx=teamListHtml(merged,'<img src=x onerror=alert(9)>','',()=>'now');
chk(!qx.includes('<img')&&qx.includes('&lt;img src=x onerror=alert(9)&gt;'),'escapes hostile search query');

console.log(JSON.stringify(bad));
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "team.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [])


if __name__ == "__main__":
    unittest.main()
