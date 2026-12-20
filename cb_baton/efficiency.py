"""Dispatch-efficiency helpers.

Everything in this module is local and in-memory: no files, no network and no
CLI invocation.  The manager calls the small validation/accounting helpers and
the MCP server calls ``sanitize_mcp_payload`` right before serializing a tool
result.  Statistics deliberately keep only counters, durations, category names,
approval reasons and the latest CLI ``usage_update`` snapshot per run; prompts,
results, rawInput, approval targets and credentials are never copied into the
usage records.  Delivery measurements keep only byte/character counters
computed from the original final text and the MCP-layer text; neither text is
retained in the record.
"""

from __future__ import annotations

import math
import os
import re
import time
from pathlib import Path
from typing import Any, Iterable

from . import metering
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

# A limit large enough to read whatever Run kept in memory.  Passing it to
# Run.get_text() keeps the "is the original already truncated?" decision inside
# Run's own accounting instead of clipping the text for measurement.
_FULL_TEXT_READ_LIMIT = 1 << 30

DELIVERY_METRIC_STATUSES = (
    "measured",
    "original_truncated",
    "no_comparable_data",
)
AMOUNT_UNAVAILABLE_REASON = (
    "no_reliable_platform_metering_with_comparable_baseline"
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


def _finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def _nonneg_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _unavailable_amount(reason: str) -> dict[str, Any]:
    return {
        "status": "unavailable",
        "reason": reason,
        "amount": None,
        "currency": None,
    }


def _delivery_amount(run: Any) -> dict[str, Any]:
    """Return a monetary delta only for verified platform metering.

    The per-run CLI ``usage_update`` snapshot (``run.usage``) is a context
    usage report, not a reliable platform charge, and it has no comparable
    baseline, so it is never converted into an amount here.  A caller that
    really has platform-side metering may attach ``platform_delivery_metering``
    with ``source == "platform"``, ``reliable is True`` and same-currency
    ``baseline``/``actual`` amounts; only then is a reduction reported.
    """
    metering = getattr(run, "platform_delivery_metering", None)
    if not isinstance(metering, dict):
        return _unavailable_amount("no_reliable_platform_metering")
    if metering.get("reliable") is not True or metering.get("source") != "platform":
        return _unavailable_amount("platform_metering_not_verified")
    baseline = metering.get("baseline")
    actual = metering.get("actual")
    if not isinstance(baseline, dict) or not isinstance(actual, dict):
        return _unavailable_amount("no_comparable_baseline")
    base_amount = baseline.get("amount")
    actual_amount = actual.get("amount")
    base_currency = baseline.get("currency")
    actual_currency = actual.get("currency")
    if not (_finite_number(base_amount) and _finite_number(actual_amount)):
        return _unavailable_amount("platform_metering_not_numeric")
    if (
        not isinstance(base_currency, str)
        or not isinstance(actual_currency, str)
        or not base_currency.strip()
        or base_currency.strip() != actual_currency.strip()
    ):
        return _unavailable_amount("currency_not_comparable")
    if base_amount <= 0:
        return _unavailable_amount("no_comparable_baseline")
    if actual_amount < 0 or base_amount < actual_amount:
        return _unavailable_amount("baseline_not_comparable")
    return {
        "status": "measured",
        "reason": None,
        "amount": round(float(base_amount) - float(actual_amount), 12),
        "currency": one_line(base_currency.strip(), 16),
    }


def _delivery_metrics_unavailable(
    status: str, reason: str, amount: dict[str, Any]
) -> dict[str, Any]:
    return {
        "status": status,
        "comparable": False,
        "reason": reason,
        "original_chars": None,
        "mcp_chars": None,
        "chars_reduced": None,
        "original_utf8_bytes": None,
        "mcp_utf8_bytes": None,
        "utf8_bytes_reduced": None,
        "utf8_bytes_reduction_ratio": None,
        "chars_reduction_ratio": None,
        "mcp_truncated": None,
        "code_suppressed": None,
        "amount": amount,
    }


def delivery_metrics(run: Any) -> dict[str, Any]:
    """Compare the original final_text with the MCP-layer delivered text.

    Only counters/ratios are returned; neither text is stored in the record.
    The comparison reuses ``sanitize_mcp_payload`` so truncation and code
    suppression are exactly the MCP result-layer behaviour for the run state.

    - ``measured``: original text was fully available in memory and the MCP
      result-layer output was derived from it.  UTF-8 byte and character
      counters plus reduction ratios are present.
    - ``original_truncated``: the run had already dropped part of its own text
      (``get_text`` reports truncation) before any MCP limiting, so no honest
      comparison is possible.
    - ``no_comparable_data``: the run is not terminal, has no final text, or
      the text could not be read.

    Counters describe only text size at the MCP result layer.  They are not
    model token usage and not a billing measurement; the optional ``amount``
    block is ``unavailable`` unless verified platform metering with a
    comparable baseline exists.
    """
    amount = _delivery_amount(run)
    state = str(getattr(run, "state", "unknown"))
    if state not in TERMINAL_STATES:
        return _delivery_metrics_unavailable(
            "no_comparable_data", "non_terminal", amount
        )
    get_text = getattr(run, "get_text", None)
    if not callable(get_text):
        return _delivery_metrics_unavailable(
            "no_comparable_data", "text_unavailable", amount
        )
    try:
        original, truncated, total = get_text(_FULL_TEXT_READ_LIMIT)
    except Exception:
        return _delivery_metrics_unavailable(
            "no_comparable_data", "text_unavailable", amount
        )
    if not isinstance(original, str):
        return _delivery_metrics_unavailable(
            "no_comparable_data", "text_unavailable", amount
        )
    original_is_truncated = bool(truncated) or (
        isinstance(total, int)
        and not isinstance(total, bool)
        and total > len(original)
    )
    if original_is_truncated:
        return _delivery_metrics_unavailable(
            "original_truncated",
            "original_text_exceeds_retained_window",
            amount,
        )
    if not original:
        return _delivery_metrics_unavailable(
            "no_comparable_data", "empty_final_text", amount
        )

    # cb_wait / cb_dispatch apply the server final-text window first.
    config = getattr(getattr(run, "manager", None), "config", None)
    limit = getattr(config, "max_final_chars", None)
    final = original
    clipped = False
    if type(limit) is int and 0 < limit < len(original):
        final, clipped, _ = get_text(limit)
    sanitized = sanitize_mcp_payload(
        {"ok": True, "state": state, "final_text": final}
    )
    delivered = sanitized.get("final_text") if isinstance(sanitized, dict) else None
    if not isinstance(delivered, str):
        return _delivery_metrics_unavailable(
            "no_comparable_data", "text_unavailable", amount
        )

    original_chars = len(original)
    mcp_chars = len(delivered)
    original_bytes = len(original.encode("utf-8"))
    mcp_bytes = len(delivered.encode("utf-8"))
    chars_reduced = original_chars - mcp_chars
    bytes_reduced = original_bytes - mcp_bytes
    return {
        "status": "measured",
        "comparable": True,
        "reason": None,
        "original_chars": original_chars,
        "mcp_chars": mcp_chars,
        "chars_reduced": chars_reduced,
        "original_utf8_bytes": original_bytes,
        "mcp_utf8_bytes": mcp_bytes,
        "utf8_bytes_reduced": bytes_reduced,
        "utf8_bytes_reduction_ratio": (
            round(bytes_reduced / original_bytes, 6) if original_bytes > 0 else None
        ),
        "chars_reduction_ratio": (
            round(chars_reduced / original_chars, 6) if original_chars > 0 else None
        ),
        "mcp_truncated": clipped or bool(sanitized.get("truncated")),
        "code_suppressed": bool(sanitized.get("code_suppressed")),
        "amount": amount,
    }


def _aggregate_delivery_metrics(items: list[dict[str, Any]]) -> dict[str, Any]:
    status_counts = {status: 0 for status in DELIVERY_METRIC_STATUSES}
    sample_size = 0
    original_chars_total = 0
    mcp_chars_total = 0
    original_bytes_total = 0
    mcp_bytes_total = 0
    mcp_truncated_runs = 0
    code_suppressed_runs = 0
    amount_blocks: list[Any] = []

    for record in items:
        metrics = record.get("delivery_metrics")
        if not isinstance(metrics, dict):
            # Legacy records (created before delivery_metrics existed) are
            # skipped rather than counted as measured or as no-data samples.
            amount_blocks.append(None)
            continue
        status = metrics.get("status")
        if status not in status_counts:
            amount_blocks.append(None)
            continue
        status_counts[status] += 1
        amount_blocks.append(metrics.get("amount"))
        if status != "measured":
            continue
        original_bytes = _nonneg_int(metrics.get("original_utf8_bytes"))
        mcp_bytes = _nonneg_int(metrics.get("mcp_utf8_bytes"))
        original_chars = _nonneg_int(metrics.get("original_chars"))
        mcp_chars = _nonneg_int(metrics.get("mcp_chars"))
        if (
            original_bytes is None
            or original_bytes <= 0
            or mcp_bytes is None
            or mcp_bytes > original_bytes
            or original_chars is None
            or original_chars <= 0
            or mcp_chars is None
            or mcp_chars > original_chars
        ):
            continue
        sample_size += 1
        original_bytes_total += original_bytes
        mcp_bytes_total += mcp_bytes
        original_chars_total += original_chars
        mcp_chars_total += mcp_chars
        if metrics.get("mcp_truncated") is True:
            mcp_truncated_runs += 1
        if metrics.get("code_suppressed") is True:
            code_suppressed_runs += 1

    bytes_reduced_total = original_bytes_total - mcp_bytes_total
    chars_reduced_total = original_chars_total - mcp_chars_total
    bytes_ratio: float | None = None
    chars_ratio: float | None = None
    if sample_size > 0 and original_bytes_total > 0:
        bytes_ratio = round(bytes_reduced_total / original_bytes_total, 6)
    if sample_size > 0 and original_chars_total > 0:
        chars_ratio = round(chars_reduced_total / original_chars_total, 6)

    measured_amounts: list[tuple[str, float]] = []
    all_amounts_measured = bool(items)
    for block in amount_blocks:
        if (
            not isinstance(block, dict)
            or block.get("status") != "measured"
            or not _finite_number(block.get("amount"))
            or float(block["amount"]) < 0
            or not isinstance(block.get("currency"), str)
            or not block["currency"]
        ):
            all_amounts_measured = False
            continue
        measured_amounts.append((str(block["currency"]), float(block["amount"])))
    if not all_amounts_measured or not measured_amounts:
        amount = {
            "status": "unavailable",
            "reason": AMOUNT_UNAVAILABLE_REASON,
            "by_currency": {},
        }
    else:
        by_currency: dict[str, dict[str, Any]] = {}
        for currency, value in measured_amounts:
            bucket = by_currency.setdefault(currency, {"amount": 0.0, "samples": 0})
            bucket["amount"] = round(bucket["amount"] + value, 12)
            bucket["samples"] += 1
        amount = {
            "status": "measured",
            "reason": None,
            "by_currency": {
                currency: by_currency[currency] for currency in sorted(by_currency)
            },
        }

    return {
        "sample_size": sample_size,
        "status_counts": _count_dict(status_counts),
        "original_chars": original_chars_total,
        "mcp_chars": mcp_chars_total,
        "chars_reduced": chars_reduced_total,
        "original_utf8_bytes": original_bytes_total,
        "mcp_utf8_bytes": mcp_bytes_total,
        "utf8_bytes_reduced": bytes_reduced_total,
        "utf8_bytes_reduction_ratio": bytes_ratio,
        "chars_reduction_ratio": chars_ratio,
        "mcp_truncated_runs": mcp_truncated_runs,
        "code_suppressed_runs": code_suppressed_runs,
        "amount": amount,
    }


def run_record(run: Any, now: float | None = None) -> dict[str, Any]:
    """Build a lightweight, non-sensitive statistics record for one run.

    Only numeric usage/duration metrics, IDs, cwd, state, tool categories and
    approval reasons are kept, plus ``delivery_metrics`` (byte/character
    counters only).  Prompt text, result text, rawInput, titles and approval
    targets are intentionally absent.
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
        "usage_metering": metering.snapshot_for_run(run),
        "delivery_metrics": delivery_metrics(run),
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
    """Aggregate records without summing context snapshots.

    Delivery measurements aggregate only comparable original-vs-MCP text
    pairs; ratios stay ``None`` when there is no baseline.  Monetary amounts
    require verified platform metering for every record in scope.
    """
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
        "delivery_metrics": _aggregate_delivery_metrics(items),
        "duration_by_state": duration_by_state,
        "tool_categories": _count_dict(tool_categories),
        "approval_reasons": _count_dict(approval_reasons),
        "approval_decisions": _count_dict(approval_decisions),
        "usage_snapshots": usage_snapshots,
        "usage_metering": metering.aggregate_usage_metering(items),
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
