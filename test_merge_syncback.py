# Offline test: sync_back per-turn grouping + attachment extraction.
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
    {"type": "assistant", "uuid": "a2b", "message": {"role": "assistant", "content": (
        "[acp-status]\nACTIVE SURFACE: pack=default | host=billion-context 0.1.219 (9c4e7d4b)\n\n"
        "CONTEXT BREAKDOWN\n23.7K text (37%) | 11.0K summaries (17%)\n\n"
        "COMPRESSED BLOCKS — 15 active (11.0K summary, 261.0K original)\n\n"
        "b22 (T1) 46.7K→1.2K 258 msgs \"RED 测试落盘与红灯确认\"")},
     "timestamp": "2026-12-10T10:01:40Z"},
    {"type": "assistant", "uuid": "a2c", "message": {"role": "assistant", "content": (
        "[thinking] Now I have a complete picture. Let me analyze the situation:\n\n"
        "**Current state (田磊's analysis, verified):** - 认领单流程的网关条件引用了不存在的流程变量。\n\n"
        "Let me check quickly.")},
     "timestamp": "2026-12-10T10:01:50Z"},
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

# --- per-turn mode (the only mode): one comment per user turn -------------
captured.clear()
companion.sync_back("issue-1", str(path))
check("per-turn posts 2 comments (2 user turns)", len(captured) == 2,
      f"got {len(captured)}")
check("per-turn: reply section opens with 【名】 on its own line",
      "\n\n【测试智能体】\n方案可行" in captured[0]["body"], captured[0]["body"][-80:])
check("per-turn: attribution appears once per comment (only on the reply section)",
      captured[0]["body"].count("【测试智能体】") == 1
      and captured[1]["body"].count("【测试智能体】") == 1,
      [c["body"].count("【测试智能体】") for c in captured].__str__())
check("per-turn: user turn carries its attachment",
      captured[0]["cmd"].count("--attachment") == 1, " ".join(captured[0]["cmd"]))

# --- merge grouping: user + replies in one comment --------------------------
captured.clear()
companion.sync_back("issue-1", str(path))
cmd1, cmd2 = captured[0]["cmd"], captured[1]["cmd"]
check("per-turn: user question first, agent reply in same comment",
      "帮我看看" in captured[0]["body"] and "【测试智能体】" in captured[0]["body"]
      and "方案可行" in captured[0]["body"], captured[0]["body"][:80])
check("merge: attachment flag for local file",
      cmd1.count("--attachment") == 1 and str(plan.resolve()) in " ".join(cmd1),
      f"count={cmd1.count('--attachment')} | " + " ".join(cmd1))
check("per-turn: second turn carries both references",
      cmd2.count("--attachment") == 2, " ".join(cmd2))
check("per-turn: scaffold message dropped entirely",
      all("No response requested" not in c["body"] for c in captured))
check("per-turn: acp-status telemetry dropped entirely",
      all("acp-status" not in c["body"] and "COMPRESSED BLOCKS" not in c["body"]
          for c in captured), [c["body"][:60] for c in captured])
check("per-turn: [thinking] reasoning dropped entirely",
      all("[thinking]" not in c["body"] and "Let me analyze" not in c["body"]
          for c in captured), [c["body"][:60] for c in captured])

# --- dedup: a turn already on the issue is never re-posted ----------------
captured.clear()
real_fetch_comments = companion.fetch_comments
companion.fetch_comments = lambda *a, **k: [
    {"content": "帮我看看 @" + str(plan) + " 这个方案"},
    {"content": "方案可行，注意第二节"},
]
companion.sync_back("issue-1", str(path))
companion.fetch_comments = real_fetch_comments
check("dedup: turn already on issue is skipped, only new turn posts",
      len(captured) == 1 and "再改改" in captured[0]["body"]
      and "帮我看看" not in captured[0]["body"]
      and "方案可行" not in captured[0]["body"],
      f"got {len(captured)} | " + captured[0]["body"][:60])
check("dedup: attribution header does not defeat comparison",
      companion._norm_comment_text({"content": "【测试智能体】\n方案可行，注意第二节"}) == "方案可行，注意第二节",
      companion._norm_comment_text({"content": "【测试智能体】\n方案可行，注意第二节"}))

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
companion.sync_back("issue-2", str(path2))
check("dedup: stale watermark re-derives boundary (imported content skipped)",
      len(captured) == 1 and "增量问题一" in captured[0]["body"]
      and "增量回答一" in captured[0]["body"]
      and "[Multica 评论" not in captured[0]["body"],
      f"got {len(captured)} | " + (captured[0]["body"][:60] if captured else ""))
