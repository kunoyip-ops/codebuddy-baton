# CodeBuddy Baton

[简体中文](README.md) · **English**

Delegate work from Codex to the local CodeBuddy Code CLI and receive a compact result in the same conversation. Baton bridges MCP and ACP over stdio. It needs no desktop automation or persistent login terminal.

Beta 5: Silent project tasks now request direct reads, targeted edits and read-only review. Check `silent_rejection.reason` on denial. No automatic redispatch.

**v0.2.0-beta.5** · Python 3.11+ · [Source-Available License 1.0](LICENSE) · [Changelog](CHANGELOG.md)

For unattended use, install or update with `--approval hybrid --approval-channel silent --preauth project` and restart MCP. Only operations matching project rules are auto-approved. All other permission requests and manual checks are declined without prompts.

> Personal and internal business use is permitted, including commercial use of independent work products. External redistribution of Baton or derivatives must be free and include complete source. Sales, paid bundles and paid hosting require separate written permission. The previous release [v0.2.0-beta.1](https://github.com/kunoyip-ops/codebuddy-baton/blob/v0.2.0-beta.1/LICENSE) remains under Apache-2.0.

## Why CodeBuddy Baton?

A three-line fix can take several rounds of file searches, test runs and thousands of lines of logs. What you need is the cause, the change and the test result. Feeding every intermediate output back into Codex takes up context. Switching to CodeBuddy by hand means copying instructions and results between apps.

Baton lets Codex plan and review while CodeBuddy executes in a separate session. Stay in the original conversation to check progress, approve actions and collect results.

**How much quota could you save?** Suppose a task would put 20,000 tokens of intermediate output into Codex. If dispatch, status updates and results take 2,000 tokens with Baton, that part of the exchange shrinks by 18,000 tokens (90%). This is an illustrative calculation, not a measured reduction in account usage. Codex still spends tokens on planning and review, and CodeBuddy uses its own quota. Start with tasks that produce long logs and short answers. For a quick question, direct execution usually costs less.

## Install with an agent (copy this prompt)

```text
Please fetch v0.2.0-beta.5 from https://github.com/kunoyip-ops/codebuddy-baton, check local prerequisites, run the installer for my OS to register CodeBuddy Baton with Codex, preserve my existing configuration and approval settings, pause for me to handle any sign-in or authorization, then run doctor and report the results.
```

## Quick start

1. Extract a release and open a terminal in its root. Install Python 3.11+, Codex and the standalone [CodeBuddy Code CLI](https://www.codebuddy.cn/docs/cli/installation) with ACP support. Run `codebuddy`, sign in yourself and exit the CLI.
2. Review the [installer notes](docs/install.md) and run the command for your platform. The installer registers the server in your Codex configuration.
3. Restart Codex and ask it to call `cb_health` and `cb_list_workspaces`. A handshake checks protocol support. Send a real task to verify login and quota.

### Install from GitHub

Requires Git and Python 3.11+. Run in an empty directory.

**macOS**
```sh
git clone --depth 1 --branch v0.2.0-beta.5 https://github.com/kunoyip-ops/codebuddy-baton.git && bash codebuddy-baton/install.sh
```

**Windows PowerShell**
```powershell
git clone --depth 1 --branch v0.2.0-beta.5 https://github.com/kunoyip-ops/codebuddy-baton.git
if ($LASTEXITCODE -eq 0) { & .\codebuddy-baton\install.ps1 }
```

### Install from a release archive

**macOS**
```sh
bash install.sh
```

**Windows PowerShell**
```powershell
.\install.ps1
```

## First task

> Use CodeBuddy Baton to start a new session in workspace demo. Use no tools. Reply only READY.

Equivalent arguments for `cb_dispatch` follow. A real prompt goes to CodeBuddy and may consume credits.

```json
{"workspace_name":"demo","new_session":true,"task":"Do not use tools. Reply only READY."}
```

With a workspace home configured, the first request creates demo. Subsequent requests by name prefer an idle session in the same directory. Pass `new_session: true` to isolate context. Allow existing projects through `CB_BATON_ROOTS` and find their IDs with `cb_list_workspaces`.

| Action | MCP tools |
| --- | --- |
| Check configuration and models | `cb_health`, `cb_list_models` |
| Create or discover workspaces | `cb_create_workspace`, `cb_list_workspaces` |
| Find sessions in this process | `cb_list_sessions` |
| Send and wait | `cb_dispatch` |
| Longer jobs | `cb_send` → `cb_wait`, inspect with `cb_status`, cancel with `cb_cancel` |

The default model is `deepseek-v4.1-flash`. A new session can specify `model` and `effort`. Availability depends on your CLI, account and model. After a wait timeout, reuse the run_id to wait again. Check state and error before assuming success.

## Permissions and lifecycle

- In `native` mode, review each permission request the CLI forwards and allow it once if appropriate. Manual configuration defaults to `reject`. Working directory restrictions do not sandbox child processes. Only use trusted projects. Read the [security notes](SECURITY.md).
- Keep the MCP host running. Workspaces can be rediscovered. Run summaries survive restarts only with a configured history directory. Cancellation cannot undo completed actions.
- Dispatch, continuation and one-time approval for file writes were tested on macOS arm64 with CodeBuddy Code 2.191.3. Windows native dialogs still need hands-on verification. Other MCP clients have not been tested.

## Maintenance

After updating, restart Codex and call `cb_health`. Check that `version` is `0.2.0-beta.5`. For silent project mode, also verify `approval.channel = silent` and `approval.preauth.enabled = true`.

From the release directory run `python3 scripts/install.py doctor` (use `py -3` instead of `python3` on Windows). Extract a newer release and run `python3 scripts/install.py update` to upgrade. Run `bash uninstall.sh` or `.\uninstall.ps1` to uninstall. Keep your projects and CLI login data.

[Manual configuration](examples/codex-config.toml) · [Offline example](examples/codex-config.mock.toml) · [Environment variables in Chinese](docs/configuration.md)

From a Git checkout, run the offline suite with `python3 -m unittest discover -s tests -v`. Remove credentials, account configuration and private prompts from bug reports.

### Optional session recovery

Set `CB_BATON_HISTORY_DIR` to a dedicated private directory outside workspaces. Use `cb_list_sessions(include_history=true)` and explicitly pass a previous `session_id`. Baton records metadata only. Recovery depends on CLI support for session/load. [Recovery details in Chinese](docs/history.md)

## Local session controls

Use `message` and `reasoning_effort` as aliases for `task` and `effort`. With an explicit `session_id`, set `mode: "followup"` to queue up to 16 messages in order. Failure or cancellation of the active turn clears pending work. In-flight steering is unsupported.

Use `cb_read_session` for recent in-memory messages and `cb_list_sessions` with `query` to search. Through `cb_call`, list runs, inspect activity, edit or remove queued messages, and change display titles. Titles are in memory by default; enable history and `CB_BATON_PERSIST_TITLES=1` to persist explicit titles. See [the comparison in Chinese](docs/parity.md).

Optional `hybrid` approval allows eligible document reads and small new document writes. Other requests require review or are declined in silent mode. An explicit opt-in `CB_BATON_PREAUTH=project` (default off; `hybrid` with `client` or `silent`) adds project pre-authorization for source reads/small new writes/unique precise edits and a tiny read-only `ls`/`find`/`head` grammar; `git` is never auto-approved. See [approval details](docs/approval.md).

## In-place dispatch and efficiency stats

### Beta 5: silent in-place edits

With `hybrid + silent + project`, Baton tells CodeBuddy that the working directory is already set. It recommends reading the target directly, editing a unique fragment and reviewing the result without running shell tests. Read-only queries need explicit absolute paths. Avoid chained commands such as `cd … && git status && ls`. Guidance does not grant additional permissions.

Example for `cb_dispatch`: replace both paths with the same authorized Python project directory. `expected_cwd` checks the normalized path before dispatch. It never creates directories or grants access.

```json
{
  "task": "In pagination.py, change the page limit from 2 to 3. Edit only that fragment and read it back.",
  "cwd": "/abs/project",
  "expected_cwd": "/abs/project",
  "delivery": "in_place",
  "checks": [
    "builtin:python-syntax",
    "builtin:conflicts"
  ]
}
```

Check `state` and `checks_ok`. The two checks cover Python syntax and merge markers, not application behavior. With `cb_send`, pass the returned `run_id` to `cb_wait`.

If a task stops, inspect `silent_rejection.reason` for the latest denial, even if an earlier tool was approved. For example, `ls_missing_path` means the directory was omitted; `whole_file_overwrite` means the edit would replace the entire file. With `retry: false`, stop and review existing changes. Cancellation does not roll them back.

Efficiency stats are available through `cb_call` as `cb_usage`, `cb_usage_report`, and `cb_task_summary` (read-only; memory by default, with optional persistent run summaries). Definitions:

- Dispatches cover retained runs; result chars counts final text characters (not tokens); durations are bucketed by `completed`/`cancelled`/`timed_out`/`failed`.
- Tool categories use tool `kind`/`name`; approvals keep only `reason`/`decision`, never targets or parameters.
- Each run keeps only its latest CLI usage snapshot (`used`/`size` and `cost` amount/currency); context snapshots are never accumulated across runs, and no billing savings are inferred; costs are bucketed by currency.
- Prompts, result bodies, raw tool payloads, and credentials are never stored in stats. See [docs/efficiency.md](docs/efficiency.md) for details.

## Other dispatch options

- With `interactive=true`, answer a pending question via `cb_call` → `cb_answer`. Answers never grant permissions.
- External `checks` run after success. Each command requires explicit human approval and is declined in silent mode.
- `team=true` requests swarm mode. The CLI decides whether to create teammates.
- `mode=interrupt` sends a replacement after confirmed cancellation. It cannot undo completed actions. Use `followup` to queue instead.

## Unattended checks and cost comparison

- With project preauthorization, select static checks by file type, e.g. `"checks":["builtin:python-syntax","builtin:json"]`. Also available: `builtin:toml` (TOML syntax) and `builtin:conflicts` (merge markers). No matching files means no pass. These checks do not run project code or replace tests. Do not mix them with external commands.
- Set `CB_BATON_HISTORY_DIR` to a private absolute path outside workspaces to retain terminal run summaries across restarts. Off by default; no chat bodies are saved.
- Compare actual charges using `python3 -m cb_baton.compare_costs` with matched billing data on stdin. Smaller replies do not establish billing savings. See [the format](docs/efficiency.md).

Pass `--history-dir "/absolute/private/history"` on install or update. For a short report, call `cb_usage_report` via `cb_call` with `{"compact":true}`. Optionally filter by `workspace_id` or `session_id` and timezone-aware `since` (inclusive) and `until` (exclusive) completion times. Use `--no-history` to stop recording without deleting stored data.

**Recovery:** With history enabled, use `cb_call` with `{"name":"cb_recovery_report","arguments":{"limit":5}}` after a restart. The report distinguishes local activity, another process holding a lock, suspected interruptions and indeterminate sessions. Check prior changes and external effects before explicitly continuing with `session_id` and `expected_cwd`. Nothing is replayed automatically.
