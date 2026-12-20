# 与 dsh-baton 的功能对齐说明

对照基准：本机安装的 `dsh-baton` **0.6.19**（工具名、描述与 host 插件行为）。
CodeBuddy Baton 仍是 CodeBuddy ACP 的 stdio MCP 桥，不具备 DeepSeek Harness host 插件、会话日志或 ACP 以外的能力；本文明确区分“已对齐”“语义不同”和“不支持”，不为对齐而伪造 ACP 没有的能力。

## 1. 能力对照总表

| 能力 | dsh-baton 0.6.19 | CodeBuddy Baton | 对齐程度 |
|---|---|---|---|
| 发送消息 | `dsh_send {message}` | `cb_send` / `cb_dispatch` 同时接受 `task` 与 `message` | 已对齐（旧 `task` 保留） |
| 思考强度字段 | `reasoning_effort` | `effort` 与 `reasoning_effort` 均可，冲突拒绝 | 已对齐并兼容旧字段 |
| 派单后等待 | `dsh_wait` / 分块等待 | 保留 `cb_dispatch`（`wait_timeout_s`）与 `cb_wait` | 旧接口兼容，等待粒度不同 |
| 忙会话 `followup` | 交给 Harness 会话原生收件箱 | 显式 `session_id` 忙时进入桥内每会话有界 FIFO | 语义对齐，存储与上限不同 |
| `steer` | Harness 支持插入运行中回合 | **不支持**，`mode=steer` 与 `update_queued action=steer` 均返回 `steer_unsupported`；提示改用 `mode=interrupt`（显式忙会话、取消确认后发新消息且不回滚）或 `followup`/等空闲 | 明确拒绝，不伪造 |
| 修改排队消息 | `dsh_update_queued`：`edit` / `remove` / `steer` | `edit` / `remove`；`steer` 明确拒绝 | 部分支持 |
| 取消 | 停止会话内回合、子代理、后台作业、提醒并清收件箱 | 停止当前 ACP 回合并放弃桥内排队项；排队项可单独取消 | 桥内等价，范围更小 |
| 读取会话消息 | `dsh_read_session` 读 Harness 持久会话日志 | `cb_read_session` 读**本进程内存**记录 | 字段近似，来源与持久性不同 |
| 列出会话 | `dsh_list_sessions {cwd,query,limit,...}` | `cb_list_sessions` 新增 `query`，保留旧过滤 | 已对齐查询语义（title 可选持久化） |
| 列出 runs | `dsh_list_runs`（持久最近 100 条） | `cb_list_runs`（可选 SQLite 终态摘要） | 历史不含正文 |
| 会话活动 | `dsh_session_activity`（回合/子代理/后台作业/提醒） | `cb_session_activity`（仅桥内活动 run、队列、待审批、子进程） | 仅桥可见子集 |
| 重命名会话/工作区 | 写入 Harness 状态 | `cb_rename_session` / `cb_rename_workspace` 默认内存，可选本地持久化 | 不改 ACP 或路径 |
| 代理调用 | `dsh_call` 可调用任意 dsh-baton 工具 | `cb_call` 只代理 10 个白名单工具（含 `cb_answer`）；未知名返回目录 | 精简白名单，不执行任意命令 |
| 审批 | Harness 审批/问答 | 保留 `reject` / `native` / `hybrid` 与 `elicitation`；新增 `CB_BATON_APPROVAL_CHANNEL=client`（默认旧 `auto`）：hybrid/native 人工确认只走关联活跃 `cb_dispatch`/`cb_wait` 的 MCP form elicitation，绝不弹系统框，异步审批有界等待该 run 的 `cb_wait` 接管，低风险文档仍自动放行，command/跨目录仍本人确认，无能力/拒绝/超时/取消/过期 fail closed；新增默认关闭的 `CB_BATON_PREAUTH=project`（需 hybrid 搭配 client 或 silent）方案D项目预授权：严格匹配当前请求的 toolName/rawInput 后自动单次放行 cwd 内非敏感源码 Read/新建小 Write/唯一精确 Edit 和极小严格只读 ls/find/head 组合，git 不自动批准，未授权请求由 client 表单确认或 silent 直接拒绝；无模型可调用审批工具；`cb_answer` 不能代审批 | 原安全模型不变，新增纯客户端人工渠道与显式 opt-in 预授权 |
| `checks` | 运行后自动跑项目检查命令 | `cb_send`/`cb_dispatch` 的 `checks` 接入 `cb_baton.checks` 固定白名单；仅任务成功后执行，每条命令单独原生人工确认（展示命令、cwd 与执行项目任意代码风险），reject 模式不执行，失败/未授权状态明确，取消清理进程树 | 语义近似，安全确认更严格 |
| `team` | Harness Agent Teams 会话开关 | `team=true` 仅对**新建** ACP 会话追加官方 `--swarm --subagent-permission-mode default`；禁止同一会话混用 team/非 team；返回仅说明“已请求”，不保证实际组队或拆分任务 | 仅请求，不承诺结果 |
| 结构化问答 | Harness `ask_user_question` / `dsh_answer` | 显式 `interactive=true` 才启用受限 `baton-question` JSON 约定，转为 `needs_input`；`cb_wait`/`cb_status` 返回当前问题；`cb_answer` 只提交当前问题选项或文字并在同一会话继续；限制大小与轮次，过期/取消/串单拒绝 | 协议不同，显式 opt-in |
| 忙时 interrupt | 无完全等价；Harness 有 stop/steer | `mode=interrupt` 仅允许显式 `session_id` 且会话运行中、无待审批/待回答/待检查/已排队时请求；发 `session/cancel`，必须确认原 prompt `stopReason=cancelled` 且同会话进程仍可用才续发新消息；超时/正常完成/关闭/竞争取消均不发送；不回滚已发生操作 | 新增桥内 fail-closed 语义 |