check("dedup: imported Multica comment never goes back",
      all("[Multica 评论" not in c["body"] for c in captured))

captured.clear()
_st = companion.load_state()
_st.setdefault("sync_watermarks", {})["issue-2"] = {
    "session": str(path2), "last_uuid": "n1"}
companion.save_state(_st)
companion.sync_back("issue-2", str(path2))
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
    agent_blocks=[{"text": "[Multica agent 测试智能体] 平台初始指令：\n遵循 rm-ai-spec-plan。",
                   "at": 0, "created_at": ""}],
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
# (its build_lines takes no path_map / agent_blocks)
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

# --- export layout: a run's tool traffic takes no paging turn per exchange ---
# CC GUI pages a session by user-typed records (one turn per record), so one
# record per tool call/result spent a turn on every exchange and pushed the
# session start out of the first page. Tool traffic now travels as batches: one
# assistant record of calls, one user record of their results.
batch_msgs = [
    {"type": "text", "text": "开场说明", "created_at": "2026-12-10T09:10:00Z"},
    {"type": "tool_use", "tool": "Bash", "input": {"command": "ls"}, "call_id": "c1",
     "created_at": "2026-12-10T09:10:01Z"},
    {"type": "tool_result", "output": "ok", "call_id": "c1",
     "created_at": "2026-12-10T09:10:02Z"},
    {"type": "text", "text": "中途发现", "created_at": "2026-12-10T09:10:03Z"},
    {"type": "tool_use", "tool": "Read", "input": {"file_path": "a.py"}, "call_id": "c2",
     "created_at": "2026-12-10T09:10:04Z"},
    {"type": "tool_use", "tool": "Grep", "input": {"pattern": "x"}, "call_id": "c3",
     "created_at": "2026-12-10T09:10:05Z"},
    {"type": "tool_result", "output": "3", "call_id": "c3",
     "created_at": "2026-12-10T09:10:06Z"},
    {"type": "tool_result", "output": "2", "call_id": "c2",
     "created_at": "2026-12-10T09:10:07Z"},
    {"type": "error", "content": "工具超时", "created_at": "2026-12-10T09:10:08Z"},
    {"type": "tool_use", "tool": "Bash", "input": {"command": "true"}, "call_id": "c4",
     "created_at": "2026-12-10T09:10:09Z"},
    {"type": "tool_result", "output": "孤儿结果", "call_id": "c-missing",
     "created_at": "2026-12-10T09:10:10Z"},
]


def block_ids(rec: dict, kind: str) -> list:
    return [b.get("id" if kind == "tool_use" else "tool_use_id")
            for b in rec["message"]["content"] if b.get("type") == kind]


def layout(lines: list) -> str:
    """Role and blocks of every record, e.g. `A[text] A[c1,c2] U[c1,c2]`."""
    return " ".join(
        ("U" if rec["type"] == "user" else "A")
        + "[" + ",".join(b.get("id") or b.get("tool_use_id") or b.get("type")
                         for b in rec["message"]["content"]) + "]"
        for rec in lines)


def pairing_faults(lines: list) -> list:
    """Every call record must be answered by exactly the record after it."""
    faults = []
    for i, rec in enumerate(lines):
        calls = block_ids(rec, "tool_use")
        nxt = lines[i + 1] if i + 1 < len(lines) else {}
        results = block_ids(nxt, "tool_result") if nxt.get("type") == "user" else []
        if calls != results:
            faults.append(f"record {i}: calls {calls} answered by {results}")
    return faults


def chain_faults(lines: list) -> list:
    return [f"record {i}: parentUuid {rec['parentUuid']!r} != {lines[i - 1]['uuid']!r}"
            for i, rec in enumerate(lines) if rec["parentUuid"] != (lines[i - 1]["uuid"] if i else None)]


