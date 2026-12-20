"""Optional persistent display titles bound to canonical paths.

This store is used only when ``CB_BATON_PERSIST_TITLES=1`` is explicitly set
and a validated history directory is configured.  It persists only display
names explicitly set by the user through rename_session/rename_workspace,
together with the session id and canonical cwd (or the canonical workspace
path).  Prompts, generated titles and transcript content are never stored.

Writes are serialized across processes with an advisory lock file and
committed with a private temporary file plus an atomic replace.  Reads and
writes are strictly bounded; malformed state raises ``TitlesError`` so callers
can degrade without affecting their primary operation.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import stat
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator, Mapping

TITLE_STATE_VERSION = 1
TITLE_FILE_NAME = "titles.json"
TITLE_LOCK_FILE_NAME = ".titles.lock"
MAX_TITLE_CHARS = 200
MAX_SESSION_ID_CHARS = 256
MAX_PATH_CHARS = 4096
MAX_TITLE_SESSION_RECORDS = 200
MAX_TITLE_WORKSPACE_RECORDS = 128
MAX_TITLE_FILE_BYTES = 256 * 1024
LOCK_TIMEOUT_S = 3.0
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class TitlesError(Exception):
    """Expected persistent-title failure with a safe, content-free message."""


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


def _valid_session_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if not value or len(value) > MAX_SESSION_ID_CHARS or value != value.strip():
        return None
    if _has_control(value):
        return None
    return value


def _valid_title(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    if not trimmed or len(trimmed) > MAX_TITLE_CHARS or _has_control(trimmed):
        return None
    return trimmed


def _valid_path(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if not value or len(value) > MAX_PATH_CHARS or value != value.strip():
        return None
    if _has_control(value) or not os.path.isabs(value):
        return None
    if os.path.normpath(value) != value:
        return None
    return value


def _normalize_session_record(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, Mapping):
        return None
    session_id = _valid_session_id(raw.get("session_id"))
    cwd = _valid_path(raw.get("cwd"))
    title = _valid_title(raw.get("title"))
    if session_id is None or cwd is None or title is None:
        return None
    return {"session_id": session_id, "cwd": cwd, "title": title}


def _normalize_workspace_record(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, Mapping):
        return None
    path = _valid_path(raw.get("path"))
    title = _valid_title(raw.get("title"))
    if path is None or title is None:
        return None
    return {"path": path, "title": title}


def _parse_state(
    text: str, max_sessions: int, max_workspaces: int
) -> dict[str, list[dict[str, str]]]:
    try:
        data = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise TitlesError("标题状态文件损坏（JSON 无效）") from exc
    if not isinstance(data, dict) or data.get("version") != TITLE_STATE_VERSION:
        raise TitlesError("标题状态文件格式无效")
    raw_sessions = data.get("sessions", [])
    raw_workspaces = data.get("workspaces", [])
    if not isinstance(raw_sessions, list) or not isinstance(raw_workspaces, list):
        raise TitlesError("标题状态文件格式无效")
    sessions: list[dict[str, str]] = []
    seen_sessions: set[str] = set()
    for raw in raw_sessions:
        record = _normalize_session_record(raw)
        if record is None or record["session_id"] in seen_sessions:
            continue
        seen_sessions.add(record["session_id"])
        sessions.append(record)
        if len(sessions) >= max_sessions:
            break
    workspaces: list[dict[str, str]] = []
    seen_paths: set[str] = set()
    for raw in raw_workspaces:
        record = _normalize_workspace_record(raw)
        if record is None or record["path"] in seen_paths:
            continue
        seen_paths.add(record["path"])
        workspaces.append(record)
        if len(workspaces) >= max_workspaces:
            break
    return {"sessions": sessions, "workspaces": workspaces}


class TitleStore:
    """Bounded private title store rooted at a validated history directory."""

    def __init__(
        self,
        directory: Path,
        *,
        max_sessions: int = MAX_TITLE_SESSION_RECORDS,
        max_workspaces: int = MAX_TITLE_WORKSPACE_RECORDS,
        max_file_bytes: int = MAX_TITLE_FILE_BYTES,
    ):
        self.directory = Path(directory)
        self.max_sessions = max(1, int(max_sessions))
        self.max_workspaces = max(1, int(max_workspaces))
        self.max_file_bytes = max(1, int(max_file_bytes))
        self.state_path = self.directory / TITLE_FILE_NAME
        self.lock_path = self.directory / TITLE_LOCK_FILE_NAME

    def _ensure_directory(self) -> None:
        if _is_link_or_reparse(self.directory):
            raise TitlesError("标题存储目录不能是符号链接或 junction")
        if not os.path.lexists(self.directory):
            try:
                os.mkdir(self.directory, 0o700)
            except FileExistsError:
                pass
            except OSError as exc:
                raise TitlesError(f"无法创建标题存储目录: {exc.__class__.__name__}")
        try:
            st = os.lstat(self.directory)
        except OSError as exc:
            raise TitlesError(f"无法读取标题存储目录: {exc.__class__.__name__}")
        if stat.S_ISLNK(st.st_mode) or (
            getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise TitlesError("标题存储目录不能是符号链接或 junction")
        if not stat.S_ISDIR(st.st_mode):
            raise TitlesError("标题存储路径不是普通目录")
        try:
            os.chmod(self.directory, 0o700)
        except OSError:
            pass

    @contextlib.contextmanager
    def _write_lock(self) -> Iterator[None]:
        if os.name == "nt":
            raise TitlesError("标题持久化暂不支持 Windows")
        import fcntl

        self._ensure_directory()
        if _is_link_or_reparse(self.lock_path):
            raise TitlesError("标题锁不能是符号链接或 junction")
        fd: int | None = None
        try:
            try:
                fd = os.open(
                    self.lock_path,
                    os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
            except OSError as exc:
                raise TitlesError(f"无法打开标题锁: {exc.__class__.__name__}")
            try:
                st = os.fstat(fd)
            except OSError as exc:
                raise TitlesError(f"无法读取标题锁: {exc.__class__.__name__}")
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise TitlesError("标题锁必须是独立普通文件")
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            deadline = time.monotonic() + LOCK_TIMEOUT_S
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                        raise TitlesError("无法锁定标题存储")
                    if time.monotonic() >= deadline:
                        raise TitlesError("标题存储锁等待超时")
                    time.sleep(0.02)
            yield
        finally:
            if fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _read_state(self) -> dict[str, list[dict[str, str]]]:
        empty: dict[str, list[dict[str, str]]] = {"sessions": [], "workspaces": []}
        if os.path.lexists(self.directory):
            try:
                dst = os.lstat(self.directory)
            except OSError as exc:
                raise TitlesError(f"无法读取标题存储目录: {exc.__class__.__name__}")
            if stat.S_ISLNK(dst.st_mode) or (
                getattr(dst, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise TitlesError("标题存储目录不能是符号链接或 junction")
            if not stat.S_ISDIR(dst.st_mode):
                raise TitlesError("标题存储路径不是普通目录")
        try:
            st = os.lstat(self.state_path)
        except FileNotFoundError:
            return empty
        except OSError as exc:
            raise TitlesError(f"无法读取标题状态: {exc.__class__.__name__}")
        if stat.S_ISLNK(st.st_mode) or (
            getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise TitlesError("标题状态文件不能是符号链接或 junction")
        if not stat.S_ISREG(st.st_mode):
            raise TitlesError("标题状态文件不是普通文件")
        if st.st_size > self.max_file_bytes:
            raise TitlesError("标题状态文件超过大小上限")
        fd: int | None = None
        try:
            try:
                fd = os.open(
                    self.state_path,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                )
            except OSError as exc:
                raise TitlesError(f"标题状态文件不可读: {exc.__class__.__name__}")
            try:
                fst = os.fstat(fd)
            except OSError as exc:
                raise TitlesError(f"标题状态文件不可读: {exc.__class__.__name__}")
            if not stat.S_ISREG(fst.st_mode):
                raise TitlesError("标题状态文件不是普通文件")
            if fst.st_size > self.max_file_bytes:
                raise TitlesError("标题状态文件超过大小上限")
            chunks: list[bytes] = []
            remaining = self.max_file_bytes + 1
            while remaining > 0:
                try:
                    chunk = os.read(fd, min(65536, remaining))
                except OSError as exc:
                    raise TitlesError(f"标题状态文件不可读: {exc.__class__.__name__}")
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        if len(data) > self.max_file_bytes:
            raise TitlesError("标题状态文件超过大小上限")
        try:
            text = data.decode("utf-8")
        except UnicodeError as exc:
            raise TitlesError("标题状态文件不可读") from exc
        return _parse_state(text, self.max_sessions, self.max_workspaces)

    def _write_state(self, state: Mapping[str, Any]) -> None:
        sessions = [dict(item) for item in state.get("sessions", [])][: self.max_sessions]
        workspaces = [dict(item) for item in state.get("workspaces", [])][
            : self.max_workspaces
        ]
        while True:
            payload = {
                "version": TITLE_STATE_VERSION,
                "sessions": sessions,
                "workspaces": workspaces,
            }
            try:
                data = json.dumps(
                    payload, ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
            except (TypeError, ValueError, UnicodeError) as exc:
                raise TitlesError(f"无法编码标题状态: {exc.__class__.__name__}")
            if len(data) <= self.max_file_bytes:
                break
            # Drop oldest entries only; the newly written record is at index 0.
            if len(sessions) > 1:
                sessions.pop()
                continue
            if len(workspaces) > 1:
                workspaces.pop()
                continue
            if sessions and workspaces:
                workspaces.pop()
                continue
            raise TitlesError("标题状态超过大小上限")
        fd: int | None = None
        tmp_path: str | None = None
        try:
            try:
                fd, tmp_path = tempfile.mkstemp(
                    prefix=".titles.", suffix=".tmp", dir=str(self.directory)
                )
            except OSError as exc:
                raise TitlesError(f"无法创建标题临时文件: {exc.__class__.__name__}")
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "wb") as handle:
                fd = None
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            try:
                os.replace(tmp_path, self.state_path)
            except OSError as exc:
                raise TitlesError(f"写入标题状态失败: {exc.__class__.__name__}")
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

    def read_session_titles(self) -> list[dict[str, str]]:
        return [dict(item) for item in self._read_state()["sessions"]]

    def read_workspace_titles(self) -> list[dict[str, str]]:
        return [dict(item) for item in self._read_state()["workspaces"]]

    def get_session_title(self, session_id: Any, cwd: Any) -> str | None:
        sid = _valid_session_id(session_id)
        path = _valid_path(cwd)
        if sid is None or path is None:
            return None
        for item in self._read_state()["sessions"]:
            if item["session_id"] == sid and item["cwd"] == path:
                return item["title"]
        return None

    def get_workspace_title(self, path: Any) -> str | None:
        valid = _valid_path(path)
        if valid is None:
            return None
        for item in self._read_state()["workspaces"]:
            if item["path"] == valid:
                return item["title"]
        return None

    def set_session_title(self, session_id: Any, cwd: Any, title: Any) -> dict[str, str]:
        sid = _valid_session_id(session_id)
        path = _valid_path(cwd)
        clean = _valid_title(title)
        if sid is None or path is None or clean is None:
            raise TitlesError("拒绝写入无效的会话标题")
        record = {"session_id": sid, "cwd": path, "title": clean}
        with self._write_lock():
            state = self._read_state()
            sessions = [
                item for item in state["sessions"] if item["session_id"] != sid
            ]
            sessions.insert(0, record)
            state["sessions"] = sessions
            self._write_state(state)
        return dict(record)

    def set_workspace_title(self, path: Any, title: Any) -> dict[str, str]:
        valid = _valid_path(path)
        clean = _valid_title(title)
        if valid is None or clean is None:
            raise TitlesError("拒绝写入无效的工作区标题")
        record = {"path": valid, "title": clean}
        with self._write_lock():
            state = self._read_state()
            workspaces = [
                item for item in state["workspaces"] if item["path"] != valid
            ]
            workspaces.insert(0, record)
            state["workspaces"] = workspaces
            self._write_state(state)
        return dict(record)
