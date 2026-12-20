#!/usr/bin/env python3
"""Test-only MCP server launcher with an injected fake native dialog runner.

Production entrypoint (bin/codebuddy-baton) never imports or reads this test
configuration. It exists so offline tests can simulate the native approval
dialog prompts without opening any real GUI window.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cb_baton.approval import ApprovalResult  # noqa: E402
from cb_baton.server import McpServer  # noqa: E402


def fake_dialog(spec, cancel_event, timeout_s):
    capture = os.environ.get("CB_TEST_DIALOG_CAPTURE")
    if capture:
        with open(capture, "a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {"title": spec.title, "message": spec.message, "timeout_s": timeout_s},
                    ensure_ascii=False,
                )
                + "\n"
            )
    counter = os.environ.get("CB_TEST_DIALOG_COUNT")
    if counter:
        with open(counter, "a", encoding="utf-8") as handle:
            handle.write("1\n")
    mode = os.environ.get("CB_TEST_DIALOG_MODE", "gate")
    if mode == "allow":
        return ApprovalResult(True, "user_allowed_once")
    if mode == "deny":
        return ApprovalResult(False, "user_rejected")
    if mode == "bad_allow":
        return ApprovalResult(True, "not_explicit_allow_once")
    if mode == "late_allow":
        deadline = time.monotonic() + timeout_s + 0.1
        while time.monotonic() < deadline:
            if cancel_event.is_set():
                return ApprovalResult(False, "dialog_cancelled")
            time.sleep(0.02)
        return ApprovalResult(True, "user_allowed_once")
    marker = os.environ.get("CB_TEST_DIALOG_MARKER")
    if marker:
        Path(marker).write_text("waiting", encoding="utf-8")
    release = os.environ.get("CB_TEST_DIALOG_RELEASE", "")
    deadline = time.monotonic() + timeout_s
    while True:
        if cancel_event.is_set():
            return ApprovalResult(False, "dialog_cancelled")
        if release:
            release_path = Path(release)
            if release_path.exists():
                content = release_path.read_text(encoding="utf-8").strip()
                if content == "allow":
                    return ApprovalResult(True, "user_allowed_once")
                return ApprovalResult(False, "user_rejected")
        if time.monotonic() >= deadline:
            return ApprovalResult(False, "dialog_timeout")
        time.sleep(0.02)


def main() -> None:
    server = McpServer()
    server.manager.dialog_runner = fake_dialog
    server.serve()


if __name__ == "__main__":
    main()