## 2. 发送别名与冲突规则

`cb_send` 与 `cb_dispatch` 新增以下参数，旧调用方式完全保留：

- 任务文本：`task` 与 `message` 二选一；两者同时提供且值完全相等时接受，否则 `conflicting_inputs`；两者都缺或为空时 `invalid_params` / `invalid_task`。
- 思考强度：`effort` 与 `reasoning_effort` 二选一；规范化后同时提供且不同则 `effort_conflict`；相同则接受；格式非法为 `invalid_effort`。旧会话仍固定其原 `model`/`effort`，不匹配时沿用 `session_model_mismatch` / `session_effort_mismatch`。
- `mode`：只接受 `followup`、`interrupt`、`steer` 或省略。`steer` 在任何情况下都返回 `steer_unsupported`（并提示 `mode=interrupt`/`followup` 替代），且在创建会话或排队前就失败，不改变状态。
- `team`、`checks`、`interactive`：见第 5–7 节；参数类型非法在创建会话或排队前失败。
- `mode=interrupt`：必须显式 `session_id`，具体条件与确认规则见第 8 节。
- `cb_dispatch` 的 `mode=followup` 同样生效：排入队列后客户端继续等待；`wait_timeout_s` 到期只返回 `state:"queued"` 与 `wait_timed_out:true`，任务仍可凭 `run_id` 用 `cb_wait` 等待。它不会重复发送消息。

## 3. 有界 FIFO 队列

### 3.1 入队条件与顺序

- 只有在**显式 `session_id`** 且该会话存在活跃 run（`running` / `waiting_approval` 等未终态）时，`mode=followup` 才排队。空闲会话直接执行，行为与普通 `cb_send` 相同。
- 不传 `mode` 时保持旧行为：忙会话返回 `session_busy`，不自动排队。
- 每会话最多 **16 条排队消息**（不含正在运行的 1 条）。第 17 条返回 `queue_full`，不创建 run。
- FIFO 严格按入队顺序执行；队列项入队时创建独立 run（`state:"queued"`），但不占用 `session.active_run`、不启动计时器、不记录会话消息。
- 入队前仍执行与原 `session_id` 发送相同的校验：会话必须存在或可恢复、`cwd` 在工作区白名单内且与原会话一致、`workspace_id` 归属一致、`model`/`effort` 不冲突、`new_session=true` 仍与 `session_id` 冲突。

### 3.2 继续与停止规则（fail-closed）

- 当前 run 只有以 `state:"completed"` 干净结束时，才自动启动队首。`end_turn` 的完成判定不变。
- 当前 run 为 `failed`、`cancelled`、`timed_out`、审批被拒绝（`approval_required`）、`refusal`、`incomplete`、未知 `stopReason`、启动队列失败，或服务关闭 / ACP 子进程关闭时：**所有剩余排队项立即标记为 `cancelled`，错误码 `queue_cancelled`（关闭时为 `server_shutdown`），不会执行**。
- 取消活跃 run（`cb_cancel {run_id}` 或 `cb_cancel {session_id}`）会立即丢弃该会话的排队项，响应在非空时带 `removed_from_queue: [run_id...]`。
- `cb_cancel {run_id}` 指向**排队中的 run** 时，只取消并移除该排队项，其余队列继续按 FIFO 执行。
- 服务 `shutdown` 会取消活跃 run 与全部排队项；队列不跨进程持久化，重启后不恢复。
- **审批不复用**：每个排队项是独立 `Run`，拥有独立的 `pending_approval`、`approvals`、`client_context`。前一个 run 的 `allow_once`、失败记录、审批选项或 elicitation 状态都不会被带入下一个 run；`hybrid`/`native` 的每次 `session/request_permission` 仍重新按当前请求和当前 run 校验。过期、取消、错会话、选项歧义或不匹配的审批仍按既有 fail-closed 逻辑拒绝，队列也不会因此继续。

### 3.3 等待、状态与更新

- `cb_wait` 旧语义不变；排队中的 run 可凭 `run_id` 等待。被取消时立即进入终态并唤醒等待者；执行时等待到其真正终态。
- `cb_status {session_id}` 新增 `title`、`queue_length`、`queued_runs`（每项 `run_id/state/queue_position/message_preview/created_at`），其余旧字段保留。
- `cb_dispatch` 超时返回精简 run 时，对排队 run 显示 `state:"queued"`，并带 `wait_timed_out:true`、`continued_session`。
- `cb_update_queued {run_id, action, message}`：
  - `edit`：仅 `state:"queued"` 且在队列中的 run 可改；`message` 必须非空且不超过 `CB_BATON_MAX_TASK_CHARS`；只替换待发送文本和预览，实际执行时使用新文本。
  - `remove`：仅排队中的 run；移除并把该 run 置为 `cancelled`（`error.code:"cancelled"`），不执行其消息。
  - `steer`：始终返回 `steer_unsupported`，队列与其他状态不变（CodeBuddy ACP 没有把消息插入运行中回合的接口）；错误消息提示可改用 `mode=interrupt` 或等待/`followup`。
  - 非排队状态返回 `run_not_queued`；未知 run 返回 `run_not_found`。

## 4. 会话回看相关工具

### 4.1 `cb_read_session`

工具可见（在 `tools/list` 中），参数 `{session_id, last?}`：

