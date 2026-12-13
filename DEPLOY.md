# MCB 部署文档（multica-ccgui-brage）

> MCB（Multica Claude 会话桥）：把 Multica 工单的 agent 运行导出为 Claude Code 可恢复的
> 会话文件（续聊、合并导出），同时提供一个浏览器面板查看运行消息流。
> 本仓库为自包含单工具：核心只有 `companion.py`（本地服务）+ `dashboard.html`（面板），
> 无数据库、无外部依赖服务，同事拿到仓库即可运行。

## 1. 架构

```
浏览器面板 (dashboard.html, http://127.0.0.1:8787)
        │  POST /api/export  /api/syncback /api/issues ...
        ▼
companion.py (Python 标准库 HTTP 服务, 本机单进程)
        │  调用 multica CLI（subprocess, JSON 输出）
        ▼
Multica CLI ──► Multica daemon / API
        │
        ▼
导出: ~/.claude/projects/<编码后的工作目录>/<session>.jsonl
      （Claude Code 官方会话格式，续聊即恢复上下文）
```

- 面板与导出服务同端口（默认 8787），服务只绑定 `127.0.0.1`，不对外网开放。
- **纯本地使用，走明文 HTTP，不需要 HTTPS、不需要证书。**浏览器直接打开 `http://127.0.0.1:8787/`。
  `--https` 只给 Multica 插件模式用（插件的 CSP 要求 https），日常不要加——本机浏览器访问
  自签证书会被重置，报 `ERR_CONNECTION_RESET`（见 §7）。
- 运行数据全部来自 `multica` CLI 的 JSON 输出，companion 不直连数据库。
- 面板用 `localStorage` 记忆「上次路径」（键 `bridge.cwds`），刷新/重启不丢。

## 2. 环境要求

| 项 | 要求 | 说明 |
| --- | --- | --- |
| 操作系统 | **Windows 10/11（实测平台）** | 见 §5「平台适配」：Linux/macOS 未实测，但有多处自动回退 |
| Python | **3.8+** | 仅用标准库，无需 pip install；全部脚本与测试已在 3.8.20 上实跑通过 |
| Multica Desktop | 已安装并登录 | 提供 `multica.exe` CLI 与 `~/.multica/profiles` |
| multica CLI | 在 PATH 或默认安装位置 | 见 §4.1；也可用 `MULTICA_CLI_PATH` 指定 |
| openssl | 仅插件模式需要 | 用于生成自签证书；`python companion.py init` 会自动调用。纯本地面板不需要 |

验证 CLI 可用：

```bat
multica --version
multica workspace list --output json
```

## 3. 安装步骤（Windows）

```bat
git clone https://github.com/<you>/multica-ccgui-brage.git
cd multica-ccgui-brage

rem 1) 启动服务（保持窗口开着）——不需要证书，不需要 init
start-companion.bat
rem    等价于: python companion.py serve
rem    启动后终端显示: companion serving http://127.0.0.1:8787

rem 2) 打开面板（注意是 http://，不是 https://）
start http://127.0.0.1:8787/
```

**首次使用**：面板顶部选择 Claude Code 工作目录（会记入 localStorage），
然后「选择工单」下拉选择要导出的工单；运行列表出现后点「导出」（单运行）
或勾选若干运行后「合并导出所选运行（N）」。

**打开面板时的注意点**：

- 地址栏必须是 `http://127.0.0.1:8787/`。浏览器若自动补成 `https://` 会连不上——
  手动把地址改回 `http://`。
- 只需要本机访问，不需要关闭防火墙、不需要装证书、不需要管理员权限。

**首次使用**：面板顶部选择 Claude Code 工作目录（会记入 localStorage），
然后「选择工单」下拉选择要导出的工单；运行列表出现后点「导出」（单运行）
或勾选若干运行后「合并导出所选运行（N）」。

## 4. 参数与配置

### 4.1 CLI 定位顺序（companion 自动探测）

