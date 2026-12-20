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
from . import efficiency
from .approval import ApprovalResult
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
        "description": "从 CLI --help 发现模型和 effort（不登录、不调用模型）。",
        "inputSchema": {
            "type": "object",
            "properties": {"refresh": {"type": "boolean", "default": False}},
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_list_workspaces",
        "description": "列出配置 roots 与 workspace home 管理的 workspace_id、名称与路径。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "cb_create_workspace",
        "description": "在 CB_BATON_WORKSPACE_HOME 下幂等创建普通非隐藏子工作区。",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_list_sessions",
        "description": "按最近使用倒序列出本进程会话；可按 workspace_id/cwd/limit/query 过滤；include_history 附带最小历史元数据。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
                "cwd": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                "include_history": {"type": "boolean", "default": False},
                "query": {"type": "string", "description": "标题/目录/session_id 子串，忽略大小写"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_send",
        "description": "异步派单；task/message、effort/reasoning_effort 等价（冲突拒绝）；忙时 followup 排队，interrupt 有条件确认，steer 不支持；checks/team/interactive 见说明；delivery=in_place；expected_cwd 校验。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string"},
                "message": {"type": "string"},
                "cwd": {"type": "string"},
                "session_id": {"type": "string"},
                "workspace_id": {"type": "string"},
                "workspace_name": {"type": "string"},
                "new_session": {"type": "boolean"},
                "model": {"type": "string"},
                "effort": {"type": "string"},
                "reasoning_effort": {"type": "string"},
                "mode": {"type": "string", "enum": ["followup", "steer", "interrupt"]},
                "team": {"type": "boolean"},
                "checks": {"type": "array", "items": {"type": "string"}},
                "interactive": {"type": "boolean"},
                "delivery": {"type": "string", "enum": ["in_place"]},
                "expected_cwd": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_dispatch",
        "description": "派单并等待；参数同 cb_send，加 wait_timeout_s；结果层限长并抑制完整代码/长流式输出。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string"},
                "message": {"type": "string"},
                "cwd": {"type": "string"},
                "session_id": {"type": "string"},
                "workspace_id": {"type": "string"},
                "workspace_name": {"type": "string"},
                "new_session": {"type": "boolean"},
                "wait_timeout_s": {"type": "number"},
                "model": {"type": "string"},
                "effort": {"type": "string"},
                "reasoning_effort": {"type": "string"},
                "mode": {"type": "string", "enum": ["followup", "steer", "interrupt"]},
                "team": {"type": "boolean"},
                "checks": {"type": "array", "items": {"type": "string"}},
                "interactive": {"type": "boolean"},
                "delivery": {"type": "string", "enum": ["in_place"]},
                "expected_cwd": {"type": "string"},
            },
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
    {
        "name": "cb_read_session",
        "description": "只读本进程内存中会话最近消息（每条至多 2000 字符；last 默认 10、最大 50；重启后为空）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "last": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_call",
        "description": "白名单代理 cb_list_runs 等隐藏工具（含 cb_usage/cb_usage_report/cb_task_summary）；未知返回完整目录。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "白名单中的工具名"},
                "arguments": {"type": "object", "description": "目标工具的参数，默认 {}"},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
]

