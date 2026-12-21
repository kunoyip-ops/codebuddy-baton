"""Focused offline tests for beta4 ACP metering integration.

Only pure in-memory objects are used: no real CLI, configuration, history
directory, network or subprocess is touched.
"""

from __future__ import annotations

import json
import math
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cb_baton import efficiency, metering  # noqa: E402
from cb_baton.manager import BatonManager, Run  # noqa: E402


class UsageUpdateTests(unittest.TestCase):
    def test_context_and_cost_are_snapshots_and_duplicates_are_not_added(self) -> None:
        m = metering.UsageMeter()
        view = m.apply_usage_update(
            {
                "used": 100,
                "size": 1000,
                "cost": {"amount": 0.001, "currency": "USD"},
            }
        )
        assert view is not None
        self.assertEqual(view["used"], 100)
        self.assertEqual(view["size"], 1000)
        self.assertEqual(view["cost"], {"amount": 0.001, "currency": "USD"})

        view = m.apply_usage_update(
            {
                "used": 250,
                "size": 2000,
                "cost": {"amount": 0.0025, "currency": "USD"},
            }
        )
        assert view is not None
        # Latest snapshots replace the old ones; 0.001 and 0.0025 are not added.
        self.assertEqual(view["used"], 250)
        self.assertEqual(view["size"], 2000)
        self.assertEqual(view["cost"]["amount"], 0.0025)
        self.assertEqual(view["cost"]["currency"], "USD")

        # The exact same snapshot repeated is a duplicate, not more usage/cost.
        view = m.apply_usage_update(
            {
                "used": 250,
                "size": 2000,
                "cost": {"amount": 0.0025, "currency": "USD"},
            }
        )
        assert view is not None
        self.assertEqual(view["cost"]["amount"], 0.0025)
        snap = m.snapshot()
        self.assertEqual(snap["duplicates"]["usage_update"], 1)
        self.assertEqual(snap["counters"]["usage_updates"], 3)
        self.assertFalse(snap["semantics"]["context_snapshots_summed"])
        self.assertFalse(snap["semantics"]["cumulative_snapshots_summed"])
        self.assertFalse(snap["semantics"]["cost_is_bill"])
        self.assertEqual(snap["scope"]["cost"], "unknown_scope_session_cumulative_snapshot")

        # Omitted patch fields leave the previous value unchanged.
        view = m.apply_usage_update({"used": 300})
        assert view is not None
        self.assertEqual(view["used"], 300)
        self.assertEqual(view["size"], 2000)
        self.assertEqual(view["cost"]["amount"], 0.0025)

    def test_cost_only_update_is_kept_and_missing_context_is_not_zero(self) -> None:
        m = metering.UsageMeter()
        view = m.apply_usage_update(
            {"used": 10, "size": 100, "cost": {"amount": 0.1, "currency": "USD"}}
        )
        assert view is not None
        view = m.apply_usage_update(
            {"cost": {"amount": 0.2, "currency": "USD"}}
        )
        assert view is not None
        self.assertEqual(view["used"], 10)
        self.assertEqual(view["size"], 100)
        self.assertEqual(view["cost"], {"amount": 0.2, "currency": "USD"})

        m2 = metering.UsageMeter()
        view = m2.apply_usage_update(
            {"cost": {"amount": 0.3, "currency": "USD"}}
        )
        assert view is not None
        # Only cost was reported: used/size are missing, never synthesized as 0.
        self.assertNotIn("used", view)
        self.assertNotIn("size", view)
        self.assertEqual(view["cost"], {"amount": 0.3, "currency": "USD"})
        snap = m2.snapshot()
        self.assertEqual(
            snap["coverage"]["context_used"], "missing"
        )
        self.assertEqual(snap["coverage"]["context_size"], "missing")
        self.assertEqual(snap["coverage"]["cost"], "reported")
        self.assertTrue(snap["semantics"]["missing_treated_as_zero"] is False)

        # Explicit null clears only that field (ACP usage_update patch rule).
        view = m2.apply_usage_update({"cost": None})
        assert view is not None
        self.assertNotIn("cost", view)
        self.assertEqual(m2.snapshot()["coverage"]["cost"], "cleared")

    def test_invalid_values_do_not_overwrite_last_valid_values(self) -> None:
        m = metering.UsageMeter()
        m.apply_usage_update(
            {
                "used": 100,
                "size": 1000,
                "cost": {"amount": 1.25, "currency": "USD"},
            }
        )
        bad_context_values = (-1, True, 1.5, "200", math.nan, math.inf)
        for bad in bad_context_values:
            with self.subTest(bad_used=bad):
                view = m.apply_usage_update(
                    {
                        "used": bad,
                        "cost": {"amount": 2.0, "currency": "USD"},
                    }
                )
                assert view is not None
                self.assertEqual(view["used"], 100)
                self.assertEqual(view["size"], 1000)
                # A valid field in the same partial update is still applied.
                self.assertEqual(view["cost"]["amount"], 2.0)
        self.assertEqual(m.snapshot()["coverage"]["context_used"], "reported")

        bad_sizes = (-5, False, 2.5, "1000", [])
        for bad in bad_sizes:
            with self.subTest(bad_size=bad):
                view = m.apply_usage_update({"size": bad})
                assert view is not None
                self.assertEqual(view["size"], 1000)

        for bad_amount in (math.nan, math.inf, -0.01, True, "1.0", None, []):
            if bad_amount is None:
                continue
            with self.subTest(bad_amount=bad_amount):
                m.apply_usage_update(
                    {"cost": {"amount": bad_amount, "currency": "USD"}}
                )
                self.assertEqual(m.cost, {"amount": 2.0, "currency": "USD"})

        for bad_currency in ("", "   ", 123, "US\nD", "X" * 17, None):
            with self.subTest(bad_currency=bad_currency):
                m.apply_usage_update(
                    {"cost": {"amount": 9.0, "currency": bad_currency}}
                )
                self.assertEqual(m.cost, {"amount": 2.0, "currency": "USD"})

        snap = m.snapshot()
        reasons = {(i["field"], i["reason"]) for i in snap["issues"]}
        self.assertIn(("used", "invalid_number"), reasons)
        self.assertIn(("size", "invalid_number"), reasons)
        self.assertIn(("cost.amount", "invalid_number"), reasons)
        self.assertIn(("cost.currency", "invalid_currency"), reasons)
        self.assertGreater(snap["counters"]["invalid_fields"], 0)

    def test_cumulative_usage_is_whole_replace_and_validation(self) -> None:
        m = metering.UsageMeter()
        view = m.apply_usage_update(
            {
                "used": 50,
                "size": 500,
                "cumulativeUsage": {
                    "totalTokens": 100,
                    "inputTokens": 70,
                    "outputTokens": 30,
                    "cachedReadTokens": 20,
                },
            }
        )
        assert view is not None
        self.assertEqual(
            view["cumulative"],
            {
                "totalTokens": 100,
                "inputTokens": 70,
                "outputTokens": 30,
                "cachedReadTokens": 20,
            },
        )
        self.assertEqual(view["used"], 50)
        self.assertNotIn("turn", view)

        # Whole replacement: cachedReadTokens from the old snapshot is not
        # merged into the new snapshot.  Cumulative usage is not added.
        view = m.apply_usage_update(
            {
                "cumulativeUsage": {
                    "totalTokens": 150,
                    "inputTokens": 120,
                    "outputTokens": 30,
                }
            }
        )
        assert view is not None
        self.assertEqual(
            view["cumulative"],
            {"totalTokens": 150, "inputTokens": 120, "outputTokens": 30},
        )
        self.assertEqual(view["used"], 50)

        bad_payloads = (
            {"totalTokens": 999, "inputTokens": 10, "outputTokens": 20},
            {"totalTokens": 10, "inputTokens": -1, "outputTokens": 11},
            {"totalTokens": 10, "inputTokens": 8, "outputTokens": 2, "cachedReadTokens": 9},
            {"totalTokens": 10, "inputTokens": 8, "outputTokens": 2, "cachedWriteTokens": 9},
            {"inputTokens": 8, "outputTokens": 2},
            {"totalTokens": 10, "inputTokens": 8, "outputTokens": 2, "thoughtTokens": 3},
            {"totalTokens": "10"},
        )
        for bad in bad_payloads:
            with self.subTest(bad_cumulative=bad):
                view = m.apply_usage_update({"cumulativeUsage": bad})
                assert view is not None
                self.assertEqual(
                    view["cumulative"],
                    {"totalTokens": 150, "inputTokens": 120, "outputTokens": 30},
                )

        view = m.apply_usage_update({"cumulativeUsage": None})
        assert view is not None
        self.assertNotIn("cumulative", view)
        self.assertEqual(m.snapshot()["coverage"]["cumulative"], "cleared")

    def test_different_currencies_replace_and_are_never_converted(self) -> None:
        m = metering.UsageMeter()
        m.apply_usage_update(
            {"cost": {"amount": 1.0, "currency": "USD"}}
        )
        view = m.apply_usage_update(
            {"cost": {"amount": 2.5, "currency": "EUR"}}
        )
        assert view is not None
        self.assertEqual(view["cost"], {"amount": 2.5, "currency": "EUR"})
        snap = m.snapshot()
        self.assertEqual(snap["cost_currencies"], ["USD", "EUR"])
        self.assertEqual(snap["counters"]["cost_currency_changes"], 1)
        self.assertEqual(
            snap["scope"]["cost"], "unknown_scope_session_cumulative_snapshot"
        )
        self.assertFalse(snap["semantics"]["cost_is_bill"])
        self.assertFalse(snap["semantics"]["currency_conversion"])
        serialized = json.dumps(snap, ensure_ascii=False)
        self.assertNotIn("USD", json.dumps(snap["cost"], ensure_ascii=False))
        self.assertIn("EUR", serialized)

    def test_token_usage_calls_are_observations_not_session_totals(self) -> None:
        m = metering.UsageMeter()
        first = {
            "model": "model-1",
            "usage": {
                "totalTokens": 30,
                "inputTokens": 20,
                "outputTokens": 10,
                "cachedReadTokens": 5,
            },
        }
        view = m.apply_token_usage(first)
        assert view is not None
        # Duplicate model-call observation is counted, not appended twice.
        m.apply_token_usage(
            {
                "model": "model-1",
                "usage": dict(first["usage"]),
            }
        )
        m.apply_token_usage(
            {
                "model": "model-2",
                "usage": {"totalTokens": 7, "inputTokens": 4, "outputTokens": 3},
            }
        )
        snap = m.snapshot()
        self.assertEqual(len(snap["model_calls"]), 2)
        self.assertEqual(snap["duplicates"]["token_usage"], 1)
        self.assertIsNone(snap["cumulative"])
        self.assertIsNone(snap["turn"])
        self.assertEqual(snap["coverage"]["turn_usage"], "missing")


