"""Read-only recovery discovery helpers for codebuddy-baton.

This module only *reports* unfinished historical sessions and their lock
state.  It never starts ACP, never loads a session, never sends a prompt,
approval or answer, and never writes history, transcripts or task text.
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from pathlib import Path
from typing import Any

from .errors import BatonError
from .history import HistoryStore

DEFAULT_RECOVERY_LIMIT = 20
MAX_RECOVERY_LIMIT = 100
MAX_SESSION_ID_CHARS = 256

ACTIVE_LOCAL = "active_local"
LOCKED_BY_OTHER = "locked_by_other_process"
SUSPECTED_INTERRUPTED = "suspected_interrupted"
INDETERMINATE = "indeterminate"
CATEGORY_ORDER = (
    ACTIVE_LOCAL,
    LOCKED_BY_OTHER,
    SUSPECTED_INTERRUPTED,
    INDETERMINATE,
)
CATEGORY_LABELS = {
    ACTIVE_LOCAL: "本进程活跃",
    LOCKED_BY_OTHER: "其他进程锁占用",
    SUSPECTED_INTERRUPTED: "疑似中断",
    INDETERMINATE: "不可判定",
}

# Non-terminal states that mean a real execution phase was recorded.  An
# "idle" record (or any future unknown state) has no such evidence and is
# reported as indeterminate instead of being called interrupted.
RUNNING_LIKE_STATES = frozenset(
    {
        "queued",
        "running",
        "waiting_approval",
        "needs_input",
        "running_checks",
    }
)

_STATE_LABELS = {
    "idle": "空闲",
    "queued": "排队中",
    "running": "运行中",
    "waiting_approval": "等待人工审批",
    "needs_input": "等待问答回答",
    "running_checks": "执行检查中",
}
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def validate_recovery_args(session_id: Any, limit: Any) -> tuple[str | None, int]:
    """Validate cb_recovery_report arguments, raising BatonError on bad input."""
    if session_id is not None:
        if (
            not isinstance(session_id, str)
            or not session_id
            or len(session_id) > MAX_SESSION_ID_CHARS
            or session_id != session_id.strip()
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in session_id)
        ):
            raise BatonError(
                "invalid_params",
                f"session_id 必须是 1..{MAX_SESSION_ID_CHARS} 字符的合法字符串",
            )
    if limit is None:
        lim = DEFAULT_RECOVERY_LIMIT
    else:
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or limit < 1
            or limit > MAX_RECOVERY_LIMIT
        ):
            raise BatonError(
                "invalid_params",
                f"limit 必须是 1..{MAX_RECOVERY_LIMIT} 的整数",
            )
        lim = limit
    return session_id, lim


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def probe_session_lock(store: HistoryStore, session_id: str) -> str:
    """Probe an existing HistoryStore session lock without writing anything.

    Returns ``"free"`` when no live open-file-description holds the lock
    (including when the lock file has never been created), ``"held"`` when a
    process holds it, or ``"unknown"`` when the lock cannot be inspected
    safely.  Lock files/directories are never created or modified here.
    """
    try:
        directory = store.directory
        locks_dir = store.locks_dir
    except Exception:
        return "unknown"
    if _is_reparse_or_symlink(directory):
        return "unknown"
    try:
        dir_st = os.lstat(directory)
    except OSError:
        return "unknown"
    if not stat.S_ISDIR(dir_st.st_mode):
        return "unknown"
    if not os.path.lexists(locks_dir):
        return "free"
    if _is_reparse_or_symlink(locks_dir):
        return "unknown"
    try:
        locks_st = os.lstat(locks_dir)
    except OSError:
        return "unknown"
    if not stat.S_ISDIR(locks_st.st_mode):
        return "unknown"
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    lock_path = locks_dir / f"{digest}.lock"
    if _is_reparse_or_symlink(lock_path):
        return "unknown"
    try:
        lock_st = os.lstat(lock_path)
    except FileNotFoundError:
        return "free"
    except OSError:
        return "unknown"
    if not stat.S_ISREG(lock_st.st_mode) or lock_st.st_nlink != 1:
        return "unknown"
    try:
        # No O_CREAT: probing an existing lock never creates a file, and
        # opening does not change its mtime/content.
        fd = os.open(lock_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return "unknown"
    try:
        try:
            opened = os.fstat(fd)
        except OSError:
            return "unknown"
        if (not os.path.samestat(lock_st, opened)
                or not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1):
            return "unknown"
        if os.name == "nt":
            import msvcrt  # type: ignore[import-not-found]

            try:
                if os.fstat(fd).st_size == 0:
                    # HistoryStore._lock_fd writes one byte before locking;
                    # an empty lock file cannot currently be held.
                    return "free"
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                return "held" if exc.errno in (errno.EACCES, errno.EAGAIN) else "unknown"
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            return "free"
        import fcntl  # type: ignore[import-not-found]

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return "held"
            return "unknown"
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return "free"
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def classify_recovery_entry(
    last_state: str,
    *,
    in_memory: bool,
    local_active: bool,
    local_lock_held: bool,
    lock_probe: str,
) -> tuple[str, str]:
    """Return (category, reason) for one authorized unfinished history entry."""
    if in_memory:
        if local_active:
            return ACTIVE_LOCAL, "local_active"
        return INDETERMINATE, "local_session_idle"
    if local_lock_held:
        return INDETERMINATE, "local_lock_without_session"
    if lock_probe == "held":
        return LOCKED_BY_OTHER, "lock_held_by_other_process"
    if lock_probe == "unknown":
        return INDETERMINATE, "lock_probe_unknown"
    if lock_probe == "free" and last_state in RUNNING_LIKE_STATES:
        return SUSPECTED_INTERRUPTED, "lock_free_nonterminal_state"
    return INDETERMINATE, "nonterminal_without_running_evidence"


def summarize_recovery(
    last_state: str, category: str, reason: str
) -> str:
    """Build a short, content-free summary for one report row."""
    state_label = _STATE_LABELS.get(last_state, last_state)
    state_text = f"历史状态 {last_state}（{state_label}）"
    if category == ACTIVE_LOCAL:
        return f"本进程活跃；{state_text}"
    if category == LOCKED_BY_OTHER:
        return f"其他进程锁占用；{state_text}"
    if category == SUSPECTED_INTERRUPTED:
        return f"疑似中断；{state_text}，当前无进程持有跨进程会话锁"
    if reason == "local_session_idle":
        return f"不可判定；本进程会话当前不活跃，但{state_text}"
    if reason == "local_lock_without_session":
        return f"不可判定；本进程持有锁但内存中无对应会话；{state_text}"
    if reason == "lock_probe_unknown":
        return f"不可判定；无法安全读取跨进程会话锁；{state_text}"
    return f"不可判定；{state_text}不足以确认仍在执行"


def suggestion_for(category: str, last_state: str) -> str:
    """Human next step; never executed by this module."""
    if category == ACTIVE_LOCAL:
        if last_state == "needs_input":
            lead = "本进程正在等待问答回答；先核对问题，只通过现有问答流程处理；"
        elif last_state == "waiting_approval":
            lead = "本进程正在等待人工审批；先核对审批请求，不代审批；"
        elif last_state == "running_checks":
            lead = "本进程正在执行检查；先核对检查/审批状态；"
        else:
            lead = "本进程仍在执行或排队；先用 cb_session_activity/cb_status 核对，不重复派发；"
        return (
            lead
            + "如确需追加新消息，待其空闲后用 cb_send 显式 session_id + expected_cwd 续接，先核对副作用。"
        )
    if category == LOCKED_BY_OTHER:
        return (
            "其他进程正持有会话锁，禁止抢占；先核对那个进程的任务与副作用，"
            "待其结束/释放后再用 cb_send 显式 session_id + expected_cwd 续接。"
        )
    if category == SUSPECTED_INTERRUPTED:
        if last_state == "needs_input":
            lead = "疑似中断（此前等待问答回答）；先核对副作用（工作区改动、检查、待回答问题）"
        elif last_state == "waiting_approval":
            lead = "疑似中断（此前等待人工审批）；先核对副作用（工作区改动、审批相关操作）"
        elif last_state == "running_checks":
            lead = "疑似中断（检查阶段）；先核对副作用（工作区改动、检查结果/审批）"
        else:
            lead = "疑似因进程强退/崩溃中断；先核对副作用（工作区改动、检查、审批/待答问题）"
        return (
            lead
            + "，确认后用 cb_send 显式 session_id + expected_cwd 续接；不会自动重放旧任务。"
        )
    return (
        "无法确认是否有存活执行；先人工核对会话锁、历史与副作用，"
        "确认后再用 cb_send 显式 session_id + expected_cwd 续接。"
    )


def guidance() -> list[str]:
    """Fixed top-level guidance for the read-only recovery report."""
    return [
        "只读发现：未重放任务、未提交审批/回答、未自动发起新回合、未写正文。",
        "续接前先核对副作用（工作区改动、检查、审批/待答问题）；确认后显式调用 cb_send，传 session_id 与 expected_cwd。",
        "其他进程锁占用代表会话仍被其他 MCP 进程持有；不要抢占或重复派发。",
        "本报告是只读快照；实际续接仍以 cb_send 的 expected_cwd 与 session_busy 校验为准。",
    ]
