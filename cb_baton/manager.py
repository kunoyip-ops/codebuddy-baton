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
from pathlib import Path
from typing import Any

from . import approval
from . import __version__
from .acp import AcpProcess
from .config import Config
from .errors import AcpError, AcpRpcError, AcpTimeout, BatonError
from .history import HistoryError, HistoryStore, MAX_HISTORY_SESSIONS, MOCK_STATE_DIR_NAME
from .models import run_help, validate_effort_value, validate_model_value
from .util import clip_middle, one_line

TERMINAL_STATES = frozenset({"completed", "failed", "cancelled", "timed_out"})
MAX_SESSIONS = 128
MAX_RUNS = 512
MAX_TEXT_MESSAGES = 8
MAX_TOOL_ENTRIES = 64
MAX_APPROVAL_RAW_CHARS = 6000
MAX_APPROVAL_TITLE_CHARS = 300
MAX_APPROVAL_TARGET_CHARS = 500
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

    def compact_status(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "tool_call_id": self.tool_call_id,
            "title": self.title,
            "target": self.target,
            "remaining_ms": max(0, int((self.deadline - time.monotonic()) * 1000)),
        }


def _safe_display(value: Any, max_len: int) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > max_len:
        return None
    for ch in value:
        if ord(ch) < 32 or ord(ch) == 127:
            return None
    return value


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
    merged = _merge_tool_details(target.get(key), update)
    merged["toolCallId"] = tool_id
    if "rawInput" in merged:
        try:
            size = len(json.dumps(merged["rawInput"], ensure_ascii=False, separators=(",", ":")))
        except (TypeError, ValueError):
            size = MAX_APPROVAL_RAW_CHARS + 1
        if size > MAX_APPROVAL_RAW_CHARS:
            merged.pop("rawInput", None)
            merged["_rawInputTooLarge"] = True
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
        self.last_state = last_state
        self.active_run: Run | None = None
        self.last_run_id: str | None = None
        self.created_at = time.monotonic()
        self.last_used = self.created_at
        self.idle_since: float | None = None
        self.setup_lock = threading.Lock()


class Run:
    def __init__(self, manager: "BatonManager", session: Session, prompt_chars: int):
        self.manager = manager
        self.session = session
        self.run_id = "run_" + uuid.uuid4().hex[:16]
        self.prompt_chars = prompt_chars
        self.state = "queued"
        self.created_at = time.monotonic()
        self.started_at: float | None = None
        self.finished_at: float | None = None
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
        self.pending_approval: PendingApproval | None = None
        self.tool_details: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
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
            used = update.get("used")
            size = update.get("size")
            if isinstance(used, int) and not isinstance(used, bool) and isinstance(size, int) and not isinstance(size, bool):
                usage: dict[str, Any] = {"used": used, "size": size}
                cost = update.get("cost")
                if isinstance(cost, dict):
                    amount = cost.get("amount")
                    currency = cost.get("currency")
                    if isinstance(amount, (int, float)) and not isinstance(amount, bool) and isinstance(currency, str):
                        usage["cost"] = {"amount": amount, "currency": one_line(currency, 16)}
                self.usage = usage
            return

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


