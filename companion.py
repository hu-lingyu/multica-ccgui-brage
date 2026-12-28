#!/usr/bin/env python3
"""MCB（Multica Claude 会话桥）— 本地 companion 服务。

本地面板（浏览器打开 http://127.0.0.1:8787）和 Multica 插件 surface（浏览器 iframe）
都无法直接写本机文件，这个服务补上那一半：在 127.0.0.1 上跑一个 HTTP 服务，
面板/插件通过它读取运行/消息并导出 Claude Code 会话 JSONL 到
~/.claude/projects/<编码路径>/。

用法:
  python companion.py serve       # 启动服务（明文 HTTP，默认 127.0.0.1:8787，--port 可改）
  python companion.py init        # 仅插件模式需要：生成本地证书并装入受信根存储（一次）
  python companion.py serve --https   # 仅插件模式需要（manifest 的 CSP 要求 https）

默认就是纯本地面板要用的明文 HTTP，不需要证书。只有要装 Multica 插件时才走
init + --https。仅 stdlib（init 另需 openssl）。multica CLI 需在 PATH 或 Desktop 安装目录下。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import hashlib
import ipaddress
import subprocess
import sys
import threading
import uuid
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
import urllib.request

CLAUDE_VERSION = "2.1.309"
NAMESPACE = uuid.UUID("a3c2e7b1-4d5b-4f6a-9c8d-2e1f0a9b8c7d")
HERE = Path(__file__).resolve().parent
CERT_DIR = HERE / "cert"
# Local state, kept next to this file; tests repoint these at a scratch dir.
STATE_FILE = HERE / "companion.json"
EXPORT_HISTORY_FILE = HERE / "export-history.json"
SYNCBACK_HISTORY_FILE = HERE / "syncback-history.json"

DEFAULT_CLI_CANDIDATES = [
    str(Path.home() / "AppData/Local/Programs/@multicadesktop/resources/app.asar.unpacked/resources/bin/multica.exe"),
    "multica",
]


CLI_TIMEOUT = 180  # seconds; a busy daemon must not wedge the server thread

# Browser boundary. The dashboard is same-origin; the Multica issue_panel
# surface runs in a sandboxed frame and therefore always sends Origin "null".
# Any other Origin is a page the user merely visited and is refused.
LOOPBACK_HOST_NAME = "localhost"  # the one accepted host name; any other must be a loopback IP literal
PLUGIN_SURFACE_PATHS = {
    "GET": {"/api/runs", "/api/messages"},
    "POST": {"/api/export"},
}


def is_loopback_host(host: str | None) -> bool:
    """True for "localhost" or a loopback IP literal, each optionally with a
    port. Only the text is inspected: a name is never resolved, so a DNS name
    that merely looks loopback ("127.evil.example") stays refused."""
    host = (host or "").strip().lower()
    if host.startswith("["):  # [::1]:8787
        name, _, rest = host[1:].partition("]")
        if not name or (rest and not (rest.startswith(":") and rest[1:].isdigit())):
            return False
    else:
        name, sep, port = host.rpartition(":")
        if not sep:
            name = host
        elif not port.isdigit():
            return False  # a bare IPv6 literal, or "127.0.0.1@evil.example"
    if name == LOOPBACK_HOST_NAME:
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False

def run_cli(cli: str, args: list[str]) -> str:
    cmd = [cli, *args, "--output", "json"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=CLI_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"multica {' '.join(args[:2])} timed out after {CLI_TIMEOUT}s (daemon busy?)")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise RuntimeError(f"multica {' '.join(args[:2])} failed: {detail[-1] if detail else 'unknown error'}")
    return proc.stdout


def shutil_which(name: str) -> str | None:
    for p in os.environ.get("PATH", "").split(os.pathsep):
        cand = Path(p) / name
        if cand.is_file():
            return str(cand)
    return None


def detect_cli() -> str:
    override = os.environ.get("MULTICA_CLI_PATH")
    if override and os.path.isfile(override):
        return override
    for cand in DEFAULT_CLI_CANDIDATES:
        if os.path.isfile(cand):
            return cand
    found = shutil_which("multica")
    if found:
        return found
    raise RuntimeError(
        "multica CLI not found. Install Multica Desktop, put multica.exe on PATH, "
        "or set MULTICA_CLI_PATH to its location."
    )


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
    # No live daemon pid (e.g. right after a reboot): fall back to the
    # profile the desktop app itself talks to, then any desktop profile.
    if preferred:
        return preferred
    if desktop:
        return desktop[0]
    raise RuntimeError(
        "multiple profiles found; set MULTICA_PROFILE (available: " + ", ".join(profiles) + ")"
    )


def detect_workspace(cli: str, profile: str) -> str:
    try:
        out = run_cli(cli, ["workspace", "list", "--profile", profile])
        data = json.loads(out)
        if isinstance(data, list) and len(data) == 1:
            return data[0]["id"]
    except Exception:
        pass
    raise RuntimeError(
        "cannot resolve a single workspace; set MULTICA_WORKSPACE_ID "
        "(run `multica workspace list --profile <name> --output json` to see yours)"
    )


def project_dir_name(cwd: str) -> str:
    """Mirror Claude Code's own project-dir encoding: each non-alphanumeric char -> '-'."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def session_id_for(task_id: str) -> str:
    return str(uuid.uuid5(NAMESPACE, "multica-bridge:" + task_id))


# Emitted in every exported CC session: the continuation runs in Claude Code,
# not on the Multica agent runtime, so state-changing platform steps (status
# transitions, property updates, assignments) must not be replayed there — the
# API returns success without persisting (property PUTs silently no-op), and a
# stuck agent then retries the endpoint forever. The Multica side owns state.
CC_BOUNDARY_NOTICE = """

---

[CC 续聊环境边界]
本会话由 Multica 导出，在 IDE 的 Claude Code 中续聊。在 CC 中请遵守：
- 不要调用 Multica API 或 multica CLI 修改工单（状态流转、属性设置、指派等一律不在 CC 中执行）；
- 平台智能体指令里「完成后设置属性 / 流转状态」等步骤，在 CC 续聊环境中不执行——状态与属性由 Multica 侧处理；
- 你只需完成分析与产出，结论以评论形式同步回 Multica；如认为工单状态需要变更，在评论中写明建议，由 Multica 侧处理。
"""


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


def rewrite_agent_paths(value, replacements: list[tuple[str, str]]):
    """Agent machines run in their own workdirs; tool inputs referencing those
    absolute paths break locally ("Cannot open the file..."). Remap them onto
    the local project dir so CC GUI chips resolve inside the project tree.
    Plain str.replace (longest first): no regex, so no catastrophic
    backtracking on long tool inputs."""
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


