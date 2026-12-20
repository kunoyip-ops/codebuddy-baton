"""Offline tests for delivery text-size metrics and amount-savings honesty.

These tests use an in-memory fake run only: no real CLI, network, config,
authorization or filesystem side effects.
"""

from __future__ import annotations

import json
import math
import sys
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cb_baton import efficiency  # noqa: E402
from cb_baton.util import clip_middle  # noqa: E402


class _Session:
    session_id = "sess_test"
    workspace_id = "ws_test"
    cwd = "/tmp/project"


class FakeRun:
    """Minimal Run stand-in with the same get_text accounting semantics."""

    def __init__(
        self,
        text: str = "",
        *,
        state: str = "completed",
        total: int | None = None,
        run_id: str = "run_test",
        usage: dict[str, Any] | None = None,
        metering: dict[str, Any] | None = None,
    ) -> None:
        self.stored = text
        self.total = len(text) if total is None else total
        self.state = state
        self.run_id = run_id
        self.session = _Session()
        self.approvals: list[Any] = []
        self.tool_calls: dict[str, Any] = {}
        self.usage = usage
        self.delivery = None
        self.approval_reminder = None
        self.approval_failure_streak = 0
        self.created_at = 1.0
        self.started_at = 1.0
        self.finished_at = 2.0
        if metering is not None:
            self.platform_delivery_metering = metering

    def get_text(self, limit: int) -> tuple[str, bool, int]:
        stored = self.stored
        total = self.total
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


class _LyingTruncatedRun(FakeRun):
    """Claims not-truncated while its total says text is missing."""

    def get_text(self, limit: int) -> tuple[str, bool, int]:
        return "prefix-only", False, 5000


class _BrokenTextRun(FakeRun):
    def get_text(self, limit: int) -> tuple[str, bool, int]:
        raise RuntimeError("text store unavailable")


def _mcp_text(raw: str, state: str = "completed") -> tuple[str, bool, bool]:
    sanitized = efficiency.sanitize_mcp_payload(
        {"ok": True, "state": state, "final_text": raw}
    )
    return (
        sanitized["final_text"],
        bool(sanitized.get("truncated")),
        bool(sanitized.get("code_suppressed")),
    )


def _verified_metering(
    baseline: Any = 0.0125, actual: Any = 0.0075, currency: str = "USD"
) -> dict[str, Any]:
    return {
        "source": "platform",
        "reliable": True,
        "baseline": {"amount": baseline, "currency": currency},
        "actual": {"amount": actual, "currency": currency},
    }


