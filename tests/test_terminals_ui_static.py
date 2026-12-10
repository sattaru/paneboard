"""Static checks of the Terminals page in index.html. Run: python -m unittest tests.test_terminals_ui_static. Stdlib only (node optional)."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTML = open(os.path.join(HERE, "paneboard", "static", "index.html"), encoding="utf-8").read()
START = HTML.index("/* ---------- Terminals:")
TB = HTML[START:HTML.index("/* ---------- MCP:", START)]
CSS = "\n".join(re.findall(r"^\.tm-[^\n]*$", HTML, re.M))
CONTRACT = {
    "/api/terminals/status", "/api/terminals", "/api/terminals/external",
    "/api/terminals/'+encodeURIComponent(sid)+'/read?since=",
    "/send", "/deny", "/key", "/kill", "/approve",
    "/api/terminals/broadcast", "/api/terminals/relay",
    "/api/terminals/killswitch", "/api/terminals/audit?n=50",
}


class TerminalsUiStatic(unittest.TestCase):
    def test_route_and_nav_gating(self):
        self.assertIn("ROUTES.terminals=['Terminals',vTerminals,'term']", TB)
        self.assertIn("ICON.term=", TB)
        # nav is built from ROUTES; the Terminals link is removed unless the last status said enabled:true
        self.assertIn("Object.keys(ROUTES).map(k=>'<a href=\"#/'+k+'\"", HTML)
        self.assertIn("if(!(TM.st&&TM.st.enabled)){const a=$('#nav a[href=\"#/terminals\"]');a&&a.remove()}", HTML)
        self.assertLess(HTML.index("a[href=\"#/terminals\"]"), HTML.index("$('#pins').innerHTML="))
        self.assertIn("typeof r.j.enabled==='boolean'", TB)
        self.assertIn("r.status===404?'no-support'", TB)

    def test_states_and_copy(self):
        for t in ("This server has no terminal support.", "Retry", "Terminals are off", "No terminals yet", "Launch a terminal",
                  "line-based; full-screen TUIs need pywinpty on Windows", "Trip kill switch", "Reset kill switch",
                  "Jump to latest", "Show audit log", "Tamper warning", "Log chain verified", "Send anyway", "Cancel",
                  "phone/desktop app, opened outside Paneboard", "rel=\"noopener noreferrer\"", "st.howToEnable", "(not installed: ",
                  "This confirmation expired. Nothing was sent.", "cannot be overridden"):
            self.assertIn(t, TB, t)
        self.assertIn("disabled", re.search(r"'<option value=\"'\+esc\(a\.id\)[^\n]*", TB).group(0))

    def test_endpoints_only_contract(self):
        urls = re.findall(r"'(/api/[^']*)'", TB)
        self.assertTrue(urls)
        for u in urls:
            self.assertTrue(any(u.startswith(c.split("'")[0]) for c in CONTRACT), u)
        for p in ("'/api/terminals/status'", "'/api/terminals'", "'/api/terminals/audit?n=50'", "'/api/terminals/killswitch'",
                  "'/read?since='", "'/send'", "'/deny'", "'/key'", "'/kill'"):
            self.assertIn(p, TB)
        self.assertEqual(sorted(set(re.findall(r"/api/(?!terminals)\w+", TB))), [])
        self.assertIn("encodeURIComponent(sid)", TB)
        self.assertIn("encodeURIComponent(b.seq)", TB)

    def test_every_post_uses_csrf_helper(self):
        self.assertNotIn("fetch(", TB)
        self.assertNotIn("method:'POST'", TB)
        self.assertNotIn("XMLHttpRequest", TB)
        posts = re.findall(r"tmPost\(", TB)
        self.assertGreaterEqual(len(posts), 7)
        self.assertIn("function tmPost(path,body,ms){try{return calWrite('POST',path,body,false,ms)", TB)
        self.assertIn("h['X-Dock-Token']=tok", HTML)  # calReq sends the token calWrite fetched from /api/csrf
        # reads use the no-token GET helper only
        self.assertEqual(len(re.findall(r"calReq\(", TB)), 1)
        self.assertIn("calReq('GET',url)", TB)

    def test_dynamic_fields_escaped(self):
        fields = ("s.id", "s.name", "s.adapter", "s.repo", "a.id", "a.name", "a.note", "a.mode", "r.id", "r.name", "st.howToEnable", "ks.reason",
                  "v.message", "TM.err", "TM.alert", "TM.netErr", "b.exit", "x[1]", "nm", "lim", "n", "cur.mode", "cur.note", "a.u", "a.n",
                  "b.dataset.sid", "TM.draft[TM.sel]", "rows.length")
        for f in fields:
            m = re.search(r"'\s*\+\s*" + re.escape(f) + r"\s*\+\s*'", TB)
            self.assertIsNone(m, "unescaped %s near %s" % (f, m and TB[max(0, m.start() - 40):m.end() + 10]))
        for f in ("esc(s.id)", "esc(nm)", "esc(a.name)", "esc(r.name)", "esc(st.howToEnable)", "esc(TM.alert)", "esc(v.message", "esc(a.u)",
                  "esc(a.n)", "esc(TM.draft[TM.sel]||'')"):
            self.assertIn(f, TB, f)
        for f in ("f.t", "r&&r.level||''"):
            self.assertIn("esc(" + f, TB)

    def test_no_innerhtml_with_server_data_and_no_dangerous_calls(self):
        writes = re.findall(r"innerHTML\s*=\s*([^;\n]+)", TB)
        self.assertEqual(writes, ["html"])  # tmPatchEl only; html comes from tmTopHtml/tmTabsHtml/tmCtlHtml (all esc())
        for call in ("tmPatchEl('tmTop',tmTopHtml())", "tmPatchEl('tmTabs',tmTabsHtml())", "tmPatchEl('tmCtl',tmCtlHtml())"):
            self.assertIn(call, TB)
        for bad in ("alert(", "confirm(", "prompt(", "eval(", "new Function", "document.write", "outerHTML", "insertAdjacentHTML", "onclick=", "onerror="):
            self.assertNotIn(bad, TB)
        self.assertNotIn("go.onclick", TB)
        # output and modal fields use textContent
        self.assertIn("pre.textContent=b.lines.join", TB)
        for t in ("li.textContent=String(r)", "pv.textContent=String(c.preview==null?'':c.preview)", "d.textContent=", "err.textContent="):
            self.assertIn(t, TB, t)
        # the confirm modal never uses innerHTML at all
        modal = TB[TB.index("function tmConfirmOpen"):TB.index("function tmSendNow")]
        self.assertNotIn("innerHTML", modal)
        # app tile links
        self.assertIn("function tmSafeUrl", TB)
        self.assertIn("x.protocol==='https:'||x.protocol==='http:'", TB)
        self.assertEqual(len(re.findall(r'target="_blank"', TB)), len(re.findall(r'rel="noopener noreferrer"', TB)))

    def test_output_ring_scroll_and_polling(self):
        self.assertIn("TM_LINES=2000", TB)
        self.assertIn("b.lines.slice(b.lines.length-TM_LINES)", TB)
        self.assertIn("tmStrip(text)", TB)
        self.assertIn("TM.stick", TB)
        self.assertIn("p.scrollHeight-p.scrollTop-p.clientHeight<24", TB)
        self.assertIn("data-tm=\"jump\"", TB)
        self.assertIn("r.j.truncated", TB)
        self.assertIn("Older output was dropped", TB)
        tick = TB[TB.index("function tmTick"):TB.index("function tmChip")]
        self.assertIn("document.visibilityState!=='visible'", tick)
        self.assertIn("route()!=='terminals'", tick)
        self.assertIn("b.status!=='exited'", tick)  # no read for an exited session
        self.assertIn("TM.back=Math.min(5000,TM.back*2)", tick)
        self.assertIn("TM.back=700", tick)
        self.assertIn("'/read?since='", tick)
        self.assertIn("tmSchedule(cur&&!cur.gone&&cur.status!=='exited'?TM.back:1500)", tick)
        self.assertIn("document.addEventListener('visibilitychange'", TB)
        self.assertIn("clearTimeout(TM.pt)", TB)
        self.assertIn("document.visibilityState==='visible'&&TM.st&&TM.st.enabled", TB)

    def test_confirm_modal_trap_deny_never_auto_confirm_no_override(self):
        m = TB[TB.index("function tmConfirmOpen"):TB.index("function tmSendNow")]
        self.assertIn("role','alertdialog'", m)
        self.assertIn("aria-modal", m)
        self.assertIn("aria-live','assertive'", m)
        self.assertIn("e.key==='Escape'", m)
        self.assertRegex(m, r"Escape'\)\{[^}]*deny\(\)")
        self.assertIn("e.key==='Tab'", m)
        self.assertIn("e.preventDefault()", m)
        self.assertIn("no.focus()", m)  # default focus is Cancel, never "Send anyway"
        self.assertNotIn("go.focus()", m.split("tmLive('Confirmation needed")[0].split("go.addEventListener")[0])
        self.assertIn("'/deny',{token:c.token}", m)
        self.assertEqual(len(re.findall(r"tmSendNow\(", m)), 1)  # the only send path is the user's click on "Send anyway"
        self.assertEqual(len(re.findall(r"\.click\(\)|dispatchEvent", TB)), 0)
        self.assertEqual(len(re.findall(r"confirm_token", TB)), 1)
        self.assertIn("if(token)body.confirm_token=token", TB)
        self.assertIn("tmConfirmOpen({sid,text,enter,token:j.token", TB)
        self.assertIn("document.removeEventListener('keydown',key,true)", m)  # trap released on close
        # blocked: reasons shown, no override control, nothing retried with a token
        s = TB[TB.index("function tmSendNow"):TB.index("function tmSend(")]
        blocked = s[s.index("j.error==='blocked'"):s.index("if(token&&")]
        self.assertIn("This cannot be overridden", blocked)
        self.assertNotIn("confirm_token", blocked)
        self.assertNotIn("tmConfirmOpen", blocked)
        self.assertNotIn("tmSendNow", blocked)
        self.assertNotRegex(TB.lower(), r"override|force|bypass")  # only the "cannot be overridden" sentence may mention it
        # expired token path offers a re-send
        self.assertIn("go.textContent='Send again'", m)

    def test_input_bar_and_keys(self):
        self.assertIn("e.key==='Enter'&&!e.shiftKey&&!e.isComposing", TB)
        self.assertIn("placeholder=\"Type, Enter to send, Shift+Enter for a new line\"", TB)
        keys = re.search(r"const TM_KEYS=\[(.*?)\];", TB).group(1)
        self.assertEqual(re.findall(r"\['([a-z-]+)'", keys), ["ctrl-c", "esc", "enter", "up", "down", "tab"])
        self.assertIn("TM_KEYS.some(x=>x[0]===k)", TB)  # only allowlisted keys are posted
        self.assertIn("e.disabled=off", TB)
        self.assertIn("tmSessStatus(s)==='exited'||trip", TB)
        self.assertIn("Kill switch is on; reset it to send.", TB)
        self.assertIn("TM.draft[TM.sel]=e.target.value", TB)

    def test_status_chips_not_colour_alone(self):
        for k in ("running", "idle", "waiting", "exited", "error"):
            self.assertRegex(TB, r"%s:\['\\u[0-9A-F]{4}','[A-Z]" % k)
        self.assertIn("aria-hidden=\"true\">'+x[0]+'</span> '+esc(x[1])", TB)
        self.assertIn('id="tmLive" role="status" aria-live="polite"', TB)

    def test_css_min_size_scroll_theme_and_mobile(self):
        self.assertTrue(CSS)
        for px in re.findall(r"font-size:(\d+(?:\.\d+)?)px", CSS):
            self.assertGreaterEqual(float(px), 11)
        for px in re.findall(r"font:(?:\w+ )?(\d+(?:\.\d+)?)px", CSS):
            self.assertGreaterEqual(float(px), 12)
        self.assertRegex(CSS, r"\.tm-tabs\{[^}]*overflow-x:auto")
        self.assertRegex(CSS, r"\.tm-tabs\{[^}]*max-width:100%")
        self.assertRegex(CSS, r"\.tm-out\{[^}]*min-width:0")
        self.assertRegex(CSS, r"\.tm-out\{[^}]*overflow:auto")
        self.assertRegex(CSS, r"\.tm-out\{[^}]*monospace")
        self.assertNotRegex(CSS, r"transition|animation")
        self.assertNotRegex(CSS, r"#[0-9a-fA-F]{3,6}\b|rgb\((?!a)")  # colours come from theme tokens (modal scrim uses rgba only)
        self.assertIn("prefers-reduced-motion:reduce", HTML)
        self.assertIn("data-tm=\"jump\"", TB)

    def test_a11y(self):
        for t in ('aria-label="Terminal sessions"', 'aria-label="Terminal output"', 'role="log"', 'aria-pressed="', 'aria-expanded="',
                  '<label class="sr" for="tmIn">', 'aria-label="Send \'+k[1]+\' key"', '<caption class="sr">', 'scope="col"',
                  'role="alert"', "aria-labelledby", "aria-describedby"):
            self.assertIn(t, TB, t)

    def test_disabled_buttons_share_one_style(self):
        self.assertIn('.btn:disabled,.btn[aria-disabled="true"],button:disabled{opacity:.6;cursor:not-allowed}', HTML)
        self.assertIn(".btn:disabled:hover", HTML)
        self.assertRegex(HTML, r"\.btn\.primary:disabled[^{]*\{background:var\(--glass-2\);color:var\(--muted\)")
        css = HTML[HTML.index(".btn:disabled,.btn[aria-disabled"):HTML.index(".btn.sm{")]
        self.assertNotRegex(css, r"#[0-9a-fA-F]{3,6}\b")  # tokens only, so both themes work

    def test_status_problem_banner_static(self):
        i = TB.index("if(st.problem)")
        line = TB[i:TB.index("\n", i)]
        self.assertIn("esc(st.problem)", line)  # escaped, never raw
        self.assertTrue(line.startswith("if(st.problem)h+="))  # absent when null/empty
        self.assertNotIn("innerHTML=st.problem", TB)

    def test_nav_icons_distinct_and_badges_clear_labels(self):
        first = re.search(r"const ROUTES=\{(.*?)\};", HTML).group(1)
        icons = dict(re.findall(r"([\w-]+):\['[^']+',\w+,'(\w+)'\]", first))
        for a, b, c in re.findall(r"ROUTES(?:\.(\w+)|\['([\w-]+)'\])=\['[^']+',\w+,'(\w+)'\]", HTML):
            icons[a or b] = c
        self.assertGreaterEqual(len(icons), 12)
        self.assertEqual(len(set(icons.values())), len(icons), icons)
        for v in icons.values():
            self.assertRegex(HTML, r"(?:\b" + v + r":'<|ICON\." + v + r"=')")
        m = re.search(r"@media \(max-width:899px\)\{.*?\n\}\n", HTML, re.S).group(0)
        self.assertRegex(m, r"\.nav a \.badge\{position:absolute;top:0;")
        self.assertIn("padding:9px 2px 5px", m)  # icon and label sit below the badge row

    def test_session_chips_show_repo_name_not_id(self):
        self.assertIn("function tmRepoName(id)", TB)
        tabs = TB[TB.index("function tmTabsHtml"):TB.index("function tmCtlHtml")]
        self.assertIn("tmRepoName(s.repo)", tabs)
        self.assertNotIn("esc(s.repo)", tabs)
        if not shutil.which("node"):
            return
        i = TB.index("function tmRepoName")
        fn = TB[i:TB.index("\n", i)]
        code = "var TM={st:{repos:[{id:'r7e95',name:'app-frontend'}]}};" + fn + (
            "console.log(JSON.stringify([tmRepoName('r7e95'),tmRepoName('zzz'),tmRepoName(undefined)]));")
        with tempfile.TemporaryDirectory() as td:
            pth = os.path.join(td, "r.js")
            with open(pth, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", pth], capture_output=True, text=True, timeout=60)
        self.assertEqual(json.loads(r.stdout), ["app-frontend", "zzz", ""], r.stderr)

    def test_launch_is_robust(self):
        L = TB[TB.index("function tmLaunch(){"):TB.index("function tmKill(")]
        self.assertIn("20000", L)
        self.assertIn(".finally(", L)
        self.assertIn("TM.launching=false", L)
        self.assertIn("if(TM.launching)return", L)
        self.assertNotIn("innerHTML", L)
        self.assertIn("function calReq(method,url,body,tok,ms)", HTML)
        self.assertIn("ms||40000", HTML)
        self.assertIn("'Launching...'", L)
        self.assertIn("!!TM.launching", TB)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_failure_classification_behaves(self):
        def grab(name):
            i = TB.index("function " + name + "(")
            return TB[i:TB.index("\nfunction ", i + 5)]
        code = grab("tmFail") + grab("tmMsg") + r"""