HIDDEN_TOOLS: list[dict[str, Any]] = [
    {
        "name": "cb_list_runs",
        "description": "列出最近的 run（含启用历史后的终态摘要）（最新在前），可按 session_id 过滤；limit 默认 10、最大 100。只读。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_session_activity",
        "description": "只读查看会话桥内活动：busy、活动 run、排队项、待审批、子进程；不包含 ACP 没有的子代理/后台作业/提醒。",
        "inputSchema": {
            "type": "object",
            "properties": {"session_id": {"type": "string"}},
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_update_queued",
        "description": "修改仍排队中的消息：edit 替换文本、remove 取消该排队项、steer 不支持并明确拒绝（不改状态）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "action": {"type": "string", "enum": ["edit", "remove", "steer"]},
                "message": {"type": "string", "description": "edit 的新文本（非空）"},
            },
            "required": ["run_id", "action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_rename_session",
        "description": "设置会话显示标题，默认仅内存，可选本地保存，不改 ACP 或路径。",
        "inputSchema": {
            "type": "object",
            "properties": {"session_id": {"type": "string"}, "title": {"type": "string"}},
            "required": ["session_id", "title"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_rename_workspace",
        "description": "设置工作区显示标题，默认仅内存，可选本地保存（workspace_id 或 path 定位），不改目录或路径。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "workspace_id": {"type": "string"},
                "path": {"type": "string"},
            },
            "required": ["title"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_answer",
        "description": "只提交当前 needs_input 问题的选项或文字并在同一会话继续；不能用于审批，过期/重复/已取消回答拒绝。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "session_id": {"type": "string"},
                "question_id": {"type": "string"},
                "answer": {"type": "string"},
                "option": {"type": ["string", "integer"]},
                "text": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_usage",
        "description": "只读效率统计（可按 run_id/session_id/workspace_id 及完成时间过滤）：派单、结果字符数、各终态耗时、工具分类、审批原因、CLI usage 最新快照与费用币种；since/until 为带时区 ISO 时间，按完成时间左闭右开；不累计上下文快照、不记录正文。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "session_id": {"type": "string"},
                "workspace_id": {"type": "string"},
                "since": {"type": "string", "description": "带时区 ISO 时间（含该时刻）"},
                "until": {"type": "string", "description": "带时区 ISO 时间（不含该时刻）"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_usage_report",
        "description": "只读效率报告：总计并按 session/workspace 分组；可按 workspace_id/session_id 及 since/until 完成时间左闭右开过滤；compact=true 仅返回精简总计（含检查通过/失败/未跑、回传减量、派单数）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_id": {"type": "string"},
                "session_id": {"type": "string"},
                "since": {"type": "string", "description": "带时区 ISO 时间（含该时刻）"},
                "until": {"type": "string", "description": "带时区 ISO 时间（不含该时刻）"},
                "compact": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_task_summary",
        "description": "只读任务摘要：状态、耗时、结果字符数、工具分类、审批原因、usage 快照、无变更证据；since/until 为带时区 ISO 时间，按完成时间左闭右开；不含正文/源码/凭证。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "session_id": {"type": "string"},
                "workspace_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
                "since": {"type": "string", "description": "带时区 ISO 时间（含该时刻）"},
                "until": {"type": "string", "description": "带时区 ISO 时间（不含该时刻）"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cb_recovery_report",
        "description": "只读恢复发现：仅列出当前授权 cwd 下历史未完成会话（可选 session_id/limit，默认 20、最大 100），分类为本进程活跃/其他进程锁占用/疑似中断/不可判定，并给出小摘要与续接建议；不重放任务、不提交审批/回答、不自动发起新回合、不写正文。续接须人工先核对副作用，再用 cb_send 显式 session_id + expected_cwd。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
            "additionalProperties": False,
        },
    },
]

_TOOL_NAMES = {tool["name"] for tool in TOOLS} | {tool["name"] for tool in HIDDEN_TOOLS}
_PROXY_TOOL_NAMES = {tool["name"] for tool in HIDDEN_TOOLS}
_PROXY_CATALOG = json.dumps(
    [
        {
            "name": tool["name"],
            "description": tool["description"],
            "inputSchema": tool["inputSchema"],
        }
        for tool in HIDDEN_TOOLS
    ],
    ensure_ascii=False,
    separators=(",", ":"),
)


class McpServer:
    def __init__(self, config: Config | None = None):
        self.config = load_config() if config is None else config
        self.manager = BatonManager(self.config)
        self.manager.elicitation_runner = self._elicit_approval
        self._write_lock = threading.Lock()
        self._out = sys.stdout.buffer
        self._closed = False
        self._closing = False
        self._input_closed = threading.Event()
        self._server_req_lock = threading.Lock()
        self._pending_client_requests: dict[Any, dict[str, Any]] = {}
        self._next_server_req_id = 0
        self._client_initialized = False
        self._client_elicitation_declared = False
        self._client_form_elicitation = False
        self._call_ctx = threading.local()
        self._calls_cond = threading.Condition()
        self._active_calls = 0

    def _log(self, message: str) -> None:
        if self.config.debug:
            try:
                sys.stderr.write(f"[cb-baton] {message}\n")
                sys.stderr.flush()
            except Exception:
                pass

    def _write(self, obj: dict[str, Any]) -> bool:
        data = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self._write_lock:
            if self._closed:
                return False
            try:
                self._out.write(data)
                self._out.flush()
                return True
            except (BrokenPipeError, OSError, ValueError):
                self._closed = True
                return False

    def _respond(self, request_id: Any, result: dict[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "id": request_id, "result": result})

    def _error(self, request_id: Any, code: int, message: str) -> None:
        self._write({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})

    @staticmethod
    def _tool_payload(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
        safe_payload = efficiency.sanitize_mcp_payload(payload)
        text = json.dumps(safe_payload, ensure_ascii=False, separators=(",", ":"))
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
        capabilities = params.get("capabilities") if isinstance(params, dict) else None
        elicitation = (
            capabilities.get("elicitation") if isinstance(capabilities, dict) else None
        )
        declared = isinstance(elicitation, dict)
        form_supported = False
        if declared:
            if "form" in elicitation:
                form_supported = isinstance(elicitation.get("form"), dict)
            else:
                # MCP 2025-06-18 form elicitation is declared as {}; explicit
                # url-only or other non-form shapes are not form support.
                form_supported = len(elicitation) == 0
        self._client_initialized = True
        self._client_elicitation_declared = declared
        self._client_form_elicitation = form_supported
        self.manager.set_client_capabilities(
            {
                "initialized": True,
                "elicitation_declared": declared,
                "form_elicitation": form_supported,
            }
        )
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "codebuddy-baton", "version": __version__},
            "instructions": "cb_list_models 查模型/effort；cb_send/cb_dispatch 支持 task/message、effort/reasoning_effort（冲突拒绝，默认 deepseek-v4.1-flash）；忙时 followup 有界排队，interrupt 仅 running 且无审批/问答/检查/排队时确认取消后续发（不回滚），steer 不支持；checks 外部命令逐条确认（silent/reject 不执行）；项目预授权下可单独请求内置静态检查 builtin:python-syntax、builtin:json、builtin:toml、builtin:conflicts，不执行项目代码；team 仅新会话请求 swarm（不保证组队、禁止混用）；interactive=true 启用 baton-question，cb_answer 不能代审批。审批默认 reject；native 仅显式“仅允许一次”；hybrid 仅自动放行 cwd 内安全 txt/md/rst 读取/新建小文本写；CB_BATON_PREAUTH=project（默认 off，需 hybrid 搭配 client 或 silent）额外放行 cwd 内非敏感源码 Read/新小 Write/唯一精确 Edit/只读 ls/find/head，须与活跃调用严格匹配，git 不自动批准，silent 拒绝未预授权操作且不弹窗。client 渠道人工确认只走活跃 cb_dispatch/cb_wait 的 MCP form elicitation（不弹系统窗、异步有界、失败 fail closed）；checks 同渠道。workspace_id 仅复用同 cwd 且 model/effort/team 一致空闲会话；cb_call 代理 cb_list_runs、cb_recovery_report（只读发现中断，先核对副作用再显式续接）等隐藏工具（含 cb_answer、cb_usage、cb_usage_report、cb_task_summary），cb_read_session 等只读内存。cb_dispatch 等待结果（needs_input 提前返回），长任务用 cb_send+cb_wait。效率：delivery=in_place 就地交付（原 cwd 修改/自测、只回变更/证据/阻塞、拒绝即停不重试、不回传源码）；expected_cwd 规范化精确匹配，失败前置拒绝、不扩权/不建目录；同项目同任务活跃/排队防重复；连续审批拒绝（含带 reject 证据的 cancelled）与 completed 无变更证据提醒；MCP 结果层 final_text<=3000、progress_text<=400，抑制长代码/整段源码（truncated/code_suppressed），问答/检查/错误保留；统计默认内存，启用历史目录时可查询终态摘要、仅汇总显式回合用量，费用快照非账单，不累计上下文快照、不声称节省比例、不记凭证正文。",
        }

    def _resolve_client_response(self, msg: dict[str, Any]) -> None:
        request_id = msg.get("id")
        with self._server_req_lock:
            pending = self._pending_client_requests.pop(request_id, None)
        if pending is None:
            return
        if "error" in msg:
            pending["error"] = msg.get("error")
        else:
            pending["result"] = msg.get("result")
        pending["event"].set()

    def _remove_pending_client_request(self, request_id: Any) -> None:
        with self._server_req_lock:
            self._pending_client_requests.pop(request_id, None)

    def _request_client(
        self,
        method: str,
        params: dict[str, Any],
        timeout_s: float,
        cancel_event: threading.Event | None,
        is_still_active: Any = None,
    ) -> tuple[str, Any]:
        if cancel_event is not None and cancel_event.is_set():
            return "cancelled", None
        if callable(is_still_active) and not is_still_active():
            return "expired", None
        with self._server_req_lock:
            self._next_server_req_id += 1
            request_id = f"cb_srv_{self._next_server_req_id}"
            pending: dict[str, Any] = {
                "event": threading.Event(),
                "result": None,
                "error": None,
            }
            self._pending_client_requests[request_id] = pending
        sent = self._write(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        if not sent:
            self._remove_pending_client_request(request_id)
            return "error", None
        deadline = time.monotonic() + max(0.0, timeout_s)
        try:
            while True:
                if pending["event"].wait(0.05):
                    if callable(is_still_active) and not is_still_active():
                        self._remove_pending_client_request(request_id)
                        return "expired", None
                    break
                if callable(is_still_active) and not is_still_active():
                    self._remove_pending_client_request(request_id)
                    self._write(
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/cancelled",
                            "params": {"requestId": request_id, "reason": "expired"},
                        }
                    )
                    return "expired", None
                if cancel_event is not None and cancel_event.is_set():
                    self._remove_pending_client_request(request_id)
                    self._write(
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/cancelled",
                            "params": {"requestId": request_id, "reason": "cancelled"},
                        }
                    )
                    return "cancelled", None
                if self._closed or self._closing or self._input_closed.is_set():
                    self._remove_pending_client_request(request_id)
                    return "error", None
                if time.monotonic() >= deadline:
                    self._remove_pending_client_request(request_id)
                    self._write(
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/cancelled",
                            "params": {"requestId": request_id, "reason": "timeout"},
                        }
                    )
                    return "timeout", None
        finally:
            self._remove_pending_client_request(request_id)
        if pending["error"] is not None:
            return "error", pending["error"]
        return "ok", pending["result"]

    @staticmethod
    def _explicit_elicitation_confirm(result: dict[str, Any]) -> bool:
        if result.get("action") != "accept":
            return False
        content = result.get("content")
        if not isinstance(content, dict):
            return False
        # The requested form has exactly one field: allow_once.  Empty forms,
        # aliases, extra keys and non-boolean truthy values are all rejected.
        if set(content.keys()) != {"allow_once"}:
            return False
        return content.get("allow_once") is True

    def _elicit_for_active_dispatch(
        self,
        spec: Any,
        cancel_event: threading.Event,
        timeout_s: float,
        *,
        run: Any = None,
    ) -> ApprovalResult | None:
        """Use form elicitation only for an active, associated cb_dispatch call."""
        if not self._client_initialized or not self._client_form_elicitation:
            return None
        ctx = getattr(run, "client_context", None) if run is not None else None
        if not isinstance(ctx, dict) or not ctx.get("active") or ctx.get("tool") != "cb_dispatch":
            return None
        if self._closed or self._closing or self._input_closed.is_set():
            return None
        message = spec.message + "\n\n请在表单中明确确认：仅本次放行；拒绝、取消或超时都不会执行。"
        requested_schema = {
            "type": "object",
            "properties": {
                "allow_once": {
                    "type": "boolean",
                    "title": "仅允许一次",
                    "description": "仅允许本次工具调用；不会持久授权",
                }
            },
            "required": ["allow_once"],
        }

        def _still_active() -> bool:
            return bool(
                isinstance(ctx, dict)
                and ctx.get("active")
                and ctx.get("tool") == "cb_dispatch"
            )

        try:
            status, result = self._request_client(
                "elicitation/create",
                {"message": message, "requestedSchema": requested_schema},
                timeout_s,
                cancel_event,
                is_still_active=_still_active,
            )
        except Exception:
            return ApprovalResult(False, "elicitation_failed")
        if status == "timeout":
            return ApprovalResult(False, "elicitation_timeout")
        if status == "cancelled":
            return ApprovalResult(False, "elicitation_cancelled")
        if status == "expired":
            return ApprovalResult(False, "elicitation_expired")
        if status != "ok" or not isinstance(result, dict):
            return ApprovalResult(False, "elicitation_failed")
        action = result.get("action")
        if action == "decline":
            return ApprovalResult(False, "elicitation_declined")
        if action == "cancel":
            return ApprovalResult(False, "elicitation_cancelled")
        if not _still_active():
            return ApprovalResult(False, "elicitation_expired")
        if self._explicit_elicitation_confirm(result):
            return ApprovalResult(True, "user_allowed_once")
        return ApprovalResult(False, "elicitation_rejected")

    def _elicit_approval(
        self,
        spec: Any,
        cancel_event: threading.Event,
        timeout_s: float,
        *,
        run: Any = None,
    ) -> ApprovalResult | None:
        if self.config.approval_channel == "client":
            return self._elicit_for_client_channel(
                spec, cancel_event, timeout_s, run=run
            )
        return self._elicit_for_active_dispatch(
            spec, cancel_event, timeout_s, run=run
        )

    def _elicit_for_client_channel(
        self,
        spec: Any,
        cancel_event: threading.Event,
        timeout_s: float,
        *,
        run: Any = None,
    ) -> ApprovalResult:
        """Client-only form elicitation bound to the run's active tools/call."""
        if not self._client_initialized or not self._client_form_elicitation:
            return ApprovalResult(False, "elicitation_unavailable")
        if self._closed or self._closing or self._input_closed.is_set():
            return ApprovalResult(False, "elicitation_failed")
        ctx = getattr(run, "approval_client_context", None) if run is not None else None
        if not isinstance(ctx, dict) or ctx.get("active") is not True:
            return ApprovalResult(False, "elicitation_expired")
        tool = ctx.get("tool")
        if tool == "cb_dispatch":
            if getattr(run, "client_context", None) is not ctx:
                return ApprovalResult(False, "elicitation_expired")
        elif tool == "cb_wait":
            if ctx not in getattr(run, "wait_contexts", []):
                return ApprovalResult(False, "elicitation_expired")
            run_ids = ctx.get("run_ids")
            if isinstance(run_ids, (tuple, list)) and run.run_id not in run_ids:
                return ApprovalResult(False, "elicitation_expired")
        else:
            return ApprovalResult(False, "elicitation_expired")
        message = (
            spec.message
            + "\n\n请在表单中明确确认：仅本次放行；拒绝、取消或超时都不会执行。"
        )
        requested_schema = {
            "type": "object",
            "properties": {
                "allow_once": {
                    "type": "boolean",
                    "title": "仅允许一次",
                    "description": "仅允许本次工具调用；不会持久授权",
                }
            },
            "required": ["allow_once"],
        }

        def _still_active() -> bool:
            return bool(
                isinstance(ctx, dict)
                and ctx.get("active") is True
                and not self._closed
                and not self._closing
                and not self._input_closed.is_set()
            )

        try:
            status, result = self._request_client(
                "elicitation/create",
                {"message": message, "requestedSchema": requested_schema},
                timeout_s,
                cancel_event,
                is_still_active=_still_active,
            )
        except Exception:
            return ApprovalResult(False, "elicitation_failed")
        if status == "timeout":
            return ApprovalResult(False, "elicitation_timeout")
        if status == "cancelled":
            return ApprovalResult(False, "elicitation_cancelled")
        if status == "expired":
            return ApprovalResult(False, "elicitation_expired")
        if status != "ok" or not isinstance(result, dict):
            return ApprovalResult(False, "elicitation_failed")
        action = result.get("action")
        if action == "decline":
            return ApprovalResult(False, "elicitation_declined")
        if action == "cancel":
            return ApprovalResult(False, "elicitation_cancelled")
        if not _still_active():
            return ApprovalResult(False, "elicitation_expired")
        if self._explicit_elicitation_confirm(result):
            return ApprovalResult(True, "user_allowed_once")
        return ApprovalResult(False, "elicitation_rejected")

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
            if "task" not in args and "message" not in args:
                raise BatonError("invalid_params", "缺少 task 或 message")
            result = self.manager.send(
                task=args.get("task"),
                message=args.get("message"),
                cwd=args.get("cwd"),
                session_id=args.get("session_id"),
                workspace_id=args.get("workspace_id"),
                workspace_name=args.get("workspace_name"),
                new_session=args.get("new_session"),
                model=args.get("model"),
                effort=args.get("effort"),
                reasoning_effort=args.get("reasoning_effort"),
                mode=args.get("mode"),
                team=args.get("team"),
                checks=args.get("checks"),
                interactive=args.get("interactive"),
                delivery=args.get("delivery"),
                expected_cwd=args.get("expected_cwd"),
            )
            return self._tool_payload(self._success(result))
        if name == "cb_dispatch":
            if "task" not in args and "message" not in args:
                raise BatonError("invalid_params", "缺少 task 或 message")
            ctx = getattr(self._call_ctx, "value", None)
            result = self.manager.dispatch(
                task=args.get("task"),
                message=args.get("message"),
                cwd=args.get("cwd"),
                session_id=args.get("session_id"),
                workspace_id=args.get("workspace_id"),
                workspace_name=args.get("workspace_name"),
                new_session=args.get("new_session"),
                wait_timeout_s=args.get("wait_timeout_s"),
                model=args.get("model"),
                effort=args.get("effort"),
                reasoning_effort=args.get("reasoning_effort"),
                mode=args.get("mode"),
                team=args.get("team"),
                checks=args.get("checks"),
                interactive=args.get("interactive"),
                client_context=ctx,
                delivery=args.get("delivery"),
                expected_cwd=args.get("expected_cwd"),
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
                        query=args.get("query"),
                    )
                )
            )
        if name == "cb_wait":
            ctx = getattr(self._call_ctx, "value", None)
            result = self.manager.wait(
                run_id=args.get("run_id"),
                run_ids=args.get("run_ids"),
                session_id=args.get("session_id"),
                timeout_s=args.get("timeout_s"),
                client_context=ctx,
            )
            return self._tool_payload(self._success(result))
        if name == "cb_status":
            result = self.manager.status(run_id=args.get("run_id"), session_id=args.get("session_id"))
            return self._tool_payload(self._success(result))
        if name == "cb_cancel":
            result = self.manager.cancel(run_id=args.get("run_id"), session_id=args.get("session_id"))
            return self._tool_payload(self._success(result))
        if name == "cb_read_session":
            result = self.manager.read_session(
                args.get("session_id"), last=args.get("last")
            )
            return self._tool_payload(self._success(result))
        if name == "cb_answer":
            result = self.manager.answer(
                run_id=args.get("run_id"),
                session_id=args.get("session_id"),
                answer=args.get("answer"),
                option=args.get("option"),
                text=args.get("text"),
                question_id=args.get("question_id"),
            )
            return self._tool_payload(self._success(result))
        if name == "cb_list_runs":
            result = self.manager.list_runs(
                session_id=args.get("session_id"), limit=args.get("limit")
            )
            return self._tool_payload(self._success(result))
        if name == "cb_session_activity":
            result = self.manager.session_activity(args.get("session_id"))
            return self._tool_payload(self._success(result))
        if name == "cb_update_queued":
            result = self.manager.update_queued(
                run_id=args.get("run_id"),
                action=args.get("action"),
                message=args.get("message"),
            )
            return self._tool_payload(self._success(result))
        if name == "cb_rename_session":
            result = self.manager.rename_session(
                args.get("session_id"), args.get("title")
            )
            return self._tool_payload(self._success(result))
        if name == "cb_rename_workspace":
            result = self.manager.rename_workspace(
                title=args.get("title"),
                workspace_id=args.get("workspace_id"),
                path=args.get("path"),
            )
            return self._tool_payload(self._success(result))
        if name == "cb_usage":
            result = self.manager.usage(
                run_id=args.get("run_id"),
                session_id=args.get("session_id"),
                workspace_id=args.get("workspace_id"),
                since=args.get("since"),
                until=args.get("until"),
            )
            return self._tool_payload(self._success(result))
        if name == "cb_usage_report":
            result = self.manager.usage_report(
                session_id=args.get("session_id"),
                workspace_id=args.get("workspace_id"),
                since=args.get("since"),
                until=args.get("until"),
                compact=args.get("compact"),
            )
            return self._tool_payload(self._success(result))
        if name == "cb_task_summary":
            result = self.manager.task_summary(
                run_id=args.get("run_id"),
                session_id=args.get("session_id"),
                workspace_id=args.get("workspace_id"),
                limit=args.get("limit"),
                since=args.get("since"),
                until=args.get("until"),
            )
            return self._tool_payload(self._success(result))
        if name == "cb_recovery_report":
            result = self.manager.recovery_report(
                session_id=args.get("session_id"),
                limit=args.get("limit"),
            )
            return self._tool_payload(self._success(result))
        if name == "cb_call":
            target = args.get("name")
            if not isinstance(target, str) or not target:
                raise BatonError("invalid_params", "name 必须是非空字符串")
            arguments = args.get("arguments", {})
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                raise BatonError("invalid_params", "arguments 必须是对象")
            if target not in _PROXY_TOOL_NAMES:
                raise BatonError(
                    "unknown_tool",
                    f"未知或不支持代理的工具: {one_line(target, 80)}；"
                    f"可代理目录（name/description/inputSchema）: {_PROXY_CATALOG}",
                )
            return self._call_tool(target, arguments)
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
            if "id" in msg and ("result" in msg or "error" in msg):
                self._resolve_client_response(msg)
                return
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
        name = params.get("name")
        ctx = {
            "active": name in ("cb_dispatch", "cb_wait"),
            "tool": name if isinstance(name, str) else None,
            "request_id": request_id,
        }
        self._call_ctx.value = ctx
        try:
            self._handle_tools_call(request_id, params)
        finally:
            ctx["active"] = False
            if getattr(self._call_ctx, "value", None) is ctx:
                self._call_ctx.value = None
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
            self._input_closed.set()
            self._closing = True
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
