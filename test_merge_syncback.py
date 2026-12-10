# Offline test: sync_back grouping (merge vs per-message) + attachment extraction.
# Monkeypatches network/CLI calls so nothing is posted anywhere.
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import companion

captured = []          # list of dicts: {cmd, body}
tmpdir = Path(tempfile.mkdtemp())

# --- stubs ---------------------------------------------------------------
def fake_run_cli(cli, cmd, timeout=120):
    content_file = cmd[cmd.index("--content-file") + 1]
    body = Path(content_file).read_text(encoding="utf-8") if Path(content_file).exists() else ""
    captured.append({"cmd": list(cmd), "body": body})
    return json.dumps({"id": "fake-" + str(len(captured))})

companion.run_cli = fake_run_cli
companion.detect_cli = lambda: "multica"
companion.detect_profile = lambda slug: "test"
companion.detect_workspace = lambda cli, profile: "ws-1"
companion.fetch_comments = lambda *a, **k: []
companion.fetch_issue = lambda *a, **k: {"identifier": "TEST-1", "title": "t"}
companion.set_sync_watermark = lambda *a, **k: None
companion.session_agent_label = lambda p: "测试智能体"
companion.SESSION_STATE_FILE = tmpdir / "state.json"
companion.SESSION_STATE_FILE.write_text("{}", encoding="utf-8")

# --- session file --------------------------------------------------------
# referenced files must exist locally to be attached
plan = tmpdir / "plan.md"; plan.write_text("# plan\n", encoding="utf-8")
diagram = tmpdir / "diagram.png"; diagram.write_bytes(b"\x89PNG fake")
msgs = [
    {"type": "user", "uuid": "u1", "message": {"role": "user", "content": f"帮我看看 @{plan} 这个方案"},
     "timestamp": "2026-12-10T10:00:00Z"},
    {"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": "方案可行，注意第二节"},
     "timestamp": "2026-12-10T10:01:00Z"},
    {"type": "assistant", "uuid": "a2", "message": {"role": "assistant", "content": "No response requested."},
     "timestamp": "2026-12-10T10:01:30Z"},
    {"type": "user", "uuid": "u2", "message": {"role": "user", "content": f"再改改 ![]({plan})"},
     "timestamp": "2026-12-10T10:05:00Z"},
    {"type": "assistant", "uuid": "a3", "message": {"role": "assistant", "content": f"已修改，见附件：[]({diagram})"},
     "timestamp": "2026-12-10T10:06:00Z"},
]
path = tmpdir / "session.jsonl"
path.write_text("\n".join(json.dumps(m) for m in msgs) + "\n", encoding="utf-8")

fails = []
def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + detail if detail and not cond else ""))
    if not cond:
        fails.append(name)

# --- per-message mode ----------------------------------------------------
captured.clear()
companion.sync_back("issue-1", str(path), merge=False)
check("per-message posts 4 real msgs (scaffold skipped)", len(captured) == 4,
      f"got {len(captured)}")
check("per-message: 2nd body (assistant) starts with 【名】",
      captured[1]["body"].startswith("【测试智能体】"), captured[1]["body"][:40])
check("per-message: user turn carries its attachment",
      captured[0]["cmd"].count("--attachment") == 1, " ".join(captured[0]["cmd"]))

# --- merge mode ----------------------------------------------------------
captured.clear()
companion.sync_back("issue-1", str(path), merge=True)
check("merge posts 2 comments (2 user turns)", len(captured) == 2, f"got {len(captured)}")
cmd1, cmd2 = captured[0]["cmd"], captured[1]["cmd"]
check("merge: user turn first, agent bolded",
      "帮我看看" in captured[0]["body"] and "**【测试智能体】**" in captured[0]["body"],
      captured[0]["body"][:80])
check("merge: attachment flag for local file",
      cmd1.count("--attachment") == 1 and str(plan.resolve()) in " ".join(cmd1),
      f"count={cmd1.count('--attachment')} | " + " ".join(cmd1))
check("merge: second turn carries both references",
      cmd2.count("--attachment") == 2, " ".join(cmd2))
check("merge: scaffold message dropped entirely",
      all("No response requested" not in c["body"] for c in captured))

print("\n" + ("ALL PASS" if not fails else "FAILURES: " + ", ".join(fails)))
sys.exit(1 if fails else 0)
