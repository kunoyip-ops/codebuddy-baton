# 安装、更新与卸载（v0.2.0-beta.5）

`codebuddy-baton` 自带跨平台安装器，入口统一为 `scripts/install.py`，支持四个子命令：

| 子命令 | 作用 |
|---|---|
| `install` | 首次安装，或幂等重装/覆盖安装 |
| `update` | 从**新下载并解压到本地的发布包**更新已有安装（不联网下载） |
| `uninstall` | 删除程序文件、启动器与 Codex MCP 注册，**保留数据** |
| `doctor` | 只读自检（不登录、不联网、不读取凭据） |

支持 **macOS / Windows 的 x64 / arm64**，要求 **Python 3.11+**。只使用 Python 标准库。

安装器做的事：

- 把发布包里的 `cb_baton/` 和 `bin/` 复制到用户目录，并写入安装清单 `meta.json`；
- 在用户 bin 目录生成 `codebuddy-baton` 启动器（Windows 为 `codebuddy-baton.cmd`）；
- 幂等注册 Codex MCP server `[mcp_servers.codebuddy-baton]`，**保留其余所有配置与注释**；
- 每次实际改写 Codex 配置前先生成带时间戳的备份；覆盖非本工具管理的内容前必须 `--force`；
- 检测平台/架构、Python 与独立 CodeBuddy Code CLI；只有**明确同意**才调用官方 npm 包；
- 给出登录引导，但**绝不代登录、不读取/保存账号凭证**。

默认设置：

| 项 | 默认值 |
|---|---|
| 审批模式 `CB_BATON_APPROVAL` | `native`（本机原生对话框；仅明确点击“仅允许一次”才放行）；可选 `reject`（全部拒绝）或 `hybrid`（仅自动放行 cwd 内安全的 txt/md/rst 读取与新建小文本写入，其余转人工） |
| 审批渠道 `CB_BATON_APPROVAL_CHANNEL` | `silent`（不弹窗，未授权则拒绝）、`auto`（默认旧行为）或 `client`（hybrid/native 的人工确认只走关联活跃 `cb_dispatch`/`cb_wait` 的 MCP form elicitation，不调用系统弹窗；异步审批有界等待该 run 的 `cb_wait` 接管，无能力/拒绝/超时/取消/过期 fail closed） |
| 默认模型 | `deepseek-v4.1-flash`（服务内置默认；默认**不写** `CB_BATON_MODEL`，不锁定，可按任务切换） |
| workspace home `CB_BATON_WORKSPACE_HOME` | `<data-dir>/workspaces`，安装时自动创建 |
| `CB_BATON_APPROVAL_TIMEOUT_S` | `120` |
| `CB_BATON_WAIT_MAX_S` / `CB_BATON_RUN_TIMEOUT_S` / `CB_BATON_MAX_FINAL_CHARS` | `3500` / `7200` / `8000` |
| Codex `tool_timeout_sec` | `3600` |

**模型锁定语义（`CB_BATON_MODEL`）**：服务把 `CB_BATON_MODEL` 当作**强制锁定**变量（优先于任务级 `model` 参数）。因此安装器在模型为默认值 `deepseek-v4.1-flash` 时**不写** `CB_BATON_MODEL`，直接使用服务内置同名默认，任务仍可按需切换模型；只有 `--model` 选择**非默认值**时才写入 `CB_BATON_MODEL="<模型>"` 强制锁定，此时指定不同的任务级 `model` 会返回冲突错误。恢复按任务切换：重新运行 `./install.sh`（不传 `--model` 即使用默认值），或运行 `python3.11 scripts/install.py install --model deepseek-v4.1-flash` / `update --model deepseek-v4.1-flash`；安装器会先备份配置，再从受管 env 中移除 `CB_BATON_MODEL`。`doctor` 的 `model` 检查项和 `--json` 结果的 `model_lock` 会显示当前锁定状态。

## 1. 快速开始

### macOS

在发布包/源码根目录运行：

```sh
./install.sh
```

或指定解释器直接运行安装器：

```sh
python3.11 scripts/install.py install
```

