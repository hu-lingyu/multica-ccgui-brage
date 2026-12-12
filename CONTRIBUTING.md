# Contributing

Thanks for helping improve MCB! This guide gets you set up quickly.

## 环境 / Setup

- Python 3.8+（仅标准库，无第三方依赖）
- A Multica account with CLI access (`multica` on PATH or the Desktop bundled copy)
- Repo layout: `companion.py` (local service), `ui/main.js` + `multica.plugin.json` (plugin surface), `bridge/` (CLI bridge script), `dashboard.html` (standalone panel)

## 日常开发 / Daily workflow

```bash
python validate.py              # plugin manifest + bundle contract checks
python test_merge_syncback.py   # offline regression for sync-back merge + attachments
python test_http_boundary.py    # offline tests for the HTTP caller boundary
python -m py_compile companion.py
```

- 改 `ui/main.js` / `multica.plugin.json` 后重新生成 `bundle.zip`（内容 = 清单 + ui/main.js）
- companion 服务改动后重启 `python companion.py serve` 生效
- 运行时状态文件（`companion.json`、`summary-cache.json`、`export-history.json`、`syncback-history.json`）是本机数据，已 gitignore —— 提交前确认没有把它们加回来

## 提交约定 / Commit style

Conventional commits, scoped to one behavior per commit:

- `feat: export issue runs as Claude Code sessions`
- `fix: skip scaffold messages in sync-back`
- `docs: ...` / `test: ...` / `chore: ...`

## 发布 / Release

- 插件包 = `bundle.zip`（清单 + ui/main.js），上传到 Multica 工作区插件即可
- 版本号在 `multica.plugin.json` 的 `version`，改动用户可见行为时 bump

## 许可 / License

By contributing, your changes are licensed under the project's MIT License (see [LICENSE](LICENSE)).
