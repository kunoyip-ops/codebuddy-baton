"""Dispatch-efficiency helpers.

Everything in this module is local and in-memory: no files, no network and no
CLI invocation.  The manager calls the small validation/accounting helpers and
the MCP server calls ``sanitize_mcp_payload`` right before serializing a tool
result.  Statistics deliberately keep only counters, durations, category names,
approval reasons and the latest CLI ``usage_update`` snapshot per run; prompts,
results, rawInput, approval targets and credentials are never copied into the
usage records.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Iterable

from .errors import BatonError
from .util import clip_middle, one_line

DELIVERY_IN_PLACE = "in_place"
TERMINAL_STATES = frozenset({"completed", "failed", "cancelled", "timed_out"})

# Prompt appended only when the caller explicitly asks for delivery="in_place".
IN_PLACE_INSTRUCTIONS = "\n".join(
    [
        "",
        "[CodeBuddy Baton 就地交付约定]",
        "请直接在当前工作目录 cwd 内完成修改并自行运行必要的自测；不要切换、推断或创建其他目录，不要申请扩大权限。",
        "最终只回复三部分：变更（文件路径与行为变化摘要）、证据（自测命令与结果摘要）、阻塞（没有则写“无”）。没有实际变更时如实写“无变更”及原因。",
        "不要回传完整源码、完整文件内容或整段 diff；只给路径、符号名、行号、最小必要摘要或证据。",
        "工具审批被拒绝、权限不足、命令失败或其他阻塞时立即停下并如实报告；不要重试同一拒绝，不要换方式绕过审批，不要自动重试或扩大权限。",
    ]
)

# MCP result-layer limits.  They apply to every tool payload right before it is
# serialized, including nested wait/list_runs run summaries.
MCP_FINAL_TEXT_LIMIT = 3000
MCP_PROGRESS_TEXT_LIMIT = 400
MCP_CODE_BLOCK_MIN_CHARS = 300
MCP_CODE_BLOCK_PLACEHOLDER = "…[已抑制完整代码块 {chars} 字符]…"
MCP_UNFENCED_CODE_PLACEHOLDER = "…[已抑制完整代码 {chars} 字符]…"

APPROVAL_FAILURE_CODES = frozenset({"approval_required", "checks_not_authorized"})
APPROVAL_FAILURE_REMINDER_THRESHOLD = 2

USAGE_NOTE = (
    "仅统计本进程内存中保留的 run；每个 run 只保存最新 CLI usage 快照，"
    "不跨 run 累计 used/size；费用按币种分桶；不记录提示词、结果正文、"
    "工具原始参数、审批目标或凭证内容。"
)

NO_CHANGE_EVIDENCE_NOTICE = (
    "无变更证据提示：本次 completed 结果未检测到明确的变更类工具调用（Write/Edit/apply_patch 等）。"
    "如实际修改了文件，请补充变更路径与自测/差异证据；如任务仅查询或本无变更，可忽略本提示。"
)

_SAFE_LABEL_RE = re.compile(r"[^a-z0-9_.:/-]+")
_FENCED_BLOCK_RE = re.compile(r"```[^\n]*\r?\n.*?(?:```|\Z)", re.DOTALL)
_DIFF_BLOCK_RE = re.compile(
    r"(?ms)^(?:diff --git |Index: |--- a/|\+\+\+ b/|@@ ).*?(?=^(?:diff --git |Index: )|\Z)"
)
_CODE_LINE_RE = re.compile(
    r"^\s*(?:@|#!|#include\b|import\s|from\s+\S+\s+import\b|package\s|"
    r"public\s|private\s|protected\s|class\s|def\s|async\s+def\s|"
    r"function\s|func\s|return\b|if\s*\(|for\s*\(|while\s*\(|"
    r"const\s|let\s|var\s|export\s|SELECT\s|INSERT\s|UPDATE\s|DELETE\s|"
    r"CREATE\s+TABLE|diff --git|@@|\+\+\+|---\s|//|/\*|\*|\})"
)

_CHANGE_TOOL_TOKENS = (
    "edit",
    "write",
    "create",
    "delete",
    "remove",
    "move",
    "rename",
    "patch",
    "apply_patch",
    "notebook",
    "replace",
    "insert",
    "append",
    "mkdir",
    "touch",
)

# Subtrees that must stay byte-for-byte untouched by the result-layer limiter.
_PRESERVED_SUBTREES = frozenset(
    {
        "question",
        "checks",
        "checks_requested",
        "error",
        "approval",
        "pending_approval",
        "tool_calls",
        "options",
        "answered",
    }
)


# ---------------------------------------------------------------------------
# delivery / expected_cwd
# ---------------------------------------------------------------------------


def normalize_delivery(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value != DELIVERY_IN_PLACE:
        raise BatonError(
            "invalid_params",
            'delivery 仅支持 "in_place"（省略时保持原默认行为）',
        )
    return value


def path_match_key(value: str | os.PathLike[str]) -> str:
    """Canonical absolute-path key used for exact comparisons.

    ``resolve(strict=True)`` handles ``..``, ``.`` and symlinks; ``normpath``
    and ``normcase`` make the comparison stable on the host platform (notably
    case folding on Windows).  No prefix or parent/child inference is done.
    """
    return os.path.normcase(os.path.normpath(str(value)))


def expected_cwd_key(value: Any) -> str | None:
    """Validate an explicit expected_cwd and return its normalized key."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise BatonError("expected_cwd_invalid", "expected_cwd 必须是非空绝对路径字符串")
    candidate = Path(value)
    if not candidate.is_absolute():
        raise BatonError("expected_cwd_invalid", "expected_cwd 必须是绝对路径")
    try:
        if not candidate.is_dir():
            raise BatonError(
                "expected_cwd_not_directory",
                f"expected_cwd 不存在或不是目录: {value}",
            )
        resolved = candidate.resolve(strict=True)
    except BatonError:
        raise
    except OSError as exc:
        raise BatonError(
            "expected_cwd_invalid",
            f"无法解析 expected_cwd: {one_line(str(exc), 160)}",
        )
    return path_match_key(resolved)