入口脚本按 `python3.14`、`python3.13`、`python3.12`、`python3.11`、`python3`、`python` 的顺序寻找 **>= 3.11** 的解释器；也可以用 `CB_BATON_PYTHON=/absolute/path/to/python3.11 ./install.sh` 指定。

### Windows（PowerShell 5.1+ / PowerShell 7+）

```powershell
.\install.ps1
```

或：

```powershell
py -3 scripts\install.py install
```

入口脚本优先尝试 `py -3`、`py -3.11`，再尝试 `python`、`python3`；也可设置环境变量 `CB_BATON_PYTHON`。

安装完成后请**重新启动 Codex 会话**，让新的 MCP 配置生效。

## 2. 默认安装位置

| 用途 | macOS | Windows |
|---|---|---|
| 程序安装目录 | `~/.local/share/codebuddy-baton` | `%LOCALAPPDATA%\codebuddy-baton\app` |
| 启动器目录（wrapper） | `~/.local/bin` | `%LOCALAPPDATA%\codebuddy-baton\bin` |
| 数据目录（卸载保留） | `~/.codebuddy-baton` | `%USERPROFILE%\.codebuddy-baton` |
| 默认 workspace home | `~/.codebuddy-baton/workspaces` | `%USERPROFILE%\.codebuddy-baton\workspaces` |
| Codex 配置 | `$CODEX_HOME/config.toml`，否则 `~/.codex/config.toml` | 同左 |
| 安装备份 | `<数据目录>/backups/install-<旧版本>-<时间戳>/` | 同左 |
| Codex 配置备份 | 配置同目录的 `config.toml.bak.<时间戳>` | 同左 |

安装目录只包含：

```text
<install-dir>/
├── cb_baton/            # 包的 .py 文件（不含 __pycache__、*.pyc）
├── bin/codebuddy-baton
└── meta.json            # 安装记录、文件清单（含 sha256）与设置
```

把启动器目录加入 `PATH` 后可直接运行 `codebuddy-baton`。安装器不会修改 shell 配置文件或系统 `PATH`，只会在探测到不在 `PATH` 时给出提示。

隔离安装或自定义位置时，所有路径都可以通过命令行选项或环境变量覆盖，例如带空格的路径：

```sh
python3.11 scripts/install.py install \
  --install-dir "$HOME/My Apps/install dir" \
  --bin-dir "$HOME/My Apps/user bin" \
  --data-dir "$HOME/My Apps/data dir" \
  --workspace-home "$HOME/My Apps/data dir/workspaces" \
  --codex-config "$HOME/My Apps/codex home/config.toml"
```

路径内部一律作为独立 argv 传递，不经过 shell 拼接，因此空格、中文路径都是安全的。

## 3. 命令参考

所有子命令都支持以下选项（写在子命令之后）：

| 选项 | 说明 |
|---|---|
| `--install-dir PATH` | 安装目录 |
| `--bin-dir PATH` | 启动器 wrapper 目录 |
| `--data-dir PATH` | 数据/备份目录（卸载不删除） |
| `--workspace-home PATH` | 默认 workspace home |
| `--codex-config PATH` | Codex 的 `config.toml` |
| `--cli PATH` | 指定独立 CodeBuddy Code CLI 的路径（会解析为绝对路径并校验） |
| `--json` | 输出机器可读 JSON 结果 |
| `--version`（顶层） | 打印安装器版本（`0.2.0-beta.5`） |

### 3.1 `install`

```sh
./install.sh [install 选项]
# 等价于：python3.11 scripts/install.py install [install 选项]
```

