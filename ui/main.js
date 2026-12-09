/* Claude 会话桥 — Multica issue_panel surface.
 *
 * Reads the mounting issue through the host bridge (no credential in the
 * plugin), lists the issue's runs and their message stream through the local
 * companion service (https://127.0.0.1:8787), and exports a run into a Claude
 * Code session JSONL under the configured project path.
 *
 * The host defines globalThis.__multicaPluginBridgePortV2 before this script
 * runs; every call into Multica goes through that port.
 */
(function () {
  "use strict";

  var COMPANION = "https://127.0.0.1:8787";
  var port = globalThis.__multicaPluginBridgePortV2;
  var root = document.getElementById("root");
  var state = { context: null, runs: [], messages: null, selectedRun: null, exporting: false, cwd: "" };

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (key) {
        if (key === "class") node.className = attrs[key];
        else if (key === "text") node.textContent = attrs[key];
        else if (key.slice(0, 2) === "on" && typeof attrs[key] === "function") node.addEventListener(key.slice(2), attrs[key]);
        else node.setAttribute(key, attrs[key]);
      });
    }
    (children || []).forEach(function (child) {
      if (child == null) return;
      node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
    });
    return node;
  }

  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }

  /* ---- host bridge RPC ---- */

  var rpcId = 0;
  var pending = {};

  if (port) {
    port.onmessage = function (event) {
      var data = event.data;
      if (data && data.id && pending[data.id]) {
        var resolver = pending[data.id];
        delete pending[data.id];
        resolver(data);
      }
    };
  }

  function rpc(method, path, body) {
    return new Promise(function (resolve) {
      if (!port) return resolve({ ok: false, status: 0, error: "bridge port unavailable" });
      var id = "c" + ++rpcId;
      pending[id] = resolve;
      port.postMessage({ id: id, kind: "action", method: method, path: path, body: body });
    });
  }

  /* ---- companion service ---- */

  function companionFetch(path, options) {
    options = options || {};
    options.headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
    return fetch(COMPANION + path, options).then(function (res) {
      return res.json().then(function (data) {
        return { ok: res.ok, status: res.status, data: data };
      }, function () {
        return { ok: res.ok, status: res.status, data: null };
      });
    }, function () {
      return { ok: false, status: 0, data: null };
    });
  }

  /* ---- rendering ---- */

  function render() {
    clear(root);
    root.appendChild(renderHeader());
    root.appendChild(renderStatus());
    if (state.selectedRun) root.appendChild(renderMessages());
    root.appendChild(renderRunList());
    requestAnimationFrame(resize);
  }

  function renderHeader() {
    var issue = (state.context && state.context.issue) || {};
    var title = issue.identifier ? issue.identifier + " · " + (issue.title || "") : "当前 Issue";
    return el("div", { class: "cb-header" }, [
      el("div", { class: "cb-title", text: title }),
      el("div", { class: "cb-sub", text: "Multica 运行 → Claude Code 会话导出" }),
    ]);
  }

  function renderStatus() {
    var parts = [];
    if (!state.context) parts.push("读取 issue 中…");
    parts.push(state.runs.length + " 个运行");
    if (state.selectedRun) parts.push("已选: " + state.selectedRun.identifier || state.selectedRun.id);
    return el("div", { class: "cb-status", text: parts.join(" · ") });
  }

  function renderRunList() {
    var list = el("div", { class: "cb-runs" });
    if (!state.runs.length) {
      list.appendChild(el("div", { class: "cb-empty", text: "该 issue 还没有运行记录。" }));
      return list;
    }
    state.runs.slice().reverse().forEach(function (run) {
      var item = el("div", {
        class: "cb-run" + (state.selectedRun && state.selectedRun.id === run.id ? " selected" : ""),
        on: { click: function () { selectRun(run); } },
      }, [
        el("div", { class: "cb-run-id", text: run.identifier || run.id }),
        el("div", { class: "cb-run-meta", text: (run.status || "") + " · " + shortTime(run.created_at || run.started_at) }),
      ]);
      list.appendChild(item);
    });
    return list;
  }

  function renderMessages() {
    var box = el("div", { class: "cb-messages" });
    var exportBtn = el("button", {
      class: "cb-export",
      text: state.exporting ? "导出中…" : "导出为 Claude Code 会话",
      on: { click: exportRun },
    });
    var cwdInput = el("input", {
      class: "cb-cwd",
      value: state.cwd,
      placeholder: "项目路径（导出会话挂在此目录下）",
      on: { input: function (event) { state.cwd = event.target.value; } },
    });
    var bar = el("div", { class: "cb-exportbar" }, [
      cwdInput,
      exportBtn,
    ]);
    box.appendChild(bar);
    if (state.exportResult) box.appendChild(renderExportResult());
    if (!state.messages || !state.messages.length) {
      box.appendChild(el("div", { class: "cb-empty", text: "该运行没有消息记录。" }));
      return box;
    }
    state.messages.forEach(function (message) {
      box.appendChild(renderMessage(message));
    });
    return box;
  }

  function renderMessage(message) {
    var cls = "cb-msg cb-msg-" + (message.type || "text");
    var body;
    if (message.type === "tool_use") {
      body = el("div", { class: "cb-tool" }, [
        el("span", { class: "cb-tool-name", text: message.tool || "tool" }),
        el("code", { text: JSON.stringify(message.input || {}) }),
      ]);
    } else if (message.type === "tool_result") {
      var out = typeof message.output === "string" ? message.output : JSON.stringify(message.output);
      body = el("pre", { class: "cb-result", text: out.slice(0, 4000) + (out.length > 4000 ? " …" : "") });
    } else {
      body = el("div", { class: "cb-text", text: message.content || "" });
    }
    return el("div", { class: cls }, [body]);
  }

  function renderExportResult() {
    var result = state.exportResult;
    return el("div", { class: "cb-exported" }, [
      el("div", { text: "✓ 已导出 " + result.lines + " 条消息" }),
      el("div", { text: "会话文件: " + result.session_file }),
      el("div", { text: "在 IDEA 打开项目目录后，Claude Code 插件会话列表里即可看到并续聊。" }),
    ]);
  }

  function shortTime(value) {
    if (!value) return "";
    return String(value).replace("T", " ").slice(0, 16);
  }

  function resize() {
    if (!port) return;
    port.postMessage({ id: "r" + Date.now(), kind: "ui.resize", height: Math.ceil(root.scrollHeight) });
  }

  /* ---- actions ---- */

  function selectRun(run) {
    state.selectedRun = run;
    state.messages = null;
    state.exportResult = null;
    render();
    companionFetch("/api/messages?run_id=" + encodeURIComponent(run.id) + (run.issue_id ? "&issue_id=" + encodeURIComponent(run.issue_id) : ""))
      .then(function (res) {
        if (res.ok && res.data && Array.isArray(res.data.messages)) state.messages = res.data.messages;
        render();
      });
  }

  function exportRun() {
    if (state.exporting || !state.selectedRun) return;
    if (!state.cwd) {
      state.exportResult = { error: "请先填写项目路径" };
      render();
      return;
    }
    state.exporting = true;
    state.exportResult = null;
    render();
    companionFetch("/api/export", {
      method: "POST",
      body: JSON.stringify({
        run_id: state.selectedRun.id,
        issue_id: state.selectedRun.issue_id || (state.context && state.context.issue && state.context.issue.id),
        cwd: state.cwd,
      }),
    }).then(function (res) {
      state.exporting = false;
      state.exportResult = res.ok ? res.data : { error: (res.data && res.data.error) || "导出失败（companion 未运行？）" };
      render();
    });
  }

  /* ---- boot ---- */

  function boot() {
    render();
    rpc("GET", "/context").then(function (res) {
      if (res.ok && res.data) {
        state.context = res.data;
        state.cwd = (res.data.config && res.data.config.cwd) || "";
        render();
        return companionFetch("/api/runs?issue_id=" + encodeURIComponent((res.data.issue && res.data.issue.id) || ""))
          .then(function (runRes) {
            if (runRes.ok && runRes.data && Array.isArray(runRes.data.runs)) {
              state.runs = runRes.data.runs;
              render();
            }
          });
      }
      var status = root.querySelector(".cb-status");
      if (status) status.textContent = "无法读取 issue 上下文";
    });
  }

  var style = document.createElement("style");
  style.textContent = [
    ":root { color-scheme: light dark; }",
    ".cb-header { padding: 4px 2px 8px; }",
    ".cb-title { font-weight: 600; font-size: 13px; }",
    ".cb-sub { font-size: 11px; opacity: .6; margin-top: 2px; }",
    ".cb-status { font-size: 11px; opacity: .65; padding: 4px 2px 8px; }",
    ".cb-runs { display: flex; flex-direction: column; gap: 2px; }",
    ".cb-run { padding: 6px 8px; border-radius: 6px; cursor: pointer; font-size: 12px; }",
    ".cb-run:hover { background: rgba(127,127,127,.15); }",
    ".cb-run.selected { background: rgba(127,127,127,.25); }",
    ".cb-run-id { font-weight: 600; }",
    ".cb-run-meta { font-size: 11px; opacity: .6; margin-top: 1px; }",
    ".cb-messages { margin-top: 10px; display: flex; flex-direction: column; gap: 8px; }",
    ".cb-exportbar { display: flex; gap: 6px; align-items: center; }",
    ".cb-cwd { flex: 1; min-width: 0; font: inherit; font-size: 12px; padding: 5px 8px; border: 1px solid rgba(127,127,127,.4); border-radius: 6px; background: transparent; color: inherit; }",
    ".cb-export { font: inherit; font-size: 12px; padding: 5px 12px; border-radius: 6px; border: 1px solid rgba(127,127,127,.4); background: rgba(127,127,127,.12); color: inherit; cursor: pointer; white-space: nowrap; }",
    ".cb-export:hover { background: rgba(127,127,127,.22); }",
    ".cb-msg { font-size: 12px; }",
    ".cb-msg-tool_use .cb-tool { display: flex; gap: 6px; align-items: baseline; }",
    ".cb-tool-name { font-weight: 600; }",
    ".cb-tool code { font-size: 11px; opacity: .75; word-break: break-all; }",
    ".cb-result { font-size: 11px; white-space: pre-wrap; max-height: 160px; overflow: auto; margin: 0; opacity: .8; }",
    ".cb-text { white-space: pre-wrap; }",
    ".cb-exported { font-size: 12px; padding: 8px; border-radius: 6px; background: rgba(127,127,127,.12); }",
    ".cb-exported div { margin-top: 2px; }",
    ".cb-empty { font-size: 12px; opacity: .55; padding: 4px 2px; }",
  ].join("\n");
  document.head.appendChild(style);

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
