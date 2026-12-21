# Changelog

## 0.2.0-beta.5 — 静默派单修复 / Silent dispatch fixes

### 中文

- 仅在 hybrid + silent + project 下，首轮及续答提示 CodeBuddy 使用已定位的工作目录，优先直接读取和精确编辑，避免链式命令；只读查询需明确绝对路径。
- 静默就地交付不再要求执行 Shell 自测。仍可显式选择内置静态检查，不等同于运行单元测试。
- 结果新增 `silent_rejection`，显示最近一次静默拒绝原因及 `retry: false`。不扩大授权，不自动重派，提示不能保证模型遵循。
- 升级：解压后运行 `python3 scripts/install.py update`，重启 Codex。源码直连用户更新至本标签后重启。

### English

- With hybrid + silent + project, initial and follow-up prompts favor direct reads and targeted edits in the assigned directory. Avoid chained commands and use explicit absolute paths for read-only queries.
- Silent in-place delivery no longer asks for shell self-tests. Optional built-in static checks are not unit tests.
- The new `silent_rejection` field reports the latest silent denial and `retry: false`. No expanded permissions or automatic redispatch. Guidance cannot guarantee model compliance.
- Extract and run `python3 scripts/install.py update`, then restart Codex. For source-based setups, update to this tag and restart.

## 0.2.0-beta.4 — 静态验收与历史恢复 / Static checks and recovery

### 中文

- 静默验收：项目预授权下可选 Python、JSON、TOML 语法及 Git 冲突标记检查。不执行项目代码，不替代单元测试；外部命令仍需审批。缺少安全目录访问能力时拒绝检查。
- 历史与恢复：可选 SQLite 终态摘要、跨进程锁、中断排查和显式标题持久化。不会自动重放任务。历史默认关闭，标题另需 CB_BATON_PERSIST_TITLES=1。
- 精简报告：按时间、会话或工作区筛选，区分回传量、显式回合用量和费用快照。未上报不算零，节省金额需匹配账单。委派事件不代表已成功组队。
- 升级：解压后运行 `python3 scripts/install.py update`，重启 Codex。可用 `--history-dir` 指定工作区之外的私有绝对路径。无需 Docker 或 Apple Container，实验性容器执行未开放。

### English

- Opt-in project checks for Python, JSON, TOML and merge markers. No project code runs. These require safe directory access and do not replace tests or authorize external commands.
- Optional SQLite summaries, cross-process locks and interruption reports; no automatic replay. Persist explicit titles separately with CB_BATON_PERSIST_TITLES=1 and history enabled.
- Filter compact reports by time, session or workspace. Missing turn usage is not zero. Delivery size and cost snapshots are not verified savings. Delegation signals do not prove team creation.
- Extract the archive, run `python3 scripts/install.py update`, then restart Codex. Optionally pass `--history-dir` with a private absolute path outside workspaces. No container runtime required; experimental runners are not enabled.

## 0.2.0-beta.3 — 静默审批与原地派单 / Silent approvals and in-place dispatch

### 中文

- **静默审批**：可选 `silent` 渠道，不显示系统弹窗或 MCP 审批表单。未命中预授权的请求直接拒绝，需要人工批准的 `checks` 不执行。
- **项目预授权**：支持项目内符合规则的源码读取、小文件新建、精确编辑和受限只读目录查询。修复较长写入参数误判及升级时预授权配置丢失的问题。Git 操作不自动批准。
- **原地派单**：`delivery: "in_place"` 要求精简回传；`expected_cwd` 在派单前校验工作目录。
- **用量统计**：通过 `cb_call` 查询 `cb_usage`、`cb_usage_report` 和 `cb_task_summary`。数据仅保留在当前进程，不能直接推算节省的费用。

升级：解压新版，在包内运行 `python3 scripts/install.py update`（Windows 使用 `py -3`）。如需静默项目预授权，追加 `--approval hybrid --approval-channel silent --preauth project`，然后重启 Codex。项目预授权默认关闭。

### English

- **Silent approvals:** the optional `silent` channel declines requests outside the active rules without native dialogs or MCP forms. Checks requiring manual approval do not run.
- **Project preauthorization:** opt in to eligible source reads, small new files, precise edits and restricted read-only directory queries. Fixed false rejections of longer write requests and lost settings on upgrade. Git operations are never auto-approved.
- **In-place dispatch:** use `delivery: "in_place"` for concise results and `expected_cwd` to verify the working directory before dispatch.
- **Usage reports:** access `cb_usage`, `cb_usage_report` and `cb_task_summary` via `cb_call`. In-memory snapshots do not measure billing savings.

Upgrade from the extracted package with `python3 scripts/install.py update` (Windows: `py -3`). For silent project preauthorization, append `--approval hybrid --approval-channel silent --preauth project`, then restart Codex. Project preauthorization is off by default.

## 0.2.0-beta.2 — CodeBuddy Baton Source-Available License 1.0

- Add optional hybrid document approval, interactive questions, user-approved checks, swarm requests and cancellation-confirmed interruption.

- Align with dsh-baton scheduling/readback without adding non-ACP capabilities: `task`/`message` and `effort`/`reasoning_effort` aliases with conflict rejection, bounded per-session FIFO `mode=followup` queue (edit/remove, cancel, wait, status) that stops on failure/cancel/approval rejection/shutdown and never reuses approvals, explicit `steer_unsupported`, memory-only `cb_read_session`, `list_sessions` query/title, memory display titles for sessions/workspaces, and whitelist-only `cb_call` proxy to `cb_list_runs`/`cb_session_activity`/`cb_update_queued`/`cb_rename_session`/`cb_rename_workspace`. See `docs/parity.md`.
- Adopt CodeBuddy Baton Source-Available License 1.0 for this revision and subsequent distributions carrying it. Earlier Apache-2.0 grants remain unchanged.

## 0.2.0-beta.1 — Apache-2.0

- Dispatch and track CodeBuddy ACP sessions from a stdio MCP host.
- Discover workspaces, create project folders and reuse idle sessions.
- Select models and reasoning effort for new sessions.
- Review individual CLI permission requests in a native dialog.
- Install, diagnose, update and uninstall local Codex integration.
- Include Chinese and English guides, offline tests and source release packaging.