| 选项 | 说明 |
|---|---|
| `--source DIR` | 本地发布包/源码目录，默认是本安装器所在发布包的根目录 |
| `--model MODEL` | 模型选择，缺省 `deepseek-v4.1-flash`（默认**不写** `CB_BATON_MODEL`，不锁定）；传非默认值会写入 `CB_BATON_MODEL` 强制锁定 |
| `--approval MODE` | `native`、`reject` 或 `hybrid`，缺省 `native` |
| `--preauth off/project` | 默认 off；project 仅与 hybrid 和 client 或 silent 搭配生效。更新时保留已注册的设置。 |
| `--approval-channel CHANNEL` | `auto`、`client` 或 `silent`，缺省 `auto`（也可用环境变量 `CB_BATON_APPROVAL_CHANNEL`，命令行优先） |
| `--install-cli` | **明确同意**在未检测到 CLI 时由安装器执行官方 npm 安装 |
| `--no-install-cli` | 不执行、也不询问 npm 安装 |
| `--codex` / `--no-codex` | 注册 Codex MCP（install 默认） / 完全不修改 Codex 配置 |
| `--force` | 明确覆盖非本安装器管理的同名 Codex server、非空安装目录或启动器（都会先备份） |

行为要点：

- 从 `--source`（默认是当前发布包）的 `cb_baton/` 与 `bin/` 复制文件，先写入同文件系统的临时暂存目录，再整体替换安装目录；旧安装目录完整复制到 `<data-dir>/backups/` 后才替换。
- 首次写入 Codex 注册前，如果目标位置已有**同名但不是本安装器管理**的 `[mcp_servers.codebuddy-baton]`，默认报错停止（不安装任何文件、不调用 npm）；确认覆盖需加 `--force`，原配置会先被备份。安装目录非空且没有有效 `meta.json`、启动器位置存在非本安装器管理的文件时同理。
- 原 Codex 配置不是合法 TOML、是符号链接、或同名 server 使用了无法安全改写的非标准表格式（例如内联表）时，会拒绝修改，原文件保持不变。
- 重复执行 `install` 是幂等的：如果最终注册内容完全一致，不改写配置、不生成新备份。
- 模型锁定：不传 `--model`（或显式传 `deepseek-v4.1-flash`）时，受管 env 中不包含 `CB_BATON_MODEL`，使用服务内置默认、可按任务切换；传非默认模型时写入 `CB_BATON_MODEL`。重新安装为默认值会移除之前的锁定（配置有变化时先备份）。
- 审批模式：`--approval` 显式指定 `native`、`reject` 或 `hybrid`（也可通过环境变量 `CB_BATON_APPROVAL` 提供，命令行优先）；缺省 `native`。`hybrid` 只自动放行低风险文档读写，其余请求需人工确认或由 silent 拒绝。`--approval-channel client`（或环境变量 `CB_BATON_APPROVAL_CHANNEL=client`）会让 `hybrid`/`native` 的人工确认只走 MCP client form elicitation、绝不调用系统弹窗。
- 未检测到 CLI 且没有明确同意安装时，安装仍可完成（退出码 0），但会给出提示；此时配置中不写 `CB_BATON_CLI`，自检会把 CLI 标为未通过。

`--install-cli`、交互式同意与登录说明见第 4 节。

### 3.2 `update`

`update` **只从本地的新发布包执行**，不会下载任何东西。先下载并解压新版本，然后使用**新发布包内**的安装器：

```sh
# macOS：在解压后的新发布包根目录
python3.11 scripts/install.py update

# 也可以显式指定本地新发布包目录
python3.11 scripts/install.py update --source "/absolute/path/to/new release package"
```

```powershell
# Windows：在解压后的新发布包根目录
py -3 scripts\install.py update
```

说明：

