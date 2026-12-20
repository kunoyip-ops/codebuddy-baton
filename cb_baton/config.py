"""Configuration for codebuddy-baton.

Only explicitly named environment variables are read.  No credentials, user
configuration files, IDE settings, or installed application files are read.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .history import validate_history_dir
from .models import DEFAULT_MODEL, validate_effort_value, validate_model_value

BACKEND_MODES = ("auto", "acp", "mock")
APPROVAL_MODES = ("reject", "native", "hybrid")
APPROVAL_CHANNELS = ("auto", "client", "silent")
PREAUTH_MODES = ("off", "project")
DEFAULT_CLI_ARGS = ("--acp",)


@dataclass(frozen=True)
class Config:
    mode: str
    cli_path: str | None
    cli_args: tuple[str, ...]
    cli_error: str | None
    roots: tuple[Path, ...]
    roots_error: str | None
    workspace_home: Path | None
    workspace_home_error: str | None
    approval_mode: str
    approval_timeout_s: float
    init_timeout_s: float
    session_timeout_s: float
    run_timeout_s: float
    cancel_grace_s: float
    kill_grace_s: float
    wait_max_s: float
    idle_ttl_s: float
    idle_sweep_s: float
    max_final_chars: int
    max_status_chars: int
    max_tool_calls: int
    max_task_chars: int
    max_line_bytes: int
    debug: bool
    errors: tuple[str, ...]
    mock_python: str
    mock_script: str
    cli_base_args: tuple[str, ...] = ()
    cli_model: str | None = None
    cli_effort: str | None = None
    configured_model: str | None = None
    configured_effort: str | None = None
    model_source: str = "default"
    effort_source: str | None = None
    help_timeout_s: float = 10.0
    history_dir: Path | None = None
    history_error: str | None = None
    max_interactive_rounds: int = 8
    max_question_chars: int = 4000
    approval_channel: str = "auto"
    preauth: str = "off"
    persist_titles: bool = False

    @property
    def cli_usable(self) -> bool:
        return self.cli_path is not None and self.cli_error is None

    @property
    def default_model(self) -> str:
        """Effective configured model, falling back to the documented default."""
        return self.configured_model or DEFAULT_MODEL

    @property
    def default_effort(self) -> str | None:
        """Explicitly configured effort, or None to let the CLI use its default."""
        return self.configured_effort

    @property
    def backend(self) -> str | None:
        """Resolved backend for this process (never silently falls back)."""
        if self.errors:
            return None
        if self.mode == "mock":
            return "mock" if self.mock_python and Path(self.mock_script).is_file() else None
        if self.cli_usable:
            return "acp"
        return None

    @property
    def ready_for_send(self) -> bool:
        workspace_home_ok = self.workspace_home is not None and self.workspace_home_error is None
        return self.backend is not None and not self.errors and (
            self.roots_error is None or workspace_home_ok
        )

    def spawn_command(
        self,
        mock_state_dir: str,
        *,
        model: str | None = None,
        effort: str | None = None,
        team: bool = False,
    ) -> tuple[list[str], dict[str, str]]:
        """Return (argv, extra_env) for the resolved backend.

        The real CLI is spawned with the explicitly configured path and --acp
        only plus exactly one --model and at most one --effort flag.  We never
        search PATH or IDE installation directories.
        """
        resolved_model = self.default_model if model is None else model
        resolved_effort = self.default_effort if effort is None else effort
        flags = ["--model", resolved_model]
        if resolved_effort is not None:
            flags.extend(["--effort", resolved_effort])
        if team:
            flags.extend(["--swarm", "--subagent-permission-mode", "default"])
        if self.backend == "mock":
            env = {"PYTHONUNBUFFERED": "1", "CB_MOCK_STATE_DIR": mock_state_dir}
            return [self.mock_python, self.mock_script, "--acp", *flags], env
        if self.backend == "acp" and self.cli_path is not None:
            source = self.cli_base_args if self.cli_base_args else self.cli_args
            # Defensive re-strip so even a hand-built Config can never emit
            # duplicate --model/--effort flags.
            base, _m, _e, _problems = _strip_model_effort_args(list(source))
            return [self.cli_path, *base, *flags], {}
        raise RuntimeError("backend is not available")

    def help_command(self) -> list[str]:
        """Return argv for the read-only ``--help`` model discovery command."""
        if self.backend == "mock":
            return [self.mock_python, self.mock_script, "--help"]
        if self.backend == "acp" and self.cli_path is not None:
            return [self.cli_path, "--help"]
        raise RuntimeError("backend is not available")


def _float_env(
    env: Mapping[str, str], name: str, default: float, errors: list[str], minimum: float = 0.01
) -> float:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        errors.append(f"{name} 必须是数字")
        return default
    if not (value >= minimum) or value != value or value == float("inf"):
        errors.append(f"{name} 必须 >= {minimum}")
        return default
    return value


def _int_env(
    env: Mapping[str, str], name: str, default: int, errors: list[str], minimum: int = 1
) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        errors.append(f"{name} 必须是整数")
        return default
    if value < minimum:
        errors.append(f"{name} 必须 >= {minimum}")
        return default
    return value


def _bool_env(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = env.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _parse_roots(env: Mapping[str, str]) -> tuple[tuple[Path, ...], str | None]:
    raw = env.get("CB_BATON_ROOTS", "").strip()
    if not raw:
        return (), "CB_BATON_ROOTS 未配置（需要显式绝对目录白名单）"
    roots: list[Path] = []
    problems: list[str] = []
    for item in raw.split(os.pathsep):
        item = item.strip()
        if not item:
            continue
        p = Path(item)
        if not p.is_absolute():
            problems.append(f"白名单不是绝对路径: {item}")
            continue
        try:
            if not p.is_dir():
                problems.append(f"白名单目录不存在或不是目录: {item}")
                continue
            resolved = p.resolve(strict=True)
        except OSError as exc:
            problems.append(f"无法解析白名单 {item}: {exc.__class__.__name__}")
            continue
        if resolved == Path(resolved.anchor):
            problems.append(f"拒绝把文件系统根目录作为白名单: {resolved}")
            continue
        if resolved not in roots:
            roots.append(resolved)
    if problems:
        return (), "; ".join(problems)
    if not roots:
        return (), "CB_BATON_ROOTS 没有有效目录"
    return tuple(roots), None


def _strip_model_effort_args(
    args: list[str],
) -> tuple[tuple[str, ...], str | None, str | None, list[str]]:
    base: list[str] = []
    seen_model = False
    seen_effort = False
    model: str | None = None
    effort: str | None = None
    problems: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        flag: str | None = None
        value: str | None = None
        consumed = 1
        if arg == "--model":
            flag = "--model"
        elif arg.startswith("--model="):
            flag = "--model"
            value = arg.split("=", 1)[1]
        elif arg == "--effort":
            flag = "--effort"
        elif arg.startswith("--effort="):
            flag = "--effort"
            value = arg.split("=", 1)[1]
        if flag is None:
            base.append(arg)
            i += 1
            continue
        if flag == "--model":
            if seen_model:
                problems.append("重复的 --model flag")
            seen_model = True
        else:
            if seen_effort:
                problems.append("重复的 --effort flag")
            seen_effort = True
        if value is None:
            if i + 1 >= len(args) or args[i + 1].startswith("-"):
                problems.append(f"{flag} 缺少值")
                i += 1
                continue
            value = args[i + 1]
            consumed = 2
        try:
            if flag == "--model":
                validated = validate_model_value(value, field="--model")
                if model is None:
                    model = validated
            else:
                validated = validate_effort_value(value, field="--effort")
                if effort is None:
                    effort = validated
        except ValueError as exc:
            problems.append(str(exc))
        i += consumed
    return tuple(base), model, effort, problems


def _parse_cli(
    env: Mapping[str, str],
) -> tuple[
    str | None,
    tuple[str, ...],
    str | None,
    tuple[str, ...],
    str | None,
    str | None,
    list[str],
]:
    raw = env.get("CB_BATON_CLI", "").strip()
    args_raw = env.get("CB_BATON_CLI_ARGS_JSON", "").strip()
    args: list[str] = list(DEFAULT_CLI_ARGS)
    args_problem: str | None = None
    arg_errors: list[str] = []
    cli_model: str | None = None
    cli_effort: str | None = None
    base_args: tuple[str, ...] = tuple(args)
    if args_raw:
        try:
            loaded = json.loads(args_raw)
            if not isinstance(loaded, list) or not all(isinstance(x, str) for x in loaded):
                raise ValueError("must be a JSON array of strings")
            args = loaded
            if "--acp" not in args:
                args_problem = "CB_BATON_CLI_ARGS_JSON 必须包含 --acp"
            base_args, cli_model, cli_effort, arg_errors = _strip_model_effort_args(args)
            for flag_problem in _find_team_args(base_args):
                arg_errors.append(flag_problem)
            if arg_errors:
                detail = "; ".join(arg_errors)
                args_problem = f"{args_problem}; {detail}" if args_problem else detail
        except (ValueError, json.JSONDecodeError) as exc:
            args_problem = f"CB_BATON_CLI_ARGS_JSON 无效: {exc}"
    if not raw:
        return (
            None,
            tuple(args),
            args_problem or "CB_BATON_CLI 未配置（显式绝对路径，不自动发现）",
            base_args,
            cli_model,
            cli_effort,
            arg_errors,
        )
    p = Path(raw)
    if not p.is_absolute():
        return raw, tuple(args), "CB_BATON_CLI 必须是绝对路径", base_args, cli_model, cli_effort, arg_errors
    try:
        resolved = p.resolve(strict=True)
    except OSError:
        return raw, tuple(args), f"CB_BATON_CLI 不存在: {raw}", base_args, cli_model, cli_effort, arg_errors
    if not resolved.is_file():
        kind = "目录" if resolved.is_dir() else "非普通文件"
        return (
            raw,
            tuple(args),
            f"CB_BATON_CLI 不是可执行文件（{kind}）: {raw}",
            base_args,
            cli_model,
            cli_effort,
            arg_errors,
        )
    if not os.access(resolved, os.X_OK):
        return (
            raw,
            tuple(args),
            f"CB_BATON_CLI 没有可执行权限: {raw}",
            base_args,
            cli_model,
            cli_effort,
            arg_errors,
        )
    if resolved.name == "codebuddy-ide-cli" or "/extensions/genie/ide-cli/" in str(resolved):
        return (
            raw,
            tuple(args),
            "这是 CodeBuddy IDE CLI 启动器，不是支持 --acp 的独立 CodeBuddy Code CLI",
            base_args,
            cli_model,
            cli_effort,
            arg_errors,
        )
    if args_problem:
        return raw, tuple(args), args_problem, base_args, cli_model, cli_effort, arg_errors
    return raw, tuple(args), None, base_args, cli_model, cli_effort, arg_errors


def _find_team_args(args: list[str]) -> list[str]:
    """Refuse team flags in global CLI args so sessions cannot mix modes."""
    problems: list[str] = []
    for arg in args:
        if arg == "--swarm" or arg.startswith("--swarm="):
            problems.append(
                "CB_BATON_CLI_ARGS_JSON 不能包含 --swarm；请用 team=true 为新 ACP 会话显式请求"
            )
        elif arg == "--subagent-permission-mode" or arg.startswith(
            "--subagent-permission-mode="
        ):
            problems.append(
                "CB_BATON_CLI_ARGS_JSON 不能包含 --subagent-permission-mode；请用 team=true 按新会话请求"
            )
    return problems


def _parse_workspace_home(
    env: Mapping[str, str], roots: tuple[Path, ...]
) -> tuple[Path | None, str | None]:
    raw = env.get("CB_BATON_WORKSPACE_HOME", "").strip()
    if not raw:
        return None, None
    p = Path(raw)
    if not p.is_absolute():
        return None, "CB_BATON_WORKSPACE_HOME 必须是绝对路径"
    try:
        if not p.is_dir():
            return None, f"CB_BATON_WORKSPACE_HOME 不存在或不是目录: {raw}"
        resolved = p.resolve(strict=True)
    except OSError:
        return None, f"CB_BATON_WORKSPACE_HOME 无法解析: {raw}"
    if resolved == Path(resolved.anchor):
        return None, f"拒绝把文件系统根目录作为 workspace home: {resolved}"
    for root in roots:
        if resolved == root or root in resolved.parents or resolved in root.parents:
            return None, "CB_BATON_WORKSPACE_HOME 不能与 CB_BATON_ROOTS 重叠或互为父子目录"
    return resolved, None


def load_config(env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    errors: list[str] = []

    mode = env.get("CB_BATON_BACKEND", "auto").strip().lower() or "auto"
    if mode not in BACKEND_MODES:
        errors.append("CB_BATON_BACKEND 必须是 auto、acp 或 mock")
        mode = "invalid"

    (
        cli_path,
        cli_args,
        cli_error,
        cli_base_args,
        cli_model,
        cli_effort,
        cli_arg_errors,
    ) = _parse_cli(env)
    for problem in cli_arg_errors:
        errors.append(f"CB_BATON_CLI_ARGS_JSON: {problem}")

    env_model: str | None = None
    raw_model = env.get("CB_BATON_MODEL")
    if raw_model is not None and raw_model.strip() != "":
        try:
            env_model = validate_model_value(raw_model, field="CB_BATON_MODEL")
        except ValueError as exc:
            errors.append(str(exc))
    env_effort: str | None = None
    raw_effort = env.get("CB_BATON_EFFORT")
    if raw_effort is not None and raw_effort.strip() != "":
        try:
            env_effort = validate_effort_value(raw_effort, field="CB_BATON_EFFORT")
        except ValueError as exc:
            errors.append(str(exc))
    if env_model is not None and cli_model is not None and env_model != cli_model:
        conflict = "CB_BATON_MODEL 与 CB_BATON_CLI_ARGS_JSON 中的 --model 冲突"
        errors.append(conflict)
        cli_error = f"{cli_error}; {conflict}" if cli_error else conflict
    if env_effort is not None and cli_effort is not None and env_effort != cli_effort:
        conflict = "CB_BATON_EFFORT 与 CB_BATON_CLI_ARGS_JSON 中的 --effort 冲突"
        errors.append(conflict)
        cli_error = f"{cli_error}; {conflict}" if cli_error else conflict
    configured_model = env_model or cli_model
    configured_effort = env_effort or cli_effort
    model_source = "env:CB_BATON_MODEL" if env_model is not None else (
        "cli:--model" if cli_model is not None else "default"
    )
    effort_source = "env:CB_BATON_EFFORT" if env_effort is not None else (
        "cli:--effort" if cli_effort is not None else None
    )
    roots, roots_error = _parse_roots(env)
    workspace_home, workspace_home_error = _parse_workspace_home(env, roots)
    history_dir, history_error = validate_history_dir(
        env.get("CB_BATON_HISTORY_DIR", ""), roots, workspace_home
    )
    persist_titles = (
        env.get("CB_BATON_PERSIST_TITLES", "").strip().lower() == "1"
        and history_dir is not None
        and history_error is None
    )

    approval_mode = env.get("CB_BATON_APPROVAL", "reject").strip().lower() or "reject"
    if approval_mode not in APPROVAL_MODES:
        errors.append("CB_BATON_APPROVAL 必须是 reject、native 或 hybrid")
        approval_mode = "invalid"
    approval_channel = (
        env.get("CB_BATON_APPROVAL_CHANNEL", "auto").strip().lower() or "auto"
    )
    if approval_channel not in APPROVAL_CHANNELS:
        errors.append("CB_BATON_APPROVAL_CHANNEL 必须是 auto、client 或 silent")
        approval_channel = "invalid"
    preauth = env.get("CB_BATON_PREAUTH", "off").strip().lower() or "off"
    if preauth not in PREAUTH_MODES:
        errors.append("CB_BATON_PREAUTH 必须是 off 或 project")
        preauth = "invalid"
    approval_timeout_s = _float_env(env, "CB_BATON_APPROVAL_TIMEOUT_S", 120.0, errors, 0.05)

    init_timeout_s = _float_env(env, "CB_BATON_INIT_TIMEOUT_S", 60.0, errors, 0.05)
    session_timeout_s = _float_env(env, "CB_BATON_SESSION_TIMEOUT_S", 30.0, errors, 0.05)
    run_timeout_s = _float_env(env, "CB_BATON_RUN_TIMEOUT_S", 1800.0, errors, 0.05)
    cancel_grace_s = _float_env(env, "CB_BATON_CANCEL_GRACE_S", 2.0, errors, 0.01)
    kill_grace_s = _float_env(env, "CB_BATON_KILL_GRACE_S", 1.0, errors, 0.01)
    wait_max_s = _float_env(env, "CB_BATON_WAIT_MAX_S", 50.0, errors, 0.01)
    idle_ttl_s = _float_env(env, "CB_BATON_IDLE_TTL_S", 600.0, errors, 0.05)
    idle_sweep_s = _float_env(env, "CB_BATON_IDLE_SWEEP_S", 15.0, errors, 0.02)
    max_final_chars = _int_env(env, "CB_BATON_MAX_FINAL_CHARS", 8000, errors, 100)
    max_status_chars = _int_env(env, "CB_BATON_MAX_STATUS_CHARS", 600, errors, 50)
    max_tool_calls = _int_env(env, "CB_BATON_MAX_TOOL_CALLS", 12, errors, 1)
    max_task_chars = _int_env(env, "CB_BATON_MAX_TASK_CHARS", 120000, errors, 100)
    max_line_bytes = _int_env(env, "CB_BATON_MAX_LINE_BYTES", 4 * 1024 * 1024, errors, 1024)
    help_timeout_s = _float_env(env, "CB_BATON_HELP_TIMEOUT_S", 10.0, errors, 0.05)
    max_interactive_rounds = _int_env(env, "CB_BATON_MAX_INTERACTIVE_ROUNDS", 8, errors, 1)
    max_question_chars = _int_env(env, "CB_BATON_MAX_QUESTION_CHARS", 4000, errors, 200)
    debug = _bool_env(env, "CB_BATON_DEBUG", False)

    mock_script = str(Path(__file__).resolve().with_name("mock_acp.py"))
    mock_python = sys.executable or ""

    return Config(
        mode=mode,
        cli_path=cli_path,
        cli_args=cli_args,
        cli_error=cli_error,
        roots=roots,
        roots_error=roots_error,
        workspace_home=workspace_home,
        workspace_home_error=workspace_home_error,
        approval_mode=approval_mode,
        approval_timeout_s=approval_timeout_s,
        init_timeout_s=init_timeout_s,
        session_timeout_s=session_timeout_s,
        run_timeout_s=run_timeout_s,
        cancel_grace_s=cancel_grace_s,
        kill_grace_s=kill_grace_s,
        wait_max_s=wait_max_s,
        idle_ttl_s=idle_ttl_s,
        idle_sweep_s=idle_sweep_s,
        max_final_chars=max_final_chars,
        max_status_chars=max_status_chars,
        max_tool_calls=max_tool_calls,
        max_task_chars=max_task_chars,
        max_line_bytes=max_line_bytes,
        debug=debug,
        errors=tuple(errors),
        mock_python=mock_python,
        mock_script=mock_script,
        cli_base_args=cli_base_args,
        cli_model=cli_model,
        cli_effort=cli_effort,
        configured_model=configured_model,
        configured_effort=configured_effort,
        model_source=model_source,
        effort_source=effort_source,
        help_timeout_s=help_timeout_s,
        history_dir=history_dir,
        history_error=history_error,
        max_interactive_rounds=max_interactive_rounds,
        max_question_chars=max_question_chars,
        approval_channel=approval_channel,
        preauth=preauth,
        persist_titles=persist_titles,
    )
