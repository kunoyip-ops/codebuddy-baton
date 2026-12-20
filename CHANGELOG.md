# Changelog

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
