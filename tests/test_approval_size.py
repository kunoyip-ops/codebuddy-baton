"""Offline approval detail-size regression tests (no real CLI/dialog/network)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cb_baton import approval, hybrid  # noqa: E402
from cb_baton.config import load_config  # noqa: E402
from cb_baton.manager import (  # noqa: E402
    MAX_APPROVAL_RAW_BYTES,
    MAX_APPROVAL_RAW_CHARS,
    BatonManager,
    Run,
    Session,
)

DEFAULT_OPTIONS = [
    {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
    {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
]


class ApprovalSizeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="cb-baton-approval-size-")
        self.addCleanup(self._tmp.cleanup)
        self.project = Path(self._tmp.name).resolve() / "project"
        self.project.mkdir()
        self._managers: list[BatonManager] = []
        self.addCleanup(self._shutdown_managers)

    def _shutdown_managers(self) -> None:
        for manager in self._managers:
            manager.shutdown()

    def _new_manager(
        self,
        *,
        approval_mode: str = "hybrid",
        channel: str = "client",
        preauth: str = "project",
        dialog_runner: Any = None,
        elicitation_runner: Any = None,
    ) -> BatonManager:
        env = {
            "CB_BATON_BACKEND": "mock",
            "CB_BATON_ROOTS": str(self.project),
            "CB_BATON_APPROVAL": approval_mode,
            "CB_BATON_APPROVAL_CHANNEL": channel,
            "CB_BATON_PREAUTH": preauth,
            "CB_BATON_APPROVAL_TIMEOUT_S": "1",
        }
        config = load_config(env)
        self.assertFalse(config.errors, config.errors)
        manager = BatonManager(
            config,
            dialog_runner=dialog_runner,
            elicitation_runner=elicitation_runner,
        )
        self._managers.append(manager)
        manager.set_client_capabilities(
            {
                "initialized": True,
                "elicitation_declared": channel == "client",
                "form_elicitation": channel == "client",
            }
        )
        return manager

    def _new_run(self, manager: BatonManager) -> tuple[Any, Session, Run]:
        acp = object()
        session = Session(
            session_id="sess_approval_size",
            cwd=str(self.project),
            backend="mock",
            acp=acp,
            load_supported=False,
            workspace_id="ws_approval_size",
            seq=1,
            model="test-model",
        )
        run = Run(manager, session, prompt_chars=1, prompt_text="approval size")
        run.state = "running"
        session.active_run = run
        manager._acp_sessions[acp] = session
        return acp, session, run

    @staticmethod
    def _emit_tool_update(
        run: Run,
        tool_id: str,
        raw_input: Any,
        *,
        tool_name: str = "Write",
        status: str | None = "pending",
    ) -> None:
        update: dict[str, Any] = {
            "sessionUpdate": "tool_call",
            "toolCallId": tool_id,
            "rawInput": raw_input,
        }
        if status is not None:
            update["status"] = status
        if tool_name:
            update["_meta"] = {"codebuddy.ai/toolName": tool_name}
        with run.manager.lock:
            run._apply_tool_update("tool_call", update)

    @staticmethod
    def _params(
        session: Session,
        tool_id: str,
        raw_input: Any = None,
        *,
        include_raw: bool = True,
        tool_name: str = "Write",
        options: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        tool_call: dict[str, Any] = {"toolCallId": tool_id, "status": "pending"}
        if include_raw:
            tool_call["rawInput"] = raw_input
        if tool_name:
            tool_call["_meta"] = {"codebuddy.ai/toolName": tool_name}
        return {
            "sessionId": session.session_id,
            "requestId": "req_approval_size",
            "options": DEFAULT_OPTIONS if options is None else options,
            "toolCall": tool_call,
        }

    @staticmethod
    def _request(
        manager: BatonManager, acp: Any, params: dict[str, Any]
    ) -> dict[str, Any]:
        return manager._on_request(acp, "session/request_permission", params)

    def test_silent_checks_do_not_execute(self):
        from unittest.mock import Mock
        popup = Mock(side_effect=AssertionError("unexpected prompt"))
        m = self._new_manager(channel="silent", dialog_runner=popup, elicitation_runner=popup)
        _, _, run = self._new_run(m)
        run.checks = ["git diff --check"]
        m._execute_checks(run)
        self.assertEqual(run.state, "failed")
        self.assertFalse(run.checks_results[0]["executed"])
        self.assertEqual(run.checks_results[0]["reason"], "silent_reject")
        popup.assert_not_called()

    def test_silent_project_preflight_chain_stays_denied(self):
        from unittest.mock import Mock
        popup = Mock(side_effect=AssertionError("unexpected prompt"))
        m = self._new_manager(channel="silent", dialog_runner=popup, elicitation_runner=popup)
        acp, session, run = self._new_run(m)
        raw = {"command": "cd . && git status --short && echo ready && ls"}
        self._emit_tool_update(run, "call", raw, tool_name="Bash")
        response = self._request(m, acp, self._params(session, "call", raw, tool_name="Bash"))
        self.assertEqual(response["outcome"]["optionId"], "reject-once")
        self.assertEqual(len(run.approvals), 1)
        self.assertEqual(run.approvals[0].reason, "silent_reject:unsupported_command")
        self.assertIsNone(run.pending_approval)
        popup.assert_not_called()

    def test_silent_project_boundary(self):
        from unittest.mock import Mock
        popup = Mock(side_effect=AssertionError("unexpected prompt"))
        for name, raw, allowed in [
            ("Write", {"file_path": str(self.project / "new.py"), "content": "x=1"}, True),
            ("Bash", {"command": 'ls -la "../other" && find "../other" | head -80'}, False),
            ("Bash", {"command": "git status"}, False),
            ("Write", {"file_path": str(self.project.parent / "other.py"), "content": "x=1"}, False),
        ]:
            with self.subTest(raw=raw):
                m = self._new_manager(channel="silent", dialog_runner=popup, elicitation_runner=popup)
                acp, session, run = self._new_run(m)
                self._emit_tool_update(run, "call", raw, tool_name=name)
                result = self._request(m, acp, self._params(session, "call", raw, tool_name=name))
                self.assertEqual(result["outcome"]["optionId"], "allow-once" if allowed else "reject-once")
                self.assertIsNone(run.pending_approval)
                if not allowed:
                    self.assertTrue(run.approvals[-1].reason.startswith("silent_reject:"))
                popup.assert_not_called()

    def test_real_shape_preauth_auto_allows_6k_to_64k_source_write(self) -> None:
        # Includes multi-byte UTF-8, JSON-escaped newlines and exact 64 KiB
        # content.  All of these exceed the 6000-char display cap.
        contents = [
            ("ascii_8k", "x" * 8000),
            ("ascii_64k", "a" * (64 * 1024)),
            ("newline_escape_64k", "x\n" * (32 * 1024)),
            ("multibyte_3byte_64k", "\u6c49" * (64 * 1024 // 3) + "a"),
            ("multibyte_4byte_64k", "\U0001f600" * (64 * 1024 // 4)),
        ]
        for name, content in contents:
            with self.subTest(name=name):
                self.assertLessEqual(
                    len(content.encode("utf-8")), hybrid.MAX_AUTO_WRITE_BYTES
                )
                raw = {
                    "file_path": str(self.project / f"new_{name}.py"),
                    "content": content,
                }
                self.assertGreater(
                    len(json.dumps(raw, ensure_ascii=False, indent=2, sort_keys=True)),
                    MAX_APPROVAL_RAW_CHARS,
                )

                def unexpected(*_args: Any, **_kwargs: Any) -> Any:
                    self.fail("auto-approved request must not open a dialog/form")

                manager = self._new_manager(
                    dialog_runner=unexpected, elicitation_runner=unexpected
                )
                acp, session, run = self._new_run(manager)
                tool_id = f"call_{name}"
                self._emit_tool_update(run, tool_id, raw, tool_name="Write")
                stored = run.tool_details[tool_id]
                self.assertEqual(stored.get("rawInput"), raw)
                self.assertNotIn("_rawInputTooLarge", stored)
                self.assertNotIn("_rawInputInvalid", stored)
                self.assertEqual(
                    hybrid.check_request_consistency("Write", raw, stored),
                    (True, "consistent"),
                )

                outcome = self._request(
                    manager,
                    acp,
                    self._params(session, tool_id, raw, tool_name="Write"),
                )
                self.assertEqual(
                    outcome,
                    {"outcome": {"outcome": "selected", "optionId": "allow-once"}},
                )
                self.assertFalse(run.approval_rejected)
                record = run.approvals[-1]
                self.assertEqual(record.decision, "auto_allow_once")
                self.assertEqual(record.reason, "preauth_project:new_safe_source")
                self.assertEqual(record.target, raw["file_path"])
                self.assertFalse(Path(raw["file_path"]).exists())

    def test_policy_boundary_oversize_is_not_auto_or_truncated(self) -> None:
        cases = [
            ("ascii_64k", "x" * (64 * 1024), True),
            ("ascii_64k_plus_1", "x" * (64 * 1024 + 1), False),
            ("multibyte_3byte_64k", "\u6c49" * (64 * 1024 // 3) + "a", True),
            ("multibyte_3byte_plus", "\u6c49" * (64 * 1024 // 3) + "aa", False),
            ("multibyte_4byte_64k", "\U0001f600" * (64 * 1024 // 4), True),
            ("multibyte_4byte_plus", "\U0001f600" * (64 * 1024 // 4 + 1), False),
        ]
        for name, content, auto_allowed in cases:
            with self.subTest(name=name):
                def unexpected(*_args: Any, **_kwargs: Any) -> Any:
                    self.fail("oversize request must not open a dialog/form")

                manager = self._new_manager(
                    dialog_runner=unexpected, elicitation_runner=unexpected
                )
                acp, session, run = self._new_run(manager)
                tool_id = f"call_{name}"
                raw = {
                    "file_path": str(self.project / f"boundary_{name}.py"),
                    "content": content,
                }
                self._emit_tool_update(run, tool_id, raw, tool_name="Write")
                outcome = self._request(
                    manager,
                    acp,
                    self._params(session, tool_id, raw, tool_name="Write"),
                )
                record = run.approvals[-1]
                if auto_allowed:
                    self.assertEqual(
                        outcome,
                        {"outcome": {"outcome": "selected", "optionId": "allow-once"}},
                    )
                    self.assertEqual(record.decision, "auto_allow_once")
                    self.assertEqual(record.reason, "preauth_project:new_safe_source")
                else:
                    self.assertEqual(
                        outcome,
                        {"outcome": {"outcome": "selected", "optionId": "reject-once"}},
                    )
                    self.assertEqual(record.decision, "reject")
                    self.assertEqual(record.reason, "details_too_long")
                    self.assertNotIn(content, json.dumps(record.compact()))

    def test_hard_data_bound_fails_closed_without_truncated_approval(self) -> None:
        content = "TOP_SECRET_" + "x" * (MAX_APPROVAL_RAW_BYTES + 64)
        for include_raw in (False, True):
            with self.subTest(include_raw=include_raw):
                def unexpected(*_args: Any, **_kwargs: Any) -> Any:
                    self.fail("over-bound details must never open a dialog/form")

                manager = self._new_manager(
                    dialog_runner=unexpected, elicitation_runner=unexpected
                )
                acp, session, run = self._new_run(manager)
                tool_id = f"call_huge_{include_raw}"
                raw = {
                    "file_path": str(self.project / f"huge_{include_raw}.py"),
                    "content": content,
                }
                self._emit_tool_update(run, tool_id, raw, tool_name="Write")
                stored = run.tool_details[tool_id]
                self.assertNotIn("rawInput", stored)
                self.assertTrue(stored.get("_rawInputTooLarge"))
                self.assertEqual(
                    hybrid.check_request_consistency("Write", raw, stored),
                    (False, "raw_input_truncated"),
                )
                outcome = self._request(
                    manager,
                    acp,
                    self._params(
                        session,
                        tool_id,
                        raw,
                        include_raw=include_raw,
                        tool_name="Write",
                    ),
                )
                self.assertEqual(
                    outcome,
                    {"outcome": {"outcome": "selected", "optionId": "reject-once"}},
                )
                record = run.approvals[-1]
                self.assertEqual(record.decision, "reject")
                self.assertEqual(record.reason, "details_too_long")
                self.assertNotIn("TOP_SECRET_", json.dumps(record.compact()))

    def test_old_modes_keep_behavior_and_manual_display_is_complete(self) -> None:
        long_content = "LONG_SECRET_" + "x" * 8000
        dialog_calls: list[approval.DialogSpec] = []

        def allow_dialog(
            spec: approval.DialogSpec, _cancel: Any, _timeout: float
        ) -> approval.ApprovalResult:
            dialog_calls.append(spec)
            return approval.ApprovalResult(True, "user_allowed_once")

        # native + auto: long parameters cannot be shown completely -> rejected.
        manager = self._new_manager(
            approval_mode="native",
            channel="auto",
            preauth="off",
            dialog_runner=allow_dialog,
        )
        acp, session, run = self._new_run(manager)
        raw_long = {
            "file_path": str(self.project / "native_long.py"),
            "content": long_content,
        }
        outcome = self._request(
            manager,
            acp,
            self._params(session, "call_native_long", raw_long, tool_name="Write"),
        )
        self.assertEqual(
            outcome,
            {"outcome": {"outcome": "selected", "optionId": "reject-once"}},
        )
        self.assertEqual(run.approvals[-1].reason, "details_too_long")
        self.assertEqual(dialog_calls, [])

        # native small: old manual flow still shows every character.
        small_content = "完整展示-\u5c0f\u6587\u672c-SMALL"
        raw_small = {
            "file_path": str(self.project / "native_small.md"),
            "content": small_content,
        }
        outcome = self._request(
            manager,
            acp,
            self._params(session, "call_native_small", raw_small, tool_name="Write"),
        )
        self.assertEqual(
            outcome,
            {"outcome": {"outcome": "selected", "optionId": "allow-once"}},
        )
        self.assertEqual(run.approvals[-1].decision, "allow_once")
        self.assertEqual(run.approvals[-1].reason, "user_allowed_once")
        self.assertEqual(len(dialog_calls), 1)
        self.assertIn(small_content, dialog_calls[0].message)
        self.assertIn('"content": "完整展示-小文本-SMALL"', dialog_calls[0].message)

        # reject mode remains reject and never invokes a dialog.
        dialog_calls.clear()
        reject_manager = self._new_manager(
            approval_mode="reject",
            channel="auto",
            preauth="project",
            dialog_runner=allow_dialog,
        )
        reject_acp, reject_session, reject_run = self._new_run(reject_manager)
        outcome = self._request(
            reject_manager,
            reject_acp,
            self._params(
                reject_session,
                "call_reject_long",
                raw_long,
                tool_name="Write",
            ),
        )
        self.assertEqual(
            outcome,
            {"outcome": {"outcome": "selected", "optionId": "reject-once"}},
        )
        self.assertEqual(reject_run.approvals[-1].reason, "mode_reject")
        self.assertEqual(dialog_calls, [])

        # hybrid preauth=off + client is still gated: a long .py Write needs
        # manual review but cannot be displayed safely, so it is rejected.
        def unexpected(*_args: Any, **_kwargs: Any) -> Any:
            self.fail("long unsupported preauth must not invoke elicitation")

        old_hybrid = self._new_manager(
            approval_mode="hybrid",
            channel="client",
            preauth="off",
            elicitation_runner=unexpected,
        )
        old_acp, old_session, old_run = self._new_run(old_hybrid)
        outcome = self._request(
            old_hybrid,
            old_acp,
            self._params(
                old_session,
                "call_old_hybrid_long",
                {
                    "file_path": str(self.project / "old_hybrid_long.py"),
                    "content": long_content,
                },
                tool_name="Write",
            ),
        )
        self.assertEqual(
            outcome,
            {"outcome": {"outcome": "selected", "optionId": "reject-once"}},
        )
        self.assertEqual(old_run.approvals[-1].reason, "details_too_long")

    def test_display_limit_boundary_counts_characters_and_keeps_full_text(self) -> None:
        manager = self._new_manager()
        _acp, session, _run = self._new_run(manager)
        path = self.project / "display_boundary.py"
        base = {"file_path": str(path), "content": ""}
        prefix = len(
            json.dumps(base, ensure_ascii=False, indent=2, sort_keys=True)
        )
        for label, char in (("ascii", "x"), ("multibyte", "\u6c49")):
            with self.subTest(label=label):
                count = MAX_APPROVAL_RAW_CHARS - prefix
                raw = {"file_path": str(path), "content": char * count}
                params_text = json.dumps(
                    raw, ensure_ascii=False, indent=2, sort_keys=True
                )
                self.assertEqual(len(params_text), MAX_APPROVAL_RAW_CHARS)
                merged = {
                    "toolCallId": "call_display",
                    "title": "Write",
                    "rawInput": raw,
                }
                data, error = manager._approval_data(session, merged)
                self.assertIsNone(error)
                assert data is not None
                display, error = manager._approval_display(data)
                self.assertIsNone(error)
                assert display is not None
                self.assertEqual(display["params_text"], params_text)
                self.assertIn(
                    json.dumps(raw["content"], ensure_ascii=False),
                    display["params_text"],
                )

                raw_too_long = {
                    "file_path": str(path),
                    "content": char * (count + 1),
                }
                merged["rawInput"] = raw_too_long
                data, error = manager._approval_data(session, merged)
                self.assertIsNone(error)
                assert data is not None
                display, error = manager._approval_display(data)
                self.assertIsNone(display)
                self.assertEqual(error, "details_too_long")

    def test_detail_reasons_are_distinct_and_do_not_leak_parameters(self) -> None:
        dialog_calls: list[Any] = []

        def deny_dialog(
            spec: approval.DialogSpec, _cancel: Any, _timeout: float
        ) -> approval.ApprovalResult:
            dialog_calls.append(spec)
            return approval.ApprovalResult(False, "user_rejected")

        manager = self._new_manager(
            approval_mode="native",
            channel="auto",
            preauth="off",
            dialog_runner=deny_dialog,
        )
        acp, session, run = self._new_run(manager)
        path = str(self.project / "reasons.py")
        cases: list[tuple[str, tuple[str, Any], str]] = []
        for name, reason, raw_input, tool_id in (
            ("missing", "details_missing", None, "call_missing"),
            (
                "invalid",
                "details_invalid",
                "SECRET_INVALID_VALUE",
                "call_invalid",
            ),
            (
                "long",
                "details_too_long",
                "SECRET_LONG_VALUE_" + "x" * 7000,
                "call_long",
            ),
        ):
            cases.append((name, (tool_id, raw_input), reason))

        for name, (tool_id, raw_input), expected_reason in cases:
            with self.subTest(name=name):
                params = self._params(
                    session,
                    tool_id,
                    raw_input,
                    include_raw=raw_input is not None,
                    tool_name="Write",
                )
                if name == "invalid":
                    # A non-JSON-object rawInput type must be invalid, not missing.
                    params["toolCall"]["rawInput"] = False
                outcome = self._request(manager, acp, params)
                self.assertEqual(
                    outcome,
                    {"outcome": {"outcome": "selected", "optionId": "reject-once"}},
                )
                record = run.approvals[-1]
                self.assertEqual(record.reason, expected_reason)
                compact = json.dumps(record.compact(), ensure_ascii=False)
                self.assertNotIn("SECRET_", compact)

        # Same toolCallId with two different historical rawInputs is a
        # conflict; it must fail closed before policy/display.
        conflict_id = "call_conflict"
        self._emit_tool_update(
            run,
            conflict_id,
            {"file_path": path, "content": "SECRET_CONFLICT_OLD"},
            tool_name="Write",
        )
        self._emit_tool_update(
            run,
            conflict_id,
            {"file_path": path, "content": "SECRET_CONFLICT_NEW"},
            tool_name="Write",
        )
        stored = run.tool_details[conflict_id]
        self.assertTrue(stored.get("_rawInputConflict"))
        self.assertEqual(
            hybrid.check_request_consistency(
                "Write",
                {"file_path": path, "content": "SECRET_CONFLICT_NEW"},
                stored,
            ),
            (False, "raw_input_conflict"),
        )
        outcome = self._request(
            manager,
            acp,
            self._params(
                session,
                conflict_id,
                {"file_path": path, "content": "SECRET_CONFLICT_NEW"},
                tool_name="Write",
            ),
        )
        self.assertEqual(
            outcome,
            {"outcome": {"outcome": "selected", "optionId": "reject-once"}},
        )
        record = run.approvals[-1]
        self.assertEqual(record.reason, "details_conflict")
        self.assertNotIn(
            "SECRET_CONFLICT", json.dumps(record.compact(), ensure_ascii=False)
        )

        # Locations and rawInput must not name two different targets.
        location_id = "call_location_conflict"
        location_raw = {
            "file_path": path,
            "content": "SECRET_LOCATION_CONFLICT",
        }
        location_params = self._params(
            session, location_id, location_raw, tool_name="Write"
        )
        location_params["toolCall"]["locations"] = [
            {"path": str(self.project / "other_target.py")}
        ]
        outcome = self._request(manager, acp, location_params)
        self.assertEqual(
            outcome,
            {"outcome": {"outcome": "selected", "optionId": "reject-once"}},
        )
        location_record = run.approvals[-1]
        self.assertEqual(location_record.reason, "details_conflict")
        self.assertNotIn(
            "SECRET_LOCATION_CONFLICT",
            json.dumps(location_record.compact(), ensure_ascii=False),
        )
        self.assertEqual(dialog_calls, [])

    def test_history_mismatch_is_not_auto_and_manual_shows_current_complete(self) -> None:
        captured: list[approval.DialogSpec] = []

        def allow_elicitation(
            spec: approval.DialogSpec,
            _cancel: Any,
            _timeout: float,
            *,
            run: Any = None,
        ) -> approval.ApprovalResult:
            captured.append(spec)
            return approval.ApprovalResult(True, "user_allowed_once")

        def unexpected(*_args: Any, **_kwargs: Any) -> Any:
            self.fail("preauth mismatch must not call native dialog")

        manager = self._new_manager(
            dialog_runner=unexpected,
            elicitation_runner=allow_elicitation,
        )
        acp, session, run = self._new_run(manager)
        tool_id = "call_history_mismatch"
        stored_raw = {
            "file_path": str(self.project / "history_old.py"),
            "content": "STORED_SECRET_OLD",
        }
        current_raw = {
            "file_path": str(self.project / "history_current.py"),
            "content": "CURRENT_\u5b8c\u6574\u53c2\u6570",
        }
        self._emit_tool_update(run, tool_id, stored_raw, tool_name="Write")
        stored = run.tool_details[tool_id]
        self.assertEqual(
            hybrid.check_request_consistency("Write", current_raw, stored),
            (False, "raw_input_mismatch"),
        )
        run.client_context = {"active": True, "tool": "cb_dispatch"}
        outcome = self._request(
            manager,
            acp,
            self._params(session, tool_id, current_raw, tool_name="Write"),
        )
        self.assertEqual(
            outcome,
            {"outcome": {"outcome": "selected", "optionId": "allow-once"}},
        )
        record = run.approvals[-1]
        self.assertEqual(record.decision, "allow_once")
        self.assertEqual(record.reason, "user_allowed_once")
        self.assertEqual(len(captured), 1)
        message = captured[0].message
        self.assertIn("CURRENT_\u5b8c\u6574\u53c2\u6570", message)
        self.assertIn("history_current.py", message)
        self.assertNotIn("STORED_SECRET_OLD", message)
        self.assertIn("参数:", message)

    def test_real_two_stage_in_progress_empty_placeholder_to_pending_write_auto_allows(
        self,
    ) -> None:
        def unexpected(*_args: Any, **_kwargs: Any) -> Any:
            self.fail("two-stage pending Write should be auto-approved once")

        manager = self._new_manager(
            dialog_runner=unexpected, elicitation_runner=unexpected
        )
        acp, session, run = self._new_run(manager)
        tool_id = "call_two_stage_write"
        raw = {
            "file_path": str(self.project / "two_stage_write.py"),
            "content": "x" * 8000,
        }

        # CodeBuddy Code 2.191.3 shape: initial in_progress empty placeholder,
        # then the same toolCallId with pending real Write parameters.
        self._emit_tool_update(
            run, tool_id, {}, tool_name="Write", status="in_progress"
        )
        placeholder = run.tool_details[tool_id]
        self.assertEqual(placeholder.get("rawInput"), {})
        self.assertTrue(placeholder.get("_rawInputPlaceholder"))
        self.assertNotIn("_rawInputConflict", placeholder)

        self._emit_tool_update(
            run, tool_id, raw, tool_name="Write", status="pending"
        )
        stored = run.tool_details[tool_id]
        self.assertEqual(stored.get("rawInput"), raw)
        self.assertNotIn("_rawInputConflict", stored)
        self.assertNotIn("_rawInputPlaceholder", stored)
        self.assertEqual(
            hybrid.check_request_consistency("Write", raw, stored),
            (True, "consistent"),
        )
        outcome = self._request(
            manager,
            acp,
            self._params(session, tool_id, raw, tool_name="Write"),
        )
        self.assertEqual(
            outcome,
            {"outcome": {"outcome": "selected", "optionId": "allow-once"}},
        )
        self.assertFalse(run.approval_rejected)
        record = run.approvals[-1]
        self.assertEqual(record.decision, "auto_allow_once")
        self.assertEqual(record.reason, "preauth_project:new_safe_source")
        self.assertEqual(record.target, raw["file_path"])

    def test_nonempty_empty_different_nonempty_is_always_conflict(self) -> None:
        def unexpected(*_args: Any, **_kwargs: Any) -> Any:
            self.fail("conflicting history must not open a dialog/form")

        manager = self._new_manager(
            dialog_runner=unexpected, elicitation_runner=unexpected
        )
        acp, session, run = self._new_run(manager)
        sequences = [
            (
                "pending_nonempty_empty_nonempty",
                [
                    ("pending", "SECRET_REAL_FIRST"),
                    ("pending", {}),
                    ("pending", "SECRET_REAL_DIFFERENT"),
                ],
            ),
            (
                "in_progress_nonempty_empty_nonempty",
                [
                    ("in_progress", "SECRET_REAL_FIRST"),
                    ("pending", {}),
                    ("pending", "SECRET_REAL_DIFFERENT"),
                ],
            ),
            (
                "placeholder_then_nonempty_empty_nonempty",
                [
                    ("in_progress", {}),
                    ("pending", "SECRET_REAL_FIRST"),
                    ("pending", {}),
                    ("pending", "SECRET_REAL_DIFFERENT"),
                ],
            ),
        ]
        for name, steps in sequences:
            with self.subTest(sequence=name):
                tool_id = f"call_{name}"
                path = str(self.project / f"{name}.py")
                final_raw: dict[str, Any] = {}
                for status, content in steps:
                    raw_input = (
                        {}
                        if content == {}
                        else {
                            "file_path": path,
                            "content": content,
                        }
                    )
                    self._emit_tool_update(
                        run,
                        tool_id,
                        raw_input,
                        tool_name="Write",
                        status=status,
                    )
                    if content != {}:
                        final_raw = raw_input

                stored = run.tool_details[tool_id]
                self.assertTrue(stored.get("_rawInputConflict"))
                self.assertEqual(stored.get("rawInput"), final_raw)
                self.assertEqual(
                    hybrid.check_request_consistency("Write", final_raw, stored),
                    (False, "raw_input_conflict"),
                )
                outcome = self._request(
                    manager,
                    acp,
                    self._params(session, tool_id, final_raw, tool_name="Write"),
                )
                self.assertEqual(
                    outcome,
                    {
                        "outcome": {
                            "outcome": "selected",
                            "optionId": "reject-once",
                        }
                    },
                )
                record = run.approvals[-1]
                self.assertEqual(record.reason, "details_conflict")
                self.assertNotIn(
                    "SECRET_REAL",
                    json.dumps(record.compact(), ensure_ascii=False),
                )

    def test_empty_placeholder_only_allowed_for_initial_in_progress(self) -> None:
        manager = self._new_manager()
        _acp, _session, run = self._new_run(manager)
        tool_id = "call_pending_empty_first"
        path = str(self.project / "pending_empty_first.py")
        first_full = {"file_path": path, "content": "SECRET_PENDING_FIRST"}
        self._emit_tool_update(
            run, tool_id, {}, tool_name="Write", status="pending"
        )
        self.assertNotIn("_rawInputPlaceholder", run.tool_details[tool_id])
        self._emit_tool_update(
            run, tool_id, first_full, tool_name="Write", status="pending"
        )
        stored = run.tool_details[tool_id]
        self.assertTrue(stored.get("_rawInputConflict"))
        self.assertEqual(
            hybrid.check_request_consistency("Write", first_full, stored),
            (False, "raw_input_conflict"),
        )

    def test_real_streaming_prefix_growth_freezes_at_pending_and_auto_allows(
        self,
    ) -> None:
        def unexpected(*_args: Any, **_kwargs: Any) -> Any:
            self.fail("confirmed streaming Write should be auto-approved once")

        manager = self._new_manager(
            dialog_runner=unexpected, elicitation_runner=unexpected
        )
        acp, session, run = self._new_run(manager)
        tool_id = "call_streaming_write"
        full_path = str(self.project / "streamed_write.py")
        partial_path = full_path[: max(1, len(full_path) // 2)]
        self.assertNotEqual(partial_path, full_path)
        self.assertTrue(full_path.startswith(partial_path))
        c9 = "a" * 9
        c212 = c9 + "b" * (212 - 9)
        c440 = c212 + "c" * (440 - 212)
        self.assertEqual((len(c9), len(c212), len(c440)), (9, 212, 440))

        # CodeBuddy 2.191.3 real stream: initial in_progress {}, then frames
        # without status carrying cumulative rawInput prefixes.
        self._emit_tool_update(
            run, tool_id, {}, tool_name="Write", status="in_progress"
        )
        placeholder = run.tool_details[tool_id]
        self.assertTrue(placeholder.get("_rawInputPlaceholder"))
        self.assertNotIn("_rawInputConflict", placeholder)

        frames = [
            ({"content": c9}, "content_9"),
            ({"content": c212}, "content_212"),
            ({"content": c440}, "content_440"),
            ({"content": c440, "file_path": partial_path}, "file_path_prefix"),
            ({"content": c440, "file_path": full_path}, "file_path_full"),
        ]
        for raw_input, label in frames:
            with self.subTest(frame=label):
                self._emit_tool_update(
                    run, tool_id, raw_input, tool_name="Write", status=None
                )
                stored = run.tool_details[tool_id]
                self.assertEqual(stored.get("rawInput"), raw_input)
                self.assertNotIn("_rawInputConflict", stored)
                self.assertNotIn("_rawInputPlaceholder", stored)
                self.assertTrue(stored.get("_rawInputStreaming"))
                self.assertNotIn("_rawInputFrozen", stored)

        final_raw = {"file_path": full_path, "content": c440}
        data, data_error = manager._approval_data(
            session, run.tool_details[tool_id]
        )
        self.assertIsNone(data)
        self.assertEqual(data_error, "details_incomplete")

        # status=pending confirms the complete value and strictly freezes it.
        self._emit_tool_update(
            run, tool_id, final_raw, tool_name="Write", status="pending"
        )
        stored = run.tool_details[tool_id]
        self.assertEqual(stored.get("rawInput"), final_raw)
        self.assertNotIn("_rawInputConflict", stored)
        self.assertNotIn("_rawInputStreaming", stored)
        self.assertNotIn("_rawInputPlaceholder", stored)
        self.assertTrue(stored.get("_rawInputFrozen"))
        self.assertEqual(
            hybrid.check_request_consistency("Write", final_raw, stored),
            (True, "consistent"),
        )

        # Repeating the exact frozen value is harmless and keeps it frozen.
        self._emit_tool_update(
            run, tool_id, final_raw, tool_name="Write", status=None
        )
        self.assertTrue(run.tool_details[tool_id].get("_rawInputFrozen"))
        self.assertNotIn(
            "_rawInputConflict", run.tool_details[tool_id]
        )

        outcome = self._request(
            manager,
            acp,
            self._params(session, tool_id, final_raw, tool_name="Write"),
        )
        self.assertEqual(
            outcome,
            {"outcome": {"outcome": "selected", "optionId": "allow-once"}},
        )
        self.assertFalse(run.approval_rejected)
        record = run.approvals[-1]
        self.assertEqual(record.decision, "auto_allow_once")
        self.assertEqual(record.reason, "preauth_project:new_safe_source")
        self.assertEqual(record.target, full_path)

    def test_incomplete_streaming_frame_cannot_auto_approve(self) -> None:
        def unexpected(*_args: Any, **_kwargs: Any) -> Any:
            self.fail("incomplete streaming frame must not open a dialog/form")

        manager = self._new_manager(
            dialog_runner=unexpected, elicitation_runner=unexpected
        )
        acp, session, run = self._new_run(manager)
        tool_id = "call_streaming_premature"
        full_path = str(self.project / "streaming_premature.py")
        raw = {"file_path": full_path, "content": "x" * 440}
        self._emit_tool_update(
            run, tool_id, {}, tool_name="Write", status="in_progress"
        )
        self._emit_tool_update(
            run, tool_id, {"content": "x" * 440}, tool_name="Write", status=None
        )
        self._emit_tool_update(
            run, tool_id, raw, tool_name="Write", status=None
        )
        stored = run.tool_details[tool_id]
        self.assertTrue(stored.get("_rawInputStreaming"))
        self.assertNotIn("_rawInputConflict", stored)
        self.assertEqual(
            hybrid.check_request_consistency("Write", raw, stored),
            (False, "raw_input_incomplete"),
        )
        # Even though this intermediate rawInput would satisfy the Write
        # policy and matches stored details, pending has not confirmed it.
        outcome = self._request(
            manager,
            acp,
            self._params(session, tool_id, raw, tool_name="Write"),
        )
        self.assertEqual(
            outcome,
            {"outcome": {"outcome": "selected", "optionId": "reject-once"}},
        )
        record = run.approvals[-1]
        self.assertEqual(record.decision, "reject")
        self.assertEqual(record.reason, "details_incomplete")

    def test_streaming_prefix_rules_and_nonseq_changes(self) -> None:
        manager = self._new_manager()
        _acp, session, run = self._new_run(manager)
        full_path = str(self.project / "streaming_rules.py")
        c9 = "a" * 9
        c212 = c9 + "b" * (212 - 9)

        # Non-string values must stay strictly identical while other fields
        # grow by prefix.
        positive_id = "call_stream_nonstring_positive"
        self._emit_tool_update(
            run, positive_id, {}, tool_name="Write", status="in_progress"
        )
        for raw in (
            {"content": c9, "meta": {"n": 1}},
            {"content": c212, "meta": {"n": 1}, "file_path": full_path},
        ):
            self._emit_tool_update(
                run, positive_id, raw, tool_name="Write", status=None
            )
        positive = run.tool_details[positive_id]
        self.assertNotIn("_rawInputConflict", positive)
        self.assertTrue(positive.get("_rawInputStreaming"))
        self.assertEqual(positive.get("rawInput"), {
            "content": c212,
            "meta": {"n": 1},
            "file_path": full_path,
        })

        cases = [
            (
                "changed_prefix",
                [
                    {"content": c9},
                    {"content": "z" + c9[1:]},
                ],
            ),
            (
                "removed_field",
                [
                    {"content": c9, "file_path": full_path},
                    {"content": c212},
                ],
            ),
            (
                "cleared_partial",
                [
                    {"content": c9},
                    {},
                ],
            ),
            (
                "nonstring_changed_value",
                [
                    {"content": c9, "n": 1},
                    {"content": c212, "n": 2},
                ],
            ),
            (
                "nonstring_changed_type",
                [
                    {"content": c9, "n": 1},
                    {"content": c212, "n": True},
                ],
            ),
        ]
        for name, frames in cases:
            with self.subTest(case=name):
                tool_id = f"call_stream_{name}"
                self._emit_tool_update(
                    run, tool_id, {}, tool_name="Write", status="in_progress"
                )
                last_raw: Any = {}
                for raw in frames:
                    self._emit_tool_update(
                        run, tool_id, raw, tool_name="Write", status=None
                    )
                    last_raw = raw
                stored = run.tool_details[tool_id]
                self.assertTrue(stored.get("_rawInputConflict"))
                self.assertNotIn("_rawInputStreaming", stored)
                self.assertEqual(
                    hybrid.check_request_consistency("Write", last_raw, stored),
                    (False, "raw_input_conflict"),
                )

    def test_frozen_pending_parameters_reject_clear_change_and_final_mismatch(
        self,
    ) -> None:
        def unexpected(*_args: Any, **_kwargs: Any) -> Any:
            self.fail("mutated frozen request must not reach a dialog/form")

        manager = self._new_manager(
            dialog_runner=unexpected, elicitation_runner=unexpected
        )
        acp, session, run = self._new_run(manager)
        full_path = str(self.project / "frozen_parameters.py")
        final_raw = {"file_path": full_path, "content": "ORIGINAL_FROZEN"}
        mutations = [
            ("clear_after_freeze", {}),
            (
                "change_value_after_freeze",
                {"file_path": full_path, "content": "CHANGED_FROZEN"},
            ),
            ("remove_content_after_freeze", {"file_path": full_path}),
            ("remove_path_after_freeze", {"content": "ORIGINAL_FROZEN"}),
        ]
        for name, mutated in mutations:
            with self.subTest(mutation=name):
                tool_id = f"call_frozen_{name}"
                self._emit_tool_update(
                    run, tool_id, {}, tool_name="Write", status="in_progress"
                )
                self._emit_tool_update(
                    run, tool_id, final_raw, tool_name="Write", status="pending"
                )
                frozen = run.tool_details[tool_id]
                self.assertTrue(frozen.get("_rawInputFrozen"))
                self.assertNotIn("_rawInputConflict", frozen)

                self._emit_tool_update(
                    run, tool_id, mutated, tool_name="Write", status=None
                )
                stored = run.tool_details[tool_id]
                self.assertTrue(stored.get("_rawInputConflict"))
                self.assertEqual(
                    hybrid.check_request_consistency("Write", mutated, stored),
                    (False, "raw_input_conflict"),
                )
                outcome = self._request(
                    manager,
                    acp,
                    self._params(session, tool_id, mutated, tool_name="Write"),
                )
                self.assertEqual(
                    outcome,
                    {
                        "outcome": {
                            "outcome": "selected",
                            "optionId": "reject-once",
                        }
                    },
                )
                record = run.approvals[-1]
                self.assertEqual(record.reason, "details_conflict")

        # After pending freezes the history, request_permission must match it
        # exactly; a different request must not be auto-approved.
        captured: list[approval.DialogSpec] = []

        def deny_elicitation(
            spec: approval.DialogSpec,
            _cancel: Any,
            _timeout: float,
            *,
            run: Any = None,
        ) -> approval.ApprovalResult:
            captured.append(spec)
            return approval.ApprovalResult(False, "user_rejected")

        mismatch_manager = self._new_manager(
            dialog_runner=unexpected, elicitation_runner=deny_elicitation
        )
        mismatch_acp, mismatch_session, mismatch_run = self._new_run(
            mismatch_manager
        )
        mismatch_id = "call_frozen_final_mismatch"
        frozen_raw = {
            "file_path": full_path,
            "content": "FROZEN_FINAL_CONTENT",
        }
        request_raw = {
            "file_path": full_path,
            "content": "REQUEST_MISMATCH_CONTENT",
        }
        self._emit_tool_update(
            mismatch_run,
            mismatch_id,
            {},
            tool_name="Write",
            status="in_progress",
        )
        self._emit_tool_update(
            mismatch_run,
            mismatch_id,
            frozen_raw,
            tool_name="Write",
            status="pending",
        )
        mismatch_stored = mismatch_run.tool_details[mismatch_id]
        self.assertTrue(mismatch_stored.get("_rawInputFrozen"))
        self.assertEqual(
            hybrid.check_request_consistency(
                "Write", request_raw, mismatch_stored
            ),
            (False, "raw_input_mismatch"),
        )
        mismatch_run.client_context = {"active": True, "tool": "cb_dispatch"}
        outcome = self._request(
            mismatch_manager,
            mismatch_acp,
            self._params(
                mismatch_session, mismatch_id, request_raw, tool_name="Write"
            ),
        )
        self.assertEqual(
            outcome,
            {"outcome": {"outcome": "selected", "optionId": "reject-once"}},
        )
        record = mismatch_run.approvals[-1]
        self.assertEqual(record.decision, "reject")
        self.assertEqual(record.reason, "user_rejected")
        self.assertEqual(len(captured), 1)
        self.assertIn("REQUEST_MISMATCH_CONTENT", captured[0].message)
        self.assertNotIn("FROZEN_FINAL_CONTENT", captured[0].message)


if __name__ == "__main__":
    unittest.main(verbosity=2)
