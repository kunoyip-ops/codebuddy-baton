"""ACP usage metering helpers.

The bridge keeps four ACP-reported facts separate because they have different
meanings and must never be added together:

* ``context``: ``usage_update.used`` / ``usage_update.size``.  The *current*
  session context occupancy and window size.  This is a snapshot that can move
  down (for example after compaction), not a turn total or a bill.
* ``turn``: the explicit ``usage`` object reported on a ``session/prompt``
  response.  It describes that completed prompt turn.  Missing fields stay
  missing and are never filled with zero or derived from other fields.
* ``cumulative``: ``usage_update.cumulativeUsage``.  A session (and subagent)
  running token snapshot reported by the agent.  It replaces the previous
  value as a whole, may reset, and is not a turn measurement.
* ``cost``: ``usage_update.cost``.  An agent-reported cumulative cost snapshot
  with unknown scope/starting point.  It is kept as a per-run snapshot only:
  it is never treated as a bill, converted across currencies, or used to infer
  a saving.

``usage_update`` uses patch semantics: omitted fields leave the previous value
unchanged, ``null`` clears it, and a value replaces it.  Invalid values are
rejected without overwriting the last valid value; only bounded, value-free
diagnostics are retained.  Repeated snapshots are counted and ignored, never
accumulated.

``session/update`` may also carry ACP's unstable ``token_usage`` update (one
completed model call).  Those entries are kept as an observed list for
completeness but are deliberately not summed into a session total or treated
as the turn usage.
"""

from __future__ import annotations

import copy
import math
from typing import Any, Iterable

TOKEN_FIELDS = (
    "totalTokens",
    "inputTokens",
    "outputTokens",
    "cachedReadTokens",
    "cachedWriteTokens",
    "thoughtTokens",
)

# ACP's canonical field names are camelCase.  Snake-case aliases are accepted
# only as the same explicit fields (never as a reason to infer missing values).
_TOKEN_ALIASES = {
    "totalTokens": "totalTokens",
    "total_tokens": "totalTokens",
    "inputTokens": "inputTokens",
    "input_tokens": "inputTokens",
    "outputTokens": "outputTokens",
    "output_tokens": "outputTokens",
    "cachedReadTokens": "cachedReadTokens",
    "cached_read_tokens": "cachedReadTokens",
    "cachedWriteTokens": "cachedWriteTokens",
    "cached_write_tokens": "cachedWriteTokens",
    "thoughtTokens": "thoughtTokens",
    "thought_tokens": "thoughtTokens",
}

MAX_CURRENCY_CHARS = 16
MAX_ISSUES = 32
MAX_TURN_REPORTS = 32
MAX_MODEL_CALLS = 64
MAX_MODEL_LABEL_CHARS = 128


def _issue(source: str, field: str, reason: str) -> dict[str, str]:
    return {"source": source, "field": field, "reason": reason}


def _is_nonneg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_finite_nonneg_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        return False
    return math.isfinite(number) and number >= 0