- `scripts/install.py update` 默认以该脚本所在发布包根目录作为新文件来源，不需要联网；`--source` 只接受本地目录，任何 `://` 地址都会被拒绝。
- 已有安装位置、`bin-dir`、`data-dir`、`workspace-home`、Codex 配置路径都从现有 `meta.json` 读取，**update 不迁移位置**；需要换位置请先 `uninstall` 再 `install`。用 `--install-dir` 可以指定要更新哪一个安装。
- 更新前完整备份旧安装目录到 `<data-dir>/backups/install-<旧版本>-<时间戳>/`；替换后再次写入启动器并幂等刷新 Codex 注册（如内容有变化，配置备份规则同上）。
- 模型选择：`update` 不带 `--model` 时沿用 `meta.json` 中已有的选择（若是非默认模型则继续保持 `CB_BATON_MODEL` 锁定）。`update --model deepseek-v4.1-flash` 解除锁定（从受管 env 移除 `CB_BATON_MODEL`，改配置前备份）；`update --model <非默认模型>` 写入/更新强制锁定。旧版安装器写入的默认 `CB_BATON_MODEL="deepseek-v4.1-flash"` 会被新安装器识别为过期注册，并在本次更新中移除（改配置前备份）。
- 审批模式：`update` 不带 `--approval` 时沿用 `meta.json` 记录的模式，因此已有 `hybrid` 会被保留；若现有 Codex 注册中的模式更严格，则采用更严格者（保护强度 `reject` > `native` > `hybrid`），不会在更新时静默降低审批保护。显式传入 `--approval` 才覆盖。审批渠道 `update` 不带 `--approval-channel` 时保留现有 Codex 注册中的 `CB_BATON_APPROVAL_CHANNEL`（包括手动写入的 `client`）或 `meta.json` 中的 `approval_channel`，不会静默清回 `auto`。
- 文件、设置、注册完全一致时是真正的 no-op（`changed: false`，不生成备份、不改写配置）。
- 允许同版本重装（文件或设置变化时）；默认拒绝降级，确认降级加 `--allow-downgrade`。
- 新发布包内可以带新的 `cb_baton/`、`bin/`。更新不会删除数据目录与 workspace home。
- 更新后可运行 `doctor` 自检，并重新启动 Codex 会话。

### 3.3 `uninstall`

```sh
./uninstall.sh [uninstall 选项]
# 等价于：python3.11 scripts/install.py uninstall [uninstall 选项]
```

```powershell
.\uninstall.ps1 [uninstall 选项]
```

- 删除安装清单 `meta.json` 中记录的 `cb_baton/`、`bin/` 文件（内容与清单 sha256 一致时），清理空的程序子目录与安装目录；
- 仅当启动器内容与安装记录一致且包含本安装器标记时删除启动器；
- 从 Codex 配置移除本工具注册的 `[mcp_servers.codebuddy-baton]` 及其 `.env` 子表（修改前先生成 `config.toml.bak.<时间戳>` 备份），其余配置原样保留；
- **保留**数据目录、workspace home、所有工作区文件、安装备份、Codex 配置备份；`uninstall` 绝不删除这些数据；
- 若某个程序文件在安装后被用户修改、启动器被改动，或 Codex 中同名 server 已不是本安装器管理的内容：默认跳过并报告冲突，退出码为 1；处理冲突后可重试。`--force` 会先把被修改的程序文件/启动器备份到 `<data-dir>/backups/uninstall-<时间戳>/`，把被修改的 Codex 配置备份到配置同目录后再删除；
- `--no-codex`：完全不修改 Codex 配置（不注销注册）；
- 重复运行是幂等的：程序目录和注册已不存在时返回成功，不生成新备份；
- 如果目录存在非本安装器管理的文件且缺少有效 `meta.json`，会拒绝卸载（不会误删其他目录）。

### 3.4 `doctor`

```sh
python3.11 scripts/install.py doctor [--install-dir PATH] [--cli PATH] [--json]
```

`doctor` 是只读的，不创建/修改文件，不登录，不发起模型请求，不联网。它检查：

| 检查项 | 内容 |
|---|---|
| `python` | 当前解释器 >= 3.11 |
| `platform` | 平台与架构是否受支持（macOS/Windows，x64/arm64） |
| `install` | `meta.json` 可读，清单中每个文件存在且 sha256 与安装时一致 |
| `version`（可选信息） | 已安装版本与当前安装器版本不同时提示可更新 |
| `workspace_home` / `data_dir` | 目录存在且可写 |
| `wrapper` / `python_command` | 启动器存在且哈希符合安装记录；MCP 使用的 Python 可执行文件存在 |
| `cli` | 能定位到可用的独立 CodeBuddy Code CLI（仅执行 `--version` 探测） |
| `model` | 仅信息：显示模型是否通过 `CB_BATON_MODEL` 强制锁定；默认模型未锁定，可按任务切换 |
| `codex` | 注册存在且与安装设置/当前检测到的 CLI 一致；安装时用 `--no-codex` 则跳过并说明 |
| `npm` | 仅信息：是否可在 PATH 中找到 |
| `login` | 永远 `auth_verified=false`：未验证登录、不读取凭据 |

