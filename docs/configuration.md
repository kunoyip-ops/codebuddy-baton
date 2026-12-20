# 配置项

全部通过环境变量显式配置；本服务**不读取**账户凭据、Keychain、`~/.codebuddy` 或任何私有配置文件。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `CB_BATON_BACKEND` | `auto` | `auto`/`acp`/`mock`。`auto` 仅在 `CB_BATON_CLI` 是可用独立 CLI 时走 ACP，否则不可用；`mock` 是显式离线后端。 |
| `CB_BATON_CLI` | 无 | 独立 CodeBuddy Code CLI 的**绝对路径**。不自动发现；目录、无执行权限文件、`codebuddy-ide-cli` 启动器都会被拒绝。 |
| `CB_BATON_CLI_ARGS_JSON` | `["--acp"]` | JSON 字符串数组；必须包含 `--acp`。 |
| `CB_BATON_ROOTS` | 无（除非配置了有效的 `CB_BATON_WORKSPACE_HOME` 或只做健康检查） | 固定静态白名单根目录，绝对路径，多个用 `os.pathsep` 分隔。启动时真实路径解析；拒绝 `/`；与 workspace home 不得重叠。 |
| `CB_BATON_WORKSPACE_HOME` | 无 | 可选。已存在、独立的绝对父目录，本身不是工作目录且不得与 `CB_BATON_ROOTS` 重叠。仅其直接非隐藏普通子目录发现/创建为工作区；无效时只禁用动态工作区，静态 roots 仍可用。不读取/修改任何外部配置。 |
| `CB_BATON_APPROVAL` | `reject` | `reject`（默认，立即拒绝）或 `native`（本机原生对话框；仅唯一 `allow_once` 且明确点击“仅允许一次”才放行，不持久授权）。其他值使配置无效。 |
| `CB_BATON_APPROVAL_TIMEOUT_S` | `120` | native 对话框等待/过期秒数；超时终止弹窗并拒绝。 |
| `CB_BATON_INIT_TIMEOUT_S` | `60` | ACP `initialize` 超时秒数。 |
| `CB_BATON_SESSION_TIMEOUT_S` | `30` | `session/new`、`session/load` 超时秒数。 |
| `CB_BATON_RUN_TIMEOUT_S` | `1800` | 单个 run 整体超时秒数；超时发取消并清理子进程组。 |
| `CB_BATON_CANCEL_GRACE_S` | `2` | `cb_cancel` 发出 `session/cancel` 后等待 ACP 自行结束的秒数；之后强杀。 |
| `CB_BATON_KILL_GRACE_S` | `1` | SIGTERM 组后等待退出的秒数；之后 SIGKILL。 |
| `CB_BATON_WAIT_MAX_S` | `50` | `cb_wait`/`cb_dispatch` 单次等待上限；应小于 Codex 的 `tool_timeout_sec`。 |
| `CB_BATON_IDLE_TTL_S` | `600` | 空闲会话子进程保留秒数；到期由 reaper 关闭（会话记录保留，后续可 `session/load`）。 |
| `CB_BATON_IDLE_SWEEP_S` | `15` | reaper 扫描间隔秒数。 |
| `CB_BATON_MAX_FINAL_CHARS` | `8000` | `cb_wait`/`cb_dispatch` 的 `final_text` 上限；核心流式缓存上限为该值 + 2000 字符。 |
| `CB_BATON_MAX_STATUS_CHARS` | `600` | `cb_status` 文本和 `progress_text` 上限。 |
| `CB_BATON_MAX_TOOL_CALLS` | `12` | 返回的工具调用摘要数量上限。 |
| `CB_BATON_MAX_TASK_CHARS` | `120000` | 单次 `task` 最大字符数。 |
| `CB_BATON_MAX_LINE_BYTES` | `4194304` | ACP stdout 单行上限；超长行丢弃并计数，防内存膨胀。 |
| `CB_BATON_DEBUG` | `0` | `1` 时向 stderr 输出生命周期日志（只含方法名/pid/计数器，不输出 stdout 横幅、原始 stderr 或凭据）。 |

## 模型和历史

不设置 `CB_BATON_MODEL` 或 `CB_BATON_EFFORT` 时，可按任务指定模型和强度。显式环境值或 CLI 参数会锁定对应选项，冲突时拒绝派单。默认模型为 `deepseek-v4.1-flash`。可选的 `CB_BATON_HISTORY_DIR` 见[跨进程恢复](history.md)。