def batch_checks(tag: str, lines: list) -> None:
    check(tag + ": one paging turn per batch, not one per tool result",
          sum(1 for rec in lines if rec["type"] == "user") == 3, layout(lines))
    check(tag + ": every call is answered by the record right after it",
          not pairing_faults(lines), "; ".join(pairing_faults(lines)))
    check(tag + ": uuid chain intact", not chain_faults(lines), "; ".join(chain_faults(lines)))
    check(tag + ": calls and results keep their order, mid-run narration follows the batch",
          layout(lines) == "A[text] A[c1,c2,c3] U[c1,c2,c3] A[text] U[text] A[c4] U[c4]",
          layout(lines))
    check(tag + ": batch records carry the time of their last message",
          [rec["timestamp"] for rec in lines[1:3]] == ["2026-12-10T09:10:05.000Z", "2026-12-10T09:10:07.000Z"],
          str([rec["timestamp"] for rec in lines[1:3]]))
    check(tag + ": result contents and narration are unchanged",
          [b["content"] for b in lines[2]["message"]["content"]] == ["ok", "2", "3"]
          and [rec["message"]["content"][0]["text"] for rec in (lines[0], lines[3], lines[4])]
          == ["开场说明", "中途发现", "[run error] 工具超时"]
          and lines[1]["message"]["content"][1] == {"type": "tool_use", "id": "c2", "name": "Read",
                                                    "input": {"file_path": "a.py"}})
    check(tag + ": a call left unanswered gets an error placeholder result",
          lines[6]["message"]["content"][0].get("is_error") is True
          and bool(lines[6]["message"]["content"][0]["content"])
          and "c-missing" not in layout(lines))


batch_lines = companion.build_lines(batch_msgs, None, "task-1", str(tmpdir), "s1")
batch_checks("batch", batch_lines)
batch_checks("bridge batch", bridge.build_lines(batch_msgs, None, "task-1", str(tmpdir), "s1"))

batch_path = tmpdir / "batch.jsonl"
batch_path.write_text("".join(json.dumps(rec, ensure_ascii=False) + "\n" for rec in batch_lines),
                      encoding="utf-8")
check("batch: sync-back still reads the narration in order",
      [m["text"] for m in companion.extract_session_messages(str(batch_path))]
      == ["开场说明", "中途发现", "[run error] 工具超时"])

# --- agent instructions: carried once, at the END of the rebuilt zone --------
# In Multica an agent's platform instruction is injected when the agent is
# first brought onto the issue. For export the instruction travels only when
# the CC session file does not already hold it (a previous export wrote it,
# the continuation context still contains it), and it is placed as the last
# records of the rebuilt zone — after the comments, before the carried CC
# zone — so the recent conversation stays the session's last pages.
instr_agents = {
    "L": {"id": "L", "name": "负责人", "instructions": "lead rules"},
    "O": {"id": "O", "name": "我的智能体", "instructions": "my rules"},
    "R": {"id": "R", "name": "审阅", "instructions": "review rules"},
}
instr_runs = [{"id": run_id, "agent_id": agent_id} for run_id, agent_id in
              (("lead-1", "L"), ("own-1", "O"), ("review-1", "R"), ("own-2", "O"))]


def instr_msgs(*texts: tuple) -> list:
    """One text message per (task_id, text) pair, a minute apart."""
    return [{"type": "text", "text": text, "task_id": run_id,
             "created_at": "2026-12-10T09:%02d:00Z" % i}
            for i, (run_id, text) in enumerate(texts)]


instr_messages = instr_msgs(("lead-1", "负责人初步分析"), ("own-1", "方案一"),
                            ("review-1", "审阅意见"), ("own-2", "方案二"))

instr_blocks = companion.anchored_agent_blocks(instr_messages, instr_runs, instr_agents)
check("instructions: one block per agent, however many runs it has",
      [b["text"].split("]")[0] for b in instr_blocks]
      == ["[Multica agent 负责人", "[Multica agent 我的智能体", "[Multica agent 审阅"], str(instr_blocks))
check("instructions: a pinned agent that never ran is still carried (tail placement)",
      [b["text"].split("]")[0] for b in companion.anchored_agent_blocks(
          instr_messages, instr_runs, instr_agents,
          {"id": "S", "name": "备用", "instructions": "spare rules"})]
      == ["[Multica agent 备用"])
check("instructions: an agent without instructions adds nothing",
      companion.anchored_agent_blocks(
          instr_messages[:2], [{"id": "lead-1", "agent_id": "L"}, {"id": "own-1", "agent_id": "GONE"}],
          {"L": {"id": "L", "name": "负责人", "instructions": "  "}}) == [])