def stamp(rec: dict, ts: str) -> dict:
    rec["uuid"] = str(uuid.uuid4())
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        rec["timestamp"] = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    except ValueError:
        rec["timestamp"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return rec


def plain_record(rec: dict, parent: str | None, session: str, cwd: str) -> dict:
    """Finish a record the way build_lines' emit() does, for records written
    outside build_lines (tail instructions appended after the comments)."""
    rec["parentUuid"] = parent
    rec["sessionId"] = session
    rec["cwd"] = cwd
    rec["version"] = CLAUDE_VERSION
    rec["gitBranch"] = "HEAD"
    rec["isSidechain"] = False
    return rec


# Export content policy: an issue page's visible content (text, images,
# documents, comments) plus the agent's carried instructions are what a resumed
# CC session needs. Platform-injected scaffolding (system prompts, runtime
# directives) is backend content — transmitting it leaks internal instructions
# and invites the continuation to replay platform steps, so it is filtered out.
PLATFORM_SCAFFOLD_RE = re.compile(
    r"^(?:\[Multica(?:\]|\s平台|\s任务工单)|你正在\s*Multica|系统提示[:：]|"
    r"You are running on Multica)",
    re.IGNORECASE,
)


def is_platform_scaffold(m: dict) -> bool:
    """True for run messages that are platform/system scaffolding, not
    conversation content. Only text-shaped messages match: tool pairs are never
    touched, so tool_use/tool_result pairing stays intact."""
    if m.get("type") == "system":
        return True
    if m.get("type") == "text":
        return bool(PLATFORM_SCAFFOLD_RE.search(str(m.get("text") or "").lstrip()[:200]))
    return False


# A merged export of many runs can exceed the model's context window: every
# request then fails (e.g. HTTP 400) and the session is unusable, while a
# freshly started one with the same model works fine. Compress older content
# (tool outputs / long text get head+tail) instead of dropping whole messages,
# so the agent keeps full conversation structure and can still read the tail
# of every tool result. EXPORT_BUDGET_CHARS is the JSONL size budget.
EXPORT_BUDGET_CHARS = 1_500_000
TOOL_RESULT_HEAD, TOOL_RESULT_TAIL = 900, 500
TEXT_HEAD, TEXT_TAIL = 1200, 300
INPUT_HEAD, INPUT_TAIL = 600, 200


def _cap_text(s: str, head: int, tail: int) -> str:
    if len(s) <= head + tail:
        return s
    return s[:head] + f"\n…[已压缩，省略 {len(s) - head - tail} 字符；完整内容见 Multica 工单]…\n" + s[-tail:]


def _cap_strings(value, head: int, tail: int, depth: int = 0):
    """Recursively cap string leaves; dict/list structure is preserved."""
    if depth > 6:
        return value
    if isinstance(value, str):
        return _cap_text(value, head, tail)
    if isinstance(value, dict):
        return {k: _cap_strings(v, head, tail, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_cap_strings(v, head, tail, depth + 1) for v in value]
    return value


def compress_message(m: dict) -> dict:
    """Shrink one message's bulky payloads while keeping its structure."""
    out = dict(m)
    t = m.get("type")
    if t == "tool_result":
        out["output"] = _cap_strings(m.get("output") or "", TOOL_RESULT_HEAD, TOOL_RESULT_TAIL)
    elif t == "text":
        out["content"] = _cap_text(m.get("content") or "", TEXT_HEAD, TEXT_TAIL)
    elif t == "tool_use":
        out["input"] = _cap_strings(m.get("input") or {}, INPUT_HEAD, INPUT_TAIL)
    return out


def compress_messages_to_budget(messages: list[dict], budget: int) -> tuple[list[dict], int, int]:
    """Return (messages, compressed_count, dropped_count).

    The newest messages stay verbatim; older ones get payloads compressed.
    Only when even compressed content overflows does the oldest prefix drop,
    walked past any leading tool_result so no tool_use loses its result.
    """
    total = sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)
    if total <= budget:
        return messages, 0, 0

    # Newest verbatim within ~55% of the budget; the rest gets compressed.
    size = 0
    split = len(messages)
    for i in range(len(messages) - 1, -1, -1):
        s = len(json.dumps(messages[i], ensure_ascii=False))
        if size + s > budget * 0.55:
            break
        size += s
        split = i

    kept = [compress_message(m) if i < split else messages[i] for i, m in enumerate(messages)]
    kept_size = sum(len(json.dumps(m, ensure_ascii=False)) for m in kept)
    while kept and kept_size > budget:
        dropped = kept.pop(0)
        kept_size -= len(json.dumps(dropped, ensure_ascii=False))
    while kept and kept[0].get("type") == "tool_result":
        kept.pop(0)
    if not kept:
        kept = [messages[-1]]
    compressed = sum(1 for i, m in enumerate(messages) if i < split)
    return kept, compressed, len(messages) - len(kept)


# --- Semantic (model-driven) compression -------------------------------------
# Layered design (borrowed from billion-context, adapted to offline export):
#   Zone A (newest ~55% of budget): verbatim.
#   Zone B (everything before it): replaced by ONE model-generated summary
#     block placed right after the issue context, so the session prefix stays
#     stable (prompt-cache friendly) and the resumed agent keeps the full
#     story instead of truncated tool logs.
#   Full text stays in the Multica issue — the summary block is the pointer
#     (reversibility), like billion-context's decompress/search tools.
# The summary backend defaults to magpie (the local Claude Code relay, see
# ~/.claude/settings.json); override via MCB_SUMMARY_BASE / MCB_SUMMARY_TOKEN /
# MCB_SUMMARY_MODEL. Any failure falls back to head+tail truncation, so an
# export never breaks just because the summarizer is unreachable.
SUMMARY_BASE = os.environ.get("MCB_SUMMARY_BASE", "http://127.0.0.1:3425")
SUMMARY_TOKEN = os.environ.get("MCB_SUMMARY_TOKEN", "magpie")
SUMMARY_MODEL = os.environ.get("MCB_SUMMARY_MODEL", "deepseek/deepseek-flash[1m]")
SUMMARY_INPUT_CHARS = 80_000  # pre-trimmed transcript fed to one summarizer call
SUMMARY_TIMEOUT = 120
SUMMARY_CACHE = HERE / "summary-cache.json"
SUMMARY_CACHE_MAX = 50

SUMMARY_SYSTEM = (
    "你是会话压缩器：把一段 Multica agent 运行记录压缩成结构化摘要，供后续开发在 IDE 中续聊使用。"
    "输出中文 Markdown，固定包含这些小节：## 背景与目标 / ## 关键结论 / "
    "## 修改过的文件（保留完整路径）/ ## 运行过的命令与结果 / ## 未解决的问题与下一步。"
    "只记录事实，不加评论；保留工单编号、文件路径、类名/方法名、commit 号等关键定位信息。"
)


def _render_for_summary(messages: list[dict]) -> str:
    """Compact chronological rendering of a message zone for the summarizer.

    Tool outputs / long text are pre-trimmed (head+tail) so even a huge zone
    fits one model call; when the zone still overflows, the NEWEST records are
    kept (they matter most for the continuation) and the OLDEST are left out —
    they overlap the issue context already verbatim at the session opening.
    """
    parts: list[str] = []
    size = 0
    for m in reversed(messages):
        ts = (m.get("created_at") or "")[:16]
        t = m.get("type")
        if t == "text":
            body, label = _cap_text(m.get("content") or "", 1500, 400), "assistant"
        elif t == "tool_use":
            body = _cap_text(json.dumps(m.get("input") or {}, ensure_ascii=False), 800, 200)
            label = f"tool_use {m.get('tool') or '?'}"
        elif t == "tool_result":
            out = m.get("output")
            body = _cap_text(out if isinstance(out, str) else json.dumps(out, ensure_ascii=False), 900, 400)
            label = "tool_result"
        elif t == "error":
            body, label = _cap_text(m.get("content") or "", 500, 100), "error"
        else:
            continue
        if not body:
            continue
        chunk = f"[{ts}] {label}: {body}"
        if size + len(chunk) > SUMMARY_INPUT_CHARS:
            break
        parts.append(chunk)
        size += len(chunk)
    parts.reverse()
    if len(parts) < len(messages):
        parts.insert(0, "[注] 区间最旧的若干条记录未纳入摘要输入（其内容在工单上下文/评论中）。")
    return "\n".join(parts)


def _call_summary_api(system: str, user: str) -> str | None:
    """One Anthropic-compatible /v1/messages call through the summary backend."""
    body = json.dumps({
        "model": SUMMARY_MODEL,
        "max_tokens": 4000,
        "system": system,
        "messages": [{"role": "user", "content": user}],
    }).encode("utf-8")
    req = urllib.request.Request(
        SUMMARY_BASE.rstrip("/") + "/v1/messages",
        data=body,
        headers={
            "anthropic-version": "2023-06-01",
            "x-api-key": SUMMARY_TOKEN,
            "content-type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=SUMMARY_TIMEOUT) as r:
            data = json.loads(r.read())
        text = "\n".join(
            b.get("text", "") for b in data.get("content", []) if b.get("type") == "text"
        ).strip()
        return text or None
    except Exception:
        return None


def _summary_cache() -> dict:
    try:
        data = json.loads(SUMMARY_CACHE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _save_summary_cache(cache: dict) -> None:
    try:
        entries = sorted(
            cache.items(), key=lambda kv: kv[1].get("created") or "", reverse=True
        )[:SUMMARY_CACHE_MAX]
        SUMMARY_CACHE.write_text(
            json.dumps(dict(entries), ensure_ascii=False, indent=1), encoding="utf-8"
        )
    except Exception:
        pass  # cache is best-effort; never fail an export over it


def compress_messages(
    messages: list[dict], budget: int, issue: dict | None = None,
    cache_key: str | None = None,
) -> tuple[list[dict], int, int, int]:
    """Layered compression: (messages, compressed, dropped, summarized).

    Newest ~55% of the budget stays verbatim; the older zone is replaced by
    ONE model-generated summary block (semantic compression, like Claude Code's
    auto-compact). Falls back to head+tail truncation when no summary backend
    is reachable, so exports never fail.
    """
    total = sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)
    if total <= budget:
        return messages, 0, 0, 0

    # Newest verbatim within ~55% of the budget; everything before is summarized.
    size = 0
    split = len(messages)
    for i in range(len(messages) - 1, -1, -1):
        s = len(json.dumps(messages[i], ensure_ascii=False))
        if size + s > budget * 0.55:
            break
        size += s
        split = i
    if split <= 0:
        kept, compressed, dropped = compress_messages_to_budget(messages, budget)
        return kept, compressed, dropped, 0

    middle, verbatim = messages[:split], messages[split:]
    rendered = _render_for_summary(middle)
    identifier = (issue or {}).get("identifier") or (issue or {}).get("id") or "此工单"
    if not rendered:
        kept, compressed, dropped = compress_messages_to_budget(messages, budget)
        return kept, compressed, dropped, 0

    summary = None
    key = hashlib.sha1(f"{cache_key}|{rendered}".encode("utf-8")).hexdigest() if cache_key else None
    if key:
        summary = _summary_cache().get(key, {}).get("summary")
    if not summary:
        user = (
            f"以下是工单 {identifier} 较早的运行记录（按时间正序；区间开头部分可能已省略，"
            "工具输出已截短，完整内容在 Multica 工单可查）：\n\n"
            f"{rendered}\n\n请输出该区间的压缩摘要。"
        )
        summary = _call_summary_api(SUMMARY_SYSTEM, user)
        if summary and key:
            cache = _summary_cache()
            cache[key] = {
                "summary": summary,
                "created": datetime.now(timezone.utc).isoformat(),
            }
            _save_summary_cache(cache)
    if not summary:
        # Summarizer unreachable: keep the old head+tail behavior.
        kept, compressed, dropped = compress_messages_to_budget(messages, budget)
        return kept, compressed, dropped, 0

    first_ts = (middle[0].get("created_at") or "")[:16]
    last_ts = (middle[-1].get("created_at") or "")[:16]
    span = f"{first_ts} → {last_ts}" if first_ts and last_ts else "时间未知"
    block = (
        f"[Multica 历史压缩摘要] 以下较早的运行记录（{span}，共 {len(middle)} 条）已由模型压缩为语义摘要；"
        f"原文可查 Multica 工单 {identifier}（完整消息流与评论）。续聊时以此摘要为历史背景：\n\n{summary}"
    )
    out = [
        {"type": "text", "content": block, "created_at": middle[0].get("created_at") or ""},
        *verbatim,
    ]
    return out, len(middle), 0, 1


# A tool call whose result never reached the transcript gets this text as its
# tool_result, so an exported record of calls is always answered.
UNANSWERED_TOOL_RESULT = "[no result was recorded for this tool call]"


def anchored_agent_blocks(messages: list[dict], runs: list[dict], agents: dict[str, dict],
                          pinned: dict | None = None) -> list[dict]:
    """Each carried agent instruction with the transcript index it belongs to.

    Multica injects an agent's instructions when the agent is first brought
    onto an issue, so a block is anchored to the first message of that agent's
    earliest run ({"text", "at", "created_at"}); an agent seen again in a later
    run adds nothing. A message whose run cannot be told (the summary of an
    older zone) counts as the oldest zone, so a run whose messages were all
    summarised away still anchors ahead of the summary. `pinned` keeps only
    that agent's block, at its own first run or, if it never ran on the issue,
    after the whole transcript.
    """
    run_zone = {str(run.get("id")): zone for zone, run in enumerate(runs)}
    zones = [run_zone.get(str(m.get("task_id") or ""), 0) for m in messages]

    def anchor(zone: int) -> int:
        return next((i for i, z in enumerate(zones) if z >= zone), len(messages))

    def block(agent: dict, at: int) -> dict | None:
        text = str(agent.get("instructions") or "").strip()
        if not text:
            return None
        ahead = messages[at] if at < len(messages) else {}
        return {
            "text": f"[Multica agent {agent.get('name') or 'agent'}] 平台初始指令：\n{text}",
            "at": at,
            "created_at": ahead.get("created_at") or "",
        }

    if pinned is not None:
        ran = [
            zone for zone, run in enumerate(runs)
            if str(run.get("agent_id") or "") == str(pinned.get("id") or "")
        ]
        first = block(pinned, anchor(ran[0]) if ran else len(messages))
        return [first] if first else []

    blocks: list[dict] = []
    seen_agent_ids: set[str] = set()
    for run in runs:
        agent = agents.get(str(run.get("agent_id") or ""))
        if not agent or str(agent.get("id") or "") in seen_agent_ids:
            continue
        seen_agent_ids.add(str(agent.get("id") or ""))
        made = block(agent, anchor(run_zone[str(run.get("id"))]))
        if made:
            blocks.append(made)
    return blocks


def build_lines(messages: list[dict], issue: dict | None, task_id: str, cwd: str, session: str,
                path_map: list[tuple[str, str]] | None = None,
                agent_blocks: list[dict] | None = None) -> list[dict]:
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

    # Agent platform instructions (Multica agent definitions) are not part of
    # the run transcript. Each one is emitted at its anchor in the transcript,
    # behind the narration and tool traffic that precede it, so the ticket
    # stays the session's first record. See anchored_agent_blocks.
    anchored: dict[int, list[dict]] = {}
    for block in agent_blocks or []:
        anchored.setdefault(block["at"], []).append(block)

    def emit_instructions(at: int) -> None:
        for block in anchored.pop(at, []):
            emit(
                stamp(
                    {
                        "type": "user",
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": block["text"]}],
                        },
                    },
                    block.get("created_at") or "",
                )
            )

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

    for index, m in enumerate(messages):
        if index in anchored:
            flush_batch()
            flush_text()
            emit_instructions(index)
        if is_platform_scaffold(m):
            continue  # platform/system scaffolding is not page content
        ts = m.get("created_at") or ""
        mtype = m.get("type")
        if mtype == "tool_use":
            if not calls:
                flush_text()  # narration ahead of a segment's tool traffic keeps its place
            inp = m.get("input") or {}
            if not isinstance(inp, dict):
                inp = {"value": inp}
            if path_map:
                inp = rewrite_agent_paths(inp, path_map)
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
        elif mtype == "thinking":
            continue  # the agent's private reasoning: not conversation content
        elif mtype == "text":
            # Run transcripts carry assistant narration under "text";
            # "content" is accepted as well for other payload shapes. Narration
            # written inside a segment waits for the batch to close: a result can
            # only sit in the record right after the calls.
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
    for at in sorted(anchored):  # an anchor past the transcript: the agent never ran
        emit_instructions(at)
    return lines


def fetch_comments(cli: str, profile: str, workspace: str, issue_id: str) -> list[dict]:
    out = run_cli(cli, ["issue", "comment", "list", issue_id, "--profile", profile,
                        "--workspace-id", workspace, "--output", "json"])
    data = json.loads(out)
    return data if isinstance(data, list) else data.get("comments", data.get("items", []))


def fetch_member_names(cli: str, profile: str, workspace: str) -> dict[str, str]:
    """Workspace members keyed by user id → display name, so human comments
    carry their author's name instead of the bare 'member' type."""
    try:
        out = run_cli(cli, ["workspace", "member", "list", "--profile", profile,
                            "--workspace-id", workspace])
        data = json.loads(out)
    except Exception:
        return {}
    members = data if isinstance(data, list) else (data.get("members") or [])
    if not isinstance(members, list):
        return {}
    names = {}
    for m in members:
        if isinstance(m, dict) and m.get("user_id") and m.get("name"):
            names[str(m["user_id"])] = str(m["name"])
    return names


def comment_lines(cli: str, profile: str, workspace: str, issue_id: str, session: str,
                  cwd: str, parent: list[str | None],
                  agent_names: dict[str, dict] | None = None,
                  member_names: dict[str, str] | None = None,
                  task_agent_names: dict[str, str] | None = None,
                  skip: set[str] | None = None) -> list[dict]:
    """Issue comments become session messages: agent comments render as the
    agent's voice, human comments as user messages. `parent` carries the
    running parentUuid so the comment block chains onto the transcript.
    `skip` holds the keys of comments already present as CC records."""
    agent_names = agent_names or {}
    member_names = member_names or {}
    task_agent_names = task_agent_names or {}
    skip = skip or set()
    lines: list[str] = []
    for c in sorted(fetch_comments(cli, profile, workspace, issue_id), key=lambda c: c.get("created_at") or ""):
        content = " ".join(c["content"]) if isinstance(c.get("content"), list) else str(c.get("content") or "")
        if not content.strip():
            continue
        if _echo_key(content) in skip:
            continue  # an echo of this session's own sync-back
        atype = c.get("author_type") or "unknown"
        author_id = str(c.get("author_id") or "")
        if atype == "agent":
            # Agent comments carry the runtime user id, not the agent id;
            # the run that produced the comment links to its agent.
            who = (task_agent_names.get(str(c.get("source_task_id") or ""))
                   or str((agent_names.get(author_id) or {}).get("name") or "agent"))
        elif atype == "member":
            who = member_names.get(author_id) or "member"
        else:
            who = atype
        ts = c.get("created_at") or ""
        body = f"[Multica 评论 · {who} · {ts or ''}]\n\n{content}"
        rec = stamp(
            {"type": "assistant" if who == "agent" else "user",
             "message": {"role": "assistant" if who == "agent" else "user",
                         "content": [{"type": "text", "text": body}]}},
            ts,
        )
        rec["parentUuid"] = parent[0]
        rec["sessionId"] = session
        rec["cwd"] = cwd
        rec["version"] = CLAUDE_VERSION
        rec["gitBranch"] = "HEAD"
        rec["isSidechain"] = False
        lines.append(rec)
        parent[0] = rec["uuid"]
    return lines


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


WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^<>\"'|?*\\\s]+(?:\\[A-Za-z0-9_.\-\\ ]+)*")


def collect_missing_files(messages: list[dict], path_map: list[tuple[str, str]]) -> list[str]:
    """Local paths that tool_use inputs reference under an agent-machine
    workdir but that do not exist locally. Attachments can fill these."""
    missing: list[str] = []
    seen: set[str] = set()
    for m in messages:
        if m.get("type") != "tool_use":
            continue
        for s in _iter_strings(m.get("input") or {}):
            for cand in WIN_PATH_RE.findall(s):
                for old, new in path_map:
                    if cand.startswith(old):
                        local = new + cand[len(old):]
                        if local not in seen and not Path(local).exists():
                            seen.add(local)
                            missing.append(local)
                        break
    return missing


def materialize_attachments(cli: str, profile: str, workspace: str, issue_id: str,
                            missing: list[str]) -> list[str]:
    """Download issue attachments so file chips exported from a run resolve
    on this machine. Agent reports live as attachments, not in the workdir."""
    atts: list[dict] = []
    for c in fetch_comments(cli, profile, workspace, issue_id):
        atts.extend(c.get("attachments") or [])
    if not atts or not missing:
        return []
    made: list[str] = []
    for local in missing:
        stem = Path(local).stem
        pick = next(
            (a for a in atts if stem and stem in (Path(a["filename"]).stem if a.get("filename") else "")),
            None,
        )
        if pick is None and len(atts) == 1:
            pick = atts[0]
        if pick is None:
            continue
        parent = Path(local).parent
        parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            [cli, "attachment", "download", pick["id"], "-o", str(parent),
             "--profile", profile, "--workspace-id", workspace],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=CLI_TIMEOUT,
        )
        src = parent / (pick.get("filename") or pick["id"])
        if not src.is_file():
            continue
        if src.name != Path(local).name:
            # os.rename fails on Windows when the destination exists (the
            # common re-export case: the file was materialized before);
            # overwrite it instead of failing the whole export.
            if os.path.exists(local):
                os.replace(str(src), local)
            else:
                shutil.move(str(src), local)
        made.append(local)
    return made


