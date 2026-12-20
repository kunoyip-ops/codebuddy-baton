#!/usr/bin/env python3
"""Offline mock ACP agent used by codebuddy-baton tests and demos.

It is a real stdio subprocess speaking newline-delimited JSON-RPC/ACP:
  * initialize
  * session/new, session/load
  * session/prompt (streams session/update notifications)
  * session/cancel
  * session/request_permission (used to prove fail-closed approval handling)

No model, network, credentials, or user configuration is involved.  The prompt
markers below only drive deterministic test scenarios:
  [tool]          stream thought + tool_call events + reply
  [permission]    ask the client for permission and report the decision
  [slow:SECONDS]  sleep but honour cancellation
  [hang]          never finish (test overall run timeout + process cleanup)
  [unresponsive]  ignore session/cancel (test cancel grace + forced kill)
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

try:
    from . import __version__ as PACKAGE_VERSION
except Exception:  # pragma: no cover - direct script execution
    _ROOT = str(Path(__file__).resolve().parents[1])
    if _ROOT not in sys.path:
        sys.path.insert(0, _ROOT)
    try:
        from cb_baton import __version__ as PACKAGE_VERSION
    except Exception:
        PACKAGE_VERSION = "0.2.0-beta.3"

DEBUG = os.environ.get("CB_MOCK_DEBUG") == "1"
WRITE_LOCK = threading.Lock()
STATE_LOCK = threading.RLock()
PENDING_LOCK = threading.Lock()
_ID_LOCK = threading.Lock()
_NEXT_ID = 1000
_PENDING: dict[Any, dict[str, Any]] = {}
_SESSIONS: dict[str, dict[str, Any]] = {}
_STATE_DIR = os.environ.get("CB_MOCK_STATE_DIR") or ""
_OUT = sys.stdout.buffer
CLI_MODEL: str = "deepseek-v4.1-flash"
CLI_EFFORT: str | None = None
CLI_SWARM: bool = False
CLI_SUBAGENT_PERMISSION_MODE: str | None = None

HELP_TEXT = """Mock CodeBuddy CLI

Usage:
  mock_acp.py --acp [options]

Options:
  --model <id>         Set the model for this session
  --effort <level>     Thinking effort for a new session: minimal, low, medium, high, xhigh, or max
  --swarm              Request official Agent Teams/swarm mode for the session
  --subagent-permission-mode <mode>  Sub-agent permission mode (team mode uses default)
  -h, --help           Show this help

Default model: deepseek-v4.1-flash

Available models:
  deepseek-v4.1-flash   Fast default model
  deepseek-v4.1         DeepSeek V4.1
  deepseek-v4.1-pro     DeepSeek V4.1 Pro
