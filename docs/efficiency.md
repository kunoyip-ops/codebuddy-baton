# 派单效率功能

本文档描述 `cb_send` / `cb_dispatch` 的可选效率参数、MCP 结果层限制、同项目防重复、连续审批失败提醒、无变更证据提示，以及 `cb_usage` / `cb_usage_report` / `cb_task_summary` 三个只读统计工具。

所有能力默认兼容：不传新参数时保持原有派单、排队、审批、问答、检查和错误语义；未配置历史时不写盘、不发送网络请求、不调用真实 CLI（离线测试使用 mock ACP）。实现集中在 `cb_baton/efficiency.py`，`cb_baton/manager.py` 与 `cb_baton/server.py` 只做参数透传、生命周期钩子和结果层处理。

## 1. `delivery="in_place"`

`cb_send` 与 `cb_dispatch` 新增可选参数 `delivery`。省略或 `null` 时保持旧行为；唯一接受的值是字符串 `"in_place"`，其他值在派单前返回 `invalid_params`。

显式传入 `delivery="in_place"` 时，只会在真正发送给 ACP 的首次 prompt 尾部追加固定的「就地交付约定」，要求模型：

- 直接在**当前 cwd**内完成修改并自行运行必要的自测；
- 不切换、不推断、不创建其他目录，不申请扩大权限；
- 最终只回复三部分：**变更**（文件路径与行为摘要）、**证据**（自测命令与结果摘要）、**阻塞**（没有则写“无”）；没有实际变更时如实说明“无变更”及原因；
- 不回传完整源码、完整文件内容或整段 diff，只给路径、符号名、行号、最小必要摘要或证据；
- 工具审批被拒绝、权限不足、命令失败或其他阻塞时立即停下并如实报告；不重试同一拒绝、不换方式绕过审批、不自动重试、不扩大权限。

行为细节：

- 原始 `task`/`message` 不拼接该约定；`run.prompt_text`、用户会话记录（`cb_read_session`）和去重键仍是用户原始任务文本。
- 排队（`mode=followup`）或 `mode=interrupt` 的新 run 会保留 `delivery`，在真正执行时追加约定。
- 与 `interactive=true` 同时使用时，先追加就地约定，再追加交互式问答契约；问答回答续跑不会重复追加就地约定。
- 结果中显式返回 `"delivery": "in_place"`；不传时结果中不出现该字段。

## 2. `expected_cwd`

`cb_send` 与 `cb_dispatch` 新增可选参数 `expected_cwd`。它只做**派单前断言**，不用来推导、创建、切换或扩大实际 cwd。

校验规则：

1. 传入值必须是非空、绝对路径字符串，且是已存在的目录；否则分别返回 `expected_cwd_invalid` 或 `expected_cwd_not_directory`，不会创建目录。
2. 期望路径与实际派单目标目录都用 `resolve(strict=True)` 解析 `.`、`..` 与符号链接，再做 `normpath` + `normcase` 规范化，然后做**完整字符串精确相等**比较。不会按前缀、父子目录或包含关系匹配。
3. 不匹配时返回 `expected_cwd_mismatch`，发生在任何派单/建会话/启动 ACP 之前。
4. 实际目标目录仍必须符合原有白名单（`CB_BATON_ROOTS` / `CB_BATON_WORKSPACE_HOME` 规则）；`expected_cwd` 不能把白名单外目录变成合法目标，越界仍返回原有的 `root_not_allowed` 等错误。
5. 不同派单方式的目标目录：
   - 默认 / 显式 `cwd`：与实际解析后的 `cwd` 比较；
   - `workspace_id`：与该 workspace 对应的目标 cwd 比较（在复用/新建会话前）；
   - `session_id`：与已存会话的 `session.cwd` 比较；从历史恢复时，先在恢复前读取历史元数据做校验，避免错误期望触发恢复/子进程启动；
   - `workspace_name`：提供了 `expected_cwd` 时不会隐式创建缺失的工作区目录。工作区必须已存在且解析后的路径与 `expected_cwd` 完全匹配；否则在创建前拒绝（缺失期望目录为 `expected_cwd_not_directory`，缺失工作区为 `workspace_not_found`）。
