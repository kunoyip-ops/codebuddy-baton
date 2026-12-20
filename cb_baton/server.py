"""Python stdlib stdio MCP server exposing cb_* tools.

Transport: newline-delimited JSON-RPC 2.0 on stdin/stdout.  stdout is reserved
strictly for MCP frames; diagnostics only go to stderr when CB_BATON_DEBUG=1.
"""

from __future__ import annotations

import json
import signal
import sys
import threading
import time
from typing import Any

from . import __version__
from .config import Config, load_config
from .errors import BatonError
from .manager import BatonManager
from .util import one_line

SUPPORTED_MCP_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_MCP_VERSION = "2025-06-18"
SHUTDOWN_CALL_GRACE_S = 2.0

TOOLS: list[dict[str, Any]] = [
    {
        "name": "cb_health",
        "description": "检查后端、白名单、审批模式和配置；probe=true 时仅做 ACP initialize（不发 prompt）。",
        "inputSchema": {
            "type": "object",
            "properties": {"probe": {"type": "boolean", "default": True}},
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_list_models",
        "description": "从 CLI --help 发现可用模型和 effort 档位（不登录、不调用模型）。",
        "inputSchema": {
            "type": "object",
            "properties": {"refresh": {"type": "boolean", "default": False}},
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_list_workspaces",
        "description": "列出配置 roots 与 workspace home 管理的稳定 workspace_id、名称和路径。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "cb_create_workspace",
        "description": "在 CB_BATON_WORKSPACE_HOME 下幂等创建/注册直接普通非隐藏子工作区；返回 created/workspace_id/path。",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_list_sessions",
        "description": "按最近使用倒序列出本进程会话元数据（不含对话内容）；include_history=true 时附带 CB_BATON_HISTORY_DIR 的最小历史元数据；可按 workspace_id/cwd/limit 过滤。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
                "cwd": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                "include_history": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_send",
        "description": "异步派单。无 workspace_id 默认新建独立会话；workspace_id 默认复用同一精确 cwd 且 model/effort 相同的最近空闲会话，new_session=true 强制新建；session_id 继续指定会话；workspace_name（与 cwd/workspace_id/session_id 互斥）首次派单自动创建并注册。model 默认 deepseek-v4.1-flash；返回 run_id/session_id/continued_session/model/effort。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string"},
                "cwd": {"type": "string", "description": "白名单内的绝对目录；单根可省略"},
                "session_id": {"type": "string"},
                "workspace_id": {"type": "string"},
                "workspace_name": {"type": "string"},
                "new_session": {"type": "boolean"},
                "model": {"type": "string", "description": "模型 id；默认 deepseek-v4.1-flash"},
                "effort": {"type": "string", "description": "思考强度：minimal/low/medium/high/xhigh/max"},
            },
            "required": ["task"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_dispatch",
        "description": "派单并等待精简结果；支持 model/effort 与 workspace_id/workspace_name/new_session（同 cb_send），可带 session_id 继续会话，最多等 wait_timeout_s 秒。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string"},
                "cwd": {"type": "string"},
                "session_id": {"type": "string"},
                "workspace_id": {"type": "string"},
                "workspace_name": {"type": "string"},
                "new_session": {"type": "boolean"},
                "wait_timeout_s": {"type": "number"},
                "model": {"type": "string"},
                "effort": {"type": "string"},
            },
            "required": ["task"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_wait",
        "description": "等待任务结束。传 run_id、run_ids 或 session_id 之一；超时只返回状态，可再次调用。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "run_ids": {"type": "array", "items": {"type": "string"}},
                "session_id": {"type": "string"},
                "timeout_s": {"type": "number"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_status",
        "description": "非阻塞查看 run、session 或总体状态。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "session_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_cancel",
        "description": "取消活跃 run 并在宽限后终止其子进程；传空闲 session_id 可关闭该会话子进程。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "session_id": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
]

_TOOL_NAMES = {tool["name"] for tool in TOOLS}


class McpServer:
    def __init__(self, config: Config | None = None):
        self.config = load_config() if config is None else config
        self.manager = BatonManager(self.config)
        self._write_lock = threading.Lock()
        self._out = sys.stdout.buffer
        self._closed = False
        self._calls_cond = threading.Condition()
        self._active_calls = 0

    def _log(self, message: str) -> None:
        if self.config.debug:
            try:
                sys.stderr.write(f"[cb-baton] {message}\n")
                sys.stderr.flush()
            except Exception:
                pass

    def _write(self, obj: dict[str, Any]) -> None:
        data = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self._write_lock:
            if self._closed:
                return
            try:
                self._out.write(data)
                self._out.flush()
            except (BrokenPipeError, OSError, ValueError):
                self._closed = True

    def _respond(self, request_id: Any, result: dict[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "id": request_id, "result": result})

    def _error(self, request_id: Any, code: int, message: str) -> None:
        self._write({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})

    @staticmethod
    def _tool_payload(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return {"content": [{"type": "text", "text": text}], "isError": is_error}

    @staticmethod
    def _success(payload: dict[str, Any]) -> dict[str, Any]:
        if "ok" in payload:
            return payload
        out = {"ok": True}
        out.update(payload)
        return out

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        version = requested if isinstance(requested, str) and requested in SUPPORTED_MCP_VERSIONS else DEFAULT_MCP_VERSION
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "codebuddy-baton", "version": __version__},
            "instructions": "cb_list_models 从 CLI --help 查看模型/effort；cb_send/cb_dispatch 可带 model/effort（默认 deepseek-v4.1-flash）；cb_list_workspaces/cb_list_sessions 查看工作区与空闲会话；cb_create_workspace 幂等创建工作区；cb_dispatch 一次派单取精简结果，长任务用 cb_send 后 cb_wait；workspace_id 只复用同 cwd 且 model/effort 一致的空闲会话，workspace_name 首次派单自动创建，session_id 继续指定会话。默认拒绝审批；native 模式仅明确点击“仅允许一次”才放行。",
        }

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "cb_health":
            probe = args.get("probe", True)
            if not isinstance(probe, bool):
                raise BatonError("invalid_params", "probe 必须是布尔值")
            payload = self.manager.health(probe=probe)
            return self._tool_payload(payload)
        if name == "cb_list_models":
            result = self.manager.list_models(refresh=args.get("refresh", False))
            return self._tool_payload(self._success(result))
        if name == "cb_send":
            if "task" not in args:
                raise BatonError("invalid_params", "缺少 task")
            result = self.manager.send(
                args.get("task"),
                cwd=args.get("cwd"),
                session_id=args.get("session_id"),
                workspace_id=args.get("workspace_id"),
                workspace_name=args.get("workspace_name"),
                new_session=args.get("new_session"),
                model=args.get("model"),
                effort=args.get("effort"),
            )
            return self._tool_payload(self._success(result))
        if name == "cb_dispatch":
            if "task" not in args:
                raise BatonError("invalid_params", "缺少 task")
            result = self.manager.dispatch(
                args.get("task"),
                cwd=args.get("cwd"),
                session_id=args.get("session_id"),
                workspace_id=args.get("workspace_id"),
                workspace_name=args.get("workspace_name"),
                new_session=args.get("new_session"),
                wait_timeout_s=args.get("wait_timeout_s"),
                model=args.get("model"),
                effort=args.get("effort"),
            )
            return self._tool_payload(self._success(result))
        if name == "cb_list_workspaces":
            return self._tool_payload(self._success(self.manager.list_workspaces()))
        if name == "cb_create_workspace":
            return self._tool_payload(self._success(self.manager.create_workspace(args.get("name"))))
        if name == "cb_list_sessions":
            return self._tool_payload(
                self._success(
                    self.manager.list_sessions(
                        workspace_id=args.get("workspace_id"),
                        cwd=args.get("cwd"),
                        limit=args.get("limit"),
                        include_history=args.get("include_history", False),
                    )
                )
            )
        if name == "cb_wait":
            result = self.manager.wait(
                run_id=args.get("run_id"),
                run_ids=args.get("run_ids"),
                session_id=args.get("session_id"),
                timeout_s=args.get("timeout_s"),
            )
            return self._tool_payload(self._success(result))
        if name == "cb_status":
            result = self.manager.status(run_id=args.get("run_id"), session_id=args.get("session_id"))
            return self._tool_payload(self._success(result))
        if name == "cb_cancel":
            result = self.manager.cancel(run_id=args.get("run_id"), session_id=args.get("session_id"))
            return self._tool_payload(self._success(result))
        raise BatonError("unknown_tool", f"未知工具: {name}")

    def _handle_tools_call(self, request_id: Any, params: dict[str, Any]) -> None:
        name = params.get("name")
        args = params.get("arguments", {})
        if not isinstance(name, str) or name not in _TOOL_NAMES:
            self._respond(
                request_id,
                self._tool_payload(
                    {"ok": False, "error": {"code": "unknown_tool", "message": f"未知工具: {one_line(name, 80)}"}},
                    is_error=True,
                ),
            )
            return
        if args is None:
            args = {}
        if not isinstance(args, dict):
            self._respond(
                request_id,
                self._tool_payload(
                    {"ok": False, "error": {"code": "invalid_params", "message": "arguments 必须是对象"}},
                    is_error=True,
                ),
            )
            return
        try:
            result = self._call_tool(name, args)
        except BatonError as exc:
            result = self._tool_payload(
                {"ok": False, "error": {"code": exc.code, "message": exc.message}}, is_error=True
            )
        except Exception as exc:  # pragma: no cover - defensive
            self._log(f"tool {name} internal error {exc.__class__.__name__}")
            result = self._tool_payload(
                {"ok": False, "error": {"code": "internal_error", "message": "内部错误"}}, is_error=True
            )
        self._respond(request_id, result)

    def _handle_message(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if not isinstance(method, str):
            if "id" in msg:
                self._error(msg.get("id"), -32600, "Invalid Request")
            return
        request_id = msg.get("id")
        has_id = "id" in msg
        params = msg.get("params")
        if not isinstance(params, dict):
            params = {}
        if method == "initialize":
            if has_id:
                self._respond(request_id, self._initialize(params))
            return
        if method == "notifications/initialized":
            return
        if method == "notifications/cancelled":
            return
        if method == "ping":
            if has_id:
                self._respond(request_id, {})
            return
        if method == "tools/list":
            if has_id:
                self._respond(request_id, {"tools": TOOLS})
            return
        if method == "tools/call":
            if not has_id:
                return
            # Handle concurrently so cb_cancel/cb_status can be served while cb_wait blocks.
            with self._calls_cond:
                self._active_calls += 1
            threading.Thread(
                target=self._run_tools_call, args=(request_id, params), name="cb-mcp-call", daemon=True
            ).start()
            return
        if has_id:
            self._error(request_id, -32601, f"Method not found: {one_line(method, 80)}")

    def _run_tools_call(self, request_id: Any, params: dict[str, Any]) -> None:
        try:
            self._handle_tools_call(request_id, params)
        finally:
            with self._calls_cond:
                self._active_calls = max(0, self._active_calls - 1)
                self._calls_cond.notify_all()

    def serve(self) -> None:
        try:
            for raw in sys.stdin.buffer:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8"))
                except (UnicodeError, json.JSONDecodeError, ValueError):
                    self._error(None, -32700, "Parse error")
                    continue
                if not isinstance(msg, dict):
                    self._error(None, -32600, "Invalid Request")
                    continue
                try:
                    self._handle_message(msg)
                except Exception as exc:  # pragma: no cover - defensive
                    self._log(f"message handler error {exc.__class__.__name__}")
                    if "id" in msg:
                        self._error(msg.get("id"), -32603, "Internal error")
        finally:
            # Give already-dispatched quick tool calls a brief chance to flush
            # their responses before cancelling runs and closing child processes.
            deadline = time.monotonic() + SHUTDOWN_CALL_GRACE_S
            with self._calls_cond:
                while self._active_calls > 0:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._calls_cond.wait(min(remaining, 0.1))
            with self._write_lock:
                self._closed = True
            self.manager.shutdown()


def serve() -> None:
    def _raise_exit(signum, frame):  # pragma: no cover - signal path
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _raise_exit)
    except (ValueError, OSError):
        pass
    server = McpServer()
    try:
        server.serve()
    except KeyboardInterrupt:
        pass
    finally:
        server.manager.shutdown()