class DeliveryMetricsTests(unittest.TestCase):
    def test_final_window_applied_before_mcp_limit(self):
        from types import SimpleNamespace
        from cb_baton.efficiency import delivery_metrics
        run = FakeRun("测" * 500)
        run.manager = SimpleNamespace(config=SimpleNamespace(max_final_chars=125))
        metrics = delivery_metrics(run)
        self.assertEqual(metrics["mcp_chars"], len(run.get_text(125)[0]))
        self.assertTrue(metrics["mcp_truncated"])


    def test_measures_original_vs_mcp_text_in_utf8_bytes_and_chars(self) -> None:
        raw = (
            "CANARY_RAW_BODY 变更摘要：真实原始 final_text 与 MCP 精简后文本对照。"
            * 170
        )
        self.assertGreater(len(raw), efficiency.MCP_FINAL_TEXT_LIMIT)
        run = FakeRun(raw, state="completed")
        record = efficiency.run_record(run)
        metrics = record["delivery_metrics"]
        delivered, truncated, suppressed = _mcp_text(raw, "completed")

        original_bytes = len(raw.encode("utf-8"))
        mcp_bytes = len(delivered.encode("utf-8"))
        original_chars = len(raw)
        mcp_chars = len(delivered)

        self.assertEqual(metrics["status"], "measured")
        self.assertIs(metrics["comparable"], True)
        self.assertIsNone(metrics["reason"])
        self.assertEqual(metrics["original_chars"], original_chars)
        self.assertEqual(metrics["mcp_chars"], mcp_chars)
        self.assertEqual(metrics["chars_reduced"], original_chars - mcp_chars)
        self.assertEqual(metrics["original_utf8_bytes"], original_bytes)
        self.assertEqual(metrics["mcp_utf8_bytes"], mcp_bytes)
        self.assertEqual(metrics["utf8_bytes_reduced"], original_bytes - mcp_bytes)
        self.assertEqual(
            metrics["utf8_bytes_reduction_ratio"],
            round((original_bytes - mcp_bytes) / original_bytes, 6),
        )
        self.assertEqual(
            metrics["chars_reduction_ratio"],
            round((original_chars - mcp_chars) / original_chars, 6),
        )
        self.assertIs(metrics["mcp_truncated"], truncated)
        self.assertIs(metrics["code_suppressed"], suppressed)
        # UTF-8 bytes and characters are different units for this text: both
        # originals and delivered texts carry multi-byte characters, so the
        # byte counters cannot be derived from the character counters.
        self.assertGreater(metrics["original_utf8_bytes"], metrics["original_chars"])
        self.assertGreater(metrics["mcp_utf8_bytes"], metrics["mcp_chars"])
        self.assertNotEqual(
            metrics["utf8_bytes_reduced"], metrics["chars_reduced"]
        )
        # Delivery metrics never contain the original or delivered body.
        serialized = json.dumps(record, ensure_ascii=False)
        self.assertNotIn("CANARY_RAW_BODY", serialized)
        self.assertNotIn("变更摘要", serialized)
        # Text-size counters are not named as model usage or billing fields.
        for key in metrics:
            lowered = key.lower()
            for forbidden in ("token", "bill", "cost", "price"):
                self.assertNotIn(forbidden, lowered, key)

    def test_short_text_without_reduction_is_still_a_measured_sample(self) -> None:
        raw = "变更：仅新增指标。证据：自测通过。阻塞：无。"
        record = efficiency.run_record(FakeRun(raw, state="completed"))
        metrics = record["delivery_metrics"]
        self.assertEqual(metrics["status"], "measured")
        self.assertIs(metrics["comparable"], True)
        self.assertEqual(metrics["original_chars"], len(raw))
        self.assertEqual(metrics["mcp_chars"], len(raw))
        self.assertEqual(metrics["chars_reduced"], 0)
        self.assertEqual(metrics["utf8_bytes_reduced"], 0)
        self.assertEqual(metrics["utf8_bytes_reduction_ratio"], 0.0)
        self.assertEqual(metrics["chars_reduction_ratio"], 0.0)
        self.assertIs(metrics["mcp_truncated"], False)
        self.assertIs(metrics["code_suppressed"], False)
        agg = efficiency.aggregate_records([record])["delivery_metrics"]
        self.assertEqual(agg["sample_size"], 1)
        self.assertEqual(agg["utf8_bytes_reduction_ratio"], 0.0)

    def test_code_suppression_and_error_preservation_follow_mcp_logic(self) -> None:
        code_block = "```python\n" + "\n".join(
            f"print('CANARY_CODE_{index}')" for index in range(70)
        ) + "\n```"
        raw = "变更如下：\n" + code_block + "\n证据：自测通过。"
        self.assertGreater(len(code_block), efficiency.MCP_CODE_BLOCK_MIN_CHARS)
        self.assertLess(len(raw), efficiency.MCP_FINAL_TEXT_LIMIT)

        completed = efficiency.run_record(FakeRun(raw, state="completed"))[
            "delivery_metrics"
        ]
        delivered, truncated, suppressed = _mcp_text(raw, "completed")
        self.assertIs(suppressed, True)
        self.assertIs(truncated, False)
        self.assertEqual(completed["status"], "measured")
        self.assertIs(completed["code_suppressed"], True)
        self.assertIs(completed["mcp_truncated"], False)
        self.assertEqual(completed["mcp_chars"], len(delivered))
        self.assertEqual(
            completed["mcp_utf8_bytes"], len(delivered.encode("utf-8"))
        )
        self.assertGreater(completed["utf8_bytes_reduced"], 0)

        # failed/cancelled/timed_out keep code verbatim at the MCP layer.
        for state in ("failed", "cancelled", "timed_out"):
            record = efficiency.run_record(FakeRun(raw, state=state))
            metrics = record["delivery_metrics"]
            delivered, truncated, suppressed = _mcp_text(raw, state)
            self.assertIs(suppressed, False)
            self.assertEqual(metrics["status"], "measured")
            self.assertIs(metrics["code_suppressed"], False)
            self.assertIs(metrics["mcp_truncated"], False)
            self.assertEqual(metrics["mcp_chars"], len(raw))
            self.assertEqual(metrics["mcp_utf8_bytes"], len(raw.encode("utf-8")))
            self.assertEqual(metrics["utf8_bytes_reduced"], 0)

        # Error text is length-limited but not code-suppressed.
        long_error = raw + "\nERROR_TAIL " + "错误详情" * 900
        failed = efficiency.run_record(FakeRun(long_error, state="failed"))[
            "delivery_metrics"
        ]
        delivered, truncated, suppressed = _mcp_text(long_error, "failed")
        self.assertIs(truncated, True)
        self.assertIs(suppressed, False)
        self.assertIs(failed["code_suppressed"], False)
        self.assertIs(failed["mcp_truncated"], True)
        self.assertEqual(failed["mcp_chars"], len(delivered))
        self.assertEqual(failed["mcp_utf8_bytes"], len(delivered.encode("utf-8")))
        self.assertNotIn("CANARY_CODE_0", json.dumps(failed, ensure_ascii=False))

    def test_original_truncated_is_distinct_from_no_comparable_data(self) -> None:
        stored = "已保留的前缀：" + "内容" * 400
        total = len(stored) + 5000
        metrics = efficiency.run_record(
            FakeRun(stored, state="completed", total=total)
        )["delivery_metrics"]
        self.assertEqual(metrics["status"], "original_truncated")
        self.assertIs(metrics["comparable"], False)
        self.assertEqual(
            metrics["reason"], "original_text_exceeds_retained_window"
        )
        for key in (
            "original_chars",
            "mcp_chars",
            "chars_reduced",
            "original_utf8_bytes",
            "mcp_utf8_bytes",
            "utf8_bytes_reduced",
            "utf8_bytes_reduction_ratio",
            "chars_reduction_ratio",
        ):
            self.assertIsNone(metrics[key], key)

        # Even if a run lies about the flag, missing characters mean truncated.
        lying = efficiency.run_record(_LyingTruncatedRun("prefix-only"))[
            "delivery_metrics"
        ]
        self.assertEqual(lying["status"], "original_truncated")
        self.assertIs(lying["comparable"], False)

        empty = efficiency.run_record(FakeRun("", state="completed"))[
            "delivery_metrics"
        ]
        self.assertEqual(empty["status"], "no_comparable_data")
        self.assertIs(empty["comparable"], False)
        self.assertEqual(empty["reason"], "empty_final_text")
        self.assertIsNone(empty["utf8_bytes_reduction_ratio"])

        running = efficiency.run_record(FakeRun("进行中…", state="running"))[
            "delivery_metrics"
        ]
        self.assertEqual(running["status"], "no_comparable_data")
        self.assertEqual(running["reason"], "non_terminal")
        self.assertIsNone(running["utf8_bytes_reduction_ratio"])

        broken = efficiency.run_record(_BrokenTextRun("x", state="completed"))[
            "delivery_metrics"
        ]
        self.assertEqual(broken["status"], "no_comparable_data")
        self.assertEqual(broken["reason"], "text_unavailable")
        self.assertIsNone(broken["utf8_bytes_reduction_ratio"])

        agg = efficiency.aggregate_records(
            [
                {"run_id": "trunc", "delivery_metrics": metrics},
                {"run_id": "empty", "delivery_metrics": empty},
                {"run_id": "run", "delivery_metrics": running},
            ]
        )["delivery_metrics"]
        self.assertEqual(agg["sample_size"], 0)
        self.assertEqual(
            agg["status_counts"],
            {"measured": 0, "no_comparable_data": 2, "original_truncated": 1},
        )
        self.assertIsNone(agg["utf8_bytes_reduction_ratio"])
        self.assertIsNone(agg["chars_reduction_ratio"])
        self.assertEqual(agg["original_utf8_bytes"], 0)
        self.assertEqual(agg["mcp_utf8_bytes"], 0)


