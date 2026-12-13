# MCB · Multica Claude 会话桥（multica-claude-brage）

**中文** | [English](README.md)

把 Multica 上的 agent 运行导出为 Claude Code 会话：**不用重跑、不用重新注入上下文**，IDEA 的 Claude Code 插件里带着完整对话续聊。

**不想开服务器插件？** companion 本身就是一个纯本地面板（无任何服务器改动）：

```
python companion.py serve
# 浏览器打开 http://127.0.0.1:8787
#   选 issue → 选运行 → 浏览消息 → 导出（项目路径自动记忆）
```

走的和插件模式完全相同的转换链路（CLI 读数据 → 生成 JSONL → `~/.claude/projects/<项目路径>/` → IDEA 续聊），只是入口从 Multica 页面换成了本机网页。

```
Multica issue 页（浏览器/桌面端）
  └─ Claude 会话面板（本插件 surface）
       ├─ 列出该 issue 的所有运行
       ├─ 浏览消息流（工具调用、结果、回复）
       └─ 「导出为 Claude Code 会话」→ companion 服务落盘
            └─ ~/.claude/projects/<项目路径>/<session>.jsonl
                 └─ IDEA 打开该项目 → Claude Code 插件会话列表 → 续聊
```

**边界**：续聊的 CC 会话不会调用 Multica API 修改工单状态——状态流转、属性设置、指派由 Multica 侧处理，CC 侧只负责产出分析并以评论形式同步回去。每次导出的会话开头都会带上这条边界说明，续聊时不会重放智能体「改状态」的平台步骤（这类 API 调用可能返回成功却不落库，卡住的智能体会一直重试同一个地址）。

**内容口径**：导出只带工单页面的可视内容（标题、描述、评论，图片/文档落为本地附件）加上智能体携带的指令（Multica 智能体定义，原样传递；每个智能体的指令放在它在该工单上首次出场的位置，只带一次）；平台注入的后台脚手架（系统提示、运行时指令）属后台内容，会被过滤，工具调用对保持完整，会话仍是可用的工作记录。

## 文件

| 文件 | 作用 |
| --- | --- |
| `multica.plugin.json` | 插件清单（issue_panel surface，scopes: issues:read + net:127.0.0.1） |
| `ui/main.js` | 面板界面：列运行、浏览消息、导出按钮 |
| `companion.py` | 本机 companion 服务：读 CLI 数据 + 生成 JSONL（回环 127.0.0.1:8787；默认明文 HTTP，不需要证书。`--https` 仅插件模式用） |
| `dashboard.html` | 纯本地面板（浏览器打开即用，无需插件系统） |
| `bridge/multica-claude-bridge.py` | 命令行桥接脚本（单 run 导出） |
| `bundle.zip` | 发布用插件包（zip，含清单 + ui/main.js） |
| `validate.py` | 清单/包约束校验（镜像 server/pkg/plugincontract 规则） |
| `test_merge_syncback.py` | 回写合并粒度 + 附件提取的离线回归测试 |
| `test_http_boundary.py` | HTTP 调用方边界（同源面板 / 插件面板 / 外来 Origin）的离线测试 |
| `DEPLOY.md` | 部署文档（同事上手用） |

## 安装

### 方案一：纯本地面板（推荐，不动服务器）

```
python companion.py serve
```

浏览器打开 `http://127.0.0.1:8787` 即可（建议做成开机自启）。需要 HTTPS 仅在插件模式才用得上，`init` 步骤可跳过。

这个模式是回环地址上的明文 HTTP——不需要证书、不需要 `init`、不需要管理员权限。Windows 下双击 `start-companion.bat` 就是这么启动的。

> 浏览器若报 `ERR_CONNECTION_RESET` 或 `ERR_SSL_VERSION_OR_CIPHER_MISMATCH`，是地址的协议和服务的模式对不上。纯本地面板：服务**不要**加 `--https`，地址用 `http://`（有的浏览器会把输入的地址自动升级成 `https://`，把地址栏改回来即可）。

### 方案二：集成进 Multica 页面（需要服务器开插件系统）

插件模式下 companion 要以 TLS 运行，因为插件的 CSP 要求 https。只有这个模式需要证书。

1. **证书**（只需一次）：
   ```
   python companion.py init
   ```
   生成自签证书并安装到当前用户 Root 存储（插件模式的 HTTPS 用；纯本地面板不需要）

2. **启动服务**（保持常驻），带 TLS：
   ```
   python companion.py serve --https
   ```
   插件 surface 通过 `https://127.0.0.1:8787` 访问。

3. **安装插件**：Multica 工作区 → 插件 → 上传 `bundle.zip`（或指向本目录的本地开发通道），授权 scopes（issues:read、net:127.0.0.1），启用。插件配置里填「项目路径」= IDEA 打开的工程目录（如 `C:\dev\your-project`）。

## 会话回写（续聊内容发回 Multica）

面板「会话回写」tab：把 IDEA 里续聊产生的新消息以评论形式发回原 issue。

- 自动跳过从 Multica 导入的历史内容，重复同步不会重复发（按文本去重 + 同步水位）
- 脚手架消息过滤（`No response requested.`、中断标记、技能目录行）与过程性发言过滤
- 评论粒度可选：每条消息，或按轮次合并（提问 + 智能体回复合成一条）
- 消息里引用的本地文件（`@路径`、`![](路径)`、`[](路径)`）会作为评论附件上传
- 智能体的发言带【智能体名】署名（评论作者固定为当前登录账号，CLI 无代发参数）

## 开发

```bash
python validate.py          # 插件清单/包校验
python test_merge_syncback.py   # 回写合并 + 附件离线测试
python test_http_boundary.py    # HTTP 调用方边界离线测试
python -m py_compile companion.py
```

- 修改 `ui/main.js` / `multica.plugin.json` 后重新生成 `bundle.zip`（内容 = 清单 + ui/main.js）
- companion 服务改动后重启 `python companion.py serve` 生效
- 运行时状态（`companion.json`、`summary-cache.json`、`export-history.json`、`syncback-history.json`）是本机数据，已 gitignore，不会发布

## 常见问题

- **会话文件在哪**：`~/.claude/projects/<编码后的项目路径>/<session>.jsonl`，编码规则与 Claude Code 原生一致（逐字符替换分隔符）
- **IDEA 里看不到会话**：确认 IDEA 打开的项目路径 == 导出时的项目路径（Claude Code 按 cwd 索引会话）
- **多 profile / 多 workspace**：companion 自动检测；检测失败时面板会提示手动选择

## 许可

MIT，见 [LICENSE](LICENSE)。
