"""Focused offline tests for the optional SQLite terminal-run ledger."""

from __future__ import annotations

import json
import hashlib
import os
import sqlite3
from contextlib import closing
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for entry in (str(ROOT), str(TESTS_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from cb_baton import ledger  # noqa: E402
from cb_baton.ledger import (  # noqa: E402
    LedgerError,
    MAX_LEDGER_RUNS,
    RunLedger,
    checks_snapshot,
)
from test_mcp_mock import McpClient  # noqa: E402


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
    (project / "README.md").write_text("ledger fixture\n", encoding="utf-8")
    return project


def make_history(parent: Path, name: str = "history") -> Path:
    history = (parent / name).resolve()
    history.mkdir(parents=True, exist_ok=True)
    return history


def base_record(run_id: str, cwd: Path, **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "run_id": run_id,
        "session_id": "sess_" + run_id,
        "workspace_id": "ws_test",
        "cwd": str(cwd),
        "state": "completed",
        "terminal": True,
        "elapsed_ms": 12,
        "result_chars": 10,
        "tool_categories": {"mock": 1},
        "approval_reasons": {},
        "approval_decisions": {},
        "usage_snapshot": None,
    }
    record.update(overrides)
    return record


class LedgerUnitTests(unittest.TestCase):
    def test_roundtrip_generic_json_delivery_metrics_and_no_sensitive_fields(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-ledger-unit-") as tmp:
            base = Path(tmp).resolve()
            project = make_project(base)
            history = make_history(base)
            store = RunLedger(history, max_records=5)
            metrics = {
                "status": "measured",
                "comparable": True,
                "reason": None,
                "original_chars": 100,
                "mcp_chars": 40,
                "chars_reduced": 60,
                "original_utf8_bytes": 180,
                "mcp_utf8_bytes": 70,
                "utf8_bytes_reduced": 110,
                "utf8_bytes_reduction_ratio": 0.611111,
                "chars_reduction_ratio": 0.6,
                "mcp_truncated": True,
                "code_suppressed": False,
                "amount": {
                    "status": "unavailable",
                    "reason": "no_reliable_platform_metering",
                    "amount": None,
                    "currency": None,
                },
                "extra_generic": {"nested": [1, 2.5, True, None]},
            }
            record = base_record(
                "run_1",
                project,
                delivery="in_place",
                delivery_metrics=metrics,
                prompt_text="SECRET_PROMPT",
                final_text="SECRET_FINAL",
                rawInput={"api_key": "SECRET_INPUT"},
                api_key="SECRET_KEY",
                params={"token": "SECRET_PARAM"},
                approval={"target": "SECRET_TARGET"},
            )
            store.upsert(record, finished_ts=100.0)
            rows = store.list_records()
            self.assertEqual(len(rows), 1)
            saved = rows[0]
            self.assertEqual(saved["delivery_metrics"], metrics)
            self.assertEqual(saved["finished_at"], "1970-01-01T00:01:40Z")
            self.assertEqual(saved["summary"]["state"], "completed")
            self.assertEqual(
                set(saved["summary"]),
                {"state", "elapsed_ms", "result_chars", "checks_status", "checks_ok"},
            )
            dumped = json.dumps(saved, ensure_ascii=False)
            for forbidden in (
                "SECRET_PROMPT",
                "SECRET_FINAL",
                "SECRET_INPUT",
                "SECRET_KEY",
                "SECRET_PARAM",
                "SECRET_TARGET",
                "prompt_text",
                "final_text",
                "rawInput",
                "api_key",
            ):
                self.assertNotIn(forbidden, dumped)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(os.stat(store.db_path).st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(os.stat(store.ledger_dir).st_mode), 0o700)

            with self.assertRaises(LedgerError):
                store.upsert(base_record("run_bad_state", project, state="running"))
            with self.assertRaises(LedgerError):
                store.upsert(base_record("run_bad_json", project, extra=object()))

    def test_limit_retention_and_run_id_upsert_dedupe(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-ledger-limit-") as tmp:
            base = Path(tmp).resolve()
            project = make_project(base)
            history = make_history(base)
            store = RunLedger(history, max_records=3)
            for index in range(1, 6):
                store.upsert(
                    base_record(f"run_{index}", project, usage_snapshot={"used": index}),
                    finished_ts=float(index),
                )
            self.assertEqual(
                [row["run_id"] for row in store.list_records()],
                ["run_5", "run_4", "run_3"],
            )
            self.assertEqual(store.count_records(), 3)

            store.upsert(
                base_record("run_4", project, state="failed", usage_snapshot={"used": 40}),
                finished_ts=6.0,
            )
            rows = store.list_records()
            self.assertEqual([row["run_id"] for row in rows], ["run_4", "run_5", "run_3"])
            self.assertEqual(rows[0]["state"], "failed")
            self.assertEqual(rows[0]["usage_snapshot"], {"used": 40})
            self.assertEqual(store.count_records(), 3)

            store.upsert(base_record("run_1", project), finished_ts=7.0)
            self.assertEqual(
                [row["run_id"] for row in store.list_records()],
                ["run_1", "run_4", "run_5"],
            )

    def test_checks_snapshot_never_keeps_commands_or_results(self) -> None:
        class _Run:
            checks = ["SECRET_CHECK_COMMAND", "another"]
            checks_results = [
                {"command": "SECRET_CHECK_COMMAND", "ok": True, "summary": "SECRET_OUTPUT"},
                {"command": "another", "ok": False, "summary": "SECRET_OUTPUT_2"},
            ]

        snapshot = checks_snapshot(_Run())
        self.assertEqual(snapshot["checks_status"], "failed")
        self.assertIs(snapshot["checks_ok"], False)
        self.assertEqual(snapshot["checks_requested"], 2)
        self.assertEqual(snapshot["checks_total"], 2)
        self.assertEqual(snapshot["checks_passed"], 1)
        self.assertEqual(snapshot["checks_failed"], 1)
        self.assertNotIn("SECRET", json.dumps(snapshot, ensure_ascii=False))

        class _Passed:
            checks = ["one"]
            checks_results = [{"ok": True}]

        passed = checks_snapshot(_Passed())
        self.assertEqual(passed["checks_status"], "passed")
        self.assertIs(passed["checks_ok"], True)

        class _None:
            checks: list[str] = []
            checks_results = None

        none = checks_snapshot(_None())
        self.assertEqual(none["checks_status"], "none")
        self.assertIsNone(none["checks_ok"])

        class _NotRun:
            checks = ["one"]
            checks_results = None

        not_run = checks_snapshot(_NotRun())
        self.assertEqual(not_run["checks_status"], "not_run")
        self.assertIsNone(not_run["checks_ok"])
        self.assertEqual(not_run["checks_requested"], 1)

    def test_symlink_and_corrupt_database_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-ledger-link-") as tmp:
            base = Path(tmp).resolve()
            project = make_project(base)
            outside = base / "outside"
            outside.mkdir()
            history = make_history(base)

            try:
                os.symlink(outside, history / ".ledger", target_is_directory=True)
            except OSError:
                self.skipTest("symlink creation unavailable")
            store = RunLedger(history)
            with self.assertRaises(LedgerError):
                store.upsert(base_record("run_link_dir", project), finished_ts=1.0)
            self.assertEqual(list(outside.iterdir()), [])

            safe_history = make_history(base, "safe")
            ledger_dir = safe_history / ".ledger"
            ledger_dir.mkdir(mode=0o700)
            target = outside / "target.sqlite3"
            target.write_bytes(b"DO_NOT_OVERWRITE")
            os.symlink(target, ledger_dir / "runs.sqlite3")
            store2 = RunLedger(safe_history)
            with self.assertRaises(LedgerError):
                store2.upsert(base_record("run_link_file", project), finished_ts=1.0)
            self.assertEqual(target.read_bytes(), b"DO_NOT_OVERWRITE")

            corrupt_history = make_history(base, "corrupt")
            corrupt_dir = corrupt_history / ".ledger"
            corrupt_dir.mkdir(mode=0o700)
            (corrupt_dir / "runs.sqlite3").write_bytes(b"not a sqlite database")
            corrupt_store = RunLedger(corrupt_history)
            with self.assertRaises(LedgerError) as caught:
                corrupt_store.list_records()
            self.assertIn("运行历史", str(caught.exception))


class LedgerIntegrationTests(unittest.TestCase):
    def _dispatch_completed(self, client: McpClient, task: str) -> dict[str, Any]:
        result, err = client.call_tool(
            "cb_dispatch", {"task": task, "wait_timeout_s": 5}
        )
        self.assertFalse(err, result)
        self.assertEqual(result["state"], "completed")
        return result

    def _usage(self, client: McpClient, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        usage, err = client.call_tool(
            "cb_call", {"name": "cb_usage", "arguments": arguments or {}}
        )
        self.assertFalse(err, usage)
        return usage

    def _report(self, client: McpClient) -> dict[str, Any]:
        report, err = client.call_tool(
            "cb_call", {"name": "cb_usage_report", "arguments": {}}
        )
        self.assertFalse(err, report)
        return report

    def _summary(self, client: McpClient, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        summary, err = client.call_tool(
            "cb_call", {"name": "cb_task_summary", "arguments": arguments or {}}
        )
        self.assertFalse(err, summary)
        return summary

    def _list_runs(self, client: McpClient, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        runs, err = client.call_tool("cb_list_runs", arguments or {})
        self.assertFalse(err, runs)
        return runs

    def test_default_disabled_keeps_memory_only_and_writes_no_sqlite(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            result = self._dispatch_completed(client, "[model] ledger-default-off")
            self.assertTrue(result["final_text"])

            usage = self._usage(client)
            self.assertTrue(usage["memory_only"])
            self.assertEqual(usage["dispatches"], 1)
            self.assertNotIn("ledger_enabled", usage)
            self.assertNotIn("ledger_error", usage)

            report = self._report(client)
            self.assertTrue(report["memory_only"])
            self.assertEqual(report["totals"]["dispatches"], 1)
            self.assertNotIn("ledger_enabled", report)

            summary = self._summary(client)
            self.assertTrue(summary["memory_only"])
            self.assertEqual(summary["total_matched"], 1)
            self.assertNotIn("ledger_enabled", summary)

            runs = self._list_runs(client)
            self.assertEqual(len(runs["runs"]), 1)
            self.assertNotIn("ledger_enabled", runs)
            self.assertNotIn("historical", runs["runs"][0])

            health, err = client.call_tool("cb_health", {"probe": False})
            self.assertFalse(err, health)
            self.assertNotIn("ledger", health["history"])
            self.assertNotIn("ledger", health)
            self.assertEqual(list(client.base.rglob("*.sqlite3")), [])
        finally:
            client.close()

    def test_restart_readback_dedupe_checks_and_delivery_metrics(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-ledger-roots-") as root_tmp, \
                tempfile.TemporaryDirectory(prefix="cb-ledger-history-") as hist_tmp:
            project = make_project(Path(root_tmp))
            history = make_history(Path(hist_tmp))
            env = {
                "CB_BATON_ROOTS": str(project),
                "CB_BATON_HISTORY_DIR": str(history),
            }
            canaries = (
                "SECRET_LEDGER_CANARY",
                "sk-LEDGERSECRET",
                "SECRET_DENIED_CANARY",
                "SECRET_CHECKS_CANARY",
                "SECRET_SLOW_CANARY",
                "usage-done",
                "python3 -m unittest discover -s tests",
            )
            client1 = McpClient(env)
            try:
                client1.initialize()
                usage_run = self._dispatch_completed(
                    client1,
                    "[usage] SECRET_LEDGER_CANARY api_key=sk-LEDGERSECRET",
                )
                failed_run, err = client1.call_tool(
                    "cb_dispatch",
                    {"task": "[permission] SECRET_DENIED_CANARY", "wait_timeout_s": 5},
                )
                self.assertFalse(err, failed_run)
                self.assertEqual(failed_run["state"], "failed")

                checks_run, err = client1.call_tool(
                    "cb_dispatch",
                    {
                        "task": "[model] SECRET_CHECKS_CANARY",
                        "checks": ["python3 -m unittest discover -s tests"],
                        "wait_timeout_s": 5,
                    },
                )
                self.assertFalse(err, checks_run)
                self.assertEqual(checks_run["state"], "failed")
                self.assertEqual(checks_run["error"]["code"], "checks_not_authorized")

                slow_run, err = client1.call_tool(
                    "cb_send", {"task": "[slow:0.3] SECRET_SLOW_CANARY"}
                )
                self.assertFalse(err, slow_run)
                wait_for(
                    lambda: client1.call_tool(
                        "cb_status", {"run_id": slow_run["run_id"]}
                    )[0].get("state")
                    == "running"
                )
                cancelled_run, err = client1.call_tool(
                    "cb_cancel", {"run_id": slow_run["run_id"]}
                )
                self.assertFalse(err, cancelled_run)
                self.assertEqual(cancelled_run["state"], "cancelled")

                before_summary = self._summary(client1, {"run_id": usage_run["run_id"]})
                before_metrics = dict(before_summary["tasks"][0]["delivery_metrics"])
                before_usage = self._usage(client1)
                self.assertFalse(before_usage["memory_only"])
                self.assertTrue(before_usage["ledger_enabled"])
                self.assertIsNone(before_usage["ledger_error"])
                self.assertEqual(before_usage["dispatches"], 4)
            finally:
                client1.close()

            db_path = history / ".ledger" / "runs.sqlite3"
            self.assertTrue(db_path.is_file())
            for path in history.rglob("*"):
                if path.is_file():
                    blob = path.read_bytes().decode("utf-8", errors="ignore")
                    for canary in canaries:
                        self.assertNotIn(canary, blob, path)

            with closing(sqlite3.connect(str(db_path))) as conn:
                rows = conn.execute(
                    "SELECT run_id, finished_at, record_json "
                    "FROM run_records ORDER BY finished_ts, rowid"
                ).fetchall()
            self.assertEqual(len(rows), 4)
            records = {run_id: json.loads(raw) for run_id, _at, raw in rows}
            self.assertEqual(
                set(records),
                {
                    usage_run["run_id"],
                    failed_run["run_id"],
                    checks_run["run_id"],
                    slow_run["run_id"],
                },
            )
            for run_id, (_rid, finished_at, raw) in zip(records, rows):
                self.assertTrue(finished_at)
                record = json.loads(raw)
                self.assertEqual(record["run_id"], run_id)
                self.assertTrue(record["finished_at"])
                self.assertIn(record["state"], {"completed", "failed", "cancelled", "timed_out"})
                for field in (
                    "checks_status",
                    "checks_ok",
                    "checks_requested",
                    "checks_total",
                    "checks_passed",
                    "checks_failed",
                    "summary",
                ):
                    self.assertIn(field, record)
                self.assertNotIn("SECRET_", json.dumps(record, ensure_ascii=False))
                self.assertNotIn("final_text", record)
                self.assertNotIn("message_preview", record)

            usage_record = records[usage_run["run_id"]]
            self.assertEqual(usage_record["delivery_metrics"], before_metrics)
            self.assertIn("original_chars", usage_record["delivery_metrics"])
            self.assertEqual(usage_record["checks_status"], "none")
            self.assertIsNone(usage_record["checks_ok"])
            self.assertEqual(usage_record["result_chars"], len("usage-done"))
            checks_record = records[checks_run["run_id"]]
            self.assertEqual(checks_record["checks_status"], "failed")
            self.assertIs(checks_record["checks_ok"], False)
            self.assertEqual(checks_record["checks_requested"], 1)
            self.assertEqual(checks_record["checks_failed"], 1)
            self.assertNotIn("command", json.dumps(checks_record, ensure_ascii=False))
            self.assertEqual(records[slow_run["run_id"]]["checks_status"], "none")

            client2 = McpClient(env)
            try:
                client2.initialize()
                runs = self._list_runs(client2, {"limit": 20})
                self.assertTrue(runs["ledger_enabled"])
                self.assertIsNone(runs["ledger_error"])
                self.assertEqual(runs["ledger_retained"], 4)
                self.assertEqual(runs["max_ledger_runs"], MAX_LEDGER_RUNS)
                self.assertEqual(len(runs["runs"]), 4)
                self.assertEqual(
                    {row["run_id"] for row in runs["runs"]},
                    set(records),
                )
                state_by_id = {row["run_id"]: row["state"] for row in runs["runs"]}
                self.assertEqual(
                    state_by_id,
                    {
                        usage_run["run_id"]: "completed",
                        failed_run["run_id"]: "failed",
                        checks_run["run_id"]: "failed",
                        slow_run["run_id"]: "cancelled",
                    },
                )
                for row in runs["runs"]:
                    self.assertTrue(row["historical"])
                    self.assertEqual(row["source"], "ledger")
                    self.assertTrue(row["finished_at"])
                    self.assertIn("summary", row)
                    self.assertIn("checks_status", row)
                    self.assertNotIn("final_text", row)
                    self.assertNotIn("message_preview", row)
                self.assertNotIn("SECRET_LEDGER_CANARY", json.dumps(runs, ensure_ascii=False))

                usage = self._usage(client2)
                self.assertFalse(usage["memory_only"])
                self.assertTrue(usage["ledger_enabled"])
                self.assertIsNone(usage["ledger_error"])
                self.assertEqual(usage["ledger_retained"], 4)
                self.assertEqual(usage["retained_runs"], 4)
                self.assertEqual(usage["dispatches"], 4)
                self.assertEqual(
                    usage["state_counts"],
                    {"completed": 1, "failed": 2, "cancelled": 1},
                )
                snapshot_by_run = {
                    item["run_id"]: item["snapshot"]
                    for item in usage["usage_snapshots"]
                }
                self.assertEqual(
                    snapshot_by_run[usage_run["run_id"]],
                    {"used": 250, "size": 2000, "cost": {"amount": 0.0025, "currency": "USD"}},
                )
                self.assertNotIn("SECRET_LEDGER_CANARY", json.dumps(usage, ensure_ascii=False))

                filtered = self._usage(client2, {"run_id": usage_run["run_id"]})
                self.assertEqual(filtered["dispatches"], 1)
                self.assertEqual(filtered["result_chars"], len("usage-done"))
                self.assertEqual(filtered["ledger_retained"], 4)
                self.assertEqual(filtered["usage_snapshots"][0]["snapshot"]["used"], 250)

                report = self._report(client2)
                self.assertFalse(report["memory_only"])
                self.assertTrue(report["ledger_enabled"])
                self.assertEqual(report["ledger_retained"], 4)
                self.assertEqual(report["totals"]["dispatches"], 4)
                self.assertEqual(len(report["by_session"]), 4)
                self.assertEqual(len(report["by_workspace"]), 1)
                self.assertEqual(report["by_workspace"][0]["dispatches"], 4)
                self.assertEqual(report["by_workspace"][0]["cwds"], [str(project)])
                self.assertNotIn("SECRET_", json.dumps(report, ensure_ascii=False))

                summary = self._summary(client2, {"limit": 2})
                self.assertFalse(summary["memory_only"])
                self.assertEqual(summary["total_matched"], 4)
                self.assertEqual(summary["returned"], 2)
                self.assertEqual(len(summary["tasks"]), 2)
                for row in summary["tasks"]:
                    for field in (
                        "run_id",
                        "session_id",
                        "workspace_id",
                        "state",
                        "elapsed_ms",
                        "result_chars",
                        "summary",
                        "delivery_metrics",
                        "checks_status",
                    ):
                        self.assertIn(field, row)
                self.assertNotIn("SECRET_", json.dumps(summary, ensure_ascii=False))

                checks_summary = self._summary(
                    client2, {"run_id": checks_run["run_id"]}
                )
                self.assertEqual(checks_summary["total_matched"], 1)
                self.assertEqual(
                    checks_summary["tasks"][0]["checks_status"], "failed"
                )
                self.assertIs(checks_summary["tasks"][0]["checks_ok"], False)
                self.assertNotIn(
                    "SECRET_CHECKS_CANARY", json.dumps(checks_summary, ensure_ascii=False)
                )

                # One new terminal run in this process: memory + ledger overlap
                # must still count each run_id exactly once.
                new_run = self._dispatch_completed(client2, "[model] ledger-second-process")
                usage2 = self._usage(client2)
                self.assertEqual(usage2["dispatches"], 5)
                self.assertEqual(usage2["retained_runs"], 5)
                self.assertEqual(usage2["ledger_retained"], 5)
                self.assertEqual(
                    usage2["state_counts"],
                    {"completed": 2, "failed": 2, "cancelled": 1},
                )
                runs2 = self._list_runs(client2, {"limit": 20})
                ids2 = [row["run_id"] for row in runs2["runs"]]
                self.assertEqual(len(ids2), 5)
                self.assertEqual(len(ids2), len(set(ids2)))
                self.assertEqual(ids2[0], new_run["run_id"])
                self.assertFalse(runs2["runs"][0].get("historical", False))
                self.assertEqual(
                    sum(1 for row in runs2["runs"] if row.get("historical")), 4
                )
                summary2 = self._summary(client2)
                self.assertEqual(summary2["total_matched"], 5)
                report2 = self._report(client2)
                self.assertEqual(report2["totals"]["dispatches"], 5)
            finally:
                client2.close()

    def test_history_is_limited_to_currently_authorized_projects(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-ledger-scope-roots-") as root_tmp, \
                tempfile.TemporaryDirectory(prefix="cb-ledger-scope-hist-") as hist_tmp:
            base = Path(root_tmp).resolve()
            project_a = make_project(base, "project_a")
            project_b = make_project(base, "project_b")
            history = make_history(Path(hist_tmp))

            client_a = McpClient(
                {"CB_BATON_ROOTS": str(project_a), "CB_BATON_HISTORY_DIR": str(history)}
            )
            try:
                client_a.initialize()
                run_a = self._dispatch_completed(client_a, "[model] project-A-canary")
            finally:
                client_a.close()

            client_b = McpClient(
                {"CB_BATON_ROOTS": str(project_b), "CB_BATON_HISTORY_DIR": str(history)}
            )
            try:
                client_b.initialize()
                run_b = self._dispatch_completed(client_b, "[model] project-B-canary")
            finally:
                client_b.close()

            with closing(sqlite3.connect(str(history / ".ledger" / "runs.sqlite3"))) as conn:
                total = conn.execute("SELECT COUNT(*) FROM run_records").fetchone()[0]
            self.assertEqual(total, 2)

            client_only_a = McpClient(
                {"CB_BATON_ROOTS": str(project_a), "CB_BATON_HISTORY_DIR": str(history)}
            )
            try:
                client_only_a.initialize()
                runs = self._list_runs(client_only_a, {"limit": 20})
                self.assertEqual([row["run_id"] for row in runs["runs"]], [run_a["run_id"]])
                self.assertEqual(runs["ledger_retained"], 1)

                usage = self._usage(client_only_a)
                self.assertEqual(usage["dispatches"], 1)
                self.assertEqual(usage["state_counts"], {"completed": 1})
                self.assertEqual(usage["ledger_retained"], 1)
                self.assertEqual(usage["retained_runs"], 1)
                self.assertNotIn(run_b["run_id"], json.dumps(usage, ensure_ascii=False))

                report = self._report(client_only_a)
                self.assertEqual(report["totals"]["dispatches"], 1)
                self.assertEqual(len(report["by_workspace"]), 1)
                self.assertEqual(report["by_workspace"][0]["cwds"], [str(project_a)])
                blob = json.dumps(
                    {"runs": runs, "usage": usage, "report": report},
                    ensure_ascii=False,
                )
                self.assertNotIn("project-B-canary", blob)
                self.assertNotIn(run_b["run_id"], blob)

                summary = self._summary(client_only_a)
                self.assertEqual(summary["total_matched"], 1)
                self.assertEqual(
                    [row["run_id"] for row in summary["tasks"]], [run_a["run_id"]]
                )
                expected_ws = (
                    "ws_"
                    + hashlib.sha256(str(project_a).encode("utf-8")).hexdigest()[:10]
                )
                self.assertEqual(
                    summary["tasks"][0]["workspace_id"],
                    expected_ws,
                )
                health, err = client_only_a.call_tool("cb_health", {"probe": False})
                self.assertFalse(err, health)
                self.assertEqual(health["ledger"]["retained_runs"], 1)
                self.assertEqual(health["history"]["ledger"]["retained_runs"], 1)
                self.assertIsNone(health["ledger"]["error"])
            finally:
                client_only_a.close()

    def test_ledger_failure_does_not_block_dispatch_and_is_diagnosable(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-ledger-fail-roots-") as root_tmp, \
                tempfile.TemporaryDirectory(prefix="cb-ledger-fail-hist-") as hist_tmp, \
                tempfile.TemporaryDirectory(prefix="cb-ledger-fail-out-") as out_tmp:
            project = make_project(Path(root_tmp))
            history = make_history(Path(hist_tmp))
            outside = Path(out_tmp).resolve()
            try:
                os.symlink(outside, history / ".ledger", target_is_directory=True)
            except OSError:
                self.skipTest("symlink creation unavailable")

            client = McpClient(
                {"CB_BATON_ROOTS": str(project), "CB_BATON_HISTORY_DIR": str(history)}
            )
            try:
                client.initialize()
                run = self._dispatch_completed(client, "[model] ledger-failure-still-dispatches")
                self.assertTrue(run["final_text"])
                self.assertEqual(list(outside.iterdir()), [])

                usage = self._usage(client)
                self.assertEqual(usage["dispatches"], 1)
                self.assertTrue(usage["memory_only"])
                self.assertTrue(usage["ledger_enabled"])
                self.assertIn("运行历史", usage["ledger_error"])
                self.assertNotIn("run_1", json.dumps(usage, ensure_ascii=False))

                runs = self._list_runs(client)
                self.assertEqual([row["run_id"] for row in runs["runs"]], [run["run_id"]])
                self.assertIn("运行历史", runs["ledger_error"])

                report = self._report(client)
                self.assertEqual(report["totals"]["dispatches"], 1)
                self.assertIn("运行历史", report["ledger_error"])
                summary = self._summary(client)
                self.assertEqual(summary["total_matched"], 1)
                self.assertIn("运行历史", summary["ledger_error"])

                health, err = client.call_tool("cb_health", {"probe": False})
                self.assertFalse(err, health)
                self.assertIn("运行历史", health["ledger"]["error"])
                self.assertIn("运行历史", health["history"]["ledger"]["error"])
            finally:
                client.close()

    def test_invalid_history_dir_disables_ledger_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-ledger-badcfg-roots-") as root_tmp, \
                tempfile.TemporaryDirectory(prefix="cb-ledger-badcfg-out-") as out_tmp:
            project = make_project(Path(root_tmp))
            outside = Path(out_tmp).resolve()
            history_link = outside / "history-link"
            try:
                os.symlink(outside, history_link, target_is_directory=True)
            except OSError:
                self.skipTest("symlink creation unavailable")
            client = McpClient(
                {"CB_BATON_ROOTS": str(project), "CB_BATON_HISTORY_DIR": str(history_link)}
            )
            try:
                client.initialize()
                run = self._dispatch_completed(client, "[model] ledger-invalid-history-dir")
                self.assertTrue(run["final_text"])
                self.assertEqual(list(outside.glob("*.sqlite3")), [])

                usage = self._usage(client)
                self.assertTrue(usage["memory_only"])
                self.assertFalse(usage["ledger_enabled"])
                self.assertIn("符号链接", usage["ledger_error"])
                health, err = client.call_tool("cb_health", {"probe": False})
                self.assertFalse(err, health)
                self.assertFalse(health["ledger"]["enabled"])
                self.assertTrue(health["ledger"]["configured"])
                self.assertIn("符号链接", health["ledger"]["error"])
            finally:
                client.close()

    def test_queued_cancellation_is_persisted(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-ledger-queue-roots-") as root_tmp, \
                tempfile.TemporaryDirectory(prefix="cb-ledger-queue-hist-") as hist_tmp:
            project = make_project(Path(root_tmp))
            history = make_history(Path(hist_tmp))
            env = {
                "CB_BATON_ROOTS": str(project),
                "CB_BATON_HISTORY_DIR": str(history),
            }
            client1 = McpClient(env)
            try:
                client1.initialize()
                parent, err = client1.call_tool(
                    "cb_send", {"task": "[slow:0.4] queued-parent"}
                )
                self.assertFalse(err, parent)
                wait_for(
                    lambda: client1.call_tool(
                        "cb_status", {"run_id": parent["run_id"]}
                    )[0].get("state")
                    == "running"
                )
                queued, err = client1.call_tool(
                    "cb_send",
                    {
                        "task": "[model] queued-child",
                        "session_id": parent["session_id"],
                        "mode": "followup",
                    },
                )
                self.assertFalse(err, queued)
                self.assertTrue(queued.get("queued"))
                stopped, err = client1.call_tool(
                    "cb_cancel", {"run_id": queued["run_id"]}
                )
                self.assertFalse(err, stopped)
                self.assertEqual(stopped["state"], "cancelled")
                finished, err = client1.call_tool(
                    "cb_wait", {"run_id": parent["run_id"], "timeout_s": 5}
                )
                self.assertFalse(err, finished)
                self.assertEqual(finished["ended"][0]["state"], "completed")
            finally:
                client1.close()

            client2 = McpClient(env)
            try:
                client2.initialize()
                usage = self._usage(client2)
                self.assertEqual(usage["dispatches"], 2)
                self.assertEqual(usage["state_counts"], {"completed": 1, "cancelled": 1})
                summary = self._summary(client2, {"limit": 10})
                states = {row["run_id"]: row["state"] for row in summary["tasks"]}
                self.assertEqual(
                    states,
                    {parent["run_id"]: "completed", queued["run_id"]: "cancelled"},
                )
            finally:
                client2.close()


if __name__ == "__main__":
    unittest.main()