- 只从本进程内存的会话 `transcript` 读取，不访问磁盘、不调用 ACP、不消耗会话轮次、不写入 `CB_BATON_HISTORY_DIR` 或任何状态文件；不是发送提示词，也不会修改会话。
- 记录内容：用户输入文本（仅在 run 真正开始执行时记录，编辑后的文本生效）；run 结束时的文本（完成、失败、取消等若有文本；带 `state`）；本次 run 中出现的工具名（优先 ACP `name`，缺失时用 `title`，去重，最多 32 个）；UTC 时间（`YYYY-MM-DDTHH:MM:SSZ`）。不记录工具输出、thought 文本、工具参数、审批内容或凭证。
- 限长：每条文本最多 **2000 字符**，超出时裁切并在消息上标 `truncated:true`。限量：`last` 默认 **10**，范围 **1..50**；会话内存中最多保留最近 **200 条**消息（超出淘汰最旧）。
- 返回字段：`session_id`、`workspace_id`、`cwd`、`title`、`model`、`effort`、`in_memory:true`、`total_messages`、`text_limit:2000`、`messages`。每条消息含 `role`（`user`/`assistant`）、`time`、`text`，以及 `run_id`；assistant 还可含 `state`、`tools`、`truncated`。
- 仅支持本进程内存中的会话：未知会话，或只在磁盘历史/其他进程里出现、本进程尚未显式恢复的会话，返回 `session_not_found` 并说明只读内存。服务重启后内存回看为空；恢复历史会话后只显示恢复后新执行的 run，不回放 ACP/旧日志里的历史消息。
- **不是** dsh-baton 的 Harness 会话日志回读，也不代表 ACP 提供会话历史读取协议。

### 4.2 `cb_list_runs`（隐藏工具，可经 `cb_call` 或直接调用）

- 参数：`{session_id?, limit?}`；`limit` 默认 10、范围 1..100。
- 最新创建在前；返回 `run_id`、`session_id`、`state`、`created_at`、`started_at`、`finished_at`、`message_preview`（前 200 字符）；排队项含 `queue_position`；终态含 `final_text`（按 `CB_BATON_MAX_STATUS_CHARS` 限长，超出标 `truncated:true`）；失败/取消含 `error:{code,message}`。
- 默认本进程内存（`MAX_RUNS=512`），配置历史目录后合并 SQLite 终态记录、不返回 `recent_events` 或审批原始内容。

### 4.3 `cb_session_activity`（隐藏工具）

- 参数：`{session_id}`。返回 `busy`、`state`、`active_run_id`、`queue_length`、`queued_runs`、`bridge_runs`（`run_id/state/in_conversation`）、`child_alive`、`pending_approval?`、`cwd`、`title`。
- 只反映本桥可见的当前回合、排队、待审批和 ACP 子进程状态。不提供也不伪造 Harness 的子代理、后台作业、提醒、归档状态或 goal 信息（ACP 无对应能力）。

### 4.4 `cb_rename_session` 与 `cb_rename_workspace`（隐藏工具）

- `cb_rename_session {session_id, title}`：`title` 去首尾空白、非空、最多 200 字符、不含控制字符；设置显示标题，不改 ACP、会话日志或路径。未知会话 `session_not_found`，非法标题 `invalid_title`。
- `cb_rename_workspace {title, workspace_id? | path?}`：按 `workspace_id` 或已注册工作区根目录的绝对 `path` 定位（优先 `workspace_id`）；只改显示 `title`，不改 `name`、目录、路径或配置文件。返回 `id` / `workspace_id` / `path` / `title` / `name` / `memory_only`。未知工作区 `workspace_not_found`。
- 默认随进程退出丢失；配置有效历史目录和 `CB_BATON_PERSIST_TITLES=1` 后可跨进程保留显式标题；`cb_list_sessions`、`cb_read_session`、`cb_status` 会显示会话 `title`；`cb_list_workspaces` 显示工作区 `title` 与 `"title"` 默认值（初始等于原名）。
- `cb_list_sessions {query}`：不区分大小写子串匹配内存会话的 `title`、`cwd`、`session_id`；带 `include_history:true` 时，历史条目可按 `cwd`、`session_id` 和已授权的持久化标题匹配。查询在 `limit` 截断前过滤；`query` 非字符串返回 `invalid_params`。内存行新增 `title` 字段（未命名为 `null`），其余旧字段保留。

### 4.5 `cb_call`

- 参数：`{name, arguments?}`；只代理以下 10 个隐藏工具，与直接调用走同一实现：`cb_list_runs`、`cb_session_activity`、`cb_update_queued`、`cb_rename_session`、`cb_rename_workspace`、`cb_answer`、`cb_usage`、`cb_usage_report`、`cb_task_summary`、`cb_recovery_report`。
- 未知名（包括 `cb_health`、`cb_read_session`、`cb_call` 自身等白名单外名称）返回 `unknown_tool`，错误消息附上述 10 个工具的完整目录（`name` / `description` / `inputSchema`），不改变任何状态。
- 不执行任意 MCP 工具、任意命令或网络操作；不递归调用 `cb_call`。`arguments` 必须是对象（缺省/`null` 视为 `{}`）。
- 隐藏工具不出现在 `tools/list`，保持主工具目录精简（12 个可见工具、目录长度 < 4200 字符）；但直接 `tools/call` 也可调用同名的隐藏工具（包括 `cb_answer`，与 dsh-baton “Same code as a direct call” 类似）。

## 5. 检查命令（`checks`）

### 5.1 接口与白名单

- `cb_send` / `cb_dispatch` 新增可选 `checks`：`None`/省略/`[]` 表示不执行检查；否则必须是**字符串列表**，由 `cb_baton.checks.parse_checks(value)` 严格校验固定白名单（不拼接 shell、不做前缀/模糊匹配）：
  - `python3 -m unittest discover -s tests`
  - `python -m unittest discover -s tests`
  - `npm test`
  - `cargo test`
  - `go test ./...`
