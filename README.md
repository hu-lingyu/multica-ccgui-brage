# MCB · Multica Claude Session Bridge (multica-claude-brage)

**English** | [中文](README.zh.md)

Export agent runs from Multica as Claude Code sessions: **no re-running, no context re-injection** — continue the conversation in IDEA's Claude Code plugin with the full history.

**Don't want the server plugin?** companion itself is a pure local panel (no server changes at all):

```
python companion.py serve
# open http://127.0.0.1:8787 in a browser
#   pick issue → pick run → browse messages → export (project path is remembered)
```

Same conversion pipeline as plugin mode (CLI reads data → writes JSONL → `~/.claude/projects/<project path>/` → continue in IDEA), just with a local web page as the entry point instead of the Multica UI.

```
Multica issue page (browser/desktop)
  └─ Claude session panel (this plugin's surface)
       ├─ lists all runs of the issue
       ├─ browse the message stream (tool calls, results, replies)
       └─ "Export as Claude Code session" → companion service writes it to disk
            └─ ~/.claude/projects/<project path>/<session>.jsonl
                 └─ open the project in IDEA → Claude Code plugin session list → continue
```

**Boundary**: a resumed CC session never calls the Multica API to change issue state. Status transitions, property updates, and assignments belong to the Multica side — the CC side only produces analysis and syncs it back as comments. Every exported session carries this notice up front, so the continuation does not replay the agent's state-changing platform steps (those API calls can succeed without persisting, and a stuck agent then retries the endpoint forever).

**Content policy**: an export carries the issue page's visible content (title, description, comments, images/documents as local attachments) plus the agent's carried instructions (their Multica agent definition, unchanged; each agent's instructions sit where it first appears on the issue and are carried once). Platform-injected scaffolding — system prompts and runtime directives — is backend content and is filtered out; tool pairs stay intact so the session remains a working transcript.

## Files

| File | Purpose |
| --- | --- |
| `multica.plugin.json` | Plugin manifest (issue_panel surface, scopes: issues:read + net:127.0.0.1) |
| `ui/main.js` | Panel UI: list runs, browse messages, export button |
| `companion.py` | Local companion service: reads CLI data + generates JSONL (loopback: 127.0.0.1:8787; plain HTTP by default — no cert needed. TLS via `--https` is for plugin mode only) |
| `dashboard.html` | Pure local panel (open in browser, no plugin system needed) |
| `bridge/multica-claude-bridge.py` | Command-line bridge script (single-run export). Re-export policy differs from the companion: the bridge refuses to overwrite a session file that already carries Claude Code records, while the companion service carries that CC zone over (re-export is safe there). Use the companion dashboard for re-exports. |
| `bundle.zip` | Release plugin package (zip: manifest + ui/main.js) |
| `validate.py` | Manifest/package constraint checks (mirrors server/pkg/plugincontract rules) |
| `test_merge_syncback.py` | Offline regression tests for sync-back merge granularity + attachment extraction |
| `test_http_boundary.py` | Offline tests for the HTTP caller boundary (same-origin dashboard, plugin panel, foreign origins) |
| `DEPLOY.md` | Deployment guide (for colleagues getting started) |

## Installation

### Option 1: pure local panel (recommended, no server changes)

```
python companion.py serve
```

Open `http://127.0.0.1:8787` in a browser (consider making it start on boot). HTTPS is only needed for plugin mode; you can skip the `init` step.

This mode is plain HTTP on loopback — no certificate, no `init`, no admin rights. On Windows, `start-companion.bat` starts it the same way.

> If the browser reports `ERR_CONNECTION_RESET` or `ERR_SSL_VERSION_OR_CIPHER_MISMATCH`, the URL scheme and the server's mode disagree. For the local panel the server must run **without** `--https` and the address must be `http://` (some browsers auto-upgrade typed addresses to `https://` — fix the address bar).

### Option 2: integrate into the Multica page (requires the server's plugin system)

Plugin mode runs the companion behind TLS, because the plugin's CSP requires `https`. That is the only mode that needs a certificate.

1. **Certificate** (once):
   ```
   python companion.py init
   ```
   Generates a self-signed certificate and installs it into the current user's Root store (for plugin mode's HTTPS; not needed for the local panel).

2. **Start the service** (keep it running), with TLS:
   ```
   python companion.py serve --https
   ```
   The plugin surface then reaches it at `https://127.0.0.1:8787`.

3. **Install the plugin**: Multica workspace → Plugins → upload `bundle.zip` (or point at this directory as a local dev channel), grant scopes (issues:read, net:127.0.0.1), enable. In the plugin config, set "Project path" = the project directory IDEA opens (e.g. `C:\dev\your-project`).

## Session sync-back (send continued conversations back to Multica)

The panel's "Session sync-back" tab: posts new messages produced in IDEA back to the original issue as comments.

- Skips content imported from Multica automatically; repeated syncs never duplicate (text dedup + sync watermark)
- Filters scaffold messages (`No response requested.`, interruption markers, skill-directory lines) and process chatter
- Comment granularity is selectable: per message, or merged per turn (question + agent reply combined into one)
- Local files referenced in messages (`@path`, `![](path)`, `[](path)`) are uploaded as comment attachments
- Agent messages carry the agent's name as a signature (the comment author is always the logged-in account; the CLI has no send-as parameter)

## Development

```bash
python validate.py          # plugin manifest/package checks
python test_merge_syncback.py   # offline tests for sync-back merge + attachments
python test_http_boundary.py    # offline tests for the HTTP caller boundary
python -m py_compile companion.py
```

- After changing `ui/main.js` / `multica.plugin.json`, regenerate `bundle.zip` (contents = manifest + ui/main.js)
- Restart `python companion.py serve` after changing the companion service
- Runtime state (`companion.json`, `summary-cache.json`, `export-history.json`, `syncback-history.json`) is local data, gitignored, never published

## FAQ

- **Where are session files**: `~/.claude/projects/<encoded project path>/<session>.jsonl`, encoding matches Claude Code's native rules (character-by-character separator substitution)
- **Can't see the session in IDEA**: confirm the project path IDEA opens == the export project path (Claude Code indexes sessions by cwd)
- **Multiple profiles / workspaces**: companion auto-detects; if detection fails the panel prompts manual selection

## License

MIT, see [LICENSE](LICENSE).
