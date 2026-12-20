"""Unit tests for native approval helpers (never opens a real dialog window)."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cb_baton import approval  # noqa: E402
from cb_baton.manager import (  # noqa: E402
    _allow_once_id,
    _merge_tool_details,
    _parse_permission_options,
    _safe_display,
    _safe_reject_outcome,
)


class ApprovalUnitTests(unittest.TestCase):
    def test_macos_command_uses_absolute_osascript_fixed_script_and_argv(self) -> None:
        spec = approval.DialogSpec(
            title='T"; do shell script "id',
            message='M\n$(touch /tmp/never)',
            allow_label=approval.ALLOW_LABEL,
            deny_label=approval.DENY_LABEL,
        )
        cmd = approval.build_macos_command(spec)
        self.assertEqual(cmd[0], "/usr/bin/osascript")
        self.assertTrue(os.path.isabs(cmd[0]))
        self.assertEqual(cmd[1], "-e")
        self.assertEqual(cmd[2], approval._MACOS_SCRIPT)
        self.assertEqual(cmd[3:], [spec.title, spec.message, spec.allow_label, spec.deny_label])
        script = cmd[2]
        self.assertNotIn("do shell script", script)
        self.assertNotIn(spec.title, script)
        self.assertNotIn("touch /tmp/never", script)
        self.assertNotIn(approval.ALLOW_LABEL, script)
        self.assertIn("default button denyLabel", script)
        self.assertIn("cancel button denyLabel", script)
        self.assertIn('return "ALLOW_ONCE"', script)

    def test_dialog_spec_shows_cwd_operation_target_and_params(self) -> None:
        spec = approval.build_dialog_spec(
            cwd="/abs/project",
            operation="Write",
            target="/abs/project/baton-check.txt",
            params_text='{\n  "content": "BATON-721",\n  "file_path": "/abs/project/baton-check.txt"\n}',
            tool_call_id="call_1",
        )
        self.assertEqual(spec.allow_label, "仅允许一次")
        self.assertEqual(spec.deny_label, "拒绝")
        message = spec.message
        self.assertIn("工作目录: /abs/project", message)
        self.assertIn("操作: Write", message)
        self.assertIn("目标: /abs/project/baton-check.txt", message)
        self.assertIn('"content": "BATON-721"', message)
        self.assertIn("只有点击“仅允许一次”才放行", message)
        self.assertIn("回车或超时都会拒绝", message)

    def test_command_dialog_accepts_only_exact_allow_token_with_exit_zero(self) -> None:
        event = threading.Event()
        cases = [
            ('print("ALLOW_ONCE")', True, "user_allowed_once"),
            ('print("ALLOW_ONCE extra")', False, "user_rejected"),
            ('print("ALLOW_ONCE"); raise SystemExit(3)', False, "escape_or_dialog_failed"),
            ('print("DENY")', False, "user_rejected"),
            ("pass", False, "user_rejected"),
        ]
        for code, allowed, reason in cases:
            with self.subTest(code=code):
                result = approval.run_dialog_command(
                    [sys.executable, "-c", code], event, 3.0
                )
                self.assertEqual(result.allowed, allowed)
                self.assertEqual(result.reason, reason)

    def test_dialog_command_timeout_and_cancel_kill_process(self) -> None:
        code = "import os,sys,time; open(sys.argv[1],'w').write(str(os.getpid())); time.sleep(30)"

        def wait_pid(path: Path) -> int:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    text = path.read_text(encoding="utf-8").strip()
                    if text:
                        return int(text)
                except (OSError, ValueError):
                    pass
                time.sleep(0.02)
            self.fail(f"pid file not written: {path}")

        def wait_dead(pid: int) -> None:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return
                except PermissionError:
                    break
                time.sleep(0.02)
            self.fail(f"dialog helper process {pid} survived")

        with tempfile.TemporaryDirectory(prefix="cb-baton-dialog-unit-") as tmp:
            pid_path = Path(tmp) / "timeout.pid"
            started = time.monotonic()
            result = approval.run_dialog_command(
                [sys.executable, "-c", code, str(pid_path)], threading.Event(), 0.8
            )
            self.assertLess(time.monotonic() - started, 3.0)
            self.assertFalse(result.allowed)
            self.assertEqual(result.reason, "dialog_timeout")
            wait_dead(wait_pid(pid_path))

        with tempfile.TemporaryDirectory(prefix="cb-baton-dialog-unit-") as tmp:
            pid_path = Path(tmp) / "cancel.pid"
            cancel_event = threading.Event()

            def cancel_when_ready() -> None:
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if pid_path.exists() and pid_path.read_text(encoding="utf-8").strip():
                        cancel_event.set()
                        return
                    time.sleep(0.01)

            canceller = threading.Thread(target=cancel_when_ready, daemon=True)
            canceller.start()
            started = time.monotonic()
            result = approval.run_dialog_command(
                [sys.executable, "-c", code, str(pid_path)], cancel_event, 10.0
            )
            canceller.join(timeout=2.0)
            self.assertLess(time.monotonic() - started, 3.0)
            self.assertFalse(result.allowed)
            self.assertEqual(result.reason, "dialog_cancelled")
            wait_dead(wait_pid(pid_path))

    def test_windows_path_fails_closed_when_not_windows(self) -> None:
        if os.name == "nt":
            self.skipTest("non-Windows check only")
        result = approval._run_windows_dialog(
            approval.DialogSpec(approval.DIALOG_TITLE, "msg"), threading.Event(), 1.0
        )
        self.assertFalse(result.allowed)
        self.assertEqual(result.reason, "unsupported_platform")

    def test_detail_and_option_validation_helpers(self) -> None:
        self.assertEqual(_safe_display(" /abs/path ", 100), "/abs/path")
        self.assertIsNone(_safe_display("line1\nline2", 100))
        self.assertIsNone(_safe_display("a\x1b[31m", 100))
        self.assertIsNone(_safe_display("x" * 301, 300))

        ambiguous = _parse_permission_options(
            [
                {"optionId": "a1", "kind": "allow_once", "name": "one"},
                {"optionId": "a2", "kind": "allow_once", "name": "two"},
                {"optionId": "r1", "kind": "reject_once", "name": "no"},
            ]
        )
        self.assertIsNone(_allow_once_id(ambiguous))
        outcome, option_id = _safe_reject_outcome(ambiguous)
        self.assertEqual(outcome, {"outcome": {"outcome": "selected", "optionId": "r1"}})
        self.assertEqual(option_id, "r1")

        no_reject = _parse_permission_options(
            [{"optionId": "a1", "kind": "allow_once", "name": "one"}]
        )
        self.assertEqual(_allow_once_id(no_reject), "a1")
        outcome2, option_id2 = _safe_reject_outcome(no_reject)
        self.assertEqual(outcome2, {"outcome": {"outcome": "cancelled"}})
        self.assertIsNone(option_id2)

        duplicate_ids = _parse_permission_options(
            [
                {"optionId": "same", "kind": "allow_once"},
                {"optionId": "same", "kind": "allow_once"},
            ]
        )
        self.assertFalse(duplicate_ids["valid"])
        self.assertIsNone(_allow_once_id(duplicate_ids))

        merged = _merge_tool_details(
            {"title": "Stored Title", "rawInput": {"file_path": "/a", "content": "old"}},
            {"toolCallId": "call_1", "rawInput": None, "_meta": {"codebuddy.ai/toolName": "Write"}},
        )
        self.assertEqual(merged["title"], "Stored Title")
        self.assertEqual(merged["rawInput"]["file_path"], "/a")
        self.assertEqual(merged["_metaToolName"], "Write")


if __name__ == "__main__":
    unittest.main(verbosity=2)
