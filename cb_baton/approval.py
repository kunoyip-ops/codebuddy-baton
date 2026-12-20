"""Optional native human-approval dialog (fail-closed, no persistence).

macOS uses /usr/bin/osascript with a fixed AppleScript and untrusted text passed
strictly as argv (never interpolated into the script).  Windows uses a native
TaskDialogIndirect via ctypes with custom buttons and default = reject.  Only
an explicit "allow once" click returns allowed=True; every failure, timeout,
cancel, Escape, Return-on-default, or unexpected output is a rejection.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass

ALLOW_TOKEN = "ALLOW_ONCE"
ALLOW_LABEL = "仅允许一次"
DENY_LABEL = "拒绝"
DIALOG_TITLE = "codebuddy-baton 审批"
MACOS_OSASCRIPT = "/usr/bin/osascript"

_MACOS_SCRIPT = """on run argv
    set dialogTitle to item 1 of argv
    set dialogMessage to item 2 of argv
    set allowLabel to item 3 of argv
    set denyLabel to item 4 of argv
    activate
    try
        set dialogResult to display dialog dialogMessage with title dialogTitle buttons {denyLabel, allowLabel} default button denyLabel cancel button denyLabel with icon caution
        if button returned of dialogResult is allowLabel then
            return "ALLOW_ONCE"
        end if
    on error
        return "DENY"
    end try
    return "DENY"