退出码：`0` 表示所有错误级检查通过；`1` 表示存在失败项或命令失败；`2` 表示用法错误或 Python < 3.11。缺少 CLI、注册漂移、安装文件损坏都会使 `doctor` 返回 1；CLI 缺失导致自检失败时，`install` 仍可能返回 0（因为没有明确要求安装 CLI）。

`--json` 结果主要字段：

```json
{
  "command": "doctor",
  "ok": true,
  "version": "0.2.0-beta.5",
  "installed_version": "0.2.0-beta.5",
  "checks": [{"name": "install", "ok": true, "message": "..."}],
  "summary": {"ok": true, "checks": 12, "errors": 0, "warnings": 0},
  "login": {"auth_verified": false, "guidance": "..."},
  "cli": {"found": true, "path": "...", "version": "..."}
}
```

## 4. CLI 检测、npm 安装同意与登录

### 4.1 检测顺序

1. `--cli PATH`（显式指定；会解析为绝对路径）；
2. 已有安装记录中的 `cli_path`（仅 `update`/`doctor` 使用；`install` 不用旧记录）；
3. 环境变量 `CB_BATON_CLI`；
4. `PATH` 中的 `codebuddy`；
5. `npm prefix -g` 指向的全局 bin 目录中的 `codebuddy`。

候选必须是可执行普通文件，且只运行 `--version` 验证（退出码 0 且有输出）。IDE 启动器（`codebuddy-ide-cli` 或 `.../extensions/genie/ide-cli/...`）会被拒绝。安装器写入注册的 `CB_BATON_CLI` 是解析后的绝对路径。

### 4.2 缺失时仅在明确同意后安装官方 npm 包

如果所有候选都不可用：

- 默认**不安装**。非交互环境（包括 `--json`）只记录提示，绝不自动执行 npm；
- 交互终端下会询问：`是否允许现在运行官方 npm 命令安装 @tencent-ai/codebuddy-code？[y/N]`，**默认否**；只有明确输入 `y`/`yes`/`是` 才继续；
- 非交互环境可用 `--install-cli` **明确同意**；`--no-install-cli` 则关闭询问和安装；
- 同意后执行（直接 argv，不经 shell）：

  ```text
  npm install -g @tencent-ai/codebuddy-code
  ```

  仅当 `npm` 可用时才能执行；npm 缺失会报错并停止，不会自动安装 Node.js；
- 安装命令失败、或安装后仍定位不到可用的 `codebuddy` 时，安装器报错退出（退出码 1），不会写入成功结果；
- 安装成功后重新定位 CLI，并把其路径写入 `CB_BATON_CLI`。

安装器除了这一条经同意的 `npm install -g @tencent-ai/codebuddy-code` 之外，不执行任何联网命令。

### 4.3 登录引导（不代登录）

安装/更新完成时以及 `doctor` 都会提示：

> 登录未验证：安装器不代登录，也不读取或保存凭证；请手动运行 `codebuddy` 并按官方登录提示完成登录。

- 安装器不运行登录命令、不打开登录页、不读取 token/Keychain/`~/.codebuddy` 配置，也不验证登录状态；JSON 中的 `login.auth_verified` 恒为 `false`。
- 如果安装时没有检测到 CLI，之后手动安装了 CLI 或者完成了登录，请重新运行 `install`（或 `update`）以刷新 Codex 注册里的 `CB_BATON_CLI`，再用 `doctor` 自检。

## 5. Codex MCP 注册

注册内容位于 `config.toml` 中一对标记注释之间（示例使用占位绝对路径）：