- 最多 3 条；不在白名单、非列表、非字符串、超过长度均在创建会话/排队之前返回 `invalid_checks`，无副作用。重复命令按独立条目处理，也必须分别确认。
- `checks` 随所属 run 保存；排队任务的 `edit` 只改文本，不改变其 checks。

### 5.2 执行时机与逐条原生人工确认

- **仅任务本身成功完成**（ACP `stopReason=end_turn`、未被取消、未审批拒绝、未转为 `needs_input`、未失败/不完整）后才执行检查；任务失败/取消/拒绝时不会触发任何检查授权或命令执行。
- `reject` 模式（默认）：不调用 `run_checks`、不执行任何命令；若请求了 checks，run 以 `failed`、`error.code="checks_not_authorized"` 结束，`checks` 中每项为 `{command, ok:false, executed:false, reason:"approval_mode_reject"}`。
- `native` 与 `hybrid`：**不会自动批准**（hybrid 的安全文档规则只用于 ACP 工具权限，不用于 checks）；每条命令执行前都调用 `run_checks` 的 `authorize(command)`。`auto` 渠道每次弹出一次原生人工确认（`dialog_runner`）；`client` 渠道改为通过同一 run 关联的活跃 `cb_dispatch`/`cb_wait` 发送 MCP form elicitation，不调用系统弹窗，无能力/无关联等待/拒绝/超时/取消时安全拒绝（`checks_not_authorized`）。消息包含：
  - `工作目录: <cwd>`
  - `命令: <command>`
  - 明确风险提示：会在该项目中执行任意代码/项目脚本，可能修改文件、运行不受信任代码或访问网络。
  - 只有明确点击“仅允许一次”（`ApprovalResult(allowed=True, reason="user_allowed_once")`）才返回 `True`；拒绝、超时、取消、错误、`bad_allow` 均返回 `False`，`run_checks` 停止执行后续命令。甚至同一 run 中的相同命令也各确认一次。
- `cb_baton.checks.run_checks(checks, cwd, cancel_event, authorize)` 只在 `authorize(command) is True` 时启动对应固定 argv 子进程；summary 有界并脱敏，不返回原始大输出。

### 5.3 状态、失败与取消

- 全部检查通过：run `state:"completed"`，结果含 `checks:[{command, ok, exit_code, summary}, ...]`、`checks_ok:true`。
- 任一检查失败（非零退出/超时/工具不可用等）：run `state:"failed"`、`error.code="checks_failed"`、消息如 `1/1 项检查未通过`；结果保留失败的 `checks` 与 `checks_ok:false`。检查失败会按既有 fail-closed 队列规则取消后续排队项。
- 未获逐条授权/拒绝/超时/取消弹窗：run `state:"failed"`、`error.code="checks_not_authorized"`；不会执行未授权命令。
- `run_checks` 抛错、返回非数组或每项缺少布尔 `ok`、结果数量与请求不一致：run `state:"failed"`、`error.code="checks_error"`；检查模块不可用为 `checks_unavailable`。
- 取消/超时/服务关闭：run 的 `cancel_event` 在取消/超时/关闭时设置；`run_checks` 会终止整个检查子进程树并返回 `已取消` 结果；run 最终为 `state:"cancelled"`（超时为 `timed_out`），不会继续后续排队项。正在执行检查时 `mode=interrupt` 被拒绝（`interrupt_unavailable`）。

## 6. 团队模式请求（`team`）

- `cb_send` / `cb_dispatch` 新增可选布尔 `team`；非布尔返回 `invalid_params`。
- 仅在**创建新 ACP 会话**时，`team=true` 会在原有 `--model` / `--effort` 之后追加官方参数：
  - `--swarm`
  - `--subagent-permission-mode default`
  - 已有 `--model`/`--effort` 保留且不重复；`team=false` 或省略不追加这些参数。
- **禁止混用不同模式**：
  - 同一会话固定其 team 模式；用显式 `session_id` 继续时，显式 `team` 与已固定模式不一致返回 `session_team_mismatch`（即使 `team=false` 对 team 会话也一样）；省略 `team` 沿用会话原模式。
  - `CB_BATON_CLI_ARGS_JSON` 中不允许预先写死 `--swarm` 或 `--subagent-permission-mode`（配置无效），避免所有会话被动混入 team 模式。
  - `workspace_id` 空闲会话复用同时要求 `cwd`、`model`、`effort`、`team` 一致；不会把 team 任务/非 team 任务复用到错误模式的会话。
  - 子进程关闭后 `session/load` 恢复同一内存会话时沿用该会话 `team` 模式重新拼参数。
- **只表示已请求，不保证结果**：响应/状态含 `team`、`team_requested`、`team_guaranteed:false`；team=true 时附 `team_note` 说明仅请求官方 swarm 参数，不保证实际组队、子代理创建或任务被拆分。桥不会伪造团队结构或子代理状态。
- 说明：team 模式随本进程内存会话保存；跨进程历史记录仍只保存原有五字段，不含 team（保持旧历史格式兼容），恢复历史会话时按请求的 `team`（省略为 false）重新启动。

## 7. 结构化问答（`interactive` / `cb_answer`）

### 7.1 显式 opt-in 与模型约定