const out=[];
out.push(tmMsg(tmFail({net:true,timeout:false}),'launching'));
out.push(tmMsg(tmFail({net:true,timeout:true}),'launching'));
out.push(tmMsg(tmFail(new TypeError("Cannot read properties of undefined (reading 'x')")),'launching'));
out.push(tmMsg(tmFail({ok:false,status:403,j:null}),'launching'));
out.push(tmMsg({ok:false,status:500,j:{message:'boom'}},'launching'));
console.log(JSON.stringify(out));
"""
        with tempfile.TemporaryDirectory() as td:
            pth = os.path.join(td, "c.js")
            with open(pth, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", pth], capture_output=True, text=True, timeout=60)
        o = json.loads(r.stdout)
        self.assertTrue(o[0].startswith("Cannot reach serve.py"))
        self.assertIn("did not answer in time", o[1])
        self.assertNotIn("serve.py", o[2])
        self.assertIn("Cannot read properties of undefined", o[2])
        self.assertIn("HTTP 403", o[3])
        self.assertEqual(o[4], "boom")

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_inline_script_syntax(self):
        scripts = re.findall(r"<script>(.*?)</script>", HTML, re.S)
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "inline.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(max(scripts, key=len))
            r = subprocess.run(["node", "--check", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_ansi_stripper_hostile_inputs(self):
        code = TB[TB.index("/*TM-STRIP-START*/"):TB.index("/*TM-STRIP-END*/")]
        code += r"""