```toml
# >>> codebuddy-baton installer managed block >>>
# Managed by the codebuddy-baton installer; this server block can be refreshed by re-running install/update.
[mcp_servers.codebuddy-baton]
command = "/absolute/path/to/python3.11"
args = ["/absolute/path/to/install/bin/codebuddy-baton"]
cwd = "/absolute/path/to/install"
tool_timeout_sec = 3600

[mcp_servers.codebuddy-baton.env]
CB_BATON_INSTALL_DIR = "/absolute/path/to/install"
CB_BATON_APPROVAL = "native"
CB_BATON_APPROVAL_CHANNEL = "client"
CB_BATON_APPROVAL_TIMEOUT_S = "120"
CB_BATON_WORKSPACE_HOME = "/absolute/path/to/data/workspaces"
# 默认模型 deepseek-v4.1-flash 不写 CB_BATON_MODEL；仅非默认 --model 时才在此写入锁定值。
CB_BATON_WAIT_MAX_S = "3500"
CB_BATON_RUN_TIMEOUT_S = "7200"
CB_BATON_MAX_FINAL_CHARS = "8000"
CB_BATON_CLI = "/absolute/path/to/standalone/codebuddy"
# Login is never automated and no credentials are stored here by the installer.
# <<< codebuddy-baton installer managed block <<<
```

- `command` 是安装时使用的 Python 解释器绝对路径，`args[0]` 是安装目录内的入口脚本；`cwd` 是安装目录。
- `CB_BATON_INSTALL_DIR` 兼作“本安装器管理”的标记，路径变化时据此识别旧注册；它不被运行时配置读取。
- 默认模型 `deepseek-v4.1-flash` 不会出现在 env 中：使用服务内置默认，**不锁定**，任务可按需切换 `model`。只有 `--model` 选择非默认模型时才写 `CB_BATON_MODEL = "<非默认模型>"`；服务将该变量视为**强制锁定**，会覆盖任务级 `model` 选择。重新安装/更新为默认值会移除这一行。
- `CB_BATON_APPROVAL` 为 `native`、`reject` 或 `hybrid`；安装器默认写 `native`。`update` 不带 `--approval` 时保留已有模式并取记录与现有注册中更严格者，不降低审批保护。`CB_BATON_APPROVAL_CHANNEL` 可选 `auto`/`client`/`silent`，非 `auto` 时写入注册，`update` 保留已有渠道设置。
- `CB_BATON_ROOTS` 不自动设置：运行时支持只配置 `CB_BATON_WORKSPACE_HOME`，或由用户自行配置静态白名单。不要把 workspace home 与 `CB_BATON_ROOTS` 设为重叠路径。
- 幂等编辑方式：只删除/替换 `[mcp_servers.codebuddy-baton]` 与 `[mcp_servers.codebuddy-baton.env]` 两个表节（以及标记块）；其他 MCP server（包括 `codebuddy-baton-mock`）、顶层配置、注释、多行字符串全部保留。表头扫描会跳过字符串内部，避免误改其中看起来像表头的文本。结果会再用 TOML 解析校验一次。
- 配置写入使用文件锁 + 同目录临时文件 `os.replace` 原子替换，尽量降低与用户或其他工具并发编辑的冲突。
- 修改前备份命名为 `config.toml.bak.<UTC 时间戳>`（与配置文件同目录，权限 0600）；备份只增不删。
- 若同名 server 不是本安装器管理的，默认拒绝；`--force` 才覆盖/删除（先备份）。卸载时若同名 server 已被替换成用户自己的内容，默认保留并报告冲突，不删除用户配置。
- 安装时使用 `--no-codex` 则不读写 Codex 配置；`update` 默认沿用上次是否注册的设置，也可显式 `--codex` / `--no-codex`。

配置文件位置优先级：`--codex-config` > 环境变量 `CB_BATON_CODEX_CONFIG` > `$CODEX_HOME/config.toml` > `~/.codex/config.toml`。

## 6. 环境变量（安装器相关）

