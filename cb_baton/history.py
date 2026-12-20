"""Minimal, cross-process-safe session history metadata store.

Only five metadata fields are persisted per session:
``session_id``, ``cwd``, ``model``, ``effort`` and ``last_state``.
Task text, prompts, final/tool output, approvals, errors and credentials are
never written here.

The store is optional (``CB_BATON_HISTORY_DIR``); when unconfigured the
service behaves exactly as before.  Writes are serialized across processes
with an advisory lock file and committed with an atomic rename.  Session
ownership is represented by non-blocking per-session lock files, held for the
lifetime of the owning MCP process so another process cannot hijack an active
session.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import stat
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator, Mapping

from .models import validate_effort_value, validate_model_value

MAX_HISTORY_SESSIONS = 200
MAX_HISTORY_FILE_BYTES = 256 * 1024
MAX_SESSION_ID_CHARS = 256
MAX_CWD_CHARS = 4096
LOCK_TIMEOUT_S = 3.0
STATE_VERSION = 1
STATE_FILE_NAME = "sessions.json"
LOCK_FILE_NAME = ".lock"
LOCKS_DIR_NAME = ".locks"
MOCK_STATE_DIR_NAME = ".mock_state"

ALLOWED_STATES = frozenset(
    {
        "idle",
        "queued",
        "running",
        "running_checks",
        "waiting_approval",
        "needs_input",
        "completed",
        "failed",
        "cancelled",
        "timed_out",
    }
)
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class HistoryError(Exception):
    """Expected history state error with a safe, content-free message."""


def _has_control(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _is_link_or_reparse(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def validate_history_dir(
    raw: str, roots: tuple[Path, ...], workspace_home: Path | None
) -> tuple[Path | None, str | None]:
    """Validate an explicitly configured independent history state directory.

    The directory may not overlap static roots or the workspace home, may not
    be a symlink/junction, and may be created later by the manager when its
    parent already exists.  Invalid configuration disables history only; it
    does not disable the rest of the service.
    """
    text = raw.strip()
    if not text:
        return None, None
    candidate = Path(text)
    if not candidate.is_absolute():
        return None, "CB_BATON_HISTORY_DIR 必须是绝对路径"
    if candidate.name in ("", ".", ".."):
        return None, "CB_BATON_HISTORY_DIR 必须是独立目录名"
    try:
        if os.path.lexists(candidate):
            st = os.lstat(candidate)
            if stat.S_ISLNK(st.st_mode) or (
                getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
            ):
                return None, f"CB_BATON_HISTORY_DIR 不能是符号链接或 junction: {text}"
            if not stat.S_ISDIR(st.st_mode):
                return None, f"CB_BATON_HISTORY_DIR 不是目录: {text}"
            resolved = candidate.resolve(strict=True)
        else:
            parent = candidate.parent
            if not parent.is_dir():
                return None, f"CB_BATON_HISTORY_DIR 父目录不存在或不是目录: {parent}"
            resolved = parent.resolve(strict=True) / candidate.name
    except OSError:
        return None, f"CB_BATON_HISTORY_DIR 无法解析: {text}"
    if resolved == Path(resolved.anchor):
        return None, "拒绝把文件系统根目录作为 CB_BATON_HISTORY_DIR"
    for root in roots:
        if resolved == root or root in resolved.parents or resolved in root.parents:
            return None, "CB_BATON_HISTORY_DIR 不能与 CB_BATON_ROOTS 重叠或互为父子目录"
    if workspace_home is not None:
        if (
            resolved == workspace_home
            or workspace_home in resolved.parents
            or resolved in workspace_home.parents
        ):
            return None, "CB_BATON_HISTORY_DIR 不能与 CB_BATON_WORKSPACE_HOME 重叠或互为父子目录"
    return resolved, None


def _valid_session_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if not value or len(value) > MAX_SESSION_ID_CHARS or value != value.strip():
        return None
    if _has_control(value):
        return None
    return value


def _valid_cwd(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if not value or len(value) > MAX_CWD_CHARS or value != value.strip():
        return None
    if _has_control(value) or not os.path.isabs(value):
        return None
    return value


def normalize_entry(raw: Any) -> dict[str, Any] | None:
    """Return only the five allowed fields, or None for malformed entries."""
    if not isinstance(raw, Mapping):
        return None
    session_id = _valid_session_id(raw.get("session_id"))
    cwd = _valid_cwd(raw.get("cwd"))
    if session_id is None or cwd is None:
        return None
    try:
        model = validate_model_value(raw.get("model"), field="model")
    except ValueError:
        return None
    raw_effort = raw.get("effort")
    effort: str | None
    if raw_effort is None:
        effort = None
    else:
        try:
            effort = validate_effort_value(raw_effort, field="effort")
        except ValueError:
            return None
    last_state = raw.get("last_state")
    if not isinstance(last_state, str) or last_state not in ALLOWED_STATES:
        return None
    return {
        "session_id": session_id,
        "cwd": cwd,
        "model": model,
        "effort": effort,
        "last_state": last_state,
    }


def _lock_fd(fd: int, *, blocking: bool, timeout_s: float = LOCK_TIMEOUT_S) -> bool:
    deadline = time.monotonic() + max(0.0, timeout_s)
    # Always use non-blocking OS primitives, even for bounded writers:
    # flock(LOCK_EX) can otherwise wait forever and LK_LOCK retries internally.
    if os.name == "nt":
        import msvcrt
        try:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
        except OSError as exc:
            raise HistoryError("无法初始化历史锁") from exc
    else:
        import fcntl

    while True:
        try:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                raise HistoryError("无法锁定历史状态目录") from exc
            if not blocking:
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HistoryError("历史状态锁等待超时") from exc
            time.sleep(min(0.02, remaining))


def _open_lock(path: Path) -> int:
    if _is_link_or_reparse(path):
        raise HistoryError("历史锁不允许链接")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise HistoryError("历史锁必须是独立普通文件")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _unlock_fd(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt  # type: ignore[import-not-found]

            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        else:
            import fcntl  # type: ignore[import-not-found]

            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


class HistoryStore:
    """Bounded metadata store rooted at a validated trusted directory."""

    def __init__(self, directory: Path, max_sessions: int = MAX_HISTORY_SESSIONS):
        self.directory = Path(directory)
        self.max_sessions = max(1, int(max_sessions))
        self.state_path = self.directory / STATE_FILE_NAME
        self.lock_path = self.directory / LOCK_FILE_NAME
        self.locks_dir = self.directory / LOCKS_DIR_NAME

    def _ensure_dir(self) -> None:
        if _is_link_or_reparse(self.directory):
            raise HistoryError("CB_BATON_HISTORY_DIR 不能是符号链接或 junction")
        if not os.path.lexists(self.directory):
            try:
                os.mkdir(self.directory, 0o700)
                try:
                    os.chmod(self.directory, 0o700)
                except OSError:
                    pass
            except FileExistsError:
                pass
            except OSError as exc:
                raise HistoryError(f"无法创建历史目录: {exc.__class__.__name__}")
        try:
            st = os.lstat(self.directory)
        except OSError as exc:
            raise HistoryError(f"无法读取历史目录: {exc.__class__.__name__}")
        if stat.S_ISLNK(st.st_mode) or (
            getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise HistoryError("CB_BATON_HISTORY_DIR 不能是符号链接或 junction")
        if not stat.S_ISDIR(st.st_mode):
            raise HistoryError("CB_BATON_HISTORY_DIR 不是普通目录")

    def ensure_private_subdir(self, name: str) -> Path:
        if not name or name.startswith(".") is False or "/" in name or "\\" in name or name in (".", ".."):
            raise HistoryError("内部状态子目录名无效")
        self._ensure_dir()
        path = self.directory / name
        if _is_link_or_reparse(path):
            raise HistoryError("内部状态子目录不能是符号链接或 junction")
        if not os.path.lexists(path):
            try:
                os.mkdir(path, 0o700)
                try:
                    os.chmod(path, 0o700)
                except OSError:
                    pass
            except FileExistsError:
                pass
            except OSError as exc:
                raise HistoryError(f"无法创建内部状态子目录: {exc.__class__.__name__}")
        try:
            st = os.lstat(path)
        except OSError as exc:
            raise HistoryError(f"无法读取内部状态子目录: {exc.__class__.__name__}")
        if stat.S_ISLNK(st.st_mode) or (
            getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        ) or not stat.S_ISDIR(st.st_mode):
            raise HistoryError("内部状态子目录不是普通目录")
        return path

    @contextlib.contextmanager
    def _write_lock(self) -> Iterator[None]:
        self._ensure_dir()
        fd: int | None = None
        try:
            try:
                fd = _open_lock(self.lock_path)
            except OSError as exc:
                raise HistoryError(f"无法打开历史状态锁: {exc.__class__.__name__}")
            _lock_fd(fd, blocking=True)
            yield
        finally:
            if fd is not None:
                _unlock_fd(fd)

    def _read_entries_unlocked(self) -> list[dict[str, Any]]:
        try:
            st = os.stat(self.state_path)
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise HistoryError(f"无法读取历史状态: {exc.__class__.__name__}")
        if st.st_size > MAX_HISTORY_FILE_BYTES:
            raise HistoryError("历史状态文件超过大小上限")
        try:
            with open(self.state_path, "r", encoding="utf-8") as handle:
                text = handle.read(MAX_HISTORY_FILE_BYTES + 1)
        except (OSError, UnicodeError) as exc:
            raise HistoryError(f"历史状态文件不可读: {exc.__class__.__name__}")
        if len(text) > MAX_HISTORY_FILE_BYTES:
            raise HistoryError("历史状态文件超过大小上限")
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            raise HistoryError("历史状态文件损坏（JSON 无效）")
        if (
            not isinstance(data, dict)
            or data.get("version") != STATE_VERSION
            or not isinstance(data.get("sessions"), list)
        ):
            raise HistoryError("历史状态文件格式无效")
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in data["sessions"]:
            entry = normalize_entry(raw)
            if entry is None:
                continue
            sid = entry["session_id"]
            if sid in seen:
                continue
            seen.add(sid)
            entries.append(entry)
            if len(entries) >= self.max_sessions:
                break
        return entries

    def _write_entries_unlocked(self, entries: list[dict[str, Any]]) -> None:
        payload = {"version": STATE_VERSION, "sessions": entries[: self.max_sessions]}
        try:
            data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError) as exc:
            raise HistoryError(f"无法编码历史元数据: {exc.__class__.__name__}")
        if len(data.encode("utf-8")) > MAX_HISTORY_FILE_BYTES:
            raise HistoryError("历史状态超过大小上限")
        fd: int | None = None
        tmp_path: str | None = None
        try:
            try:
                fd, tmp_path = tempfile.mkstemp(
                    prefix=".sessions.", suffix=".tmp", dir=str(self.directory)
                )
            except OSError as exc:
                raise HistoryError(f"无法创建历史临时文件: {exc.__class__.__name__}")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = None
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            for attempt in range(5):
                try:
                    os.replace(tmp_path, self.state_path)
                    break
                except PermissionError:
                    if os.name != "nt" or attempt == 4:
                        raise
                    time.sleep(0.02)
            tmp_path = None
            if os.name != "nt":
                dir_fd: int | None = None
                try:
                    dir_fd = os.open(str(self.directory), os.O_RDONLY)
                    os.fsync(dir_fd)
                except OSError:
                    pass
                finally:
                    if dir_fd is not None:
                        try:
                            os.close(dir_fd)
                        except OSError:
                            pass
        except HistoryError:
            raise
        except OSError as exc:
            raise HistoryError(f"写入历史状态失败: {exc.__class__.__name__}")
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def list_entries(self) -> list[dict[str, Any]]:
        """Return validated entries, most recently updated first (lock-free read)."""
        return self._read_entries_unlocked()

    def get(self, session_id: str) -> dict[str, Any] | None:
        if _valid_session_id(session_id) is None:
            return None
        for entry in self._read_entries_unlocked():
            if entry["session_id"] == session_id:
                return dict(entry)
        return None

    def upsert(self, entry: Mapping[str, Any]) -> None:
        normalized = normalize_entry(entry)
        if normalized is None:
            raise HistoryError("拒绝写入无效的历史元数据")
        with self._write_lock():
            entries = self._read_entries_unlocked()
            entries = [item for item in entries if item["session_id"] != normalized["session_id"]]
            entries.insert(0, normalized)
            self._write_entries_unlocked(entries[: self.max_sessions])

    def try_acquire_session_lock(self, session_id: str) -> int | None:
        """Non-blocking cross-process ownership lock; None means busy."""
        valid = _valid_session_id(session_id)
        if valid is None:
            raise HistoryError("无效的 session_id，无法建立历史会话锁")
        self._ensure_dir()
        if _is_link_or_reparse(self.locks_dir):
            raise HistoryError(".locks 不能是符号链接或 junction")
        if not os.path.lexists(self.locks_dir):
            try:
                os.mkdir(self.locks_dir, 0o700)
                try:
                    os.chmod(self.locks_dir, 0o700)
                except OSError:
                    pass
            except FileExistsError:
                pass
            except OSError as exc:
                raise HistoryError(f"无法创建历史会话锁目录: {exc.__class__.__name__}")
        try:
            st = os.lstat(self.locks_dir)
        except OSError as exc:
            raise HistoryError(f"无法读取历史会话锁目录: {exc.__class__.__name__}")
        if stat.S_ISLNK(st.st_mode) or (
            getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        ) or not stat.S_ISDIR(st.st_mode):
            raise HistoryError("历史会话锁目录不是普通目录")
        digest = hashlib.sha256(valid.encode("utf-8")).hexdigest()[:32]
        lock_path = self.locks_dir / f"{digest}.lock"
        if _is_link_or_reparse(lock_path):
            raise HistoryError("历史会话锁不能是符号链接或 junction")
        try:
            fd = _open_lock(lock_path)
        except OSError as exc:
            raise HistoryError(f"无法打开历史会话锁: {exc.__class__.__name__}")
        try:
            acquired = _lock_fd(fd, blocking=False)
        except HistoryError:
            os.close(fd)
            raise
        if not acquired:
            try:
                os.close(fd)
            except OSError:
                pass
            return None
        return fd

    @staticmethod
    def release_session_lock(fd: int) -> None:
        _unlock_fd(fd)
