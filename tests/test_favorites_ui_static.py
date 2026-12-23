"""Static checks of the Favourites page in index.html. Run: python -m unittest discover -s tests. Stdlib only (node optional)."""
import os
import re
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(HERE, "paneboard", "static", "index.html"), encoding="utf-8") as _fh:
    HTML = _fh.read()
START, END = HTML.index("/* ---------- Favourites:"), HTML.index("/* ---------- dialog ---------- */")
FV = HTML[START:END]
VAL = FV[FV.index("/*FV-VALIDATE-START*/"):FV.index("/*FV-VALIDATE-END*/")]


def run_node(body):
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "v.js")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(VAL + body)
        return subprocess.run(["node", p], capture_output=True, text=True, timeout=60)


class FavoritesUiStatic(unittest.TestCase):
    def test_route_nav_and_state(self):
        self.assertIn("ROUTES.favorites=['Favourites',vFavorites,'star']", HTML)
        self.assertIn("ICON.star=", HTML)
        self.assertIn("s.favorites=favClean(s.favorites);", HTML)  # old saved states without favorites get defaults
        self.assertIn("return {profile:{user:favUser(p.user)", FV)
        self.assertIn("return normalize(seed())", HTML)
        self.assertNotIn("favorites", HTML[HTML.index("function seed()"):HTML.index("function normalize(")])  # no preloaded data

    def test_user_text_is_escaped(self):
        body = FV[FV.index("function favCard"):FV.index("function favUndoable")]
        for field in ("f.title", "f.note", "f.owner", "f.repo", "d.desc", "d.lang", "p.name", "p.user", "p.bio", "m)", "FV.q"):
            for m in re.finditer(r"\+\s*" + re.escape(field) + r"(?!\w)", body):
                ctx = body[max(0, m.start() - 6):m.start()]
                self.assertIn("esc(", body[max(0, m.start() - 12):m.end() + 2], "unescaped %s near %s" % (field, ctx))
        self.assertNotIn("innerHTML=f.", FV)
        self.assertNotIn("eval(", FV)
        for bad in ("alert(", "confirm(", "prompt("):
            self.assertNotIn(bad, FV)
        self.assertIn("esc(favUrl(", FV.replace("esc(h)", "esc(favUrl("))  # card links use the validated url
        self.assertIn("h=favUrl(f.url)", FV)

    def test_external_links_are_safe(self):
        for a in re.findall(r"<a [^>]*>", FV):
            self.assertIn('rel="noopener noreferrer"', a)
            self.assertIn('target="_blank"', a)
        self.assertIn('loading="lazy"', FV)
        self.assertIn('alt="GitHub avatar of ', FV)
        self.assertIn("'error'", FV)  # initials fallback when the avatar fails

    def test_network_only_on_button(self):
        self.assertEqual(len(re.findall(r"\bfetch\(", FV)), 1)
        self.assertIn("fetch('https://api.github.com/repos/'+encodeURIComponent(f.owner)", FV)
        for bad in ("XMLHttpRequest", "sendBeacon", "WebSocket", "EventSource", "Authorization", "token"):
            self.assertNotIn(bad, FV)
        self.assertEqual(len(re.findall(r"favRefresh\(", HTML)), 2)  # definition + the click case
        self.assertIn("case 'refresh':favRefresh(id)", FV)
        self.assertNotRegex(FV, r"setTimeout\([^)]*favRefresh")
        render = FV[FV.index("function vFavorites"):FV.index("function favUndoable")]
        self.assertNotIn("fetch(", render)
        self.assertNotIn("favRefresh", render)
        self.assertIn("AbortController", FV)
        self.assertIn("10000", FV)
        for st in ("404", "403", "offline"):
            self.assertIn(st, FV)

    def test_accessible_controls(self):
        for t in ("Add my first favourite", "Load example favourites", "Move up", "Move down", "Export JSON", "Import JSON", "Refresh details", 'role="alert"'):
            self.assertIn(t, FV)
        self.assertIn("aria-pressed", FV)
        self.assertIn("toastUndo(", FV)
        css = "\n".join(re.findall(r"^\.fv-[^\n]*$", HTML, re.M))
        self.assertTrue(css)
        for n in re.findall(r"font-size:(\d+(?:\.\d+)?)px", css):
            self.assertGreaterEqual(float(n), 11)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_validator_matrix(self):
        r = run_node("""
const fails=[];const chk=(c,m)=>{if(!c)fails.push(m)};
['octocat','a','a-b','A1-b2-c3','x'.repeat(39)].forEach(u=>chk(favUser(u)===u,'user ok '+u));
['','-a','a-','a--b','a b','a/b','../x','x'.repeat(40),'a_b','javascript:alert(1)','a.b','<b>',' ','data:text/html,x'].forEach(u=>chk(favUser(u)==='','user bad '+u));
['https://example.com/x','http://example.com','HTTPS://Example.com/a?b=1'].forEach(u=>chk(favUrl(u),'url ok '+u));
['javascript:alert(1)','JaVaScRiPt:alert(1)','data:text/html,<b>x</b>','vbscript:x','file:///etc/passwd','ftp://example.com','//example.com','../x','https://exa mple.com','https://u:p@example.com/','https://u@example.com','https://','','   ',
 'https://example.com/\\u0000','https://example.com/'+'a'.repeat(500)].forEach(u=>chk(favUrl(u)==='','url bad '+u));
chk(JSON.stringify(favRepo('octocat/hello-world'))==='{"owner":"octocat","repo":"hello-world"}','repo short');
chk(favRepo('https://github.com/octocat/hello.git/tree/main').repo==='hello','repo url');
['../x','a/..','./a','a/b/c','a','javascript:alert(1)','https://evil.com/a/b','https://github.com/a','-a/b','a/b c','a/'+'b'.repeat(101),'a/<b>','data:x/y'].forEach(u=>chk(favRepo(u)===null,'repo bad '+u));
// import validator drops bad items, unknown fields, caps strings
const good={cat:'repo',owner:'octocat',repo:'hello',title:'T',extra:'zzz',evil:{a:1}};
const doc={app:'dock-favourites',version:1,profile:{user:'octocat',name:'N',bio:'B',x:1},items:[good,
 {cat:'repo',url:'javascript:alert(1)',title:'bad'},{cat:'app',url:'data:text/html,x',title:'bad'},{cat:'nope',url:'https://a.com',title:'x'},null,'str',7,
 {cat:'cli',url:'https://example.com/t',title:'Z'.repeat(500),note:'n'.repeat(900),pinned:'yes'}]};
const r=favParse(JSON.stringify(doc));
chk(!r.err,'parse ok');chk(r.data.items.length===2,'kept 2 got '+(r.data.items&&r.data.items.length));chk(r.dropped===6,'dropped '+r.dropped);
chk(!('extra' in r.data.items[0])&&!('evil' in r.data.items[0]),'unknown dropped');
chk(r.data.items[1].title.length===80&&r.data.items[1].note.length===300&&r.data.items[1].pinned===false,'caps');
chk(!('x' in r.data.profile),'profile unknown dropped');
chk(r.data.items[0].url==='https://github.com/octocat/hello','repo url derived');
chk(favParse('{bad').err,'bad json');chk(favParse('{"app":"other","version":1,"items":[]}').err,'wrong app');
chk(favParse('x'.repeat(1048577)).err,'size cap');
chk(favParse(JSON.stringify({app:'dock-favourites',version:1,items:Array(201).fill(good)})).err,'201 items');
chk(!favParse(JSON.stringify({app:'dock-favourites',version:1,items:Array(200).fill(good)})).err,'200 items');
const ids=favClean({items:[good,good]}).items.map(i=>i.id);chk(ids[0]!==ids[1],'unique ids');
// normalize default for old saved states and garbage
chk(JSON.stringify(favClean(undefined))==='{"profile":{"user":"","name":"","bio":""},"items":[]}','default');
chk(favClean('x').items.length===0&&favClean({items:'x'}).items.length===0,'garbage');
chk(favClean({profile:{user:'../x'}}).profile.user==='','bad user dropped');
console.log(JSON.stringify(fails));process.exit(fails.length?1:0);
""")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_undo_and_move_logic(self):
        src = FV[FV.index("function favUndoApply"):FV.index("function favAdd(")]
        src = src.replace("function favFind", "function favFindX")  # keep harness self-contained
        body = """
const fails=[];const chk=(c,m)=>{if(!c)fails.push(m)};
let S,FV={cat:'all',q:''},saved=0,undo=null;
const save=()=>{saved++},render=()=>{},toastUndo=(m,fn)=>{undo=fn};
const favVisible=()=>{const q=FV.q.trim().toLowerCase(),it=S.favorites.items.filter(f=>(FV.cat==='all'||f.cat===FV.cat)&&(!q||f.title.toLowerCase().indexOf(q)>-1));return it.filter(f=>f.pinned).concat(it.filter(f=>!f.pinned))};
const mk=(id,cat,pinned)=>({id,cat,title:id,pinned:!!pinned});
const ids=()=>S.favorites.items.map(x=>x.id).join(',');
const del=id=>favUndoable('r',()=>{S.favorites.items=S.favorites.items.filter(x=>x.id!==id)});
// undo restores only the removed item; later add/pin/reorder/removals survive
S={favorites:{profile:{user:''},items:[mk('a','app'),mk('b','app'),mk('c','app'),mk('d','app')]}};
del('b');const u1=undo;S.favorites.items.push(mk('e','app'));S.favorites.items[0].pinned=true;del('d');const u2=undo;
chk(ids()==='a,c,e','after dels '+ids());
u1();chk(ids()==='a,b,c,e','undo b only '+ids());chk(S.favorites.items[0].pinned===true,'pin kept');
u2();chk(ids()==='a,b,d,c,e','undo d at its own index '+ids());
u1();chk(S.favorites.items.filter(x=>x.id==='b').length===1,'no duplicate on repeat');
// original position gone -> end
S={favorites:{profile:{user:''},items:[mk('a','app'),mk('b','app'),mk('c','app')]}};
del('c');const u3=undo;S.favorites.items=[mk('a','app')];u3();chk(ids()==='a,c','end '+ids());
// bulk import undo removes only imported items, keeps later add and restores empty profile
S={favorites:{profile:{user:''},items:[mk('a','app')]}};
favUndoable('i',()=>{S.favorites.items.push(mk('x','app'),mk('y','app'));S.favorites.profile={user:'me'}});const u4=undo;
S.favorites.items.push(mk('z','app'));u4();chk(ids()==='a,z','import undo '+ids());chk(S.favorites.profile.user==='','profile restored');
S={favorites:{profile:{user:''},items:[mk('a','app')]}};
favUndoable('i',()=>{S.favorites.items.push(mk('x','app'));S.favorites.profile={user:'me'}});const u5=undo;
S.favorites.profile={user:'edited'};u5();chk(S.favorites.profile.user==='edited','later profile edit kept');
// move with category filter / search: nearest visible neighbour, same pinned group
S={favorites:{profile:{user:''},items:[mk('a1','a'),mk('b1','b'),mk('a2','a'),mk('b2','b'),mk('a3','a')]}};
FV.cat='a';favMove('a3',-1);chk(ids()==='a1,b1,a3,a2,b2','filtered up '+ids());
chk(favVisible().map(x=>x.id).join()==='a1,a3,a2','visible after up '+favVisible().map(x=>x.id));
favMove('a1',-1);chk(favVisible().map(x=>x.id).join()==='a1,a3,a2','top no-op');
favMove('a2',1);chk(favVisible().map(x=>x.id).join()==='a1,a3,a2','bottom no-op');
favMove('a1',1);chk(favVisible().map(x=>x.id).join()==='a3,a1,a2','down '+favVisible().map(x=>x.id));
FV.cat='all';FV.q='b';favMove('b2',-1);chk(favVisible().map(x=>x.id).join()==='b2,b1','search '+favVisible().map(x=>x.id));
// pinned group boundary: unpinned top item cannot move above a pinned one
FV.q='';S={favorites:{profile:{user:''},items:[mk('p','a',1),mk('u1','a'),mk('u2','a')]}};
chk(favMoveIn(S.favorites.items,favVisible(),'u1',-1)===false,'group edge');chk(ids()==='p,u1,u2','group edge order');
console.log(JSON.stringify(fails));process.exit(fails.length?1:0);
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "m.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(src + body)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_inline_script_syntax(self):
        scripts = re.findall(r"<script>(.*?)</script>", HTML, re.S)
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "inline.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(max(scripts, key=len))
            r = subprocess.run(["node", "--check", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)


    def test_repo_card_subtitle_not_repeated(self):
        self.assertIn("rp=f.owner?[f.owner,f.repo].join('/'):''", FV)
        self.assertIn("(rp&&f.title!==rp?'<p class=\"muted small\">'+esc(rp)+'</p>':'')", FV)
        self.assertRegex(HTML, r"\.field input\[type=password\],\.field textarea\{")

    def test_card_subtitle_hidden_when_equal_to_title(self):
        card = FV[FV.index("function favCard"):]
        self.assertIn("(rp&&f.title!==rp?'<p class=\"muted small\">'+esc(rp)+'</p>':'')", card)
        if not shutil.which("node"):
            return
        code = ("const esc=x=>x;const rp=(f)=>f.owner?[f.owner,f.repo].join('/'):'';"
                "const sub=f=>{const r=rp(f);return r&&f.title!==r?r:''};"
                "console.log(JSON.stringify([sub({title:'cli/cli',owner:'cli',repo:'cli'}),sub({title:'GH CLI',owner:'cli',repo:'cli'}),sub({title:'x',owner:'',repo:''})]));")
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "s.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.stdout.strip(), '["","cli/cli",""]', r.stderr)


W4_START = HTML.index("/* ---------- Wave 4:")
W4_END = HTML.index("/* ---------- cross-tab sync:", W4_START)
W4 = HTML[W4_START:W4_END]
W4_PURE = W4[W4.index("/*W4-PURE-START*/"):W4.index("/*W4-PURE-END*/")]


class Wave4FavoritesSafetyMobileStatic(unittest.TestCase):
    def test_zero_inline_event_handlers_in_index_html(self):
        hits = [m.group(0)[:80] for m in re.finditer(r"<[a-z][^>]*\bon[a-z]{2,20}\s*=", HTML, re.I)]
        self.assertEqual(hits, [])

    def test_launch_groups_and_pinned_commands_wiring(self):
        self.assertIn("s.launchGroups=lgClean(s.launchGroups);s.pinnedCommands=pcClean(s.pinnedCommands);", HTML)
        self.assertIn("w4FavSections()", FV)
        for token in (
            "Launch groups",
            "+ Save current layout",
            "Launch all",
            "Add launch group manually",
            "Pinned commands",
            "Run in\\u2026",
            "never pre-approved",
            "tmSendNow(target,c.command,true,'')",
            'data-w4="lgSnap"',
            'data-w4="lgLaunch"',
            'data-w4="lgDel"',
            'data-w4="pcRun"',
            'data-w4="pcDel"',
        ):
            self.assertIn(token, W4, token)
        # Never preloaded in seed()
        seed_src = HTML[HTML.index("function seed()"):HTML.index("function normalize(")]
        self.assertNotIn("launchGroups", seed_src)
        self.assertNotIn("pinnedCommands", seed_src)

    def test_settings_safety_and_audit_panel(self):
        self.assertIn("+w4SafetySection()+ciSection()+jiSection()", HTML)
        for token in (
            "Safety &amp; Audit",
            "Bind 127.0.0.1 (locked)",
            "Confirm risky input (locked)",
            "Dynamic SHA-256 CSP (active)",
            "X-Paneboard-Token / CSRF",
            "Open Audit log",
            'data-w4="safAudit"',
            'data-w4="safKsAsk"',
            "/api/terminals/killswitch",
        ):
            self.assertIn(token, W4, token)

    def test_mobile_glance_bar_and_css(self):
        self.assertIn("w4GlanceHtml()", HTML)
        self.assertIn("Mobile glance summary", W4)
        for label in ("<span>Live</span>", "<span>Wait</span>", "<span>Err</span>"):
            self.assertIn(label, W4)
        self.assertRegex(
            HTML,
            r"@media \(max-width:640px\)\{\s*\.w4-glance\{display:grid;grid-template-columns:repeat\(3,minmax\(0,1fr\)\)\}\s*\.tm-grid\{grid-template-columns:minmax\(0,1fr\)\}",
        )

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_launch_groups_and_pinned_commands_node_behavior(self):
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
            + "\nvar W4={lgBusy:false,pcSid:'s1'};var S={launchGroups:[],pinnedCommands:[]};"
            + "var TM={st:{enabled:true,killSwitch:{tripped:false},adapters:[{id:'claude',name:'Claude Code',installed:true},{id:'shell:pwsh',name:'PowerShell',installed:true},{id:'codex',name:'Codex',installed:false}],repos:[{id:'r0123456789',name:'pane-app'}]},sessions:[],buf:{},layout:1,panes:[],sel:'',stick:false};"
            + "var location={hash:'#/favorites'};var toasts=[],posts=[],sends=[],layouts=[],pausedCalls=[];"
            + "function route(){return location.hash.replace(/^#\\/?/,'').split('/')[0]||'home'}"
            + "function toast(m){toasts.push(String(m))}"
            + "function render(){}function renderSoon(){}function tmPatch(){}"
            + "function tmBuf(sid){return TM.buf[sid]||(TM.buf[sid]={status:''})}"
            + "function tmSetLayout(n){layouts.push(n);TM.layout=n}"
            + "function bpOnPaused(j,ad,rp){pausedCalls.push({j,ad,rp})}"
            + "var postImpl=(p,b)=>Promise.resolve({ok:true,status:201,j:{session:{id:'s_'+b.adapter,adapter:b.adapter,repo:b.repo,status:'running'}}});"
            + "var answers=[],asked=[];function lgAsk(g,it,i){asked.push(it.adapter);return Promise.resolve(answers.shift()||'open')}"
            + "function tmPost(p,b,ms){posts.push({p,b,ms});return postImpl(p,b)}"
            + "function tmSendNow(sid,cmd,enter,tok){sends.push({sid,cmd,enter,tok});return Promise.resolve('ok')}"
            + "\n"
            + grab("w4ItemAvail")
            + "\n"
            + grab("lgLaunch")
            + "\n"
            + grab("pcRun")
            + r"""
