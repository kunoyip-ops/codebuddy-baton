"""Human-approved, fixed-allowlist project acceptance checks.

This module has no MCP/UI coupling.  ``parse_checks`` validates the fixed
command allowlist, and ``run_checks`` is synchronous: before every individual
launch it calls the caller's ``authorize(command)`` callback and proceeds only
when the result is exactly the bool ``True``.  No shell is involved.

Python checks use the trusted interpreter running this application.  Other
tools are resolved only from fixed system/package-manager directories, never
the workspace or inherited PATH.  Unsupported platforms/tools fail closed.
Only a bounded, redacted summary is returned; raw output is never exposed.
"""

from __future__ import annotations

import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from .errors import BatonError
from .util import one_line

__all__ = [
    "SUPPORTED_CHECKS",
    "MAX_CHECKS",
    "CHECK_TIMEOUT_S",
    "MAX_SUMMARY_CHARS",
    "parse_checks",
    "run_checks",
]

MAX_CHECKS = 3
CHECK_TIMEOUT_S = 120.0
MAX_SUMMARY_CHARS = 500
MAX_CAPTURE_BYTES = 64 * 1024

_CAPTURE_HALF_BYTES = MAX_CAPTURE_BYTES // 2
_TRUNCATED_MARKER = b"\n...[truncated]...\n"
_POLL_INTERVAL_S = 0.03
_TERM_GRACE_S = 0.35
_KILL_WAIT_S = 0.75
_DRAIN_GRACE_S = 0.25

SUPPORTED_CHECKS: tuple[str, ...] = (
    "python3 -m unittest discover -s tests",
    "python -m unittest discover -s tests",
    "npm test",
    "cargo test",
    "go test ./...",
)
_ALLOWED_CHECK_SET = frozenset(SUPPORTED_CHECKS)

# Each allowed command is represented as an argv template; there is no shell
# string evaluation or concatenation anywhere in this module.
_CHECK_ARGS: dict[str, tuple[str, ...]] = {
    SUPPORTED_CHECKS[0]: ("python3", "-m", "unittest", "discover", "-s", "tests"),
    SUPPORTED_CHECKS[1]: ("python", "-m", "unittest", "discover", "-s", "tests"),
    SUPPORTED_CHECKS[2]: ("npm", "test"),
    SUPPORTED_CHECKS[3]: ("cargo", "test"),
    SUPPORTED_CHECKS[4]: ("go", "test", "./..."),
}

_SAFE_ENV_KEYS = (
    "HOME",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "TMPDIR",
    "TMP",
    "TEMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "SYSTEMROOT",
    "WINDIR",
    "PATHEXT",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
)

_ANSI_ESCAPE_RE = re.compile(
    r"(?:\x1b\][^\x07\x1b]*(?:\x07|\x1b\\))"
    r"|(?:\x1b\[[0-?]*[ -/]*[@-~])"
    r"|(?:\x1b[@-_])"
)
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)",
    re.DOTALL,
)
_BEARER_RE = re.compile(r"(?i)(\bBearer\s+)[A-Za-z0-9._~+/=-]+")
_URL_CREDENTIALS_RE = re.compile(
    r"(?i)(\b[a-z][a-z0-9+.-]*://[^/\s:@]+:)[^@\s/]+@"
)
_TOKEN_SHAPE_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})\b"
)
_SECRET_ASSIGN_RE = re.compile(
    r"""(?i)((?<![A-Z0-9_-])(?:[A-Z0-9_-]*?(?:TOKEN|SECRET|PASSWORD|PASSWD|API[_-]?KEY|ACCESS[_-]?KEY|PRIVATE[_-]?KEY|AUTHORIZATION|COOKIE))["']?\s*[=:]\s*["']?)[^\s,;}"']+"""
)


def parse_checks(value: object) -> list[str]:
    """Validate and copy a checks value strictly.

    ``None`` and ``[]`` mean no checks.  Otherwise the value must be an actual
    list containing at most three exact strings from ``SUPPORTED_CHECKS``.
    No trimming, normalization, shell parsing, or prefix matching is done.
    Every other value raises ``BatonError`` with code ``invalid_checks``.
    """
    if value is None:
        return []
    if type(value) is not list:
        raise BatonError(
            "invalid_checks",
            "checks 只接受 None 或受支持测试命令列表（最多 3 条）",
        )
    if len(value) > MAX_CHECKS:
        raise BatonError("invalid_checks", "checks 最多允许 3 条受支持测试命令")
    parsed: list[str] = []
    for item in value:
        if type(item) is not str or item not in _ALLOWED_CHECK_SET:
            raise BatonError(
                "invalid_checks",
                "checks 包含不受支持的测试命令；只允许固定枚举中的完整字符串",
            )
        parsed.append(item)
    return parsed


