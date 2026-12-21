"""Session/run manager for codebuddy-baton.

Design notes:
  * Every new dispatch gets its own dedicated ACP subprocess + ACP session.
  * Continuing a session (`session_id`) reuses the same ACP session and, when
    its subprocess is still alive, the same process.  If the process was
    reaped/closed, a fresh process is initialized and ACP `session/load` is
    used when the agent advertises `loadSession`.
  * Only one active run per session.  The whitelist is enforced for both new
    and continued sessions.
  * Approvals are fail-closed.  The default mode rejects immediately.  Optional
    `native` mode shows a local dialog once per request; only an explicit click
    on the unique allow_once option is accepted.  Nothing is remembered.
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import activity, approval, efficiency, hybrid, interactive, ledger, metering, recovery
from . import __version__
from .acp import AcpProcess
from .config import Config
from .errors import AcpError, AcpRpcError, AcpTimeout, BatonError
from .history import HistoryError, HistoryStore, MAX_HISTORY_SESSIONS, MOCK_STATE_DIR_NAME
from .titles import TitleStore, TitlesError
from .unattended import SUPPORTED_CHECKS, run_static
from .ledger import LedgerError, MAX_LEDGER_RUNS, RunLedger
from .models import run_help, validate_effort_value, validate_model_value
from .util import clip_middle, one_line

TERMINAL_STATES = frozenset({"completed", "failed", "cancelled", "timed_out"})
MAX_SESSIONS = 128
MAX_RUNS = 512
MAX_QUEUED_RUNS = 16
MAX_TRANSCRIPT_MESSAGES = 200
MAX_SESSION_MESSAGE_CHARS = 2000
MAX_SESSION_MESSAGE_LAST = 50
MAX_RUN_LIST_LIMIT = 100
MAX_DISPLAY_TITLE_CHARS = 200
MAX_TEXT_MESSAGES = 8
MAX_TOOL_ENTRIES = 64
# Human-readable params_text is capped by characters, while the complete
# rawInput is retained separately up to a canonical UTF-8 byte bound so the
# 64 KiB project pre-authorization policy is not gated by the display limit.
MAX_APPROVAL_RAW_CHARS = 6000
MAX_APPROVAL_RAW_BYTES = 512 * 1024
MAX_APPROVAL_TITLE_CHARS = 300
MAX_APPROVAL_TARGET_CHARS = 500
INTERRUPT_PENDING_STATE = "pending_interrupt"
INTERRUPT_COOLDOWN_S = 2.0
# Appended to ACP prompts only when hybrid+silent+project preauthorization is
# active.  It guides the model away from exploratory shell commands that the
# silent policy rejects; it never changes approval decisions or retries a run.
SILENT_PROJECT_GUIDANCE_HEADER = "[CodeBuddy Baton 静默项目预授权规则]"
SILENT_PROJECT_GUIDANCE = "\n".join(
    [
        "",
        SILENT_PROJECT_GUIDANCE_HEADER,
        "cwd已定位：不要执行 cd、git status、echo，不要使用链式命令或管道；"
        "已知目标文件先用 Read 直接读取，再用 Edit 精确修改；仅新建用 Write。使用 Read/Edit/Write 的绝对路径。不要调用 Glob、Grep、TodoWrite 或 Shell 自测；ls、find、head 仅在命令单独执行且合规只读时使用，必须带明确绝对路径（不可省略或用点）。已知文件名直接 Read，不列目录。"
        "禁止拆解、改写或换方式绕过审批；审批被拒绝或权限不足时立即停止并如实报告，不要重试。",
    ]
)
_TARGET_KEYS = (
    "path",
    "file_path",
    "filePath",
    "file",
    "target",
    "url",
    "uri",
    "destination",
    "source",
    "command",
    "cmd",
)


def with_silent_project_guidance(prompt: str) -> str:
    """Append the silent-project guidance once, preserving the original text."""
    if SILENT_PROJECT_GUIDANCE in prompt:
        return prompt
    return prompt.rstrip() + "\n" + SILENT_PROJECT_GUIDANCE


@dataclass
class ApprovalRecord:
    request_id: Any
    session_id: str
    tool_call_id: str | None
    title: str
    kind: str | None
    name: str | None
    options: list[dict[str, str]]
    decision: str
    option_id: str | None
    reason: str = ""
    target: str | None = None

    def compact(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "decision": self.decision,
            "tool_call_id": self.tool_call_id,
            "title": self.title,
        }
        if self.kind:
            out["kind"] = self.kind
        if self.name:
            out["name"] = self.name
        if self.option_id is not None:
            out["option_id"] = self.option_id
        if self.target:
            out["target"] = self.target
        if self.reason:
            out["reason"] = self.reason
        out["options"] = self.options
        return out


@dataclass
class PendingApproval:
    approval_id: str
    tool_call_id: str
    title: str
    target: str
    cancel_event: threading.Event
    deadline: float
    allow_option_id: str
    options: list[dict[str, str]]

    request_id: Any = None

    def compact_status(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "tool_call_id": self.tool_call_id,
            "title": self.title,
            "target": self.target,
            "remaining_ms": max(0, int((self.deadline - time.monotonic()) * 1000)),
        }


@dataclass
class InterruptRequest:
    token: str
    target_run: "Run"
    deadline: float
    timer: threading.Timer | None = None


@dataclass
class InterruptCooldown:
    token: str
    old_run: "Run"
    new_run: "Run"
    session_id: str
    acp: AcpProcess | None
    deadline: float
    timer: threading.Timer | None = None


def _safe_display_status(value: Any, max_len: int) -> tuple[str | None, str | None]:
    if value is None:
        return None, "missing"
    if not isinstance(value, str):
        return None, "invalid"
    value = value.strip()
    if not value:
        return None, "missing"
    if len(value) > max_len:
        return None, "too_long"
    for ch in value:
        if ord(ch) < 32 or ord(ch) == 127:
            return None, "invalid"
    return value, None


_DETAIL_DISPLAY_REASONS = {
    "missing": "details_missing",
    "too_long": "details_too_long",
    "invalid": "details_invalid",
}


def _safe_display_reason(
    value: Any, max_len: int
) -> tuple[str | None, str | None]:
    safe, reason = _safe_display_status(value, max_len)
    if reason is None:
        return safe, None
    return None, _DETAIL_DISPLAY_REASONS.get(reason, "details_invalid")


def _safe_display(value: Any, max_len: int) -> str | None:
    safe, _reason = _safe_display_status(value, max_len)
    return safe


def _canonical_raw_bytes(value: Any) -> bytes | None:
    """Return canonical compact UTF-8 JSON bytes, or None when not JSON-safe."""
    try:
        text = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        return text.encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        return None


def _merge_tool_details(base: dict[str, Any] | None, update: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base or {})
    if not isinstance(update, dict):
        return merged
    for field in ("title", "kind", "name"):
        if field in update and update[field] is not None:
            merged[field] = update[field]
    if "rawInput" in update and update["rawInput"] is not None:
        merged["rawInput"] = update["rawInput"]
        merged.pop("_rawInputTooLarge", None)
        merged.pop("_rawInputInvalid", None)
    locations = update.get("locations")
    if isinstance(locations, list) and locations:
        merged["locations"] = locations[:10]
    meta = update.get("_meta")
    if isinstance(meta, dict):
        tool_name = meta.get("codebuddy.ai/toolName")
        if isinstance(tool_name, str):
            merged["_metaToolName"] = tool_name
    return merged


def _store_tool_details(
    target: "OrderedDict[str, dict[str, Any]]", tool_id: str, update: dict[str, Any]
) -> None:
    key = tool_id[:160]
    previous = target.get(key)
    previous_dict = previous if isinstance(previous, dict) else {}
    previous_was_placeholder = previous_dict.get("_rawInputPlaceholder") is True
    previous_was_streaming = previous_dict.get("_rawInputStreaming") is True
    previous_was_frozen = previous_dict.get("_rawInputFrozen") is True
    previous_conflict = previous_dict.get("_rawInputConflict") is True
    update_is_dict = isinstance(update, dict)
    status = update.get("status") if update_is_dict else None
    update_has_raw = bool(
        update_is_dict
        and "rawInput" in update
        and update.get("rawInput") is not None
    )
    update_raw = update.get("rawInput") if update_has_raw else None
    previous_has_raw = bool(isinstance(previous, dict) and "rawInput" in previous)

    def _prefix_growth(old: Any, new: Any) -> bool:
        if not isinstance(old, dict) or not isinstance(new, dict):
            return False
        for field, old_value in old.items():
            if field not in new:
                return False
            new_value = new[field]
            if isinstance(old_value, str):
                if not isinstance(new_value, str) or not new_value.startswith(old_value):
                    return False
            else:
                old_bytes = _canonical_raw_bytes(old_value)
                new_bytes = _canonical_raw_bytes(new_value)
                if old_bytes is None or new_bytes is None or old_bytes != new_bytes:
                    return False
        return True

    conflict = previous_conflict
    # Only an initial in_progress {} placeholder may enter prefix-growth mode,
    # and only before/at pending completion.  Once pending is seen, or after
    # any real value, changes must be exact.
    stream_status_ok = status in (None, "in_progress", "pending")
    if previous_has_raw and update_has_raw:
        previous_bytes = _canonical_raw_bytes(previous.get("rawInput"))
        update_bytes = _canonical_raw_bytes(update_raw)
        if (
            previous_bytes is None
            or update_bytes is None
            or previous_bytes != update_bytes
        ):
            if previous_was_frozen:
                conflict = True
            elif previous_was_placeholder:
                if not (
                    stream_status_ok
                    and isinstance(update_raw, dict)
                    and _prefix_growth(previous.get("rawInput"), update_raw)
                ):
                    conflict = True
            elif previous_was_streaming:
                if not (
                    stream_status_ok
                    and _prefix_growth(previous.get("rawInput"), update_raw)
                ):
                    conflict = True
            else:
                conflict = True
    elif not previous_has_raw and update_has_raw and previous is not None:
        if previous_was_frozen or previous_was_streaming:
            conflict = True

    merged = _merge_tool_details(previous, update)
    merged["toolCallId"] = tool_id
    merged.pop("_rawInputPlaceholder", None)
    merged.pop("_rawInputStreaming", None)
    merged.pop("_rawInputFrozen", None)
    if conflict:
        merged["_rawInputConflict"] = True
    if "rawInput" in merged:
        raw_bytes = _canonical_raw_bytes(merged["rawInput"])
        if raw_bytes is None:
            merged.pop("rawInput", None)
            merged.pop("_rawInputTooLarge", None)
            merged["_rawInputInvalid"] = True
        elif len(raw_bytes) > MAX_APPROVAL_RAW_BYTES:
            merged.pop("rawInput", None)
            merged.pop("_rawInputInvalid", None)
            merged["_rawInputTooLarge"] = True
        else:
            try:
                merged["rawInput"] = json.loads(raw_bytes.decode("utf-8"))
            except (TypeError, ValueError, UnicodeError, RecursionError):
                merged.pop("rawInput", None)
                merged.pop("_rawInputTooLarge", None)
                merged["_rawInputInvalid"] = True
            else:
                merged.pop("_rawInputTooLarge", None)
                merged.pop("_rawInputInvalid", None)

    placeholder = False
    streaming = False
    frozen = previous_was_frozen
    if not conflict:
        if previous is None:
            if (
                update_is_dict
                and status == "in_progress"
                and isinstance(update.get("rawInput"), dict)
                and not update.get("rawInput")
            ):
                # CodeBuddy 2.191.3 may announce a tool with an initial
                # in_progress empty object before later streaming frames.
                placeholder = True
            elif status == "pending":
                frozen = True
        elif previous_was_placeholder:
            if status == "pending" and update_has_raw:
                frozen = True
            elif update_has_raw and not (
                isinstance(update.get("rawInput"), dict)
                and not update.get("rawInput")
            ):
                streaming = True
            else:
                placeholder = True
        elif previous_was_streaming:
            if status == "pending" and update_has_raw:
                frozen = True
            else:
                streaming = True
        elif previous_was_frozen:
            frozen = True
        elif status == "pending":
            frozen = True
    elif status == "pending" and update_has_raw:
        frozen = True
    if placeholder:
        merged["_rawInputPlaceholder"] = True
    if streaming:
        merged["_rawInputStreaming"] = True
    if frozen:
        merged["_rawInputFrozen"] = True
    target[key] = merged
    if len(target) > MAX_TOOL_ENTRIES:
        target.popitem(last=False)


def _parse_permission_options(raw_options: Any) -> dict[str, Any]:
    summary: list[dict[str, str]] = []
    ids: list[str] = []
    allow_once: list[str] = []
    reject_once: list[str] = []
    reject_always: list[str] = []
    malformed = False
    if not isinstance(raw_options, list):
        return {
            "summary": summary,
            "ids": ids,
            "allow_once": allow_once,
            "reject_once": reject_once,
            "reject_always": reject_always,
            "valid": False,
        }
    for item in raw_options:
        if not isinstance(item, dict):
            malformed = True
            continue
        option_id = item.get("optionId")
        kind = item.get("kind")
        name = item.get("name")
        if not isinstance(option_id, str) or not option_id or not isinstance(kind, str) or not kind:
            malformed = True
        if isinstance(option_id, str) and option_id:
            ids.append(option_id)
        if len(summary) < 12:
            row: dict[str, str] = {
                "kind": one_line(kind, 30) if kind is not None else "",
                "name": one_line(name, 80) if name is not None else "",
            }
            if isinstance(option_id, str) and option_id:
                row["option_id"] = one_line(option_id, 80)
            summary.append(row)
        if isinstance(option_id, str) and option_id:
            if kind == "allow_once":
                allow_once.append(option_id)
            elif kind == "reject_once":
                reject_once.append(option_id)
            elif kind == "reject_always":
                reject_always.append(option_id)
    return {
        "summary": summary,
        "ids": ids,
        "allow_once": allow_once,
        "reject_once": reject_once,
        "reject_always": reject_always,
        "valid": not malformed and bool(ids) and len(ids) == len(set(ids)),
    }


def _safe_reject_outcome(info: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    for key in ("reject_once", "reject_always"):
        choices = info.get(key, [])
        if len(choices) == 1 and info["ids"].count(choices[0]) == 1:
            return {"outcome": {"outcome": "selected", "optionId": choices[0]}}, choices[0]
    return {"outcome": {"outcome": "cancelled"}}, None


def _allow_once_id(info: dict[str, Any]) -> str | None:
    if info.get("valid") and len(info.get("allow_once", [])) == 1:
        return info["allow_once"][0]
    return None


def _workspace_id_for(root: Path) -> str:
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()
    return "ws_" + digest[:10]


_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_WORKSPACE_INVALID_CHARS = set('/\\:*?"<>|')
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_FILE_ATTRIBUTE_HIDDEN = getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0x2)


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def _is_hidden_entry(st: os.stat_result) -> bool:
    return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_HIDDEN)


def _validate_workspace_name(name: Any) -> str:
    if not isinstance(name, str):
        raise BatonError("invalid_workspace_name", "workspace_name 必须是字符串")
    if not name or len(name) > 128:
        raise BatonError("invalid_workspace_name", "workspace_name 长度必须为 1..128")
    if name != name.strip() or name in (".", "..") or name.startswith(".") or name.endswith("."):
        raise BatonError("invalid_workspace_name", "workspace_name 不能是隐藏名、空名或带首尾空白的名字")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in _WORKSPACE_INVALID_CHARS for ch in name):
        raise BatonError("invalid_workspace_name", "workspace_name 含非法字符或路径分隔符")
    if name.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        raise BatonError("invalid_workspace_name", "workspace_name 是 Windows 保留名")
    return name


def _iso_utc(ts: float | None) -> str | None:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _usage_utc(ts: float) -> str:
    # Use the same microsecond precision for live filters and persisted rows.
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_iso_time(value: Any) -> float | None:
    """Parse a timezone-aware ISO-8601 timestamp into epoch seconds."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    try:
        return parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _usage_window_bound(value: Any, name: str) -> float | None:
    if value is None:
        return None
    parsed = _parse_iso_time(value)
    if parsed is None:
        raise BatonError(
            "invalid_params", f"{name} 必须是带时区的 ISO 时间字符串"
        )
    return parsed


def _usage_note(ledger_used: bool) -> str:
    note = efficiency.USAGE_NOTE
    if not ledger_used:
        return note
    note = note.replace(
        "仅统计本进程内存中保留的 run；",
        "统计本进程内存中的 run 和本地运行历史中的终态 run；",
        1,
    )
    return note + " " + ledger.LEDGER_NOTE


def _checks_totals(records: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"passed": 0, "failed": 0, "not_run": 0}
    for record in records:
        status = record.get("checks_status")
        if status in counts:
            counts[status] += 1
    return counts


def _clip_text(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    if limit <= 1:
        return "…"[:limit], True
    return text[: limit - 1] + "…", True


def _validate_display_title(title: Any) -> str:
    if not isinstance(title, str):
        raise BatonError("invalid_title", "title 必须是字符串")
    trimmed = title.strip()
    if not trimmed:
        raise BatonError("invalid_title", "title 不能为空")
    if len(trimmed) > MAX_DISPLAY_TITLE_CHARS:
        raise BatonError("invalid_title", f"title 不能超过 {MAX_DISPLAY_TITLE_CHARS} 字符")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in trimmed):
        raise BatonError("invalid_title", "title 不能含控制字符")
    return trimmed


class Session:
    def __init__(
        self,
        *,
        session_id: str,
        cwd: str,
        backend: str,
        acp: AcpProcess,
        load_supported: bool,
        workspace_id: str,
        seq: int,
        model: str,
        effort: str | None = None,
        last_state: str = "idle",
        team: bool = False,
    ):
        self.session_id = session_id
        self.cwd = cwd
        self.backend = backend
        self.acp: AcpProcess | None = acp
        self.load_supported = load_supported
        self.workspace_id = workspace_id
        self.seq = seq
        self.model = model
        self.effort = effort
        self.team = team
        self.last_state = last_state
        self.active_run: Run | None = None
        self.last_run_id: str | None = None
        self.created_at = time.monotonic()
        self.last_used = self.created_at
        self.idle_since: float | None = None
        self.setup_lock = threading.Lock()
        self.title: str | None = None
        self.queue: list["Run"] = []
        self.transcript: list[dict[str, Any]] = []
        self.interrupt_cooldown: InterruptCooldown | None = None


class Run:
    def __init__(
        self,
        manager: "BatonManager",
        session: Session,
        prompt_chars: int,
        prompt_text: str = "",
        *,
        checks: list[str] | None = None,
        interactive_enabled: bool = False,
        mode: str | None = None,
        delivery: str | None = None,
        expected_cwd: str | None = None,
    ):
        self.manager = manager
        self.session = session
        self.run_id = "run_" + uuid.uuid4().hex[:16]
        self.prompt_text = prompt_text
        self.prompt_preview = prompt_text[:200]
        self.prompt_chars = prompt_chars
        self.delivery = delivery
        self.expected_cwd = expected_cwd
        self.approval_reminder: str | None = None
        self.approval_failure_streak = 0
        self.state = "queued"
        self.created_at = time.monotonic()
        self.created_wall = time.time()
        self.started_at: float | None = None
        self.started_wall: float | None = None
        self.finished_at: float | None = None
        self.finished_wall: float | None = None
        self.stop_reason: str | None = None
        self.error_code: str | None = None
        self.error_message: str | None = None
        self.cancel_requested = False
        self.timeout_requested = False
        self.approval_rejected = False
        self.approvals: list[ApprovalRecord] = []
        self.messages: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self.active_key: str | None = None
        self.auto_seq = 0
        self.last_touched_key: str | None = None
        self.tool_calls: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self.tool_calls_seen = 0
        self.thought_chunks = 0
        self.plan_updates = 0
        self.update_count = 0
        self.usage: dict[str, Any] | None = None
        self.usage_meter = metering.UsageMeter()
        self.pending_approval: PendingApproval | None = None
        self.tool_details: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self.client_context: Any = None
        self.wait_contexts: list[dict[str, Any]] = []
        self.approval_client_context: Any = None
        self.checks: list[str] = list(checks or [])
        self.checks_results: list[dict[str, Any]] | None = None
        self.checks_running = False
        self.interactive = bool(interactive_enabled)
        self.interactive_rounds = 0
        self.pending_question: dict[str, Any] | None = None
        self.cancel_event = threading.Event()
        self.prompt_inflight = False
        self.mode = mode
        self.interrupt_of: str | None = None
        self.interrupt_request: InterruptRequest | None = None
        self.interrupt_cooldown: InterruptCooldown | None = None
        self.interrupt_timed_out = False
        self.event = threading.Event()
        self.timer: threading.Timer | None = None
        self.worker: threading.Thread | None = None

    # ---- streaming state; all calls happen under manager.lock ----
    def _apply_text(self, text: str, message_id: str | None) -> None:
        if not text:
            return
        cfg = self.manager.config
        if message_id is not None:
            key = "m:" + message_id[:160]
            if key not in self.messages:
                self.messages[key] = {"parts": [], "stored": 0, "total": 0}
                if len(self.messages) > MAX_TEXT_MESSAGES:
                    old_key, _ = self.messages.popitem(last=False)
                    if self.last_touched_key == old_key:
                        self.last_touched_key = None
        else:
            if self.active_key is None:
                self.auto_seq += 1
                key = f"auto:{self.auto_seq}"
                self.messages[key] = {"parts": [], "stored": 0, "total": 0}
                if len(self.messages) > MAX_TEXT_MESSAGES:
                    old_key, _ = self.messages.popitem(last=False)
                    if self.last_touched_key == old_key:
                        self.last_touched_key = None
            else:
                key = self.active_key
                if key not in self.messages:
                    self.messages[key] = {"parts": [], "stored": 0, "total": 0}
        mem_cap = cfg.max_final_chars + 2000
        entry = self.messages[key]
        remaining = max(0, mem_cap - int(entry["stored"]))
        if remaining > 0:
            piece = text[:remaining]
            if piece:
                entry["parts"].append(piece)
                entry["stored"] += len(piece)
        entry["total"] += len(text)
        self.active_key = key
        self.last_touched_key = key

    def apply_update(self, update: dict[str, Any], params: dict[str, Any]) -> None:
        self.update_count += 1
        kind = update.get("sessionUpdate")
        if not isinstance(kind, str):
            return
        if kind == "agent_message_chunk":
            content = update.get("content")
            text = ""
            if isinstance(content, dict):
                if content.get("type") == "text" and isinstance(content.get("text"), str):
                    text = content["text"]
            elif isinstance(content, list):
                parts = []
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                        parts.append(item["text"])
                text = "".join(parts)
            if not text:
                return
            meta = update.get("_meta") if isinstance(update.get("_meta"), dict) else {}
            pmeta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
            mid = (
                meta.get("codebuddy.ai/llmMessageId")
                or pmeta.get("codebuddy.ai/llmMessageId")
                or update.get("messageId")
                or pmeta.get("messageId")
                or params.get("messageId")
            )
            mid_str = str(mid) if mid is not None and str(mid) != "" else None
            self._apply_text(text, mid_str)
            return
        if kind in ("agent_thought_chunk", "tool_call", "plan", "plan_update"):
            # A text message without an explicit messageId ends at a non-text event.
            self.active_key = None
        if kind == "agent_thought_chunk":
            self.thought_chunks += 1
            return
        if kind in ("plan", "plan_update", "plan_removed"):
            self.plan_updates += 1
            return
        if kind in ("tool_call", "tool_call_update"):
            self._apply_tool_update(kind, update)
            return
        if kind == "usage_update":
            view = self.usage_meter.apply_usage_update(update)
            if view is not None:
                self.usage = view
            return
        if kind == "token_usage":
            view = self.usage_meter.apply_token_usage(update)
            if view is not None:
                self.usage = view
            return

    def apply_prompt_result(self, result: Any) -> None:
        """Consume explicit turn usage from a session/prompt response."""
        view = self.usage_meter.apply_prompt_result(result)
        if view is not None:
            self.usage = view

    def _apply_tool_update(self, kind: str, update: dict[str, Any]) -> None:
        raw_id = update.get("toolCallId")
        tool_id = str(raw_id) if raw_id is not None and str(raw_id) != "" else None
        is_new = False
        if tool_id is None:
            tool_id = f"unknown:{self.tool_calls_seen + 1}"
            is_new = True
        key = tool_id[:160]
        if key not in self.tool_calls:
            is_new = True
            self.tool_calls[key] = {
                "tool_call_id": one_line(tool_id, 120),
                "status": "pending",
            }
            self.tool_calls_seen += 1
            if len(self.tool_calls) > MAX_TOOL_ENTRIES:
                self.tool_calls.popitem(last=False)
        entry = self.tool_calls[key]
        if update.get("status") is not None:
            entry["status"] = one_line(update.get("status"), 30)
        if update.get("title") is not None:
            entry["title"] = one_line(update.get("title"), 160)
        if update.get("kind") is not None:
            entry["kind"] = one_line(update.get("kind"), 30)
        if update.get("name") is not None:
            entry["name"] = one_line(update.get("name"), 80)
        if raw_id is not None and str(raw_id) != "":
            _store_tool_details(self.tool_details, tool_id, update)
        # Content/rawOutput are deliberately not retained: they can be large.
        # rawInput is kept bounded for the optional native approval dialog.

    def get_text(self, limit: int) -> tuple[str, bool, int]:
        if self.last_touched_key is None:
            return "", False, 0
        entry = self.messages.get(self.last_touched_key)
        if entry is None:
            return "", False, 0
        stored = "".join(entry["parts"])
        total = int(entry["total"])
        if total <= len(stored) and len(stored) <= limit:
            return stored, False, total
        if total > len(stored):
            marker = f"\n…[已省略 {total - len(stored)} 字符]…"
            if len(marker) >= limit:
                return stored[:limit], True, total
            head = stored[: limit - len(marker)]
            return head + marker, True, total
        clipped, truncated, _ = clip_middle(stored, limit)
        return clipped, truncated, total

    def reset_text(self, text: str = "") -> None:
        self.messages.clear()
        self.active_key = None
        self.last_touched_key = None
        self.auto_seq = 0
        if text:
            self._apply_text(text, None)


