# Offline test: the HTTP boundary of the companion service.
# Drives companion.Handler on an ephemeral port with every CLI-backed helper
# stubbed out; the local state stores are repointed at a scratch dir.
import json
import shutil
import sys
import tempfile
import threading
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import companion

tmpdir = Path(tempfile.mkdtemp())
companion.STATE_FILE = tmpdir / "state.json"
companion.EXPORT_HISTORY_FILE = tmpdir / "export-history.json"
companion.SYNCBACK_HISTORY_FILE = tmpdir / "syncback-history.json"

reached = []  # names of the handler helpers that ran, for the "before any work" checks


def spy(name, result):
    """A permissive stand-in for a CLI-backed helper; records that it ran."""
    def stand_in(*_args, **_kwargs):
        reached.append(name)
        return result
    setattr(companion, name, stand_in)


def offline(*_args, **_kwargs):
    raise AssertionError("offline test: unexpected CLI call")


for _name in ("fetch_issues", "fetch_issue", "fetch_agents", "fetch_comments", "load_run_stats", "scan_sessions",
              "sync_back", "append_history", "current_user_id"):
    setattr(companion, _name, offline)
spy("detect_cli", "multica")
spy("detect_profile", "test")
spy("detect_workspace", "ws-1")
spy("fetch_runs", [])
spy("fetch_run_messages", [])
companion.run_title = lambda run, titles: ""

fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else " | " + str(detail)))
    if not cond:
        fails.append(name)


class Server:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), companion.Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def request(port, method, path, headers=None, body=None, host=None):
    """One request; returns (status, lower-cased response headers, decoded body)."""
    hdrs = dict(headers or {})
    if host:
        hdrs["Host"] = host
    if body is not None:
        hdrs.setdefault("Content-Type", "application/json")
    conn = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=hdrs)
        res = conn.getresponse()
        raw = res.read()
    finally:
        conn.close()
    try:
        data = json.loads(raw or b"null")
    except ValueError:
        data = raw.decode("utf-8", "replace")
    return res.status, {k.lower(): v for k, v in res.getheaders()}, data


def refused(port, method, path, headers, body=None, host=None):
    """A request the boundary must reject: 403, no CORS grant, no handler work."""
    del reached[:]
    st, hd, _ = request(port, method, path, headers, body=body, host=host)
    grant = hd.get("access-control-allow-origin")
    return st == 403 and grant is None and not reached, (st, grant, list(reached))