def _trusted_dirs() -> tuple[str, ...]:
    """Directories from which non-Python tools may be resolved.

    These are hard-coded platform locations rather than inherited PATH or
    workspace-relative paths.  Callers may legitimately not have their
    user-level toolchain installed here; that case is refused below.
    """
    if os.name == "posix":
        return (
            "/usr/local/bin",
            "/opt/homebrew/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
            "/usr/local/go/bin",
        )
    if os.name == "nt":
        dirs: list[str] = []
        system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or ""
        if os.path.isabs(system_root):
            dirs.append(os.path.join(system_root, "System32"))
        program_files = os.environ.get("ProgramFiles") or ""
        if os.path.isabs(program_files):
            dirs.append(os.path.join(program_files, "nodejs"))
            dirs.append(os.path.join(program_files, "Go", "bin"))
        return tuple(dict.fromkeys(dirs))
    return ()


def _checked_executable(path: str) -> str | None:
    if not isinstance(path, str) or not path or "\x00" in path:
        return None
    if not os.path.isabs(path):
        return None
    if os.name == "nt" and not path.lower().endswith(".exe"):
        return None
    try:
        resolved = os.path.realpath(path, strict=True)
        info = os.stat(resolved)
    except (OSError, ValueError):
        return None
    if not os.path.isabs(resolved) or not stat.S_ISREG(info.st_mode):
        return None
    if not os.access(resolved, os.X_OK):
        return None
    if os.name != "nt" and (info.st_mode & 0o002):
        return None
    return resolved


def _find_in_trusted_dirs(program: str, dirs: tuple[str, ...]) -> str | None:
    names = (
        (program + ".exe",)
        if os.name == "nt" and not program.lower().endswith(".exe")
        else (program,)
    )
    for directory in dirs:
        if (
            not isinstance(directory, str)
            or not directory
            or "\x00" in directory
            or not os.path.isabs(directory)
        ):
            continue
        for name in names:
            checked = _checked_executable(os.path.join(directory, name))
            if checked is not None:
                return checked
    return None


def _resolve_executable(program: str) -> str | None:
    """Resolve a fixed executable name without consulting PATH or cwd."""
    if program in ("python", "python3"):
        # Only the interpreter already trusted to run this application.  Do
        # not fall back to an unrelated system Python with a different version.
        return _checked_executable(sys.executable or "")
    return _find_in_trusted_dirs(program, _trusted_dirs())


def _windows_taskkill() -> str | None:
    if os.name != "nt":
        return None
    system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or ""
    if not os.path.isabs(system_root):
        return None
    return _checked_executable(os.path.join(system_root, "System32", "taskkill.exe"))


def _platform_execution_supported() -> bool:
    if os.name == "nt":
        return _windows_taskkill() is not None
    return os.name == "posix" and hasattr(os, "killpg")


def _build_argv(command: str) -> list[str] | None:
    template = _CHECK_ARGS.get(command)
    if template is None or not _platform_execution_supported():
        return None
    executable = _resolve_executable(template[0])
    if executable is None:
        return None
    return [executable, *template[1:]]


def _check_environment() -> dict[str, str]:
    """Build a minimal child environment without parent secrets or PATH."""
    env: dict[str, str] = {}
    for key in _SAFE_ENV_KEYS:
        value = os.environ.get(key)
        if value is not None and "\x00" not in value:
            env[key] = value
    path_entries = [
        entry
        for entry in _trusted_dirs()
        if isinstance(entry, str) and os.path.isabs(entry) and os.path.isdir(entry)
    ]
    env["PATH"] = os.pathsep.join(path_entries)
    env.update(
        {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
            "PYTHONUTF8": "1",
            "NO_COLOR": "1",
            "TERM": "dumb",
        }
    )
    return env


def _sanitize_output(text: str) -> str:
    """Remove terminal escapes and redact common credentials from captured text."""
    text = _ANSI_ESCAPE_RE.sub("", text)
    text = _PEM_PRIVATE_KEY_RE.sub("[redacted]", text)
    text = _BEARER_RE.sub(r"\1[redacted]", text)
    text = _URL_CREDENTIALS_RE.sub(r"\1[redacted]@", text)
    text = _TOKEN_SHAPE_RE.sub("[redacted]", text)
    text = _SECRET_ASSIGN_RE.sub(r"\1[redacted]", text)
    return text


