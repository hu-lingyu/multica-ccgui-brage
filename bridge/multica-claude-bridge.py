#!/usr/bin/env python3
"""Multica -> Claude Code session bridge.

Exports a Multica run's message log (via `multica issue run-messages`) into a
Claude Code session JSONL under ~/.claude/projects/<encoded-cwd>/, so the
conversation shows up in IDEA's Claude Code plugin and can be resumed with
full context — no full re-run, no context re-injection.

The exported session is a normal Claude Code session: open IDEA at --cwd,
pick the session (named after the Multica issue), and continue from the
exact code state the agent reached.

Usage:
  python multica-claude-bridge.py <run-id> --cwd D:\\path\\to\\project
  python multica-claude-bridge.py --issue ISSUE-123 --run 01a2599a --cwd D:\\proj
  python multica-claude-bridge.py <run-id> --cwd D:\\proj --out C:\\custom.jsonl

Requires the multica CLI on PATH or via --cli. Only stdlib is used.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

CLAUDE_VERSION = "2.1.309"
NAMESPACE = uuid.UUID("a3c2e7b1-4d5b-4f6a-9c8d-2e1f0a9b8c7d")
# Platform scaffolding is not page content; kept identical to companion.py.
PLATFORM_SCAFFOLD_RE = re.compile(
    r"^(?:\[Multica(?:\]|\s平台|\s任务工单)|你正在\s*Multica|系统提示[:：]|You are running on Multica)",
    re.IGNORECASE,
)

DEFAULT_CLI_CANDIDATES = [
    str(Path.home() / "AppData/Local/Programs/@multicadesktop/resources/app.asar.unpacked/resources/bin/multica.exe"),
    "multica",
]


CLI_TIMEOUT = 180  # companion parity: a hung daemon must not hang the bridge


def run_cli(cli: str, args: list[str]) -> str:
    """Run the multica CLI, return stdout. Raise on failure."""
    cmd = [cli, *args, "--output", "json"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=CLI_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"multica {' '.join(args[:2])} timed out after {CLI_TIMEOUT}s")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise RuntimeError(f"multica {' '.join(args[:2])} failed: {detail[-1] if detail else 'unknown error'}")
    return proc.stdout


def detect_cli(explicit: str | None) -> str:
    if explicit:
        return explicit
    for cand in DEFAULT_CLI_CANDIDATES:
        if os.path.isfile(cand):
            return cand
    found = shutil_which("multica")
    if found:
        return found
    raise RuntimeError(
        "multica CLI not found. Pass --cli <path> (bundled copy: "
        "%LOCALAPPDATA%\\Programs\\@multicadesktop\\resources\\app.asar.unpacked\\resources\\bin\\multica.exe)"
    )


def shutil_which(name: str) -> str | None:
    for p in os.environ.get("PATH", "").split(os.pathsep):
        cand = Path(p) / name
        if cand.is_file():
            return str(cand)
    return None


def detect_profile(explicit: str | None) -> str:
    if explicit:
        return explicit
    env = os.environ.get("MULTICA_PROFILE")
    if env:
        return env
    root = Path.home() / ".multica" / "profiles"
    if not root.is_dir():
        raise RuntimeError(f"no multica profiles under {root}")
    profiles = sorted(d.name for d in root.iterdir() if d.is_dir())
    if not profiles:
        raise RuntimeError("no multica profiles found")
    if len(profiles) == 1:
        return profiles[0]
    desktop = [p for p in profiles if p.startswith("desktop-")]
    if len(desktop) == 1:
        return desktop[0]
    # Several desktop profiles: prefer the one with a live daemon, then the one
    # matching the desktop app's configured server.
    desktop_json = Path.home() / ".multica" / "desktop.json"
    preferred = None
    if desktop_json.is_file():
        try:
            api_url = json.loads(desktop_json.read_text(encoding="utf-8")).get("apiUrl", "")
            if api_url:
                host = api_url.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
                preferred = next((p for p in desktop if host in p), None)
        except Exception:
            pass
    for p in (preferred,) + tuple(desktop):
        pid_file = Path.home() / ".multica" / "profiles" / p / "daemon.pid"
        if pid_file.is_file():
            try:
                pid = int(pid_file.read_text().strip())
                if pid > 0:
                    import ctypes

                    kernel32 = ctypes.windll.kernel32
                    handle = kernel32.OpenProcess(0x1000, False, pid)
                    if handle:
                        kernel32.CloseHandle(handle)
                        return p
            except Exception:
                pass
    raise RuntimeError(
        "multiple profiles found; pass --profile (available: " + ", ".join(profiles) + ")"
    )


def detect_workspace(cli: str, profile: str, explicit: str | None) -> str:
    if explicit:
        return explicit
    try:
        out = run_cli(cli, ["workspace", "list", "--profile", profile])
        data = json.loads(out)
        if isinstance(data, list) and len(data) == 1:
            return data[0]["id"]
    except Exception:
        pass
    raise RuntimeError(
        "cannot resolve a single workspace; pass --workspace-id "
        "(run `multica workspace list --profile <name> --output json` to see yours)"
    )


def project_dir_name(cwd: str) -> str:
    """Mirror Claude Code's own project-dir encoding: each non-alphanumeric char -> '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def session_id_for(task_id: str) -> str:
    return str(uuid.uuid5(NAMESPACE, "multica-bridge:" + task_id))