const E='\x1b',B='\x07';
const cases=[
 E+']52;c;SGVsbG8='+B+'after',                       // OSC 52 clipboard write, BEL terminated
 E+']52;c;SGVsbG8='+E+'\\after',                    // OSC 52, ST terminated
 E+']0;title'+'x'.repeat(100000),                   // unterminated OSC, huge
 E+'['+'9'.repeat(100000)+'m'+'ok',                 // CSI with huge params
 E+'['+';'.repeat(50000)+'H',                       // CSI of separators
 E+'[31',                                           // unterminated CSI at end
 'a'+E,                                             // lone ESC at end
 E+E+E+'[2J',                                       // ESC runs
 '\x9b31mred\x9b0m',                                // C1 CSI
 '\x9d52;c;AAAA\x9cx',                              // C1 OSC with C1 ST
 '\x90qdata\x9cy',                                  // C1 DCS
 '\x80\x81\x82\x85\x8f\x98\x9e\x9f',                // bare C1 controls
 E+'Pq#0;2;0;0;0'+E+'\\z',                          // DCS sixel
 E+'_Gi=1;AAAA'+E+'\\z',                            // APC (kitty graphics)
 E+'^private'+E+'\\z',                              // PM
 E+'Xsos'+E+'\\z',                                  // SOS
 E+'(B'+E+')0'+E+'#8'+E+'c',                        // charset / reset
 '\x00\x01\x02\x03\x04\x05\x06\x07\x08\x0b\x0c\x0e\x0f\x10\x1a\x1b\x7f', // C0 junk
 'line1\r\nline2\rover\r\r',                        // CR handling
 '\u202eevil\u2066x\u2069',                         // bidi overrides
 (E+']8;;http://evil'+B+'link'+E+']8;;'+B).repeat(5000), // many OSC 8 hyperlinks
 (E+'[').repeat(30000),                             // many unterminated CSI openers
 (E+']').repeat(30000),                             // many unterminated OSC openers
 E+'['+'?'.repeat(70000)+'x',                       // private-parameter flood
];
let bad=[];
const t0=Date.now();
cases.forEach((c,i)=>{
  let o;try{o=tmStrip(c)}catch(e){bad.push(i+' threw '+e);return}
  if(typeof o!=='string'){bad.push(i+' not string');return}
  if(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]/.test(o))bad.push(i+' leaked control char');
  if(o.indexOf('\r')>-1)bad.push(i+' leaked CR');
});
const ex=(a,b,n)=>{const o=tmStrip(a);if(o!==b)bad.push(n+' got '+JSON.stringify(o))};
ex(E+'[31mred'+E+'[0m','red','sgr');
ex('a'+E+']52;c;QQ=='+B+'b','ab','osc52 bel');
ex('x\r\ny\rz','x\nz'.replace('x\nz','x\nz'),'cr');
ex('\x9b31mhi','hi','c1csi');
ex('plain text\twith tab\nnext','plain text\twith tab\nnext','plain');
ex(null,'','null');
if(Date.now()-t0>5000)bad.push('too slow: '+(Date.now()-t0)+'ms');
console.log(JSON.stringify({n:cases.length,bad:bad}));
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "strip.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout.strip().splitlines()[-1])
            self.assertGreaterEqual(out["n"], 20)
            self.assertEqual(out["bad"], [])


    def test_p2_p3_fixes_static(self):
        # (4) focus ring: solid 2px outline on :focus-visible, faint box-shadow ring gone, no outline removal on inputs
        self.assertIn(":focus-visible{outline:2px solid var(--accent);outline-offset:2px", HTML)
        self.assertIn("select:focus-visible,input:focus-visible,textarea:focus-visible{outline:2px solid var(--accent);outline-offset:2px}", HTML)
        self.assertNotIn("0 0 0 3px color-mix(in srgb,var(--accent) 25%", HTML)
        self.assertNotIn("select:focus,input:focus{outline:0", HTML)
        # (1) search/email/password/textarea use the same input tokens as text inputs
        self.assertRegex(HTML, r"select,input\[type=text\][^{]*\.field input\[type=search\][^{]*\.field textarea\{width:100%")
        # (3) bottom nav: fixed usable width, horizontal scroll with a fade hint, text >= 11px
        m = re.search(r"@media \(max-width:899px\)\{.*?\n\}\n", HTML, re.S).group(0)
        self.assertIn("overflow-x:auto", m)
        self.assertIn("mask-image:linear-gradient(to right", m)
        self.assertRegex(m, r"\.nav a\{flex:0 0 6\d+px;[^}]*font-size:11px")
        # (5) the pipe-mode explanation does not repeat the chip prefix
        self.assertNotIn("pipe mode: line-based", TB)
        # (6)(7) launch gating: live sessions only, kill switch reason
        self.assertIn("Kill switch is on; reset it to launch.", TB)
        self.assertIn("Kill switch is on; reset it to send.", TB)
        self.assertIn('id="tmLaunchBtn"', TB)
        self.assertIn("tmLaunchWhy()", TB[TB.index("function tmPatch()"):TB.index("function tmTiles()")])
        self.assertNotIn("TM.sessions.length>=st.limits.maxSessions", TB)
        # (8) status.problem banner
        self.assertIn("if(st.problem)h+='<p class=\"ferr tm-alert tm-problem\" role=\"alert\">Problem: '+esc(st.problem)", TB)
        # (2) audit time column is formatted, with the ISO date as a title
        self.assertIn("tmFmtTs(r&&(r.ts!=null?r.ts:r.time))", TB)
        self.assertIn("title=\"'+esc(f.iso)", TB)
        # (10) Ctrl-C: sent as key ctrl-c; a sent:false/ok:false body is surfaced honestly
        self.assertIn("Ctrl-C is not available in pipe mode on this system. Use Kill to stop the session.", TB)
        kt = TB[TB.index("function tmKeyToast"):TB.index("function tmSafeUrl")]
        self.assertNotIn("innerHTML", kt)  # server reason text is only ever shown via toast() -> textContent
        self.assertNotIn("innerHTML", TB[TB.index("const m=tmKeyToast"):TB.index("const m=tmKeyToast") + 220])
        self.assertIn("{key:k}", TB)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_key_toast_mapping(self):
        code = TB[TB.index("const TM_KEY_REASONS"):TB.index("function tmSafeUrl")]
        code = "const TM_KEYS=[['ctrl-c','Ctrl-C'],['esc','Esc']];\n" + code + r"""
const bad=[];const eq=(a,b,m)=>{if(JSON.stringify(a)!==JSON.stringify(b))bad.push(m+': '+JSON.stringify(a))};
eq(tmKeyToast('ctrl-c',{delivered:true}),{ok:true,text:'Ctrl-C sent'},'ok');
eq(tmKeyToast('esc',{delivered:true}),{ok:true,text:'Esc sent'},'esc');
eq(tmKeyToast('ctrl-c',{delivered:false,reason:'interrupt_unavailable'}),{ok:false,text:'Could not deliver Ctrl-C: Ctrl-C is not available in pipe mode on this system. Use Kill to stop the session.'},'pipe');
eq(tmKeyToast('ctrl-c',{delivered:false,reason:'<img src=x>'}).text,'Could not deliver Ctrl-C: <img src=x>','unknown');
eq(tmKeyToast('ctrl-c',{delivered:false}).ok,false,'noreason');
eq(tmKeyToast('ctrl-c',null).ok,false,'null');
if(bad.length){console.log(bad.join('\n'));process.exit(1)}
"""
        r = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_p2_p3_helpers_behave(self):
        code = TB[TB.index("function tmLiveCount"):TB.index("function tmTopHtml")]
        code = "const TM={sessions:[],buf:{},st:{}};\n" + code + r"""
const bad=[];const chk=(c,m)=>{if(!c)bad.push(m)};
const p=x=>(x<10?'0':'')+x,hms=d=>p(d.getHours())+':'+p(d.getMinutes())+':'+p(d.getSeconds());
const d=new Date(1796777688.8*1000),f=tmFmtTs(1796777688.8);
chk(f.t===hms(d),'epoch float '+f.t);chk(/^\d\d:\d\d:\d\d$/.test(f.t),'shape');chk(f.iso===d.toISOString(),'iso');
chk(tmFmtTs('1796777688.8').t===f.t,'numeric string');chk(tmFmtTs(1796777688800).t===f.t,'epoch ms');
chk(tmFmtTs('2026-12-08T10:20:30Z').iso==='2026-12-08T10:20:30.000Z','iso string');
chk(tmFmtTs('not a time').t==='not a time'&&tmFmtTs('not a time').iso==='','garbage kept');chk(tmFmtTs(null).t==='','null');
const mk=st=>({id:st,status:st});
TM.st={limits:{maxSessions:2},killSwitch:{tripped:false}};
TM.sessions=[mk('exited'),mk('exited'),mk('exited')];
chk(tmLiveCount()===0,'exited not counted');chk(tmLaunchWhy()==='','launch allowed when only exited fill the list');
TM.sessions=[mk('running'),mk('idle'),mk('exited')];
chk(tmLiveCount()===2,'live count');chk(/limit reached/.test(tmLaunchWhy()),'limit reason');
TM.sessions=[mk('waiting'),mk('exited')];chk(tmLiveCount()===1&&tmLaunchWhy()==='','waiting counts, under limit');
TM.st.killSwitch.tripped=true;chk(tmLaunchWhy()==='Kill switch is on; reset it to launch.','kill switch reason');
console.log(JSON.stringify(bad));
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "h.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [])


AG = TB[TB.index("/* Agent grid + approval alerts."):TB.index("function tmChip(s){")]
NODE_PRE = r"""
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const TM_ST={running:['r','Running'],idle:['i','Idle'],waiting:['w','Waiting for input'],exited:['x','Exited'],error:['e','Error']};
const TM_ORD={waiting:0,error:1,running:2,idle:3,exited:4};
var shown=[];globalThis.Notification=function(t,o){shown.push(t)};Notification.permission='granted';
var document={title:'Terminals - Paneboard',querySelector:()=>null};
function route(){return 'home'}
const $=()=>null;var window=globalThis;
var TM={st:{repos:[{id:'r1',name:'app-fe'}]},sessions:[],buf:{},killArm:'',live:'',al:{n:0,prev:{},init:false,desk:true}};
"""
NODE_BODY = r"""
const now=Date.now()/1000;
TM.sessions=[{id:'a',name:'Claude <b>',repo:'r1',status:'running',created:now-30},{id:'b',name:'Codex',repo:'r1',status:'waiting',created:now-4000},{id:'c',adapter:'x',status:'exited',created:now-9}];
TM.buf.a={lines:['one','','two','three','four'],partial:'<img src=x onerror=1>',status:''};
tmAlerts();const first=shown.length;
const h=tmGridHtml();const order=[...h.matchAll(/data-tm="sel" data-sid="(\w)"/g)].map(m=>m[1]);
TM.sessions[0].status='waiting';tmAlerts();const n2=TM.al.n,s2=shown.length,t2=document.title;
TM.sessions[0].status='running';TM.sessions[1].status='idle';tmAlerts();
console.log(JSON.stringify({first,order,esc:!h.includes('Claude <b>')&&!h.includes('<img')&&h.includes('&lt;img'),repo:h.includes('app-fe'),
n2,s2,t2,n3:TM.al.n,title:document.title,tail:tmTail(TM.sessions[0]).split('\n').length}));
"""


class AgentGridAlertsStatic(unittest.TestCase):
    def test_grid_static(self):
        for t in ("function tmGridHtml", "Enable desktop alerts", 'data-tm="kill"', "tmRepoName(s.repo)", "TM_ORD={waiting:0",
                  "tmPatchEl('tmGrid',tmGridHtml())", "Agent grid"):
            self.assertIn(t, TB, t)
        self.assertNotIn("s.cwd", AG)
        self.assertNotIn("argv", AG)
        self.assertNotIn("esc(s.repo)", AG)
        self.assertNotIn("innerHTML", AG)
        self.assertNotIn("fetch(", AG)
        self.assertNotIn("calReq(", AG)

    def test_notification_only_after_explicit_click(self):
        self.assertEqual(TB.count("requestPermission"), 1)
        d = AG[AG.index("function tmDesk"):AG.index("try{TM.al.desk")]
        self.assertIn("requestPermission", d)
        self.assertEqual(len(re.findall(r"tmDesk\(", TB)), 3)  # definition + the two click cases
        self.assertIn("case 'desk':tmDesk(true)", TB)
        self.assertNotIn("tmTail(", AG[AG.index("function tmNotify"):AG.index("function tmAlertUi")])  # no output in notifications

    def test_polling_gated(self):
        bg = AG[AG.index("function tmBgOk"):]
        self.assertIn("(TM.st&&TM.st.enabled)", bg)
        self.assertIn("route()!=='terminals'", bg)
        self.assertIn("document.visibilityState==='visible'", bg)
        self.assertIn("tmBgKick()", HTML[HTML.index("addEventListener('visibilitychange'"):][:300])
        self.assertIn("document.title=(TM.al.n?", HTML)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_grid_sort_alerts_and_escaping_behave(self):
        fns = []
        for name in ("tmAge", "tmTail", "tmDeskOn", "tmGridHtml", "tmAlStatus", "tmAlerts", "tmNotify", "tmAlertUi", "tmRepoName", "tmSessStatus", "tmChip", "tmLive"):
            i = TB.index("function " + name + "(")
            j = TB.find("\nfunction ", i + 1)
            fns.append(TB[i:j if j > 0 else len(TB)])
        code = NODE_PRE + "\n".join(fns) + "\n" + NODE_BODY
        with tempfile.TemporaryDirectory() as td:
            pth = os.path.join(td, "g.js")
            with open(pth, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", pth], capture_output=True, text=True, timeout=60)
        o = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(o["first"], 0, "no desktop alert for sessions already waiting on first load")
        self.assertEqual(o["order"][0], "b", "waiting card first")
        self.assertEqual(o["order"][-1], "c", "exited card last")
        self.assertTrue(o["esc"])
        self.assertTrue(o["repo"])
        self.assertEqual((o["n2"], o["s2"]), (2, 1), "running->waiting transition notifies once")
        self.assertTrue(o["t2"].startswith("(2) "))
        self.assertEqual(o["n3"], 0, "alerts clear when status changes")
        self.assertEqual(o["title"], "Terminals - Paneboard", "title prefix removed when cleared")
        self.assertEqual(o["tail"], 3)


if __name__ == "__main__":
    unittest.main()


SCR = TB[TB.index("/*TM-SCR-START*/"):TB.index("/*TM-SCR-END*/")]
DRAW = TB[TB.index("function tmDraw(){"):TB.index("function tmSchedule(")]


class ScreenViewStatic(unittest.TestCase):
    def test_screen_rendered_with_text_nodes_only(self):
        self.assertNotIn("innerHTML", DRAW)
        self.assertNotIn("innerHTML", SCR)
        self.assertNotIn("insertAdjacentHTML", DRAW)
        self.assertIn("document.createTextNode(", DRAW)
        self.assertIn("k.textContent=cs[col]", DRAW)
        self.assertIn("if(scr)tmDrawScr(pre,scr);", DRAW)
        # Falls back to the stream view when the server sent no screen (older server) or the viewer picked the stream.
        self.assertIn("const scr=b.scr&&TM.view!=='stream'?b.scr:null", DRAW)
        self.assertIn("else pre.textContent=b.lines.join(", DRAW)
        self.assertIn("if('screen' in r.j){b.scr=tmScr(r.j.screen);b.dirty=true}", TB)
        self.assertIn("if('screen' in r.j)b.scr=tmScr(r.j.screen);", TB)
        self.assertIn("case 'view':TM.view=", TB)
        self.assertIn('id="tmView" data-tm="view"', TB)

    def test_screen_css_scrolls_inside_the_pre(self):
        self.assertRegex(CSS, r"\.tm-out\.tm-scr\{[^}]*white-space:pre[;}]")
        self.assertRegex(CSS, r"\.tm-out\.tm-scr\{[^}]*overflow:auto")
        self.assertRegex(CSS, r"\.tm-scrin\{[^}]*var\(--tm-cols")
        self.assertRegex(CSS, r"\.tm-cur\{[^}]*var\(--muted\)")
        self.assertRegex(CSS, r"\.tm-outw\{[^}]*min-width:0")

    def test_grid_tail_prefers_screen_rows(self):
        self.assertIn("if(b.scr)return tmScrTail(b.scr,3)", TB)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_tmscr_sanitizes_and_bounds(self):
        tail = TB[TB.index("function tmTail(s){"):TB.index("\nfunction ", TB.index("function tmTail(s){") + 1)]
        code = SCR + "\n" + tail + r"""
