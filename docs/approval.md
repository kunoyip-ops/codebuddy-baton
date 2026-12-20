# 审批模式

审批策略由显式环境变量 `CB_BATON_APPROVAL` 控制，默认仍为 `reject`。不修改本机配置、凭证、CodeBuddy 配置或 CLI 默认参数；不传 `--dangerously-skip-permissions`、`--permission-mode` 等参数，也不提供任何模型可调用的审批工具。

| 模式 | 行为 |
|---|---|
| `reject` | 默认。所有 ACP `session/request_permission` 明确拒绝/取消，不自动授权。 |
| `native` | 保留原有本机原生对话框（macOS `/usr/bin/osascript` 固定脚本 + argv；Windows `TaskDialogIndirect` 默认拒绝）。只有明确点击“仅允许一次”才映射唯一的 `allow_once`，绝不持久授权。 |
| `hybrid` | 仅对下面定义的**低风险文档操作**自动单次放行；其他一律转人工。 |

## hybrid 自动放行范围

只处理真实的 ACP `session/request_permission` 请求，并且同时满足：

1. 当前请求的 `_meta["codebuddy.ai/toolName"]` 明确为 `Read` 或 `Write`（允许位于请求 `params._meta` 或 `toolCall._meta`，两者冲突或缺失则转人工）。
2. 活动会话、run、请求 `sessionId` 全部匹配；没有另一个待处理审批；选项合法且**恰好唯一一个 `allow_once`**。歧义、缺失详情、过期或错会话按既有 fail-closed 逻辑拒绝/取消，不自动处理。
3. `rawInput` 严格白名单（出现额外参数一律转人工）：
   - `Read`：仅 `{"file_path": "<绝对路径>"}`。
   - `Write`：仅 `{"file_path": "<绝对路径>", "content": "<字符串>"}`。
4. 路径必须：
   - 位于当前活动会话的 `cwd` 内（绝对路径、无 `..` 穿越、不依赖 `~` 或相对路径）；
   - UTF-8 路径无控制字符；
   - 每一级路径都不是符号链接/junction/reparse point，且不是隐藏项（点开头或 Windows 隐藏属性）；
   - 不命中敏感名称/关键词（凭证、密钥、token、密码、配置、设置、`AGENTS.md`/`CLAUDE.md` 等 AI 指令文件、`.env*`、隐藏目录等）。
   - 扩展名只能是 `.txt`、`.md`、`.rst`（大小写不敏感）。
5. `Read`：目标必须已存在、是普通文件（非目录/设备等）且**硬链接数不超过 1**。
6. `Write`：目标必须是**尚不存在的新文件**（父目录已存在且为普通目录），不覆盖任何已有路径；内容必须是字符串、UTF-8 编码不超过 64 KiB、无 NUL/除 `\t\n\r` 外的控制字符。已有文件覆盖、父目录缺失、追加/删除/命令/安装等一律转人工。

自动放行时只返回该请求唯一的 `allow_once` `optionId`，并在审批记录中标记 `decision: "auto_allow_once"`、`reason: "hybrid_auto:<safe_read_document|new_safe_document>"`。下一次权限请求会重新独立判断，绝不会持久授权。任何不满足上述条件的请求都进入人工审批，不会因为“看起来像文档”而自动放行。

## 人工审批与 form elicitation

hybrid 下进入人工审批时：

- 如果**当前 MCP 客户端**在 `initialize` 中明确声明支持 **form elicitation**（`capabilities.elicitation` 为 `{}`，或 `{"form": {...}}`；仅声明 `url` 或其他非 form 形状不算），**且**存在与当前审批 run 对应的活跃 `tools/call` 且工具为 `cb_dispatch`：
  - 服务端发送标准 JSON-RPC 请求 `elicitation/create`，`params.message` 包含具体工作目录、操作名、目标路径/目标、工具调用 ID 与完整参数；`params.requestedSchema` 是表单对象，包含必填布尔字段 `allow_once`。
  - 只有客户端回复 `action == "accept"`，且 `content` **恰好只有唯一字段 `allow_once`，并且该值严格为布尔 `true`** 时才视为本人明确允许一次。空表单、`confirm`/`approved`/`allow` 等别名、任何多余键、`allow_once: false`、非布尔真值（如 `1`/`"true"`）、`decline`、`cancel`、超时、取消 run、客户端异常/错误响应一律拒绝，**不会**再回退到原生对话框二次弹窗。
  - 关联的活跃 `cb_dispatch` `tools/call` 一旦结束或等待超时，对应仍待确认的 elicitation 表单立即过期：服务端会取消挂起请求；即使客户端之后才回传 `accept` + `allow_once: true`，也按 `elicitation_expired` 拒绝，绝不执行工具。
  - 等待期间 `cb_status` 可看到 `waiting_approval`；`cb_cancel`、run 超时、MCP 关闭或等待超时会取消挂起的 elicitation 并返回失败/取消。
- 如果客户端未声明 form elicitation、请求来自异步 `cb_send`（没有活跃关联的 `cb_dispatch` 调用），或 `cb_dispatch` 已返回等待超时后再出现权限请求：
  - 沿用原有原生人工审批对话框（`native` 模式始终走原生对话框；`reject` 模式始终拒绝，不受 hybrid 影响）。

审批拒绝/超时/取消后 run 仍以 `failed` + `error.code = "approval_required"`（或取消时的取消状态）结束，不会重试或自动重发。

## 健康状态

`cb_health` 的 `approval` 字段包含：

- `mode`: `reject` / `native` / `hybrid`
- `forwarding`: 是否可能转人工（`native`/`hybrid` 为 `true`）
- `auto_approve`: 始终为 `false`（不存在全局自动批准）
- `policy`: 当前策略信息（`hybrid`、`auto_allow_safe_read_documents`、`auto_allow_new_small_write_documents`、允许扩展名等）
- `manual_channel`: `reject` / `native` / 或 hybrid 的 `elicitation_for_active_cb_dispatch_else_native`
- `client_capabilities`: `initialized`、`elicitation_declared`、`form_elicitation`、`elicitation`/`form` 等客户端能力快照
- `persistent: false`、`default: "reject"`

## 错误与测试

相关错误码：`approval_required`、`acp_timeout`/`run_timeout`、`cancelled`、`acp_error`。hybrid 自动门的拒绝原因只用于转人工，不会暴露给模型作为可调用审批接口。

离线测试不打开真实弹窗、不联网、不调用真实 CLI：

```sh
python3 -m unittest tests.test_mcp_mock.HybridApprovalTests -v
python3 -m unittest tests.test_mcp_mock.ConfigAndUnitTests.test_hybrid_auto_policy_paths -v
python3 -m unittest discover -s tests -v
```

测试覆盖：安全 txt/md/rst 读取与新建小文本自动放行、`params._meta`/`toolCall._meta`、隐藏/敏感/凭证/配置/指令/硬链接/符号链接/穿越/额外参数/已有覆盖/大文本/非文档/命令等拒绝转人工、高风险人工 elicitation 允许、空表单/别名/多余键/非布尔值拒绝、拒绝/取消/超时/异常不回退原生弹窗、等待中 `cb_cancel`、`cb_dispatch` 提前超时后已过期表单不得放行、客户端不支持或异步 `cb_send` 回退原生对话框、`native`/`reject` 模式保持不变、健康状态策略及客户端能力（form/旧式 `{}`/url-only）校验。
