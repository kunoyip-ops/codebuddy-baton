# CodeBuddy Baton

**简体中文** · [English](README_EN.md)

把 Codex 的任务交给本机 CodeBuddy Code CLI，在原对话收取结果。Baton 通过 stdio 连接 MCP 与 ACP，无需操控桌面、模拟输入或保持登录终端开启。

Beta 5：静默项目派单会提示 CodeBuddy 优先直接读取、局部编辑和只读复核。遇到拒绝时查看 `silent_rejection.reason`，不自动重派。

**v0.2.0-beta.5** · Python 3.11+ · [源码可见许可 1.0](LICENSE) · [变更记录](CHANGELOG.md)

免点授权：安装或更新时指定 `--approval hybrid --approval-channel silent --preauth project`，重启 MCP。仅自动放行项目规则内操作，其他直接拒绝，不弹窗；需要逐条审批的外部 checks 不执行。

> 允许个人和企业内部使用，独立工作成果可商用。对外分发 Baton 或其衍生版本须免费并提供完整源码；销售、付费捆绑或提供收费服务须另获书面授权。旧版 [v0.2.0-beta.1](https://github.com/kunoyip-ops/codebuddy-baton/blob/v0.2.0-beta.1/LICENSE)，该版本仍适用 Apache-2.0。

## 为什么做 CodeBuddy Baton？

一次修复可能只改三行代码，却要反复查文件、跑测试、读几千行日志。你想知道的是哪里出了错、改了什么、测试过没过。每轮都把中间输出带回 Codex，会占用主对话的上下文；手动切到 CodeBuddy，又要来回复制任务和结果。

Baton 让 Codex 负责拆分任务和验收，让 CodeBuddy 在独立会话里执行。你留在原对话里，按需查看进度、批准操作、收取结果。

**能省多少额度？** 假设直接执行会让 Codex 接收 20,000 个 token 的中间输出，改用 Baton 后，派单、状态与结果合计 2,000 个 token，那么这一部分就少了 18,000 个 token（90%）。这是演算示例，未实测额度节省比例。Codex 仍需规划和复核，CodeBuddy 也会消耗自己的额度。日志多、结果短的任务最值得尝试；一句话就能解决的问题，直接处理通常更省。

## 让 Agent 安装（复制这一句话）

```text
请从 https://github.com/kunoyip-ops/codebuddy-baton 获取 v0.2.0-beta.5，检查本机依赖并按系统运行对应安装脚本，将 CodeBuddy Baton 注册到 Codex，保留现有配置和审批设置，遇到登录或授权时停下来让我操作，最后运行 doctor 并告诉我检查结果。
```

## 快速开始

1. 下载并解压发布包，在解压目录打开终端。准备 Python 3.11+、Codex 和支持 `--acp` 的[独立 CodeBuddy Code CLI](https://www.codebuddy.cn/docs/cli/installation)。运行 `codebuddy` 完成本人登录，退出 CLI。
2. 按系统运行下面一条安装命令。先阅读[安装说明](docs/install.md)，确认安装路径和 Codex 配置改动。
3. 重启 Codex，在新对话里要求调用 `cb_health` 和 `cb_list_workspaces`。握手通过仅代表协议可用，登录与额度需要真实派单验证。

### 从 GitHub 安装

需要 Git 和 Python 3.11+。请在空目录中运行。

**macOS**
```sh
git clone --depth 1 --branch v0.2.0-beta.5 https://github.com/kunoyip-ops/codebuddy-baton.git && bash codebuddy-baton/install.sh
```

**Windows PowerShell**
```powershell
git clone --depth 1 --branch v0.2.0-beta.5 https://github.com/kunoyip-ops/codebuddy-baton.git
if ($LASTEXITCODE -eq 0) { & .\codebuddy-baton\install.ps1 }
```

### 从发布包安装

**macOS**
```sh
bash install.sh
```

**Windows PowerShell**
```powershell
.\install.ps1
```

## 第一次派单

> 用 CodeBuddy Baton 在名为 demo 的工作区新建会话，不调用工具，只回复 READY。

等价的 `cb_dispatch` 参数如下。此操作会向 CodeBuddy 发送提示词，可能消耗额度。

```json
{"workspace_name":"demo","new_session":true,"task":"Do not use tools. Reply only READY."}
```

配置工作区父目录后，首次派单会创建 demo。再次按名称派单会优先续接同目录的空闲会话。需要隔离上下文时传 `new_session: true`。已有项目用 `CB_BATON_ROOTS` 指定，先调用 `cb_list_workspaces` 获取 ID。

| 操作 | MCP 工具 |
| --- | --- |
| 检查配置与模型 | `cb_health`、`cb_list_models` |
| 创建或查找工作区 | `cb_create_workspace`、`cb_list_workspaces` |
| 查找本进程会话 | `cb_list_sessions` |
| 发送并等待 | `cb_dispatch` |
| 长任务 | `cb_send` → `cb_wait`，用 `cb_status` 查看状态、`cb_cancel` 取消 |
| 回看与排队 | `cb_read_session` 回看内存最近消息；显式 `session_id` 忙时 `cb_send`/`cb_dispatch` 带 `mode:"followup"` 进入每会话 16 条有界 FIFO；`cb_call` 白名单代理 `cb_list_runs`、`cb_session_activity`、`cb_update_queued`、`cb_rename_session`、`cb_rename_workspace` |

默认模型为 `deepseek-v4.1-flash`。新会话可传 `model` 和 `effort`（也可用 `reasoning_effort` 别名），任务文本可用 `message` 别名；别名同时给出且不一致会拒绝。实际可用性取决于 CLI、账号与模型。等待超时后用原 run_id 继续等待，避免重复派单。检查任务的 state 和 error，MCP 调用成功不等于任务成功。排队只在前一任务成功完成后继续，取消/失败/审批拒绝/关闭会丢弃队列；`steer` 不支持并明确拒绝。与 dsh-baton 的字段、行为差异和不支持项见[功能对齐说明](docs/parity.md)。

## 权限与运行边界

- `native` 模式下，CLI 发起审批时由你核对操作与参数，仅允许一次。手动配置默认 `reject`。工作目录白名单不能限制子进程的所有访问。请只在可信项目使用，详见[安全说明](SECURITY.md)。
- 保持 MCP 宿主运行。工作区可重新发现，未配置历史目录时，运行记录随进程退出丢失。取消任务不会回滚已经完成的操作。
- macOS arm64 已用 CodeBuddy Code 2.191.3 验证派单、续接和单次审批写入。Windows 原生审批仍需实机验收。其他 MCP 客户端未实测。

## 维护

更新后重启 Codex，调用 `cb_health`，确认 `version` 为 `0.2.0-beta.5`。使用静默项目模式时，再确认 `approval.channel = silent` 和 `approval.preauth.enabled = true`。

在发布包目录执行 `python3 scripts/install.py doctor`（Windows 使用 `py -3` 替代 `python3`）。更新时解压新版，执行 `python3 scripts/install.py update`。卸载运行 `bash uninstall.sh` 或 `.\uninstall.ps1`。保留项目与 CLI 登录数据。

[安装与维护](docs/install.md) · [配置项](docs/configuration.md) · [手动配置示例](examples/codex-config.toml) · [离线配置](examples/codex-config.mock.toml)

在 Git 源码仓库中可运行 `python3 -m unittest discover -s tests -v`。请勿在问题报告里粘贴令牌、账号配置或私有任务内容。

### 可选的跨进程恢复

将 `CB_BATON_HISTORY_DIR` 指向工作区之外的独立私有目录。用 `cb_list_sessions(include_history=true)` 查找历史会话，再显式传入 `session_id`。Baton 只保存必要元数据，实际恢复依赖 CLI 的 session/load 能力。[会话恢复说明](docs/history.md)

## 原地派单与效率统计

### Beta 5：静默原地修改

启用 `hybrid + silent + project` 后，Baton 会告诉 CodeBuddy 工作目录已定位，优先直接读取目标文件、精确修改唯一片段，再只读复核，不要求自行执行 Shell 测试。只读查询需写明绝对路径，避免用 `cd … && git status && ls` 开场。这些提示不扩大权限。

下面是 `cb_dispatch` 示例。把两处路径替换成同一个已授权的 Python 项目目录。`expected_cwd` 在派单前核对规范化路径，不创建目录、不授予访问权限。

```json
{
  "task": "将 pagination.py 中的分页上限从 2 改为 3，只修改对应片段，读回确认。",
  "cwd": "/abs/project",
  "expected_cwd": "/abs/project",
  "delivery": "in_place",
  "checks": [
    "builtin:python-syntax",
    "builtin:conflicts"
  ]
}
```

查看 `state` 和 `checks_ok`。这两项只检查 Python 语法和合并冲突标记，不能证明业务功能正常。使用 `cb_send` 时，把返回的 `run_id` 交给 `cb_wait`。

任务中止时，即使第一项操作已获批准，也要查看 `silent_rejection.reason` 中最近一次拒绝原因。例如，`ls_missing_path` 表示未指定目录，`whole_file_overwrite` 表示编辑会覆盖整个文件。看到 `retry: false` 时停止并核对已有改动，不自动重派。取消不会回滚。

通过 `cb_call` 调用 `cb_usage`、`cb_usage_report`、`cb_task_summary` 可查询效率统计（默认仅内存；配置历史目录后可跨进程查询终态摘要）。口径：

- 派单按保留的 run 统计；结果字符数是最终文本字符数（不是 token）；耗时按 `completed`/`cancelled`/`timed_out`/`failed` 分桶。
- 工具分类按调用 `kind`/`name`；审批只统计 `reason`/`decision`，不记录目标或参数。
- CLI usage 每个 run 只保留最新快照（`used`/`size` 与 `cost` 金额/币种），不跨 run 累计上下文快照，不推算账单节省比例；费用按币种分桶。
- 不保存提示词、结果正文、工具原文或凭证正文。完整说明见 [docs/efficiency.md](docs/efficiency.md)。

## 其他派单选项

- `interactive=true` 允许任务暂停提问。用 `cb_call` 调用 `cb_answer` 提交答案，不能代替权限审批。
- `checks` 指定外部验收命令时，任务成功后，每条命令都需要本人确认；silent 下拒绝执行。
- `team=true` 请求 CLI 以 swarm 模式启动，实际组队由 CLI 决定。
- `mode=interrupt` 在旧回合确认取消后续发，已执行的操作不会回滚。需要按顺序追加时使用 `followup`。
- 可选 [混合审批](docs/approval.md) 只自动放行符合规则的文档读取和新建；`CB_BATON_PREAUTH=project`（默认关闭，仅 hybrid 搭配 client 或 silent）可启用项目预授权（源码 Read/新建小 Write/唯一精确 Edit 与极小只读 ls/find/head，git 不自动放行）。[完整对照](docs/parity.md)

## 自动验收与节省核算

- 项目预授权下，派单可指定 `"checks":["builtin:python-syntax","builtin:json"]`，还可选 `builtin:toml`（TOML 语法）和 `builtin:conflicts`（合并冲突标记）。按文件类型选择，无匹配文件不算通过。只做静态检查，不运行项目代码，不等同于单元测试。不能混用外部命令。
- 在 MCP 环境中设置 `CB_BATON_HISTORY_DIR` 为工作区外的独立私有绝对路径，重启后可查终态运行摘要。默认不启用，不保存聊天正文。
- [效率统计与账单对照](docs/efficiency.md)：回传文本减少不等于账单节省。只有提供同验收条件的两组真实账单，才能比较净费用。

安装或更新时可传 `--history-dir "/absolute/private/history"`。用 `cb_call` 调用 `cb_usage_report`，传 `{"compact":true}` 获取短报告；可追加时间范围和项目或会话 ID。[查询示例](docs/efficiency.md#按时间查询)

**中断排查**：配置历史目录后，重启时用 `cb_call` 调用 `cb_recovery_report`。报告区分本进程活跃、其他进程占用、疑似中断和不可判定，不会自动重发。先检查已落盘改动和外部操作，再决定是否续接。[操作示例](docs/history.md#中断排查)
