"""Static checks on index.html for the My work page and the Jira settings section. No browser, no network."""
import os
import re
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(HERE, "paneboard", "static", "index.html"), encoding="utf-8") as fh:
    HTML = fh.read()


def block(start, end):
    a = HTML.index(start)
    return HTML[a:HTML.index(end, a)]


JIRA_JS = block("/* ---------- Jira (read-only; served by serve.py) ---------- */", "const CAL_STEPS={")


class MyWorkStatic(unittest.TestCase):
    def test_route_and_nav(self):
        self.assertIn("mywork:['My work',vMywork,", HTML)
        self.assertIn("k==='mywork'?", HTML)  # sidebar count badge
        self.assertRegex(HTML, r"tasks:\['Tasks',vTasks,'tasks'\],mywork:")  # placed next to Tasks

    def test_home_card_and_settings_section(self):
        self.assertIn("mwHomeCard()+oiHomeCard()", HTML)
        self.assertIn("ciSection()+jiSection()", HTML)
        self.assertIn('id="hJi"', HTML)

    def test_external_links_are_safe(self):
        for m in re.finditer(r"target=\"_blank\"", JIRA_JS):
            self.assertIn('rel="noopener noreferrer"', JIRA_JS[m.start():m.start() + 80])
        self.assertIn("JIRA_URL.test(i.url", JIRA_JS)  # only validated atlassian.net /browse/ links become anchors

    def test_server_text_goes_through_esc(self):
        row = block("function jiraRow(i){", "function mwNotice(){")
        self.assertNotRegex(row, r"\+\s*i\.(key|summary|status|priority|type|statusCategory|url|dueDate)\s*\+")  # never concatenated raw
        for fn in ("jiStatusHtml", "jiForm", "mwNotice"):
            body = block("function %s(" % fn, "\nfunction ") if fn != "mwNotice" else block("function mwNotice(){", "function mwBody(){")
            self.assertIn("esc(", body, fn)
        self.assertNotRegex(JIRA_JS, r"innerHTML\s*=\s*[^;]*\b(JW|JI)\.(err|msg)\b(?![^;]*esc\()")

    def test_no_token_in_page_code(self):
        for bad in ("Authorization", "Basic ", "btoa(", "tokenEnc", "api_token", "ATATT"):
            self.assertNotIn(bad, JIRA_JS, bad)
        self.assertNotIn("atlassian.net/rest", HTML)
        self.assertNotRegex(HTML, r"fetch\(['\"]https?://[^'\"]*atlassian")  # the page only talks to serve.py
        # the typed token is cleared as soon as it is sent, and the field is masked by default
        self.assertIn("d.token=''", JIRA_JS)
        self.assertIn("(JI.show?'text':'password')", JIRA_JS)
        self.assertIn('autocomplete="off"', JIRA_JS)

    def test_no_browser_storage_of_jira_data(self):
        self.assertNotRegex(JIRA_JS, r"localStorage|sessionStorage|indexedDB|cookie")
        # not part of the synced Paneboard state (S) either
        self.assertNotRegex(HTML, r"\bS\.(jira|jw|ji)\b")
        self.assertNotRegex(HTML, r"JSON\.stringify\((JW|JI)\b")

    def test_privacy_box_is_driven_by_server_storage_info(self):
        pv = block("function jiPrivacy(){", "function jiForm(){")
        self.assertIn("JI.cfg.storage", pv)
        self.assertIn("t.encrypted?", pv)
        self.assertIn("t.gitignored?", pv)
        self.assertIn("excluded from Git", pv)
        self.assertIn("only reads", pv.replace("Paneboard only reads", "only reads"))
        self.assertIn("id.atlassian.com", pv)
        self.assertIn("Start serve.py to manage Jira", pv)

    def test_setup_steps_and_controls(self):
        for t in ("id.atlassian.com &gt; Security &gt; API tokens &gt; Create API token", "name it Paneboard",
                  "it may differ from your Google login", "Advanced: JQL", "Save and test", 'data-act="jiAsk"', 'data-act="jiYes"', 'data-act="jiShow"'):
            self.assertIn(t, JIRA_JS, t)
        self.assertNotRegex(JIRA_JS, r"\b(alert|confirm|prompt)\(")  # no native dialogs

    def test_my_work_states_and_polling(self):
        for t in ("Set up Jira", "Loading Jira issues", "warming up", "data-act=\"mwRetry\"", "Jira is not connected", "Nothing here",
                  "data-act=\"mwFilter\"", "data-act=\"mwRefresh\"", "id=\"mwQ\""):
            self.assertIn(t, JIRA_JS, t)
        self.assertIn("setInterval(()=>{if(route()==='mywork'", JIRA_JS)  # polls only while the page is open
        self.assertIn("renderSoon()", block("function jwLoad(", "function jwEnter("))
        self.assertIn("jwEnter();", HTML)

    def test_cheap_css(self):
        css = block("/* my work + jira */", "/* calendar */")
        self.assertIn("content-visibility:auto", css)
        self.assertIn("contain-intrinsic-size", css)
        self.assertNotIn("backdrop-filter", css)
        self.assertNotIn("animation", css)
        self.assertNotIn("transition", css)

    def test_tasks_page_unchanged_contract(self):
        # taskRow gained only an optional badge; the Tasks page and the home list call it as before
        self.assertIn("function taskRow(t,full,badge){", HTML)
        self.assertIn("l.map(t=>taskRow(t,true)).join('')", HTML)
        self.assertIn("open.slice(0,6).map(t=>taskRow(t,false))", HTML)


if __name__ == "__main__":
    unittest.main()
