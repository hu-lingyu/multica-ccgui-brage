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


REAL_SYNC_BACK = companion.sync_back  # the round-trip checks below run the real one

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

    # --- export: an agent's instruction sits at that agent's first invocation ---
    # Everything the export handler fetches is replaced by fixtures, and the
    # session file goes to a scratch "home" rather than the real ~/.claude.
    lead = {"id": "L", "name": "负责人", "owner_id": "u-lead", "instructions": "lead rules"}
    mine = {"id": "O", "name": "我的智能体", "owner_id": "u-me", "instructions": "my rules"}
    spare = {"id": "S", "name": "备用", "owner_id": "u-me", "instructions": "spare rules"}
    transcripts = {
        "r-lead": [{"type": "text", "text": "负责人初步分析", "task_id": "r-lead",
                    "created_at": "2026-12-10T09:00:10Z"}],
        "r-own": [
            {"type": "tool_use", "tool": "Bash", "input": {"command": "ls"}, "call_id": "c1",
             "task_id": "r-own", "created_at": "2026-12-10T09:05:10Z"},
            {"type": "tool_result", "output": "ok", "call_id": "c1", "task_id": "r-own",
             "created_at": "2026-12-10T09:05:11Z"},
            {"type": "text", "text": "方案完成", "task_id": "r-own", "created_at": "2026-12-10T09:05:12Z"},
        ],
    }
    companion.fetch_issue = lambda *_a, **_k: {"id": "i1", "identifier": "T-1", "title": "标题", "description": "描述"}
    companion.fetch_agents = lambda *_a, **_k: {a["id"]: a for a in (lead, mine, spare)}
    companion.fetch_runs = lambda *_a, **_k: [
        {"id": run_id, "agent_id": agent_id, "work_dir": "", "created_at": created}
        for run_id, agent_id, created in (("r-lead", "L", "2026-12-10T09:00:00Z"),
                                          ("r-own", "O", "2026-12-10T09:05:00Z"))]
    companion.fetch_run_messages = lambda _cli, _profile, _ws, run_id, _issue: [dict(m) for m in transcripts[run_id]]
    companion.fetch_comments = lambda *_a, **_k: []
    companion.fetch_member_names = lambda *_a, **_k: {}
    companion.materialize_attachments = lambda *_a, **_k: []
    companion.current_user_id = lambda _profile: "u-me"
    companion.append_history = lambda _entry: None
    home_dir = tmpdir / "home"
    home_dir.mkdir()
    own_home = companion.Path.__dict__.get("home")
    companion.Path.home = classmethod(lambda cls: cls(str(home_dir)))
    try:
        def tags(records):
            """What each record is, e.g. `ticket`, `instr:<agent>`, `calls`, `assistant:<text>`."""
            out = []
            for rec in records:
                if rec.get("type") == "ai-title":
                    continue  # injected by the export, not part of the zone
                blocks = rec["message"]["content"]
                kinds = {b.get("type") for b in blocks}
                text = blocks[0].get("text", "") if kinds == {"text"} else ""
                if "tool_use" in kinds:
                    out.append("calls")
                elif "tool_result" in kinds:
                    out.append("results")
                elif text.startswith("[Multica issue "):
                    out.append("ticket")
                elif text.startswith("[Multica agent "):
                    out.append("instr:" + text[len("[Multica agent "):].split("]")[0])
                else:
                    out.append(rec["type"] + ":" + text)
            return out

        def export(body):
            """POST /api/export; returns (status, response, tags of the session file)."""
            st, _, data = request(port, "POST", "/api/export", {"Origin": own},
                                  body=json.dumps(body).encode("utf-8"))
            return st, data, tags(session_file(body))

        def session_file(body):
            """Records of the session the body exports to (split on \\n only: U+2028 is text)."""
            session = companion.session_id_for(body.get("run_id") or "i1")
            path = (home_dir / ".claude" / "projects" / companion.project_dir_name(str(body.get("cwd") or str(tmpdir)))
                    / (session + ".jsonl"))
            text = path.read_text(encoding="utf-8")
            return [json.loads(line) for line in text.split("\n") if line.strip()]

        merged = {"issue_id": "i1", "cwd": str(tmpdir), "run_ids": ["r-lead", "r-own"]}
        # Instructions now close the rebuilt zone: ticket + transcript first,
        # then the agents' instruction blocks as the last records (after the
        # comments). The first export writes them; a re-export of the same
        # session file finds them already there and injects nothing again.
        first = ["ticket", "assistant:负责人初步分析", "calls", "results", "assistant:方案完成",
                 "instr:负责人", "instr:我的智能体"]
        st, data, got = export(merged)
        check("export: the request succeeds", st == 200 and data.get("ok") is True, (st, data))
        check("export: the ticket opens the session", got[:1] == ["ticket"], got)
        check("export: instructions close the rebuilt zone, transcript first", got == first, got)
        st, _, got = export(merged)
        check("export: re-export of the same session does not repeat an instruction",
              got == first, got)
        st, _, got = export(dict(merged, agent_name="我的智能体"))
        check("export: a pinned re-export after dedupe adds nothing new", got == first, got)
        # A fresh session file (different cwd => different project dir) carries
        # only the pinned agent's block at the end.
        other_cwd = tmpdir / "pin-cwd"
        other_cwd.mkdir()
        st, _, got = export({"issue_id": "i1", "cwd": str(other_cwd), "run_ids": ["r-lead", "r-own"],
                             "agent_name": "备用"})
        check("export: a pinned agent that never ran on the issue closes the session",
              got == ["ticket", "assistant:负责人初步分析", "calls", "results", "assistant:方案完成", "instr:备用"],
              got)
        single_cwd = tmpdir / "single-cwd"
        single_cwd.mkdir()
        st, _, got = export({"issue_id": "i1", "cwd": str(single_cwd), "run_id": "r-lead"})
        check("export: a single run carries its agent's instruction at the end",
              got == ["ticket", "assistant:负责人初步分析", "instr:负责人"], got)

        # --- Multica <-> CC round trip: a re-export keeps the CC continuation ---
        path = (home_dir / ".claude" / "projects" / companion.project_dir_name(str(tmpdir))
                / (companion.session_id_for("i1") + ".jsonl"))
        own_run_cli = companion.run_cli
        posted_cmds = []

        def file_records():
            return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

        def comment(tag, content):
            return {"id": "c-" + tag, "author_type": "member", "author_id": "u-me",
                    "content": content, "created_at": "2026-12-10T09:30:00Z"}

        issue_comments = [comment("web", "网页评论")]  # a comment written on the web page, not a sync-back
        companion.fetch_comments = lambda *_a, **_k: [dict(c) for c in issue_comments]

        def capture_run_cli(_cli, cmd, timeout=120):
            """Stands in for `multica issue comment add`; keeps the body file so the test can read it."""
            posted_cmds.append(Path(cmd[cmd.index("--content-file") + 1]).read_text(encoding="utf-8"))
            return json.dumps({"id": "c-%d" % len(posted_cmds)})

        def append_cc(uid, rec_type, text):
            """A record in Claude Code's own shape, chained onto the file's last record."""
            # The injected ai-title line carries no uuid; chain past it.
            chainable = [r for r in file_records() if r.get("uuid")]
            rec = {"parentUuid": chainable[-1]["uuid"], "isSidechain": False, "userType": "external",
                   "cwd": str(tmpdir), "sessionId": companion.session_id_for("i1"), "version": "2.1.309",
                   "gitBranch": "HEAD", "type": rec_type,
                   "message": {"role": rec_type, "content": [{"type": "text", "text": text}]},
                   "uuid": uid, "timestamp": "2026-12-10T10:00:00.000Z"}
            with open(path, "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            return rec

        try:
            companion.run_cli = capture_run_cli
            append_cc("cc-u1", "user", "CC 追问")
            append_cc("cc-a1", "assistant", "CC 回答")
            cc_lines = path.read_text(encoding="utf-8").splitlines()[-2:]
            web = "user:[Multica 评论 · member · 2026-12-10T09:30:00Z]\n\n网页评论"

            # sync-back posts the CC turn as one merged comment: user question
            # plus the labeled reply section (【名】 once, on the reply's first line)
            result = REAL_SYNC_BACK("i1", str(path))
            agent = companion.session_agent_label(str(path))
            check("round trip: sync-back posts the CC turn only",
                  result.get("posted") == 1
                  and [b.strip() for b in posted_cmds] == ["CC 追问\n\n【%s】\nCC 回答" % agent], result)
            issue_comments.extend([comment("p-u", "CC 追问"), comment("p-a", "【%s】\nCC 回答" % agent),
                                   comment("merge", "CC 追问\n\n**【%s】**\nCC 回答" % agent)])
            st, data, got = export(merged)
            recs = file_records()
            # Dedupe: the file already carries both instruction blocks, so this
            # re-export injects none but keeps the carried ones. Carried CC
            # turns are interleaved with the comments by timestamp: the 10:00
            # CC turn follows the 09:30 web comment, and the instruction blocks
            # (written at the first export, later than the CC turns) close it.
            check("round trip: re-export keeps the CC turn and drops the echoed comments",
                  st == 200 and got[:5] == first[:5] and len(got) == 10
                  and got[5] == web
                  and got[6:8] == ["user:CC 追问", "assistant:CC 回答"]
                  and got[8:] == first[5:7]
                  and sum(1 for g in got if g.startswith("user:[Multica 评论")) == 1, got)
            raw = path.read_text(encoding="utf-8").splitlines()
            # The carried CC records keep their contents (only the chain links
            # are re-pointed) and the session closes with exactly one ai-title.
            recs_by_uuid = {r.get("uuid"): r for r in recs}
            check("round trip: CC records keep their original lines",
                  {k: v for k, v in recs_by_uuid["cc-u1"].items() if k != "parentUuid"}
                  == {k: v for k, v in json.loads(cc_lines[0]).items() if k != "parentUuid"}
                  and {k: v for k, v in recs_by_uuid["cc-a1"].items() if k != "parentUuid"}
                  == {k: v for k, v in json.loads(cc_lines[1]).items() if k != "parentUuid"}
                  and sum(1 for r in recs if r.get("type") == "ai-title") == 1,
                  (raw[-3][:160], cc_lines[0][:160]))
            check("round trip: the CC turn chains onto the rebuilt history",
                  recs[-3]["parentUuid"] == recs[-4]["uuid"], (recs[-3].get("parentUuid"), recs[-4].get("uuid")))
            stored = json.loads(companion.STATE_FILE.read_text(encoding="utf-8"))["session_boundaries"]
            # The rebuilt zone ends at the web comment: the carried instruction
            # blocks belong to the previous export, so sync-back resumes after
            # the comment and never re-posts them.
            check("round trip: the stored boundary is the last rebuilt record",
                  stored.get(str(path)) == recs[5]["uuid"], stored)
            result = REAL_SYNC_BACK("i1", str(path))
            check("round trip: syncing again posts nothing", result.get("posted") == 0 and len(posted_cmds) == 1, result)
            append_cc("cc-u2", "user", "CC 再问")
            result = REAL_SYNC_BACK("i1", str(path))
            check("round trip: a later CC turn is the only thing posted",
                  result.get("posted") == 1 and len(posted_cmds) == 2 and posted_cmds[-1].strip() == "CC 再问", result)
            st, _, got = export(dict(merged, agent_name="我的智能体"))
            check("round trip: a pinned re-export keeps the CC turns and the boundary",
                  st == 200 and got[6:9] == ["user:CC 追问", "assistant:CC 回答", "user:CC 再问"]
                  and got[9:] == first[5:7], got)
            # U+2028 ends a line for str.splitlines() but is legal inside a JSON string
            append_cc("cc-u3", "user", "第一行 第二行")
            st, _, _ = export(merged)
            tail = [json.loads(x) for x in path.read_text(encoding="utf-8").split("\n") if x.strip()]
            # The carried zone closes with exactly one ai-title row; the U+2028
            # record sits just above it.
            check("round trip: a CC record holding a Unicode line separator survives a re-export",
                  st == 200 and tail[-1].get("type") == "ai-title"
                  and any(t.get("uuid") == "cc-u3" and companion.record_text(t) == "第一行 第二行" for t in tail),
                  [t.get("uuid") or t.get("type") for t in tail[-4:]])
        finally:
            companion.run_cli = own_run_cli
    finally:
        if own_home is None:
            del companion.Path.home
        else:
            companion.Path.home = own_home

    # --- the dashboard page itself ---
    st, hd, data = request(port, "GET", "/")
    check("dashboard page still served", st == 200 and "text/html" in hd.get("content-type", "") and "<html" in data.lower(), (st, hd.get("content-type")))
finally:
    srv.stop()
    shutil.rmtree(tmpdir, ignore_errors=True)

print("\n" + ("ALL PASS" if not fails else "FAILURES: " + ", ".join(fails)))
sys.exit(1 if fails else 0)