6. 与 `delivery` 相互独立：可以只传其中一个，也可以同时传。

## 3. 同项目同任务活跃/排队防重复

- 去重键：同一规范化 cwd + 规范化任务文本（`task`/`message` 合并后的原始文本；`\s+` 折叠为单个空格并去掉首尾空白）。
- 扫描范围：本进程内存中所有**非终态** run（`running`、`waiting_approval`、`needs_input`、`running_checks`、`pending_interrupt`、`queued` 等）。终态（`completed`、`failed`、`cancelled`、`timed_out`）不阻塞再次派单。
- 命中时抛出 `duplicate_task`，错误消息包含已有 `run_id`、`session_id` 和状态；不会创建第二个 run。检查在新建会话/复用会话前做一次预检，并在 `_start_run`、`_enqueue_run`、`_request_interrupt` 的锁内再原子检查。
- 同一任务在不同项目目录下不算重复；不同任务在同一项目可以并发。
- 原有行为保留：显式 `session_id` 忙碌且未指定 `mode=followup/interrupt` 时仍先返回 `session_busy`。

## 4. 连续审批失败提醒

- 按规范化 cwd 各自维护连续计数（仅内存、不持久化）。
- 以下两种活动 run 终态计入连续审批失败：
  1. `_finish_run` 进入 `failed` 且错误码为 `approval_required` 或 `checks_not_authorized`；
  2. 进入 `cancelled` 且该 run 的审批记录中存在**明确的拒绝决定**（`decision` 为 `reject`，兼容 `reject_once` / `reject_always`）。部分真实 CLI 在审批被拒后返回 `stop_reason=cancelled`、`state=cancelled`，但审批记录仍保留 `approval.decision=reject` 与 `reason=details_incomplete` / `details_missing` 等，这种有确切拒绝证据的取消会计入。
- 普通用户取消（无审批记录，或审批 `decision` 为 `cancelled` / `allow_once` / `auto_allow_once` 等非拒绝决定）不误判为审批失败并清零计数；审批超时/过期/弹窗取消产生的 `decision=cancelled` 也不计入。其他终态结果（完成、超时、其他错误）同样把该 cwd 的计数清零。因前置任务失败被丢弃的排队项不改变计数。
- 达到阈值（`APPROVAL_FAILURE_REMINDER_THRESHOLD = 2`）后，结果（`cb_dispatch` / `cb_wait` / `cb_status` 等读取 run 摘要的接口）出现：
  - `approval_failure_streak`：当前连续次数；
  - `approval_reminder`：提示检查审批模式与任务授权范围，明确系统不会自动授权也不会自动重试。
- 未达阈值时这两个字段不出现。提醒不会改变审批策略、不会自动放行任何工具。

## 5. 无变更证据提示

对 `state == "completed"` 的 run 输出 `change_evidence`：

- 扫描该 run 已记录的工具调用（只读 `kind` 和 `name` 字段，不读取工具内容/原始参数）。若 `kind` 或 `name` 含变更类标记（`edit`、`write`、`create`、`delete`、`remove`、`move`、`rename`、`patch`、`apply_patch`、`notebook`、`replace`、`insert`、`append`、`mkdir`、`touch` 等，忽略大小写）：
  `{"status": "detected", "change_tools": [...]}`
- 否则：
  `{"status": "none", "notice": "无变更证据提示：本次 completed 结果未检测到明确的变更类工具调用（Write/Edit/apply_patch 等）……"}`
- 仅 `execute`、`read` 等类别不足以证明文件变更，因此仍会得到 `status: "none"` 提示；该提示只是提醒核对，不是对实际文件的断言。非 `completed` run 不输出该字段。

## 6. MCP 结果层限长与完整代码/长流式输出抑制

