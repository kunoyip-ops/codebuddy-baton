"""Offline tests for cb_baton.compare_costs.

The tests cover strict schema/decimal validation, duplicate and mixed-currency
rejection, zero-baseline and negative-savings behavior, bounded/error-safe CLI
handling, and absence of file/network access. No other project tests are run.
"""

from __future__ import annotations

import builtins
import io
import json
import os
import socket
import subprocess
import sys
import unittest
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cb_baton.compare_costs as cost_mod  # noqa: E402


def make_record(
    pair_id: str = "pair-1",
    currency: str = "USD",
    direct_codex: str = "10.00",
    delegated_codex: str = "4.25",
    codebuddy: str = "1.75",
    same_acceptance: Any = True,
) -> dict[str, Any]:
    return {
        "pair_id": pair_id,
        "currency": currency,
        "direct_codex": direct_codex,
        "delegated_codex": delegated_codex,
        "codebuddy": codebuddy,
        "same_acceptance": same_acceptance,
    }


def run_cli(raw: bytes | str) -> subprocess.CompletedProcess[bytes]:
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "cb_baton.compare_costs"],
        input=raw,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=ROOT,
        env=env,
        timeout=15,
        check=False,
    )


class CompareCostsUnitTests(unittest.TestCase):
    def assert_error(self, records: Any, code: str) -> None:
        with self.assertRaises(cost_mod.CostComparisonError) as caught:
            cost_mod.compare_costs(records)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(str(caught.exception), caught.exception.message)

    def assert_json_error(self, raw: str | bytes, code: str) -> None:
        with self.assertRaises(cost_mod.CostComparisonError) as caught:
            cost_mod.compare_json(raw)
        self.assertEqual(caught.exception.code, code)

    def test_totals_net_savings_weighted_ratio_and_source_marker(self) -> None:
        rows = [
            make_record("pair-a", direct_codex="10.00", delegated_codex="4.25", codebuddy="1.75"),
            make_record("pair-b", direct_codex="5.50", delegated_codex="2.00", codebuddy="0.50"),
        ]
        report = cost_mod.compare_costs(rows)

        self.assertEqual(
            set(report),
            {
                "source",
                "source_label",
                "automated_billing",
                "currency",
                "pair_count",
                "total_direct_codex",
                "total_delegated_codex",
                "total_codebuddy",
                "net_savings",
                "weighted_ratio",
                "weighted_ratio_percent",
            },
        )
        self.assertEqual(report["source"], cost_mod.SOURCE)
        self.assertEqual(report["source"], "user_submitted_non_automated_billing")
        self.assertEqual(report["source_label"], cost_mod.SOURCE_LABEL)
        self.assertEqual(report["source_label"], "用户提交的非自动账单")
        self.assertIs(report["automated_billing"], False)
        self.assertEqual(report["currency"], "USD")
        self.assertEqual(report["pair_count"], 2)
        self.assertEqual(report["total_direct_codex"], "15.50")
        self.assertEqual(report["total_delegated_codex"], "6.25")
        self.assertEqual(report["total_codebuddy"], "2.25")
        self.assertEqual(report["net_savings"], "7.00")

        with localcontext() as context:
            context.prec = cost_mod.RATIO_PRECISION
            expected_ratio = Decimal("7.00") / Decimal("15.50")
            expected_percent = expected_ratio * Decimal(100)
        self.assertEqual(Decimal(report["weighted_ratio"]), expected_ratio)
        self.assertEqual(
            Decimal(report["weighted_ratio_percent"]), expected_percent
        )

        serialized = json.dumps(report, ensure_ascii=False)
        self.assertNotIn("pair-a", serialized)
        self.assertNotIn("pair-b", serialized)
        self.assertNotIn("same_acceptance", serialized)

    def test_decimal_sums_are_exact_without_float_artifacts(self) -> None:
        rows = [
            make_record("p0", direct_codex="0.10", delegated_codex="0.00", codebuddy="0.00"),
            make_record("p1", direct_codex="0.20", delegated_codex="0.00", codebuddy="0.00"),
        ]
        report = cost_mod.compare_costs(rows)
        self.assertEqual(report["total_direct_codex"], "0.30")
        self.assertEqual(report["net_savings"], "0.30")

        huge = "12345678901234567890123456.78"
        report = cost_mod.compare_costs(
            [
                make_record(
                    "huge",
                    direct_codex=huge,
                    delegated_codex="0.01",
                    codebuddy="0.02",
                )
            ]
        )
        self.assertEqual(Decimal(report["total_direct_codex"]), Decimal(huge))
        self.assertEqual(
            Decimal(report["net_savings"]),
            Decimal(huge) - Decimal("0.01") - Decimal("0.02"),
        )

    def test_weighted_ratio_uses_direct_cost_weights(self) -> None:
        rows = [
            make_record("large", direct_codex="100", delegated_codex="50", codebuddy="0"),
            make_record("small", direct_codex="1", delegated_codex="0", codebuddy="0"),
        ]
        report = cost_mod.compare_costs(rows)
        self.assertEqual(report["total_direct_codex"], "101")
        self.assertEqual(report["net_savings"], "51")
        with localcontext() as context:
            context.prec = cost_mod.RATIO_PRECISION
            expected = Decimal("51") / Decimal("101")
        self.assertEqual(Decimal(report["weighted_ratio"]), expected)
        # Unweighted average would be 75%; weighted ratio is much lower.
        self.assertLess(Decimal(report["weighted_ratio"]), Decimal("0.6"))

    def test_negative_savings_and_negative_ratio_are_allowed(self) -> None:
        report = cost_mod.compare_costs(
            [
                make_record(
                    "loss",
                    direct_codex="1.00",
                    delegated_codex="1.10",
                    codebuddy="0.40",
                )
            ]
        )
        self.assertEqual(report["net_savings"], "-0.50")
        self.assertEqual(report["weighted_ratio"], "-0.5")
        self.assertEqual(report["weighted_ratio_percent"], "-50")

    def test_zero_direct_baseline_gives_null_ratio(self) -> None:
        report = cost_mod.compare_costs(
            [
                make_record(
                    "zero-base",
                    direct_codex="0.00",
                    delegated_codex="0.10",
                    codebuddy="0.05",
                )
            ]
        )
        self.assertEqual(report["total_direct_codex"], "0.00")
        self.assertEqual(report["net_savings"], "-0.15")
        self.assertIsNone(report["weighted_ratio"])
        self.assertIsNone(report["weighted_ratio_percent"])

        zero_report = cost_mod.compare_costs(
            [
                make_record(
                    "all-zero",
                    direct_codex="0",
                    delegated_codex="0",
                    codebuddy="0",
                )
            ]
        )
        self.assertEqual(zero_report["net_savings"], "0")
        self.assertIsNone(zero_report["weighted_ratio"])
        self.assertIsNone(zero_report["weighted_ratio_percent"])

    def test_positive_baseline_with_zero_net_savings_has_zero_ratio(self) -> None:
        report = cost_mod.compare_costs(
            [
                make_record(
                    "break-even",
                    direct_codex="10.00",
                    delegated_codex="8.00",
                    codebuddy="2.00",
                )
            ]
        )
        self.assertEqual(report["net_savings"], "0.00")
        self.assertEqual(report["weighted_ratio"], "0")
        self.assertEqual(report["weighted_ratio_percent"], "0")

    def test_currency_matching_is_case_insensitive_and_canonicalized(self) -> None:
        rows = [
            make_record("p1", currency="usd"),
            make_record("p2", currency="USD"),
        ]
        report = cost_mod.compare_costs(rows)
        self.assertEqual(report["currency"], "USD")
        self.assertEqual(report["pair_count"], 2)

    def test_record_objects_must_have_exact_six_fields(self) -> None:
        self.assert_error(["not-an-object"], "invalid_record")
        for field in cost_mod.REQUIRED_FIELDS:
            row = make_record()
            del row[field]
            self.assert_error([row], "invalid_fields")

        extra = make_record()
        extra["unexpected"] = "value"
        self.assert_error([extra], "invalid_fields")

        base = make_record()
        nested = dict(base)
        nested["same_acceptance"] = {"value": True}
        self.assert_error([nested], "acceptance_not_confirmed")

    def test_same_acceptance_must_be_boolean_true(self) -> None:
        for bad in (False, 1, 0, "true", "True", None, [], {}):
            row = make_record(same_acceptance=bad)
            self.assert_error([row], "acceptance_not_confirmed")

    def test_amounts_are_required_decimal_strings_without_guessing(self) -> None:
        bad_amounts: tuple[Any, ...] = (
            None,
            "",
            " ",
            0,
            12.5,
            True,
            "NaN",
            "Infinity",
            "-Infinity",
            "-1",
            "+1",
            "1e3",
            "1_000",
            "1,000",
            ".",
            "1.",
            ".5",
            " 1",
            "1 ",
            "１２",
        )
        for field in cost_mod.AMOUNT_FIELDS:
            for bad in bad_amounts:
                row = make_record(
                    pair_id=f"bad-{field}",
                    direct_codex="1",
                    delegated_codex="1",
                    codebuddy="1",
                )
                row[field] = bad
                self.assert_error([row], "invalid_amount")

        zeros = cost_mod.compare_costs(
            [
                make_record(
                    "explicit-zero",
                    direct_codex="0",
                    delegated_codex="0.00",
                    codebuddy="00.0",
                )
            ]
        )
        self.assertEqual(Decimal(zeros["net_savings"]), Decimal(0))

    def test_duplicate_pair_ids_are_rejected(self) -> None:
        self.assert_error(
            [
                make_record("duplicate"),
                make_record("duplicate", direct_codex="1.00"),
            ],
            "duplicate_pair_id",
        )

    def test_mixed_currencies_are_rejected(self) -> None:
        self.assert_error(
            [
                make_record("p1", currency="USD"),
                make_record("p2", currency="EUR"),
            ],
            "mixed_currency",
        )

    def test_pair_id_and_currency_are_bounded_tokens(self) -> None:
        for bad in (None, 1, "", "   ", " pair", "pair ", "pair\nid", "x" * 129):
            self.assert_error([make_record(bad)], "invalid_pair_id")
        self.assertEqual(
            cost_mod.compare_costs([make_record("x" * 128)])["pair_count"], 1
        )

        for bad in (None, 1, "", "US D", "$USD", "USD!", "U" * 17):
            self.assert_error([make_record(currency=bad)], "invalid_currency")

    def test_limits_reject_oversized_records_and_input(self) -> None:
        too_many = [
            make_record(pair_id=f"p{i}")
            for i in range(cost_mod.MAX_RECORDS + 1)
        ]
        self.assert_error(too_many, "too_many_records")
        self.assert_error(
            [make_record(direct_codex="1" * (cost_mod.MAX_AMOUNT_CHARS + 1))],
            "invalid_amount",
        )
        self.assert_error(
            [make_record("x" * (cost_mod.MAX_PAIR_ID_CHARS + 1))],
            "invalid_pair_id",
        )
        self.assert_json_error(" " * (cost_mod.MAX_INPUT_BYTES + 1), "input_too_large")
        self.assert_json_error(
            b" " * (cost_mod.MAX_INPUT_BYTES + 1), "input_too_large"
        )

    def test_json_errors_duplicate_keys_and_nonfinite_constants(self) -> None:
        self.assert_json_error("", "empty_input")
        self.assert_json_error(" \n\t ", "empty_input")
        self.assert_json_error("{}", "invalid_root")
        self.assert_json_error('"not-an-array"', "invalid_root")
        self.assert_json_error("[]", "empty_input")
        self.assert_json_error("[", "invalid_json")
        self.assert_json_error("[] trailing", "invalid_json")
        self.assert_json_error(b"\xff\xfe", "invalid_encoding")

        duplicate_key = (
            '[{"pair_id":"p1","pair_id":"p2","currency":"USD",'
            '"direct_codex":"1","delegated_codex":"1","codebuddy":"1",'
            '"same_acceptance":true}]'
        )
        self.assert_json_error(duplicate_key, "duplicate_json_key")
        nan_value = (
            '[{"pair_id":"p1","currency":"USD","direct_codex":NaN,'
            '"delegated_codex":"1","codebuddy":"1","same_acceptance":true}]'
        )
        self.assert_json_error(nan_value, "invalid_json")

    def test_compute_path_does_no_file_or_network_io(self) -> None:
        payload = json.dumps([make_record("offline")])
        with (
            mock.patch.object(
                builtins,
                "open",
                side_effect=AssertionError("file access is forbidden"),
            ),
            mock.patch.object(
                socket,
                "socket",
                side_effect=AssertionError("network access is forbidden"),
            ),
        ):
            report = cost_mod.compare_json(payload)
        self.assertEqual(report["pair_count"], 1)

    def test_main_uses_only_provided_streams(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        payload = json.dumps([make_record("in-memory")])
        self.assertEqual(
            cost_mod.main(io.BytesIO(payload.encode("utf-8")), stdout, stderr),
            0,
        )
        self.assertEqual(stderr.getvalue(), "")
        parsed = json.loads(stdout.getvalue())
        self.assertEqual(parsed["net_savings"], "4.00")

        stdout = io.StringIO()
        stderr = io.StringIO()
        bad = '[{"pair_id":"SECRET_IN_MEMORY","pair_id":"SECOND",'
        self.assertEqual(cost_mod.main(io.StringIO(bad), stdout, stderr), 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertNotIn("SECRET_IN_MEMORY", stderr.getvalue())
        self.assertEqual(json.loads(stderr.getvalue())["error"]["code"], "invalid_json")


class CompareCostsCliTests(unittest.TestCase):
    def test_cli_success_outputs_json_aggregate_without_raw_rows(self) -> None:
        rows = [
            make_record("PAIR_SECRET_ALPHA", direct_codex="10.00", delegated_codex="4.25", codebuddy="1.75"),
            make_record("PAIR_SECRET_BETA", direct_codex="5.50", delegated_codex="2.00", codebuddy="0.50"),
        ]
        completed = run_cli(json.dumps(rows))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stderr, b"")
        stdout = completed.stdout.decode("utf-8")
        report = json.loads(stdout)
        self.assertEqual(report["pair_count"], 2)
        self.assertEqual(report["net_savings"], "7.00")
        self.assertEqual(report["currency"], "USD")
        self.assertEqual(report["source"], cost_mod.SOURCE)
        self.assertIs(report["automated_billing"], False)
        self.assertNotIn("PAIR_SECRET_ALPHA", stdout)
        self.assertNotIn("PAIR_SECRET_BETA", stdout)
        self.assertNotIn("same_acceptance", stdout)

    def test_cli_validation_error_is_safe_and_does_not_echo_raw_data(self) -> None:
        sentinel = "SENTINEL_DO_NOT_ECHO_987"
        raw = json.dumps(
            [
                make_record(
                    sentinel,
                    direct_codex="987.65",
                    same_acceptance=False,
                )
            ]
        )
        completed = run_cli(raw)
        self.assertEqual(completed.returncode, 2)
        self.assertEqual(completed.stdout, b"")
        stderr = completed.stderr.decode("utf-8")
        self.assertEqual(
            json.loads(stderr)["error"]["code"], "acceptance_not_confirmed"
        )
        self.assertNotIn(sentinel, stderr)
        self.assertNotIn("987.65", stderr)
        self.assertNotIn("Traceback", stderr)
        self.assertNotIn("File ", stderr)

    def test_cli_invalid_amount_error_does_not_echo_amount(self) -> None:
        sentinel = "SECRET_AMOUNT_TOKEN_42"
        raw = json.dumps(
            [make_record("p1", codebuddy=sentinel)]
        )
        completed = run_cli(raw)
        self.assertEqual(completed.returncode, 2)
        self.assertEqual(completed.stdout, b"")
        stderr = completed.stderr.decode("utf-8")
        self.assertEqual(json.loads(stderr)["error"]["code"], "invalid_amount")
        self.assertNotIn(sentinel, stderr)

    def test_cli_malformed_json_is_safe(self) -> None:
        sentinel = b"JSON_SECRET_VALUE_314"
        completed = run_cli(b'[{"broken": "' + sentinel)
        self.assertEqual(completed.returncode, 2)
        self.assertEqual(completed.stdout, b"")
        self.assertNotIn(sentinel, completed.stderr)
        self.assertEqual(
            json.loads(completed.stderr.decode("utf-8"))["error"]["code"],
            "invalid_json",
        )

    def test_cli_oversized_input_is_rejected_without_echo(self) -> None:
        sentinel = b"OVERSIZED_SECRET_271"
        raw = sentinel + b" " * cost_mod.MAX_INPUT_BYTES
        completed = run_cli(raw)
        self.assertEqual(completed.returncode, 2)
        self.assertEqual(completed.stdout, b"")
        self.assertNotIn(sentinel, completed.stderr)
        self.assertEqual(
            json.loads(completed.stderr.decode("utf-8"))["error"]["code"],
            "input_too_large",
        )


if __name__ == "__main__":
    unittest.main()
