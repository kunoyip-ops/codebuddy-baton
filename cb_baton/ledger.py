"""Optional SQLite ledger for terminal run statistics.

The ledger is only constructed by the manager when ``CB_BATON_HISTORY_DIR`` was
explicitly configured and passed config/history.py validation.  It stores the
minimal JSON record returned by ``efficiency.run_record`` plus completion time,
check status and a small non-sensitive summary.  Prompt text, final output, raw
tool parameters, approval targets and credentials are never written here.

All filesystem access is rooted at the validated history directory.  Directory
and database paths are checked against symlinks/junctions before use; failures
raise ``LedgerError`` with content-free diagnostics so callers can keep serving
dispatches from memory.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any, Mapping

MAX_LEDGER_RUNS = 2048
LEDGER_DIR_NAME = ".ledger"
LEDGER_DB_NAME = "runs.sqlite3"
LEDGER_SCHEMA_VERSION = 1
MAX_RECORD_BYTES = 64 * 1024
MAX_VALUE_DEPTH = 12
MAX_LIST_ITEMS = 512
MAX_STRING_CHARS = 16384
BUSY_TIMEOUT_S = 0.5

TERMINAL_RUN_STATES = frozenset({"completed", "failed", "cancelled", "timed_out"})
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_KEY_NORMALIZE_RE = re.compile(r"[^a-z0-9]+")

# Defense in depth for accidental text/parameter fields.  Generic JSON metric
# dictionaries (for example efficiency.delivery_metrics) are preserved.
_FORBIDDEN_KEYS = frozenset(
    {
        "prompt",
        "prompttext",
        "promptpreview",
        "finaltext",
        "progresstext",
        "message",
        "messagepreview",
        "text",
        "content",
        "rawinput",
        "rawoutput",
        "rawargs",
        "arguments",
        "args",
        "params",
        "paramstext",
        "parameters",
        "secret",
        "token",
        "apikey",
        "password",
        "passwd",
        "authorization",
        "cookie",
        "setcookie",
        "credentials",
        "credential",
        "privatekey",
        "command",
        "commands",
        "target",
        "title",
        "toolcalls",
        "approval",
        "pendingapproval",
    }
)

LEDGER_NOTE = (
    "已启用显式配置的本地 SQLite 运行历史：仅保存终态最小非敏感统计记录，"
    "限定当前授权项目范围并按限额保留；不保存提示词、结果正文、工具参数、"
    "审批目标或凭证内容。"
)


class LedgerError(Exception):
    """Expected ledger error with a safe, content-free message."""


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


def _ensure_private_dir(path: Path, label: str) -> None:
    if _is_link_or_reparse(path):
        raise LedgerError(f"{label}不能是符号链接或 junction")
    if not os.path.lexists(path):
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise LedgerError(f"无法创建{label}: {exc.__class__.__name__}")
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise LedgerError(f"无法读取{label}: {exc.__class__.__name__}")
    if stat.S_ISLNK(st.st_mode) or (
        getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise LedgerError(f"{label}不能是符号链接或 junction")
    if not stat.S_ISDIR(st.st_mode):
        raise LedgerError(f"{label}不是普通目录")
    # Never change permissions on a pre-existing user-supplied directory.
    if os.name == "posix" and (
        st.st_uid != os.geteuid() or st.st_mode & 0o022
        or (path.name == LEDGER_DIR_NAME and st.st_mode & 0o077)
    ):
        raise LedgerError(f"{label}权限不安全，请使用用户私有目录")


def _clean_key(key: str) -> str:
    return _KEY_NORMALIZE_RE.sub("", key.lower())


def _clean_json(value: Any, depth: int = 0) -> Any:
    if depth > MAX_VALUE_DEPTH:
        raise LedgerError("运行历史记录嵌套过深")
    if value is None or isinstance(value, (bool, int, str)):
        if isinstance(value, str) and len(value) > MAX_STRING_CHARS:
            raise LedgerError("运行历史记录文本字段过长")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise LedgerError("运行历史记录含非有限数值")
        return value
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key or len(key) > 128:
                raise LedgerError("运行历史记录键无效")
            if _clean_key(key) in _FORBIDDEN_KEYS:
                continue
            cleaned[key] = _clean_json(item, depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_LIST_ITEMS:
            raise LedgerError("运行历史记录列表过长")
        return [_clean_json(item, depth + 1) for item in value]
    raise LedgerError("运行历史记录包含非 JSON 值")


def checks_snapshot(run: Any) -> dict[str, Any]:
    """Return only check counts/status, never check commands or output."""
    checks = getattr(run, "checks", None)
    results = getattr(run, "checks_results", None)
    requested = len(checks) if isinstance(checks, (list, tuple)) else 0
    if isinstance(results, list):
        total = len(results)
        passed = sum(
            1
            for item in results
            if isinstance(item, Mapping) and item.get("ok") is True
        )
        failed = total - passed
        if requested == 0 and total == 0:
            status = "none"
            ok: bool | None = None
        else:
            ok = bool(total == requested and total > 0 and failed == 0)
            status = "passed" if ok else "failed"
    elif requested:
        status = "not_run"
        ok = None
        total = passed = failed = 0
    else:
        status = "none"
        ok = None
        total = passed = failed = 0
    return {
        "checks_status": status,
        "checks_ok": ok,
        "checks_requested": requested,
        "checks_total": total,
        "checks_passed": passed,
        "checks_failed": failed,
    }


def run_summary(record: Mapping[str, Any]) -> dict[str, Any]:
    """Build the minimal non-sensitive summary stored with each terminal run."""
    return {
        "state": record.get("state"),
        "elapsed_ms": record.get("elapsed_ms", 0),
        "result_chars": record.get("result_chars", 0),
        "checks_status": record.get("checks_status"),
        "checks_ok": record.get("checks_ok"),
    }


def _coerce_finished_ts(value: Any) -> float:
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    ):
        return float(value)
    return time.time()


def _iso_utc(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def normalize_record(
    record: Mapping[str, Any], *, finished_ts: float | None = None
) -> dict[str, Any]:
    """Validate a record and keep only generic JSON plus minimal metadata."""
    if not isinstance(record, Mapping):
        raise LedgerError("运行历史记录必须是对象")
    cleaned = _clean_json(dict(record))
    if not isinstance(cleaned, dict):
        raise LedgerError("运行历史记录必须是对象")

    run_id = cleaned.get("run_id")
    if (
        not isinstance(run_id, str)
        or not run_id
        or len(run_id) > 256
        or _has_control(run_id)
    ):
        raise LedgerError("运行历史记录缺少有效的 run_id")
    session_id = cleaned.get("session_id")
    if (
        not isinstance(session_id, str)
        or not session_id
        or len(session_id) > 256
        or _has_control(session_id)
    ):
        raise LedgerError("运行历史记录缺少有效的 session_id")
    workspace_id = cleaned.get("workspace_id")
    if not isinstance(workspace_id, str) or not workspace_id or len(workspace_id) > 128:
        raise LedgerError("运行历史记录缺少有效的 workspace_id")
    cwd = cleaned.get("cwd")
    if (
        not isinstance(cwd, str)
        or not cwd
        or len(cwd) > 4096
        or _has_control(cwd)
        or not os.path.isabs(cwd)
    ):
        raise LedgerError("运行历史记录缺少有效的 cwd")
    state = cleaned.get("state")
    if not isinstance(state, str) or state not in TERMINAL_RUN_STATES:
        raise LedgerError("运行历史记录只能保存终态 run")

    ts = _coerce_finished_ts(finished_ts)
    finished_at = cleaned.get("finished_at")
    if not isinstance(finished_at, str) or not finished_at.strip():
        cleaned["finished_at"] = _iso_utc(ts)
    else:
        cleaned["finished_at"] = finished_at.strip()[:64]
    if "summary" not in cleaned or not isinstance(cleaned.get("summary"), Mapping):
        cleaned["summary"] = run_summary(cleaned)
    return cleaned


class RunLedger:
    """Bounded SQLite run-record ledger rooted at a validated history dir."""

    def __init__(self, directory: Path, *, max_records: int = MAX_LEDGER_RUNS):
        if (
            isinstance(max_records, bool)
            or not isinstance(max_records, int)
            or max_records < 1
        ):
            raise ValueError("max_records 必须是正整数")
        self.directory = Path(directory)
        if not self.directory.is_absolute():
            raise LedgerError("运行历史目录必须是绝对路径")
        self.max_records = max_records
        self.ledger_dir = self.directory / LEDGER_DIR_NAME
        self.db_path = self.ledger_dir / LEDGER_DB_NAME

    def _check_paths(self) -> None:
        _ensure_private_dir(self.directory, "历史目录")
        _ensure_private_dir(self.ledger_dir, "运行历史子目录")
        for suffix in ("", "-journal", "-wal", "-shm"):
            path = self.db_path if suffix == "" else Path(str(self.db_path) + suffix)
            if _is_link_or_reparse(path):
                raise LedgerError("运行历史数据库文件不能是符号链接或 junction")
            if not os.path.lexists(path):
                continue
            try:
                st = os.lstat(path)
            except OSError as exc:
                raise LedgerError(f"无法读取运行历史数据库路径: {exc.__class__.__name__}")
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise LedgerError("运行历史数据库路径不是普通文件")

    def _connect(self, *, write: bool) -> sqlite3.Connection | None:
        self._check_paths()
        if not write and not os.path.lexists(self.db_path):
            return None
        try:
            conn = sqlite3.connect(str(self.db_path), timeout=BUSY_TIMEOUT_S)
        except (sqlite3.Error, OSError) as exc:
            raise LedgerError(f"无法打开运行历史数据库: {exc.__class__.__name__}")
        try:
            conn.execute(f"PRAGMA busy_timeout = {int(BUSY_TIMEOUT_S * 1000)}")
            # Re-check after opening to close most symlink-swap races.
            self._check_paths()
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version not in (0, LEDGER_SCHEMA_VERSION):
                raise LedgerError("运行历史数据库版本不受支持")
            if version == 0 and not write:
                has_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='run_records'"
                ).fetchone()
                if not has_table:
                    conn.close()
                    return None
            if write:
                if version == 0:
                    conn.execute("PRAGMA journal_mode = DELETE")
                with conn:
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS run_records ("
                        "run_id TEXT PRIMARY KEY, "
                        "finished_ts REAL NOT NULL, "
                        "finished_at TEXT NOT NULL, "
                        "record_json TEXT NOT NULL)"
                    )
                    if version == 0:
                        conn.execute(
                            "CREATE INDEX IF NOT EXISTS idx_run_records_finished "
                            "ON run_records(finished_ts DESC, run_id DESC)"
                        )
                        conn.execute(
                            f"PRAGMA user_version = {LEDGER_SCHEMA_VERSION}"
                        )
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass
            return conn
        except LedgerError:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            raise
        except (sqlite3.Error, OSError) as exc:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            raise LedgerError(f"初始化运行历史数据库失败: {exc.__class__.__name__}")

    def upsert(
        self, record: Mapping[str, Any], *, finished_ts: float | None = None
    ) -> None:
        normalized = normalize_record(record, finished_ts=finished_ts)
        ts = _coerce_finished_ts(finished_ts)
        try:
            data = json.dumps(
                normalized,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise LedgerError(f"无法编码运行历史记录: {exc.__class__.__name__}")
        if len(data.encode("utf-8")) > MAX_RECORD_BYTES:
            raise LedgerError("运行历史记录超过大小上限")
        conn = self._connect(write=True)
        assert conn is not None
        try:
            with conn:
                conn.execute(
                    "INSERT INTO run_records(run_id, finished_ts, finished_at, record_json) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(run_id) DO UPDATE SET "
                    "finished_ts = excluded.finished_ts, "
                    "finished_at = excluded.finished_at, "
                    "record_json = excluded.record_json",
                    (
                        normalized["run_id"],
                        ts,
                        normalized["finished_at"],
                        data,
                    ),
                )
                conn.execute(
                    "DELETE FROM run_records WHERE run_id IN ("
                    "SELECT run_id FROM run_records "
                    "ORDER BY finished_ts DESC, rowid DESC LIMIT -1 OFFSET ?)",
                    (self.max_records,),
                )
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass
            self._check_paths()
        except LedgerError:
            raise
        except (sqlite3.Error, OSError) as exc:
            raise LedgerError(f"写入运行历史数据库失败: {exc.__class__.__name__}")
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def list_records(self) -> list[dict[str, Any]]:
        """Return retained records newest first; missing ledger is empty."""
        conn = self._connect(write=False)
        if conn is None:
            return []
        try:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='run_records'"
            ).fetchone()
            if not has_table:
                return []
            rows = conn.execute(
                "SELECT record_json FROM run_records "
                "ORDER BY finished_ts DESC, rowid DESC"
            ).fetchall()
        except sqlite3.Error as exc:
            raise LedgerError(f"读取运行历史数据库失败: {exc.__class__.__name__}")
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        records: list[dict[str, Any]] = []
        for (raw,) in rows:
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                raise LedgerError("运行历史数据库包含损坏的记录")
            if not isinstance(parsed, dict):
                raise LedgerError("运行历史数据库包含无效的记录")
            try:
                records.append(normalize_record(parsed))
            except LedgerError:
                raise LedgerError("运行历史数据库包含无效的记录")
        return records

    def count_records(self) -> int:
        conn = self._connect(write=False)
        if conn is None:
            return 0
        try:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='run_records'"
            ).fetchone()
            if not has_table:
                return 0
            row = conn.execute("SELECT COUNT(*) FROM run_records").fetchone()
            return int(row[0]) if row is not None else 0
        except sqlite3.Error as exc:
            raise LedgerError(f"读取运行历史数据库失败: {exc.__class__.__name__}")
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def close(self) -> None:
        """Connections are per-operation; kept for a symmetrical lifecycle API."""
        return None


LedgerStore = RunLedger