def issue_context_prompt(issue: dict) -> str:
    title = issue.get("title") or "(untitled issue)"
    desc = (issue.get("description") or "").strip()
    parts = [f"[Multica issue {issue.get('identifier') or issue.get('id')}] {title}"]
    if desc:
        parts.append(desc)
    parts.append(
        "\n\n---\nThe following is the exported transcript of the Multica agent run on this "
        "issue. Continue the work in this IDE session with full context."
    )
    parts.append(CC_BOUNDARY_NOTICE)
    return "\n".join(parts)


# Emitted in every exported CC session: the continuation runs in Claude Code,
# not on the Multica agent runtime, so state-changing platform steps (status
# transitions, property updates, assignments) must not be replayed there — the
# API returns success without persisting, and a stuck agent then retries the
# endpoint forever. The Multica side owns state.
CC_BOUNDARY_NOTICE = """

---

[CC 续聊环境边界]
本会话由 Multica 导出，在 IDE 的 Claude Code 中续聊。在 CC 中请遵守：
- 不要调用 Multica API 或 multica CLI 修改工单（状态流转、属性设置、指派等一律不在 CC 中执行）；
- 平台智能体指令里「完成后设置属性 / 流转状态」等步骤，在 CC 续聊环境中不执行——状态与属性由 Multica 侧处理；
- 你只需完成分析与产出，结论以评论形式同步回 Multica；如认为工单状态需要变更，在评论中写明建议，由 Multica 侧处理。
"""


def is_platform_scaffold(m: dict) -> bool:
    if m.get("type") == "system":
        return True
    if m.get("type") == "text":
        return bool(PLATFORM_SCAFFOLD_RE.search(str(m.get("text") or "").lstrip()[:200]))
    return False


# A tool call whose result never reached the transcript gets this text as its
# tool_result, so an exported record of calls is always answered.
UNANSWERED_TOOL_RESULT = "[no result was recorded for this tool call]"

# The exact set of keys the bridge itself writes on every record; a record
# matching it was written by an earlier export of ours.
BRIDGE_RECORD_KEYS = {"uuid", "sessionId", "cwd", "gitBranch", "version", "type",
                      "parentUuid", "isSidechain", "message", "timestamp"}


def _is_bridge_shaped(rec: dict) -> bool:
    return set(rec.keys()) == BRIDGE_RECORD_KEYS


AGENT_WORKDIR_RE = re.compile(r'[A-Za-z]:[\\/]+Users[\\/]+[^\\/\'"\s]+[\\/]+multica_workspaces[^\s\'"\\]*')


def _iter_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _iter_strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _iter_strings(v)


def collect_agent_paths(messages: list[dict], cwd: str) -> list[tuple[str, str]]:
    """Tool inputs sometimes cite another machine's workdir (a file the agent
    read while analyzing a sibling issue). Map every agent-machine path found
    in tool inputs to the local project so file chips resolve."""
    found: dict[str, str] = {}
    for m in messages:
        if m.get("type") != "tool_use":
            continue
        for s in _iter_strings(m.get("input") or {}):
            for match in AGENT_WORKDIR_RE.finditer(s):
                root = _workdir_root(match.group(0))
                if root:
                    found[root] = cwd
    return list(found.items())


def _workdir_root(cited: str) -> str:
    """.../Users/u/multica_workspaces<suffix> part of a cited agent path: the
    string up to the first separator after the multica_workspaces token."""
    i = cited.find("multica_workspaces")
    if i < 0:
        return ""
    j = i + len("multica_workspaces")
    while j < len(cited) and (cited[j].isalnum() or cited[j] in "._-"):
        j += 1
    return cited[:j]


