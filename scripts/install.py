#!/usr/bin/env python3
"""codebuddy-baton installer: install / update / uninstall / doctor.

Standard library only.  Supports macOS and Windows (x64 / arm64) with
Python 3.11+.

Design notes:
  * The installer never downloads release packages.  ``update`` runs from a
    newly downloaded/extracted local package directory.
  * The only possible network-touching action is installing the official
    CodeBuddy Code CLI with ``npm install -g @tencent-ai/codebuddy-code`` and
    that happens ONLY after explicit consent (``--install-cli`` or an
    interactive "yes" answer to the prompt; the prompt defaults to No).
  * Login is never automated and no credential, token, keychain or private
    CodeBuddy configuration is read.
  * The Codex MCP registration lives in one managed block; unrelated TOML is
    preserved.  Every actual modification is preceded by a timestamped backup.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import platform as pyplatform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

try:  # Python 3.11+; import lazily-safe so an old interpreter gets a clear error.
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - only on Python < 3.11
    tomllib = None  # type: ignore[assignment]


TARGET_VERSION = "0.2.0-beta.4"
MIN_PYTHON = (3, 11)
PROJECT_NAME = "codebuddy-baton"
SERVER_NAME = "codebuddy-baton"
META_NAME = "meta.json"
DEFAULT_MODEL = "deepseek-v4.1-flash"
DEFAULT_APPROVAL = "native"
APPROVAL_CHOICES = ("native", "reject", "hybrid")
APPROVAL_CHANNELS = ("auto", "client", "silent")
DEFAULT_APPROVAL_CHANNEL = "auto"
PREAUTH_CHOICES = ("off", "project")
DEFAULT_PREAUTH = "off"
# Higher rank means stricter approval protection.  Updates without an explicit
# --approval must never silently weaken an existing setting.
APPROVAL_PROTECTION_RANK = {"hybrid": 1, "native": 2, "reject": 3}
CLI_NPM_PACKAGE = "@tencent-ai/codebuddy-code"
MANAGED_BEGIN = f"# >>> {PROJECT_NAME} installer managed block >>>"
MANAGED_END = f"# <<< {PROJECT_NAME} installer managed block <<<"
WRAPPER_MARKER = f"{PROJECT_NAME} installer managed wrapper"
LOGIN_GUIDANCE = (
    "登录未验证：安装器不代登录，也不读取或保存凭证；"
    "请手动运行 `codebuddy` 并按官方登录提示完成登录。"
)
TABLE_PATHS = (
    ["mcp_servers", SERVER_NAME],
    ["mcp_servers", SERVER_NAME, "env"],
)


class InstallError(Exception):
    """Expected, user-facing installer failure."""


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _unique_path(base: Path) -> Path:
    candidate = base
    n = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = base.with_name(f"{base.name}-{n}")
        n += 1
    return candidate


def _expand_path(raw: str | os.PathLike[str]) -> Path:
    try:
        p = Path(os.path.expanduser(str(raw)))
        if not p.is_absolute():
            p = Path.cwd() / p
        return p.resolve(strict=False)
    except (OSError, ValueError) as exc:
        raise InstallError(f"无法解析路径 {raw!r}：{exc}") from exc


def _is_within(child: Path, parent: Path) -> bool:
    """True when child equals parent or is located below it (resolved paths)."""
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _is_root(path: Path) -> bool:
    return path == Path(path.anchor)


def _home_dir(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    if os.name == "nt":
        raw = env.get("USERPROFILE") or env.get("HOME")
    else:
        raw = env.get("HOME") or env.get("USERPROFILE")
    if raw:
        return _expand_path(raw)
    return Path.home().resolve()


def _is_windows_host() -> bool:
    return os.name == "nt" or sys.platform.startswith("win")


def _python_executable() -> str:
    exe = sys.executable or shutil.which("python3") or shutil.which("python")
    if not exe:
        raise InstallError("无法确定当前 Python 解释器的绝对路径")
    return os.path.abspath(exe)


def python_supported(version_info: Sequence[int] | None = None) -> bool:
    vi = tuple(sys.version_info if version_info is None else version_info)
    return vi[:2] >= MIN_PYTHON


def _chmod_best_effort(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _ensure_dir(path: Path, mode: int = 0o700, label: str = "目录") -> None:
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_dir():
            raise InstallError(f"{label}已存在但不是普通目录：{path}")
    else:
        try:
            path.mkdir(parents=True, mode=mode, exist_ok=True)
        except OSError as exc:
            raise InstallError(f"无法创建{label} {path}：{exc}") from exc
    _chmod_best_effort(path, mode)


def _run_capture(argv: Sequence[str], timeout: float = 20.0) -> tuple[int | None, str, str]:
    """Run a local command without a shell. Returns (None, '', reason) on spawn errors."""
    args = [str(a) for a in argv]

    def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )

    try:
        cp = run(args)
        return cp.returncode, cp.stdout or "", cp.stderr or ""
    except OSError as exc:
        # Some Windows setups refuse to spawn .cmd/.bat shims directly.
        if os.name == "nt" and args and Path(args[0]).suffix.lower() in (".cmd", ".bat"):
            try:
                comspec = os.environ.get("ComSpec") or "cmd.exe"
                cp = run([comspec, "/d", "/c", *args])
                return cp.returncode, cp.stdout or "", cp.stderr or ""
            except (OSError, subprocess.SubprocessError) as exc2:
                return None, "", f"{exc2.__class__.__name__}: {exc2}"
        return None, "", f"{exc.__class__.__name__}: {exc}"
    except (OSError, subprocess.SubprocessError) as exc:
        return None, "", f"{exc.__class__.__name__}: {exc}"


# ---------------------------------------------------------------------------
# Platform / version parsing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlatformInfo:
    platform: str
    arch: str
    supported: bool
    detail: str


def detect_platform(platform_name: str | None = None, machine: str | None = None) -> PlatformInfo:
    raw = (platform_name or sys.platform).lower()
    if raw.startswith("win"):
        name = "windows"
    elif raw == "darwin":
        name = "macos"
    else:
        name = raw
    m = (machine or pyplatform.machine() or "").lower()
    arch = {"x86_64": "x64", "amd64": "x64", "x64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(m, m or "unknown")
    supported = name in ("macos", "windows") and arch in ("x64", "arm64")
    if supported:
        detail = f"{name}/{arch}"
    else:
        detail = f"{name}/{arch}（仅支持 macOS 与 Windows 的 x64/arm64）"
    return PlatformInfo(platform=name, arch=arch, supported=supported, detail=detail)


def _parse_version(raw: str) -> tuple[tuple[int, ...], tuple[str, ...]]:
    s = raw.strip()
    if s[:1] in ("v", "V"):
        s = s[1:]
    s = s.split("+", 1)[0]
    core, sep, pre = s.partition("-")
    nums = []
    for part in core.split("."):
        if not part.isdigit():
            raise ValueError(f"not a version: {raw!r}")
        nums.append(int(part))
    while len(nums) < 3:
        nums.append(0)
    pre_parts = tuple(p for p in pre.split(".") if p) if sep and pre else ()
    return tuple(nums), pre_parts


def compare_versions(a: str, b: str) -> int:
    """Semver-ish comparison (pre-release sorts before release). -1 / 0 / 1."""
    ca, pa = _parse_version(a)
    cb, pb = _parse_version(b)
    if ca != cb:
        return -1 if ca < cb else 1
    if pa == pb:
        return 0
    if not pa:
        return 1
    if not pb:
        return -1
    for x, y in zip(pa, pb):
        if x == y:
            continue
        xn, yn = x.isdigit(), y.isdigit()
        if xn and yn:
            return -1 if int(x) < int(y) else 1
        if xn != yn:
            return -1 if xn else 1
        return -1 if x < y else 1
    if len(pa) == len(pb):
        return 0
    return -1 if len(pa) < len(pb) else 1


# ---------------------------------------------------------------------------
# CLI detection / installation (official npm package, explicit consent only)
# ---------------------------------------------------------------------------


@dataclass
class CliInfo:
    path: str | None = None
    version: str | None = None
    source: str | None = None
    error: str | None = None
    notes: list[str] = field(default_factory=list)


def _is_ide_cli(path: Path) -> bool:
    name = path.name.lower()
    if name in ("codebuddy-ide-cli", "codebuddy-ide-cli.cmd", "codebuddy-ide-cli.exe"):
        return True
    posix = path.as_posix().replace("\\", "/").lower()
    return "/extensions/genie/ide-cli/" in posix


def validate_cli(raw: str) -> CliInfo:
    """Validate one explicit candidate by running only ``--version``."""
    if not isinstance(raw, str) or not raw.strip():
        return CliInfo(error="路径为空")
    try:
        p = Path(os.path.expanduser(raw.strip()))
    except (OSError, ValueError) as exc:
        return CliInfo(error=f"路径无效：{exc}")
    if not p.is_absolute():
        p = Path.cwd() / p
    try:
        rp = p.resolve(strict=True)
    except (OSError, ValueError):
        return CliInfo(error="路径不存在")
    try:
        if not rp.is_file():
            kind = "目录" if rp.is_dir() else "非普通文件"
            return CliInfo(error=f"不是可执行文件（{kind}）")
    except OSError as exc:
        return CliInfo(error=f"无法检查：{exc}")
    if _is_ide_cli(rp):
        return CliInfo(error="这是 CodeBuddy IDE 启动器，不是支持 --acp 的独立 CodeBuddy Code CLI")
    if os.name != "nt" and not os.access(rp, os.X_OK):
        return CliInfo(error="没有可执行权限")
    rc, out, err = _run_capture([str(rp), "--version"], timeout=10.0)
    if rc is None:
        return CliInfo(error=f"--version 执行失败：{err[:200]}")
    if rc != 0:
        snippet = (err or out).strip().splitlines()
        tail = snippet[-1][:200] if snippet else ""
        return CliInfo(error=f"--version 退出码 {rc} {tail}".strip())
    output = (out or err).strip()
    if not output:
        return CliInfo(error="--version 没有输出")
    version = next((ln.strip() for ln in output.splitlines() if ln.strip()), "")[:200]
    return CliInfo(path=str(rp), version=version)


def _npm_prefix_candidates(npm: str) -> list[str]:
    rc, out, err = _run_capture([npm, "prefix", "-g"], timeout=20.0)
    if rc != 0:
        return []
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not lines:
        return []
    try:
        prefix = Path(os.path.expanduser(lines[-1]))
    except (OSError, ValueError):
        return []
    if os.name == "nt":
        return [str(prefix / name) for name in ("codebuddy.cmd", "codebuddy.exe", "codebuddy")]
    return [str(prefix / "bin" / "codebuddy"), str(prefix / "codebuddy")]


def locate_cli(
    preferred: Sequence[tuple[str | None, str]] = (),
    env: Mapping[str, str] | None = None,
    probe_npm: bool = True,
) -> CliInfo:
    """Find a usable standalone CLI: preferred -> PATH -> npm global prefix."""
    env = os.environ if env is None else env
    notes: list[str] = []
    seen: set[str] = set()

    def attempt(raw: str | None, source: str) -> CliInfo | None:
        if not raw:
            return None
        info = validate_cli(str(raw))
        if info.path:
            seen.add(os.path.normcase(info.path))
            info.source = source
            info.notes = notes
            return info
        notes.append(f"{source}：{raw} -> {info.error}")
        return None

    for raw, source in preferred:
        if not raw:
            continue
        try:
            key = os.path.normcase(str(_expand_path(raw)))
        except InstallError:
            key = os.path.normcase(str(raw))
        if key in seen:
            continue
        seen.add(key)
        found = attempt(raw, source)
        if found:
            return found

    path_env = env.get("PATH") or os.defpath
    which = shutil.which("codebuddy", path=path_env)
    if which:
        key = os.path.normcase(str(_expand_path(which)))
        if key not in seen:
            seen.add(key)
            found = attempt(which, "PATH")
            if found:
                return found

    if probe_npm:
        npm = shutil.which("npm", path=path_env)
        if npm:
            for cand in _npm_prefix_candidates(npm):
                try:
                    key = os.path.normcase(str(_expand_path(cand)))
                except InstallError:
                    key = os.path.normcase(cand)
                if key in seen:
                    continue
                seen.add(key)
                found = attempt(cand, "npm 全局目录")
                if found:
                    return found
        else:
            notes.append("未在 PATH 中找到 npm")

    detail = "；".join(notes) if notes else "未在 PATH 或 npm 全局目录中找到 codebuddy"
    return CliInfo(error=detail, notes=notes)


def install_official_cli(env: Mapping[str, str] | None = None) -> None:
    """Run the official npm install command. Caller has obtained explicit consent."""
    env = os.environ if env is None else env
    path_env = env.get("PATH") or os.defpath
    npm = shutil.which("npm", path=path_env)
    if not npm:
        raise InstallError(
            "未找到 npm，无法安装官方 CodeBuddy Code CLI。请先安装 Node.js（含 npm），"
            "或手动安装 CLI 后用 --cli 指定其可执行文件绝对路径。"
        )
    rc, out, err = _run_capture([npm, "install", "-g", CLI_NPM_PACKAGE], timeout=900.0)
    if rc is None:
        raise InstallError(f"执行 npm 安装官方 CLI 失败：{err[:300]}")
    if rc != 0:
        tail = "\n".join((err or out).strip().splitlines()[-6:])[:800]
        raise InstallError(f"官方 CLI 安装失败（npm 退出码 {rc}）：{tail}")


def _is_interactive() -> bool:
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def _ask_install_cli(json_mode: bool) -> tuple[bool, str | None]:
    """Return (consent, warning). Only an explicit yes or --install-cli consents."""
    if json_mode or not _is_interactive():
        return False, (
            "未检测到 CLI；未自动执行 npm 安装。"
            "如需由安装器执行官方 npm 安装，请加 --install-cli 明确同意。"
        )
    print(f"未检测到独立的 CodeBuddy Code CLI。是否允许现在运行官方 npm 命令安装 {CLI_NPM_PACKAGE}？")
    try:
        answer = input("确认安装？[y/N] ")
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer.strip().lower() in ("y", "yes", "是"):
        return True, None
    return False, "未安装官方 CLI（未明确同意或默认否）；可稍后手动安装并重新运行安装命令。"


def resolve_cli_for_apply(
    args: argparse.Namespace,
    env: Mapping[str, str],
    previous_path: str | None = None,
    json_mode: bool = False,
    warnings: list[str] | None = None,
) -> tuple[CliInfo, bool]:
    """Resolve CLI, optionally installing the official npm CLI after explicit consent.

    Returns (CliInfo, installed_now).  CliInfo.path is None when no usable CLI exists.
    """
    warnings = warnings if warnings is not None else []

    explicit = getattr(args, "cli", None)
    if explicit:
        info = validate_cli(explicit)
        if info.path is None:
            raise InstallError(f"--cli 指定的 CodeBuddy Code CLI 不可用：{info.error}")
        info.source = "--cli"
        return info, False

    preferred: list[tuple[str | None, str]] = []
    if previous_path:
        preferred.append((previous_path, "既有安装记录"))
    env_cli = env.get("CB_BATON_CLI")
    if env_cli:
        preferred.append((env_cli, "环境变量 CB_BATON_CLI"))
    info = locate_cli(preferred=preferred, env=env)
    if info.path:
        for note in info.notes:
            if "环境变量 CB_BATON_CLI" in note or "既有安装记录" in note:
                warnings.append(f"已忽略无效的 CLI 候选：{note}")
        return info, False

    consent_override = getattr(args, "install_cli", None)
    if consent_override is False:
        warnings.append("未安装 CodeBuddy Code CLI（--no-install-cli）。")
        info.notes = []
        return info, False
    if consent_override is True:
        consent, warning = True, None
    else:
        consent, warning = _ask_install_cli(json_mode)
        if not consent and warning:
            warnings.append(warning)

    if not consent:
        info.notes = []
        return info, False

    if not json_mode:
        print(f"已获明确同意，运行官方 npm 安装：npm install -g {CLI_NPM_PACKAGE}")
    install_official_cli(env)
    found = locate_cli(preferred=(), env=env)
    if found.path is None:
        raise InstallError(
            "已执行官方 npm 安装，但仍未找到可用的 codebuddy。"
            "请确认 npm 全局 bin 在 PATH 中，或用 --cli 指定其绝对路径后重试。"
        )
    found.source = "npm（本次安装）"
    found.notes = list(warnings)
    return found, True


# ---------------------------------------------------------------------------
# Codex config.toml registration (text-surgical, comment preserving, idempotent)
# ---------------------------------------------------------------------------


def _toml_value(value: Any) -> str:
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise TypeError(f"unsupported TOML value: {type(value)!r}")


def model_is_locked(model: str) -> bool:
    """CB_BATON_MODEL is a forced lock in the service; only non-default models are written."""
    return model != DEFAULT_MODEL


def _model_lock_info(model: str) -> dict[str, Any]:
    return {"default": DEFAULT_MODEL, "selected": model, "locked": model_is_locked(model)}


def _model_summary(model: str) -> str:
    if model_is_locked(model):
        return (
            f"默认模型：{model}（已写 CB_BATON_MODEL 强制锁定；任务级 model 切换会被覆盖；"
            f"恢复按任务切换请使用 --model {DEFAULT_MODEL}）"
        )
    return (
        f"默认模型：{DEFAULT_MODEL}（未写 CB_BATON_MODEL，使用服务内置默认；"
        "可按任务切换 model）"
    )


def build_server(settings: "Settings") -> dict[str, Any]:
    env: dict[str, str] = {
        "CB_BATON_INSTALL_DIR": str(settings.install_dir),
        "CB_BATON_APPROVAL": settings.approval,
        "CB_BATON_APPROVAL_TIMEOUT_S": "120",
        "CB_BATON_WORKSPACE_HOME": str(settings.workspace_home),
        "CB_BATON_WAIT_MAX_S": "3500",
        "CB_BATON_RUN_TIMEOUT_S": "7200",
        "CB_BATON_MAX_FINAL_CHARS": "8000",
    }
    # CB_BATON_MODEL is a forced lock: write it only for an explicit non-default
    # choice.  With the default we leave it unset so the service built-in
    # default applies and each task can still choose its own model.
    if model_is_locked(settings.model):
        env["CB_BATON_MODEL"] = settings.model
    if settings.cli_path:
        env["CB_BATON_CLI"] = settings.cli_path
    if settings.approval_channel != DEFAULT_APPROVAL_CHANNEL:
        env["CB_BATON_APPROVAL_CHANNEL"] = settings.approval_channel
    if settings.preauth != DEFAULT_PREAUTH:
        env["CB_BATON_PREAUTH"] = settings.preauth
    if settings.history_dir is not None:
        env["CB_BATON_HISTORY_DIR"] = str(settings.history_dir)
    return {
        "command": settings.python,
        "args": [str(settings.install_dir / "bin" / "codebuddy-baton")],
        "cwd": str(settings.install_dir),
        "tool_timeout_sec": 3600,
        "env": env,
    }


def render_managed_block(server: Mapping[str, Any]) -> str:
    lines = [
        MANAGED_BEGIN,
        "# Managed by the codebuddy-baton installer; this server block can be refreshed by re-running install/update.",
        f"[mcp_servers.{SERVER_NAME}]",
    ]
    for key in ("command", "args", "cwd", "tool_timeout_sec"):
        lines.append(f"{key} = {_toml_value(server[key])}")
    lines.append("")
    lines.append(f"[mcp_servers.{SERVER_NAME}.env]")
    for key, value in server["env"].items():
        lines.append(f"{key} = {_toml_value(value)}")
    lines.append("# Login is never automated and no credentials are stored here by the installer.")
    lines.append(MANAGED_END)
    return "\n".join(lines) + "\n"


def _norm_parts(path_text: str) -> tuple[str, str]:
    norm = path_text.replace("\\", "/").rstrip("/")
    base = norm.rsplit("/", 1)[-1]
    parent = norm.rsplit("/", 2)[-2] if "/" in norm else ""
    return base, parent


def server_is_ours(server: Any) -> bool:
    """Heuristic ownership check for a previously registered codebuddy-baton MCP server."""
    if not isinstance(server, dict):
        return False
    env = server.get("env")
    if isinstance(env, dict):
        marker = env.get("CB_BATON_INSTALL_DIR")
        if isinstance(marker, str) and marker:
            return True
        if any(isinstance(k, str) and k.startswith("CB_BATON_") for k in env):
            args = server.get("args")
            if isinstance(args, list):
                for a in args:
                    if isinstance(a, str):
                        base, parent = _norm_parts(a)
                        if base == "codebuddy-baton" and parent == "bin":
                            return True
    return False


def _parse_table_header(line: str) -> list[str] | None:
    s = line.strip()
    if not s.startswith("[") or s.startswith("[["):
        return None
    try:
        obj: Any = tomllib.loads(s)
    except Exception:
        return None
    path: list[str] = []
    while isinstance(obj, dict) and len(obj) == 1:
        key, obj = next(iter(obj.items()))
        path.append(key)
    if path and obj == {}:
        return path
    return None


def table_header_lines(lines: Sequence[str]) -> list[tuple[int, list[str]]]:
    """Locate TOML table headers outside multi-line strings and [[array]] tables."""
    headers: list[tuple[int, list[str]]] = []
    ml: str | None = None  # '"""' or "'''"
    for idx, line in enumerate(lines):
        if ml is None:
            stripped = line.lstrip()
            if stripped.startswith("[") and not stripped.startswith("[["):
                path = _parse_table_header(stripped)
                if path is not None:
                    headers.append((idx, path))
                    continue
        j, n = 0, len(line)
        while j < n:
            c = line[j]
            if ml is None:
                if c == "#":
                    break
                if line.startswith("'''", j):
                    ml = "'''"
                    j += 3
                    continue
                if c == '"':
                    if line.startswith('"""', j):
                        ml = '"""'
                        j += 3
                        continue
                    j += 1
                    while j < n:
                        if line[j] == "\\":
                            j += 2
                            continue
                        if line[j] == '"':
                            j += 1
                            break
                        j += 1
                    continue
                if c == "'":
                    j += 1
                    while j < n and line[j] != "'":
                        j += 1
                    j += 1
                    continue
                j += 1
                continue
            if ml == '"""':
                if c == "\\":
                    j += 2
                    continue
                if line.startswith('"""', j):
                    ml = None
                    j += 3
                    continue
                j += 1
                continue
            # literal multi-line string
            if line.startswith("'''", j):
                ml = None
                j += 3
                continue
            j += 1
    return headers