1. 环境变量 `MULTICA_CLI_PATH`（**本次新增**，最高优先级）
2. Multica Desktop 默认安装路径
   `%USERPROFILE%\AppData\Local\Programs\@multicadesktop\resources\app.asar.unpacked\resources\bin\multica.exe`
3. PATH 中的 `multica`（或 `multica.exe`）

### 4.2 环境变量

| 变量 | 作用 | 何时需要 |
| --- | --- | --- |
| `MULTICA_CLI_PATH` | 指定 multica CLI 绝对路径 | CLI 不在 PATH / 非 Windows / 自定义安装位置 |
| `MULTICA_PROFILE` | 指定 multica profile 名 | 机器上装了多个 Multica 账号/profile |
| `MULTICA_WORKSPACE_ID` | 指定工作区 UUID | 账号下有多个工作区且 CLI 无法唯一解析 |
| `OPENSSL` | openssl 可执行文件路径 | openssl 不在 PATH（仅 `init` 用，纯本地面板不需要） |
| `MCB_SUMMARY_BASE` | 摘要服务地址，默认 `http://127.0.0.1:3425`（本机 magpie） | 机器上没有 magpie / 中转端口不同 |
| `MCB_SUMMARY_TOKEN` | 摘要服务令牌，默认 `magpie` | 中转服务要求别的令牌 |
| `MCB_SUMMARY_MODEL` | 摘要用模型，默认 `deepseek/deepseek-flash[1m]` | 想换更便宜/更强的模型 |

**会话压缩行为**（合并导出超过 150 万字符预算时触发，小导出不受影响）：

- 最新的约 55% 预算消息**原样保留**；更早的消息由**一次模型调用**压成结构化语义摘要（背景/结论/改过的文件/命令结果/待办），作为会话开头的一段历史摘要——类似 Claude Code 的 auto-compact，比逐条截短信息保真度高得多；
- 摘要按内容哈希缓存在本机（`summary-cache.json`），重复导出同一批运行不重复调用模型；
- **摘要服务不可用时自动退回**逐条 head+tail 截短（旧行为），导出不会失败——没配 magpie 的同事机器也能正常用，只是压缩质量稍差；
- 同事机器若没有 magpie，只需设 `MCB_SUMMARY_BASE` 指向任意 Anthropic 兼容接口（或不设，走退回路径）。

示例（cmd）：

```bat
set MULTICA_CLI_PATH=C:\Tools\multica.exe
set MULTICA_PROFILE=desktop-xxxx
python companion.py serve
```

### 4.3 命令行参数

