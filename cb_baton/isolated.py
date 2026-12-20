"""One-shot Docker isolation for ``isolated:python-unittest`` acceptance.

The host only reads a bounded snapshot of ordinary, non-sensitive ``.py``
files through descriptor-relative, no-follow traversal.  It never imports or
executes the selected project's code.  The snapshot is sent in memory over
stdin to a one-shot, non-root, read-only, networkless container created from
an already-present immutable ``sha256:`` image ID.  No host directory is
mounted and no host environment or credential is forwarded.

The returned mapping has the same shape as ``unattended.run_static``:
``command``, ``ok``, ``executed``, ``reason`` and ``files_checked``.
``executed`` means the container-start stage was reached; tests cannot pass
without a valid structured report showing at least one fully passing test.
Only fixed, safe summary text is returned.  Container stdout, stderr, source
text, test names and exception messages are never returned.

The implementation fails closed when the platform, a fixed trusted Docker
CLI path, a local Unix socket, or the immutable local image is unavailable.
There is no tag fallback, no pull, no host execution fallback and no Windows
path.
"""

from __future__ import annotations

import base64
import errno
import json
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

try:
    import pwd
except ImportError:  # pragma: no cover - POSIX is required at runtime
    pwd = None  # type: ignore[assignment]

from .unattended import (
    _DEPENDENCY_DIRS,
    _DEPENDENCY_SUFFIXES,
    _cancel_requested,
    _display_rel,
    _echo_command,
    _file_flags,
    _fingerprint,
    _is_link_or_reparse,
    _is_sensitive_name,
    _platform_safety_problem,
    _resolve_cwd,
    _result,
    _valid_entry_name,
)

__all__ = [
    "SUPPORTED_CHECKS",
    "MAX_FILES",
    "MAX_FILE_BYTES",
    "MAX_TOTAL_BYTES",
    "MAX_DEPTH",
    "MAX_ENTRIES",
    "SNAPSHOT_TIME_LIMIT_S",
    "IMAGE_INSPECT_TIMEOUT_S",
    "CREATE_TIMEOUT_S",
    "RUN_TIMEOUT_S",
    "CLEANUP_TIMEOUT_S",
    "MAX_REASON_CHARS",
    "run_isolated",
]

SUPPORTED_CHECKS: tuple[str, ...] = ("isolated:python-unittest",)
_SUPPORTED_SET = frozenset(SUPPORTED_CHECKS)
_COMMAND = "isolated:python-unittest"

MAX_FILES = 2000
MAX_FILE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_DEPTH = 16
MAX_ENTRIES = 20000
SNAPSHOT_TIME_LIMIT_S = 5.0
IMAGE_INSPECT_TIMEOUT_S = 10.0
CREATE_TIMEOUT_S = 15.0
RUN_TIMEOUT_S = 60.0
CLEANUP_TIMEOUT_S = 15.0
MAX_REASON_CHARS = 500

_MAX_ECHO_CHARS = 200
_SNAPSHOT_READ_CHUNK = 64 * 1024
_MAX_SNAPSHOT_PATH_CHARS = 1024
_MAX_SNAPSHOT_BYTES = 24 * 1024 * 1024
_MAX_CONTAINER_STDOUT_BYTES = 8192
_MAX_CONTAINER_STDERR_BYTES = 16384
_MAX_RUNNER_RESULT_BYTES = 4096
_MAX_DOCKER_PROBE_STDOUT_BYTES = 4096
_MAX_DOCKER_PROBE_STDERR_BYTES = 4096
_MAX_CLEANUP_STDOUT_BYTES = 2048
_MAX_CLEANUP_STDERR_BYTES = 4096
_MAX_CIDFILE_BYTES = 129
_PROCESS_POLL_S = 0.05

_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_CONTAINER_ID_RE = re.compile(r"[0-9a-f]{64}\Z")

# Fixed, non-PATH candidates.  A symlink or a writable/replaced entry is
# rejected instead of being silently skipped or resolved.
_DOCKER_BINARY_CANDIDATES = (
    "/usr/bin/docker",
    "/Applications/Docker.app/Contents/Resources/bin/docker",
    "/opt/homebrew/bin/docker",
    "/usr/local/bin/docker",
)
_DOCKER_SOCKET_CANDIDATES = (
    "/run/docker.sock",
    "/var/run/docker.sock",
    "~/.docker/run/docker.sock",
)

_CONTAINER_BASE_ARGS = (
    "--pull=never",
    "--network",
    "none",
    "--read-only",
    "--user",
    "65534:65534",
    "--cap-drop",
    "ALL",
    "--security-opt",
    "no-new-privileges=true",
    "--pids-limit",
    "128",
    "--memory",
    "256m",
    "--memory-swap",
    "256m",
    "--cpus",
    "1",
    "--ulimit",
    "nofile=256:256",
    "--tmpfs",
    "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777",
    "--workdir",
    "/tmp",
    "--entrypoint",
    "python3",
)

_RUNNER_RESULT_KEYS = frozenset(
    {
        "version",
        "tests_run",
        "failures",
        "errors",
        "skipped",
        "expected_failures",
        "unexpected_successes",
        "ok",
    }
)
_COUNT_KEYS = (
    "tests_run",
    "failures",
    "errors",
    "skipped",
    "expected_failures",
    "unexpected_successes",
)