def _has_control(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _parse_token_counts(
    raw: Any, *, source: str, require_total: bool
) -> tuple[dict[str, int], list[dict[str, str]]]:
    """Validate an ACP token-count object without inferring missing fields."""
    if not isinstance(raw, dict):
        return {}, [_issue(source, "usage", "not_object")]
    values: dict[str, int] = {}
    issues: list[dict[str, str]] = []
    for key, value in raw.items():
        if not isinstance(key, str):
            continue
        canonical = _TOKEN_ALIASES.get(key)
        if canonical is None or value is None:
            # Unknown keys are ignored; null/omitted means "not reported".
            continue
        if not _is_nonneg_int(value):
            issues.append(_issue(source, canonical, "invalid_number"))
            continue
        if canonical in values and values[canonical] != value:
            issues.append(_issue(source, canonical, "conflicting_alias"))
            continue
        values[canonical] = value
    if issues:
        return {}, issues
    if require_total and "totalTokens" not in values:
        return {}, [_issue(source, "totalTokens", "missing_required")]
    if not values:
        return {}, [_issue(source, "usage", "missing_counts")]

    total = values.get("totalTokens")
    input_tokens = values.get("inputTokens")
    output_tokens = values.get("outputTokens")
    if (
        total is not None
        and input_tokens is not None
        and output_tokens is not None
        and total != input_tokens + output_tokens
    ):
        issues.append(_issue(source, "totalTokens", "total_mismatch"))
    if input_tokens is not None:
        for field in ("cachedReadTokens", "cachedWriteTokens"):
            cached = values.get(field)
            if cached is not None and cached > input_tokens:
                issues.append(_issue(source, field, "exceeds_input"))
    if output_tokens is not None:
        thoughts = values.get("thoughtTokens")
        if thoughts is not None and thoughts > output_tokens:
            issues.append(_issue(source, "thoughtTokens", "exceeds_output"))
    if issues:
        return {}, issues
    return values, []


def _parse_cost(
    raw: Any, *, source: str
) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    if not isinstance(raw, dict):
        return None, [_issue(source, "cost", "not_object")]
    issues: list[dict[str, str]] = []
    amount = raw.get("amount")
    currency = raw.get("currency")
    if not _is_finite_nonneg_number(amount):
        issues.append(_issue(source, "cost.amount", "invalid_number"))
    cleaned_currency: str | None = None
    if isinstance(currency, str):
        cleaned_currency = currency.strip()
        if (
            not cleaned_currency
            or len(cleaned_currency) > MAX_CURRENCY_CHARS
            or _has_control(cleaned_currency)
        ):
            issues.append(_issue(source, "cost.currency", "invalid_currency"))
    else:
        issues.append(_issue(source, "cost.currency", "invalid_currency"))
    if issues:
        return None, issues
    return {"amount": amount, "currency": cleaned_currency}, []


def _sanitize_token_values(raw: Any) -> dict[str, int]:
    """Best-effort read of persisted token values; never raises."""
    if not isinstance(raw, dict):
        return {}
    values: dict[str, int] = {}
    for field in TOKEN_FIELDS:
        value = raw.get(field)
        if _is_nonneg_int(value):
            values[field] = value
    return values


class UsageMeter:
    """Per-run ACP usage state (all mutations happen under manager.lock)."""

    def __init__(self) -> None:
        self.context: dict[str, int] = {}
        self.context_state = {"used": "missing", "size": "missing"}
        self.turn_reports: list[dict[str, Any]] = []
        self._turn_seq = 0
        self._last_prompt_usage_obj: Any = None
        self.cumulative: dict[str, int] | None = None
        self.cumulative_state = "missing"
        self.cost: dict[str, Any] | None = None
        self.cost_state = "missing"
        self.cost_currencies: list[str] = []
        self.model_calls: list[dict[str, Any]] = []
        self.issues: list[dict[str, str]] = []
        self.counters: dict[str, int] = {
            "usage_updates": 0,
            "duplicate_updates": 0,
            "invalid_fields": 0,
            "prompt_results": 0,
            "prompt_results_without_usage": 0,
            "turn_reports": 0,
            "duplicate_turn_reports": 0,
            "token_usage_updates": 0,
            "duplicate_token_usage": 0,
            "cost_currency_changes": 0,
        }
        self._observed = False
        self._token_signatures: set[tuple[Any, ...]] = set()

    @property
    def has_observations(self) -> bool:
        return self._observed

    def _record_issues(self, issues: list[dict[str, str]]) -> None:
        self.counters["invalid_fields"] += len(issues)
        for issue in issues:
            if len(self.issues) < MAX_ISSUES:
                self.issues.append(dict(issue))

    def apply_usage_update(self, update: Any) -> dict[str, Any] | None:
        """Apply one ACP ``usage_update`` patch and return the current view."""
        if not isinstance(update, dict):
            self._observed = True
            self._record_issues([_issue("usage_update", "update", "not_object")])
            return self.usage_view()
        if not any(
            field in update
            for field in ("used", "size", "cost", "cumulativeUsage")
        ):
            return self.usage_view() if self._observed else None

        self._observed = True
        self.counters["usage_updates"] += 1
        changed = False
        issues: list[dict[str, str]] = []

        for field in ("used", "size"):
            if field not in update:
                continue
            raw_value = update[field]
            if raw_value is None:
                if (
                    self.context_state.get(field) != "cleared"
                    or field in self.context
                ):
                    changed = True
                self.context.pop(field, None)
                self.context_state[field] = "cleared"
            elif _is_nonneg_int(raw_value):
                if (
                    self.context_state.get(field) != "reported"
                    or self.context.get(field) != raw_value
                ):
                    changed = True
                self.context[field] = raw_value
                self.context_state[field] = "reported"
            else:
                issues.append(_issue("usage_update", field, "invalid_number"))

        if "cost" in update:
            raw_cost = update["cost"]
            if raw_cost is None:
                if self.cost_state != "cleared" or self.cost is not None:
                    changed = True
                self.cost = None
                self.cost_state = "cleared"
            else:
                parsed_cost, cost_issues = _parse_cost(raw_cost, source="usage_update")
                if cost_issues:
                    issues.extend(cost_issues)
                else:
                    assert parsed_cost is not None
                    previous_currency = (
                        self.cost.get("currency")
                        if isinstance(self.cost, dict)
                        else None
                    )
                    if self.cost != parsed_cost or self.cost_state != "reported":
                        changed = True
                    if parsed_cost["currency"] not in self.cost_currencies:
                        self.cost_currencies.append(parsed_cost["currency"])
                    if (
                        previous_currency is not None
                        and previous_currency != parsed_cost["currency"]
                    ):
                        self.counters["cost_currency_changes"] += 1
                    self.cost = parsed_cost
                    self.cost_state = "reported"

        if "cumulativeUsage" in update:
            raw_cumulative = update["cumulativeUsage"]
            if raw_cumulative is None:
                if (
                    self.cumulative_state != "cleared"
                    or self.cumulative is not None
                ):
                    changed = True
                self.cumulative = None
                self.cumulative_state = "cleared"
            else:
                values, cumulative_issues = _parse_token_counts(
                    raw_cumulative,
                    source="usage_update.cumulativeUsage",
                    require_total=True,
                )
                if cumulative_issues:
                    issues.extend(cumulative_issues)
                else:
                    if (
                        self.cumulative != values
                        or self.cumulative_state != "reported"
                    ):
                        changed = True
                    # ACP patch field: the whole value replaces the previous
                    # one; fields from the old snapshot are never merged in.
                    self.cumulative = values
                    self.cumulative_state = "reported"

        if issues:
            self._record_issues(issues)
        elif not changed:
            self.counters["duplicate_updates"] += 1
        return self.usage_view()

    def apply_prompt_result(self, result: Any) -> dict[str, Any] | None:
        """Consume explicit turn usage from a ``session/prompt`` response."""
        if not isinstance(result, dict):
            return self.usage_view() if self._observed else None
        self.counters["prompt_results"] += 1
        if "usage" not in result or result.get("usage") is None:
            self.counters["prompt_results_without_usage"] += 1
            return self.usage_view() if self._observed else None
        self._observed = True
        raw_usage = result.get("usage")
        if raw_usage is self._last_prompt_usage_obj:
            # The very same response object consumed twice is a duplicate.
            self.counters["duplicate_turn_reports"] += 1
            return self.usage_view() if self._observed else None
        values, issues = _parse_token_counts(
            raw_usage, source="session/prompt.usage", require_total=False
        )
        if issues:
            self._record_issues(issues)
            return self.usage_view() if self._observed else None
        self._observed = True
        self._last_prompt_usage_obj = raw_usage
        self._turn_seq += 1
        self.turn_reports.append(
            {
                "turn_index": self._turn_seq,
                "usage": values,
                "missing": [field for field in TOKEN_FIELDS if field not in values],
            }
        )
        if len(self.turn_reports) > MAX_TURN_REPORTS:
            self.turn_reports.pop(0)
        self.counters["turn_reports"] += 1
        return self.usage_view()

    def apply_token_usage(self, update: Any) -> dict[str, Any] | None:
        """Keep ACP's per-model-call ``token_usage`` update as observations."""
        if not isinstance(update, dict):
            self._observed = True
            self._record_issues([_issue("token_usage", "update", "not_object")])
            return self.usage_view()
        self._observed = True
        self.counters["token_usage_updates"] += 1
        issues: list[dict[str, str]] = []
        model: str | None = None
        raw_model = update.get("model")
        if raw_model is not None:
            if (
                isinstance(raw_model, str)
                and raw_model.strip()
                and len(raw_model.strip()) <= MAX_MODEL_LABEL_CHARS
                and not _has_control(raw_model)
            ):
                model = raw_model.strip()
            else:
                issues.append(_issue("token_usage", "model", "invalid_model"))
        values, usage_issues = _parse_token_counts(
            update.get("usage"), source="token_usage.usage", require_total=True
        )
        issues.extend(usage_issues)
        if issues:
            self._record_issues(issues)
            return self.usage_view()
        signature = (model, tuple(sorted(values.items())))
        if signature in self._token_signatures:
            self.counters["duplicate_token_usage"] += 1
            return self.usage_view()
        self._token_signatures.add(signature)
        self.model_calls.append({"model": model, "usage": values})
        if len(self.model_calls) > MAX_MODEL_CALLS:
            self.model_calls.pop(0)
        return self.usage_view()

    def usage_view(self) -> dict[str, Any] | None:
        """Return the backward-compatible ``run.usage`` view plus new fields.

        Top-level ``used``/``size``/``cost`` keep their legacy shape.  New
        fields (``turn``, ``cumulative``, ``metering``) never change the old
        ``usage_snapshot`` extracted by :mod:`cb_baton.efficiency`.
        """
        if not self._observed:
            return None
        out: dict[str, Any] = {}
        for field in ("used", "size"):
            if (
                self.context_state.get(field) == "reported"
                and field in self.context
            ):
                out[field] = self.context[field]
        if self.cost_state == "reported" and self.cost is not None:
            out["cost"] = {
                "amount": self.cost["amount"],
                "currency": self.cost["currency"],
            }
        if self.turn_reports:
            out["turn"] = copy.deepcopy(self.turn_reports[-1]["usage"])
        if self.cumulative_state == "reported" and self.cumulative is not None:
            out["cumulative"] = dict(self.cumulative)
        out["metering"] = self.snapshot()
        return out

    def snapshot(self) -> dict[str, Any]:
        return {
            "context": copy.deepcopy(self.context),
            "turn": (
                copy.deepcopy(self.turn_reports[-1]["usage"])
                if self.turn_reports
                else None
            ),
            "turns": copy.deepcopy(self.turn_reports),
            "cumulative": copy.deepcopy(self.cumulative),
            "cost": copy.deepcopy(self.cost),
            "cost_currencies": list(self.cost_currencies),
            "coverage": {
                "context_used": self.context_state["used"],
                "context_size": self.context_state["size"],
                "turn_usage": "reported" if self.turn_reports else "missing",
                "cumulative": self.cumulative_state,
                "cost": self.cost_state,
            },
            "scope": {
                "context": "current_session_context_snapshot",
                "turn": "explicit_session_prompt_response_turn",
                "cumulative": "session_cumulative_snapshot_includes_subagents",
                "cost": "unknown_scope_session_cumulative_snapshot",
            },
            "semantics": {
                "context_snapshots_summed": False,
                "cumulative_snapshots_summed": False,
                "cost_is_bill": False,
                "currency_conversion": False,
                "missing_treated_as_zero": False,
                "turn_usage_derived_from_cumulative": False,
            },
            "issues": copy.deepcopy(self.issues),
            "duplicates": {
                "usage_update": self.counters["duplicate_updates"],
                "prompt_usage": self.counters["duplicate_turn_reports"],
                "token_usage": self.counters["duplicate_token_usage"],
            },
            "counters": dict(self.counters),
            "model_calls": copy.deepcopy(self.model_calls),
        }


def _fallback_snapshot(usage: dict[str, Any]) -> dict[str, Any]:
    """Build a minimal metering snapshot for legacy/plain usage dictionaries."""
    meter = UsageMeter()
    meter._observed = True
    for field in ("used", "size"):
        if field not in usage:
            continue
        value = usage.get(field)
        if value is None:
            meter.context_state[field] = "cleared"
        elif _is_nonneg_int(value):
            meter.context[field] = value
            meter.context_state[field] = "reported"
    if "cost" in usage:
        raw_cost = usage.get("cost")
        if raw_cost is None:
            meter.cost_state = "cleared"
        elif isinstance(raw_cost, dict):
            parsed, _issues = _parse_cost(raw_cost, source="legacy")
            if parsed is not None:
                meter.cost = parsed
                meter.cost_state = "reported"
                meter.cost_currencies.append(parsed["currency"])
    if isinstance(usage.get("turn"), dict):
        values, issues = _parse_token_counts(
            usage["turn"], source="legacy.turn", require_total=False
        )
        if values and not issues:
            meter._turn_seq += 1
            meter.turn_reports.append(
                {
                    "turn_index": meter._turn_seq,
                    "usage": values,
                    "missing": [
                        field for field in TOKEN_FIELDS if field not in values
                    ],
                }
            )
    if isinstance(usage.get("cumulative"), dict):
        values, issues = _parse_token_counts(
            usage["cumulative"], source="legacy.cumulative", require_total=True
        )
        if values and not issues:
            meter.cumulative = values
            meter.cumulative_state = "reported"
    return meter.snapshot()


def snapshot_for_run(run: Any) -> dict[str, Any] | None:
    """Return the full metering snapshot for a live Run or a FakeRun object."""
    meter = getattr(run, "usage_meter", None)
    if isinstance(meter, UsageMeter):
        return meter.snapshot()
    usage = getattr(run, "usage", None)
    if not isinstance(usage, dict):
        return None
    metering = usage.get("metering")
    if isinstance(metering, dict):
        return copy.deepcopy(metering)
    return _fallback_snapshot(usage)


def aggregate_usage_metering(records: Iterable[Any]) -> dict[str, Any]:
    """Aggregate distinct metering views without turning snapshots into a bill.

    Turn usage totals only add explicit prompt-response turn reports, with
    per-field coverage counts so missing runs are visible.  Context and
    cumulative usage remain per-run latest snapshots.  Cost is listed as
    per-run snapshots grouped by currency and is explicitly not a bill.
    """
    items = [record for record in records if isinstance(record, dict)]
    turn_reports: list[dict[str, Any]] = []
    field_totals: dict[str, int] = {}
    field_report_counts: dict[str, int] = {}
    reported_run_ids: set[str] = set()
    cumulative_snapshots: list[dict[str, Any]] = []
    cost_items: list[dict[str, Any]] = []
    cost_by_currency: dict[str, list[dict[str, Any]]] = {}

    def _run_key(record: dict[str, Any]) -> str:
        run_id = record.get("run_id")
        return run_id if isinstance(run_id, str) and run_id else f"#{id(record)}"

    for record in items:
        run_id = _run_key(record)
        metering = record.get("usage_metering")
        turns: list[Any] = []
        cumulative_raw: Any = None
        cost_raw: Any = None
        if isinstance(metering, dict):
            if isinstance(metering.get("turns"), list):
                turns = metering["turns"]
            cumulative_raw = metering.get("cumulative")
            cost_raw = metering.get("cost")
        else:
            # Old records only had usage_snapshot; that was a context/cost
            # snapshot, never an explicit turn usage report.
            legacy = record.get("usage_snapshot")
            if isinstance(legacy, dict):
                cost_raw = legacy.get("cost")

        if turns:
            any_valid = False
            for turn in turns:
                if not isinstance(turn, dict):
                    continue
                values = _sanitize_token_values(turn.get("usage"))
                if not values:
                    continue
                any_valid = True
                row: dict[str, Any] = {
                    "run_id": record.get("run_id"),
                    "session_id": record.get("session_id"),
                    "workspace_id": record.get("workspace_id"),
                    "state": record.get("state"),
                    "turn_index": turn.get("turn_index"),
                    "usage": values,
                    "missing": [
                        field for field in TOKEN_FIELDS if field not in values
                    ],
                }
                turn_reports.append(row)
                for field, value in values.items():
                    field_totals[field] = field_totals.get(field, 0) + value
                    field_report_counts[field] = (
                        field_report_counts.get(field, 0) + 1
                    )
            if any_valid:
                reported_run_ids.add(run_id)

        if isinstance(cumulative_raw, dict):
            cumulative_values = _sanitize_token_values(cumulative_raw)
            if cumulative_values:
                cumulative_snapshots.append(
                    {
                        "run_id": record.get("run_id"),
                        "session_id": record.get("session_id"),
                        "workspace_id": record.get("workspace_id"),
                        "state": record.get("state"),
                        "snapshot": cumulative_values,
                    }
                )

        if isinstance(cost_raw, dict):
            parsed_cost, _issues = _parse_cost(cost_raw, source="record.cost")
            if parsed_cost is not None:
                cost_item = {
                    "run_id": record.get("run_id"),
                    "session_id": record.get("session_id"),
                    "workspace_id": record.get("workspace_id"),
                    "state": record.get("state"),
                    "amount": parsed_cost["amount"],
                    "currency": parsed_cost["currency"],
                    "scope": "unknown_scope_session_cumulative_snapshot",
                    "is_bill": False,
                }
                cost_items.append(cost_item)
                cost_by_currency.setdefault(parsed_cost["currency"], []).append(
                    cost_item
                )

    return {
        "scope": {
            "context": "per_run_current_context_snapshot_never_summed",
            "turn": "explicit_session_prompt_response_turn_only",
            "cumulative": "per_run_session_cumulative_snapshot_never_summed",
            "cost": "unknown_scope_session_cumulative_snapshot_never_a_bill",
        },
        "semantics": {
            "context_summed": False,
            "cumulative_summed": False,
            "cost_is_bill": False,
            "currency_conversion": False,
            "missing_treated_as_zero": False,
            "turn_usage_derived_from_cumulative": False,
        },
        "turn_usage": {
            "reported_runs": len(reported_run_ids),
            "runs_without_reported_turn_usage": len(items) - len(reported_run_ids),
            "reports": turn_reports,
            "field_totals": {
                field: field_totals[field]
                for field in TOKEN_FIELDS
                if field in field_totals
            },
            "field_report_counts": {
                field: field_report_counts[field]
                for field in TOKEN_FIELDS
                if field in field_report_counts
            },
        },
        "cumulative_snapshots": cumulative_snapshots,
        "cost_snapshots": {
            "scope": "unknown_scope_session_cumulative_snapshot",
            "is_bill": False,
            "items": cost_items,
            "by_currency": {
                currency: cost_by_currency[currency]
                for currency in sorted(cost_by_currency)
            },
            "currencies": sorted(cost_by_currency),
        },
    }
