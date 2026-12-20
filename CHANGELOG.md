# Changelog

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