在 `McpServer._tool_payload` 序列化前，统一调用 `efficiency.sanitize_mcp_payload`，返回新对象，不修改 manager 内存中的原 payload。适用于所有工具结果，并递归处理 `cb_wait` 的 `ended`、`cb_list_runs` 的 `runs`、`cb_status` 等嵌套 run 摘要。

限制与抑制：

| 项目 | 规则 |
| --- | --- |
| `final_text` | 最多 3000 字符（`MCP_FINAL_TEXT_LIMIT`）；超出用 `clip_middle` 保留首尾并加省略标记，所在结果对象标 `"truncated": true` |
| `progress_text` | 最多 400 字符（`MCP_PROGRESS_TEXT_LIMIT`，比 manager 的 `max_status_chars` 更严格）；超出同样保留首尾并标 `truncated` |
| 完整 fenced 代码块 / diff 段 | 长度 ≥ 300 字符（`MCP_CODE_BLOCK_MIN_CHARS`）时整段替换为 `…[已抑制完整代码块 N 字符]…` / `…[已抑制完整代码 N 字符]…`，并标 `"code_suppressed": true` |
| 未加围栏的整段源码 | 文本 ≥ 600 字符、≥ 8 个非空行、≥ 60% 行呈代码特征且代码行字符 ≥ 500 时替换为 `…[已抑制完整代码 N 字符]…` |

兼容性保护（「不能破坏问答、检查、错误」）：

- 顶层错误结果（`ok: false` 且带 `error` 对象，包括所有 `BatonError` 返回值）**原样返回**，不改 `code`/`message`。
- `question`、`checks`、`checks_requested`、`error`、`approval`、`pending_approval`、`tool_calls`、`options`、`answered` 子树整体跳过，不截断、不抑制，因此问答字段、检查结果/`checks_ok`、错误细节完整保留。
- `state` 为 `failed`、`cancelled`、`timed_out`、`needs_input` 的 run：`final_text` 只做长度上限，不做代码抑制，避免把错误/问答文本误判为代码。
- 短代码块（< 300 字符，例如离线 mock 的 `baton-question` 小样例）保留。
- 限制只发生在 MCP 结果层；`cb_read_session` 读取的会话记录、manager 的 `max_final_chars` 逻辑和磁盘历史行为不变。

## 7. 内存效率统计：`cb_usage`、`cb_usage_report`、`cb_task_summary`

三个工具作为隐藏工具加入 `HIDDEN_TOOLS`，因此：

- 在 `cb_call` 白名单内（`cb_call` 的 `name` 可代理它们），也可作为隐藏工具直接调用（与 `cb_list_runs` 等一致）；
- 不会加入 `tools/list` 的公开 12 个工具；工具目录大小仍通过原有 `< 4200` 字符测试；
- 默认**只读本进程内存**，不写盘、不持久化；只统计当前 `_runs` 滑动窗口（`MAX_RUNS = 512`）内仍保留的 run，被清理的更早 run 不再计入；不同进程/重启不累计。

### 口径与隐私

