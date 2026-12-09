# MCB · Multica Claude 会话桥（multica-claude-brage）

把 Multica 上的 agent 运行导出为 Claude Code 会话：**不用重跑、不用重新注入上下文**，IDEA 的 Claude Code 插件里带着完整对话续聊。

**不想开服务器插件？** companion 本身就是一个纯本地面板（无需任何服务器改动）：

```
python companion.py serve
# 浏览器打开 http://127.0.0.1:8787
#   选 issue → 选运行 → 浏览消息 → 导出（项目路径自动记忆）
```

走的是和插件模式完全一样的转换链路（CLI 读数据 → 生成 JSONL → `~/.claude/projects/<项目路径>/` → IDEA 续聊），只是入口从 Multica 页面换成了本机网页。

```
Multica issue 页（浏览器/桌面端）
  └─ Claude 会话面板（本插件 surface）
       ├─ 列出该 issue 的所有运行
       ├─ 浏览消息流（工具调用、结果、回复）
       └─ 「导出为 Claude Code 会话」→ companion 服务落盘
            └─ ~/.claude/projects/<项目路径>/<session>.jsonl
                 └─ IDEA 打开该项目 → Claude Code 插件会话列表 → 续聊
```

## 文件

| 文件 | 作用 |
| --- | --- |
| `multica.plugin.json` | 插件清单（issue_panel surface，scopes: issues:read + net:127.0.0.1） |
| `ui/main.js` | 面板界面：列运行、浏览消息、导出按钮 |
| `companion.py` | 本机 companion 服务：读 CLI 数据 + 生成 JSONL（HTTPS，127.0.0.1:8787） |
| `bundle.zip` | 发布用插件包（zip，含清单 + ui/main.js） |
| `validate.py` | 清单/包约束校验（镜像 server/pkg/plugincontract 规则） |

## 安装

### 方案一：纯本地（推荐，不动服务器）

```
python companion.py serve
```

浏览器打开 `http://127.0.0.1:8787` 即可（建议做成开机自启）。需要 HTTPS 仅在插件模式才用得上，`init` 步骤可跳过。

### 方案二：集成进 Multica 页面（需要服务器开插件系统）

1. **证书**（只需一次）：
   ```
   python companion.py init
   ```
   生成自签证书并装入当前用户受信根存储（无需管理员权限）。

2. **启动 companion**（保持运行；可做成开机自启）：
   ```
   python companion.py serve
   ```
   默认 `https://127.0.0.1:8787`。

3. **安装插件**：Multica 工作区 → 插件 → 上传 `bundle.zip`（或指向本目录的本地开发通道），授权 scopes（issues:read、net:127.0.0.1），启用。插件配置里填「项目路径」= IDEA 打开的工程目录（如 `D:\dev-your-project\Multica`）。

之后任何 issue 页面右侧就会出现「Claude 会话」面板。

## 服务器要求

插件 surface 需要服务端构建开启插件系统（`plugins_v1`）并配置：
- `MULTICA_PLUGIN_SURFACE_ORIGIN` — surface 专用内容源（必须与 app/API origin 不同）
- `MULTICA_PLUGIN_SECRET_KEY` — launch token 加密密钥

如果你的 Multica 构建没开插件系统：退回用之前的独立脚本 `D:\dev-your-project\multica-claude-bridge\multica-claude-bridge.py`（同一转换逻辑，命令行版）。

## 已验证

- companion `/health` 200；`/api/runs` 返回 issue 的 5 个运行；`/api/messages` 返回 173 条（72 tool_use / 72 tool_result 全配对）；`/api/export` 生成 174 行 JSONL 落盘 `~/.claude/projects/D--AI-WorkSpace-Multica/`，与 Claude Code 原生格式一致（parentUuid 链完整、uuid5 确定性 session id）。
- `validate.py` 通过：清单 scopes/surfaces/config 合法，zip 包 4441 字节无越界条目。

## 安全性

- companion 只监听 127.0.0.1，CORS 全开但仅限本机访问；无任何鉴权（本机单用户场景）。
- manifest 只申请 `issues:read`（浏览运行所需）+ `net:127.0.0.1`（仅允许连本机 companion），不碰写权限、不碰外网。
- 导出文件是普通 Claude Code 会话文件，IDEA 里像本地会话一样使用。
# multica-ccgui-brage
> �����衢��������������Ų�� [DEPLOY.md](DEPLOY.md)��
