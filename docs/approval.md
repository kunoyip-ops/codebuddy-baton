# 审批模式

审批策略由显式环境变量 `CB_BATON_APPROVAL` 控制，默认仍为 `reject`。不修改本机配置、凭证、CodeBuddy 配置或 CLI 默认参数；不传 `--dangerously-skip-permissions`、`--permission-mode` 等参数，也不提供任何模型可调用的审批工具。

| 模式 | 行为 |
|---|---|
| `reject` | 默认。所有 ACP `session/request_permission` 明确拒绝/取消，不自动授权。 |
| `native` | 保留原有本机原生对话框（macOS `/usr/bin/osascript` 固定脚本 + argv；Windows `TaskDialogIndirect` 默认拒绝）。只有明确点击“仅允许一次”才映射唯一的 `allow_once`，绝不持久授权。 |
| `hybrid` | 仅对下面定义的**低风险文档操作**自动单次放行；其他转人工或由 silent 拒绝。仅有显式 opt-in `CB_BATON_PREAUTH=project` 且渠道为 `client` 或 `silent` 时才额外启用方案D项目预授权。 |

## 审批渠道（`CB_BATON_APPROVAL_CHANNEL`）

- `silent`：不打开系统弹窗或 MCP 审批表单。搭配 `hybrid` 和 `CB_BATON_PREAUTH=project` 使用现有项目规则；未命中则直接拒绝，不扩展到其他工作区。需要逐条授权的 `checks` 不执行并返回 `checks_not_authorized`。切换配置后重启 MCP。
- `auto`（默认）：保持旧的审批渠道行为不变。
- `client`：`hybrid` 与 `native` 需要人工确认时**绝不调用本机系统弹窗**（不会调用 `dialog_runner` / osascript / TaskDialog），只允许通过当前 run 关联的活跃 `cb_dispatch` 或 `cb_wait` `tools/call` 发送 MCP form elicitation。`hybrid` 仍保留下面的低风险文档规则，`command`、跨目录、隐藏/敏感路径等非安全文档操作仍必须由本人经 client 表单明确确认。本渠道下，未匹配规则的请求仍只走 client 人工确认，不会代审批。`reject` 模式仍直接拒绝。

client 渠道下表单确认绑定到**具体 run 和具体活跃 tools/call**：

- 支持 `cb_dispatch` 以及 `cb_wait`（`run_id` / `run_ids` / `session_id` 解析出的目标 run 集合）的活跃调用；`cb_wait` 同时等待多个 run 时，每个 run 的审批只会在该 run 属于该调用目标时通过该调用发送，不会借用只等待其他 run 的调用。多个 run 并发审批时每次 `elicitation/create` 有独立 JSON-RPC 请求 id，互不串单。
- `cb_status` 在审批等待期间显示 `state: "waiting_approval"` 与 `pending_approval`。异步 `cb_send` 的权限请求先到时，会先在 `CB_BATON_APPROVAL_TIMEOUT_S` 内**有界等待**该 run 的 `cb_wait` 接管；一旦 `cb_wait` 进入等待，立即通过该活跃 `cb_wait` 发送表单。等待期间绝不发送无关联的后台 elicitation 请求。
- 若等待期间用户取消、MCP/会话关闭、run 终止、关联 `cb_dispatch`/`cb_wait` 超时结束或 `CB_BATON_APPROVAL_TIMEOUT_S` 到期，当前表单立即过期/取消并 fail closed，绝不自动批准、绝不回退原生弹窗、不会重试发送另一个表单。
- 客户端未声明 form elicitation（或只声明 url/非 form 形状）、表单被拒绝/取消/空表单/别名/多余字段/非布尔 `true`、候选调用出错过期，全部拒绝或取消：`decision` 为 `reject`（显式取消/超时为 `cancelled`），run 最终 `failed` + `error.code = "approval_required"`（用户取消 run 时为 `cancelled`）。原因码包括 `elicitation_unavailable`、`elicitation_declined`、`elicitation_rejected`、`elicitation_cancelled`、`elicitation_timeout`、`elicitation_expired`、`elicitation_failed`。
- `checks` 在 client 渠道下同样不使用系统弹窗：每条检查命令通过同一活跃 `cb_dispatch`/`cb_wait` 的 form elicitation 逐条确认；无能力、无关联等待调用（异步检查有界等待后仍无 `cb_wait`）、拒绝、超时、取消均安全拒绝，run 为 `failed` + `error.code = "checks_not_authorized"`，未授权命令不会执行。
- 只有 `CB_BATON_APPROVAL_CHANNEL=auto` 才保留旧的原生弹窗回退路径；`client` 渠道不存在任何系统弹窗回退。安装器的 `install --approval-channel` / `update --approval-channel` 可显式设置渠道，`update` 不带参数时会保留已注册配置中的 `CB_BATON_APPROVAL_CHANNEL`（包括手动写入的 `client`），并写入安装元数据。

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

## 方案D项目预授权（`CB_BATON_PREAUTH=project`，默认关闭）

默认 `CB_BATON_PREAUTH=off`，行为与上面完全一致。只有同时满足 **`CB_BATON_APPROVAL=hybrid` + 渠道为 `client` 或 `silent` + `CB_BATON_PREAUTH=project`** 时才启用；其他组合（包括 `native`、`reject`、`auto` 渠道）即使设置了 `project` 也不会扩大自动放行范围。该开关只影响本桥对真实 ACP `session/request_permission` 的自动判断，不修改 Codex/CodeBuddy 系统权限、不传跳过权限参数、不新增模型可调用的审批工具，也不会在人工确认之外代填表单。

触发自动放行还必须同时满足：

1. 请求属于**当前活动 ACP session 和活动 run** 的真实 `session/request_permission`；`sessionId`、toolCallId、待审批状态均匹配，且当前请求的候选 `allow_once` 选项**恰好唯一**。歧义、缺失、错会话、已有待审批、run 已终止时绝不自动放行。
2. `toolName` 在当前请求的 `params._meta` / `toolCall._meta` 中必须存在且严格一致（冲突、缺失或空值均不自动放行）；`rawInput` 必须是当前 `toolCall` 携带的对象。若同一 toolCall 的先前 `tool_call` 更新已携带 `toolName` 或 `rawInput`，当前请求必须与之**严格一致**（JSON 类型与值完全一致，包括 Bash 的 `description`）。完整有界 rawInput 会保留下来参与严格比较；超过数据上限因此无法完整保留的历史详情视为不一致，绝不截断后放行。不一致时转人工（或按既有 fail-closed 拒绝）。
3. 只处理 `Read`、`Write`、`Edit`、`Bash` 这四种精确工具名；`rawInput` 严格白名单，出现额外参数、缺失必需参数或类型不符一律转人工。
4. 所有路径必须位于当前活动会话 `cwd` 内：绝对路径、无 `..` 穿越、无控制字符、无裸通配符；从 cwd 到目标的每一级都不得是符号链接/junction/reparse point，不得是隐藏项或命中敏感/凭证/配置/启动/安装/指令关键词；`node_modules`、`vendor`、`dist`、`build`、`target`、`coverage` 等依赖/生成目录也不在自动范围内。文件必须是普通文件（非目录/设备等），硬链接数必须为 1。任何越界、链接、硬链接、隐藏/敏感/配置/启动/安装/指令文件都转人工。
5. 自动放行仅针对该请求的唯一 `allow_once` 单次选项；记录为 `decision:"auto_allow_once"`，`reason:"preauth_project:<...>"`。不会持久授权，也不会复用给下一个请求/run。

### 源码 Read / Write / Edit

- **Read**：当前 cwd 内已存在、普通、单链接、非敏感源码文件，或原有 `.txt/.md/.rst` 文档；大小上限 `MAX_AUTO_READ_BYTES = 1 MiB`。只允许 `{"file_path": "<绝对路径>"}`。常用源码扩展名包括 `.py/.pyi/.js/.jsx/.mjs/.cjs/.ts/.tsx/.java/.kt/.kts/.c/.h/.cc/.cpp/.hpp/.cs/.go/.rs/.rb/.php/.swift/.scala/.dart/.lua/.r/.sql/.vue/.svelte/.html/.css/.scss/.less` 等（完整列表见 `cb_health.approval.policy.allowed_source_extensions`）；`.json/.yaml/.yml/.toml/.ini/.cfg/.conf/.env/.lock/.xml/.plist` 等配置/数据格式以及 `.sh/.bat/.ps1` 等脚本启动形式不在自动范围。`Dockerfile`、`Makefile`、`CMakeLists.txt`、`package.json`、`pyproject.toml`、`setup.py`、`requirements.txt`、`AGENTS.md`/`CLAUDE.md`、`vite.config.*`、`webpack.config.*` 等名称或含敏感/配置/启动/安装关键词的路径一律转人工。
- **Write**：只允许**新建**小源码文件（或原有 `.txt/.md/.rst` 新文档）；父目录必须已经存在且为普通目录，目标必须尚不存在，不能覆盖已有路径。仅允许 `{"file_path": "<绝对路径>", "content": "<字符串>"}`；内容必须是 UTF-8 字符串、不超过 64 KiB、无 NUL/除 `\t\n\r` 外控制字符。拒绝覆盖整文件、追加/删除/命令/安装等。
- **Edit**：只允许编辑当前 cwd 内**已存在的普通源码文件**（扩展名限制为源码扩展名，不含文档/配置/启动/安装/指令文件），仅允许 `{"file_path": "<绝对路径>", "old_string": "<非空字符串>", "new_string": "<非空字符串>"}`，不允许 `replace_all` 或其他额外参数。`old_string` 必须是文件中**恰好出现一次**的非空精确子串，`new_string` 必须非空（拒绝删除），且不能删除整文件/不覆盖整文件（`old_string` 等于整个文件内容，或去除末尾换行/首尾空白后等于整个文件均拒绝）。`old_string`/`new_string` 各不超过 64 KiB，原文件及编辑结果均不超过 512 KiB；文件须为 UTF-8。不满足唯一、精确、非删除、大小限制，或存在链接/硬链接/越界/隐藏敏感路径时一律转人工。

### 审批详情的大小、完整性与展示

审批详情分为**数据校验**与**人工展示**两条独立路径，展示上限不再阻断 64 KiB 项目预授权：

- **数据路径**：按规范 JSON（`ensure_ascii=False`、键排序、紧凑 UTF-8）计算完整 `rawInput` 大小，上限 `MAX_APPROVAL_RAW_BYTES = 512 KiB`。在上限内的 rawInput 会完整保留（不截断），用于严格历史一致性比较及预授权策略校验；超过上限时移除 rawInput 并标记 `_rawInputTooLarge`，`hybrid.check_request_consistency` 报告 `raw_input_truncated`，不自动放行，也不以截断数据走人工批准。无法安全序列化（如非有限浮点数）标记 `_rawInputInvalid`，一致性校验报告 `raw_input_invalid`。
- **预授权顺序**：先校验当前活动 session/run、唯一 `allow_once`、完整详情与历史一致性，再执行 hybrid/项目预授权策略；只有预授权不通过或未启用时才渲染人工展示。因此合规的 6k~64 KiB 新源码 `Write`（内容为 UTF-8 字符串且不超过 64 KiB，包括多字节字符、换行/引号等 JSON 转义后文本超过 6000 字符的情况）在完整 rawInput 未超数据上限、toolName/rawInput 与历史严格一致且路径/敏感性等全部规则通过时，仍可自动**单次**放行，无需弹窗或表单。
- **展示路径**：人工审批只展示**完整未截断**的 `params_text`（缩进/排序后的 JSON 字符数）。`MAX_APPROVAL_RAW_CHARS = 6000` 仅限制这份展示文本；超过 6000 字符、字段过长、缺参、类型/控制字符无效或历史冲突时直接拒绝，不调用系统弹窗或 form elicitation，绝不截断参数后让人确认或自动批准。旧模式（`native`、`reject`、未启用项目预授权的 `hybrid`）同样遵循该限制。
- **原因码**（均为固定安全字符串，不回显参数内容）：`details_missing`（缺参/空值）、`details_too_long`（展示文本超过 6000 字符、字段过长或完整 rawInput 超过数据上限）、`details_invalid`（类型错误、控制字符、不可安全 JSON 序列化）、`details_conflict`（同一 toolCallId 的历史 `tool_call` 更新携带互相冲突的 rawInput，或 `locations` 与 `rawInput` 指向不同目标）。当前权限请求与历史详情不一致不会自动预授权，仍按既有行为转人工并展示当前请求的完整参数；一致性原因码包括 `tool_name_missing`、`tool_name_invalid`、`tool_name_mismatch`、`raw_input_missing`、`raw_input_invalid`、`raw_input_truncated`、`raw_input_conflict`、`raw_input_mismatch`。

### 只读目录/搜索命令（`Bash`）

`Bash` 只接受 `{"command": "<字符串>"}` 及可选的 `{"description": "<短描述>"}`（其他额外参数拒绝）。`description` 必须是 1–512 字符的非空短字符串，不得含控制/格式字符（如换行、NUL、TAB、零宽/双向控制字符）；它只是说明字段，完全不参与命令合法性判断，也不会被当作命令、参数或环境变量。命令由内部极小词法/语法检查，不执行 shell、不调用子进程；只支持 `ls`、`find`、`head` 及下列安全组合：

- 任何命令段只能由 `ls`、`find`、`head` 构成；支持 `&&` 连接安全段，以及 `ls/find ... | head ...`（单个管道、`head` 必须为末级、不能接文件或后续管道）。
- `ls`：仅允许短选项字符 `-l`、`-a`、`-1`、`-h`（如 `-la`、`-al`、`-la1h`），且必须显式给出 1–8 个位于 cwd 内的绝对普通路径（目录或普通单链接文件；不许裸 `ls`、长选项、`--`）。禁止 `-L/-H/-R` 等解引用/递归/未列明选项。
- `find`：第一个参数必须是 cwd 内绝对普通目录（可用可选 `-P`；禁止 `-L/-H/-follow`），表达式只允许 `-maxdepth N`/`-mindepth N`（`0..6`，必须包含 `-maxdepth`；可含 `-o/-or/-a/-and`）、`-name/-iname <单段模式>`（模式只允许字面字符与 `*?`，模式本身不得以 `.` 或 `-` 开头、不得含 `/`、`..` 或敏感词，含通配符时必须加引号）、`-type f|d`。禁止 `-exec/-execdir/-ok/-okdir/-delete/-fprint*` 等执行/删除/输出重定向动作与未列明选项。示例：`ls -la "/abs/project" && find "/abs/project" -maxdepth 3 -name "T30*" -o -maxdepth 2 -type f | head -80`。
- `head`：仅允许 `-n N` 或 BSD 风格 `-N`（行数 `1..200`）。管道模式（`ls/find ... | head`）不允许文件参数；独立模式必须读取 1–8 个 cwd 内绝对普通安全文件（只允许普通单链接文件，扩展名属于可读文档/源码集合，大小上限 1 MiB）。禁止 `-c` 等未列明选项、缺失文件或读取非 cwd 文件。
- 词法层面禁止控制字符、换行、分号、重定向 `<`/`>`、子 shell/命令替换 `$()`/反引号、变量/参数展开 `$`、波浪号、历史展开 `!`、注释 `#`、反斜杠转义、括号、`||`/单个 `&`、裸通配符 `*?[]{}`；路径必须加引号或使用不含元字符的字面量。只允许单引号/双引号中的字面内容；双引号内不允许 `$`、反引号、反斜杠。任何扩展、替换、注入、额外命令、删除、安装、脚本执行或未列明命令（包括 `rm`、`cp`、`mv`、`chmod`、`npm`、`pip`、`python`、`bash`、`sh`、`curl` 等）一律转人工。

### Git 状态/差异：保持人工

`git status` / `git diff`（以及任何 `git` 命令）**不会被方案D自动放行**，在 silent 下拒绝，client 下交由本人确认。原因：在外部 Bash 中执行 Git 时，仅靠命令白名单无法可靠排除仓库/全局/环境配置和 `.gitattributes` 触发的 fsmonitor hook、clean/smudge filter、外部 diff/textconv 驱动、pager、`core.hooksPath` 或其他外部程序，且无法在不读取/执行仓库配置的前提下保证仓库发现、include、工作树/属性/排序文件等不越出当前 cwd。因此判定为 `git_requires_manual_review`，保留人工（client 表单）确认；`cb_health.approval.preauth.auto_allow_git_status_diff` 恒为 `false`，`git_status_diff` 为 `manual_only`。若未来要自动放行，必须先实现可验证的无外部程序、无配置执行、无越界固定执行环境，否则不得扩大。

## 人工审批与 form elicitation

`auto` 渠道下进入人工审批时（旧行为）：

- 如果 `approval_mode=hybrid`，**当前 MCP 客户端**在 `initialize` 中明确声明支持 **form elicitation**（`capabilities.elicitation` 为 `{}`，或 `{"form": {...}}`；仅声明 `url` 或其他非 form 形状不算），**且**存在与当前审批 run 对应的活跃 `tools/call` 且工具为 `cb_dispatch`：
  - 服务端发送标准 JSON-RPC 请求 `elicitation/create`，`params.message` 包含具体工作目录、操作名、目标路径/目标、工具调用 ID 与完整参数；`params.requestedSchema` 是表单对象，包含必填布尔字段 `allow_once`。
  - 只有客户端回复 `action == "accept"`，且 `content` **恰好只有唯一字段 `allow_once`，并且该值严格为布尔 `true`** 时才视为本人明确允许一次。空表单、`confirm`/`approved`/`allow` 等别名、任何多余键、`allow_once: false`、非布尔真值（如 `1`/`"true"`）、`decline`、`cancel`、超时、取消 run、客户端异常/错误响应一律拒绝，**不会**再回退到原生对话框二次弹窗。
  - 关联的活跃 `cb_dispatch` `tools/call` 一旦结束或等待超时，对应仍待确认的 elicitation 表单立即过期：服务端会取消挂起请求；即使客户端之后才回传 `accept` + `allow_once: true`，也按 `elicitation_expired` 拒绝，绝不执行工具。
  - 等待期间 `cb_status` 可看到 `waiting_approval`；`cb_cancel`、run 超时、MCP 关闭或等待超时会取消挂起的 elicitation 并返回失败/取消。
- 如果客户端未声明 form elicitation、请求来自异步 `cb_send`（没有活跃关联的 `cb_dispatch` 调用），或 `cb_dispatch` 已返回等待超时后再出现权限请求：
  - 沿用原有原生人工审批对话框（`native` 模式始终走原生对话框；`reject` 模式始终拒绝，不受 hybrid 影响）。

`client` 渠道下（不弹系统框）：

- 客户端必须声明 form elicitation；否则立即以 `elicitation_unavailable` 拒绝，不会弹原生框。
- 权限请求等待当前 run 的活跃 `cb_dispatch` 或 `cb_wait` 上下文；异步请求先到时在 `CB_BATON_APPROVAL_TIMEOUT_S` 内等待该 run 的 `cb_wait` 接管（期间 `cb_status` 可见 `waiting_approval`/`pending_approval`），超时以 `elicitation_timeout` 失败关闭。
- `cb_dispatch` 与 `cb_wait` 的上下文一旦结束（含等待超时、run 取消/结束、MCP 关闭），挂起表单立即过期；迟到的 `accept` 仍按 `elicitation_expired` 拒绝。
- 表单校验与 auto 完全相同：只有 `action == "accept"` 且 `content` 恰好唯一字段 `allow_once` 为布尔 `true` 才允许一次；空表单、别名、多余键、非布尔值、`decline`、`cancel`、超时、错误均 fail closed。
- 多 run 并发时每个 run 只绑定自己的活跃 `cb_dispatch`/`cb_wait` 上下文；只等待 run A 的 `cb_wait` 不能替 run B 发审批，也不会向客户端发送后台无关联请求。

审批拒绝/超时/取消后 run 仍以 `failed` + `error.code = "approval_required"`（或取消时的取消状态）结束，不会重试或自动重发。

## 健康状态

`cb_health` 的 `approval` 字段包含：

- `mode`: `reject` / `native` / `hybrid`
- `channel`: `auto` / `client` / `silent`
- `client_only`: 是否 `client` 渠道
- `native_dialog_allowed` / `client_form_required`: 当前模式与渠道下是否允许系统弹窗/必须走 client 表单
- `forwarding`: 是否可能转人工（`native`/`hybrid` 为 `true`）
- `auto_approve`: 始终为 `false`（不存在全局自动批准）
- `preauth`: `setting`（`off`/`project`/`invalid`）、`enabled`（仅 `hybrid+client+project` 或 `hybrid+silent+project` 为 `true`）、`default:"off"`、`opt_in`、`requires`、`strict_request_match`、`auto_allow_source_read`、`auto_allow_new_small_source_write`、`auto_allow_unique_source_edit`、`auto_allow_readonly_ls_find_head`、`auto_allow_git_status_diff:false`、`git_status_diff:"manual_only"`、允许扩展名列表、大小上限（含 Bash description 最大字符数）和只读命令列表
- `policy`: 当前策略信息（`hybrid`、`auto_allow_safe_read_documents`、`auto_allow_new_small_write_documents`、允许文档扩展名，以及方案D启用时的 `project_preauth`、源码自动门与 `allowed_source_extensions`；`git_auto_allow` 恒为 `false`）
- `manual_channel`: `reject` / `native` / auto hybrid 的 `elicitation_for_active_cb_dispatch_else_native` / client 渠道的 `elicitation_for_active_cb_dispatch_or_cb_wait`
- `client_capabilities`: `initialized`、`elicitation_declared`、`form_elicitation`、`elicitation`/`form` 等客户端能力快照
- `persistent: false`、`default: "reject"`

## 错误与测试

相关错误码：`approval_required`、`checks_not_authorized`、`acp_timeout`/`run_timeout`、`cancelled`、`acp_error`。hybrid 自动门的拒绝原因只用于转人工，不会暴露给模型作为可调用审批接口。

离线测试不打开真实弹窗、不联网、不调用真实 CLI：

```sh
python3 -m unittest tests.test_mcp_mock.HybridApprovalTests -v
python3 -m unittest tests.test_features.ClientApprovalChannelTests -v
python3 -m unittest tests.test_features.ProjectPreauthTests -v
python3 -m unittest tests.test_mcp_mock.ConfigAndUnitTests.test_hybrid_auto_policy_paths -v
python3 -m unittest tests.test_approval_size -v
python3 -m unittest discover -s tests -v
```

测试覆盖：安全 txt/md/rst 读取与新建小文本自动放行、`params._meta`/`toolCall._meta`、隐藏/敏感/凭证/配置/指令/硬链接/符号链接/穿越/额外参数/已有覆盖/大文本/非文档/命令等拒绝转人工、高风险人工 elicitation 允许、空表单/别名/多余键/非布尔值拒绝、拒绝/取消/超时/异常不回退原生弹窗、等待中 `cb_cancel`、`cb_dispatch` 提前超时后已过期表单不得放行、客户端不支持或异步 `cb_send` 回退原生对话框（auto 旧模式）、`client` 渠道下异步审批先于 `cb_wait` 有界等待接管/先 `cb_wait` 后审批、拒绝/空表单/超时/无能力/取消/过期 fail closed 且系统弹窗调用数为 0、多 run 并发防串单、checks 走同渠道或安全拒绝、安装器更新保留渠道设置、`native`/`reject` 旧模式保持不变、健康状态策略及客户端能力（form/旧式 `{}`/url-only）校验；方案D覆盖：默认关闭、仅 hybrid 搭配 client 或 silent 生效、源码 Read/新建 Write/唯一非删除 Edit 正例与配置/启动/安装/指令/隐藏/敏感/链接/硬链接/越界/额外参数/整文件覆盖/删除/重复 old_string/超大负例、`ls/find/head` 安全组合与元字符/注入/裸通配符/危险 flags/越界/软链接负例、Bash 实测 `command+description` 形状与恶意/超长/控制字符/非字符串/额外字段拒绝、Git 保持人工、严格 toolName/rawInput 一致性及 health 字段；`tests/test_approval_size.py` 覆盖真实 `tool_call` + 权限请求结构下 6k~64 KiB 源码 Write（含多字节 UTF-8 与 JSON 转义膨胀）完整保留并单次自动放行、64 KiB 边界与 512 KiB 数据硬上限拒绝、6000 字符展示边界与完整人工展示、缺参/过长/无效/冲突原因码及不泄漏参数、旧模式与历史不一致转人工行为。

## 内置静态检查（Beta 4）

`hybrid` + `project` +（`silent` 或 `client`）允许显式选择 `builtin:python-syntax`、`builtin:json`、`builtin:toml` 和 `builtin:conflicts`，每项最多一次。前三项检查语法，最后一项查找常见源码和配置中的 Git 冲突标记，不依赖 Git、不判断是否有实际变更。只在主任务成功后按指定顺序执行，首项失败即停止；未授权、没有匹配文件或超限不判通过。它们不执行被检查的项目代码。上文逐条人工确认的限制针对外部命令；外部命令不能与内置检查混用。

静态检查要求 POSIX 安全目录描述符；Windows 暂不提供该扫描能力，返回未执行，不会自动降级为执行脚本。Python 使用当前解释器在内存中编译检查，不导入或运行被检查的模块，也不写入字节码文件。检查范围不包含隐藏项、依赖、构建目录、链接或敏感文件；通过意味着扫描范围内语法有效，不代表功能测试通过。

## 隔离验收原型（未开放）

隔离运行器仅作离线模拟验证，未接入 MCP checks。silent 不会因此自动执行项目测试，缺少容器运行时也不会改在宿主执行。

## 静默项目派单的前置提示

仅 `hybrid + silent + project` 下，桥在发送给 CodeBuddy 的提示中说明工作目录已经定位，优先使用 Read、Edit、Write，避免以 `cd`、Git、echo 或组合命令开场。必要的只读查询优先单独调用。提示是保守的操作建议，不改变审批白名单，也不能保证模型遵循。

遇到 `silent_reject:unsupported_command` 时，检查该次审批记录或 `cb_usage` 的 `approval_reasons`。取消不代表已回滚；核对实际变更后再决定下一步，不自动重派。