- **派单数 `dispatches`**：范围内的 run 总数（含活跃、排队、终态）。
- **结果字符数 `result_chars`**：每个 run 的最终文本总字符数（run 内存累计的完整长度，不是 MCP 截断后的展示长度；未结束时为当前文本长度），聚合为各 run 求和。它统计的是结果文本字符数，不是 token、不是上下文快照。
- **耗时 `duration_by_state`**：对已进入终态的 run，按 `completed`、`cancelled`、`timed_out`、`failed` 分桶统计 `runs`、`total_ms`、`avg_ms`。耗时从 `started_at`（无则 `created_at`）到 `finished_at`；活跃/排队 run 不计入耗时桶，但逐任务摘要中的 `elapsed_ms` 对活跃 run 为截至当前的已用时间。
- **工具分类 `tool_categories`**：对 run 的工具调用，取 `kind`（非空且不为 `other`/`unknown`），否则取 `name`，否则 `other`；统一转小写、只保留安全字符、截断 40 字符。不读取工具 `title`、`rawInput`、`content` 或输出。
- **审批原因 `approval_reasons` / `approval_decisions`**：只统计审批记录的 `reason`（如 `mode_reject`、`user_allowed_once`、`details_missing`）与 `decision` 的次数；不包含 `target`、`title`、`options`、`params_text`。
- **CLI usage 快照**：每个 run 只保留 ACP `usage_update` 的**最新一份**快照（`used`、`size`、以及存在时的 `cost:{amount,currency}`）。同一 run 的多次更新覆盖而不累加；不同 run 不合并成一个累计上下文；因此不会累计上下文快照，也不计算、输出或声称节省比例。
- **费用币种**：`usage_snapshots` 逐 run 列出 {run_id, session_id, workspace_id, cwd, state, snapshot}；`cost_by_currency` 仅在同一币种桶内对费用金额求和并记录快照数（`{currency: {amount, snapshots}}`），`cost_currencies` 为出现过的币种排序列表。不同币种绝不相加。
- **不记录凭证正文**：统计记录不复制提示词 `prompt_text`、结果正文 `final_text`、工具原始参数/输出、审批目标/标题、环境变量或凭证；只保留 ID、cwd、状态、数字计数/耗时、分类/原因标签、usage 数值快照和币种。`tool_category`/`reason` 等标签也经清洗限长。
- `no_change_evidence_runs`：范围内 `completed` 且 `change_evidence.status == "none"` 的 run 数。

### `cb_usage`

参数（均可选，最多提供一个过滤条件；值必须是非空字符串，否则 `invalid_params`）：

- `run_id`：按 run 精确过滤；
- `session_id`：按会话 ID 精确过滤；
- `workspace_id`：按 workspace ID 精确过滤。

过滤不到任何内存 run 时返回空聚合（不报错）。返回字段：

```json
{
  "ok": true,
  "memory_only": true,
  "filters": {"run_id": "..."},
  "retained_runs": 12,
  "max_runs": 512,
  "note": "仅统计本进程内存中保留的 run；……",
  "dispatches": 1,
  "state_counts": {"completed": 1},
  "result_chars": 10,
  "duration_by_state": {
    "completed": {"runs": 1, "total_ms": 12, "avg_ms": 12},
    "cancelled": {"runs": 0, "total_ms": 0, "avg_ms": 0},
    "timed_out": {"runs": 0, "total_ms": 0, "avg_ms": 0},
    "failed": {"runs": 0, "total_ms": 0, "avg_ms": 0}
  },
  "tool_categories": {"mock_tool": 1},
  "approval_reasons": {"mode_reject": 1},
  "approval_decisions": {"reject": 1},
  "usage_snapshots": [
    {"run_id": "...", "session_id": "...", "workspace_id": "...", "cwd": "/abs/project", "state": "completed",
     "snapshot": {"used": 250, "size": 2000, "cost": {"amount": 0.0025, "currency": "USD"}}}
  ],
  "cost_by_currency": {"USD": {"amount": 0.0025, "snapshots": 1}},
  "cost_currencies": ["USD"],
  "no_change_evidence_runs": 1
}
```

### `cb_usage_report`

无参数。返回整体与分组统计（口径同 `cb_usage`）：

- `totals`：全部内存 run 的聚合；
- `by_session`：每个会话一行，包含 `session_id`、`workspace_id`、`cwd` 和同一套聚合字段；
- `by_workspace`：每个 workspace 一行，包含 `workspace_id`、`cwds`（出现的规范化目录列表）和同一套聚合字段；
- 另有 `memory_only`、`filters`、`retained_runs`、`max_runs`、`note`。

### `cb_task_summary`

参数：`run_id`、`session_id`、`workspace_id`（均可选，最多一个）与 `limit`（默认 20，1..100 整数，布尔值拒绝；非法返回 `invalid_params`）。

返回 `memory_only`、`filters`、`retained_runs`、`max_runs`、`total_matched`、`returned`、`tasks`。`tasks` 为按最近创建倒序（即 `_runs` 逆序）截取至 `limit` 的逐任务摘要，每行包含：