class BatonManager:
    def __init__(self, config: Config, dialog_runner=None):
        self.config = config
        self.dialog_runner = dialog_runner or approval.run_native_dialog
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self._sessions: "OrderedDict[str, Session]" = OrderedDict()
        self._runs: "OrderedDict[str, Run]" = OrderedDict()
        self._acp_sessions: dict[AcpProcess, Session] = {}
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
        self._workspace_lock = threading.RLock()
        self._workspaces: "OrderedDict[str, dict[str, str]]" = OrderedDict()
        self._workspace_roots: dict[str, Path] = {}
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
        self._workspaces[wid] = {
            "workspace_id": wid,
            "name": name or root.name or str(root),
            "path": str(root),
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
            raise BatonError("invalid_task", "task 必须是非空字符串")
        if len(task) > self.config.max_task_chars:
            raise BatonError("task_too_large", f"task 超过 {self.config.max_task_chars} 字符上限")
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

    def _spawn(self, cwd: str, *, model: str, effort: str | None) -> AcpProcess:
        if self.config.backend is None:
            self._require_ready(need_roots=False)
        argv, env_extra = self.config.spawn_command(
            self._ensure_mock_dir() if self.config.backend == "mock" else "",
            model=model,
            effort=effort,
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
        with self._workspace_lock:
            return {"workspaces": [dict(item) for item in self._workspaces.values()]}

    def list_sessions(
        self,
        workspace_id: Any = None,
        cwd: Any = None,
        limit: Any = None,
        include_history: Any = False,
    ) -> dict[str, Any]:
        if not isinstance(include_history, bool):
            raise BatonError("invalid_params", "include_history 必须是布尔值")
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
                row: dict[str, Any] = {
                    "session_id": session.session_id,
                    "workspace_id": session.workspace_id,
                    "cwd": session.cwd,
                    "busy": active is not None or session.setup_lock.locked(),
                    "active_run_id": active.run_id if active is not None else None,
                    "last_run_id": last.run_id if last is not None else None,
                    "last_run_state": last.state if last is not None else None,
                }
                rows.append((session.last_used, session.seq, row, session))
            rows.sort(key=lambda item: (item[0], item[1]), reverse=True)
            memory_rows = [(row, session) for _, _, row, session in rows[:lim]]
        if not include_history:
            return {"sessions": [row for row, _session in memory_rows]}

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
            if ws_id is not None and entry_ws != ws_id:
                continue
            if resolved_cwd is not None and entry["cwd"] != resolved_cwd:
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
        }
        if self.config.history_dir is not None:
            out["history_dir"] = str(self.config.history_dir)
        if history_error:
            out["history_error"] = history_error
        return out

    def _create_new_session(self, cwd: str, *, model: str, effort: str | None) -> Session:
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
        acp = self._spawn(cwd, model=model, effort=effort)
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
        acp = self._spawn(session.cwd, model=session.model, effort=session.effort)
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
            acp = self._spawn(stored_cwd, model=effective_model, effort=effective_effort)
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

    def _approval_details(
        self, session: Session, merged: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str | None]:
        tool_call_id = _safe_display(merged.get("toolCallId"), 120)
        if tool_call_id is None:
            return None, "details_missing"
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
            safe = _safe_display(raw_value, limit)
            if safe is None:
                return None, "details_incomplete"
            operation = safe
            break
        if operation is None:
            return None, "details_missing"
        if merged.get("_rawInputTooLarge"):
            return None, "details_incomplete"
        if "rawInput" not in merged or merged.get("rawInput") is None:
            return None, "details_missing"
        raw_input = merged.get("rawInput")
        if not isinstance(raw_input, (dict, list, str)):
            return None, "details_missing"
        if isinstance(raw_input, str):
            if not raw_input.strip():
                return None, "details_missing"
        elif not raw_input:
            return None, "details_missing"
        try:
            params_text = json.dumps(raw_input, ensure_ascii=False, indent=2, sort_keys=True)
        except (TypeError, ValueError):
            return None, "details_missing"
        if len(params_text) > MAX_APPROVAL_RAW_CHARS:
            return None, "details_incomplete"

        target_raw: Any = None
        locations = merged.get("locations")
        if isinstance(locations, list):
            for loc in locations:
                if isinstance(loc, dict) and isinstance(loc.get("path"), str) and loc["path"].strip():
                    target_raw = loc["path"]
                    break
        if target_raw is None and isinstance(raw_input, dict):
            for key in _TARGET_KEYS:
                if key in raw_input and isinstance(raw_input[key], str) and raw_input[key].strip():
                    target_raw = raw_input[key]
                    break
        if target_raw is None and isinstance(raw_input, str) and raw_input.strip():
            target_raw = raw_input
        if target_raw is None:
            return None, "details_missing"
        target = _safe_display(target_raw, MAX_APPROVAL_TARGET_CHARS)
        if target is None:
            return None, "details_incomplete"
        cwd = _safe_display(session.cwd, 600)
        if cwd is None:
            return None, "details_incomplete"
        kind = _safe_display(merged.get("kind"), 80)
        name = _safe_display(merged.get("name"), 120)
        return {
            "tool_call_id": tool_call_id,
            "operation": operation,
            "target": target,
            "params_text": params_text,
            "cwd": cwd,
            "kind": kind,
            "name": name,
        }, None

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
            if self.config.approval_mode != "native":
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
            details, detail_error = self._approval_details(session, merged)
            if details is None:
                return self._reject_permission_locked(
                    run, session, merged, request_id_raw, info, reason=detail_error or "details_missing"
                )
            spec = approval.build_dialog_spec(
                cwd=details["cwd"],
                operation=details["operation"],
                target=details["target"],
                params_text=details["params_text"],
                tool_call_id=details["tool_call_id"],
            )
            pending = PendingApproval(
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
        try:
            result = self.dialog_runner(spec, pending.cancel_event, self.config.approval_timeout_s)
        except Exception:
            result = approval.ApprovalResult(False, "dialog_failed")
        if not isinstance(result, approval.ApprovalResult):
            result = approval.ApprovalResult(False, "dialog_failed")

        with self.lock:
            invalid_reason: str | None = None
            if run.state in TERMINAL_STATES:
                invalid_reason = "expired"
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
            if result.allowed and result.reason != "user_allowed_once" and invalid_reason is None:
                reason = "dialog_failed"
            if reason in ("dialog_timeout", "dialog_cancelled", "cancelled", "expired"):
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
                active = session.active_run
                if active is not None and active.pending_approval is not None:
                    active.pending_approval.cancel_event.set()
                if session.active_run is None or session.active_run.state in TERMINAL_STATES:
                    session.idle_since = time.monotonic()
            self.cond.notify_all()

    # ---------------- run lifecycle ----------------
    def _start_run(self, session: Session, task: str, *, continued: bool) -> dict[str, Any]:
        with self.lock:
            if self._shutting_down:
                raise BatonError("shutting_down", "服务正在关闭")
            current = session.active_run
            if current is not None and current.state not in TERMINAL_STATES:
                raise BatonError("session_busy", f"会话正在运行 run_id={current.run_id}")
            if session.acp is None or not session.acp.alive:
                raise BatonError("acp_not_running", "会话的 ACP 子进程未运行")
            run = Run(self, session, len(task))
            session.active_run = run
            session.last_state = run.state
            self._record_history(session)
            session.idle_since = None
            session.last_used = time.monotonic()
            self._runs[run.run_id] = run
            self._prune_locked()
            timer = threading.Timer(self.config.run_timeout_s, self._on_run_timeout, args=(run,))
            timer.daemon = True
            run.timer = timer
            timer.start()
            worker = threading.Thread(
                target=self._run_prompt, args=(run, task), name=f"cb-run-{run.run_id[-6:]}", daemon=True
            )
            run.worker = worker
            worker.start()
            return {
                "run_id": run.run_id,
                "session_id": session.session_id,
                "state": run.state,
                "cwd": session.cwd,
                "backend": session.backend,
                "model": session.model,
                "effort": session.effort,
                "continued": continued,
                "continued_session": continued,
            }

    def _run_prompt(self, run: Run, task: str) -> None:
        with self.lock:
            if run.state in TERMINAL_STATES:
                return
            run.state = "running"
            run.started_at = time.monotonic()
            session = run.session
            session.last_state = "running"
            self._record_history(session)
            acp = session.acp
        if acp is None or not acp.alive:
            self._finish_run(run, "failed", "acp_not_running", "ACP 子进程未运行")
            return
        try:
            result = acp.request(
                "session/prompt",
                {"sessionId": session.session_id, "prompt": [{"type": "text", "text": task}]},
                timeout_s=self.config.run_timeout_s + max(2.0, self.config.kill_grace_s + 1.0),
            )
        except Exception as exc:
            with self.lock:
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
        with self.lock:
            if run.state in TERMINAL_STATES:
                return
            run.stop_reason = stop_reason
            if run.cancel_requested or stop_reason == "cancelled":
                self._finish_run(run, "cancelled", "cancelled", "任务已取消", stop_reason=stop_reason)
            elif run.approval_rejected:
                approval_msg = (
                    "本机审批未通过或已失效，工具未获授权"
                    if self.config.approval_mode == "native"
                    else "reject 模式明确拒绝审批；不会自动授权"
                )
                self._finish_run(
                    run,
                    "failed",
                    "approval_required",
                    approval_msg,
                    stop_reason=stop_reason,
                )
            elif stop_reason == "end_turn":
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
            if run.state in TERMINAL_STATES:
                return False
            self._signal_pending_approval_locked(run)
            run.pending_approval = None
            run.state = state
            run.session.last_state = state
            self._record_history(run.session)
            run.finished_at = time.monotonic()
            if stop_reason is not None:
                run.stop_reason = stop_reason
            if error_code is not None:
                run.error_code = error_code
                run.error_message = one_line(error_message or error_code, 500)
            session = run.session
            if session.active_run is run:
                session.active_run = None
                session.idle_since = time.monotonic()
                session.last_used = time.monotonic()
            session.last_run_id = run.run_id
            timer = run.timer
            if timer is not None:
                timer.cancel()
            run.event.set()
            self.cond.notify_all()
            self._prune_locked()
            return True

    def _on_run_timeout(self, run: Run) -> None:
        with self.lock:
            if run.state in TERMINAL_STATES:
                return
            run.timeout_requested = True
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
    def _try_reuse_idle_session(
        self,
        workspace_id: str,
        target_cwd: str,
        text: str,
        model: str,
        effort: str | None,
    ) -> dict[str, Any] | None:
        with self.lock:
            candidates = [
                session
                for session in self._sessions.values()
                if session.workspace_id == workspace_id
                and session.cwd == target_cwd
                and session.model == model
                and session.effort == effort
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
                return self._start_run(session, text, continued=True)
            finally:
                session.setup_lock.release()
        return None

    def send(
        self,
        task: Any,
        cwd: Any = None,
        session_id: Any = None,
        workspace_id: Any = None,
        new_session: Any = None,
        workspace_name: Any = None,
        model: Any = None,
        effort: Any = None,
    ) -> dict[str, Any]:
        self._require_ready()
        text = self._task_to_text(task)
        if new_session is not None and not isinstance(new_session, bool):
            raise BatonError("invalid_params", "new_session 必须是布尔值")
        model_arg = self._normalize_model_arg(model)
        effort_arg = self._normalize_effort_arg(effort)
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
                        session = self._restore_history_session(
                            session_id,
                            cwd_arg=cwd,
                            ws_id=ws_id,
                            model_arg=model_arg,
                            effort_arg=effort_arg,
                        )
                        if session is None:
                            raise BatonError(
                                "session_not_found", f"未找到本服务创建的会话: {session_id}"
                            )
                        lock_held_by_restore = True
            if not lock_held_by_restore:
                if not session.setup_lock.acquire(blocking=False):
                    raise BatonError("session_busy", "会话正在建立或恢复中")
            try:
                stored_cwd = self._resolve_cwd(session.cwd)
                if cwd is not None:
                    resolved = self._resolve_cwd(cwd)
                    if resolved != stored_cwd or resolved != session.cwd:
                        raise BatonError("session_cwd_mismatch", "继续会话时 cwd 必须与原会话一致")
                elif stored_cwd != session.cwd:
                    raise BatonError("root_not_allowed", "原会话目录解析后已不在白名单内")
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
                with self.lock:
                    current = session.active_run
                    if current is not None and current.state not in TERMINAL_STATES:
                        raise BatonError("session_busy", f"会话正在运行 run_id={current.run_id}")
                    need_resume = session.acp is None or not session.acp.alive
                if need_resume:
                    self._resume_session(session)
                return self._start_run(session, text, continued=True)
            finally:
                session.setup_lock.release()
        if workspace_id is not None:
            ws_id, root = self._workspace_by_id(workspace_id)
            target = self._resolve_cwd(str(root) if cwd is None else cwd)
            owner = self._workspace_owner(Path(target))
            if owner is None or owner[0] != ws_id:
                raise BatonError("workspace_cwd_mismatch", "cwd 不在指定 workspace_id 对应的根目录内")
            if new_session is not True:
                reused = self._try_reuse_idle_session(ws_id, target, text, desired_model, desired_effort)
                if reused is not None:
                    return reused
            session = self._create_new_session(target, model=desired_model, effort=desired_effort)
            try:
                return self._start_run(session, text, continued=False)
            finally:
                session.setup_lock.release()
        if new_session is False:
            raise BatonError(
                "new_session_requires_workspace",
                "未指定 workspace_id 时没有复用目标，默认就是新建独立会话",
            )
        resolved = self._resolve_cwd(cwd)
        session = self._create_new_session(resolved, model=desired_model, effort=desired_effort)
        try:
            return self._start_run(session, text, continued=False)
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
    ) -> dict[str, Any]:
        ids = self._resolve_targets(run_id, run_ids, session_id)
        timeout = self._clamp_timeout(timeout_s)
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                ended = [
                    self._compact_run_locked(self._runs[r], self.config.max_final_chars)
                    for r in ids
                    if self._runs[r].state in TERMINAL_STATES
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

    def dispatch(
        self,
        task: Any,
        cwd: Any = None,
        session_id: Any = None,
        workspace_id: Any = None,
        new_session: Any = None,
        workspace_name: Any = None,
        wait_timeout_s: Any = None,
        model: Any = None,
        effort: Any = None,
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
        )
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
                    "backend": session.backend,
                    "model": session.model,
                    "effort": session.effort,
                    "child_alive": bool(session.acp is not None and session.acp.alive),
                    "active_run_id": session.active_run.run_id if session.active_run is not None else None,
                    "last_run_id": session.last_run_id,
                }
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
            with self.lock:
                if session.active_run is not None and session.active_run.state not in TERMINAL_STATES:
                    active = session.active_run
                else:
                    active = None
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
            return {"session_id": session_id, "state": "idle", "closed": acp is not None, "child_alive": child_alive}
        finally:
            session.setup_lock.release()

    def _cancel_run(self, run: Run) -> dict[str, Any]:
        with self.lock:
            if run.state in TERMINAL_STATES:
                return self._compact_run_locked(run, self.config.max_final_chars)
            run.cancel_requested = True
            self._signal_pending_approval_locked(run)
            acp = run.session.acp
            session_id = run.session.session_id
        if acp is not None and acp.alive:
            acp.notify("session/cancel", {"sessionId": session_id})
        if not run.event.wait(self.config.cancel_grace_s):
            if acp is not None:
                acp.close(self.config.kill_grace_s)
            if not run.event.wait(max(0.2, self.config.kill_grace_s + 0.5)):
                self._finish_run(run, "cancelled", "cancelled", "任务已取消；子进程已终止")
        with self.lock:
            return self._compact_run_locked(run, self.config.max_final_chars)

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
            "elapsed_ms": max(0, int((end - start) * 1000)),
        }
        if run.stop_reason is not None:
            out["stop_reason"] = run.stop_reason
        text, truncated, _original = run.get_text(text_limit)
        if terminal:
            out["final_text"] = text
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
            if len(run.approvals) > 1:
                out["approval_count"] = len(run.approvals)
        if run.usage is not None:
            out["usage"] = dict(run.usage)
        if run.error_code is not None:
            out["error"] = {"code": run.error_code, "message": run.error_message or run.error_code}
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
                "error": self.config.history_error or self._history_runtime_error,
                "max_sessions": MAX_HISTORY_SESSIONS,
            },
            "approval": {
                "mode": self.config.approval_mode,
                "auto_approve": False,
                "forwarding": self.config.approval_mode == "native",
                "persistent": False,
                "default": "reject",
            },
            "limits": {
                "approval_timeout_s": self.config.approval_timeout_s,
                "init_timeout_s": self.config.init_timeout_s,
                "session_timeout_s": self.config.session_timeout_s,
                "run_timeout_s": self.config.run_timeout_s,
                "wait_max_s": self.config.wait_max_s,
                "idle_ttl_s": self.config.idle_ttl_s,
                "max_final_chars": self.config.max_final_chars,
            },
        }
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
                    still_referenced = any(s.last_run_id == run_id for s in self._sessions.values())
                    if not still_referenced:
                        self._runs.pop(run_id, None)
        if len(self._sessions) > MAX_SESSIONS * 2:
            for sid in list(self._sessions.keys()):
                if len(self._sessions) <= MAX_SESSIONS * 2:
                    break
                session = self._sessions[sid]
                if session.active_run is None and session.acp is None:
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
            active_runs = [r for r in self._runs.values() if r.state not in TERMINAL_STATES]
            for run in active_runs:
                run.cancel_requested = True
                self._finish_run(run, "cancelled", "server_shutdown", "MCP 服务关闭，任务已取消")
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
        reaper = self._reaper
        if reaper is not threading.current_thread():
            reaper.join(timeout=0.3)
        for sid in list(self._history_locks):
            self._release_history_lock_for_session(sid)
        if self._mock_dir is not None and not self._mock_dir_persistent:
            shutil.rmtree(self._mock_dir, ignore_errors=True)
            self._mock_dir = None
        self._shutdown_done = True