class BatonManager:
    def __init__(self, config: Config, dialog_runner=None, elicitation_runner=None):
        self.config = config
        self.dialog_runner = dialog_runner or approval.run_native_dialog
        self.elicitation_runner = elicitation_runner
        self._client_caps_lock = threading.Lock()
        self.client_capabilities = {
            "initialized": False,
            "elicitation_declared": False,
            "form_elicitation": False,
        }
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self._sessions: "OrderedDict[str, Session]" = OrderedDict()
        self._runs: "OrderedDict[str, Run]" = OrderedDict()
        self._acp_sessions: dict[AcpProcess, Session] = {}
        self._approval_failure_streaks: dict[str, int] = {}
        self._model_catalog_lock = threading.Lock()
        self._model_catalog: dict[str, Any] | None = None
        self._history_store = (
            HistoryStore(config.history_dir)
            if config.history_dir is not None and config.history_error is None
            else None
        )
        self._history_locks: dict[str, int] = {}
        self._history_runtime_error: str | None = None
        self._history_restore_lock = threading.Lock()
        self._titles_store = (
            TitleStore(config.history_dir)
            if config.persist_titles
            and config.history_dir is not None
            and config.history_error is None
            else None
        )
        self._titles_runtime_error: str | None = None
        self._title_mutation_lock = threading.Lock()
        self._ledger_store: RunLedger | None = None
        self._ledger_write_error: str | None = None
        self._ledger_read_error: str | None = None
        if config.history_dir is not None and config.history_error is None:
            try:
                self._ledger_store = RunLedger(config.history_dir)
            except Exception as exc:
                self._ledger_write_error = one_line(
                    f"运行历史初始化失败: {exc.__class__.__name__}", 200
                )
        self._workspace_lock = threading.RLock()
        self._workspaces: "OrderedDict[str, dict[str, str]]" = OrderedDict()
        self._workspace_roots: dict[str, Path] = {}
        self._pending_workspace_titles: dict[str, str] = {}
        for root in config.roots:
            self._register_workspace_locked(root, root.name or str(root))
        self._next_session_seq = 0
        self._shutting_down = False
        self._shutdown_done = False
        self._mock_dir: str | None = None
        self._mock_dir_persistent = False
        self._cond = self.cond
        self._stop_event = threading.Event()
        self._discover_workspace_home()
        self._reaper = threading.Thread(target=self._reaper_loop, name="cb-baton-reaper", daemon=True)
        self._reaper.start()

    # ---------------- helpers ----------------
    def _log(self, message: str) -> None:
        if self.config.debug:
            try:
                import sys

                sys.stderr.write(f"[cb-baton] {message}\n")
                sys.stderr.flush()
            except Exception:
                pass

    def set_client_capabilities(self, summary: dict[str, Any]) -> None:
        """Record sanitized MCP client capability facts from initialize."""
        with self._client_caps_lock:
            self.client_capabilities = {
                "initialized": bool(summary.get("initialized", False)),
                "elicitation_declared": bool(summary.get("elicitation_declared", False)),
                "form_elicitation": bool(summary.get("form_elicitation", False)),
            }

    def _client_capabilities_snapshot(self) -> dict[str, bool]:
        with self._client_caps_lock:
            return dict(self.client_capabilities)

    def _require_ready(self, *, need_roots: bool = True) -> None:
        if self.config.errors:
            raise BatonError("invalid_configuration", "; ".join(self.config.errors))
        if self._shutting_down:
            raise BatonError("shutting_down", "服务正在关闭")
        if self.config.backend is None:
            if self.config.mode == "mock":
                raise BatonError("backend_unavailable", "mock 后端不可用（Python 或 mock_acp.py 缺失）")
            raise BatonError(
                "backend_unavailable",
                "没有可用的 CodeBuddy Code ACP CLI；请显式设置 CB_BATON_CLI 为独立 CLI 绝对路径，"
                "或显式设置 CB_BATON_BACKEND=mock 使用离线实现。不会自动使用 IDE 启动器。",
            )
        home_ok = self.config.workspace_home is not None and self.config.workspace_home_error is None
        if need_roots and self.config.roots_error is not None and not home_ok:
            raise BatonError(
                "roots_not_configured",
                self.config.roots_error or "未配置工作区白名单",
            )

    def _ensure_mock_dir(self) -> str:
        if self._mock_dir is None:
            if self._history_store is not None:
                try:
                    self._mock_dir = str(
                        self._history_store.ensure_private_subdir(MOCK_STATE_DIR_NAME)
                    )
                    self._mock_dir_persistent = True
                    return self._mock_dir
                except HistoryError as exc:
                    self._history_runtime_error = one_line(str(exc), 200)
                    self._log(f"persistent mock state unavailable: {exc.__class__.__name__}")
            try:
                self._mock_dir = tempfile.mkdtemp(prefix="cb-baton-mock-")
            except OSError as exc:
                raise BatonError("mock_state_error", f"无法创建 mock 临时目录: {one_line(str(exc), 120)}")
        return self._mock_dir

    # ---------------- minimal cross-process history ----------------
    def _history_entry(self, session: Session) -> dict[str, Any]:
        return {
            "session_id": session.session_id,
            "cwd": session.cwd,
            "model": session.model,
            "effort": session.effort,
            "last_state": session.last_state,
        }

    def _record_history(self, session: Session) -> None:
        store = self._history_store
        if store is None:
            return
        try:
            store.upsert(self._history_entry(session))
        except HistoryError as exc:
            self._history_runtime_error = one_line(str(exc), 200)
            self._log(f"history write failed: {exc.__class__.__name__}")
        except Exception as exc:  # pragma: no cover - defensive
            self._history_runtime_error = one_line(str(exc), 200)
            self._log(f"history write failed: {exc.__class__.__name__}")
        else:
            self._history_runtime_error = None

    # ---------------- optional persistent display titles ----------------
    @staticmethod
    def _titles_error_message(exc: BaseException, action: str) -> str:
        if isinstance(exc, TitlesError):
            detail = one_line(str(exc), 160)
        else:
            detail = exc.__class__.__name__
        return one_line(f"标题{action}失败: {detail}", 200)

    def _set_titles_error(self, exc: BaseException, action: str) -> str:
        message = self._titles_error_message(exc, action)
        self._titles_runtime_error = message
        self._log(f"title store {action} failed: {exc.__class__.__name__}")
        return message

    def _clear_titles_error(self) -> None:
        self._titles_runtime_error = None

    def _read_session_title_records(
        self,
    ) -> tuple[dict[str, dict[str, str]], str | None]:
        store = self._titles_store
        if store is None:
            return {}, None
        try:
            records = store.read_session_titles()
        except TitlesError as exc:
            return {}, self._set_titles_error(exc, "读取")
        except Exception as exc:  # pragma: no cover - defensive
            return {}, self._set_titles_error(exc, "读取")
        self._clear_titles_error()
        out: dict[str, dict[str, str]] = {}
        for record in records:
            session_id = record.get("session_id")
            if isinstance(session_id, str) and session_id not in out:
                out[session_id] = record
        return out, None

    def _read_workspace_title_records(self) -> tuple[dict[str, str], str | None]:
        store = self._titles_store
        if store is None:
            return {}, None
        try:
            records = store.read_workspace_titles()
        except TitlesError as exc:
            return {}, self._set_titles_error(exc, "读取")
        except Exception as exc:  # pragma: no cover - defensive
            return {}, self._set_titles_error(exc, "读取")
        self._clear_titles_error()
        out: dict[str, str] = {}
        for record in records:
            path = record.get("path")
            title = record.get("title")
            if isinstance(path, str) and isinstance(title, str) and path not in out:
                out[path] = title
        return out, None

    def _authorized_persisted_session_title(
        self,
        session_id: str,
        cwd: str,
        records: dict[str, dict[str, str]],
    ) -> str | None:
        """Return a stored title only for its bound canonical, authorized cwd."""
        record = records.get(session_id)
        if record is None or record.get("cwd") != cwd:
            return None
        if self._authorized_recovery_cwd(cwd) is None:
            return None
        title = record.get("title")
        return title if isinstance(title, str) else None

    def _restore_persisted_session_title(self, session_id: str, cwd: str) -> str | None:
        store = self._titles_store
        if store is None:
            return None
        if self._authorized_recovery_cwd(cwd) is None:
            return None
        try:
            title = store.get_session_title(session_id, cwd)
        except TitlesError as exc:
            self._set_titles_error(exc, "读取")
            return None
        except Exception as exc:  # pragma: no cover - defensive
            self._set_titles_error(exc, "读取")
            return None
        self._clear_titles_error()
        return title

    def _persist_session_title(
        self, session_id: str, cwd: str, title: str
    ) -> str | None:
        """Persist one explicitly set session title; return error text or None."""
        store = self._titles_store
        if store is None:
            return None
        if self._authorized_recovery_cwd(cwd) is None:
            return self._set_titles_error(
                TitlesError("会话 cwd 当前未授权或不是规范目录"), "写入"
            )
        try:
            store.set_session_title(session_id, cwd, title)
        except TitlesError as exc:
            return self._set_titles_error(exc, "写入")
        except Exception as exc:  # pragma: no cover - defensive
            return self._set_titles_error(exc, "写入")
        self._clear_titles_error()
        return None

    def _persist_workspace_title(self, wid: str, path: str, title: str) -> str | None:
        """Persist one explicitly set workspace title; return error text or None."""
        store = self._titles_store
        if store is None:
            return None
        if self._authorized_recovery_cwd(path) is None:
            with self._workspace_lock:
                self._pending_workspace_titles[wid] = title
            return self._set_titles_error(
                TitlesError("工作区路径当前未授权或不是规范目录"), "写入"
            )
        try:
            store.set_workspace_title(path, title)
        except TitlesError as exc:
            with self._workspace_lock:
                self._pending_workspace_titles[wid] = title
            return self._set_titles_error(exc, "写入")
        except Exception as exc:  # pragma: no cover - defensive
            with self._workspace_lock:
                self._pending_workspace_titles[wid] = title
            return self._set_titles_error(exc, "写入")
        with self._workspace_lock:
            self._pending_workspace_titles.pop(wid, None)
        self._clear_titles_error()
        return None

    # ---------------- optional persistent terminal-run ledger ----------------
    def _ledger_error(self) -> str | None:
        return (
            self._ledger_write_error
            or self._ledger_read_error
            or self.config.history_error
        )

    @staticmethod
    def _ledger_error_message(exc: BaseException, action: str) -> str:
        if isinstance(exc, LedgerError):
            detail = one_line(str(exc), 160)
        else:
            detail = exc.__class__.__name__
        return one_line(f"运行历史{action}失败: {detail}", 200)

    def _set_ledger_write_error(self, exc: BaseException) -> None:
        self._ledger_write_error = self._ledger_error_message(exc, "写入")
        self._log(f"ledger write failed: {exc.__class__.__name__}")

    def _set_ledger_read_error(self, exc: BaseException) -> None:
        self._ledger_read_error = self._ledger_error_message(exc, "读取")
        self._log(f"ledger read failed: {exc.__class__.__name__}")

    def _record_ledger_run(self, run: Run) -> None:
        """Persist one terminal run without affecting dispatch on failure."""
        store = self._ledger_store
        if store is None or run.state not in TERMINAL_STATES:
            return
        try:
            cwd = run.session.cwd
            owner = self._workspace_owner(Path(cwd))
            if owner is None:
                self._log("ledger write skipped: cwd outside authorized workspaces")
                return
            finished_mono = (
                run.finished_at if run.finished_at is not None else time.monotonic()
            )
            record = efficiency.run_record(run, now=finished_mono)
            if not isinstance(record, dict):
                raise LedgerError("run_record 返回值不是对象")
            record = dict(record)
            # The ledger only follows the authorized workspace mapping of the
            # current process; stored records are revalidated on every read.
            record["workspace_id"] = owner[0]
            record["finished_at"] = _usage_utc(run.finished_wall if run.finished_wall is not None else time.time())
            record.update(ledger.checks_snapshot(run))
            record["summary"] = ledger.run_summary(record)
            finished_ts = (
                run.finished_wall if run.finished_wall is not None else time.time()
            )
            store.upsert(record, finished_ts=finished_ts)
        except Exception as exc:
            self._set_ledger_write_error(exc)
        else:
            self._ledger_write_error = None

    def _authorized_ledger_record(self, record: Any) -> dict[str, Any] | None:
        if not isinstance(record, dict):
            return None
        cwd = record.get("cwd")
        if (
            not isinstance(cwd, str)
            or not cwd
            or len(cwd) > 4096
            or "\x00" in cwd
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in cwd)
            or not os.path.isabs(cwd)
        ):
            return None
        if os.path.normpath(cwd) != cwd:
            return None
        path = Path(cwd)
        if _is_reparse_or_symlink(path):
            return None
        if os.path.lexists(path):
            try:
                resolved = path.resolve(strict=True)
            except OSError:
                return None
            if str(resolved) != cwd or not path.is_dir():
                return None
        owner = self._workspace_owner(path)
        if owner is None:
            return None
        root = owner[1]
        try:
            relative = path.relative_to(root)
        except ValueError:
            return None
        cursor = root
        if _is_reparse_or_symlink(cursor):
            return None
        for part in relative.parts:
            cursor = cursor / part
            if _is_reparse_or_symlink(cursor):
                return None
        run_id = record.get("run_id")
        session_id = record.get("session_id")
        state = record.get("state")
        if not isinstance(run_id, str) or not run_id:
            return None
        if not isinstance(session_id, str) or not session_id:
            return None
        if not isinstance(state, str) or state not in TERMINAL_STATES:
            return None
        out = dict(record)
        out["workspace_id"] = owner[0]
        return out

    def _authorized_recovery_cwd(self, cwd: Any) -> tuple[str, Path] | None:
        """Revalidate one historical cwd against the current whitelist.

        Mirrors the strict cwd rules used for history restore and ledger reads:
        no normalization drift, no symlink/junction path components, an
        existing directory under a currently registered workspace root.
        """
        if (
            not isinstance(cwd, str)
            or not cwd
            or len(cwd) > 4096
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in cwd)
            or not os.path.isabs(cwd)
        ):
            return None
        if os.path.normpath(cwd) != cwd:
            return None
        path = Path(cwd)
        if _is_reparse_or_symlink(path):
            return None
        try:
            st = os.lstat(path)
        except OSError:
            return None
        if not stat.S_ISDIR(st.st_mode):
            return None
        try:
            resolved = path.resolve(strict=True)
        except OSError:
            return None
        if str(resolved) != cwd:
            return None
        owner = self._workspace_owner(path)
        if owner is None:
            return None
        root = owner[1]
        try:
            relative = path.relative_to(root)
        except ValueError:
            return None
        cursor = root
        if _is_reparse_or_symlink(cursor):
            return None
        for part in relative.parts:
            cursor = cursor / part
            if _is_reparse_or_symlink(cursor):
                return None
        return owner

    def _load_ledger_records(self) -> tuple[list[dict[str, Any]], bool, str | None]:
        """Read authorized ledger records newest-first; never raise."""
        store = self._ledger_store
        if store is None:
            return [], False, self._ledger_error()
        try:
            self._discover_workspace_home()
        except Exception:
            pass
        try:
            raw = store.list_records()
        except Exception as exc:
            self._set_ledger_read_error(exc)
            return [], False, self._ledger_error()
        authorized: list[dict[str, Any]] = []
        for record in raw:
            checked = self._authorized_ledger_record(record)
            if checked is not None:
                authorized.append(checked)
        self._ledger_read_error = None
        return authorized, True, self._ledger_error()

    def _ledger_payload_fields(
        self, error: str | None, *, ledger_retained: int | None = None
    ) -> dict[str, Any]:
        if self._ledger_store is None and error is None:
            return {}
        out: dict[str, Any] = {
            "ledger_enabled": self._ledger_store is not None,
            "ledger_error": error,
        }
        if self._ledger_store is not None:
            out["max_ledger_runs"] = MAX_LEDGER_RUNS
        if ledger_retained is not None:
            out["ledger_retained"] = ledger_retained
        return out

    def _close_ledger(self) -> None:
        store = self._ledger_store
        if store is None:
            return
        try:
            store.close()
        except Exception as exc:
            self._set_ledger_write_error(exc)

    def _release_history_lock_fd(self, fd: int) -> None:
        try:
            if self._history_store is not None:
                self._history_store.release_session_lock(fd)
            else:
                os.close(fd)
        except Exception:
            pass

    def _release_history_lock_for_session(self, session_id: str) -> None:
        fd = self._history_locks.pop(session_id, None)
        if fd is not None:
            self._release_history_lock_fd(fd)

    def _acquire_history_lock_for_new_session(self, session_id: str) -> int | None:
        if self._history_store is None:
            return None
        try:
            fd = self._history_store.try_acquire_session_lock(session_id)
        except HistoryError as exc:
            self._history_runtime_error = one_line(str(exc), 200)
            self._log(f"history session lock unavailable: {exc.__class__.__name__}")
            return None
        if fd is None:
            raise BatonError("session_busy", f"会话 ID 正被其他 MCP 进程占用，禁止抢占: {session_id}")
        return fd

    # ---------------- model / effort discovery ----------------
    def _help_cwd(self) -> str:
        if self.config.roots:
            return str(self.config.roots[0])
        if self.config.workspace_home is not None and self.config.workspace_home_error is None:
            return str(self.config.workspace_home)
        return os.getcwd()

    def _discover_models(self, *, refresh: bool = False) -> dict[str, Any]:
        with self._model_catalog_lock:
            if self._model_catalog is not None and not refresh:
                return dict(self._model_catalog)
            try:
                argv = self.config.help_command()
            except RuntimeError:
                result: dict[str, Any] = {
                    "ok": False,
                    "models": [],
                    "efforts": [],
                    "default_model": None,
                    "default_effort": None,
                    "elapsed_ms": 0,
                    "error": {"code": "backend_unavailable", "message": "后端不可用"},
                }
            else:
                raw = run_help(argv, cwd=self._help_cwd(), timeout_s=self.config.help_timeout_s)
                if raw.get("ok"):
                    models: list[str] = []
                    for item in raw.get("models") or []:
                        if (
                            isinstance(item, str)
                            and len(item) <= 128
                            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}", item)
                            and item not in models
                        ):
                            models.append(item)
                        if len(models) >= 200:
                            break
                    efforts: list[str] = []
                    for item in raw.get("efforts") or []:
                        if (
                            isinstance(item, str)
                            and len(item) <= 32
                            and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", item)
                            and item not in efforts
                        ):
                            efforts.append(item)
                        if len(efforts) >= 50:
                            break
                    help_default_model = raw.get("default_model")
                    if not (
                        isinstance(help_default_model, str)
                        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}", help_default_model)
                    ):
                        help_default_model = None
                    help_default_effort = raw.get("default_effort")
                    if not (
                        isinstance(help_default_effort, str)
                        and re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", help_default_effort)
                    ):
                        help_default_effort = None
                    result = {
                        "ok": True,
                        "models": models,
                        "efforts": efforts,
                        "default_model": help_default_model,
                        "default_effort": help_default_effort,
                        "elapsed_ms": raw.get("elapsed_ms", 0),
                        "help_bytes": raw.get("help_bytes", 0),
                    }
                else:
                    err = raw.get("error") if isinstance(raw.get("error"), dict) else {}
                    result = {
                        "ok": False,
                        "models": [],
                        "efforts": [],
                        "default_model": None,
                        "default_effort": None,
                        "elapsed_ms": raw.get("elapsed_ms", 0),
                        "error": {
                            "code": str(err.get("code") or "model_discovery_failed"),
                            "message": one_line(err.get("message") or "CLI --help 失败", 300),
                        },
                    }
            self._model_catalog = dict(result)
            return dict(result)

    def list_models(self, refresh: Any = False) -> dict[str, Any]:
        if not isinstance(refresh, bool):
            raise BatonError("invalid_params", "refresh 必须是布尔值")
        self._require_ready(need_roots=False)
        catalog = self._discover_models(refresh=refresh)
        if not catalog.get("ok"):
            err = catalog.get("error") if isinstance(catalog.get("error"), dict) else {}
            raise BatonError(
                "model_discovery_failed",
                f"无法从 CLI --help 发现模型: {err.get('message') or '未知错误'}",
            )
        models = list(catalog.get("models") or [])
        efforts = list(catalog.get("efforts") or [])
        default_model = self.config.default_model
        default_effort = self.config.default_effort
        out: dict[str, Any] = {
            "backend": self.config.backend,
            "source": "cli_help",
            "models": models,
            "efforts": efforts,
            "effort_levels": efforts,
            "default_model": default_model,
            "default_effort": default_effort,
            "configured_model": self.config.configured_model,
            "configured_effort": self.config.configured_effort,
            "configured_model_source": self.config.model_source,
            "configured_effort_source": self.config.effort_source,
            "help_ok": True,
            "help_default_model": catalog.get("default_model"),
            "help_default_effort": catalog.get("default_effort"),
            "default_model_available": (default_model in models) if models else None,
            "elapsed_ms": catalog.get("elapsed_ms", 0),
        }
        if not models:
            out["note"] = "CLI --help 未声明模型列表；发送时仅校验 model 格式"
        elif default_model not in models:
            out["note"] = f"默认模型 {default_model} 不在 CLI --help 声明的模型中"
        return out

    @staticmethod
    def _normalize_model_arg(value: Any) -> str | None:
        if value is None:
            return None
        try:
            return validate_model_value(value, field="model")
        except ValueError as exc:
            raise BatonError("invalid_model", str(exc))

    @staticmethod
    def _normalize_effort_arg(value: Any) -> str | None:
        if value is None:
            return None
        try:
            return validate_effort_value(value, field="effort")
        except ValueError as exc:
            raise BatonError("invalid_effort", str(exc))

    def _check_config_conflict(self, model: str | None, effort: str | None) -> None:
        if model is not None and self.config.configured_model is not None and model != self.config.configured_model:
            raise BatonError(
                "model_config_conflict",
                f"显式配置模型为 {self.config.configured_model}（来源 {self.config.model_source}），"
                f"与请求 model={model} 冲突；请修改显式配置或省略该参数",
            )
        if effort is not None and self.config.configured_effort is not None and effort != self.config.configured_effort:
            raise BatonError(
                "effort_config_conflict",
                f"显式配置强度为 {self.config.configured_effort}（来源 {self.config.effort_source}），"
                f"与请求 effort={effort} 冲突；请修改显式配置或省略该参数",
            )

    def _validate_selection(self, model: str, effort: str | None) -> None:
        catalog = self._discover_models(refresh=False)
        if not catalog.get("ok"):
            err = catalog.get("error") if isinstance(catalog.get("error"), dict) else {}
            raise BatonError(
                "model_discovery_failed",
                f"无法校验模型（CLI --help 发现失败）: {err.get('message') or '未知错误'}",
            )
        models = list(catalog.get("models") or [])
        if models and model not in models:
            raise BatonError(
                "model_unavailable",
                f"模型不可用: {model}（CLI --help 可用模型: {', '.join(models[:30])}）",
            )
        efforts = list(catalog.get("efforts") or [])
        if effort is not None and efforts and effort not in efforts:
            raise BatonError(
                "effort_unavailable",
                f"强度档位不可用: {effort}（CLI --help 可用档位: {', '.join(efforts[:30])}）",
            )

    def _resolve_new_selection(self, model_arg: str | None, effort_arg: str | None) -> tuple[str, str | None]:
        model = model_arg if model_arg is not None else self.config.default_model
        effort = effort_arg if effort_arg is not None else self.config.default_effort
        self._validate_selection(model, effort)
        return model, effort

    def _workspace_home_path(self) -> Path:
        if self.config.workspace_home_error:
            raise BatonError("workspace_home_unavailable", self.config.workspace_home_error)
        home = self.config.workspace_home
        if home is None:
            raise BatonError("workspace_home_not_configured", "CB_BATON_WORKSPACE_HOME 未配置")
        try:
            st = os.lstat(home)
        except OSError:
            raise BatonError("workspace_home_invalid", "CB_BATON_WORKSPACE_HOME 已不存在或不可访问")
        if _is_reparse_or_symlink(home) or not stat.S_ISDIR(st.st_mode):
            raise BatonError("workspace_home_invalid", "CB_BATON_WORKSPACE_HOME 不是普通目录")
        return home

    def _register_workspace_locked(self, root: Path, name: str | None = None) -> str:
        wid = _workspace_id_for(root)
        existing = self._workspaces.get(wid, {})
        default_name = name or root.name or str(root)
        self._workspaces[wid] = {
            "workspace_id": wid,
            "name": default_name,
            "path": str(root),
            "title": existing.get("title") or default_name,
        }
        self._workspace_roots[wid] = root
        return wid

    def _discover_workspace_home(self) -> None:
        if self.config.workspace_home is None or self.config.workspace_home_error:
            return
        try:
            home = self._workspace_home_path()
            with os.scandir(home) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name)
        except (BatonError, OSError):
            return
        with self._workspace_lock:
            try:
                home = self._workspace_home_path()
            except BatonError:
                return
            for entry in entries:
                name = entry.name
                if name.startswith("."):
                    continue
                try:
                    _validate_workspace_name(name)
                except BatonError:
                    continue
                path = home / name
                if _is_reparse_or_symlink(path):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISDIR(st.st_mode) or _is_hidden_entry(st):
                    continue
                try:
                    resolved = path.resolve(strict=True)
                except OSError:
                    continue
                if resolved.parent != home:
                    continue
                self._register_workspace_locked(resolved, name)

    def _path_in_static_roots(self, resolved: Path) -> bool:
        for root in self.config.roots:
            if resolved == root or root in resolved.parents:
                return True
        return False

    def _assert_in_roots(self, resolved: Path) -> None:
        if self._path_in_static_roots(resolved):
            return
        with self._workspace_lock:
            for root in self._workspace_roots.values():
                if resolved == root or root in resolved.parents:
                    return
        raise BatonError("root_not_allowed", f"cwd 不在工作区白名单内: {resolved}")

    def _validate_dynamic_managed_path(self, raw_path: Path, resolved: Path, *, register: bool) -> bool:
        home = self.config.workspace_home
        if home is None or self.config.workspace_home_error:
            return False
        try:
            home = self._workspace_home_path()
        except BatonError:
            return False
        if resolved == home or home not in resolved.parents:
            return False
        raw_abs = Path(os.path.abspath(str(raw_path)))
        if raw_abs == home:
            return False
        if home in raw_abs.parents:
            cursor = home
            for part in raw_abs.relative_to(home).parts:
                cursor = cursor / part
                if _is_reparse_or_symlink(cursor):
                    return False
        cursor = home
        for part in resolved.relative_to(home).parts:
            cursor = cursor / part
            if _is_reparse_or_symlink(cursor):
                return False
        rel_parts = resolved.relative_to(home).parts
        try:
            _validate_workspace_name(rel_parts[0])
        except BatonError:
            return False
        top = home / rel_parts[0]
        try:
            st = os.lstat(top)
            top_resolved = top.resolve(strict=True)
        except OSError:
            return False
        if _is_reparse_or_symlink(top) or not stat.S_ISDIR(st.st_mode) or _is_hidden_entry(st):
            return False
        if top_resolved.parent != home:
            return False
        if resolved != top_resolved and top_resolved not in resolved.parents:
            return False
        if register:
            with self._workspace_lock:
                self._register_workspace_locked(top_resolved, top_resolved.name)
        return True

    def _resolve_cwd(self, cwd: Any) -> str:
        static_ok = self.config.roots_error is None
        home_ok = self.config.workspace_home is not None and self.config.workspace_home_error is None
        if not static_ok and not home_ok:
            raise BatonError(
                "roots_not_configured",
                self.config.roots_error or self.config.workspace_home_error or "未配置工作区白名单",
            )
        if cwd is None:
            if len(self.config.roots) == 1:
                resolved = self.config.roots[0]
                if self._path_in_static_roots(resolved):
                    return str(resolved)
            raise BatonError("cwd_required", "必须显式提供 cwd（未配置单一静态根）")
        if not isinstance(cwd, str) or not cwd.strip():
            raise BatonError("cwd_must_be_absolute", "cwd 必须是非空绝对路径")
        if "\x00" in cwd:
            raise BatonError("cwd_invalid", "cwd 含非法字符")
        p = Path(cwd)
        if not p.is_absolute():
            raise BatonError("cwd_must_be_absolute", "cwd 必须是绝对路径（不接受相对路径）")
        try:
            if not p.is_dir():
                raise BatonError("cwd_not_directory", f"cwd 不存在或不是目录: {cwd}")
            resolved = p.resolve(strict=True)
        except BatonError:
            raise
        except OSError as exc:
            raise BatonError("cwd_invalid", f"无法解析 cwd: {one_line(str(exc), 160)}")
        if self._path_in_static_roots(resolved):
            return str(resolved)
        if self._validate_dynamic_managed_path(p, resolved, register=True):
            return str(resolved)
        raise BatonError("root_not_allowed", f"cwd 不在工作区白名单内: {resolved}")

    def _check_expected_cwd(self, expected_key: str | None, actual_cwd: str) -> None:
        efficiency.assert_expected_cwd(expected_key, actual_cwd)

    def _find_duplicate_run_locked(self, cwd: str, text: str) -> Run | None:
        key = efficiency.task_key(text)
        if not key:
            return None
        cwd_key = efficiency.path_match_key(cwd)
        for run in self._runs.values():
            if run.state in TERMINAL_STATES:
                continue
            if efficiency.path_match_key(run.session.cwd) != cwd_key:
                continue
            if efficiency.task_key(run.prompt_text) == key:
                return run
        return None

    def _check_duplicate_task_locked(self, cwd: str, text: str) -> None:
        existing = self._find_duplicate_run_locked(cwd, text)
        if existing is not None:
            raise BatonError(
                "duplicate_task",
                efficiency.duplicate_task_message(
                    existing.run_id, existing.session.session_id, existing.state
                ),
            )

    def _check_duplicate_for_project(self, cwd: str, text: str) -> None:
        with self.lock:
            self._check_duplicate_task_locked(cwd, text)

    def _ensure_workspace_by_name(self, name: Any, *, create: bool) -> tuple[str, str, bool]:
        name = _validate_workspace_name(name)
        with self._workspace_lock:
            home = self._workspace_home_path()
            candidate = home / name
            try:
                st = os.lstat(candidate)
                created = False
            except FileNotFoundError:
                if not create:
                    raise BatonError("workspace_not_found", f"工作区不存在: {name}")
                try:
                    os.mkdir(candidate)
                    created = True
                except FileExistsError:
                    created = False
                except OSError as exc:
                    raise BatonError(
                        "workspace_create_failed",
                        f"无法创建工作区: {one_line(str(exc), 120)}",
                    )
                try:
                    st = os.lstat(candidate)
                except OSError as exc:
                    raise BatonError(
                        "workspace_create_failed",
                        f"无法读取工作区: {one_line(str(exc), 120)}",
                    )
            except OSError as exc:
                raise BatonError(
                    "workspace_path_invalid", f"无法读取工作区路径: {one_line(str(exc), 120)}"
                )
            if _is_reparse_or_symlink(candidate):
                raise BatonError("workspace_path_invalid", "工作区不能是符号链接或 junction")
            if not stat.S_ISDIR(st.st_mode) or _is_hidden_entry(st):
                raise BatonError("workspace_path_invalid", "工作区必须是直接普通非隐藏子目录")
            try:
                resolved = candidate.resolve(strict=True)
            except OSError as exc:
                raise BatonError(
                    "workspace_path_invalid", f"工作区路径无效: {one_line(str(exc), 120)}"
                )
            if resolved.parent != home:
                raise BatonError("workspace_path_invalid", "工作区越出 workspace home")
            try:
                _validate_workspace_name(resolved.name)
            except BatonError:
                raise BatonError("workspace_path_invalid", "工作区名称无效")
            wid = self._register_workspace_locked(resolved, resolved.name)
            return wid, str(resolved), created

    def create_workspace(self, name: Any) -> dict[str, Any]:
        if self.config.errors:
            raise BatonError("invalid_configuration", "; ".join(self.config.errors))
        wid, path, created = self._ensure_workspace_by_name(name, create=True)
        return {"created": created, "workspace_id": wid, "path": path}

    def _task_to_text(self, task: Any) -> str:
        if not isinstance(task, str) or not task.strip():
            raise BatonError("invalid_task", "task/message 必须是非空字符串")
        if len(task) > self.config.max_task_chars:
            raise BatonError("task_too_large", f"task/message 超过 {self.config.max_task_chars} 字符上限")
        return task

    @staticmethod
    def _map_acp_exception(stage: str, exc: BaseException) -> BatonError:
        if isinstance(exc, BatonError):
            if isinstance(exc, AcpTimeout):
                return BatonError("acp_timeout", f"{stage}: {exc.message}")
            if isinstance(exc, AcpRpcError):
                msg = one_line(exc.message, 400)
                low = msg.lower()
                auth_hit = bool(
                    re.search(r"\bauth(?:entication|orization)?\b", low)
                    or any(
                        word in low
                        for word in (
                            "auth required",
                            "authentication",
                            "unauthorized",
                            "unauthenticated",
                            "login",
                            "log in",
                            "logged in",
                            "sign in",
                            "signin",
                            "credential",
                            "api key",
                            "api_key",
                            "401",
                            "登录",
                            "未登录",
                            "认证",
                            "鉴权",
                            "令牌",
                            "凭证",
                        )
                    )
                )
                if auth_hit:
                    return BatonError(
                        "authentication_required",
                        f"{stage}: {msg}（本服务不执行登录；请先用官方 CLI 自行登录）",
                    )
                model_hit = ("model" in low or "模型" in msg) and any(
                    word in low
                    for word in (
                        "not found",
                        "unknown",
                        "unavailable",
                        "not available",
                        "unsupported",
                        "invalid",
                        "does not exist",
                        "not exist",
                        "not supported",
                        "not allowed",
                        "no such",
                        "不可用",
                        "不存在",
                        "不支持",
                        "无效",
                        "没有",
                    )
                )
                if model_hit:
                    return BatonError(
                        "model_unavailable",
                        f"{stage}: {msg}（请用 cb_list_models 查看 CLI --help 声明的可用模型）",
                    )
                return BatonError("acp_error", f"{stage}: {msg}")
            return exc
        return BatonError("internal_error", f"{stage}: {one_line(str(exc), 200)}")

    def _spawn(
        self, cwd: str, *, model: str, effort: str | None, team: bool = False
    ) -> AcpProcess:
        if self.config.backend is None:
            self._require_ready(need_roots=False)
        argv, env_extra = self.config.spawn_command(
            self._ensure_mock_dir() if self.config.backend == "mock" else "",
            model=model,
            effort=effort,
            team=team,
        )
        acp = AcpProcess(
            argv,
            cwd=cwd,
            env_extra=env_extra,
            max_line_bytes=self.config.max_line_bytes,
            kill_grace_s=self.config.kill_grace_s,
            debug=self.config.debug,
            on_request=self._on_request,
            on_notification=self._on_notification,
            on_closed=self._on_acp_closed,
        )
        acp.start()
        try:
            init = acp.initialize(self.config.init_timeout_s)
        except Exception as exc:
            acp.close(self.config.kill_grace_s)
            raise self._map_acp_exception("initialize", exc)
        acp.init_result = init  # diagnostic only; no prompt is sent here
        return acp

    @staticmethod
    def _load_supported(init: dict[str, Any]) -> bool:
        caps = init.get("agentCapabilities")
        if not isinstance(caps, dict):
            return False
        return caps.get("loadSession") is True

    def _workspace_owner(self, path: Path) -> tuple[str, Path] | None:
        best: tuple[str, Path] | None = None
        with self._workspace_lock:
            for wid, root in self._workspace_roots.items():
                if path == root or root in path.parents:
                    if best is None or len(root.parts) > len(best[1].parts):
                        best = (wid, root)
        return best

    def _workspace_by_id(self, workspace_id: Any) -> tuple[str, Path]:
        if not isinstance(workspace_id, str) or not workspace_id:
            raise BatonError("invalid_params", "workspace_id 必须是非空字符串")
        self._discover_workspace_home()
        with self._workspace_lock:
            root = self._workspace_roots.get(workspace_id)
        if root is None:
            raise BatonError("workspace_not_found", f"未找到 workspace_id: {workspace_id}")
        return workspace_id, root

    def list_workspaces(self) -> dict[str, Any]:
        self._discover_workspace_home()
        persisted_titles, titles_error = self._read_workspace_title_records()
        with self._workspace_lock:
            rows: list[dict[str, Any]] = []
            for wid, item in self._workspaces.items():
                row = dict(item)
                path = row.get("path")
                pending = self._pending_workspace_titles.get(wid)
                if pending is not None and row.get("title") == pending:
                    rows.append(row)
                    continue
                if isinstance(path, str) and path in persisted_titles:
                    if self._authorized_recovery_cwd(path) is not None:
                        row["title"] = persisted_titles[path]
                rows.append(row)
        out: dict[str, Any] = {
            "workspaces": rows,
            "titles_enabled": self._titles_store is not None,
        }
        if titles_error is None and self._titles_runtime_error:
            titles_error = self._titles_runtime_error
        if titles_error:
            out["titles_error"] = titles_error
        return out

    def list_sessions(
        self,
        workspace_id: Any = None,
        cwd: Any = None,
        limit: Any = None,
        include_history: Any = False,
        query: Any = None,
    ) -> dict[str, Any]:
        if not isinstance(include_history, bool):
            raise BatonError("invalid_params", "include_history 必须是布尔值")
        needle: str | None = None
        if query is not None:
            if not isinstance(query, str):
                raise BatonError("invalid_params", "query 必须是字符串")
            needle = query.strip().casefold() or None
        ws_id: str | None = None
        if workspace_id is not None:
            ws_id, _ = self._workspace_by_id(workspace_id)
        resolved_cwd: str | None = None
        if cwd is not None:
            resolved_cwd = self._resolve_cwd(cwd)
            if ws_id is not None:
                owner = self._workspace_owner(Path(resolved_cwd))
                if owner is None or owner[0] != ws_id:
                    raise BatonError(
                        "workspace_cwd_mismatch", "cwd 不在指定 workspace_id 对应的根目录内"
                    )
        if limit is None:
            lim = 50
        else:
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 200:
                raise BatonError("invalid_params", "limit 必须是 1..200 的整数")
            lim = limit
        persisted_session_titles, titles_error = self._read_session_title_records()
        with self.lock:
            rows: list[tuple[float, int, dict[str, Any], Session]] = []
            for session in self._sessions.values():
                if ws_id is not None and session.workspace_id != ws_id:
                    continue
                if resolved_cwd is not None and session.cwd != resolved_cwd:
                    continue
                active = session.active_run
                if active is not None and active.state in TERMINAL_STATES:
                    active = None
                last = active
                if last is None and session.last_run_id is not None:
                    last = self._runs.get(session.last_run_id)
                effective_title = session.title
                if effective_title is None:
                    effective_title = self._authorized_persisted_session_title(
                        session.session_id, session.cwd, persisted_session_titles
                    )
                    if effective_title is not None:
                        session.title = effective_title
                row: dict[str, Any] = {
                    "session_id": session.session_id,
                    "workspace_id": session.workspace_id,
                    "cwd": session.cwd,
                    "title": effective_title,
                    "busy": active is not None or session.setup_lock.locked(),
                    "active_run_id": active.run_id if active is not None else None,
                    "last_run_id": last.run_id if last is not None else None,
                    "last_run_state": last.state if last is not None else None,
                }
                if needle is not None:
                    haystack = " ".join(
                        [effective_title or "", session.cwd, session.session_id]
                    ).casefold()
                    if needle not in haystack:
                        continue
                rows.append((session.last_used, session.seq, row, session))
            rows.sort(key=lambda item: (item[0], item[1]), reverse=True)
            memory_rows = [(row, session) for _, _, row, session in rows[:lim]]
        if not include_history:
            out: dict[str, Any] = {
                "sessions": [row for row, _session in memory_rows],
                "titles_enabled": self._titles_store is not None,
            }
            if titles_error is None and self._titles_runtime_error:
                titles_error = self._titles_runtime_error
            if titles_error:
                out["titles_error"] = titles_error
            return out

        memory_out: list[dict[str, Any]] = []
        memory_sids: set[str] = set()
        for row, session in memory_rows:
            memory_sids.add(session.session_id)
            augmented = dict(row)
            augmented.update(
                {
                    "model": session.model,
                    "effort": session.effort,
                    "last_state": session.last_state,
                    "in_memory": True,
                    "historical": False,
                    "source": "memory",
                }
            )
            memory_out.append(augmented)

        history_error = self.config.history_error
        history_entries: list[dict[str, Any]] = []
        if self._history_store is not None:
            try:
                history_entries = self._history_store.list_entries()
            except HistoryError as exc:
                history_error = one_line(str(exc), 200)
            except Exception as exc:  # pragma: no cover - defensive
                history_error = one_line(f"历史读取失败: {exc.__class__.__name__}", 200)
        elif self._history_runtime_error:
            history_error = history_error or self._history_runtime_error
        if history_error is None and self._history_runtime_error:
            history_error = self._history_runtime_error

        history_out: list[dict[str, Any]] = []
        for entry in history_entries:
            owner = self._workspace_owner(Path(entry["cwd"]))
            entry_ws = owner[0] if owner is not None else None
            persisted_title = self._authorized_persisted_session_title(
                entry["session_id"], entry["cwd"], persisted_session_titles
            )
            if ws_id is not None and entry_ws != ws_id:
                continue
            if resolved_cwd is not None and entry["cwd"] != resolved_cwd:
                continue
            if needle is not None:
                haystack = " ".join(
                    [entry["cwd"], entry["session_id"], persisted_title or ""]
                ).casefold()
                if needle not in haystack:
                    continue
            in_memory = entry["session_id"] in memory_sids
            history_busy = False
            if not in_memory and self._history_store is not None:
                try:
                    probe_fd = self._history_store.try_acquire_session_lock(entry["session_id"])
                except HistoryError:
                    probe_fd = None
                else:
                    if probe_fd is None:
                        history_busy = True
                    else:
                        self._history_store.release_session_lock(probe_fd)
            history_out.append(
                {
                    "session_id": entry["session_id"],
                    "workspace_id": entry_ws,
                    "cwd": entry["cwd"],
                    "title": persisted_title,
                    "model": entry["model"],
                    "effort": entry["effort"],
                    "last_state": entry["last_state"],
                    "last_run_state": entry["last_state"],
                    "busy": history_busy,
                    "active_run_id": None,
                    "last_run_id": None,
                    "in_memory": in_memory,
                    "historical": True,
                    "source": "history",
                }
            )

        union = list(memory_out)
        for row in history_out:
            if row["session_id"] not in memory_sids:
                union.append(row)
        out: dict[str, Any] = {
            "sessions": union[:lim],
            "history": history_out[:lim],
            "history_enabled": self._history_store is not None,
            "titles_enabled": self._titles_store is not None,
        }
        if self.config.history_dir is not None:
            out["history_dir"] = str(self.config.history_dir)
        if history_error:
            out["history_error"] = history_error
        if titles_error is None and self._titles_runtime_error:
            titles_error = self._titles_runtime_error
        if titles_error:
            out["titles_error"] = titles_error
        return out

    def recovery_report(
        self, session_id: Any = None, limit: Any = None
    ) -> dict[str, Any]:
        """Read-only discovery of unfinished historical sessions.

        Only metadata from sessions.json is read: no ACP call, no session
        restore, no prompt/approval/answer, no transcript write.  Every entry
        is filtered through the current cwd whitelist before any details are
        returned, and lock probes never create or modify lock files.
        """
        sid_filter, lim = recovery.validate_recovery_args(session_id, limit)
        try:
            self._discover_workspace_home()
        except Exception:
            pass
        category_counts = {key: 0 for key in recovery.CATEGORY_ORDER}
        out: dict[str, Any] = {
            "read_only": True,
            "auto_resume": False,
            "scope": "current_authorized_cwds",
            "filters": {"session_filtered": sid_filter is not None, "limit": lim},
            "history_enabled": self._history_store is not None,
            "sessions": [],
            "summary": {},
            "counts": {
                "history_entries": 0,
                "skipped_terminal": 0,
                "skipped_unauthorized": 0,
            },
            "total_matched": 0,
            "returned": 0,
            "guidance": recovery.guidance(),
        }
        store = self._history_store
        if store is None:
            err = self.config.history_error or self._history_runtime_error
            if err:
                out["history_error"] = one_line(err, 200)
            out["summary"] = {**category_counts, "matched": 0, "returned": 0}
            return out
        try:
            entries = store.list_entries()
        except HistoryError as exc:
            out["history_error"] = one_line(str(exc), 200)
            out["summary"] = {**category_counts, "matched": 0, "returned": 0}
            return out
        except Exception as exc:  # pragma: no cover - defensive
            out["history_error"] = one_line(
                f"历史读取失败: {exc.__class__.__name__}", 200
            )
            out["summary"] = {**category_counts, "matched": 0, "returned": 0}
            return out
        out["counts"]["history_entries"] = len(entries)
        with self.lock:
            local_active: dict[str, bool] = {}
            for session in self._sessions.values():
                active = session.active_run
                active_now = active is not None and active.state not in TERMINAL_STATES
                local_active[session.session_id] = bool(
                    active_now or session.queue or session.setup_lock.locked()
                )
            local_locks = set(self._history_locks)

        matched: list[dict[str, Any]] = []
        for entry in entries:
            if sid_filter is not None and entry["session_id"] != sid_filter:
                continue
            last_state = entry["last_state"]
            if last_state in TERMINAL_STATES:
                out["counts"]["skipped_terminal"] += 1
                continue
            owner = self._authorized_recovery_cwd(entry["cwd"])
            if owner is None:
                # Unauthorized or currently unverifiable cwd: drop all details.
                out["counts"]["skipped_unauthorized"] += 1
                continue
            sid = entry["session_id"]
            in_memory = sid in local_active
            active_here = bool(local_active.get(sid, False))
            local_lock_held = sid in local_locks
            if in_memory or local_lock_held:
                lock_probe = "unknown"
            else:
                lock_probe = recovery.probe_session_lock(store, sid)
            category, reason = recovery.classify_recovery_entry(
                last_state,
                in_memory=in_memory,
                local_active=active_here,
                local_lock_held=local_lock_held,
                lock_probe=lock_probe,
            )
            category_counts[category] += 1
            matched.append(
                {
                    "session_id": sid,
                    "cwd": entry["cwd"],
                    "workspace_id": owner[0],
                    "model": entry["model"],
                    "effort": entry["effort"],
                    "last_state": last_state,
                    "category": category,
                    "category_label": recovery.CATEGORY_LABELS[category],
                    "reason": reason,
                    "summary": recovery.summarize_recovery(
                        last_state, category, reason
                    ),
                    "suggestion": recovery.suggestion_for(category, last_state),
                    "resume": {
                        "via": "cb_send",
                        "session_id": sid,
                        "expected_cwd": entry["cwd"],
                        "explicit_only": True,
                        "verify_side_effects_first": True,
                    } if category == recovery.SUSPECTED_INTERRUPTED else None,
                }
            )
        out["total_matched"] = len(matched)
        out["returned"] = min(len(matched), lim)
        out["sessions"] = matched[:lim]
        out["summary"] = {
            **category_counts,
            "matched": len(matched),
            "returned": out["returned"],
        }
        return out

    def _create_new_session(
        self, cwd: str, *, model: str, effort: str | None, team: bool = False
    ) -> Session:
        owner = self._workspace_owner(Path(cwd))
        if owner is None:
            raise BatonError("root_not_allowed", f"cwd 不在白名单内: {cwd}")
        workspace_id = owner[0]
        # Capacity check is best-effort; registration re-checks under the lock.
        with self.lock:
            if self._shutting_down:
                raise BatonError("shutting_down", "服务正在关闭")
            if len(self._sessions) >= MAX_SESSIONS:
                raise BatonError("too_many_sessions", f"会话数达到上限 {MAX_SESSIONS}")
        acp = self._spawn(cwd, model=model, effort=effort, team=team)
        registered = False
        session: Session | None = None
        lock_held = False
        history_lock_fd: int | None = None
        try:
            try:
                result = acp.request(
                    "session/new", {"cwd": cwd, "mcpServers": []}, self.config.session_timeout_s
                )
            except Exception as exc:
                raise self._map_acp_exception("session/new", exc)
            if not isinstance(result, dict) or not isinstance(result.get("sessionId"), str) or not result["sessionId"]:
                raise BatonError("acp_protocol_error", "session/new 响应缺少 sessionId")
            session_id = result["sessionId"]
            history_lock_fd = self._acquire_history_lock_for_new_session(session_id)
            init = getattr(acp, "init_result", {}) or {}
            session = Session(
                session_id=session_id,
                cwd=cwd,
                backend=self.config.backend or "unknown",
                acp=acp,
                load_supported=self._load_supported(init),
                workspace_id=workspace_id,
                seq=0,
                model=model,
                effort=effort,
                team=team,
            )
            session.setup_lock.acquire()
            lock_held = True
            with self.lock:
                if self._shutting_down:
                    raise BatonError("shutting_down", "服务正在关闭")
                if session_id in self._sessions:
                    raise BatonError("session_id_collision", "ACP 返回了重复的 sessionId")
                session.seq = self._next_session_seq
                self._next_session_seq += 1
                self._sessions[session_id] = session
                self._acp_sessions[acp] = session
                if history_lock_fd is not None:
                    self._history_locks[session_id] = history_lock_fd
                    history_lock_fd = None
                registered = True
                self._prune_locked()
            lock_held = False  # caller owns the held setup_lock until the run starts
            return session
        finally:
            if not registered:
                if lock_held and session is not None:
                    session.setup_lock.release()
                if history_lock_fd is not None:
                    self._release_history_lock_fd(history_lock_fd)
                acp.close(self.config.kill_grace_s)

    def _resume_session(self, session: Session) -> None:
        if not session.load_supported:
            raise BatonError(
                "session_resume_unsupported",
                "ACP 后端未声明 loadSession，无法在子进程关闭后继续该会话；请新建会话",
            )
        acp = self._spawn(
            session.cwd,
            model=session.model,
            effort=session.effort,
            team=session.team,
        )
        registered = False
        try:
            try:
                acp.request(
                    "session/load",
                    {"sessionId": session.session_id, "cwd": session.cwd, "mcpServers": []},
                    self.config.session_timeout_s,
                )
            except Exception as exc:
                raise self._map_acp_exception("session/load", exc)
            with self.lock:
                if self._shutting_down:
                    raise BatonError("shutting_down", "服务正在关闭")
                session.acp = acp
                self._acp_sessions[acp] = session
                registered = True
                session.last_used = time.monotonic()
                if session.active_run is None or session.active_run.state in TERMINAL_STATES:
                    session.idle_since = time.monotonic()
        finally:
            if not registered:
                acp.close(self.config.kill_grace_s)

    def _restore_history_session(
        self,
        session_id: str,
        *,
        cwd_arg: Any,
        ws_id: str | None,
        model_arg: str | None,
        effort_arg: str | None,
        team_arg: bool | None = None,
    ) -> Session | None:
        """Restore one explicitly named historical session through session/load.

        Never called for automatic workspace reuse.  No prompt is sent here and
        no previous task is replayed; the caller still has to start a run with
        the current explicit task.
        """
        if self._history_store is None:
            if self.config.history_error is not None:
                raise BatonError("history_unavailable", f"历史目录不可用: {self.config.history_error}")
            return None
        try:
            entry = self._history_store.get(session_id)
        except HistoryError as exc:
            raise BatonError("history_unavailable", f"无法读取历史会话: {one_line(str(exc), 200)}")
        if entry is None:
            return None
        stored_cwd = entry["cwd"]
        try:
            resolved = self._resolve_cwd(stored_cwd)
        except BatonError as exc:
            raise BatonError(
                exc.code,
                f"无法恢复历史会话（原 cwd 不在当前白名单或已不可用）: {exc.message}",
            )
        if resolved != stored_cwd:
            raise BatonError(
                "root_not_allowed",
                f"无法恢复历史会话：原 cwd 解析结果已变化或不在白名单内: {stored_cwd}",
            )
        if cwd_arg is not None:
            requested_cwd = self._resolve_cwd(cwd_arg)
            if requested_cwd != stored_cwd:
                raise BatonError("session_cwd_mismatch", "继续历史会话时 cwd 必须与原会话一致")
        owner = self._workspace_owner(Path(stored_cwd))
        if owner is None:
            raise BatonError(
                "root_not_allowed",
                f"无法恢复历史会话：cwd 不在当前工作区白名单内: {stored_cwd}",
            )
        if ws_id is not None and owner[0] != ws_id:
            raise BatonError("workspace_session_mismatch", "历史 session_id 不属于指定 workspace_id")
        effective_model = model_arg if model_arg is not None else entry["model"]
        effective_effort = effort_arg if effort_arg is not None else entry["effort"]
        effective_team = bool(team_arg) if team_arg is not None else False
        self._validate_selection(effective_model, effective_effort)
        if model_arg is not None and model_arg != entry["model"]:
            raise BatonError(
                "session_model_mismatch",
                f"历史会话已固定模型为 {entry['model']}，与请求 model={model_arg} 冲突；"
                "不会复用错误模型，请新建会话或使用相同 model",
            )
        if effort_arg is not None and effort_arg != entry["effort"]:
            current_effort = entry["effort"] if entry["effort"] is not None else "默认(未设置)"
            raise BatonError(
                "session_effort_mismatch",
                f"历史会话已固定强度为 {current_effort}，与请求 effort={effort_arg} 冲突；"
                "不会复用错误强度，请新建会话或使用相同 effort",
            )
        if self.config.configured_model is not None and entry["model"] != self.config.configured_model:
            raise BatonError(
                "model_config_conflict",
                f"显式配置模型为 {self.config.configured_model}（来源 {self.config.model_source}），"
                f"与历史会话模型 {entry['model']} 冲突，拒绝恢复",
            )
        if self.config.configured_effort is not None and entry["effort"] != self.config.configured_effort:
            raise BatonError(
                "effort_config_conflict",
                f"显式配置强度为 {self.config.configured_effort}（来源 {self.config.effort_source}），"
                f"与历史会话强度 {entry['effort']} 冲突，拒绝恢复",
            )

        try:
            history_lock_fd = self._history_store.try_acquire_session_lock(session_id)
        except HistoryError as exc:
            raise BatonError("history_unavailable", f"无法锁定历史会话: {one_line(str(exc), 200)}")
        if history_lock_fd is None:
            raise BatonError(
                "session_busy",
                f"历史会话正在被其他 MCP 进程使用，禁止抢占: {session_id}",
            )

        acp: AcpProcess | None = None
        registered = False
        session: Session | None = None
        try:
            acp = self._spawn(
                stored_cwd,
                model=effective_model,
                effort=effective_effort,
                team=effective_team,
            )
            init = getattr(acp, "init_result", {}) or {}
            if not self._load_supported(init):
                raise BatonError(
                    "session_resume_unsupported",
                    "ACP 后端未声明 loadSession，无法恢复历史会话；请新建会话",
                )
            try:
                acp.request(
                    "session/load",
                    {"sessionId": session_id, "cwd": stored_cwd, "mcpServers": []},
                    self.config.session_timeout_s,
                )
            except Exception as exc:
                mapped = self._map_acp_exception("session/load", exc)
                raise BatonError(mapped.code, f"恢复历史会话失败: {mapped.message}")
            session = Session(
                session_id=session_id,
                cwd=stored_cwd,
                backend=self.config.backend or "unknown",
                acp=acp,
                load_supported=True,
                workspace_id=owner[0],
                seq=0,
                model=effective_model,
                effort=effective_effort,
                last_state=entry["last_state"],
                team=effective_team,
            )
            session.title = self._restore_persisted_session_title(
                session_id, stored_cwd
            )
            session.setup_lock.acquire()
            lock_held = True
            try:
                with self.lock:
                    if self._shutting_down:
                        raise BatonError("shutting_down", "服务正在关闭")
                    if session_id in self._sessions:
                        raise BatonError("session_busy", f"会话正在运行或被占用: {session_id}")
                    session.seq = self._next_session_seq
                    self._next_session_seq += 1
                    self._sessions[session_id] = session
                    self._acp_sessions[acp] = session
                    self._history_locks[session_id] = history_lock_fd
                    registered = True
                    session.last_used = time.monotonic()
                    session.idle_since = time.monotonic()
                    self._prune_locked()
            except Exception:
                if lock_held:
                    session.setup_lock.release()
                    lock_held = False
                raise
            lock_held = False  # caller owns setup_lock until the run starts
            return session
        finally:
            if not registered:
                if session is not None and lock_held:
                    session.setup_lock.release()
                if acp is not None:
                    acp.close(self.config.kill_grace_s)
                self._release_history_lock_fd(history_lock_fd)

    # ---------------- ACP callbacks ----------------
    def _on_notification(self, acp: AcpProcess, method: str, params: dict[str, Any]) -> None:
        if method != "session/update" and method != "session/end":
            return
        if method == "session/end":
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        with self.lock:
            session = self._acp_sessions.get(acp)
            if session is None:
                return
            if params.get("sessionId") != session.session_id:
                return
            run = session.active_run
            if run is None or run.state in TERMINAL_STATES:
                return
            run.apply_update(update, params)

    def _approval_data(
        self, session: Session, merged: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Validate complete bounded data independently of the display cap."""
        tool_call_id, reason = _safe_display_reason(merged.get("toolCallId"), 120)
        if tool_call_id is None:
            return None, reason or "details_missing"
        operation: str | None = None
        for field, limit in (
            ("title", MAX_APPROVAL_TITLE_CHARS),
            ("name", 120),
            ("_metaToolName", 120),
        ):
            if field not in merged or merged.get(field) is None:
                continue
            raw_value = merged.get(field)
            if isinstance(raw_value, str) and not raw_value.strip():
                continue
            safe, reason = _safe_display_reason(raw_value, limit)
            if safe is None:
                return None, reason or "details_invalid"
            operation = safe
            break
        if operation is None:
            return None, "details_missing"
        if merged.get("_rawInputConflict") is True:
            return None, "details_conflict"
        if (
            merged.get("_rawInputPlaceholder") is True
            or merged.get("_rawInputStreaming") is True
        ):
            return None, "details_incomplete"
        if merged.get("_rawInputTooLarge") is True:
            return None, "details_too_long"
        if merged.get("_rawInputInvalid") is True:
            return None, "details_invalid"
        if "rawInput" not in merged or merged.get("rawInput") is None:
            return None, "details_missing"
        raw_input = merged.get("rawInput")
        if not isinstance(raw_input, (dict, list, str)):
            return None, "details_invalid"
        if isinstance(raw_input, str):
            if not raw_input.strip():
                return None, "details_missing"
        elif not raw_input:
            return None, "details_missing"
        raw_bytes = _canonical_raw_bytes(raw_input)
        if raw_bytes is None:
            return None, "details_invalid"
        if len(raw_bytes) > MAX_APPROVAL_RAW_BYTES:
            return None, "details_too_long"
        try:
            raw_input = json.loads(raw_bytes.decode("utf-8"))
        except (TypeError, ValueError, UnicodeError, RecursionError):
            return None, "details_invalid"

        location_target: str | None = None
        locations = merged.get("locations")
        if isinstance(locations, list):
            for loc in locations:
                if isinstance(loc, dict) and isinstance(loc.get("path"), str) and loc["path"].strip():
                    location_target = loc["path"]
                    break
        raw_target: str | None = None
        if isinstance(raw_input, dict):
            for key in _TARGET_KEYS:
                if key not in raw_input:
                    continue
                candidate = raw_input[key]
                if isinstance(candidate, str) and candidate.strip():
                    raw_target = candidate
                    break
                if candidate is not None and not isinstance(candidate, str):
                    return None, "details_invalid"
        elif isinstance(raw_input, str) and raw_input.strip():
            raw_target = raw_input
        if (
            location_target is not None
            and raw_target is not None
            and location_target.strip() != raw_target.strip()
        ):
            return None, "details_conflict"
        target_raw: Any = location_target if location_target is not None else raw_target
        if target_raw is None:
            return None, "details_missing"
        target, reason = _safe_display_reason(target_raw, MAX_APPROVAL_TARGET_CHARS)
        if target is None:
            return None, reason or "details_invalid"
        cwd, reason = _safe_display_reason(session.cwd, 600)
        if cwd is None:
            return None, reason or "details_invalid"
        kind = _safe_display(merged.get("kind"), 80)
        name = _safe_display(merged.get("name"), 120)
        return {
            "tool_call_id": tool_call_id,
            "operation": operation,
            "target": target,
            "raw_input": raw_input,
            "cwd": cwd,
            "kind": kind,
            "name": name,
        }, None

    def _approval_display(
        self, data: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Render the complete parameters for a human, never truncated."""
        try:
            params_text = json.dumps(
                data["raw_input"],
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
                allow_nan=False,
            )
        except (TypeError, ValueError, UnicodeError, RecursionError):
            return None, "details_invalid"
        if len(params_text) > MAX_APPROVAL_RAW_CHARS:
            return None, "details_too_long"
        return {
            "tool_call_id": data["tool_call_id"],
            "operation": data["operation"],
            "target": data["target"],
            "params_text": params_text,
            "cwd": data["cwd"],
            "kind": data["kind"],
            "name": data["name"],
        }, None

    def _approval_details(
        self, session: Session, merged: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str | None]:
        data, reason = self._approval_data(session, merged)
        if data is None:
            return None, reason
        return self._approval_display(data)

    def _reject_permission_locked(
        self,
        run: Run | None,
        session: Session | None,
        merged: dict[str, Any],
        request_id: Any,
        info: dict[str, Any],
        *,
        reason: str,
        force_cancelled: bool = False,
    ) -> dict[str, Any]:
        outcome, option_id = _safe_reject_outcome(info)
        if force_cancelled or option_id is None:
            outcome = {"outcome": {"outcome": "cancelled"}}
            option_id = None
            decision = "cancelled"
        else:
            decision = "reject"
        if run is None:
            return outcome
        title = "工具审批"
        for field in ("title", "name", "_metaToolName"):
            val = merged.get(field)
            if isinstance(val, str) and val.strip():
                title = one_line(val, 160) or title
                break
        kind = merged.get("kind")
        name = merged.get("name")
        record = ApprovalRecord(
            request_id=request_id,
            session_id=session.session_id if session is not None else "",
            tool_call_id=_safe_display(merged.get("toolCallId"), 120),
            title=title,
            kind=one_line(kind, 30) if isinstance(kind, str) and kind else None,
            name=one_line(name, 80) if isinstance(name, str) and name else None,
            options=info["summary"],
            decision=decision,
            option_id=one_line(option_id, 80) if option_id is not None else None,
            reason=reason,
        )
        run.approvals.append(record)
        run.approval_rejected = True
        run.active_key = None
        return outcome

    @staticmethod
    def _signal_pending_approval_locked(run: Run) -> None:
        pending = run.pending_approval
        if pending is not None:
            pending.cancel_event.set()

    def _client_channel(self) -> bool:
        return self.config.approval_channel == "client"

    def _client_form_available(self) -> bool:
        caps = self._client_capabilities_snapshot()
        return bool(caps.get("initialized") and caps.get("form_elicitation"))

    def _eligible_client_context_locked(self, run: Run) -> dict[str, Any] | None:
        context = getattr(run, "client_context", None)
        if (
            isinstance(context, dict)
            and context.get("active") is True
            and context.get("tool") == "cb_dispatch"
        ):
            return context
        for item in list(getattr(run, "wait_contexts", []) or []):
            if (
                isinstance(item, dict)
                and item.get("active") is True
                and item.get("tool") == "cb_wait"
            ):
                return item
        return None

    def _wait_for_client_context(
        self,
        run: Run,
        cancel_event: threading.Event,
        deadline: float,
        *,
        pending: PendingApproval | None = None,
        active_check: Any = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        with self.cond:
            while True:
                if cancel_event.is_set():
                    return None, "elicitation_cancelled"
                if self._shutting_down:
                    return None, "elicitation_cancelled"
                if pending is not None and (
                    run.state in TERMINAL_STATES
                    or run.pending_approval is not pending
                ):
                    return None, "elicitation_expired"
                if active_check is not None and not active_check():
                    if cancel_event.is_set():
                        return None, "elicitation_cancelled"
                    return None, "elicitation_expired"
                context = self._eligible_client_context_locked(run)
                if context is not None:
                    return context, None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None, "elicitation_timeout"
                self.cond.wait(min(remaining, 0.05))

    def _invoke_client_elicitation(
        self,
        run: Run,
        context: dict[str, Any],
        spec: approval.DialogSpec,
        cancel_event: threading.Event,
        timeout_s: float,
    ) -> approval.ApprovalResult:
        if not self._client_form_available():
            return approval.ApprovalResult(False, "elicitation_unavailable")
        runner = self.elicitation_runner
        if runner is None:
            return approval.ApprovalResult(False, "elicitation_failed")
        if cancel_event.is_set():
            return approval.ApprovalResult(False, "elicitation_cancelled")
        if timeout_s <= 0:
            return approval.ApprovalResult(False, "elicitation_timeout")
        run.approval_client_context = context
        try:
            try:
                elicited = runner(
                    spec, cancel_event, timeout_s, run=run
                )
            except TypeError as exc:
                if "unexpected keyword argument 'run'" in str(exc):
                    elicited = runner(spec, cancel_event, timeout_s)
                else:
                    raise
        except Exception:
            return approval.ApprovalResult(False, "elicitation_failed")
        finally:
            run.approval_client_context = None
        if isinstance(elicited, approval.ApprovalResult):
            result = elicited
        else:
            result = approval.ApprovalResult(False, "elicitation_failed")
        if result.allowed:
            if cancel_event.is_set():
                return approval.ApprovalResult(False, "elicitation_cancelled")
            if not isinstance(context, dict) or context.get("active") is not True:
                return approval.ApprovalResult(False, "elicitation_expired")
        return result

    def _on_request(self, acp: AcpProcess, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method != "session/request_permission":
            raise AcpError("acp_unsupported_request", "unsupported ACP client request")
        raw_options = params.get("options")
        info = _parse_permission_options(raw_options)
        pmeta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        request_id_raw = params.get("requestId") or tool_call.get("toolCallId")
        if pmeta.get("codebuddy.ai/requestId") is not None:
            request_id_raw = pmeta.get("codebuddy.ai/requestId")
        tid_raw = tool_call.get("toolCallId")
        tid = tid_raw if isinstance(tid_raw, str) and tid_raw else None
        request_tool = hybrid.request_tool_name(params.get("_meta"), tool_call)
        request_raw_input = tool_call.get("rawInput") if isinstance(tool_call, dict) else None
        channel = self.config.approval_channel

        with self.lock:
            session = self._acp_sessions.get(acp)
            requested_sid = params.get("sessionId")
            stored = None
            if session is not None and tid is not None:
                stored = session.active_run.tool_details.get(tid[:160]) if session.active_run is not None else None
            merged = _merge_tool_details(stored, tool_call)
            if tid is not None:
                merged["toolCallId"] = tid
            pmeta_tool_name = pmeta.get("codebuddy.ai/toolName")
            if isinstance(pmeta_tool_name, str):
                merged["_metaToolName"] = pmeta_tool_name
            run = session.active_run if session is not None else None
            if run is not None and run.state in TERMINAL_STATES:
                run = None
            if session is not None and requested_sid != session.session_id and run is not None:
                return self._reject_permission_locked(
                    run, session, merged, request_id_raw, info, reason="session_mismatch", force_cancelled=True
                )
            if session is None or run is None or requested_sid != session.session_id:
                self._log("permission request without matching active session: fail closed")
                return {"outcome": {"outcome": "cancelled"}}
            if run.interrupt_request is not None:
                # A permission request raced with a pending interrupt: do not
                # let the replacement message be sent on uncertain state.
                self._fail_pending_interrupt_locked(
                    run,
                    "interrupt_not_confirmed",
                    "interrupt 等待确认期间出现权限请求，新消息未发送",
                )
            mode = self.config.approval_mode
            if mode not in ("native", "hybrid"):
                return self._reject_permission_locked(
                    run, session, merged, request_id_raw, info, reason="mode_reject"
                )
            if run.pending_approval is not None:
                return self._reject_permission_locked(
                    run, session, merged, request_id_raw, info, reason="approval_in_progress", force_cancelled=True
                )
            allow_id = _allow_once_id(info)
            if allow_id is None:
                return self._reject_permission_locked(
                    run, session, merged, request_id_raw, info, reason="ambiguous_options"
                )
            data, detail_error = self._approval_data(session, merged)
            if data is None:
                return self._reject_permission_locked(
                    run, session, merged, request_id_raw, info, reason=detail_error or "details_missing"
                )
            if mode == "hybrid":
                preauth_active = (
                    self.config.preauth == "project"
                    and channel in ("client", "silent")
                )
                if preauth_active:
                    consistent, consistency_reason = hybrid.check_request_consistency(
                        request_tool, request_raw_input, stored
                    )
                    if not consistent:
                        auto_ok, auto_reason = False, consistency_reason
                    else:
                        auto_ok, auto_reason = hybrid.evaluate_project_preauth(
                            request_tool, request_raw_input, session.cwd
                        )
                    auto_prefix = "preauth_project"
                else:
                    auto_ok, auto_reason = hybrid.evaluate_hybrid_auto(
                        request_tool,
                        request_raw_input if isinstance(request_raw_input, dict) else None,
                        session.cwd,
                    )
                    auto_prefix = "hybrid_auto"
                if auto_ok:
                    record = ApprovalRecord(
                        request_id=request_id_raw,
                        session_id=session.session_id,
                        tool_call_id=data["tool_call_id"],
                        title=data["operation"],
                        kind=data.get("kind"),
                        name=data.get("name"),
                        options=info["summary"],
                        decision="auto_allow_once",
                        option_id=allow_id,
                        reason=f"{auto_prefix}:{auto_reason}",
                        target=data["target"],
                    )
                    run.approvals.append(record)
                    run.active_key = None
                    return {"outcome": {"outcome": "selected", "optionId": allow_id}}
            if channel == "silent":
                reason = auto_reason if mode == "hybrid" else "manual_required"
                return self._reject_permission_locked(
                    run, session, merged, request_id_raw, info, reason=f"silent_reject:{reason}"
                )
            details, detail_error = self._approval_display(data)
            if details is None:
                return self._reject_permission_locked(
                    run, session, merged, request_id_raw, info, reason=detail_error or "details_too_long"
                )
            spec = approval.build_dialog_spec(
                cwd=details["cwd"],
                operation=details["operation"],
                target=details["target"],
                params_text=details["params_text"],
                tool_call_id=details["tool_call_id"],
            )
            pending = PendingApproval(
                request_id=request_id_raw,
                approval_id="appr_" + uuid.uuid4().hex[:12],
                tool_call_id=details["tool_call_id"],
                title=details["operation"],
                target=details["target"],
                cancel_event=threading.Event(),
                deadline=time.monotonic() + self.config.approval_timeout_s,
                allow_option_id=allow_id,
                options=list(info["summary"]),
            )
            run.pending_approval = pending
            run.state = "waiting_approval"
            session.last_state = "waiting_approval"
            self._record_history(session)
            run.active_key = None
            if run.started_at is None:
                run.started_at = time.monotonic()
            self.cond.notify_all()

        # Waiting for the human must not hold the manager lock.
        used_elicitation = False
        used_context: Any = None
        result: approval.ApprovalResult | None = None
        if channel == "client":
            # Client-only channel: never fall back to a system dialog.  Wait
            # boundedly for this run's active cb_dispatch/cb_wait tools/call,
            # then require an explicit MCP form elicitation response.
            used_elicitation = True
            if not self._client_form_available():
                result = approval.ApprovalResult(False, "elicitation_unavailable")
            else:
                ctx, wait_reason = self._wait_for_client_context(
                    run,
                    pending.cancel_event,
                    pending.deadline,
                    pending=pending,
                )
                if ctx is None:
                    result = approval.ApprovalResult(
                        False, wait_reason or "elicitation_timeout"
                    )
                else:
                    used_context = ctx
                    remaining = max(0.0, pending.deadline - time.monotonic())
                    if remaining <= 0:
                        result = approval.ApprovalResult(False, "elicitation_timeout")
                    else:
                        result = self._invoke_client_elicitation(
                            run,
                            ctx,
                            spec,
                            pending.cancel_event,
                            remaining,
                        )
        else:
            if self.config.approval_mode == "hybrid" and self.elicitation_runner is not None:
                try:
                    try:
                        elicited = self.elicitation_runner(
                            spec,
                            pending.cancel_event,
                            self.config.approval_timeout_s,
                            run=run,
                        )
                    except TypeError as exc:
                        if "unexpected keyword argument 'run'" in str(exc):
                            elicited = self.elicitation_runner(
                                spec,
                                pending.cancel_event,
                                self.config.approval_timeout_s,
                            )
                        else:
                            raise
                except Exception:
                    used_elicitation = True
                    result = approval.ApprovalResult(False, "elicitation_failed")
                else:
                    if elicited is not None:
                        used_elicitation = True
                        if isinstance(elicited, approval.ApprovalResult):
                            result = elicited
                        else:
                            result = approval.ApprovalResult(False, "elicitation_failed")
            if not used_elicitation:
                try:
                    result = self.dialog_runner(
                        spec, pending.cancel_event, self.config.approval_timeout_s
                    )
                except Exception:
                    result = approval.ApprovalResult(False, "dialog_failed")
                if not isinstance(result, approval.ApprovalResult):
                    result = approval.ApprovalResult(False, "dialog_failed")
        if result is None:
            result = approval.ApprovalResult(False, "dialog_failed")
        if used_elicitation:
            if channel == "client":
                if result.allowed and (
                    used_context is None
                    or not isinstance(used_context, dict)
                    or used_context.get("active") is not True
                    or used_context.get("tool") not in ("cb_dispatch", "cb_wait")
                ):
                    result = approval.ApprovalResult(False, "elicitation_expired")
            else:
                ctx = getattr(run, "client_context", None)
                if (
                    not isinstance(ctx, dict)
                    or not ctx.get("active")
                    or ctx.get("tool") != "cb_dispatch"
                ):
                    # The associated cb_dispatch tools/call ended (for example its
                    # wait_timeout fired) before this form finished -> expired.
                    result = approval.ApprovalResult(False, "elicitation_expired")

        with self.lock:
            invalid_reason: str | None = None
            if run.state in TERMINAL_STATES:
                # The finalizer has already accounted for the outstanding request.
                # Never let a late dialog overwrite a subsequent turn's state.
                return {"outcome": {"outcome": "cancelled"}}
            elif run.cancel_requested:
                invalid_reason = "cancelled"
            elif run.timeout_requested:
                invalid_reason = "expired"
            elif run.pending_approval is not pending:
                invalid_reason = "expired"
            elif pending.cancel_event.is_set():
                invalid_reason = "dialog_cancelled"
            elif time.monotonic() >= pending.deadline:
                invalid_reason = "dialog_timeout"
            run.pending_approval = None

            if result.allowed and result.reason == "user_allowed_once" and invalid_reason is None:
                record = ApprovalRecord(
                    request_id=request_id_raw,
                    session_id=session.session_id,
                    tool_call_id=pending.tool_call_id,
                    title=pending.title,
                    kind=details.get("kind"),
                    name=details.get("name"),
                    options=pending.options,
                    decision="allow_once",
                    option_id=pending.allow_option_id,
                    reason="user_allowed_once",
                    target=pending.target,
                )
                run.approvals.append(record)
                run.state = "running"
                session.last_state = "running"
                self._record_history(session)
                self.cond.notify_all()
                return {"outcome": {"outcome": "selected", "optionId": pending.allow_option_id}}

            reason = invalid_reason or result.reason or "dialog_failed"
            if used_elicitation:
                if reason == "dialog_timeout":
                    reason = "elicitation_timeout"
                elif reason == "dialog_cancelled":
                    reason = "elicitation_cancelled"
                elif (
                    reason == "dialog_failed"
                    and isinstance(result.reason, str)
                    and result.reason.startswith("elicitation_")
                ):
                    reason = result.reason
            if result.allowed and result.reason != "user_allowed_once" and invalid_reason is None:
                reason = "elicitation_failed" if used_elicitation else "dialog_failed"
            if reason in (
                "dialog_timeout",
                "dialog_cancelled",
                "elicitation_timeout",
                "elicitation_cancelled",
                "cancelled",
                "expired",
            ):
                outcome = {"outcome": {"outcome": "cancelled"}}
                option_id = None
                decision = "cancelled"
            else:
                outcome, option_id = _safe_reject_outcome(info)
                decision = "reject" if option_id is not None else "cancelled"
            record = ApprovalRecord(
                request_id=request_id_raw,
                session_id=session.session_id,
                tool_call_id=pending.tool_call_id,
                title=pending.title,
                kind=details.get("kind"),
                name=details.get("name"),
                options=pending.options,
                decision=decision,
                option_id=one_line(option_id, 80) if option_id is not None else None,
                reason=reason,
                target=pending.target,
            )
            run.approvals.append(record)
            run.approval_rejected = True
            run.active_key = None
            if run.state == "waiting_approval":
                run.state = "running"
            session.last_state = run.state
            self._record_history(session)
            self.cond.notify_all()
            return outcome

    def _on_acp_closed(self, acp: AcpProcess) -> None:
        with self.lock:
            session = self._acp_sessions.pop(acp, None)
            if session is not None and session.acp is acp:
                session.acp = None
                cooldown = session.interrupt_cooldown
                if cooldown is not None:
                    self._clear_interrupt_cooldown_locked(session)
                    pending_new = cooldown.new_run
                    if pending_new.state == INTERRUPT_PENDING_STATE:
                        self._finish_run(
                            pending_new,
                            "failed",
                            "interrupt_not_confirmed",
                            "冷却期间原会话 ACP 子进程已关闭，interrupt 新消息未发送",
                        )
                active = session.active_run
                if active is not None and active.interrupt_request is not None:
                    self._fail_pending_interrupt_locked(
                        active,
                        "interrupt_not_confirmed",
                        "原会话 ACP 子进程已关闭，interrupt 新消息未发送",
                    )
                if active is not None and active.pending_approval is not None:
                    active.pending_approval.cancel_event.set()
                if active is not None and active.state == "needs_input":
                    self._finish_run(
                        active,
                        "failed",
                        "acp_closed",
                        "等待回答期间 ACP 子进程已关闭，无法继续同一会话",
                    )
                if active is not None and active.checks_running:
                    active.cancel_event.set()
                self._drop_queue_locked(
                    session,
                    "queue_cancelled",
                    "ACP 子进程已关闭，排队任务已取消，不会自动执行",
                )
                if session.active_run is None or session.active_run.state in TERMINAL_STATES:
                    session.idle_since = time.monotonic()
            self.cond.notify_all()

    # ---------------- queue / memory readback helpers ----------------
    @staticmethod
    def _normalize_mode(mode: Any) -> str | None:
        if mode is None:
            return None
        if not isinstance(mode, str) or mode not in ("followup", "steer", "interrupt"):
            raise BatonError(
                "invalid_params",
                "mode 必须是 followup、interrupt 或 steer（省略时保持旧行为）",
            )
        if mode == "steer":
            raise BatonError(
                "steer_unsupported",
                "CodeBuddy ACP 桥不支持 steer：ACP 无法把消息插入正在执行的回合；"
                "可改用 mode=followup 排队、mode=interrupt（显式 session_id 忙时取消并确认后发新消息，"
                "不会回滚已发生操作），或省略 mode 等待会话空闲",
            )
        return mode

    def _merge_effort_args(self, effort: Any, reasoning_effort: Any) -> str | None:
        left = self._normalize_effort_arg(effort)
        right = self._normalize_effort_arg(reasoning_effort)
        if left is not None and right is not None and left != right:
            raise BatonError(
                "effort_conflict",
                f"effort={left} 与 reasoning_effort={right} 冲突；请只提供一个或保持一致",
            )
        return left if left is not None else right

    def _check_session_target(
        self,
        session: Session,
        *,
        cwd: Any,
        ws_id: str | None,
        model_arg: str | None,
        effort_arg: str | None,
        team_arg: bool | None = None,
        expected_key: str | None = None,
    ) -> None:
        stored_cwd = self._resolve_cwd(session.cwd)
        if cwd is not None:
            resolved = self._resolve_cwd(cwd)
            if resolved != stored_cwd or resolved != session.cwd:
                raise BatonError("session_cwd_mismatch", "继续会话时 cwd 必须与原会话一致")
        elif stored_cwd != session.cwd:
            raise BatonError("root_not_allowed", "原会话目录解析后已不在白名单内")
        if expected_key is not None:
            self._check_expected_cwd(expected_key, stored_cwd)
        if ws_id is not None:
            owner = self._workspace_owner(Path(stored_cwd))
            if owner is None or owner[0] != ws_id or session.workspace_id != ws_id:
                raise BatonError("workspace_session_mismatch", "session_id 不属于指定 workspace_id")
        effective_model = model_arg if model_arg is not None else session.model
        effective_effort = effort_arg if effort_arg is not None else session.effort
        self._validate_selection(effective_model, effective_effort)
        if model_arg is not None and model_arg != session.model:
            raise BatonError(
                "session_model_mismatch",
                f"会话已固定模型为 {session.model}，与请求 model={model_arg} 冲突；"
                "不会复用错误模型，请新建会话或使用相同 model",
            )
        if effort_arg is not None and effort_arg != session.effort:
            current_effort = session.effort if session.effort is not None else "默认(未设置)"
            raise BatonError(
                "session_effort_mismatch",
                f"会话已固定强度为 {current_effort}，与请求 effort={effort_arg} 冲突；"
                "不会复用错误强度，请新建会话或使用相同 effort",
            )
        if team_arg is not None and team_arg != session.team:
            raise BatonError(
                "session_team_mismatch",
                f"会话已固定 team 模式为 {session.team}，与请求 team={team_arg} 冲突；"
                "同一会话禁止混用 team/非 team 模式，请新建会话",
            )

    def _run_started_payload(
        self, run: Run, session: Session, *, continued: bool
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "run_id": run.run_id,
            "session_id": session.session_id,
            "state": run.state,
            "cwd": session.cwd,
            "backend": session.backend,
            "model": session.model,
            "effort": session.effort,
            "team": session.team,
            "team_requested": session.team,
            "team_guaranteed": False,
            "continued": continued,
            "continued_session": continued,
            "interactive": run.interactive,
        }
        if run.delivery:
            out["delivery"] = run.delivery
        if run.checks:
            out["checks_requested"] = list(run.checks)
        if session.team:
            out["team_note"] = (
                "仅在新建 ACP 会话时请求官方 --swarm --subagent-permission-mode default；"
                "只表示已请求，不保证实际组队、子代理创建或任务被拆分"
            )
        return out

    def _enqueue_run(
        self,
        session: Session,
        text: str,
        *,
        client_context: Any = None,
        checks: list[str] | None = None,
        interactive_enabled: bool = False,
        delivery: str | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            if self._shutting_down:
                raise BatonError("shutting_down", "服务正在关闭")
            self._check_duplicate_task_locked(session.cwd, text)
            current = session.active_run
            if current is None or current.state in TERMINAL_STATES:
                # The running turn ended between the busy check and this lock:
                # this is now an ordinary follow-up on an idle session.
                if session.acp is None or not session.acp.alive:
                    raise BatonError("acp_not_running", "会话的 ACP 子进程未运行")
                return self._start_run(
                    session,
                    text,
                    continued=True,
                    client_context=client_context,
                    checks=checks,
                    interactive_enabled=interactive_enabled,
                    delivery=delivery,
                )
            if len(session.queue) >= MAX_QUEUED_RUNS:
                raise BatonError(
                    "queue_full",
                    f"会话排队任务已达上限 {MAX_QUEUED_RUNS}；请等待或取消排队项",
                )
            run = Run(
                self,
                session,
                len(text),
                text,
                checks=checks,
                interactive_enabled=interactive_enabled,
                delivery=delivery,
            )
            run.client_context = client_context
            session.queue.append(run)
            self._runs[run.run_id] = run
            self._prune_locked()
            self.cond.notify_all()
            out = self._run_started_payload(run, session, continued=True)
            out["mode"] = "followup"
            out["queued"] = True
            out["queue_position"] = len(session.queue)
            out["queued_behind"] = current.run_id
            return out

    def _mark_queued_cancelled_locked(
        self, run: Run, error_code: str, message: str
    ) -> None:
        if run.state in TERMINAL_STATES:
            return
        run.cancel_requested = True
        run.cancel_event.set()
        run.state = "cancelled"
        run.finished_at = time.monotonic()
        run.finished_wall = time.time()
        run.error_code = error_code
        run.error_message = one_line(message, 500)
        self._record_ledger_run(run)
        run.event.set()
        self.cond.notify_all()

    def _drop_queue_locked(
        self, session: Session, error_code: str, message: str
    ) -> list[str]:
        removed: list[str] = []
        while session.queue:
            run = session.queue.pop(0)
            if run.state in TERMINAL_STATES:
                continue
            self._mark_queued_cancelled_locked(run, error_code, message)
            removed.append(run.run_id)
        return removed

    def _advance_queue_locked(self, session: Session) -> None:
        while session.queue:
            run = session.queue.pop(0)
            if run.state in TERMINAL_STATES:
                continue
            if self._shutting_down or session.acp is None or not session.acp.alive:
                reason = "会话不可继续（服务关闭或 ACP 子进程不可用），排队任务已取消"
                self._mark_queued_cancelled_locked(run, "queue_cancelled", reason)
                self._drop_queue_locked(session, "queue_cancelled", reason)
                return
            session.active_run = run
            session.last_state = run.state
            session.idle_since = None
            session.last_used = time.monotonic()
            try:
                self._launch_run_worker_locked(run, run.prompt_text)
            except Exception:
                if run.timer is not None:
                    run.timer.cancel()
                run.timer = None
                self._finish_run(run, "failed", "queue_start_failed", "无法启动排队任务")
                self._drop_queue_locked(
                    session, "queue_cancelled", "排队任务启动失败，后续排队任务已取消"
                )
            return

    def _append_transcript_locked(self, session: Session, entry: dict[str, Any]) -> None:
        session.transcript.append(entry)
        if len(session.transcript) > MAX_TRANSCRIPT_MESSAGES:
            del session.transcript[: len(session.transcript) - MAX_TRANSCRIPT_MESSAGES]

    def _record_user_message_locked(self, run: Run, text: str) -> None:
        clipped, truncated = _clip_text(text, MAX_SESSION_MESSAGE_CHARS)
        entry: dict[str, Any] = {
            "role": "user",
            "time": _iso_utc(run.started_wall or time.time()),
            "text": clipped,
            "run_id": run.run_id,
        }
        if truncated:
            entry["truncated"] = True
        self._append_transcript_locked(run.session, entry)

    @staticmethod
    def _tool_names_locked(run: Run) -> list[str]:
        names: list[str] = []
        seen: set[str] = set()
        for item in run.tool_calls.values():
            raw = item.get("name")
            if not isinstance(raw, str) or not raw.strip():
                raw = item.get("title")
            if not isinstance(raw, str) or not raw.strip():
                continue
            name = one_line(raw.strip(), 80)
            if name and name not in seen:
                seen.add(name)
                names.append(name)
            if len(names) >= 32:
                break
        return names

    def _record_assistant_message_locked(self, run: Run, state: str) -> None:
        text, truncated, _total = run.get_text(MAX_SESSION_MESSAGE_CHARS)
        tools = self._tool_names_locked(run)
        if not text and not tools:
            return
        entry: dict[str, Any] = {
            "role": "assistant",
            "time": _iso_utc(run.finished_wall or time.time()),
            "text": text,
            "run_id": run.run_id,
            "state": state,
        }
        if truncated:
            entry["truncated"] = True
        if tools:
            entry["tools"] = tools
        self._append_transcript_locked(run.session, entry)

    # ---------------- run lifecycle ----------------
    def _start_run(
        self,
        session: Session,
        task: str,
        *,
        continued: bool,
        client_context: Any = None,
        checks: list[str] | None = None,
        interactive_enabled: bool = False,
        delivery: str | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            if self._shutting_down:
                raise BatonError("shutting_down", "服务正在关闭")
            current = session.active_run
            if current is not None and current.state not in TERMINAL_STATES:
                raise BatonError("session_busy", f"会话正在运行 run_id={current.run_id}")
            if session.acp is None or not session.acp.alive:
                raise BatonError("acp_not_running", "会话的 ACP 子进程未运行")
            self._check_duplicate_task_locked(session.cwd, task)
            run = Run(
                self,
                session,
                len(task),
                task,
                checks=checks,
                interactive_enabled=interactive_enabled,
                delivery=delivery,
            )
            run.client_context = client_context
            session.active_run = run
            session.last_state = run.state
            self._record_history(session)
            session.idle_since = None
            session.last_used = time.monotonic()
            self._runs[run.run_id] = run
            self._prune_locked()
            self._launch_run_worker_locked(run, task)
            return self._run_started_payload(run, session, continued=continued)

    def _launch_run_worker_locked(
        self, run: Run, prompt_text: str, *, continuation: bool = False
    ) -> None:
        timer = threading.Timer(self.config.run_timeout_s, self._on_run_timeout, args=(run,))
        timer.daemon = True
        run.timer = timer
        timer.start()
        worker = threading.Thread(
            target=self._run_prompt,
            args=(run, prompt_text, continuation),
            name=f"cb-run-{run.run_id[-6:]}",
            daemon=True,
        )
        run.worker = worker
        worker.start()

    def _run_prompt(self, run: Run, task: str, continuation: bool = False) -> None:
        acp_prompt = task
        silent_project = (
            self.config.approval_mode == "hybrid"
            and self.config.approval_channel == "silent"
            and self.config.preauth == "project"
        )
        if silent_project:
            acp_prompt = with_silent_project_guidance(acp_prompt)
        if run.delivery == efficiency.DELIVERY_IN_PLACE and not continuation:
            delivery_prompt = efficiency.IN_PLACE_INSTRUCTIONS
            if silent_project:
                delivery_prompt = delivery_prompt.replace("并自行运行必要的自测", "，仅做只读复核，不执行自测命令")
            acp_prompt = acp_prompt.rstrip() + "\n" + delivery_prompt
        if not continuation and run.checks and run.checks[0].startswith("builtin:"):
            acp_prompt += (
                "\n静态验收由 Baton 在本轮结束后执行：" + ", ".join(run.checks)
                + "。本轮不要为自测启动命令、执行项目代码或声称验收通过；只报告实际完成的操作。"
            )
        if run.interactive:
            acp_prompt = interactive.build_task_prompt(
                acp_prompt, max_json_chars=self.config.max_question_chars
            )
        with self.lock:
            if run.state in TERMINAL_STATES:
                return
            if run.cancel_requested:
                self._finish_run(run, "cancelled", "cancelled", "任务已取消")
                return
            run.state = "running"
            if not continuation:
                run.started_at = time.monotonic()
                run.started_wall = time.time()
                self._record_user_message_locked(run, task)
            elif run.started_at is None:
                run.started_at = time.monotonic()
                run.started_wall = time.time()
            session = run.session
            session.last_state = "running"
            self._record_history(session)
            acp = session.acp
            run.prompt_inflight = True
        if acp is None or not acp.alive:
            with self.lock:
                run.prompt_inflight = False
            self._finish_run(run, "failed", "acp_not_running", "ACP 子进程未运行")
            return
        try:
            result = acp.request(
                "session/prompt",
                {
                    "sessionId": session.session_id,
                    "prompt": [{"type": "text", "text": acp_prompt}],
                },
                timeout_s=self.config.run_timeout_s + max(2.0, self.config.kill_grace_s + 1.0),
            )
        except Exception as exc:
            with self.lock:
                run.prompt_inflight = False
                if run.state in TERMINAL_STATES:
                    return
                if run.cancel_requested:
                    self._finish_run(run, "cancelled", "cancelled", "任务已取消")
                elif run.timeout_requested:
                    self._finish_run(
                        run,
                        "timed_out",
                        "run_timeout",
                        f"任务超过 {self.config.run_timeout_s:g}s，已取消并清理子进程",
                    )
                elif isinstance(exc, AcpTimeout):
                    self._finish_run(run, "failed", "acp_timeout", f"session/prompt 超时: {one_line(str(exc), 300)}")
                    acp.close(self.config.kill_grace_s)
                else:
                    mapped = self._map_acp_exception("session/prompt", exc)
                    self._finish_run(run, "failed", mapped.code, mapped.message)
                    if not acp.alive or mapped.code in ("acp_not_running", "acp_closed"):
                        acp.close(self.config.kill_grace_s)
            return

        stop_reason = result.get("stopReason") if isinstance(result, dict) else None
        if not isinstance(stop_reason, str):
            stop_reason = None
        run_checks = False
        with self.lock:
            run.prompt_inflight = False
            run.apply_prompt_result(result)
            if run.state in TERMINAL_STATES:
                return
            run.stop_reason = stop_reason
            if run.interrupt_request is not None:
                if (
                    stop_reason == "cancelled"
                    and not run.cancel_requested
                    and not run.timeout_requested
                    and not run.approval_rejected
                ):
                    if self._try_confirm_interrupt_locked(run):
                        return
                else:
                    code = (
                        "interrupt_timeout"
                        if run.interrupt_timed_out or run.timeout_requested
                        else "interrupt_not_confirmed"
                    )
                    self._fail_pending_interrupt_locked(
                        run,
                        code,
                        f"原 prompt 结束状态为 {stop_reason or 'unknown'}，未确认 interrupt 取消，新消息未发送",
                    )
            if run.cancel_requested or stop_reason == "cancelled":
                self._finish_run(run, "cancelled", "cancelled", "任务已取消", stop_reason=stop_reason)
            elif run.approval_rejected:
                if self.config.approval_mode == "native":
                    approval_msg = "本机审批未通过或已失效，工具未获授权"
                elif self.config.approval_mode == "hybrid":
                    approval_msg = "混合审批未获人工明确允许、已拒绝或已失效，工具未获授权"
                else:
                    approval_msg = "reject 模式明确拒绝审批；不会自动授权"
                self._finish_run(
                    run,
                    "failed",
                    "approval_required",
                    approval_msg,
                    stop_reason=stop_reason,
                )
            elif stop_reason == "end_turn":
                if run.interactive:
                    text, _truncated, _total = run.get_text(self.config.max_final_chars + 2000)
                    try:
                        text = interactive.strip_prompt_contract(
                            text, max_json_chars=self.config.max_question_chars
                        )
                        question, cleaned = interactive.parse_question_block(
                            text, max_json_chars=self.config.max_question_chars
                        )
                    except interactive.QuestionError as exc:
                        self._finish_run(
                            run, "failed", exc.code, exc.message, stop_reason=stop_reason
                        )
                    else:
                        if question is not None:
                            if run.interactive_rounds >= self.config.max_interactive_rounds:
                                self._finish_run(
                                    run,
                                    "failed",
                                    "interactive_round_limit",
                                    f"交互式问答超过每任务 {self.config.max_interactive_rounds} 轮上限",
                                    stop_reason=stop_reason,
                                )
                            else:
                                run.interactive_rounds += 1
                                qid = "q_" + uuid.uuid4().hex[:12]
                                pending_q: dict[str, Any] = {
                                    "id": qid,
                                    **question,
                                    "round": run.interactive_rounds,
                                    "created_at": _iso_utc(time.time()),
                                }
                                run.pending_question = pending_q
                                run.reset_text(cleaned)
                                run.active_key = None
                                run.state = "needs_input"
                                session.last_state = "needs_input"
                                if run.timer is not None:
                                    run.timer.cancel()
                                    run.timer = None
                                self._record_history(session)
                                self.cond.notify_all()
                                return
                if run.state not in TERMINAL_STATES:
                    if run.checks:
                        run.state = "running_checks"
                        session.last_state = "running_checks"
                        run.checks_running = True
                        run.active_key = None
                        self._record_history(session)
                        self.cond.notify_all()
                        run_checks = True
                    else:
                        self._finish_run(run, "completed", stop_reason=stop_reason)
            elif stop_reason == "refusal":
                self._finish_run(run, "failed", "refusal", "ACP 拒绝继续", stop_reason=stop_reason)
            elif stop_reason in ("max_tokens", "max_turn_requests"):
                self._finish_run(
                    run,
                    "failed",
                    "incomplete",
                    f"ACP 提前结束（stopReason={stop_reason}）",
                    stop_reason=stop_reason,
                )
            else:
                self._finish_run(
                    run,
                    "failed",
                    "unexpected_stop_reason",
                    f"未知 stopReason: {one_line(stop_reason, 80)}",
                    stop_reason=stop_reason,
                )
        if run_checks:
            self._execute_checks(run)

    def _launch_pending_interrupt_locked(self, old_run: Run, new_run: Run) -> None:
        session = old_run.session
        new_run.state = "running"
        session.active_run = new_run
        session.last_state = "running"
        session.idle_since = None
        session.last_used = time.monotonic()
        self._record_history(session)
        self._launch_run_worker_locked(new_run, new_run.prompt_text)
        self.cond.notify_all()

    def _try_confirm_interrupt_locked(self, run: Run) -> bool:
        req = run.interrupt_request
        if req is None:
            return False
        session = run.session
        now = time.monotonic()
        code: str | None = None
        message = ""
        if now > req.deadline:
            code = "interrupt_timeout"
            message = "等待原 prompt stopReason=cancelled 确认超时，新消息未发送"
        elif self._shutting_down:
            code = "interrupt_not_confirmed"
            message = "服务正在关闭，interrupt 新消息未发送"
        elif session.acp is None or not session.acp.alive:
            code = "interrupt_not_confirmed"
            message = "原会话 ACP 子进程已不可用，interrupt 新消息未发送"
        elif (
            session.active_run is not run
            or run.pending_approval is not None
            or run.pending_question is not None
            or run.checks_running
            or bool(session.queue)
        ):
            code = "interrupt_not_confirmed"
            message = "会话状态已变化（审批/问答/检查/排队/活动任务），interrupt 新消息未发送"
        elif (
            req.target_run.state != INTERRUPT_PENDING_STATE
            or req.target_run.cancel_requested
        ):
            code = "interrupt_not_confirmed"
            message = "interrupt 请求已取消或失效，新消息未发送"
        if code is not None:
            self._fail_pending_interrupt_locked(run, code, message)
            return False
        run.interrupt_request = None
        if req.timer is not None:
            req.timer.cancel()
            req.timer = None
        new_run = req.target_run
        self._finish_run(
            run,
            "cancelled",
            "cancelled",
            "任务已按 interrupt 请求取消",
            stop_reason="cancelled",
        )
        if new_run.state == INTERRUPT_PENDING_STATE:
            self._start_interrupt_cooldown_locked(session, run, new_run)
        return True

    def _start_interrupt_cooldown_locked(
        self, session: Session, old_run: Run, new_run: Run
    ) -> None:
        token = "cd_" + uuid.uuid4().hex[:12]
        deadline = time.monotonic() + INTERRUPT_COOLDOWN_S
        cooldown = InterruptCooldown(
            token=token,
            old_run=old_run,
            new_run=new_run,
            session_id=session.session_id,
            acp=session.acp,
            deadline=deadline,
        )
        session.interrupt_cooldown = cooldown
        old_run.interrupt_cooldown = cooldown
        new_run.interrupt_cooldown = cooldown
        # Keep the session busy while the pending replacement waits out the
        # cancellation-sensing cooldown; never sleep while holding self.lock.
        session.active_run = new_run
        session.last_state = "running"
        session.idle_since = None
        session.last_used = time.monotonic()
        self._record_history(session)
        timer = threading.Timer(
            max(0.0, deadline - time.monotonic()),
            self._on_interrupt_cooldown_elapsed,
            args=(session.session_id, token),
        )
        timer.daemon = True
        cooldown.timer = timer
        timer.start()
        self.cond.notify_all()

    def _clear_interrupt_cooldown_locked(
        self, session: Session
    ) -> InterruptCooldown | None:
        cooldown = session.interrupt_cooldown
        if cooldown is None:
            return None
        session.interrupt_cooldown = None
        if cooldown.timer is not None:
            cooldown.timer.cancel()
            cooldown.timer = None
        if cooldown.old_run.interrupt_cooldown is cooldown:
            cooldown.old_run.interrupt_cooldown = None
        if cooldown.new_run.interrupt_cooldown is cooldown:
            cooldown.new_run.interrupt_cooldown = None
        return cooldown

    def _on_interrupt_cooldown_elapsed(self, session_id: str, token: str) -> None:
        with self.lock:
            session = self._sessions.get(session_id)
            if session is None:
                return
            cooldown = session.interrupt_cooldown
            if cooldown is None or cooldown.token != token:
                return
            now = time.monotonic()
            if now < cooldown.deadline:
                timer = threading.Timer(
                    max(0.0, cooldown.deadline - now),
                    self._on_interrupt_cooldown_elapsed,
                    args=(session_id, token),
                )
                timer.daemon = True
                cooldown.timer = timer
                timer.start()
                return
            self._clear_interrupt_cooldown_locked(session)
            new_run = cooldown.new_run
            if new_run.state in TERMINAL_STATES:
                return
            if new_run.cancel_requested or new_run.cancel_event.is_set():
                self._finish_run(
                    new_run, "cancelled", "cancelled", "interrupt 新消息已取消"
                )
                return
            code: str | None = None
            message = ""
            cancelled = False
            if self._shutting_down:
                code = "server_shutdown"
                message = "服务关闭，interrupt 新消息未发送"
                cancelled = True
            elif (
                session.acp is None
                or session.acp is not cooldown.acp
                or not session.acp.alive
            ):
                code = "interrupt_not_confirmed"
                message = "冷却期间原会话 ACP 子进程失效，interrupt 新消息未发送"
            elif session.active_run is not new_run:
                code = "interrupt_not_confirmed"
                message = "冷却期间会话活动任务已变化，interrupt 新消息未发送"
            elif session.queue:
                code = "interrupt_not_confirmed"
                message = "冷却期间会话出现排队消息，interrupt 新消息未发送"
            elif (
                new_run.pending_approval is not None
                or new_run.pending_question is not None
                or new_run.checks_running
            ):
                code = "interrupt_not_confirmed"
                message = "冷却期间任务状态变化，interrupt 新消息未发送"
            elif new_run.state != INTERRUPT_PENDING_STATE:
                code = "interrupt_not_confirmed"
                message = (
                    f"冷却期间任务状态变为 {new_run.state}，interrupt 新消息未发送"
                )
            if code is not None:
                if new_run.state == INTERRUPT_PENDING_STATE:
                    if cancelled:
                        self._finish_run(new_run, "cancelled", code, message)
                    else:
                        self._finish_run(new_run, "failed", code, message)
                self.cond.notify_all()
                return
            self._launch_pending_interrupt_locked(cooldown.old_run, new_run)

    def _fail_pending_interrupt_locked(
        self, old_run: Run, code: str, message: str
    ) -> None:
        req = old_run.interrupt_request
        if req is None:
            return
        old_run.interrupt_request = None
        if req.timer is not None:
            req.timer.cancel()
            req.timer = None
        new_run = req.target_run
        if new_run.state == INTERRUPT_PENDING_STATE:
            new_run.cancel_event.set()
            self._finish_run(new_run, "failed", code, message)
        self.cond.notify_all()

    def _on_interrupt_timeout(self, run: Run, token: str) -> None:
        with self.lock:
            req = run.interrupt_request
            if req is None or req.token != token:
                return
            if run.state in TERMINAL_STATES:
                self._fail_pending_interrupt_locked(
                    run, "interrupt_not_confirmed", "原任务已结束，interrupt 新消息未发送"
                )
                return
            run.interrupt_timed_out = True
            run.cancel_requested = True
            run.cancel_event.set()
            self._signal_pending_approval_locked(run)
            self._fail_pending_interrupt_locked(
                run,
                "interrupt_timeout",
                "等待原 prompt stopReason=cancelled 确认超时，新消息未发送",
            )
            acp = run.session.acp
            session_id = run.session.session_id
        if acp is not None and acp.alive:
            acp.notify("session/cancel", {"sessionId": session_id})
        if acp is not None:
            acp.close(self.config.kill_grace_s)
        with self.lock:
            if run.state not in TERMINAL_STATES:
                self._finish_run(
                    run,
                    "cancelled",
                    "cancelled",
                    "interrupt 取消确认超时，已取消原任务并终止子进程",
                    stop_reason=run.stop_reason,
                )

    def _build_check_dialog_spec(self, command: str, cwd: str) -> approval.DialogSpec:
        message = "\n".join(
            [
                "CodeBuddy Baton 请求执行一条项目检查命令。每条命令都必须单独人工确认，仅本次有效，不会记住授权。",
                f"工作目录: {cwd}",
                f"命令: {command}",
                "风险: 这会在该项目中执行任意代码/项目脚本，可能修改文件、运行不受信任的代码或访问网络。",
                "",
                "只有点击“仅允许一次”才执行本条命令；拒绝、关闭、Esc、回车或超时都不会执行。",
            ]
        )
        return approval.DialogSpec(title="codebuddy-baton 检查命令确认", message=message)

    def _run_still_active_for_checks(self, run: Run) -> bool:
        with self.lock:
            session = run.session
            return bool(
                not self._shutting_down
                and run.state == "running_checks"
                and session.active_run is run
                and not run.cancel_requested
                and not run.timeout_requested
                and not run.cancel_event.is_set()
            )

    def _checks_module(self) -> Any:
        try:
            from . import checks as checks_module
        except Exception as exc:
            raise BatonError(
                "checks_unavailable",
                f"检查模块 cb_baton.checks 不可用: {one_line(str(exc), 200)}",
            )
        return checks_module

    def _parse_checks_arg(self, value: Any) -> list[str]:
        if value is None:
            return []
        # Keep built-ins separate from the executable command allowlist.
        if type(value) is list and any(
            type(item) is str and item.startswith("builtin:") for item in value
        ):
            if (len(value) > len(SUPPORTED_CHECKS) or any(
                type(item) is not str or item not in SUPPORTED_CHECKS
                for item in value
            ) or len(set(value)) != len(value)):
                raise BatonError("invalid_checks", "仅支持已知静态检查，不可重复或与外部命令混用")
            return list(value)
        module = self._checks_module()
        try:
            parsed = module.parse_checks(value)
        except BatonError:
            raise
        except Exception as exc:
            raise BatonError(
                "invalid_checks", f"checks 无效: {one_line(str(exc), 300)}"
            )
        if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
            raise BatonError("invalid_checks", "parse_checks 必须返回字符串数组")
        return list(parsed)

    def _execute_checks(self, run: Run) -> None:
        commands = list(run.checks)
        session = run.session
        cwd = session.cwd
        cancel_event = run.cancel_event
        mode = self.config.approval_mode
        channel = self.config.approval_channel
        results: list[dict[str, Any]] | None = None
        error: tuple[str, str] | None = None
        denied = False
        if (commands and all(cmd in SUPPORTED_CHECKS for cmd in commands)
                and mode == "hybrid" and channel in ("client", "silent")
                and self.config.preauth == "project"):
            results = []
            try:
                for command in commands:
                    if not self._run_still_active_for_checks(run):
                        break
                    result = run_static(command, cwd, cancel_event)
                    results.append(result)
                    if result.get("ok") is not True:
                        break
            except Exception:
                error = ("checks_error", "内置静态检查中止；未执行项目代码")
        elif any(cmd.startswith("builtin:") for cmd in commands):
            denied = True
            results = [dict(command=cmd, ok=False, executed=False,
                            reason="project_preauth_required") for cmd in commands]
        elif channel == "silent" or mode not in ("native", "hybrid"):
            denied = True
            results = [
                {
                    "command": command,
                    "ok": False,
                    "executed": False,
                    "reason": "silent_reject" if channel == "silent" else "approval_mode_reject",
                }
                for command in commands
            ]
        else:
            try:
                module = self._checks_module()
            except BatonError as exc:
                error = (exc.code, exc.message)
            else:
                aborted = [False]

                def authorize(command: str) -> bool:
                    nonlocal denied
                    if cancel_event.is_set():
                        return False
                    if aborted[0]:
                        denied = True
                        return False
                    if not self._run_still_active_for_checks(run):
                        if not cancel_event.is_set():
                            denied = True
                        return False
                    if mode not in ("native", "hybrid"):
                        denied = True
                        return False
                    try:
                        spec = self._build_check_dialog_spec(str(command), cwd)
                    except Exception:
                        aborted[0] = True
                        if not cancel_event.is_set():
                            denied = True
                        return False
                    if channel == "client":
                        if not self._client_form_available():
                            aborted[0] = True
                            if not cancel_event.is_set():
                                denied = True
                            return False
                        deadline = time.monotonic() + self.config.approval_timeout_s
                        context, _wait_reason = self._wait_for_client_context(
                            run,
                            cancel_event,
                            deadline,
                            active_check=lambda: self._run_still_active_for_checks(run),
                        )
                        if context is None:
                            aborted[0] = True
                            if not cancel_event.is_set():
                                denied = True
                            return False
                        remaining = max(0.0, deadline - time.monotonic())
                        if remaining <= 0:
                            aborted[0] = True
                            if not cancel_event.is_set():
                                denied = True
                            return False
                        outcome = self._invoke_client_elicitation(
                            run, context, spec, cancel_event, remaining
                        )
                    else:
                        try:
                            outcome = self.dialog_runner(
                                spec, cancel_event, self.config.approval_timeout_s
                            )
                        except Exception:
                            outcome = approval.ApprovalResult(False, "dialog_failed")
                    allowed = (
                        isinstance(outcome, approval.ApprovalResult)
                        and outcome.allowed
                        and outcome.reason == "user_allowed_once"
                    )
                    if (
                        not allowed
                        or cancel_event.is_set()
                        or not self._run_still_active_for_checks(run)
                    ):
                        aborted[0] = True
                        if not cancel_event.is_set():
                            denied = True
                        return False
                    return True

                try:
                    raw = module.run_checks(commands, cwd, cancel_event, authorize)
                except Exception as exc:
                    error = (
                        "checks_error",
                        f"run_checks 失败: {one_line(str(exc), 300)}",
                    )
                    raw = None
                if raw is not None:
                    if isinstance(raw, list) and all(
                        isinstance(item, dict) and isinstance(item.get("ok"), bool)
                        for item in raw
                    ):
                        results = [dict(item) for item in raw]
                    else:
                        error = (
                            "checks_error",
                            "run_checks 返回格式无效：必须是每项含布尔 ok 的数组",
                        )
        with self.lock:
            run.checks_running = False
            if results is not None:
                run.checks_results = results
            if run.state in TERMINAL_STATES:
                return
            if run.cancel_requested or run.cancel_event.is_set() or self._shutting_down:
                if run.timeout_requested:
                    self._finish_run(
                        run,
                        "timed_out",
                        "run_timeout",
                        f"任务超过 {self.config.run_timeout_s:g}s，已取消并清理子进程",
                        stop_reason=run.stop_reason,
                    )
                else:
                    self._finish_run(
                        run,
                        "cancelled",
                        "cancelled",
                        "任务已取消（检查阶段）",
                        stop_reason=run.stop_reason,
                    )
                return
            if error is not None:
                self._finish_run(
                    run, "failed", error[0], error[1], stop_reason=run.stop_reason
                )
                return
            if denied:
                self._finish_run(
                    run,
                    "failed",
                    "checks_not_authorized",
                    "检查未获授权；内置检查需要项目预授权，外部命令需要逐条确认",
                    stop_reason=run.stop_reason,
                )
                return
            if results is None or not results:
                self._finish_run(
                    run,
                    "failed",
                    "checks_error",
                    "检查未返回有效结果，视为失败",
                    stop_reason=run.stop_reason,
                )
                return
            if any(not item.get("ok") for item in results):
                failed = sum(1 for item in results if not item.get("ok"))
                self._finish_run(
                    run,
                    "failed",
                    "checks_failed",
                    f"{failed}/{len(results)} 项检查未通过",
                    stop_reason=run.stop_reason,
                )
                return
            if len(results) != len(commands):
                self._finish_run(
                    run,
                    "failed",
                    "checks_error",
                    "检查结果数量与请求不一致，视为失败",
                    stop_reason=run.stop_reason,
                )
                return
            self._finish_run(run, "completed", stop_reason=run.stop_reason)

    def _finish_run(
        self,
        run: Run,
        state: str,
        error_code: str | None = None,
        error_message: str | None = None,
        *,
        stop_reason: str | None = None,
    ) -> bool:
        with self.lock:
            session = run.session
            cooldown = session.interrupt_cooldown
            if cooldown is not None and cooldown.new_run is run:
                self._clear_interrupt_cooldown_locked(session)
            if run.state in TERMINAL_STATES:
                return False
            if run.interrupt_request is not None:
                code = (
                    "interrupt_timeout"
                    if run.interrupt_timed_out or state == "timed_out" or run.timeout_requested
                    else "interrupt_not_confirmed"
                )
                self._fail_pending_interrupt_locked(
                    run,
                    code,
                    f"原任务以 {state} 结束（stopReason={stop_reason or run.stop_reason or 'unknown'}），"
                    "未满足 interrupt 续发确认，新消息未发送",
                )
            if state != "completed":
                run.cancel_event.set()
            if run.timer is not None:
                run.timer.cancel()
                run.timer = None
            was_active = session.active_run is run
            if was_active:
                self._signal_pending_approval_locked(run)
                pending = run.pending_approval
                if pending is not None:
                    # ACP cancellation can finish before the dialog thread returns.
                    run.approvals.append(ApprovalRecord(
                        request_id=pending.request_id, session_id=session.session_id,
                        tool_call_id=pending.tool_call_id, title=pending.title,
                        kind=None, name=None, options=pending.options,
                        decision="cancelled", option_id=None, target=pending.target,
                        reason="cancelled" if run.cancel_requested else "expired",
                    ))
                    run.approval_rejected = True
                run.pending_approval = None
            run.state = state
            run.finished_at = time.monotonic()
            run.finished_wall = time.time()
            if stop_reason is not None:
                run.stop_reason = stop_reason
            if error_code is not None:
                run.error_code = error_code
                run.error_message = one_line(error_message or error_code, 500)
            if was_active:
                streak, reminder = efficiency.note_approval_outcome(
                    self._approval_failure_streaks,
                    session.cwd,
                    state,
                    run.error_code,
                    run=run,
                )
                run.approval_failure_streak = streak
                run.approval_reminder = reminder
                session.last_state = state
                self._record_history(session)
                if session.active_run is run:
                    session.active_run = None
                    session.idle_since = time.monotonic()
                    session.last_used = time.monotonic()
                session.last_run_id = run.run_id
                self._record_assistant_message_locked(run, state)
                timer = run.timer
                if timer is not None:
                    timer.cancel()
                # Only a clean completion lets the next queued message run.
                # Failure, cancellation, timeout, approval rejection and
                # shutdown all drop the remaining queue without executing it.
                if state == "completed":
                    self._advance_queue_locked(session)
                else:
                    self._drop_queue_locked(
                        session,
                        "queue_cancelled",
                        f"前置任务未成功完成（{state}），排队任务已取消，不会自动执行",
                    )
            self._record_ledger_run(run)
            run.event.set()
            self.cond.notify_all()
            self._prune_locked()
            return True

    def _on_run_timeout(self, run: Run) -> None:
        with self.lock:
            if run.state in TERMINAL_STATES:
                return
            run.timeout_requested = True
            run.cancel_event.set()
            self._signal_pending_approval_locked(run)
            acp = run.session.acp
            session_id = run.session.session_id
        if acp is not None and acp.alive:
            acp.notify("session/cancel", {"sessionId": session_id})
        if acp is not None:
            acp.close(self.config.kill_grace_s)
        with self.lock:
            if run.state not in TERMINAL_STATES:
                self._finish_run(
                    run,
                    "timed_out",
                    "run_timeout",
                    f"任务超过 {self.config.run_timeout_s:g}s，已取消并清理子进程",
                )

    # ---------------- public API ----------------
    def _request_interrupt(
        self,
        session: Session,
        text: str,
        *,
        checks: list[str] | None = None,
        interactive_enabled: bool = False,
        client_context: Any = None,
        delivery: str | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            if self._shutting_down:
                raise BatonError("shutting_down", "服务正在关闭")
            current = session.active_run
            if current is None or current.state in TERMINAL_STATES:
                raise BatonError(
                    "interrupt_unavailable",
                    "会话当前不忙；mode=interrupt 只允许用于显式 session_id 且正在执行回合的忙会话",
                )
            if current.state != "running" or not current.prompt_inflight:
                raise BatonError(
                    "interrupt_unavailable",
                    f"当前任务状态为 {current.state}（prompt 尚未在途或不在 running），"
                    "审批、问答、检查、排队或取消阶段禁止 interrupt",
                )
            if current.pending_approval is not None or current.pending_question is not None:
                raise BatonError(
                    "interrupt_unavailable", "当前任务有待审批或待回答的问题，禁止 interrupt"
                )
            if current.checks_running:
                raise BatonError("interrupt_unavailable", "当前任务正在执行检查，禁止 interrupt")
            if session.queue:
                raise BatonError(
                    "interrupt_unavailable", "会话已有排队消息；请先等待或清空队列再 interrupt"
                )
            if current.interrupt_request is not None:
                raise BatonError(
                    "interrupt_unavailable", "已有 interrupt 请求正在等待原 prompt 确认"
                )
            if current.cancel_requested or current.timeout_requested:
                raise BatonError(
                    "interrupt_unavailable", "当前任务正在取消或超时处理中，禁止 interrupt"
                )
            acp = session.acp
            if acp is None or not acp.alive:
                raise BatonError(
                    "interrupt_unavailable", "原会话 ACP 子进程未运行，无法请求 interrupt"
                )
            self._check_duplicate_task_locked(session.cwd, text)
            new_run = Run(
                self,
                session,
                len(text),
                text,
                checks=checks,
                interactive_enabled=interactive_enabled,
                mode="interrupt",
                delivery=delivery,
            )
            new_run.state = INTERRUPT_PENDING_STATE
            new_run.interrupt_of = current.run_id
            new_run.client_context = client_context
            self._runs[new_run.run_id] = new_run
            self._prune_locked()
            token = "int_" + uuid.uuid4().hex[:12]
            deadline = time.monotonic() + max(0.05, self.config.cancel_grace_s)
            req = InterruptRequest(token=token, target_run=new_run, deadline=deadline)
            current.interrupt_request = req
            timer = threading.Timer(
                max(0.0, deadline - time.monotonic()),
                self._on_interrupt_timeout,
                args=(current, token),
            )
            timer.daemon = True
            req.timer = timer
            timer.start()
            payload = self._run_started_payload(new_run, session, continued=True)
            payload["state"] = INTERRUPT_PENDING_STATE
            payload["mode"] = "interrupt"
            payload["interrupt_requested"] = True
            payload["interrupt_of"] = current.run_id
            payload["queued"] = False
            session_id = session.session_id
            self.cond.notify_all()
        sent = acp.notify("session/cancel", {"sessionId": session_id})
        if not sent:
            with self.lock:
                req_now = current.interrupt_request
                if req_now is not None and req_now.token == token:
                    self._fail_pending_interrupt_locked(
                        current,
                        "interrupt_not_confirmed",
                        "无法向原会话发送 session/cancel，interrupt 新消息未发送",
                    )
        return payload

    def _try_reuse_idle_session(
        self,
        workspace_id: str,
        target_cwd: str,
        text: str,
        model: str,
        effort: str | None,
        team: bool = False,
        client_context: Any = None,
        checks: list[str] | None = None,
        interactive_enabled: bool = False,
        delivery: str | None = None,
    ) -> dict[str, Any] | None:
        with self.lock:
            candidates = [
                session
                for session in self._sessions.values()
                if session.workspace_id == workspace_id
                and session.cwd == target_cwd
                and session.model == model
                and session.effort == effort
                and session.team == team
                and (session.active_run is None or session.active_run.state in TERMINAL_STATES)
            ]
            candidates.sort(key=lambda session: (session.last_used, session.seq), reverse=True)
        for session in candidates:
            if not session.setup_lock.acquire(blocking=False):
                continue
            try:
                # Revalidate the stored path immediately before reuse; never expand scope.
                try:
                    checked = self._resolve_cwd(session.cwd)
                except BatonError:
                    continue
                if checked != session.cwd or checked != target_cwd:
                    continue
                with self.lock:
                    current = session.active_run
                    if current is not None and current.state not in TERMINAL_STATES:
                        continue
                    need_resume = session.acp is None or not session.acp.alive
                if need_resume:
                    try:
                        self._resume_session(session)
                    except BatonError:
                        continue
                with self.lock:
                    current = session.active_run
                    if current is not None and current.state not in TERMINAL_STATES:
                        continue
                return self._start_run(
                    session,
                    text,
                    continued=True,
                    client_context=client_context,
                    checks=checks,
                    interactive_enabled=interactive_enabled,
                    delivery=delivery,
                )
            finally:
                session.setup_lock.release()
        return None

    def send(
        self,
        task: Any = None,
        cwd: Any = None,
        session_id: Any = None,
        workspace_id: Any = None,
        new_session: Any = None,
        workspace_name: Any = None,
        model: Any = None,
        effort: Any = None,
        message: Any = None,
        reasoning_effort: Any = None,
        mode: Any = None,
        team: Any = None,
        checks: Any = None,
        interactive: Any = None,
        client_context: Any = None,
        delivery: Any = None,
        expected_cwd: Any = None,
    ) -> dict[str, Any]:
        self._require_ready()
        normalized_delivery = efficiency.normalize_delivery(delivery)
        expected_key = efficiency.expected_cwd_key(expected_cwd)
        if message is not None:
            if task is not None and task != message:
                raise BatonError("conflicting_inputs", "task 与 message 不一致；请只提供一个")
            if task is None:
                task = message
        text = self._task_to_text(task)
        normalized_mode = self._normalize_mode(mode)
        if normalized_mode == "interrupt" and session_id is None:
            raise BatonError(
                "invalid_params",
                "mode=interrupt 需要显式 session_id，且仅能用于正在执行回合的忙会话",
            )
        if team is not None and not isinstance(team, bool):
            raise BatonError("invalid_params", "team 必须是布尔值")
        if interactive is not None and not isinstance(interactive, bool):
            raise BatonError("invalid_params", "interactive 必须是布尔值")
        interactive_enabled = bool(interactive) if interactive is not None else False
        checks_list = self._parse_checks_arg(checks)
        team_new = bool(team) if team is not None else False
        if new_session is not None and not isinstance(new_session, bool):
            raise BatonError("invalid_params", "new_session 必须是布尔值")
        model_arg = self._normalize_model_arg(model)
        effort_arg = self._merge_effort_args(effort, reasoning_effort)
        self._check_config_conflict(model_arg, effort_arg)
        desired_model: str | None = None
        desired_effort: str | None = None
        if session_id is None:
            desired_model, desired_effort = self._resolve_new_selection(model_arg, effort_arg)
        if workspace_name is not None:
            if cwd is not None or workspace_id is not None or session_id is not None:
                raise BatonError(
                    "conflicting_inputs",
                    "workspace_name 与 cwd/workspace_id/session_id 互斥",
                )
            workspace_name = _validate_workspace_name(workspace_name)
            if expected_key is not None:
                # With an explicit expected_cwd, never create a workspace as a
                # side effect: it must already exist and match exactly.
                _, existing_path, _ = self._ensure_workspace_by_name(
                    workspace_name, create=False
                )
                self._check_expected_cwd(expected_key, existing_path)
            workspace_id, _, _ = self._ensure_workspace_by_name(workspace_name, create=True)
        if session_id is not None:
            if not isinstance(session_id, str) or not session_id:
                raise BatonError("invalid_params", "session_id 必须是非空字符串")
            if new_session is True:
                raise BatonError("conflicting_inputs", "session_id 与 new_session=true 冲突")
            ws_id: str | None = None
            if workspace_id is not None:
                ws_id, _ = self._workspace_by_id(workspace_id)
            lock_held_by_restore = False
            with self.lock:
                session = self._sessions.get(session_id)
            if session is None:
                with self._history_restore_lock:
                    with self.lock:
                        session = self._sessions.get(session_id)
                    if session is None:
                        if self._history_store is not None and expected_key is not None:
                            # Validate expected_cwd from persisted metadata before
                            # restoring/spawning anything for a historical session.
                            try:
                                entry = self._history_store.get(session_id)
                            except HistoryError:
                                entry = None
                            if entry is not None:
                                entry_cwd = self._resolve_cwd(entry["cwd"])
                                self._check_expected_cwd(expected_key, entry_cwd)
                        session = self._restore_history_session(
                            session_id,
                            cwd_arg=cwd,
                            ws_id=ws_id,
                            model_arg=model_arg,
                            effort_arg=effort_arg,
                            team_arg=team,
                        )
                        if session is None:
                            raise BatonError(
                                "session_not_found", f"未找到本服务创建的会话: {session_id}"
                            )
                        lock_held_by_restore = True
            if not lock_held_by_restore:
                if not session.setup_lock.acquire(blocking=False):
                    with self.lock:
                        current = session.active_run
                        busy = current is not None and current.state not in TERMINAL_STATES
                    if busy and normalized_mode == "followup":
                        self._check_session_target(
                            session,
                            cwd=cwd,
                            ws_id=ws_id,
                            model_arg=model_arg,
                            effort_arg=effort_arg,
                            team_arg=team,
                            expected_key=expected_key,
                        )
                        return self._enqueue_run(
                            session,
                            text,
                            client_context=client_context,
                            checks=checks_list,
                            interactive_enabled=interactive_enabled,
                            delivery=normalized_delivery,
                        )
                    if normalized_mode == "interrupt":
                        raise BatonError(
                            "interrupt_unavailable", "会话正在建立或恢复中，无法 interrupt"
                        )
                    raise BatonError("session_busy", "会话正在建立或恢复中")
            try:
                self._check_session_target(
                    session,
                    cwd=cwd,
                    ws_id=ws_id,
                    model_arg=model_arg,
                    effort_arg=effort_arg,
                    team_arg=team,
                    expected_key=expected_key,
                )
                with self.lock:
                    current = session.active_run
                    busy = current is not None and current.state not in TERMINAL_STATES
                if busy:
                    if normalized_mode == "followup":
                        return self._enqueue_run(
                            session,
                            text,
                            client_context=client_context,
                            checks=checks_list,
                            interactive_enabled=interactive_enabled,
                            delivery=normalized_delivery,
                        )
                    if normalized_mode == "interrupt":
                        return self._request_interrupt(
                            session,
                            text,
                            checks=checks_list,
                            interactive_enabled=interactive_enabled,
                            client_context=client_context,
                            delivery=normalized_delivery,
                        )
                    raise BatonError("session_busy", f"会话正在运行 run_id={current.run_id}")
                if normalized_mode == "interrupt":
                    raise BatonError(
                        "interrupt_unavailable",
                        "会话当前不忙；mode=interrupt 只允许用于正在执行回合的忙会话",
                    )
                self._check_duplicate_for_project(session.cwd, text)
                need_resume = session.acp is None or not session.acp.alive
                if need_resume:
                    self._resume_session(session)
                return self._start_run(
                    session,
                    text,
                    continued=True,
                    client_context=client_context,
                    checks=checks_list,
                    interactive_enabled=interactive_enabled,
                    delivery=normalized_delivery,
                )
            finally:
                session.setup_lock.release()
        if workspace_id is not None:
            ws_id, root = self._workspace_by_id(workspace_id)
            target = self._resolve_cwd(str(root) if cwd is None else cwd)
            owner = self._workspace_owner(Path(target))
            if owner is None or owner[0] != ws_id:
                raise BatonError("workspace_cwd_mismatch", "cwd 不在指定 workspace_id 对应的根目录内")
            self._check_expected_cwd(expected_key, target)
            self._check_duplicate_for_project(target, text)
            if new_session is not True:
                reused = self._try_reuse_idle_session(
                    ws_id,
                    target,
                    text,
                    desired_model,
                    desired_effort,
                    team=team_new,
                    client_context=client_context,
                    checks=checks_list,
                    interactive_enabled=interactive_enabled,
                    delivery=normalized_delivery,
                )
                if reused is not None:
                    return reused
            session = self._create_new_session(
                target, model=desired_model, effort=desired_effort, team=team_new
            )
            try:
                return self._start_run(
                    session,
                    text,
                    continued=False,
                    client_context=client_context,
                    checks=checks_list,
                    interactive_enabled=interactive_enabled,
                    delivery=normalized_delivery,
                )
            finally:
                session.setup_lock.release()
        if new_session is False:
            raise BatonError(
                "new_session_requires_workspace",
                "未指定 workspace_id 时没有复用目标，默认就是新建独立会话",
            )
        resolved = self._resolve_cwd(cwd)
        self._check_expected_cwd(expected_key, resolved)
        self._check_duplicate_for_project(resolved, text)
        session = self._create_new_session(
            resolved, model=desired_model, effort=desired_effort, team=team_new
        )
        try:
            return self._start_run(
                session,
                text,
                continued=False,
                client_context=client_context,
                checks=checks_list,
                interactive_enabled=interactive_enabled,
                delivery=normalized_delivery,
            )
        finally:
            session.setup_lock.release()

    def _clamp_timeout(self, timeout_s: Any) -> float:
        if timeout_s is None:
            return self.config.wait_max_s
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
            raise BatonError("invalid_params", "timeout_s 必须是数字")
        value = float(timeout_s)
        if value != value or value in (float("inf"), float("-inf")):
            raise BatonError("invalid_params", "timeout_s 必须是有限数字")
        if value <= 0:
            return 0.0
        return min(value, self.config.wait_max_s)

    def _resolve_targets(
        self, run_id: Any, run_ids: Any, session_id: Any
    ) -> list[str]:
        provided = sum(x is not None for x in (run_id, run_ids, session_id))
        if provided != 1:
            raise BatonError("invalid_params", "必须且只能提供 run_id、run_ids、session_id 之一")
        if run_id is not None:
            if not isinstance(run_id, str) or not run_id:
                raise BatonError("invalid_params", "run_id 必须是非空字符串")
            ids = [run_id]
        elif run_ids is not None:
            if not isinstance(run_ids, list) or not run_ids or not all(isinstance(x, str) and x for x in run_ids):
                raise BatonError("invalid_params", "run_ids 必须是非空字符串数组")
            if len(run_ids) > 64:
                raise BatonError("invalid_params", "run_ids 最多 64 个")
            ids = list(dict.fromkeys(run_ids))
        else:
            if not isinstance(session_id, str) or not session_id:
                raise BatonError("invalid_params", "session_id 必须是非空字符串")
            with self.lock:
                session = self._sessions.get(session_id)
                if session is None:
                    raise BatonError("session_not_found", f"未找到会话: {session_id}")
                run = session.active_run
                if run is None and session.last_run_id is not None:
                    run = self._runs.get(session.last_run_id)
                if run is None:
                    raise BatonError("run_not_found", f"会话尚无任务: {session_id}")
                ids = [run.run_id]
        with self.lock:
            missing = [r for r in ids if r not in self._runs]
        if missing:
            raise BatonError("run_not_found", f"未找到任务: {missing[0]}")
        return ids

    def wait(
        self,
        run_id: Any = None,
        run_ids: Any = None,
        session_id: Any = None,
        timeout_s: Any = None,
        client_context: Any = None,
    ) -> dict[str, Any]:
        ids = self._resolve_targets(run_id, run_ids, session_id)
        registered = False
        if isinstance(client_context, dict):
            with self.lock:
                client_context["run_ids"] = tuple(ids)
                for rid in ids:
                    run = self._runs.get(rid)
                    if run is not None and client_context not in run.wait_contexts:
                        run.wait_contexts.append(client_context)
                self.cond.notify_all()
            registered = True
        timeout = self._clamp_timeout(timeout_s)
        deadline = time.monotonic() + timeout
        try:
            with self.cond:
                while True:
                    ended = [
                        self._compact_run_locked(self._runs[r], self.config.max_final_chars)
                        for r in ids
                        if self._runs[r].state in TERMINAL_STATES
                        or self._runs[r].state == "needs_input"
                    ]
                    if ended:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self.cond.wait(min(remaining, 1.0))
                still = []
                for r in ids:
                    run = self._runs[r]
                    if run.state not in TERMINAL_STATES:
                        still.append({"run_id": run.run_id, "session_id": run.session.session_id, "state": run.state})
                return {"timed_out": not ended, "ended": ended, "still_running": still}
        finally:
            if registered:
                with self.lock:
                    client_context["active"] = False
                    for rid in ids:
                        run = self._runs.get(rid)
                        if run is not None and client_context in run.wait_contexts:
                            run.wait_contexts.remove(client_context)
                    self.cond.notify_all()

    def dispatch(
        self,
        task: Any = None,
        cwd: Any = None,
        session_id: Any = None,
        workspace_id: Any = None,
        new_session: Any = None,
        workspace_name: Any = None,
        wait_timeout_s: Any = None,
        model: Any = None,
        effort: Any = None,
        message: Any = None,
        reasoning_effort: Any = None,
        mode: Any = None,
        team: Any = None,
        checks: Any = None,
        interactive: Any = None,
        client_context: Any = None,
        delivery: Any = None,
        expected_cwd: Any = None,
    ) -> dict[str, Any]:
        sent = self.send(
            task,
            cwd=cwd,
            session_id=session_id,
            workspace_id=workspace_id,
            new_session=new_session,
            workspace_name=workspace_name,
            model=model,
            effort=effort,
            message=message,
            reasoning_effort=reasoning_effort,
            mode=mode,
            team=team,
            checks=checks,
            interactive=interactive,
            client_context=client_context,
            delivery=delivery,
            expected_cwd=expected_cwd,
        )
        try:
            continued = bool(sent.get("continued_session"))
            run_id = sent["run_id"]
            timeout = self._clamp_timeout(wait_timeout_s)
            result = self.wait(run_id=run_id, timeout_s=timeout)
            if result["ended"]:
                out = result["ended"][0]
                out["wait_timed_out"] = False
                out["continued_session"] = continued
                return out
            with self.lock:
                run = self._runs.get(run_id)
                if run is None:
                    raise BatonError("run_not_found", f"未找到任务: {run_id}")
                out = self._compact_run_locked(run, self.config.max_status_chars)
            out["wait_timed_out"] = True
            out["continued_session"] = continued
            return out
        finally:
            if isinstance(client_context, dict):
                client_context["active"] = False

    def status(self, run_id: Any = None, session_id: Any = None) -> dict[str, Any]:
        if run_id is not None and session_id is not None:
            raise BatonError("invalid_params", "不能同时提供 run_id 和 session_id")
        with self.lock:
            if run_id is not None:
                if not isinstance(run_id, str) or not run_id:
                    raise BatonError("invalid_params", "run_id 必须是非空字符串")
                run = self._runs.get(run_id)
                if run is None:
                    raise BatonError("run_not_found", f"未找到任务: {run_id}")
                return self._compact_run_locked(run, self.config.max_status_chars)
            if session_id is not None:
                if not isinstance(session_id, str) or not session_id:
                    raise BatonError("invalid_params", "session_id 必须是非空字符串")
                session = self._sessions.get(session_id)
                if session is None:
                    raise BatonError("session_not_found", f"未找到会话: {session_id}")
                run = session.active_run
                if run is None and session.last_run_id is not None:
                    run = self._runs.get(session.last_run_id)
                out: dict[str, Any] = {
                    "session_id": session.session_id,
                    "cwd": session.cwd,
                    "title": session.title,
                    "backend": session.backend,
                    "model": session.model,
                    "effort": session.effort,
                    "team": session.team,
                    "team_requested": session.team,
                    "team_guaranteed": False,
                    "child_alive": bool(session.acp is not None and session.acp.alive),
                    "active_run_id": session.active_run.run_id if session.active_run is not None else None,
                    "last_run_id": session.last_run_id,
                    "queue_length": len(session.queue),
                    "queued_runs": [
                        {
                            "run_id": queued.run_id,
                            "state": queued.state,
                            "queue_position": index + 1,
                            "message_preview": queued.prompt_preview,
                            "created_at": _iso_utc(queued.created_wall),
                        }
                        for index, queued in enumerate(session.queue)
                    ],
                }
                if session.team:
                    out["team_note"] = (
                        "仅请求新 ACP 会话使用官方 --swarm --subagent-permission-mode default；"
                        "不保证实际组队、子代理创建或任务拆分"
                    )
                if run is not None:
                    out["run"] = self._compact_run_locked(run, self.config.max_status_chars)
                return out
            active = []
            recent = []
            for run in self._runs.values():
                if run.state not in TERMINAL_STATES:
                    active.append(self._compact_run_locked(run, self.config.max_status_chars))
            terminal = [r for r in self._runs.values() if r.state in TERMINAL_STATES]
            for run in terminal[-8:]:
                recent.append(
                    {"run_id": run.run_id, "session_id": run.session.session_id, "state": run.state}
                )
            return {
                "backend": self.config.backend,
                "sessions": len(self._sessions),
                "active_runs": active,
                "recent_runs": recent,
            }

    def cancel(self, run_id: Any = None, session_id: Any = None) -> dict[str, Any]:
        if run_id is not None and session_id is not None:
            raise BatonError("invalid_params", "不能同时提供 run_id 和 session_id")
        if run_id is None and session_id is None:
            raise BatonError("invalid_params", "需要提供 run_id 或 session_id")
        if run_id is not None:
            if not isinstance(run_id, str) or not run_id:
                raise BatonError("invalid_params", "run_id 必须是非空字符串")
            with self.lock:
                run = self._runs.get(run_id)
                if run is None:
                    raise BatonError("run_not_found", f"未找到任务: {run_id}")
            return self._cancel_run(run)
        if not isinstance(session_id, str) or not session_id:
            raise BatonError("invalid_params", "session_id 必须是非空字符串")
        with self.lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise BatonError("session_not_found", f"未找到会话: {session_id}")
            active = session.active_run
        if active is not None and active.state not in TERMINAL_STATES:
            return self._cancel_run(active)
        if not session.setup_lock.acquire(blocking=False):
            raise BatonError("session_busy", "会话正在建立或恢复中")
        try:
            removed: list[str] = []
            with self.lock:
                if session.active_run is not None and session.active_run.state not in TERMINAL_STATES:
                    active = session.active_run
                else:
                    active = None
                    removed = self._drop_queue_locked(
                        session, "queue_cancelled", "会话取消，排队任务已丢弃"
                    )
                    acp = session.acp
                    session.acp = None
                    if acp is not None:
                        self._acp_sessions.pop(acp, None)
            if active is not None:
                # Avoid holding setup_lock while waiting for cancellation? It is fine:
                # run worker does not acquire setup_lock.
                return self._cancel_run(active)
            if acp is not None:
                acp.close(self.config.kill_grace_s)
            with self.lock:
                if session.acp is None:
                    session.idle_since = time.monotonic()
                child_alive = bool(session.acp is not None and session.acp.alive)
            out = {
                "session_id": session_id,
                "state": "idle",
                "closed": acp is not None,
                "child_alive": child_alive,
            }
            if removed:
                out["removed_from_queue"] = removed
            return out
        finally:
            session.setup_lock.release()

    def _cancel_run(self, run: Run) -> dict[str, Any]:
        removed: list[str] = []
        requested_run = run
        wait_run: Run | None = None
        with self.lock:
            if run.state in TERMINAL_STATES:
                session = run.session
                cooldown = session.interrupt_cooldown
                if cooldown is not None and cooldown.old_run is run:
                    self._clear_interrupt_cooldown_locked(session)
                    pending_new = cooldown.new_run
                    if pending_new.state == INTERRUPT_PENDING_STATE:
                        pending_new.cancel_requested = True
                        pending_new.cancel_event.set()
                        self._finish_run(
                            pending_new,
                            "cancelled",
                            "cancelled",
                            "interrupt 新消息已取消",
                        )
                    return self._compact_run_locked(run, self.config.max_final_chars)
                return self._compact_run_locked(run, self.config.max_final_chars)
            session = run.session
            if run.state == INTERRUPT_PENDING_STATE:
                run.cancel_requested = True
                run.cancel_event.set()
                old = self._runs.get(run.interrupt_of) if run.interrupt_of else None
                if old is not None and old.interrupt_request is not None:
                    req = old.interrupt_request
                    if req.target_run is run:
                        old.interrupt_request = None
                        if req.timer is not None:
                            req.timer.cancel()
                            req.timer = None
                if run.state not in TERMINAL_STATES:
                    self._finish_run(
                        run, "cancelled", "cancelled", "interrupt 新消息已取消"
                    )
                if old is not None and old.state not in TERMINAL_STATES:
                    old.cancel_requested = True
                    old.cancel_event.set()
                    self._signal_pending_approval_locked(old)
                    removed = self._drop_queue_locked(
                        session, "queue_cancelled", "任务已取消，排队任务已丢弃"
                    )
                    wait_run = old
                    acp = session.acp
                    session_id = session.session_id
                else:
                    out = self._compact_run_locked(run, self.config.max_final_chars)
                    if removed:
                        out["removed_from_queue"] = removed
                    return out
            elif run.state == "queued" and run in session.queue:
                session.queue.remove(run)
                self._mark_queued_cancelled_locked(run, "cancelled", "排队任务已取消")
                return self._compact_run_locked(run, self.config.max_final_chars)
            elif run.state == "needs_input":
                run.cancel_requested = True
                run.cancel_event.set()
                run.pending_question = None
                if run.timer is not None:
                    run.timer.cancel()
                    run.timer = None
                removed = self._drop_queue_locked(
                    session, "queue_cancelled", "任务已取消，排队任务已丢弃"
                )
                self._finish_run(run, "cancelled", "cancelled", "任务已取消")
                out = self._compact_run_locked(run, self.config.max_final_chars)
                if removed:
                    out["removed_from_queue"] = removed
                return out
            else:
                run.cancel_requested = True
                run.cancel_event.set()
                self._signal_pending_approval_locked(run)
                removed = self._drop_queue_locked(
                    session, "queue_cancelled", "任务已取消，排队任务已丢弃"
                )
                acp = session.acp
                session_id = session.session_id
                wait_run = run
        if wait_run is None:
            return self._compact_run_locked(requested_run, self.config.max_final_chars)
        if acp is not None and acp.alive:
            acp.notify("session/cancel", {"sessionId": session_id})
        if not wait_run.event.wait(self.config.cancel_grace_s):
            if acp is not None:
                acp.close(self.config.kill_grace_s)
            if not wait_run.event.wait(max(0.2, self.config.kill_grace_s + 0.5)):
                self._finish_run(
                    wait_run, "cancelled", "cancelled", "任务已取消；子进程已终止"
                )
        with self.lock:
            check_worker = (
                wait_run.worker if wait_run.checks_running else None
            )
        if check_worker is not None and check_worker is not threading.current_thread():
            check_worker.join(timeout=max(1.0, self.config.kill_grace_s + 0.5))
        with self.lock:
            out = self._compact_run_locked(requested_run, self.config.max_final_chars)
            if removed:
                out["removed_from_queue"] = removed
            return out

    def _compact_run_locked(self, run: Run, text_limit: int) -> dict[str, Any]:
        end = run.finished_at if run.finished_at is not None else time.monotonic()
        start = run.started_at if run.started_at is not None else run.created_at
        terminal = run.state in TERMINAL_STATES
        out: dict[str, Any] = {
            "run_id": run.run_id,
            "session_id": run.session.session_id,
            "state": run.state,
            "cwd": run.session.cwd,
            "backend": run.session.backend,
            "model": run.session.model,
            "effort": run.session.effort,
            "team": run.session.team,
            "team_requested": run.session.team,
            "team_guaranteed": False,
            "interactive": run.interactive,
            "elapsed_ms": max(0, int((end - start) * 1000)),
        }
        if run.delivery:
            out["delivery"] = run.delivery
        if run.session.team:
            out["team_note"] = (
                "仅请求新 ACP 会话使用官方 --swarm --subagent-permission-mode default；"
                "不保证实际组队、子代理创建或任务拆分"
            )
        if run.mode == "interrupt" or run.interrupt_of is not None:
            out["mode"] = "interrupt"
            if run.interrupt_of is not None:
                out["interrupt_of"] = run.interrupt_of
        if (
            run.interrupt_cooldown is not None
            and run.state == INTERRUPT_PENDING_STATE
        ):
            out["cooldown"] = True
            out["cooldown_remaining_ms"] = max(
                0, int((run.interrupt_cooldown.deadline - time.monotonic()) * 1000)
            )
        if run.stop_reason is not None:
            out["stop_reason"] = run.stop_reason
        text, truncated, _original = run.get_text(text_limit)
        if terminal:
            out["final_text"] = text
        elif run.state == "needs_input":
            out["final_text"] = text
            out["needs_input"] = "answer"
            if run.pending_question is not None:
                out["question"] = dict(run.pending_question)
        else:
            if text:
                out["progress_text"] = text
        if truncated:
            out["truncated"] = True
        if run.tool_calls:
            calls = list(run.tool_calls.values())
            shown = calls[-self.config.max_tool_calls :]
            out["tool_calls"] = [dict(item) for item in shown]
            if run.tool_calls_seen > len(shown):
                out["tool_call_count"] = run.tool_calls_seen
        if run.pending_approval is not None:
            out["pending_approval"] = run.pending_approval.compact_status()
        if run.approvals:
            out["approval"] = run.approvals[0].compact()
            for record in reversed(run.approvals):
                if (record.reason or "").startswith("silent_reject:"):
                    out["silent_rejection"] = {"reason": record.reason, "retry": False}
                    break
            if len(run.approvals) > 1:
                out["approval_count"] = len(run.approvals)
        if run.usage is not None:
            out["usage"] = {k: v for k, v in run.usage.items() if k != "metering"}
        if run.checks_results is not None:
            out["checks"] = [dict(item) for item in run.checks_results]
            out["checks_ok"] = bool(
                run.checks_results and len(run.checks_results) == len(run.checks)
                and all(item.get("ok") is True for item in run.checks_results)
            )
        elif run.checks:
            out["checks_requested"] = list(run.checks)
        if run.approval_reminder:
            out["approval_reminder"] = run.approval_reminder
            out["approval_failure_streak"] = run.approval_failure_streak
        evidence = efficiency.change_evidence(run)
        if evidence:
            out["change_evidence"] = evidence
        if run.error_code is not None:
            out["error"] = {"code": run.error_code, "message": run.error_message or run.error_code}
        return out

    # ---------------- in-memory efficiency statistics ----------------
    def _select_usage_records_locked(
        self,
        run_id: Any = None,
        session_id: Any = None,
        workspace_id: Any = None,
        since: Any = None,
        until: Any = None,
    ) -> tuple[
        dict[str, str],
        list[dict[str, Any]],
        int,
        bool,
        dict[str, Any],
    ]:
        filters = efficiency.validate_usage_filter(run_id, session_id, workspace_id)
        since_ts = _usage_window_bound(since, "since")
        until_ts = _usage_window_bound(until, "until")
        if since_ts is not None and until_ts is not None and since_ts >= until_ts:
            raise BatonError("invalid_params", "since 必须早于 until")
        if since is not None:
            filters["since"] = since
        if until is not None:
            filters["until"] = until
        windowed = since_ts is not None or until_ts is not None
        now = time.monotonic()
        memory_records: list[dict[str, Any]] = []
        memory_ids: set[str] = set()
        for run in self._runs.values():
            memory_ids.add(run.run_id)
            if "run_id" in filters and run.run_id != filters["run_id"]:
                continue
            if "session_id" in filters and run.session.session_id != filters["session_id"]:
                continue
            if "workspace_id" in filters and run.session.workspace_id != filters["workspace_id"]:
                continue
            if windowed:
                if run.state not in TERMINAL_STATES or run.finished_wall is None:
                    continue
                finished_ts = _parse_iso_time(_usage_utc(run.finished_wall))
                if finished_ts is None:
                    continue
                if since_ts is not None and finished_ts < since_ts:
                    continue
                if until_ts is not None and finished_ts >= until_ts:
                    continue
            row = efficiency.run_record(run, now=now)
            if run.state in TERMINAL_STATES:
                row.update(ledger.checks_snapshot(run))
                row["finished_at"] = _usage_utc(run.finished_wall) if run.finished_wall is not None else None
                row["summary"] = ledger.run_summary(row)
            memory_records.append(row)

        ledger_records, ledger_read_ok, ledger_error = self._load_ledger_records()
        ledger_only: list[dict[str, Any]] = []
        if ledger_read_ok:
            for record in ledger_records:
                rid = record.get("run_id")
                if not isinstance(rid, str) or rid in memory_ids:
                    continue
                if "run_id" in filters and rid != filters["run_id"]:
                    continue
                if "session_id" in filters and record.get("session_id") != filters["session_id"]:
                    continue
                if "workspace_id" in filters and record.get("workspace_id") != filters["workspace_id"]:
                    continue
                if windowed:
                    finished_ts = _parse_iso_time(record.get("finished_at"))
                    if finished_ts is None:
                        continue
                    if since_ts is not None and finished_ts < since_ts:
                        continue
                    if until_ts is not None and finished_ts >= until_ts:
                        continue
                ledger_only.append(record)
        # Keep oldest-first ordering so existing ``reversed(records)`` in
        # task_summary remains newest-first: memory runs are newer than
        # ledger-only records (they are either from an earlier process or
        # have been evicted from the in-memory window).
        records = list(reversed(ledger_only)) + memory_records
        ledger_unique = len(
            {
                str(record.get("run_id"))
                for record in ledger_records
                if str(record.get("run_id")) not in memory_ids
            }
        )
        retained = len(memory_ids) + ledger_unique
        ledger_used = self._ledger_store is not None and ledger_read_ok
        meta = self._ledger_payload_fields(
            ledger_error,
            ledger_retained=(len(ledger_records) if ledger_read_ok else None),
        )
        return filters, records, retained, ledger_used, meta

    def _usage_payload(
        self,
        run_id: Any = None,
        session_id: Any = None,
        workspace_id: Any = None,
        since: Any = None,
        until: Any = None,
    ) -> dict[str, Any]:
        with self.lock:
            filters, records, retained, ledger_used, meta = self._select_usage_records_locked(
                run_id, session_id, workspace_id, since, until
            )
            summary = efficiency.aggregate_records(records)
        note = _usage_note(ledger_used)
        out: dict[str, Any] = {
            "memory_only": not ledger_used,
            "filters": filters,
            "retained_runs": retained,
            "max_runs": MAX_RUNS,
            "note": note,
        }
        out.update(meta)
        out.update(summary)
        return out

    def usage(
        self,
        run_id: Any = None,
        session_id: Any = None,
        workspace_id: Any = None,
        since: Any = None,
        until: Any = None,
    ) -> dict[str, Any]:
        return self._usage_payload(run_id, session_id, workspace_id, since, until)

    def usage_report(
        self,
        session_id: Any = None,
        workspace_id: Any = None,
        since: Any = None,
        until: Any = None,
        compact: Any = None,
    ) -> dict[str, Any]:
        if compact is not None and not isinstance(compact, bool):
            raise BatonError("invalid_params", "compact 必须是布尔值")
        with self.lock:
            filters, records, retained, ledger_used, meta = self._select_usage_records_locked(
                None, session_id, workspace_id, since, until
            )
            totals = efficiency.aggregate_records(records)
        note = _usage_note(ledger_used)
        if compact is True:
            checks = _checks_totals(records)
            measured = totals["usage_metering"]
            costs = measured["cost_snapshots"]
            compact_totals = {
                "turn_usage": {
                    key: measured["turn_usage"][key]
                    for key in ("reported_runs", "runs_without_reported_turn_usage",
                                "field_totals", "field_report_counts")
                },
                "cost_snapshots": {
                    "count": len(costs["items"]), "currencies": costs["currencies"],
                    "is_bill": False,
                },
                "dispatches": totals["dispatches"],
                "state_counts": totals["state_counts"],
                "result_chars": totals["result_chars"],
                "checks_passed": checks["passed"],
                "checks_failed": checks["failed"],
                "checks_not_run": checks["not_run"],
                "checks": {
                    "passed": checks["passed"],
                    "failed": checks["failed"],
                    "not_run": checks["not_run"],
                },
                "delivery_metrics": totals["delivery_metrics"],
            }
            out: dict[str, Any] = {
                "memory_only": not ledger_used,
                "filters": filters,
                "retained_runs": retained,
                "max_runs": MAX_RUNS,
                "note": note,
                "compact": True,
                "totals": compact_totals,
            }
            out.update(meta)
            return out
        by_session: dict[str, list[dict[str, Any]]] = {}
        by_workspace: dict[str, list[dict[str, Any]]] = {}
        session_meta: dict[str, dict[str, str]] = {}
        for record in records:
            sid = str(record["session_id"])
            wid = str(record["workspace_id"])
            by_session.setdefault(sid, []).append(record)
            by_workspace.setdefault(wid, []).append(record)
            session_meta.setdefault(
                sid,
                {
                    "session_id": sid,
                    "workspace_id": wid,
                    "cwd": str(record["cwd"]),
                },
            )
        session_rows: list[dict[str, Any]] = []
        for sid in sorted(by_session):
            row: dict[str, Any] = dict(session_meta[sid])
            row.update(efficiency.aggregate_records(by_session[sid]))
            session_rows.append(row)
        workspace_rows: list[dict[str, Any]] = []
        for wid in sorted(by_workspace):
            rows = by_workspace[wid]
            row = {
                "workspace_id": wid,
                "cwds": sorted({str(item["cwd"]) for item in rows}),
            }
            row.update(efficiency.aggregate_records(rows))
            workspace_rows.append(row)
        out: dict[str, Any] = {
            "memory_only": not ledger_used,
            "filters": filters,
            "retained_runs": retained,
            "max_runs": MAX_RUNS,
            "note": note,
            "totals": totals,
            "by_session": session_rows,
            "by_workspace": workspace_rows,
        }
        out.update(meta)
        return out

    def task_summary(
        self,
        run_id: Any = None,
        session_id: Any = None,
        workspace_id: Any = None,
        limit: Any = None,
        since: Any = None,
        until: Any = None,
    ) -> dict[str, Any]:
        lim = efficiency.validate_summary_limit(limit)
        with self.lock:
            filters, records, retained, ledger_used, meta = self._select_usage_records_locked(
                run_id, session_id, workspace_id, since, until
            )
            total_matched = len(records)
            selected = list(reversed(records))[:lim]
        out: dict[str, Any] = {
            "memory_only": not ledger_used,
            "filters": filters,
            "retained_runs": retained,
            "max_runs": MAX_RUNS,
            "total_matched": total_matched,
            "returned": len(selected),
            "tasks": selected,
        }
        out.update(meta)
        return out

    # ---------------- memory readback / queued updates / display titles ----------------
    def update_queued(
        self, run_id: Any = None, action: Any = None, message: Any = None
    ) -> dict[str, Any]:
        if not isinstance(run_id, str) or not run_id:
            raise BatonError("invalid_params", "run_id 必须是非空字符串")
        if not isinstance(action, str) or action not in ("edit", "remove", "steer"):
            raise BatonError("invalid_params", "action 必须是 edit、remove 或 steer")
        if action == "steer":
            raise BatonError(
                "steer_unsupported",
                "CodeBuddy ACP 桥不支持 steer：无法把排队消息插入正在执行的回合；"
                "可改用 mode=interrupt 取消当前回合并确认后续发新消息，或等待/使用 followup；排队消息保持不变",
            )
        new_text: str | None = None
        if action == "edit":
            if not isinstance(message, str) or not message.strip():
                raise BatonError("invalid_params", "action=edit 需要非空 message")
            if len(message) > self.config.max_task_chars:
                raise BatonError(
                    "task_too_large",
                    f"message 超过 {self.config.max_task_chars} 字符上限",
                )
            new_text = message
        with self.lock:
            run = self._runs.get(run_id)
            if run is None:
                raise BatonError("run_not_found", f"未找到任务: {run_id}")
            session = run.session
            if run.state != "queued" or run not in session.queue:
                raise BatonError(
                    "run_not_queued",
                    f"任务 {run_id} 当前状态为 {run.state}，只有排队中的任务可修改",
                )
            if action == "edit":
                assert new_text is not None
                run.prompt_text = new_text
                run.prompt_preview = new_text[:200]
                run.prompt_chars = len(new_text)
                return {
                    "run_id": run.run_id,
                    "session_id": session.session_id,
                    "state": run.state,
                    "action": "edit",
                    "message_preview": run.prompt_preview,
                }
            session.queue.remove(run)
            self._mark_queued_cancelled_locked(run, "cancelled", "排队任务已移除")
            out: dict[str, Any] = {
                "run_id": run.run_id,
                "session_id": session.session_id,
                "state": run.state,
                "action": "remove",
            }
            if run.error_code:
                out["error"] = {"code": run.error_code, "message": run.error_message or run.error_code}
            return out

    def list_runs(self, session_id: Any = None, limit: Any = None) -> dict[str, Any]:
        if limit is None:
            lim = 10
        else:
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > MAX_RUN_LIST_LIMIT:
                raise BatonError("invalid_params", f"limit 必须是 1..{MAX_RUN_LIST_LIMIT} 的整数")
            lim = limit
        if session_id is not None and (not isinstance(session_id, str) or not session_id):
            raise BatonError("invalid_params", "session_id 必须是非空字符串")
        rows: list[dict[str, Any]] = []
        with self.lock:
            for run in reversed(self._runs.values()):
                if session_id is not None and run.session.session_id != session_id:
                    continue
                if len(rows) >= lim:
                    break
                row: dict[str, Any] = {
                    "run_id": run.run_id,
                    "session_id": run.session.session_id,
                    "state": run.state,
                    "created_at": _iso_utc(run.created_wall),
                    "started_at": _iso_utc(run.started_wall),
                    "finished_at": _iso_utc(run.finished_wall),
                    "message_preview": run.prompt_preview,
                }
                if run.state == "queued" and run in run.session.queue:
                    row["queue_position"] = run.session.queue.index(run) + 1
                if run.state in TERMINAL_STATES:
                    text, truncated, _total = run.get_text(self.config.max_status_chars)
                    row["final_text"] = text
                    if truncated:
                        row["truncated"] = True
                if run.error_code:
                    row["error"] = {
                        "code": run.error_code,
                        "message": run.error_message or run.error_code,
                    }
                rows.append(row)
        ledger_records, ledger_read_ok, ledger_error = self._load_ledger_records()
        merged = list(rows)
        seen_ids = {row["run_id"] for row in merged}
        if ledger_read_ok:
            for record in ledger_records:
                if len(merged) >= lim:
                    break
                if session_id is not None and record.get("session_id") != session_id:
                    continue
                rid = record.get("run_id")
                if not isinstance(rid, str) or rid in seen_ids:
                    continue
                seen_ids.add(rid)
                summary = record.get("summary")
                merged.append(
                    {
                        "run_id": rid,
                        "session_id": record.get("session_id"),
                        "state": record.get("state"),
                        "finished_at": record.get("finished_at"),
                        "elapsed_ms": record.get("elapsed_ms"),
                        "result_chars": record.get("result_chars"),
                        "checks_status": record.get("checks_status"),
                        "checks_ok": record.get("checks_ok"),
                        "summary": (
                            dict(summary)
                            if isinstance(summary, dict)
                            else ledger.run_summary(record)
                        ),
                        "historical": True,
                        "source": "ledger",
                    }
                )
        out: dict[str, Any] = {"runs": merged[:lim]}
        out.update(
            self._ledger_payload_fields(
                ledger_error,
                ledger_retained=(len(ledger_records) if ledger_read_ok else None),
            )
        )
        return out

    def read_session(self, session_id: Any, last: Any = None) -> dict[str, Any]:
        if not isinstance(session_id, str) or not session_id:
            raise BatonError("invalid_params", "session_id 必须是非空字符串")
        if last is None:
            count = 10
        else:
            if (
                isinstance(last, bool)
                or not isinstance(last, int)
                or last < 1
                or last > MAX_SESSION_MESSAGE_LAST
            ):
                raise BatonError(
                    "invalid_params",
                    f"last 必须是 1..{MAX_SESSION_MESSAGE_LAST} 的整数",
                )
            count = last
        with self.lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise BatonError(
                    "session_not_found",
                    f"未找到本进程内存中的会话: {session_id}（cb_read_session 只读内存，不读取磁盘历史）",
                )
            messages: list[dict[str, Any]] = []
            for item in session.transcript[-count:]:
                copied = dict(item)
                if isinstance(copied.get("tools"), list):
                    copied["tools"] = list(copied["tools"])
                messages.append(copied)
            return {
                "session_id": session.session_id,
                "workspace_id": session.workspace_id,
                "cwd": session.cwd,
                "title": session.title,
                "model": session.model,
                "effort": session.effort,
                "in_memory": True,
                "total_messages": len(session.transcript),
                "text_limit": MAX_SESSION_MESSAGE_CHARS,
                "messages": messages,
            }

    def answer(
        self,
        run_id: Any = None,
        session_id: Any = None,
        answer: Any = None,
        option: Any = None,
        text: Any = None,
        question_id: Any = None,
    ) -> dict[str, Any]:
        if run_id is not None and session_id is not None:
            raise BatonError("invalid_params", "不能同时提供 run_id 和 session_id")
        if run_id is None and session_id is None:
            raise BatonError("invalid_params", "需要提供 run_id 或 session_id")
        if run_id is not None and (not isinstance(run_id, str) or not run_id):
            raise BatonError("invalid_params", "run_id 必须是非空字符串")
        if session_id is not None and (not isinstance(session_id, str) or not session_id):
            raise BatonError("invalid_params", "session_id 必须是非空字符串")
        if question_id is not None and (
            not isinstance(question_id, str) or not question_id
        ):
            raise BatonError("invalid_params", "question_id 必须是非空字符串")
        with self.lock:
            if run_id is not None:
                run = self._runs.get(run_id)
                if run is None:
                    raise BatonError("run_not_found", f"未找到任务: {run_id}")
                session = run.session
            else:
                session = self._sessions.get(session_id)
                if session is None:
                    raise BatonError(
                        "session_not_found",
                        f"未找到本进程内存中的会话: {session_id}",
                    )
                run = session.active_run
                if run is None and session.last_run_id is not None:
                    last = self._runs.get(session.last_run_id)
                    if last is not None and last.state == "needs_input":
                        run = last
                if run is None:
                    raise BatonError(
                        "no_pending_question", "会话当前没有等待回答的问题"
                    )
            if (
                run.state != "needs_input"
                or session.active_run is not run
                or run.pending_question is None
            ):
                raise BatonError(
                    "no_pending_question",
                    f"任务当前状态为 {run.state}，没有当前待回答问题；"
                    "cb_answer 只提交当前问题的选项或文字，不能用于审批",
                )
            question = run.pending_question
            if question_id is not None and question_id != question.get("id"):
                raise BatonError(
                    "question_mismatch",
                    "question_id 不是当前问题；过期问题或已取消任务的回答不会被提交",
                )
            try:
                resolved = interactive.resolve_answer(
                    question, answer=answer, option=option, text=text
                )
            except interactive.QuestionError as exc:
                raise BatonError(exc.code, exc.message)
            acp = session.acp
            if acp is None or not acp.alive:
                self._finish_run(
                    run,
                    "failed",
                    "acp_not_running",
                    "ACP 子进程未运行，无法在同一会话继续回答",
                )
                raise BatonError(
                    "acp_not_running", "ACP 子进程未运行，无法在同一会话继续回答"
                )
            run.pending_question = None
            continuation_prompt = interactive.build_answer_prompt(question, resolved)
            self._record_user_message_locked(run, "[回答] " + resolved["display"])
            run.reset_text()
            run.state = "running"
            session.last_state = "running"
            self._record_history(session)
            if run.timer is not None:
                run.timer.cancel()
                run.timer = None
            try:
                self._launch_run_worker_locked(
                    run, continuation_prompt, continuation=True
                )
            except Exception:
                self._finish_run(
                    run, "failed", "internal_error", "无法启动回答续跑线程"
                )
                raise BatonError("internal_error", "无法启动回答续跑线程")
            self.cond.notify_all()
            return {
                "run_id": run.run_id,
                "session_id": session.session_id,
                "state": run.state,
                "question_id": question.get("id"),
                "answered": resolved,
                "submitted": True,
                "continued": True,
                "continued_session": True,
                "interactive": True,
            }

    def session_activity(self, session_id: Any) -> dict[str, Any]:
        if not isinstance(session_id, str) or not session_id:
            raise BatonError("invalid_params", "session_id 必须是非空字符串")
        with self.lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise BatonError("session_not_found", f"未找到本进程内存中的会话: {session_id}")
            active = session.active_run
            if active is not None and active.state in TERMINAL_STATES:
                active = None
            bridge_runs: list[dict[str, Any]] = []
            if active is not None:
                bridge_runs.append(
                    {
                        "run_id": active.run_id,
                        "state": active.state,
                        "in_conversation": active.started_at is not None,
                    }
                )
            for queued in session.queue:
                if queued.state in TERMINAL_STATES:
                    continue
                bridge_runs.append(
                    {"run_id": queued.run_id, "state": queued.state, "in_conversation": False}
                )
            out: dict[str, Any] = {
                "session_id": session.session_id,
                "busy": bool(bridge_runs),
                "state": active.state if active is not None else ("queued" if bridge_runs else "idle"),
                "active_run_id": active.run_id if active is not None else None,
                "queue_length": len(session.queue),
                "queued_runs": [
                    {
                        "run_id": queued.run_id,
                        "state": queued.state,
                        "queue_position": index + 1,
                        "message_preview": queued.prompt_preview,
                        "created_at": _iso_utc(queued.created_wall),
                    }
                    for index, queued in enumerate(session.queue)
                ],
                "bridge_runs": bridge_runs,
                "child_alive": bool(session.acp is not None and session.acp.alive),
                "cwd": session.cwd,
                "title": session.title,
                "team": session.team,
                "team_requested": session.team,
                "team_guaranteed": False,
            }
            observed = active or self._runs.get(session.last_run_id)
            if observed is not None and observed.session is session:
                evidence = activity.delegation(observed)
                if session.team or evidence["observed_calls"]:
                    out["delegation"] = evidence
            if session.team:
                out["team_note"] = (
                    "仅请求新 ACP 会话使用官方 --swarm --subagent-permission-mode default；"
                    "不保证实际组队、子代理创建或任务拆分"
                )
            if active is not None and active.pending_approval is not None:
                out["pending_approval"] = active.pending_approval.compact_status()
            return out

    def rename_session(self, session_id: Any, title: Any) -> dict[str, Any]:
        if not isinstance(session_id, str) or not session_id:
            raise BatonError("invalid_params", "session_id 必须是非空字符串")
        new_title = _validate_display_title(title)
        with self._title_mutation_lock:
            with self.lock:
                session = self._sessions.get(session_id)
                if session is None:
                    raise BatonError(
                        "session_not_found",
                        f"未找到本进程内存中的会话: {session_id}（重命名仅支持内存中的会话）",
                    )
                session.title = new_title
                session_cwd = session.cwd
            titles_error = self._persist_session_title(
                session_id, session_cwd, new_title
            )
            out: dict[str, Any] = {
                "session_id": session_id,
                "title": new_title,
                "memory_only": titles_error is not None
                or self._titles_store is None,
            }
            if titles_error:
                out["titles_error"] = titles_error
            return out

    def rename_workspace(
        self, title: Any = None, workspace_id: Any = None, path: Any = None
    ) -> dict[str, Any]:
        new_title = _validate_display_title(title)
        wid: str | None = None
        if workspace_id is not None:
            if not isinstance(workspace_id, str) or not workspace_id:
                raise BatonError("invalid_params", "workspace_id 必须是非空字符串")
            wid, _root = self._workspace_by_id(workspace_id)
        elif path is not None:
            if not isinstance(path, str) or not path.strip() or "\x00" in path:
                raise BatonError("invalid_params", "path 必须是工作区目录的非空绝对路径")
            candidate = Path(path)
            if not candidate.is_absolute():
                raise BatonError("invalid_params", "path 必须是绝对路径")
            try:
                resolved = candidate.resolve(strict=True)
            except OSError:
                raise BatonError("workspace_not_found", f"未找到工作区: {path}")
            self._discover_workspace_home()
            with self._workspace_lock:
                for candidate_id, item in self._workspaces.items():
                    if item["path"] == str(resolved):
                        wid = candidate_id
                        break
            if wid is None:
                raise BatonError("workspace_not_found", f"未找到工作区: {path}")
        else:
            raise BatonError("invalid_params", "需要提供 workspace_id 或 path")
        with self._title_mutation_lock:
            with self._workspace_lock:
                item = self._workspaces.get(wid)
                if item is None:
                    raise BatonError(
                        "workspace_not_found", f"未找到 workspace_id: {wid}"
                    )
                item["title"] = new_title
                workspace_path = item["path"]
                workspace_name = item["name"]
                workspace_id = wid
            titles_error = self._persist_workspace_title(
                workspace_id, workspace_path, new_title
            )
            out: dict[str, Any] = {
                "id": workspace_id,
                "workspace_id": workspace_id,
                "path": workspace_path,
                "title": new_title,
                "name": workspace_name,
                "memory_only": titles_error is not None
                or self._titles_store is None,
            }
            if titles_error:
                out["titles_error"] = titles_error
            return out

    # ---------------- health / cleanup ----------------
    def _probe_backend(self) -> dict[str, Any]:
        started = time.monotonic()
        if self.config.roots:
            cwd = str(self.config.roots[0])
        elif self.config.workspace_home is not None and self.config.workspace_home_error is None:
            cwd = str(self.config.workspace_home)
        else:
            cwd = os.getcwd()
        acp: AcpProcess | None = None
        try:
            argv, env_extra = self.config.spawn_command(
                self._ensure_mock_dir() if self.config.backend == "mock" else "",
                model=self.config.default_model,
                effort=self.config.default_effort,
            )
            acp = AcpProcess(
                argv,
                cwd=cwd,
                env_extra=env_extra,
                max_line_bytes=self.config.max_line_bytes,
                kill_grace_s=self.config.kill_grace_s,
                debug=self.config.debug,
                on_request=self._on_request,
                on_notification=self._on_notification,
                on_closed=None,
            )
            acp.start()
            init = acp.initialize(self.config.init_timeout_s)
            agent_info = init.get("agentInfo") if isinstance(init.get("agentInfo"), dict) else {}
            agent: dict[str, str] = {}
            if agent_info.get("name") is not None:
                agent["name"] = one_line(agent_info.get("name"), 80)
            if agent_info.get("version") is not None:
                agent["version"] = one_line(agent_info.get("version"), 40)
            auth_methods = []
            if isinstance(init.get("authMethods"), list):
                for item in init["authMethods"][:5]:
                    if isinstance(item, dict):
                        label = item.get("name") or item.get("id") or item.get("type")
                    else:
                        label = item
                    if label is not None:
                        auth_methods.append(one_line(label, 60))
            discovery = self._discover_models(refresh=False)
            probe_ok = True
            probe_error: dict[str, str] | None = None
            if not discovery.get("ok"):
                err = discovery.get("error") if isinstance(discovery.get("error"), dict) else {}
                probe_ok = False
                probe_error = {
                    "code": str(err.get("code") or "model_discovery_failed"),
                    "message": one_line(err.get("message") or "CLI --help 失败", 300),
                }
            else:
                discovered_models = list(discovery.get("models") or [])
                if discovered_models and self.config.default_model not in discovered_models:
                    probe_ok = False
                    probe_error = {
                        "code": "model_unavailable",
                        "message": f"默认模型 {self.config.default_model} 不在 CLI --help 声明的可用模型中",
                    }
                else:
                    discovered_efforts = list(discovery.get("efforts") or [])
                    if (
                        self.config.default_effort is not None
                        and discovered_efforts
                        and self.config.default_effort not in discovered_efforts
                    ):
                        probe_ok = False
                        probe_error = {
                            "code": "effort_unavailable",
                            "message": (
                                f"默认强度 {self.config.default_effort} 不在 CLI --help 声明的可用档位中"
                            ),
                        }
            result = {
                "ok": probe_ok,
                "protocol_version": init.get("protocolVersion"),
                "agent": agent,
                "load_session": self._load_supported(init),
                "acp_capabilities": activity.capabilities(init),
                "steer_supported": False,
                "auth_methods": auth_methods,
                "model_discovery": discovery,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
                "note": "initialize only; no session/new or prompt sent",
            }
            if probe_error is not None:
                result["error"] = probe_error
            return result
        except Exception as exc:
            mapped = self._map_acp_exception("initialize", exc)
            return {
                "ok": False,
                "error": {"code": mapped.code, "message": mapped.message},
                "elapsed_ms": int((time.monotonic() - started) * 1000),
            }
        finally:
            if acp is not None:
                acp.close(self.config.kill_grace_s)

    def health(self, probe: bool = True) -> dict[str, Any]:
        home_ok = self.config.workspace_home is not None and self.config.workspace_home_error is None
        config_ok = not self.config.errors and (self.config.roots_error is None or home_ok)
        backend = self.config.backend
        approval_mode = self.config.approval_mode
        approval_channel = self.config.approval_channel
        client_caps = self._client_capabilities_snapshot()
        is_hybrid = approval_mode == "hybrid"
        is_client_channel = approval_channel == "client"
        preauth_setting = self.config.preauth
        silent = approval_channel == "silent"
        manual = approval_mode in ("native", "hybrid") and not silent
        preauth_enabled = bool(
            preauth_setting == "project" and is_hybrid and (is_client_channel or silent)
        )
        if silent or approval_mode == "reject":
            manual_channel = "reject"
        elif is_client_channel:
            manual_channel = "elicitation_for_active_cb_dispatch_or_cb_wait"
        elif approval_mode == "native":
            manual_channel = "native"
        else:
            manual_channel = "elicitation_for_active_cb_dispatch_else_native"
        ledger_retained: int | None = None
        ledger_error = self._ledger_error()
        if self._ledger_store is not None:
            ledger_records, ledger_read_ok, ledger_error = self._load_ledger_records()
            if ledger_read_ok:
                ledger_retained = len(ledger_records)
        ledger_status = {
            "enabled": self._ledger_store is not None,
            "configured": (
                self.config.history_dir is not None
                or self.config.history_error is not None
            ),
            "retained_runs": ledger_retained,
            "max_runs": MAX_LEDGER_RUNS,
            "error": ledger_error,
        }
        result: dict[str, Any] = {
            "ok": False,
            "ready_for_send": False,
            "auth_verified": False,
            "login_required": False,
            "version": __version__,
            "backend": backend or "unavailable",
            "mode": self.config.mode,
            "default_model": self.config.default_model,
            "default_effort": self.config.default_effort,
            "model": {
                "default": self.config.default_model,
                "configured": self.config.configured_model,
                "configured_source": self.config.model_source,
                "effort_default": self.config.default_effort,
                "effort_configured": self.config.configured_effort,
                "effort_source": self.config.effort_source,
            },
            "cli": {
                "configured": self.config.cli_path is not None,
                "usable": self.config.cli_usable,
                "path": self.config.cli_path,
                "error": (
                    self.config.cli_error
                    if self.config.cli_error and (self.config.cli_path is not None or self.config.mode != "mock")
                    else None
                ),
            },
            "roots": [str(r) for r in self.config.roots],
            "roots_ok": self.config.roots_error is None,
            "workspace_home": {
                "configured": self.config.workspace_home is not None
                or self.config.workspace_home_error is not None,
                "usable": home_ok,
                "path": str(self.config.workspace_home) if self.config.workspace_home is not None else None,
                "error": self.config.workspace_home_error,
            },
            "history": {
                "enabled": self._history_store is not None,
                "configured": self.config.history_dir is not None
                or self.config.history_error is not None,
                "dir": (
                    str(self.config.history_dir)
                    if self.config.history_dir is not None
                    else None
                ),
                "error": self.config.history_error
                or self._history_runtime_error
                or self._ledger_error(),
                "max_sessions": MAX_HISTORY_SESSIONS,
            },
            "approval": {
                "mode": approval_mode,
                "channel": approval_channel,
                "client_only": is_client_channel,
                "native_dialog_allowed": bool(
                    manual and not is_client_channel
                ),
                "client_form_required": bool(
                    manual and is_client_channel
                ),
                "auto_approve": False,
                "auto_approve_safe_documents": is_hybrid,
                "forwarding": manual,
                "persistent": False,
                "default": "reject",
                "manual_channel": manual_channel,
                "preauth": {
                    "setting": preauth_setting,
                    "enabled": preauth_enabled,
                    "default": "off",
                    "opt_in": "CB_BATON_PREAUTH=project",
                    "requires": "hybrid+silent" if silent else "hybrid+client",
                    "strict_request_match": preauth_enabled,
                    "auto_allow_source_read": preauth_enabled,
                    "auto_allow_new_small_source_write": preauth_enabled,
                    "auto_allow_unique_source_edit": preauth_enabled,
                    "auto_allow_readonly_ls_find_head": preauth_enabled,
                    "auto_allow_git_status_diff": False,
                    "git_status_diff": "reject" if silent else "manual_only",
                    "allowed_read_extensions": (
                        sorted(hybrid.ALLOWED_READ_EXTENSIONS)
                        if preauth_enabled
                        else []
                    ),
                    "allowed_write_extensions": (
                        sorted(hybrid.ALLOWED_WRITE_EXTENSIONS)
                        if preauth_enabled
                        else []
                    ),
                    "allowed_edit_extensions": (
                        sorted(hybrid.ALLOWED_EDIT_EXTENSIONS)
                        if preauth_enabled
                        else []
                    ),
                    "max_read_bytes": hybrid.MAX_AUTO_READ_BYTES,
                    "max_write_bytes": hybrid.MAX_AUTO_WRITE_BYTES,
                    "max_edit_file_bytes": hybrid.MAX_AUTO_EDIT_FILE_BYTES,
                    "max_edit_string_bytes": hybrid.MAX_AUTO_EDIT_NEW_BYTES,
                    "max_bash_description_chars": hybrid.MAX_AUTO_BASH_DESCRIPTION_CHARS,
                    "readonly_commands": (
                        ["ls", "find", "head"] if preauth_enabled else []
                    ),
                },
                "policy": {
                    "hybrid": is_hybrid,
                    "auto_allow_safe_read_documents": is_hybrid,
                    "auto_allow_new_small_write_documents": is_hybrid,
                    "allowed_document_extensions": [".txt", ".md", ".rst"] if is_hybrid else [],
                    "project_preauth": preauth_enabled,
                    "auto_allow_source_read": preauth_enabled,
                    "auto_allow_new_small_source_write": preauth_enabled,
                    "auto_allow_unique_source_edit": preauth_enabled,
                    "auto_allow_readonly_ls_find_head": preauth_enabled,
                    "allowed_source_extensions": (
                        sorted(hybrid.SOURCE_EXTENSIONS) if preauth_enabled else []
                    ),
                    "git_auto_allow": False,
                    "manual_review_required": manual,
                },
                "client_capabilities": {
                    "initialized": client_caps["initialized"],
                    "elicitation": client_caps["form_elicitation"],
                    "elicitation_declared": client_caps["elicitation_declared"],
                    "form": client_caps["form_elicitation"],
                    "form_elicitation": client_caps["form_elicitation"],
                },
                "client": {
                    "initialized": client_caps["initialized"],
                    "form_elicitation": client_caps["form_elicitation"],
                },
            },
            "limits": {
                "approval_timeout_s": self.config.approval_timeout_s,
                "init_timeout_s": self.config.init_timeout_s,
                "session_timeout_s": self.config.session_timeout_s,
                "run_timeout_s": self.config.run_timeout_s,
                "wait_max_s": self.config.wait_max_s,
                "idle_ttl_s": self.config.idle_ttl_s,
                "max_final_chars": self.config.max_final_chars,
                "max_interactive_rounds": self.config.max_interactive_rounds,
                "max_question_chars": self.config.max_question_chars,
            },
        }
        if (
            self.config.history_dir is not None
            or self.config.history_error is not None
            or self._ledger_store is not None
            or self._ledger_error() is not None
        ):
            result["history"]["ledger"] = ledger_status
            result["ledger"] = ledger_status
        if self.config.roots_error:
            result["roots_error"] = self.config.roots_error
        if self.config.errors:
            result["config_errors"] = list(self.config.errors)
        if self.config.mode == "mock":
            result["offline_backend"] = True
        if backend is None and self.config.mode in ("auto", "acp"):
            result["hint"] = "设置 CB_BATON_CLI 为独立 CodeBuddy Code CLI 绝对路径；离线演示设置 CB_BATON_BACKEND=mock。"
        with self.lock:
            result["active_sessions"] = len(self._sessions)
            result["active_runs"] = sum(1 for r in self._runs.values() if r.state not in TERMINAL_STATES)
        probe_result = None
        if probe and backend is not None and not self.config.errors:
            probe_result = self._probe_backend()
            result["probe"] = probe_result
            probe_error = probe_result.get("error") if isinstance(probe_result.get("error"), dict) else {}
            if probe_error.get("code") == "authentication_required":
                result["login_required"] = True
                result["auth_hint"] = "后端要求登录；本服务不执行登录，请先用官方 CLI 自行登录"
            if isinstance(probe_result.get("model_discovery"), dict):
                result["model_discovery"] = probe_result["model_discovery"]
            discovery = probe_result.get("model_discovery")
            if isinstance(discovery, dict) and discovery.get("ok"):
                discovered_models = list(discovery.get("models") or [])
                if discovered_models:
                    result["model_available"] = self.config.default_model in discovered_models
                else:
                    result["model_available"] = None
            elif probe_error.get("code") in ("model_unavailable", "effort_unavailable"):
                result["model_available"] = False
            else:
                result["model_available"] = False if probe_error else None
        else:
            result["model_available"] = None
        send_ready = backend is not None and config_ok and not self._shutting_down
        probe_ok = True if probe_result is None else bool(probe_result.get("ok"))
        ready_for_send = bool(send_ready and probe_ok)
        result["ready_for_send"] = ready_for_send
        result["ok"] = ready_for_send
        return result

    def _prune_locked(self) -> None:
        if len(self._runs) > MAX_RUNS:
            for run_id in list(self._runs.keys()):
                if len(self._runs) <= MAX_RUNS:
                    break
                run = self._runs[run_id]
                if run.state in TERMINAL_STATES:
                    still_referenced = any(
                        s.last_run_id == run_id
                        or any(queued.run_id == run_id for queued in s.queue)
                        for s in self._sessions.values()
                    )
                    if not still_referenced:
                        self._runs.pop(run_id, None)
        if len(self._sessions) > MAX_SESSIONS * 2:
            for sid in list(self._sessions.keys()):
                if len(self._sessions) <= MAX_SESSIONS * 2:
                    break
                session = self._sessions[sid]
                if session.active_run is None and session.acp is None and not session.queue:
                    self._sessions.pop(sid, None)
                    self._release_history_lock_for_session(sid)

    def _reaper_loop(self) -> None:
        while not self._stop_event.wait(self.config.idle_sweep_s):
            if self._shutting_down:
                return
            now = time.monotonic()
            with self.lock:
                candidates = [
                    s
                    for s in self._sessions.values()
                    if s.acp is not None
                    and not s.queue
                    and (s.active_run is None or s.active_run.state in TERMINAL_STATES)
                    and s.idle_since is not None
                    and now - s.idle_since >= self.config.idle_ttl_s
                ]
            for session in candidates:
                if not session.setup_lock.acquire(blocking=False):
                    continue
                acp: AcpProcess | None = None
                try:
                    with self.lock:
                        active = session.active_run
                        if (
                            session.acp is None
                            or (active is not None and active.state not in TERMINAL_STATES)
                            or session.idle_since is None
                            or time.monotonic() - session.idle_since < self.config.idle_ttl_s
                        ):
                            continue
                        acp = session.acp
                        session.acp = None
                        self._acp_sessions.pop(acp, None)
                    acp.close(self.config.kill_grace_s)
                finally:
                    session.setup_lock.release()

    def shutdown(self) -> None:
        if self._shutdown_done:
            return
        self._shutting_down = True
        self._stop_event.set()
        with self.lock:
            wait_workers = []
            for session in self._sessions.values():
                self._drop_queue_locked(
                    session, "server_shutdown", "MCP 服务关闭，排队任务已取消"
                )
                active = session.active_run
                if active is not None and active.state not in TERMINAL_STATES:
                    if active.checks_running and active.worker is not None:
                        wait_workers.append(active.worker)
                    active.cancel_requested = True
                    active.cancel_event.set()
                    self._finish_run(
                        active, "cancelled", "server_shutdown", "MCP 服务关闭，任务已取消"
                    )
            for run in self._runs.values():
                if run.state not in TERMINAL_STATES:
                    run.cancel_requested = True
                    run.cancel_event.set()
                    self._finish_run(
                        run, "cancelled", "server_shutdown", "MCP 服务关闭，任务已取消"
                    )
            acps = []
            for session in self._sessions.values():
                acp = session.acp
                session.acp = None
                if acp is not None and acp not in acps:
                    acps.append(acp)
            self._acp_sessions.clear()
        for acp in acps:
            try:
                acp.close(self.config.kill_grace_s)
            except Exception:
                pass
        current_thread = threading.current_thread()
        for worker in wait_workers:
            if worker is not current_thread and worker.is_alive():
                worker.join(timeout=max(1.0, self.config.kill_grace_s + 0.5))
        reaper = self._reaper
        if reaper is not threading.current_thread():
            reaper.join(timeout=0.3)
        for sid in list(self._history_locks):
            self._release_history_lock_for_session(sid)
        if self._mock_dir is not None and not self._mock_dir_persistent:
            shutil.rmtree(self._mock_dir, ignore_errors=True)
            self._mock_dir = None
        self._close_ledger()
        self._shutdown_done = True