try:
    srv = Server()
    port = srv.port
    own = "http://127.0.0.1:%d" % port
    evil = "https://evil.example"
    pre = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"}
    grant = "access-control-allow-origin"

    # --- the dashboard (same origin) and non-browser clients (no Origin header) ---
    st, hd, data = request(port, "GET", "/health")
    check("no Origin header (same-origin GET / curl): allowed, no grant needed", st == 200 and data.get("ok") is True and grant not in hd, (st, data, hd.get(grant)))
    st, hd, _ = request(port, "GET", "/health", {"Origin": own})
    check("same origin: allowed and granted", st == 200 and hd.get(grant) == own, (st, hd.get(grant)))
    st, hd, _ = request(port, "OPTIONS", "/api/export", dict(pre, Origin=own))
    check("same-origin preflight: allowed and granted", st == 204 and hd.get(grant) == own, (st, hd.get(grant)))

    # --- under --https the dashboard's own origin is https:// ---
    srv.httpd.scheme = "https"
    check("https service: http origin refused", *refused(port, "GET", "/health", {"Origin": own}))
    st, _, _ = request(port, "GET", "/health", {"Origin": own.replace("http://", "https://")})
    check("https service: https same origin allowed", st == 200, st)
    srv.httpd.scheme = "http"

    # --- browsers lowercase Origin but keep the Host as typed; both must still count as same origin ---
    st, hd, _ = request(port, "GET", "/health", {"Origin": "http://localhost:%d" % port}, host="LocalHost:%d" % port)
    check("same origin across a case difference in the host: allowed and granted", st == 200 and hd.get(grant) == "http://localhost:%d" % port, (st, hd.get(grant)))
    st, _, _ = request(port, "POST", "/api/syncback", {"Origin": "http://localhost:%d" % port}, body={}, host="LocalHost:%d" % port)
    check("same origin across a case difference in the host: POST reaches its handler", st == 400, st)

    # --- a page on some other site must not reach the service at all ---
    check("foreign origin: GET /api/issues refused", *refused(port, "GET", "/api/issues", {"Origin": evil}))
    check("foreign origin: GET /api/messages refused", *refused(port, "GET", "/api/messages?run_id=x", {"Origin": evil}))
    check("foreign origin: GET /api/runs refused before any work", *refused(port, "GET", "/api/runs?issue_id=x", {"Origin": evil}))
    check("foreign origin: POST /api/export refused before any work", *refused(port, "POST", "/api/export", {"Origin": evil}, body=b"{}"))
    check("foreign origin: POST /api/syncback refused before any work", *refused(port, "POST", "/api/syncback", {"Origin": evil}, body=b"{}"))
    check("foreign origin: preflight refused", *refused(port, "OPTIONS", "/api/export", dict(pre, Origin=evil)))

    # --- the Multica issue_panel surface runs in a sandboxed (opaque) frame ---
    st, hd, _ = request(port, "OPTIONS", "/api/export", dict(pre, Origin="null"))
    check("plugin panel: preflight for /api/export allowed", st == 204 and hd.get(grant) == "null", (st, hd.get(grant)))
    del reached[:]
    st, hd, data = request(port, "GET", "/api/runs?issue_id=x", {"Origin": "null"})
    check("plugin panel: GET /api/runs allowed", st == 200 and data.get("runs") == [] and bool(reached) and hd.get(grant) == "null", (st, data, list(reached)))
    st, _, data = request(port, "GET", "/api/messages?run_id=x", {"Origin": "null"})
    check("plugin panel: GET /api/messages allowed", st == 200 and data.get("messages") == [], (st, data))
    st, _, data = request(port, "POST", "/api/export", {"Origin": "null"}, body=b"{}")
    check("plugin panel: POST /api/export reaches its handler", st == 400 and "cwd must be an existing directory" in str(data.get("error")), (st, data))
    check("plugin panel: GET /api/issues refused", *refused(port, "GET", "/api/issues", {"Origin": "null"}))
    check("plugin panel: dashboard page refused", *refused(port, "GET", "/", {"Origin": "null"}))
    check("plugin panel: POST /api/syncback refused before any work", *refused(port, "POST", "/api/syncback", {"Origin": "null"}, body=b"{}"))
    check("plugin panel: POST /api/history/clear refused", *refused(port, "POST", "/api/history/clear", {"Origin": "null"}, body=b"{}"))
    check("plugin panel: preflight for /api/syncback refused", *refused(port, "OPTIONS", "/api/syncback", dict(pre, Origin="null")))

    # --- DNS rebinding: a foreign Host name must be answered with refusal ---
    check("foreign Host header refused", *refused(port, "GET", "/health", {}, host="rebind.example:8787"))
    # A name that merely starts like a loopback address is still a DNS name an attacker may own.
    for host in ("127.evil.example:8787", "localhost.evil.example:8787", "127.0.0.1.evil.example:8787",
                 "127.0.0.1.evil.example", "[::1].evil.example:8787", "127.0.0.1@evil.example:8787", "0.0.0.0:8787"):
        check("Host %s refused" % host, *refused(port, "GET", "/health", {}, host=host))
    for host in ("127.0.0.1:8787", "localhost:8787", "[::1]:8787", "127.0.0.2:8787"):
        st, _, _ = request(port, "GET", "/health", host=host)
        check("Host %s: allowed" % host, st == 200, st)

    # --- the dashboard page itself ---
    st, hd, data = request(port, "GET", "/")
    check("dashboard page still served", st == 200 and "text/html" in hd.get("content-type", "") and "<html" in data.lower(), (st, hd.get("content-type")))
finally:
    srv.stop()
    shutil.rmtree(tmpdir, ignore_errors=True)

print("\n" + ("ALL PASS" if not fails else "FAILURES: " + ", ".join(fails)))
sys.exit(1 if fails else 0)