def assert_expected_cwd(expected_key: str | None, actual_cwd: str) -> None:
    if expected_key is None:
        return
    actual_key = path_match_key(actual_cwd)
    if actual_key != expected_key:
        raise BatonError(
            "expected_cwd_mismatch",
            f"expected_cwd 与实际派单目录不一致：期望 {expected_key}，实际 {actual_key}；已拒绝，未派单",
        )


# ---------------------------------------------------------------------------
# duplicate active/queued task guard
# ---------------------------------------------------------------------------


def task_key(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    return re.sub(r"\s+", " ", text).strip()


def duplicate_task_message(run_id: str, session_id: str, state: str) -> str:
    return (
        f"检测到重复任务：同一项目目录已有相同任务的活跃/排队记录 "
        f"run_id={run_id} session_id={session_id} state={state}；"
        "请复用已有 run（cb_wait/cb_status）或取消后再派单，不会重复启动"
    )


# ---------------------------------------------------------------------------
# approval-streak reminder / change evidence
# ---------------------------------------------------------------------------


_DEFINITE_REJECT_DECISIONS = frozenset({"reject", "reject_once", "reject_always"})


def has_definite_approval_rejection(run: Any) -> bool:
    """Return True only for an explicit reject decision in approval records.

    Some real CLI versions surface an approval denial as ``stopReason=cancelled``
    (run state ``cancelled``) while the recorded approval decision is still
    ``reject``.  Plain user cancellation has no approval record with a reject
    decision, and approval records whose decision is ``cancelled`` (timeout,
    expired, dialog cancelled) are not counted as definite rejections.
    """
    if run is None:
        return False
    approvals = getattr(run, "approvals", None) or []
    for record in approvals:
        if isinstance(record, dict):
            decision = record.get("decision")
        else:
            decision = getattr(record, "decision", None)
        if (
            isinstance(decision, str)
            and decision.strip().lower() in _DEFINITE_REJECT_DECISIONS
        ):
            return True
    return False


def note_approval_outcome(
    streaks: dict[str, int],
    cwd: str,
    state: str,
    error_code: str | None,
    *,
    run: Any = None,
) -> tuple[int, str | None]:
    """Update the per-cwd consecutive approval-failure streak.

    Only terminal states recorded through ``_finish_run`` are passed here;
    queued tasks dropped because of an earlier failure/shutdown do not change
    the streak.  A failed run with an approval error code counts, and a
    cancelled run counts only when its approval records contain an explicit
    reject decision.  Any other terminal outcome resets the streak to zero.
    """
    key = path_match_key(cwd)
    approval_failure = (
        state == "failed" and error_code in APPROVAL_FAILURE_CODES
    ) or (
        state == "cancelled" and has_definite_approval_rejection(run)
    )
    if approval_failure:
        streak = streaks.get(key, 0) + 1
    else:
        streak = 0
    streaks[key] = streak
    reminder: str | None = None
    if streak >= APPROVAL_FAILURE_REMINDER_THRESHOLD:
        reminder = (
            f"连续 {streak} 次任务因审批未通过而失败/中止。"
            "请检查审批模式与任务所需授权范围，或调整/拆分任务；"
            "系统不会自动授权，也不会自动重试。"
        )
    return streak, reminder


def tool_category(item: Any) -> str:
    """Return a short, non-sensitive tool category (kind, else name)."""
    if not isinstance(item, dict):
        return "other"
    for field in ("kind", "name"):
        value = item.get(field)
        if not isinstance(value, str):
            continue
        low = value.strip().lower()
        if not low or low in ("other", "unknown"):
            continue
        label = _SAFE_LABEL_RE.sub("_", low).strip("_")[:40]
        if label:
            return label
    return "other"


def is_change_tool(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    for field in ("kind", "name"):
        value = item.get(field)
        if not isinstance(value, str):
            continue
        low = value.strip().lower()
        if any(token in low for token in _CHANGE_TOOL_TOKENS):
            return True
    return False


def change_evidence(run: Any) -> dict[str, Any]:
    """Evidence hint for completed runs, based on recorded tool categories."""
    if getattr(run, "state", None) != "completed":
        return {}
    change_tools: list[str] = []
    for item in getattr(run, "tool_calls", {}).values():
        if not is_change_tool(item):
            continue
        category = tool_category(item)
        if category not in change_tools:
            change_tools.append(category)
    if change_tools:
        return {"status": "detected", "change_tools": change_tools}
    return {"status": "none", "notice": NO_CHANGE_EVIDENCE_NOTICE}


# ---------------------------------------------------------------------------
# in-memory usage statistics
# ---------------------------------------------------------------------------


def validate_usage_filter(
    run_id: Any = None, session_id: Any = None, workspace_id: Any = None
) -> dict[str, str]:
    provided = [
        (key, value)
        for key, value in (
            ("run_id", run_id),
            ("session_id", session_id),
            ("workspace_id", workspace_id),
        )
        if value is not None
    ]
    if len(provided) > 1:
        raise BatonError(
            "invalid_params", "run_id、session_id、workspace_id 最多提供一个过滤条件"
        )
    filters: dict[str, str] = {}
    for key, value in provided:
        if not isinstance(value, str) or not value.strip():
            raise BatonError("invalid_params", f"{key} 必须是非空字符串")
        filters[key] = value
    return filters


def validate_summary_limit(limit: Any) -> int:
    if limit is None:
        return 20
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 100:
        raise BatonError("invalid_params", "limit 必须是 1..100 的整数")
    return limit


def _usage_snapshot(run: Any) -> dict[str, Any] | None:
    usage = getattr(run, "usage", None)
    if not isinstance(usage, dict):
        return None
    snapshot: dict[str, Any] = {}
    used = usage.get("used")
    size = usage.get("size")
    if isinstance(used, (int, float)) and not isinstance(used, bool):
        snapshot["used"] = used
    if isinstance(size, (int, float)) and not isinstance(size, bool):
        snapshot["size"] = size
    cost = usage.get("cost")
    if isinstance(cost, dict):
        amount = cost.get("amount")
        currency = cost.get("currency")
        if (
            isinstance(amount, (int, float))
            and not isinstance(amount, bool)
            and isinstance(currency, str)
        ):
            snapshot["cost"] = {
                "amount": amount,
                "currency": one_line(currency, 16),
            }
    return snapshot or None


def _count_dict(mapping: dict[str, int]) -> dict[str, int]:
    return {key: mapping[key] for key in sorted(mapping)}


def run_record(run: Any, now: float | None = None) -> dict[str, Any]:
    """Build a lightweight, non-sensitive statistics record for one run.

    Only numeric usage/duration metrics, IDs, cwd, state, tool categories and
    approval reasons are kept.  Prompt text, result text, rawInput, titles and
    approval targets are intentionally absent.
    """
    now_value = time.monotonic() if now is None else now
    state = str(getattr(run, "state", "unknown"))
    terminal = state in TERMINAL_STATES
    created = getattr(run, "created_at", None)
    started = getattr(run, "started_at", None)
    finished = getattr(run, "finished_at", None)
    begin = started if started is not None else created
    end = finished if finished is not None else now_value
    elapsed_ms = 0
    if begin is not None and end is not None:
        elapsed_ms = max(0, int((end - begin) * 1000))

    result_chars = 0
    try:
        result_chars = int(run.get_text(0)[2])
    except Exception:
        result_chars = 0

    tool_categories: dict[str, int] = {}
    for item in getattr(run, "tool_calls", {}).values():
        category = tool_category(item)
        tool_categories[category] = tool_categories.get(category, 0) + 1

    approval_reasons: dict[str, int] = {}
    approval_decisions: dict[str, int] = {}
    for record in getattr(run, "approvals", []) or []:
        reason = one_line(getattr(record, "reason", "") or "unknown", 80) or "unknown"
        decision = one_line(getattr(record, "decision", "") or "unknown", 40) or "unknown"
        approval_reasons[reason] = approval_reasons.get(reason, 0) + 1
        approval_decisions[decision] = approval_decisions.get(decision, 0) + 1

    session = run.session
    record: dict[str, Any] = {
        "run_id": run.run_id,
        "session_id": session.session_id,
        "workspace_id": session.workspace_id,
        "cwd": session.cwd,
        "state": state,
        "terminal": terminal,
        "elapsed_ms": elapsed_ms,
        "result_chars": result_chars,
        "tool_categories": _count_dict(tool_categories),
        "approval_reasons": _count_dict(approval_reasons),
        "approval_decisions": _count_dict(approval_decisions),
        "usage_snapshot": _usage_snapshot(run),
    }
    delivery = getattr(run, "delivery", None)
    if delivery:
        record["delivery"] = delivery
    snapshot = record["usage_snapshot"]
    if isinstance(snapshot, dict) and isinstance(snapshot.get("cost"), dict):
        record["cost_amount"] = snapshot["cost"]["amount"]
        record["cost_currency"] = snapshot["cost"]["currency"]
    evidence = change_evidence(run)
    if evidence:
        record["change_evidence"] = evidence
    reminder = getattr(run, "approval_reminder", None)
    if reminder:
        record["approval_reminder"] = reminder
        record["approval_failure_streak"] = getattr(run, "approval_failure_streak", 0)
    return record


def aggregate_records(records: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate records without summing context snapshots or claiming savings."""
    items = list(records)
    state_counts: dict[str, int] = {}
    tool_categories: dict[str, int] = {}
    approval_reasons: dict[str, int] = {}
    approval_decisions: dict[str, int] = {}
    duration_by_state: dict[str, dict[str, Any]] = {
        state: {"runs": 0, "total_ms": 0, "avg_ms": 0}
        for state in ("completed", "cancelled", "timed_out", "failed")
    }
    usage_snapshots: list[dict[str, Any]] = []
    cost_by_currency: dict[str, dict[str, Any]] = {}
    result_chars = 0
    no_change_evidence_runs = 0

    for record in items:
        state = str(record.get("state", "unknown"))
        state_counts[state] = state_counts.get(state, 0) + 1
        result_chars += int(record.get("result_chars", 0) or 0)
        for key, target in (
            ("tool_categories", tool_categories),
            ("approval_reasons", approval_reasons),
            ("approval_decisions", approval_decisions),
        ):
            values = record.get(key)
            if isinstance(values, dict):
                for name, count in values.items():
                    target[name] = target.get(name, 0) + int(count)
        if record.get("terminal"):
            bucket = duration_by_state.setdefault(
                state, {"runs": 0, "total_ms": 0, "avg_ms": 0}
            )
            elapsed = int(record.get("elapsed_ms", 0) or 0)
            bucket["runs"] += 1
            bucket["total_ms"] += elapsed
            bucket["avg_ms"] = int(bucket["total_ms"] / bucket["runs"])
        snapshot = record.get("usage_snapshot")
        if isinstance(snapshot, dict):
            usage_snapshots.append(
                {
                    "run_id": record.get("run_id"),
                    "session_id": record.get("session_id"),
                    "workspace_id": record.get("workspace_id"),
                    "cwd": record.get("cwd"),
                    "state": state,
                    "snapshot": snapshot,
                }
            )
            cost = snapshot.get("cost")
            if isinstance(cost, dict):
                currency = str(cost.get("currency", ""))
                amount = cost.get("amount")
                if currency and isinstance(amount, (int, float)) and not isinstance(amount, bool):
                    bucket = cost_by_currency.setdefault(
                        currency, {"amount": 0.0, "snapshots": 0}
                    )
                    bucket["amount"] = round(bucket["amount"] + float(amount), 12)
                    bucket["snapshots"] += 1
        evidence = record.get("change_evidence")
        if isinstance(evidence, dict) and evidence.get("status") == "none":
            no_change_evidence_runs += 1

    return {
        "dispatches": len(items),
        "state_counts": _count_dict(state_counts),
        "result_chars": result_chars,
        "duration_by_state": duration_by_state,
        "tool_categories": _count_dict(tool_categories),
        "approval_reasons": _count_dict(approval_reasons),
        "approval_decisions": _count_dict(approval_decisions),
        "usage_snapshots": usage_snapshots,
        "cost_by_currency": {
            currency: cost_by_currency[currency] for currency in sorted(cost_by_currency)
        },
        "cost_currencies": sorted(cost_by_currency),
        "no_change_evidence_runs": no_change_evidence_runs,
    }


# ---------------------------------------------------------------------------
# MCP result-layer limiting / code suppression
# ---------------------------------------------------------------------------


def _looks_like_unfenced_code(text: str) -> bool:
    if len(text) < 600:
        return False
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) < 8:
        return False
    code_lines = 0
    keyword_lines = 0
    code_chars = 0
    for line in lines:
        keyword = bool(_CODE_LINE_RE.match(line))
        is_code = keyword or line.startswith(("    ", "\t"))
        if keyword:
            keyword_lines += 1
        if is_code:
            code_lines += 1
            code_chars += len(line)
    # Indented prose/list text alone is not enough: require real source-like
    # keyword lines as well, otherwise normal long Markdown answers would be
    # mistaken for unfenced code.
    return (
        keyword_lines / len(lines) >= 0.25
        and code_lines / len(lines) >= 0.6
        and code_chars >= 500
    )


def suppress_complete_code(text: str) -> tuple[str, bool]:
    """Replace long complete code blocks / patches / source dumps with markers."""
    changed = False

    def replace_block(match: re.Match[str]) -> str:
        nonlocal changed
        block = match.group(0)
        if len(block) < MCP_CODE_BLOCK_MIN_CHARS:
            return block
        changed = True
        return "\n" + MCP_CODE_BLOCK_PLACEHOLDER.format(chars=len(block)) + "\n"

    result = _FENCED_BLOCK_RE.sub(replace_block, text)

    def replace_diff(match: re.Match[str]) -> str:
        nonlocal changed
        block = match.group(0)
        if len(block) < MCP_CODE_BLOCK_MIN_CHARS:
            return block
        changed = True
        return MCP_UNFENCED_CODE_PLACEHOLDER.format(chars=len(block)) + "\n"

    result = _DIFF_BLOCK_RE.sub(replace_diff, result)
    if not changed and _looks_like_unfenced_code(result):
        changed = True
        result = MCP_UNFENCED_CODE_PLACEHOLDER.format(chars=len(result))
    return result, changed


def limit_text_field(
    text: str,
    *,
    limit: int,
    suppress_code: bool = True,
) -> tuple[str, bool, bool]:
    """Return (text, truncated, code_suppressed) for one result text field."""
    if not isinstance(text, str) or not text:
        return text, False, False
    result = text
    code_suppressed = False
    if suppress_code:
        result, code_suppressed = suppress_complete_code(result)
    clipped, truncated, _original = clip_middle(result, limit)
    if truncated:
        result = clipped
    return result, truncated, code_suppressed


def _sanitize_node(node: Any) -> Any:
    if isinstance(node, dict):
        # Question and check payloads are preserved in full; failed/cancelled/
        # timed-out/needs_input runs keep their error text verbatim (only a
        # hard length bound still applies to final_text/progress_text).
        state = node.get("state")
        preserve_code = state in ("failed", "cancelled", "timed_out", "needs_input")
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key in ("final_text", "progress_text") and isinstance(value, str):
                limit = (
                    MCP_FINAL_TEXT_LIMIT
                    if key == "final_text"
                    else MCP_PROGRESS_TEXT_LIMIT
                )
                text, truncated, code_suppressed = limit_text_field(
                    value, limit=limit, suppress_code=not preserve_code
                )
                out[key] = text
                if truncated:
                    out["truncated"] = True
                if code_suppressed:
                    out["code_suppressed"] = True
            elif key in _PRESERVED_SUBTREES:
                out[key] = value
            else:
                out[key] = _sanitize_node(value)
        return out
    if isinstance(node, list):
        return [_sanitize_node(item) for item in node]
    return node


def sanitize_mcp_payload(payload: Any) -> Any:
    """Limit/suppress result text at the MCP result layer without mutation."""
    if not isinstance(payload, dict):
        return payload
    if payload.get("ok") is False and isinstance(payload.get("error"), dict):
        # BatonError payloads: preserve code/message exactly.
        return payload
    return _sanitize_node(payload)