| 环境变量 | 作用 |
|---|---|
| `CB_BATON_INSTALL_DIR` | 默认安装目录（可被 `--install-dir` 覆盖） |
| `CB_BATON_BIN_DIR` | 默认启动器目录（可被 `--bin-dir` 覆盖） |
| `CB_BATON_DATA_DIR` | 默认数据目录（可被 `--data-dir` 覆盖） |
| `CB_BATON_WORKSPACE_HOME` | 默认 workspace home；未设置时为 `<data-dir>/workspaces` |
| `CB_BATON_CODEX_CONFIG` | 默认 Codex 配置文件路径 |
| `CB_BATON_CLI` | 一个 CLI 候选（会校验；无效候选被忽略并提示） |
| `CODEX_HOME` | 未显式指定时，Codex 配置默认为 `$CODEX_HOME/config.toml` |
| `CB_BATON_PYTHON` | 入口 shell/PowerShell 脚本强制使用的 Python 解释器路径 |
| `CB_BATON_APPROVAL` | 安装时写入注册的审批模式（默认 `native`；`--approval` 优先；`update` 保留已有模式且不降低保护） |
| `CB_BATON_APPROVAL_CHANNEL` | 可选 `auto`/`client`/`silent`；非 `auto` 时写入注册；`update` 保留已有（含手动写入）的渠道设置 |
| `CB_BATON_MODEL` | 强制锁定变量：安装器仅在 `--model` 为**非默认**模型时写入；默认 `deepseek-v4.1-flash` 时留空，由服务内置默认生效并允许按任务切换。未设置时服务使用内置默认 `deepseek-v4.1-flash` |

`update` 和 `uninstall` 优先使用安装记录 `meta.json` 里的路径（`uninstall` 后 meta 不存在时回退到选项/环境变量/默认值）；`update` 不接受与记录不一致的目录覆盖。`doctor` 有安装记录时以记录为准，`--install-dir` 可指定要检查的安装位置，`--cli` 可作为诊断用的额外 CLI 候选。

## 7. 退出码与 JSON 输出

| 退出码 | 含义 |
|---|---|
| `0` | 命令完成；`doctor` 所有错误级检查通过；`uninstall` 没有冲突 |
| `1` | 操作失败、冲突保护、校验失败、`doctor` 存在失败项或 `uninstall` 存在未处理冲突 |
| `2` | 命令行用法错误；Python < 3.11；入口脚本找不到满足要求的 Python |

使用 `--json` 时 stdout 只有一个 JSON 对象；出错时为：

```json
{"command": "install", "ok": false, "error": "..."}
```

成功时 `install` / `update` 结果包含：`ok`、`changed`、`version`、`install_dir`、`bin_dir`、`data_dir`、`workspace_home`、`codex_config`、`codex`（`action`/`changed`/`backup`/`config_path`）、`cli`（`found`/`path`/`version`/`installed_now`）、`install_backup`、`wrapper`、`defaults`（`model`/`approval`）、`approval_channel`、`model_lock`、`warnings`、`login`（`auth_verified: false`）与 `self_check`。`update` 另有 `previous_version`。

`model_lock` 形如 `{"default": "deepseek-v4.1-flash", "selected": "<选择/沿用的模型>", "locked": true|false}`：`locked=true` 表示注册里写了 `CB_BATON_MODEL`（强制锁定，任务级 model 切换会被覆盖）；默认模型时 `locked=false`，受管 env 中没有 `CB_BATON_MODEL`。

`uninstall --json` 包含 `removed_files`、`removed_wrapper`、`codex`、`retained`（`data_dir`/`workspace_home`）、`backups`、`conflicts`、`warnings`、`notes`。

`meta.json` 记录（供 `update`/`uninstall`/`doctor` 与人工排障使用）：`schema`、`name`、`version`、`installed_at`、`updated_at`、`previous_version`（如适用）、`install_dir`、`bin_dir`、`data_dir`、`workspace_home`、`codex_config`、`codex_registered`、`python`、`python_version`、`cli_path`、`cli_version`、`model`、`approval`、`approval_channel`、`entry`、`files`（相对路径 → `{sha256, size}`）与 `wrapper`（`path`/`sha256`）。

## 8. 安全边界

- 安装器不写入系统目录、不修改 Codex/CodeBuddy 已安装应用、不修改用户 shell 配置或系统 PATH；
- 不读取或修改 CodeBuddy 的登录凭据、Keychain、token、`~/.codebuddy` 目录；不代登录；
- 不下载发布包；`update` 仅处理本地目录；唯一可能的网络动作是经明确同意的官方 npm CLI 安装；
- 拒绝把安装目录/启动器目录/数据目录/workspace home 设为文件系统根目录或用户主目录；拒绝互相嵌套的危险布局（启动器、数据、workspace、Codex 配置不能位于安装目录内等）；
- 代码同时支持 macOS 与 Windows 路径（包括空格、中文、Windows `.cmd` 启动器），在 Windows 使用 `.cmd` wrapper、`py` 启动器检测与 `msvcrt` 文件锁。