SEED_RE = re.compile(r"\[Multica issue ([A-Za-z]+-\d+)\]")
COMMENT_MARK = "[Multica 评论"


def cwd_issue_map() -> dict[str, str]:
    """cwd → issue identifier, from past exports: a hand-started CC GUI session
    in a bridge-exported project still resolves to its issue."""
    mapping: dict[str, str] = {}
    for e in load_history():
        cwd = (e.get("cwd") or "").strip()
        ident = (e.get("identifier") or "").strip()
        if cwd and ident:
            mapping[cwd] = ident
    return mapping


def sessions_root() -> Path:
    return Path.home() / ".claude" / "projects"


def scan_sessions(limit: int = 60) -> list[dict]:
    """Recent Claude Code session files, newest first, with the Multica issue
    each one belongs to: the seed line when the bridge exported it, else the
    issue whose project cwd the session runs in."""
    cwd_map = cwd_issue_map()
    items: list[dict] = []
    # stat() inside sorted(): a session file deleted by Claude Code between
    # glob and sort raises; treat a vanished file as oldest.
    def _mtime(p: Path) -> float:
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0

    for path in sorted(sessions_root().glob("*/*.jsonl"), key=_mtime, reverse=True):
        if len(items) >= limit:
            break
        try:
            # Session files reach tens of MB; reading only the head keeps
            # /api/sessions off the whole-file IO path.
            head: list[str] = []
            with open(path, encoding="utf-8", errors="replace") as f:
                for _ in range(10):
                    line = f.readline()
                    if not line:
                        break
                    head.append(line.rstrip("\n"))
            first = json.loads(head[0]) if head else {}
        except Exception:
            continue
        texts: list[str] = []
        cwd = ""
        for line in head:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            content = (rec.get("message") or {}).get("content")
            if isinstance(content, list):
                texts += [b.get("text", "") for b in content if isinstance(b, dict)]
            elif isinstance(content, str):
                texts.append(content)
            cwd = rec.get("cwd") or cwd
        text0 = " ".join(t for t in texts if t)
        hint = None
        title = ""
        m = SEED_RE.search(text0)
        if m:
            hint = m.group(1)
            # The seed line carries the issue title right after the marker;
            # pick the line that actually holds the marker (earlier lines may
            # hold the agent platform instruction).
            title = ""
            for ln in text0.splitlines():
                if SEED_RE.search(ln):
                    after = SEED_RE.split(ln, 1)[-1].strip()
                    title = after.splitlines()[0][:80] if after else ""
                    break
        elif cwd and cwd in cwd_map:
            hint = cwd_map[cwd]
        items.append({
            "path": str(path),
            "project": path.parent.name,
            "session": path.stem,
            # local wall-clock: fromtimestamp() with tz=UTC renders UTC, which
            # reads 8h early for a UTC+8 user
            "mtime": datetime.fromtimestamp(_mtime(path))
            .strftime("%Y-%m-%d %H:%M"),
            "issue_hint": hint,
            # True only when the seed line proves the bridge exported this
            # session; a cwd-only hint is a guess from the project directory.
            "bridge": bool(m),
            "issue_title": title,
        })
    return items