- `cb_send` / `cb_dispatch` 新增可选布尔 `interactive`，默认 `false`；非布尔返回 `invalid_params`。
- 只有 `interactive=true` 才会由 `build_task_prompt()` 在**真正发送给 ACP `session/prompt`** 的任务文本末尾追加“CodeBuddy Baton 交互式问答约定”，要求模型**仅当确实需要用户输入/选择时**输出一个且仅一个如下 fenced JSON 块；普通任务不追加该约定，输出中的同样文本也不会被解析。该包装在每次 `session/prompt` 发出前统一生成一次，适用于：
  - 初始 interactive 任务；
  - `mode=followup` 排队后执行的 interactive 任务；
  - `mode=interrupt` 冷却后启动的 interactive 新任务；
  - `cb_answer` 后续问答续跑 prompt（回答头 + 约定恰好一次）。
  原始任务文本、`run.prompt_text`/`message_preview`、内存 transcript 的用户记录与回答记录保持原文，不写入追加约定；`cb_read_session` 不会出现包装后的 prompt。非 interactive 任务的 ACP prompt 保持原样。若模型/回显型 mock 在回复中原样引用了整段约定，解析前会先剥离桥追加的约定文本，避免把约定中的示例块误判为模型提问（不改变原始返回文本）。

  ````text
  ```baton-question
  {"question":"要询问用户的问题","options":[{"id":"a","label":"选项 A"}],"allow_free_text":true}
  ```
  ````

- 严格限制（解析与提示一致）：
  - 最多 1 个完整闭合块；开放但未闭合、多个块均失败。
  - 仅允许字段 `question`（必填）、`options`、`allow_free_text`，多余字段拒绝。
  - `question` 非空、最多 2000 字符、无控制字符。
  - `options` 最多 12 项，每项 id/label 非空、唯一、不超过 120/200 字符；无选项时不能禁止文字回答。
  - 整个 JSON 不超过 `CB_BATON_MAX_QUESTION_CHARS`（默认 4000）；`CB_BATON_MAX_INTERACTIVE_ROUNDS` 默认 8。
  - 约定明确禁止用该块请求、代替或绕过工具/命令审批；审批仍只走原有权限流程。

### 7.2 `needs_input`、等待与回答

- interactive run 在 `stopReason=end_turn` 后解析最后一个回复：无问题块则照常完成/执行 checks；有问题块则 run 不结束，转为 `state:"needs_input"`，保存当前 `question`（含唯一 `id`、`question`、`options`、`allow_free_text`、`round`、`created_at`），清除问题块文本并暂停该 run 的超时计时器；检查**不会**在此时执行。
- `cb_wait`/`cb_dispatch` 遇到 `needs_input` 立即返回（不算超时），`cb_status`（run 或 session 内 run）也显示 `state:"needs_input"`、`needs_input:"answer"` 与 `question`；等待期间会话仍视为忙，可用 `cb_answer`、`cb_cancel`，`mode=interrupt` 被拒绝。
- `cb_answer`（隐藏但可直接调用，也在 `cb_call` 白名单）参数：`run_id` 或 `session_id` 二选一；`answer`、`option`、`text` 三选一（`option` 可为字符串 id/label/1-based 序号或整数序号）；可选 `question_id` 校验“只回答当前问题”。
  - 只接受当前 `session.active_run` 且 `state=="needs_input"` 的问题；提交后清除 `pending_question`、记录回答、使用**同一 ACP 会话/同一 session_id** 启动续跑（同一个 run_id），不新建会话、不重发旧任务。
  - 选项匹配 id、label 或 1-based 序号；文字回答要求当前问题 `allow_free_text=true`，否则 `free_text_not_allowed`；回答非空、不超过 4000 字符。
  - 问题 id 不匹配返回 `question_mismatch`；无当前问题（已答/已取消/已完成/等待审批而非问答）返回 `no_pending_question`；不会用于批准任何工具/权限。
- 防串单/防无限循环：
  - 取消（`cb_cancel`）会清除当前问题并把 run 置为 `cancelled`，之后迟到的 `cb_answer` 被拒绝、不会启动续跑；回答与取消并发时由同一把锁判定，先答后取消则取消新续跑，先取消则回答失败。
  - 回答后同一 run 再次输出问题会校验 `CB_BATON_MAX_INTERACTIVE_ROUNDS`；达到上限后 run `failed`、`error.code="interactive_round_limit"`，不会无限问答。
  - 非法/超限问题分别以 `invalid_question` / `question_too_large` 明确失败，不静默当作普通完成。

## 8. 忙时 `mode=interrupt`

- `steer` 仍保持 `steer_unsupported`（并在错误消息提示 `mode=interrupt` / `followup` 替代）；新增的 `mode=interrupt` 是显式、fail-closed 的“取消原回合并确认后续发新消息”，不会插入运行中回合。
- 仅当以下条件全部满足才接受请求（否则 `interrupt_unavailable`，不改变会话）：
  - 显式提供 `session_id`（缺省时 `invalid_params`）；会话当前 `busy` 且 active run 为 `state:"running"` 且原 `session/prompt` 确在途；
  - 无 `pending_approval` / `waiting_approval`、无 `pending_question` / `needs_input`、未在 `running_checks`、会话队列为空、无进行中的取消/超时/已有 interrupt。