def _parse_toml_text(text: str, label: str) -> dict[str, Any]:
    if tomllib is None:
        raise InstallError("需要 Python 3.11+ 才能安全编辑 TOML 配置")
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise InstallError(f"{label} 不是合法 TOML，拒绝修改：{exc}") from exc
    if not isinstance(parsed, dict):
        raise InstallError(f"{label} 顶层不是 TOML 表，拒绝修改")
    return parsed


def _existing_server(parsed: Mapping[str, Any], label: str) -> Any:
    mcp = parsed.get("mcp_servers")
    if mcp is None:
        return None
    if not isinstance(mcp, dict):
        raise InstallError(f"{label} 中的 mcp_servers 不是表，拒绝修改")
    return mcp.get(SERVER_NAME)


def _remove_marker_blocks(lines: Sequence[str]) -> tuple[list[str], bool]:
    kept: list[str] = []
    found = False
    i = 0
    while i < len(lines):
        if lines[i].strip() == MANAGED_BEGIN:
            j = i + 1
            while j < len(lines) and lines[j].strip() != MANAGED_END:
                j += 1
            if j < len(lines):
                found = True
                i = j + 1
                continue
        kept.append(lines[i])
        i += 1
    return kept, found


def _remove_table_spans(lines: list[str]) -> tuple[list[str], bool]:
    headers = table_header_lines(lines)
    spans: list[tuple[int, int]] = []
    for pos, (line_no, path) in enumerate(headers):
        if path in TABLE_PATHS:
            end = headers[pos + 1][0] if pos + 1 < len(headers) else len(lines)
            spans.append((line_no, end))
    if not spans:
        return lines, False
    removed = set()
    for start, end in spans:
        removed.update(range(start, end))
    return [line for idx, line in enumerate(lines) if idx not in removed], True


def _read_config_text(config_path: Path) -> str | None:
    if not config_path.exists() and not config_path.is_symlink():
        return None
    if config_path.is_symlink():
        raise InstallError(f"Codex 配置路径是符号链接，拒绝改写：{config_path}")
    if not config_path.is_file():
        raise InstallError(f"Codex 配置路径不是普通文件：{config_path}")
    try:
        return config_path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise InstallError(f"无法以 UTF-8 读取 Codex 配置 {config_path}：{exc}") from exc