def extract_messages_from_records(records: list[dict], after_uuid: str | None = None) -> list[dict]:
    """Text messages from already-parsed session records (see
    extract_session_messages for the contract); the file is parsed once and
    shared with the boundary lookups."""
    out: list[dict] = []
    started = after_uuid is None
    for rec in records:
        if rec.get("type") not in ("user", "assistant"):
            continue
        # CLI /compact summary records are type:user with isCompactSummary;
        # isMeta marks harness-generated turns; both are not conversation.
        if rec.get("isCompactSummary") or rec.get("isMeta"):
            continue
        content = (rec.get("message") or {}).get("content")
        texts = []
        if isinstance(content, list):
            texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        elif isinstance(content, str):
            texts = [content]
        text = "\n".join(t for t in texts if t and t.strip())
        if not text:
            continue
        if not started:
            if rec.get("uuid") == after_uuid:
                started = True
            continue
        if not after_uuid and SEED_RE.search(text):
            continue  # our seed header, not a real turn
        if text.startswith("[Multica agent "):
            continue  # the carried agent instructions, not a CC GUI turn
        if any(p.search(text) for p in SCRUB_PATTERNS):
            continue  # harness telemetry ([acp-status] …), not conversation
        if text.startswith("[thinking]") or text.startswith("[error]"):
            continue  # legacy exports rendered reasoning/errors as [type] text
        text = scrub_acp_noise(text)
        if not text:
            continue  # the turn was pure harness receipts
        # Interruption markers wrap the user's command as a system line; the
        # text is scaffolding, not what the user typed as a turn.
        if text.startswith("[Request interrupted"):
            continue
        out.append({
            "uuid": rec.get("uuid") or "",
            "ts": rec.get("timestamp") or "",
            "role": "user" if rec.get("type") == "user" else "assistant",
            "text": text,
        })
    return out


def extract_session_messages(path: str, after_uuid: str | None = None) -> list[dict]:
    """Text messages of a Claude Code session (user voice + assistant replies),
    skipping tool noise. `after_uuid` resumes after a previously synced
    message; without it the seed context line is skipped and everything after
    it is taken."""
    return extract_messages_from_records(read_session_records(path), after_uuid)


def sync_watermark(issue_id: str) -> dict | None:
    entry = load_state().get("sync_watermarks", {}).get(issue_id)
    if not entry or not Path(entry.get("session") or "").is_file():
        return None
    return entry


def set_sync_watermark(issue_id: str, session: str, last_uuid: str) -> None:
    with STATE_LOCK:
        state = load_state()
        state.setdefault("sync_watermarks", {})[issue_id] = {"session": session, "last_uuid": last_uuid}
        save_state(state)


def session_contains_uuid(session_path: str, uuid: str) -> bool:
    """Whether a message uuid still exists in the session file. Exports can
    rewrite the file (re-export after a sync-back); a watermark pointing at
    a vanished uuid must not silently drop or dump the whole session."""
    try:
        for line in Path(session_path).read_text(encoding="utf-8", errors="replace").split("\n"):
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("uuid") == uuid:
                return True
    except OSError:
        pass
    return False


def find_import_boundary(session_path: str, records: list[dict] | None = None) -> str | None:
    """uuid of the last message the bridge itself imported (comment entries),
    used as the resume point when no explicit boundary was recorded.
    `records` lets an already-parsed file be reused (one parse per sync)."""
    last: str | None = None
    for rec in (records if records is not None else read_session_records(session_path)):
        if is_comment_record(rec):
            last = rec.get("uuid") or last
    return last


