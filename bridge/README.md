# MCB · Multica → Claude Code 会话桥 使用教程

把 Multica 上某次 agent 运行的完整对话导出为 Claude Code 会话，直接在 IDEA 的 Claude Code 插件里续聊：上下文完整、可以点选代码行、不重灌 issue、不重跑任务。

## 它解决什么问题

- Multica 每次 run 都要重灌 issue 上下文 + 重新探索代码，token 消耗大
- 在 IDE 里无法选中具体代码行让 AI 接着改
- 桥接后：导出一次 → IDE 里直接续聊，增量对话，token 省

## 前置条件

| 依赖 | 说明 |
| --- | --- |
| Python 3.8+ | 仅用标准库，无需 pip 安装任何包 |
| Multica CLI | 自动检测：Desktop 内置副本 `%LOCALAPPDATA%\Programs\@multicadesktop\resources\app.asar.unpacked\resources\bin\multica.exe`，或在 PATH 中 |
| Claude Code CLI | 已安装（`C:\Users\<你>\.local\bin\claude.exe`），IDEA 的 Claude Code 插件依赖它 |

脚本位置：`D:\dev-your-project\multica-claude-bridge\multica-claude-bridge.py`

## 基本用法

```powershell
python D:\dev-your-project\multica-claude-bridge\multica-claude-bridge.py <run-id> --cwd <IDE 里的项目路径>
```

两个参数：

- **`<run-id>`**（位置参数）：Multica run（task）id，全 UUID 或短前缀均可
- **`--cwd`**（必填）：**你在 IDEA 里打开的真实项目根目录**。导出的会话挂在这个目录下，Claude Code 按 cwd 索引会话——目录不对就找不到会话

示例：

```powershell
python D:\dev-your-project\multica-claude-bridge\multica-claude-bridge.py 01a2599a-8222-79a0-8edd-6df2ea2e967d --cwd D:\dev-your-project\notepad-plus-plus
```

## 按 issue 定位 run

不想翻 run id 时，用 issue key + 短 run id：

```powershell
python D:\dev-your-project\multica-claude-bridge\multica-claude-bridge.py --issue ISSUE-123 --run 01a2599a --cwd D:\dev-your-project\notepad-plus-plus
```

`--issue` 同时用于 scope 短 run id 的解析（CLI 只在该 issue 的 runs 里查前缀）。

## 查找 run id

不知道 run id？在 Multica issue 详情页的运行历史里复制，或用 CLI：

```powershell
multica issue runs <issue-id-or-key> --output json
```

输出里每条的 `id` 就是 run id。

## 完整参数

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `<run-id>` | 二选一 | run id（全 UUID 或短前缀） |
| `--issue` | 否 | issue id 或 key（如 `ISSUE-123`）；也可与 `--run` 搭配代替位置参数 |
| `--run` | 否 | 配合 `--issue` 使用时的 run id |
| `--cwd` | 是 | 真实项目路径（IDE 里打开的那个） |
| `--out` | 否 | 自定义输出 JSONL 路径；默认 `~/.claude/projects/<编码目录>/<session>.jsonl` |
| `--cli` | 否 | multica CLI 路径（自动检测失败时指定） |
| `--profile` | 否 | Multica profile 名（自动检测失败时指定） |
| `--workspace-id` | 否 | workspace id（自动检测失败时指定） |
| `--no-issue-context` | 否 | 不在会话开头插入 issue 上下文（默认会插入） |

自动检测规则：

- **CLI**：先找 Desktop 内置副本，再找 PATH
- **profile**：有多个 profile 时，按 `~/.multica/desktop.json` 的 `apiUrl` 匹配，再按存活的 daemon 进程选
- **workspace**：`multica workspace list` 结果唯一时自动选

## 输出与会话定位

脚本成功时打印：

```
wrote 104 messages -> C:\Users\Administrator\.claude\projects\D--AI-WorkSpace-notepad-plus-plus\<session>.jsonl
session id: 82f9f21a-7cb2-5af7-9d22-e78f6f66dd73
to resume: cd /d D:\dev-your-project\notepad-plus-plus && claude --resume 82f9f21a-7cb2-5af7-9d22-e78f6f66dd73
```

- **会话 id 由 run id 确定性派生**：同一个 run 重复导出会**覆盖同一文件**——正在跑的 run 可以随时重跑同步最新进度
- 会话开头自动插入一条 user 消息：issue 标题 + 描述 + 导出说明（run-messages 日志只含 agent 侧的对话，issue 本身靠这条补上）

## 在 IDEA 里继续对话

1. 用 `--cwd` 指定的路径在 IDEA 打开项目
2. Claude Code 插件 → 会话列表，选择刚导出的会话（标题为 issue 名）
3. 直接续聊。可点选代码行、文件，AI 带着完整上下文回答

命令行等价操作：

```powershell
cd /d D:\dev-your-project\notepad-plus-plus
claude --resume <session-id>
```

## 与 Multica 双向配合（推荐工作流）

桥接只搬对话，不搬文件——Multica 的 run 在 daemon 管理的隔离 worktree 里执行，桥接不搬代码。完整闭环：

1. Multica 上 agent 跑完 → 桥接导出会话
2. IDEA 里续聊、定点改代码（省 token、点选代码行）
3. 改完把结论评论回 issue，保证看板记录连续：

```powershell
multica issue comment add <issue-id> --body "已在 IDE 侧完成 X 改造：...（结论 + 关键 diff 摘要）"
```

## 故障排查

| 现象 | 原因与处理 |
| --- | --- |
| `No conversation found with session ID` | cwd 编码不对或目录不对。确认 `--cwd` 是真实存在的目录、且与导出时一致；会话文件应落在 `~/.claude/projects/<编码目录>/` 下 |
| `multiple profiles found; pass --profile` | 多个 profile 且都无法判定主 profile，加 `--profile <名字>`（`multica config list` 可看当前 profile） |
| `cannot resolve a single workspace` | 多 workspace，加 `--workspace-id <id>`（`multica workspace list --output json` 查） |
| `--cwd must be an existing directory` | 路径不存在或拼错，先建目录/核对路径 |
| `multica CLI not found` | Desktop 未装或路径变了，加 `--cli <multica.exe 路径>` |
| 会话列表里看不到会话 | 确认 IDEA 打开的项目路径 == `--cwd`（Claude Code 按 cwd 索引会话） |
| 工具结果被截断 | Multica 侧 `output_truncated` 的记录，桥接会追加 `[output truncated by Multica]` 标记 |

## 验证记录

- 实测：ISSUE-123 的 run（103 条消息：46 tool_use / 46 tool_result / 11 text）→ 导出 104 行 JSONL，parentUuid 链 0 断裂，tool_use_id 全部配对
- `claude --resume` 成功加载完整上下文并回复（端到端通过）
- 注意 cwd 编码是**逐字符**替换（`D:\` → `D--`），与 Claude Code 原生行为一致；不要折叠连续分隔符
