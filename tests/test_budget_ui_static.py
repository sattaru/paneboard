"""Static + node checks of the Token budget card and Home chip in index.html. Run: python -m unittest tests.test_budget_ui_static."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = open(os.path.join(HERE, "paneboard", "static", "index.html"), encoding="utf-8").read()
S = HTML.index("/* ---------- Token budget")
BUD = HTML[S:HTML.index("function tokBlockCard(", S)]
PURE = BUD[BUD.index("/*BUD-START*/"):BUD.index("/*BUD-END*/")]


class BudgetUiStatic(unittest.TestCase):
    def test_wiring(self):
        self.assertIn("fetch('/api/budget',{cache:'no-store'})", BUD)
        self.assertIn("+usageSection()+budSection()+tokSection()+insSection()+", HTML)
        self.assertIn("budChip()+", HTML)
        self.assertEqual(len(re.findall(r"fetch\('/api/budget'", HTML)), 1)

    def test_read_only_and_text_safe(self):
        self.assertNotRegex(BUD, r"method\s*:\s*['\"](POST|PUT|DELETE|PATCH)")
        self.assertNotIn("innerHTML=", BUD.replace(" ", ""))
        # every server-derived string goes through esc()
        for frag in ("esc(text)", "esc(r.label", "esc(w.text)", "esc(w.word)", "esc(d.note)", "esc(insNum(r.used)"):
            self.assertIn(frag, BUD, frag)

    def test_hidden_tab_and_quiet_failure(self):
        self.assertIn("document.visibilityState!=='visible'", BUD.split("function budFetch")[1].split("function budEnsure")[0])
        self.assertIn("document.visibilityState!=='visible'", BUD.split("function budEnsure")[1].split("function budChip")[0])
        self.assertIn("if(BUD.err||!d)return ''", BUD)
        self.assertIn("BUD.retried", BUD)  # warming re-polls once
        self.assertIn("Calculating...", BUD)

    def test_not_configured_copy(self):
        for t in ("Token budget is not set", "<code>budgets</code>", "docs/config.md", "dailyTokens", "weeklyTokens"):
            self.assertIn(t, BUD, t)

    def test_not_colour_alone(self):
        self.assertIn("' of '+k[1]+' budget'", BUD)
        for w in ("Over budget", "Close to the limit", "On track"):
            self.assertIn(w, BUD)
        self.assertIn("role=\"meter\"", BUD)
        self.assertNotRegex(BUD, r"#[0-9a-fA-F]{3,6}\b")  # tokens only, no hard-coded colours

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_rows_behave(self):
        code = PURE + r"""
const cfg={configured:true,status:'ready',daily:{limit:100,used:82,pct:82,level:'warn'},weekly:{limit:1000,used:1200,pct:120,level:'over'}};
const ok={configured:true,daily:{limit:100,used:5,pct:5,level:'ok'}};
console.log(JSON.stringify([budValid({configured:false}),budValid(cfg),budValid({configured:true}),budValid({configured:true,daily:{limit:1,used:1,pct:1,level:'x'}}),budValid(null),
 budRows({configured:false}).length,budRows(cfg).map(r=>[r.text,r.band,r.width]),budWorst(cfg).key,budWorst(ok),budRows({configured:true,daily:{limit:100,used:99,pct:99.9,level:'warn'}})[0].text]));
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "b.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
        o = json.loads(r.stdout)
        self.assertEqual(o[:6], [True, True, False, False, False, 0], r.stderr)
        self.assertEqual(o[6], [["82% of daily budget", "a", 82], ["120% of weekly budget", "r", 100]])
        self.assertEqual((o[7], o[8], o[9]), ("weekly", None, "99.9% of daily budget"))


W4_START = HTML.index("/* ---------- Wave 4:")
W4_END = HTML.index("/* ---------- cross-tab sync:", W4_START)
W4 = HTML[W4_START:W4_END]
W4_PURE = W4[W4.index("/*W4-PURE-START*/"):W4.index("/*W4-PURE-END*/")]


