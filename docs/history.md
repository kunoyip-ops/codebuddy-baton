# 跨 MCP 进程会话历史

本功能用于让**显式传入 `session_id`** 的历史会话在新 MCP 进程启动后仍可恢复。默认关闭；只有显式设置 `CB_BATON_HISTORY_DIR` 时才启用，不读取本机配置、凭据或外部状态。

## 配置

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `CB_BATON_HISTORY_DIR` | 未配置（关闭） | 绝对路径的独立可信状态目录。不得与 `CB_BATON_ROOTS` 或 `CB_BATON_WORKSPACE_HOME` 重叠（相同、父目录或子目录均拒绝），不得是符号链接/junction 或普通文件。目录可以预先存在；若不存在且父目录存在，会在首次需要状态时以私有权限创建。无效配置只禁用历史功能并在 `cb_health.history`/`cb_list_sessions.history_error` 中报告，不影响原有发送与审批。 |

状态目录独立于项目工作区；服务不会把任务、提示词、模型回复、工具参数、审批内容、错误原文或凭证写入历史。

## 保存内容与上限

状态文件为 `sessions.json`（JSON，UTF-8，原子替换写入），每个会话条目仅包含以下最小字段：

```json
{
  "session_id": "mock_sess_xxx",
  "cwd": "/absolute/project/path",
  "model": "deepseek-v4.1-flash",
  "effort": null,
  "last_state": "completed"
}
```

- 不保存 `task`、`final_text`、`progress_text`、工具调用、审批、错误消息、run_id 或任何令牌/凭证。
- 最多保留 **200** 个会话（按最近更新排序淘汰最旧条目）；状态文件最大 **256 KiB**；读取时会过滤字段不合法、`cwd` 非绝对路径或状态非法的条目。
- 记录时机：run 开始执行（进入运行/等待审批）、完成/失败/取消/超时；以及历史恢复后继续运行时的状态变化。`mode=followup` 排队中的消息、内存 transcript 与显示标题不会写入历史。
- 写入通过状态目录内的跨进程锁文件串行化，并使用同目录临时文件 + `fsync` + `os.replace` 原子提交，避免多进程丢更新或读到半写文件。

## 列出历史

`cb_list_sessions` 新增可选参数 `include_history: boolean`（默认 `false`，保持旧响应不变）：

```json
{"include_history": true}
```

- 默认返回仍为 `{sessions: [...]}`（本进程内存会话）。
- `include_history=true` 时：
  - `sessions`：本进程会话 + 不在本进程内存中的历史会话（历史行带 `historical: true`、`source: "history"`；内存行带 `model`/`effort`/`last_state` 等扩展字段）。
  - `history`：状态目录中的历史元数据列表（含 `session_id`、`workspace_id`、`cwd`、`model`、`effort`、`last_state` 等；不包含任何对话内容）。
  - `history_enabled`、`history_dir`、`history_error`（如有）。
- 仍支持 `workspace_id`、`cwd`、`limit` 过滤；越界或未知历史的 `workspace_id` 为 `null`（无法过滤命中当前工作区时仍可作为元数据查看，但恢复会被拒绝）。

## 显式续接与恢复规则

只有 `cb_send` / `cb_dispatch` 传入 `session_id` 且该会话不在本进程内存中时，才尝试从历史恢复：

1. 读取历史条目；不存在则返回 `session_not_found`。
2. **原 `cwd` 必须仍能通过当前白名单校验**（真实路径仍在 `CB_BATON_ROOTS` 或已注册/可发现的工作区内，且仍是目录、未被替换为符号链接/越界路径）。否则按具体原因返回 `root_not_allowed`、`cwd_not_directory`、`cwd_must_be_absolute` 等明确错误，不扩大白名单、不回退到其他目录。
3. **模型与强度沿用历史会话固定值**：未传 `model`/`effort` 时继承历史值；传入不同值返回 `session_model_mismatch` / `session_effort_mismatch`；当前显式配置与历史值冲突时返回 `model_config_conflict` / `effort_config_conflict`；不可用模型/强度返回 `model_unavailable` / `effort_unavailable`。
4. **跨进程占用保护**：每个会话在拥有它的 MCP 进程存活期间持有独立锁文件。其他进程尝试恢复同一会话时返回 `session_busy`（禁止抢占），不会关闭、重置或改写对方会话。拥有进程退出后锁自动释放。
5. 启动 ACP 子进程并 `initialize`，**只有后端声明 `loadSession` 才继续**；否则返回 `session_resume_unsupported` 并清理子进程。
6. 调用 ACP `session/load`；失败按原因返回 `authentication_required`、`model_unavailable`、`acp_error` 等明确错误（消息带“恢复历史会话失败”），并关闭子进程、释放本次恢复锁；不允许会话残留或占位。
7. 恢复成功后才为**本次显式传入的任务**启动 run；**不会自动重发历史任务**（历史中也没有任务内容）。若恢复失败，不发送任何 prompt，原 ACP 会话状态不被改写。

## 健康诊断与错误码

- `cb_health.history`：`enabled`、`configured`、`dir`、`error`、`max_sessions`。
- 相关错误码：`session_not_found`、`history_unavailable`、`root_not_allowed`、`cwd_not_directory`、`session_busy`、`session_resume_unsupported`、`session_model_mismatch`、`session_effort_mismatch`、`model_config_conflict`、`effort_config_conflict`、`authentication_required`、`model_unavailable`、`acp_error`。

## 离线验证

不联网、不调用真实模型/CLI：

```sh
python3 -m unittest tests.test_mcp_mock.HistoryTests -v
python3 -m unittest discover -s tests -v
```

测试覆盖：默认关闭；跨 MCP 进程重启后列出与显式恢复；最小元数据与无内容/凭证泄漏；不同白名单根目录拒绝；cwd 删除拒绝；模型/强度冲突拒绝且不自动重发；忙碌会话跨进程抢占拒绝；后端不支持 `loadSession` 与 `session/load` 失败清理；历史目录配置校验；限量淘汰与多进程并发写入不丢更新。
