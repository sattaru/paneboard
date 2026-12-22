"""Static checks for the Usage and Token efficiency sections of Insights in index.html (no browser needed)."""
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


def fn_body(name):
    m = re.search(r"function " + name + r"\(.*?\n\}\n", HTML, re.S)
    assert m, name
    return m.group(0)


class InsightsUiStatic(unittest.TestCase):
    def test_new_endpoints_referenced(self):
        self.assertIn("'/api/usage-summary'", HTML)
        self.assertIn("'/api/token-efficiency'", HTML)
        self.assertIn("qs:'?period='+p", HTML)
        self.assertIn("qs:'?days='+INS.days", HTML)
        self.assertIn("const INS={days:7,", HTML)

    def test_sections_wired_in_order(self):
        # General tab keeps its order; the repo sections moved to their own tab.
        v = HTML[HTML.index("function vInsights()"):HTML.index("function vTeam()")]
        self.assertIn("insTabsHtml()+impSection()+raSection()+'</div>'", v)
        self.assertIn("insTabsHtml()+allToolsInsSection()+usageSection()+budSection()+tokSection()+insSection()+agySection()+repoSection()+", v)
        self.assertLess(v.index("repoSection()"), v.index("aria-labelledby=\"hFl\""))
        self.assertLess(v.index("repoSection()"), v.index("Tasks by project</h2>"))

    def test_insights_has_repo_and_general_tabs(self):
        self.assertIn('data-act="insTab" data-t="repo"', HTML)
        self.assertIn('data-act="insTab" data-t="general"', HTML)
        self.assertIn("case 'insTab':", HTML)
        self.assertIn("paneboard.insTab", HTML)
        self.assertIn('data-t="repo" data-fk="ins-repo" aria-pressed="\'+(on===\'repo\')+\'">Delivery</button>', HTML)
        self.assertIn(">AI usage &amp; focus</button>", HTML)
        self.assertIn("Insights: Delivery", HTML)
        self.assertIn("Insights: AI usage &amp; focus", HTML)

    def test_tabbar_full_row_and_sticky(self):
        m = re.search(r"\.ins-tabbar\{([^}]*)\}", HTML)
        self.assertTrue(m)
        self.assertIn("grid-column:1/-1", m.group(1))
        self.assertIn("position:sticky;top:0", m.group(1))
        self.assertIn(".ins-tabbar .tabs{flex-wrap:nowrap;overflow-x:auto}", HTML)
        self.assertNotIn('<div class="s12"><div class="tabs ss-subtabs"', HTML)

    def test_no_commit_items_are_labelled(self):
        self.assertIn("No commit \\u00b7 not in update", HTML)
        self.assertIn("Watched Git Repos &amp; Folders</a>", HTML)
        self.assertIn("Nothing to copy yet", HTML)
        self.assertIn(" in update'", HTML)

    def test_empty_update_disables_ai_actions(self):
        body = fn_body("impAiSectionHtml")
        self.assertIn('id="impNoCopy"', body)
        for act in ("impAiGen", "impCopyPrompt", "impDownload", "impAiRegen"):
            for tag in re.findall(r'data-act="' + act + r'".{0,60}', body):
                self.assertIn("off+", tag, tag)

    def test_long_lists_are_capped_with_toggle(self):
        for key, cap in (("allProj", 5), ("clTools", 5), ("agyRepos", 5), ("agyTools", 5), ("repoCmp", 4), ("tokTools", 5)):
            self.assertRegex(HTML, r"insCap\('%s',\w+,%d," % (key, cap))
        self.assertIn("case 'insMore':", HTML)
        self.assertIn('data-fk="insm-', fn_body("insCap"))

    def test_preview_default_closed_and_category_cap(self):
        self.assertIn("showPrev:false", HTML)
        self.assertIn("paneboard.impPrev", HTML)
        self.assertIn("const IMP_CAT_CAP=5;", HTML)
        self.assertIn("case 'impCatMore':", HTML)
        self.assertIn("data-act=\"impCatMore\"", HTML)
        self.assertIn(".imp-cats{align-items:start;", HTML)

    def test_staggered_and_coalesced_fetches(self):
        for ensure in ("usgEnsure", "tokEnsure"):
            self.assertRegex(fn_body(ensure), r"setTimeout\(.*,300\)")
        self.assertIn("USG.loading||USG.wait)return;      // staggered", HTML)   # token fetch waits for usage to settle
        body = fn_body("insLoad")
        self.assertIn("renderSoon()", body)
        self.assertNotIn("render()", body.replace("renderSoon()", ""))
        self.assertIn("route()==='insights'", body)          # polling only while Insights is open
        self.assertEqual(len(re.findall(r"poll:5000", HTML)), 2)
        self.assertRegex(HTML, r"case 'insRange':.*TOK\.wait=setTimeout\(\(\)=>\{TOK\.wait=0;if\(route\(\)==='insights'\)tokFetch\(\)\},600\)")

    def test_payload_check_widened(self):
        body = fn_body("insLoad")
        self.assertIn("o.ok?o.ok(d)", body)
        self.assertIn("d.totals&&(Array.isArray(d.perDay)||Array.isArray(d.repos))", body)

    def test_perf_css(self):
        m = re.search(r"/\* insights: usage \+ token efficiency.*?/\* end insights: usage \+ token efficiency \*/", HTML, re.S)
        self.assertTrue(m)
        css = re.sub(r"/\*.*?\*/", "", m.group(0), flags=re.S)
        self.assertNotIn("backdrop-filter", css)
        self.assertNotIn("animation", css)
        self.assertNotIn("transition", css)
        self.assertIn("content-visibility:auto", css)
        self.assertIn("contain-intrinsic-size", css)
        self.assertEqual(len(re.findall(r'class="card s12 ins-cv"', HTML)), 2)

    def test_exact_plan_limit_wording(self):
        self.assertIn("This is your local activity, not your plan's enforced limit. The real limit is tracked by Anthropic and Google; "
                      "check Claude's /usage or your account page and agy's own quota screen.", HTML)
        self.assertIn("Paneboard makes no claim about how many tokens you could save.", HTML)
        self.assertIn("comes from the open-source Claude Code Usage Monitor", HTML)

    def test_dynamic_text_is_escaped(self):
        self.assertIn("esc(text)", fn_body("usgGauge"))
        self.assertIn("esc(aria)", fn_body("usgGauge"))
        card = fn_body("usgCard")
        for frag in ("esc(name)", "esc(usgSubLine(b))", "esc(pc.note||'')", "esc(vval)", "esc(d.periodStart||'')", "esc(labs[i]"):
            self.assertIn(frag, card)
        self.assertIn("esc(i.label)", fn_body("tokOverBlock"))
        self.assertIn("esc(i.note)", fn_body("tokOverBlock"))
        self.assertIn("esc(d&&d.note||USG_NOTE)", fn_body("usageSection"))
        self.assertIn("esc(r.n)", fn_body("insHBars"))   # model and tool names come from data

    def test_toggle_persistence_and_old_state_migration(self):
        self.assertIn("S.ui.usagePeriod=p;save()", HTML)
        self.assertIn("usagePeriod:'week'", HTML)
        self.assertIn("s.ui.usagePeriod=s.ui.usagePeriod==='month'?'month':'week'", HTML)
        self.assertIn("s.ui.usageLimits=usageCleanLimits(s.ui.usageLimits)", HTML)
        self.assertIn("aria-pressed=\"'+(p==='week')+'\">Weekly", HTML)
        self.assertIn("aria-pressed=\"'+(p==='month')+'\">Monthly", HTML)

    def test_accessibility_hooks(self):
        self.assertIn('role="meter"', HTML)
        self.assertIn("aria-valuetext", HTML)
        self.assertGreaterEqual(HTML.count("Show as table"), 5)
        self.assertIn("Set my own limit", HTML)
        self.assertIn('for="ulm-', HTML)
        self.assertIn('for="ulv-', HTML)

    def test_states_and_no_native_dialogs(self):
        for key in ("usgRetry", "tokRetry", "No active block", "Not enough history yet", "No history yet"):
            self.assertIn(key, HTML)
        m = re.search(r"/\* ---------- Insights: Usage.*?/\* ---------- chrome ---------- \*/", HTML, re.S).group(0)
        for bad in ("alert(", "confirm(", "prompt(", "setInterval"):
            self.assertNotIn(bad, m)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_node_syntax_and_pure_helpers(self):
        scripts = re.findall(r"<script>(.*?)</script>", HTML, re.S)
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "inline.js")
            with open(p, "w", encoding="utf-8") as f:
                f.write(max(scripts, key=len))
            r = subprocess.run(["node", "--check", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run(["node", os.path.join(HERE, "usage_helpers_node_test.js")], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class LeadershipWinsUiStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        s = HTML.index("/* ---------- Insights: Leadership Wins")
        e = HTML.index("/* ---------- Insights: Usage", s)
        cls.IMP = HTML[s:e]

    def test_wiring_endpoint_and_order(self):
        v_ins = HTML[HTML.index("function vInsights()"):HTML.index("function vTeam()")]
        self.assertIn("impSection()", v_ins)
        self.assertLess(v_ins.index("impSection()"), v_ins.index("budSection()"))
        self.assertLess(v_ins.index("impSection()"), v_ins.index("usageSection()"))
        self.assertIn("'/api/insights/impact?days='+encodeURIComponent(days)+(refresh?'&refresh=1':'')", self.IMP)
        self.assertIn("days:7,", self.IMP)
        self.assertIn("cache:'no-store'", self.IMP)
        self.assertIn("AbortController", self.IMP)
        imp_fetch = self.IMP[self.IMP.index("function impFetch("):self.IMP.index("function impAiRun(")]
        self.assertNotRegex(imp_fetch, r"method\s*:\s*['\"](POST|PUT|DELETE|PATCH)")
        self.assertIn("'/api/insights/impact/ai-summary'", self.IMP)
        self.assertIn("'X-Paneboard-Token':tok", self.IMP)
        boot = HTML[HTML.index("function boot(){"):HTML.index("/* ---------- local data file")]
        self.assertNotIn("impFetch", boot)
        self.assertNotIn("impEnsure", boot)

    def test_categories_kpis_and_copy_toolbar(self):
        for tok in (
            "Leadership Wins &amp; Delivered Value",
            "New Features",
            "SEO, Content & Marketing",
            "Performance & Reliability",
            "CI/CD, DevOps & Release",
            "Security & Quality",
            "Deliverables",
            "Shipped to prod",
            "In dev / Pending",
            "Tokens used",
            "Cache hit %",
            "Copy Leadership Update",
            "Executive summary",
            "Engineering detail",
            "markdownExecutive",
            "markdownEngineering",
        ):
            self.assertIn(tok, self.IMP, tok)
        for act in ("impDays", "impRefresh", "impRetry", "impFmt", "impCopy"):
            self.assertIn("case '" + act + "'", HTML, act)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_leadership_wins_render_markdown_and_xss(self):
        esc_line = re.search(r"const esc=.*\n", HTML).group(0)
        pure = self.IMP[self.IMP.index("/*IMP-PURE-START*/"):self.IMP.index("/*IMP-PURE-END*/")]
        code = esc_line + pure + r"""
const bad=[];const chk=(c,m)=>{if(!c)bad.push(m)};
const hasInlineOn=h=>(h.match(/<[a-z][^>]*>/gi)||[]).map(t=>t.replace(/"[^"]*"/g,'""')).some(t=>/\bon[a-z]{2,20}\s*=/i.test(t));

const sample={
  generatedAt:'2026-12-10T01:00:00Z',
  days:14,
  summary:{
    deliverables:12,shippedProd:5,inDev:4,pendingMerge:2,openAsks:1,
    totalTokens:4200000,cacheHitPct:72.4,reposCount:2,
    headlineText:'12 deliverables tracked (5 shipped to prod, 4 in dev, 2 pending merge) across 2 repos.'
  },
  categories:[
    {id:'features',label:'New Features',count:1,items:[
      {id:'i1',title:'Add leadership wins summary card',cause:'Build exec wins card',causeType:'jira',causeLabel:'Jira PROJ-101',jiraKey:'PROJ-101',repo:'pane-app',commits:['a1b2c3d'],resolution:'in_prod',ownerStatus:'closed',stageLabel:'Shipped to prod',updatedAt:'2026-12-10T00:00:00Z'}
    ]},
    {id:'marketing_seo',label:'SEO, Content & Marketing',count:1,items:[
      {id:'i2',title:'Refresh onboarding copy and demo docs',cause:'Update README + demo',causeType:'adhoc',causeLabel:'Ad-hoc \u00b7 Session',jiraKey:'',repo:'pane-app',commits:['b2c3d4e'],resolution:'in_dev',ownerStatus:'pending',stageLabel:'In dev',updatedAt:'2026-12-10T00:00:00Z'}
    ]},
    {id:'performance',label:'Performance & Reliability',count:0,items:[]},
    {id:'cicd',label:'CI/CD, DevOps & Release',count:1,items:[
      {id:'i3',title:'Harden Windows zipapp build workflow',cause:'Fix CI release',causeType:'error_fix',causeLabel:'Ad-hoc \u00b7 Error fix',jiraKey:'',repo:'pane-app',commits:['c3d4e5f'],resolution:'unmerged',ownerStatus:'pending',stageLabel:'Ready to merge',updatedAt:'2026-12-10T00:00:00Z'}
    ]},
    {id:'security_quality',label:'Security & Quality',count:1,items:[
      {id:'i4',title:'Enforce dynamic SHA-256 CSP headers',cause:'Security hardening',causeType:'jira',causeLabel:'Jira SEC-9',jiraKey:'SEC-9',repo:'pane-app',commits:['d4e5f6a'],resolution:'in_prod',ownerStatus:'closed',stageLabel:'Shipped to prod',updatedAt:'2026-12-10T00:00:00Z'}
    ]}
  ],
  markdownExecutive:'# Weekly Leadership Wins (Last 14 days)\n- Add leadership wins summary card',
  markdownEngineering:'# Engineering Delivery Summary (Last 14 days)\n- [a1b2c3d] Add leadership wins summary card'
};

chk(impValid(sample)===true,'valid payload');
chk(impValid(null)===false&&impValid({})===false,'rejects bad payload');
chk(impFmtNum(4200000)==='4.2M'&&impFmtNum(12500)==='12.5k'&&impFmtNum(42)==='42','formats token counts');
chk(impMarkdown(sample,'exec')===sample.markdownExecutive,'executive markdown selected');
chk(impMarkdown(sample,'eng')===sample.markdownEngineering,'engineering markdown selected');

const hExec=impBodyHtml(sample,'exec');
chk(hExec.includes('12 deliverables tracked'),'renders headlineText');
chk(hExec.includes('4.2M')&&hExec.includes('72.4%'),'renders tokens and cache hit %');
chk(hExec.includes('New Features')&&hExec.includes('SEO, Content &amp; Marketing')&&hExec.includes('Performance &amp; Reliability')&&hExec.includes('CI/CD, DevOps &amp; Release')&&hExec.includes('Security &amp; Quality'),'renders all 5 categories');
chk(hExec.includes('Jira PROJ-101')&&hExec.includes('a1b2c3d')&&hExec.includes('Shipped to prod')&&hExec.includes('Ready to merge'),'renders win details');
chk(hExec.includes('data-v="exec" aria-pressed="true"')&&hExec.includes('data-v="eng" aria-pressed="false"'),'exec toggle pressed');
// Empty category (performance) is in chip strip but not rendered as an empty card
chk((hExec.match(/class="imp-cat /g)||[]).length===4,'skips empty category card');

const hEng=impBodyHtml(sample,'eng');
chk(hEng.includes('data-v="eng" aria-pressed="true"')&&hEng.includes('data-v="exec" aria-pressed="false"'),'eng toggle pressed');
chk(!hasInlineOn(hExec)&&!hasInlineOn(hEng),'zero inline handlers in rendered wins');

// XSS escaping
const hostile={
  days:14,
  summary:{deliverables:1,shippedProd:1,inDev:0,pendingMerge:0,totalTokens:100,cacheHitPct:50,headlineText:'<img src=x onerror=alert(1)>'},
  categories:[{
    id:'features',label:'<script>bad()</script>',count:1,items:[{
      id:'x1',title:'<svg onload=alert(2)> Win',cause:'<b onclick=x()>Ask</b>',causeType:'jira',
      causeLabel:'Jira <img src=x>',repo:'"onmouseover="x',commits:['abc"><script>'],resolution:'in_prod',stageLabel:'<b>Prod</b>'
    }]
  }],
  markdownExecutive:'# Exec',markdownEngineering:'# Eng'
};
const hx=impBodyHtml(hostile,'exec');
chk(!hx.includes('<img')&&!hx.includes('<script>')&&!hx.includes('<svg')&&!hx.includes('<b>Prod</b>'),'no raw tags in hostile render');
chk(!hasInlineOn(hx),'no inline event handlers in hostile render');
chk(hx.includes('&lt;img src=x onerror=alert(1)&gt;'),'escaped headline present');
chk(hx.includes('&lt;svg onload=alert(2)&gt;'),'escaped win title present');
chk(hx.includes('&quot;onmouseover=&quot;'),'escaped attribute breakout');

// Local AI Summary UI + XSS escaping
const sampleAi=Object.assign({},sample,{aiProviders:[{id:'claude',label:'Claude Code'},{id:'agy',label:'Antigravity (agy)'}]});
const hAiBar=impBodyHtml(sampleAi,'exec',{prov:'auto',busy:false,err:'',res:{provider:'claude',providerLabel:'Claude Code',style:'executive',markdown:'# Wins\n<script>xss()</script>',cached:false}});
chk(hAiBar.includes('data-act="impAiGen"')&&hAiBar.includes('Claude Code')&&hAiBar.includes('Antigravity (agy)'),'renders local AI provider selector and button');
chk(hAiBar.includes('AI Leadership Summary')&&hAiBar.includes('data-act="impAiCopy"'),'renders AI summary panel and copy button');
chk(!hAiBar.includes('<script>xss()</script>')&&hAiBar.includes('&lt;script&gt;xss()&lt;/script&gt;'),'escapes HTML in AI markdown');
chk(!hasInlineOn(hAiBar),'zero inline handlers in AI summary panel');

// Top 10 Business Impacts + Approx AI cost + XSS escaping
const sampleTop=Object.assign({},sample,{
  summary:Object.assign({},sample.summary,{approxBuildCostUsd:18.45,costPerDeliverableUsd:1.54,costBasisNote:'Approx API cost'}),
  topImpacts:[{rank:1,title:'<img src=x onerror=alert(9)> Launched Insights',category:'New Features',repo:'paneboard',stageLabel:'Shipped to prod',resolution:'in_prod'}]
});
const hTop=impBodyHtml(sampleTop,'exec');
chk(hTop.includes('~$18.45')&&hTop.includes('Approx. AI cost'),'renders approx AI cost KPI');
chk(hTop.includes('Top 1 Business Impacts')&&hTop.includes('&lt;img src=x onerror=alert(9)&gt; Launched Insights'),'renders and escapes Top 10 impacts');
chk(!hasInlineOn(hTop),'zero inline handlers in Top 10 impacts');

console.log(JSON.stringify(bad));
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "imp.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [])


class GroupedSidebarAndPolishUiStatic(unittest.TestCase):
    def test_grouped_sidebar_preserves_all_routes_and_footer_settings(self):
        # Extract all route keys defined in index.html
        first = re.search(r"const ROUTES=\{(.*?)\};", HTML).group(1)
        keys = set(re.findall(r"([\w-]+):\['[^']+',\w+,'\w+'\]", first))
        for a, b in re.findall(r"ROUTES(?:\.(\w+)|\['([\w-]+)'\])=\[", HTML):
            keys.add(a or b)
        self.assertGreaterEqual(len(keys), 14, keys)
        m_core = re.search(r"const NAV_CORE=\[(.*?)\];", HTML)
        m_tools = re.search(r"const NAV_TOOLS=\[(.*?)\];", HTML)
        m_foot = re.search(r"const NAV_FOOT=\[(.*?)\];", HTML)
        self.assertTrue(m_core and m_tools and m_foot)
        core = re.findall(r"'([^']+)'", m_core.group(1))
        tools = re.findall(r"'([^']+)'", m_tools.group(1))
        foot = re.findall(r"'([^']+)'", m_foot.group(1))
        self.assertEqual(core, ["home", "live", "terminals", "sessions", "tasks", "insights"])
        self.assertEqual(foot, ["settings", "help"])
        self.assertEqual(set(core) | set(tools) | set(foot), keys)
        self.assertIn('<details class="nav-grp" data-nav="tools"', HTML)
        self.assertIn("Workspace &amp; Tools", HTML)
        self.assertIn("paneboard.navToolsOpen", HTML)
        self.assertIn("<span>Local workspace</span>", HTML)
        self.assertNotIn("<span>Free plan</span>", HTML)

    def test_home_kpi_chips_auto_fit_grid(self):
        self.assertIn("grid-template-columns:repeat(auto-fit,minmax(210px,1fr))", HTML)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_onboarding_renders_discovered_repos_and_escapes_xss(self):
        w4 = HTML[HTML.index("/* ---------- Wave 4:"):HTML.index("/* ---------- cross-tab sync:")]
        w4_pure = w4[w4.index("/*W4-PURE-START*/"):w4.index("/*W4-PURE-END*/")]
        i = w4.index("function obSection(")
        j = w4.find("\nfunction ", i + 1)
        ob_fn = w4[i:j]
        esc_line = re.search(r"const esc=.*\n", HTML).group(0)
        code = (
            esc_line
            + w4_pure
            + "\nvar OB={d:null,tab:'win',dismissed:false};function obEnsure(){}\n"
            + ob_fn
            + r"""
const bad=[];const chk=(c,m)=>{if(!c)bad.push(m)};
OB.d={
  needsOnboarding:true,platform:'windows',pty:{available:true,backend:'pywinpty'},
  terminalsEnabled:false,reposCount:0,bindHost:'127.0.0.1',
  tools:[{id:'claude',label:'Claude Code',found:true}],
  appTiles:[{name:'Grok'},{name:'Muse'}],
  discoveredRepos:[{name:'pane-app',source:'transcript'},{name:'<img src=x onerror=alert(1)>',source:'workspace'}]
};
const h=obSection();
chk(h.includes('Found 2 local repos on this machine:'),'shows discovered repos count');
chk(h.includes('pane-app'),'shows repo basename');
chk(!h.includes('<img')&&h.includes('&lt;img src=x onerror=alert(1)&gt;'),'escapes malicious repo name');
OB.d.discoveredRepos=[];
chk(!obSection().includes('Found 0 local'),'hides discovered strip when empty');
console.log(JSON.stringify(bad));
"""
        )
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "ob_disc.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [])


if __name__ == "__main__":
    unittest.main()