def marks(lines: list) -> list:
    """What each record is, e.g. `U:ticket`, `U:instr`, `A:calls`, `A:开场说明`."""
    tags = []
    for rec in lines:
        blocks = rec["message"]["content"]
        kinds = {b.get("type") for b in blocks}
        text = blocks[0].get("text", "") if kinds == {"text"} else ""
        if "tool_use" in kinds:
            tags.append("A:calls")
        elif "tool_result" in kinds:
            tags.append("U:results")
        else:
            head = ("instr" if text.startswith("[Multica agent ") else
                    "ticket" if text.startswith("[Multica issue ") else text[:4])
            tags.append(("U" if rec["type"] == "user" else "A") + ":" + head)
    return tags


# 甲 opened the run; 乙 was brought in while the run was under way (message 4).
# build_lines still honours anchored blocks when called directly (the handler
# now passes None and appends tail records itself), so the anchor placement
# contract stays: an instruction sits right before its anchor.
instr_a = {"text": "[Multica agent 甲] 平台初始指令：\n甲的规则", "at": 0, "created_at": "2026-12-10T09:10:00.000Z"}
instr_b = {"text": "[Multica agent 乙] 平台初始指令：\n乙的规则", "at": 4, "created_at": "2026-12-10T09:10:04.000Z"}
ticket = {"identifier": "T-1", "title": "标题", "description": "描述"}
placed = companion.build_lines(batch_msgs, ticket, "task-1", str(tmpdir), "s1", agent_blocks=[instr_a, instr_b])
check("placement: the ticket opens the session, the first instruction right after it",
      marks(placed)[:2] == ["U:ticket", "U:instr"], " ".join(marks(placed)))
check("placement: an instruction sits right before its anchor, the traffic ahead of it closed",
      marks(placed) == ["U:ticket", "U:instr", "A:开场说明", "A:calls", "U:results", "A:中途发现",
                        "U:instr", "A:calls", "U:results", "U:[run", "A:calls", "U:results"],
      " ".join(marks(placed)))
check("placement: calls split by an instruction are each answered by the record after them",
      not pairing_faults(placed) and not chain_faults(placed),
      "; ".join(pairing_faults(placed) + chain_faults(placed)))
check("placement: an instruction record carries the time of the message it precedes",
      [rec["timestamp"] for rec in placed if marks([rec]) == ["U:instr"]]
      == ["2026-12-10T09:10:00.000Z", "2026-12-10T09:10:04.000Z"],
      str([rec["timestamp"] for rec in placed]))
check("placement: results keep their order and contents across a split batch",
      len(placed) == 12
      and [b["id"] for b in placed[7]["message"]["content"]] == ["c2", "c3"]
      and [b["content"] for b in placed[8]["message"]["content"]] == ["2", "3"],
      " ".join(marks(placed)))
after = companion.build_lines(batch_msgs, None, "task-1", str(tmpdir), "s1", agent_blocks=[dict(instr_b, at=99)])
check("placement: an instruction anchored past the transcript follows it",
      marks(after)[-1] == "U:instr", " ".join(marks(after)))

# --- tail placement + dedupe: the handler's new instruction policy ----------
# Session without the instruction: a tail record is appended after the
# comments; with it already in the file, nothing is injected again.
instr_file = tmpdir / "instr-session.jsonl"
instr_out = [
    {"type": "user", "uuid": "x1", "message": {"role": "user", "content": "开场"},
     "timestamp": "2026-12-10T10:00:00Z"},
]
instr_file.write_text("\n".join(json.dumps(m) for m in instr_out) + "\n", encoding="utf-8")
check("dedupe: session without the block is not flagged",
      not companion.session_has_agent_instruction(str(instr_file), "胡瑶越-收入"))
check("dedupe: session carrying the block is flagged",
      companion.session_has_agent_instruction(str(instr_file), "开场") is False)
instr_out.append({"type": "user", "uuid": "x2",
                  "message": {"role": "user", "content": "[Multica agent 胡瑶越-收入] 平台初始指令：\n规则"},
                  "timestamp": "2026-12-10T10:01:00Z"})
instr_file.write_text("\n".join(json.dumps(m, ensure_ascii=False) for m in instr_out) + "\n", encoding="utf-8")
check("dedupe: session carrying the agent's block is flagged",
      companion.session_has_agent_instruction(str(instr_file), "胡瑶越-收入"))
check("dedupe: other agents' blocks do not match",
      not companion.session_has_agent_instruction(str(instr_file), "另一个"))
check("dedupe: missing file is never flagged",
      not companion.session_has_agent_instruction(str(tmpdir / "nope.jsonl"), "任意"))