## 9. 离线测试

测试完全离线：CLI 与 npm 都是测试在临时目录内生成的 Python 假脚本，所有安装/配置都落在项目内的临时目录（`tests/_install_tmp/`，每个用例结束自动清理），不触碰真实用户配置、凭据、`.runtime` 或 `workspaces`。

```sh
python3.11 -B -m unittest discover -s tests -p "test_install.py" -v
```

覆盖：带空格/中文路径的首次安装、幂等重装、更新注册与备份、多行字符串误判防护、非法 TOML 拒绝、同名 server/安装目录/启动器冲突与 `--force` 备份、卸载保留数据与幂等卸载、修改文件/注册冲突保护、CLI 从 PATH 探测与 IDE 启动器拒绝、非交互不自动 npm、`--install-cli` 明确同意、缺少 npm 的失败处理、交互式同意（y/n/默认否）、`update` 从新本地发布包运行/no-op/远程地址拒绝/无安装拒绝/降级保护、`doctor` 完整性/CLI/配置漂移检查、入口脚本转发，模型锁定行为（默认值不写 `CB_BATON_MODEL`、非默认值写入锁定、`install`/`update` 重置默认值解锁并备份配置、旧版安装器写入的默认锁定被更新移除、`doctor`/`model_lock` 状态报告），以及审批模式/渠道行为（支持 `hybrid`、`update` 保留 `hybrid` 且不降低审批保护、更新保留手动写入的 `CB_BATON_APPROVAL_CHANNEL=client`）。Windows 上的 PowerShell 入口测试会在 Windows CI 实际执行。

## 10. 常见问题

- **`doctor` 的 `cli` 失败**：安装/登录 CodeBuddy Code CLI 后重新运行 `install`（或 `update`）刷新配置；若由安装器安装，使用 `--install-cli` 明确同意，或用 `--cli /absolute/path/to/codebuddy`。
- **`codex` 检查提示注册不一致**：手动改过配置或切换过 CLI；重新运行 `install`/`update` 会备份并刷新受管块。
- **想按任务切换模型？** 不要用非默认 `--model` 安装。运行 `./install.sh`（不传 `--model`）或 `python3.11 scripts/install.py update --model deepseek-v4.1-flash` 解除锁定，然后重启 Codex 会话；用 `doctor` 的 `model` 检查项确认 `locked=false`。若当前是被旧版安装器写入的默认 `CB_BATON_MODEL="deepseek-v4.1-flash"`，重新运行 `install`/`update` 即可移除，配置有变化前会先备份。
- **`启动器不存在/被修改`**：重新运行 `install` 或 `update` 可重写启动器。
- **安装目录保留未删除**：目录中存在被修改或未识别的文件；查看 `uninstall --json` 的 `conflicts`/`warnings`，确认后使用 `--force`（会先备份被修改文件）。
- **想完全清除数据**：`uninstall` 后手动删除数据目录（默认 `~/.codebuddy-baton`，其中包含 `workspaces/` 与 `backups/`）。
- **升级提示 `拒绝降级`**：使用了比现有版本更旧的发布包；确认要降级时加 `--allow-downgrade`。

## Beta 4 历史目录

在新版解压目录运行 `python3 scripts/install.py update --history-dir "/absolute/private/history"`（Windows 用 `py -3`，并改为本机绝对路径）。首次安装也可给 install 脚本传相同参数。父目录必须存在；使用自己独占的目录，与工作区、项目根和安装目录分开。默认关闭。

更新时以当前注册的目录为准。使用 `--no-history` 取消登记，不删除已有文件。两项互斥。运行 `python3 scripts/install.py doctor` 查看目录状态，重启 MCP 生效。详见[历史与本地账本](history.md)。