class PromptTurnUsageTests(unittest.TestCase):
    def test_prompt_response_explicit_turn_usage_and_missing_fields(self) -> None:
        m = metering.UsageMeter()
        view = m.apply_prompt_result(
            {
                "stopReason": "end_turn",
                "usage": {
                    "inputTokens": 18000,
                    "outputTokens": 3000,
                    "totalTokens": 21000,
                    "cachedReadTokens": 12000,
                    "cachedWriteTokens": 500,
                    "thoughtTokens": 700,
                },
            }
        )
        assert view is not None
        self.assertEqual(
            view["turn"],
            {
                "inputTokens": 18000,
                "outputTokens": 3000,
                "totalTokens": 21000,
                "cachedReadTokens": 12000,
                "cachedWriteTokens": 500,
                "thoughtTokens": 700,
            },
        )
        snap = m.snapshot()
        self.assertEqual(snap["coverage"]["turn_usage"], "reported")
        self.assertEqual(len(snap["turns"]), 1)
        self.assertEqual(snap["turns"][0]["missing"], [])

        # Only totalTokens is explicit.  Missing fields stay absent, never zero.
        view = m.apply_prompt_result({"usage": {"totalTokens": 50}})
        assert view is not None
        self.assertEqual(view["turn"], {"totalTokens": 50})
        snap = m.snapshot()
        self.assertEqual(len(snap["turns"]), 2)
        self.assertEqual(
            snap["turns"][1]["missing"],
            [
                "inputTokens",
                "outputTokens",
                "cachedReadTokens",
                "cachedWriteTokens",
                "thoughtTokens",
            ],
        )
        self.assertNotIn("inputTokens", snap["turns"][1]["usage"])

    def test_prompt_usage_invalid_and_duplicate_handling(self) -> None:
        m = metering.UsageMeter()
        m.apply_prompt_result(
            {"usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}}
        )
        before = m.snapshot()["turn"]
        bad_usages = (
            {"inputTokens": -1, "totalTokens": 5},
            {"inputTokens": 10, "outputTokens": 5, "totalTokens": 16},
            {"inputTokens": 10, "cachedReadTokens": 11, "totalTokens": 10},
            {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15, "cachedWriteTokens": True},
            "not-an-object",
            {},
        )
        for bad in bad_usages:
            with self.subTest(bad_usage=bad):
                view = m.apply_prompt_result({"usage": bad})
                assert view is not None
                self.assertEqual(view["turn"], before)

        raw_usage = {
            "inputTokens": 10,
            "outputTokens": 5,
            "totalTokens": 15,
        }
        view = m.apply_prompt_result({"usage": raw_usage})
        assert view is not None
        # The same response object consumed again is a duplicate, not a turn.
        m.apply_prompt_result({"usage": raw_usage})
        snap = m.snapshot()
        self.assertEqual(len(snap["turns"]), 2)
        self.assertEqual(snap["duplicates"]["prompt_usage"], 1)
        self.assertGreater(snap["counters"]["invalid_fields"], 0)

    def test_prompt_without_usage_and_cumulative_are_not_made_up(self) -> None:
        m = metering.UsageMeter()
        view = m.apply_prompt_result({"stopReason": "end_turn"})
        self.assertIsNone(view)
        snap = m.snapshot()
        self.assertEqual(snap["coverage"]["turn_usage"], "missing")
        self.assertIsNone(snap["turn"])
        self.assertEqual(snap["turns"], [])
        self.assertEqual(snap["counters"]["prompt_results_without_usage"], 1)

        m.apply_usage_update(
            {
                "used": 500,
                "size": 2000,
                "cumulativeUsage": {
                    "totalTokens": 10000,
                    "inputTokens": 8000,
                    "outputTokens": 2000,
                },
            }
        )
        snap = m.snapshot()
        self.assertIsNone(snap["turn"])
        self.assertEqual(snap["turns"], [])
        self.assertEqual(snap["coverage"]["turn_usage"], "missing")
        self.assertEqual(snap["cumulative"]["totalTokens"], 10000)
        self.assertNotIn(
            "turn", m.usage_view() or {}, "cumulative must not be guessed as turn"
        )

    def test_invalid_prompt_usage_is_reported_without_turn_counts(self) -> None:
        m = metering.UsageMeter()
        view = m.apply_prompt_result(
            {"usage": {"inputTokens": -1, "outputTokens": 2, "totalTokens": 1}}
        )
        assert view is not None
        self.assertNotIn("turn", view)
        snap = view["metering"]
        self.assertEqual(snap["coverage"]["turn_usage"], "missing")
        self.assertIsNone(snap["turn"])
        self.assertTrue(snap["issues"])
        self.assertGreater(snap["counters"]["invalid_fields"], 0)


class _DummyManager:
    def __init__(self) -> None:
        self.config = SimpleNamespace(
            max_final_chars=1000, run_timeout_s=1, kill_grace_s=0.1
        )


class _DummySession:
    session_id = "sess_1"
    cwd = "/tmp/project"
    backend = "mock"
    model = "model-1"
    effort = None
    team = False
    workspace_id = "ws_1"


class ManagerConsumptionTests(unittest.TestCase):
    def test_run_apply_update_and_apply_prompt_result_keep_legacy_view(self) -> None:
        run = Run(_DummyManager(), _DummySession(), 0, "")
        run.apply_update(
            {
                "sessionUpdate": "usage_update",
                "used": 100,
                "size": 1000,
                "cost": {"amount": 0.001, "currency": "USD"},
            },
            {},
        )
        assert run.usage is not None
        self.assertEqual(run.usage["used"], 100)
        self.assertEqual(run.usage["size"], 1000)
        self.assertEqual(run.usage["cost"]["amount"], 0.001)

        run.apply_update(
            {
                "sessionUpdate": "usage_update",
                "cost": {"amount": 0.002, "currency": "USD"},
            },
            {},
        )
        assert run.usage is not None
        self.assertEqual(run.usage["used"], 100)
        self.assertEqual(run.usage["size"], 1000)
        self.assertEqual(run.usage["cost"]["amount"], 0.002)

        run.apply_update(
            {
                "sessionUpdate": "token_usage",
                "model": "model-1",
                "usage": {
                    "totalTokens": 30,
                    "inputTokens": 20,
                    "outputTokens": 10,
                },
            },
            {},
        )
        assert run.usage is not None
        self.assertEqual(len(run.usage["metering"]["model_calls"]), 1)
        self.assertIsNone(run.usage["metering"]["turn"])

        run.apply_prompt_result(
            {
                "stopReason": "end_turn",
                "usage": {
                    "inputTokens": 20,
                    "outputTokens": 10,
                    "totalTokens": 30,
                    "cachedReadTokens": 6,
                },
            }
        )
        assert run.usage is not None
        self.assertEqual(
            run.usage["turn"],
            {
                "inputTokens": 20,
                "outputTokens": 10,
                "totalTokens": 30,
                "cachedReadTokens": 6,
            },
        )
        self.assertEqual(run.usage["metering"]["coverage"]["turn_usage"], "reported")

        # Invalid prompt usage keeps the previous valid turn and legacy fields.
        run.apply_prompt_result(
            {"usage": {"inputTokens": 20, "outputTokens": 10, "totalTokens": 31}}
        )
        assert run.usage is not None
        self.assertEqual(run.usage["turn"]["totalTokens"], 30)
        self.assertGreater(
            run.usage["metering"]["counters"]["invalid_fields"], 0
        )

    def test_run_prompt_consumes_session_prompt_response_usage(self) -> None:
        class FakeAcp:
            alive = True

            def __init__(self) -> None:
                self.result = {
                    "stopReason": "end_turn",
                    "usage": {
                        "inputTokens": 12,
                        "outputTokens": 8,
                        "totalTokens": 20,
                        "cachedReadTokens": 4,
                    },
                }

            def request(self, method: str, params: dict, timeout_s: float) -> dict:
                self.method = method
                return self.result

        class FakeManager:
            def __init__(self, acp: FakeAcp) -> None:
                self.lock = threading.RLock()
                self.config = SimpleNamespace(
                    approval_mode="reject",
                    run_timeout_s=1,
                    kill_grace_s=0.1,
                    max_final_chars=1000,
                    max_question_chars=1000,
                )
                self.acp = acp
                self.finished: list[tuple[str, str | None]] = []

            def _record_user_message_locked(self, run: Any, task: str) -> None:
                pass

            def _record_history(self, session: Any) -> None:
                pass

            def _finish_run(
                self,
                run: Any,
                state: str,
                error_code: str | None = None,
                error_message: str | None = None,
                *,
                stop_reason: str | None = None,
            ) -> bool:
                run.state = state
                run.stop_reason = stop_reason
                self.finished.append((state, stop_reason))
                return True

        acp = FakeAcp()
        manager = FakeManager(acp)
        session = SimpleNamespace(
            session_id="sess_1", acp=acp, last_state="idle"
        )
        run = Run(manager, session, len("hello"), "hello")
        BatonManager._run_prompt(manager, run, "hello")
        self.assertEqual(acp.method, "session/prompt")
        self.assertEqual(manager.finished, [("completed", "end_turn")])
        assert run.usage is not None
        self.assertEqual(
            run.usage["turn"],
            {
                "inputTokens": 12,
                "outputTokens": 8,
                "totalTokens": 20,
                "cachedReadTokens": 4,
            },
        )
        self.assertEqual(run.usage["metering"]["coverage"]["turn_usage"], "reported")

        # A response without usage does not invent turn counts.
        acp2 = FakeAcp()
        acp2.result = {"stopReason": "end_turn"}
        manager2 = FakeManager(acp2)
        session2 = SimpleNamespace(
            session_id="sess_2", acp=acp2, last_state="idle"
        )
        run2 = Run(manager2, session2, len("hello"), "hello")
        BatonManager._run_prompt(manager2, run2, "hello")
        self.assertEqual(manager2.finished, [("completed", "end_turn")])
        self.assertIsNone(run2.usage)
        self.assertEqual(
            run2.usage_meter.snapshot()["coverage"]["turn_usage"], "missing"
        )


class _LegacyRun:
    def __init__(self, run_id: str, usage: dict[str, Any] | None = None) -> None:
        self.run_id = run_id
        self.usage = usage
        self.state = "completed"
        self.session = SimpleNamespace(
            session_id="sess-" + run_id,
            workspace_id="ws_1",
            cwd="/tmp/project",
        )
        self.created_at = 0.0
        self.started_at = 0.0
        self.finished_at = 1.0
        self.tool_calls: dict[str, Any] = {}
        self.approvals: list[Any] = []
        self.delivery = None

    def get_text(self, limit: int) -> tuple[str, bool, int]:
        return "ok", False, 2


class EfficiencyCompatibilityTests(unittest.TestCase):
    def test_run_record_preserves_legacy_snapshot_and_adds_metering(self) -> None:
        legacy = _LegacyRun(
            "legacy",
            {
                "used": 250,
                "size": 2000,
                "cost": {"amount": 0.0025, "currency": "USD"},
            },
        )
        record = efficiency.run_record(legacy)
        self.assertEqual(
            record["usage_snapshot"],
            {
                "used": 250,
                "size": 2000,
                "cost": {"amount": 0.0025, "currency": "USD"},
            },
        )
        self.assertEqual(record["cost_amount"], 0.0025)
        self.assertEqual(record["cost_currency"], "USD")
        self.assertIsInstance(record["usage_metering"], dict)
        self.assertEqual(
            record["usage_metering"]["context"], {"used": 250, "size": 2000}
        )
        self.assertFalse(record["usage_metering"]["semantics"]["cost_is_bill"])
        # Usage cost is still not platform-verified metering for amount savings.
        self.assertEqual(
            record["delivery_metrics"]["amount"]["status"], "unavailable"
        )

        agg = efficiency.aggregate_records([record])
        self.assertEqual(len(agg["usage_snapshots"]), 1)
        self.assertEqual(
            agg["usage_snapshots"][0]["snapshot"],
            {
                "used": 250,
                "size": 2000,
                "cost": {"amount": 0.0025, "currency": "USD"},
            },
        )
        # Backward-compatible legacy bucket remains, but the new block is
        # explicit that it holds snapshots rather than a bill.
        self.assertEqual(
            agg["cost_by_currency"],
            {"USD": {"amount": 0.0025, "snapshots": 1}},
        )
        self.assertEqual(
            agg["usage_metering"]["cost_snapshots"]["is_bill"], False
        )
        self.assertEqual(
            agg["usage_metering"]["turn_usage"]["reported_runs"], 0
        )
        self.assertEqual(
            agg["usage_metering"]["turn_usage"]["runs_without_reported_turn_usage"],
            1,
        )
        serialized = json.dumps(agg, ensure_ascii=False).lower()
        for forbidden in (
            "savings",
            "total_used",
            "total_context",
            "saved_ratio",
            "saving_ratio",
        ):
            self.assertNotIn(forbidden, serialized)

    def test_run_usage_snapshot_stays_exactly_legacy_after_replace_updates(self) -> None:
        run = Run(_DummyManager(), _DummySession(), 0, "")
        run.apply_update(
            {
                "sessionUpdate": "usage_update",
                "used": 100,
                "size": 1000,
                "cost": {"amount": 0.001, "currency": "USD"},
            },
            {},
        )
        run.apply_update(
            {
                "sessionUpdate": "usage_update",
                "used": 250,
                "size": 2000,
                "cost": {"amount": 0.0025, "currency": "USD"},
            },
            {},
        )
        run.state = "completed"
        record = efficiency.run_record(run, now=run.created_at + 1.0)
        self.assertEqual(
            record["usage_snapshot"],
            {
                "used": 250,
                "size": 2000,
                "cost": {"amount": 0.0025, "currency": "USD"},
            },
        )
        self.assertNotIn("metering", record["usage_snapshot"])
        self.assertNotIn("turn", record["usage_snapshot"])
        self.assertIsInstance(record["usage_metering"], dict)
        self.assertEqual(record["usage_metering"]["context"]["used"], 250)
        self.assertEqual(record["usage_metering"]["cost"]["amount"], 0.0025)

    def test_aggregate_metering_separates_turns_cumulative_and_currency_snapshots(self) -> None:
        m1 = metering.UsageMeter()
        m1.apply_usage_update(
            {
                "used": 100,
                "size": 1000,
                "cost": {"amount": 1.0, "currency": "USD"},
                "cumulativeUsage": {
                    "totalTokens": 1000,
                    "inputTokens": 800,
                    "outputTokens": 200,
                },
            }
        )
        m1.apply_prompt_result(
            {
                "usage": {
                    "inputTokens": 10,
                    "outputTokens": 5,
                    "cachedReadTokens": 3,
                    "totalTokens": 15,
                }
            }
        )
        m2 = metering.UsageMeter()
        m2.apply_usage_update(
            {
                "cost": {"amount": 2.5, "currency": "EUR"},
                "cumulativeUsage": {"totalTokens": 40},
            }
        )
        m2.apply_prompt_result({"usage": {"totalTokens": 40}})
        legacy = {
            "run_id": "r3",
            "session_id": "s3",
            "workspace_id": "w3",
            "state": "completed",
            "usage_snapshot": {
                "used": 50,
                "size": 500,
                "cost": {"amount": 0.5, "currency": "USD"},
            },
        }
        records = [
            {
                "run_id": "r1",
                "session_id": "s1",
                "workspace_id": "w1",
                "state": "completed",
                "usage_metering": m1.snapshot(),
            },
            {
                "run_id": "r2",
                "session_id": "s2",
                "workspace_id": "w1",
                "state": "completed",
                "usage_metering": m2.snapshot(),
            },
            legacy,
        ]
        agg = metering.aggregate_usage_metering(records)
        turns = agg["turn_usage"]
        self.assertEqual(turns["reported_runs"], 2)
        self.assertEqual(turns["runs_without_reported_turn_usage"], 1)
        self.assertEqual(len(turns["reports"]), 2)
        self.assertEqual(
            turns["field_totals"],
            {
                "totalTokens": 55,
                "inputTokens": 10,
                "outputTokens": 5,
                "cachedReadTokens": 3,
            },
        )
        # Only explicit fields from the two turn reports are aggregated;
        # missing input/output for r2 was not filled with zero.
        self.assertEqual(
            turns["field_report_counts"],
            {"totalTokens": 2, "inputTokens": 1, "outputTokens": 1, "cachedReadTokens": 1},
        )
        self.assertEqual(turns["reports"][1]["usage"], {"totalTokens": 40})
        self.assertEqual(
            turns["reports"][1]["missing"],
            [
                "inputTokens",
                "outputTokens",
                "cachedReadTokens",
                "cachedWriteTokens",
                "thoughtTokens",
            ],
        )

        # Cumulative snapshots are listed per run, never added together.
        self.assertEqual(len(agg["cumulative_snapshots"]), 2)
        self.assertEqual(
            agg["cumulative_snapshots"][0]["snapshot"]["totalTokens"], 1000
        )
        self.assertEqual(
            agg["cumulative_snapshots"][1]["snapshot"], {"totalTokens": 40}
        )

        costs = agg["cost_snapshots"]
        self.assertEqual(costs["is_bill"], False)
        self.assertEqual(costs["currencies"], ["EUR", "USD"])
        # Two USD snapshots stay two items; no combined USD bill is invented.
        self.assertEqual(
            [item["amount"] for item in costs["by_currency"]["USD"]], [1.0, 0.5]
        )
        self.assertEqual(
            [item["amount"] for item in costs["by_currency"]["EUR"]], [2.5]
        )
        self.assertTrue(all(item["is_bill"] is False for item in costs["items"]))
        self.assertEqual(costs["items"][0]["scope"], "unknown_scope_session_cumulative_snapshot")

        serialized = json.dumps(agg, ensure_ascii=False).lower()
        for forbidden in (
            "savings",
            "total_used",
            "total_context",
            "saved_ratio",
            "saving_ratio",
        ):
            self.assertNotIn(forbidden, serialized)


if __name__ == "__main__":
    unittest.main()