const bad=[];const chk=(c,n)=>{if(!c)bad.push(n)};
chk(tmScr(undefined)===null&&tmScr(null)===null&&tmScr({})===null&&tmScr({lines:'x'})===null,'absent or malformed -> null');
const a=tmScr({lines:['ok\x1b[31m\u202Eevil\x07','  two  ',null],cursor:[1,3],rows:3,cols:20});
chk(a.lines[0]==='ok[31mevil','controls and bidi stripped: '+JSON.stringify(a.lines[0]));
chk(a.lines[2]===''&&a.rows===3&&a.cols===20&&a.cur[0]===1&&a.cur[1]===3,'shape');
const big=tmScr({lines:Array(500).fill('x'.repeat(5000)),cursor:[-4,'z'],rows:9999,cols:9999});
chk(big.lines.length===200&&big.lines[0].length===800&&big.rows===200&&big.cols===400,'bounded');
chk(big.cur[0]===0&&big.cur[1]===0,'bad cursor clamped');
chk(tmScr({lines:['a'],cursor:[0,0],cursor_visible:false}).cur===null,'hidden cursor');
chk(JSON.stringify(tmScrTail(tmScr({lines:['one','','two  ','three','','',''],rows:7,cols:9}),2))==='["two","three"]','tail');
var TM={buf:{s:{lines:['old stream'],partial:'',scr:tmScr({lines:['row a','','row b',''],rows:4,cols:9})}}};
chk(tmTail({id:'s'})==='row a\nrow b','card tail from screen');
TM.buf.s.scr=null;chk(tmTail({id:'s'})==='old stream','card tail falls back to stream');
console.log(JSON.stringify(bad));
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "s.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [])