def _newline_for(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _validate_no_server(parsed: Mapping[str, Any]) -> None:
    mcp = parsed.get("mcp_servers")
    if isinstance(mcp, dict) and SERVER_NAME in mcp:
        raise InstallError("内部校验失败：mcp_servers 仍包含本工具的 server 定义")


def plan_register(text: str | None, server: Mapping[str, Any], force: bool, label: str = "Codex 配置") -> tuple[str, str, str]:
    """Compute the newly registered config text without touching disk.

    Returns (new_text, action, message); action is added/updated/unchanged.
    """
    original = "" if text is None else text
    parsed = _parse_toml_text(original, label) if original.strip() else {}
    existing = _existing_server(parsed, label)
    if existing == server:
        return original, "unchanged", "Codex MCP 注册已是最新（未改动配置）"
    if existing is not None and not server_is_ours(existing) and not force:
        raise InstallError(
            f"{label} 已存在同名 [mcp_servers.{SERVER_NAME}] 且不是本安装器管理的内容；"
            "已停止且未修改配置。确认覆盖请加 --force（会先备份原配置）。"
        )

    newline = _newline_for(original)
    lines = original.splitlines()
    kept, markers_found = _remove_marker_blocks(lines)
    after_markers = newline.join(kept)
    if markers_found and after_markers.strip():
        _validate_no_server(_parse_toml_text(after_markers, label))
    elif markers_found:
        _validate_no_server({})

    kept2, tables_found = _remove_table_spans(kept)
    if existing is not None and not tables_found and not markers_found:
        raise InstallError(
            f"{label} 中的 [mcp_servers.{SERVER_NAME}] 不是标准表格式定义，无法安全替换；"
            "请手动删除该 server 配置后重试。"
        )
    after_tables = newline.join(kept2)
    if tables_found:
        parsed_after = _parse_toml_text(after_tables, label) if after_tables.strip() else {}
        _validate_no_server(parsed_after)
        kept = kept2

    while kept and kept[-1].strip() == "":
        kept.pop()
    block_lines = render_managed_block(server).rstrip("\n").split("\n")
    if kept:
        new_text = newline.join(kept) + newline + newline + newline.join(block_lines) + newline
    else:
        new_text = newline.join(block_lines) + newline

    reparsed = _parse_toml_text(new_text, label)
    if _existing_server(reparsed, label) != server:
        raise InstallError("合并后的 Codex 配置校验失败（server 字段不一致），已中止且未写入")
    action = "updated" if existing is not None else "added"
    msg = "已更新 Codex MCP 注册" if existing is not None else "已注册 Codex MCP"
    return new_text, action, msg


def plan_unregister(text: str | None, force: bool, label: str = "Codex 配置") -> tuple[str, str, str]:
    """Plan removal of our registration. Returns (new_text, action, message).

    action is absent/removed/conflict.
    """
    original = "" if text is None else text
    if not original.strip():
        return original, "absent", "Codex 配置中没有本工具注册"
    parsed = _parse_toml_text(original, label)
    existing = _existing_server(parsed, label)
    if existing is None:
        return original, "absent", "Codex 配置中没有本工具注册"
    if not server_is_ours(existing) and not force:
        return original, "conflict", (
            f"{label} 中的 [mcp_servers.{SERVER_NAME}] 不是本安装器管理的内容，已保留；"
            "确认删除请加 --force（会先备份原配置）"
        )
    newline = _newline_for(original)
    lines = original.splitlines()
    kept, markers_found = _remove_marker_blocks(lines)
    kept2, tables_found = _remove_table_spans(kept)
    if not tables_found:
        # Maybe the only definition was inside our marker block and is now gone.
        after_markers = newline.join(kept)
        parsed_after = _parse_toml_text(after_markers, label) if after_markers.strip() else {}
        if _has_server(parsed_after):
            return original, "conflict", (
                f"{label} 中的 [mcp_servers.{SERVER_NAME}] 不是标准表格式定义，无法安全移除；"
                "请手动编辑该配置"
            )
    else:
        kept = kept2
        after_tables = newline.join(kept)
        parsed_after = _parse_toml_text(after_tables, label) if after_tables.strip() else {}
        if _has_server(parsed_after):
            return original, "conflict", (
                f"{label} 中的 [mcp_servers.{SERVER_NAME}] 无法安全移除（存在非标准定义）；请手动编辑"
            )
    while kept and kept[-1].strip() == "":
        kept.pop()
    new_text = (newline.join(kept) + newline) if kept else ""
    if new_text.strip():
        _parse_toml_text(new_text, label)
    if markers_found or tables_found:
        if new_text.strip():
            _validate_no_server(_parse_toml_text(new_text, label))
        return new_text, "removed", "已移除 Codex MCP 注册"
    return original, "conflict", (
        f"{label} 中的 [mcp_servers.{SERVER_NAME}] 无法安全移除；请手动编辑该配置"
    )


def _has_server(parsed: Mapping[str, Any]) -> bool:
    mcp = parsed.get("mcp_servers")
    return isinstance(mcp, dict) and SERVER_NAME in mcp


@contextlib.contextmanager
def _config_lock(config_path: Path):
    lock_path = config_path.with_name(config_path.name + ".cb-baton.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(fd)


def _backup_config_text(config_path: Path, text: str) -> Path:
    stamp = _stamp()
    backup = _unique_path(config_path.with_name(f"{config_path.name}.bak.{stamp}"))
    data = text.encode("utf-8")
    fd = os.open(str(backup), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        with contextlib.suppress(OSError):
            backup.unlink()
        raise
    _chmod_best_effort(backup, 0o600)
    return backup


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    try:
        mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    except OSError:
        mode = 0o600
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        _chmod_best_effort(tmp_path, mode)
        os.replace(str(tmp_path), str(path))
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def apply_registration(config_path: Path, server: Mapping[str, Any], force: bool) -> dict[str, Any]:
    if config_path.is_symlink():
        raise InstallError(f"Codex 配置路径是符号链接，拒绝改写：{config_path}")
    try:
        config_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InstallError(f"无法创建 Codex 配置目录 {config_path.parent}：{exc}") from exc
    try:
        with _config_lock(config_path):
            text = _read_config_text(config_path)
            new_text, action, message = plan_register(text, server, force, str(config_path))
            result: dict[str, Any] = {
                "action": action,
                "changed": False,
                "backup": None,
                "config_path": str(config_path),
                "message": message,
            }
            if action == "unchanged":
                return result
            backup = _backup_config_text(config_path, text) if text is not None else None
            _atomic_write_bytes(config_path, new_text.encode("utf-8"))
            result["changed"] = True
            result["backup"] = str(backup) if backup is not None else None
            return result
    except InstallError:
        raise
    except OSError as exc:
        raise InstallError(f"写入 Codex 配置 {config_path} 失败：{exc}") from exc


def apply_unregistration(config_path: Path, force: bool) -> dict[str, Any]:
    """Remove our registration; apply_unregistration() never follows symlinks."""
    result: dict[str, Any] = {
        "action": "absent",
        "changed": False,
        "backup": None,
        "config_path": str(config_path),
        "message": "",
    }
    if config_path.is_symlink():
        result["action"] = "conflict"
        result["message"] = f"Codex 配置路径是符号链接，拒绝改写：{config_path}"
        return result
    if not config_path.exists():
        result["message"] = "Codex 配置不存在（无需注销）"
        return result
    if not config_path.is_file():
        result["action"] = "conflict"
        result["message"] = f"Codex 配置路径不是普通文件：{config_path}"
        return result
    try:
        with _config_lock(config_path):
            text = _read_config_text(config_path)
            new_text, action, message = plan_unregister(text, force, str(config_path))
            result["action"] = action
            result["message"] = message
            if action != "removed":
                return result
            backup = _backup_config_text(config_path, text) if text is not None else None
            _atomic_write_bytes(config_path, new_text.encode("utf-8"))
            result["changed"] = True
            result["backup"] = str(backup) if backup is not None else None
            return result
    except InstallError as exc:
        result["action"] = "conflict"
        result["message"] = f"Codex 配置未修改：{exc}"
        return result
    except OSError as exc:
        result["action"] = "conflict"
        result["message"] = f"写入 Codex 配置 {config_path} 失败：{exc}"
        return result


def _preflight_codex(config_path: Path, force: bool) -> None:
    """Validate the TOML and ownership before any file/CLI side effects."""
    text = _read_config_text(config_path)
    label = str(config_path)
    if text is None or not text.strip():
        return
    parsed = _parse_toml_text(text, label)
    existing = _existing_server(parsed, label)
    if existing is None:
        return
    if not server_is_ours(existing) and not force:
        raise InstallError(
            f"{label} 已存在同名 [mcp_servers.{SERVER_NAME}] 且不是本安装器管理的内容；"
            "已停止且未做任何改动。确认覆盖请加 --force（会先备份原配置）。"
        )
    lines = text.splitlines()
    headers = table_header_lines(lines)
    if not any(path in TABLE_PATHS for _, path in headers):
        # A marker-managed block would normally contain tables, but allow a
        # table-less pre-existing definition only if the marker block exists.
        _, markers_found = _remove_marker_blocks(lines)
        if not markers_found:
            raise InstallError(
                f"{label} 中的 [mcp_servers.{SERVER_NAME}] 不是标准表格式定义，"
                "无法安全替换；请手动删除该 server 配置后重试。"
            )


# ---------------------------------------------------------------------------
# Install layout, source validation, wrappers, metadata, swap/backup
# ---------------------------------------------------------------------------


@dataclass
class Settings:
    install_dir: Path
    bin_dir: Path
    data_dir: Path
    workspace_home: Path
    codex_config: Path
    model: str
    approval: str
    cli_path: str | None
    python: str
    approval_channel: str = DEFAULT_APPROVAL_CHANNEL
    preauth: str = DEFAULT_PREAUTH
    history_dir: Path | None = None


def _validate_model_approval(model: str, approval: str) -> None:
    if not model or len(model) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in model):
        raise InstallError("--model 必须是非空且不含控制字符的模型名")
    if approval not in APPROVAL_CHOICES:
        raise InstallError("--approval 必须是 native、reject 或 hybrid")


def _validate_approval_channel(channel: str) -> None:
    if channel not in APPROVAL_CHANNELS:
        raise InstallError("--approval-channel 必须是 auto、client 或 silent")


def _validate_preauth(preauth: str) -> None:
    if preauth not in PREAUTH_CHOICES:
        raise InstallError("--preauth 必须是 off 或 project")


_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _history_input_text(raw: str | os.PathLike[str], label: str) -> str:
    try:
        value = os.fspath(raw)
    except TypeError as exc:
        raise InstallError(f"{label} 必须是绝对路径字符串") from exc
    if isinstance(value, bytes):
        try:
            value = os.fsdecode(value)
        except (OSError, UnicodeDecodeError) as exc:
            raise InstallError(f"{label} 无法解析：{exc}") from exc
    text = value.strip()
    if not text:
        raise InstallError(f"{label} 必须是非空绝对路径")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise InstallError(f"{label} 不能包含控制字符")
    try:
        expanded = os.path.expanduser(text)
    except (OSError, RuntimeError, ValueError) as exc:
        raise InstallError(f"{label} 无法解析：{exc}") from exc
    if not Path(expanded).is_absolute():
        raise InstallError(f"{label} 必须是绝对路径：{text}")
    return expanded


def _validate_history_directory(
    raw: str | os.PathLike[str],
    *,
    workspace_home: Path | None = None,
    roots: Sequence[Path] = (),
    home: Path | None = None,
    install_dir: Path | None = None,
    label: str = "--history-dir",
) -> Path:
    """Validate an independent, absolute history/ledger state directory.

    The directory may exist already (with data that must be preserved) or be
    created later by the service when its parent exists.  This validator never
    creates, writes or deletes anything.
    """
    expanded = _history_input_text(raw, label)
    candidate = Path(expanded)
    if candidate == Path(candidate.anchor):
        raise InstallError(f"{label} 不能是文件系统根目录：{expanded}")
    if candidate.name in ("", ".", ".."):
        raise InstallError(f"{label} 必须是独立目录名（不能为空、. 或 ..）：{expanded}")
    try:
        if os.path.lexists(candidate):
            st = os.lstat(candidate)
            if stat.S_ISLNK(st.st_mode) or (
                getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise InstallError(f"{label} 不能是符号链接或 junction：{expanded}")
            if not stat.S_ISDIR(st.st_mode):
                raise InstallError(f"{label} 已存在但不是普通目录：{expanded}")
            resolved = candidate.resolve(strict=True)
        else:
            parent = candidate.parent
            if not parent.exists() or not parent.is_dir():
                raise InstallError(f"{label} 的父目录不存在或不是目录：{parent}")
            resolved = parent.resolve(strict=True) / candidate.name
    except InstallError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise InstallError(f"{label} 无法解析：{exc}") from exc
    if _is_root(resolved):
        raise InstallError(f"{label} 不能是文件系统根目录：{resolved}")
    if home is not None and resolved == home:
        raise InstallError(f"{label} 不能是用户主目录：{resolved}")
    if install_dir is not None and (
        _is_within(resolved, install_dir) or _is_within(install_dir, resolved)
    ):
        raise InstallError(f"{label} 不能与安装目录重叠或互为父子目录：{resolved}")
    for root in roots:
        if _is_within(resolved, root) or _is_within(root, resolved):
            raise InstallError(
                f"{label} 不能与 CB_BATON_ROOTS 重叠或互为父子目录：{resolved}"
            )
    if workspace_home is not None and (
        _is_within(resolved, workspace_home) or _is_within(workspace_home, resolved)
    ):
        raise InstallError(
            f"{label} 不能与 workspace home（CB_BATON_WORKSPACE_HOME）重叠或互为父子目录：{resolved}"
        )
    return resolved


def _roots_for_history(
    env: Mapping[str, str], registered_env: Mapping[str, Any] | None = None
) -> list[Path]:
    """Collect CB_BATON_ROOTS from the current environment/registration for overlap checks."""
    raw_values: list[Any] = []
    if isinstance(registered_env, Mapping):
        raw_values.append(registered_env.get("CB_BATON_ROOTS"))
    raw_values.append(env.get("CB_BATON_ROOTS"))
    roots: list[Path] = []
    for raw in raw_values:
        if not isinstance(raw, str) or not raw.strip():
            continue
        for item in raw.split(os.pathsep):
            item = item.strip()
            if not item:
                continue
            try:
                expanded = os.path.expanduser(item)
                candidate = Path(expanded)
                if not candidate.is_absolute():
                    continue
                resolved = candidate.resolve(strict=False)
            except (OSError, RuntimeError, ValueError):
                continue
            if _is_root(resolved):
                continue
            if resolved not in roots:
                roots.append(resolved)
    return roots


def _server_env(server: Any) -> dict[str, Any]:
    if isinstance(server, Mapping):
        env = server.get("env")
        if isinstance(env, Mapping):
            return dict(env)
    return {}


def _registered_server(config_path: Path) -> dict[str, Any] | None:
    """Return our currently managed Codex server table, if readable."""
    try:
        text = _read_config_text(config_path)
        if text is None or not text.strip():
            return None
        parsed = _parse_toml_text(text, str(config_path))
        server = _existing_server(parsed, str(config_path))
    except InstallError:
        return None
    if isinstance(server, dict) and server_is_ours(server):
        return server
    return None


def _resolve_history_setting(
    args: argparse.Namespace,
    settings: Settings,
    env: Mapping[str, str],
    registered_server: Mapping[str, Any] | None,
) -> Path | None:
    """Resolve history config: explicit flags > current registration > disabled.

    meta.json is deliberately not consulted: a stale recorded value must never
    resurrect a history directory that the user removed from the registration.
    """
    if getattr(args, "no_history", False):
        return None
    reg_env = _server_env(registered_server)
    raw = getattr(args, "history_dir", None)
    label = "--history-dir"
    if raw is None:
        raw = reg_env.get("CB_BATON_HISTORY_DIR")
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None
        label = "已注册的 CB_BATON_HISTORY_DIR"
    roots = _roots_for_history(env, reg_env)
    try:
        return _validate_history_directory(
            raw,
            workspace_home=settings.workspace_home,
            roots=roots,
            home=_home_dir(env),
            install_dir=settings.install_dir,
            label=label,
        )
    except InstallError as exc:
        if label != "--history-dir":
            raise InstallError(
                f"{exc}；请使用 --history-dir 指定合法目录，或使用 --no-history 清除该配置（不会删除已有数据）"
            ) from exc
        raise


def _history_summary(history_dir: Path | None) -> str:
    if history_dir is None:
        return "历史目录：未启用（默认关闭；CB_BATON_HISTORY_DIR 未写入）"
    return f"历史目录：{history_dir}（CB_BATON_HISTORY_DIR；安装/更新不会删除已有历史数据）"


def _stricter_approval(a: str | None, b: str | None) -> str | None:
    """Return the stricter of two valid approval modes (reject > native > hybrid)."""
    valid = [mode for mode in (a, b) if mode in APPROVAL_PROTECTION_RANK]
    if not valid:
        return None
    return max(valid, key=lambda mode: APPROVAL_PROTECTION_RANK[mode])


def _registered_approval(config_path: Path) -> str | None:
    """Read the approval mode from an existing managed registration, if any."""
    try:
        text = _read_config_text(config_path)
        if text is None or not text.strip():
            return None
        parsed = _parse_toml_text(text, str(config_path))
        server = _existing_server(parsed, str(config_path))
        if not server_is_ours(server):
            return None
        env = server.get("env") if isinstance(server, dict) else None
        if not isinstance(env, dict):
            return None
        value = env.get("CB_BATON_APPROVAL")
        if not isinstance(value, str):
            return None
        mode = value.strip().lower()
        return mode if mode in APPROVAL_CHOICES else None
    except InstallError:
        return None


def _registered_approval_channel(config_path: Path) -> str | None:
    """Read CB_BATON_APPROVAL_CHANNEL from an existing managed registration."""
    try:
        text = _read_config_text(config_path)
        if text is None or not text.strip():
            return None
        parsed = _parse_toml_text(text, str(config_path))
        server = _existing_server(parsed, str(config_path))
        if not server_is_ours(server):
            return None
        env = server.get("env") if isinstance(server, dict) else None
        if not isinstance(env, dict):
            return None
        value = env.get("CB_BATON_APPROVAL_CHANNEL")
        if not isinstance(value, str):
            return None
        channel = value.strip().lower()
        return channel if channel in APPROVAL_CHANNELS else None
    except InstallError:
        return None


def _registered_preauth(config_path: Path) -> str | None:
    """Return the pre-authorization setting from an existing managed registration.

    A missing or invalid value on an existing managed registration is treated as
    the safe default (off), so an update/install can never turn pre-authorization
    on merely because an old meta.json recorded it.  None means there is no
    usable managed registration to inherit from.
    """
    try:
        text = _read_config_text(config_path)
        if text is None or not text.strip():
            return None
        parsed = _parse_toml_text(text, str(config_path))
        server = _existing_server(parsed, str(config_path))
        if not server_is_ours(server):
            return None
        env = server.get("env") if isinstance(server, dict) else None
        if not isinstance(env, dict):
            return DEFAULT_PREAUTH
        value = env.get("CB_BATON_PREAUTH")
        if isinstance(value, str):
            mode = value.strip().lower()
            if mode in PREAUTH_CHOICES:
                return mode
        return DEFAULT_PREAUTH
    except InstallError:
        return None


def _resolve_preauth_mode(
    explicit: str | None,
    old_meta: Mapping[str, Any] | None,
    codex_config: Path,
    codex_enabled: bool,
) -> str:
    """Resolve CB_BATON_PREAUTH without widening permissions on install/update.

    Explicit --preauth always wins.  Otherwise the current managed Codex
    registration is authoritative when Codex registration is enabled (a missing
    or invalid value means off).  Only when no managed registration is available
    do we fall back to the value recorded in meta.json, then to the default off.
    """
    if explicit is not None:
        mode = str(explicit).strip().lower()
        _validate_preauth(mode)
        return mode
    if codex_enabled:
        registered = _registered_preauth(codex_config)
        if registered is not None:
            return registered
    if old_meta is not None:
        recorded = old_meta.get("preauth")
        if isinstance(recorded, str) and recorded.strip():
            mode = recorded.strip().lower()
            if mode not in PREAUTH_CHOICES:
                raise InstallError(
                    f"安装记录中的预授权设置无效：{recorded!r}；"
                    "请使用 --preauth off 或 --preauth project 明确指定。"
                )
            return mode
    return DEFAULT_PREAUTH


def _validate_layout(
    settings: Settings,
    env: Mapping[str, str],
    roots: Sequence[Path] | None = None,
) -> None:
    home = _home_dir(env)
    for label, p in (
        ("安装目录", settings.install_dir),
        ("启动器目录", settings.bin_dir),
        ("数据目录", settings.data_dir),
        ("workspace home", settings.workspace_home),
    ):
        if _is_root(p) or p == home:
            raise InstallError(f"{label} 不能是文件系统根目录或用户主目录：{p}")
        if p.exists() or p.is_symlink():
            if p.is_symlink() or not p.is_dir():
                raise InstallError(f"{label} 已存在但不是普通目录：{p}")
    if _is_within(settings.bin_dir, settings.install_dir):
        raise InstallError("启动器目录（bin dir）不能位于安装目录内")
    if _is_within(settings.data_dir, settings.install_dir):
        raise InstallError("数据目录不能等于或位于安装目录内（卸载需保留数据）")
    if _is_within(settings.workspace_home, settings.install_dir):
        raise InstallError("workspace home 不能等于或位于安装目录内（卸载需保留工作区数据）")
    if _is_within(settings.codex_config, settings.install_dir):
        raise InstallError("Codex 配置不能位于安装目录内")
    if _is_within(settings.data_dir, settings.workspace_home):
        raise InstallError("workspace home 不能等于或包含数据目录（备份等不应出现在工作区列表中）")
    if settings.workspace_home == settings.data_dir:
        raise InstallError("workspace home 不能与数据目录相同")
    if settings.codex_config.exists() or settings.codex_config.is_symlink():
        if settings.codex_config.is_symlink() or not settings.codex_config.is_file():
            raise InstallError(f"Codex 配置路径已存在但不是普通文件：{settings.codex_config}")
    if _is_root(settings.codex_config) or settings.codex_config == home:
        raise InstallError("Codex 配置路径不能是根目录或用户主目录")
    if settings.history_dir is not None:
        _validate_history_directory(
            settings.history_dir,
            workspace_home=settings.workspace_home,
            roots=_roots_for_history(env) if roots is None else roots,
            home=home,
            install_dir=settings.install_dir,
            label="--history-dir",
        )


def _default_paths(env: Mapping[str, str]) -> dict[str, Path]:
    home = _home_dir(env)
    if _is_windows_host():
        local = Path(os.path.expanduser(env.get("LOCALAPPDATA") or str(home / "AppData" / "Local")))
        install_dir = local / "codebuddy-baton" / "app"
        bin_dir = local / "codebuddy-baton" / "bin"
    else:
        install_dir = home / ".local" / "share" / "codebuddy-baton"
        bin_dir = home / ".local" / "bin"
    data_dir = home / ".codebuddy-baton"
    codex_home = env.get("CODEX_HOME")
    codex_config = (Path(codex_home) / "config.toml") if codex_home else (home / ".codex" / "config.toml")
    return {
        "install_dir": _expand_path(install_dir),
        "bin_dir": _expand_path(bin_dir),
        "data_dir": _expand_path(data_dir),
        "codex_config": _expand_path(codex_config),
    }


def _resolve_install_settings(args: argparse.Namespace, env: Mapping[str, str]) -> Settings:
    defaults = _default_paths(env)

    def pick(attr: str, env_name: str, default: Path) -> Path:
        raw = getattr(args, attr, None) or env.get(env_name)
        return _expand_path(raw) if raw else default

    install_dir = pick("install_dir", "CB_BATON_INSTALL_DIR", defaults["install_dir"])
    bin_dir = pick("bin_dir", "CB_BATON_BIN_DIR", defaults["bin_dir"])
    data_dir = pick("data_dir", "CB_BATON_DATA_DIR", defaults["data_dir"])
    ws_raw = getattr(args, "workspace_home", None) or env.get("CB_BATON_WORKSPACE_HOME")
    workspace_home = _expand_path(ws_raw) if ws_raw else (data_dir / "workspaces")
    codex_config = pick("codex_config", "CB_BATON_CODEX_CONFIG", defaults["codex_config"])
    model = (getattr(args, "model", None) or DEFAULT_MODEL).strip()
    approval = (
        getattr(args, "approval", None)
        or env.get("CB_BATON_APPROVAL")
        or DEFAULT_APPROVAL
    ).strip().lower()
    _validate_model_approval(model, approval)
    approval_channel = (
        getattr(args, "approval_channel", None)
        or env.get("CB_BATON_APPROVAL_CHANNEL")
        or DEFAULT_APPROVAL_CHANNEL
    ).strip().lower()
    _validate_approval_channel(approval_channel)
    # Pre-authorization is an explicit opt-in: never inherit it from the
    # installer's ambient environment, otherwise an unrelated shell variable
    # could widen permissions during install/update.
    preauth = (getattr(args, "preauth", None) or DEFAULT_PREAUTH).strip().lower()
    _validate_preauth(preauth)
    settings = Settings(
        install_dir=install_dir,
        bin_dir=bin_dir,
        data_dir=data_dir,
        workspace_home=workspace_home,
        codex_config=codex_config,
        model=model,
        approval=approval,
        approval_channel=approval_channel,
        preauth=preauth,
        cli_path=None,
        python=_python_executable(),
    )
    _validate_layout(settings, env)
    return settings


def _default_source_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _validate_source(source: Path) -> None:
    if not source.exists() or not source.is_dir():
        raise InstallError(f"发布包/源码目录不存在或不是目录：{source}")
    for rel in ("cb_baton/__init__.py", "cb_baton/server.py", "bin/codebuddy-baton"):
        p = source / rel
        if p.is_symlink() or not p.is_file():
            raise InstallError(f"源目录缺少必需文件或是符号链接：{p}（不是有效的 codebuddy-baton 发布包）")


def _collect_source_files(source: Path) -> list[tuple[str, Path]]:
    files: list[tuple[str, Path]] = []
    for top in ("cb_baton", "bin"):
        root = source / top
        if root.is_symlink() or not root.is_dir():
            raise InstallError(f"源目录缺少目录：{root}")
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            base = Path(dirpath)
            keep_dirs = []
            for d in sorted(dirnames):
                dp = base / d
                if dp.is_symlink():
                    raise InstallError(f"源目录包含不支持的符号链接：{dp}")
                if d == "__pycache__":
                    continue
                keep_dirs.append(d)
            dirnames[:] = keep_dirs
            for name in sorted(filenames):
                p = base / name
                if p.is_symlink():
                    raise InstallError(f"源目录包含不支持的符号链接：{p}")
                if not p.is_file():
                    raise InstallError(f"源目录包含非普通文件：{p}")
                if name.endswith((".pyc", ".pyo")) or name == ".DS_Store":
                    continue
                files.append((p.relative_to(source).as_posix(), p))
    if not any(rel == "bin/codebuddy-baton" for rel, _ in files):
        raise InstallError("源目录缺少 bin/codebuddy-baton")
    return sorted(files, key=lambda item: item[0])


def _source_manifest(files: Sequence[tuple[str, Path]]) -> dict[str, dict[str, Any]]:
    manifest: dict[str, dict[str, Any]] = {}
    for rel, src in files:
        manifest[rel] = {"sha256": _sha256_file(src), "size": src.stat().st_size}
    return manifest


def _wrapper_path(bin_dir: Path) -> Path:
    name = "codebuddy-baton.cmd" if _is_windows_host() else "codebuddy-baton"
    return bin_dir / name


def _sh_single_quote(text: str) -> str:
    return "'" + text.replace("'", "'\"'\"'") + "'"


def render_wrapper(python_exe: str, entry: str, os_name: str | None = None) -> str:
    os_name = os.name if os_name is None else os_name
    if os_name == "nt":
        def q(s: str) -> str:
            return s.replace("%", "%%")

        return (
            "@echo off\r\n"
            f"rem {WRAPPER_MARKER}\r\n"
            f"\"{q(python_exe)}\" \"{q(entry)}\" %*\r\n"
        )
    return (
        "#!/bin/sh\n"
        f"# {WRAPPER_MARKER}\n"
        f"exec {_sh_single_quote(python_exe)} {_sh_single_quote(entry)} \"$@\"\n"
    )


def _write_wrapper_file(bin_dir: Path, python_exe: str, entry: Path) -> None:
    try:
        bin_dir.mkdir(parents=True, exist_ok=True)
        wrapper = _wrapper_path(bin_dir)
        text = render_wrapper(python_exe, str(entry))
        _atomic_write_bytes(wrapper, text.encode("utf-8"))
        if os.name != "nt":
            _chmod_best_effort(wrapper, 0o755)
    except OSError as exc:
        raise InstallError(f"写入启动器失败：{exc}") from exc


def _read_meta(install_dir: Path) -> tuple[dict[str, Any] | None, str | None]:
    meta_path = install_dir / META_NAME
    if not meta_path.exists() and not meta_path.is_symlink():
        return None, None
    if meta_path.is_symlink() or not meta_path.is_file():
        return None, "meta.json 不是普通文件"
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"meta.json 无法解析：{exc}"
    if not isinstance(data, dict) or data.get("name") != PROJECT_NAME:
        return None, "meta.json 内容不属于 codebuddy-baton"
    if not isinstance(data.get("files"), dict) or not isinstance(data.get("version"), str):
        return None, "meta.json 缺少必要字段（version/files）"
    return data, None


def _build_meta(
    settings: Settings,
    files_manifest: dict[str, dict[str, Any]],
    wrapper_path: Path,
    wrapper_sha: str,
    codex_registered: bool,
    cli_version: str | None,
    old_meta: dict[str, Any] | None,
) -> dict[str, Any]:
    now = _utc_now()
    meta: dict[str, Any] = {
        "schema": 1,
        "name": PROJECT_NAME,
        "version": TARGET_VERSION,
        "installed_at": (old_meta or {}).get("installed_at", now),
        "updated_at": now,
        "install_dir": str(settings.install_dir),
        "bin_dir": str(settings.bin_dir),
        "data_dir": str(settings.data_dir),
        "workspace_home": str(settings.workspace_home),
        "history_dir": str(settings.history_dir) if settings.history_dir is not None else None,
        "codex_config": str(settings.codex_config),
        "codex_registered": bool(codex_registered),
        "python": settings.python,
        "python_version": pyplatform.python_version(),
        "cli_path": settings.cli_path,
        "cli_version": cli_version,
        "model": settings.model,
        "approval": settings.approval,
        "approval_channel": settings.approval_channel,
        "preauth": settings.preauth,
        "entry": "bin/codebuddy-baton",
        "files": files_manifest,
        "wrapper": {"path": str(wrapper_path), "sha256": wrapper_sha},
    }
    if old_meta and isinstance(old_meta.get("version"), str):
        meta["previous_version"] = old_meta["version"]
    return meta


def _preflight_wrapper(bin_dir: Path, old_meta: dict[str, Any] | None, force: bool) -> None:
    target = _wrapper_path(bin_dir)
    if not target.exists() and not target.is_symlink():
        return
    if target.is_symlink():
        raise InstallError(f"启动器目标 {target} 是符号链接，拒绝覆盖")
    if not target.is_file():
        raise InstallError(f"启动器目标 {target} 已存在但不是普通文件，拒绝覆盖")
    old_wrapper = (old_meta or {}).get("wrapper")
    old_sha = old_wrapper.get("sha256") if isinstance(old_wrapper, dict) else None
    try:
        ours = _sha256_file(target) == old_sha
    except OSError:
        ours = False
    if not ours:
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        ours = WRAPPER_MARKER in text
    if not ours and not force:
        raise InstallError(
            f"启动器目标 {target} 已存在且不是本安装器管理的文件；已停止且未做任何改动。"
            "确认覆盖请加 --force（会先备份现有文件）。"
        )


def _install_dir_conflict(install_dir: Path, old_meta: dict[str, Any] | None, force: bool) -> None:
    if not install_dir.exists() and not install_dir.is_symlink():
        return
    if install_dir.is_symlink() or not install_dir.is_dir():
        raise InstallError(f"安装目录已存在但不是普通目录：{install_dir}")
    try:
        nonempty = any(install_dir.iterdir())
    except OSError as exc:
        raise InstallError(f"无法读取安装目录 {install_dir}：{exc}") from exc
    if nonempty and old_meta is None and not force:
        raise InstallError(
            f"安装目录 {install_dir} 已存在非本安装器管理的内容（缺少有效 meta.json）；"
            "已停止且未做任何改动。确认覆盖请加 --force（会先备份现有目录）。"
        )


def _backup_existing_wrapper(target: Path, data_dir: Path) -> Path | None:
    if not target.exists():
        return None
    backup_root = _unique_path(data_dir / "backups" / f"wrapper-{_stamp()}")
    try:
        backup_root.mkdir(parents=True, exist_ok=False)
        dest = backup_root / target.name
        shutil.copy2(target, dest)
        return dest
    except OSError as exc:
        raise InstallError(f"备份现有启动器失败：{exc}") from exc


def _swap_install(
    staging: Path, install_dir: Path, data_dir: Path, old_meta: dict[str, Any] | None
) -> tuple[Path | None, bool]:
    """Replace install_dir with staging; keep a copy of the old dir in backups.

    Returns (backup_dir_or_None, had_old_nonempty_dir).
    """
    old_hold: Path | None = None
    backup_dir: Path | None = None
    had_old = False
    if install_dir.exists():
        if install_dir.is_symlink() or not install_dir.is_dir():
            raise InstallError(f"安装目录已存在但不是普通目录：{install_dir}")
        had_old = any(install_dir.iterdir())
        if had_old:
            old_ver = (old_meta or {}).get("version", "unknown")
            safe_ver = re.sub(r"[^0-9A-Za-z._-]+", "_", str(old_ver)) or "unknown"
            backups_root = data_dir / "backups"
            try:
                backups_root.mkdir(parents=True, exist_ok=True)
                backup_dir = _unique_path(backups_root / f"install-{safe_ver}-{_stamp()}")
                shutil.copytree(install_dir, backup_dir, symlinks=True)
            except OSError as exc:
                raise InstallError(f"备份现有安装目录失败，已中止：{exc}") from exc
            old_hold = _unique_path(install_dir.parent / f".codebuddy-baton-old-{os.getpid()}-{_stamp()}")
            try:
                os.rename(str(install_dir), str(old_hold))
            except OSError as exc:
                raise InstallError(f"无法替换安装目录（可能正被使用）：{exc}") from exc
        else:
            try:
                install_dir.rmdir()
            except OSError as exc:
                raise InstallError(f"无法替换空安装目录：{exc}") from exc
    try:
        os.rename(str(staging), str(install_dir))
    except OSError as exc:
        if old_hold is not None and old_hold.exists() and not install_dir.exists():
            with contextlib.suppress(OSError):
                os.rename(str(old_hold), str(install_dir))
        raise InstallError(f"安装新文件失败（可能文件正被占用）：{exc}") from exc
    if old_hold is not None:
        shutil.rmtree(old_hold, ignore_errors=True)
    return backup_dir, had_old


def _restore_install(install_dir: Path, backup_dir: Path | None, had_old: bool) -> None:
    try:
        if install_dir.exists():
            shutil.rmtree(install_dir)
        if had_old and backup_dir is not None:
            shutil.copytree(backup_dir, install_dir, symlinks=True)
    except OSError as exc:
        raise InstallError(f"回滚安装目录失败：{exc}") from exc


@dataclass
class ApplyResult:
    changed: bool
    files_manifest: dict[str, dict[str, Any]]
    wrapper_path: Path
    wrapper_sha: str
    codex: dict[str, Any]
    install_backup: str | None
    warnings: list[str]
    meta: dict[str, Any]


def _apply_install(
    settings: Settings,
    source_files: Sequence[tuple[str, Path]],
    old_meta: dict[str, Any] | None,
    codex_enabled: bool,
    force: bool,
    cli_info: CliInfo,
) -> ApplyResult:
    """Copy files, swap install dir, write wrapper and register Codex (transactional)."""
    warnings: list[str] = []
    _ensure_dir(settings.data_dir, 0o700, "数据目录")
    _ensure_dir(settings.workspace_home, 0o700, "workspace home")
    try:
        settings.install_dir.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InstallError(f"无法创建安装目录的父目录 {settings.install_dir.parent}：{exc}") from exc
    try:
        staging = Path(tempfile.mkdtemp(prefix=".codebuddy-baton-staging-", dir=str(settings.install_dir.parent)))
    except OSError as exc:
        raise InstallError(f"无法创建暂存目录：{exc}") from exc
    _chmod_best_effort(staging, 0o700)

    files_manifest: dict[str, dict[str, Any]] = {}
    wrapper_path = _wrapper_path(settings.bin_dir)
    wrapper_text = render_wrapper(settings.python, str(settings.install_dir / "bin" / "codebuddy-baton"))
    wrapper_sha = _sha256_bytes(wrapper_text.encode("utf-8"))
    install_backup: Path | None = None
    had_old = False
    prev_wrapper: bytes | None = None
    wrapper_existed = False
    wrapper_written = False
    swapped = False
    try:
        # 1) Stage all program files.
        for rel, src in source_files:
            dest = staging / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
            executable = rel == "bin/codebuddy-baton" or (
                rel.startswith("bin/") and os.name != "nt" and os.access(src, os.X_OK)
            )
            _chmod_best_effort(dest, 0o755 if executable else 0o644)
            files_manifest[rel] = {"sha256": _sha256_file(dest), "size": dest.stat().st_size}

        # 2) Metadata (the manifest covers only cb_baton/ and bin/).
        meta = _build_meta(
            settings, files_manifest, wrapper_path, wrapper_sha, codex_enabled,
            cli_info.version if cli_info.path else None, old_meta,
        )
        meta_path = staging / META_NAME
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _chmod_best_effort(meta_path, 0o644)

        # Capture any pre-existing wrapper for rollback.
        if wrapper_path.exists() and wrapper_path.is_file():
            wrapper_existed = True
            prev_wrapper = wrapper_path.read_bytes()

        # 3) Swap the program directory in (with backup of the previous one).
        install_backup, had_old = _swap_install(staging, settings.install_dir, settings.data_dir, old_meta)
        swapped = True

        # 4) Write the user-dir launcher wrapper.
        if wrapper_existed:
            old_wrapper = (old_meta or {}).get("wrapper")
            old_sha = old_wrapper.get("sha256") if isinstance(old_wrapper, dict) else None
            managed = False
            if old_sha:
                managed = _sha256_bytes(prev_wrapper or b"") == old_sha
            if not managed and prev_wrapper is not None:
                managed = WRAPPER_MARKER in prev_wrapper.decode("utf-8", errors="replace")
            if not managed and force:
                _backup_existing_wrapper(wrapper_path, settings.data_dir)
        _write_wrapper_file(settings.bin_dir, settings.python, settings.install_dir / "bin" / "codebuddy-baton")
        wrapper_written = True

        # 5) Register/refresh Codex MCP config.
        if codex_enabled:
            server = build_server(settings)
            codex_result = apply_registration(settings.codex_config, server, force)
        else:
            codex_result = {
                "action": "skipped",
                "changed": False,
                "backup": None,
                "config_path": str(settings.codex_config),
                "message": "已跳过 Codex MCP 注册（--no-codex）",
            }
    except Exception as exc:
        # Roll back wrapper and program directory on any failure after mutation.
        try:
            if wrapper_written:
                if wrapper_existed and prev_wrapper is not None:
                    _atomic_write_bytes(wrapper_path, prev_wrapper)
                    if os.name != "nt":
                        _chmod_best_effort(wrapper_path, 0o755)
                elif wrapper_path.exists():
                    wrapper_path.unlink()
            if swapped:
                _restore_install(settings.install_dir, install_backup, had_old)
        except Exception as rollback_exc:  # pragma: no cover - double failure path
            raise InstallError(f"{exc}；回滚也失败：{rollback_exc}") from exc
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
        if isinstance(exc, InstallError):
            raise
        raise InstallError(f"安装应用文件失败：{exc}") from exc
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)

    if settings.bin_dir not in _path_dirs():
        warnings.append(
            f"启动器目录 {settings.bin_dir} 不在 PATH 中；加入 PATH 后可直接运行 codebuddy-baton。"
        )
    return ApplyResult(
        changed=True,
        files_manifest=files_manifest,
        wrapper_path=wrapper_path,
        wrapper_sha=wrapper_sha,
        codex=codex_result,
        install_backup=str(install_backup) if install_backup else None,
        warnings=warnings,
        meta=meta,
    )


def _path_dirs() -> list[Path]:
    dirs: list[Path] = []
    for raw in (os.environ.get("PATH") or "").split(os.pathsep):
        if raw:
            with contextlib.suppress(OSError):
                dirs.append(Path(raw).resolve(strict=False))
    return dirs


# ---------------------------------------------------------------------------
# Doctor (read-only self-check)
# ---------------------------------------------------------------------------


def _check(name: str, ok: bool, message: str, level: str = "error", **detail: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"name": name, "ok": bool(ok), "message": message}
    if not ok:
        item["level"] = level  # 'error' or 'warning'
    if detail:
        item["detail"] = detail
    return item


def _settings_from_meta(meta: Mapping[str, Any], python_exe: str, cli_path: str | None) -> Settings:
    try:
        channel = str(
            meta.get("approval_channel", DEFAULT_APPROVAL_CHANNEL)
        ).strip().lower()
        _validate_approval_channel(channel)
        preauth = str(meta.get("preauth", DEFAULT_PREAUTH)).strip().lower()
        _validate_preauth(preauth)
        raw_history = meta.get("history_dir")
        if raw_history is None:
            history_dir = None
        elif isinstance(raw_history, str):
            history_dir = Path(raw_history) if raw_history.strip() else None
        else:
            raise InstallError("安装记录中的 history_dir 必须是字符串或 null")
        return Settings(
            install_dir=Path(str(meta["install_dir"])),
            bin_dir=Path(str(meta["bin_dir"])),
            data_dir=Path(str(meta["data_dir"])),
            workspace_home=Path(str(meta["workspace_home"])),
            codex_config=Path(str(meta["codex_config"])),
            model=str(meta.get("model", DEFAULT_MODEL)),
            approval=str(meta.get("approval", DEFAULT_APPROVAL)),
            approval_channel=channel,
            preauth=preauth,
            history_dir=history_dir,
            cli_path=cli_path,
            python=python_exe,
        )
    except (KeyError, TypeError) as exc:
        raise InstallError(f"安装记录缺少必要字段（{exc}）；请重新运行安装命令") from exc


def _diff_server_fields(actual: Any, expected: Mapping[str, Any]) -> list[str]:
    if not isinstance(actual, dict):
        return ["<server>"]
    diffs: list[str] = []
    for key in ("command", "args", "cwd", "tool_timeout_sec"):
        if actual.get(key) != expected.get(key):
            diffs.append(key)
    ae = actual.get("env")
    if not isinstance(ae, dict):
        diffs.append("env")
    else:
        ee = expected.get("env") or {}
        for k in sorted(set(ae) | set(ee)):
            if ae.get(k) != ee.get(k):
                diffs.append(f"env.{k}")
    return diffs


def _diagnose_history_dir(
    meta: Mapping[str, Any],
    env: Mapping[str, str],
    registered_server: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read-only diagnosis of the effective history/ledger directory."""
    meta_value = meta.get("history_dir")
    recorded = meta_value.strip() if isinstance(meta_value, str) and meta_value.strip() else None
    reg_env = _server_env(registered_server)
    reg_value = reg_env.get("CB_BATON_HISTORY_DIR")
    registered = reg_value.strip() if isinstance(reg_value, str) and reg_value.strip() else None
    codex_registered = bool(meta.get("codex_registered"))

    workspace: Path | None = None
    ws_raw = meta.get("workspace_home")
    if isinstance(ws_raw, str) and ws_raw.strip():
        try:
            workspace = _expand_path(ws_raw)
        except InstallError:
            workspace = None
    extra_workspaces: list[Path] = []
    reg_ws_raw = reg_env.get("CB_BATON_WORKSPACE_HOME")
    if isinstance(reg_ws_raw, str) and reg_ws_raw.strip():
        try:
            reg_ws = _expand_path(reg_ws_raw)
        except InstallError:
            reg_ws = None
        if reg_ws is not None and reg_ws != workspace:
            extra_workspaces.append(reg_ws)
    install_dir: Path | None = None
    inst_raw = meta.get("install_dir")
    if isinstance(inst_raw, str) and inst_raw.strip():
        try:
            install_dir = _expand_path(inst_raw)
        except InstallError:
            install_dir = None

    roots = _roots_for_history(env, reg_env)
    home = _home_dir(env)
    problems: list[str] = []

    def validate(raw: str | None, label: str) -> Path | None:
        if raw is None:
            return None
        try:
            resolved = _validate_history_directory(
                raw,
                workspace_home=workspace,
                roots=roots,
                home=home,
                install_dir=install_dir,
                label=label,
            )
        except InstallError as exc:
            problems.append(str(exc))
            return None
        for other in extra_workspaces:
            if _is_within(resolved, other) or _is_within(other, resolved):
                problems.append(
                    f"{label} 不能与 Codex 注册中的 workspace home 重叠或互为父子目录：{resolved}"
                )
                break
        return resolved

    registered_path = validate(registered, "Codex 注册中的 CB_BATON_HISTORY_DIR")
    recorded_path = validate(recorded, "安装记录中的 history_dir")
    if codex_registered and registered_server is not None:
        if registered is None and recorded is not None:
            problems.append(
                "安装记录仍记录历史目录，但 Codex 注册未配置 CB_BATON_HISTORY_DIR（默认关闭）；"
                "update 不会从陈旧 meta 自动恢复，请用 --history-dir 重新启用或 --no-history 清理记录"
            )
        elif registered is not None and recorded is None:
            problems.append(
                "Codex 注册已配置 CB_BATON_HISTORY_DIR，但安装记录未记录该设置；请重新运行 update 同步"
            )
        elif registered_path is not None and recorded_path is not None and registered_path != recorded_path:
            problems.append(
                f"历史目录不一致：安装记录 {recorded_path}，Codex 注册 {registered_path}"
            )

    if codex_registered and registered_server is not None:
        active = registered_path
    elif registered_path is not None and recorded is None:
        active = registered_path
    else:
        active = recorded_path if recorded_path is not None else registered_path

    created = bool(active is not None and os.path.lexists(active))
    if active is not None:
        if created:
            if not os.access(active, os.R_OK | os.W_OK):
                problems.append(f"历史目录不可读或不可写：{active}")
        else:
            parent = active.parent
            if not os.access(parent, os.W_OK | os.X_OK):
                problems.append(f"历史目录尚未创建，且父目录不可写：{parent}")

    ok = not problems
    enabled = bool(ok and active is not None)
    detail: dict[str, Any] = {
        "enabled": enabled,
        "configured": bool(recorded is not None or registered is not None),
        "dir": str(active) if active is not None else None,
        "registered": registered is not None,
        "recorded": recorded is not None,
        "created": created,
    }
    if problems:
        detail["error"] = "；".join(problems)
        message = "历史目录配置有误：" + "；".join(problems)
    elif active is None:
        message = "历史目录未配置（默认关闭）；不会写入 CB_BATON_HISTORY_DIR，不影响原有发送与审批"
    elif created:
        message = f"历史目录已启用且合法：{active}（安装器不创建、不删除历史数据）"
    else:
        message = f"历史目录已配置：{active}（尚未创建；首次使用历史/账本时由服务创建，doctor 不创建）"
    check = _check("history_dir", ok, message, **detail)
    info = {"ok": ok, **detail}
    return check, info


def collect_doctor(
    args: argparse.Namespace,
    env: Mapping[str, str],
    python_override: str | None = None,
    cli_override: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (result, meta). Never mutates files, never logs in, never reads credentials."""
    platform_info = detect_platform()
    checks: list[dict[str, Any]] = []
    checks.append(_check(
        "python", python_supported(),
        f"Python {pyplatform.python_version()}（需要 {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+）",
    ))
    checks.append(_check(
        "platform", platform_info.supported,
        f"平台 {platform_info.detail}",
        platform=pyplatform.system(), arch=pyplatform.machine(),
    ))
    history_info: dict[str, Any] = {
        "ok": True,
        "enabled": False,
        "configured": False,
        "dir": None,
        "registered": False,
        "recorded": False,
        "created": False,
    }

    install_dir_raw = getattr(args, "install_dir", None) or env.get("CB_BATON_INSTALL_DIR")
    install_dir = _expand_path(install_dir_raw) if install_dir_raw else _default_paths(env)["install_dir"]
    meta, meta_err = _read_meta(install_dir)

    if meta_err:
        checks.append(_check("install", False, f"安装记录损坏：{meta_err}", install_dir=str(install_dir)))
    elif meta is None:
        checks.append(_check("install", False, f"未发现安装：{install_dir / META_NAME} 不存在", install_dir=str(install_dir)))
    else:
        registered_server: dict[str, Any] | None = None
        cfg_raw = meta.get("codex_config")
        if isinstance(cfg_raw, str) and cfg_raw.strip():
            registered_server = _registered_server(Path(cfg_raw))
        history_check, history_info = _diagnose_history_dir(
            meta,
            env,
            registered_server if meta.get("codex_registered") else None,
        )
        checks.append(history_check)
        missing: list[str] = []
        modified: list[str] = []
        for rel, entry in sorted(meta["files"].items()):
            if not isinstance(entry, dict) or not isinstance(entry.get("sha256"), str):
                modified.append(str(rel))
                continue
            if not _manifest_rel_ok(rel):
                modified.append(str(rel))
                continue
            p = install_dir / rel
            if p.is_symlink() or not p.is_file():
                missing.append(rel)
            else:
                try:
                    if _sha256_file(p) != entry["sha256"]:
                        modified.append(rel)
                except OSError:
                    missing.append(rel)
        files_ok = not missing and not modified and bool(meta["files"])
        detail_parts = []
        if missing:
            detail_parts.append("缺失：" + ", ".join(missing[:8]))
        if modified:
            detail_parts.append("被修改：" + ", ".join(modified[:8]))
        msg = f"安装文件完整（{len(meta['files'])} 个文件，版本 {meta['version']}）" if files_ok else "安装文件不完整：" + "；".join(detail_parts)
        checks.append(_check("install", files_ok, msg, install_dir=str(install_dir), version=meta["version"]))
        if meta.get("version") != TARGET_VERSION:
            checks.append(_check(
                "version", True,
                f"已安装版本 {meta.get('version')} 与当前安装器版本 {TARGET_VERSION} 不同（可用 update 更新）",
                installed=meta.get("version"), installer=TARGET_VERSION,
            ))

    # Effective settings come from the install record when present.
    cli_info = CliInfo(error="未检测到可用的独立 CodeBuddy Code CLI")
    if meta is not None:
        try:
            paths_settings = _settings_from_meta(meta, python_override or str(meta.get("python") or _python_executable()), None)
        except InstallError as exc:
            checks.append(_check("meta", False, str(exc)))
            paths_settings = None
        if paths_settings is not None:
            locked = model_is_locked(paths_settings.model)
            checks.append(_check(
                "model", True,
                (
                    f"模型已锁定为 {paths_settings.model}：已写 CB_BATON_MODEL，任务级 model 切换会被覆盖"
                    if locked else
                    f"模型未锁定：使用服务内置默认 {DEFAULT_MODEL}（未写 CB_BATON_MODEL，可按任务切换 model）"
                ),
                default=DEFAULT_MODEL, selected=paths_settings.model, locked=locked,
            ))
        # CLI: explicit --cli (diagnostic override) wins, then recorded path, env, PATH, npm prefix.
        preferred: list[tuple[str | None, str]] = []
        if cli_override:
            preferred.append((cli_override, "--cli"))
        preferred.append((meta.get("cli_path"), "已安装记录"))
        env_cli = env.get("CB_BATON_CLI")
        if env_cli:
            preferred.append((env_cli, "环境变量 CB_BATON_CLI"))
        cli_info = locate_cli(preferred=preferred, env=env)
        if cli_override and cli_info.path and Path(cli_info.path).resolve(strict=False) != Path(cli_override).expanduser().resolve(strict=False):
            # Should not happen: preferred is tried first; kept for safety.
            pass

        # Data / workspace checks.
        ws = Path(str(meta.get("workspace_home", "")))
        ws_ok = False
        if str(ws) and ws.is_dir() and not ws.is_symlink():
            ws_ok = os.access(ws, os.W_OK)
        checks.append(_check(
            "workspace_home", ws_ok,
            f"workspace home {'可写' if ws_ok else '缺失或不可写'}：{ws}（不会把凭据或配置放在这里）",
        ))
        data_dir = Path(str(meta.get("data_dir", "")))
        checks.append(_check(
            "data_dir", data_dir.is_dir() and os.access(data_dir, os.W_OK),
            f"数据目录 {'可用' if (data_dir.is_dir() and os.access(data_dir, os.W_OK)) else '缺失或不可写'}：{data_dir}",
        ))

        # Wrapper + recorded python command.
        wrapper_info = meta.get("wrapper") if isinstance(meta.get("wrapper"), dict) else {}
        wrapper_path = Path(str(wrapper_info.get("path", "")))
        wrapper_ok = False
        if str(wrapper_path) and wrapper_path.is_file() and not wrapper_path.is_symlink():
            try:
                wrapper_ok = _sha256_file(wrapper_path) == wrapper_info.get("sha256")
            except OSError:
                wrapper_ok = False
        checks.append(_check(
            "wrapper", wrapper_ok,
            f"启动器 {'完整' if wrapper_ok else '缺失或被修改（重新运行 install/update 可修复）'}：{wrapper_path}",
            path=str(wrapper_path),
        ))
        py_cmd = str(meta.get("python", ""))
        py_path = Path(py_cmd) if py_cmd else None
        py_ok = bool(py_path and py_path.is_absolute() and py_path.is_file() and (os.name == "nt" or os.access(py_path, os.X_OK)))
        checks.append(_check("python_command", py_ok, f"MCP 启动使用的 Python：{py_cmd or '未记录'}"))

        # CLI.
        if cli_info.path:
            checks.append(_check(
                "cli", True,
                f"已检测到独立 CodeBuddy Code CLI：{cli_info.path}（{cli_info.version}）",
                path=cli_info.path, version=cli_info.version, source=cli_info.source,
            ))
        else:
            checks.append(_check(
                "cli", False,
                "未检测到可用的独立 CodeBuddy Code CLI。安装并登录后可重新运行 install/update 刷新配置；"
                "如需由安装器执行官方 npm 安装，请使用 --install-cli 明确同意，或用 --cli 指定绝对路径。",
                attempts=cli_info.error,
            ))

        # Codex registration.
        if paths_settings is None:
            checks.append(_check(
                "codex", False,
                "安装记录缺少必要字段，无法校验 Codex 注册；请重新运行 install/update。",
            ))
        elif meta.get("codex_registered"):
            config_path = Path(str(meta.get("codex_config", "")))
            try:
                text = _read_config_text(config_path)
            except InstallError as exc:
                checks.append(_check("codex", False, str(exc), path=str(config_path)))
            else:
                if text is None:
                    checks.append(_check("codex", False, f"Codex 配置不存在：{config_path}", path=str(config_path)))
                else:
                    try:
                        parsed = _parse_toml_text(text, str(config_path))
                        actual = _existing_server(parsed, str(config_path))
                        expected = build_server(Settings(
                            install_dir=paths_settings.install_dir,
                            bin_dir=paths_settings.bin_dir,
                            data_dir=paths_settings.data_dir,
                            workspace_home=paths_settings.workspace_home,
                            codex_config=paths_settings.codex_config,
                            model=paths_settings.model,
                            approval=paths_settings.approval,
                            approval_channel=paths_settings.approval_channel,
                            preauth=paths_settings.preauth,
                            history_dir=paths_settings.history_dir,
                            cli_path=cli_info.path,
                            python=str(meta.get("python") or _python_executable()),
                        ))
                        diffs = _diff_server_fields(actual, expected)
                        checks.append(_check(
                            "codex", not diffs,
                            f"Codex MCP 注册已就绪：{config_path}" if not diffs else
                            f"Codex MCP 注册与安装设置不一致（{', '.join(diffs)}）；重新运行 install/update",
                            path=str(config_path), mismatched_fields=diffs,
                        ))
                    except InstallError as exc:
                        checks.append(_check("codex", False, str(exc), path=str(config_path)))
        else:
            checks.append(_check("codex", True, "未注册 Codex MCP（安装时使用了 --no-codex）；如需注册请重新运行 install/update --codex", skipped=True))

        npm = shutil.which("npm", path=env.get("PATH") or os.defpath)
        checks.append(_check("npm", True, f"npm {'可用' if npm else '未在 PATH 中找到（仅在安装/更新 CLI 时需要）'}", available=bool(npm)))
    else:
        npm = shutil.which("npm", path=env.get("PATH") or os.defpath)
        checks.append(_check("npm", True, f"npm {'可用' if npm else '未在 PATH 中找到'}", available=bool(npm)))

    # Login is intentionally never verified from credentials.
    checks.append(_check(
        "login", True,
        LOGIN_GUIDANCE + " 登录状态：未验证（auth_verified=false）。",
        verified=False, guidance=LOGIN_GUIDANCE,
    ))
    checks.append(_check(
        "auth_verified", True,
        "登录凭据校验：未执行（auth_verified=false）；安装器不读取 token、Keychain 或 ~/.codebuddy 配置。",
        auth_verified=False,
    ))

    errors = [c for c in checks if not c["ok"] and c.get("level") == "error"]
    warnings = [c for c in checks if not c["ok"] and c.get("level") == "warning"]
    ok = not errors
    summary = {
        "ok": ok,
        "checks": len(checks),
        "errors": len(errors),
        "warnings": len(warnings),
    }
    result: dict[str, Any] = {
        "command": "doctor",
        "ok": ok,
        "version": TARGET_VERSION,
        "install_dir": str(install_dir),
        "installed_version": meta.get("version") if meta else None,
        "platform": {"system": platform_info.platform, "arch": platform_info.arch, "detail": platform_info.detail},
        "python": pyplatform.python_version(),
        "checks": checks,
        "summary": summary,
        "history": history_info,
        "history_dir": history_info.get("dir"),
        "login": {"auth_verified": False, "guidance": LOGIN_GUIDANCE},
        "cli": {"found": bool(cli_info.path), "path": cli_info.path, "version": cli_info.version},
    }
    return result, meta or {}


def _manifest_rel_ok(rel: str) -> bool:
    if not isinstance(rel, str) or not rel or rel.startswith(("/", "\\")):
        return False
    parts = rel.replace("\\", "/").split("/")
    return all(part not in ("", ".", "..") for part in parts) and ":" not in parts[0]


def _doctor_lines(result: Mapping[str, Any]) -> list[str]:
    lines = [f"codebuddy-baton doctor（安装器 {result['version']}）"]
    for c in result["checks"]:
        if c["ok"]:
            tag = "通过" if "level" not in c else "信息"
        else:
            tag = "失败" if c.get("level") == "error" else "警告"
        lines.append(f"  [{tag}] {c['name']}: {c['message']}")
    s = result["summary"]
    lines.append(f"自检结果：{'通过' if result['ok'] else '未通过'}（检查 {s['checks']} 项，错误 {s['errors']}，警告 {s['warnings']}）")
    if result.get("installed_version"):
        lines.append(f"已安装版本：{result['installed_version']}；安装器版本：{result['version']}")
    lines.append(LOGIN_GUIDANCE)
    return lines


def _self_check_for_result(
    install_dir: Path, env: Mapping[str, str], args: argparse.Namespace
) -> dict[str, Any]:
    dargs = argparse.Namespace(install_dir=str(install_dir), cli=getattr(args, "cli", None))
    try:
        res, _meta = collect_doctor(dargs, env)
    except Exception as exc:  # self-check must never mask a completed install
        return {"ok": False, "summary": {"checks": 0, "errors": 1, "warnings": 0}, "issues": [f"自检执行失败：{exc}"], "login": {"auth_verified": False}}
    issues = [f"{c['name']}: {c['message']}" for c in res["checks"] if not c["ok"]]
    return {
        "ok": bool(res["ok"]),
        "summary": res["summary"],
        "issues": issues,
        "login": res["login"],
    }


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_install(args: argparse.Namespace) -> tuple[int, dict[str, Any], list[str]]:
    env = os.environ
    platform_info = detect_platform()
    if not platform_info.supported:
        raise InstallError(platform_info.detail)
    if platform_info.platform not in ("macos", "windows"):  # detect_platform already restricts
        raise InstallError(platform_info.detail)

    source = _expand_path(args.source) if getattr(args, "source", None) else _default_source_root()
    _validate_source(source)
    settings = _resolve_install_settings(args, env)
    if _is_within(source, settings.install_dir) or source == settings.install_dir:
        raise InstallError("源目录不能位于安装目录内；请从发布包/源码目录运行安装器，并选择另一个安装目录")
    source_files = _collect_source_files(source)
    warnings: list[str] = []
    force = bool(getattr(args, "force", False))

    old_meta, meta_err = _read_meta(settings.install_dir)
    if meta_err:
        if not force:
            raise InstallError(f"安装目录中存在损坏的 meta.json（{meta_err}），拒绝覆盖；确认覆盖请加 --force")
        old_meta = None
    _install_dir_conflict(settings.install_dir, old_meta, force)
    _preflight_wrapper(settings.bin_dir, old_meta, force)
    codex_enabled = getattr(args, "codex", None)
    if codex_enabled is None:
        codex_enabled = True
    registered_server = _registered_server(settings.codex_config)
    registered_env = _server_env(registered_server)
    settings.history_dir = _resolve_history_setting(args, settings, env, registered_server)
    _validate_layout(settings, env, roots=_roots_for_history(env, registered_env))
    settings.preauth = _resolve_preauth_mode(
        getattr(args, "preauth", None), old_meta, settings.codex_config, bool(codex_enabled),
    )
    if codex_enabled:
        _preflight_codex(settings.codex_config, force)

    # Validate an explicitly given --cli before prompting/installing anything.
    if getattr(args, "cli", None):
        probe = validate_cli(args.cli)
        if probe.path is None:
            raise InstallError(f"--cli 指定的 CodeBuddy Code CLI 不可用：{probe.error}")
    cli_info, installed_now = resolve_cli_for_apply(args, env, previous_path=None, json_mode=bool(args.json), warnings=warnings)
    settings.cli_path = cli_info.path
    # If the final CLI path differs from the preflight (e.g. PATH vs prompt), repeat ownership checks only.
    if codex_enabled:
        _preflight_codex(settings.codex_config, force)
        plan_register(_read_config_text(settings.codex_config), build_server(settings), force, str(settings.codex_config))

    apply_result = _apply_install(
        settings, source_files, old_meta, bool(codex_enabled), force, cli_info,
    )
    warnings.extend(apply_result.warnings)
    self_check = _self_check_for_result(settings.install_dir, env, args)

    result: dict[str, Any] = {
        "command": "install",
        "ok": True,
        "changed": True,
        "version": TARGET_VERSION,
        "install_dir": str(settings.install_dir),
        "bin_dir": str(settings.bin_dir),
        "data_dir": str(settings.data_dir),
        "workspace_home": str(settings.workspace_home),
        "history_dir": str(settings.history_dir) if settings.history_dir is not None else None,
        "codex_config": str(settings.codex_config),
        "codex": apply_result.codex,
        "cli": {
            "found": bool(cli_info.path),
            "path": cli_info.path,
            "version": cli_info.version,
            "installed_now": installed_now,
            "source": cli_info.source,
        },
        "install_backup": apply_result.install_backup,
        "wrapper": str(apply_result.wrapper_path),
        "defaults": {"model": settings.model, "approval": settings.approval},
        "approval_channel": settings.approval_channel,
        "preauth": settings.preauth,
        "model_lock": _model_lock_info(settings.model),
        "warnings": warnings,
        "login": {"auth_verified": False, "guidance": LOGIN_GUIDANCE},
        "self_check": self_check,
    }
    lines = [f"codebuddy-baton {TARGET_VERSION} 安装完成", f"  安装目录：{settings.install_dir}",
             f"  启动器：{apply_result.wrapper_path}",
             f"  {_model_summary(settings.model)}",
             f"  审批模式：{settings.approval}（CB_BATON_APPROVAL）",
             f"  项目预授权：{settings.preauth}（CB_BATON_PREAUTH；默认 off）",
             f"  workspace home：{settings.workspace_home}",
             f"  {_history_summary(settings.history_dir)}",
             f"  Codex 配置：{apply_result.codex.get('config_path')}（{apply_result.codex.get('action')}）"]
    if apply_result.codex.get("backup"):
        lines.append(f"  Codex 配置备份：{apply_result.codex['backup']}")
    if apply_result.install_backup:
        lines.append(f"  旧安装备份：{apply_result.install_backup}")
    if cli_info.path:
        lines.append(f"  CLI：{cli_info.path}（{cli_info.version}）" + ("（本次经同意通过 npm 官方包安装）" if installed_now else ""))
    else:
        lines.append("  CLI：未检测到独立的 CodeBuddy Code CLI。")
        lines.append("        安装 CLI 后可重新运行安装/更新以刷新配置；需要由本安装器执行官方 npm 安装时，请明确加 --install-cli。")
    lines.extend(_warnings_lines(warnings))
    lines.append(f"  {LOGIN_GUIDANCE}")
    lines.append("  提示：重新启动 Codex 会话使 MCP 注册生效。")
    lines.extend(_self_check_lines(self_check))
    return 0, result, lines


def _warnings_lines(warnings: Sequence[str]) -> list[str]:
    return [f"  [提示] {w}" for w in warnings]


def _self_check_lines(self_check: Mapping[str, Any]) -> list[str]:
    s = self_check.get("summary") or {}
    lines = [f"自检：{'通过' if self_check.get('ok') else '有未通过项'}（检查 {s.get('checks', 0)} 项，错误 {s.get('errors', 0)}，警告 {s.get('warnings', 0)}）"]
    for issue in self_check.get("issues", [])[:6]:
        lines.append(f"  - {issue}")
    return lines


def cmd_update(args: argparse.Namespace) -> tuple[int, dict[str, Any], list[str]]:
    env = os.environ
    platform_info = detect_platform()
    if not platform_info.supported:
        raise InstallError(platform_info.detail)

    raw_source = getattr(args, "source", None)
    if raw_source and "://" in raw_source:
        raise InstallError("更新只接受本地发布包目录，不接受 URL/远程地址（安装器不联网下载）。请先下载并解压新发布包，再从该目录运行更新。")
    source = _expand_path(raw_source) if raw_source else _default_source_root()
    _validate_source(source)
    source_files = _collect_source_files(source)

    install_dir_raw = getattr(args, "install_dir", None) or env.get("CB_BATON_INSTALL_DIR")
    install_dir = _expand_path(install_dir_raw) if install_dir_raw else _default_paths(env)["install_dir"]
    home = _home_dir(env)
    if _is_root(install_dir) or install_dir == home:
        raise InstallError(f"安装目录不能是根目录或用户主目录：{install_dir}")
    if not install_dir.exists() or not install_dir.is_dir() or install_dir.is_symlink():
        raise InstallError(f"未检测到现有安装：{install_dir}。请先运行 install 子命令。")
    old_meta, meta_err = _read_meta(install_dir)
    if meta_err:
        raise InstallError(f"现有安装记录损坏（{meta_err}），无法更新；请先处理或重新运行 install --force。")
    if old_meta is None:
        raise InstallError(f"未检测到本工具的现有安装（缺少 {install_dir / META_NAME}）；请先运行 install。")

    # Directory overrides must match the install record; update never relocates.
    for attr, key, label in (
        ("bin_dir", "bin_dir", "启动器目录"),
        ("data_dir", "data_dir", "数据目录"),
        ("workspace_home", "workspace_home", "workspace home"),
        ("codex_config", "codex_config", "Codex 配置路径"),
    ):
        given = getattr(args, attr, None)
        if given:
            given_p = _expand_path(given)
            old_p = _expand_path(str(old_meta.get(key, "")))
            if given_p != old_p:
                raise InstallError(f"update 不更改{label}；请保持原位置，或先 uninstall 再 install。")
    for key in ("install_dir", "bin_dir", "data_dir", "workspace_home", "codex_config", "python", "model"):
        if not isinstance(old_meta.get(key), str) or not old_meta.get(key):
            raise InstallError(f"安装记录缺少字段 {key}，无法更新；请先重新运行 install。")
    if _expand_path(old_meta["install_dir"]) != install_dir:
        raise InstallError("安装目录与安装记录不一致，拒绝更新。")
    if _is_within(source, install_dir) or source == install_dir:
        raise InstallError("新发布包目录不能位于当前安装目录内（更新只从本地新发布包执行）。")

    old_version = str(old_meta["version"])
    try:
        cmp = compare_versions(TARGET_VERSION, old_version)
    except ValueError:
        cmp = 0
    if cmp < 0 and not getattr(args, "allow_downgrade", False):
        raise InstallError(
            f"拒绝降级：已安装 {old_version}，当前发布包 {TARGET_VERSION} 更旧。"
            "确认降级请加 --allow-downgrade。"
        )

    codex_opt = getattr(args, "codex", None)
    codex_enabled = bool(old_meta.get("codex_registered", False)) if codex_opt is None else bool(codex_opt)

    if getattr(args, "approval", None):
        resolved_approval = args.approval
    else:
        recorded_approval = old_meta.get("approval")
        if isinstance(recorded_approval, str) and recorded_approval.strip():
            recorded_approval = recorded_approval.strip().lower()
            if recorded_approval not in APPROVAL_CHOICES:
                raise InstallError(
                    f"安装记录中的审批模式无效：{recorded_approval!r}；"
                    "请使用 --approval 明确指定或重新运行 install。"
                )
        else:
            recorded_approval = None
        registered_approval = (
            _registered_approval(_expand_path(old_meta["codex_config"]))
            if codex_enabled else None
        )
        resolved_approval = (
            _stricter_approval(recorded_approval, registered_approval)
            or DEFAULT_APPROVAL
        )

    if getattr(args, "approval_channel", None):
        resolved_channel = args.approval_channel.strip().lower()
    else:
        recorded_channel = old_meta.get("approval_channel")
        if isinstance(recorded_channel, str) and recorded_channel.strip():
            recorded_channel = recorded_channel.strip().lower()
            if recorded_channel not in APPROVAL_CHANNELS:
                raise InstallError(
                    f"安装记录中的审批渠道无效：{recorded_channel!r}；"
                    "请使用 --approval-channel 明确指定或重新运行 install。"
                )
        else:
            recorded_channel = None
        registered_channel = (
            _registered_approval_channel(_expand_path(old_meta["codex_config"]))
            if codex_enabled
            else None
        )
        resolved_channel = (
            registered_channel or recorded_channel or DEFAULT_APPROVAL_CHANNEL
        )
    _validate_approval_channel(resolved_channel)
    resolved_preauth = _resolve_preauth_mode(
        getattr(args, "preauth", None),
        old_meta,
        _expand_path(old_meta["codex_config"]),
        codex_enabled,
    )

    settings = Settings(
        install_dir=install_dir,
        bin_dir=_expand_path(old_meta["bin_dir"]),
        data_dir=_expand_path(old_meta["data_dir"]),
        workspace_home=_expand_path(old_meta["workspace_home"]),
        codex_config=_expand_path(old_meta["codex_config"]),
        model=(getattr(args, "model", None) or old_meta["model"]).strip(),
        approval=resolved_approval.strip().lower(),
        approval_channel=resolved_channel,
        preauth=resolved_preauth,
        history_dir=None,
        cli_path=None,
        python=_python_executable(),
    )
    _validate_model_approval(settings.model, settings.approval)
    registered_server = _registered_server(settings.codex_config)
    registered_env = _server_env(registered_server)
    settings.history_dir = _resolve_history_setting(args, settings, env, registered_server)
    _validate_layout(settings, env, roots=_roots_for_history(env, registered_env))
    warnings: list[str] = []
    if getattr(args, "cli", None):
        probe = validate_cli(args.cli)
        if probe.path is None:
            raise InstallError(f"--cli 指定的 CodeBuddy Code CLI 不可用：{probe.error}")
    # Conflict preflight finishes before any npm CLI installation or file change.
    _preflight_wrapper(settings.bin_dir, old_meta, False)
    if codex_enabled:
        _preflight_codex(settings.codex_config, False)
    cli_info, installed_now = resolve_cli_for_apply(
        args, env, previous_path=old_meta.get("cli_path"), json_mode=bool(args.json), warnings=warnings,
    )
    settings.cli_path = cli_info.path

    if codex_enabled:
        plan_register(_read_config_text(settings.codex_config), build_server(settings), False, str(settings.codex_config))

    # No-op detection: identical files/settings/wrapper/config -> nothing to do.
    new_manifest = _source_manifest(source_files)
    wrapper_path = _wrapper_path(settings.bin_dir)
    wrapper_sha = _sha256_bytes(render_wrapper(settings.python, str(settings.install_dir / "bin" / "codebuddy-baton")).encode("utf-8"))
    wrapper_ok = False
    if wrapper_path.is_file() and not wrapper_path.is_symlink():
        try:
            wrapper_ok = _sha256_file(wrapper_path) == wrapper_sha
        except OSError:
            wrapper_ok = False
    old_wrapper = old_meta.get("wrapper") if isinstance(old_meta.get("wrapper"), dict) else {}
    config_unchanged = True
    if codex_enabled:
        _, action, _ = plan_register(_read_config_text(settings.codex_config), build_server(settings), False, str(settings.codex_config))
        config_unchanged = action == "unchanged"
    same_files = old_meta.get("files") == new_manifest
    same_settings = (
        old_meta.get("version") == TARGET_VERSION
        and str(old_meta.get("python")) == settings.python
        and str(old_meta.get("bin_dir")) == str(settings.bin_dir)
        and str(old_meta.get("data_dir")) == str(settings.data_dir)
        and str(old_meta.get("workspace_home")) == str(settings.workspace_home)
        and old_meta.get("history_dir") == (
            str(settings.history_dir) if settings.history_dir is not None else None
        )
        and str(old_meta.get("codex_config")) == str(settings.codex_config)
        and old_meta.get("cli_path") == settings.cli_path
        and old_meta.get("model") == settings.model
        and old_meta.get("approval") == settings.approval
        and old_meta.get(
            "approval_channel", DEFAULT_APPROVAL_CHANNEL
        ) == settings.approval_channel
        and old_meta.get("preauth", DEFAULT_PREAUTH) == settings.preauth
        and bool(old_meta.get("codex_registered", False)) == codex_enabled
        and wrapper_ok
        and old_wrapper.get("sha256") == wrapper_sha
        and str(old_wrapper.get("path")) == str(wrapper_path)
        and config_unchanged
    )
    if same_files and same_settings and not installed_now:
        self_check = _self_check_for_result(settings.install_dir, env, args)
        result: dict[str, Any] = {
            "command": "update", "ok": True, "changed": False, "version": TARGET_VERSION,
            "previous_version": old_version, "install_dir": str(settings.install_dir),
            "history_dir": str(settings.history_dir) if settings.history_dir is not None else None,
            "message": "已是最新版本且文件/配置无变化，未写入任何文件",
            "codex": {"action": "unchanged", "changed": False, "backup": None},
            "install_backup": None, "cli": {"found": bool(cli_info.path), "path": cli_info.path, "version": cli_info.version, "installed_now": installed_now},
            "defaults": {"model": settings.model, "approval": settings.approval},
            "approval_channel": settings.approval_channel,
            "preauth": settings.preauth,
            "model_lock": _model_lock_info(settings.model),
            "warnings": warnings, "login": {"auth_verified": False, "guidance": LOGIN_GUIDANCE},
            "self_check": self_check,
        }
        lines = [f"codebuddy-baton 已是最新（{TARGET_VERSION}），文件与配置均无变化。"]
        lines.append(f"  {_model_summary(settings.model)}")
        lines.append(f"  项目预授权：{settings.preauth}（CB_BATON_PREAUTH；默认 off）")
        lines.append(f"  {_history_summary(settings.history_dir)}")
        lines.extend(_warnings_lines(warnings))
        lines.append(f"  {LOGIN_GUIDANCE}")
        return 0, result, lines

    apply_result = _apply_install(settings, source_files, old_meta, codex_enabled, False, cli_info)
    warnings.extend(apply_result.warnings)
    self_check = _self_check_for_result(settings.install_dir, env, args)
    result = {
        "command": "update",
        "ok": True,
        "changed": True,
        "version": TARGET_VERSION,
        "previous_version": old_version,
        "install_dir": str(settings.install_dir),
        "bin_dir": str(settings.bin_dir),
        "data_dir": str(settings.data_dir),
        "workspace_home": str(settings.workspace_home),
        "history_dir": str(settings.history_dir) if settings.history_dir is not None else None,
        "codex_config": str(settings.codex_config),
        "codex": apply_result.codex,
        "cli": {"found": bool(cli_info.path), "path": cli_info.path, "version": cli_info.version, "installed_now": installed_now, "source": cli_info.source},
        "install_backup": apply_result.install_backup,
        "wrapper": str(apply_result.wrapper_path),
        "defaults": {"model": settings.model, "approval": settings.approval},
        "approval_channel": settings.approval_channel,
        "preauth": settings.preauth,
        "model_lock": _model_lock_info(settings.model),
        "warnings": warnings,
        "login": {"auth_verified": False, "guidance": LOGIN_GUIDANCE},
        "self_check": self_check,
    }
    lines = [f"codebuddy-baton 更新完成：{old_version} -> {TARGET_VERSION}",
             f"  安装目录：{settings.install_dir}",
             f"  Codex 配置：{apply_result.codex.get('config_path')}（{apply_result.codex.get('action')}）"]
    if apply_result.codex.get("backup"):
        lines.append(f"  Codex 配置备份：{apply_result.codex['backup']}")
    if apply_result.install_backup:
        lines.append(f"  旧安装备份：{apply_result.install_backup}")
    lines.append(f"  {_model_summary(settings.model)}；审批模式：{settings.approval}；项目预授权：{settings.preauth}；workspace home：{settings.workspace_home}")
    lines.append(f"  {_history_summary(settings.history_dir)}")
    if cli_info.path:
        lines.append(f"  CLI：{cli_info.path}（{cli_info.version}）")
    else:
        lines.append("  CLI：未检测到可用的独立 CodeBuddy Code CLI。")
    lines.extend(_warnings_lines(warnings))
    lines.append(f"  {LOGIN_GUIDANCE}")
    lines.append("  提示：重新启动 Codex 会话使更新生效。")
    lines.extend(_self_check_lines(self_check))
    return 0, result, lines


def _backup_path_file(src: Path, backup_root: Path, rel: str) -> Path:
    dest = backup_root / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)
    return dest


def cmd_uninstall(args: argparse.Namespace) -> tuple[int, dict[str, Any], list[str]]:
    env = os.environ
    force = bool(getattr(args, "force", False))
    install_raw = getattr(args, "install_dir", None) or env.get("CB_BATON_INSTALL_DIR")
    install_dir = _expand_path(install_raw) if install_raw else _default_paths(env)["install_dir"]
    home = _home_dir(env)
    if _is_root(install_dir) or install_dir == home:
        raise InstallError(f"安装目录不能是根目录或用户主目录：{install_dir}")
    meta, meta_err = _read_meta(install_dir)
    if meta_err:
        raise InstallError(f"安装记录损坏（{meta_err}），拒绝自动卸载；请检查后重试。")

    defaults = _default_paths(env)

    def pick(attr: str, env_name: str, meta_key: str | None, default: Path | None) -> Path | None:
        raw = getattr(args, attr, None) or env.get(env_name)
        if raw:
            return _expand_path(raw)
        if meta and meta_key and isinstance(meta.get(meta_key), str) and meta.get(meta_key):
            return _expand_path(meta[meta_key])
        return default

    bin_dir = pick("bin_dir", "CB_BATON_BIN_DIR", "bin_dir", defaults["bin_dir"])
    data_dir = pick("data_dir", "CB_BATON_DATA_DIR", "data_dir", defaults["data_dir"])
    codex_config = pick("codex_config", "CB_BATON_CODEX_CONFIG", "codex_config", defaults["codex_config"])
    assert bin_dir is not None and data_dir is not None and codex_config is not None
    workspace_home = pick("workspace_home", "CB_BATON_WORKSPACE_HOME", "workspace_home", data_dir / "workspaces")
    codex_enabled = getattr(args, "codex", None) is not False

    notes: list[str] = []
    warnings: list[str] = []
    conflicts: list[str] = []
    removed_files: list[str] = []
    removed_wrapper: str | None = None
    backups: list[str] = []
    uninstall_stamp = _stamp()
    uninstall_backup_root: Path | None = None

    def backup_root() -> Path:
        nonlocal uninstall_backup_root
        if uninstall_backup_root is None:
            _ensure_dir(data_dir, 0o700, "数据目录")
            root = _unique_path(data_dir / "backups" / f"uninstall-{uninstall_stamp}")
            root.mkdir(parents=True, exist_ok=False)
            uninstall_backup_root = root
        return uninstall_backup_root

    if meta is None:
        if install_dir.exists() or install_dir.is_symlink():
            if install_dir.is_symlink() or not install_dir.is_dir():
                raise InstallError(f"安装目录已存在但不是目录：{install_dir}")
            try:
                nonempty = any(install_dir.iterdir())
            except OSError as exc:
                raise InstallError(f"无法读取安装目录 {install_dir}：{exc}") from exc
            if nonempty:
                raise InstallError(
                    f"目录 {install_dir} 不是本安装器管理的安装目录（未找到有效 {META_NAME}），拒绝卸载。"
                )
        notes.append("未发现本工具的程序安装（可能已卸载或路径不同）。")
    else:
        if not install_dir.exists() or install_dir.is_symlink() or not install_dir.is_dir():
            raise InstallError(f"安装记录存在但安装目录不可用：{install_dir}")
        install_dir_real = install_dir.resolve(strict=False)
        files = meta.get("files") if isinstance(meta.get("files"), dict) else {}
        for rel, entry in sorted(files.items()):
            if not _manifest_rel_ok(rel):
                conflicts.append(f"安装清单包含不安全路径 {rel!r}，已跳过")
                continue
            path = install_dir / rel
            try:
                path_real = path.resolve(strict=False)
            except OSError:
                path_real = None
            if path_real is None or not _is_within(path_real, install_dir_real):
                conflicts.append(f"{rel} 解析后越出安装目录（可能被符号链接重定向），已跳过")
                continue
            expected = entry.get("sha256") if isinstance(entry, dict) else None
            if path.is_symlink():
                conflicts.append(f"{rel} 已被替换为符号链接，已保留")
                continue
            if not path.exists():
                notes.append(f"清单文件缺失（跳过）：{rel}")
                continue
            if not path.is_file():
                conflicts.append(f"{rel} 不是普通文件，已保留")
                continue
            try:
                actual = _sha256_file(path)
            except OSError as exc:
                conflicts.append(f"无法读取 {rel}：{exc}；已保留")
                continue
            if actual == expected:
                try:
                    path.unlink()
                    removed_files.append(rel)
                except OSError as exc:
                    conflicts.append(f"无法删除 {rel}：{exc}")
            elif force:
                try:
                    dest = _backup_path_file(path, backup_root(), rel)
                    backups.append(str(dest))
                    path.unlink()
                    removed_files.append(rel)
                except OSError as exc:
                    conflicts.append(f"删除被修改文件 {rel} 失败：{exc}")
            else:
                conflicts.append(f"{rel} 在安装后被修改，已保留；确认删除请加 --force（会先备份）")

        # Remove runtime-generated bytecode caches inside the managed dirs.
        for cache_rel in ("cb_baton/__pycache__", "bin/__pycache__"):
            cdir = install_dir / cache_rel
            if cdir.is_dir() and not cdir.is_symlink():
                try:
                    for child in cdir.iterdir():
                        if child.is_file() and child.suffix in (".pyc", ".pyo"):
                            child.unlink()
                    cdir.rmdir()
                except OSError:
                    pass
    # Wrapper removal (only our own marker/hash-managed file, unless --force).
    wrapper_targets: list[Path] = []
    if meta and isinstance(meta.get("wrapper"), dict) and isinstance(meta["wrapper"].get("path"), str):
        wrapper_targets.append(Path(meta["wrapper"]["path"]))
    default_wrapper = _wrapper_path(bin_dir)
    if all(str(default_wrapper) != str(p) for p in wrapper_targets):
        wrapper_targets.append(default_wrapper)
    meta_wrapper_sha = None
    if meta and isinstance(meta.get("wrapper"), dict):
        meta_wrapper_sha = meta["wrapper"].get("sha256")
    for wpath in wrapper_targets:
        if not wpath.exists() and not wpath.is_symlink():
            continue
        if wpath.is_symlink() or not wpath.is_file():
            warnings.append(f"启动器位置存在非普通文件/符号链接，未改动：{wpath}")
            continue
        try:
            raw = wpath.read_bytes()
        except OSError as exc:
            conflicts.append(f"无法读取启动器 {wpath}：{exc}")
            continue
        sha = _sha256_bytes(raw)
        text = raw.decode("utf-8", errors="replace")
        ours = WRAPPER_MARKER in text
        if meta_wrapper_sha and sha == meta_wrapper_sha and ours:
            try:
                wpath.unlink()
                removed_wrapper = str(wpath)
            except OSError as exc:
                conflicts.append(f"无法删除启动器 {wpath}：{exc}")
        elif ours and force:
            try:
                dest = backup_root() / wpath.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(wpath, dest)
                backups.append(str(dest))
                wpath.unlink()
                removed_wrapper = str(wpath)
            except OSError as exc:
                conflicts.append(f"无法删除启动器 {wpath}：{exc}")
        elif ours:
            conflicts.append(f"启动器 {wpath} 在安装后被修改，已保留；确认删除请加 --force（会先备份）")
        elif meta_wrapper_sha and str(wpath) == str((meta.get("wrapper") or {}).get("path")):
            conflicts.append(f"启动器位置 {wpath} 现为非本安装器管理的内容，已保留；确认删除请加 --force")
        else:
            notes.append(f"启动器位置存在其他文件，未改动：{wpath}")

    # Keep meta.json when program files or the launcher need manual attention,
    # so a later retry (or --force) can still recognize this installation.
    program_conflict = bool(conflicts)

    # Codex registration removal.
    codex_result: dict[str, Any]
    if not codex_enabled:
        codex_result = {
            "action": "skipped", "changed": False, "backup": None,
            "config_path": str(codex_config), "message": "未修改 Codex 配置（--no-codex）",
        }
    else:
        codex_result = apply_unregistration(codex_config, force)
        if codex_result.get("action") == "conflict":
            conflicts.append(str(codex_result.get("message", "Codex 注册未移除")))
        elif codex_result.get("action") == "removed":
            notes.append(f"已从 Codex 配置移除注册：{codex_config}")
        elif codex_result.get("action") == "absent":
            notes.append(str(codex_result.get("message", "Codex 配置中没有本工具注册")))

    if meta is not None:
        if program_conflict:
            warnings.append(
                f"安装目录保留（含被修改或受保护的文件及 {META_NAME}）：{install_dir}；"
                "处理冲突后可重试卸载，或加 --force（被修改文件会先备份）"
            )
        else:
            for dirpath, _dirnames, _filenames in os.walk(install_dir, topdown=False):
                if Path(dirpath) == install_dir:
                    continue
                with contextlib.suppress(OSError):
                    Path(dirpath).rmdir()
            meta_path = install_dir / META_NAME
            if meta_path.exists() and meta_path.is_file() and not meta_path.is_symlink():
                try:
                    meta_path.unlink()
                    removed_files.append(META_NAME)
                except OSError as exc:
                    conflicts.append(f"无法删除 {META_NAME}：{exc}")
            if install_dir.exists():
                try:
                    install_dir.rmdir()
                    notes.append(f"已删除程序目录：{install_dir}")
                except OSError:
                    warnings.append(f"安装目录保留（含未识别的文件）：{install_dir}")
            else:
                notes.append(f"已删除程序目录：{install_dir}")

    ok = not conflicts
    retained = {"data_dir": str(data_dir), "workspace_home": str(workspace_home)}
    result: dict[str, Any] = {
        "command": "uninstall",
        "ok": ok,
        "install_dir": str(install_dir),
        "removed_files": removed_files,
        "removed_wrapper": removed_wrapper,
        "codex": codex_result,
        "retained": retained,
        "backups": backups,
        "conflicts": conflicts,
        "warnings": warnings,
        "notes": notes,
    }
    lines = [("codebuddy-baton 卸载完成" if ok else "codebuddy-baton 卸载完成，但存在需要手动处理的冲突")]
    if removed_files:
        lines.append(f"  已移除程序文件 {len(removed_files)} 个（安装目录：{install_dir}）")
    if removed_wrapper:
        lines.append(f"  已移除启动器：{removed_wrapper}")
    if meta and isinstance(meta.get("version"), str):
        lines.append(f"  卸载版本：{meta['version']}")
    if codex_result.get("backup"):
        lines.append(f"  Codex 配置备份：{codex_result['backup']}")
    for b in backups:
        lines.append(f"  强制删除前备份：{b}")
    lines.append(f"  已保留数据目录（含工作区与备份）：{data_dir}")
    lines.append(f"  已保留 workspace home：{workspace_home}")
    lines.append("  提示：如需彻底删除数据，请在确认无重要工作区后手动删除上述数据目录。")
    for c in conflicts:
        lines.append(f"  [冲突] {c}")
    for w in warnings:
        lines.append(f"  [提示] {w}")
    for n in notes:
        lines.append(f"  [信息] {n}")
    return (0 if ok else 1), result, lines


def cmd_doctor(args: argparse.Namespace) -> tuple[int, dict[str, Any], list[str]]:
    result, _meta = collect_doctor(args, os.environ, cli_override=getattr(args, "cli", None))
    return (0 if result["ok"] else 1), result, _doctor_lines(result)


# ---------------------------------------------------------------------------
# Argument parsing / entry point
# ---------------------------------------------------------------------------


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--install-dir", metavar="PATH", help="安装目录（默认：macOS ~/.local/share/codebuddy-baton；Windows %%LOCALAPPDATA%%\\codebuddy-baton\\app）")
    parser.add_argument("--bin-dir", metavar="PATH", help="启动器 wrapper 目录（默认：macOS ~/.local/bin；Windows %%LOCALAPPDATA%%\\codebuddy-baton\\bin）")
    parser.add_argument("--data-dir", metavar="PATH", help="数据目录（默认：~/.codebuddy-baton；卸载保留）")
    parser.add_argument("--workspace-home", metavar="PATH", help="默认 workspace home（默认：<data-dir>/workspaces）")
    parser.add_argument("--codex-config", metavar="PATH", help="Codex config.toml（默认：$CODEX_HOME/config.toml 或 ~/.codex/config.toml）")
    parser.add_argument("--cli", metavar="PATH", help="独立 CodeBuddy Code CLI 的绝对路径（不自动使用 IDE 启动器）")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON 结果")


def _add_cli_consent(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--install-cli", dest="install_cli", action="store_true", default=None,
                       help=f"明确同意由安装器执行 npm install -g {CLI_NPM_PACKAGE}（仅当未检测到 CLI 时）")
    group.add_argument("--no-install-cli", dest="install_cli", action="store_false", help="不执行 npm 安装（不询问）")


def _add_codex_toggle(parser: argparse.ArgumentParser, help_on: str, help_off: str, default: bool | None) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--codex", dest="codex", action="store_true", default=default, help=help_on)
    group.add_argument("--no-codex", dest="codex", action="store_false", help=help_off)


def _add_history_toggle(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--history-dir",
        metavar="PATH",
        default=None,
        help="启用跨进程历史/账本并写入 CB_BATON_HISTORY_DIR（必须是工作区外的独立绝对目录；默认关闭）",
    )
    group.add_argument(
        "--no-history",
        dest="no_history",
        action="store_true",
        help="从 Codex 注册清除 CB_BATON_HISTORY_DIR（不删除已有历史/账本数据）",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install.py",
        description="codebuddy-baton 安装器：install / update / uninstall / doctor（仅支持 macOS、Windows，Python 3.11+）",
    )
    parser.add_argument("--version", action="version", version=f"codebuddy-baton installer {TARGET_VERSION}")
    sub = parser.add_subparsers(dest="command", metavar="{install,update,uninstall,doctor}")

    p_install = sub.add_parser("install", help="首次安装或幂等重装（从当前发布包/源码目录）", description="复制 cb_baton 与 bin 到用户目录、写入启动器并注册 Codex MCP。")
    _add_common(p_install)
    p_install.add_argument("--source", metavar="DIR", help="本地发布包/源码目录（默认：本安装器所在发布包的根目录）")
    p_install.add_argument("--model", metavar="MODEL", default=None, help=f"默认模型（默认：{DEFAULT_MODEL}，不写 CB_BATON_MODEL；选择非默认模型会写入 CB_BATON_MODEL 强制锁定）")
    p_install.add_argument("--approval", metavar="MODE", default=None, help=f"CB_BATON_APPROVAL（默认：{DEFAULT_APPROVAL}；可选 native/reject/hybrid）")
    p_install.add_argument("--approval-channel", metavar="CHANNEL", default=None, help="CB_BATON_APPROVAL_CHANNEL（默认：auto；可选 auto/client/silent）")
    p_install.add_argument("--preauth", metavar="MODE", default=None, help="CB_BATON_PREAUTH（默认：off；可选 off/project；project 仅显式 opt-in，仍需 hybrid 搭配 client 或 silent 才生效）")
    _add_history_toggle(p_install)
    _add_cli_consent(p_install)
    _add_codex_toggle(p_install, "注册 Codex MCP（install 默认）", "不修改 Codex 配置", None)
    p_install.add_argument("--force", action="store_true", help="明确覆盖非本安装器管理的同名 Codex server / 安装目录 / 启动器（会先备份）")

    p_update = sub.add_parser("update", help="从新下载的本地发布包更新已有安装", description="用新的本地发布包更新现有安装；不会联网下载，不改安装位置。")
    _add_common(p_update)
    p_update.add_argument("--source", metavar="DIR", help="新发布包目录（默认：本安装器所在发布包根目录；仅本地目录）")
    p_update.add_argument("--model", metavar="MODEL", default=None, help=f"覆盖默认模型（{DEFAULT_MODEL} 解除锁定；非默认值写入 CB_BATON_MODEL 强制锁定）")
    p_update.add_argument("--approval", metavar="MODE", default=None, help="覆盖 CB_BATON_APPROVAL（native/reject/hybrid；不传时保留已有审批模式，不降低保护）")
    p_update.add_argument("--approval-channel", metavar="CHANNEL", default=None, help="覆盖 CB_BATON_APPROVAL_CHANNEL（auto/client/silent；不传时保留已有渠道设置）")
    p_update.add_argument("--preauth", metavar="MODE", default=None, help="覆盖 CB_BATON_PREAUTH（off/project；不传时保留已有预授权配置，默认 off）")
    _add_history_toggle(p_update)
    p_update.add_argument("--allow-downgrade", action="store_true", help="允许安装比现有版本更旧的发布包")
    _add_cli_consent(p_update)
    _add_codex_toggle(p_update, "确保注册 Codex MCP", "跳过 Codex 配置修改", None)

    p_uninstall = sub.add_parser("uninstall", help="卸载程序并注销 Codex MCP，保留数据目录", description="移除本安装器管理的程序文件、启动器与 Codex 注册；保留数据目录与 workspace home。")
    _add_common(p_uninstall)
    _add_codex_toggle(p_uninstall, "移除 Codex MCP 注册（默认）", "不修改 Codex 配置", None)
    p_uninstall.add_argument("--force", action="store_true", help="强制删除被修改的受管文件/启动器/Codex 注册（先备份到数据目录）")

    p_doctor = sub.add_parser("doctor", help="只读自检（不登录、不联网）", description="检查平台、安装完整性、启动器、CLI、Codex 注册、workspace home；不读取凭据、不代登录。")
    _add_common(p_doctor)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if not python_supported():
        print(
            f"错误：codebuddy-baton 安装器需要 Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]}+，"
            f"当前为 {pyplatform.python_version()}。",
            file=sys.stderr,
        )
        return 2
    parser = build_parser()
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else (0 if code is None else 2)
    if not getattr(args, "command", None):
        parser.print_usage(sys.stderr)
        print("错误：需要子命令 install、update、uninstall 或 doctor。", file=sys.stderr)
        return 2
    handlers: dict[str, Callable[[argparse.Namespace], tuple[int, dict[str, Any], list[str]]]] = {
        "install": cmd_install,
        "update": cmd_update,
        "uninstall": cmd_uninstall,
        "doctor": cmd_doctor,
    }
    try:
        code, result, lines = handlers[args.command](args)
    except (InstallError, OSError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"command": args.command, "ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        else:
            print(f"错误：{exc}", file=sys.stderr)
        return 1
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for line in lines:
            print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
