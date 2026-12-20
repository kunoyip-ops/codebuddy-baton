# CodeBuddy Baton

[简体中文](README.md) · **English**

Delegate work from Codex to the local CodeBuddy Code CLI and receive a compact result in the same conversation. Baton bridges MCP and ACP over stdio. It needs no desktop automation or persistent login terminal.

**v0.2.0-beta.3** · Python 3.11+ · [Source-Available License 1.0](LICENSE) · [Changelog](CHANGELOG.md)

For unattended use, install or update with `--approval hybrid --approval-channel silent --preauth project` and restart MCP. Only operations matching project rules are auto-approved. All other permission requests and manual checks are declined without prompts.

> Personal and internal business use is permitted, including commercial use of independent work products. External redistribution of Baton or derivatives must be free and include complete source. Sales, paid bundles and paid hosting require separate written permission. The previous release [v0.2.0-beta.1](https://github.com/kunoyip-ops/codebuddy-baton/blob/v0.2.0-beta.1/LICENSE) remains under Apache-2.0.

## Why CodeBuddy Baton?

A three-line fix can take several rounds of file searches, test runs and thousands of lines of logs. What you need is the cause, the change and the test result. Feeding every intermediate output back into Codex takes up context. Switching to CodeBuddy by hand means copying instructions and results between apps.

Baton lets Codex plan and review while CodeBuddy executes in a separate session. Stay in the original conversation to check progress, approve actions and collect results.

**How much quota could you save?** Suppose a task would put 20,000 tokens of intermediate output into Codex. If dispatch, status updates and results take 2,000 tokens with Baton, that part of the exchange shrinks by 18,000 tokens (90%). This is an illustrative calculation, not a measured reduction in account usage. Codex still spends tokens on planning and review, and CodeBuddy uses its own quota. Start with tasks that produce long logs and short answers. For a quick question, direct execution usually costs less.

## Install with an agent (copy this prompt)

```text
Please fetch v0.2.0-beta.3 from https://github.com/kunoyip-ops/codebuddy-baton, check local prerequisites, run the installer for my OS to register CodeBuddy Baton with Codex, preserve my existing configuration and approval settings, pause for me to handle any sign-in or authorization, then run doctor and report the results.
```

## Quick start

1. Extract a release and open a terminal in its root. Install Python 3.11+, Codex and the standalone [CodeBuddy Code CLI](https://www.codebuddy.cn/docs/cli/installation) with ACP support. Run `codebuddy`, sign in yourself and exit the CLI.
2. Review the [installer notes](docs/install.md) and run the command for your platform. The installer registers the server in your Codex configuration.
3. Restart Codex and ask it to call `cb_health` and `cb_list_workspaces`. A handshake checks protocol support. Send a real task to verify login and quota.

### Install from GitHub

Requires Git and Python 3.11+. Run in an empty directory.

**macOS**
```sh
git clone --depth 1 --branch v0.2.0-beta.3 https://github.com/kunoyip-ops/codebuddy-baton.git && bash codebuddy-baton/install.sh
```

**Windows PowerShell**
```powershell
git clone --depth 1 --branch v0.2.0-beta.3 https://github.com/kunoyip-ops/codebuddy-baton.git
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
- Keep the MCP host running. Workspaces can be rediscovered. In-memory sessions and run records disappear when the server exits. Cancellation cannot undo completed actions.
- Dispatch, continuation and one-time approval for file writes were tested on macOS arm64 with CodeBuddy Code 2.191.3. Windows native dialogs still need hands-on verification. Other MCP clients have not been tested.

## Maintenance

From the release directory run `python3 scripts/install.py doctor` (use `py -3` instead of `python3` on Windows). Extract a newer release and run `python3 scripts/install.py update` to upgrade. Run `bash uninstall.sh` or `.\uninstall.ps1` to uninstall. Keep your projects and CLI login data.

[Manual configuration](examples/codex-config.toml) · [Offline example](examples/codex-config.mock.toml) · [Environment variables in Chinese](docs/configuration.md)

From a Git checkout, run the offline suite with `python3 -m unittest discover -s tests -v`. Remove credentials, account configuration and private prompts from bug reports.

### Optional session recovery

Set `CB_BATON_HISTORY_DIR` to a dedicated private directory outside workspaces. Use `cb_list_sessions(include_history=true)` and explicitly pass a previous `session_id`. Baton records metadata only. Recovery depends on CLI support for session/load. [Recovery details in Chinese](docs/history.md)

## Local session controls

Use `message` and `reasoning_effort` as aliases for `task` and `effort`. With an explicit `session_id`, set `mode: "followup"` to queue up to 16 messages in order. Failure or cancellation of the active turn clears pending work. In-flight steering is unsupported.

Use `cb_read_session` for recent in-memory messages and `cb_list_sessions` with `query` to search. Through `cb_call`, list runs, inspect activity, edit or remove queued messages, and change display titles for the current process. See [the comparison in Chinese](docs/parity.md).

Optional `hybrid` approval allows eligible document reads and small new document writes. Other requests require review or are declined in silent mode. An explicit opt-in `CB_BATON_PREAUTH=project` (default off; `hybrid` with `client` or `silent`) adds project pre-authorization for source reads/small new writes/unique precise edits and a tiny read-only `ls`/`find`/`head` grammar; `git` is never auto-approved. See [approval details](docs/approval.md).

## In-place dispatch and efficiency stats

To make CodeBuddy edit and test directly in the current project directory, explicitly pass `delivery:"in_place"`. `expected_cwd` is only an exact normalized-path assertion: it never widens scope or creates directories, and mismatches are rejected before dispatch:

```json
{"task":"Fix the parser bug and run the relevant tests","cwd":"/abs/project","delivery":"in_place","expected_cwd":"/abs/project"}
```

`in_place` appends a delivery contract: modify and test only in the current cwd, reply only with changes/evidence/blockers; stop on rejection or blockage without retrying or bypassing approval, and do not return full source. Omit it for the unchanged default behavior. With `cb_send`, use the returned `run_id` with `cb_wait`.

Efficiency stats are available through `cb_call` as `cb_usage`, `cb_usage_report`, and `cb_task_summary` (read-only, in-process memory only, nothing persisted). Definitions:

- Dispatches cover runs retained in memory; result chars counts final text characters (not tokens); durations are bucketed by `completed`/`cancelled`/`timed_out`/`failed`.
- Tool categories use tool `kind`/`name`; approvals keep only `reason`/`decision`, never targets or parameters.
- Each run keeps only its latest CLI usage snapshot (`used`/`size` and `cost` amount/currency); context snapshots are never accumulated across runs, and no savings ratio is computed or claimed; costs are bucketed by currency.
- Prompts, result bodies, raw tool payloads, and credentials are never stored in stats. See [docs/efficiency.md](docs/efficiency.md) for details.

## Beta 2 controls

- With `interactive=true`, answer a pending question via `cb_call` → `cb_answer`. Answers never grant permissions.
- `checks` runs allowed checks after success. Each command requires explicit human approval and is declined in silent mode.
- `team=true` requests swarm mode. The CLI decides whether to create teammates.
- `mode=interrupt` sends a replacement after confirmed cancellation. It cannot undo completed actions. Use `followup` to queue instead.