- 接受时创建新的 `pending_interrupt` run（返回 `mode:"interrupt"`、`interrupt_requested:true`、`interrupt_of:<原 run>`，同一 session_id），向原 ACP 会话发送 `session/cancel`，并启动确认超时计时（使用 `CB_BATON_CANCEL_GRACE_S`）。
- 只有同时收到**原 `session/prompt` 的 `stopReason=cancelled` 确证**、同会话 ACP 子进程仍存活、原 run 未被其他取消/超时/审批拒绝、会话状态未变化（无审批/问答/检查/排队）、未超过确认时限、未被关闭时，才把原 run 置为 `cancelled`（`stop_reason:"cancelled"`），随后进入**取消感知冷却**。
- 针对真实 CLI 2.191.3 在 `session/cancel` 刚确认 `cancelled` 后立即发新 `session/prompt` 仍可能被取消、等待约 2 秒后成功的行为，桥在确认取消后固定冷却 **2 秒**（`INTERRUPT_COOLDOWN_S = 2.0`）才允许发送 interrupt 的新消息：
  - 冷却由后台 `threading.Timer` 等待，**不持有 manager 锁睡眠**；期间 `cb_status`、`cb_wait`、`cb_cancel`、`cb_send` 等仍可正常响应。
  - 冷却期间原 run 已为 `cancelled`；新 run 保持 `pending_interrupt` 并成为会话 active run 以保持会话 busy，状态/响应带 `cooldown:true` 与 `cooldown_remaining_ms`。
  - 冷却到期时重新校验全部条件（同会话 ACP 子进程仍是原进程且存活、新 run 仍是 active 且仍为 `pending_interrupt`、未被取消/超时、无审批/问答/检查、队列为空、服务未关闭、未超过确认时限）；全部满足才启动新消息。新消息文本只来自 interrupt 请求，不会重发旧任务。
  - 冷却期间**用户取消**（取消新 run、取消会话、或取消原 run）、**服务关闭**、**ACP 子进程失效/关闭**、**会话状态变化**（活动任务变化、出现排队/审批/问答/检查等）任一发生，均立即或到期时 fail-closed **绝不发送新任务，也不重试**：用户取消使新 run `cancelled`（`cancelled`），服务关闭为 `server_shutdown`，其他情况为 `failed`/`interrupt_not_confirmed`。
- 以下任一情况都**绝不发送新消息**，pending 新 run 以 `failed` 结束并带明确错误码：
  - 原 prompt 正常完成/其他 stopReason：`interrupt_not_confirmed`；
  - 确认超时：新 run `interrupt_timeout`，原任务取消并终止子进程；
  - ACP 子进程关闭（确认前或 2 秒冷却期间）、等待期间出现权限请求/排队/状态变化、冷却到期条件不再满足：`interrupt_not_confirmed`；服务关闭按既有语义 `server_shutdown`；
  - `cb_cancel` 竞争取消原 run 或取消 pending 新 run：`interrupt_not_confirmed`（取消 pending 新 run 也会使原取消流程收尾）或 `cancelled`。
- `interrupt` 不提供回滚：原回合已经发生的文件/外部操作不会被恢复；新消息不会在未确认取消时冒险发送。
- 队列、审批、hybrid 策略均不因 interrupt 改变；`cb_cancel` 对 `needs_input`、`pending_interrupt`、运行中/排队 run 均能清理对应状态与队列。

## 9. 明确不支持 / 不对齐项

| dsh-baton 能力 | CodeBuddy Baton 状态 | 原因或替代 |
|---|---|---|
| `steer`（忙时插入运行中回合、排队消息转 steer） | **不支持** | CodeBuddy ACP 无运行中回合注入接口；明确返回 `steer_unsupported`，建议 `mode=interrupt`（显式取消确认后发新消息）、`followup` 或等空闲。 |
| Harness 的 `ask_user_question` 原生问答/审批 waterfall | 不提供 | 本桥用显式 `interactive=true` + 受限 `baton-question` 约定模拟结构化提问，`cb_answer` 仅续跑同一 ACP 会话；审批仍沿用 `reject`/`native`/`hybrid`，问答不能代审批。 |
| 子代理、后台作业、提醒、归档状态、goal 轮次 | 不提供 | ACP 无对应查询/控制协议；`cb_session_activity` 只报桥内信息，不伪造 `activity` 列表。 |
| `team`（Agent Teams 真实组队保证）、`checks` 自动免确认执行、模型自动匹配/每轮切换模型 | 不提供/不保证 | `team=true` 只请求官方 CLI 参数且不保证结果；checks 只跑固定白名单且每条必须原生人工确认（reject 不执行）；模型/强度/team 保持会话固定，避免错误复用。 |
| `dsh_read_session` 的持久会话日志回读 | 不对齐 | ACP 无历史读取协议；`cb_read_session` 仅本进程内存记录，重启后为空，恢复历史会话不回放旧消息。 |
| 队列持久化、跨重启/跨 MCP 进程续队、独立后台 runner | 不支持 | 队列、排队 run、内存 transcript 均只在当前 MCP 进程内；服务关闭/子进程退出即取消，不落盘。 |
| Harness 原生收件箱语义（外部在 Harness UI 停止会话、Harness 自己编辑队列） | 不支持 | 队列完全由本桥管理，仅 `cb_update_queued` / `cb_cancel` 操作；不会感知 Harness UI 状态。 |
| `cb_list_runs` 的 `recent_events`、审批/人工插话/问题等完整 publicRun 字段 | 不提供 | 仅保留桥内精简统计，不返回原始事件流或提示词全文；`final_text` 受限长。 |
| `cb_rename_session` / `cb_rename_workspace` 写入真实会话/工作区存储 | 不对齐 | 仅 Baton 显示标题，可选本地保存，不写 ACP、不改路径。 |
| `dsh_call` 调用任意 dsh-baton 工具 | 不对齐 | `cb_call` 是 6 项白名单（含 `cb_answer`），未知名称只返回目录；不开放任意工具或命令执行。 |
| `dsh_create_workspace` / `dsh_list_workspaces` 的 Harness 注册表与归档 | 不对齐 | 保留 `cb_create_workspace` / `cb_list_workspaces` 的本地工作区白名单/管理工作区语义；不接 Harness 注册表。 |

## 10. 与旧接口和安全的兼容性