end run"""


@dataclass(frozen=True)
class ApprovalResult:
    allowed: bool
    reason: str


@dataclass(frozen=True)
class DialogSpec:
    title: str
    message: str
    allow_label: str = ALLOW_LABEL
    deny_label: str = DENY_LABEL


def build_dialog_spec(
    *, cwd: str, operation: str, target: str, params_text: str, tool_call_id: str
) -> DialogSpec:
    message = "\n".join(
        [
            "CodeBuddy 请求执行一次操作。仅本次有效，不会记住授权。",
            f"工具调用: {tool_call_id}",
            f"工作目录: {cwd}",
            f"操作: {operation}",
            f"目标: {target}",
            "参数:",
            params_text,
            "",
            "只有点击“仅允许一次”才放行；拒绝、关闭、Esc、回车或超时都会拒绝。",
        ]
    )
    return DialogSpec(title=DIALOG_TITLE, message=message)


def build_macos_command(spec: DialogSpec) -> list[str]:
    """Fixed absolute executable + fixed script; dynamic text is argv only."""
    return [
        MACOS_OSASCRIPT,
        "-e",
        _MACOS_SCRIPT,
        spec.title,
        spec.message,
        spec.allow_label,
        spec.deny_label,
    ]


def _terminate_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(timeout=0.2)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass


def run_dialog_command(argv: list[str], cancel_event: threading.Event, timeout_s: float) -> ApprovalResult:
    """Run one fixed dialog command and accept only the exact allow token.

    This helper is platform-neutral so tests can exercise timeout/cancel/process
    cleanup with a harmless command (never an actual dialog).
    """
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        return ApprovalResult(False, "dialog_failed")

    deadline = time.monotonic() + max(0.0, timeout_s)
    timed_out = False
    cancelled = False
    output = ""
    try:
        while True:
            if proc.poll() is not None:
                break
            if cancel_event.is_set():
                cancelled = True
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(0.05)
        if cancelled or timed_out:
            _terminate_process(proc)
        try:
            output, _ = proc.communicate(timeout=0.4)
        except subprocess.TimeoutExpired:
            _terminate_process(proc)
            try:
                output, _ = proc.communicate(timeout=0.5)
            except subprocess.TimeoutExpired:
                output = ""
    except Exception:
        _terminate_process(proc)
        return ApprovalResult(False, "dialog_failed")

    if cancelled or cancel_event.is_set():
        return ApprovalResult(False, "dialog_cancelled")
    if timed_out or time.monotonic() >= deadline:
        return ApprovalResult(False, "dialog_timeout")
    if proc.returncode != 0:
        return ApprovalResult(False, "escape_or_dialog_failed")
    if (output or "").strip() == ALLOW_TOKEN:
        return ApprovalResult(True, "user_allowed_once")
    return ApprovalResult(False, "user_rejected")


def _run_windows_dialog(spec: DialogSpec, cancel_event: threading.Event, timeout_s: float) -> ApprovalResult:
    """Windows native TaskDialogIndirect (custom buttons, default = reject).

    Untested on macOS/Linux hosts; any import, API, callback, timeout, cancel,
    or default-button outcome fails closed.
    """
    if os.name != "nt":
        return ApprovalResult(False, "unsupported_platform")
    try:
        import ctypes

        ALLOW_ID = 100
        DENY_ID = 101
        TDF_ALLOW_DIALOG_CANCELLATION = 0x0008

        class TASKDIALOG_BUTTON(ctypes.Structure):
            _fields_ = [
                ("nButtonID", ctypes.c_int),
                ("pszButtonText", ctypes.c_wchar_p),
            ]

        class TASKDIALOGCONFIG(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint),
                ("hwndParent", ctypes.c_void_p),
                ("hInstance", ctypes.c_void_p),
                ("dwFlags", ctypes.c_uint),
                ("dwCommonButtons", ctypes.c_uint),
                ("pszWindowTitle", ctypes.c_wchar_p),
                ("pszMainIcon", ctypes.c_void_p),
                ("pszMainInstruction", ctypes.c_wchar_p),
                ("pszContent", ctypes.c_wchar_p),
                ("cButtons", ctypes.c_uint),
                ("pButtons", ctypes.POINTER(TASKDIALOG_BUTTON)),
                ("nDefaultButton", ctypes.c_int),
                ("cRadioButtons", ctypes.c_uint),
                ("pRadioButtons", ctypes.POINTER(TASKDIALOG_BUTTON)),
                ("nDefaultRadioButton", ctypes.c_int),
                ("pszVerificationText", ctypes.c_wchar_p),
                ("pszExpandedInformation", ctypes.c_wchar_p),
                ("pszExpandedControlText", ctypes.c_wchar_p),
                ("pszCollapsedControlText", ctypes.c_wchar_p),
                ("pszFooterIcon", ctypes.c_void_p),
                ("pszFooter", ctypes.c_wchar_p),
                ("pfCallback", ctypes.c_void_p),
                ("lpCallbackData", ctypes.c_ssize_t),
                ("cxWidth", ctypes.c_uint),
            ]

        state: dict[str, object] = {}

        @ctypes.WINFUNCTYPE(
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
            ctypes.c_void_p,
        )
        def callback(hwnd, msg, wparam, lparam, lpdata):
            if msg == 0:  # TDN_CREATED
                state["hwnd"] = hwnd
            return 0

        def worker() -> None:
            try:
                buttons = (TASKDIALOG_BUTTON * 2)()
                buttons[0].nButtonID = ALLOW_ID
                buttons[0].pszButtonText = spec.allow_label
                buttons[1].nButtonID = DENY_ID
                buttons[1].pszButtonText = spec.deny_label
                cfg = TASKDIALOGCONFIG()
                cfg.cbSize = ctypes.sizeof(TASKDIALOGCONFIG)
                cfg.dwFlags = TDF_ALLOW_DIALOG_CANCELLATION
                cfg.pszWindowTitle = spec.title
                cfg.pszMainInstruction = "请确认是否仅允许本次操作"
                cfg.pszContent = spec.message
                cfg.cButtons = 2
                cfg.pButtons = ctypes.cast(buttons, ctypes.POINTER(TASKDIALOG_BUTTON))
                cfg.nDefaultButton = DENY_ID
                cfg.pfCallback = ctypes.cast(callback, ctypes.c_void_p).value
                fn = ctypes.windll.comctl32.TaskDialogIndirect
                fn.argtypes = [
                    ctypes.POINTER(TASKDIALOGCONFIG),
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                ]
                fn.restype = ctypes.c_long
                button = ctypes.c_int(0)
                hr = fn(ctypes.byref(cfg), ctypes.byref(button), None, None)
                state["hr"] = hr
                state["button"] = button.value
            except Exception as exc:  # pragma: no cover - Windows only
                state["error"] = type(exc).__name__

        thread = threading.Thread(target=worker, name="cb-win-dialog", daemon=True)
        thread.start()
        deadline = time.monotonic() + max(0.0, timeout_s)
        cancelled = False
        timed_out = False
        close_posted = False
        while thread.is_alive():
            if not close_posted:
                if cancel_event.is_set():
                    cancelled = True
                elif time.monotonic() >= deadline:
                    timed_out = True
                if cancelled or timed_out:
                    hwnd = state.get("hwnd")
                    if hwnd:
                        try:
                            ctypes.windll.user32.PostMessageW(ctypes.c_void_p(hwnd), 0x0010, 0, 0)
                        except Exception:
                            pass
                        close_posted = True
            thread.join(0.05)
        if "error" in state:
            return ApprovalResult(False, "dialog_failed")
        if cancelled or cancel_event.is_set():
            return ApprovalResult(False, "dialog_cancelled")
        if timed_out or time.monotonic() >= deadline:
            return ApprovalResult(False, "dialog_timeout")
        if state.get("hr") != 0:
            return ApprovalResult(False, "dialog_failed")
        if state.get("button") == ALLOW_ID:
            return ApprovalResult(True, "user_allowed_once")
        return ApprovalResult(False, "user_rejected")
    except Exception:
        return ApprovalResult(False, "dialog_failed")


def run_native_dialog(spec: DialogSpec, cancel_event: threading.Event, timeout_s: float) -> ApprovalResult:
    if cancel_event.is_set():
        return ApprovalResult(False, "dialog_cancelled")
    if timeout_s <= 0:
        return ApprovalResult(False, "dialog_timeout")
    if sys.platform == "darwin":
        return run_dialog_command(build_macos_command(spec), cancel_event, timeout_s)
    if os.name == "nt":
        return _run_windows_dialog(spec, cancel_event, timeout_s)
    return ApprovalResult(False, "unsupported_platform")