(async()=>{
  const bad=[];const chk=(c,m)=>{if(!c)bad.push(m)};

  // 1. Normalization strictly strips env/cwd/path/argv/preApproved/confirm_token and rejects paths as repo IDs
  const lg=lgClean([
    {id:'g1',name:'FE morning',layout:2,env:{SECRET:'abc'},cwd:'/home/me',items:[
      {adapter:'claude',repo:'r0123456789',env:{API_KEY:'sk-123'},path:'C:\\Users\\me\\repo',argv:['--danger']},
      {adapter:'wrap',repo:'r0123456789'},
      {adapter:'shell:pwsh',repo:'C:\\Users\\me\\repo'},
      {adapter:'shell:pwsh',repo:'r0123456789'}
    ]},
    {name:'',items:[{adapter:'claude',repo:'r0123456789'}]},
    {name:'No valid items',items:[{adapter:'wrap',repo:'r0123456789'}]}
  ]);
  chk(lg.length===1,'keeps 1 valid group');
  chk(lg[0].name==='FE morning'&&lg[0].layout===2&&lg[0].items.length===2,'2 valid items kept');
  chk(Object.keys(lg[0]).sort().join(',')==='id,items,layout,name','group has only allowlisted keys');
  chk(Object.keys(lg[0].items[0]).sort().join(',')==='adapter,repo','item has only adapter and repo (no env/path)');

  // 2. Snapshot stores only name, layout, items:[{adapter,repo}] and skips exited + wrap sessions
  const snap=lgSnapshot([
    {id:'a',adapter:'claude',repo:'r0123456789',status:'running',env:{K:'v'},cwd:'/tmp/x'},
    {id:'b',adapter:'wrap',repo:'r0123456789',status:'running'},
    {id:'c',adapter:'shell:pwsh',repo:'r0123456789',status:'exited'},
    {id:'d',adapter:'shell:pwsh',repo:'r0123456789',status:'running'}
  ],2,'FE morning',{d:{status:'exited'}});
  chk(snap&&snap.name==='FE morning'&&snap.layout===2&&snap.items.length===1,'snapshot excludes wrap and exited');
  chk(Object.keys(snap.items[0]).sort().join(',')==='adapter,repo','snapshot item strips env/cwd');

  // 3. Pinned commands sanitizer strips unknown/pre-approval fields
  const pcs=pcClean([
    {label:'Tests',command:'pytest -q',hint:'any shell',preApproved:true,confirm_token:'forged',env:{X:'1'}},
    {label:'Empty',command:'   '}
  ]);
  chk(pcs.length===1&&Object.keys(pcs[0]).sort().join(',')==='command,hint,id,label','pinned command keeps only allowlisted keys');

  // 4. lgLaunch skips unavailable adapter/repo, launches sequentially, opens #/terminals in layout, partial toast
  S.launchGroups=[{id:'g_fe',name:'FE morning',layout:2,items:[
    {adapter:'claude',repo:'r0123456789'},
    {adapter:'codex',repo:'r0123456789'},
    {adapter:'shell:pwsh',repo:'r0123456789'}
  ]}];
  posts=[];toasts=[];layouts=[];
  await lgLaunch('g_fe');
  chk(posts.length===2&&posts[0].p==='/api/terminals'&&posts[0].b.adapter==='claude'&&posts[1].b.adapter==='shell:pwsh','sequential launch skips unavailable codex');
  chk(layouts[0]===2&&location.hash==='#/terminals','opens #/terminals in group layout');
  chk(toasts.some(t=>t.includes('2 of 3')&&t.includes('1 skipped')),'partial launch toast shown');

  // 5. lgLaunch refuses when kill switch is tripped
  TM.st.killSwitch.tripped=true;posts=[];
  chk((await lgLaunch('g_fe'))==='killswitch'&&posts.length===0,'kill switch blocks launch group');
  TM.st.killSwitch.tripped=false;

  // 5b. every pane is asked for: skip leaves it closed, stop ends the run
  posts=[];asked=[];answers=['skip','open'];
  await lgLaunch('g_fe');
  chk(asked.join(',')==='claude,shell:pwsh'&&posts.length===1&&posts[0].b.adapter==='shell:pwsh','skip opens only the accepted pane');
  posts=[];asked=[];answers=['stop'];
  await lgLaunch('g_fe');
  chk(asked.length===1&&posts.length===0,'stop opens nothing further');

  // 6. pcRun routes straight through tmSendNow(sid, cmd, true, '') (empty token, never pre-approved)
  S.pinnedCommands=pcs;sends=[];
  await pcRun(pcs[0].id,'s_live1');
  chk(sends.length===1&&sends[0].sid==='s_live1'&&sends[0].cmd==='pytest -q'&&sends[0].enter===true&&sends[0].tok==='','pcRun routes through tmSendNow with empty token');

  // 7. Mobile glance counters
  const gc=w4GlanceCounts([
    {id:'1',status:'running'},{id:'2',status:'waiting'},{id:'3',status:'error'},{id:'4',status:'exited'},{id:'5',status:'idle'}
  ],{'5':{status:'waiting'}});
  chk(gc.live===3&&gc.wait===2&&gc.err===1,'glance counts Live|Wait|Err with buffer override: '+JSON.stringify(gc));

  console.log(JSON.stringify(bad));
})().catch(e=>{console.error(e);process.exit(1)});
"""
        )
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "w4_fav.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout.strip().splitlines()[-1], "[]")


if __name__ == "__main__":
    unittest.main()