def rewrite_agent_paths(value, replacements: list[tuple[str, str]]):
    """Remap agent-machine absolute paths onto the local project dir so CC
    GUI chips resolve inside the project tree. Plain str.replace (longest
    first): no regex, so no catastrophic backtracking on long tool inputs."""
    if isinstance(value, str):
        s = value
        for old, new in sorted(replacements, key=lambda kv: -len(kv[0])):
            if old:
                s = s.replace(old, new)
        return s
    if isinstance(value, dict):
        return {k: rewrite_agent_paths(v, replacements) for k, v in value.items()}
    if isinstance(value, list):
        return [rewrite_agent_paths(v, replacements) for v in value]
    return value


def build_lines(messages: list[dict], issue: dict | None, task_id: str, cwd: str, session: str,
                path_map: list[tuple[str, str]] | None = None) -> list[dict]:
    """Transform Multica TaskMessagePayload records into Claude Code JSONL lines."""
    lines: list[dict] = []
    parent: str | None = None

    def emit(rec: dict) -> None:
        nonlocal parent
        rec["parentUuid"] = parent
        rec["sessionId"] = session
        rec["cwd"] = cwd
        rec["version"] = CLAUDE_VERSION
        rec["gitBranch"] = "HEAD"
        rec["isSidechain"] = False
        lines.append(rec)
        parent = rec["uuid"]

    def stamp(rec: dict, ts: str) -> dict:
        rec["uuid"] = str(uuid.uuid4())
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            rec["timestamp"] = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        except ValueError:
            rec["timestamp"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return rec

    # Opening user turn: the issue itself (the run-messages log only carries the
    # agent's side of the conversation).
    if issue is not None:
        emit(
            stamp(
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": [{"type": "text", "text": issue_context_prompt(issue)}],
                    },
                },
                "",
            )
        )

    pending_text: list[str] = []

    def flush_text() -> None:
        nonlocal pending_text
        if not pending_text:
            return
        emit(
            stamp(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "\n\n".join(pending_text).strip()}],
                    },
                },
                "",
            )
        )
        pending_text = []

    # A run segment's tool traffic travels as one batch: every call in a single
    # assistant record, every result in the user record right after it. CC GUI
    # pages a session by user-typed records, so one record per exchange spent a
    # paging turn on every tool call and pushed the session start out of view.
    calls: list[dict] = []
    results: dict[str, dict] = {}
    unanswered: set[str] = set()
    last_call_ts = ""
    last_result_ts = ""

    def flush_batch() -> None:
        nonlocal calls, results, unanswered
        if not calls:
            return
        emit(
            stamp(
                {"type": "assistant", "message": {"role": "assistant", "content": calls}},
                last_call_ts,
            )
        )
        # A call that never got its result still needs one: a record of calls is
        # answered by the record after it, or the session cannot be resumed.
        answered = [
            results.get(call["id"])
            or {
                "type": "tool_result",
                "tool_use_id": call["id"],
                "content": UNANSWERED_TOOL_RESULT,
                "is_error": True,
            }
            for call in calls
        ]
        emit(
            stamp(
                {"type": "user", "message": {"role": "user", "content": answered}},
                last_result_ts,
            )
        )
        calls, results, unanswered = [], {}, set()

    for m in messages:
        if is_platform_scaffold(m):
            continue
        ts = m.get("created_at") or ""
        mtype = m.get("type")
        if mtype == "tool_use":
            if not calls:
                flush_text()  # narration ahead of a segment's tool traffic keeps its place
            inp = m.get("input") or {}
            if not isinstance(inp, dict):
                inp = {"value": inp}
            inp = rewrite_agent_paths(inp, path_map or [])
            call_id = m.get("call_id") or str(uuid.uuid4())
            calls.append(
                {
                    "type": "tool_use",
                    "id": call_id,
                    "name": m.get("tool") or "unknown",
                    "input": inp,
                }
            )
            unanswered.add(call_id)
            last_call_ts = ts
        elif mtype == "tool_result":
            call_id = m.get("call_id") or ""
            if call_id not in unanswered:
                continue  # not a call of the open batch: dropped upstream, or already answered
            out = m.get("output")
            if not isinstance(out, str):
                out = json.dumps(out, ensure_ascii=False) if out is not None else ""
            if m.get("output_truncated") is True:
                out += "\n[output truncated by Multica]"
            results[call_id] = {
                "type": "tool_result",
                "tool_use_id": call_id,
                "content": out,
            }
            unanswered.discard(call_id)
            last_result_ts = ts
        elif mtype == "text":
            # Run transcripts carry assistant narration under "text"; "content"
            # is accepted as well for other payload shapes. Narration written
            # inside a segment waits for the batch to close: a result can only
            # sit in the record right after the calls.
            piece = str(m.get("text") or m.get("content") or "").strip()
            if piece:
                pending_text.append(piece)
        elif mtype == "error":
            flush_batch()
            flush_text()
            emit(
                stamp(
                    {
                        "type": "user",
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": f"[run error] {m.get('content') or ''}"}],
                        },
                    },
                    ts,
                )
            )
        else:
            flush_batch()
            flush_text()
            emit(
                stamp(
                    {
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": f"[{mtype}] {m.get('content') or ''}"}],
                        },
                    },
                    ts,
                )
            )

    flush_batch()
    flush_text()
    return lines


