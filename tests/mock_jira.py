"""Local mock of Jira's /rest/api/3/search/jql for tests and manual checks. Never talks to Atlassian.

Library: start(port, issues, mode) -> (server, state). CLI: python tests/mock_jira.py PORT  (12 sample issues; type a mode
name + Enter on stdin is not needed: GET /__mode?m=401 switches the mode).
"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

CANARY = "CANARY-SECRET-DESC"


def make_issue(i, **over):
    f = {
        "summary": "Issue number %d" % i,
        "status": {"name": "In Progress", "statusCategory": {"key": "indeterminate", "name": "In Progress"}},
        "priority": {"name": "High", "iconUrl": "https://x/" + CANARY},
        "issuetype": {"name": "Task", "iconUrl": "https://x/" + CANARY},
        "updated": "2026-12-01T10:00:00.000+0000",
        "duedate": None,
        "description": CANARY + "-description",
        "comment": {"comments": [{"body": CANARY + "-comment"}]},
        "assignee": {"emailAddress": "canary-" + CANARY + "@example.com", "displayName": CANARY, "avatarUrls": {"48x48": "https://x/" + CANARY}},
        "reporter": {"emailAddress": CANARY + "@example.com"},
    }
    f.update(over)
    return {"id": str(10000 + i), "self": "https://x/" + CANARY, "key": "PROJ-%d" % i, "fields": f, "expand": CANARY}


class State:
    def __init__(self, issues, mode="ok"):
        self.issues, self.mode = issues, mode
        self.requests = []   # (path_with_query, authorization)
        self.delay = 0.0
        self.lock = threading.Lock()


def make_handler(st):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body=b"", ctype="application/json", extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            try:
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass  # client gave up (timeout tests)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/__mode":
                st.mode = parse_qs(u.query).get("m", ["ok"])[0]
                return self._send(200, b"{}")
            with st.lock:
                st.requests.append((self.path, self.headers.get("Authorization")))
            if st.delay:
                import time
                time.sleep(st.delay)
            m = st.mode
            if m in ("401", "403", "404", "429", "400", "500"):
                return self._send(int(m), json.dumps({"errorMessages": ["leaky " + CANARY]}).encode())
            if m == "redirect":
                return self._send(302, b"", extra={"Location": "http://127.0.0.1:1/evil"})
            if m == "badjson":
                return self._send(200, b"{not json")
            if m == "html":
                return self._send(200, b"<html></html>", "text/html")
            if m == "big":
                return self._send(200, b"x" * (5 * 1024 * 1024 + 10))
            if u.path != "/rest/api/3/search/jql":
                return self._send(404, b"{}")
            q = parse_qs(u.query)
            size = min(int((q.get("maxResults") or ["50"])[0]), 100)
            off = int(q["nextPageToken"][0][1:]) if q.get("nextPageToken") else 0
            page = st.issues[off:off + size]
            body = {"issues": page}
            if off + size < len(st.issues):
                body["nextPageToken"] = "t%d" % (off + size)
            else:
                body["isLast"] = True
            self._send(200, json.dumps(body).encode())
    return H


class MockServer(ThreadingHTTPServer):
    # Windows: SO_REUSEADDR lets a second process bind the same port, so concurrent runs would share listeners.
    allow_reuse_address = False
    daemon_threads = True


def start(port, issues, mode="ok"):
    """port 0 = ephemeral; read the real one from srv.server_address[1]."""
    st = State(issues, mode)
    srv = MockServer(("127.0.0.1", port), make_handler(st))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, st


def sample_issues():
    pr = ["Highest", "High", "Medium", "Low", "Lowest", "High", "Medium", "Highest", "Low", "Medium", "High", "Medium"]
    stt = [("To Do", "new"), ("In Progress", "indeterminate"), ("In Review", "indeterminate"), ("Blocked", "indeterminate")]
    out = []
    for i in range(1, 13):
        s = stt[i % 4]
        out.append(make_issue(i, summary=("Sample issue %d <b>bold</b> & quotes" % i) if i == 3 else "Sample issue %d: fix the thing" % i,
                              priority={"name": pr[i - 1]}, status={"name": s[0], "statusCategory": {"key": s[1]}},
                              duedate=("2026-12-%02d" % (5 + i)) if i % 3 == 0 else None,
                              issuetype={"name": "Bug" if i % 2 else "Story"}, updated="2026-12-%02dT09:00:00.000+0000" % (1 + i % 3)))
    return out


if __name__ == "__main__":
    port = int(sys.argv[1])
    srv, st = start(port, sample_issues())
    print("mock jira on", port, flush=True)
    threading.Event().wait()