def record_text(rec: dict) -> str:
    """Text blocks of a session record joined; "" when it has none."""
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, list):
        return "\n".join(str(b.get("text") or "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    if isinstance(content, str):
        return content
    return ""


def is_comment_record(rec: dict) -> bool:
    """Whether a session record is an imported Multica comment."""
    return record_text(rec).lstrip().startswith(COMMENT_MARK)


def read_session_records(session_path: str) -> list[dict]:
    """Every parseable record of a session file, file order."""
    out: list[dict] = []
    try:
        text = Path(session_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.split("\n"):  # not splitlines(): U+2028 is legal inside a JSON string
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


# Keys of every record the bridge writes (emit() in build_lines and comment_lines).
BRIDGE_RECORD_KEYS = {"type", "message", "uuid", "timestamp", "parentUuid",
                      "isSidechain", "sessionId", "cwd", "version", "gitBranch"}


def is_bridge_record(rec: dict) -> bool:
    """Whether a session record was written by the bridge: its records carry
    exactly BRIDGE_RECORD_KEYS, so nothing Claude Code wrote ever matches.
    A carried agent-instruction block is excluded: a re-export must keep it
    (session_has_agent_instruction stops re-injecting it, so dropping it here
    would erase the instruction from the context entirely)."""
    if rec.get("type") == "user":
        content = rec.get("message", {}).get("content")
        if (isinstance(content, list) and content
                and isinstance(content[0], dict)
                and isinstance(content[0].get("text"), str)
                and content[0]["text"].startswith("[Multica agent ")):
            return False
    return rec.get("type") in ("user", "assistant") and set(rec) == BRIDGE_RECORD_KEYS


def carried_lines(session_path: str, parent: str | None) -> list[str]:
    """The Claude Code zone of an existing session file as its original lines,
    for a re-export to append after the rebuilt history. Claude Code writes
    compact JSON, so most lines are carried as written. A record's parent must
    exist in the file the client reads, or the parentUuid walk from the newest
    leaf stops there and every earlier record (ticket, runs, comments) becomes
    invisible: the first carried record is re-linked onto `parent`, and any
    carried record whose parent is gone (a rebuilt zone's uuid from an earlier
    export, or a dropped state row's uuid) is re-linked onto the previous
    carried record. CC GUI 0.6.9 also appends per-turn state rows (ai-title,
    last-prompt, mode, atis-latch, queue-operation, api-request*, cost-state,
    file-history-snapshot) — carried state rows only bloat the file, so they
    are dropped here and duplicate ai-title rows collapse to the last one."""
    records: list[dict] = []
    try:
        text = Path(session_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for raw in text.split("\n"):  # not splitlines(): U+2028 is legal inside a JSON string
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict) or is_bridge_record(rec):
            continue
        rtype = rec.get("type")
        if rtype in CARRY_DROP_TYPES:
            continue  # ai-title included: the export appends a fresh one
        records.append(rec)
    cut = {r.get("uuid") for r in records if isinstance(r.get("uuid"), str)}
    out: list[str] = []
    prev = parent
    for rec in records:
        if "parentUuid" in rec:
            pu = rec.get("parentUuid")
            if pu != parent and (not isinstance(pu, str) or pu not in cut):
                rec["parentUuid"] = prev
        raw = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
        out.append(raw + "\n")
        if isinstance(rec.get("uuid"), str):
            prev = rec["uuid"]
    return out


# Session-state rows CC GUI 0.6.9 appends per turn: they only matter to a
# live GUI session (input history, provider mode, request snapshots). A
# carried copy is dead weight — the GUI rewrites them as the session runs.
CARRY_DROP_TYPES = frozenset({
    "ai-title", "last-prompt", "mode", "atis-latch", "queue-operation",
    "api-request", "api-request-shape", "api-request-blob",
    "cost-state", "file-history-snapshot",
})


def carry_zone(records: list[dict]) -> list[dict]:
    """The Claude Code zone of an existing export: every record the bridge
    did not write, in file order. A re-export rebuilds only its own part, so
    a CC continuation (and Claude Code's bookkeeping around it) survives."""
    return [rec for rec in records if not is_bridge_record(rec)]


def _echo_key(text: str) -> str:
    """Comparison key of a comment and of the message it echoes: the
    speaker labels sync-back writes at the start of a line (【名】 or
    **【名】**) are dropped and whitespace collapsed, so a turn posted in
    either sync mode compares equal to the message it came from."""
    text = re.sub(r"(?:^|(?<=\n))\*{0,2}【[^】\n]*】\*{0,2}[ \t]*\n?", "", text)
    return re.sub(r"\s+", " ", text).strip()


def echo_keys(records: list[dict]) -> set[str]:
    """Keys of every comment sync_back would post for the Claude Code records
    of a session: one per message, and one per merge-mode group. A Multica
    comment with such a key is an echo of this session, not new input."""
    spoken = [(rec.get("type"), record_text(rec).strip()) for rec in records]
    spoken = [(kind, text) for kind, text in spoken if kind in ("user", "assistant") and text]
    keys = {_echo_key(text) for _, text in spoken}
    groups: list[tuple[str, str]] = []
    for kind, text in spoken:
        if kind == "user" or not groups:
            groups.append([(kind, text)])
        else:
            groups[-1].append((kind, text))
    for group in groups:
        kept = [text for kind, text in group
                if not any(p.search(text) for p in SCRUB_PATTERNS)
                and not (kind == "assistant" and is_process_only(text))]
        if len(kept) > 1:
            keys.add(_echo_key("\n\n".join(kept)))
    return keys


def session_has_agent_instruction(session_path: str, agent_name: str) -> bool:
    """Whether a session file already carries the platform instruction of an
    agent: a previous export wrote it, so the CC context already holds it and
    a re-export must not inject the same block again."""
    if not agent_name or not session_path:
        return False
    pat = re.compile(r"\[Multica agent " + re.escape(agent_name.strip()) + r"\]")
    try:
        for line in Path(session_path).read_text(encoding="utf-8", errors="replace").split("\n"):
            if pat.search(line):
                return True
    except OSError:
        pass
    return False


def session_agent_label(session_path: str) -> str | None:
    """Which agent's voice a CC GUI session carries: the carried instruction
    records '[Multica agent <name>] 平台初始指令', export history records the
    pinned agent. Used to attribute assistant turns back to the agent instead
    of posting every message as the current user."""
    try:
        for line in Path(session_path).read_text(encoding="utf-8", errors="replace").split("\n"):
            m = re.search(r"\[Multica agent ([^\]]+)\]", line)
            if m:
                return m.group(1).strip() or None
    except OSError:
        pass
    try:
        entries = json.loads(EXPORT_HISTORY_FILE.read_text(encoding="utf-8"))
        for e in reversed(entries if isinstance(entries, list) else []):
            if e.get("session_file") == session_path and e.get("agent") and e.get("agent") != "自动":
                return str(e["agent"])
    except (OSError, ValueError):
        pass
    return None


def _norm_comment_text(c: dict) -> str:
    """Comment text without the agent-name header, whitespace-collapsed —
    the comparison key for dedup against already-posted comments."""
    content = c.get("content") or c.get("body") or ""
    if isinstance(content, dict):
        content = content.get("text") or str(content)
    text = str(content).strip()
    # per-message attribution prefix 【名】 and merge-mode bold label
    # **【名】** must not defeat the comparison: the same turn posted by a
    # different sync mode is still the same comment.
    text = re.sub(r"^\*\*【[^】]*】\*\*\s*", "", text)
    text = re.sub(r"^【[^】]*】\s*", "", text)
    return re.sub(r"\s+", " ", text).strip()


# CC GUI transcript scaffolding that is not conversation content.
SCRUB_PATTERNS = [
    re.compile(r"^No response requested\.?$"),
    re.compile(r"^\[Request interrupted by user\]"),
    re.compile(r"^Base directory for this skill:"),
    # The coding harness's own status report (ACTIVE SURFACE / CONTEXT
    # BREAKDOWN / COMPRESSED BLOCKS …): machine telemetry, not conversation.
    re.compile(r"(?m)^\[acp-status\]"),
    # Context-compression receipts (📦 [ACP] Compressed …) and inline
    # compress directives (<compress,…): harness bookkeeping, not conversation.
    re.compile(r"^📦 \[ACP\] Compressed"),
    re.compile(r"^<compress,"),
    # Context-search receipts (🔍 [ACP] Found …): same harness telemetry.
    re.compile(r"^🔍 \[ACP\]"),
    # AskUserQuestion answer dumps: the transcript renders them as dozens of
    # repeated "问题 ID：<id>" lines plus garbled option echoes — export
    # artifacts, not what the user actually typed.
    re.compile(r"问题 ID：\s*[0-9a-fA-F]{8}"),
    # Inline ACP message tags pasted from a harness view into a user turn:
    # <acp tokens="1.1K" type="text" time="…">m03595</acp>
    re.compile(r"<acp\s+tokens="),
    re.compile(r"</acp>"),
]


def scrub_acp_noise(text: str) -> str:
    """Remove context-harness receipt lines (📦/🔍/📊/📤/❌ [ACP] …) and
    inline <acp …></acp> tags from a turn's text, keeping the real
    conversation around them. A turn may mix receipts with real content,
    which a whole-message filter would lose — hence line-wise stripping."""
    text = re.sub(r'<acp\s+tokens="[^"]*"[^>]*>', "", text)
    text = text.replace("</acp>", "")
    lines = text.split("\n")
    kept = [ln for ln in lines
            if not re.match(r"\s*(?:📦|🔍|📊|📤|❌)\s*\[ACP\]", ln)]
    return "\n".join(kept).strip()

# Assistant turns that only narrate the agent's own workflow ("I'll go read X
# first", "specs landed, entering TDD", "red confirmed, writing green") carry
# no findings for the thread. Only short, heading-free turns are dropped —
# substantive answers (## sections, tables, deliverable lists) always stay.
PROCESS_MARKERS = ("我先", "已落盘", "进入 TDD", "先写红灯", "现在写", "红灯确认",
                   "绿灯", "🟢", "跑测试", "方案已经成形", "现在把", "我来补")


def is_process_only(text: str) -> bool:
    return ("##" not in text and len(text) < 120
            and any(mk in text for mk in PROCESS_MARKERS))


ATTACH_MAX = 5          # attachments per comment
ATTACH_MAX_BYTES = 20 * 1024 * 1024

FILE_REF_PATTERNS = [
    re.compile(r"@((?:[A-Za-z]:[\\/]|[\\/])[^\s#\]\)]+)"),  # @D:/proj/.../file.sql#L256
    re.compile(r"!\[[^\]]*\]\(([^)]+)\)"),                   # ![shot](./a.png)
    re.compile(r"\[[^\]]*\]\(([^)]+)\)"),                    # [label](path), incl. Claude's []()
]


def extract_attachments(text: str) -> list[str]:
    """Local file references in a message worth uploading with the comment.
    Only refs that resolve to a file on this machine are kept."""
    refs: list[str] = []
    for pat in FILE_REF_PATTERNS:
        for m in pat.finditer(text):
            path = m.group(1).strip().strip("\"'")
            path = path.split("#")[0].split("?")[0]
            if path.startswith("./") or path.startswith(".\\"):
                continue  # relative refs lack cwd context here
            p = Path(path)
            if p.is_file() and p.stat().st_size <= ATTACH_MAX_BYTES:
                refs.append(str(p.resolve()))
    seen: list[str] = []
    for r in refs:
        if r not in seen:
            seen.append(r)
    return seen[:ATTACH_MAX]


NUDGE_RE = re.compile(
    r"^(?:继续|接着|go on|continue|ok|好的|嗯|j?继续+|再试|retry)[。.！!！\s]*$",
    re.IGNORECASE,
)


def _is_nudge_only(text: str) -> bool:
    """A bare continuation nudge ("继续") or an interrupt marker with no
    substance — posting it as a thread comment is noise."""
    t = text.strip()
    if t.startswith("[Request interrupted"):
        return True
    return bool(NUDGE_RE.match(t)) and len(t) <= 20 and "@" not in t and ":\\" not in t


def sync_back(issue_id: str, session_path: str) -> dict:
    """Post the CC GUI conversation back to the Multica issue as one comment
    per conversation turn — the user's question followed by the agent's
    replies to it, attributed once with 【名】 at the reply section's first
    line — so the thread reads like a normal Multica conversation. Only
    content created after the imported history is carried: the export
    boundary first, then the last synced watermark, then the last imported
    comment as a heuristic.
    Messages that came FROM Multica never go back. The watermark advances
    per posted message, so a re-sync resumes at the first unsynced turn
    after a partial failure. Local file references are uploaded as comment
    attachments so artifacts produced in the IDE travel back too."""
    entry = sync_watermark(issue_id)
    after = entry.get("last_uuid") if entry and entry.get("session") == session_path else None
    # One parse serves every lookup below: session files reach tens of MB and
    # this used to read the whole file 2-3 times per sync click.
    records = read_session_records(session_path)
    uuids = {r.get("uuid") for r in records}
    if after is not None and after not in uuids:
        after = None  # file was rewritten (re-export); re-derive the boundary
    if after is None:
        after = load_state().get("session_boundaries", {}).get(session_path)
    if after is None:
        after = find_import_boundary(session_path, records=records)
    messages = extract_messages_from_records(records, after)
    messages = [m for m in messages if not m["text"].startswith(COMMENT_MARK)]
    if not messages:
        return {"ok": True, "comment_id": None, "posted": 0,
                "message": "没有新消息可同步（已全部同步过）"}
    cli = detect_cli()
    profile = detect_profile(None)
    workspace = detect_workspace(cli, profile)
    agent_label = session_agent_label(session_path)
    # A continued CC GUI session can re-cover content already on the issue
    # (e.g. an earlier syncback from a different session file); posting it
    # again doubles the thread. Skip messages already present. The dedup
    # baseline is the last guard against double-posting: a CLI hiccup here
    # must abort the sync (the user can retry), never post everything again.
    existing: set[str] = set()
    try:
        for c in fetch_comments(cli, profile, workspace, issue_id):
            existing.add(_norm_comment_text(c))
    except Exception as exc:
        return {"ok": False, "error": f"拉取工单现有评论失败，已中止同步（可重试）: {exc}",
                "posted": 0}
    # Grouping: each user turn + the agent replies that answer it become one
    # comment.
    groups: list[list[dict]] = []
    for m in messages:
        if m["role"] == "user" or not groups:
            groups.append([m])          # new turn: user + its replies
        else:
            groups[-1].append(m)
    posted = 0
    last_id = None
    try:
        for group in groups:
            parts: list[str] = []
            attachments: list[str] = []
            agent_voiced = False  # 【名】 goes on the reply section's first line only
            for m in group:
                text = scrub_acp_noise(m["text"].strip())
                if not text:
                    continue  # pure harness receipts, nothing to post
                if any(p.search(text) for p in SCRUB_PATTERNS):
                    continue  # transcript scaffolding, not conversation
                if text.startswith("[thinking]") or text.startswith("[error]"):
                    continue  # legacy exports rendered reasoning/errors as [type] text
                if m["role"] == "assistant" and is_process_only(text):
                    continue  # workflow narration, no findings for the thread
                # The CLI posts as the current user; assistant turns are the
                # exported agent's voice — attribute the turn's reply section
                # once with 【名】 at its first line, so the comment reads as
                # one agent answer rather than many user-voiced fragments.
                # (After the filters above, so scrub patterns see the raw
                # text.)
                if m["role"] == "assistant" and agent_label and not agent_voiced:
                    agent_voiced = True
                    text = f"【{agent_label}】\n{text}"
                norm = _norm_comment_text({"content": text})
                if norm in existing:
                    continue  # already on the issue; posting would duplicate it
                existing.add(norm)
                parts.append(text)
                attachments.extend(extract_attachments(m["text"]))
            if not parts:
                # nothing left to post from this group; still mark the
                # consumed messages so a re-sync doesn't retry them
                for m in group:
                    set_sync_watermark(issue_id, session_path, m["uuid"])
                continue
            # Conversation shape: a user question + the agent's answer. A turn
            # with no agent reply is usually a nudge ("继续"), a dropped
            # connection, or an interrupt — as a thread comment it is noise
            # (unless the question itself carries substance, e.g. a file path
            # with a task). Keep those with real content.
            if len(parts) == 1 and _is_nudge_only(parts[0]):
                for m in group:
                    set_sync_watermark(issue_id, session_path, m["uuid"])
                continue
            body = "\n\n".join(parts)
            tmp = Path(HERE) / f".sync-{uuid.uuid4().hex[:8]}.md"
            tmp.write_text(body + "\n", encoding="utf-8")
            cmd = ["issue", "comment", "add", issue_id,
                   "--content-file", str(tmp),
                   "--allow-external-file", "--profile", profile,
                   "--workspace-id", workspace, "--output", "json"]
            # One long reply can reference many files; the CLI rejects a
            # comment with more than ATTACH_MAX and the whole group would
            # fail, so cap here (dedup keeps order, first wins).
            for att in list(dict.fromkeys(attachments))[:ATTACH_MAX]:
                cmd += ["--attachment", att]
            try:
                out = run_cli(cli, cmd)
                data = json.loads(out)
            finally:
                tmp.unlink(missing_ok=True)
            posted += 1
            last_id = data.get("id") if isinstance(data, dict) else None
            for m in group:
                set_sync_watermark(issue_id, session_path, m["uuid"])
    except RuntimeError as exc:
        return {"ok": False, "error": str(exc), "posted": posted}
    try:
        ident, title = "", ""
        try:
            issue = fetch_issue(cli, profile, workspace, issue_id)
            ident = str(issue.get("identifier") or "")
            title = str(issue.get("title") or "")
        except Exception:
            pass
        append_history({
            "kind": "syncback",
            "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "issue_id": issue_id,
            "identifier": ident,
            "title": title,
            "session_file": session_path,
            "posted": posted,
        })
    except Exception:
        pass  # history is best-effort; never fail a sync over it
    return {"ok": True, "comment_id": last_id, "posted": posted}


def fetch_issue(cli: str, profile: str, workspace: str, hint: str | None) -> dict | None:
    if not hint:
        return None
    out = run_cli(cli, ["issue", "get", "--profile", profile, "--workspace-id", workspace, hint])
    return json.loads(out)


def fetch_issues(cli: str, profile: str, workspace: str, assignee_id: str | None = None) -> list[dict]:
    issues: list[dict] = []
    offset = 0
    while True:
        args = [
            "issue", "list", "--profile", profile, "--workspace-id", workspace,
            "--limit", "100", "--offset", str(offset),
        ]
        if assignee_id:
            # Narrow to "my tasks": issues assigned to the current account.
            args += ["--assignee-id", assignee_id]
        out = run_cli(cli, args)
        data = json.loads(out)
        if isinstance(data, dict):
            page = data.get("issues") or []
            has_more = bool(data.get("has_more"))
        else:
            page, has_more = (data or []), False
        if not isinstance(page, list):
            raise RuntimeError("unexpected issue list payload")
        issues.extend(page)
        if not has_more or not page:
            break
        offset += len(page)
    return issues


def current_user_id(profile: str) -> str | None:
    """Current account's user id from the profile's .desktop-user-id file."""
    uid_file = Path.home() / ".multica" / "profiles" / profile / ".desktop-user-id"
    try:
        uid = uid_file.read_text(encoding="utf-8").strip()
        if uid:
            return uid
    except Exception:
        pass
    return None


# Handlers run on threads (ThreadingHTTPServer); read-modify-write of the
# state file must be serialized, or one side's keys (e.g. run titles saved by
# GET /api/runs) are lost to another's save (export boundaries).
STATE_LOCK = threading.Lock()


def load_state() -> dict:
    if STATE_FILE.is_file():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_state(state: dict) -> None:
    # write-temp + replace so a crash mid-write never corrupts companion.json
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def _history_file(kind: str) -> Path:
    return EXPORT_HISTORY_FILE if kind == "export" else SYNCBACK_HISTORY_FILE


def load_history() -> list[dict]:
    """Both stores merged, newest handled client-side; entries carry their kind."""
    out: list[dict] = []
    for kind in ("export", "syncback"):
        f = _history_file(kind)
        if f.is_file():
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    out.extend(e for e in data if isinstance(e, dict))
            except Exception:
                pass
    return out


def append_history(entry: dict) -> None:
    entry.setdefault("id", uuid.uuid4().hex[:12])
    kind = entry.get("kind") or "export"
    f = _history_file(kind)
    with STATE_LOCK:
        try:
            items = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(items, list):
                items = []
        except Exception:
            items = []
        items.append(entry)
        # Keep each store bounded; newest-first display happens client-side.
        # write-temp + replace so a crash mid-write never truncates the store.
        tmp = f.with_suffix(f.suffix + ".tmp")
        tmp.write_text(json.dumps(items[-500:], ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, f)


def _delete_history(ids: list) -> int:
    """Remove entries whose id matches, in both stores. Legacy entries (written
    before ids existed) are matched by their natural key instead: kind +
    exported_at + session_file. Returns the number removed."""
    wanted = {str(i) for i in ids if i}
    if not wanted:
        return 0
    removed = 0
    with STATE_LOCK:
        for kind in ("export", "syncback"):
            f = _history_file(kind)
            if not f.is_file():
                continue
            try:
                items = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(items, list):
                continue
            kept = []
            for e in items:
                if not isinstance(e, dict):
                    continue
                eid = str(e.get("id") or "")
                legacy = "|".join(str(e.get(k) or "") for k in ("kind", "exported_at", "session_file"))
                if eid in wanted or legacy in wanted:
                    removed += 1
                else:
                    kept.append(e)
            if len(kept) != len(items):
                tmp = f.with_suffix(f.suffix + ".tmp")
                tmp.write_text(json.dumps(kept, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, f)
    return removed


def fetch_run_messages(cli: str, profile: str, workspace: str, run_id: str, issue_id: str | None) -> list[dict]:
    cmd_args = ["issue", "run-messages", "--profile", profile, "--workspace-id", workspace]
    if issue_id:
        cmd_args += ["--issue", issue_id]
    cmd_args.append(run_id)
    messages = json.loads(run_cli(cli, cmd_args))
    if not isinstance(messages, list):
        raise RuntimeError("unexpected run-messages payload")
    return messages


def fetch_runs(cli: str, profile: str, workspace: str, issue_id: str) -> list[dict]:
    out = run_cli(cli, ["issue", "runs", "--profile", profile, "--workspace-id", workspace, issue_id])
    data = json.loads(out)
    if isinstance(data, dict):
        data = data.get("runs") or data.get("items") or []
    if not isinstance(data, list):
        raise RuntimeError("unexpected issue runs payload")
    return data


def fetch_agents(cli: str, profile: str, workspace: str) -> dict[str, dict]:
    """Workspace agents keyed by id, for their platform instructions."""
    out = run_cli(cli, ["agent", "list", "--profile", profile, "--workspace-id", workspace])
    data = json.loads(out)
    agents = data if isinstance(data, list) else (data.get("agents") or [])
    if not isinstance(agents, list):
        raise RuntimeError("unexpected agent list payload")
    return {str(a.get("id")): a for a in agents if isinstance(a, dict) and a.get("id")}


def run_title(run: dict, cache: dict) -> str:
    """Label for a run in the list: prefer the trigger summary (agent + action,
    as Multica's history view shows), fall back to message text."""
    run_id = run.get("id") or ""
    title = ""
    ts = str(run.get("trigger_summary") or "").strip()
    if ts:
        # "[@A8_标准产品同步](mention://agent/...)" -> "@A8_标准产品同步"
        ts = re.sub(r"\[@([^\]]+)\]\([^)]*\)", r"@\1", ts)
        title = ts.splitlines()[0].strip()[:60]
    if not title and run_id in cache:
        title = cache[run_id]
    if not title:
        try:
            msgs = fetch_run_messages(
                detect_cli(), detect_profile(None), detect_workspace(detect_cli(), detect_profile(None)),
                run_id, run.get("issue_id"),
            )
            texts = [str(m.get("content") or "").strip() for m in msgs if m.get("type") == "text" and (m.get("content") or "").strip()]
            if texts:
                title = texts[-1].splitlines()[0].strip()[:60]
            elif msgs and msgs[0].get("type") == "tool_use":
                title = f"调用工具 {msgs[0].get('tool') or 'tool'}"
            if not title:
                title = "（无文本内容）"
        except Exception:
            title = ""
    cache[run_id] = title
    return title


WEEK_COLUMNS = 8
RUN_STATS_TTL = 6 * 3600  # 秒；运行统计缓存有效期


def _week_monday(value: str) -> str | None:
    """ISO 周（周一）的起始日期；解析失败返回 None。"""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    monday = (dt.date() - timedelta(days=dt.date().weekday())).isoformat()
    return monday


def compute_run_stats() -> dict:
    """按智能体 × ISO 周统计 Multica 运行次数（部门周统计用）。

    遍历工作区全部 issue 的 runs，按 created_at 所在周分桶；结果缓存到
    run-stats.json，TTL 由 RUN_STATS_TTL 控制，?refresh=1 强制重算。
    只统计当前账号（profile 的 .desktop-user-id）名下的智能体，不管别人的。
    """
    cli = detect_cli()
    profile = detect_profile(None)
    workspace = detect_workspace(cli, profile)
    agents = fetch_agents(cli, profile, workspace)
    uid = current_user_id(profile)
    if uid:
        # 只统计当前账号名下的智能体，不管别人的
        own_ids = {aid for aid, a in agents.items()
                   if str(a.get("owner_id") or "") == str(uid)}
    else:
        own_ids = set(agents)  # 无法确定归属时退回全部
    counts: dict[str, dict[str, int]] = {}  # agent_id -> week -> n
    total = 0
    for issue in fetch_issues(cli, profile, workspace):
        try:
            runs = fetch_runs(cli, profile, workspace, issue["id"])
        except Exception:
            continue
        for run in runs:
            agent_id = str(run.get("agent_id") or "")
            if agent_id not in own_ids:
                continue
            week = _week_monday(str(run.get("created_at") or "")) or _week_monday(str(run.get("started_at") or ""))
            if not week:
                continue
            bucket = counts.setdefault(agent_id, {})
            bucket[week] = bucket.get(week, 0) + 1
            total += 1

    today = date.today()
    monday = today - timedelta(days=today.weekday())
    weeks = [(monday - timedelta(weeks=i)).isoformat() for i in range(WEEK_COLUMNS - 1, -1, -1)]
    agent_rows = []
    for agent_id, bucket in counts.items():
        row = {"id": agent_id, "name": agents.get(agent_id, {}).get("name") or agent_id[:8],
               "counts": {w: bucket.get(w, 0) for w in weeks}, "total": sum(bucket.values())}
        agent_rows.append(row)
    agent_rows.sort(key=lambda r: -r["total"])
    return {"weeks": weeks, "agents": agent_rows, "total": total,
            "computed_at": datetime.now(timezone.utc).isoformat()}


RUN_STATS_LOCK = threading.Lock()
RUN_STATS_COMPUTING = threading.Event()


def load_run_stats(force: bool = False) -> dict:
    """读统计缓存；过期或缺失时重算。重算遍历全部 issue × runs（每 issue 一次
    CLI，最坏分钟级），所以并发 refresh 单飞化：第一个请求重算，其余拿到旧
    缓存并带 computing 标志；写盘走 tmp+replace，崩溃不留半截文件。"""
    path = Path.home() / ".claude" / "multica-bridge" / "run-stats.json"

    def cached() -> dict | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("computed_at"):
                age = (datetime.now(timezone.utc)
                       - datetime.fromisoformat(data["computed_at"].replace("Z", "+00:00"))).total_seconds()
                if 0 <= age < RUN_STATS_TTL:
                    return data
        except (OSError, ValueError):
            pass
        return None

    fresh = cached()
    if fresh is not None and not force:
        return fresh
    # Single flight: one thread recomputes; the others get the stale cache
    # (or an explicit computing marker when there is none yet) right away.
    if RUN_STATS_COMPUTING.is_set():
        if fresh is not None:
            return dict(fresh, computing=True)
        return {"weeks": [], "agents": [], "total": 0, "computed_at": "",
                "computing": True}
    with RUN_STATS_LOCK:
        if RUN_STATS_COMPUTING.is_set():
            if fresh is not None:
                return dict(fresh, computing=True)
            return {"weeks": [], "agents": [], "total": 0, "computed_at": "",
                    "computing": True}
        RUN_STATS_COMPUTING.set()
        try:
            data = compute_run_stats()
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, path)
            except OSError:
                pass
            return data
        finally:
            RUN_STATS_COMPUTING.clear()


# ---- HTTP server (TLS is opt-in for plugin mode) ----

class Handler(BaseHTTPRequestHandler):
    server_version = "ClaudeBridgeCompanion/1.0"

    def log_message(self, fmt, *args):  # quieter logs
        sys.stderr.write("[companion] %s\n" % (fmt % args))

    def _allowed_host(self) -> bool:
        """DNS rebinding: a foreign page's own name must not resolve to us."""
        return is_loopback_host(self.headers.get("Host"))

    def _refuse(self) -> bool:
        """Answer 403 and return True unless the caller is the dashboard, a
        non-browser client, or the plugin panel calling one of its routes."""
        if not self._allowed_host():
            self._json(403, {"error": "host refused"}, grant=False)
            return True
        origin = self.headers.get("Origin")
        if not origin:
            return False  # same-origin GET or a non-browser client
        # A preflight describes the request to come; its own method is OPTIONS.
        method = self.headers.get("Access-Control-Request-Method") or self.command
        # A browser lowercases Origin but sends Host as typed, so compare case-insensitively.
        same_origin = origin.lower() == "%s://%s" % (getattr(self.server, "scheme", "http"), (self.headers.get("Host") or "").lower())
        plugin_route = urlparse(self.path).path in PLUGIN_SURFACE_PATHS.get(method, ())
        if not (same_origin or (origin == "null" and plugin_route)):
            self._json(403, {"error": "origin refused"}, grant=False)
            return True
        return False

    def _cors(self):
        # Never "*": the grant names one origin, and only a request that passed _refuse gets here.
        origin = self.headers.get("Origin")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _json(self, status: int, payload, grant: bool = True):
        """grant=False answers a refused caller: no CORS headers, so the browser
        hides the response from a page that was never allowed to ask."""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        if grant:
            self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        if self._refuse():
            return
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        try:
            if self._refuse():
                return
            if parsed.path == "/health":
                self._json(200, {"ok": True})
                return
            if parsed.path == "/":
                html = (HERE / "dashboard.html").read_text(encoding="utf-8")
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/help":
                html = (HERE / "help.html").read_text(encoding="utf-8")
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/api/config":
                self._json(200, {"cwd": load_state().get("cwd", "")})
                return
            if parsed.path == "/api/issues":
                issue_id = (params.get("issue_id") or [""])[0]
                if issue_id:
                    issue = fetch_issue(detect_cli(), detect_profile(None), detect_workspace(detect_cli(), detect_profile(None)), issue_id)
                    self._json(200, {"issue": issue})
                    return
                cli = detect_cli()
                profile = detect_profile(None)
                workspace = detect_workspace(cli, profile)
                assignee_id = current_user_id(profile)
                issues = fetch_issues(cli, profile, workspace, assignee_id)
                self._json(200, {"issues": issues})
                return
            if parsed.path == "/api/agents":
                cli = detect_cli()
                profile = detect_profile(None)
                workspace = detect_workspace(cli, profile)
                agents = fetch_agents(cli, profile, workspace)
                mine = current_user_id(profile)
                agents = {
                    aid: a for aid, a in agents.items()
                    if mine is None or str(a.get("owner_id") or "") == mine
                }
                self._json(200, {"agents": [{"id": str(a.get("id") or ""), "name": str(a.get("name") or "")} for a in agents.values()]})
                return
            if parsed.path == "/api/run-stats":
                force = (params.get("refresh") or [""])[0] in ("1", "true", "yes")
                self._json(200, load_run_stats(force=force))
                return
            if parsed.path == "/api/runs":
                issue_id = (params.get("issue_id") or [""])[0]
                if not issue_id:
                    self._json(400, {"error": "issue_id required"})
                    return
                cli = detect_cli()
                profile = detect_profile(None)
                workspace = detect_workspace(cli, profile)
                runs = fetch_runs(cli, profile, workspace, issue_id)
                titles = load_state().get("titles") or {}
                for run in runs:
                    run["title"] = run_title(run, titles)
                with STATE_LOCK:
                    state = load_state()
                    state["titles"] = titles
                    save_state(state)
                self._json(200, {"runs": runs})
                return
            if parsed.path == "/api/messages":
                run_id = (params.get("run_id") or [""])[0]
                issue_id = (params.get("issue_id") or [None])[0]
                if not run_id:
                    self._json(400, {"error": "run_id required"})
                    return
                cli = detect_cli()
                profile = detect_profile(None)
                workspace = detect_workspace(cli, profile)
                messages = fetch_run_messages(cli, profile, workspace, run_id, issue_id)
                self._json(200, {"messages": messages})
                return
            if parsed.path == "/api/run-comments":
                # The run-messages stream is mostly thinking/tool noise and
                # ends without the issue comments. The panel needs the real
                # conversation (people and agent replies) to eyeball what the
                # latest comments are before exporting.
                issue_id = (params.get("issue_id") or [""])[0]
                if not issue_id:
                    self._json(400, {"error": "issue_id required"})
                    return
                cli = detect_cli()
                profile = detect_profile(None)
                workspace = detect_workspace(cli, profile)
                try:
                    # Resolve a short identifier (GLA-1080) to its UUID when the
                    # panel only knows the identifier; UUID issues pass through.
                    if not re.match(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$", issue_id):
                        issue = fetch_issue(cli, profile, workspace, issue_id)
                        issue_id = str(issue.get("id") or issue_id)
                    comments = fetch_comments(cli, profile, workspace, issue_id)
                except Exception as exc:
                    self._json(502, {"error": f"comments fetch failed: {exc}"})
                    return
                try:
                    member_names = fetch_member_names(cli, profile, workspace)
                except Exception:
                    member_names = {}
                try:
                    agents = fetch_agents(cli, profile, workspace)
                except Exception:
                    agents = {}
                out = []
                for c in comments:
                    atype = c.get("author_type") or "unknown"
                    aid = str(c.get("author_id") or "")
                    if atype == "agent":
                        who = str((agents.get(aid) or {}).get("name") or "agent")
                    elif atype == "member":
                        who = member_names.get(aid) or "member"
                    else:
                        who = atype
                    out.append({
                        "id": c.get("id"),
                        "author": who,
                        "author_type": atype,
                        "created_at": c.get("created_at") or "",
                        "content": c.get("content") or "",
                    })
                out.sort(key=lambda x: x.get("created_at") or "")
                self._json(200, {"comments": out})
                return
            if parsed.path == "/api/sessions":
                self._json(200, {"sessions": scan_sessions()})
                return
            if parsed.path == "/api/history":
                self._json(200, {"history": load_history()})
                return
            self._json(404, {"error": "not found"})
        except Exception as e:
            self._json(502, {"error": str(e)})

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            if self._refuse():
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            if parsed.path == "/api/export":
                self._handle_export(body)
                return
            if parsed.path == "/api/syncback":
                self._handle_syncback(body)
                return
            if parsed.path == "/api/history/clear":
                for kind in ("export", "syncback"):
                    _history_file(kind).write_text("[]", encoding="utf-8")
                self._json(200, {"ok": True})
                return
            if parsed.path == "/api/history/delete":
                ids = body.get("ids")
                if not isinstance(ids, list):
                    self._json(400, {"error": "ids must be a list"})
                    return
                removed = _delete_history(ids)
                self._json(200, {"ok": True, "removed": removed})
                return
            self._json(404, {"error": "not found"})
        except Exception as e:
            self._json(502, {"error": str(e)})

    def _handle_export(self, body: dict):
        run_id = body.get("run_id")
        issue_id = body.get("issue_id")
        cwd = (body.get("cwd") or "").strip() or load_state().get("cwd", "")
        if not cwd or not Path(cwd).is_dir():
            self._json(400, {"error": f"cwd must be an existing directory: {cwd}"})
            return
        if not issue_id:
            self._json(400, {"error": "issue_id required"})
            return
        cli = detect_cli()
        profile = detect_profile(None)
        workspace = detect_workspace(cli, profile)
        issue = fetch_issue(cli, profile, workspace, issue_id)
        cwd = os.path.abspath(cwd)

        # Instructions are a bonus: a failing agent list must not break the
        # transcript export itself.
        try:
            agents = fetch_agents(cli, profile, workspace)
        except Exception:
            agents = {}

        # Map the ids a comment can reference (its source task, the run it
        # triggered, the run's trigger comment, the run itself) to agent
        # display names, so agent comments carry the agent's name instead
        # of a bare "agent".
        all_runs = sorted(
            fetch_runs(cli, profile, workspace, issue_id),
            key=lambda r: r.get("created_at") or "",
        )
        task_agent_names: dict[str, str] = {}
        for run in all_runs:
            agent = agents.get(str(run.get("agent_id") or ""))
            name = str((agent or {}).get("name") or "agent")
            att = run.get("attribution") or {}
            for ref in (att.get("delegated_from_task_id"),
                        run.get("trigger_comment_id"), run.get("id")):
                if ref:
                    task_agent_names[str(ref)] = name

        if run_id:
            messages = fetch_run_messages(cli, profile, workspace, run_id, issue_id)
            task_id = messages[0].get("task_id", run_id) if messages else run_id
            session = session_id_for(task_id)
            run_count = 1
            # work_dir comes from the run record; fall back to no rewrite
            # if the run cannot be found in the issue's run list.
            runs = [r for r in all_runs if str(r.get("id")) == str(run_id)]
            if not runs:
                runs = [{"id": run_id, "agent_id": None, "work_dir": ""}]
            path_map = [(runs[0].get("work_dir") or "", cwd)]
        else:
            # Merged mode: one session carrying the selected runs of this
            # issue, chronological across runs (earliest selected run first).
            # An issue can legitimately have zero runs (assigned to a member
            # and never executed by an agent, e.g. GLA-1275's flow record) —
            # exporting then still carries the ticket + its comments, which
            # is exactly what a member-assigned ticket needs to start work.
            run_ids_arg = body.get("run_ids")
            runs = all_runs
            if run_ids_arg is not None:
                wanted = {str(x) for x in run_ids_arg}
                runs = [r for r in runs if str(r.get("id")) in wanted]
            messages = []
            for run in runs:
                messages.extend(fetch_run_messages(cli, profile, workspace, run["id"], issue_id))
            task_id = issue_id
            session = session_id_for(task_id)
            run_count = len(runs)
            path_map = [(r.get("work_dir") or "", cwd) for r in runs]

        # Layered compression: newest ~55% verbatim, older zone summarized by
        # one model call (semantic compression); falls back to head+tail
        # truncation when the summarizer is unreachable. See compress_messages.
        # A comments-only export (zero runs) has nothing to compress.
        cache_key = f"{issue_id}:{','.join(str(r.get('id')) for r in runs)}"
        if messages:
            messages, compressed, dropped, summarized = compress_messages(
                messages, EXPORT_BUDGET_CHARS, issue, cache_key
            )
        else:
            compressed = dropped = summarized = 0

        # Agent platform instructions (their Multica agent definitions) are not
        # part of the run transcript. Each is carried once, at the point where
        # its agent first appears: Multica injects them when the agent is
        # brought onto the issue, not when the ticket arrives. agents were
        # fetched above (a failure there degrades to {}).
        # Explicit agent override: only that agent's instructions travel,
        # regardless of which agent executed the runs. Only this user's own
        # agents are selectable, so the dropdown cannot pin someone else's.
        # Leader agents' analysis runs may sit among the exported runs; their
        # instructions are the leader's role/rules, not this user's — left out
        # when an override is pinned. Their analysis output is already in the
        # transcript.
        override_name = str(body.get("agent_name") or "").strip()
        pinned: dict | None = None
        if override_name:
            mine = current_user_id(profile)
            pinned = next(
                (a for a in agents.values()
                 if str(a.get("owner_id") or "") == (mine or "")
                 and str(a.get("name") or "").strip().lower() == override_name.lower()),
                None,
            )
            if not pinned:
                self._json(400, {"error": f"未找到智能体：{override_name}"})
                return
        # The instruction travels only when the CC session does not already
        # hold it: a previous export to the same session file wrote the block,
        # and the continuation context still contains it. When it does travel
        # it goes to the END of the rebuilt zone (after the comments), not at
        # an early anchor — CC GUI pages by user records, and an early
        # instruction pushed the recent conversation out of view.
        out_path = (
            Path.home() / ".claude" / "projects" / project_dir_name(cwd) / f"{session}.jsonl"
        )
        agent_blocks = anchored_agent_blocks(messages, runs, agents, pinned)
        agent_blocks = [
            b for b in agent_blocks
            if not session_has_agent_instruction(
                str(out_path),
                (re.match(r"\[Multica agent ([^\]]+)\]", b["text"]).group(1)
                 if re.match(r"\[Multica agent ([^\]]+)\]", b["text"]) else ""),
            )
        ]
        path_map.extend(collect_agent_paths(messages, cwd))
        path_map = [(old, new) for old, new in path_map if old]
        # Tool inputs sometimes quote paths JSON-escaped (doubled or quadrupled
        # backslashes); match every spelling so chips resolve locally.
        # Iterate a snapshot: appending while looping would never end.
        for o, n in list(path_map):
            for times in (2, 4):
                path_map.append((o.replace("\\", "\\" * times), n.replace("\\", "\\" * times)))
        lines = build_lines(messages, issue, task_id, cwd, session, path_map, None)
        # Tail instructions: every block this export carries goes AFTER the
        # comments, as the last records of the rebuilt zone — never ahead of
        # the transcript, so the ticket stays the session's opening page and
        # recent traffic is not pushed out of view.
        tail_blocks = agent_blocks
        # Chips may reference agent-machine files that never made it to this
        # disk — download the issue's attachments to fill those gaps. One
        # un-materializable file must not fail the whole export: the session
        # is still usable, the chip just won't resolve.
        try:
            made = materialize_attachments(cli, profile, workspace, issue_id,
                                           collect_missing_files(messages, path_map))
        except Exception as exc:
            print(f"attachment materialization failed, continuing: {exc}")
            made = []
        # Agent conclusions are usually posted as issue comments rather than
        # kept in the run transcript — append them so the session carries
        # the record the user reads in Multica.
        parent_holder: list[str | None] = [lines[-1]["uuid"] if lines else None]
        # A re-export rebuilds this file's own part only. The Claude Code zone
        # of the existing file — what the IDE continuation wrote — is carried
        # over as its original lines, and the comments that zone was already
        # synced back to Multica as are not imported a second time.
        existing = read_session_records(str(out_path)) if out_path.is_file() else []
        carried = carry_zone(existing)
        # Resolve comment authors to display names (agent name / member name)
        # so the CC session shows who actually wrote each comment.
        try:
            member_names = fetch_member_names(cli, profile, workspace)
        except Exception:
            member_names = {}
        comments = comment_lines(cli, profile, workspace, issue_id, session, cwd, parent_holder,
                                 agent_names=agents, member_names=member_names,
                                 task_agent_names=task_agent_names, skip=echo_keys(carried))
        lines.extend(comments)
        for block in tail_blocks:
            lines.append(
                plain_record(
                    stamp(
                        {
                            "type": "user",
                            "message": {
                                "role": "user",
                                "content": [{"type": "text", "text": block["text"]}],
                            },
                        },
                        "",
                    ),
                    lines[-1]["uuid"] if lines else None,
                    session,
                    cwd,
                )
            )
        # Chain the carried zone onto the rebuilt history through its first
        # linked record: the record it linked to belongs to the previous
        # export, whose uuids are gone. Re-read the file NOW, not at the top
        # of the handler: the CLI calls above took minutes, and anything CC
        # GUI appended meanwhile lives only in the current file.
        cc_lines = carried_lines(str(out_path), lines[-1]["uuid"] if lines else None)
        carried = [json.loads(x) for x in cc_lines if x.strip()]
        # A re-export carries the CC continuation, which happened after the
        # previous export, next to the rebuilt thread. Interleave it with the
        # comments by timestamp: the session then reads in time order, and the
        # newest comments stay at the end where the CC GUI opens its latest
        # page. Keeping the whole carried zone after every comment pushed the
        # newest comments into an earlier page, out of view.
        head: list[dict] = []
        comment_recs: list[dict] = []
        tail: list[dict] = []
        for rec in lines:
            if is_comment_record(rec):
                comment_recs.append(rec)
            elif comment_recs:
                tail.append(rec)
            else:
                head.append(rec)

        def _ts_keys(recs: list[dict]) -> list[float]:
            keys: list[float] = []
            last = 0.0
            for r in recs:
                try:
                    last = datetime.fromisoformat(
                        str(r.get("timestamp") or "").replace("Z", "+00:00")
                    ).timestamp()
                except ValueError:
                    pass
                keys.append(last)
            return keys

        merged_items = [(k, 0, i, r) for i, (k, r) in enumerate(zip(_ts_keys(comment_recs), comment_recs))]
        merged_items += [(k, 1, i, r) for i, (k, r) in enumerate(zip(_ts_keys(carried), carried))]
        merged_items.sort(key=lambda x: (x[0], x[1], x[2]))
        ordered = head + [r for _, _, _, r in merged_items] + tail
        built_ids = {id(r) for r in lines}
        prev_uuid: str | None = None
        boundary_uuid: str | None = None
        for rec in ordered:
            rec["parentUuid"] = prev_uuid
            if isinstance(rec.get("uuid"), str):
                prev_uuid = rec["uuid"]
                if id(rec) in built_ids:
                    boundary_uuid = rec["uuid"]
        cc_lines = []
        # CC GUI's history list titles a session customTitle > ai-title row >
        # first prompt; without one the seed line shows as the title. An
        # ai-title line appended here names the session after the issue
        # directly (session-title-service.js reads {"type":"ai-title"}).
        ident0 = str(issue.get("identifier") or "")
        title0 = str(issue.get("title") or "")
        if ident0 or title0:
            cc_lines.append(json.dumps({
                "type": "ai-title",
                "aiTitle": f"{ident0} {title0}".strip() or ident0,
                "sessionId": session,
            }, ensure_ascii=False) + "\n")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        # Write through a temp file + os.replace: a reader (CC GUI history
        # scan, sync-back) must never see a half-written session file, and a
        # crash must not truncate the old one either.
        tmp_out = out_path.with_name(out_path.name + ".export-tmp")
        with open(tmp_out, "w", encoding="utf-8", newline="\n") as f:
            for rec in ordered:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.writelines(cc_lines)
        os.replace(tmp_out, out_path)
        # `lines` stops at the last rebuilt record on purpose: it is the
        # boundary sync-back resumes from, so the carried zone is what gets
        # posted, never the rebuilt comments a second time.
        # Remember where the imported history ends so a later sync-back only
        # carries the genuinely new local conversation, never the imported
        # half. load→mutate→save stays inside the lock: /api/runs writes
        # titles concurrently, and an unlocked read-modify-write would lose
        # whichever side saved second.
        with STATE_LOCK:
            state = load_state()
            state["cwd"] = cwd
            if boundary_uuid:
                state.setdefault("session_boundaries", {})[str(out_path)] = boundary_uuid
            save_state(state)
        append_history({
            "kind": "export",
            "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "issue_id": str(issue.get("id") or issue_id),
            "identifier": str(issue.get("identifier") or ""),
            "title": str(issue.get("title") or ""),
            "agent": override_name or "自动",
            "cwd": cwd,
            "session_file": str(out_path),
            "run_count": run_count,
            "lines": len(lines),
            "compressed": compressed,
            "dropped": dropped,
            "summarized": summarized,
        })
        self._json(200, {
            "ok": True,
            "run_id": run_id,
            "run_count": run_count,
            "comment_count": len(comments),
            "materialized": made,
            "session_id": session,
            "lines": len(lines),
            "compressed": compressed,
            "dropped": dropped,
            "summarized": summarized,
            "session_file": str(out_path),
            "cwd": cwd,
        })

    def _handle_syncback(self, body: dict):
        session_file = (body.get("session_file") or "").strip()
        issue_id = (body.get("issue_id") or "").strip()
        if not session_file or not Path(session_file).is_file():
            self._json(400, {"error": "session_file must be an existing Claude Code session file"})
            return
        if not issue_id:
            self._json(400, {"error": "issue_id required"})
            return
        result = sync_back(issue_id, session_file)
        self._json(200, result)


def init_cert() -> int:
    import ssl

    CERT_DIR.mkdir(parents=True, exist_ok=True)
    cert = CERT_DIR / "companion.pem"
    key = CERT_DIR / "companion.key"
    if cert.is_file() and key.is_file():
        print(f"certificate already exists: {cert}")
    else:
        openssl = os.environ.get("OPENSSL") or "openssl"
        # Some minimal openssl installs ship without openssl.cnf; give it one.
        cnf = CERT_DIR / "openssl.minimal.cnf"
        cnf.write_text("[req]\ndistinguished_name=req_dn\n[req_dn]\n", encoding="utf-8")
        subprocess.run(
            [
                openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(key), "-out", str(cert), "-days", "3650",
                "-subj", "/CN=127.0.0.1",
                "-config", str(cnf),
                "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost",
            ],
            check=True,
        )
        print(f"generated: {cert}")
    try:
        # -user installs into the current user's Root store: no admin needed, and
        # user-process TLS validation honors it.
        subprocess.run(["certutil", "-addstore", "-user", "Root", str(cert)], check=True, capture_output=True)
        print("installed into the current user's trusted Root store")
    except Exception as e:
        print(f"warning: certutil install failed ({e}); run once as admin or trust manually")
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
        print("certificate loads OK")
    except Exception as e:
        print(f"warning: certificate load failed: {e}")
        return 1
    return 0


def serve(host: str, port: int, use_tls: bool) -> int:
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.scheme = "https" if use_tls else "http"  # _refuse compares Origin against it
    if use_tls:
        import ssl

        cert = CERT_DIR / "companion.pem"
        key = CERT_DIR / "companion.key"
        if not (cert.is_file() and key.is_file()):
            print("certificate missing; run `python companion.py init` first")
            return 1
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        print(f"companion serving https://{host}:{port} (Ctrl+C to stop)")
    else:
        print(f"companion serving http://{host}:{port} (本地面板 + API, Ctrl+C to stop)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("stopped")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["init", "serve"],
                    help="serve = run the local panel + API (plain HTTP); "
                         "init = generate/install the cert that only plugin mode (--https) needs")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--https", action="store_true",
                    help="wrap the listener in TLS. Plugin mode only: the plugin CSP requires "
                         "https. Do not use for the local panel (self-signed certs can be "
                         "reset by the browser with ERR_CONNECTION_RESET)")
    args = ap.parse_args()
    if args.command == "init":
        return init_cert()
    return serve(args.host, args.port, args.https)


if __name__ == "__main__":
    sys.exit(main())