class ScreenDrawNode(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_draw_screen_text_and_cursor(self):
        fn = DRAW[DRAW.index("function tmDrawScr("):]
        code = r"""
function N(t){return {t:t,kids:[],style:{setProperty(){}},setAttribute(){},appendChild(c){this.kids.push(c)},
  set textContent(v){this.kids=[];this._t=String(v)},get textContent(){return (this._t||'')+this.kids.map(k=>k.textContent).join('')}}}
var document={createElement:t=>N(t),createTextNode:s=>({textContent:s})};
""" + SCR + "\n" + fn + r"""
const bad=[];const chk=(c,n)=>{if(!c)bad.push(n)};
const pre=N('pre');tmDrawScr(pre,tmScr({lines:['abc','<b>x</b>'],cursor:[1,10],rows:3,cols:12}));
const box=pre.kids[0];const cur=box.kids[1];
chk(pre.textContent==='abc\n<b>x</b>   \n','text '+JSON.stringify(pre.textContent));
chk(cur&&cur.className==='tm-cur'&&cur.textContent===' ','cursor cell');
const p2=N('pre');tmDrawScr(p2,tmScr({lines:['a','b'],rows:2,cols:5,cursor_visible:false,cursor:[0,0]}));
chk(p2.textContent==='a\nb','no cursor');
const p3=N('pre');tmDrawScr(p3,tmScr({lines:['\u4e2d\u6587ab','e\u0301x'],cursor:[0,4],rows:2,cols:8}));
chk(p3.kids[0].kids[1].textContent==='a','wide chars take two cells');
const p4=N('pre');tmDrawScr(p4,tmScr({lines:['x','e\u0301x'],cursor:[1,1],rows:2,cols:8}));
chk(p4.kids[0].kids[1].textContent==='x','combining marks take no cell');
console.log(JSON.stringify(bad));
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "d.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [])


class ConfirmModalHighRiskStatic(unittest.TestCase):
    def test_high_risk_gate_static(self):
        m = TB[TB.index("function tmConfirmOpen"):TB.index("function tmSendNow")]
        s = TB[TB.index("function tmSendNow"):TB.index("function tmSend(")]
        self.assertIn("severity:j.severity", s)
        self.assertIn("String(c.severity||c.level||'unknown')", m)
        self.assertIn("high=risk.toLowerCase()==='high'", m)
        self.assertIn("inp.value.trim()===sid", m)
        self.assertIn("go.disabled=high", m)
        self.assertIn("inp.setAttribute('autocomplete','off')", m)
        self.assertIn("inp.setAttribute('spellcheck','false')", m)
        self.assertIn("lb.setAttribute('for','tmCfSid')", m)
        self.assertIn("inp.setAttribute('aria-describedby','tmCfHint')", m)
        self.assertIn("code.textContent=sid", m)
        self.assertIn("[inp,allowChk,go,no].filter(x=>x&&!x.disabled)", m)
        self.assertIn("Allow this exact command for this session only", m)
        self.assertNotIn("innerHTML", m)
        self.assertRegex(CSS, r"\.tm-cf-gate\{")
        self.assertRegex(CSS, r"\.tm-cf-allow\{")


class ConfirmModalHighRiskNode(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_high_risk_modal_behavior(self):
        fn = TB[TB.index("function tmConfirmOpen"):TB.index("function tmSendNow")]
        code = r"""
let active=null,docListeners=[],posts=[],lives=[],sends=[],sendImpl=()=>Promise.resolve('ok');
function El(tag){
  const el={tag,id:'',className:'',type:'',value:'',placeholder:'',disabled:false,hidden:false,
    attrs:{},kids:[],listeners:{},parent:null,_t:'',
    setAttribute(k,v){this.attrs[k]=String(v)},
    getAttribute(k){return this.attrs[k]},
    appendChild(c){c.parent=this;this.kids.push(c);return c},
    append(...xs){xs.forEach(c=>this.appendChild(typeof c==='string'?{tag:'#text',textContent:c,kids:[],parent:this}:c))},
    remove(){if(this.parent){this.parent.kids=this.parent.kids.filter(x=>x!==this);this.parent=null}},
    addEventListener(t,f){(this.listeners[t]=this.listeners[t]||[]).push(f)},
    focus(){active=this},
    set textContent(v){this.kids=[];this._t=String(v)},
    get textContent(){return (this._t||'')+this.kids.map(k=>k.textContent).join('')},
    set innerHTML(_){throw new Error('innerHTML forbidden')}
  };
  return el;
}
function findAll(root,pred,out=[]){if(pred(root))out.push(root);(root.kids||[]).forEach(k=>findAll(k,pred,out));return out}
const body=El('body'),prevBtn=El('button');body.appendChild(prevBtn);active=prevBtn;
var document={
  body,
  get activeElement(){return active},
  createElement:t=>El(t),
  createTextNode:s=>({tag:'#text',textContent:String(s),kids:[]}),
  contains(el){let cur=el;while(cur){if(cur===body)return true;cur=cur.parent}return false},
  addEventListener(t,f,c){docListeners.push({t,f,c})},
  removeEventListener(t,f,c){docListeners=docListeners.filter(x=>!(x.t===t&&x.f===f&&x.c===c))}
};
var TM={cf:null};
function tmPost(p,b){posts.push({p,b});return Promise.resolve({ok:true})}
function tmLive(m){lives.push(m)}
function tmSendNow(sid,text,enter,tok,allow){return sendImpl(sid,text,enter,tok,allow)}
function tmSend(text,enter){sends.push({text,enter})}
function fireKey(key,opts={}){
  let prevented=false,stopped=false;
  const ev={key,shiftKey:!!opts.shiftKey,target:opts.target||active,
    preventDefault(){prevented=true},stopPropagation(){stopped=true}};
  docListeners.slice().forEach(x=>{if(x.t==='keydown')x.f(ev)});
  return {prevented,stopped};
}
function fireEl(el,type){(el.listeners[type]||[]).forEach(f=>f({target:el}))}
""" + fn + r"""
(async()=>{
  const bad=[];const chk=(c,n)=>{if(!c)bad.push(n)};

  // 1. Medium severity: no typed-ID input, unchecked allow checkbox, Send anyway enabled, Cancel focused, Escape denies
  tmConfirmOpen({sid:'s_med1',text:'git push',enter:true,token:'t1',level:'confirm',severity:'medium',reasons:['pushes'],preview:'git push',expires_in:60});
  let inp=findAll(body,x=>x.id==='tmCfSid')[0];
  let allowChk=findAll(body,x=>x.id==='tmCfAllow')[0];
  let btns=findAll(body,x=>x.tag==='button'&&x!==prevBtn);
  let [go,no]=btns;
  let desc=findAll(body,x=>x.id==='tmCfD')[0];
  chk(!inp,'medium should not render sid input');
  chk(!!allowChk&&allowChk.checked===false,'medium renders unchecked allow checkbox');
  chk(!go.disabled,'medium go enabled');
  chk(!no.disabled&&document.activeElement===no,'medium cancel enabled and focused');
  chk(desc.textContent.includes('Risk level: medium.'),'medium risk label');
  fireKey('Tab');chk(document.activeElement===allowChk,'medium tab -> allowChk');
  fireKey('Tab');chk(document.activeElement===go,'medium tab -> go');
  fireKey('Tab');chk(document.activeElement===no,'medium tab -> no');
  fireKey('Escape');
  chk(TM.cf===null&&docListeners.length===0,'medium esc closes and cleans listener');
  chk(posts.length===1&&posts[0].p==='/api/terminals/s_med1/deny'&&posts[0].b.token==='t1','medium esc posts deny');
  chk(document.activeElement===prevBtn,'medium esc restores focus');

  // 2. High severity (via severity:'high' with level:'confirm'): typed-ID gate, focus trap, Enter guard, Escape from input
  posts=[];
  let sendCalls=0;sendImpl=()=>{sendCalls++;return Promise.resolve('ok')};
  tmConfirmOpen({sid:'s_hi1',text:'rm -rf build',enter:true,token:'t2',level:'confirm',severity:'high',reasons:['recursive delete'],preview:'rm -rf build',expires_in:60});
  inp=findAll(body,x=>x.id==='tmCfSid')[0];
  allowChk=findAll(body,x=>x.id==='tmCfAllow')[0];
  let codeEl=findAll(body,x=>x.tag==='code')[0];
  let errEl=findAll(body,x=>x.attrs&&x.attrs.role==='alert')[0];
  [go,no]=findAll(body,x=>x.tag==='button'&&x!==prevBtn);
  chk(!!inp,'high renders sid input');
  chk(!!allowChk&&allowChk.checked===false,'high renders unchecked allow checkbox');
  chk(inp.attrs.autocomplete==='off'&&inp.attrs.spellcheck==='false','input attrs off');
  chk(inp.attrs['aria-describedby']==='tmCfHint','input aria-describedby');
  chk(codeEl&&codeEl.textContent==='s_hi1','code displays exact sid');
  chk(go.disabled===true,'high go starts disabled');
  chk(document.activeElement===no,'high cancel focused by default');
  // Tab cycles [inp, allowChk, no] while go is disabled
  fireKey('Tab');chk(document.activeElement===inp,'high tab (disabled go) -> inp');
  fireKey('Tab');chk(document.activeElement===allowChk,'high tab (disabled go) -> allowChk');
  fireKey('Tab');chk(document.activeElement===no,'high tab (disabled go) -> no');
  fireKey('Tab',{shiftKey:true});chk(document.activeElement===allowChk,'high shift+tab -> allowChk');
  fireKey('Tab',{shiftKey:true});chk(document.activeElement===inp,'high shift+tab -> inp');
  // Non-matching inputs keep go disabled
  for(const v of ['','s_hi','S_HI1','s_hi1x']){
    inp.value=v;fireEl(inp,'input');
    chk(go.disabled===true,'mismatch keeps go disabled: '+JSON.stringify(v));
  }
  // Enter on mismatched input prevents default, shows error, never sends
  const ent1=fireKey('Enter',{target:inp});
  chk(ent1.prevented&&ent1.stopped,'enter in inp prevented');
  chk(sendCalls===0,'enter mismatch does not send');
  chk(!errEl.hidden&&errEl.textContent.includes('exact session ID'),'enter mismatch shows error');
  // Defense in depth: even if go.disabled were toggled externally, click still refuses on mismatch
  go.disabled=false;fireEl(go,'click');
  chk(sendCalls===0&&go.disabled===true,'click guard blocks mismatched send');
  // Exact match (trimmed) clears error and enables go
  inp.value='  s_hi1  ';fireEl(inp,'input');
  chk(go.disabled===false,'exact trimmed match enables go');
  chk(errEl.hidden===true,'error clears on input');
  // Enter in inp even when matched does NOT auto-submit
  const ent2=fireKey('Enter',{target:inp});
  chk(ent2.prevented&&sendCalls===0,'enter in inp never auto-submits');
  // Tab now cycles [inp, allowChk, go, no]
  inp.focus();
  fireKey('Tab');chk(document.activeElement===allowChk,'matched tab -> allowChk');
  fireKey('Tab');chk(document.activeElement===go,'matched tab -> go');
  fireKey('Tab');chk(document.activeElement===no,'matched tab -> no');
  fireKey('Tab');chk(document.activeElement===inp,'matched tab -> inp');
  fireKey('Tab',{shiftKey:true});chk(document.activeElement===no,'matched shift+tab -> no');
  // Deleting a char re-disables go
  inp.value='s_hi';fireEl(inp,'input');
  chk(go.disabled===true,'deleting char re-disables go');
  // Escape inside inp denies immediately
  inp.focus();
  fireKey('Escape',{target:inp});
  chk(TM.cf===null&&posts.length===1&&posts[0].p==='/api/terminals/s_hi1/deny','esc from inp denies');

  // 3. Fallback level:'high' + hostile sid characters (no innerHTML, exact match sends once) + allow_session checkbox
  let gotTok=null,gotAllow=null;sendCalls=0;
  sendImpl=(sid,t,e,tok,alw)=>{sendCalls++;gotTok=tok;gotAllow=alw;return Promise.resolve('ok')};
  tmConfirmOpen({sid:'<img src=x>',text:'rm -rf x',enter:true,token:'t3',level:'high',reasons:['r'],preview:'p'});
  inp=findAll(body,x=>x.id==='tmCfSid')[0];
  allowChk=findAll(body,x=>x.id==='tmCfAllow')[0];
  codeEl=findAll(body,x=>x.tag==='code')[0];
  [go,no]=findAll(body,x=>x.tag==='button'&&x!==prevBtn);
  chk(go.disabled===true&&codeEl.textContent==='<img src=x>','level:high fallback + safe sid text');
  inp.value='<img src=x>';fireEl(inp,'input');
  allowChk.checked=true;
  chk(go.disabled===false,'hostile sid exact match enables go');
  fireEl(go,'click');
  await Promise.resolve();
  chk(sendCalls===1&&gotTok==='t3'&&gotAllow===true&&TM.cf===null,'click sends with token+allow_session and closes');

  // 3b. Custom onConfirm modal (approve/broadcast/relay): NO allow checkbox, invokes onConfirm(token)
  let customTok=null;
  tmConfirmOpen({sid:'s_ap1',text:'y',token:'t_ap',level:'confirm',severity:'medium',reasons:['risky'],preview:'Run?',allowOption:false,onConfirm:tok=>{customTok=tok;return Promise.resolve('ok')}});
  chk(!findAll(body,x=>x.id==='tmCfAllow')[0],'approve/broadcast/relay modal omits allow checkbox');
  [go,no]=findAll(body,x=>x.tag==='button'&&x!==prevBtn);
  fireEl(go,'click');
  await Promise.resolve();
  chk(customTok==='t_ap'&&TM.cf===null,'onConfirm called with token');

  // 4. Expired token retry flow on high-risk modal
  sends=[];sendCalls=0;
  sendImpl=()=>{sendCalls++;return Promise.resolve('expired')};
  tmConfirmOpen({sid:'s_exp',text:'rm -rf old',enter:false,token:'t4',level:'confirm',severity:'high',reasons:['r'],preview:'p'});
  inp=findAll(body,x=>x.id==='tmCfSid')[0];
  const gateEl=findAll(body,x=>x.className==='field tm-cf-gate')[0];
  [go,no]=findAll(body,x=>x.tag==='button'&&x!==prevBtn);
  inp.value='s_exp';fireEl(inp,'input');
  fireEl(go,'click');
  await Promise.resolve();
  chk(TM.cf!==null&&go.textContent==='Send again'&&go.disabled===false,'expired switches to Send again');
  chk(inp.disabled===true&&gateEl.hidden===true,'expired disables and hides gate');
  chk(document.activeElement===go,'expired focuses Send again');
  fireKey('Tab');chk(document.activeElement===no,'expired tab skips disabled inp -> no');
  fireKey('Tab');chk(document.activeElement===go,'expired tab -> go');
  fireEl(go,'click');
  chk(TM.cf===null&&docListeners.length===0,'Send again closes cleanly');
  chk(sends.length===1&&sends[0].text==='rm -rf old'&&sends[0].enter===false,'Send again re-requests confirm');

  // 5. Escape while tmSendNow is in flight + reopening a second modal before stale promise settles
  let res;sendImpl=()=>new Promise(r=>{res=r});
  tmConfirmOpen({sid:'s_race',text:'rm -rf r',enter:true,token:'t5',level:'confirm',severity:'high',reasons:['r'],preview:'p'});
  inp=findAll(body,x=>x.id==='tmCfSid')[0];
  [go,no]=findAll(body,x=>x.tag==='button'&&x!==prevBtn);
  inp.value='s_race';fireEl(inp,'input');
  fireEl(go,'click');
  fireKey('Escape');
  chk(TM.cf===null,'escape closes first inflight modal');
  // Open a second modal while first promise is still unresolved
  posts=[];
  tmConfirmOpen({sid:'s_second',text:'rm -rf r2',enter:true,token:'t6',level:'confirm',severity:'high',reasons:['r2'],preview:'p2'});
  const cf2=TM.cf;
  res('ok');
  await Promise.resolve();
  chk(TM.cf===cf2&&cf2.done===false,'stale promise does not clobber reopened modal');
  chk(findAll(body,x=>x.className==='tm-ov').length===1,'second modal stays mounted');
  fireKey('Escape');
  chk(TM.cf===null&&docListeners.length===0&&posts.length===1&&posts[0].p==='/api/terminals/s_second/deny','second modal still denies cleanly');

  console.log(JSON.stringify(bad));
})().catch(e=>{console.error(e);process.exit(1)});
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "cf.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [])


class Wave3TerminalsUiStatic(unittest.TestCase):
    def test_zero_inline_event_handlers_in_index_html(self):
        hits = [m.group(0)[:80] for m in re.finditer(r"<[a-z][^>]*\bon[a-z]{2,20}\s*=", HTML, re.I)]
        self.assertEqual(hits, [])

    def test_split_layouts_static(self):
        for token in (
            "Layout:", 'data-tm="layout"', "tmSetLayout(", "tmSyncPanes(", "tmFocusPane(", "tmClosePane(",
            "tmPanesHtml(", "tmDrawPanes(", 'data-tm="paneView"', 'data-tm="paneClose"', 'data-tm="paneSend"',
            "tm-panes-2", "tm-panes-4", "paneboard.tmLayout",
        ):
            self.assertIn(token, HTML, token)
        self.assertIn("@media (max-width:899px){.tm-panes-2,.tm-panes-4{grid-template-columns:minmax(0,1fr)}}", HTML)

    def test_card_approve_deny_and_stale_prompt_static(self):
        for token in (
            'data-tm="approve"', 'data-tm="deny"', "Approve once", "s.waitingPrompt", "s.promptHash",
            "'/approve'", "stale_prompt", "Prompt already handled or changed", "function tmApprove(",
        ):
            self.assertIn(token, TB, token)
        self.assertNotIn("always allow", TB.lower())

    def test_allow_session_static(self):
        self.assertIn("Allow this exact command for this session only", TB)
        self.assertIn("body.allow_session=true", TB)
        self.assertIn("tmCfAllow", TB)

    def test_broadcast_static(self):
        for token in (
            'data-tm="bcToggle"', 'data-tm="bcPreview"', 'data-tm="bcSend"', "Include agents",
            "agents off by default", "'/api/terminals/broadcast'", "preview_only:true", "preview_only:false",
            "busy \\u00b7 skip", "agent \\u00b7 off", "e.key.toLowerCase()==='b'", "e.key==='Escape'&&TM.bc.open",
        ):
            self.assertIn(token, TB, token)

    def test_resume_in_terminal_static(self):
        for token in (
            'data-ss="resume"', "Resume in Terminal", "function ssResumeRepo(", "function ssResumeBtn(",
            "function tmResumeClaude(", "opts:{resume_sid:rsid}", "adapter:'claude'",
        ):
            self.assertIn(token, HTML, token)

    def test_pane_relay_static(self):
        for token in (
            'data-tm="rlToggle"', 'data-tm="rlDraft"', 'data-tm="rlSend"', "Relay &rarr;", "Handoff &rarr;",
            "Commit review", "Send findings", "Draft handoff", "Send to target",
            "'/api/terminals/relay'", "r.status===409", "r.status===429", "tmRelayEligible(", "id==='wrap'",
        ):
            self.assertIn(token, TB, token)
        rl_fn = TB[TB.index("function tmRlSend("):TB.index("function tmResumeClaude(")]
        self.assertLess(rl_fn.index("return 'expired'"), rl_fn.index("r.status===409"))


class Wave3TerminalsUiNode(unittest.TestCase):
    def _extract_fn(self, src, name):
        i = src.index("function " + name + "(")
        j = src.find("\nfunction ", i + 1)
        if j < 0:
            j = src.find("\ndocument.addEventListener", i + 1)
        return src[i:j if j > 0 else len(src)]

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_split_layout_approve_broadcast_relay_and_resume_behave(self):
        esc_line = re.search(r"const esc=.*\n", HTML).group(0)
        ss_pure = HTML[HTML.index("/*SSPURE*/"):HTML.index("/*SSPURE-END*/")]
        ss_btn = self._extract_fn(HTML, "ssResumeBtn")
        w3_pure = TB[TB.index("/*TM-W3-START*/"):TB.index("/*TM-W3-END*/")]
        fns = [
            esc_line, ss_pure, ss_btn, w3_pure,
            self._extract_fn(TB, "tmRepoName"),
            self._extract_fn(TB, "tmSessStatus"),
            self._extract_fn(TB, "tmChip"),
            self._extract_fn(TB, "tmAge"),
            self._extract_fn(TB, "tmTail"),
            self._extract_fn(TB, "tmDeskOn"),
            self._extract_fn(TB, "tmGridHtml"),
            self._extract_fn(TB, "tmToolbarHtml"),
            self._extract_fn(TB, "tmBcHtml"),
            self._extract_fn(TB, "tmRlHtml"),
            self._extract_fn(TB, "tmPanesHtml"),
            self._extract_fn(TB, "tmSendNow"),
            self._extract_fn(TB, "tmApprove"),
            self._extract_fn(TB, "tmBcPreview"),
            self._extract_fn(TB, "tmBcSend"),
            self._extract_fn(TB, "tmRlDraft"),
            self._extract_fn(TB, "tmRlSend"),
            self._extract_fn(TB, "tmResumeClaude"),
        ]
        code = r"""
const TM_ST={running:['r','Running'],idle:['i','Idle'],waiting:['w','Waiting for input'],exited:['x','Exited'],error:['e','Error']};
const TM_ORD={waiting:0,error:1,running:2,idle:3,exited:4};
var window=globalThis,localStorage={_m:{},getItem(k){return this._m[k]||null},setItem(k,v){this._m[k]=String(v)}};
var location={hash:'#/sessions'};
var document={querySelector:()=>null};
var CSS={escape:s=>String(s)};
function $(s){return null}
function route(){return location.hash.replace(/^#\/?/,'').split('/')[0]||'home'}
function render(){}
var toasts=[],lives=[],cfOpens=[],posts=[],listCalls=0,kicks=0,patches=0,draws=0;
function toast(m){toasts.push(String(m))}
function tmLive(m){lives.push(String(m))}
function tmPatch(){patches++}
function tmDraw(){draws++}
function tmKick(){kicks++}
function tmBuf(sid){return TM.buf[sid]||(TM.buf[sid]={lines:[],partial:'',seq:0,trunc:false,status:'',exit:null,gone:false,dirty:true,scr:null})}
function tmList(){listCalls++;return Promise.resolve()}
function tmMsg(r,w){return (r&&r.j&&r.j.message)||('err '+w)}
function tmConfirmOpen(c){cfOpens.push(c)}
var postImpl=(p,b)=>Promise.resolve({ok:true,status:200,j:{}});
function tmPost(p,b,ms){posts.push({p,b,ms});return postImpl(p,b)}
var TM={
  st:{enabled:true,killSwitch:{tripped:false},repos:[{id:'r_app',name:'pane-app'},{id:'r_web',name:'web'}],
      adapters:[{id:'shell:pwsh',mode:'strict'},{id:'shell:bash',mode:'strict'},{id:'claude',mode:'heuristic'}]},
  sessions:[],sel:'',buf:{},draft:{},killArm:'',live:'',al:{n:0,prev:{},init:false,desk:false},
  layout:1,panes:[],closedPanes:{},paneView:{},paneStick:{},approving:{},
  bc:{open:false,sel:{},includeAgents:false,text:'',preview:null,res:null,busy:false,err:''},
  rl:{open:false,from:'',to:'',mode:'commit',draft:'',hasDraft:false,toStatus:'',targetIdle:false,busy:false,err:'',info:''}
};
""" + "\n".join(fns) + r"""
(async()=>{
  const bad=[];const chk=(c,m)=>{if(!c)bad.push(m)};

  // 1. Split-pane layout (1 | 2 | 4), auto-fill, focus, close-slot
  TM.sessions=[
    {id:'s1',adapter:'shell:pwsh',name:'PowerShell',repo:'r_app',status:'idle'},
    {id:'s2',adapter:'claude',name:'Claude',repo:'r_app',status:'waiting',waitingPrompt:'Run <script>rm</script>?',promptHash:'abc123def456'},
    {id:'s3',adapter:'shell:bash',name:'Bash',repo:'r_web',status:'running'},
    {id:'s4',adapter:'claude',name:'Claude 2',repo:'r_app',status:'idle'}
  ];
  TM.sel='s1';
  tmSetLayout(2);
  chk(TM.layout===2&&TM.panes.length===2&&TM.panes[0]==='s1'&&TM.panes[1]==='s2','layout 2 auto-fills 2 panes');
  chk(localStorage.getItem('paneboard.tmLayout')==='2','layout persisted');
  tmFocusPane('s3');
  chk(TM.sel==='s3'&&TM.panes.includes('s3')&&TM.panes.length===2,'focusing card places it in active split slot');
  tmSetLayout(4);
  chk(TM.layout===4&&TM.panes.length===4,'layout 4 shows 4 panes');
  const ph=tmPanesHtml();
  chk(ph.includes('tm-panes-4')&&ph.includes('data-tm="paneClose"')&&ph.includes('data-tm="paneSend"')&&ph.includes('data-tm="paneView"'),'split pane HTML controls');
  tmClosePane('s3');
  chk(!TM.panes.includes('s3')&&TM.panes.length===3,'close-slot removes pane');
  tmSetLayout(1);
  chk(TM.layout===1&&tmPanesHtml()==='','layout 1 hides split panes');

  // 2. Card Approve/Deny + stale_prompt + risky confirm
  const gh=tmGridHtml();
  chk(gh.includes('data-tm="approve"')&&gh.includes('data-tm="deny"')&&gh.includes('data-ph="abc123def456"'),'waiting card has approve/deny with promptHash');
  chk(gh.includes('&lt;script&gt;rm&lt;/script&gt;')&&!gh.includes('<script>'),'waitingPrompt escaped');
  chk(!gh.toLowerCase().includes('always allow'),'never offers always allow');

  // 2a. 409 stale_prompt
  posts=[];toasts=[];listCalls=0;
  postImpl=()=>Promise.resolve({ok:false,status:409,j:{error:'stale_prompt',message:'stale'}});
  const rStale=await tmApprove('s2','approve','abc123def456','');
  chk(rStale==='stale'&&posts[0].p==='/api/terminals/s2/approve'&&posts[0].b.prompt_hash==='abc123def456','stale_prompt posts approve');
  chk(toasts.includes('Prompt already handled or changed')&&listCalls===1,'stale_prompt toast + refresh');

  // 2b. risky approve -> needs_confirm -> confirm callback sends confirm_token to /approve
  posts=[];cfOpens=[];toasts=[];
  postImpl=(p,b)=>Promise.resolve(b.confirm_token?{ok:true,status:200,j:{ok:true,sent:true,action:'approve'}}:{ok:true,status:200,j:{needs_confirm:true,token:'tok_ap',level:'confirm',severity:'medium',reasons:['risky'],preview:'Run rm?',expires_in:60}});
  await tmApprove('s2','approve','abc123def456','');
  chk(cfOpens.length===1&&cfOpens[0].allowOption===false&&typeof cfOpens[0].onConfirm==='function','risky approve opens confirm modal with callback and no allowOption');
  await cfOpens[0].onConfirm('tok_ap');
  chk(posts.length===2&&posts[1].p==='/api/terminals/s2/approve'&&posts[1].b.confirm_token==='tok_ap','confirm sends token to /approve');

  // 3. Per-session allowlist send payload
  posts=[];
  postImpl=()=>Promise.resolve({ok:true,status:200,j:{sent:true}});
  await tmSendNow('s1','git status',true,'tok_s1',true);
  chk(posts[0].p==='/api/terminals/s1/send'&&posts[0].b.confirm_token==='tok_s1'&&posts[0].b.allow_session===true,'send passes allow_session:true with confirm_token');

  // 4. Broadcast mode: shells on, agents off by default (including wrapped agents), preview chips + warnings + confirm flow
  chk(tmIsAgent({adapter:'wrap',name:'claude'})===true,'wrapped claude is agent');
  chk(tmIsAgent({adapter:'wrap',name:'Claude.exe'})===true,'wrapped Claude.exe is agent');
  chk(tmIsAgent({adapter:'wrap',name:'codex'})===true&&tmIsAgent({adapter:'wrap',name:'gemini'})===true&&tmIsAgent({adapter:'wrap',name:'agy'})===true,'wrapped codex/gemini/agy are agents');
  chk(tmIsAgent({adapter:'wrap',name:'pwsh'})===false&&tmIsAgent({adapter:'wrap',name:'bash'})===false,'wrapped shells are not agents');
  TM.sessions.push({id:'s5',adapter:'wrap',name:'claude.exe',repo:'r_app',status:'idle'},{id:'s6',adapter:'wrap',name:'pwsh',repo:'r_app',status:'idle'});
  TM.bc.open=true;TM.bc.includeAgents=false;TM.bc.sel={};TM.bc.text='git status';
  const bch=tmBcHtml();
  chk(bch.includes('Include agents')&&bch.includes('agents off by default'),'broadcast panel labels');
  chk(TM.bc.sel.s1===true&&TM.bc.sel.s3===true&&TM.bc.sel.s6===true&&TM.bc.sel.s2===false&&TM.bc.sel.s4===false&&TM.bc.sel.s5===false,'shells (incl wrapped shell) checked, agents (incl wrapped claude) unchecked by default');
  posts=[];
  postImpl=()=>Promise.resolve({ok:true,status:200,j:{preview:true,targets:[{sid:'s1',status:'ready'},{sid:'s3',status:'skipped_busy'},{sid:'s2',status:'skipped_agent'}],warnings:['Mixed shells'],needs_confirm:true,severity:'medium'}});
  await tmBcPreview();
  chk(posts[0].p==='/api/terminals/broadcast'&&posts[0].b.preview_only===true&&posts[0].b.include_agents===false,'broadcast preview payload');
  const bch2=tmBcHtml();
  chk(bch2.includes('ready')&&bch2.includes('busy \u00b7 skip')&&bch2.includes('agent \u00b7 off')&&bch2.includes('Mixed shells')&&bch2.includes('Send to 1'),'broadcast preview chips, warnings, Send to 1');
  posts=[];cfOpens=[];
  postImpl=(p,b)=>Promise.resolve(b.confirm_token?{ok:true,status:200,j:{broadcast_id:'bc_1234567890',results:[{sid:'s1',status:'sent'}]}}:
    {ok:true,status:200,j:{needs_confirm:true,token:'tok_bc',severity:'medium',targets:[{sid:'s1',status:'ready'}],ready_count:1}});
  await tmBcSend('');
  chk(cfOpens.length===1&&cfOpens[0].allowOption===false,'broadcast needs_confirm opens modal once without allowOption');
  await cfOpens[0].onConfirm('tok_bc');
  chk(posts.length===2&&posts[1].b.confirm_token==='tok_bc'&&TM.bc.res&&TM.bc.res.broadcast_id==='bc_1234567890','broadcast sends with confirm_token and records results');
  chk(tmBcHtml().includes('bc_1234567890'),'broadcast result summary rendered');

  // 5. Resume in Terminal in #/sessions
  const goodUuid='12345678-1234-1234-1234-123456789abc';
  chk(ssResumeRepo({id:goodUuid,source:'claude',cwd:'C:\\Repo\\pane-app'},TM.st.repos)==='r_app','matches tracked repoId by basename');
  chk(ssResumeRepo({id:goodUuid,source:'claude',repoId:'r_web'},TM.st.repos)==='r_web','matches explicit repoId');
  chk(ssResumeRepo({id:'not-a-uuid',source:'claude',cwd:'C:\\Repo\\pane-app'},TM.st.repos)==='','rejects non-UUID');
  chk(ssResumeRepo({id:goodUuid,source:'agy-cli',cwd:'C:\\Repo\\pane-app'},TM.st.repos)==='','never resumes agy');
  chk(ssResumeBtn({id:goodUuid,source:'claude',cwd:'C:\\Repo\\pane-app'},true).includes('data-ss="resume"'),'renders Resume in Terminal button');
  posts=[];location.hash='#/sessions';
  postImpl=()=>Promise.resolve({ok:true,status:200,j:{session:{id:'s_resumed',adapter:'claude',repo:'r_app',status:'running'}}});
  await tmResumeClaude(goodUuid,'r_app');
  chk(posts[0].p==='/api/terminals'&&posts[0].b.adapter==='claude'&&posts[0].b.repo==='r_app'&&posts[0].b.opts.resume_sid===goodUuid,'resume posts exact payload');
  chk(location.hash==='#/terminals'&&TM.sel==='s_resumed','resume navigates to #/terminals focused on new session');

  // 6. Opt-in Pane Relay (same repo only, idle target check, draft + send + 409/429 + confirm)
  chk(tmToolbarHtml().includes('data-tm="rlToggle"'),'Relay toggle shown when >=2 live sessions share same repo');
  TM.rl.open=true;TM.rl.from='s1';TM.rl.to='s2';TM.rl.mode='commit';
  posts=[];
  postImpl=()=>Promise.resolve({ok:true,status:200,j:{preview:true,draft:'Review commit abc123',to_status:'waiting',target_idle:false}});
  await tmRlDraft();
  chk(posts[0].p==='/api/terminals/relay'&&posts[0].b.preview_only===true&&posts[0].b.mode==='commit','relay draft payload');
  const rlhBusy=tmRlHtml();
  chk(rlhBusy.includes('Review commit abc123')&&/data-tm="rlSend"[^>]*disabled/.test(rlhBusy),'Send to target disabled when target is not idle');
  // Switch target to idle s4
  TM.rl.to='s4';TM.rl.draft='Edited review prompt';
  const rlhIdle=tmRlHtml();
  chk(!/data-tm="rlSend"[^>]*disabled/.test(rlhIdle),'Send to target enabled when target is idle');
  // 409 bad_token (expired relay confirm token) -> 'expired', NOT 'busy'
  postImpl=()=>Promise.resolve({ok:false,status:409,j:{error:'bad_token',message:'Confirmation token expired.'}});
  chk((await tmRlSend('tok_old'))==='expired'&&TM.rl.err==='','handles 409 bad_token as expired without setting busy err');
  // 409 target_busy -> 'busy'
  postImpl=()=>Promise.resolve({ok:false,status:409,j:{error:'target_busy',message:'Target busy'}});
  chk((await tmRlSend(''))==='busy'&&TM.rl.err==='Target busy','handles 409 target_busy');
  // 429 relay_cap
  postImpl=()=>Promise.resolve({ok:false,status:429,j:{error:'relay_cap',message:'Cap reached'}});
  chk((await tmRlSend(''))==='cap'&&TM.rl.err==='Cap reached','handles 429 relay_cap');
  // Confirm flow on relay send
  posts=[];cfOpens=[];
  postImpl=(p,b)=>Promise.resolve(b.confirm_token?{ok:true,status:200,j:{sent:true}}:{ok:true,status:200,j:{needs_confirm:true,token:'tok_rl',severity:'medium',preview:'Edited review prompt'}});
  await tmRlSend('');
  chk(cfOpens.length===1&&cfOpens[0].allowOption===false,'relay needs_confirm opens modal without allowOption');
  await cfOpens[0].onConfirm('tok_rl');
  chk(posts.length===2&&posts[1].b.confirm_token==='tok_rl'&&posts[1].b.text==='Edited review prompt'&&posts[1].b.preview_only===false,'relay sends edited text with confirm_token');

  // When no two live sessions share a repo, Relay button disappears
  TM.sessions=[{id:'x1',adapter:'shell:pwsh',repo:'r_app',status:'idle'},{id:'x2',adapter:'shell:bash',repo:'r_web',status:'idle'}];
  chk(!tmToolbarHtml().includes('data-tm="rlToggle"'),'Relay hidden when no 2 live sessions share same repo');

  console.log(JSON.stringify(bad));
})().catch(e=>{console.error(e);process.exit(1)});
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "w3.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [])


class ExternalTerminalsUiStatic(unittest.TestCase):
    def test_external_terminals_static_markup_and_security(self):
        for token in (
            "'/api/terminals/external'",
            "function tmExtUptime(",
            "function tmExtHookCmd(",
            "function tmExtHtml(",
            "function tmExtLoad(",
            "function tmExtCopy(",
            "tmPatchEl('tmExt',tmExtHtml())",
            "External terminals on this machine (",
            "No extra external terminals detected outside Paneboard.",
            "Auto-attach every PowerShell / macOS terminal live",
            "paneboard shell-hook",
            'data-tm="extR"',
            'data-tm="extCopy"',
            'data-hook="powershell"',
            'data-hook="zsh"',
            'data-hook="cli"',
            "tm-viewonly",
            "view-only",
        ):
            self.assertIn(token, TB, token)
        # No inline on*= handlers anywhere in index.html
        hits = [m.group(0)[:80] for m in re.finditer(r"<[a-z][^>]*\bon[a-z]{2,20}\s*=", HTML, re.I)]
        self.assertEqual(hits, [])
        # View-only pill uses a symbol + text (never colour alone)
        self.assertIn('<span class="tm-chip tm-viewonly"><span aria-hidden="true">\\u25CE</span> view-only</span>', TB)
        # CSS rules exist and use theme tokens
        for cls_tok in (".tm-viewonly{", ".tm-ext-grid{", ".tm-ext-card{", ".tm-ext-kind{", ".tm-ext-title{", ".tm-ext-hook{"):
            self.assertIn(cls_tok, CSS, cls_tok)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_external_terminals_render_escape_uptime_hooks_and_404(self):
        esc_line = re.search(r"const esc=.*\n", HTML).group(0)
        ext_pure = TB[TB.index("/*TM-EXT-START*/"):TB.index("/*TM-EXT-END*/")]
        ext_load = TB[TB.index("function tmExtLoad("):TB.index("function tmExtCopy(")]
        code = esc_line + r"""
var routeName='terminals',patches=0,reqUrls=[],reqImpl=()=>Promise.resolve({ok:true,status:200,j:{items:[]}});
function route(){return routeName}
function tmPatch(){patches++}
function tmReq(u){reqUrls.push(u);return reqImpl(u)}
var TM={ext:{items:[],loaded:false,loading:false,unsupported:false,at:0,err:'',platform:'',os:'',hookHint:null,hookOpen:false}};
""" + ext_pure + "\n" + ext_load + r"""
(async()=>{
  const bad=[];const chk=(c,m)=>{if(!c)bad.push(m)};
  const hasInlineOn=html=>(html.match(/<[a-z][^>]*>/gi)||[]).some(tag=>/\bon[a-z]{2,20}\s*=/i.test(tag.replace(/"[^"]*"/g,'""')));

  // 1. Uptime formatting
  chk(tmExtUptime(0)==='0s','uptime 0s');
  chk(tmExtUptime(42)==='42s','uptime 42s');
  chk(tmExtUptime(420)==='7m','uptime 7m');
  chk(tmExtUptime(7200)==='2h','uptime 2h');
  chk(tmExtUptime(90000)==='1d','uptime 1d');
  chk(tmExtUptime(-1)===''&&tmExtUptime(null)===''&&tmExtUptime(undefined)===''&&tmExtUptime(NaN)==='','uptime invalid -> empty');

  // 2. Empty state (0 external terminals)
  TM.ext={items:[],loaded:true,loading:false,unsupported:false,at:1,err:'',platform:'windows',os:'nt',hookHint:null,hookOpen:false};
  const h0=tmExtHtml();
  chk(h0.includes('External terminals on this machine (0)'),'heading count 0');
  chk(h0.includes('No extra external terminals detected outside Paneboard.'),'empty note');
  chk(h0.includes('Auto-attach every PowerShell / macOS terminal live'),'hook details summary');
  chk(h0.includes('paneboard shell-hook'),'shell-hook cli hint');
  chk(h0.includes('PANEBOARD_WRAPPED'),'default hook hints include guard');
  chk(!hasInlineOn(h0),'zero inline on*= in empty state HTML');

  // 3. Populated state + XSS escaping of title, label, and hookHint
  TM.ext={
    items:[
      {pid:12345,name:'claude',label:'Claude <script>alert(1)</script>',kind:'agent',ageSecs:420,title:'<img src=x onerror=alert(2)> ~/repo',status:'external'},
      {pid:6789,name:'pwsh',label:'PowerShell',kind:'shell',ageSecs:42,title:'',status:'external'}
    ],
    loaded:true,loading:false,unsupported:false,at:1,err:'',platform:'windows',os:'nt',
    hookHint:{
      powershell:'if (-not $env:PANEBOARD_WRAPPED) { paneboard wrap pwsh; exit } # <b>x</b>',
      zsh:'[ -z "$PANEBOARD_WRAPPED" ] && exec paneboard wrap zsh # <svg onload=1>'
    },
    hookOpen:true
  };
  const h2=tmExtHtml();
  chk(h2.includes('External terminals on this machine (2)'),'heading count 2');
  chk(h2.includes('PID 12345')&&h2.includes('7m'),'pid + 7m');
  chk(h2.includes('PID 6789')&&h2.includes('42s'),'pid + 42s');
  chk(h2.includes('tm-ext-agent')&&h2.includes('>agent<')&&h2.includes('tm-ext-shell')&&h2.includes('>shell<'),'agent vs shell badges');
  chk(h2.includes('view-only')&&h2.includes('tm-viewonly'),'view-only pill');
  chk(!h2.includes('<script>')&&h2.includes('&lt;script&gt;alert(1)&lt;/script&gt;'),'label XSS escaped');
  chk(!h2.includes('<img src=x')&&h2.includes('&lt;img src=x onerror=alert(2)&gt;'),'title XSS escaped');
  chk(!h2.includes('<b>x</b>')&&!h2.includes('<svg onload=1>'),'hookHint XSS escaped');
  chk((h2.match(/class="tm-ext-title"/g)||[]).length===1,'empty title omits tm-ext-title');
  chk(h2.includes('data-tm="extCopy" data-hook="powershell"')&&h2.includes('data-tm="extCopy" data-hook="zsh"')&&h2.includes('data-tm="extCopy" data-hook="cli"'),'delegated copy buttons');
  chk(!hasInlineOn(h2),'zero inline on*= in populated HTML');

  // 4. tmExtLoad handles 200 payload and 404 gracefully
  TM.ext={items:[],loaded:false,loading:false,unsupported:false,at:0,err:'',platform:'',os:'',hookHint:null,hookOpen:false};
  reqUrls=[];
  reqImpl=()=>Promise.resolve({ok:true,status:200,j:{os:'nt',platform:'windows',items:[{pid:55,name:'pwsh',label:'PowerShell',kind:'shell',ageSecs:90,title:'work'}],hookHint:{powershell:'ps-hint',zsh:'zsh-hint'}}});
  await tmExtLoad(false);
  chk(reqUrls[0]==='/api/terminals/external'&&TM.ext.items.length===1&&TM.ext.loaded===true&&TM.ext.unsupported===false,'load 200 updates items');
  chk(tmExtHookCmd('powershell')==='ps-hint'&&tmExtHookCmd('zsh')==='zsh-hint'&&tmExtHookCmd('cli')==='paneboard shell-hook','hookHint resolved');

  reqUrls=[];
  reqImpl=()=>Promise.resolve({ok:false,status:404,j:null});
  await tmExtLoad(true);
  chk(reqUrls[0]==='/api/terminals/external?refresh=1'&&TM.ext.unsupported===true&&TM.ext.items.length===0,'404 sets unsupported cleanly');
  chk(tmExtHtml().includes('not available on this server'),'unsupported message rendered cleanly');

  console.log(JSON.stringify(bad));
})().catch(e=>{console.error(e);process.exit(1)});
"""
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "ext.js")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(code)
            r = subprocess.run(["node", p], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), [])