class Wave4BudgetPauseAndOnboardingStatic(unittest.TestCase):
    def test_zero_inline_event_handlers_and_syntax(self):
        hits = [m.group(0)[:80] for m in re.finditer(r"<[a-z][^>]*\bon[a-z]{2,20}\s*=", HTML, re.I)]
        self.assertEqual(hits, [])
        if shutil.which("node"):
            scripts = re.findall(r"<script>(.*?)</script>", HTML, re.S)
            with tempfile.TemporaryDirectory() as td:
                p = os.path.join(td, "inline.js")
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(max(scripts, key=len))
                r = subprocess.run(["node", "--check", p], capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_budget_pause_and_override_static(self):
        self.assertIn("bpBudToggleHtml(d)", BUD)
        self.assertIn("bpTermBannerHtml()", HTML)
        self.assertIn("budget_paused", HTML)
        for token in (
            "/api/terminals/budget-pause",
            "Pause new launches",
            "Resume launches",
            "Budget pause active",
            "Launch anyway (override)",
            "override_budget:true",
            "Token budget pause",
            'data-w4="bpToggle"',
            'data-w4="bpResume"',
            'data-w4="bpOverride"',
        ):
            self.assertIn(token, W4, token)

    def test_onboarding_banner_static(self):
        self.assertIn("fetch('/api/onboarding/status',{cache:'no-store'", W4)
        self.assertIn("paneboard.obDismissed", W4)
        # Lazy on #/home and #/terminals, never called unconditionally in boot()
        boot = HTML[HTML.index("function boot(){"):HTML.index("/* ---------- local data file")]
        self.assertNotIn("obFetch", boot)
        self.assertNotIn("obEnsure", boot)
        self.assertIn("obSection()", HTML[HTML.index("function vHome()"):HTML.index("function vTasks()")])
        self.assertIn("obSection()", HTML[HTML.index("function vTerminals()"):HTML.index("ROUTES.terminals=")])
        for token in (
            "Setup Paneboard",
            "Bound to ",
            "are app tiles",
            "Windows PowerShell",
            "macOS zsh",
            "PANEBOARD_TERMINALS=1",
            "paneboard.config.json",
            'data-w4="obDismiss"',
            'data-w4="obTab"',
            'data-w4="obCopyCmd"',
            'data-w4="obCopyCfg"',
        ):
            self.assertIn(token, W4, token)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_budget_pause_and_onboarding_node_behavior(self):
        def grab(name):
            i = W4.index("function " + name + "(")
            j = W4.find("\nfunction ", i + 1)
            if j < 0:
                j = W4.find("\ndocument.addEventListener", i + 1)
            return W4[i:j if j > 0 else len(W4)]

        esc_line = re.search(r"const esc=.*\n", HTML).group(0)
        code = (
            esc_line
            + W4_PURE
            + "\nvar TM={st:{enabled:true,budgetPause:{paused:false,reason:''}},sessions:[],buf:{},launching:false,stick:false,alert:''};"
            + "var BUD={d:{configured:true,pauseOnCap:true,budgetPause:{paused:false,reason:''}}};"
            + "var BP={busy:false,pending:null};"
            + "var OB={d:null,loading:false,err:false,at:1,seq:0,tab:'win',dismissed:false};"
            + "var posts=[],toasts=[],lives=[],focused=[];"
            + "function route(){return 'terminals'}function render(){}function renderSoon(){}function tmPatch(){}"
            + "function obEnsure(){}function toast(m){toasts.push(String(m))}function tmLive(m){lives.push(String(m))}"
            + "function tmFocusPane(id){focused.push(id)}function tmBuf(id){return TM.buf[id]||(TM.buf[id]={})}"
            + "function tmMsg(r,w){return (r&&r.j&&r.j.message)||('err '+w)}function tmFail(e){return {net:true}}"
            + "var postImpl=()=>Promise.resolve({ok:true,status:200,j:{ok:true,budgetPause:{paused:true,reason:'Token budget pause'}}});"
            + "function tmPost(p,b,ms){posts.push({p,b,ms});return postImpl(p,b)}"
            + "\n"
            + grab("obSection")
            + "\n"
            + grab("bpBudToggleHtml")
            + "\n"
            + grab("bpTermBannerHtml")
            + "\n"
            + grab("bpSetPaused")
            + "\n"
            + grab("bpOnPaused")
            + "\n"
            + grab("bpLaunchAnyway")
            + r"""
(async()=>{
  const bad=[];const chk=(c,m)=>{if(!c)bad.push(m)};

  // 1. Budget toggle button on Insights card
  const t0=bpBudToggleHtml(BUD.d);
  chk(t0.includes('Pause new launches')&&t0.includes('data-w4="bpToggle"'),'shows Pause new launches when active');

  // 2. Calling bpSetPaused(true) posts to /api/terminals/budget-pause and updates banner
  await bpSetPaused(true,'Token budget pause');
  chk(posts.length===1&&posts[0].p==='/api/terminals/budget-pause'&&posts[0].b.paused===true&&posts[0].b.reason==='Token budget pause','posts budget-pause');
  chk(bpBudToggleHtml(BUD.d).includes('Resume launches'),'switches to Resume launches');
  const b1=bpTermBannerHtml();
  chk(b1.includes('Budget pause active')&&b1.includes('Resume launches'),'shows amber banner on terminals');

  // 3. 409 budget_paused -> Launch anyway (override) posts override_budget: true
  bpOnPaused({error:'budget_paused',message:'New launches are paused due to token budget.'},'claude','r0123456789');
  const b2=bpTermBannerHtml();
  chk(b2.includes('Launch anyway (override)')&&b2.includes('data-w4="bpOverride"'),'shows override button on 409');
  posts=[];
  postImpl=()=>Promise.resolve({ok:true,status:201,j:{session:{id:'s_ov1',adapter:'claude',repo:'r0123456789',status:'running'}}});
  const ovRes=await bpLaunchAnyway();
  chk(ovRes==='ok'&&posts.length===1&&posts[0].p==='/api/terminals'&&posts[0].b.override_budget===true&&posts[0].b.adapter==='claude','override_budget:true sent');
  chk(focused[0]==='s_ov1','focuses launched override session');

  // 4. Onboarding PTY labels + snippets + escaping + dismissal
  chk(obPtyLabel({platform:'windows',pty:{available:true,backend:'pywinpty'}})==='Windows \u00b7 pywinpty','win pywinpty label');
  chk(obPtyLabel({platform:'macos',pty:{available:true,backend:'stdlib-pty'}})==='macOS \u00b7 stdlib pty','macos stdlib pty label');
  chk(obPtyLabel({platform:'linux',pty:{available:false,backend:'pipe-fallback'}})==='Linux \u00b7 pipe fallback','pipe fallback label');
  chk(obSnippet('win').includes('$env:PANEBOARD_TERMINALS')&&obSnippet('mac').includes('PANEBOARD_TERMINALS=1'),'win + mac snippets');
  OB.d={needsOnboarding:true,platform:'windows',pty:{available:true,backend:'pywinpty'},terminalsEnabled:false,reposCount:0,bindHost:'127.0.0.1',
    tools:[{id:'claude',label:'Claude Code',found:true},{id:'codex',label:'Codex <x>',found:false}],
    appTiles:[{name:'Grok'},{name:'Muse'}]};
  const obH=obSection();
  chk(obH.includes('Setup Paneboard')&&obH.includes('Windows \u00b7 pywinpty')&&obH.includes('Bound to 127.0.0.1 only')&&obH.includes('Grok &amp; Muse'),'onboarding renders pills and app tiles');
  chk(obH.includes('Codex &lt;x&gt;')&&!obH.includes('Codex <x>'),'escapes tool labels');
  OB.dismissed=true;
  chk(obSection()==='','hidden when dismissed');
  OB.dismissed=false;OB.d.needsOnboarding=false;
  chk(obSection()==='','hidden when needsOnboarding is false');

  console.log(JSON.stringify(bad));
})().catch(e=>{console.error(e);process.exit(1)});
"""
        )
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "w4_bud.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.strip().splitlines()[-1], "[]")


if __name__ == "__main__":
    unittest.main()