- `run_id`、`session_id`、`workspace_id`、`cwd`、`state`、`terminal`；
- `elapsed_ms`、`result_chars`；
- `tool_categories`、`approval_reasons`、`approval_decisions`；
- `usage_snapshot`（可能为 `null`）；
- 存在时附带：`delivery`、`cost_amount`、`cost_currency`、`change_evidence`、`approval_reminder`、`approval_failure_streak`。

摘要不包含 `prompt_text`、`final_text`、`progress_text`、`rawInput`、工具输出、审批目标或凭证内容。

## 8. 兼容性与离线测试

- 原有工具列表不变：`tools/list` 仍只有 12 个公开工具，紧凑目录长度低于 4200 字符；新增三个统计工具只作为隐藏工具/代理白名单成员。
- 默认派单行为不变；原有审批模式/常量/细节未改动，仅在其终态结果上追加统计与提醒字段。
- 原有问答、检查、错误结构与错误码保持兼容。
- 离线 mock ACP 仅为新测试增加了确定性测试指令：`[usage]`、`[usage-eur]`、`[long-output]`、`[long-output:plain]`、`[stream-long]`、`[tool-write]`、`[permission-stop-cancelled]`；不影响原有指令。

测试文件：`tests/test_efficiency.py`。运行：

```bash
python3 -m unittest discover -s tests -p 'test_efficiency.py' -v
```

全量离线测试：

```bash
python3 -m unittest discover -s tests -v
```

## Beta 4：回传量与账单是两个指标

`delivery_metrics` 比较同一份最终文本精简前后的字符和 UTF-8 字节，不包含全部 MCP 协议开销、工具中间输出、模型上下文或实际计费。没有同条件对照账单时，不能据此认定省了多少钱。

在源码或解压包根目录运行 `python3 -m cb_baton.compare_costs < pairs.json`。输入为本地 JSON 数组，以下是**虚构示例**：

```json
[{"pair_id":"example-1","currency":"USD","direct_codex":"1.00","delegated_codex":"0.35","codebuddy":"0.20","same_acceptance":true}]
```

每对任务应采用相同起点、交付要求和验收标准，分别填入直接执行的 Codex 费用、委派时的 Codex 费用及 CodeBuddy 费用（含失败与重试）。净节省 = 直接费用 − 两种委派费用之和；总比例按总直接费用计算，负值代表多花费。示例净节省 0.45 USD，不代表真实项目。工具仅读取用户提供的金额，不连接账单平台；订阅额度、上下文快照和未知金额不能填作零。

## 按时间查询

Beta 4 支持在 `cb_call` 中传入以下参数。示例统计北京时间 2026 年 12 月 20 日结束的任务，不会自动换算为本地自然日：

```json
{"name":"cb_usage_report","arguments":{"compact":true,"since":"2026-12-20T00:00:00+08:00","until":"2026-12-21T00:00:00+08:00"}}
```

- `cb_usage`、`cb_usage_report`、`cb_task_summary` 使用带时区的完成时间；含起点、不含终点，传任一边界均排除未结束任务。两端都传时起点必须早于终点。
- 报告可传 `workspace_id` 或 `session_id`，二者互斥。精简模式只返回合计和统计范围信息，不附目录、分组明细或逐次用量快照。检查统计按任务计，未请求检查的任务不纳入检查三类计数。
- 范围仅限可见且仍保留的记录；开启历史后按 run_id 合并内存与本地终态摘要，不会补录启用前的任务。检查 `ledger_error` 判断历史是否可用。

## Beta 4：核对回合用量

通过 `cb_call` 调用 `cb_usage_report`，传入 `{"compact":true}`。查看 `totals.turn_usage` 的 reported_runs 和 runs_without_reported_turn_usage，再按 field_report_counts 判断 field_totals 的覆盖范围。缺失不是零；不从上下文占用或累计快照反推。完整报告的 usage_metering 提供明细。cost_snapshots 和兼容字段 cost_by_currency 均非账单，不能用来计算实际省款。