def fetch_issue(cli: str, profile: str, workspace: str, issue_hint: str | None, messages: list[dict]) -> dict | None:
    """Resolve the issue behind a run when the caller didn't pass --issue."""
    issue_id = None
    for m in messages:
        if m.get("issue_id"):
            issue_id = m["issue_id"]
            break
    hint = issue_hint or issue_id
    if not hint:
        return None
    out = run_cli(cli, ["issue", "get", "--profile", profile, "--workspace-id", workspace, hint])
    return json.loads(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run_id", nargs="?", help="Multica run (task) id, full or short")
    ap.add_argument("--issue", help="Multica issue id or key (ISSUE-123); also used to scope a short run id")
    ap.add_argument("--run", dest="run_alt", help="Run id when --issue is passed positionally instead")
    ap.add_argument("--cwd", required=True, help="Real project path the session must live in (IDE project root)")
    ap.add_argument("--out", help="Output JSONL path (default: ~/.claude/projects/<encoded-cwd>/<session>.jsonl)")
    ap.add_argument("--cli", help="Path to the multica CLI")
    ap.add_argument("--profile", help="Multica profile name (default: auto-detect)")
    ap.add_argument("--workspace-id", help="Workspace id (default: auto-detect)")
    ap.add_argument("--no-issue-context", action="store_true", help="Skip the opening issue prompt")
    args = ap.parse_args()

    cli = detect_cli(args.cli)
    profile = detect_profile(args.profile)
    workspace = detect_workspace(cli, profile, args.workspace_id)

    run_id = args.run_id or args.run_alt
    if not run_id:
        ap.error("pass a run id (or --issue <key> --run <run-id>)")

    cmd_args = ["issue", "run-messages", "--profile", profile, "--workspace-id", workspace]
    if args.issue:
        cmd_args += ["--issue", args.issue]
    cmd_args.append(run_id)

    try:
        messages = json.loads(run_cli(cli, cmd_args))
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if not isinstance(messages, list):
        print("error: unexpected run-messages payload", file=sys.stderr)
        return 1

    issue = None if args.no_issue_context else fetch_issue(cli, profile, workspace, args.issue, messages)
    task_id = messages[0].get("task_id", run_id) if messages else run_id

    session = session_id_for(task_id)
    cwd = os.path.abspath(args.cwd)
    if not Path(cwd).is_dir():
        print(f"error: --cwd must be an existing directory: {cwd}", file=sys.stderr)
        return 1

    # build_lines receives the agent→local path map so tool-input chips cite
    # resolvable local paths (companion parity).
    path_map = collect_agent_paths(messages, cwd)
    lines = build_lines(messages, issue, task_id, cwd, session, path_map)

    out_path = Path(args.out) if args.out else (
        Path.home() / ".claude" / "projects" / project_dir_name(cwd) / f"{session}.jsonl"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # A re-export after the user continued the session in Claude Code must not
    # truncate the file: rebuild our own records, carry the CC zone verbatim.
    # (Same carry logic as companion.py — kept simpler here: refuse to
    # overwrite a file holding records we did not write, so no CC turn is
    # ever silently destroyed.)
    existing_records: list[dict] = []
    if out_path.exists():
        text = out_path.read_text(encoding="utf-8", errors="replace")
        for line in text.split("\n"):  # not splitlines(): U+2028 is legal in a JSON string
            if not line.strip():
                continue
            try:
                existing_records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    foreign = [r for r in existing_records
               if set(r.keys()) - {"parentUuid", "uuid", "type"} and not _is_bridge_shaped(r)]
    if foreign:
        print(
            "error: session file already holds Claude Code records "
            f"({len(foreign)} of {len(existing_records)}); re-exporting would drop them. "
            "Continue in Claude Code, or delete the file to force a fresh export.",
            file=sys.stderr,
        )
        return 1
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        for rec in lines:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    print(f"wrote {len(lines)} records -> {out_path}")
    print(f"session id: {session}")
    print(f"to resume: cd /d {cwd} && claude --resume {session}")
    print("in IDEA: open the project at the path above; the session appears in Claude Code's session list")
    return 0


if __name__ == "__main__":
    sys.exit(main())