class _Stop(Exception):
    """Internal fail-closed stop with fixed, safe text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _RunResult(NamedTuple):
    returncode: int | None
    stdout: bytes
    stderr: bytes
    error: str | None


class _NoCancel:
    def is_set(self) -> bool:
        return False


_NEVER_CANCELLED = _NoCancel()


@dataclass(frozen=True)
class _DockerContext:
    binary: str
    socket_path: str


class _ProcessWatchdog:
    """Close process descriptors and keep a child from outliving a deadline."""

    @staticmethod
    def close_quietly(stream: object | None) -> None:
        if stream is None:
            return
        try:
            stream.close()  # type: ignore[attr-defined]
        except Exception:
            pass

    @staticmethod
    def kill(proc: object) -> None:
        pid = getattr(proc, "pid", None)
        if isinstance(pid, int) and pid > 1:
            try:
                os.killpg(pid, signal.SIGKILL)
            except Exception:
                pass
        try:
            proc.kill()  # type: ignore[attr-defined]
        except Exception:
            pass


def _close_quietly(stream: object | None) -> None:
    _ProcessWatchdog.close_quietly(stream)


def _kill_process_group(proc: object) -> None:
    _ProcessWatchdog.kill(proc)


def _run_bounded(
    argv: list[str],
    env: dict[str, str],
    stdin_data: bytes,
    cancel_event: object,
    deadline: float,
    stdout_limit: int,
    stderr_limit: int,
) -> _RunResult:
    """Run one fixed argv without a shell, bounded output, time and cancel."""
    if not isinstance(stdin_data, (bytes, bytearray)):
        return _RunResult(None, b"", b"", "io")
    data = bytes(stdin_data)
    try:
        if _cancel_requested(cancel_event):
            return _RunResult(None, b"", b"", "cancelled")
    except Exception:
        return _RunResult(None, b"", b"", "cancelled")

    try:
        proc = subprocess.Popen(
            list(argv),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(env),
            shell=False,
            close_fds=True,
            start_new_session=True,
            bufsize=0,
        )
    except Exception:
        return _RunResult(None, b"", b"", "spawn")

    selector = None
    stdin_stream = getattr(proc, "stdin", None)
    stdout_stream = getattr(proc, "stdout", None)
    stderr_stream = getattr(proc, "stderr", None)
    try:
        selector = selectors.DefaultSelector()
        streams: dict[int, tuple[object, str]] = {}

        def drop(fd: int) -> None:
            entry = streams.pop(fd, None)
            if entry is None:
                return
            try:
                selector.unregister(fd)
            except Exception:
                pass
            _close_quietly(entry[0])

        def register(stream: object | None, kind: str) -> int | None:
            if stream is None:
                return None
            fd = stream.fileno()  # type: ignore[attr-defined]
            os.set_blocking(fd, False)
            mask = selectors.EVENT_WRITE if kind == "in" else selectors.EVENT_READ
            selector.register(fd, mask, kind)
            streams[fd] = (stream, kind)
            return fd

        stdin_fd = None
        if stdin_stream is not None and len(data) > 0:
            stdin_fd = register(stdin_stream, "in")
        else:
            _close_quietly(stdin_stream)
        stdout_fd = register(stdout_stream, "out")
        stderr_fd = register(stderr_stream, "err")
        del stdin_fd, stdout_fd, stderr_fd

        out_buf = bytearray()
        err_buf = bytearray()
        offset = 0
        error: str | None = None

        while True:
            try:
                if _cancel_requested(cancel_event):
                    error = "cancelled"
                    break
            except Exception:
                error = "cancelled"
                break
            try:
                remaining = deadline - time.monotonic()
            except Exception:
                error = "clock"
                break
            if remaining <= 0:
                error = "timeout"
                break
            if proc.poll() is not None and not selector.get_map():
                break
            try:
                ready = selector.select(min(remaining, _PROCESS_POLL_S))
            except Exception:
                error = "io"
                break
            for key, _mask in ready:
                kind = key.data
                fd = key.fd
                if kind == "in":
                    try:
                        written = os.write(fd, data[offset : offset + 65536])
                    except BlockingIOError:
                        continue
                    except OSError:
                        drop(fd)
                        continue
                    if written <= 0:
                        drop(fd)
                        continue
                    offset += written
                    if offset >= len(data):
                        drop(fd)
                    continue
                if kind in ("out", "err"):
                    try:
                        chunk = os.read(fd, 4096)
                    except BlockingIOError:
                        continue
                    except OSError:
                        chunk = b""
                    if not chunk:
                        drop(fd)
                        continue
                    target = out_buf if kind == "out" else err_buf
                    limit = stdout_limit if kind == "out" else stderr_limit
                    target.extend(chunk)
                    if len(target) > max(0, int(limit)):
                        error = "output_limit"
                        break
            if error is not None:
                break

        if error is not None:
            _kill_process_group(proc)
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass
            return _RunResult(None, b"", b"", error)

        try:
            returncode = proc.wait(timeout=1.0)
        except Exception:
            _kill_process_group(proc)
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
            return _RunResult(None, b"", b"", "io")
        return _RunResult(returncode, bytes(out_buf), bytes(err_buf), None)
    except Exception:
        _kill_process_group(proc)
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass
        return _RunResult(None, b"", b"", "io")
    finally:
        if selector is not None:
            try:
                selector.close()
            except Exception:
                pass
        for stream in (stdin_stream, stdout_stream, stderr_stream):
            _close_quietly(stream)


def _current_euid() -> int | None:
    getter = getattr(os, "geteuid", None)
    if not callable(getter):
        return None
    try:
        euid = getter()
    except Exception:
        return None
    if type(euid) is not int or euid < 0:
        return None
    return euid


def _safe_dir_flags() -> int:
    """Directory flags without O_NOFOLLOW (macOS rejects that combination).

    Symlink safety comes from comparing the opened directory's fingerprint
    with a prior lstat of the same anchored entry.  A swap to a symlink or a
    different directory is therefore detected before it can be traversed.
    """
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    flags |= getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    return flags


def _open_directory_at(
    parent_fd: int,
    name: str,
    before: os.stat_result | None = None,
) -> int:
    """Open one anchored directory, verifying it is the same non-link dir."""
    if before is None:
        before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if _is_link_or_reparse(before) or not stat.S_ISDIR(before.st_mode):
        raise OSError(errno.ELOOP, "not a plain directory")
    child_fd = os.open(name, _safe_dir_flags(), dir_fd=parent_fd)
    try:
        opened = os.fstat(child_fd)
        if (
            not stat.S_ISDIR(opened.st_mode)
            or _fingerprint(before) != _fingerprint(opened)
        ):
            raise OSError(errno.ESTALE, "directory changed")
        return child_fd
    except Exception:
        try:
            os.close(child_fd)
        except OSError:
            pass
        raise


def _open_root_anchored(
    resolved: Path,
) -> tuple[int | None, str | None]:
    """Open a validated root by walking anchored directory descriptors."""
    try:
        before = os.lstat(resolved)
    except OSError:
        return None, "工作目录在检查前不可用"
    if _is_link_or_reparse(before) or not stat.S_ISDIR(before.st_mode):
        return None, "工作目录不是安全的普通目录"
    try:
        fd = os.open("/", _safe_dir_flags())
    except OSError:
        return None, "无法打开文件系统根目录"
    try:
        parts = resolved.parts
        if parts and parts[0] == os.sep:
            parts = parts[1:]
        for part in parts:
            if not part or part in (".", "..") or "/" in part or "\x00" in part:
                raise OSError(errno.EINVAL, "unsafe component")
            next_fd = _open_directory_at(fd, part)
            try:
                os.close(fd)
            except OSError:
                pass
            fd = next_fd
        after = os.fstat(fd)
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None, "工作目录路径包含链接、已变化或无法安全打开"
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        return None, "工作目录路径无法安全打开"
    if not stat.S_ISDIR(after.st_mode) or (
        (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
    ):
        try:
            os.close(fd)
        except OSError:
            pass
        return None, "工作目录在检查前发生变化"
    return fd, None


def _expand_fixed_path(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return None
    if raw == "~" or raw.startswith("~/"):
        if pwd is None:
            return None
        try:
            home = pwd.getpwuid(os.geteuid()).pw_dir
        except Exception:
            return None
        if not isinstance(home, str) or not home.startswith("/") or "\x00" in home:
            return None
        raw = home.rstrip("/") + raw[1:]
    if not raw.startswith("/") or os.path.normpath(raw) != raw:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None
    if any(part in (".", "..") for part in raw.split("/")):
        return None
    return raw


def _trusted_binary(path: str, euid: int) -> bool:
    """Open a fixed absolute binary path component by component, no symlinks."""
    if not path.startswith("/") or "\x00" in path:
        return False
    parts = [part for part in path.split("/") if part]
    if not parts:
        return False
    fd = -1
    next_fd = -1
    try:
        fd = os.open("/", _safe_dir_flags())
        for part in parts[:-1]:
            next_fd = _open_directory_at(fd, part)
            try:
                info = os.fstat(next_fd)
                if not stat.S_ISDIR(info.st_mode):
                    return False
                if info.st_uid not in (0, euid):
                    return False
                if (info.st_mode & 0o022) != 0:
                    return False
            except Exception:
                return False
            try:
                os.close(fd)
            except OSError:
                pass
            fd = next_fd
            next_fd = -1
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        file_fd = os.open(parts[-1], flags, dir_fd=fd)
        try:
            info = os.fstat(file_fd)
            if not stat.S_ISREG(info.st_mode):
                return False
            if info.st_uid not in (0, euid):
                return False
            if (info.st_mode & 0o022) != 0:
                return False
            if euid == 0:
                executable = bool(info.st_mode & 0o111)
            elif info.st_uid == euid:
                executable = bool(info.st_mode & stat.S_IXUSR)
            else:
                executable = bool(info.st_mode & stat.S_IXOTH)
            return executable
        finally:
            try:
                os.close(file_fd)
            except OSError:
                pass
    except Exception:
        return False
    finally:
        if next_fd >= 0:
            try:
                os.close(next_fd)
            except OSError:
                pass
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _trusted_socket(path: str, euid: int) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISSOCK(info.st_mode):
        return False
    if info.st_uid not in (0, euid):
        return False
    if (info.st_mode & stat.S_IWOTH) != 0:
        return False
    if info.st_uid == euid and (info.st_mode & stat.S_IWGRP) != 0:
        return False
    parent = os.path.dirname(path)
    try:
        parent_info = os.stat(parent)
    except OSError:
        return False
    if not stat.S_ISDIR(parent_info.st_mode):
        return False
    if parent_info.st_uid not in (0, euid):
        return False
    if (parent_info.st_mode & 0o022) != 0:
        return False
    return True


def _preflight_docker() -> tuple[_DockerContext | None, str | None]:
    problem = _platform_safety_problem()
    if problem is not None:
        return None, f"拒绝执行：平台安全能力不足（{problem}）"
    euid = _current_euid()
    if euid is None:
        return None, "拒绝执行：平台缺少 POSIX 用户标识能力"
    if pwd is None:
        return None, "拒绝执行：平台缺少固定用户目录查询能力"

    binary: str | None = None
    for raw in _DOCKER_BINARY_CANDIDATES:
        candidate = _expand_fixed_path(raw)
        if candidate is None:
            continue
        try:
            os.lstat(candidate)
        except FileNotFoundError:
            continue
        except OSError:
            return None, "拒绝执行：Docker CLI 路径状态不可读"
        if not _trusted_binary(candidate, euid):
            return None, "拒绝执行：固定路径上的 Docker CLI 不可信或缺少执行权限"
        binary = candidate
        break
    if binary is None:
        return None, "拒绝执行：未找到可信固定路径的本地 Docker CLI"

    socket_path: str | None = None
    for raw in _DOCKER_SOCKET_CANDIDATES:
        candidate = _expand_fixed_path(raw)
        if candidate is None:
            continue
        try:
            os.lstat(candidate)
        except FileNotFoundError:
            continue
        except OSError:
            return None, "拒绝执行：本地 Docker Unix socket 状态不可读"
        if not _trusted_socket(candidate, euid):
            return None, "拒绝执行：固定路径上的本地 Docker Unix socket 不可信"
        socket_path = candidate
        break
    if socket_path is None:
        return None, "拒绝执行：未找到可信的本地 Docker Unix socket"
    return _DockerContext(binary=binary, socket_path=socket_path), None


def _docker_env(config_dir: str) -> dict[str, str]:
    """A fixed environment with no host variables or credentials."""
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": config_dir,
        "DOCKER_CONFIG": config_dir,
        "TMPDIR": "/tmp",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "DOCKER_CLI_HINTS": "false",
    }


def _docker_argv(
    ctx: _DockerContext,
    config_dir: str,
    args: list[str] | tuple[str, ...],
) -> list[str]:
    return [
        ctx.binary,
        "--host",
        "unix://" + ctx.socket_path,
        "--config",
        config_dir,
        *args,
    ]


def _deadline_after(seconds: float) -> float:
    now = time.monotonic()
    value = float(seconds)
    if value < 0:
        value = 0.0
    return now + value


def _valid_snapshot_name(name: object) -> bool:
    if not _valid_entry_name(name):
        return False
    if not isinstance(name, str):
        return False
    try:
        name.encode("utf-8")
    except UnicodeError:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return False
    return True


class _Snapshotter:
    def __init__(self, cancel_event: object, deadline: float) -> None:
        self.cancel_event = cancel_event
        self.deadline = deadline
        self.files: list[tuple[str, bytes]] = []
        self.files_checked = 0
        self.entries_seen = 0
        self.bytes_read = 0

    def tick(self) -> None:
        if _cancel_requested(self.cancel_event):
            raise _Stop("已取消，未执行隔离测试（不通过）")
        try:
            now = time.monotonic()
        except Exception:
            raise _Stop("时间源不可用，已中止（不通过）")
        if now >= self.deadline:
            raise _Stop("超过隔离快照收集时间上限，未完成（不通过）")

    def scan(self, root_fd: int) -> None:
        self._walk(root_fd, (), 0)

    def _walk(
        self,
        dir_fd: int,
        parts: tuple[str, ...],
        depth: int,
    ) -> None:
        self.tick()
        try:
            dir_before = os.fstat(dir_fd)
        except OSError:
            raise _Stop("无法验证目录状态，已中止（不通过）")
        if not stat.S_ISDIR(dir_before.st_mode):
            raise _Stop("目录类型异常，已中止（不通过）")

        names: list[str] = []
        try:
            with os.scandir(dir_fd) as iterator:
                for entry in iterator:
                    self.tick()
                    self.entries_seen += 1
                    if self.entries_seen > max(0, int(MAX_ENTRIES)):
                        raise _Stop("目录项数量超过上限，未完成（不通过）")
                    name = entry.name
                    if not _valid_snapshot_name(name):
                        raise _Stop("目录项名称不安全，已中止（不通过）")
                    names.append(name)
        except _Stop:
            raise
        except OSError:
            raise _Stop(f"无法读取目录，已中止（{_display_rel(parts)}）")

        names.sort()
        for name in names:
            self.tick()
            if name.startswith("."):
                continue
            if _is_sensitive_name(name):
                continue
            rel_parts = parts + (name,)
            rel_display = _display_rel(rel_parts)
            try:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                raise _Stop(f"文件在检查期间消失，已中止（{rel_display}）")
            except OSError:
                raise _Stop(f"无法安全检查文件状态，已中止（{rel_display}）")
            if _is_link_or_reparse(info):
                continue
            if stat.S_ISDIR(info.st_mode):
                low = name.casefold()
                if low in _DEPENDENCY_DIRS or low.endswith(_DEPENDENCY_SUFFIXES):
                    continue
                if depth + 1 > max(0, int(MAX_DEPTH)):
                    raise _Stop(f"目录深度超过上限，未完成（{rel_display}）")
                self._walk_subdir(dir_fd, name, info, rel_parts, rel_display, depth)
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            if info.st_nlink > 1:
                continue
            if not name.casefold().endswith(".py"):
                continue
            rel = "/".join(rel_parts)
            if len(rel) > _MAX_SNAPSHOT_PATH_CHARS:
                raise _Stop("文件相对路径超过上限，已中止（不通过）")
            self._add_file(dir_fd, name, info, rel, rel_display)

        self.tick()
        try:
            dir_after = os.fstat(dir_fd)
        except OSError:
            raise _Stop(f"无法确认目录状态，已中止（{_display_rel(parts)}）")
        if _fingerprint(dir_before) != _fingerprint(dir_after):
            raise _Stop(f"目录在检查期间发生变化，已中止（{_display_rel(parts)}）")

    def _walk_subdir(
        self,
        dir_fd: int,
        name: str,
        before: os.stat_result,
        rel_parts: tuple[str, ...],
        rel: str,
        depth: int,
    ) -> None:
        try:
            child_fd = _open_directory_at(dir_fd, name, before)
        except OSError:
            raise _Stop(f"目录在检查期间变化或无法安全打开，已中止（{rel}）")
        try:
            try:
                opened = os.fstat(child_fd)
            except OSError:
                raise _Stop(f"无法验证目录状态，已中止（{rel}）")
            if (
                not stat.S_ISDIR(opened.st_mode)
                or _fingerprint(before) != _fingerprint(opened)
            ):
                raise _Stop(f"目录在检查期间发生变化，已中止（{rel}）")
            self._walk(child_fd, rel_parts, depth + 1)
        finally:
            try:
                os.close(child_fd)
            except OSError:
                pass

        try:
            after = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            raise _Stop(f"目录在检查期间发生变化，已中止（{rel}）")
        if not stat.S_ISDIR(after.st_mode) or (
            (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
        ):
            raise _Stop(f"目录在检查期间发生变化，已中止（{rel}）")

    def _read_regular_file(
        self,
        dir_fd: int,
        name: str,
        before: os.stat_result,
        rel_display: str,
    ) -> bytes:
        max_bytes = max(0, int(MAX_FILE_BYTES))
        try:
            fd = os.open(name, _file_flags(), dir_fd=dir_fd)
        except OSError:
            raise _Stop(f"文件在检查期间变化或无法安全打开，已中止（{rel_display}）")
        try:
            try:
                opened = os.fstat(fd)
            except OSError:
                raise _Stop(f"无法验证文件状态，已中止（{rel_display}）")
            if not stat.S_ISREG(opened.st_mode) or opened.st_nlink > 1:
                raise _Stop(f"文件在检查期间发生变化，已中止（{rel_display}）")
            if _fingerprint(before) != _fingerprint(opened):
                raise _Stop(f"文件在检查期间发生变化，已中止（{rel_display}）")
            if opened.st_size > max_bytes:
                raise _Stop(f"文件超过大小上限，已中止（{rel_display}）")

            chunks: list[bytes] = []
            total = 0
            while True:
                self.tick()
                try:
                    amount = min(
                        _SNAPSHOT_READ_CHUNK,
                        max(1, max_bytes + 1 - total),
                    )
                    chunk = os.read(fd, amount)
                except OSError:
                    raise _Stop(f"读取文件失败，已中止（{rel_display}）")
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise _Stop(f"文件超过大小上限，已中止（{rel_display}）")
                chunks.append(chunk)

            try:
                ended = os.fstat(fd)
            except OSError:
                raise _Stop(f"无法确认文件状态，已中止（{rel_display}）")
            if _fingerprint(before) != _fingerprint(ended) or (
                total != before.st_size
            ):
                raise _Stop(f"文件在检查期间发生变化，已中止（{rel_display}）")
            return b"".join(chunks)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def _add_file(
        self,
        dir_fd: int,
        name: str,
        before: os.stat_result,
        rel: str,
        rel_display: str,
    ) -> None:
        max_files = max(0, int(MAX_FILES))
        if len(self.files) >= max_files:
            raise _Stop("文件数量超过上限，未完成（不通过）")
        max_file_bytes = max(0, int(MAX_FILE_BYTES))
        if before.st_size > max_file_bytes:
            raise _Stop(f"文件超过大小上限，已中止（{rel_display}）")
        max_total_bytes = max(0, int(MAX_TOTAL_BYTES))
        if self.bytes_read + before.st_size > max_total_bytes:
            raise _Stop("读取总量超过上限，未完成（不通过）")

        data = self._read_regular_file(dir_fd, name, before, rel_display)
        self.bytes_read += len(data)
        try:
            after = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            raise _Stop(f"文件在检查期间发生变化，已中止（{rel_display}）")
        if not stat.S_ISREG(after.st_mode) or (
            _fingerprint(before) != _fingerprint(after)
        ):
            raise _Stop(f"文件在检查期间发生变化，已中止（{rel_display}）")

        self.files_checked += 1
        self.files.append((rel, data))


def _encode_snapshot(files: list[tuple[str, bytes]]) -> bytes | None:
    try:
        payload = {
            "version": 1,
            "files": [
                {
                    "path": rel,
                    "data": base64.b64encode(data).decode("ascii"),
                }
                for rel, data in files
            ],
        }
        raw = json.dumps(
            payload,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("ascii")
    except Exception:
        return None
    if not raw or len(raw) > _MAX_SNAPSHOT_BYTES:
        return None
    return raw


def _container_create_args(image: str, cidfile: str) -> list[str]:
    return [
        "create", "--interactive", "--log-driver=none",
        *_CONTAINER_BASE_ARGS,
        "--cidfile",
        cidfile,
        image,
        "-I",
        "-B",
        "-S",
        "-c",
        _RUNNER,
    ]


def _read_own_cidfile(path: str) -> str | None:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink > 1:
                return None
            if before.st_size > _MAX_CIDFILE_BYTES:
                return None
            data = os.read(fd, _MAX_CIDFILE_BYTES + 1)
            after = os.fstat(fd)
        except OSError:
            return None
        if _fingerprint(before) != _fingerprint(after):
            return None
        if len(data) != before.st_size:
            return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        text = data.decode("ascii").strip()
    except UnicodeError:
        return None
    if not _CONTAINER_ID_RE.fullmatch(text):
        return None
    return text


def _collect_created_id(cidfile: str, stdout: bytes) -> str | None:
    from_file = _read_own_cidfile(cidfile)
    try:
        text = stdout.decode("ascii").strip()
    except UnicodeError:
        text = ""
    from_stdout = text if _CONTAINER_ID_RE.fullmatch(text) else None
    if from_file is not None and from_stdout is not None and from_file != from_stdout:
        return None
    return from_file if from_file is not None else from_stdout


def _cleanup_owned_container(
    ctx: _DockerContext,
    config_dir: str,
    container_id: str,
) -> bool:
    """Remove only the exact container ID returned by this invocation."""
    if not isinstance(container_id, str) or not _CONTAINER_ID_RE.fullmatch(container_id):
        return False
    env = _docker_env(config_dir)

    def attempt(args: list[str]) -> bool:
        try:
            deadline = _deadline_after(CLEANUP_TIMEOUT_S)
            outcome = _run_bounded(
                _docker_argv(ctx, config_dir, args),
                env,
                b"",
                _NEVER_CANCELLED,
                deadline,
                _MAX_CLEANUP_STDOUT_BYTES,
                _MAX_CLEANUP_STDERR_BYTES,
            )
        except Exception:
            return False
        return outcome.error is None and outcome.returncode == 0

    if attempt(["rm", "--force", container_id]):
        return True
    # A failed force-remove is retried by explicitly killing the same ID and
    # removing it once more.  Never use names, labels, wildcard or prune.
    attempt(["kill", container_id])
    return attempt(["rm", "--force", container_id])


def _parse_runner_result(raw: bytes) -> dict[str, object] | None:
    if not isinstance(raw, (bytes, bytearray)):
        return None
    if len(raw) > _MAX_RUNNER_RESULT_BYTES:
        return None
    try:
        text = bytes(raw).decode("ascii")
    except UnicodeError:
        return None
    stripped = text.strip()
    if not stripped or "\n" in stripped or "\r" in stripped:
        return None
    try:
        payload = json.loads(stripped)
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict) or set(payload) != _RUNNER_RESULT_KEYS:
        return None
    if type(payload.get("version")) is not int or payload["version"] != 1:
        return None
    if type(payload.get("ok")) is not bool:
        return None
    for key in _COUNT_KEYS:
        value = payload.get(key)
        if type(value) is not int or value < 0:
            return None
    return payload


def _outcome_from_runner(
    raw_stdout: bytes,
    returncode: int,
    files_checked: int,
) -> tuple[bool, str]:
    payload = _parse_runner_result(raw_stdout)
    if payload is None:
        return False, "隔离测试未产生有效结果（不通过）"
    tests_run = payload["tests_run"]
    failures = payload["failures"]
    errors = payload["errors"]
    skipped = payload["skipped"]
    expected_failures = payload["expected_failures"]
    unexpected_successes = payload["unexpected_successes"]
    claimed_ok = payload["ok"] is True
    counts_clean = (
        failures == 0
        and errors == 0
        and skipped == 0
        and expected_failures == 0
        and unexpected_successes == 0
    )
    if returncode == 0 and claimed_ok and tests_run > 0 and counts_clean:
        return (
            True,
            f"通过：隔离运行 {tests_run} 个测试全部通过"
            f"（{files_checked} 个 .py 文件快照）",
        )
    if tests_run == 0:
        return False, "隔离测试未发现测试（tests_run=0，不通过）"
    if returncode != 0 and claimed_ok and counts_clean:
        return False, "隔离测试退出状态异常（不通过）"
    if not claimed_ok and counts_clean:
        return False, "隔离测试报告失败（不通过）"
    return (
        False,
        f"隔离测试未通过：测试 {tests_run} 个，失败 {failures}，错误 {errors}，"
        f"跳过 {skipped}，预期失败 {expected_failures}，意外通过 {unexpected_successes}",
    )


def _run_isolated_impl(
    cancel_event: object,
    image: str,
    resolved: Path,
    ctx: _DockerContext,
    config_dir: str,
    cidfile: str,
    state: dict[str, object],
) -> None:
    env = _docker_env(config_dir)
    state["files_checked"] = 0
    state["executed"] = False

    if _cancel_requested(cancel_event):
        raise _Stop("已取消，未执行隔离测试（不通过）")

    try:
        inspect_deadline = _deadline_after(IMAGE_INSPECT_TIMEOUT_S)
    except Exception:
        raise _Stop("拒绝执行：时间源不可用")
    inspected = _run_bounded(
        _docker_argv(
            ctx,
            config_dir,
            ["image", "inspect", "--format", "{{.Id}}", "--", image],
        ),
        env,
        b"",
        cancel_event,
        inspect_deadline,
        _MAX_DOCKER_PROBE_STDOUT_BYTES,
        _MAX_DOCKER_PROBE_STDERR_BYTES,
    )
    if inspected.error is not None:
        if inspected.error == "cancelled":
            raise _Stop("已取消，未执行隔离测试（不通过）")
        if inspected.error == "timeout":
            raise _Stop("拒绝执行：本地 Docker 镜像校验超时")
        if inspected.error == "output_limit":
            raise _Stop("拒绝执行：本地 Docker 镜像校验输出超过上限")
        raise _Stop("拒绝执行：本地 Docker 不可用")
    if inspected.returncode != 0:
        raise _Stop("拒绝执行：本地 Docker 镜像不可用（不拉取）")
    try:
        image_text = inspected.stdout.decode("ascii").strip()
    except UnicodeError:
        image_text = ""
    if image_text != image:
        raise _Stop("拒绝执行：本地镜像不是指定的不可变 sha256 image ID")

    if _cancel_requested(cancel_event):
        raise _Stop("已取消，未执行隔离测试（不通过）")
    root_fd, problem = _open_root_anchored(resolved)
    if root_fd is None:
        raise _Stop(f"拒绝执行：{problem}")
    snapshotter = _Snapshotter(cancel_event, 0.0)
    snapshot: bytes | None
    try:
        try:
            snapshotter = _Snapshotter(
                cancel_event, _deadline_after(SNAPSHOT_TIME_LIMIT_S)
            )
        except Exception:
            raise _Stop("拒绝执行：时间源不可用")
        snapshotter.scan(root_fd)
        if snapshotter.files_checked == 0:
            raise _Stop(
                "拒绝执行：未发现普通非敏感 .py 文件（空样本不通过）"
            )
        snapshot = _encode_snapshot(snapshotter.files)
        if snapshot is None:
            raise _Stop("拒绝执行：无法构建有限内存快照")
    finally:
        state["files_checked"] = snapshotter.files_checked
        try:
            os.close(root_fd)
        except OSError:
            pass

    if _cancel_requested(cancel_event):
        raise _Stop("已取消，未执行隔离测试（不通过）")

    try:
        create_deadline = _deadline_after(CREATE_TIMEOUT_S)
    except Exception:
        raise _Stop("拒绝执行：时间源不可用")
    created = _run_bounded(
        _docker_argv(
            ctx,
            config_dir,
            _container_create_args(image, cidfile),
        ),
        env,
        b"",
        cancel_event,
        create_deadline,
        _MAX_CLEANUP_STDOUT_BYTES,
        _MAX_DOCKER_PROBE_STDERR_BYTES,
    )
    if created.error is not None:
        if created.error == "cancelled":
            raise _Stop("已取消，未执行隔离测试（不通过）")
        if created.error == "timeout":
            raise _Stop("超过 Docker 隔离容器创建时间上限（不通过）")
        if created.error == "output_limit":
            raise _Stop("Docker 隔离容器创建输出超过上限（不通过）")
        raise _Stop("拒绝执行：无法启动本地 Docker CLI")
    if created.returncode != 0:
        raise _Stop("拒绝执行：无法创建隔离容器（未回退）")
    container_id = _collect_created_id(cidfile, created.stdout)
    if container_id is None:
        raise _Stop("拒绝执行：无法确认自建容器身份，未启动")
    state["created_id"] = container_id

    if _cancel_requested(cancel_event):
        raise _Stop("已取消，未执行隔离测试（不通过）")

    try:
        run_deadline = _deadline_after(RUN_TIMEOUT_S)
    except Exception:
        raise _Stop("拒绝执行：时间源不可用")
    state["executed"] = True
    started = _run_bounded(
        _docker_argv(
            ctx,
            config_dir,
            ["start", "--attach", "--interactive", container_id],
        ),
        env,
        snapshot,
        cancel_event,
        run_deadline,
        _MAX_CONTAINER_STDOUT_BYTES,
        _MAX_CONTAINER_STDERR_BYTES,
    )
    if started.error is not None:
        if started.error == "spawn":
            state["executed"] = False
            raise _Stop("拒绝执行：无法启动本地 Docker CLI")
        if started.error == "clock":
            raise _Stop("拒绝执行：时间源不可用")
        if started.error == "cancelled":
            raise _Stop("已取消，隔离测试未完成（不通过）")
        if started.error == "timeout":
            raise _Stop("超过隔离测试时间上限，未完成（不通过）")
        if started.error == "output_limit":
            raise _Stop("隔离测试输出超过上限（不通过）")
        raise _Stop("隔离测试进程通信失败（不通过）")

    ok, reason = _outcome_from_runner(
        started.stdout,
        started.returncode if isinstance(started.returncode, int) else -1,
        snapshotter.files_checked,
    )
    state["ok"] = ok
    state["reason"] = reason


def run_isolated(
    command: object,
    cwd: object,
    cancel_event: object,
    image: object,
) -> dict[str, object]:
    """Run one fixed isolated unittest check in a disposable local container."""
    command_echo = _echo_command(command)
    if type(command) is not str or command not in _SUPPORTED_SET:
        return _result(
            command_echo,
            False,
            False,
            "拒绝执行：仅支持隔离验收 isolated:python-unittest",
            0,
        )
    if not callable(getattr(cancel_event, "is_set", None)):
        return _result(
            command_echo,
            False,
            False,
            "拒绝执行：取消信号无效",
            0,
        )
    if type(image) is not str or not _IMAGE_ID_RE.fullmatch(image):
        return _result(
            command_echo,
            False,
            False,
            "拒绝执行：镜像必须是本地不可变 sha256 image ID",
            0,
        )
    if _cancel_requested(cancel_event):
        return _result(
            command_echo,
            False,
            False,
            "已取消，未执行隔离测试（不通过）",
            0,
        )
    if os.name != "posix":
        return _result(
            command_echo,
            False,
            False,
            "拒绝执行：仅支持具备 POSIX 安全能力的平台（不支持 Windows）",
            0,
        )

    ctx, problem = _preflight_docker()
    if ctx is None:
        return _result(
            command_echo,
            False,
            False,
            problem or "拒绝执行：本地 Docker 隔离条件不可用",
            0,
        )
    if _cancel_requested(cancel_event):
        return _result(
            command_echo,
            False,
            False,
            "已取消，未执行隔离测试（不通过）",
            0,
        )
    resolved = _resolve_cwd(cwd)
    if resolved is None:
        return _result(
            command_echo,
            False,
            False,
            "拒绝执行：工作目录无效（必须是已存在的绝对目录）",
            0,
        )
    try:
        _deadline_after(0.0)
    except Exception:
        return _result(
            command_echo,
            False,
            False,
            "拒绝执行：时间源不可用",
            0,
        )
    try:
        config_dir = tempfile.mkdtemp(prefix="cb-isolated-", dir="/tmp")
    except Exception:
        return _result(
            command_echo,
            False,
            False,
            "拒绝执行：无法创建隔离的 Docker 客户端临时目录",
            0,
        )

    cidfile = os.path.join(config_dir, "container.cid")
    state: dict[str, object] = {
        "ok": False,
        "executed": False,
        "reason": "隔离验收异常中止（不通过）",
        "files_checked": 0,
        "created_id": None,
    }
    try:
        try:
            _run_isolated_impl(
                cancel_event,
                image,
                resolved,
                ctx,
                config_dir,
                cidfile,
                state,
            )
        except _Stop as exc:
            state["ok"] = False
            state["reason"] = exc.reason
        except Exception:
            state["ok"] = False
            state["reason"] = "隔离验收异常中止（不通过）"
    finally:
        created_id = state.get("created_id")
        if not (
            isinstance(created_id, str)
            and _CONTAINER_ID_RE.fullmatch(created_id)
        ):
            created_id = _read_own_cidfile(cidfile)
        cleanup_ok = True
        if isinstance(created_id, str) and _CONTAINER_ID_RE.fullmatch(created_id):
            cleanup_ok = _cleanup_owned_container(ctx, config_dir, created_id)
        try:
            shutil.rmtree(config_dir, ignore_errors=True)
        except Exception:
            pass
        if not cleanup_ok:
            if state.get("ok"):
                state["ok"] = False
                state["reason"] = "隔离测试已通过但自建容器清理未确认（不通过）"
            else:
                state["reason"] = f"{state.get('reason', '')}；自建容器清理未确认"

    files_checked = state.get("files_checked", 0)
    if type(files_checked) is not int or files_checked < 0:
        files_checked = 0
    return _result(
        command_echo,
        bool(state.get("ok")),
        bool(state.get("executed")),
        str(state.get("reason", "隔离验收异常中止（不通过）")),
        files_checked,
    )


_RUNNER = r'''
import base64
import json
import os
import sys
import tempfile
import unittest

MAX_FILES = 2000
MAX_FILE_BYTES = 1048576
MAX_TOTAL_BYTES = 8388608
MAX_INPUT_BYTES = 25165824
MAX_PATH_CHARS = 1024
ZERO = {
    "version": 1,
    "tests_run": 0,
    "failures": 0,
    "errors": 0,
    "skipped": 0,
    "expected_failures": 0,
    "unexpected_successes": 0,
    "ok": False,
}
RESULT_FD = os.dup(1)


def _write_all(fd, data):
    view = memoryview(data)
    while view:
        amount = os.write(fd, view)
        if amount <= 0:
            raise OSError("short write")
        view = view[amount:]


def _emit(payload):
    data = json.dumps(
        payload,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    _write_all(RESULT_FD, data + b"\n")
    os._exit(0 if payload.get("ok") is True else 1)


def _fail():
    _emit(dict(ZERO))


def _safe_parts(rel):
    if not isinstance(rel, str) or not rel or len(rel) > MAX_PATH_CHARS:
        return None
    if not rel.casefold().endswith(".py"):
        return None
    parts = rel.split("/")
    for part in parts:
        if not part or part in (".", "..") or part.startswith("."):
            return None
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in part):
            return None
        try:
            part.encode("utf-8")
        except UnicodeError:
            return None
    return parts


def _main():
    null_fd = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(null_fd, 1)
        os.dup2(null_fd, 2)
    finally:
        if null_fd > 2:
            os.close(null_fd)

    chunks = []
    total = 0
    while True:
        chunk = sys.stdin.buffer.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_INPUT_BYTES:
            _fail()
        chunks.append(chunk)
    try:
        payload = json.loads(b"".join(chunks).decode("ascii"))
    except Exception:
        _fail()
    if not isinstance(payload, dict):
        _fail()
    version = payload.get("version")
    if type(version) is not int or version != 1:
        _fail()
    items = payload.get("files")
    if not isinstance(items, list) or not items or len(items) > MAX_FILES:
        _fail()

    try:
        work = tempfile.mkdtemp(prefix="cb-audit-", dir="/tmp")
        os.chmod(work, 0o700)
    except Exception:
        _fail()

    seen = set()
    total_bytes = 0
    for item in items:
        if not isinstance(item, dict) or set(item) != {"path", "data"}:
            _fail()
        rel = item.get("path")
        encoded = item.get("data")
        if not isinstance(rel, str) or not isinstance(encoded, str):
            _fail()
        parts = _safe_parts(rel)
        if parts is None or rel in seen:
            _fail()
        seen.add(rel)
        try:
            data = base64.b64decode(encoded.encode("ascii"), validate=True)
        except Exception:
            _fail()
        if len(data) > MAX_FILE_BYTES:
            _fail()
        total_bytes += len(data)
        if total_bytes > MAX_TOTAL_BYTES:
            _fail()
        try:
            target = os.path.join(work, *parts)
            parent = os.path.dirname(target)
            os.makedirs(parent, mode=0o700, exist_ok=True)
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0)
            )
            fd = os.open(target, flags, 0o600)
            try:
                _write_all(fd, data)
            finally:
                os.close(fd)
        except Exception:
            _fail()

    try:
        os.chdir(work)
        sys.path.insert(0, work)
        loader = unittest.TestLoader()
        suite = loader.discover(work, pattern="test*.py", top_level_dir=work)
        devnull = open(os.devnull, "w", encoding="utf-8")
        try:
            runner = unittest.TextTestRunner(
                stream=devnull,
                verbosity=0,
                failfast=False,
            )
            result = runner.run(suite)
        finally:
            devnull.close()
        tests_run = int(result.testsRun)
        failures = len(result.failures)
        errors = len(result.errors)
        skipped = len(result.skipped)
        expected_failures = len(getattr(result, "expectedFailures", ()))
        unexpected_successes = len(getattr(result, "unexpectedSuccesses", ()))
        ok = bool(
            result.wasSuccessful()
            and tests_run > 0
            and failures == 0
            and errors == 0
            and skipped == 0
            and expected_failures == 0
            and unexpected_successes == 0
        )
        _emit(
            {
                "version": 1,
                "tests_run": tests_run,
                "failures": failures,
                "errors": errors,
                "skipped": skipped,
                "expected_failures": expected_failures,
                "unexpected_successes": unexpected_successes,
                "ok": ok,
            }
        )
    except BaseException:
        _fail()


try:
    _main()
except BaseException:
    _fail()
'''
