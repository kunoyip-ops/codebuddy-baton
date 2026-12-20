"""Focused offline tests for usage time windows, compact reports and notes."""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for entry in (str(ROOT), str(TESTS_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from cb_baton import efficiency  # noqa: E402
from cb_baton.ledger import RunLedger  # noqa: E402
from test_mcp_mock import McpClient  # noqa: E402

PLUS8 = timezone(timedelta(hours=8))


def utc_epoch(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def to_plus8(text: str) -> str:
    return (
        datetime.fromisoformat(text.replace("Z", "+00:00"))
        .astimezone(PLUS8)
        .isoformat()
    )


def wait_for(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not reached before timeout")


def make_project(parent: Path, name: str = "project") -> Path:
    project = (parent / name).resolve()
    project.mkdir(parents=True, exist_ok=True)
    (project / "README.md").write_text("usage window fixture\n", encoding="utf-8")
    return project


def make_history(parent: Path) -> Path:
    history = (parent / "history").resolve()
    history.mkdir(parents=True, exist_ok=True)
    return history


def measured_metrics(original: int, delivered: int) -> dict[str, Any]:
    reduced = original - delivered
    return {
        "status": "measured",
        "comparable": True,
        "reason": None,
        "original_chars": original,
        "mcp_chars": delivered,
        "chars_reduced": reduced,
        "original_utf8_bytes": original,
        "mcp_utf8_bytes": delivered,
        "utf8_bytes_reduced": reduced,
        "utf8_bytes_reduction_ratio": round(reduced / original, 6),
        "chars_reduction_ratio": round(reduced / original, 6),
        "mcp_truncated": False,
        "code_suppressed": False,
        "amount": {
            "status": "unavailable",
            "reason": "no_reliable_platform_metering",
            "amount": None,
            "currency": None,
        },
    }


def seed_record(
    run_id: str,
    session_id: str,
    project: Path,
    finished_at: str,
    *,
    state: str = "completed",
    checks_status: str = "passed",
    metrics: dict[str, Any] | None = None,
    usage_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "session_id": session_id,
        "workspace_id": "ws_seed",
        "cwd": str(project),
        "state": state,
        "terminal": True,
        "elapsed_ms": 120,
        "result_chars": 12,
        "tool_categories": {"edit": 1},
        "approval_reasons": {},
        "approval_decisions": {},
        "usage_snapshot": usage_snapshot,
        "delivery_metrics": metrics,
        "checks_status": checks_status,
        "checks_ok": {"passed": True, "failed": False}.get(checks_status),
        "checks_requested": 0 if checks_status == "none" else 1,
        "checks_total": 1 if checks_status in ("passed", "failed") else 0,
        "checks_passed": 1 if checks_status == "passed" else 0,
        "checks_failed": 1 if checks_status == "failed" else 0,
        "finished_at": finished_at,
        "summary": {"state": state},
    }


def call_proxy(
    client: McpClient, name: str, arguments: dict[str, Any] | None = None
) -> dict[str, Any]:
    payload, is_error = client.call_tool(
        "cb_call", {"name": name, "arguments": arguments or {}}
    )
    if is_error:
        raise AssertionError((name, arguments, payload))
    return payload


class UsageWindowMcpTests(unittest.TestCase):
    def test_invalid_window_and_compact_arguments_are_rejected(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            bad_times: list[Any] = [
                "2026-12-20T10:00:00",
                "2026-12-20",
                "not-a-time",
                "2026-12-20T25:00:00Z",
                "",
                "   ",
                123,
                True,
            ]
            for tool in ("cb_usage", "cb_usage_report", "cb_task_summary"):
                for end in ("2026-12-20T09:00:00Z", "2026-12-20T18:00:00+08:00"):
                    payload, is_error = client.call_tool("cb_call", {
                        "name": tool, "arguments": {"since": "2026-12-20T10:00:00Z", "until": end}})
                    self.assertTrue(is_error, payload)
                    self.assertEqual(payload["error"]["code"], "invalid_params")
                for key in ("since", "until"):
                    for bad in bad_times:
                        payload, is_error = client.call_tool(
                            "cb_call", {"name": tool, "arguments": {key: bad}}
                        )
                        self.assertTrue(is_error, (tool, key, bad, payload))
                        self.assertEqual(payload["error"]["code"], "invalid_params")
            for bad_compact in ("true", 1, [], {}):
                payload, is_error = client.call_tool(
                    "cb_usage_report", {"compact": bad_compact}
                )
                self.assertTrue(is_error, (bad_compact, payload))
                self.assertEqual(payload["error"]["code"], "invalid_params")
            payload, is_error = client.call_tool(
                "cb_call",
                {
                    "name": "cb_usage_report",
                    "arguments": {"session_id": "a", "workspace_id": "b"},
                },
            )
            self.assertTrue(is_error, payload)
            self.assertEqual(payload["error"]["code"], "invalid_params")
        finally:
            client.close()

    def test_memory_window_uses_completion_time_and_is_left_closed_right_open(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            for index in range(2):
                result, err = client.call_tool(
                    "cb_dispatch",
                    {"task": f"[model] usage-window-memory-{index}", "wait_timeout_s": 5},
                )
                self.assertFalse(err, result)
                self.assertEqual(result["state"], "completed")

            summary = call_proxy(client, "cb_task_summary", {"limit": 10})
            self.assertEqual(summary["total_matched"], 2)
            rows = summary["tasks"]
            finished = sorted(str(row["finished_at"]) for row in rows)
            earliest, latest = finished[0], finished[-1]
            self.assertRegex(latest, r"\.\d{6}Z$")
            epoch_latest = utc_epoch(latest)

            usage = call_proxy(client, "cb_usage", {"since": earliest})
            self.assertTrue(usage["memory_only"])
            self.assertEqual(usage["note"], efficiency.USAGE_NOTE)
            self.assertEqual(usage["dispatches"], 2)
            self.assertEqual(usage["filters"]["since"], earliest)

            usage_right_open = call_proxy(client, "cb_usage", {"until": earliest})
            self.assertEqual(usage_right_open["dispatches"], 0)

            expected_latest = sum(
                1
                for row in rows
                if utc_epoch(str(row["finished_at"])) >= epoch_latest
            )
            usage_at_latest = call_proxy(client, "cb_usage", {"since": latest})
            self.assertEqual(usage_at_latest["dispatches"], expected_latest)
            self.assertGreaterEqual(expected_latest, 1)

            after_latest = datetime.fromtimestamp(
                epoch_latest + 1, tz=timezone.utc
            ).isoformat()
            self.assertEqual(
                call_proxy(client, "cb_usage", {"since": after_latest})["dispatches"], 0
            )
            self.assertEqual(
                call_proxy(client, "cb_usage", {"until": after_latest})["dispatches"], 2
            )

            uses_plus8 = to_plus8(earliest)
            self.assertTrue(uses_plus8.endswith("+08:00"))
            self.assertEqual(
                call_proxy(client, "cb_usage", {"since": uses_plus8})["dispatches"], 2
            )
            self.assertEqual(
                call_proxy(client, "cb_usage", {"until": uses_plus8})["dispatches"], 0
            )

            report = call_proxy(client, "cb_usage_report", {})
            self.assertTrue(report["memory_only"])
            self.assertEqual(report["note"], efficiency.USAGE_NOTE)
            self.assertEqual(report["filters"], {})
            self.assertIn("by_session", report)
            self.assertIn("by_workspace", report)
            self.assertIn("usage_snapshots", report["totals"])

            compact = call_proxy(client, "cb_usage_report", {"compact": True})
            self.assertTrue(compact["memory_only"])
            self.assertTrue(compact["compact"])
            self.assertEqual(compact["totals"]["dispatches"], 2)
            turn = compact["totals"]["turn_usage"]
            self.assertEqual(turn["reported_runs"] + turn["runs_without_reported_turn_usage"], 2)
            self.assertNotIn("reports", turn)
            costs = compact["totals"]["cost_snapshots"]
            self.assertIs(costs["is_bill"], False)
            self.assertNotIn("items", costs)
            for forbidden in ("by_session", "by_workspace", "usage_snapshots", "cwds"):
                self.assertNotIn(forbidden, compact)
                self.assertNotIn(forbidden, compact["totals"])

            explicit_false = call_proxy(
                client, "cb_usage_report", {"compact": False}
            )
            self.assertNotIn("compact", explicit_false)
            self.assertIn("by_session", explicit_false)
            self.assertIn("by_workspace", explicit_false)

            window_args = {"since": earliest, "until": after_latest}
            report_window = call_proxy(client, "cb_usage_report", window_args)
            self.assertEqual(report_window["filters"]["since"], earliest)
            self.assertEqual(report_window["filters"]["until"], after_latest)
            self.assertEqual(report_window["totals"]["dispatches"], 2)
            compact_window = call_proxy(
                client, "cb_usage_report", {**window_args, "compact": True}
            )
            self.assertEqual(compact_window["totals"]["dispatches"], 2)

            summary_window = call_proxy(
                client, "cb_task_summary", {"limit": 10, **window_args}
            )
            self.assertEqual(summary_window["total_matched"], 2)
            self.assertEqual(summary_window["returned"], 2)
            self.assertEqual(summary_window["filters"]["since"], earliest)
            self.assertEqual(summary_window["filters"]["until"], after_latest)

            slow, send_err = client.call_tool(
                "cb_send", {"task": "[slow:5] usage-window-running"}
            )
            self.assertFalse(send_err, slow)
            wait_for(
                lambda: client.call_tool(
                    "cb_status", {"run_id": slow["run_id"]}
                )[0].get("state")
                == "running"
            )
            self.assertEqual(call_proxy(client, "cb_usage", {})["dispatches"], 3)
            self.assertEqual(
                call_proxy(
                    client, "cb_usage", {"since": "2000-01-01T00:00:00Z"}
                )["dispatches"],
                2,
            )
            all_summary = call_proxy(client, "cb_task_summary", {"limit": 10})
            self.assertEqual(all_summary["total_matched"], 3)
            windowed_summary = call_proxy(
                client,
                "cb_task_summary",
                {"limit": 10, "since": "2000-01-01T00:00:00Z"},
            )
            self.assertEqual(windowed_summary["total_matched"], 2)
            self.assertNotIn(
                slow["run_id"], [row["run_id"] for row in windowed_summary["tasks"]]
            )
            client.call_tool("cb_cancel", {"run_id": slow["run_id"]})
        finally:
            client.close()


class LedgerUsageWindowTests(unittest.TestCase):
    def test_ledger_window_filters_compact_totals_and_ledger_note(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-usage-roots-") as roots_tmp, \
                tempfile.TemporaryDirectory(prefix="cb-usage-history-") as hist_tmp:
            roots = Path(roots_tmp).resolve()
            project = make_project(roots)
            history = make_history(Path(hist_tmp).resolve())
            store = RunLedger(history)

            seeds = (
                seed_record(
                    "run_a_passed",
                    "sess_a",
                    project,
                    "2026-12-20T10:00:00Z",
                    checks_status="passed",
                    metrics=measured_metrics(100, 40),
                ),
                seed_record(
                    "run_a_failed",
                    "sess_a",
                    project,
                    "2026-12-20T11:00:00Z",
                    checks_status="failed",
                    metrics=measured_metrics(200, 50),
                    usage_snapshot={
                        "used": 111,
                        "size": 1000,
                        "cost": {"amount": 0.5, "currency": "USD"},
                    },
                ),
                seed_record(
                    "run_b_not_run",
                    "sess_b",
                    project,
                    "2026-12-20T12:00:00Z",
                    state="cancelled",
                    checks_status="not_run",
                ),
                seed_record(
                    "run_b_none",
                    "sess_b",
                    project,
                    "2026-12-20T13:00:00Z",
                    checks_status="none",
                    metrics=measured_metrics(50, 50),
                    usage_snapshot={"used": 50},
                ),
                seed_record(
                    "run_c_passed",
                    "sess_c",
                    project,
                    "2026-12-20T09:00:00Z",
                    checks_status="passed",
                    metrics=measured_metrics(30, 10),
                    usage_snapshot={"used": 10},
                ),
            )
            for record in seeds:
                store.upsert(
                    record, finished_ts=utc_epoch(str(record["finished_at"]))
                )
            store.close()

            client = McpClient(
                {
                    "CB_BATON_ROOTS": str(project),
                    "CB_BATON_HISTORY_DIR": str(history),
                }
            )
            try:
                client.initialize()
                usage = call_proxy(client, "cb_usage", {})
                self.assertFalse(usage["memory_only"])
                self.assertTrue(usage["ledger_enabled"])
                self.assertIsNone(usage["ledger_error"])
                self.assertEqual(usage["dispatches"], 5)
                self.assertEqual(usage["ledger_retained"], 5)
                self.assertEqual(usage["retained_runs"], 5)
                self.assertNotIn("仅统计本进程内存", usage["note"])
                self.assertIn("运行历史", usage["note"])
                self.assertIn("仅统计本进程内存中保留的 run", efficiency.USAGE_NOTE)

                report = call_proxy(client, "cb_usage_report", {})
                self.assertFalse(report["memory_only"])
                self.assertNotIn("仅统计本进程内存", report["note"])
                self.assertIn("运行历史", report["note"])
                self.assertEqual(report["filters"], {})
                self.assertEqual(report["totals"]["dispatches"], 5)
                self.assertEqual(len(report["by_session"]), 3)
                self.assertEqual(len(report["by_workspace"]), 1)
                self.assertEqual(
                    report["by_workspace"][0]["cwds"], [str(project)]
                )
                self.assertEqual(len(report["totals"]["usage_snapshots"]), 3)
                workspace_id = report["by_workspace"][0]["workspace_id"]

                # 10:00Z <= finished < 12:00Z expressed with +08:00 offsets.
                window = {
                    "since": "2026-12-20T18:00:00+08:00",
                    "until": "2026-12-20T20:00:00+08:00",
                }
                usage_window = call_proxy(client, "cb_usage", window)
                self.assertEqual(usage_window["dispatches"], 2)
                self.assertEqual(usage_window["state_counts"], {"completed": 2})
                self.assertEqual(len(usage_window["usage_snapshots"]), 1)
                self.assertEqual(
                    usage_window["usage_snapshots"][0]["run_id"], "run_a_failed"
                )
                self.assertEqual(
                    usage_window["filters"]["since"], window["since"]
                )
                self.assertEqual(
                    usage_window["filters"]["until"], window["until"]
                )

                # Right-open boundary: until at an entry's exact time excludes it.
                until_10 = call_proxy(
                    client, "cb_usage", {"until": "2026-12-20T10:00:00Z"}
                )
                self.assertEqual(until_10["dispatches"], 1)
                self.assertEqual(
                    until_10["state_counts"], {"completed": 1}
                )
                since_10_until_11 = call_proxy(
                    client,
                    "cb_usage",
                    {
                        "since": to_plus8("2026-12-20T10:00:00Z"),
                        "until": to_plus8("2026-12-20T11:00:00Z"),
                    },
                )
                self.assertEqual(since_10_until_11["dispatches"], 1)
                self.assertEqual(
                    since_10_until_11["state_counts"], {"completed": 1}
                )
                self.assertEqual(since_10_until_11["usage_snapshots"], [])

                by_session = call_proxy(
                    client,
                    "cb_usage",
                    {"session_id": "sess_a", **window},
                )
                self.assertEqual(by_session["dispatches"], 2)
                self.assertEqual(by_session["filters"]["session_id"], "sess_a")
                by_session_since = call_proxy(
                    client,
                    "cb_usage",
                    {"session_id": "sess_a", "since": "2026-12-20T11:00:00Z"},
                )
                self.assertEqual(by_session_since["dispatches"], 1)
                self.assertEqual(
                    by_session_since["usage_snapshots"][0]["run_id"], "run_a_failed"
                )
                by_workspace = call_proxy(
                    client, "cb_usage", {"workspace_id": workspace_id}
                )
                self.assertEqual(by_workspace["dispatches"], 5)
                self.assertEqual(
                    call_proxy(
                        client, "cb_usage", {"workspace_id": "ws_missing"}
                    )["dispatches"],
                    0,
                )

                report_session = call_proxy(
                    client, "cb_usage_report", {"session_id": "sess_a"}
                )
                self.assertEqual(report_session["totals"]["dispatches"], 2)
                self.assertEqual(len(report_session["by_session"]), 1)
                self.assertEqual(report_session["filters"]["session_id"], "sess_a")
                self.assertNotIn("仅统计本进程内存", report_session["note"])

                report_window = call_proxy(
                    client, "cb_usage_report", {"session_id": "sess_a", **window}
                )
                self.assertEqual(report_window["totals"]["dispatches"], 2)
                self.assertEqual(
                    report_window["filters"]["until"], window["until"]
                )

                compact = call_proxy(
                    client,
                    "cb_usage_report",
                    {"workspace_id": workspace_id, "compact": True},
                )
                self.assertFalse(compact["memory_only"])
                self.assertTrue(compact["compact"])
                self.assertNotIn("仅统计本进程内存", compact["note"])
                self.assertIn("运行历史", compact["note"])
                self.assertEqual(compact["filters"]["workspace_id"], workspace_id)
                totals = compact["totals"]
                self.assertEqual(totals["dispatches"], 5)
                self.assertEqual(totals["checks_passed"], 2)
                self.assertEqual(totals["checks_failed"], 1)
                self.assertEqual(totals["checks_not_run"], 1)
                delivery = totals["delivery_metrics"]
                self.assertEqual(delivery["sample_size"], 4)
                self.assertEqual(delivery["original_chars"], 380)
                self.assertEqual(delivery["mcp_chars"], 150)
                self.assertEqual(delivery["chars_reduced"], 230)
                self.assertEqual(delivery["original_utf8_bytes"], 380)
                self.assertEqual(delivery["mcp_utf8_bytes"], 150)
                self.assertEqual(delivery["utf8_bytes_reduced"], 230)
                self.assertAlmostEqual(
                    delivery["utf8_bytes_reduction_ratio"], 230 / 380, places=6
                )
                self.assertEqual(
                    delivery["status_counts"],
                    {"measured": 4, "original_truncated": 0, "no_comparable_data": 0},
                )
                compact_blob = json.dumps(compact, ensure_ascii=False)
                for forbidden in (
                    "by_session",
                    "by_workspace",
                    "usage_snapshots",
                    "usage_snapshot",
                    "cwds",
                    '"cwd"',
                    str(project),
                ):
                    self.assertNotIn(forbidden, compact_blob)

                compact_session = call_proxy(
                    client,
                    "cb_usage_report",
                    {"session_id": "sess_a", "compact": True},
                )
                self.assertEqual(compact_session["totals"]["dispatches"], 2)
                self.assertEqual(compact_session["totals"]["checks_passed"], 1)
                self.assertEqual(compact_session["totals"]["checks_failed"], 1)
                self.assertEqual(compact_session["totals"]["checks_not_run"], 0)
                self.assertEqual(
                    compact_session["totals"]["delivery_metrics"]["chars_reduced"], 210
                )

                compact_window = call_proxy(
                    client,
                    "cb_usage_report",
                    {"session_id": "sess_a", "since": "2026-12-20T11:00:00Z", "compact": True},
                )
                self.assertEqual(compact_window["totals"]["dispatches"], 1)
                self.assertEqual(compact_window["totals"]["checks_failed"], 1)
                self.assertEqual(compact_window["totals"]["checks_passed"], 0)
                self.assertEqual(
                    compact_window["totals"]["delivery_metrics"]["chars_reduced"], 150
                )

                compact_missing = call_proxy(
                    client,
                    "cb_usage_report",
                    {"workspace_id": "ws_missing", "compact": True},
                )
                self.assertEqual(compact_missing["totals"]["dispatches"], 0)
                self.assertEqual(compact_missing["totals"]["checks_passed"], 0)
                self.assertEqual(compact_missing["totals"]["checks_failed"], 0)
                self.assertEqual(compact_missing["totals"]["checks_not_run"], 0)
                self.assertEqual(
                    compact_missing["totals"]["delivery_metrics"]["sample_size"], 0
                )

                summary = call_proxy(client, "cb_task_summary", {"limit": 10})
                self.assertEqual(summary["total_matched"], 5)
                self.assertEqual(summary["returned"], 5)
                self.assertEqual(
                    [row["run_id"] for row in summary["tasks"]],
                    [
                        "run_b_none",
                        "run_b_not_run",
                        "run_a_failed",
                        "run_a_passed",
                        "run_c_passed",
                    ],
                )
                summary_window = call_proxy(
                    client, "cb_task_summary", {"limit": 10, **window}
                )
                self.assertEqual(summary_window["total_matched"], 2)
                self.assertEqual(
                    [row["run_id"] for row in summary_window["tasks"]],
                    ["run_a_failed", "run_a_passed"],
                )
                summary_boundary = call_proxy(
                    client,
                    "cb_task_summary",
                    {
                        "session_id": "sess_b",
                        "since": "2026-12-20T12:00:00Z",
                        "until": "2026-12-20T13:00:00Z",
                        "limit": 10,
                    },
                )
                self.assertEqual(summary_boundary["total_matched"], 1)
                self.assertEqual(
                    [row["run_id"] for row in summary_boundary["tasks"]],
                    ["run_b_not_run"],
                )
                summary_ws = call_proxy(
                    client,
                    "cb_task_summary",
                    {"workspace_id": workspace_id, "limit": 10},
                )
                self.assertEqual(summary_ws["total_matched"], 5)
                summary_missing = call_proxy(
                    client,
                    "cb_task_summary",
                    {"workspace_id": "ws_missing", "limit": 10},
                )
                self.assertEqual(summary_missing["total_matched"], 0)
            finally:
                client.close()


class InitializationCatalogTests(unittest.TestCase):
    def test_catalog_and_instructions_stay_compact(self) -> None:
        client = McpClient()
        try:
            init = client.initialize()
            self.assertLess(len(init["instructions"]), 1300)
            tools = client.request("tools/list", {})["tools"]
            compact = json.dumps(
                {"tools": tools}, ensure_ascii=False, separators=(",", ":")
            )
            self.assertLess(len(compact), 4200, len(compact))
            names = {tool["name"] for tool in tools}
            for hidden in ("cb_usage", "cb_usage_report", "cb_task_summary"):
                self.assertNotIn(hidden, names)
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