- `task`、`effort`、`cb_send`、`cb_dispatch`、`cb_wait`、`cb_status`、`cb_cancel`、`cb_list_sessions`（`workspace_id`/`cwd`/`limit`/`include_history`）、`cb_list_workspaces`、`cb_create_workspace`、`cb_health`、`cb_list_models` 的原有字段与错误码保持。
- 审批：默认仍为 `reject`；`native` 仍只接受唯一明确的 `allow_once`；`hybrid` 仍只自动放行 cwd 内安全的 `Read`/新建小文本 `Write`，其余转人工；没有新增模型可调用的批准工具。排队消息执行时重新经过完整审批流程，不复用任何旧审批。`checks` 在 native/hybrid 下也逐条人工确认，hybrid 不会自动批准检查命令；`cb_answer` 不参与任何审批。默认 `CB_BATON_APPROVAL_CHANNEL=auto` 保留旧的原生对话框回退；`client` 下 hybrid/native 绝不调用系统弹窗，只用关联活跃 `cb_dispatch`/`cb_wait` 的 form elicitation；异步审批先到会在 `cb_status` 显示 `waiting_approval` 并有界等待该 run 的 `cb_wait` 接管，多 run 并发绑定精确 run/调用不串单，取消/超时/拒绝/空表单/无能力/过期均 fail closed；安装器 `update` 保留已注册的渠道设置。
- `checks` / `team` / `interactive` / `mode=interrupt` 均为可选增量参数；省略时保持旧行为：不跑检查、不追加 swarm 参数、不解析问题块、忙会话仍按 `session_busy`/`followup` 处理。
- 工作区：所有发送（含排队）仍受 `CB_BATON_ROOTS` / `CB_BATON_WORKSPACE_HOME` 白名单、精确 cwd、workspace 归属和符号链接/隐藏目录规则约束；排队不会绕过白名单，也不会改变配置文件。
- 状态裁剪：`MAX_RUNS`、`MAX_SESSIONS`、历史目录锁与持久化仅保留最小元数据（不写任务文本/回复）；内存 transcript 与队列保留在 session 对象中，受内存上限约束。

## 11. 错误码速查

| 错误码 | 场景 |
|---|---|
| `conflicting_inputs` | `task` 与 `message` 不一致；或既有冲突组合（如 `session_id` + `new_session=true`）。 |
| `effort_conflict` | `effort` 与 `reasoning_effort` 同时给出且不一致。 |
| `invalid_effort` / `invalid_model` | effort/model 格式非法。 |
| `invalid_params` | 缺少 `task`/`message`、非法 `mode`/`action`/`last`/`limit`/`query`、`cb_call.arguments` 非对象等。 |
| `steer_unsupported` | `mode=steer` 或 `cb_update_queued action=steer`。 |
| `session_busy` | 省略 `mode`（旧行为）且会话忙；或会话正在建立/恢复。 |
| `queue_full` | 会话排队数已达 16。 |
| `run_not_queued` | 对非排队 run 执行 `edit`/`remove`。 |
| `run_not_found` | 未知 `run_id`。 |
| `queue_cancelled` | 排队项因前置 run 未成功完成、会话/活跃任务取消或 ACP 关闭被取消。 |
| `queue_start_failed` | 启动队首 run 失败；其后的排队项标记为 `queue_cancelled`。 |
| `cancelled` | 单个排队项被 `remove` 或 `cb_cancel {run_id}` 取消；interrupt 新 run 在确认前/冷却期间被用户取消或原 run 被竞争取消也按相应场景取消。 |
| `server_shutdown` | 服务关闭时取消活跃 run 与排队项；interrupt 冷却期间服务关闭时新 run 不发送。 |
| `session_not_found` | `cb_read_session` / 重命名 / 活动查询中会话不在本进程内存；或恢复历史失败。 |
| `invalid_title` | 标题为空、仅空白、过长或含控制字符。 |
| `workspace_not_found` | `cb_rename_workspace` 定位不到工作区。 |
| `unknown_tool` | `cb_call` 的 `name` 不在 6 项白名单；错误消息附目录。 |
| `invalid_checks` | `checks` 非 `None`/字符串列表、超 3 条、或不在固定命令白名单。 |
| `checks_unavailable` | 检查模块 `cb_baton.checks` 不可用。 |
| `checks_not_authorized` | reject 模式请求 checks，或 native/hybrid 下未获逐条原生人工确认（拒绝/超时/取消/失败弹窗）。 |
| `checks_failed` | 已授权执行的检查至少一项 `ok:false`（非零退出/超时/工具不可用等）。 |
| `checks_error` | `run_checks` 异常、返回格式无效或结果数量与请求不一致。 |
| `session_team_mismatch` | 继续同一会话时显式 `team` 与会话固定模式冲突（禁止混用）。 |
| `invalid_question` / `question_too_large` | interactive 问答 JSON 格式非法/多块/未闭合，或超出大小/选项/长度限制。 |
| `interactive_round_limit` | 单个 interactive run 的问题轮次达到 `CB_BATON_MAX_INTERACTIVE_ROUNDS`。 |
| `no_pending_question` | `cb_answer` 目标不在 `needs_input` 或当前问题不存在（已答/已取消/审批中/已结束）。 |
| `question_mismatch` | `cb_answer.question_id` 不是当前 `needs_input` 问题。 |
| `invalid_answer` / `free_text_not_allowed` / `answer_too_large` | 回答不匹配选项、当前问题禁止文字回答、或回答超过 4000 字符。 |
| `interrupt_unavailable` | `mode=interrupt` 缺少显式 session_id 之外不满足条件：会话不忙或不在 running/prompt 在途、或存在审批/问答/检查/排队/已有取消/已有 interrupt。 |
| `interrupt_not_confirmed` | interrupt 等待确认或 2 秒冷却期间原 prompt 正常完成/其他 stopReason、子进程关闭/失效、状态变化（权限/问答/检查/排队/活动任务）、冷却到期校验失败或竞争取消；新消息未发送且不重试。 |
| `interrupt_timeout` | 超过 `CB_BATON_CANCEL_GRACE_S` 未收到原 prompt `stopReason=cancelled` 确证；原任务取消、子进程清理、新消息未发送。 |

