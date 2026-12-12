# Offline test: sync_back grouping (merge vs per-message) + attachment extraction.
# Monkeypatches network/CLI calls so nothing is posted anywhere.
import atexit
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import companion

captured = []          # list of dicts: {cmd, body}
tmpdir = Path(tempfile.mkdtemp())
atexit.register(shutil.rmtree, tmpdir, ignore_errors=True)

# --- isolation guard ------------------------------------------------------
# The real local state lives next to companion.py. The test must leave it
# byte-identical: every store is reached through companion's path names, which
# the stubs below point at tmpdir.
REAL_STATE = [HERE / n for n in ("companion.json", "export-history.json", "syncback-history.json")]

def real_state_snapshot() -> list:
    return [p.read_bytes() if p.is_file() else None for p in REAL_STATE]

state_before = real_state_snapshot()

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
# every store lives in the scratch dir, so the real local state is never touched
companion.STATE_FILE = tmpdir / "state.json"
companion.EXPORT_HISTORY_FILE = tmpdir / "export-history.json"
companion.SYNCBACK_HISTORY_FILE = tmpdir / "syncback-history.json"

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

# --- dedup: a turn already on the issue is never re-posted ----------------
captured.clear()
real_fetch_comments = companion.fetch_comments
companion.fetch_comments = lambda *a, **k: [
    {"content": "帮我看看 @" + str(plan) + " 这个方案"},
    {"content": "方案可行，注意第二节"},
]
companion.sync_back("issue-1", str(path), merge=True)
companion.fetch_comments = real_fetch_comments
check("dedup: turn already on issue is skipped, only new turn posts",
      len(captured) == 1 and "再改改" in captured[0]["body"]
      and "帮我看看" not in captured[0]["body"]
      and "方案可行" not in captured[0]["body"],
      f"got {len(captured)} | " + captured[0]["body"][:60])
check("dedup: merge-mode bold label does not defeat comparison",
      companion._norm_comment_text({"content": "**【测试智能体】**\n方案可行，注意第二节"}) == "方案可行，注意第二节",
      companion._norm_comment_text({"content": "**【测试智能体】**\n方案可行，注意第二节"}))

# --- re-export: stale watermark falls back to the import boundary ---------
path2 = tmpdir / "session2.jsonl"
imported = {"type": "user", "uuid": "c0",
            "message": {"role": "user",
                        "content": "[Multica 评论 · member · 2026-12-10T10:00:00Z]\n原本在 M 里的内容"}}
new_turns = [
    {"type": "user", "uuid": "n1", "message": {"role": "user", "content": "增量问题一"},
     "timestamp": "2026-12-10T11:00:00Z"},
    {"type": "assistant", "uuid": "n2", "message": {"role": "assistant", "content": "增量回答一"},
     "timestamp": "2026-12-10T11:01:00Z"},
]
path2.write_text("\n".join(json.dumps(m) for m in [imported, *new_turns]) + "\n",
                 encoding="utf-8")
captured.clear()
_st = companion.load_state()
_st.setdefault("sync_watermarks", {})["issue-2"] = {
    "session": str(path2), "last_uuid": "vanished-in-rewrite"}
companion.save_state(_st)
companion.sync_back("issue-2", str(path2), merge=False)
check("dedup: stale watermark re-derives boundary (imported content skipped)",
      len(captured) == 2 and "增量问题一" in captured[0]["body"],
      f"got {len(captured)}")
check("dedup: imported Multica comment never goes back",
      all("[Multica 评论" not in c["body"] for c in captured))

captured.clear()
_st = companion.load_state()
_st.setdefault("sync_watermarks", {})["issue-2"] = {
    "session": str(path2), "last_uuid": "n1"}
companion.save_state(_st)
companion.sync_back("issue-2", str(path2), merge=False)
check("dedup: valid watermark resumes after it (incremental only)",
      len(captured) == 1 and "增量回答一" in captured[0]["body"],
      f"got {len(captured)}")

# --- export content policy: platform scaffolding is not transmitted -------
probe_msgs = [
    {"type": "system", "text": "你正在 Multica 平台运行，完成后设置属性", "created_at": "2026-12-10T09:00:00Z"},
    {"type": "text", "text": "仓库检出成功，开始分析", "created_at": "2026-12-10T09:01:00Z"},
    {"type": "tool_use", "tool": "Bash", "input": {"command": "ls"},
     "call_id": "c1", "created_at": "2026-12-10T09:02:00Z"},
    {"type": "tool_result", "output": "ok", "call_id": "c1",
     "created_at": "2026-12-10T09:03:00Z"},
    {"type": "text", "text": "[Multica 任务工单] 请按平台规则流转状态",
     "created_at": "2026-12-10T09:04:00Z"},
    {"type": "text", "text": "分析完成，结论如下", "created_at": "2026-12-10T09:05:00Z"},
]
probe_lines = companion.build_lines(
    probe_msgs, None, "task-1", str(tmpdir), "s1",
    agent_block="[Multica agent 测试智能体] 平台初始指令：\n遵循 rm-ai-spec-plan。",
)
probe_bodies = "\n".join(
    json.dumps(c, ensure_ascii=False)
    for rec in probe_lines
    for c in (rec.get("message", {}).get("content") or [])
    if isinstance(c, dict)
)
check("export: system-type scaffolding dropped",
      "你正在 Multica 平台运行" not in probe_bodies)
check("export: platform directive text dropped",
      "请按平台规则流转状态" not in probe_bodies)
check("export: normal narration kept", "仓库检出成功" in probe_bodies
      and "分析完成" in probe_bodies)
check("export: tool pair kept intact",
      probe_bodies.count('"type": "tool_use"') == 1
      and probe_bodies.count('"type": "tool_result"') == 1)
check("export: agent carried instructions still transmitted",
      "[Multica agent 测试智能体]" in probe_bodies)

# --- the standalone bridge script must apply the same content policy ----------
# (its build_lines takes no path_map / agent_block)
spec = importlib.util.spec_from_file_location("multica_bridge", HERE / "bridge" / "multica-claude-bridge.py")
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)
def exported_text(lines: list) -> str:
    """Every text an exported session carries, whatever the content shape."""
    return "\n".join(
        json.dumps(rec.get("message", {}).get("content"), ensure_ascii=False) for rec in lines
    )


bridge_lines = bridge.build_lines(probe_msgs, None, "task-1", str(tmpdir), "s1")
bridge_bodies = exported_text(bridge_lines)
check("bridge: system-type scaffolding dropped", "你正在 Multica 平台运行" not in bridge_bodies)
check("bridge: platform directive text dropped", "请按平台规则流转状态" not in bridge_bodies)
check("bridge: normal narration kept", "仓库检出成功" in bridge_bodies and "分析完成" in bridge_bodies)
check("bridge: tool pair kept intact",
      '"type": "tool_use"' in bridge_bodies and '"type": "tool_result"' in bridge_bodies)
check("bridge: no empty assistant turn is emitted",
      all(str(rec["message"]["content"]).strip() for rec in bridge_lines if rec["message"].get("role") == "assistant"))

# --- isolation: the real local state files must be untouched ---------------
state_after = real_state_snapshot()
check("isolation: real local state files left untouched", state_after == state_before,
      "changed: " + ", ".join(p.name for p, b, a in zip(REAL_STATE, state_before, state_after) if a != b))

print("\n" + ("ALL PASS" if not fails else "FAILURES: " + ", ".join(fails)))
sys.exit(1 if fails else 0)