"""


def _debug(message: str) -> None:
    if DEBUG:
        sys.stderr.write(f"[mock-acp] {message}\n")
        sys.stderr.flush()


def send_obj(obj: dict[str, Any]) -> None:
    data = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    with WRITE_LOCK:
        try:
            _OUT.write(data)
            _OUT.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass


def send_response(request_id: Any, result: dict[str, Any] | None = None, error: dict[str, Any] | None = None) -> None:
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result if result is not None else {}
    send_obj(msg)


def send_notification(method: str, params: dict[str, Any]) -> None:
    send_obj({"jsonrpc": "2.0", "method": method, "params": params})


def alloc_id() -> int:
    global _NEXT_ID
    with _ID_LOCK:
        _NEXT_ID += 1
        return _NEXT_ID


def _state_path(session_id: str) -> Path | None:
    if not _STATE_DIR:
        return None
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id)[:100]
    return Path(_STATE_DIR) / f"{safe}.json"


def save_session(session_id: str, session: dict[str, Any]) -> None:
    path = _state_path(session_id)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "cwd": session.get("cwd"),
                    "turns": int(session.get("turns", 0)),
                    "model": session.get("model"),
                    "effort": session.get("effort"),
                    "swarm": bool(session.get("swarm", False)),
                    "subagent_permission_mode": session.get("subagent_permission_mode"),
                }
            ),
            encoding="utf-8",
        )
        tmp.replace(path)
    except OSError:
        pass


def load_session_state(session_id: str) -> dict[str, Any] | None:
    with STATE_LOCK:
        if session_id in _SESSIONS:
            return _SESSIONS[session_id]
    path = _state_path(session_id)
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        session = {
            "cwd": data.get("cwd"),
            "turns": int(data.get("turns", 0)),
            "model": data.get("model") if isinstance(data.get("model"), str) else CLI_MODEL,
            "effort": data.get("effort") if isinstance(data.get("effort"), str) else CLI_EFFORT,
            "swarm": bool(data.get("swarm", CLI_SWARM)),
            "subagent_permission_mode": (
                data.get("subagent_permission_mode")
                if isinstance(data.get("subagent_permission_mode"), str)
                else CLI_SUBAGENT_PERMISSION_MODE
            ),
            "busy": False,
            "cancel_event": None,
        }
        with STATE_LOCK:
            _SESSIONS[session_id] = session
        return session
    except (OSError, ValueError, TypeError):
        return None


def emit_update(session_id: str, update: dict[str, Any]) -> None:
    send_notification("session/update", {"sessionId": session_id, "update": update})


def emit_text(session_id: str, text: str) -> None:
    emit_update(
        session_id,
        {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": text},
        },
    )


def ask_permission(
    session_id: str,
    cancel_event: threading.Event,
    options: list[dict[str, str]],
    tool_call: dict[str, Any] | None = None,
    request_session_id: str | None = None,
    request_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    request_id = alloc_id()
    event = threading.Event()
    holder: dict[str, Any] = {}
    with PENDING_LOCK:
        _PENDING[request_id] = {"event": event, "holder": holder}
    params: dict[str, Any] = {
        "sessionId": request_session_id if request_session_id is not None else session_id,
        "toolCall": tool_call
        or {
            "toolCallId": "call_perm",
            "title": "Mock execute command",
            "kind": "execute",
            "status": "pending",
            "rawInput": {"command": "echo mock"},
        },
        "options": options,
    }
    if isinstance(request_meta, dict):
        params["_meta"] = request_meta
    send_obj(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "session/request_permission",
            "params": params,
        }
    )
    deadline = time.monotonic() + 10.0
    while not event.wait(0.05):
        if cancel_event.is_set() or time.monotonic() >= deadline:
            with PENDING_LOCK:
                _PENDING.pop(request_id, None)
            return {"outcome": {"outcome": "cancelled"}}
    with PENDING_LOCK:
        _PENDING.pop(request_id, None)
    msg = holder.get("msg") or {}
    if "error" in msg:
        return {"outcome": {"outcome": "cancelled"}}
    result = msg.get("result")
    if isinstance(result, dict) and isinstance(result.get("outcome"), dict):
        return result
    return {"outcome": {"outcome": "cancelled"}}


def request_client(method: str, params: dict[str, Any], timeout_s: float = 5.0) -> dict[str, Any]:
    request_id = alloc_id()
    event = threading.Event()
    holder: dict[str, Any] = {}
    with PENDING_LOCK:
        _PENDING[request_id] = {"event": event, "holder": holder}
    send_obj({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
    if not event.wait(timeout_s):
        with PENDING_LOCK:
            _PENDING.pop(request_id, None)
        return {"error": {"code": "timeout", "message": "client request timeout"}}
    with PENDING_LOCK:
        _PENDING.pop(request_id, None)
    return holder.get("msg") or {}


def select_kind(outcome: dict[str, Any], options: list[dict[str, str]]) -> str:
    if outcome.get("outcome") == "selected":
        selected = outcome.get("optionId")
        for opt in options:
            if opt["optionId"] == selected:
                return opt["kind"]
    return "cancelled"


def finish_prompt(request_id: Any, session_id: str, session: dict[str, Any], cancel_event: threading.Event, stop_reason: str) -> None:
    with STATE_LOCK:
        if session.get("cancel_event") is cancel_event:
            session["busy"] = False
            session["cancel_event"] = None
    send_response(request_id, result={"stopReason": stop_reason})


def run_prompt(request_id: Any, session_id: str, session: dict[str, Any], prompt_text: str, turn: int, cancel_event: threading.Event) -> None:
    try:
        if "[team]" in prompt_text:
            emit_text(
                session_id,
                f"TEAM={'on' if session.get('swarm') else 'off'};"
                f"SUBAGENT_PERMISSION_MODE={session.get('subagent_permission_mode') or 'none'};"
                f"TURN={turn}",
            )
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        if (
            "[echo-prompt]" in prompt_text
            or "[received-prompt]" in prompt_text
            or "[prompt]" in prompt_text
        ):
            emit_text(
                session_id,
                "RECEIVED_PROMPT_BEGIN\n" + prompt_text + "\nRECEIVED_PROMPT_END",
            )
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        if "[question-loop]" in prompt_text or "[ask-loop]" in prompt_text:
            with STATE_LOCK:
                session["question_loop"] = True
        if session.get("question_loop") and prompt_text.lstrip().startswith(
            "[CodeBuddy Baton 交互式问答回答]"
        ):
            payload = {
                "question": f"第 {turn} 轮请选择继续方式？",
                "options": [
                    {"id": "yes", "label": "继续"},
                    {"id": "no", "label": "停止"},
                ],
                "allow_free_text": True,
            }
            emit_text(
                session_id,
                "QUESTION:\n```baton-question\n"
                + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                + "\n```",
            )
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        if "[question-loop]" in prompt_text or "[ask-loop]" in prompt_text:
            payload = {
                "question": f"第 {turn} 轮请选择继续方式？",
                "options": [
                    {"id": "yes", "label": "继续"},
                    {"id": "no", "label": "停止"},
                ],
                "allow_free_text": True,
            }
            emit_text(
                session_id,
                "QUESTION:\n```baton-question\n"
                + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                + "\n```",
            )
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        if "[question-no-free]" in prompt_text:
            payload = {
                "question": "只能选择给定选项？",
                "options": [{"id": "a", "label": "方案 A"}],
                "allow_free_text": False,
            }
            emit_text(
                session_id,
                "```baton-question\n"
                + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                + "\n```",
            )
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        if "[question-invalid]" in prompt_text:
            emit_text(
                session_id,
                '需要确认：\n```baton-question\n{"question": "坏格式", "options": "not-a-list"}\n```',
            )
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        if "[question-oversize]" in prompt_text:
            payload = {"question": "x" * 2500, "options": [], "allow_free_text": True}
            emit_text(
                session_id,
                "```baton-question\n"
                + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                + "\n```",
            )
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        if "[question-multi]" in prompt_text:
            block = (
                '```baton-question\n{"question":"一？","options":[],"allow_free_text":true}\n```'
            )
            emit_text(session_id, block + "\n" + block)
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        if (
            "[question]" in prompt_text
            or "[ask]" in prompt_text
            or "[needs-input]" in prompt_text
        ):
            payload = {
                "question": "请选择方案？",
                "options": [
                    {"id": "a", "label": "方案 A"},
                    {"id": "b", "label": "方案 B"},
                ],
                "allow_free_text": True,
            }
            emit_text(
                session_id,
                "需要确认：\n```baton-question\n"
                + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                + "\n```",
            )
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        normal_interrupt_match = re.search(
            r"\[interrupt-normal(?::([0-9]+(?:\.[0-9]+)?))?\]", prompt_text
        )
        if normal_interrupt_match:
            delay = (
                float(normal_interrupt_match.group(1))
                if normal_interrupt_match.group(1)
                else 0.5
            )
            time.sleep(delay)
            emit_text(session_id, "interrupt-normal-done")
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        if "[interrupt-die-on-cancel]" in prompt_text:
            with STATE_LOCK:
                session["die_on_cancel"] = True
            emit_text(session_id, "interrupt-waiting")
            if cancel_event.wait(3600):
                finish_prompt(request_id, session_id, session, cancel_event, "cancelled")
            return
        cancel_delay_match = re.search(
            r"\[interrupt-cancel-delay(?::([0-9]+(?:\.[0-9]+)?))?\]", prompt_text
        )
        if cancel_delay_match:
            delay = (
                float(cancel_delay_match.group(1))
                if cancel_delay_match.group(1)
                else 0.3
            )
            if cancel_event.wait(10):
                time.sleep(delay)
                emit_text(session_id, "interrupt-cancelled-delayed")
                finish_prompt(request_id, session_id, session, cancel_event, "cancelled")
            else:
                emit_text(session_id, "interrupt-cancel-delay-timeout")
                finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        side_effect_match = re.search(
            r"\[interrupt-side-effect(?::([A-Za-z0-9_.-]+))?\]", prompt_text
        )
        if side_effect_match:
            name = side_effect_match.group(1) or "side-effect.txt"
            if name in (".", "..") or name.startswith("."):
                name = "side-effect.txt"
            cwd = session.get("cwd") or os.getcwd()
            try:
                (Path(cwd) / name).write_text("side-effect\n", encoding="utf-8")
                emit_text(session_id, "side-effect-written")
            except OSError:
                emit_text(session_id, "side-effect-write-failed")
            if cancel_event.wait(60):
                finish_prompt(request_id, session_id, session, cancel_event, "cancelled")
            else:
                finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        if "[model]" in prompt_text:
            effort = session.get("effort")
            emit_text(
                session_id,
                f"MODEL={session.get('model')};EFFORT={effort if effort else 'none'};TURN={turn}",
            )
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        if "[hang]" in prompt_text:
            time.sleep(3600)
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        if "[unresponsive]" in prompt_text:
            time.sleep(3600)
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return

        slow_match = re.search(r"\[slow(?::([0-9]+(?:\.[0-9]+)?))?\]", prompt_text)
        if slow_match:
            seconds = float(slow_match.group(1)) if slow_match.group(1) else 2.0
            emit_text(session_id, "slow-")
            emit_text(session_id, "working")
            if cancel_event.wait(seconds):
                finish_prompt(request_id, session_id, session, cancel_event, "cancelled")
                return
            emit_text(session_id, " done")
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return

        if "[permission" in prompt_text:
            permission_delay_match = re.search(
                r"\[permission-delay(?::([0-9]+(?:\.[0-9]+)?))?\]", prompt_text
            )
            if permission_delay_match:
                delay = (
                    float(permission_delay_match.group(1))
                    if permission_delay_match.group(1)
                    else 0.2
                )
                if cancel_event.wait(delay):
                    finish_prompt(
                        request_id, session_id, session, cancel_event, "cancelled"
                    )
                    return
            include_reject = "[permission-no-reject]" not in prompt_text
            options = [
                {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                {"optionId": "allow-always", "name": "Always allow", "kind": "allow_always"},
            ]
            if include_reject:
                options.extend(
                    [
                        {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
                        {"optionId": "reject-always", "name": "Always reject", "kind": "reject_always"},
                    ]
                )
            tool_update: dict[str, Any] | None = {
                "sessionUpdate": "tool_call",
                "toolCallId": "call_perm",
                "title": "Mock execute command",
                "kind": "execute",
                "name": "mock_shell",
                "status": "pending",
            }
            request_tool_call: dict[str, Any] | None = None
            request_session_id = session_id
            request_meta: dict[str, Any] | None = None
            if "[permission-custom]" in prompt_text:
                tool_update = None
                try:
                    raw_input = json.loads(os.environ.get("CB_MOCK_PERMISSION_RAW_INPUT", "{}"))
                except ValueError:
                    raw_input = {}

                def _replace_cwd(value: Any, cwd: str) -> Any:
                    if isinstance(value, str):
                        return value.replace("{cwd}", cwd)
                    if isinstance(value, dict):
                        return {key: _replace_cwd(item, cwd) for key, item in value.items()}
                    if isinstance(value, list):
                        return [_replace_cwd(item, cwd) for item in value]
                    return value

                raw_input = _replace_cwd(raw_input, session.get("cwd") or os.getcwd())
                tool_name = os.environ.get("CB_MOCK_PERMISSION_TOOL", "Read")
                request_tool_call = {
                    "toolCallId": "call_custom",
                    "status": "pending",
                    "rawInput": raw_input,
                }
                if os.environ.get("CB_MOCK_PERMISSION_META_STYLE") == "params":
                    request_meta = {"codebuddy.ai/toolName": tool_name}
                else:
                    request_tool_call["_meta"] = {"codebuddy.ai/toolName": tool_name}
                other_tool = os.environ.get("CB_MOCK_PERMISSION_CONFLICT_TOOL")
                if other_tool:
                    if isinstance(request_meta, dict):
                        request_tool_call["_meta"] = {
                            "codebuddy.ai/toolName": other_tool
                        }
                    else:
                        request_meta = {"codebuddy.ai/toolName": other_tool}
                stored_raw = os.environ.get("CB_MOCK_PERMISSION_STORED_RAW_INPUT")
                stored_tool = os.environ.get("CB_MOCK_PERMISSION_STORED_TOOL")
                if stored_raw is not None or stored_tool:
                    stored_update: dict[str, Any] = {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "call_custom",
                        "title": "Stored custom operation",
                        "status": "pending",
                    }
                    if stored_raw is not None:
                        try:
                            stored_raw_value = json.loads(stored_raw)
                        except ValueError:
                            stored_raw_value = {}
                        stored_update["rawInput"] = _replace_cwd(
                            stored_raw_value, session.get("cwd") or os.getcwd()
                        )
                    if stored_tool:
                        stored_update["_meta"] = {
                            "codebuddy.ai/toolName": stored_tool
                        }
                    tool_update = stored_update
                if os.environ.get("CB_MOCK_PERMISSION_AMBIGUOUS") == "1":
                    options = [
                        {"optionId": "allow-once-1", "name": "Allow once (a)", "kind": "allow_once"},
                        {"optionId": "allow-once-2", "name": "Allow once (b)", "kind": "allow_once"},
                        {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
                    ]
                if os.environ.get("CB_MOCK_PERMISSION_WRONG_SESSION") == "1":
                    request_session_id = "wrong-session-id"
            elif "[permission-write]" in prompt_text:
                # Mirrors a real CodeBuddy request: no title/kind, tool name in _meta.
                tool_update = None
                request_tool_call = {
                    "toolCallId": "call_write",
                    "status": "pending",
                    "rawInput": {
                        "file_path": "/absolute/placeholder/baton-check.txt",
                        "content": "BATON-721",
                    },
                    "_meta": {"codebuddy.ai/toolName": "Write"},
                }
            elif "[permission-update]" in prompt_text:
                tool_update = {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call_update",
                    "title": "Stored update operation",
                    "kind": "edit",
                    "name": "mock_edit",
                    "status": "pending",
                    "rawInput": {"file_path": "/absolute/placeholder/from-update.txt", "content": "UPDATED"},
                    "locations": [{"path": "/absolute/placeholder/from-update.txt"}],
                }
                request_tool_call = {"toolCallId": "call_update", "status": "pending"}
            elif "[permission-missing]" in prompt_text:
                tool_update = None
                request_tool_call = {"toolCallId": "call_missing"}
            elif "[permission-ambiguous]" in prompt_text:
                options = [
                    {"optionId": "allow-once-1", "name": "Allow once (a)", "kind": "allow_once"},
                    {"optionId": "allow-once-2", "name": "Allow once (b)", "kind": "allow_once"},
                    {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
                ]
            elif "[permission-wrong-session]" in prompt_text:
                request_session_id = "wrong-session-id"
            if tool_update is not None:
                emit_update(session_id, tool_update)
            result = ask_permission(
                session_id,
                cancel_event,
                options,
                tool_call=request_tool_call,
                request_session_id=request_session_id,
                request_meta=request_meta,
            )
            outcome = result.get("outcome") if isinstance(result, dict) else {}
            if not isinstance(outcome, dict):
                outcome = {"outcome": "cancelled"}
            decision = select_kind(outcome, options)
            tool_id = (
                request_tool_call.get("toolCallId")
                if isinstance(request_tool_call, dict) and request_tool_call.get("toolCallId")
                else (tool_update.get("toolCallId") if tool_update else "call_perm")
            )
            if decision in ("allow_once", "allow_always"):
                emit_update(
                    session_id,
                    {"sessionUpdate": "tool_call_update", "toolCallId": tool_id, "status": "completed"},
                )
                emit_text(session_id, "mock permission allow-executed")
            elif decision in ("reject_once", "reject_always"):
                emit_update(
                    session_id,
                    {"sessionUpdate": "tool_call_update", "toolCallId": tool_id, "status": "failed"},
                )
                emit_text(session_id, "mock permission denied")
            else:
                emit_update(
                    session_id,
                    {"sessionUpdate": "tool_call_update", "toolCallId": tool_id, "status": "failed"},
                )
                emit_text(session_id, "mock permission cancelled")
            stop = "cancelled" if cancel_event.is_set() else "end_turn"
            if (
                stop == "end_turn"
                and "[permission-stop-cancelled]" in prompt_text
                and decision in ("reject_once", "reject_always")
            ):
                # Simulates a real CLI that reports stopReason=cancelled while
                # the approval record still carries an explicit reject decision.
                stop = "cancelled"
            finish_prompt(request_id, session_id, session, cancel_event, stop)
            return

        if "[fs-request]" in prompt_text:
            response = request_client(
                "fs/read_text_file",
                {"sessionId": session_id, "path": "/definitely/not/read/by/mock", "line": 1, "limit": 1},
            )
            if isinstance(response.get("error"), dict) and response["error"].get("code") == -32601:
                emit_text(session_id, "unsupported-request-rejected")
            elif "result" in response:
                emit_text(session_id, "unsupported-request-unexpectedly-handled")
            else:
                emit_text(session_id, "unsupported-request-no-error")
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return

        if "[usage-eur]" in prompt_text or "[usage]" in prompt_text:
            if "[usage-eur]" in prompt_text:
                emit_update(
                    session_id,
                    {
                        "sessionUpdate": "usage_update",
                        "used": 300,
                        "size": 3000,
                        "cost": {"amount": 0.004, "currency": "EUR"},
                    },
                )
                emit_text(session_id, "usage-eur-done")
            else:
                emit_update(
                    session_id,
                    {
                        "sessionUpdate": "usage_update",
                        "used": 100,
                        "size": 1000,
                        "cost": {"amount": 0.001, "currency": "USD"},
                    },
                )
                emit_update(
                    session_id,
                    {
                        "sessionUpdate": "usage_update",
                        "used": 250,
                        "size": 2000,
                        "cost": {"amount": 0.0025, "currency": "USD"},
                    },
                )
                emit_text(session_id, "usage-done")
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        if "[stream-long]" in prompt_text:
            emit_text(session_id, "STREAM_HEAD " + "P" * 2000 + " STREAM_TAIL")
            if cancel_event.wait(1.0):
                finish_prompt(request_id, session_id, session, cancel_event, "cancelled")
                return
            emit_text(session_id, " stream-finished")
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        if "[long-output]" in prompt_text or "[long-output:plain]" in prompt_text:
            if "[long-output:plain]" in prompt_text:
                emit_text(session_id, "HEAD " + "X" * 5000 + " TAIL")
            else:
                code_lines = "\n".join(
                    f"print('SECRET_CODE_LINE_{index:02d}')" for index in range(12)
                )
                emit_text(
                    session_id,
                    "开始\n```python\n" + code_lines + "\n```\n结束-证据OK",
                )
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        if "[tool-write]" in prompt_text:
            emit_update(
                session_id,
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call_write_done",
                    "title": "Mock edit",
                    "kind": "edit",
                    "name": "mock_edit",
                    "status": "pending",
                },
            )
            emit_update(
                session_id,
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "call_write_done",
                    "status": "completed",
                },
            )
            emit_text(session_id, "edit-done")
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return
        if "[tool]" in prompt_text:
            emit_update(
                session_id,
                {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "mock thinking"},
                },
            )
            emit_update(
                session_id,
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call_tool",
                    "title": "Mock tool run",
                    "kind": "other",
                    "name": "mock_tool",
                    "status": "pending",
                },
            )
            emit_update(
                session_id,
                {"sessionUpdate": "tool_call_update", "toolCallId": "call_tool", "status": "completed"},
            )
            emit_text(session_id, "tool-")
            emit_text(session_id, "done")
            finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
            return

        # Default deterministic reply, split into chunks to exercise streaming.
        emit_text(session_id, "MOCK_")
        emit_text(session_id, f"OK(turn={turn}): ")
        emit_text(session_id, prompt_text)
        finish_prompt(request_id, session_id, session, cancel_event, "end_turn")
    except Exception as exc:  # pragma: no cover - defensive
        _debug(f"worker error {exc.__class__.__name__}")
        finish_prompt(request_id, session_id, session, cancel_event, "cancelled")


def handle_message(msg: dict[str, Any]) -> None:
    method = msg.get("method")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    if isinstance(method, str):
        if "id" not in msg:
            if method == "session/cancel":
                session_id = params.get("sessionId")
                with STATE_LOCK:
                    session = _SESSIONS.get(session_id) if isinstance(session_id, str) else None
                    event = session.get("cancel_event") if session else None
                    die_on_cancel = bool(session.get("die_on_cancel")) if session else False
                if event is not None:
                    event.set()
                if die_on_cancel:
                    os._exit(0)
            return
        request_id = msg.get("id")
        if method == "initialize":
            init_error = os.environ.get("CB_MOCK_INIT_ERROR", "").strip().lower()
            if init_error in ("login", "auth"):
                send_response(
                    request_id,
                    error={"code": -32001, "message": "login required: not logged in"},
                )
                return
            if init_error in ("model", "model_unavailable"):
                send_response(
                    request_id,
                    error={"code": -32002, "message": "model not found or unavailable"},
                )
                return
            send_response(
                request_id,
                result={
                    "protocolVersion": 1,
                    "agentCapabilities": {
                        "loadSession": os.environ.get("CB_MOCK_LOAD_SESSION", "1") != "0"
                    },
                    "agentInfo": {"name": "mock-codebuddy", "title": "Mock CodeBuddy ACP", "version": PACKAGE_VERSION},
                    "authMethods": [],
                },
            )
            return
        if method == "session/new":
            new_error = os.environ.get("CB_MOCK_NEW_ERROR", "").strip().lower()
            if new_error in ("login", "auth"):
                send_response(
                    request_id,
                    error={"code": -32001, "message": "login required: not logged in"},
                )
                return
            if new_error in ("model", "model_unavailable"):
                send_response(
                    request_id,
                    error={"code": -32002, "message": "model not found or unavailable"},
                )
                return
            cwd = params.get("cwd") if isinstance(params.get("cwd"), str) else os.getcwd()
            session_id = f"mock_sess_{uuid.uuid4().hex[:12]}"
            session = {
                "cwd": cwd,
                "turns": 0,
                "model": CLI_MODEL,
                "effort": CLI_EFFORT,
                "swarm": CLI_SWARM,
                "subagent_permission_mode": CLI_SUBAGENT_PERMISSION_MODE,
                "busy": False,
                "cancel_event": None,
            }
            with STATE_LOCK:
                _SESSIONS[session_id] = session
            save_session(session_id, session)
            send_response(request_id, result={"sessionId": session_id})
            return
        if method == "session/load":
            session_id = params.get("sessionId")
            if not isinstance(session_id, str):
                send_response(request_id, error={"code": -32602, "message": "sessionId required"})
                return
            session = load_session_state(session_id)
            if session is None:
                send_response(request_id, error={"code": -32002, "message": "mock session not found"})
                return
            send_response(request_id, result={})
            return
        if method == "session/prompt":
            session_id = params.get("sessionId")
            prompt = params.get("prompt")
            text_parts: list[str] = []
            if isinstance(prompt, list):
                for block in prompt:
                    if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                        text_parts.append(block["text"])
            prompt_text = "".join(text_parts)
            with STATE_LOCK:
                session = _SESSIONS.get(session_id) if isinstance(session_id, str) else None
                if session is None:
                    send_response(request_id, error={"code": -32002, "message": "mock session not found"})
                    return
                lower_prompt = prompt_text.lower()
                if "[login]" in lower_prompt:
                    send_response(
                        request_id,
                        error={"code": -32001, "message": "login required: not logged in"},
                    )
                    return
                if "[model-unavailable]" in lower_prompt:
                    send_response(
                        request_id,
                        error={"code": -32002, "message": "model not found or unavailable"},
                    )
                    return
                if session.get("busy"):
                    send_response(request_id, error={"code": -32000, "message": "mock session busy"})
                    return
                session["busy"] = True
                cancel_event = threading.Event()
                session["cancel_event"] = cancel_event
                session["turns"] = int(session.get("turns", 0)) + 1
                turn = session["turns"]
            save_session(session_id, session)
            threading.Thread(
                target=run_prompt,
                args=(request_id, session_id, session, prompt_text, turn, cancel_event),
                name=f"mock-prompt-{turn}",
                daemon=True,
            ).start()
            return
        # Unknown request method
        send_response(request_id, error={"code": -32601, "message": "mock method not found"})
        return

    # Response to a mock -> client request (e.g. permission)
    if "id" in msg and ("result" in msg or "error" in msg):
        request_id = msg.get("id")
        with PENDING_LOCK:
            entry = _PENDING.get(request_id)
        if entry is not None:
            entry["holder"]["msg"] = msg
            entry["event"].set()


def main(argv: list[str]) -> int:
    global CLI_MODEL, CLI_EFFORT, CLI_SWARM, CLI_SUBAGENT_PERMISSION_MODE
    if "--version" in argv and "--acp" not in argv:
        sys.stdout.write(f"mock-codebuddy {PACKAGE_VERSION}\n")
        return 0
    if "--help" in argv and "--acp" not in argv:
        if os.environ.get("CB_MOCK_HELP_HANG") == "1":
            pid_file = os.environ.get("CB_MOCK_PID_FILE")
            if pid_file:
                try:
                    Path(pid_file).write_text(str(os.getpid()), encoding="utf-8")
                except OSError:
                    pass
            time.sleep(3600)
            return 0
        help_exit = os.environ.get("CB_MOCK_HELP_EXIT", "").strip()
        if help_exit:
            try:
                code = int(help_exit)
            except ValueError:
                code = 1
            if code != 0:
                sys.stderr.write("mock help failed\n")
                return code
        sys.stdout.write(HELP_TEXT)
        return 0
    i = 0
    while i < len(argv):
        arg = argv[i]
        value: str | None = None
        flag: str | None = None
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
        elif arg == "--swarm":
            CLI_SWARM = True
            i += 1
            continue
        elif arg == "--subagent-permission-mode":
            flag = "--subagent-permission-mode"
        elif arg.startswith("--subagent-permission-mode="):
            flag = "--subagent-permission-mode"
            value = arg.split("=", 1)[1]
        if flag is not None:
            if value is None:
                if i + 1 >= len(argv):
                    sys.stderr.write(f"{flag} requires a value\n")
                    return 2
                value = argv[i + 1]
                i += 2
            else:
                i += 1
            if flag == "--model":
                CLI_MODEL = value
            elif flag == "--effort":
                CLI_EFFORT = value
            else:
                CLI_SUBAGENT_PERMISSION_MODE = value
            continue
        i += 1
    pid_file = os.environ.get("CB_MOCK_PID_FILE")
    if pid_file:
        try:
            Path(pid_file).write_text(str(os.getpid()), encoding="utf-8")
        except OSError:
            pass
    if os.environ.get("CB_MOCK_BANNER") == "1":
        # Exercise the client's banner-skipping path without logging anything.
        try:
            _OUT.write(b"mock startup banner password=supersecret-not-for-output\n")
            _OUT.flush()
        except (BrokenPipeError, OSError, ValueError):
            return 0
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line.decode("utf-8"))
        except (UnicodeError, ValueError):
            continue
        if isinstance(msg, dict):
            try:
                handle_message(msg)
            except Exception as exc:  # pragma: no cover - defensive
                _debug(f"handler error {exc.__class__.__name__}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