class AggregateDeliveryMetricsTests(unittest.TestCase):
    def test_legacy_records_remain_compatible_and_do_not_report_ratio(self) -> None:
        legacy = {
            "run_id": "legacy",
            "session_id": "s",
            "workspace_id": "w",
            "cwd": "/tmp/project",
            "state": "completed",
            "terminal": True,
            "elapsed_ms": 12,
            "result_chars": 7,
            "tool_categories": {},
            "approval_reasons": {},
            "approval_decisions": {},
            "usage_snapshot": {"used": 10, "size": 100},
        }
        agg = efficiency.aggregate_records([legacy])
        self.assertEqual(agg["dispatches"], 1)
        self.assertEqual(agg["result_chars"], 7)
        dm = agg["delivery_metrics"]
        self.assertEqual(dm["sample_size"], 0)
        self.assertEqual(dm["original_utf8_bytes"], 0)
        self.assertEqual(dm["mcp_utf8_bytes"], 0)
        self.assertIsNone(dm["utf8_bytes_reduction_ratio"])
        self.assertIsNone(dm["chars_reduction_ratio"])
        self.assertEqual(dm["amount"]["status"], "unavailable")
        # Existing aggregate consumers must not see forbidden legacy words.
        serialized = json.dumps(agg, ensure_ascii=False).lower()
        for forbidden in (
            "savings",
            "saved_ratio",
            "saving_ratio",
            "total_used",
            "total_context",
        ):
            self.assertNotIn(forbidden, serialized)

        # Missing, malformed or unknown metrics are ignored, not crashes.
        weird = [
            {"run_id": "a", "delivery_metrics": None},
            {"run_id": "b", "delivery_metrics": "nope"},
            {"run_id": "c", "delivery_metrics": {}},
            {"run_id": "d", "delivery_metrics": {"status": "unknown"}},
        ]
        weird_agg = efficiency.aggregate_records(weird)["delivery_metrics"]
        self.assertEqual(weird_agg["sample_size"], 0)
        self.assertIsNone(weird_agg["utf8_bytes_reduction_ratio"])
        self.assertEqual(weird_agg["amount"]["status"], "unavailable")

    def test_aggregate_sums_with_weighted_ratios_and_sample_size(self) -> None:
        canary = "CANARY_AGGREGATE_BODY"
        prose = (canary + "说明：这是较长的普通文本，不是代码。") * 220
        fenced = "```python\n" + "\n".join(
            f"value_{index} = {index}" for index in range(90)
        ) + "\n```"
        code_text = "变更：\n" + fenced
        short_text = "CANARY_SHORT 简短完成。"

        runs = [
            FakeRun(prose, state="completed", run_id="r1"),
            FakeRun(code_text, state="completed", run_id="r2"),
            FakeRun(short_text, state="failed", run_id="r3"),
        ]
        records = [efficiency.run_record(run) for run in runs]
        metrics = [record["delivery_metrics"] for record in records]
        self.assertTrue(all(item["status"] == "measured" for item in metrics))

        truncated = FakeRun("前缀" * 100, state="completed", run_id="r4")
        truncated.total = len(truncated.stored) + 9000
        empty = FakeRun("", state="completed", run_id="r5")
        records += [
            efficiency.run_record(truncated),
            efficiency.run_record(empty),
        ]

        # A legacy record without delivery_metrics must not change the totals.
        legacy = {
            "run_id": "legacy",
            "state": "completed",
            "result_chars": 4,
        }
        agg = efficiency.aggregate_records(records + [legacy])["delivery_metrics"]
        agg_without_legacy = efficiency.aggregate_records(records)[
            "delivery_metrics"
        ]

        self.assertEqual(agg["sample_size"], 3)
        self.assertEqual(agg["status_counts"]["measured"], 3)
        self.assertEqual(agg["status_counts"]["original_truncated"], 1)
        self.assertEqual(agg["status_counts"]["no_comparable_data"], 1)

        expected = {
            "original_chars": sum(item["original_chars"] for item in metrics),
            "mcp_chars": sum(item["mcp_chars"] for item in metrics),
            "chars_reduced": sum(item["chars_reduced"] for item in metrics),
            "original_utf8_bytes": sum(
                item["original_utf8_bytes"] for item in metrics
            ),
            "mcp_utf8_bytes": sum(item["mcp_utf8_bytes"] for item in metrics),
            "utf8_bytes_reduced": sum(
                item["utf8_bytes_reduced"] for item in metrics
            ),
        }
        for key, value in expected.items():
            self.assertEqual(agg[key], value, key)
            self.assertEqual(agg_without_legacy[key], value, key)

        # Aggregate ratio is weighted by totals, not an average of per-run ratios.
        weighted_bytes = round(
            expected["utf8_bytes_reduced"] / expected["original_utf8_bytes"], 6
        )
        weighted_chars = round(
            expected["chars_reduced"] / expected["original_chars"], 6
        )
        naive_bytes = round(
            sum(item["utf8_bytes_reduction_ratio"] for item in metrics) / 3, 6
        )
        self.assertEqual(agg["utf8_bytes_reduction_ratio"], weighted_bytes)
        self.assertEqual(agg["chars_reduction_ratio"], weighted_chars)
        self.assertNotEqual(agg["utf8_bytes_reduction_ratio"], naive_bytes)
        self.assertEqual(agg["mcp_truncated_runs"], 1)
        self.assertEqual(agg["code_suppressed_runs"], 1)
        self.assertEqual(agg_without_legacy, agg)

        serialized = json.dumps(
            efficiency.aggregate_records(records), ensure_ascii=False
        )
        for text in ("CANARY_AGGREGATE_BODY", "CANARY_SHORT", "变更：", "说明："):
            self.assertNotIn(text, serialized)