def _format_summary(base: str, output: str) -> str:
    clean = _sanitize_output(output)
    lines = [line.strip() for line in clean.splitlines() if line.strip()]
    if lines:
        base = f"{base}：{lines[-1]}"
    return one_line(base, MAX_SUMMARY_CHARS)


class _BoundedOutput:
    """Keep only bounded head/tail bytes from a possibly huge output stream."""

    __slots__ = ("_lock", "_head", "_tail", "_total")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._head = bytearray()
        self._tail = bytearray()
        self._total = 0

    def add(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._lock:
            self._total += len(chunk)
            if len(self._head) < _CAPTURE_HALF_BYTES:
                room = _CAPTURE_HALF_BYTES - len(self._head)
                self._head.extend(chunk[:room])
            if len(chunk) >= _CAPTURE_HALF_BYTES:
                self._tail = bytearray(chunk[-_CAPTURE_HALF_BYTES:])
            else:
                self._tail.extend(chunk)
                overflow = len(self._tail) - _CAPTURE_HALF_BYTES
                if overflow > 0:
                    del self._tail[:overflow]

    def snapshot(self) -> bytes:
        with self._lock:
            total = self._total
            head = bytes(self._head)
            tail = bytes(self._tail)
        if total <= _CAPTURE_HALF_BYTES:
            return head[:total]
        if total <= MAX_CAPTURE_BYTES:
            # head holds the first half and tail the last half; append only the
            # non-overlapping suffix so short/medium outputs are lossless.
            return head + tail[MAX_CAPTURE_BYTES - total:]
        keep = MAX_CAPTURE_BYTES - len(_TRUNCATED_MARKER)
        head_bytes = keep // 2
        tail_bytes = keep - head_bytes
        return head[:head_bytes] + _TRUNCATED_MARKER + tail[-tail_bytes:]


def _drain_output(stream: object, capture: _BoundedOutput) -> None:
    try:
        while True:
            chunk = stream.read(4096)  # type: ignore[attr-defined]
            if not chunk:
                break
            capture.add(chunk)
    except (OSError, ValueError):
        return


def _cancel_requested(cancel_event: object) -> bool:
    try:
        return bool(cancel_event.is_set())  # type: ignore[attr-defined]
    except Exception:
        # An unreadable cancellation signal must fail closed.
        return True


def _process_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def _taskkill_windows_tree(pid: int) -> None:
    taskkill = _windows_taskkill()
    if taskkill is None:
        return
    try:
        subprocess.run(
            [taskkill, "/PID", str(pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            shell=False,
            check=False,
            timeout=2.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _terminate_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Best-effort graceful then forceful cleanup of the whole process tree."""
    if os.name == "nt":
        # CREATE_NEW_PROCESS_GROUP alone does not kill descendants; taskkill /T
        # walks the process tree without invoking a shell.
        if proc.poll() is None:
            _taskkill_windows_tree(proc.pid)
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=_KILL_WAIT_S)
        except (subprocess.TimeoutExpired, OSError):
            pass
        return

    if not hasattr(os, "killpg"):
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=_KILL_WAIT_S)
        except (subprocess.TimeoutExpired, OSError):
            pass
        return

    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    deadline = time.monotonic() + _TERM_GRACE_S
    while time.monotonic() < deadline:
        proc.poll()
        if not _process_group_exists(proc.pid):
            break
        time.sleep(0.02)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=_KILL_WAIT_S)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _result(
    command: str,
    ok: bool,
    exit_code: int | None,
    summary: str,
) -> dict[str, object]:
    return {
        "command": command,
        "ok": bool(ok),
        "exit_code": exit_code,
        "summary": one_line(summary, MAX_SUMMARY_CHARS),
    }


def _failure(command: str, summary: str) -> dict[str, object]:
    return _result(command, False, None, summary)


def _resolve_cwd(cwd: object) -> Path | None:
    try:
        raw = os.fspath(cwd)  # type: ignore[arg-type]
    except TypeError:
        return None
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        return None
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not resolved.is_dir():
        return None
    return resolved


def _run_one(
    argv: list[str],
    command: str,
    cwd: Path,
    cancel_event: object,
    timeout_s: float,
) -> dict[str, object]:
    if _cancel_requested(cancel_event):
        return _failure(command, "已取消，未运行")

    popen_kwargs: dict[str, object] = {
        "cwd": str(cwd),
        "env": _check_environment(),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "shell": False,
        "close_fds": True,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(argv, **popen_kwargs)
    except (OSError, ValueError) as exc:
        return _failure(command, f"无法启动验收命令（{type(exc).__name__}）")

    capture = _BoundedOutput()
    reader = threading.Thread(
        target=_drain_output,
        args=(proc.stdout, capture),
        name="cb-baton-check-output",
        daemon=True,
    )
    reader.start()
    stop_reason: str | None = None
    try:
        try:
            deadline = time.monotonic() + max(0.0, float(timeout_s))
        except (TypeError, ValueError):
            deadline = time.monotonic()
        while True:
            if proc.poll() is not None:
                break
            if _cancel_requested(cancel_event):
                stop_reason = "cancelled"
                break
            if time.monotonic() >= deadline:
                stop_reason = "timeout"
                break
            time.sleep(_POLL_INTERVAL_S)
        if stop_reason is None:
            reader.join(timeout=_DRAIN_GRACE_S)
            if reader.is_alive():
                # The leader exited, but a descendant may still hold the
                # output pipe/process group open.  Clean the remnants.
                _terminate_process_tree(proc)
                reader.join(timeout=_KILL_WAIT_S)
        else:
            _terminate_process_tree(proc)
            reader.join(timeout=_KILL_WAIT_S)
    except Exception:
        stop_reason = "error"
        _terminate_process_tree(proc)
    finally:
        if proc.poll() is None:
            if stop_reason is None:
                stop_reason = "error"
            _terminate_process_tree(proc)
        reader.join(timeout=_DRAIN_GRACE_S)
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass
        reader.join(timeout=0.05)
        try:
            proc.wait(timeout=0.05)
        except (subprocess.TimeoutExpired, OSError):
            pass

    output = capture.snapshot().decode("utf-8", errors="replace")
    if stop_reason == "timeout":
        base = "超时，已终止进程树"
    elif stop_reason == "cancelled":
        base = "已取消，已终止进程树"
    elif stop_reason == "error":
        base = "验收命令执行异常，已终止进程树"
    elif proc.returncode == 0:
        base = "通过（退出码 0）"
    elif proc.returncode is None:
        base = "验收命令未正常结束"
    else:
        base = f"失败（退出码 {proc.returncode}）"
    exit_code = None if stop_reason is not None else proc.returncode
    ok = stop_reason is None and proc.returncode == 0
    return _result(command, ok, exit_code, _format_summary(base, output))


def run_checks(
    checks: object,
    cwd: str | os.PathLike[str],
    cancel_event: threading.Event,
    authorize: Callable[[str], object],
) -> list[dict[str, object]]:
    """Synchronously run allowlisted checks with per-command human approval.

    ``authorize(command)`` is called from the calling thread for every item,
    including repeated commands, and only an actual bool ``True`` permits the
    launch.  Denial, callback errors, cancellation, timeout, unavailable
    tooling, or any non-zero exit appends one failed result and stops the
    sequence.  Each result has exactly ``command``, ``ok``, ``exit_code`` and
    bounded/redacted ``summary`` keys.  ``exit_code`` is ``None`` when the
    command was not run, timed out, or was cancelled.  Invalid ``checks``
    raises ``BatonError``; other unsafe/unusable conditions fail closed as a
    failed result without spawning anything.
    """
    commands = parse_checks(checks)
    if not commands:
        return []
    first = commands[0]
    if not callable(getattr(cancel_event, "is_set", None)):
        return [_failure(first, "取消信号无效，拒绝运行")]
    if _cancel_requested(cancel_event):
        return [_failure(first, "已取消，未运行")]
    if not callable(authorize):
        return [_failure(first, "授权回调无效，拒绝运行")]
    resolved_cwd = _resolve_cwd(cwd)
    if resolved_cwd is None:
        return [_failure(first, "工作目录无效，拒绝运行")]

    results: list[dict[str, object]] = []
    for command in commands:
        if _cancel_requested(cancel_event):
            results.append(_failure(command, "已取消，未运行"))
            break
        argv = _build_argv(command)
        if argv is None:
            results.append(
                _failure(command, "拒绝运行：平台不受支持，或未找到受信任的可执行文件")
            )
            break
        if _cancel_requested(cancel_event):
            results.append(_failure(command, "已取消，未运行"))
            break
        try:
            allowed = authorize(command)
        except Exception:
            allowed = False
        if allowed is not True:
            results.append(
                _failure(
                    command,
                    "未获本人逐条授权（authorize 必须严格返回 True），已停止",
                )
            )
            break
        if _cancel_requested(cancel_event):
            results.append(_failure(command, "已取消，未运行"))
            break
        result = _run_one(
            argv,
            command,
            resolved_cwd,
            cancel_event,
            CHECK_TIMEOUT_S,
        )
        results.append(result)
        if result["ok"] is not True:
            break
    return results