## 12. 离线 mock 测试覆盖

新增测试均使用本地 Python mock ACP（`CB_BATON_BACKEND=mock`），不调用真实 CLI、不读取或修改外部配置、不联网、不发布：

- 别名与冲突：`message`/`task`、`reasoning_effort`/`effort`、非法值与 `steer` 拒绝且不创建会话。
- FIFO：忙时默认拒绝、`followup` 依次执行（turn 递增）、`dispatch` 忙时排队与短等待超时、`cwd`/模型校验沿用旧逻辑。
- 更新/取消/等待/状态：`edit` 改文本、`remove` 移除单项不打断后续、`cb_cancel` 排队项单独取消、活动 run/会话取消清空队列并返回 `removed_from_queue`、`cb_wait` 对排队/取消/完成均可用、`cb_session_activity`/`cb_list_runs`/`cb_status` 字段。
- 有界与停止条件：16 条上限与第 17 条 `queue_full`；前置失败（`[login]`）、审批拒绝（native gate 假对话框）、服务关闭、队列项不执行；被允许的 run 完成后，排队中需要权限的 run 仍会发起新的独立审批对话框（不复用上一条）。
- 回看与标题：`cb_read_session` 的角色/最终文本/工具名/UTC 时间、`last` 与 2000 字符截断、200 条内存上限逻辑、只读不消耗轮次、仅内存（重启后为 `session_not_found`，显式恢复后只显示新 run）、历史目录不含消息文本和显示标题。
- 会话/工作区与代理：`cb_list_sessions query` 大小写不敏感匹配 title/cwd/session_id 与 `include_history`、显示标题默认重启丢失、工作区重命名不改 `name`/`path`、`cb_call` 白名单单项调用、未知名称返回目录且零副作用、非法参数、隐藏工具不出现在 `tools/list` 但可直接调用。
- 新增 `tests/test_features.py`（全部离线 mock / 假原生对话框）：
  - 配置与 team：`spawn_command(team=True)` 精确追加 `--swarm --subagent-permission-mode default`；基础 CLI 参数自带 team flags 被拒绝；team 会话响应 `team_requested`/`team_guaranteed:false`/`team_note`，会话内 `team` 混用被拒，延续/省略沿用模式，mock `[team]` 输出 `TEAM=on/off`。
  - 结构化问答：非 opt-in 不解析；`interactive=true` 输出受限块 -> `needs_input`，`cb_wait`/`cb_status` 返回问题；选项/标签/文字回答同一 run/session 续跑，重复/过期/取消后回答拒绝；无文字权限拒绝；轮次上限失败；非法/超限/多块失败；`cb_answer` 不代替 native 权限审批。通过 `[echo-prompt]` mock 断言初始/排队/中断及回答续跑的实际 `session/prompt` 均含约定且恰好一次，回显示例块不误判，非交互无约定，`cb_read_session` 原始用户记录不被包装污染。
  - interrupt：`steer` 仍拒绝并提示替代；正例取消旧任务、确认后等待 2 秒冷却再同会话发新消息且 turn 递增、旧任务不重发、文件副作用保留不回滚；冷却期间服务保持可响应、会话 busy、新 run 显示 `cooldown`/剩余毫秒；正常完成、确认超时、进程关闭、竞争取消均不发送新消息并给出明确错误码；待审批/待回答/排队/检查中/空闲/缺 session_id 均拒绝；冷却期间取消（新 run/会话/原 run）、状态变化（排队等）和 ACP 进程被杀均不发送不重试；检查取消后子进程被清理。
  - checks：reject 模式不执行且 `checks_not_authorized`；非法命令在发送前拒绝；native 两条命令各弹一次对话框，消息含命令/cwd/任意代码风险，全部通过 `completed` + `checks_ok`；拒绝不执行；失败检查 `checks_failed` + 退出码/summary；hybrid 仍需人工对话框（拒绝不执行、允许才执行）；失败任务不触发检查对话框。
  - client 审批渠道（`tests/test_features.py::ClientApprovalChannelTests`）：hybrid+client 安全 Read 自动放行且系统弹窗/elicitation 均为 0，command/跨目录必弹 client 表单且系统弹窗为 0；异步 `cb_send` 先到审批在 `cb_status` 可见 `waiting_approval` 并有界等待该 run 的 `cb_wait` 接管成功，无 wait 超时 fail closed 且无后台请求；先 `cb_wait` 后审批直接经活跃 `cb_wait` 形成功；拒绝/空表单/别名/超时/取消/无能力/过期均 `approval_required` 或 `cancelled` 且系统弹窗 0；多 run 并发只等待 A 的 `cb_wait` 不能替 B 确认，`run_ids` 同时审批两份表单独立 id 不串单；checks 经 client 表单逐条确认/无能力或异步无 wait 安全拒绝；`CB_BATON_APPROVAL_CHANNEL` 配置默认值与非法值校验；安装器更新保留手动写入的 `client` 渠道。
- `tests/test_checks.py` 覆盖 `cb_baton.checks` 本体：固定白名单解析、无 shell 固定 argv、严格 `authorize is True`、逐条确认、失败停止、超时/取消终止进程树、输出有界脱敏与环境隔离。

## Beta 4：委派证据

`cb_health(probe:true)` 的 probe.acp_capabilities 表示握手能力；`cb_session_activity` 的 delegation 仅汇总保留的工具事件。team 请求、能力声明、观察到调用和实际创建子代理不是同一件事。