```bat
python companion.py serve [--host 127.0.0.1] [--port 8787] [--https]
python companion.py init          # 生成/安装证书（仅插件模式）
```

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--host` | `127.0.0.1` | 绑定地址；**保持 127.0.0.1**，不要绑 0.0.0.0（服务无鉴权，见 §6） |
| `--port` | `8787` | 端口；被占用时换一个，浏览器地址同步改 |
| `--https` | 关 | **仅插件模式需要**（证书须先 `init`）。纯本地面板不要加，见 §1 |

### 4.4 代码内常量（改代码才生效，一般不用动）

- `CLI_TIMEOUT = 180`：multica CLI 单次调用超时（秒）。daemon 忙碌时面板会报
  `timed out after 180s`，可调小让面板更快报错。
- `CLAUDE_VERSION = "2.1.309"`：导出会话文件的 Claude Code 版本标记。
- `DEFAULT_CLI_CANDIDATES`：CLI 候选路径列表（`MULTICA_CLI_PATH` 优先级更高）。
- `LOOPBACK_HOST_NAME`、`PLUGIN_SURFACE_PATHS`：HTTP 边界（见 §6）。前者是唯一放行的 `Host`
  名字（其余只放行回环 IP 字面量，见 `is_loopback_host`），后者是插件面板（`Origin: null`）可调的接口。

## 5. 平台适配说明（重要）

本工具按 **Windows + Multica Desktop** 设计。代码中存在三处 Windows 专用逻辑，
均已做非 Windows 回退，但 **Linux/macOS 未经实测**：

| Windows 专用点 | 行为 | 非 Windows |
| --- | --- | --- |
| CLI 默认路径（AppData） | 候选 1 | 文件不存在自动跳过，走 PATH / `MULTICA_CLI_PATH` |
| `ctypes.windll.kernel32` 进程存活检测（profile 选择） | 判断 daemon 是否活着 | 调用包在 `try/except` 内，失败即跳过该候选，不影响启动 |
| `certutil -addstore Root` 证书信任（`init`） | 自动信任自签证书 | 失败仅告警；需手动把 `cert/companion.pem` 加入系统信任（仅插件模式涉及） |

**给 Linux/macOS 同事的建议**：先 `set MULTICA_CLI_PATH` 指向 CLI，再跑
`python companion.py serve`；若 profile 探测有歧义，显式设置 `MULTICA_PROFILE`。
如遇问题，把 `python companion.py serve` 的报错发回即可定位。

> 注：`start-companion.bat` 是 Windows 批处理；Linux/macOS 直接运行
> `python3 companion.py serve` 即可，行为相同（同样是明文 HTTP）。

## 6. 数据与隐私

- 服务无鉴权，但只接受三类调用方；其余一律 403：本地面板（同源）、非浏览器客户端
  （不带 `Origin`，如 curl）、Multica 插件面板（沙箱框架，`Origin: null`，且仅限
  `GET /api/runs`、`GET /api/messages`、`POST /api/export`）。你随便打开的任何网页都
  调不到 `/api/export`、`/api/syncback`。`Host` 不是回环名（`localhost` 或回环 IP 字面量，
  如 `127.0.0.1`、`[::1]`）的请求同样 403，用于挡 DNS 重绑定——所以**不要把 `--host` 改成
  `0.0.0.0`**，那样别的机器虽然连得上端口，请求也会因 Host 检查被拒。
- 运行状态（导出水位线等）存于仓库目录 `companion.json`（已 gitignore）。
- 导出文件写入 `~/.claude/projects/<编码 cwd>/<session>.jsonl`，
  即 Claude Code 自己的会话目录，续聊时 Claude Code 直接读取。
- 面板 localStorage 键 `bridge.cwds` 仅存路径字符串。

## 7. 故障排查

| 现象 | 原因与处理 |
| --- | --- |
| `Address already in use` | 端口被占（可能已有一个 companion 在跑）。换 `--port`，或先关掉旧窗口 |
| `multica CLI not found` | 按 §4.1 顺序排查；设置 `MULTICA_CLI_PATH` 最直接 |
| `multiple profiles found` | 多账号机器：设置 `MULTICA_PROFILE`（`multica profile list` 查看） |
| `cannot resolve a single workspace` | 多工作区：设置 `MULTICA_WORKSPACE_ID` |
| `timed out after 180s` | daemon 忙碌/未启动：确认 Multica Desktop 在运行，稍后重试 |
| 导出成功但 Claude Code 找不到文件 | 导出时改写的是**面板所选路径**；确认所选目录与 Claude Code 实际 cwd 一致 |
| 证书相关报错 | 只会出现在加了 `--https` 的插件模式下：先跑 `python companion.py init`；`certutil` 失败时手动信任 `cert/companion.pem` |
| 浏览器报 `ERR_CONNECTION_RESET` | 服务以 `--https` 启动了，而浏览器访问的是明文端口（或反之）。纯本地面板去掉 `--https` 重启服务，浏览器用 `http://127.0.0.1:8787/` |
| 浏览器报 `ERR_SSL_VERSION_OR_CIPHER_MISMATCH` / 「无法提供安全连接」 | 地址用了 `https://`，但服务是明文 HTTP。把地址改成 `http://` |
| 面板打开是空白/样式错乱 | 确认浏览器直接访问 `http://127.0.0.1:8787/`（不要经由代理） |

## 8. 更新与维护

- 面板（`dashboard.html`）改动即时生效（静态文件，重启服务或刷新页面即可）。
- `companion.py` 改动**必须重启服务**才生效。
- 提交规范见仓库 README；本部署文档随代码一起走 PR。