class AmountSavingsTests(unittest.TestCase):
    def test_amount_unavailable_without_verified_platform_metering(self) -> None:
        # A CLI usage_update cost snapshot is not verified platform metering
        # and has no comparable baseline, so it never becomes an amount saving.
        run = FakeRun(
            "完成的文本",
            state="completed",
            usage={
                "used": 250,
                "size": 2000,
                "cost": {"amount": 0.0025, "currency": "USD"},
            },
        )
        record = efficiency.run_record(run)
        self.assertEqual(record["usage_snapshot"]["cost"]["amount"], 0.0025)
        amount = record["delivery_metrics"]["amount"]
        self.assertEqual(
            amount,
            {
                "status": "unavailable",
                "reason": "no_reliable_platform_metering",
                "amount": None,
                "currency": None,
            },
        )
        self.assertNotIn("0.0025", json.dumps(amount, ensure_ascii=False))
        agg = efficiency.aggregate_records([record])["delivery_metrics"]
        self.assertEqual(
            agg["amount"],
            {
                "status": "unavailable",
                "reason": efficiency.AMOUNT_UNAVAILABLE_REASON,
                "by_currency": {},
            },
        )

    def test_amount_unavailable_for_unverified_or_non_comparable_inputs(self) -> None:
        base = _verified_metering()
        cases: list[tuple[str, dict[str, Any]]] = []
        wrong_source = _verified_metering()
        wrong_source["source"] = "client"
        cases.append(("wrong_source", wrong_source))
        unreliable = _verified_metering()
        unreliable["reliable"] = False
        cases.append(("unreliable", unreliable))
        missing_baseline = _verified_metering()
        missing_baseline.pop("baseline")
        cases.append(("missing_baseline", missing_baseline))
        zero_baseline = _verified_metering(baseline=0)
        cases.append(("zero_baseline", zero_baseline))
        currency_mismatch = _verified_metering()
        currency_mismatch["actual"]["currency"] = "EUR"
        cases.append(("currency_mismatch", currency_mismatch))
        non_numeric = _verified_metering(actual="0.01")
        cases.append(("non_numeric", non_numeric))
        nan_amount = _verified_metering(actual=math.nan)
        cases.append(("nan", nan_amount))
        more_expensive = _verified_metering(baseline=0.01, actual=0.02)
        cases.append(("more_expensive", more_expensive))

        for name, metering in cases:
            with self.subTest(name=name):
                record = efficiency.run_record(
                    FakeRun("文本", state="completed", metering=metering)
                )
                amount = record["delivery_metrics"]["amount"]
                self.assertEqual(amount["status"], "unavailable", name)
                self.assertIsNone(amount["amount"], name)
                self.assertIsNone(amount["currency"], name)

        # Baseline and actual in the base fixture must be accepted.
        measured = efficiency.run_record(
            FakeRun("文本", state="completed", metering=base)
        )["delivery_metrics"]["amount"]
        self.assertEqual(
            measured,
            {
                "status": "measured",
                "reason": None,
                "amount": 0.005,
                "currency": "USD",
            },
        )

    def test_aggregate_amount_requires_verified_metering_for_every_record(self) -> None:
        first = efficiency.run_record(
            FakeRun(
                "文本一",
                state="completed",
                run_id="a",
                metering=_verified_metering(0.0125, 0.0075, "USD"),
            )
        )
        second = efficiency.run_record(
            FakeRun(
                "文本二",
                state="completed",
                run_id="b",
                metering=_verified_metering(0.0105, 0.0035, "USD"),
            )
        )
        all_verified = efficiency.aggregate_records([first, second])[
            "delivery_metrics"
        ]
        self.assertEqual(
            all_verified["amount"],
            {
                "status": "measured",
                "reason": None,
                "by_currency": {"USD": {"amount": 0.012, "samples": 2}},
            },
        )

        eur = efficiency.run_record(
            FakeRun(
                "文本三",
                state="completed",
                run_id="c",
                metering=_verified_metering(0.02, 0.01, "EUR"),
            )
        )
        mixed_currency = efficiency.aggregate_records([first, second, eur])[
            "delivery_metrics"
        ]["amount"]
        self.assertEqual(mixed_currency["status"], "measured")
        self.assertEqual(
            mixed_currency["by_currency"],
            {
                "EUR": {"amount": 0.01, "samples": 1},
                "USD": {"amount": 0.012, "samples": 2},
            },
        )
        # Currencies are never summed together.
        self.assertNotIn("total", mixed_currency)

        unverified = efficiency.run_record(
            FakeRun(
                "文本四",
                state="completed",
                run_id="d",
                usage={"cost": {"amount": 0.0025, "currency": "USD"}},
            )
        )
        partial = efficiency.aggregate_records([first, unverified])[
            "delivery_metrics"
        ]["amount"]
        self.assertEqual(partial["status"], "unavailable")
        self.assertEqual(partial["by_currency"], {})

        legacy = {"run_id": "old", "state": "completed"}
        with_legacy = efficiency.aggregate_records([first, legacy])[
            "delivery_metrics"
        ]["amount"]
        self.assertEqual(with_legacy["status"], "unavailable")
        self.assertEqual(with_legacy["by_currency"], {})


if __name__ == "__main__":
    unittest.main()