# --- a re-export carries the Claude Code zone of an existing file as written ---
# Claude Code 0.6.9 sprinkles session-state rows through its zone (atis-latch,
# cost-state, ai-title, …). They matter only to a live GUI session and are pure
# bloat in a carried copy: state rows are dropped and duplicate ai-title rows
# collapse to the newest one. Dialog records keep their order and the link
# into the bridge's history sits on the first record that has a parentUuid.
carry_file = tmpdir / "carry.jsonl"
carry_rows = [
    {"type": "user", "uuid": "b-last", "parentUuid": "b-prev", "message": {"role": "user", "content": "x"},
     "isSidechain": False, "sessionId": "s1", "cwd": str(tmpdir), "timestamp": "", "version": "2.1.309",
     "gitBranch": "HEAD"},
    {"type": "atis-latch", "sessionId": "s1"},
    {"type": "cost-state", "sessionId": "s1"},
    {"type": "user", "uuid": "cc-u1", "parentUuid": "b-last", "message": {"role": "user", "content": "CC 追问"},
     "isSidechain": False},
    {"type": "assistant", "uuid": "cc-a1", "parentUuid": "cc-u1", "message": {"role": "assistant", "content": "ok"},
     "isSidechain": False},
    {"type": "ai-title", "aiTitle": "旧标题", "sessionId": "s1"},
    {"type": "mode", "mode": "default", "sessionId": "s1"},
    {"type": "ai-title", "aiTitle": "新标题", "sessionId": "s1"},
]
carry_file.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in carry_rows), encoding="utf-8")
carry_out = companion.carried_lines(str(carry_file), "NEW")
check("carry: state rows (incl. ai-title) are dropped, dialog carried in order",
      len(carry_out) == 2
      and json.loads(carry_out[0])["uuid"] == "cc-u1"
      and json.loads(carry_out[1])["uuid"] == "cc-a1",
      " | ".join(c[:60] for c in carry_out))
check("carry: the link record alone is re-pointed, later records stay as written",
      json.loads(carry_out[0])["parentUuid"] == "NEW" and json.loads(carry_out[1])["parentUuid"] == "cc-u1"
      and carry_out[1] == json.dumps(carry_rows[4], separators=(",", ":")) + "\n",
      " | ".join(c[:60] for c in carry_out))

# --- conversation shape: a bare nudge with no agent reply is not a comment ---
nudge_rows = [
    {"type": "user", "uuid": "n1", "parentUuid": None, "timestamp": "2026-12-16T03:00:00Z",
     "message": {"content": "继续"}},
    {"type": "user", "uuid": "n2", "parentUuid": "n1", "timestamp": "2026-12-16T03:01:00Z",
     "message": {"content": "搜代码用codegraph"}},
    {"type": "assistant", "uuid": "n3", "parentUuid": "n2", "timestamp": "2026-12-16T03:02:00Z",
     "message": {"role": "assistant", "content": [{"type": "text", "text": "已补做 codegraph init 并重新定位"}]}},
]
nudge_file = tmpdir / "nudge.jsonl"
nudge_file.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in nudge_rows), encoding="utf-8")
nudge_cmds: list[str] = []


def nudge_run_cli(_cli, cmd, timeout=120):
    nudge_cmds.append(Path(cmd[cmd.index("--content-file") + 1]).read_text(encoding="utf-8"))
    return json.dumps({"id": "c%d" % len(nudge_cmds)})


own_run_cli, own_state = companion.run_cli, companion.STATE_FILE
companion.run_cli = nudge_run_cli
companion.STATE_FILE = tmpdir / "nudge-state.json"
try:
    nudge_res = companion.sync_back("issue-nudge", str(nudge_file))
    check("nudge: a bare 继续 with no agent reply is not posted",
          nudge_res.get("posted") == 1 and len(nudge_cmds) == 1, nudge_res)
    body = nudge_cmds[0] if nudge_cmds else ""
    check("nudge: the substantive turn still posts as question + 【名】reply",
          "搜代码用codegraph" in body and "已补做 codegraph init" in body and "【" in body,
          body[:120])
finally:
    companion.run_cli, companion.STATE_FILE = own_run_cli, own_state

# --- isolation: the real local state files must be untouched ---------------
state_after = real_state_snapshot()
check("isolation: real local state files left untouched", state_after == state_before,
      "changed: " + ", ".join(p.name for p, b, a in zip(REAL_STATE, state_before, state_after) if a != b))

print("\n" + ("ALL PASS" if not fails else "FAILURES: " + ", ".join(fails)))
sys.exit(1 if fails else 0)
