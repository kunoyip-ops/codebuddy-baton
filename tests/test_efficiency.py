"""Offline tests for dispatch-efficiency features.

Uses only the local mock ACP backend (no real CLI, network or external
configuration).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for entry in (str(ROOT), str(TESTS_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from cb_baton import efficiency  # noqa: E402
from cb_baton.config import load_config  # noqa: E402
from cb_baton.errors import BatonError  # noqa: E402
from cb_baton.manager import BatonManager  # noqa: E402
from test_features import wait_for  # noqa: E402
from test_mcp_mock import EXPECTED_TOOLS, McpClient  # noqa: E402


class EfficiencyHelperTests(unittest.TestCase):
    def test_delivery_and_expected_cwd_validation_exact_path_matching(self) -> None:
        self.assertIsNone(efficiency.normalize_delivery(None))
        self.assertEqual(efficiency.normalize_delivery("in_place"), "in_place")
        for bad in ("inplace", "", "remote", 123, True):
            with self.assertRaises(BatonError) as caught:
                efficiency.normalize_delivery(bad)
            self.assertEqual(caught.exception.code, "invalid_params")

        with tempfile.TemporaryDirectory(prefix="cb-eff-path-") as tmp:
            base = Path(tmp).resolve()
            project = base / "project"
            sub = project / "sub"
            other = base / "other"
            for path in (project, sub, other):
                path.mkdir()
            link = base / "project-link"
            linked = True
            try:
                os.symlink(project, link)
            except OSError:
                linked = False

            normalized = efficiency.expected_cwd_key(str(project) + os.sep + ".")
            self.assertEqual(normalized, efficiency.path_match_key(project.resolve()))
            if linked:
                self.assertEqual(
                    efficiency.expected_cwd_key(str(link)),
                    efficiency.path_match_key(project.resolve()),
                )
            self.assertNotEqual(
                efficiency.expected_cwd_key(str(sub)),
                efficiency.path_match_key(project.resolve()),
            )
            efficiency.assert_expected_cwd(normalized, str(project))
            if linked:
                efficiency.assert_expected_cwd(normalized, str(link.resolve()))
            with self.assertRaises(BatonError) as mismatch:
                efficiency.assert_expected_cwd(normalized, str(sub))
            self.assertEqual(mismatch.exception.code, "expected_cwd_mismatch")
            # Parent/child paths are never treated as equal.
            with self.assertRaises(BatonError) as child_mismatch:
                efficiency.assert_expected_cwd(
                    efficiency.expected_cwd_key(str(sub)), str(project)
                )
            self.assertEqual(child_mismatch.exception.code, "expected_cwd_mismatch")

            for relative in ("relative/dir", "", "   ", 123, True, "bad\x00path"):
                with self.assertRaises(BatonError) as bad_abs:
                    efficiency.expected_cwd_key(relative)
                self.assertEqual(bad_abs.exception.code, "expected_cwd_invalid")
            missing = project / "missing"
            with self.assertRaises(BatonError) as missing_err:
                efficiency.expected_cwd_key(str(missing))
            self.assertEqual(missing_err.exception.code, "expected_cwd_not_directory")
            self.assertFalse(missing.exists())
            with self.assertRaises(BatonError) as file_err:
                efficiency.expected_cwd_key(str(project / "README.md"))
            self.assertEqual(file_err.exception.code, "expected_cwd_not_directory")

    def test_task_key_approval_streak_and_change_evidence_helpers(self) -> None:
        self.assertEqual(efficiency.task_key("  a \n\t b  "), "a b")
        streaks: dict[str, int] = {}
        first, reminder = efficiency.note_approval_outcome(
            streaks, "/tmp/proj", "failed", "approval_required"
        )
        self.assertEqual((first, reminder), (1, None))
        second, reminder = efficiency.note_approval_outcome(
            streaks, "/tmp/proj", "failed", "approval_required"
        )
        self.assertEqual(second, 2)
        self.assertIn("连续 2 次", reminder or "")
        third, reminder = efficiency.note_approval_outcome(
            streaks, "/tmp/proj", "failed", "checks_not_authorized"
        )
        self.assertEqual(third, 3)
        self.assertIn("连续 3 次", reminder or "")
        reset, reminder = efficiency.note_approval_outcome(
            streaks, "/tmp/proj", "completed", None
        )
        self.assertEqual((reset, reminder), (0, None))
        other, reminder = efficiency.note_approval_outcome(
            streaks, "/tmp/proj/sub", "failed", "approval_required"
        )
        self.assertEqual((other, reminder), (1, None))

        class _Approval:
            def __init__(self, decision: str, reason: str = "") -> None:
                self.decision = decision
                self.reason = reason

        class _CancelledRun:
            def __init__(self, approvals: list[Any]) -> None:
                self.approvals = approvals

        cancel_streaks: dict[str, int] = {}
        reject_run = _CancelledRun([_Approval("reject", "details_incomplete")])
        self.assertTrue(efficiency.has_definite_approval_rejection(reject_run))
        first_cancel, reminder = efficiency.note_approval_outcome(
            cancel_streaks,
            "/tmp/proj-cancel",
            "cancelled",
            "cancelled",
            run=reject_run,
        )
        self.assertEqual((first_cancel, reminder), (1, None))
        second_cancel, reminder = efficiency.note_approval_outcome(
            cancel_streaks,
            "/tmp/proj-cancel",
            "cancelled",
            "cancelled",
            run=reject_run,
        )
        self.assertEqual(second_cancel, 2)
        self.assertIn("连续 2 次", reminder or "")
        self.assertTrue(
            efficiency.has_definite_approval_rejection(
                _CancelledRun([{"decision": "reject", "reason": "details_incomplete"}])
            )
        )
        # A plain cancellation or a non-reject approval decision is not an
        # approval failure and resets the streak.
        self.assertFalse(efficiency.has_definite_approval_rejection(_CancelledRun([])))
        for decision in ("cancelled", "allow_once", "auto_allow_once", "reject_always_bad"):
            non_reject_run = _CancelledRun([_Approval(decision, "dialog_timeout")])
            self.assertFalse(
                efficiency.has_definite_approval_rejection(non_reject_run), decision
            )
            value, reminder = efficiency.note_approval_outcome(
                cancel_streaks,
                "/tmp/proj-cancel",
                "cancelled",
                "cancelled",
                run=non_reject_run,
            )
            self.assertEqual((value, reminder), (0, None), decision)
        value, reminder = efficiency.note_approval_outcome(
            cancel_streaks, "/tmp/proj-cancel", "cancelled", "cancelled"
        )
        self.assertEqual((value, reminder), (0, None))

        class _Run:
            state = "completed"
            tool_calls = {
                "a": {"kind": "edit", "name": "apply_patch"},
                "b": {"kind": "other", "name": "mock_tool"},
            }

        evidence = efficiency.change_evidence(_Run())
        self.assertEqual(evidence["status"], "detected")
        self.assertIn("edit", evidence["change_tools"])

        class _NoToolRun:
            state = "completed"
            tool_calls = {"a": {"kind": "other", "name": "mock_tool"}}

        none = efficiency.change_evidence(_NoToolRun())
        self.assertEqual(none["status"], "none")
        self.assertIn("无变更证据", none["notice"])

    def test_mcp_sanitizer_limits_code_and_progress_but_preserves_qa_checks_errors(self) -> None:
        code = "```python\n" + "print('SECRET_CODE_TOKEN')\n" * 60 + "```"
        question = {
            "question": "Q" * 3500,
            "options": [{"id": "a", "label": "方案 A"}],
            "allow_free_text": True,
            "id": "q_123",
            "round": 1,
        }
        checks = [
            {"command": "python -m unittest", "ok": True, "reason": "E" * 5000}
        ]
        error = {"code": "checks_failed", "message": "M" * 5000}
        approval = {
            "decision": "allow_once",
            "reason": "user_allowed_once",
            "target": "T" * 5000,
            "title": "Title",
        }
        payload = {
            "ok": True,
            "run_id": "run_demo",
            "state": "completed",
            "final_text": "HEAD\n" + code + "\nTAIL",
            "question": question,
            "checks": checks,
            "checks_ok": True,
            "error": error,
            "approval": approval,
            "tool_calls": [{"title": "t" * 5000}],
        }
        out = efficiency.sanitize_mcp_payload(payload)
        self.assertEqual(out["question"], question)
        self.assertEqual(out["checks"], checks)
        self.assertEqual(out["error"], error)
        self.assertEqual(out["approval"], approval)
        self.assertEqual(out["tool_calls"], payload["tool_calls"])
        self.assertNotIn("SECRET_CODE_TOKEN", out["final_text"])
        self.assertIn("已抑制完整代码块", out["final_text"])
        self.assertIn("HEAD", out["final_text"])
        self.assertIn("TAIL", out["final_text"])
        self.assertIs(out["code_suppressed"], True)
        self.assertLessEqual(len(out["final_text"]), efficiency.MCP_FINAL_TEXT_LIMIT)
        # The original payload object is not mutated.
        self.assertIn("SECRET_CODE_TOKEN", payload["final_text"])

        plain = efficiency.sanitize_mcp_payload(
            {
                "ok": True,
                "run_id": "run_long",
                "state": "completed",
                "final_text": "HEAD-" + "X" * 5000 + "-TAIL",
            }
        )
        self.assertLessEqual(len(plain["final_text"]), efficiency.MCP_FINAL_TEXT_LIMIT)
        self.assertIs(plain["truncated"], True)
        self.assertTrue(plain["final_text"].startswith("HEAD-"))
        self.assertTrue(plain["final_text"].endswith("-TAIL"))

        streaming = efficiency.sanitize_mcp_payload(
            {
                "ok": True,
                "run_id": "run_stream",
                "state": "running",
                "progress_text": "STREAM_HEAD " + "P" * 3000 + " STREAM_TAIL",
            }
        )
        self.assertLessEqual(
            len(streaming["progress_text"]), efficiency.MCP_PROGRESS_TEXT_LIMIT
        )
        self.assertIs(streaming["truncated"], True)

        # Failed/cancelled/needs_input text is length-limited but not mistaken for code.
        failed = efficiency.sanitize_mcp_payload(
            {
                "ok": True,
                "state": "failed",
                "final_text": code,
                "error": {"code": "approval_required", "message": "denied"},
            }
        )
        self.assertIn("SECRET_CODE_TOKEN", failed["final_text"])
        self.assertEqual(failed["error"], {"code": "approval_required", "message": "denied"})

        # Short fenced blocks (e.g. the mocked baton-question compatibility fixture)
        # are preserved.
        short_block = '```baton-question\n{"question":"请选择方案？"}\n```'
        short = efficiency.sanitize_mcp_payload(
            {"ok": True, "state": "completed", "final_text": short_block}
        )
        self.assertEqual(short["final_text"], short_block)
        self.assertNotIn("code_suppressed", short)

        # Error payloads are returned byte-for-byte untouched.
        err_payload = {
            "ok": False,
            "error": {"code": "invalid_params", "message": "X" * 5000 + code},
        }
        self.assertEqual(efficiency.sanitize_mcp_payload(err_payload), err_payload)

        # Long unfenced source-like output is also suppressed.
        source = "\n".join(
            f"def function_{index}():\n    return {index}" for index in range(80)
        )
        source_out = efficiency.sanitize_mcp_payload(
            {"ok": True, "state": "completed", "final_text": source}
        )
        self.assertNotIn("def function_0", source_out["final_text"])
        self.assertIn("已抑制完整代码", source_out["final_text"])

        # Indented prose/Markdown is not mistaken for unfenced code.
        prose = "\n".join(
            "    - 说明项：这里只是较长的普通文本内容，不包含任何源代码。" for _ in range(20)
        )
        prose_out = efficiency.sanitize_mcp_payload(
            {"ok": True, "state": "completed", "final_text": prose}
        )
        self.assertEqual(prose_out["final_text"], prose)
        self.assertNotIn("code_suppressed", prose_out)

    def test_aggregate_records_keeps_latest_snapshots_per_run_and_currencies_separate(self) -> None:
        records = [
            {
                "run_id": "r1",
                "session_id": "s1",
                "workspace_id": "w1",
                "cwd": "/tmp/proj",
                "state": "completed",
                "terminal": True,
                "elapsed_ms": 100,
                "result_chars": 10,
                "tool_categories": {"edit": 1},
                "approval_reasons": {"user_allowed_once": 1},
                "approval_decisions": {"allow_once": 1},
                "usage_snapshot": {
                    "used": 250,
                    "size": 2000,
                    "cost": {"amount": 0.0025, "currency": "USD"},
                },
                "change_evidence": {"status": "detected"},
            },
            {
                "run_id": "r2",
                "session_id": "s2",
                "workspace_id": "w2",
                "cwd": "/tmp/other",
                "state": "cancelled",
                "terminal": True,
                "elapsed_ms": 50,
                "result_chars": 5,
                "tool_categories": {"execute": 2},
                "approval_reasons": {"mode_reject": 1},
                "approval_decisions": {"reject": 1},
                "usage_snapshot": {
                    "used": 100,
                    "size": 1000,
                    "cost": {"amount": 0.004, "currency": "EUR"},
                },
                "change_evidence": {"status": "none"},
            },
        ]
        agg = efficiency.aggregate_records(records)
        self.assertEqual(agg["dispatches"], 2)
        self.assertEqual(agg["state_counts"], {"cancelled": 1, "completed": 1})
        self.assertEqual(agg["result_chars"], 15)
        self.assertEqual(agg["duration_by_state"]["completed"], {"runs": 1, "total_ms": 100, "avg_ms": 100})
        self.assertEqual(agg["duration_by_state"]["cancelled"], {"runs": 1, "total_ms": 50, "avg_ms": 50})
        self.assertEqual(agg["tool_categories"], {"edit": 1, "execute": 2})
        self.assertEqual(agg["approval_reasons"], {"mode_reject": 1, "user_allowed_once": 1})
        self.assertEqual(len(agg["usage_snapshots"]), 2)
        self.assertEqual(agg["usage_snapshots"][0]["snapshot"]["used"], 250)
        self.assertEqual(agg["usage_snapshots"][1]["snapshot"]["used"], 100)
        self.assertNotIn("350", json.dumps(agg))
        self.assertEqual(agg["cost_currencies"], ["EUR", "USD"])
        self.assertEqual(agg["cost_by_currency"]["USD"], {"amount": 0.0025, "snapshots": 1})
        self.assertEqual(agg["cost_by_currency"]["EUR"], {"amount": 0.004, "snapshots": 1})
        self.assertEqual(agg["no_change_evidence_runs"], 1)
        serialized = json.dumps(agg, ensure_ascii=False).lower()
        for forbidden in ("savings", "saved_ratio", "saving_ratio", "total_used", "total_context"):
            self.assertNotIn(forbidden, serialized)


class EfficiencyMcpTests(unittest.TestCase):
    def test_catalog_stays_compact_and_proxy_whitelist_includes_usage_tools(self) -> None:
        client = McpClient()
        try:
            init = client.initialize()
            instructions = init["instructions"]
            for key_point in (
                "cb_list_models",
                "cb_dispatch",
                "delivery=in_place",
                "expected_cwd",
                "fail closed",
                "cb_usage_report",
                "final_text<=3000",
                "不累计上下文快照",
            ):
                self.assertIn(key_point, instructions)
            self.assertLess(len(instructions), 1300)
            tools = client.request("tools/list", {})["tools"]
            names = {tool["name"] for tool in tools}
            self.assertEqual(names, EXPECTED_TOOLS)
            compact = json.dumps({"tools": tools}, ensure_ascii=False, separators=(",", ":"))
            self.assertLess(len(compact), 4200, len(compact))
            for hidden in ("cb_usage", "cb_usage_report", "cb_task_summary"):
                self.assertNotIn(hidden, names)
                payload, is_error = client.call_tool(
                    "cb_call", {"name": hidden, "arguments": {}}
                )
                self.assertFalse(is_error, (hidden, payload))
                self.assertTrue(payload["ok"], payload)
                self.assertTrue(payload["memory_only"])
                direct, direct_err = client.call_tool(hidden, {})
                self.assertFalse(direct_err, (hidden, direct))
                self.assertTrue(direct["memory_only"])
            bad, is_err = client.call_tool("cb_call", {"name": "nope", "arguments": {}})
            self.assertTrue(is_err, bad)
            self.assertEqual(bad["error"]["code"], "unknown_tool")
            for allowed in (
                "cb_usage",
                "cb_usage_report",
                "cb_task_summary",
                "cb_list_runs",
                "inputSchema",
            ):
                self.assertIn(allowed, bad["error"]["message"])
        finally:
            client.close()

    def test_in_place_delivery_prompt_default_and_readback(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            task = "[echo-prompt] in-place task"
            placed, err = client.call_tool(
                "cb_dispatch",
                {
                    "task": task,
                    "delivery": "in_place",
                    "expected_cwd": str(client.project) + os.sep + ".",
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(err, placed)
            self.assertEqual(placed["state"], "completed")
            self.assertEqual(placed["delivery"], "in_place")
            self.assertIn("就地交付", placed["final_text"])
            self.assertIn("只回复三部分", placed["final_text"])
            self.assertIn("不要回传完整源码", placed["final_text"])
            self.assertIn("不要自动重试", placed["final_text"])
            self.assertIn("工具审批被拒绝", placed["final_text"])
            # The stored user message remains the original task, without the
            # appended delivery instructions.
            read, read_err = client.call_tool(
                "cb_read_session", {"session_id": placed["session_id"]}
            )
            self.assertFalse(read_err, read)
            user_messages = [
                item["text"] for item in read["messages"] if item["role"] == "user"
            ]
            self.assertEqual(user_messages[0], task)

            defaulted, err2 = client.call_tool(
                "cb_dispatch", {"task": "[echo-prompt] default task", "wait_timeout_s": 5}
            )
            self.assertFalse(err2, defaulted)
            self.assertEqual(defaulted["state"], "completed")
            self.assertNotIn("delivery", defaulted)
            self.assertNotIn("就地交付", defaulted["final_text"])

            for bad_delivery in ("remote", 123, True):
                bad, bad_err = client.call_tool(
                    "cb_send", {"task": "bad-delivery", "delivery": bad_delivery}
                )
                self.assertTrue(bad_err, (bad_delivery, bad))
                self.assertEqual(bad["error"]["code"], "invalid_params")
        finally:
            client.close()

    def test_expected_cwd_mismatch_rejects_before_dispatch_and_never_expands_or_creates(self) -> None:
        client = McpClient()
        outside = tempfile.TemporaryDirectory(prefix="cb-eff-outside-")
        try:
            client.initialize()
            project = client.project
            sub = project / "sub"
            sub.mkdir()
            outside_path = Path(outside.name).resolve()

            mismatches = [
                {"task": "[slow:0.5] mismatch-parent", "cwd": str(project), "expected_cwd": str(sub), "delivery": "in_place"},
                {"task": "mismatch-child", "cwd": str(sub), "expected_cwd": str(project)},
                {"task": "mismatch-default", "expected_cwd": str(sub)},
            ]
            for args in mismatches:
                payload, is_error = client.call_tool("cb_send", {**args, "wait_timeout_s": 1})
                self.assertTrue(is_error, (args, payload))
                self.assertEqual(payload["error"]["code"], "expected_cwd_mismatch", (args, payload))
            # No run/session was created by the rejected dispatches.
            health, _ = client.call_tool("cb_health", {"probe": False})
            self.assertEqual(health["active_runs"], 0)
            self.assertEqual(health["active_sessions"], 0)

            # expected_cwd can never widen the whitelist.
            expanded, expanded_err = client.call_tool(
                "cb_send",
                {"task": "outside", "cwd": str(outside_path), "expected_cwd": str(outside_path)},
            )
            self.assertTrue(expanded_err, expanded)
            self.assertEqual(expanded["error"]["code"], "root_not_allowed")

            missing = project / "brand-new-dir"
            missing_expected, missing_err = client.call_tool(
                "cb_send",
                {"task": "missing-expected", "cwd": str(project), "expected_cwd": str(missing)},
            )
            self.assertTrue(missing_err, missing_expected)
            self.assertEqual(missing_expected["error"]["code"], "expected_cwd_not_directory")
            self.assertFalse(missing.exists())

            for bad_expected in ("relative/dir", "", 123):
                bad, bad_err = client.call_tool(
                    "cb_send", {"task": "bad-expected", "expected_cwd": bad_expected}
                )
                self.assertTrue(bad_err, (bad_expected, bad))
                self.assertEqual(bad["error"]["code"], "expected_cwd_invalid")

            # Matching expected_cwd works through a symlink to the same real dir.
            link = project / "link-to-project"
            try:
                os.symlink(project, link)
                linked = True
            except OSError:
                linked = False
            good, good_err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "linked-expected",
                    "expected_cwd": str(link) if linked else str(project),
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(good_err, good)
            self.assertEqual(good["state"], "completed")
            self.assertEqual(good["cwd"], str(project))

            # workspace_id uses the same normalized exact match before any reuse/create.
            workspaces, _ = client.call_tool("cb_list_workspaces", {})
            ws_id = workspaces["workspaces"][0]["workspace_id"]
            ws_bad, ws_bad_err = client.call_tool(
                "cb_send",
                {"task": "ws-bad-expected", "workspace_id": ws_id, "expected_cwd": str(sub)},
            )
            self.assertTrue(ws_bad_err, ws_bad)
            self.assertEqual(ws_bad["error"]["code"], "expected_cwd_mismatch")
            ws_good, ws_good_err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "ws-good-expected",
                    "workspace_id": ws_id,
                    "expected_cwd": str(project),
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(ws_good_err, ws_good)
            self.assertEqual(ws_good["state"], "completed")

            # session_id continuation validates expected_cwd against the stored cwd.
            base, base_err = client.call_tool(
                "cb_dispatch", {"task": "session-base", "wait_timeout_s": 5}
            )
            self.assertFalse(base_err, base)
            cont_bad, cont_bad_err = client.call_tool(
                "cb_send",
                {
                    "task": "session-continue-bad",
                    "session_id": base["session_id"],
                    "expected_cwd": str(sub),
                },
            )
            self.assertTrue(cont_bad_err, cont_bad)
            self.assertEqual(cont_bad["error"]["code"], "expected_cwd_mismatch")
            cont_ok, cont_ok_err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "session-continue-ok",
                    "session_id": base["session_id"],
                    "expected_cwd": str(project),
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(cont_ok_err, cont_ok)
            self.assertEqual(cont_ok["state"], "completed")
        finally:
            outside.cleanup()
            client.close()

    def test_workspace_name_with_expected_cwd_never_creates_a_directory(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-eff-root-") as root_dir, tempfile.TemporaryDirectory(
            prefix="cb-eff-home-"
        ) as home_dir:
            root = str(Path(root_dir).resolve())
            home = Path(home_dir).resolve()
            real = home / "real"
            real.mkdir()
            config = load_config(
                {
                    "CB_BATON_BACKEND": "mock",
                    "CB_BATON_ROOTS": root,
                    "CB_BATON_WORKSPACE_HOME": str(home),
                }
            )
            self.assertFalse(config.errors, config.errors)
            manager = BatonManager(config)
            try:
                ghost = home / "ghost"
                with self.assertRaises(BatonError) as caught:
                    manager.dispatch(
                        task="ghost-task",
                        workspace_name="ghost",
                        expected_cwd=str(ghost),
                        wait_timeout_s=2,
                    )
                self.assertEqual(caught.exception.code, "expected_cwd_not_directory")
                self.assertFalse(ghost.exists())

                with self.assertRaises(BatonError) as caught2:
                    manager.dispatch(
                        task="ghost2-task",
                        workspace_name="ghost2",
                        expected_cwd=str(real),
                        wait_timeout_s=2,
                    )
                self.assertEqual(caught2.exception.code, "workspace_not_found")
                self.assertFalse((home / "ghost2").exists())

                ok = manager.dispatch(
                    task="real-workspace-task",
                    workspace_name="real",
                    expected_cwd=str(real),
                    wait_timeout_s=5,
                )
                self.assertEqual(ok["state"], "completed")
                self.assertEqual(ok["cwd"], str(real))
            finally:
                manager.shutdown()

    def test_duplicate_active_and_queued_tasks_are_rejected_and_retry_after_done(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            project = client.project
            other = project / "other"
            other.mkdir()
            task = "[slow:0.6] duplicate-active"
            active, err = client.call_tool("cb_send", {"task": task})
            self.assertFalse(err, active)

            duplicate, dup_err = client.call_tool(
                "cb_dispatch", {"task": "  [slow:0.6]   duplicate-active  ", "wait_timeout_s": 2}
            )
            self.assertTrue(dup_err, duplicate)
            self.assertEqual(duplicate["error"]["code"], "duplicate_task")
            self.assertIn(active["run_id"], duplicate["error"]["message"])
            self.assertIn("running", duplicate["error"]["message"])

            # Same task in a different project directory is not a duplicate.
            diff_dir, diff_err = client.call_tool(
                "cb_dispatch",
                {"task": task, "cwd": str(other), "wait_timeout_s": 5},
            )
            self.assertFalse(diff_err, diff_dir)
            self.assertEqual(diff_dir["state"], "completed")
            canceled, cancel_err = client.call_tool("cb_cancel", {"run_id": active["run_id"]})
            self.assertFalse(cancel_err, canceled)

            # Queued duplicates are rejected too, referencing the queued run.
            slow, err = client.call_tool("cb_send", {"task": "[slow:0.8] queue-active"})
            self.assertFalse(err, slow)
            sid = slow["session_id"]
            queued, q_err = client.call_tool(
                "cb_send",
                {"task": "queued-task-B", "session_id": sid, "mode": "followup"},
            )
            self.assertFalse(q_err, queued)
            self.assertTrue(queued.get("queued"), queued)
            for args in (
                {"task": "queued-task-B", "session_id": sid, "mode": "followup"},
                {"task": "queued-task-B", "cwd": str(project)},
            ):
                dup_q, dup_q_err = client.call_tool("cb_send", args)
                self.assertTrue(dup_q_err, (args, dup_q))
                self.assertEqual(dup_q["error"]["code"], "duplicate_task")
                self.assertIn(queued["run_id"], dup_q["error"]["message"])
                self.assertIn("queued", dup_q["error"]["message"])
            dup_active, dup_active_err = client.call_tool(
                "cb_send",
                {"task": "[slow:0.8] queue-active", "session_id": sid, "mode": "followup"},
            )
            self.assertTrue(dup_active_err, dup_active)
            self.assertEqual(dup_active["error"]["code"], "duplicate_task")
            self.assertIn(slow["run_id"], dup_active["error"]["message"])
            client.call_tool("cb_cancel", {"session_id": sid})

            # A finished task may be dispatched again.
            for _ in range(2):
                done, done_err = client.call_tool(
                    "cb_dispatch", {"task": "repeat-after-done", "wait_timeout_s": 5}
                )
                self.assertFalse(done_err, done)
                self.assertEqual(done["state"], "completed")
        finally:
            client.close()

    def test_approval_failure_streak_reminder_and_change_evidence_notice(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            first, first_err = client.call_tool(
                "cb_dispatch", {"task": "[permission] first-denied", "wait_timeout_s": 5}
            )
            self.assertFalse(first_err, first)
            self.assertEqual(first["state"], "failed")
            self.assertEqual(first["error"]["code"], "approval_required")
            self.assertNotIn("approval_reminder", first)

            second, second_err = client.call_tool(
                "cb_dispatch", {"task": "[permission] second-denied", "wait_timeout_s": 5}
            )
            self.assertFalse(second_err, second)
            self.assertEqual(second["state"], "failed")
            self.assertEqual(second["error"]["code"], "approval_required")
            self.assertEqual(second["approval_failure_streak"], 2)
            self.assertIn("连续 2 次", second["approval_reminder"])
            self.assertIn("不会自动授权", second["approval_reminder"])

            edited, edited_err = client.call_tool(
                "cb_dispatch", {"task": "[tool-write] edit something", "wait_timeout_s": 5}
            )
            self.assertFalse(edited_err, edited)
            self.assertEqual(edited["state"], "completed")
            self.assertEqual(edited["change_evidence"]["status"], "detected")
            self.assertIn("edit", edited["change_evidence"]["change_tools"])
            self.assertNotIn("approval_reminder", edited)

            third, third_err = client.call_tool(
                "cb_dispatch", {"task": "[permission] third-denied", "wait_timeout_s": 5}
            )
            self.assertFalse(third_err, third)
            self.assertEqual(third["state"], "failed")
            self.assertIsNone(third.get("approval_failure_streak"))
            self.assertNotIn("approval_reminder", third)

            plain, plain_err = client.call_tool(
                "cb_dispatch", {"task": "plain-no-tools", "wait_timeout_s": 5}
            )
            self.assertFalse(plain_err, plain)
            self.assertEqual(plain["change_evidence"]["status"], "none")
            self.assertIn("无变更证据", plain["change_evidence"]["notice"])
        finally:
            client.close()

    def test_cancelled_with_approval_reject_counts_but_plain_cancel_does_not(self) -> None:
        # Native mode + missing tool details fails closed with decision=reject
        # before any dialog; the mock CLI then ends with stopReason=cancelled,
        # reproducing real-CLI cancelled runs that still carry reject evidence.
        client = McpClient({"CB_BATON_APPROVAL": "native"})
        try:
            client.initialize()
            first, first_err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "[permission-missing] [permission-stop-cancelled] reject-cancel-a",
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(first_err, first)
            self.assertEqual(first["state"], "cancelled")
            self.assertEqual(first["stop_reason"], "cancelled")
            self.assertEqual(first["error"]["code"], "cancelled")
            self.assertEqual(first["approval"]["decision"], "reject")
            self.assertEqual(first["approval"]["reason"], "details_missing")
            self.assertNotIn("approval_reminder", first)
            self.assertIsNone(first.get("approval_failure_streak"))

            second, second_err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "[permission-missing] [permission-stop-cancelled] reject-cancel-b",
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(second_err, second)
            self.assertEqual(second["state"], "cancelled")
            self.assertEqual(second["approval"]["decision"], "reject")
            self.assertEqual(second["approval_failure_streak"], 2)
            self.assertIn("连续 2 次", second["approval_reminder"])

            # A plain user cancellation has no reject evidence and must not be
            # misclassified as an approval failure.
            slow, slow_err = client.call_tool("cb_send", {"task": "[slow:0.8] plain-cancel"})
            self.assertFalse(slow_err, slow)
            wait_for(
                lambda: client.call_tool("cb_status", {"run_id": slow["run_id"]})[0]["state"]
                == "running"
            )
            plain, plain_err = client.call_tool("cb_cancel", {"run_id": slow["run_id"]})
            self.assertFalse(plain_err, plain)
            self.assertEqual(plain["state"], "cancelled")
            self.assertNotIn("approval", plain)
            self.assertNotIn("approval_reminder", plain)
            self.assertIsNone(plain.get("approval_failure_streak"))

            # The cancelled-reject run after the plain cancellation starts a
            # new streak at 1, so no reminder is emitted yet.
            third, third_err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "[permission-missing] [permission-stop-cancelled] reject-cancel-c",
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(third_err, third)
            self.assertEqual(third["state"], "cancelled")
            self.assertEqual(third["approval"]["decision"], "reject")
            self.assertNotIn("approval_reminder", third)
            self.assertIsNone(third.get("approval_failure_streak"))
        finally:
            client.close()

    def test_usage_stats_snapshots_filters_report_and_task_summary(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            usage_run, e1 = client.call_tool(
                "cb_dispatch",
                {
                    "task": "[usage] SECRET_CANARY_USAGE api_key=sk-CANARYSECRET",
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(e1, usage_run)
            self.assertEqual(usage_run["state"], "completed")
            self.assertEqual(usage_run["usage"]["used"], 250)
            self.assertEqual(usage_run["usage"]["size"], 2000)
            self.assertEqual(usage_run["usage"]["cost"]["currency"], "USD")

            eur_run, e2 = client.call_tool(
                "cb_dispatch",
                {"task": "[usage-eur] SECRET_CANARY_EUR", "wait_timeout_s": 5},
            )
            self.assertFalse(e2, eur_run)
            self.assertEqual(eur_run["state"], "completed")
            self.assertEqual(eur_run["usage"]["cost"]["currency"], "EUR")

            edit_run, e3 = client.call_tool(
                "cb_dispatch", {"task": "[tool-write] edit stats", "wait_timeout_s": 5}
            )
            self.assertFalse(e3, edit_run)
            tool_run, e4 = client.call_tool(
                "cb_dispatch", {"task": "[tool] tool stats", "wait_timeout_s": 5}
            )
            self.assertFalse(e4, tool_run)
            denied_run, e5 = client.call_tool(
                "cb_dispatch", {"task": "[permission] stats denied", "wait_timeout_s": 5}
            )
            self.assertFalse(e5, denied_run)
            self.assertEqual(denied_run["state"], "failed")

            slow, e6 = client.call_tool("cb_send", {"task": "[slow:2] stats-cancel"})
            self.assertFalse(e6, slow)
            wait_for(
                lambda: client.call_tool("cb_status", {"run_id": slow["run_id"]})[0]["state"]
                == "running"
            )
            canceled, e7 = client.call_tool("cb_cancel", {"run_id": slow["run_id"]})
            self.assertFalse(e7, canceled)
            self.assertEqual(canceled["state"], "cancelled")

            usage, err = client.call_tool("cb_call", {"name": "cb_usage", "arguments": {}})
            self.assertFalse(err, usage)
            self.assertTrue(usage["memory_only"])
            self.assertEqual(usage["dispatches"], 6)
            self.assertEqual(
                usage["state_counts"],
                {"completed": 4, "cancelled": 1, "failed": 1},
            )
            self.assertEqual(
                usage["tool_categories"],
                {"edit": 1, "execute": 1, "mock_tool": 1},
            )
            self.assertEqual(usage["approval_reasons"], {"mode_reject": 1})
            self.assertEqual(usage["approval_decisions"], {"reject": 1})
            self.assertEqual(usage["duration_by_state"]["completed"]["runs"], 4)
            self.assertEqual(usage["duration_by_state"]["cancelled"]["runs"], 1)
            self.assertEqual(usage["duration_by_state"]["failed"]["runs"], 1)
            self.assertEqual(usage["duration_by_state"]["timed_out"]["runs"], 0)
            self.assertGreaterEqual(usage["duration_by_state"]["cancelled"]["total_ms"], 0)
            self.assertEqual(usage["cost_currencies"], ["EUR", "USD"])
            self.assertEqual(usage["cost_by_currency"]["USD"]["amount"], 0.0025)
            self.assertEqual(usage["cost_by_currency"]["USD"]["snapshots"], 1)
            self.assertEqual(usage["cost_by_currency"]["EUR"]["amount"], 0.004)
            self.assertEqual(usage["cost_by_currency"]["EUR"]["snapshots"], 1)
            # Latest snapshot per run only: 250 (not 100+250), exactly two snapshots.
            self.assertEqual(len(usage["usage_snapshots"]), 2)
            by_run = {item["run_id"]: item["snapshot"] for item in usage["usage_snapshots"]}
            self.assertEqual(
                by_run[usage_run["run_id"]],
                {"used": 250, "size": 2000, "cost": {"amount": 0.0025, "currency": "USD"}},
            )
            for forbidden in (
                "SECRET_CANARY_USAGE",
                "sk-CANARYSECRET",
                "SECRET_CANARY_EUR",
                "usage-done",
                "edit-done",
                "mock permission denied",
            ):
                self.assertNotIn(forbidden, json.dumps(usage, ensure_ascii=False))

            filtered, err_f = client.call_tool(
                "cb_call",
                {"name": "cb_usage", "arguments": {"run_id": usage_run["run_id"]}},
            )
            self.assertFalse(err_f, filtered)
            self.assertEqual(filtered["dispatches"], 1)
            self.assertEqual(filtered["state_counts"], {"completed": 1})
            self.assertEqual(filtered["result_chars"], len("usage-done"))
            self.assertEqual(len(filtered["usage_snapshots"]), 1)
            self.assertEqual(filtered["usage_snapshots"][0]["snapshot"]["used"], 250)
            self.assertEqual(filtered["usage_snapshots"][0]["snapshot"]["size"], 2000)
            self.assertEqual(filtered["cost_currencies"], ["USD"])
            self.assertEqual(filtered["duration_by_state"]["completed"]["runs"], 1)

            by_session, err_s = client.call_tool(
                "cb_call",
                {
                    "name": "cb_usage",
                    "arguments": {"session_id": usage_run["session_id"]},
                },
            )
            self.assertFalse(err_s, by_session)
            self.assertEqual(by_session["dispatches"], 1)
            self.assertEqual(by_session["result_chars"], len("usage-done"))

            report, err_r = client.call_tool(
                "cb_call", {"name": "cb_usage_report", "arguments": {}}
            )
            self.assertFalse(err_r, report)
            self.assertEqual(report["totals"]["dispatches"], 6)
            self.assertEqual(report["totals"]["result_chars"], usage["result_chars"])
            self.assertEqual(len(report["by_session"]), 6)
            self.assertEqual(len(report["by_workspace"]), 1)
            self.assertEqual(report["by_workspace"][0]["dispatches"], 6)
            self.assertEqual(report["by_workspace"][0]["cost_currencies"], ["EUR", "USD"])
            self.assertNotIn("SECRET_CANARY", json.dumps(report, ensure_ascii=False))

            summary, err_t = client.call_tool(
                "cb_call", {"name": "cb_task_summary", "arguments": {"limit": 3}}
            )
            self.assertFalse(err_t, summary)
            self.assertTrue(summary["memory_only"])
            self.assertEqual(summary["total_matched"], 6)
            self.assertEqual(summary["returned"], 3)
            self.assertEqual(len(summary["tasks"]), 3)
            self.assertNotIn("SECRET_CANARY", json.dumps(summary, ensure_ascii=False))
            self.assertNotIn("usage-done", json.dumps(summary, ensure_ascii=False))
            self.assertNotIn("final_text", json.dumps(summary, ensure_ascii=False))
            for row in summary["tasks"]:
                for field in (
                    "run_id",
                    "session_id",
                    "workspace_id",
                    "state",
                    "elapsed_ms",
                    "result_chars",
                    "tool_categories",
                    "approval_reasons",
                    "usage_snapshot",
                ):
                    self.assertIn(field, row)

            one_task, err_one = client.call_tool(
                "cb_call",
                {
                    "name": "cb_task_summary",
                    "arguments": {"run_id": edit_run["run_id"]},
                },
            )
            self.assertFalse(err_one, one_task)
            self.assertEqual(one_task["total_matched"], 1)
            row = one_task["tasks"][0]
            self.assertEqual(row["state"], "completed")
            self.assertEqual(row["result_chars"], len("edit-done"))
            self.assertEqual(row["tool_categories"], {"edit": 1})
            self.assertEqual(row["change_evidence"]["status"], "detected")

            for args, code in (
                ({"limit": 0}, "invalid_params"),
                ({"limit": 101}, "invalid_params"),
                ({"limit": True}, "invalid_params"),
                ({"run_id": "x", "session_id": "y"}, "invalid_params"),
                ({"workspace_id": ""}, "invalid_params"),
            ):
                bad, bad_err = client.call_tool(
                    "cb_call", {"name": "cb_task_summary", "arguments": args}
                )
                self.assertTrue(bad_err, (args, bad))
                self.assertEqual(bad["error"]["code"], code, (args, bad))
        finally:
            client.close()

    def test_result_layer_long_output_streaming_and_interactive_compatibility(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            coded, code_err = client.call_tool(
                "cb_dispatch", {"task": "[long-output]", "wait_timeout_s": 5}
            )
            self.assertFalse(code_err, coded)
            self.assertEqual(coded["state"], "completed")
            self.assertNotIn("SECRET_CODE_LINE_00", coded["final_text"])
            self.assertIn("已抑制完整代码块", coded["final_text"])
            self.assertIn("结束-证据OK", coded["final_text"])
            self.assertIs(coded.get("code_suppressed"), True)
            self.assertLessEqual(len(coded["final_text"]), efficiency.MCP_FINAL_TEXT_LIMIT)

            plain, plain_err = client.call_tool(
                "cb_dispatch", {"task": "[long-output:plain]", "wait_timeout_s": 5}
            )
            self.assertFalse(plain_err, plain)
            self.assertEqual(plain["state"], "completed")
            self.assertIs(plain.get("truncated"), True)
            self.assertLessEqual(len(plain["final_text"]), efficiency.MCP_FINAL_TEXT_LIMIT)
            self.assertTrue(plain["final_text"].startswith("HEAD "))
            self.assertTrue(plain["final_text"].endswith(" TAIL"))

            streamed, stream_err = client.call_tool("cb_send", {"task": "[stream-long]"})
            self.assertFalse(stream_err, streamed)

            def _progress_ready() -> bool:
                status, _ = client.call_tool(
                    "cb_status", {"run_id": streamed["run_id"]}
                )
                return status.get("state") == "running" and bool(status.get("progress_text"))

            wait_for(_progress_ready)
            status, _ = client.call_tool("cb_status", {"run_id": streamed["run_id"]})
            self.assertEqual(status["state"], "running")
            self.assertLessEqual(
                len(status["progress_text"]), efficiency.MCP_PROGRESS_TEXT_LIMIT
            )
            self.assertIs(status.get("truncated"), True)
            self.assertNotIn("P" * 500, status["progress_text"])
            client.call_tool("cb_cancel", {"run_id": streamed["run_id"]})

            # Interactive question payload remains intact after result-layer limiting.
            pending, q_err = client.call_tool(
                "cb_dispatch",
                {"task": "[question] compat", "interactive": True, "wait_timeout_s": 5},
            )
            self.assertFalse(q_err, pending)
            self.assertEqual(pending["state"], "needs_input")
            self.assertEqual(pending["needs_input"], "answer")
            self.assertEqual(pending["question"]["question"], "请选择方案？")
            self.assertEqual([item["id"] for item in pending["question"]["options"]], ["a", "b"])
            self.assertTrue(pending["question"]["id"].startswith("q_"))
            self.assertNotIn("baton-question", pending["final_text"])
            answered, answer_err = client.call_tool(
                "cb_answer", {"run_id": pending["run_id"], "option": "a"}
            )
            self.assertFalse(answer_err, answered)
            done, done_err = client.call_tool(
                "cb_wait", {"run_id": pending["run_id"], "timeout_s": 5}
            )
            self.assertFalse(done_err, done)
            self.assertEqual(done["ended"][0]["state"], "completed")
            self.assertIn("方案 A", done["ended"][0]["final_text"])

            # in_place + interactive still delivers questions and answers.
            combined, combo_err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "[question] combo",
                    "interactive": True,
                    "delivery": "in_place",
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(combo_err, combined)
            self.assertEqual(combined["state"], "needs_input")
            self.assertEqual(combined["delivery"], "in_place")
            self.assertEqual(combined["question"]["question"], "请选择方案？")
            answered2, answer2_err = client.call_tool(
                "cb_answer", {"run_id": combined["run_id"], "text": "采用方案 A"}
            )
            self.assertFalse(answer2_err, answered2)
            done2, done2_err = client.call_tool(
                "cb_wait", {"run_id": combined["run_id"], "timeout_s": 5}
            )
            self.assertFalse(done2_err, done2)
            self.assertEqual(done2["ended"][0]["state"], "completed")

            # BatonError payloads still surface their exact error code/message.
            invalid, invalid_err = client.call_tool("cb_send", {})
            self.assertTrue(invalid_err, invalid)
            self.assertEqual(invalid["error"]["code"], "invalid_params")
            self.assertIn("task", invalid["error"]["message"])
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
