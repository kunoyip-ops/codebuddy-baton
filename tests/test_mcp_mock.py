"""Integration tests: MCP client -> codebuddy-baton server -> mock ACP subprocess.

Run with: python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cb_baton.config import load_config  # noqa: E402
from cb_baton import __version__ as CB_VERSION  # noqa: E402
from cb_baton.history import HistoryError, HistoryStore  # noqa: E402
from cb_baton.hybrid import evaluate_hybrid_auto, request_tool_name  # noqa: E402
from cb_baton.models import parse_cli_help  # noqa: E402

EXPECTED_TOOLS = {
    "cb_health",
    "cb_list_models",
    "cb_list_workspaces",
    "cb_create_workspace",
    "cb_list_sessions",
    "cb_send",
    "cb_dispatch",
    "cb_wait",
    "cb_status",
    "cb_cancel",
    "cb_read_session",
    "cb_call",
}


def clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("CB_BATON_") or key.startswith("CB_MOCK_"):
            env.pop(key, None)
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONUNBUFFERED"] = "1"
    return env


def process_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == 259
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def wait_for_dead(pid_path: str, timeout: float = 3.0) -> int:
    deadline = time.monotonic() + timeout
    pid: int | None = None
    while time.monotonic() < deadline:
        try:
            text = Path(pid_path).read_text(encoding="utf-8").strip()
            if text:
                pid = int(text)
                if not process_alive(pid):
                    return pid
        except (OSError, ValueError):
            pass
        time.sleep(0.02)
    raise AssertionError(f"process from {pid_path} still alive (pid={pid})")


class McpClient:
    def __init__(self, extra_env: dict[str, str] | None = None, server_cmd: list[str] | None = None):
        self.tmp = tempfile.TemporaryDirectory(prefix="cb-baton-test-")
        self.base = Path(self.tmp.name).resolve()
        self.project = self.base / "project"
        self.project.mkdir()
        (self.project / "README.md").write_text("offline mock test fixture\n", encoding="utf-8")
        self.env = clean_env()
        self.env.update(
            {
                "CB_BATON_BACKEND": "mock",
                "CB_BATON_ROOTS": str(self.project),
            }
        )
        if extra_env:
            self.env.update(extra_env)
        self.stderr_lines: list[str] = []
        self._responses: dict[Any, dict[str, Any]] = {}
        self._cond = threading.Condition()
        self._next_id = 0
        self._write_lock = threading.Lock()
        self._closed = False
        self.elicitation_handler = None
        self.elicitation_requests: list[dict[str, Any]] = []
        self._elicit_threads: list[threading.Thread] = []
        self.proc = subprocess.Popen(
            server_cmd or [sys.executable, str(ROOT / "bin" / "codebuddy-baton")],
            cwd=str(ROOT),
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self._stdout_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and isinstance(msg.get("method"), str):
                if msg.get("method") == "elicitation/create":
                    handler = self.elicitation_handler
                    with self._cond:
                        self.elicitation_requests.append(msg)
                        self._cond.notify_all()
                    thread = threading.Thread(
                        target=self._handle_elicitation,
                        args=(msg, handler),
                        daemon=True,
                    )
                    self._elicit_threads.append(thread)
                    thread.start()
                continue
            if isinstance(msg, dict) and "id" in msg:
                with self._cond:
                    self._responses[msg["id"]] = msg
                    self._cond.notify_all()
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        for line in self.proc.stderr:
            self.stderr_lines.append(line.rstrip())
            if len(self.stderr_lines) > 200:
                del self.stderr_lines[:50]

    def _send_raw(self, obj: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        with self._write_lock:
            try:
                self.proc.stdin.write(
                    json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
                )
                self.proc.stdin.flush()
            except (OSError, ValueError):
                pass

    def _handle_elicitation(self, msg: dict[str, Any], handler: Any) -> None:
        if not callable(handler):
            self._send_raw(
                {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"action": "cancel"}}
            )
            return
        try:
            result = handler(msg)
        except Exception:
            self._send_raw(
                {
                    "jsonrpc": "2.0",
                    "id": msg.get("id"),
                    "error": {"code": -32603, "message": "test elicitation handler error"},
                }
            )
            return
        if result is None:
            return
        if isinstance(result, dict) and "__error__" in result:
            self._send_raw(
                {"jsonrpc": "2.0", "id": msg.get("id"), "error": result["__error__"]}
            )
        else:
            self._send_raw({"jsonrpc": "2.0", "id": msg.get("id"), "result": result})

    def wait_elicitation(self, count: int = 1, timeout: float = 5.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while len(self.elicitation_requests) < count:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._closed:
                    raise AssertionError(
                        f"elicitation request {count} did not arrive (have {len(self.elicitation_requests)})"
                    )
                self._cond.wait(min(remaining, 0.1))
            return self.elicitation_requests[count - 1]

    def _send(self, obj: dict[str, Any]) -> int:
        assert self.proc.stdin is not None
        with self._write_lock:
            with self._cond:
                self._next_id += 1
                request_id = self._next_id
            obj = dict(obj)
            obj["id"] = request_id
            self.proc.stdin.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
            self.proc.stdin.flush()
        return request_id

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
        request_id = self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})
        return self.wait_response(request_id, timeout)

    def wait_response(self, request_id: int, timeout: float = 15.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while request_id not in self._responses:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._closed:
                    tail = "\n".join(self.stderr_lines[-20:])
                    raise AssertionError(
                        f"MCP response {request_id} timeout/closed={self._closed}; stderr tail:\n{tail}"
                    )
                self._cond.wait(min(remaining, 0.2))
            msg = self._responses.pop(request_id)
        if "error" in msg:
            raise AssertionError(f"MCP JSON-RPC error: {msg['error']}")
        return msg["result"]

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        assert self.proc.stdin is not None
        with self._write_lock:
            self.proc.stdin.write(
                json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}}, ensure_ascii=False) + "\n"
            )
            self.proc.stdin.flush()

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None, timeout: float = 20.0) -> tuple[dict[str, Any], bool]:
        result = self.request("tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout)
        assert result.get("content"), f"missing content: {result}"
        payload = json.loads(result["content"][0]["text"])
        return payload, bool(result.get("isError"))

    def initialize(self, capabilities: dict[str, Any] | None = None) -> dict[str, Any]:
        result = self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": capabilities if capabilities is not None else {},
                "clientInfo": {"name": "unittest", "version": "1.0"},
            },
        )
        self.notify("notifications/initialized")
        return result

    def close(self) -> None:
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
            try:
                self.proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=2.0)
        finally:
            self._stdout_thread.join(timeout=1.0)
            self._stderr_thread.join(timeout=1.0)
            for thread in self._elicit_threads:
                thread.join(timeout=0.2)
            for stream in (self.proc.stdout, self.proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
            self.tmp.cleanup()


class McpMockTests(unittest.TestCase):
    def test_00_initialize_tools_health_catalog_is_small(self) -> None:
        client = McpClient()
        try:
            init = client.initialize()
            self.assertEqual(init["protocolVersion"], "2024-11-05")
            self.assertEqual(init["serverInfo"]["name"], "codebuddy-baton")
            self.assertEqual(init["serverInfo"]["version"], "0.2.0-beta.2")
            self.assertIn("cb_dispatch", init["instructions"])
            self.assertIn("cb_list_models", init["instructions"])
            tools = client.request("tools/list", {})
            names = {t["name"] for t in tools["tools"]}
            self.assertEqual(names, EXPECTED_TOOLS)
            compact_catalog = json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
            self.assertLess(len(compact_catalog), 4200, f"tool catalog too large: {len(compact_catalog)}")
            payload, is_error = client.call_tool("cb_health", {"probe": True})
            self.assertFalse(is_error, payload)
            self.assertEqual(payload["backend"], "mock")
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["ready_for_send"])
            self.assertTrue(payload["roots_ok"])
            self.assertEqual(payload["mode"], "mock")
            self.assertFalse(payload["cli"]["usable"])
            self.assertFalse(payload["approval"]["auto_approve"])
            self.assertEqual(payload["approval"]["mode"], "reject")
            self.assertFalse(payload["approval"]["forwarding"])
            self.assertIs(payload["auth_verified"], False)
            self.assertTrue(payload["probe"]["ok"])
            self.assertEqual(payload["probe"]["protocol_version"], 1)
            self.assertEqual(payload["probe"]["agent"]["name"], "mock-codebuddy")
            self.assertTrue(payload["probe"]["load_session"])
        finally:
            client.close()

    def test_01_dispatch_streaming_is_compact(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            payload, is_error = client.call_tool("cb_dispatch", {"task": "[tool] run it", "wait_timeout_s": 5})
            self.assertFalse(is_error, payload)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["state"], "completed")
            self.assertEqual(payload["stop_reason"], "end_turn")
            self.assertEqual(payload["backend"], "mock")
            self.assertEqual(payload["final_text"], "tool-done")
            self.assertNotIn("mock thinking", json.dumps(payload, ensure_ascii=False))
            self.assertFalse(payload["wait_timed_out"])
            self.assertEqual(payload["cwd"], str(client.project))
            self.assertEqual(len(payload["tool_calls"]), 1)
            self.assertEqual(payload["tool_calls"][0]["status"], "completed")
            self.assertEqual(payload["tool_calls"][0]["title"], "Mock tool run")
            self.assertNotIn("truncated", payload)

            second, err2 = client.call_tool("cb_dispatch", {"task": "hello", "wait_timeout_s": 5})
            self.assertFalse(err2, second)
            self.assertEqual(second["final_text"], "MOCK_OK(turn=1): hello")
            self.assertNotEqual(second["session_id"], payload["session_id"])

            status, err3 = client.call_tool("cb_status", {"run_id": second["run_id"]})
            self.assertFalse(err3, status)
            self.assertEqual(status["state"], "completed")
            self.assertEqual(status["final_text"], "MOCK_OK(turn=1): hello")
        finally:
            client.close()

    def test_02_whitelist_absolute_no_symlink_escape(self) -> None:
        client = McpClient()
        outside = tempfile.TemporaryDirectory(prefix="cb-baton-outside-")
        try:
            client.initialize()
            outside_path = Path(outside.name).resolve()
            for cwd, code in [
                (str(outside_path), "root_not_allowed"),
                ("relative/path", "cwd_must_be_absolute"),
                (str(client.project / "missing"), "cwd_not_directory"),
            ]:
                payload, is_error = client.call_tool("cb_send", {"task": "x", "cwd": cwd})
                self.assertTrue(is_error, (cwd, payload))
                self.assertEqual(payload["error"]["code"], code, (cwd, payload))

            link = client.project / "escape"
            os.symlink(outside_path, link)
            payload, is_error = client.call_tool("cb_send", {"task": "x", "cwd": str(link)})
            self.assertTrue(is_error, payload)
            self.assertEqual(payload["error"]["code"], "root_not_allowed")

            sub = client.project / "sub"
            sub.mkdir()
            good, err_good = client.call_tool("cb_dispatch", {"task": "inside", "cwd": str(sub), "wait_timeout_s": 5})
            self.assertFalse(err_good, good)
            self.assertEqual(good["state"], "completed")
            self.assertEqual(good["cwd"], str(sub.resolve()))

            # Without a cwd, a single configured root is the default.
            defaulted, err_default = client.call_tool("cb_dispatch", {"task": "default-cwd", "wait_timeout_s": 5})
            self.assertFalse(err_default, defaulted)
            self.assertEqual(defaulted["cwd"], str(client.project))
        finally:
            outside.cleanup()
            client.close()

    def test_03_async_send_wait_continue_independent_sessions(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            sent1, e1 = client.call_tool("cb_send", {"task": "first"})
            sent2, e2 = client.call_tool("cb_send", {"task": "second"})
            self.assertFalse(e1 or e2, (sent1, sent2))
            self.assertEqual(sent1["backend"], "mock")
            self.assertFalse(sent1["continued"])
            self.assertNotEqual(sent1["session_id"], sent2["session_id"])
            self.assertNotIn("final_text", sent1)

            wait_all, ew = client.call_tool(
                "cb_wait", {"run_ids": [sent1["run_id"], sent2["run_id"]], "timeout_s": 5}
            )
            self.assertFalse(ew, wait_all)
            self.assertFalse(wait_all["timed_out"])
            # Wait until both have ended (cb_wait returns as soon as any one ends).
            pending_ids = [r["run_id"] for r in (sent1, sent2) if r["run_id"] not in {x["run_id"] for x in wait_all["ended"]}]
            collected = list(wait_all["ended"])
            if pending_ids:
                more, em = client.call_tool("cb_wait", {"run_ids": pending_ids, "timeout_s": 5})
                self.assertFalse(em, more)
                collected.extend(more["ended"])
            by_sid = {item["session_id"]: item for item in collected}
            self.assertEqual(by_sid[sent1["session_id"]]["final_text"], "MOCK_OK(turn=1): first")
            self.assertEqual(by_sid[sent2["session_id"]]["final_text"], "MOCK_OK(turn=1): second")

            # Continue session 1 and prove the same session now has turn 2.
            cont, ec = client.call_tool(
                "cb_dispatch", {"task": "follow", "session_id": sent1["session_id"], "wait_timeout_s": 5}
            )
            self.assertFalse(ec, cont)
            self.assertEqual(cont["session_id"], sent1["session_id"])
            self.assertEqual(cont["final_text"], "MOCK_OK(turn=2): follow")
            # Session 2 remains independent at turn 1.
            s2, es2 = client.call_tool("cb_dispatch", {"task": "independent", "session_id": sent2["session_id"], "wait_timeout_s": 5})
            self.assertFalse(es2, s2)
            self.assertEqual(s2["final_text"], "MOCK_OK(turn=2): independent")

            unknown, eu = client.call_tool("cb_send", {"task": "x", "session_id": "mock_sess_missing"})
            self.assertTrue(eu, unknown)
            self.assertEqual(unknown["error"]["code"], "session_not_found")

            mismatch_dir = client.project / "subdir"
            mismatch_dir.mkdir()
            mismatch, em = client.call_tool(
                "cb_send",
                {"task": "x", "session_id": sent1["session_id"], "cwd": str(mismatch_dir)},
            )
            self.assertTrue(em, mismatch)
            self.assertEqual(mismatch["error"]["code"], "session_cwd_mismatch")

            slow, eslow = client.call_tool("cb_send", {"task": "[slow:0.5] busy"})
            self.assertFalse(eslow, slow)
            busy, ebusy = client.call_tool("cb_send", {"task": "second while busy", "session_id": slow["session_id"]})
            self.assertTrue(ebusy, busy)
            self.assertEqual(busy["error"]["code"], "session_busy")
            waited, _ = client.call_tool("cb_wait", {"run_id": slow["run_id"], "timeout_s": 5})
            self.assertFalse(waited["timed_out"])
        finally:
            client.close()

    def test_04_wait_multi_first_completion_and_timeout(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            slow, _ = client.call_tool("cb_send", {"task": "[slow:0.6] slow"})
            fast, _ = client.call_tool("cb_send", {"task": "fast"})
            # Give the fast run a head start; it must still be reported first.
            time.sleep(0.1)
            first, e1 = client.call_tool(
                "cb_wait", {"run_ids": [slow["run_id"], fast["run_id"]], "timeout_s": 5}
            )
            self.assertFalse(e1, first)
            self.assertFalse(first["timed_out"])
            self.assertEqual([x["run_id"] for x in first["ended"]], [fast["run_id"]])
            self.assertEqual([x["run_id"] for x in first["still_running"]], [slow["run_id"]])
            second, _ = client.call_tool("cb_wait", {"run_id": slow["run_id"], "timeout_s": 5})
            self.assertFalse(second["timed_out"])
            self.assertEqual(second["ended"][0]["state"], "completed")
            self.assertEqual(second["ended"][0]["final_text"], "slow-working done")

            long_run, _ = client.call_tool("cb_send", {"task": "[slow:1.0] longer"})
            snap, es = client.call_tool("cb_wait", {"run_id": long_run["run_id"], "timeout_s": 0.05})
            self.assertFalse(es, snap)
            self.assertTrue(snap["timed_out"])
            self.assertEqual(snap["still_running"][0]["run_id"], long_run["run_id"])
            client.call_tool("cb_cancel", {"run_id": long_run["run_id"]})

            bad, eb = client.call_tool("cb_wait", {})
            self.assertTrue(eb, bad)
            self.assertEqual(bad["error"]["code"], "invalid_params")
            bad2, eb2 = client.call_tool("cb_wait", {"run_id": slow["run_id"], "session_id": slow["session_id"]})
            self.assertTrue(eb2, bad2)
            self.assertEqual(bad2["error"]["code"], "invalid_params")
        finally:
            client.close()

    def test_05_cancel_slow_and_force_kill_unresponsive(self) -> None:
        client = McpClient({"CB_BATON_CANCEL_GRACE_S": "0.3", "CB_BATON_KILL_GRACE_S": "0.2"})
        try:
            client.initialize()
            slow, _ = client.call_tool("cb_send", {"task": "[slow:5] stoppable"})
            time.sleep(0.1)
            st, _ = client.call_tool("cb_status", {"run_id": slow["run_id"]})
            self.assertEqual(st["state"], "running")
            cancelled, ec = client.call_tool("cb_cancel", {"run_id": slow["run_id"]})
            self.assertFalse(ec, cancelled)
            self.assertEqual(cancelled["state"], "cancelled")
            self.assertEqual(cancelled["error"]["code"], "cancelled")
            after, _ = client.call_tool("cb_wait", {"run_id": slow["run_id"], "timeout_s": 1})
            self.assertFalse(after["timed_out"])
            self.assertEqual(after["ended"][0]["state"], "cancelled")

            stubborn, _ = client.call_tool("cb_send", {"task": "[unresponsive] ignore cancel"})
            time.sleep(0.1)
            started = time.monotonic()
            cancelled2, ec2 = client.call_tool("cb_cancel", {"run_id": stubborn["run_id"]})
            elapsed = time.monotonic() - started
            self.assertFalse(ec2, cancelled2)
            self.assertEqual(cancelled2["state"], "cancelled")
            self.assertLess(elapsed, 2.0)
            sess, _ = client.call_tool("cb_status", {"session_id": stubborn["session_id"]})
            self.assertFalse(sess["child_alive"])
            # Child was killed; continuation must respawn and session/load via mock state.
            resumed, er = client.call_tool(
                "cb_dispatch", {"task": "after-kill", "session_id": stubborn["session_id"], "wait_timeout_s": 5}
            )
            self.assertFalse(er, resumed)
            self.assertEqual(resumed["state"], "completed")
            self.assertEqual(resumed["final_text"], "MOCK_OK(turn=2): after-kill")

            idle = client.call_tool("cb_cancel", {"session_id": resumed["session_id"]})
            self.assertFalse(idle[1], idle)
            self.assertTrue(idle[0]["closed"])
        finally:
            client.close()

    def test_06_permission_is_explicitly_rejected_never_auto_approved(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            payload, is_error = client.call_tool("cb_dispatch", {"task": "[permission] need tool", "wait_timeout_s": 5})
            self.assertFalse(is_error, payload)
            self.assertEqual(payload["state"], "failed")
            self.assertEqual(payload["error"]["code"], "approval_required")
            self.assertEqual(payload["approval"]["decision"], "reject")
            self.assertEqual(payload["approval"]["option_id"], "reject-once")
            self.assertEqual(payload["approval"]["tool_call_id"], "call_perm")
            self.assertEqual(payload["approval"]["title"], "Mock execute command")
            self.assertIn("mock permission denied", payload["final_text"])
            self.assertNotIn("allow-executed", payload["final_text"])
            self.assertIn("mock permission denied", json.dumps(payload, ensure_ascii=False))
            self.assertNotIn("mock permission allow-executed", json.dumps(payload, ensure_ascii=False))
            kinds = [o["kind"] for o in payload["approval"]["options"]]
            self.assertIn("allow_once", kinds)
            self.assertIn("reject_once", kinds)
            self.assertEqual(payload["tool_calls"][0]["status"], "failed")
            health, _ = client.call_tool("cb_health", {"probe": False})
            self.assertFalse(health["approval"]["auto_approve"])
            self.assertFalse(health["approval"]["forwarding"])
            self.assertEqual(health["approval"]["mode"], "reject")

            no_reject, enr = client.call_tool(
                "cb_dispatch", {"task": "[permission-no-reject] need tool", "wait_timeout_s": 5}
            )
            self.assertFalse(enr, no_reject)
            self.assertEqual(no_reject["state"], "failed")
            self.assertEqual(no_reject["error"]["code"], "approval_required")
            self.assertEqual(no_reject["approval"]["decision"], "cancelled")
            self.assertNotIn("option_id", no_reject["approval"])
            self.assertIn("mock permission cancelled", no_reject["final_text"])
            self.assertNotIn("allow-executed", no_reject["final_text"])
            self.assertTrue(all(o["kind"].startswith("allow") for o in no_reject["approval"]["options"]))

            unsupported, eur = client.call_tool(
                "cb_dispatch", {"task": "[fs-request] client should not serve fs", "wait_timeout_s": 5}
            )
            self.assertFalse(eur, unsupported)
            self.assertEqual(unsupported["state"], "completed")
            self.assertEqual(unsupported["final_text"], "unsupported-request-rejected")
        finally:
            client.close()

    def test_07_run_timeout_kills_child(self) -> None:
        client = McpClient(
            {
                "CB_BATON_RUN_TIMEOUT_S": "0.5",
                "CB_BATON_KILL_GRACE_S": "0.2",
                "CB_BATON_CANCEL_GRACE_S": "0.2",
                "CB_BATON_WAIT_MAX_S": "5",
            }
        )
        try:
            client.initialize()
            started = time.monotonic()
            payload, is_error = client.call_tool("cb_dispatch", {"task": "[hang] forever", "wait_timeout_s": 4})
            elapsed = time.monotonic() - started
            self.assertFalse(is_error, payload)
            self.assertEqual(payload["state"], "timed_out")
            self.assertEqual(payload["error"]["code"], "run_timeout")
            self.assertLess(elapsed, 3.0)
            self.assertGreaterEqual(payload["elapsed_ms"], 350)
            sess, _ = client.call_tool("cb_status", {"session_id": payload["session_id"]})
            self.assertFalse(sess["child_alive"])
            health, _ = client.call_tool("cb_health", {"probe": False})
            self.assertEqual(health["active_runs"], 0)
            waited, _ = client.call_tool("cb_wait", {"run_id": payload["run_id"], "timeout_s": 0})
            self.assertFalse(waited["timed_out"])
            self.assertEqual(waited["ended"][0]["state"], "timed_out")
        finally:
            client.close()

    def test_08_idle_reaper_closes_and_resume_uses_session_load(self) -> None:
        client = McpClient(
            {
                "CB_BATON_IDLE_TTL_S": "0.25",
                "CB_BATON_IDLE_SWEEP_S": "0.05",
                "CB_BATON_WAIT_MAX_S": "5",
            }
        )
        try:
            client.initialize()
            first, e1 = client.call_tool("cb_dispatch", {"task": "first", "wait_timeout_s": 5})
            self.assertFalse(e1, first)
            sess1, _ = client.call_tool("cb_status", {"session_id": first["session_id"]})
            self.assertTrue(sess1["child_alive"])
            time.sleep(0.8)
            sess2, _ = client.call_tool("cb_status", {"session_id": first["session_id"]})
            self.assertFalse(sess2["child_alive"], "reaper should close idle ACP child")
            resumed, er = client.call_tool(
                "cb_dispatch", {"task": "second", "session_id": first["session_id"], "wait_timeout_s": 5}
            )
            self.assertFalse(er, resumed)
            self.assertEqual(resumed["state"], "completed")
            self.assertEqual(resumed["final_text"], "MOCK_OK(turn=2): second")
            sess3, _ = client.call_tool("cb_status", {"session_id": first["session_id"]})
            self.assertTrue(sess3["child_alive"])
        finally:
            client.close()

    def test_09_auto_without_explicit_cli_is_unavailable_not_fake_success(self) -> None:
        client = McpClient({"CB_BATON_BACKEND": "auto"})
        try:
            client.initialize()
            health, is_error = client.call_tool("cb_health", {"probe": True})
            self.assertFalse(is_error, health)
            self.assertFalse(health["ok"])
            self.assertFalse(health["ready_for_send"])
            self.assertEqual(health["backend"], "unavailable")
            self.assertFalse(health["cli"]["configured"])
            self.assertIn("CB_BATON_CLI", health["cli"]["error"])
            self.assertIs(health["auth_verified"], False)
            self.assertNotIn("probe", health)
            self.assertIn("CB_BATON_BACKEND=mock", health["hint"])
            payload, err = client.call_tool("cb_send", {"task": "x"})
            self.assertTrue(err, payload)
            self.assertEqual(payload["error"]["code"], "backend_unavailable")
        finally:
            client.close()

    def test_10_explicit_cli_path_acp_backend_and_banner_ignored(self) -> None:
        # This exercises the explicit `--acp` subprocess code path with the mock
        # executable; it is still NOT a real CodeBuddy Code CLI handshake.
        client = McpClient(
            {
                "CB_BATON_BACKEND": "acp",
                "CB_BATON_CLI": str(ROOT / "cb_baton" / "mock_acp.py"),
                "CB_BATON_CLI_ARGS_JSON": '["--acp"]',
                "CB_MOCK_BANNER": "1",
            }
        )
        try:
            client.initialize()
            health, is_error = client.call_tool("cb_health", {"probe": True})
            self.assertFalse(is_error, health)
            self.assertTrue(health["ok"], health)
            self.assertEqual(health["backend"], "acp")
            self.assertTrue(health["ready_for_send"])
            self.assertTrue(health["cli"]["usable"])
            self.assertIs(health["auth_verified"], False)
            self.assertTrue(health["probe"]["ok"])
            self.assertEqual(health["probe"]["agent"]["name"], "mock-codebuddy")
            serialized = json.dumps(health, ensure_ascii=False)
            self.assertNotIn("supersecret", serialized)
            self.assertNotIn("password=", serialized)
            self.assertNotIn("supersecret", "\n".join(client.stderr_lines))
            result, err = client.call_tool("cb_dispatch", {"task": "via-acp", "wait_timeout_s": 5})
            self.assertFalse(err, result)
            self.assertEqual(result["backend"], "acp")
            self.assertEqual(result["state"], "completed")
            self.assertEqual(result["final_text"], "MOCK_OK(turn=1): via-acp")
        finally:
            client.close()

    def test_12_probe_failure_marks_not_ready_and_auth_unverified(self) -> None:
        """A failed health probe must revoke ready_for_send (and never imply auth)."""
        with tempfile.TemporaryDirectory(prefix="cb-baton-bad-cli-") as cli_dir:
            fake_cli = Path(cli_dir) / "fake-codebuddy"
            fake_cli.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            fake_cli.chmod(0o755)
            client = McpClient(
                {
                    "CB_BATON_BACKEND": "acp",
                    "CB_BATON_CLI": str(fake_cli),
                }
            )
            try:
                client.initialize()
                health, is_error = client.call_tool("cb_health", {"probe": True})
                self.assertFalse(is_error, health)
                self.assertEqual(health["backend"], "acp")
                self.assertTrue(health["cli"]["usable"])
                self.assertTrue(health["roots_ok"])
                self.assertIs(health["auth_verified"], False)
                self.assertFalse(health["probe"]["ok"])
                self.assertIn("error", health["probe"])
                # Regression: config was ready, but initialize probe failed.
                self.assertFalse(health["ready_for_send"], health)
                self.assertFalse(health["ok"], health)

                config_only, is_error2 = client.call_tool("cb_health", {"probe": False})
                self.assertFalse(is_error2, config_only)
                self.assertIs(config_only["auth_verified"], False)
                self.assertTrue(config_only["ready_for_send"])
            finally:
                client.close()

    def test_11_shutdown_closes_running_child_process(self) -> None:
        pid_handle = tempfile.NamedTemporaryFile(prefix="cb-baton-pid-", delete=False)
        pid_path = pid_handle.name
        pid_handle.close()
        client = McpClient({"CB_BATON_WAIT_MAX_S": "5", "CB_MOCK_PID_FILE": pid_path})
        child_pid: int | None = None
        try:
            client.initialize()
            sent, err = client.call_tool("cb_send", {"task": "[slow:30] long"})
            self.assertFalse(err, sent)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    text = Path(pid_path).read_text(encoding="utf-8").strip()
                    if text:
                        child_pid = int(text)
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(0.02)
            self.assertIsNotNone(child_pid, "expected a live mock ACP child process")
            os.kill(child_pid, 0)  # alive before shutdown
            client.proc.stdin.close()  # EOF on MCP stdin -> server shutdown cleanup
            client.proc.wait(timeout=5)
            deadline = time.monotonic() + 2.0
            alive = True
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    alive = False
                    break
                except PermissionError:
                    break
                time.sleep(0.05)
            self.assertFalse(alive, f"child pid {child_pid} survived server shutdown")
            child_pid = None
        finally:
            if child_pid is not None:
                try:
                    os.kill(child_pid, 9)
                except OSError:
                    pass
            client.close()
            try:
                os.unlink(pid_path)
            except OSError:
                pass


class NativeApprovalMockTests(unittest.TestCase):
    """Exercise CB_BATON_APPROVAL=native via a test-only fake dialog runner."""

    def _start(
        self,
        control_dir: Path,
        *,
        mode: str = "gate",
        approval_timeout: str = "5",
    ) -> tuple[McpClient, dict[str, Path]]:
        files = {name: control_dir / f"{name}.txt" for name in ("release", "capture", "count", "marker")}
        env = {
            "CB_BATON_APPROVAL": "native",
            "CB_BATON_APPROVAL_TIMEOUT_S": approval_timeout,
            "CB_TEST_DIALOG_MODE": mode,
            "CB_TEST_DIALOG_RELEASE": str(files["release"]),
            "CB_TEST_DIALOG_CAPTURE": str(files["capture"]),
            "CB_TEST_DIALOG_COUNT": str(files["count"]),
            "CB_TEST_DIALOG_MARKER": str(files["marker"]),
        }
        client = McpClient(
            env,
            server_cmd=[sys.executable, str(ROOT / "tests" / "fake_dialog_server.py")],
        )
        return client, files

    def _wait_file(self, path: Path, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists() and path.read_text(encoding="utf-8").strip():
                return
            time.sleep(0.02)
        raise AssertionError(f"file did not appear: {path}")

    @staticmethod
    def _line_count(path: Path) -> int:
        if not path.exists():
            return 0
        return len([line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()])

    @staticmethod
    def _captures(path: Path) -> list[dict[str, Any]]:
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_native_allow_real_write_continue_and_update_merge(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-approval-") as control:
            control_dir = Path(control)
            client, files = self._start(control_dir)
            try:
                client.initialize()
                health, is_error = client.call_tool("cb_health", {"probe": False})
                self.assertFalse(is_error, health)
                self.assertEqual(health["approval"]["mode"], "native")
                self.assertTrue(health["approval"]["forwarding"])
                self.assertFalse(health["approval"]["auto_approve"])
                self.assertFalse(health["approval"]["persistent"])
                self.assertEqual(health["approval"]["default"], "reject")
                self.assertIs(health["auth_verified"], False)
                self.assertEqual(health["limits"]["approval_timeout_s"], 5.0)

                sent, err = client.call_tool("cb_send", {"task": "[permission-write] real form"})
                self.assertFalse(err, sent)
                self._wait_file(files["marker"])
                status, _ = client.call_tool("cb_status", {"run_id": sent["run_id"]})
                self.assertEqual(status["state"], "waiting_approval")
                pending = status["pending_approval"]
                self.assertEqual(pending["title"], "Write")
                self.assertEqual(pending["target"], "/absolute/placeholder/baton-check.txt")
                self.assertGreater(pending["remaining_ms"], 0)
                self.assertNotIn("final_text", status)

                captures = self._captures(files["capture"])
                self.assertEqual(len(captures), 1)
                message = captures[0]["message"]
                self.assertIn(f"工作目录: {client.project}", message)
                self.assertIn("操作: Write", message)
                self.assertIn("目标: /absolute/placeholder/baton-check.txt", message)
                self.assertIn('"file_path": "/absolute/placeholder/baton-check.txt"', message)
                self.assertIn('"content": "BATON-721"', message)
                self.assertEqual(captures[0]["timeout_s"], 5.0)

                files["release"].write_text("allow", encoding="utf-8")
                waited, ew = client.call_tool("cb_wait", {"run_id": sent["run_id"], "timeout_s": 5})
                self.assertFalse(ew, waited)
                self.assertFalse(waited["timed_out"])
                run = waited["ended"][0]
                self.assertEqual(run["state"], "completed")
                self.assertEqual(run["final_text"], "mock permission allow-executed")
                self.assertEqual(run["approval"]["decision"], "allow_once")
                self.assertEqual(run["approval"]["option_id"], "allow-once")
                self.assertEqual(run["approval"]["reason"], "user_allowed_once")
                self.assertEqual(run["approval"]["title"], "Write")
                self.assertNotIn("error", run)
                self.assertEqual(self._line_count(files["count"]), 1)

                # Same-id update supplies the details; permission request has only toolCallId.
                files["release"].unlink()
                files["marker"].unlink()
                sent2, err2 = client.call_tool(
                    "cb_send", {"task": "[permission-update] continue", "session_id": sent["session_id"]}
                )
                self.assertFalse(err2, sent2)
                self._wait_file(files["marker"])
                status2, _ = client.call_tool("cb_status", {"run_id": sent2["run_id"]})
                self.assertEqual(status2["state"], "waiting_approval")
                self.assertEqual(status2["pending_approval"]["title"], "Stored update operation")
                self.assertEqual(status2["pending_approval"]["target"], "/absolute/placeholder/from-update.txt")
                captures = self._captures(files["capture"])
                self.assertEqual(len(captures), 2, "every request must need a fresh dialog")
                message2 = captures[1]["message"]
                self.assertIn("操作: Stored update operation", message2)
                self.assertIn("目标: /absolute/placeholder/from-update.txt", message2)
                self.assertIn('"content": "UPDATED"', message2)
                files["release"].write_text("allow", encoding="utf-8")
                waited2, _ = client.call_tool("cb_wait", {"run_id": sent2["run_id"], "timeout_s": 5})
                self.assertEqual(waited2["ended"][0]["state"], "completed")
                self.assertEqual(waited2["ended"][0]["final_text"], "mock permission allow-executed")

                after, ea = client.call_tool(
                    "cb_dispatch", {"task": "after-approval", "session_id": sent["session_id"], "wait_timeout_s": 5}
                )
                self.assertFalse(ea, after)
                self.assertEqual(after["state"], "completed")
                self.assertEqual(after["final_text"], "MOCK_OK(turn=3): after-approval")
                self.assertEqual(self._line_count(files["count"]), 2)
            finally:
                client.close()

    def test_native_user_deny_and_non_explicit_allow_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-approval-") as control:
            client, files = self._start(Path(control))
            try:
                client.initialize()
                sent, err = client.call_tool("cb_send", {"task": "[permission] deny me"})
                self.assertFalse(err, sent)
                self._wait_file(files["marker"])
                files["release"].write_text("deny", encoding="utf-8")
                waited, _ = client.call_tool("cb_wait", {"run_id": sent["run_id"], "timeout_s": 5})
                run = waited["ended"][0]
                self.assertEqual(run["state"], "failed")
                self.assertEqual(run["error"]["code"], "approval_required")
                self.assertEqual(run["final_text"], "mock permission denied")
                self.assertEqual(run["approval"]["decision"], "reject")
                self.assertEqual(run["approval"]["option_id"], "reject-once")
                self.assertEqual(run["approval"]["reason"], "user_rejected")
                self.assertNotIn("allow-executed", run["final_text"])
            finally:
                client.close()

        with tempfile.TemporaryDirectory(prefix="cb-baton-approval-") as control:
            client, _ = self._start(Path(control), mode="bad_allow")
            try:
                client.initialize()
                run, err = client.call_tool("cb_dispatch", {"task": "[permission] bad allow", "wait_timeout_s": 5})
                self.assertFalse(err, run)
                self.assertEqual(run["state"], "failed")
                self.assertEqual(run["error"]["code"], "approval_required")
                self.assertEqual(run["approval"]["decision"], "reject")
                self.assertEqual(run["approval"]["reason"], "dialog_failed")
                self.assertEqual(run["final_text"], "mock permission denied")
                self.assertNotIn("allow-executed", run["final_text"])
            finally:
                client.close()

    def test_native_timeout_and_late_allow_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-approval-") as control:
            client, files = self._start(Path(control), approval_timeout="0.2")
            try:
                client.initialize()
                started = time.monotonic()
                run, err = client.call_tool("cb_dispatch", {"task": "[permission] timeout", "wait_timeout_s": 5})
                elapsed = time.monotonic() - started
                self.assertFalse(err, run)
                self.assertLess(elapsed, 2.0)
                self.assertEqual(run["state"], "failed")
                self.assertEqual(run["error"]["code"], "approval_required")
                self.assertEqual(run["approval"]["decision"], "cancelled")
                self.assertEqual(run["approval"]["reason"], "dialog_timeout")
                self.assertEqual(run["final_text"], "mock permission cancelled")
                self.assertNotIn("pending_approval", run)
                self.assertEqual(self._line_count(files["count"]), 1)
                self.assertEqual(self._captures(files["capture"])[0]["timeout_s"], 0.2)
            finally:
                client.close()

        with tempfile.TemporaryDirectory(prefix="cb-baton-approval-") as control:
            client, _ = self._start(Path(control), mode="late_allow", approval_timeout="0.15")
            try:
                client.initialize()
                run, err = client.call_tool("cb_dispatch", {"task": "[permission] late allow", "wait_timeout_s": 5})
                self.assertFalse(err, run)
                self.assertEqual(run["state"], "failed")
                self.assertEqual(run["error"]["code"], "approval_required")
                self.assertEqual(run["approval"]["decision"], "cancelled")
                self.assertEqual(run["approval"]["reason"], "dialog_timeout")
                self.assertEqual(run["final_text"], "mock permission cancelled")
                self.assertNotIn("allow-executed", run["final_text"])
            finally:
                client.close()

    def test_native_cancel_waiting_approval_and_continue(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-approval-") as control:
            client, files = self._start(Path(control))
            try:
                client.initialize()
                sent, err = client.call_tool("cb_send", {"task": "[permission] cancel me"})
                self.assertFalse(err, sent)
                self._wait_file(files["marker"])
                before, _ = client.call_tool("cb_status", {"run_id": sent["run_id"]})
                self.assertEqual(before["state"], "waiting_approval")
                self.assertIn("pending_approval", before)
                started = time.monotonic()
                cancelled, ec = client.call_tool("cb_cancel", {"run_id": sent["run_id"]})
                self.assertFalse(ec, cancelled)
                self.assertLess(time.monotonic() - started, 2.0)
                self.assertEqual(cancelled["state"], "cancelled")
                self.assertEqual(cancelled["error"]["code"], "cancelled")
                self.assertEqual(cancelled["approval"]["decision"], "cancelled")
                self.assertNotIn("pending_approval", cancelled)
                after_status, _ = client.call_tool("cb_status", {"run_id": sent["run_id"]})
                self.assertEqual(after_status["state"], "cancelled")
                self.assertNotIn("pending_approval", after_status)

                after, ea = client.call_tool(
                    "cb_dispatch", {"task": "after-cancel", "session_id": sent["session_id"], "wait_timeout_s": 5}
                )
                self.assertFalse(ea, after)
                self.assertEqual(after["state"], "completed")
                self.assertEqual(after["final_text"], "MOCK_OK(turn=2): after-cancel")
            finally:
                client.close()

    def test_native_missing_ambiguous_and_wrong_session_never_show_dialog(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-approval-") as control:
            client, files = self._start(Path(control))
            try:
                client.initialize()
                cases = [
                    ("[permission-missing] no details", "details_missing", "mock permission denied"),
                    ("[permission-ambiguous] two allow_once", "ambiguous_options", "mock permission denied"),
                    ("[permission-wrong-session] wrong sid", "session_mismatch", "mock permission cancelled"),
                ]
                for task, reason, text in cases:
                    run, err = client.call_tool("cb_dispatch", {"task": task, "wait_timeout_s": 5})
                    self.assertFalse(err, run)
                    self.assertEqual(run["state"], "failed", run)
                    self.assertEqual(run["error"]["code"], "approval_required", run)
                    self.assertEqual(run["approval"]["reason"], reason, run)
                    self.assertEqual(run["final_text"], text, run)
                    self.assertNotIn("allow-executed", run["final_text"])
                self.assertEqual(self._line_count(files["count"]), 0)
                self.assertFalse(files["marker"].exists())
                self.assertFalse(files["capture"].exists())
            finally:
                client.close()


class HybridApprovalTests(unittest.TestCase):
    def _start(
        self,
        control_dir: Path,
        *,
        extra_env: dict[str, str] | None = None,
        dialog_mode: str = "deny",
        approval_timeout: str = "5",
        approval_mode: str = "hybrid",
    ) -> tuple[McpClient, dict[str, Path]]:
        files = {
            name: control_dir / f"{name}.txt"
            for name in ("release", "capture", "count", "marker")
        }
        env = {
            "CB_BATON_APPROVAL": approval_mode,
            "CB_BATON_APPROVAL_TIMEOUT_S": approval_timeout,
            "CB_TEST_DIALOG_MODE": dialog_mode,
            "CB_TEST_DIALOG_RELEASE": str(files["release"]),
            "CB_TEST_DIALOG_CAPTURE": str(files["capture"]),
            "CB_TEST_DIALOG_COUNT": str(files["count"]),
            "CB_TEST_DIALOG_MARKER": str(files["marker"]),
        }
        if extra_env:
            env.update(extra_env)
        client = McpClient(
            env,
            server_cmd=[sys.executable, str(ROOT / "tests" / "fake_dialog_server.py")],
        )
        return client, files

    @staticmethod
    def _line_count(path: Path) -> int:
        if not path.exists():
            return 0
        return len([line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()])

    @staticmethod
    def _captures(path: Path) -> list[dict[str, Any]]:
        if not path.exists():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_hybrid_auto_allows_safe_read_and_new_small_write(self) -> None:
        capabilities = {"elicitation": {"form": {}}}
        with tempfile.TemporaryDirectory(prefix="cb-baton-hybrid-") as control:
            client, files = self._start(
                Path(control),
                extra_env={
                    "CB_MOCK_PERMISSION_TOOL": "Read",
                    "CB_MOCK_PERMISSION_RAW_INPUT": json.dumps(
                        {"file_path": "{cwd}/safe.md"}
                    ),
                },
            )
            try:
                client.initialize(capabilities)
                (client.project / "safe.md").write_text("ordinary docs\n", encoding="utf-8")
                payload, is_error = client.call_tool(
                    "cb_dispatch",
                    {"task": "[permission-custom] safe read", "wait_timeout_s": 5},
                )
                self.assertFalse(is_error, payload)
                self.assertEqual(payload["state"], "completed")
                self.assertEqual(payload["approval"]["decision"], "auto_allow_once")
                self.assertIn("safe_read_document", payload["approval"]["reason"])
                self.assertEqual(payload["approval"]["option_id"], "allow-once")
                self.assertEqual(self._line_count(files["count"]), 0)
                self.assertEqual(client.elicitation_requests, [])
                health, _ = client.call_tool("cb_health", {"probe": False})
                self.assertEqual(health["approval"]["mode"], "hybrid")
                self.assertEqual(health["approval"]["manual_channel"], "elicitation_for_active_cb_dispatch_else_native")
                self.assertTrue(health["approval"]["policy"]["hybrid"])
                self.assertTrue(health["approval"]["policy"]["auto_allow_safe_read_documents"])
                self.assertTrue(
                    health["approval"]["policy"]["auto_allow_new_small_write_documents"]
                )
                self.assertFalse(health["approval"]["auto_approve"])
                self.assertTrue(health["approval"]["forwarding"])
                self.assertTrue(
                    health["approval"]["client_capabilities"]["form_elicitation"]
                )
                self.assertTrue(health["approval"]["client_capabilities"]["elicitation"])
            finally:
                client.close()

        with tempfile.TemporaryDirectory(prefix="cb-baton-hybrid-") as control:
            client, files = self._start(
                Path(control),
                extra_env={
                    "CB_MOCK_PERMISSION_TOOL": "Write",
                    "CB_MOCK_PERMISSION_RAW_INPUT": json.dumps(
                        {"file_path": "{cwd}/new-doc.md", "content": "new small text"}
                    ),
                },
            )
            try:
                client.initialize(capabilities)
                self.assertFalse((client.project / "new-doc.md").exists())
                payload, is_error = client.call_tool(
                    "cb_dispatch",
                    {"task": "[permission-custom] safe new write", "wait_timeout_s": 5},
                )
                self.assertFalse(is_error, payload)
                self.assertEqual(payload["state"], "completed")
                self.assertEqual(payload["approval"]["decision"], "auto_allow_once")
                self.assertIn("new_safe_document", payload["approval"]["reason"])
                self.assertEqual(self._line_count(files["count"]), 0)
                self.assertEqual(client.elicitation_requests, [])
            finally:
                client.close()

        # _meta may be carried on params instead of toolCall in real ACP.
        with tempfile.TemporaryDirectory(prefix="cb-baton-hybrid-") as control:
            client, files = self._start(
                Path(control),
                extra_env={
                    "CB_MOCK_PERMISSION_TOOL": "Read",
                    "CB_MOCK_PERMISSION_META_STYLE": "params",
                    "CB_MOCK_PERMISSION_RAW_INPUT": json.dumps(
                        {"file_path": "{cwd}/README.md"}
                    ),
                },
            )
            try:
                client.initialize(capabilities)
                payload, is_error = client.call_tool(
                    "cb_dispatch",
                    {"task": "[permission-custom] params meta read", "wait_timeout_s": 5},
                )
                self.assertFalse(is_error, payload)
                self.assertEqual(payload["state"], "completed")
                self.assertEqual(payload["approval"]["decision"], "auto_allow_once")
                self.assertEqual(self._line_count(files["count"]), 0)
                self.assertEqual(client.elicitation_requests, [])
            finally:
                client.close()

    def test_hybrid_high_risk_goes_to_elicitation_and_requires_explicit_confirm(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-hybrid-") as control:
            client, files = self._start(
                Path(control),
                extra_env={
                    "CB_MOCK_PERMISSION_TOOL": "Read",
                    "CB_MOCK_PERMISSION_RAW_INPUT": json.dumps(
                        {"file_path": "{cwd}/.hidden.md"}
                    ),
                },
            )
            try:
                client.initialize({"elicitation": {"form": {}}})
                (client.project / ".hidden.md").write_text("hidden\n", encoding="utf-8")
                client.elicitation_handler = lambda request: {
                    "action": "accept",
                    "content": {"allow_once": True},
                }
                payload, is_error = client.call_tool(
                    "cb_dispatch",
                    {"task": "[permission-custom] hidden manual", "wait_timeout_s": 5},
                )
                self.assertFalse(is_error, payload)
                self.assertEqual(payload["state"], "completed")
                self.assertEqual(payload["approval"]["decision"], "allow_once")
                self.assertEqual(payload["approval"]["reason"], "user_allowed_once")
                self.assertEqual(self._line_count(files["count"]), 0)
                self.assertEqual(len(client.elicitation_requests), 1)
                request = client.wait_elicitation()
                self.assertEqual(request["method"], "elicitation/create")
                params = request["params"]
                message = params["message"]
                self.assertIn(f"工作目录: {client.project}", message)
                self.assertIn("操作: Read", message)
                self.assertIn(f"目标: {client.project / '.hidden.md'}", message)
                self.assertIn("参数:", message)
                self.assertIn(".hidden.md", message)
                schema = params["requestedSchema"]
                self.assertEqual(schema["type"], "object")
                self.assertEqual(schema["properties"]["allow_once"]["type"], "boolean")
                self.assertEqual(schema["required"], ["allow_once"])
            finally:
                client.close()

    def test_hybrid_reject_cancel_timeout_error_never_fallback_to_native(self) -> None:
        cases: list[tuple[str, Any, str, str, str, str]] = [
            (
                "decline",
                lambda request: {"action": "decline"},
                "failed",
                "approval_required",
                "reject",
                "elicitation_declined",
            ),
            (
                "accept_false",
                lambda request: {"action": "accept", "content": {"allow_once": False}},
                "failed",
                "approval_required",
                "reject",
                "elicitation_rejected",
            ),
            (
                "accept_empty",
                lambda request: {"action": "accept", "content": {}},
                "failed",
                "approval_required",
                "reject",
                "elicitation_rejected",
            ),
            (
                "accept_alias",
                lambda request: {"action": "accept", "content": {"confirm": True}},
                "failed",
                "approval_required",
                "reject",
                "elicitation_rejected",
            ),
            (
                "accept_extra_key",
                lambda request: {
                    "action": "accept",
                    "content": {"allow_once": True, "extra": True},
                },
                "failed",
                "approval_required",
                "reject",
                "elicitation_rejected",
            ),
            (
                "accept_nonbool",
                lambda request: {"action": "accept", "content": {"allow_once": 1}},
                "failed",
                "approval_required",
                "reject",
                "elicitation_rejected",
            ),
            (
                "client_cancel",
                lambda request: {"action": "cancel"},
                "failed",
                "approval_required",
                "cancelled",
                "elicitation_cancelled",
            ),
            (
                "error",
                lambda request: {
                    "__error__": {"code": -32603, "message": "client failure"}
                },
                "failed",
                "approval_required",
                "reject",
                "elicitation_failed",
            ),
            (
                "timeout",
                lambda request: None,
                "failed",
                "approval_required",
                "cancelled",
                "elicitation_timeout",
            ),
        ]
        for name, handler, expected_state, expected_code, expected_decision, expected_reason in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory(
                prefix="cb-baton-hybrid-"
            ) as control:
                client, files = self._start(
                    Path(control),
                    approval_timeout="0.3" if name == "timeout" else "5",
                )
                try:
                    client.initialize({"elicitation": {"form": {}}})
                    client.elicitation_handler = handler
                    started = time.monotonic()
                    payload, is_error = client.call_tool(
                        "cb_dispatch",
                        {"task": "[permission-write] high risk", "wait_timeout_s": 5},
                    )
                    elapsed = time.monotonic() - started
                    self.assertFalse(is_error, payload)
                    self.assertEqual(payload["state"], expected_state, name)
                    self.assertEqual(payload["error"]["code"], expected_code, name)
                    self.assertEqual(payload["approval"]["decision"], expected_decision, name)
                    self.assertIn(expected_reason, payload["approval"]["reason"], name)
                    self.assertEqual(self._line_count(files["count"]), 0, name)
                    self.assertEqual(len(client.elicitation_requests), 1, name)
                    if name == "timeout":
                        self.assertLess(elapsed, 3.0)
                    health, _ = client.call_tool("cb_health", {"probe": False})
                    self.assertEqual(health["active_runs"], 0)
                finally:
                    client.close()

    def test_hybrid_run_cancel_while_waiting_for_elicitation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-hybrid-") as control:
            client, files = self._start(Path(control), approval_timeout="10")
            try:
                client.initialize({"elicitation": {"form": {}}})
                release = threading.Event()

                def blocking_handler(request: dict[str, Any]) -> dict[str, Any]:
                    release.wait(5.0)
                    return {"action": "accept", "content": {"allow_once": True}}

                client.elicitation_handler = blocking_handler
                result_box: dict[str, Any] = {}

                def run_dispatch() -> None:
                    result_box["value"] = client.call_tool(
                        "cb_dispatch",
                        {"task": "[permission-write] cancel while waiting", "wait_timeout_s": 10},
                        timeout=15.0,
                    )

                worker = threading.Thread(target=run_dispatch, daemon=True)
                worker.start()
                client.wait_elicitation(timeout=5.0)
                status, _ = client.call_tool("cb_status", {})
                active = status["active_runs"]
                self.assertEqual(len(active), 1)
                run_id = active[0]["run_id"]
                cancelled, cancel_err = client.call_tool("cb_cancel", {"run_id": run_id})
                self.assertFalse(cancel_err, cancelled)
                release.set()
                worker.join(timeout=5.0)
                self.assertFalse(worker.is_alive())
                payload, is_error = result_box["value"]
                self.assertFalse(is_error, payload)
                self.assertEqual(payload["state"], "cancelled")
                self.assertEqual(payload["error"]["code"], "cancelled")
                self.assertEqual(self._line_count(files["count"]), 0)
                self.assertEqual(len(client.elicitation_requests), 1)
            finally:
                client.close()

    def test_hybrid_elicitation_expires_when_cb_dispatch_times_out(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-hybrid-") as control:
            client, files = self._start(Path(control), approval_timeout="5")
            try:
                client.initialize({"elicitation": {"form": {}}})
                release = threading.Event()
                requested = threading.Event()

                def late_accept_handler(request: dict[str, Any]) -> dict[str, Any]:
                    requested.set()
                    release.wait(5.0)
                    return {"action": "accept", "content": {"allow_once": True}}

                client.elicitation_handler = late_accept_handler
                box: dict[str, Any] = {}

                def run_dispatch() -> None:
                    box["value"] = client.call_tool(
                        "cb_dispatch",
                        {
                            "task": "[permission-write] expires on dispatch timeout",
                            "wait_timeout_s": 0.8,
                        },
                        timeout=10.0,
                    )

                worker = threading.Thread(target=run_dispatch, daemon=True)
                worker.start()
                client.wait_elicitation(timeout=5.0)
                self.assertTrue(requested.wait(timeout=1.0))
                worker.join(timeout=5.0)
                self.assertFalse(worker.is_alive())
                payload, is_error = box["value"]
                self.assertFalse(is_error, payload)
                self.assertTrue(payload["wait_timed_out"], payload)
                self.assertEqual(payload["state"], "waiting_approval")
                run_id = payload["run_id"]

                # The user accepts the form only after cb_dispatch has timed
                # out.  The expired form must never allow the tool.
                release.set()
                waited, wait_err = client.call_tool(
                    "cb_wait", {"run_id": run_id, "timeout_s": 5}
                )
                self.assertFalse(wait_err, waited)
                self.assertFalse(waited["timed_out"])
                ended = waited["ended"][0]
                self.assertEqual(ended["state"], "failed")
                self.assertEqual(ended["error"]["code"], "approval_required")
                self.assertEqual(ended["approval"]["decision"], "reject")
                self.assertIn("elicitation_expired", ended["approval"]["reason"])
                self.assertNotIn("allow-executed", ended.get("final_text", ""))
                self.assertEqual(self._line_count(files["count"]), 0)
                self.assertEqual(len(client.elicitation_requests), 1)
            finally:
                client.close()

    def test_hybrid_native_fallback_and_existing_modes_preserved(self) -> None:
        # No client form capability: native dialog fallback keeps working.
        with tempfile.TemporaryDirectory(prefix="cb-baton-hybrid-") as control:
            client, files = self._start(Path(control), dialog_mode="allow")
            try:
                client.initialize()
                payload, is_error = client.call_tool(
                    "cb_dispatch",
                    {"task": "[permission-write] unsupported client", "wait_timeout_s": 5},
                )
                self.assertFalse(is_error, payload)
                self.assertEqual(payload["state"], "completed")
                self.assertEqual(payload["approval"]["decision"], "allow_once")
                self.assertEqual(self._line_count(files["count"]), 1)
                captures = self._captures(files["capture"])
                self.assertEqual(len(captures), 1)
                self.assertIn("操作: Write", captures[0]["message"])
                self.assertEqual(client.elicitation_requests, [])
                health, _ = client.call_tool("cb_health", {"probe": False})
                self.assertFalse(
                    health["approval"]["client_capabilities"]["form_elicitation"]
                )
            finally:
                client.close()

        # Client supports form elicitation but uses async cb_send (no active
        # associated cb_dispatch tools/call): also native fallback.
        with tempfile.TemporaryDirectory(prefix="cb-baton-hybrid-") as control:
            client, files = self._start(Path(control), dialog_mode="allow")
            try:
                client.initialize({"elicitation": {"form": {}}})
                sent, send_err = client.call_tool(
                    "cb_send", {"task": "[permission-write] async fallback"}
                )
                self.assertFalse(send_err, sent)
                waited, wait_err = client.call_tool(
                    "cb_wait", {"run_id": sent["run_id"], "timeout_s": 5}
                )
                self.assertFalse(wait_err, waited)
                self.assertEqual(waited["ended"][0]["state"], "completed")
                self.assertEqual(self._line_count(files["count"]), 1)
                self.assertEqual(client.elicitation_requests, [])
            finally:
                client.close()

        # native and reject modes are preserved unchanged.
        with tempfile.TemporaryDirectory(prefix="cb-baton-hybrid-") as control:
            client, files = self._start(
                Path(control), approval_mode="native", dialog_mode="allow"
            )
            try:
                client.initialize({"elicitation": {"form": {}}})
                payload, is_error = client.call_tool(
                    "cb_dispatch",
                    {"task": "[permission-write] native still native", "wait_timeout_s": 5},
                )
                self.assertFalse(is_error, payload)
                self.assertEqual(payload["state"], "completed")
                self.assertEqual(self._line_count(files["count"]), 1)
                self.assertEqual(client.elicitation_requests, [])
                health, _ = client.call_tool("cb_health", {"probe": False})
                self.assertEqual(health["approval"]["mode"], "native")
                self.assertTrue(health["approval"]["forwarding"])
                self.assertFalse(health["approval"]["policy"]["hybrid"])
            finally:
                client.close()

        with tempfile.TemporaryDirectory(prefix="cb-baton-hybrid-") as control:
            client, files = self._start(
                Path(control),
                approval_mode="reject",
                dialog_mode="allow",
                extra_env={
                    "CB_MOCK_PERMISSION_TOOL": "Read",
                    "CB_MOCK_PERMISSION_RAW_INPUT": json.dumps(
                        {"file_path": "{cwd}/safe.md"}
                    ),
                },
            )
            try:
                client.initialize({"elicitation": {"form": {}}})
                (client.project / "safe.md").write_text("safe\n", encoding="utf-8")
                payload, is_error = client.call_tool(
                    "cb_dispatch",
                    {"task": "[permission-custom] reject no auto", "wait_timeout_s": 5},
                )
                self.assertFalse(is_error, payload)
                self.assertEqual(payload["state"], "failed")
                self.assertEqual(payload["error"]["code"], "approval_required")
                self.assertEqual(payload["approval"]["decision"], "reject")
                self.assertIn("mode_reject", payload["approval"]["reason"])
                self.assertEqual(self._line_count(files["count"]), 0)
                self.assertEqual(client.elicitation_requests, [])
            finally:
                client.close()

    def test_hybrid_health_capabilities_legacy_form_and_url_only(self) -> None:
        for capabilities, expected in [
            ({"elicitation": {"form": {}}}, True),
            ({"elicitation": {}}, True),
            ({"elicitation": {"url": {}}}, False),
            ({"elicitation": {"form": False}}, False),
            ({}, False),
        ]:
            with self.subTest(capabilities=capabilities), tempfile.TemporaryDirectory(
                prefix="cb-baton-hybrid-"
            ) as control:
                client, _files = self._start(Path(control))
                try:
                    client.initialize(capabilities)
                    health, _ = client.call_tool("cb_health", {"probe": False})
                    caps = health["approval"]["client_capabilities"]
                    self.assertEqual(caps["form_elicitation"], expected)
                    self.assertEqual(caps["elicitation"], expected)
                    self.assertTrue(caps["initialized"])
                    self.assertEqual(
                        caps["elicitation_declared"], "elicitation" in capabilities
                    )
                finally:
                    client.close()


class WorkspaceSessionSchedulingTests(unittest.TestCase):
    def test_list_workspaces_stable_short_ids_and_multi_root(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-ws-a-") as d1, tempfile.TemporaryDirectory(
            prefix="cb-baton-ws-b-"
        ) as d2:
            r1 = Path(d1).resolve()
            r2 = Path(d2).resolve()
            roots = os.pathsep.join([str(r1), str(r2)])
            client = McpClient({"CB_BATON_ROOTS": roots})
            try:
                client.initialize()
                got, err = client.call_tool("cb_list_workspaces", {})
                self.assertFalse(err, got)
                workspaces = got["workspaces"]
                self.assertEqual(len(workspaces), 2)
                self.assertEqual([w["path"] for w in workspaces], [str(r1), str(r2)])
                self.assertEqual([w["name"] for w in workspaces], [r1.name, r2.name])
                ids = [w["workspace_id"] for w in workspaces]
                self.assertNotEqual(ids[0], ids[1])
                for wid in ids:
                    self.assertTrue(wid.startswith("ws_"))
                    self.assertGreaterEqual(len(wid), 8)
                again, _ = client.call_tool("cb_list_workspaces", {})
                self.assertEqual([w["workspace_id"] for w in again["workspaces"]], ids)
            finally:
                client.close()

            client2 = McpClient({"CB_BATON_ROOTS": roots})
            try:
                client2.initialize()
                got2, _ = client2.call_tool("cb_list_workspaces", {})
                self.assertEqual([w["workspace_id"] for w in got2["workspaces"]], ids)
            finally:
                client2.close()

    def test_workspace_reuse_new_session_filters_and_no_content(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            workspaces, _ = client.call_tool("cb_list_workspaces", {})
            ws = workspaces["workspaces"][0]
            ws_id = ws["workspace_id"]
            self.assertEqual(ws["path"], str(client.project))

            initial, _ = client.call_tool("cb_list_sessions", {})
            self.assertEqual(initial["sessions"], [])

            first, e1 = client.call_tool(
                "cb_dispatch", {"task": "SECRET_CANARY_A", "workspace_id": ws_id, "wait_timeout_s": 5}
            )
            self.assertFalse(e1, first)
            self.assertEqual(first["state"], "completed")
            self.assertFalse(first["continued_session"])
            self.assertIn("SECRET_CANARY_A", first["final_text"])
            session_a = first["session_id"]

            listed, el = client.call_tool("cb_list_sessions", {"workspace_id": ws_id})
            self.assertFalse(el, listed)
            self.assertEqual(len(listed["sessions"]), 1)
            row = listed["sessions"][0]
            self.assertEqual(
                set(row.keys()),
                {
                    "session_id",
                    "workspace_id",
                    "cwd",
                    "title",
                    "busy",
                    "active_run_id",
                    "last_run_id",
                    "last_run_state",
                },
            )
            self.assertEqual(row["session_id"], session_a)
            self.assertEqual(row["workspace_id"], ws_id)
            self.assertEqual(row["cwd"], str(client.project))
            self.assertFalse(row["busy"])
            self.assertIsNone(row["title"])
            self.assertIsNone(row["active_run_id"])
            self.assertEqual(row["last_run_id"], first["run_id"])
            self.assertEqual(row["last_run_state"], "completed")
            serialized = json.dumps(listed, ensure_ascii=False)
            self.assertNotIn("SECRET_CANARY_A", serialized)
            self.assertNotIn("MOCK_OK", serialized)
            self.assertNotIn("final_text", serialized)
            self.assertNotIn("progress_text", serialized)

            reused, e2 = client.call_tool(
                "cb_dispatch", {"task": "reused", "workspace_id": ws_id, "wait_timeout_s": 5}
            )
            self.assertFalse(e2, reused)
            self.assertTrue(reused["continued_session"])
            self.assertEqual(reused["session_id"], session_a)
            self.assertEqual(reused["final_text"], "MOCK_OK(turn=2): reused")

            fresh, e3 = client.call_tool(
                "cb_dispatch",
                {"task": "fresh", "workspace_id": ws_id, "new_session": True, "wait_timeout_s": 5},
            )
            self.assertFalse(e3, fresh)
            self.assertFalse(fresh["continued_session"])
            session_b = fresh["session_id"]
            self.assertNotEqual(session_b, session_a)
            listed2, _ = client.call_tool("cb_list_sessions", {"workspace_id": ws_id})
            self.assertEqual([s["session_id"] for s in listed2["sessions"]], [session_b, session_a])

            explicit_reuse, e4 = client.call_tool(
                "cb_dispatch",
                {"task": "explicit-reuse", "workspace_id": ws_id, "new_session": False, "wait_timeout_s": 5},
            )
            self.assertFalse(e4, explicit_reuse)
            self.assertTrue(explicit_reuse["continued_session"])
            self.assertEqual(explicit_reuse["session_id"], session_b)
            self.assertEqual(explicit_reuse["final_text"], "MOCK_OK(turn=2): explicit-reuse")

            limited, _ = client.call_tool("cb_list_sessions", {"workspace_id": ws_id, "limit": 1})
            self.assertEqual([s["session_id"] for s in limited["sessions"]], [session_b])
            for bad_limit in (0, 201, True, "2"):
                bad, eb = client.call_tool("cb_list_sessions", {"limit": bad_limit})
                self.assertTrue(eb, bad)
                self.assertEqual(bad["error"]["code"], "invalid_params")
            bad_ws, ebw = client.call_tool("cb_list_sessions", {"workspace_id": "ws_missing"})
            self.assertTrue(ebw, bad_ws)
            self.assertEqual(bad_ws["error"]["code"], "workspace_not_found")

            subdir = client.project / "sub"
            subdir.mkdir()
            sub1, _ = client.call_tool(
                "cb_dispatch",
                {"task": "sub-one", "workspace_id": ws_id, "cwd": str(subdir), "wait_timeout_s": 5},
            )
            self.assertFalse(sub1["continued_session"])
            session_c = sub1["session_id"]
            sub2, _ = client.call_tool(
                "cb_dispatch",
                {"task": "sub-two", "workspace_id": ws_id, "cwd": str(subdir), "wait_timeout_s": 5},
            )
            self.assertTrue(sub2["continued_session"])
            self.assertEqual(sub2["session_id"], session_c)
            self.assertEqual(sub2["final_text"], "MOCK_OK(turn=2): sub-two")

            by_cwd, _ = client.call_tool("cb_list_sessions", {"cwd": str(subdir)})
            self.assertEqual([s["session_id"] for s in by_cwd["sessions"]], [session_c])
            root_cwd, _ = client.call_tool(
                "cb_list_sessions", {"workspace_id": ws_id, "cwd": str(client.project)}
            )
            self.assertEqual([s["session_id"] for s in root_cwd["sessions"]], [session_b, session_a])
            all_ws, _ = client.call_tool("cb_list_sessions", {"workspace_id": ws_id})
            self.assertEqual([s["session_id"] for s in all_ws["sessions"]][0], session_c)
            self.assertEqual(len(all_ws["sessions"]), 3)
            sub_limited, _ = client.call_tool(
                "cb_list_sessions", {"workspace_id": ws_id, "cwd": str(subdir), "limit": 1}
            )
            self.assertEqual([s["session_id"] for s in sub_limited["sessions"]], [session_c])

            outside = tempfile.TemporaryDirectory(prefix="cb-baton-outside-")
            try:
                bad_cwd, ebc = client.call_tool("cb_list_sessions", {"cwd": outside.name})
                self.assertTrue(ebc, bad_cwd)
                self.assertEqual(bad_cwd["error"]["code"], "root_not_allowed")
            finally:
                outside.cleanup()

            conflict, ec = client.call_tool(
                "cb_send", {"task": "x", "session_id": session_a, "new_session": True}
            )
            self.assertTrue(ec, conflict)
            self.assertEqual(conflict["error"]["code"], "conflicting_inputs")
            no_ws, enw = client.call_tool("cb_send", {"task": "x", "new_session": False})
            self.assertTrue(enw, no_ws)
            self.assertEqual(no_ws["error"]["code"], "new_session_requires_workspace")
            bad_flag, ebf = client.call_tool("cb_send", {"task": "x", "new_session": "yes"})
            self.assertTrue(ebf, bad_flag)
            self.assertEqual(bad_flag["error"]["code"], "invalid_params")
            missing_ws, emw = client.call_tool("cb_send", {"task": "x", "workspace_id": "ws_missing"})
            self.assertTrue(emw, missing_ws)
            self.assertEqual(missing_ws["error"]["code"], "workspace_not_found")

            # Legacy calls without workspace_id/session_id still create fresh sessions.
            legacy1, _ = client.call_tool("cb_dispatch", {"task": "legacy-one", "wait_timeout_s": 5})
            legacy2, _ = client.call_tool("cb_dispatch", {"task": "legacy-two", "wait_timeout_s": 5})
            self.assertFalse(legacy1["continued_session"])
            self.assertFalse(legacy2["continued_session"])
            self.assertNotEqual(legacy1["session_id"], legacy2["session_id"])
        finally:
            client.close()

    def test_busy_workspace_new_session_and_parallel_sends_do_not_mix(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            ws_id = client.call_tool("cb_list_workspaces", {})[0]["workspaces"][0]["workspace_id"]
            slow, es = client.call_tool(
                "cb_send", {"task": "[slow:0.8] busy-one", "workspace_id": ws_id}
            )
            self.assertFalse(es, slow)
            self.assertFalse(slow["continued_session"])
            quick, eq = client.call_tool(
                "cb_send", {"task": "quick-while-busy", "workspace_id": ws_id}
            )
            self.assertFalse(eq, quick)
            self.assertFalse(quick["continued_session"])
            self.assertNotEqual(quick["session_id"], slow["session_id"])

            quick_done, _ = client.call_tool("cb_wait", {"run_id": quick["run_id"], "timeout_s": 5})
            self.assertFalse(quick_done["timed_out"], quick_done)
            self.assertEqual(quick_done["ended"][0]["final_text"], "MOCK_OK(turn=1): quick-while-busy")
            slow_status, _ = client.call_tool("cb_status", {"run_id": slow["run_id"]})
            self.assertEqual(slow_status["state"], "running")

            rows, _ = client.call_tool("cb_list_sessions", {"workspace_id": ws_id})
            self.assertEqual(len(rows["sessions"]), 2)
            by_sid = {r["session_id"]: r for r in rows["sessions"]}
            self.assertTrue(by_sid[slow["session_id"]]["busy"])
            self.assertEqual(by_sid[slow["session_id"]]["active_run_id"], slow["run_id"])
            self.assertEqual(by_sid[slow["session_id"]]["last_run_id"], slow["run_id"])
            self.assertIn(by_sid[slow["session_id"]]["last_run_state"], ("queued", "running"))
            self.assertFalse(by_sid[quick["session_id"]]["busy"])
            self.assertEqual(by_sid[quick["session_id"]]["last_run_state"], "completed")
            serialized_rows = json.dumps(rows, ensure_ascii=False)
            self.assertNotIn("quick-while-busy", serialized_rows)
            self.assertNotIn("busy-one", serialized_rows)

            slow_done, _ = client.call_tool("cb_wait", {"run_id": slow["run_id"], "timeout_s": 5})
            self.assertFalse(slow_done["timed_out"])
            self.assertEqual(slow_done["ended"][0]["final_text"], "slow-working done")

            # Simultaneous sends from two threads must reserve different idle sessions.
            barrier = threading.Barrier(2)
            results: list[tuple[dict[str, Any], bool]] = []
            errors: list[BaseException] = []
            lock = threading.Lock()

            def race(task: str) -> None:
                try:
                    barrier.wait(timeout=3)
                    out = client.call_tool("cb_send", {"task": task, "workspace_id": ws_id})
                    with lock:
                        results.append(out)
                except BaseException as exc:
                    with lock:
                        errors.append(exc)

            threads = [
                threading.Thread(target=race, args=("[slow:0.4] race-one",), daemon=True),
                threading.Thread(target=race, args=("[slow:0.4] race-two",), daemon=True),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
            self.assertFalse(errors, errors)
            self.assertEqual(len(results), 2)
            for payload, is_err in results:
                self.assertFalse(is_err, payload)
                self.assertTrue(payload["continued_session"])
            race_sessions = [payload["session_id"] for payload, _ in results]
            self.assertEqual(len(set(race_sessions)), 2, race_sessions)
            race_run_ids = [payload["run_id"] for payload, _ in results]
            for run_id in race_run_ids:
                done, _ = client.call_tool("cb_wait", {"run_id": run_id, "timeout_s": 5})
                self.assertEqual(done["ended"][0]["state"], "completed")
        finally:
            client.close()

    def test_workspace_isolation_and_conflicting_inputs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-iso-a-") as d1, tempfile.TemporaryDirectory(
            prefix="cb-baton-iso-b-"
        ) as d2:
            r1 = Path(d1).resolve()
            r2 = Path(d2).resolve()
            client = McpClient({"CB_BATON_ROOTS": os.pathsep.join([str(r1), str(r2)])})
            try:
                client.initialize()
                listed, _ = client.call_tool("cb_list_workspaces", {})
                by_path = {w["path"]: w["workspace_id"] for w in listed["workspaces"]}
                ws1, ws2 = by_path[str(r1)], by_path[str(r2)]
                one, _ = client.call_tool(
                    "cb_dispatch", {"task": "in-one", "workspace_id": ws1, "wait_timeout_s": 5}
                )
                two, _ = client.call_tool(
                    "cb_dispatch", {"task": "in-two", "workspace_id": ws2, "wait_timeout_s": 5}
                )
                self.assertFalse(one["continued_session"])
                self.assertFalse(two["continued_session"])
                self.assertNotEqual(one["session_id"], two["session_id"])
                self.assertEqual(one["cwd"], str(r1))
                self.assertEqual(two["cwd"], str(r2))

                only1, _ = client.call_tool("cb_list_sessions", {"workspace_id": ws1})
                only2, _ = client.call_tool("cb_list_sessions", {"workspace_id": ws2})
                self.assertEqual([s["session_id"] for s in only1["sessions"]], [one["session_id"]])
                self.assertEqual([s["session_id"] for s in only2["sessions"]], [two["session_id"]])
                all_sessions, _ = client.call_tool("cb_list_sessions", {})
                self.assertEqual([s["session_id"] for s in all_sessions["sessions"]][:2], [two["session_id"], one["session_id"]])

                cases = [
                    (
                        {"task": "x", "session_id": one["session_id"], "workspace_id": ws2},
                        "workspace_session_mismatch",
                    ),
                    (
                        {"task": "x", "session_id": one["session_id"], "cwd": str(r2)},
                        "session_cwd_mismatch",
                    ),
                    (
                        {"task": "x", "workspace_id": ws1, "cwd": str(r2)},
                        "workspace_cwd_mismatch",
                    ),
                    (
                        {"task": "x", "session_id": one["session_id"], "workspace_id": ws1, "new_session": True},
                        "conflicting_inputs",
                    ),
                ]
                for args, code in cases:
                    payload, is_err = client.call_tool("cb_send", args)
                    self.assertTrue(is_err, (args, payload))
                    self.assertEqual(payload["error"]["code"], code, (args, payload))

                list_bad, e_list = client.call_tool(
                    "cb_list_sessions", {"workspace_id": ws1, "cwd": str(r2)}
                )
                self.assertTrue(e_list, list_bad)
                self.assertEqual(list_bad["error"]["code"], "workspace_cwd_mismatch")

                explicit_ok, e_ok = client.call_tool(
                    "cb_dispatch",
                    {
                        "task": "explicit-one",
                        "session_id": one["session_id"],
                        "workspace_id": ws1,
                        "new_session": False,
                        "wait_timeout_s": 5,
                    },
                )
                self.assertFalse(e_ok, explicit_ok)
                self.assertTrue(explicit_ok["continued_session"])
                self.assertEqual(explicit_ok["session_id"], one["session_id"])
                self.assertEqual(explicit_ok["final_text"], "MOCK_OK(turn=2): explicit-one")

                ws_reuse, _ = client.call_tool(
                    "cb_dispatch", {"task": "ws2-again", "workspace_id": ws2, "wait_timeout_s": 5}
                )
                self.assertTrue(ws_reuse["continued_session"])
                self.assertEqual(ws_reuse["session_id"], two["session_id"])
                self.assertEqual(ws_reuse["final_text"], "MOCK_OK(turn=2): ws2-again")
            finally:
                client.close()


class WorkspaceAutoManagementTests(unittest.TestCase):
    @staticmethod
    def _ws_by_path(payload: dict[str, Any], path: str) -> dict[str, Any]:
        for item in payload["workspaces"]:
            if item["path"] == path:
                return item
        raise AssertionError(f"workspace path not listed: {path}")

    def test_create_discover_validate_and_restart_stable(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-home-") as hd, tempfile.TemporaryDirectory(
            prefix="cb-baton-outside-"
        ) as od:
            home = Path(hd).resolve()
            outside = Path(od).resolve()
            existing = home / "existing-project"
            existing.mkdir()
            (home / ".hidden").mkdir()
            (home / "plain.txt").write_text("not a dir", encoding="utf-8")
            os.symlink(outside, home / "link-project")
            try:
                (home / "CON").mkdir()
            except OSError:
                pass
            client = McpClient({"CB_BATON_WORKSPACE_HOME": str(home)})
            listed: dict[str, Any] = {}
            created_payload: dict[str, Any] = {}
            try:
                client.initialize()
                health, _ = client.call_tool("cb_health", {"probe": False})
                self.assertTrue(health["workspace_home"]["configured"])
                self.assertTrue(health["workspace_home"]["usable"])
                self.assertEqual(health["workspace_home"]["path"], str(home))
                listed, err = client.call_tool("cb_list_workspaces", {})
                self.assertFalse(err, listed)
                listed_paths = {w["path"] for w in listed["workspaces"]}
                self.assertIn(str(existing), listed_paths)
                self.assertIn(str(client.project), listed_paths)
                self.assertNotIn(str(home), listed_paths)
                self.assertNotIn(str(home / ".hidden"), listed_paths)
                self.assertNotIn(str(home / "link-project"), listed_paths)
                self.assertNotIn(str(home / "CON"), listed_paths)
                existing_ws = self._ws_by_path(listed, str(existing))

                created_payload, err = client.call_tool("cb_create_workspace", {"name": "new-project"})
                self.assertFalse(err, created_payload)
                self.assertTrue(created_payload["created"])
                self.assertTrue(created_payload["workspace_id"].startswith("ws_"))
                self.assertEqual(created_payload["path"], str(home / "new-project"))
                self.assertTrue((home / "new-project").is_dir())

                again, err = client.call_tool("cb_create_workspace", {"name": "new-project"})
                self.assertFalse(err, again)
                self.assertFalse(again["created"])
                self.assertEqual(again["workspace_id"], created_payload["workspace_id"])
                self.assertEqual(again["path"], created_payload["path"])

                reexisting, err = client.call_tool("cb_create_workspace", {"name": "existing-project"})
                self.assertFalse(err, reexisting)
                self.assertFalse(reexisting["created"])
                self.assertEqual(reexisting["workspace_id"], existing_ws["workspace_id"])

                before_names = {p.name for p in home.iterdir()}
                invalid_names = [
                    "",
                    ".",
                    "..",
                    "../escape",
                    "a/b",
                    "a\\b",
                    ".hidden2",
                    "CON",
                    "con.txt",
                    "NUL",
                    "COM1",
                    "LPT9",
                    " lead",
                    "trail ",
                    "end.",
                    "bad:name",
                    "bad*name",
                    "bad?name",
                    "x" * 129,
                ]
                for bad_name in invalid_names:
                    bad, is_err = client.call_tool("cb_create_workspace", {"name": bad_name})
                    self.assertTrue(is_err, (bad_name, bad))
                    self.assertEqual(bad["error"]["code"], "invalid_workspace_name", (bad_name, bad))
                for missing_args in ({}, {"name": None}, {"name": 123}, {"name": ["a"]}):
                    bad, is_err = client.call_tool("cb_create_workspace", missing_args)
                    self.assertTrue(is_err, (missing_args, bad))
                    self.assertEqual(bad["error"]["code"], "invalid_workspace_name")
                self.assertEqual({p.name for p in home.iterdir()}, before_names)
                self.assertFalse((home.parent / "escape").exists())

                file_res, err = client.call_tool("cb_create_workspace", {"name": "plain.txt"})
                self.assertTrue(err, file_res)
                self.assertEqual(file_res["error"]["code"], "workspace_path_invalid")
                self.assertTrue((home / "plain.txt").is_file())

                link_res, err = client.call_tool("cb_create_workspace", {"name": "link-project"})
                self.assertTrue(err, link_res)
                self.assertEqual(link_res["error"]["code"], "workspace_path_invalid")
                self.assertTrue(os.path.islink(home / "link-project"))
                self.assertEqual(list(outside.iterdir()), [])

                for bad_cwd in (str(home), str(outside), str(home / "..")):
                    bad, is_err = client.call_tool("cb_send", {"task": "x", "cwd": bad_cwd})
                    self.assertTrue(is_err, (bad_cwd, bad))
                    self.assertEqual(bad["error"]["code"], "root_not_allowed", (bad_cwd, bad))
            finally:
                client.close()

            manual = home / "manual-project"
            manual.mkdir()
            client2 = McpClient({"CB_BATON_WORKSPACE_HOME": str(home)})
            try:
                client2.initialize()
                listed2, err = client2.call_tool("cb_list_workspaces", {})
                self.assertFalse(err, listed2)
                self.assertEqual(
                    self._ws_by_path(listed2, str(home / "new-project"))["workspace_id"],
                    created_payload["workspace_id"],
                )
                self.assertEqual(
                    self._ws_by_path(listed2, str(existing))["workspace_id"],
                    self._ws_by_path(listed, str(existing))["workspace_id"],
                )
                self.assertIn(str(manual), {w["path"] for w in listed2["workspaces"]})
                idem, err = client2.call_tool("cb_create_workspace", {"name": "new-project"})
                self.assertFalse(err, idem)
                self.assertFalse(idem["created"])
                self.assertEqual(idem["workspace_id"], created_payload["workspace_id"])
            finally:
                client2.close()

    def test_first_dispatch_workspace_name_reuse_new_session_and_explicit_cwd(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-home-") as hd:
            home = Path(hd).resolve()
            client = McpClient({"CB_BATON_WORKSPACE_HOME": str(home)})
            try:
                client.initialize()
                before, _ = client.call_tool("cb_list_workspaces", {})
                self.assertNotIn(str(home / "alpha"), {w["path"] for w in before["workspaces"]})

                first, err = client.call_tool(
                    "cb_dispatch", {"task": "first", "workspace_name": "alpha", "wait_timeout_s": 5}
                )
                self.assertFalse(err, first)
                self.assertFalse(first["continued_session"])
                self.assertEqual(first["state"], "completed")
                self.assertTrue((home / "alpha").is_dir())
                listed, _ = client.call_tool("cb_list_workspaces", {})
                ws_a = self._ws_by_path(listed, str(home / "alpha"))
                session_a = first["session_id"]

                second, _ = client.call_tool(
                    "cb_dispatch", {"task": "second", "workspace_name": "alpha", "wait_timeout_s": 5}
                )
                self.assertTrue(second["continued_session"])
                self.assertEqual(second["session_id"], session_a)
                self.assertEqual(second["final_text"], "MOCK_OK(turn=2): second")

                fresh, _ = client.call_tool(
                    "cb_dispatch",
                    {
                        "task": "fresh",
                        "workspace_name": "alpha",
                        "new_session": True,
                        "wait_timeout_s": 5,
                    },
                )
                self.assertFalse(fresh["continued_session"])
                self.assertNotEqual(fresh["session_id"], session_a)
                session_b = fresh["session_id"]

                reuse, _ = client.call_tool(
                    "cb_dispatch",
                    {
                        "task": "reuse",
                        "workspace_name": "alpha",
                        "new_session": False,
                        "wait_timeout_s": 5,
                    },
                )
                self.assertTrue(reuse["continued_session"])
                self.assertEqual(reuse["session_id"], session_b)
                self.assertEqual(reuse["final_text"], "MOCK_OK(turn=2): reuse")

                idem, _ = client.call_tool("cb_create_workspace", {"name": "alpha"})
                self.assertFalse(idem["created"])
                self.assertEqual(idem["workspace_id"], ws_a["workspace_id"])

                manual = home / "manual"
                manual.mkdir()
                manual_run, err = client.call_tool(
                    "cb_dispatch", {"task": "manual-one", "cwd": str(manual), "wait_timeout_s": 5}
                )
                self.assertFalse(err, manual_run)
                self.assertFalse(manual_run["continued_session"])
                listed, _ = client.call_tool("cb_list_workspaces", {})
                ws_m = self._ws_by_path(listed, str(manual))
                rows, _ = client.call_tool("cb_list_sessions", {"cwd": str(manual)})
                self.assertEqual([r["session_id"] for r in rows["sessions"]], [manual_run["session_id"]])
                self.assertEqual(rows["sessions"][0]["workspace_id"], ws_m["workspace_id"])
                manual2, _ = client.call_tool(
                    "cb_dispatch",
                    {"task": "manual-two", "workspace_id": ws_m["workspace_id"], "wait_timeout_s": 5},
                )
                self.assertTrue(manual2["continued_session"])
                self.assertEqual(manual2["session_id"], manual_run["session_id"])
                self.assertEqual(manual2["final_text"], "MOCK_OK(turn=2): manual-two")

                beta1, err = client.call_tool(
                    "cb_send", {"task": "[slow:0.4] beta-one", "workspace_name": "beta"}
                )
                self.assertFalse(err, beta1)
                self.assertFalse(beta1["continued_session"])
                self.assertTrue((home / "beta").is_dir())
                beta2, err = client.call_tool(
                    "cb_send", {"task": "quick-beta-two", "workspace_name": "beta"}
                )
                self.assertFalse(err, beta2)
                self.assertFalse(beta2["continued_session"])
                self.assertNotEqual(beta1["session_id"], beta2["session_id"])
                q, _ = client.call_tool("cb_wait", {"run_id": beta2["run_id"], "timeout_s": 5})
                self.assertEqual(q["ended"][0]["final_text"], "MOCK_OK(turn=1): quick-beta-two")
                s, _ = client.call_tool("cb_wait", {"run_id": beta1["run_id"], "timeout_s": 5})
                self.assertEqual(s["ended"][0]["state"], "completed")
                listed, _ = client.call_tool("cb_list_workspaces", {})
                ws_b = self._ws_by_path(listed, str(home / "beta"))
                rows_b, _ = client.call_tool("cb_list_sessions", {"workspace_id": ws_b["workspace_id"]})
                self.assertEqual(len(rows_b["sessions"]), 2)
            finally:
                client.close()

    def test_workspace_name_conflicts_and_invalid_inputs_do_not_create(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-home-") as hd, tempfile.TemporaryDirectory(
            prefix="cb-baton-outside-"
        ) as od:
            home = Path(hd).resolve()
            outside = Path(od).resolve()
            (home / "file-project").write_text("x", encoding="utf-8")
            os.symlink(outside, home / "link-project")
            (home / ".hidden").mkdir()
            client = McpClient({"CB_BATON_WORKSPACE_HOME": str(home)})
            try:
                client.initialize()
                legacy, _ = client.call_tool("cb_dispatch", {"task": "legacy", "wait_timeout_s": 5})
                before_home = {p.name for p in home.iterdir()}
                before_parent = {p.name for p in home.parent.iterdir()}
                cases = [
                    (
                        {"task": "x", "workspace_name": "should-not-create", "cwd": str(client.project)},
                        "conflicting_inputs",
                    ),
                    (
                        {
                            "task": "x",
                            "workspace_name": "should-not-create",
                            "workspace_id": "ws_missing",
                        },
                        "conflicting_inputs",
                    ),
                    (
                        {
                            "task": "x",
                            "workspace_name": "should-not-create",
                            "session_id": legacy["session_id"],
                        },
                        "conflicting_inputs",
                    ),
                    (
                        {"task": "x", "workspace_name": "should-not-create", "new_session": "yes"},
                        "invalid_params",
                    ),
                    ({"task": "", "workspace_name": "should-not-create"}, "invalid_task"),
                    ({"task": "   ", "workspace_name": "should-not-create"}, "invalid_task"),
                    (
                        {"task": "x" * 120001, "workspace_name": "should-not-create"},
                        "task_too_large",
                    ),
                    ({"task": "x", "workspace_name": "../escape"}, "invalid_workspace_name"),
                    ({"task": "x", "workspace_name": ".hidden"}, "invalid_workspace_name"),
                    ({"task": "x", "workspace_name": "CON"}, "invalid_workspace_name"),
                    ({"task": "x", "workspace_name": "a/b"}, "invalid_workspace_name"),
                    ({"task": "x", "workspace_name": ""}, "invalid_workspace_name"),
                    ({"task": "x", "workspace_name": 123}, "invalid_workspace_name"),
                    ({"task": "x", "workspace_name": "file-project"}, "workspace_path_invalid"),
                    ({"task": "x", "workspace_name": "link-project"}, "workspace_path_invalid"),
                ]
                for args, expected_code in cases:
                    payload, is_err = client.call_tool("cb_send", args)
                    self.assertTrue(is_err, (args, payload))
                    self.assertEqual(payload["error"]["code"], expected_code, (args, payload))
                self.assertFalse((home / "should-not-create").exists())
                self.assertFalse((home.parent / "escape").exists())
                self.assertEqual({p.name for p in home.iterdir()}, before_home)
                self.assertEqual({p.name for p in home.parent.iterdir()}, before_parent)
                self.assertTrue((home / "file-project").is_file())
                self.assertTrue(os.path.islink(home / "link-project"))
                self.assertEqual(list(outside.iterdir()), [])

                for bad_cwd in (str(home), str(home / ".hidden"), str(home / "link-project")):
                    payload, is_err = client.call_tool("cb_send", {"task": "x", "cwd": bad_cwd})
                    self.assertTrue(is_err, (bad_cwd, payload))
                    self.assertEqual(payload["error"]["code"], "root_not_allowed", (bad_cwd, payload))
                file_cwd, err = client.call_tool(
                    "cb_send", {"task": "x", "cwd": str(home / "file-project")}
                )
                self.assertTrue(err, file_cwd)
                self.assertEqual(file_cwd["error"]["code"], "cwd_not_directory")
            finally:
                client.close()

    def test_concurrent_create_and_first_dispatch_are_atomic(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-home-") as hd:
            home = Path(hd).resolve()
            client = McpClient({"CB_BATON_WORKSPACE_HOME": str(home)})
            try:
                client.initialize()

                barrier = threading.Barrier(2)
                results: list[tuple[dict[str, Any], bool]] = []
                errors: list[BaseException] = []
                guard = threading.Lock()

                def create_race() -> None:
                    try:
                        barrier.wait(timeout=3)
                        out = client.call_tool("cb_create_workspace", {"name": "race-create"})
                        with guard:
                            results.append(out)
                    except BaseException as exc:
                        with guard:
                            errors.append(exc)

                threads = [threading.Thread(target=create_race, daemon=True) for _ in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=5)
                self.assertFalse(errors, errors)
                self.assertEqual(len(results), 2)
                for payload, is_err in results:
                    self.assertFalse(is_err, payload)
                self.assertEqual(sorted(payload["created"] for payload, _ in results), [False, True])
                ids = {payload["workspace_id"] for payload, _ in results}
                paths = {payload["path"] for payload, _ in results}
                self.assertEqual(len(ids), 1)
                self.assertEqual(paths, {str(home / "race-create")})
                self.assertTrue((home / "race-create").is_dir())

                barrier = threading.Barrier(2)
                results = []
                errors = []

                def send_race(label: str) -> None:
                    try:
                        barrier.wait(timeout=3)
                        out = client.call_tool(
                            "cb_send", {"task": f"[slow:0.4] {label}", "workspace_name": "race-send"}
                        )
                        with guard:
                            results.append(out)
                    except BaseException as exc:
                        with guard:
                            errors.append(exc)

                threads = [
                    threading.Thread(target=send_race, args=("one",), daemon=True),
                    threading.Thread(target=send_race, args=("two",), daemon=True),
                ]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=5)
                self.assertFalse(errors, errors)
                self.assertEqual(len(results), 2)
                for payload, is_err in results:
                    self.assertFalse(is_err, payload)
                    self.assertFalse(payload["continued_session"])
                self.assertEqual(len({payload["session_id"] for payload, _ in results}), 2)
                self.assertTrue((home / "race-send").is_dir())
                listed, _ = client.call_tool("cb_list_workspaces", {})
                race_ws = self._ws_by_path(listed, str(home / "race-send"))
                rows, _ = client.call_tool(
                    "cb_list_sessions", {"workspace_id": race_ws["workspace_id"]}
                )
                self.assertEqual(len(rows["sessions"]), 2)
                for payload, _ in results:
                    done, _ = client.call_tool("cb_wait", {"run_id": payload["run_id"], "timeout_s": 5})
                    self.assertEqual(done["ended"][0]["state"], "completed")
                again, err = client.call_tool("cb_create_workspace", {"name": "race-send"})
                self.assertFalse(err, again)
                self.assertFalse(again["created"])
                self.assertEqual(again["workspace_id"], race_ws["workspace_id"])
            finally:
                client.close()

    def test_workspace_home_only_and_invalid_home_keeps_static_whitelist(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-home-") as hd:
            home = Path(hd).resolve()
            client = McpClient(
                {"CB_BATON_WORKSPACE_HOME": str(home), "CB_BATON_ROOTS": ""}
            )
            try:
                client.initialize()
                health, _ = client.call_tool("cb_health", {"probe": False})
                self.assertTrue(health["ready_for_send"], health)
                self.assertFalse(health["roots_ok"])
                self.assertTrue(health["workspace_home"]["usable"])
                solo, err = client.call_tool("cb_create_workspace", {"name": "solo"})
                self.assertFalse(err, solo)
                self.assertTrue(solo["created"])
                run, err = client.call_tool(
                    "cb_dispatch", {"task": "solo-task", "workspace_name": "solo", "wait_timeout_s": 5}
                )
                self.assertFalse(err, run)
                self.assertEqual(run["state"], "completed")
                self.assertEqual(run["cwd"], str(home / "solo"))
                bad_home, err = client.call_tool("cb_send", {"task": "x", "cwd": str(home)})
                self.assertTrue(err, bad_home)
                self.assertEqual(bad_home["error"]["code"], "root_not_allowed")
                legacy, err = client.call_tool(
                    "cb_dispatch", {"task": "legacy-dynamic", "cwd": str(home / "solo"), "wait_timeout_s": 5}
                )
                self.assertFalse(err, legacy)
                self.assertEqual(legacy["state"], "completed")
                self.assertFalse(legacy["continued_session"])
            finally:
                client.close()

        with tempfile.TemporaryDirectory(prefix="cb-baton-home-parent-") as hp:
            missing = Path(hp).resolve() / "missing"
            client = McpClient({"CB_BATON_WORKSPACE_HOME": str(missing)})
            try:
                client.initialize()
                health, _ = client.call_tool("cb_health", {"probe": False})
                self.assertTrue(health["ready_for_send"], health)
                self.assertTrue(health["roots_ok"])
                self.assertTrue(health["workspace_home"]["configured"])
                self.assertFalse(health["workspace_home"]["usable"])
                self.assertTrue(health["workspace_home"]["error"])
                created, err = client.call_tool("cb_create_workspace", {"name": "x"})
                self.assertTrue(err, created)
                self.assertEqual(created["error"]["code"], "workspace_home_unavailable")
                legacy, _ = client.call_tool("cb_dispatch", {"task": "static-still-works", "wait_timeout_s": 5})
                self.assertEqual(legacy["state"], "completed")
            finally:
                client.close()

        client = McpClient()
        try:
            client.initialize()
            created, err = client.call_tool("cb_create_workspace", {"name": "no-home"})
            self.assertTrue(err, created)
            self.assertEqual(created["error"]["code"], "workspace_home_not_configured")
            self.assertFalse((client.project / "no-home").exists())
            sent, err = client.call_tool("cb_send", {"task": "x", "workspace_name": "no-home"})
            self.assertTrue(err, sent)
            self.assertEqual(sent["error"]["code"], "workspace_home_not_configured")
            legacy, _ = client.call_tool("cb_dispatch", {"task": "legacy-default", "wait_timeout_s": 5})
            self.assertEqual(legacy["state"], "completed")
            self.assertFalse(legacy["continued_session"])
        finally:
            client.close()


class ModelEffortTests(unittest.TestCase):
    def _models(self, client: McpClient) -> tuple[list[str], list[str], str]:
        payload, is_error = client.call_tool("cb_list_models", {})
        self.assertFalse(is_error, payload)
        self.assertTrue(payload["ok"])
        alt = next(m for m in payload["models"] if m != "deepseek-v4.1-flash")
        return payload["models"], payload["efforts"], alt

    def test_list_models_from_cli_help_and_version_sync(self) -> None:
        client = McpClient()
        try:
            init = client.initialize()
            self.assertEqual(init["serverInfo"]["version"], CB_VERSION)
            self.assertEqual(CB_VERSION, "0.2.0-beta.2")
            self.assertIn("cb_list_models", init["instructions"])
            payload, is_error = client.call_tool("cb_list_models", {})
            self.assertFalse(is_error, payload)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["source"], "cli_help")
            self.assertEqual(payload["backend"], "mock")
            self.assertEqual(payload["default_model"], "deepseek-v4.1-flash")
            self.assertIsNone(payload["default_effort"])
            self.assertEqual(
                payload["models"],
                ["deepseek-v4.1-flash", "deepseek-v4.1", "deepseek-v4.1-pro"],
            )
            self.assertEqual(
                payload["efforts"],
                ["minimal", "low", "medium", "high", "xhigh", "max"],
            )
            self.assertEqual(payload["effort_levels"], payload["efforts"])
            self.assertTrue(payload["default_model_available"])
            self.assertTrue(payload["help_ok"])
            again, err = client.call_tool("cb_list_models", {"refresh": True})
            self.assertFalse(err, again)
            self.assertEqual(again["models"], payload["models"])
            bad, bad_err = client.call_tool("cb_list_models", {"refresh": "yes"})
            self.assertTrue(bad_err, bad)
            self.assertEqual(bad["error"]["code"], "invalid_params")
            version_out = subprocess.check_output(
                [sys.executable, str(ROOT / "cb_baton" / "mock_acp.py"), "--version"],
                text=True,
            )
            self.assertEqual(version_out.strip(), f"mock-codebuddy {CB_VERSION}")
        finally:
            client.close()

    def test_send_dispatch_model_effort_and_session_continuation(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            _models, _efforts, alt = self._models(client)
            default, err = client.call_tool("cb_dispatch", {"task": "[model] default", "wait_timeout_s": 5})
            self.assertFalse(err, default)
            self.assertEqual(default["model"], "deepseek-v4.1-flash")
            self.assertIsNone(default["effort"])
            self.assertIn("MODEL=deepseek-v4.1-flash;EFFORT=none;TURN=1", default["final_text"])

            first, err = client.call_tool(
                "cb_dispatch",
                {"task": "[model] custom", "model": alt, "effort": "high", "wait_timeout_s": 5},
            )
            self.assertFalse(err, first)
            self.assertEqual(first["model"], alt)
            self.assertEqual(first["effort"], "high")
            self.assertIn(f"MODEL={alt};EFFORT=high;TURN=1", first["final_text"])
            sid = first["session_id"]

            inherited, err = client.call_tool(
                "cb_dispatch",
                {"task": "[model] inherit", "session_id": sid, "wait_timeout_s": 5},
            )
            self.assertFalse(err, inherited)
            self.assertTrue(inherited["continued_session"])
            self.assertEqual(inherited["model"], alt)
            self.assertEqual(inherited["effort"], "high")
            self.assertIn(f"MODEL={alt};EFFORT=high;TURN=2", inherited["final_text"])

            same, err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "[model] same",
                    "session_id": sid,
                    "model": alt,
                    "effort": "high",
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(err, same)
            self.assertIn(f"MODEL={alt};EFFORT=high;TURN=3", same["final_text"])

            bad_model, err = client.call_tool(
                "cb_dispatch",
                {"task": "x", "session_id": sid, "model": "deepseek-v4.1-flash", "wait_timeout_s": 5},
            )
            self.assertTrue(err, bad_model)
            self.assertEqual(bad_model["error"]["code"], "session_model_mismatch")
            self.assertIn("模型", bad_model["error"]["message"])
            bad_effort, err = client.call_tool(
                "cb_dispatch",
                {"task": "x", "session_id": sid, "effort": "low", "wait_timeout_s": 5},
            )
            self.assertTrue(err, bad_effort)
            self.assertEqual(bad_effort["error"]["code"], "session_effort_mismatch")
            self.assertIn("强度", bad_effort["error"]["message"])
            status, _ = client.call_tool("cb_status", {"session_id": sid})
            self.assertEqual(status["model"], alt)
            self.assertEqual(status["effort"], "high")
            self.assertEqual(status["run"]["state"], "completed")

            for kwargs, code in [
                ({"model": 123}, "invalid_model"),
                ({"model": ""}, "invalid_model"),
                ({"model": "--evil"}, "invalid_model"),
                ({"effort": "HIGH"}, "invalid_effort"),
                ({"effort": ""}, "invalid_effort"),
                ({"effort": 5}, "invalid_effort"),
            ]:
                bad, bad_err = client.call_tool("cb_send", {"task": "x", **kwargs})
                self.assertTrue(bad_err, (kwargs, bad))
                self.assertEqual(bad["error"]["code"], code, (kwargs, bad))

            before, _ = client.call_tool("cb_list_sessions", {})
            missing_model, missing_err = client.call_tool(
                "cb_send", {"task": "x", "model": "does-not-exist"}
            )
            self.assertTrue(missing_err, missing_model)
            self.assertEqual(missing_model["error"]["code"], "model_unavailable")
            self.assertIn("模型不可用", missing_model["error"]["message"])
            self.assertIn("deepseek-v4.1-flash", missing_model["error"]["message"])
            missing_effort, missing_eff_err = client.call_tool(
                "cb_send", {"task": "x", "effort": "extreme"}
            )
            self.assertTrue(missing_eff_err, missing_effort)
            self.assertEqual(missing_effort["error"]["code"], "effort_unavailable")
            after, _ = client.call_tool("cb_list_sessions", {})
            self.assertEqual(len(after["sessions"]), len(before["sessions"]))
        finally:
            client.close()

    def test_workspace_reuse_never_mixes_model_or_effort(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            _models, _efforts, alt = self._models(client)
            listed, _ = client.call_tool("cb_list_workspaces", {})
            ws_id = listed["workspaces"][0]["workspace_id"]

            a, err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "[model] alt-high",
                    "workspace_id": ws_id,
                    "model": alt,
                    "effort": "high",
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(err, a)
            self.assertFalse(a["continued_session"])
            self.assertEqual(a["model"], alt)
            self.assertEqual(a["effort"], "high")
            self.assertIn(f"MODEL={alt};EFFORT=high;TURN=1", a["final_text"])
            sid_a = a["session_id"]

            b, err = client.call_tool(
                "cb_dispatch",
                {"task": "[model] default", "workspace_id": ws_id, "wait_timeout_s": 5},
            )
            self.assertFalse(err, b)
            self.assertFalse(b["continued_session"], "must not reuse a different model/effort session")
            self.assertNotEqual(b["session_id"], sid_a)
            self.assertEqual(b["model"], "deepseek-v4.1-flash")
            self.assertIsNone(b["effort"])
            sid_b = b["session_id"]

            reused, err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "[model] alt-high-again",
                    "workspace_id": ws_id,
                    "model": alt,
                    "effort": "high",
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(err, reused)
            self.assertTrue(reused["continued_session"])
            self.assertEqual(reused["session_id"], sid_a)
            self.assertIn(f"MODEL={alt};EFFORT=high;TURN=2", reused["final_text"])

            other_effort, err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "[model] alt-low",
                    "workspace_id": ws_id,
                    "model": alt,
                    "effort": "low",
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(err, other_effort)
            self.assertFalse(other_effort["continued_session"])
            self.assertNotIn(other_effort["session_id"], (sid_a, sid_b))
            self.assertEqual(other_effort["effort"], "low")

            reused_default, err = client.call_tool(
                "cb_dispatch",
                {"task": "[model] default-again", "workspace_id": ws_id, "wait_timeout_s": 5},
            )
            self.assertFalse(err, reused_default)
            self.assertTrue(reused_default["continued_session"])
            self.assertEqual(reused_default["session_id"], sid_b)
            self.assertIn("MODEL=deepseek-v4.1-flash;EFFORT=none;TURN=2", reused_default["final_text"])
        finally:
            client.close()

    def test_explicit_config_priority_and_conflicts(self) -> None:
        cli_args = json.dumps(["--acp", "--model", "deepseek-v4.1", "--effort", "high"])
        client = McpClient({"CB_BATON_CLI_ARGS_JSON": cli_args})
        try:
            client.initialize()
            models, err = client.call_tool("cb_list_models", {})
            self.assertFalse(err, models)
            self.assertEqual(models["default_model"], "deepseek-v4.1")
            self.assertEqual(models["default_effort"], "high")
            self.assertEqual(models["configured_model"], "deepseek-v4.1")
            self.assertEqual(models["configured_effort"], "high")
            self.assertEqual(models["configured_model_source"], "cli:--model")
            self.assertEqual(models["configured_effort_source"], "cli:--effort")
            self.assertTrue(models["default_model_available"])

            result, err = client.call_tool(
                "cb_dispatch", {"task": "[model] configured", "wait_timeout_s": 5}
            )
            self.assertFalse(err, result)
            self.assertEqual(result["model"], "deepseek-v4.1")
            self.assertEqual(result["effort"], "high")
            self.assertIn("MODEL=deepseek-v4.1;EFFORT=high;TURN=1", result["final_text"])
            same, same_err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "[model] same-explicit",
                    "model": "deepseek-v4.1",
                    "effort": "high",
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(same_err, same)
            self.assertEqual(same["model"], "deepseek-v4.1")

            conflict_model, conflict_err = client.call_tool(
                "cb_dispatch", {"task": "x", "model": "deepseek-v4.1-flash", "wait_timeout_s": 5}
            )
            self.assertTrue(conflict_err, conflict_model)
            self.assertEqual(conflict_model["error"]["code"], "model_config_conflict")
            self.assertIn("冲突", conflict_model["error"]["message"])
            conflict_effort, conflict_eff_err = client.call_tool(
                "cb_dispatch",
                {"task": "x", "model": "deepseek-v4.1", "effort": "low", "wait_timeout_s": 5},
            )
            self.assertTrue(conflict_eff_err, conflict_effort)
            self.assertEqual(conflict_effort["error"]["code"], "effort_config_conflict")
            self.assertIn("冲突", conflict_effort["error"]["message"])

            health, _ = client.call_tool("cb_health", {"probe": False})
            self.assertEqual(health["default_model"], "deepseek-v4.1")
            self.assertEqual(health["default_effort"], "high")
            self.assertEqual(health["model"]["configured"], "deepseek-v4.1")
            self.assertEqual(health["model"]["configured_source"], "cli:--model")
            self.assertEqual(health["version"], CB_VERSION)
        finally:
            client.close()

        client2 = McpClient({"CB_BATON_MODEL": "deepseek-v4.1", "CB_BATON_EFFORT": "medium"})
        try:
            client2.initialize()
            listed, err = client2.call_tool("cb_list_models", {})
            self.assertFalse(err, listed)
            self.assertEqual(listed["default_model"], "deepseek-v4.1")
            self.assertEqual(listed["default_effort"], "medium")
            result, result_err = client2.call_tool(
                "cb_dispatch", {"task": "[model] env-config", "wait_timeout_s": 5}
            )
            self.assertFalse(result_err, result)
            self.assertEqual(result["model"], "deepseek-v4.1")
            self.assertEqual(result["effort"], "medium")
            self.assertIn("MODEL=deepseek-v4.1;EFFORT=medium;TURN=1", result["final_text"])
            conflict, conflict_err = client2.call_tool(
                "cb_dispatch", {"task": "x", "model": "deepseek-v4.1-flash", "wait_timeout_s": 5}
            )
            self.assertTrue(conflict_err, conflict)
            self.assertEqual(conflict["error"]["code"], "model_config_conflict")
        finally:
            client2.close()

    def test_login_and_model_unavailable_run_errors_and_recovery(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            first, err = client.call_tool(
                "cb_dispatch", {"task": "[model] before-errors", "wait_timeout_s": 5}
            )
            self.assertFalse(err, first)
            sid = first["session_id"]
            login_failed, login_err = client.call_tool(
                "cb_dispatch", {"task": "[login] please", "session_id": sid, "wait_timeout_s": 5}
            )
            self.assertFalse(login_err, login_failed)
            self.assertEqual(login_failed["state"], "failed")
            self.assertEqual(login_failed["error"]["code"], "authentication_required")
            self.assertIn("登录", login_failed["error"]["message"])
            health, _ = client.call_tool("cb_health", {"probe": False})
            self.assertEqual(health["active_runs"], 0)
            self.assertFalse(health["auth_verified"])

            recovered, recovered_err = client.call_tool(
                "cb_dispatch", {"task": "[model] after-login-error", "session_id": sid, "wait_timeout_s": 5}
            )
            self.assertFalse(recovered_err, recovered)
            self.assertEqual(recovered["state"], "completed")
            self.assertIn("TURN=2", recovered["final_text"])

            model_failed, model_err = client.call_tool(
                "cb_dispatch",
                {"task": "[model-unavailable] now", "session_id": sid, "wait_timeout_s": 5},
            )
            self.assertFalse(model_err, model_failed)
            self.assertEqual(model_failed["state"], "failed")
            self.assertEqual(model_failed["error"]["code"], "model_unavailable")
            health2, _ = client.call_tool("cb_health", {"probe": False})
            self.assertEqual(health2["active_runs"], 0)
            waited, _ = client.call_tool("cb_wait", {"run_id": model_failed["run_id"], "timeout_s": 0})
            self.assertFalse(waited["timed_out"])
            self.assertEqual(waited["ended"][0]["state"], "failed")
        finally:
            client.close()

    def test_health_probe_login_and_model_errors_cleanup(self) -> None:
        for init_error, expected_code, expect_login in [
            ("login", "authentication_required", True),
            ("model", "model_unavailable", False),
        ]:
            with self.subTest(init_error=init_error), tempfile.NamedTemporaryFile(
                prefix="cb-baton-probe-pid-", delete=False
            ) as pid_handle:
                pid_path = pid_handle.name
                try:
                    os.unlink(pid_path)
                except OSError:
                    pass
                client = McpClient(
                    {
                        "CB_MOCK_INIT_ERROR": init_error,
                        "CB_MOCK_PID_FILE": pid_path,
                    }
                )
                try:
                    client.initialize()
                    health, is_error = client.call_tool("cb_health", {"probe": True})
                    self.assertFalse(is_error, health)
                    self.assertFalse(health["ok"])
                    self.assertFalse(health["ready_for_send"])
                    self.assertIs(health["auth_verified"], False)
                    self.assertEqual(health["login_required"], expect_login)
                    self.assertFalse(health["probe"]["ok"])
                    self.assertEqual(health["probe"]["error"]["code"], expected_code)
                    self.assertEqual(health["active_runs"], 0)
                    self.assertEqual(health["active_sessions"], 0)
                    if expect_login:
                        self.assertIn("登录", health["probe"]["error"]["message"])
                    else:
                        self.assertFalse(health["model_available"])
                    wait_for_dead(pid_path)
                finally:
                    client.close()
                    try:
                        os.unlink(pid_path)
                    except OSError:
                        pass

    def test_help_timeout_cleanup_and_health_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-help-hang-") as tmp:
            pid_path = str(Path(tmp) / "help.pid")
            client = McpClient(
                {
                    "CB_BATON_HELP_TIMEOUT_S": "0.25",
                    "CB_MOCK_HELP_HANG": "1",
                    "CB_MOCK_PID_FILE": pid_path,
                }
            )
            try:
                client.initialize()
                started = time.monotonic()
                result, is_error = client.call_tool("cb_list_models", {})
                elapsed = time.monotonic() - started
                self.assertTrue(is_error, result)
                self.assertEqual(result["error"]["code"], "model_discovery_failed")
                self.assertIn("超时", result["error"]["message"])
                self.assertLess(elapsed, 3.0)
                help_pid = wait_for_dead(pid_path)
                self.assertGreater(help_pid, 0)

                health, health_err = client.call_tool("cb_health", {"probe": True})
                self.assertFalse(health_err, health)
                self.assertFalse(health["ok"])
                self.assertFalse(health["ready_for_send"])
                self.assertFalse(health["probe"]["ok"])
                self.assertEqual(health["probe"]["error"]["code"], "model_discovery_failed")
                self.assertEqual(health["model_discovery"]["ok"], False)
                self.assertEqual(health["active_runs"], 0)
                self.assertEqual(health["active_sessions"], 0)
                wait_for_dead(pid_path)
            finally:
                client.close()

    def test_session_new_failure_closes_child_and_releases_state(self) -> None:
        for new_error, expected_code in [
            ("login", "authentication_required"),
            ("model", "model_unavailable"),
        ]:
            with self.subTest(new_error=new_error), tempfile.TemporaryDirectory(
                prefix="cb-baton-new-fail-"
            ) as tmp:
                pid_path = str(Path(tmp) / "child.pid")
                client = McpClient(
                    {
                        "CB_MOCK_NEW_ERROR": new_error,
                        "CB_MOCK_PID_FILE": pid_path,
                    }
                )
                try:
                    client.initialize()
                    payload, is_error = client.call_tool(
                        "cb_dispatch", {"task": "x", "wait_timeout_s": 3}
                    )
                    self.assertTrue(is_error, payload)
                    self.assertEqual(payload["error"]["code"], expected_code)
                    wait_for_dead(pid_path)
                    health, _ = client.call_tool("cb_health", {"probe": False})
                    self.assertEqual(health["active_runs"], 0)
                    self.assertEqual(health["active_sessions"], 0)
                    retry, retry_err = client.call_tool("cb_send", {"task": "x"})
                    self.assertTrue(retry_err, retry)
                    self.assertEqual(retry["error"]["code"], expected_code)
                    wait_for_dead(pid_path)
                    health2, _ = client.call_tool("cb_health", {"probe": False})
                    self.assertEqual(health2["active_runs"], 0)
                    self.assertEqual(health2["active_sessions"], 0)
                finally:
                    client.close()


class HistoryTests(unittest.TestCase):
    def _shared(self) -> tuple[tempfile.TemporaryDirectory, tempfile.TemporaryDirectory]:
        return (
            tempfile.TemporaryDirectory(prefix="cb-baton-history-root-"),
            tempfile.TemporaryDirectory(prefix="cb-baton-history-state-"),
        )

    def test_history_disabled_by_default_and_include_history_validation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-history-off-") as project_dir:
            project = str(Path(project_dir).resolve())
            client = McpClient({"CB_BATON_ROOTS": project})
            try:
                client.initialize()
                first, err = client.call_tool(
                    "cb_dispatch", {"task": "[model] no-history", "wait_timeout_s": 5}
                )
                self.assertFalse(err, first)
                sid = first["session_id"]
                listed, list_err = client.call_tool("cb_list_sessions", {"include_history": True})
                self.assertFalse(list_err, listed)
                self.assertFalse(listed["history_enabled"])
                self.assertEqual(listed["history"], [])
                bad, bad_err = client.call_tool(
                    "cb_list_sessions", {"include_history": "yes"}
                )
                self.assertTrue(bad_err, bad)
                self.assertEqual(bad["error"]["code"], "invalid_params")
                live, live_err = client.call_tool(
                    "cb_dispatch",
                    {"task": "[model] still-live", "session_id": sid, "wait_timeout_s": 5},
                )
                self.assertFalse(live_err, live)
                self.assertEqual(live["state"], "completed")
            finally:
                client.close()

            client2 = McpClient({"CB_BATON_ROOTS": project})
            try:
                client2.initialize()
                missing, missing_err = client2.call_tool(
                    "cb_dispatch",
                    {"task": "x", "session_id": sid, "wait_timeout_s": 5},
                )
                self.assertTrue(missing_err, missing)
                self.assertEqual(missing["error"]["code"], "session_not_found")
            finally:
                client2.close()

    def test_history_restart_restore_and_minimal_metadata(self) -> None:
        root_tmp, hist_tmp = self._shared()
        try:
            project = str(Path(root_tmp.name).resolve())
            history = Path(hist_tmp.name).resolve()
            env = {
                "CB_BATON_ROOTS": project,
                "CB_BATON_HISTORY_DIR": str(history),
            }
            client1 = McpClient(env)
            try:
                client1.initialize()
                first, err = client1.call_tool(
                    "cb_dispatch",
                    {
                        "task": "[model] SECRET_HISTORY_CANARY password=hunter2",
                        "model": "deepseek-v4.1",
                        "effort": "high",
                        "wait_timeout_s": 5,
                    },
                )
                self.assertFalse(err, first)
                self.assertEqual(first["state"], "completed")
                sid = first["session_id"]
                self.assertIn("MODEL=deepseek-v4.1;EFFORT=high;TURN=1", first["final_text"])
            finally:
                client1.close()

            state_file = history / "sessions.json"
            self.assertTrue(state_file.is_file())
            raw = state_file.read_text(encoding="utf-8")
            self.assertNotIn("SECRET_HISTORY_CANARY", raw)
            self.assertNotIn("hunter2", raw)
            self.assertNotIn("final_text", raw)
            self.assertNotIn("password", raw)
            data = json.loads(raw)
            self.assertEqual(data["version"], 1)
            self.assertEqual(len(data["sessions"]), 1)
            entry = data["sessions"][0]
            self.assertEqual(
                set(entry.keys()),
                {"session_id", "cwd", "model", "effort", "last_state"},
            )
            self.assertEqual(entry["session_id"], sid)
            self.assertEqual(entry["cwd"], project)
            self.assertEqual(entry["model"], "deepseek-v4.1")
            self.assertEqual(entry["effort"], "high")
            self.assertEqual(entry["last_state"], "completed")
            for path in history.rglob("*"):
                if path.is_file():
                    blob = path.read_bytes().decode("utf-8", errors="ignore")
                    self.assertNotIn("SECRET_HISTORY_CANARY", blob, path)
                    self.assertNotIn("hunter2", blob, path)

            client2 = McpClient(env)
            try:
                client2.initialize()
                listed, list_err = client2.call_tool(
                    "cb_list_sessions", {"include_history": True}
                )
                self.assertFalse(list_err, listed)
                self.assertTrue(listed["history_enabled"])
                self.assertEqual(len(listed["history"]), 1)
                row = listed["history"][0]
                self.assertEqual(row["session_id"], sid)
                self.assertEqual(row["model"], "deepseek-v4.1")
                self.assertEqual(row["effort"], "high")
                self.assertEqual(row["last_state"], "completed")
                self.assertEqual(row["cwd"], project)
                self.assertTrue(row["historical"])
                self.assertFalse(row["in_memory"])
                serialized = json.dumps(listed, ensure_ascii=False)
                self.assertNotIn("SECRET_HISTORY_CANARY", serialized)
                self.assertNotIn("final_text", serialized)
                restored, restore_err = client2.call_tool(
                    "cb_dispatch",
                    {
                        "task": "[model] after-restart",
                        "session_id": sid,
                        "wait_timeout_s": 5,
                    },
                )
                self.assertFalse(restore_err, restored)
                self.assertTrue(restored["continued_session"])
                self.assertEqual(restored["session_id"], sid)
                self.assertEqual(restored["model"], "deepseek-v4.1")
                self.assertEqual(restored["effort"], "high")
                self.assertEqual(restored["state"], "completed")
                self.assertIn("MODEL=deepseek-v4.1;EFFORT=high;TURN=2", restored["final_text"])
                listed2, _ = client2.call_tool("cb_list_sessions", {"include_history": True})
                self.assertEqual(len(listed2["history"]), 1)
                self.assertEqual(listed2["history"][0]["last_state"], "completed")
                self.assertTrue(listed2["history"][0]["in_memory"])
            finally:
                client2.close()
        finally:
            hist_tmp.cleanup()
            root_tmp.cleanup()

    def test_history_outside_roots_missing_cwd_and_conflicts(self) -> None:
        root_tmp, hist_tmp = self._shared()
        outside_tmp = tempfile.TemporaryDirectory(prefix="cb-baton-history-outside-")
        try:
            project = Path(root_tmp.name).resolve()
            history = str(Path(hist_tmp.name).resolve())
            outside = str(Path(outside_tmp.name).resolve())
            env = {"CB_BATON_ROOTS": str(project), "CB_BATON_HISTORY_DIR": history}
            client1 = McpClient(env)
            try:
                client1.initialize()
                first, err = client1.call_tool(
                    "cb_dispatch",
                    {
                        "task": "[model] original-session",
                        "model": "deepseek-v4.1",
                        "effort": "high",
                        "wait_timeout_s": 5,
                    },
                )
                self.assertFalse(err, first)
                sid = first["session_id"]
            finally:
                client1.close()

            # Different roots: explicit history restore must be rejected, never
            # expanded to the new root and never automatically replayed.
            client_out = McpClient({"CB_BATON_ROOTS": outside, "CB_BATON_HISTORY_DIR": history})
            try:
                client_out.initialize()
                listed, list_err = client_out.call_tool(
                    "cb_list_sessions", {"include_history": True}
                )
                self.assertFalse(list_err, listed)
                self.assertEqual(len(listed["history"]), 1)
                self.assertIsNone(listed["history"][0]["workspace_id"])
                rejected, rejected_err = client_out.call_tool(
                    "cb_dispatch",
                    {"task": "must-not-run", "session_id": sid, "wait_timeout_s": 5},
                )
                self.assertTrue(rejected_err, rejected)
                self.assertEqual(rejected["error"]["code"], "root_not_allowed")
                self.assertIn("历史会话", rejected["error"]["message"])
                self.assertIn("白名单", rejected["error"]["message"])
                health, _ = client_out.call_tool("cb_health", {"probe": False})
                self.assertEqual(health["active_sessions"], 0)
                self.assertEqual(health["active_runs"], 0)
            finally:
                client_out.close()

            # Model/effort mismatches on a freshly restarted process reject the
            # explicit historical session before sending anything.
            client_mismatch = McpClient(env)
            try:
                client_mismatch.initialize()
                wrong_model, wrong_model_err = client_mismatch.call_tool(
                    "cb_dispatch",
                    {
                        "task": "must-not-run",
                        "session_id": sid,
                        "model": "deepseek-v4.1-flash",
                        "wait_timeout_s": 5,
                    },
                )
                self.assertTrue(wrong_model_err, wrong_model)
                self.assertEqual(wrong_model["error"]["code"], "session_model_mismatch")
                self.assertIn("历史会话", wrong_model["error"]["message"])
                wrong_effort, wrong_effort_err = client_mismatch.call_tool(
                    "cb_dispatch",
                    {
                        "task": "must-not-run",
                        "session_id": sid,
                        "effort": "low",
                        "wait_timeout_s": 5,
                    },
                )
                self.assertTrue(wrong_effort_err, wrong_effort)
                self.assertEqual(wrong_effort["error"]["code"], "session_effort_mismatch")
                self.assertIn("历史会话", wrong_effort["error"]["message"])
                health, _ = client_mismatch.call_tool("cb_health", {"probe": False})
                self.assertEqual(health["active_sessions"], 0)
                self.assertEqual(health["active_runs"], 0)
            finally:
                client_mismatch.close()

            client_ok = McpClient(env)
            try:
                client_ok.initialize()
                ok, ok_err = client_ok.call_tool(
                    "cb_dispatch",
                    {
                        "task": "[model] after-rejections",
                        "session_id": sid,
                        "wait_timeout_s": 5,
                    },
                )
                self.assertFalse(ok_err, ok)
                self.assertEqual(ok["state"], "completed")
                self.assertIn(
                    "MODEL=deepseek-v4.1;EFFORT=high;TURN=2", ok["final_text"]
                )
            finally:
                client_ok.close()

            # A removed cwd is rejected explicitly even if the parent root is
            # still whitelisted.
            sub = project / "sub"
            sub.mkdir()
            sub_env = {"CB_BATON_ROOTS": str(project), "CB_BATON_HISTORY_DIR": history}
            client_sub = McpClient(sub_env)
            try:
                client_sub.initialize()
                sub_first, sub_err = client_sub.call_tool(
                    "cb_dispatch",
                    {"task": "[model] sub-session", "cwd": str(sub), "wait_timeout_s": 5},
                )
                self.assertFalse(sub_err, sub_first)
                sub_sid = sub_first["session_id"]
            finally:
                client_sub.close()
            shutil.rmtree(sub)
            client_missing = McpClient(sub_env)
            try:
                client_missing.initialize()
                missing_cwd, missing_cwd_err = client_missing.call_tool(
                    "cb_dispatch",
                    {"task": "must-not-run", "session_id": sub_sid, "wait_timeout_s": 5},
                )
                self.assertTrue(missing_cwd_err, missing_cwd)
                self.assertEqual(missing_cwd["error"]["code"], "cwd_not_directory")
                self.assertIn("历史会话", missing_cwd["error"]["message"])
            finally:
                client_missing.close()
        finally:
            outside_tmp.cleanup()
            hist_tmp.cleanup()
            root_tmp.cleanup()

    def test_history_busy_cross_process_no_preemption(self) -> None:
        root_tmp, hist_tmp = self._shared()
        try:
            project = str(Path(root_tmp.name).resolve())
            history = Path(hist_tmp.name).resolve()
            env = {
                "CB_BATON_ROOTS": project,
                "CB_BATON_HISTORY_DIR": str(history),
            }
            client_a = McpClient(env)
            try:
                client_a.initialize()
                sent, send_err = client_a.call_tool(
                    "cb_send", {"task": "[slow:1.5] busy-session"}
                )
                self.assertFalse(send_err, sent)
                sid = sent["session_id"]
                state_file = history / "sessions.json"
                deadline = time.monotonic() + 2.0
                observed_running = False
                while time.monotonic() < deadline:
                    try:
                        data = json.loads(state_file.read_text(encoding="utf-8"))
                        if data["sessions"] and data["sessions"][0]["last_state"] == "running":
                            observed_running = True
                            break
                    except (OSError, ValueError):
                        pass
                    time.sleep(0.02)
                self.assertTrue(observed_running, "history should record running state")

                client_b = McpClient(env)
                try:
                    client_b.initialize()
                    b_listed, b_list_err = client_b.call_tool(
                        "cb_list_sessions", {"include_history": True}
                    )
                    self.assertFalse(b_list_err, b_listed)
                    self.assertEqual(len(b_listed["history"]), 1)
                    self.assertTrue(b_listed["history"][0]["busy"])
                    blocked, blocked_err = client_b.call_tool(
                        "cb_dispatch",
                        {
                            "task": "[model] intrude",
                            "session_id": sid,
                            "wait_timeout_s": 5,
                        },
                    )
                    self.assertTrue(blocked_err, blocked)
                    self.assertEqual(blocked["error"]["code"], "session_busy")
                    self.assertIn("其他 MCP 进程", blocked["error"]["message"])
                    self.assertIn("禁止抢占", blocked["error"]["message"])
                    health, _ = client_b.call_tool("cb_health", {"probe": False})
                    self.assertEqual(health["active_sessions"], 0)
                    self.assertEqual(health["active_runs"], 0)
                finally:
                    client_b.close()

                done, done_err = client_a.call_tool(
                    "cb_wait", {"run_id": sent["run_id"], "timeout_s": 5}
                )
                self.assertFalse(done_err, done)
                self.assertFalse(done["timed_out"])
                self.assertEqual(done["ended"][0]["state"], "completed")
                self.assertEqual(done["ended"][0]["final_text"], "slow-working done")
            finally:
                client_a.close()

            client_c = McpClient(env)
            try:
                client_c.initialize()
                restored, restore_err = client_c.call_tool(
                    "cb_dispatch",
                    {
                        "task": "[model] after-owner-exit",
                        "session_id": sid,
                        "wait_timeout_s": 5,
                    },
                )
                self.assertFalse(restore_err, restored)
                self.assertTrue(restored["continued_session"])
                self.assertEqual(restored["state"], "completed")
                self.assertIn("MODEL=deepseek-v4.1-flash;EFFORT=none;TURN=2", restored["final_text"])
            finally:
                client_c.close()
        finally:
            hist_tmp.cleanup()
            root_tmp.cleanup()

    def test_history_restore_requires_load_session_and_cleans_up(self) -> None:
        root_tmp, hist_tmp = self._shared()
        try:
            project = str(Path(root_tmp.name).resolve())
            history = Path(hist_tmp.name).resolve()
            env = {
                "CB_BATON_ROOTS": project,
                "CB_BATON_HISTORY_DIR": str(history),
            }
            client1 = McpClient(env)
            try:
                client1.initialize()
                first, err = client1.call_tool(
                    "cb_dispatch", {"task": "[model] load-session-source", "wait_timeout_s": 5}
                )
                self.assertFalse(err, first)
                sid = first["session_id"]
            finally:
                client1.close()

            with tempfile.TemporaryDirectory(prefix="cb-baton-history-pid-") as pid_dir:
                pid_path = str(Path(pid_dir) / "child.pid")
                client_no_load = McpClient(
                    {**env, "CB_MOCK_LOAD_SESSION": "0", "CB_MOCK_PID_FILE": pid_path}
                )
                try:
                    client_no_load.initialize()
                    payload, is_error = client_no_load.call_tool(
                        "cb_dispatch",
                        {"task": "must-not-run", "session_id": sid, "wait_timeout_s": 5},
                    )
                    self.assertTrue(is_error, payload)
                    self.assertEqual(payload["error"]["code"], "session_resume_unsupported")
                    self.assertIn("loadSession", payload["error"]["message"])
                    wait_for_dead(pid_path)
                    health, _ = client_no_load.call_tool("cb_health", {"probe": False})
                    self.assertEqual(health["active_sessions"], 0)
                    self.assertEqual(health["active_runs"], 0)
                    state_files = list((history / ".mock_state").glob("*.json"))
                    self.assertEqual(len(state_files), 1)
                    self.assertEqual(json.loads(state_files[0].read_text(encoding="utf-8"))["turns"], 1)
                finally:
                    client_no_load.close()

            with tempfile.TemporaryDirectory(prefix="cb-baton-history-state-") as fresh_state, \
                    tempfile.TemporaryDirectory(prefix="cb-baton-history-pid-") as pid_dir:
                pid_path = str(Path(pid_dir) / "child.pid")
                client_load_fail = McpClient(
                    {
                        "CB_BATON_BACKEND": "acp",
                        "CB_BATON_CLI": str(ROOT / "cb_baton" / "mock_acp.py"),
                        "CB_BATON_CLI_ARGS_JSON": '["--acp"]',
                        "CB_BATON_ROOTS": project,
                        "CB_BATON_HISTORY_DIR": str(history),
                        "CB_MOCK_STATE_DIR": str(Path(fresh_state).resolve()),
                        "CB_MOCK_PID_FILE": pid_path,
                    }
                )
                try:
                    client_load_fail.initialize()
                    payload, is_error = client_load_fail.call_tool(
                        "cb_dispatch",
                        {"task": "must-not-run", "session_id": sid, "wait_timeout_s": 5},
                    )
                    self.assertTrue(is_error, payload)
                    self.assertEqual(payload["error"]["code"], "acp_error")
                    self.assertIn("恢复历史会话失败", payload["error"]["message"])
                    self.assertIn("session/load", payload["error"]["message"])
                    wait_for_dead(pid_path)
                    health, _ = client_load_fail.call_tool("cb_health", {"probe": False})
                    self.assertEqual(health["active_sessions"], 0)
                    self.assertEqual(health["active_runs"], 0)
                finally:
                    client_load_fail.close()
        finally:
            hist_tmp.cleanup()
            root_tmp.cleanup()

    def test_history_optional_dir_creation_and_invalid_config(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-history-parent-") as parent, \
                tempfile.TemporaryDirectory(prefix="cb-baton-history-root-") as root:
            project = str(Path(root).resolve())
            history = Path(parent).resolve() / "new_history"
            self.assertFalse(history.exists())
            client = McpClient(
                {"CB_BATON_ROOTS": project, "CB_BATON_HISTORY_DIR": str(history)}
            )
            try:
                client.initialize()
                result, err = client.call_tool(
                    "cb_dispatch", {"task": "[model] creates-history", "wait_timeout_s": 5}
                )
                self.assertFalse(err, result)
                self.assertTrue(history.is_dir())
                self.assertTrue((history / "sessions.json").is_file())
                health, _ = client.call_tool("cb_health", {"probe": False})
                self.assertTrue(health["history"]["enabled"])
                self.assertIsNone(health["history"]["error"])
            finally:
                client.close()

            client_bad = McpClient(
                {"CB_BATON_ROOTS": project, "CB_BATON_HISTORY_DIR": "relative/history"}
            )
            try:
                client_bad.initialize()
                health, _ = client_bad.call_tool("cb_health", {"probe": False})
                self.assertFalse(health["history"]["enabled"])
                self.assertTrue(health["history"]["configured"])
                self.assertIn("绝对路径", health["history"]["error"])
                result, err = client_bad.call_tool(
                    "cb_dispatch", {"task": "x", "session_id": "not-known", "wait_timeout_s": 5}
                )
                self.assertTrue(err, result)
                self.assertEqual(result["error"]["code"], "history_unavailable")
                listed, list_err = client_bad.call_tool(
                    "cb_list_sessions", {"include_history": True}
                )
                self.assertFalse(list_err, listed)
                self.assertFalse(listed["history_enabled"])
                self.assertIn("绝对路径", listed.get("history_error", ""))
            finally:
                client_bad.close()

    def test_history_store_cross_process_writes_and_limit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-history-store-") as tmp, \
                tempfile.TemporaryDirectory(prefix="cb-baton-history-project-") as project:
            directory = Path(tmp).resolve()
            cwd = str(Path(project).resolve())
            store = HistoryStore(directory, max_sessions=3)
            for index in range(5):
                store.upsert(
                    {
                        "session_id": f"s{index}",
                        "cwd": cwd,
                        "model": "deepseek-v4.1-flash",
                        "effort": None,
                        "last_state": "completed",
                    }
                )
            entries = store.list_entries()
            self.assertEqual([item["session_id"] for item in entries], ["s4", "s3", "s2"])
            with self.assertRaises(HistoryError):
                store.upsert(
                    {
                        "session_id": "bad",
                        "cwd": "relative",
                        "model": "deepseek-v4.1-flash",
                        "effort": None,
                        "last_state": "completed",
                    }
                )
            with self.assertRaises(HistoryError):
                store.upsert(
                    {
                        "session_id": "bad-state",
                        "cwd": cwd,
                        "model": "deepseek-v4.1-flash",
                        "effort": None,
                        "last_state": "secret-state",
                    }
                )

            concurrent_dir = directory / "concurrent"
            concurrent_dir.mkdir()
            script = (
                "import sys\n"
                f"sys.path.insert(0, {str(ROOT)!r})\n"
                "from pathlib import Path\n"
                "from cb_baton.history import HistoryStore\n"
                "store = HistoryStore(Path(sys.argv[1]))\n"
                "prefix = sys.argv[2]\n"
                "cwd = sys.argv[3]\n"
                "for i in range(10):\n"
                "    store.upsert({'session_id': f'{prefix}-{i}', 'cwd': cwd, "
                "'model': 'deepseek-v4.1-flash', 'effort': None, 'last_state': 'completed'})\n"
            )
            env = clean_env()
            procs = [
                subprocess.Popen(
                    [sys.executable, "-c", script, str(concurrent_dir), f"p{n}", cwd],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for n in range(4)
            ]
            for proc in procs:
                out, err = proc.communicate(timeout=20)
                self.assertEqual(proc.returncode, 0, (out, err))
            all_entries = HistoryStore(concurrent_dir).list_entries()
            self.assertEqual(len(all_entries), 40)
            self.assertEqual(len({item["session_id"] for item in all_entries}), 40)
            for item in all_entries:
                self.assertEqual(
                    set(item.keys()),
                    {"session_id", "cwd", "model", "effort", "last_state"},
                )


class ConfigAndUnitTests(unittest.TestCase):
    def _env(self, **overrides: str) -> dict[str, str]:
        env = clean_env()
        env.pop("CB_BATON_BACKEND", None)
        for key, value in overrides.items():
            env[key] = value
        return env

    def test_invalid_root_and_missing_root(self) -> None:
        cfg = load_config(self._env())
        self.assertIsNone(cfg.backend)
        self.assertIsNotNone(cfg.roots_error)
        cfg2 = load_config(self._env(CB_BATON_ROOTS="/"))
        self.assertIsNotNone(cfg2.roots_error)
        self.assertIn("根目录", cfg2.roots_error or "")
        cfg3 = load_config(self._env(CB_BATON_ROOTS="relative/path"))
        self.assertIsNotNone(cfg3.roots_error)
        self.assertIn("绝对路径", cfg3.roots_error or "")

    def test_cli_explicit_directory_and_ide_launcher_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = "/Applications/CodeBuddy CN.app/Contents/Resources/app/extensions/genie/harness/node_modules/@tencent-ai/agent-harness-darwin-arm64/bin/runtime/codebuddy"
            if os.path.isdir(target):
                cfg = load_config(self._env(CB_BATON_BACKEND="acp", CB_BATON_CLI=target, CB_BATON_ROOTS=tmp))
                self.assertIsNone(cfg.backend)
                self.assertFalse(cfg.cli_usable)
                self.assertIn("不是可执行文件", cfg.cli_error or "")
                self.assertIn("目录", cfg.cli_error or "")
            fake = Path(tmp) / "codebuddy-ide-cli"
            fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake.chmod(0o755)
            cfg2 = load_config(self._env(CB_BATON_BACKEND="acp", CB_BATON_CLI=str(fake), CB_BATON_ROOTS=tmp))
            self.assertIsNone(cfg2.backend)
            self.assertIn("IDE CLI", cfg2.cli_error or "")

    def test_cli_args_must_include_acp_and_mock_backend_is_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            executable = Path(tmp) / "codebuddy"
            executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            executable.chmod(0o755)
            cfg = load_config(
                self._env(
                    CB_BATON_BACKEND="acp",
                    CB_BATON_CLI=str(executable),
                    CB_BATON_CLI_ARGS_JSON='["--print"]',
                    CB_BATON_ROOTS=tmp,
                )
            )
            self.assertIsNone(cfg.backend)
            self.assertIn("--acp", cfg.cli_error or "")
            cfg_ok = load_config(self._env(CB_BATON_BACKEND="auto", CB_BATON_CLI=str(executable), CB_BATON_ROOTS=tmp))
            self.assertEqual(cfg_ok.backend, "acp")
            cfg_mock = load_config(self._env(CB_BATON_BACKEND="mock", CB_BATON_CLI=str(executable), CB_BATON_ROOTS=tmp))
            self.assertEqual(cfg_mock.backend, "mock")
            cfg_auto_no_cli = load_config(self._env(CB_BATON_BACKEND="auto", CB_BATON_ROOTS=tmp))
            self.assertIsNone(cfg_auto_no_cli.backend)

    def test_invalid_timeout_config_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(
                self._env(CB_BATON_BACKEND="mock", CB_BATON_ROOTS=tmp, CB_BATON_RUN_TIMEOUT_S="nope")
            )
            self.assertIsNone(cfg.backend)
            self.assertTrue(any("CB_BATON_RUN_TIMEOUT_S" in e for e in cfg.errors))

    def test_approval_config_modes_timeout_and_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = self._env(CB_BATON_BACKEND="mock", CB_BATON_ROOTS=tmp)
            cfg = load_config(base)
            self.assertEqual(cfg.approval_mode, "reject")
            self.assertEqual(cfg.approval_timeout_s, 120.0)
            self.assertEqual(cfg.backend, "mock")

            cfg_native = load_config(
                self._env(
                    CB_BATON_BACKEND="mock",
                    CB_BATON_ROOTS=tmp,
                    CB_BATON_APPROVAL="native",
                    CB_BATON_APPROVAL_TIMEOUT_S="3.5",
                )
            )
            self.assertEqual(cfg_native.approval_mode, "native")
            self.assertEqual(cfg_native.approval_timeout_s, 3.5)
            self.assertEqual(cfg_native.backend, "mock")

            cfg_bad = load_config(
                self._env(CB_BATON_BACKEND="mock", CB_BATON_ROOTS=tmp, CB_BATON_APPROVAL="auto")
            )
            self.assertIsNone(cfg_bad.backend)
            self.assertTrue(any("CB_BATON_APPROVAL" in e for e in cfg_bad.errors))
            cfg_bad_timeout = load_config(
                self._env(
                    CB_BATON_BACKEND="mock",
                    CB_BATON_ROOTS=tmp,
                    CB_BATON_APPROVAL_TIMEOUT_S="nope",
                )
            )
            self.assertIsNone(cfg_bad_timeout.backend)
            self.assertTrue(any("CB_BATON_APPROVAL_TIMEOUT_S" in e for e in cfg_bad_timeout.errors))

    def test_workspace_home_config_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outer:
            root = Path(tmp).resolve()
            parent = Path(outer).resolve()
            home = parent / "home"
            home.mkdir()
            not_dir = parent / "not-dir"
            not_dir.write_text("x", encoding="utf-8")
            inside_root = root / "nested-home"
            inside_root.mkdir()
            static_inside_home = home / "static-child"
            static_inside_home.mkdir()

            good = load_config(
                self._env(
                    CB_BATON_BACKEND="mock",
                    CB_BATON_ROOTS=str(root),
                    CB_BATON_WORKSPACE_HOME=str(home),
                )
            )
            self.assertEqual(good.workspace_home, home)
            self.assertIsNone(good.workspace_home_error)
            self.assertTrue(good.ready_for_send)

            bad_values = [
                "relative/home",
                str(parent / "missing"),
                str(not_dir),
                "/",
                str(root),
                str(inside_root),
            ]
            for bad in bad_values:
                cfg = load_config(
                    self._env(
                        CB_BATON_BACKEND="mock",
                        CB_BATON_ROOTS=str(root),
                        CB_BATON_WORKSPACE_HOME=bad,
                    )
                )
                self.assertIsNone(cfg.workspace_home, bad)
                self.assertTrue(cfg.workspace_home_error, bad)
                self.assertEqual(cfg.backend, "mock", bad)
                self.assertTrue(cfg.ready_for_send, bad)
                self.assertFalse(cfg.errors, bad)

            overlap = load_config(
                self._env(
                    CB_BATON_BACKEND="mock",
                    CB_BATON_ROOTS=str(static_inside_home),
                    CB_BATON_WORKSPACE_HOME=str(home),
                )
            )
            self.assertIsNone(overlap.workspace_home)
            self.assertIn("重叠", overlap.workspace_home_error or "")
            self.assertEqual(overlap.backend, "mock")

    def test_version_and_help_parser_formats(self) -> None:
        self.assertEqual(CB_VERSION, "0.2.0-beta.2")
        parsed = parse_cli_help(
            "Available models: foo, bar\n"
            "Options:\n"
            "  --effort <level>  Thinking effort for a new session: low, high, or max\n"
        )
        self.assertEqual(parsed["models"], ["foo", "bar"])
        self.assertEqual(parsed["efforts"], ["low", "high", "max"])
        parsed2 = parse_cli_help(
            "Options:\n"
            "  --model <id>  Model (choices: alpha, beta)\n"
            "  --effort <level>  Effort values: minimal, medium\n"
        )
        self.assertEqual(parsed2["models"], ["alpha", "beta"])
        self.assertEqual(parsed2["efforts"], ["minimal", "medium"])
        parsed3 = parse_cli_help(
            "Models:\n  model-x  First\n  model-y  Second (default)\n"
        )
        self.assertEqual(parsed3["models"], ["model-x", "model-y"])
        self.assertEqual(parsed3["default_model"], "model-y")
        ide_help = (
            "CodeBuddy IDE CLI\n\nOptions:\n"
            "  --model <id>  Set the model for this session\n"
            "  --effort <level>  Thinking effort for a new session: minimal, low, medium, high, xhigh, or max\n"
        )
        parsed4 = parse_cli_help(ide_help)
        self.assertEqual(parsed4["models"], [])
        self.assertEqual(parsed4["efforts"], ["minimal", "low", "medium", "high", "xhigh", "max"])

    def test_help_parser_isolates_params_and_ignores_boolean_defaults(self) -> None:
        real_help = (
            "Options:\n"
            "  --json              Output JSON (default: false)\n"
            "  --model <model>     Model for the current session. Currently supported: "
            "(hy4std, deepseek-v4.1-flash)\n"
            "  --effort <level>    Reasoning effort level "
            "(minimal, low, medium, high, xhigh, max)\n"
            "  --stream            Stream output (default: false)\n"
        )
        parsed = parse_cli_help(real_help)
        self.assertEqual(parsed["models"], ["hy4std", "deepseek-v4.1-flash"])
        self.assertEqual(
            parsed["efforts"],
            ["minimal", "low", "medium", "high", "xhigh", "max"],
        )
        self.assertIsNone(parsed["default_model"])
        self.assertIsNone(parsed["default_effort"])

        # Boolean default annotations on surrounding options, or inline flags
        # mentioned inside a description, must not leak into model/effort.
        same_line = (
            "Options:\n"
            "  --pretend           Pretend (default: false) "
            "\n"
            "  --model <model> Model for the current session; unlike --dry-run "
            "this option selects a model. Currently supported: "
            "(hy4std, deepseek-v4.1-flash) (default: false)\n"
            "  --dry-run (default: false)\n"
            "  --effort <level> Reasoning effort level "
            "(minimal, low, medium, high, xhigh, max) (default: false)\n"
            "  --verbose (default: false)\n"
        )
        parsed_same = parse_cli_help(same_line)
        self.assertEqual(parsed_same["models"], ["hy4std", "deepseek-v4.1-flash"])
        self.assertEqual(
            parsed_same["efforts"],
            ["minimal", "low", "medium", "high", "xhigh", "max"],
        )
        self.assertIsNone(parsed_same["default_model"])
        self.assertIsNone(parsed_same["default_effort"])

        trailing_bool = (
            "Options:\n"
            "  --model <model> Model for the current session. Currently supported: "
            "(hy4std, deepseek-v4.1-flash) (default: false)\n"
            "  --effort <level> Reasoning effort level "
            "(minimal, low, medium, high, xhigh, max) (default: false)\n"
        )
        parsed_trailing = parse_cli_help(trailing_bool)
        self.assertEqual(parsed_trailing["models"], ["hy4std", "deepseek-v4.1-flash"])
        self.assertEqual(len(parsed_trailing["efforts"]), 6)
        self.assertIsNone(parsed_trailing["default_model"])
        self.assertIsNone(parsed_trailing["default_effort"])

        # Real 2.191.3 layout: another option's description mentions --model
        # and contains comma-separated numeric examples.  It must not be
        # treated as a --model declaration or contribute fake models.
        context_window_help = (
            "Options:\n"
            "  --model <model>        Model for the current session. Currently supported: "
            "(hy4std, deepseek-v4.1-flash)\n"
            "  --context-window <auto|default|max|tokens>       Context window budget capped by "
            "the model remote limit (when combined with --model, applies only to that model; "
            "otherwise process default). Accepts exact integers (e.g. 400000, 131072) or k/m "
            "shorthand (e.g. 400k, 1m). (default: \"auto\")\n"
            "  --effort <level>       Reasoning effort level "
            "(minimal, low, medium, high, xhigh, max)\n"
        )
        parsed_context = parse_cli_help(context_window_help)
        self.assertEqual(parsed_context["models"], ["hy4std", "deepseek-v4.1-flash"])
        self.assertNotIn("400000", parsed_context["models"])
        self.assertNotIn("131072", parsed_context["models"])
        self.assertEqual(
            parsed_context["efforts"],
            ["minimal", "low", "medium", "high", "xhigh", "max"],
        )
        self.assertIsNone(parsed_context["default_model"])
        self.assertIsNone(parsed_context["default_effort"])

        # Put the prose reference before the real --model declaration too.
        reordered_context_help = (
            "Options:\n"
            "  --context-window <auto|default|max|tokens>       Context window budget capped by "
            "the model remote limit (when combined with --model, applies only to that model; "
            "otherwise process default). Accepts exact integers (e.g. 400000, 131072) or k/m "
            "shorthand (e.g. 400k, 1m). (default: \"auto\")\n"
            "  --model <model>        Model for the current session. Currently supported: "
            "(hy4std, deepseek-v4.1-flash)\n"
            "  --effort <level>       Reasoning effort level "
            "(minimal, low, medium, high, xhigh, max)\n"
        )
        parsed_reordered = parse_cli_help(reordered_context_help)
        self.assertEqual(parsed_reordered["models"], ["hy4std", "deepseek-v4.1-flash"])
        self.assertIsNone(parsed_reordered["default_model"])
        self.assertIsNone(parsed_reordered["default_effort"])

        # Genuine non-boolean defaults still parse.
        valid_defaults = (
            "Options:\n"
            "  --model <model> Model for the current session. Currently supported: "
            "(hy4std, deepseek-v4.1-flash) (default: hy4std)\n"
            "  --effort <level> Reasoning effort level "
            "(minimal, low, medium, high, xhigh, max) (default: high)\n"
        )
        parsed_valid = parse_cli_help(valid_defaults)
        self.assertEqual(parsed_valid["default_model"], "hy4std")
        self.assertEqual(parsed_valid["default_effort"], "high")
        self.assertEqual(parsed_valid["models"], ["hy4std", "deepseek-v4.1-flash"])
        self.assertEqual(len(parsed_valid["efforts"]), 6)

    def test_model_effort_config_priority_and_duplicate_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            executable = Path(tmp) / "codebuddy"
            executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            executable.chmod(0o755)
            base = self._env(CB_BATON_BACKEND="mock", CB_BATON_ROOTS=tmp)
            cfg = load_config(base)
            self.assertEqual(cfg.default_model, "deepseek-v4.1-flash")
            self.assertIsNone(cfg.configured_model)
            self.assertIsNone(cfg.default_effort)
            argv, _ = cfg.spawn_command("/mock-state")
            self.assertEqual(argv[-3:], ["--acp", "--model", "deepseek-v4.1-flash"])
            self.assertEqual(argv.count("--model"), 1)
            self.assertNotIn("--effort", argv)

            cli_cfg = load_config(
                self._env(
                    CB_BATON_BACKEND="mock",
                    CB_BATON_ROOTS=tmp,
                    CB_BATON_CLI_ARGS_JSON=json.dumps(
                        ["--acp", "--permission-mode", "default", "--model=deepseek-v4.1", "--effort", "high"]
                    ),
                )
            )
            self.assertEqual(cli_cfg.configured_model, "deepseek-v4.1")
            self.assertEqual(cli_cfg.configured_effort, "high")
            self.assertEqual(cli_cfg.default_model, "deepseek-v4.1")
            self.assertEqual(cli_cfg.default_effort, "high")
            argv, _ = cli_cfg.spawn_command(
                "/mock-state", model="deepseek-v4.1-pro", effort="low"
            )
            self.assertEqual(argv.count("--model"), 1)
            self.assertEqual(argv.count("--effort"), 1)
            self.assertEqual(argv[argv.index("--model") + 1], "deepseek-v4.1-pro")
            self.assertEqual(argv[argv.index("--effort") + 1], "low")
            acp_cli_cfg = load_config(
                self._env(
                    CB_BATON_BACKEND="acp",
                    CB_BATON_CLI=str(executable),
                    CB_BATON_ROOTS=tmp,
                    CB_BATON_CLI_ARGS_JSON=json.dumps(
                        ["--acp", "--permission-mode", "default", "--model=deepseek-v4.1", "--effort", "high"]
                    ),
                )
            )
            argv, _ = acp_cli_cfg.spawn_command(
                "", model="deepseek-v4.1-pro", effort="low"
            )
            self.assertIn("--permission-mode", argv)
            self.assertEqual(argv.count("--model"), 1)
            self.assertEqual(argv.count("--effort"), 1)

            env_cfg = load_config(
                self._env(
                    CB_BATON_BACKEND="mock",
                    CB_BATON_ROOTS=tmp,
                    CB_BATON_MODEL="deepseek-v4.1",
                    CB_BATON_EFFORT="medium",
                )
            )
            self.assertEqual(env_cfg.default_model, "deepseek-v4.1")
            self.assertEqual(env_cfg.default_effort, "medium")
            argv, _ = env_cfg.spawn_command("/mock-state")
            self.assertEqual(argv[argv.index("--model") + 1], "deepseek-v4.1")
            self.assertEqual(argv[argv.index("--effort") + 1], "medium")

            acp_base = self._env(
                CB_BATON_BACKEND="acp",
                CB_BATON_CLI=str(executable),
                CB_BATON_ROOTS=tmp,
            )
            for bad_args, expected_fragment in [
                (["--acp", "--model", "a", "--model", "b"], "重复的 --model"),
                (["--acp", "--model=a", "--model", "b"], "重复的 --model"),
                (["--acp", "--effort", "low", "--effort=high"], "重复的 --effort"),
                (["--acp", "--model"], "缺少值"),
                (["--acp", "--model", "--effort", "high"], "缺少值"),
                (["--acp", "--model=--bad"], "格式无效"),
                (["--acp", "--model", "bad model"], "格式无效"),
            ]:
                bad = load_config(
                    {**acp_base, "CB_BATON_CLI_ARGS_JSON": json.dumps(bad_args)}
                )
                self.assertIsNone(bad.backend, bad_args)
                self.assertTrue(bad.errors, bad_args)
                self.assertIn(expected_fragment, " ".join(bad.errors), bad_args)
                self.assertIsNotNone(bad.cli_error, bad_args)
            bad_mock = load_config(
                {
                    **base,
                    "CB_BATON_CLI_ARGS_JSON": json.dumps(["--acp", "--model", "a", "--model", "b"]),
                }
            )
            self.assertIsNone(bad_mock.backend)
            self.assertTrue(any("--model" in e for e in bad_mock.errors))
            conflict = load_config(
                {
                    **base,
                    "CB_BATON_MODEL": "foo",
                    "CB_BATON_CLI_ARGS_JSON": json.dumps(["--acp", "--model", "bar"]),
                }
            )
            self.assertIsNone(conflict.backend)
            self.assertTrue(any("冲突" in e for e in conflict.errors))
            invalid_env = load_config({**base, "CB_BATON_MODEL": "bad model"})
            self.assertIsNone(invalid_env.backend)
            self.assertTrue(any("CB_BATON_MODEL" in e for e in invalid_env.errors))

    def test_history_dir_config_validation(self) -> None:
        with tempfile.TemporaryDirectory() as parent, tempfile.TemporaryDirectory() as root:
            parent_path = Path(parent).resolve()
            root_path = Path(root).resolve()
            home = parent_path / "home"
            home.mkdir()
            not_dir = parent_path / "not-dir"
            not_dir.write_text("x", encoding="utf-8")
            base = self._env(
                CB_BATON_BACKEND="mock",
                CB_BATON_ROOTS=str(root_path),
                CB_BATON_WORKSPACE_HOME=str(home),
            )
            cfg = load_config(base)
            self.assertIsNone(cfg.history_dir)
            self.assertIsNone(cfg.history_error)
            self.assertEqual(cfg.backend, "mock")

            good_existing = load_config({**base, "CB_BATON_HISTORY_DIR": str(parent_path / "state")})
            self.assertEqual(good_existing.history_dir, parent_path / "state")
            self.assertIsNone(good_existing.history_error)
            self.assertFalse((parent_path / "state").exists())
            self.assertEqual(good_existing.backend, "mock")
            self.assertFalse(good_existing.errors)

            good_new = load_config({**base, "CB_BATON_HISTORY_DIR": str(parent_path / "new-state")})
            self.assertEqual(good_new.history_dir, parent_path / "new-state")
            self.assertIsNone(good_new.history_error)
            self.assertFalse((parent_path / "new-state").exists())

            inside_root = root_path / "history"
            bad_cases = [
                ("relative/history", "绝对路径"),
                (str(inside_root), "重叠"),
                (str(parent_path), "重叠"),
                (str(not_dir), "不是目录"),
                (str(home / "nested"), "WORKSPACE_HOME"),
                (str(home), "WORKSPACE_HOME"),
            ]
            for bad_path, fragment in bad_cases:
                bad = load_config({**base, "CB_BATON_HISTORY_DIR": bad_path})
                self.assertIsNone(bad.history_dir, bad_path)
                self.assertTrue(bad.history_error, bad_path)
                self.assertIn(fragment, bad.history_error or "", bad_path)
                self.assertEqual(bad.backend, "mock", bad_path)
                self.assertFalse(bad.errors, bad_path)
                self.assertFalse(inside_root.exists(), bad_path)
            if os.name != "nt":
                link = parent_path / "history-link"
                os.symlink(home, link)
                linked = load_config({**base, "CB_BATON_HISTORY_DIR": str(link)})
                self.assertIsNone(linked.history_dir)
                self.assertIn("符号链接", linked.history_error or "")
                self.assertEqual(linked.backend, "mock")

    def test_hybrid_auto_policy_paths(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-hybrid-policy-") as outer:
            outer_path = Path(outer).resolve()
            cwd = outer_path / "project"
            cwd.mkdir()
            cwd_str = str(cwd)
            (cwd / "docs" / "nested").mkdir(parents=True)
            safe_md = cwd / "safe.md"
            safe_md.write_text("ok", encoding="utf-8")
            safe_txt = cwd / "safe.txt"
            safe_txt.write_text("ok", encoding="utf-8")
            safe_rst = cwd / "guide.rst"
            safe_rst.write_text("ok", encoding="utf-8")
            nested_md = cwd / "docs" / "nested" / "guide.md"
            nested_md.write_text("ok", encoding="utf-8")
            for name in ("secret.md", "credentials.md", "AGENTS.md", "config.txt"):
                (cwd / name).write_text("x", encoding="utf-8")
            (cwd / ".hidden.md").write_text("x", encoding="utf-8")
            (cwd / "notes.py").write_text("x", encoding="utf-8")
            existing = cwd / "existing.md"
            existing.write_text("old", encoding="utf-8")
            (cwd / "docs.md").mkdir()
            outside = outer_path / "outside.md"
            outside.write_text("outside", encoding="utf-8")
            symlink = cwd / "link.md"
            symlink_dir = cwd / "link-dir"
            if os.name != "nt":
                os.symlink(safe_md, symlink)
                os.symlink(outer_path, symlink_dir)
            hardlink = cwd / "hardlink.md"
            try:
                os.link(existing, hardlink)
                has_hardlink = True
            except OSError:
                has_hardlink = False

            def check(tool: str, raw: Any, allowed: bool, reason_fragment: str = "") -> None:
                ok, reason = evaluate_hybrid_auto(tool, raw, cwd_str)
                self.assertEqual(ok, allowed, (tool, raw, reason))
                if reason_fragment:
                    self.assertIn(reason_fragment, reason, (tool, raw, reason))

            check("Read", {"file_path": str(safe_md)}, True, "safe_read_document")
            check("Read", {"file_path": str(safe_txt)}, True)
            check("Read", {"file_path": str(safe_rst)}, True)
            check("Read", {"file_path": str(nested_md)}, True)
            check("Write", {"file_path": str(cwd / "new.md"), "content": "hello"}, True)
            check(
                "Write",
                {"file_path": str(cwd / "docs" / "nested" / "new.rst"), "content": "hello"},
                True,
            )

            check("Bash", {"file_path": str(safe_md)}, False, "unsupported_tool")
            check("Delete", {"file_path": str(safe_md)}, False, "unsupported_tool")
            check("Install", {"file_path": str(safe_md)}, False, "unsupported_tool")
            check("read", {"file_path": str(safe_md)}, False, "unsupported_tool")
            check("Read", None, False, "raw_input_not_object")
            check("Read", "safe.md", False, "raw_input_not_object")
            check("Read", {"file_path": "safe.md"}, False, "path_not_absolute")
            check("Read", {"file_path": str(outside)}, False, "outside_cwd")
            check(
                "Read",
                {"file_path": f"{cwd_str}/docs/../safe.md"},
                False,
                "path_traversal",
            )
            check("Read", {"file_path": str(cwd / ".hidden.md")}, False, "hidden_or_sensitive")
            check("Read", {"file_path": str(cwd / "secret.md")}, False, "hidden_or_sensitive")
            check("Read", {"file_path": str(cwd / "credentials.md")}, False, "hidden_or_sensitive")
            check("Read", {"file_path": str(cwd / "config.txt")}, False, "hidden_or_sensitive")
            check("Read", {"file_path": str(cwd / "AGENTS.md")}, False, "hidden_or_sensitive")
            check("Read", {"file_path": str(cwd / "notes.py")}, False, "unsupported_extension")
            check("Read", {"file_path": str(cwd / "missing.md")}, False, "missing_path")
            check("Read", {"file_path": str(cwd / "docs.md")}, False, "not_regular_file")
            check("Read", {"file_path": str(cwd)}, False, "invalid_path")
            check(
                "Read",
                {"file_path": str(safe_md), "offset": 0},
                False,
                "unexpected_arguments",
            )
            if os.name != "nt":
                check("Read", {"file_path": str(symlink)}, False, "link_or_reparse_point")
                check(
                    "Write",
                    {"file_path": str(symlink_dir / "new.md"), "content": "x"},
                    False,
                    "link_or_reparse_point",
                )
            if has_hardlink:
                check("Read", {"file_path": str(hardlink)}, False, "hardlink")
            check(
                "Write",
                {"file_path": str(existing), "content": "overwrite"},
                False,
                "overwrite_existing",
            )
            check(
                "Write",
                {"file_path": str(cwd / "missing-dir" / "new.md"), "content": "x"},
                False,
                "missing_path",
            )
            check(
                "Write",
                {"file_path": str(cwd / "new.md"), "content": "x" * (64 * 1024 + 1)},
                False,
                "unsafe_write_content",
            )
            check(
                "Write",
                {"file_path": str(cwd / "new.md"), "content": "bad\x00text"},
                False,
                "unsafe_write_content",
            )
            check(
                "Write",
                {"file_path": str(cwd / "new.md"), "content": 123},
                False,
                "unsafe_write_content",
            )
            check(
                "Write",
                {"file_path": str(cwd / "new.md")},
                False,
                "unexpected_arguments",
            )
            check(
                "Write",
                {"file_path": str(cwd / "new.md"), "content": "x", "mode": "append"},
                False,
                "unexpected_arguments",
            )
            check(
                "Write",
                {"file_path": str(cwd / ".hidden.md"), "content": "x"},
                False,
                "hidden_or_sensitive",
            )

            self.assertEqual(
                request_tool_name({"codebuddy.ai/toolName": "Read"}, {}), "Read"
            )
            self.assertEqual(
                request_tool_name(
                    None, {"_meta": {"codebuddy.ai/toolName": "Write"}}
                ),
                "Write",
            )
            self.assertIsNone(
                request_tool_name(
                    {"codebuddy.ai/toolName": "Read"},
                    {"_meta": {"codebuddy.ai/toolName": "Write"}},
                )
            )
            self.assertIsNone(request_tool_name({}, {}))


class QueueAndReadbackTests(unittest.TestCase):
    """Parity additions: aliases, bounded FIFO queue, memory readback and titles."""

    @staticmethod
    def _wait_for(predicate, timeout: float = 6.0, message: str = "condition") -> Any:
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = predicate()
            if last:
                return last
            time.sleep(0.02)
        raise AssertionError(f"timed out waiting for {message} (last={last!r})")

    def test_01_message_and_reasoning_effort_aliases_conflict_and_steer_reject(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            first, err = client.call_tool(
                "cb_send", {"message": "alias-one", "reasoning_effort": "high"}
            )
            self.assertFalse(err, first)
            sid = first["session_id"]
            self.assertEqual(first["effort"], "high")
            waited, _ = client.call_tool(
                "cb_wait", {"run_id": first["run_id"], "timeout_s": 5}
            )
            self.assertEqual(waited["ended"][0]["state"], "completed")
            self.assertIn("alias-one", waited["ended"][0]["final_text"])
            self.assertEqual(waited["ended"][0]["effort"], "high")

            same, err_same = client.call_tool(
                "cb_dispatch",
                {
                    "task": "same-text",
                    "message": "same-text",
                    "effort": "low",
                    "reasoning_effort": "low",
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(err_same, same)
            self.assertEqual(same["state"], "completed")
            self.assertEqual(same["effort"], "low")
            self.assertIn("same-text", same["final_text"])

            cont, err_cont = client.call_tool(
                "cb_dispatch",
                {
                    "message": "alias-continue",
                    "session_id": sid,
                    "reasoning_effort": "high",
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(err_cont, cont)
            self.assertEqual(cont["final_text"], "MOCK_OK(turn=2): alias-continue")
            self.assertEqual(cont["session_id"], sid)
            self.assertEqual(cont["effort"], "high")

            bad_cases = [
                ({"task": "a", "message": "b"}, "conflicting_inputs"),
                ({"message": "x", "effort": "low", "reasoning_effort": "high"}, "effort_conflict"),
                ({}, "invalid_params"),
                ({"message": "x", "mode": "bogus"}, "invalid_params"),
                ({"message": "x", "mode": "steer"}, "steer_unsupported"),
                ({"message": "x", "effort": ""}, "invalid_effort"),
            ]
            for tool in ("cb_send", "cb_dispatch"):
                for arguments, code in bad_cases:
                    payload, is_error = client.call_tool(tool, arguments)
                    self.assertTrue(is_error, (tool, arguments, payload))
                    self.assertEqual(payload["error"]["code"], code, (tool, arguments))

            steer_dispatch, err_sd = client.call_tool(
                "cb_dispatch", {"message": "x", "mode": "steer", "wait_timeout_s": 1}
            )
            self.assertTrue(err_sd, steer_dispatch)
            self.assertEqual(steer_dispatch["error"]["code"], "steer_unsupported")

            mismatch, err_mm = client.call_tool(
                "cb_dispatch",
                {
                    "message": "x",
                    "session_id": sid,
                    "reasoning_effort": "low",
                    "wait_timeout_s": 5,
                },
            )
            self.assertTrue(err_mm, mismatch)
            self.assertEqual(mismatch["error"]["code"], "session_effort_mismatch")

            listed, _ = client.call_tool("cb_list_sessions", {})
            self.assertEqual(len(listed["sessions"]), 2)
        finally:
            client.close()

    def test_02_followup_fifo_bounded_edit_remove_cancel_and_memory_view(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            alpha, err = client.call_tool(
                "cb_send", {"message": "[slow:0.8] Alpha"}
            )
            self.assertFalse(err, alpha)
            sid = alpha["session_id"]

            legacy_busy, err_busy = client.call_tool(
                "cb_send", {"task": "blocked", "session_id": sid}
            )
            self.assertTrue(err_busy, legacy_busy)
            self.assertEqual(legacy_busy["error"]["code"], "session_busy")

            bravo, err_b = client.call_tool(
                "cb_send",
                {"message": "Bravo", "session_id": sid, "mode": "followup"},
            )
            self.assertFalse(err_b, bravo)
            self.assertTrue(bravo["queued"])
            self.assertEqual(bravo["state"], "queued")
            self.assertEqual(bravo["mode"], "followup")
            self.assertEqual(bravo["queue_position"], 1)
            self.assertEqual(bravo["queued_behind"], alpha["run_id"])
            self.assertTrue(bravo["continued_session"])
            self.assertNotEqual(bravo["run_id"], alpha["run_id"])

            charlie, err_c = client.call_tool(
                "cb_send",
                {"task": "Charlie", "session_id": sid, "mode": "followup"},
            )
            self.assertFalse(err_c, charlie)
            self.assertEqual(charlie["queue_position"], 2)

            activity, err_a = client.call_tool(
                "cb_call",
                {"name": "cb_session_activity", "arguments": {"session_id": sid}},
            )
            self.assertFalse(err_a, activity)
            self.assertTrue(activity["busy"])
            self.assertEqual(activity["active_run_id"], alpha["run_id"])
            self.assertEqual(activity["queue_length"], 2)
            self.assertEqual(
                [r["run_id"] for r in activity["queued_runs"]],
                [bravo["run_id"], charlie["run_id"]],
            )
            self.assertEqual(
                [r["queue_position"] for r in activity["queued_runs"]], [1, 2]
            )
            self.assertNotIn("activity", activity)

            session_status, _ = client.call_tool("cb_status", {"session_id": sid})
            self.assertEqual(session_status["active_run_id"], alpha["run_id"])
            self.assertEqual(session_status["queue_length"], 2)
            self.assertEqual(
                [r["run_id"] for r in session_status["queued_runs"]],
                [bravo["run_id"], charlie["run_id"]],
            )
            self.assertIsNone(session_status["title"])

            runs, err_runs = client.call_tool(
                "cb_call", {"name": "cb_list_runs", "arguments": {"session_id": sid}}
            )
            self.assertFalse(err_runs, runs)
            self.assertEqual(
                [r["run_id"] for r in runs["runs"]],
                [charlie["run_id"], bravo["run_id"], alpha["run_id"]],
            )
            queued_rows = {r["run_id"]: r for r in runs["runs"]}
            self.assertEqual(queued_rows[bravo["run_id"]]["state"], "queued")
            self.assertEqual(queued_rows[bravo["run_id"]]["message_preview"], "Bravo")
            self.assertEqual(queued_rows[bravo["run_id"]]["queue_position"], 1)
            self.assertNotIn("final_text", queued_rows[bravo["run_id"]])
            self.assertEqual(queued_rows[charlie["run_id"]]["queue_position"], 2)

            limited, _ = client.call_tool("cb_list_runs", {"session_id": sid, "limit": 2})
            self.assertEqual(
                [r["run_id"] for r in limited["runs"]],
                [charlie["run_id"], bravo["run_id"]],
            )
            for bad_limit in (0, 101, True, "2"):
                bad, is_err = client.call_tool("cb_list_runs", {"limit": bad_limit})
                self.assertTrue(is_err, bad)
                self.assertEqual(bad["error"]["code"], "invalid_params")

            edited, err_edit = client.call_tool(
                "cb_call",
                {
                    "name": "cb_update_queued",
                    "arguments": {
                        "run_id": bravo["run_id"],
                        "action": "edit",
                        "message": "Bravo-edited",
                    },
                },
            )
            self.assertFalse(err_edit, edited)
            self.assertEqual(edited["action"], "edit")
            self.assertEqual(edited["state"], "queued")
            self.assertEqual(edited["message_preview"], "Bravo-edited")

            for bad_edit, code in (
                ({"run_id": bravo["run_id"], "action": "edit"}, "invalid_params"),
                ({"run_id": bravo["run_id"], "action": "edit", "message": "  \n"}, "invalid_params"),
                ({"run_id": bravo["run_id"], "action": "steer"}, "steer_unsupported"),
                ({"run_id": bravo["run_id"], "action": "pause"}, "invalid_params"),
                ({"run_id": "run_missing", "action": "remove"}, "run_not_found"),
            ):
                bad, is_err = client.call_tool(
                    "cb_call", {"name": "cb_update_queued", "arguments": bad_edit}
                )
                self.assertTrue(is_err, (bad_edit, bad))
                self.assertEqual(bad["error"]["code"], code, bad_edit)

            activity2, _ = client.call_tool(
                "cb_call",
                {"name": "cb_session_activity", "arguments": {"session_id": sid}},
            )
            self.assertEqual(activity2["queue_length"], 2)
            self.assertEqual(activity2["queued_runs"][0]["message_preview"], "Bravo-edited")

            waited_c, _ = client.call_tool(
                "cb_wait", {"run_id": charlie["run_id"], "timeout_s": 10}
            )
            self.assertEqual(waited_c["ended"][0]["state"], "completed")
            self.assertEqual(
                waited_c["ended"][0]["final_text"], "MOCK_OK(turn=3): Charlie"
            )
            waited_b, _ = client.call_tool(
                "cb_wait", {"run_id": bravo["run_id"], "timeout_s": 5}
            )
            self.assertEqual(
                waited_b["ended"][0]["final_text"], "MOCK_OK(turn=2): Bravo-edited"
            )
            waited_a, _ = client.call_tool(
                "cb_wait", {"run_id": alpha["run_id"], "timeout_s": 5}
            )
            self.assertEqual(waited_a["ended"][0]["state"], "completed")

            idle, _ = client.call_tool(
                "cb_call",
                {"name": "cb_session_activity", "arguments": {"session_id": sid}},
            )
            self.assertFalse(idle["busy"])
            self.assertEqual(idle["queue_length"], 0)
            self.assertEqual(idle["bridge_runs"], [])
            self.assertEqual(idle["state"], "idle")

            runs2, _ = client.call_tool(
                "cb_call", {"name": "cb_list_runs", "arguments": {"session_id": sid}}
            )
            self.assertEqual(
                [r["state"] for r in runs2["runs"]], ["completed", "completed", "completed"]
            )
            self.assertEqual(runs2["runs"][1]["message_preview"], "Bravo-edited")
            self.assertIn("Bravo-edited", runs2["runs"][1]["final_text"])
            self.assertIn("Charlie", runs2["runs"][0]["final_text"])
            self.assertEqual(runs2["runs"][2]["message_preview"], "[slow:0.8] Alpha")
            for row in runs2["runs"]:
                self.assertRegex(row["created_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
                self.assertRegex(row["started_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
                self.assertRegex(row["finished_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

            read, err_read = client.call_tool("cb_read_session", {"session_id": sid})
            self.assertFalse(err_read, read)
            self.assertEqual(read["total_messages"], 6)
            self.assertEqual(read["text_limit"], 2000)
            self.assertTrue(read["in_memory"])
            self.assertIsNone(read["title"])
            messages = read["messages"]
            self.assertEqual(
                [m["role"] for m in messages],
                ["user", "assistant", "user", "assistant", "user", "assistant"],
            )
            self.assertEqual(
                [m["text"] for m in messages if m["role"] == "user"],
                ["[slow:0.8] Alpha", "Bravo-edited", "Charlie"],
            )
            self.assertEqual(messages[1]["text"], "slow-working done")
            self.assertEqual(messages[3]["text"], "MOCK_OK(turn=2): Bravo-edited")
            self.assertEqual(messages[5]["text"], "MOCK_OK(turn=3): Charlie")
            self.assertEqual(messages[1]["state"], "completed")
            self.assertEqual(messages[1]["run_id"], alpha["run_id"])
            for message in messages:
                self.assertRegex(message["time"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
                self.assertNotIn("tools", message)
            only_last, _ = client.call_tool(
                "cb_read_session", {"session_id": sid, "last": 1}
            )
            self.assertEqual(only_last["total_messages"], 6)
            self.assertEqual(len(only_last["messages"]), 1)
            self.assertEqual(only_last["messages"][0]["role"], "assistant")
            for bad_last in (0, 51, True, "2"):
                bad, is_err = client.call_tool(
                    "cb_read_session", {"session_id": sid, "last": bad_last}
                )
                self.assertTrue(is_err, (bad_last, bad))
                self.assertEqual(bad["error"]["code"], "invalid_params")
            unknown, err_unknown = client.call_tool("cb_read_session", {})
            self.assertTrue(err_unknown, unknown)
            self.assertEqual(unknown["error"]["code"], "invalid_params")
            missing, err_missing = client.call_tool(
                "cb_read_session", {"session_id": "mock_sess_missing"}
            )
            self.assertTrue(err_missing, missing)
            self.assertEqual(missing["error"]["code"], "session_not_found")
            self.assertIn("内存", missing["error"]["message"])

            # cb_dispatch with mode=followup also queues; a short wait returns the
            # queued state while the run stays awaitable by run_id.
            slow2, _ = client.call_tool(
                "cb_send", {"message": "[slow:0.4] Slow-two"}
            )
            sid2 = slow2["session_id"]
            d2, err_d2 = client.call_tool(
                "cb_dispatch",
                {
                    "message": "Dispatch-queued",
                    "session_id": sid2,
                    "mode": "followup",
                    "wait_timeout_s": 0.05,
                },
            )
            self.assertFalse(err_d2, d2)
            self.assertEqual(d2["state"], "queued")
            self.assertTrue(d2["wait_timed_out"])
            self.assertTrue(d2["continued_session"])
            d2_wait, _ = client.call_tool(
                "cb_wait", {"run_id": d2["run_id"], "timeout_s": 5}
            )
            self.assertEqual(
                d2_wait["ended"][0]["final_text"],
                "MOCK_OK(turn=2): Dispatch-queued",
            )
            client.call_tool("cb_wait", {"run_id": slow2["run_id"], "timeout_s": 5})

            # Removing one queued row leaves the rest of the FIFO intact.
            delta, _ = client.call_tool(
                "cb_send", {"message": "[slow:0.4] Delta"}
            )
            sid_d = delta["session_id"]
            echo, _ = client.call_tool(
                "cb_send",
                {"message": "Echo-original", "session_id": sid_d, "mode": "followup"},
            )
            foxtrot, _ = client.call_tool(
                "cb_send",
                {"message": "Foxtrot", "session_id": sid_d, "mode": "followup"},
            )
            removed, err_rem = client.call_tool(
                "cb_call",
                {
                    "name": "cb_update_queued",
                    "arguments": {"run_id": echo["run_id"], "action": "remove"},
                },
            )
            self.assertFalse(err_rem, removed)
            self.assertEqual(removed["action"], "remove")
            self.assertEqual(removed["state"], "cancelled")
            echo_wait, _ = client.call_tool(
                "cb_wait", {"run_id": echo["run_id"], "timeout_s": 2}
            )
            self.assertEqual(echo_wait["ended"][0]["state"], "cancelled")
            self.assertEqual(echo_wait["ended"][0]["error"]["code"], "cancelled")
            fox_wait, _ = client.call_tool(
                "cb_wait", {"run_id": foxtrot["run_id"], "timeout_s": 10}
            )
            self.assertEqual(
                fox_wait["ended"][0]["final_text"], "MOCK_OK(turn=2): Foxtrot"
            )
            client.call_tool("cb_wait", {"run_id": delta["run_id"], "timeout_s": 5})
            delta_read, _ = client.call_tool("cb_read_session", {"session_id": sid_d})
            texts_d = [m["text"] for m in delta_read["messages"]]
            self.assertNotIn("Echo-original", " ".join(texts_d))
            self.assertEqual(
                [m["text"] for m in delta_read["messages"] if m["role"] == "user"],
                ["[slow:0.4] Delta", "Foxtrot"],
            )
            terminal_edit, err_te = client.call_tool(
                "cb_call",
                {
                    "name": "cb_update_queued",
                    "arguments": {"run_id": delta["run_id"], "action": "remove"},
                },
            )
            self.assertTrue(err_te, terminal_edit)
            self.assertEqual(terminal_edit["error"]["code"], "run_not_queued")

            # cb_cancel(run_id) on a queued row cancels only that row.
            golf, _ = client.call_tool(
                "cb_send", {"message": "[slow:0.4] Golf"}
            )
            sid_g = golf["session_id"]
            hotel, _ = client.call_tool(
                "cb_send",
                {"message": "Hotel", "session_id": sid_g, "mode": "followup"},
            )
            india, _ = client.call_tool(
                "cb_send",
                {"message": "India", "session_id": sid_g, "mode": "followup"},
            )
            juliet, _ = client.call_tool(
                "cb_send",
                {"message": "Juliet", "session_id": sid_g, "mode": "followup"},
            )
            cancelled_h, _ = client.call_tool("cb_cancel", {"run_id": hotel["run_id"]})
            self.assertEqual(cancelled_h["state"], "cancelled")
            self.assertEqual(cancelled_h["error"]["code"], "cancelled")
            hotel_wait, _ = client.call_tool(
                "cb_wait", {"run_id": hotel["run_id"], "timeout_s": 2}
            )
            self.assertEqual(hotel_wait["ended"][0]["state"], "cancelled")
            juliet_wait, _ = client.call_tool(
                "cb_wait", {"run_id": juliet["run_id"], "timeout_s": 10}
            )
            self.assertEqual(
                juliet_wait["ended"][0]["final_text"], "MOCK_OK(turn=3): Juliet"
            )
            client.call_tool("cb_wait", {"run_id": india["run_id"], "timeout_s": 5})
            client.call_tool("cb_wait", {"run_id": golf["run_id"], "timeout_s": 5})
            golf_read, _ = client.call_tool("cb_read_session", {"session_id": sid_g})
            self.assertEqual(
                [m["text"] for m in golf_read["messages"] if m["role"] == "user"],
                ["[slow:0.4] Golf", "India", "Juliet"],
            )
            self.assertNotIn("Hotel", json.dumps(golf_read, ensure_ascii=False))

            # Capacity: 16 queued rows are accepted, the 17th is refused; the
            # response stays bounded. Cancelling the active run drops all rows.
            kilo, _ = client.call_tool("cb_send", {"message": "[slow:3] Kilo"})
            sid_k = kilo["session_id"]
            queued_ids: list[str] = []
            for index in range(16):
                row, is_err = client.call_tool(
                    "cb_send",
                    {
                        "message": f"Q{index}",
                        "session_id": sid_k,
                        "mode": "followup",
                    },
                )
                self.assertFalse(is_err, row)
                self.assertTrue(row["queued"])
                self.assertEqual(row["queue_position"], index + 1)
                queued_ids.append(row["run_id"])
            overflow, err_over = client.call_tool(
                "cb_send",
                {"message": "Q16", "session_id": sid_k, "mode": "followup"},
            )
            self.assertTrue(err_over, overflow)
            self.assertEqual(overflow["error"]["code"], "queue_full")
            active_k, _ = client.call_tool(
                "cb_call",
                {"name": "cb_session_activity", "arguments": {"session_id": sid_k}},
            )
            self.assertEqual(active_k["queue_length"], 16)
            cancelled_k, err_ck = client.call_tool(
                "cb_cancel", {"run_id": kilo["run_id"]}
            )
            self.assertFalse(err_ck, cancelled_k)
            self.assertEqual(cancelled_k["state"], "cancelled")
            self.assertEqual(
                set(cancelled_k["removed_from_queue"]), set(queued_ids)
            )
            first_dropped, _ = client.call_tool(
                "cb_wait", {"run_id": queued_ids[0], "timeout_s": 3}
            )
            self.assertEqual(first_dropped["ended"][0]["state"], "cancelled")
            self.assertEqual(
                first_dropped["ended"][0]["error"]["code"], "queue_cancelled"
            )
            last_dropped, _ = client.call_tool(
                "cb_wait", {"run_id": queued_ids[-1], "timeout_s": 3}
            )
            self.assertEqual(last_dropped["ended"][0]["state"], "cancelled")
            k_activity, _ = client.call_tool(
                "cb_call",
                {"name": "cb_session_activity", "arguments": {"session_id": sid_k}},
            )
            self.assertFalse(k_activity["busy"])
            self.assertEqual(k_activity["queue_length"], 0)
            k_read, _ = client.call_tool("cb_read_session", {"session_id": sid_k})
            k_json = json.dumps(k_read, ensure_ascii=False)
            self.assertNotIn("Q0", k_json)
            self.assertNotIn("Q15", k_json)
            self.assertEqual(
                [m["text"] for m in k_read["messages"] if m["role"] == "user"],
                ["[slow:3] Kilo"],
            )
        finally:
            client.close()

    def test_03_queue_stops_on_active_failure_and_can_continue_after_recovery(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            root, err = client.call_tool(
                "cb_send", {"message": "[slow:0.4] Root"}
            )
            self.assertFalse(err, root)
            sid = root["session_id"]
            failing, err_f = client.call_tool(
                "cb_send",
                {"message": "[login] Bad-login", "session_id": sid, "mode": "followup"},
            )
            self.assertFalse(err_f, failing)
            never, err_n = client.call_tool(
                "cb_send",
                {"message": "Never-run", "session_id": sid, "mode": "followup"},
            )
            self.assertFalse(err_n, never)
            self.assertEqual(never["queue_position"], 2)

            never_wait, _ = client.call_tool(
                "cb_wait", {"run_id": never["run_id"], "timeout_s": 10}
            )
            ended_never = never_wait["ended"][0]
            self.assertEqual(ended_never["state"], "cancelled")
            self.assertEqual(ended_never["error"]["code"], "queue_cancelled")
            self.assertNotIn("Never-run", json.dumps(never_wait, ensure_ascii=False))

            failing_wait, _ = client.call_tool(
                "cb_wait", {"run_id": failing["run_id"], "timeout_s": 3}
            )
            self.assertEqual(failing_wait["ended"][0]["state"], "failed")
            self.assertIn("error", failing_wait["ended"][0])
            root_wait, _ = client.call_tool(
                "cb_wait", {"run_id": root["run_id"], "timeout_s": 5}
            )
            self.assertEqual(root_wait["ended"][0]["state"], "completed")

            read, _ = client.call_tool("cb_read_session", {"session_id": sid})
            self.assertNotIn("Never-run", json.dumps(read, ensure_ascii=False))
            self.assertEqual(
                [m["text"] for m in read["messages"] if m["role"] == "user"],
                ["[slow:0.4] Root", "[login] Bad-login"],
            )
            activity, _ = client.call_tool(
                "cb_call",
                {"name": "cb_session_activity", "arguments": {"session_id": sid}},
            )
            self.assertEqual(activity["queue_length"], 0)
            self.assertFalse(activity["busy"])

            after, err_after = client.call_tool(
                "cb_dispatch",
                {
                    "message": "After-failure",
                    "session_id": sid,
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(err_after, after)
            self.assertEqual(after["state"], "completed")
            self.assertEqual(after["final_text"], "MOCK_OK(turn=2): After-failure")
        finally:
            client.close()

    def test_04_native_gate_approval_reject_and_fresh_approval_for_queued(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-queue-approval-") as control:
            control_dir = Path(control)
            release = control_dir / "release.txt"
            count = control_dir / "count.txt"
            capture = control_dir / "capture.txt"
            env = {
                "CB_BATON_APPROVAL": "native",
                "CB_BATON_APPROVAL_TIMEOUT_S": "6",
                "CB_TEST_DIALOG_MODE": "gate",
                "CB_TEST_DIALOG_RELEASE": str(release),
                "CB_TEST_DIALOG_CAPTURE": str(capture),
                "CB_TEST_DIALOG_COUNT": str(count),
            }
            client = McpClient(
                env,
                server_cmd=[sys.executable, str(ROOT / "tests" / "fake_dialog_server.py")],
            )

            def dialog_count() -> int:
                if not count.exists():
                    return 0
                return len([line for line in count.read_text(encoding="utf-8").splitlines() if line.strip()])

            try:
                client.initialize()
                first, err = client.call_tool(
                    "cb_send", {"message": "[permission] gate-reject"}
                )
                self.assertFalse(err, first)
                self._wait_for(lambda: dialog_count() >= 1, message="first explicit approval dialog")
                queued, err_q = client.call_tool(
                    "cb_send",
                    {
                        "message": "Queued-after-reject",
                        "session_id": first["session_id"],
                        "mode": "followup",
                    },
                )
                self.assertFalse(err_q, queued)
                self.assertTrue(queued["queued"])
                release.write_text("deny", encoding="utf-8")
                first_wait, _ = client.call_tool(
                    "cb_wait", {"run_id": first["run_id"], "timeout_s": 5}
                )
                ended = first_wait["ended"][0]
                self.assertEqual(ended["state"], "failed")
                self.assertEqual(ended["error"]["code"], "approval_required")
                self.assertEqual(ended["approval"]["decision"], "reject")
                queued_wait, _ = client.call_tool(
                    "cb_wait", {"run_id": queued["run_id"], "timeout_s": 3}
                )
                self.assertEqual(queued_wait["ended"][0]["state"], "cancelled")
                self.assertEqual(
                    queued_wait["ended"][0]["error"]["code"], "queue_cancelled"
                )
                read, _ = client.call_tool(
                    "cb_read_session", {"session_id": first["session_id"]}
                )
                self.assertNotIn(
                    "Queued-after-reject", json.dumps(read, ensure_ascii=False)
                )
                self.assertEqual(dialog_count(), 1)

                # A completed, explicitly allowed run does not lend its approval
                # to the queued run: the queued permission needs a fresh dialog.
                release.unlink()
                second, err_s = client.call_tool(
                    "cb_send", {"message": "[permission] first-allow"}
                )
                self.assertFalse(err_s, second)
                self._wait_for(lambda: dialog_count() >= 2, message="second explicit approval dialog")
                queued2, err_q2 = client.call_tool(
                    "cb_send",
                    {
                        "message": "[permission] second-fresh",
                        "session_id": second["session_id"],
                        "mode": "followup",
                    },
                )
                self.assertFalse(err_q2, queued2)
                self.assertTrue(queued2["queued"])
                release.write_text("allow", encoding="utf-8")
                second_wait, _ = client.call_tool(
                    "cb_wait", {"run_id": second["run_id"], "timeout_s": 6}
                )
                ended_second = second_wait["ended"][0]
                self.assertEqual(ended_second["state"], "completed")
                self.assertEqual(ended_second["approval"]["decision"], "allow_once")
                self.assertEqual(ended_second.get("approval_count"), None)
                self._wait_for(
                    lambda: dialog_count() >= 3,
                    message="queued run's own explicit approval dialog",
                )
                queued2_wait, _ = client.call_tool(
                    "cb_wait", {"run_id": queued2["run_id"], "timeout_s": 6}
                )
                ended_q2 = queued2_wait["ended"][0]
                self.assertEqual(ended_q2["state"], "completed")
                self.assertEqual(ended_q2["final_text"], "mock permission allow-executed")
                self.assertEqual(ended_q2["approval"]["decision"], "allow_once")
                self.assertEqual(ended_q2.get("approval_count"), None)
                self.assertEqual(dialog_count(), 3)
                captures = [
                    json.loads(line)
                    for line in capture.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                self.assertEqual(len(captures), 3)
                read2, _ = client.call_tool(
                    "cb_read_session", {"session_id": second["session_id"]}
                )
                self.assertEqual(
                    [m["text"] for m in read2["messages"] if m["role"] == "user"],
                    ["[permission] first-allow", "[permission] second-fresh"],
                )
            finally:
                client.close()

    def test_05_read_session_truncation_titles_query_proxy_and_memory_restart(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-persist-") as project_dir, tempfile.TemporaryDirectory(
            prefix="cb-baton-hist-"
        ) as history_dir:
            project_path = str(Path(project_dir).resolve())
            history_path = str(Path(history_dir).resolve())

            first_client = McpClient(
                {"CB_BATON_HISTORY_DIR": history_path, "CB_BATON_ROOTS": project_path}
            )
            try:
                first_client.initialize()
                tool_run, err = first_client.call_tool(
                    "cb_dispatch",
                    {"message": "[tool] tool run", "wait_timeout_s": 5},
                )
                self.assertFalse(err, tool_run)
                sid = tool_run["session_id"]
                self.assertEqual(tool_run["final_text"], "tool-done")

                read, err_read = first_client.call_tool(
                    "cb_read_session", {"session_id": sid}
                )
                self.assertFalse(err_read, read)
                self.assertEqual(read["total_messages"], 2)
                self.assertEqual(read["cwd"], project_path)
                self.assertTrue(read["in_memory"])
                self.assertIsNone(read["title"])
                user_msg, assistant_msg = read["messages"]
                self.assertEqual(user_msg["role"], "user")
                self.assertEqual(user_msg["text"], "[tool] tool run")
                self.assertEqual(user_msg["run_id"], tool_run["run_id"])
                self.assertNotIn("tools", user_msg)
                self.assertEqual(assistant_msg["role"], "assistant")
                self.assertEqual(assistant_msg["text"], "tool-done")
                self.assertEqual(assistant_msg["tools"], ["mock_tool"])
                self.assertEqual(assistant_msg["run_id"], tool_run["run_id"])
                self.assertEqual(assistant_msg["state"], "completed")
                for message in (user_msg, assistant_msg):
                    self.assertRegex(message["time"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

                # Long prompts and replies are clipped in the in-memory view.
                long_text = "L" * 3000
                long_run, err_long = first_client.call_tool(
                    "cb_dispatch",
                    {
                        "message": long_text,
                        "session_id": sid,
                        "wait_timeout_s": 5,
                    },
                )
                self.assertFalse(err_long, long_run)
                self.assertEqual(long_run["state"], "completed")
                clipped, _ = first_client.call_tool(
                    "cb_read_session", {"session_id": sid, "last": 2}
                )
                self.assertEqual(clipped["total_messages"], 4)
                self.assertEqual(len(clipped["messages"]), 2)
                long_user, long_assistant = clipped["messages"]
                for message in (long_user, long_assistant):
                    self.assertLessEqual(len(message["text"]), 2000)
                    self.assertTrue(message.get("truncated"))
                self.assertTrue(long_user["text"].endswith("…"))
                self.assertEqual(long_assistant["state"], "completed")
                self.assertIn("MOCK_OK(turn=2): ", long_assistant["text"])

                # Reading is read-only: no prompt/turn is consumed.
                third, err_third = first_client.call_tool(
                    "cb_dispatch",
                    {"task": "third", "session_id": sid, "wait_timeout_s": 5},
                )
                self.assertFalse(err_third, third)
                self.assertEqual(third["final_text"], "MOCK_OK(turn=3): third")

                renamed, err_rename = first_client.call_tool(
                    "cb_call",
                    {
                        "name": "cb_rename_session",
                        "arguments": {"session_id": sid, "title": "  Sprint Alpha  "},
                    },
                )
                self.assertFalse(err_rename, renamed)
                self.assertEqual(renamed["title"], "Sprint Alpha")
                self.assertTrue(renamed["memory_only"])
                bad_title, err_bt = first_client.call_tool(
                    "cb_rename_session", {"session_id": sid, "title": "   "}
                )
                self.assertTrue(err_bt, bad_title)
                self.assertEqual(bad_title["error"]["code"], "invalid_title")
                missing_title, err_mt = first_client.call_tool(
                    "cb_rename_session", {"session_id": "mock_sess_missing", "title": "x"}
                )
                self.assertTrue(err_mt, missing_title)
                self.assertEqual(missing_title["error"]["code"], "session_not_found")

                for query in ("SPRINT", "  alpha  ", sid[-6:].upper(), Path(project_path).name.lower()):
                    found, err_found = first_client.call_tool(
                        "cb_list_sessions", {"query": query}
                    )
                    self.assertFalse(err_found, found)
                    self.assertEqual(
                        [row["session_id"] for row in found["sessions"]], [sid], query
                    )
                    self.assertEqual(found["sessions"][0]["title"], "Sprint Alpha")
                none, _ = first_client.call_tool(
                    "cb_list_sessions", {"query": "no-such-session-text"}
                )
                self.assertEqual(none["sessions"], [])
                bad_query, err_bq = first_client.call_tool(
                    "cb_list_sessions", {"query": 123}
                )
                self.assertTrue(err_bq, bad_query)
                self.assertEqual(bad_query["error"]["code"], "invalid_params")
                with_history_query, _ = first_client.call_tool(
                    "cb_list_sessions",
                    {"query": "sprint", "include_history": True},
                )
                self.assertEqual(
                    [row["session_id"] for row in with_history_query["sessions"]], [sid]
                )
                self.assertEqual(with_history_query["sessions"][0]["title"], "Sprint Alpha")

                workspaces, _ = first_client.call_tool("cb_list_workspaces", {})
                ws = workspaces["workspaces"][0]
                ws_id = ws["workspace_id"]
                self.assertEqual(ws["path"], project_path)
                self.assertEqual(ws["title"], ws["name"])
                ws_renamed, err_wr = first_client.call_tool(
                    "cb_call",
                    {
                        "name": "cb_rename_workspace",
                        "arguments": {"workspace_id": ws_id, "title": "  Project Display  "},
                    },
                )
                self.assertFalse(err_wr, ws_renamed)
                self.assertEqual(ws_renamed["id"], ws_id)
                self.assertEqual(ws_renamed["workspace_id"], ws_id)
                self.assertEqual(ws_renamed["title"], "Project Display")
                self.assertEqual(ws_renamed["path"], project_path)
                self.assertTrue(ws_renamed["memory_only"])
                ws_after, _ = first_client.call_tool("cb_list_workspaces", {})
                row_ws = ws_after["workspaces"][0]
                self.assertEqual(row_ws["title"], "Project Display")
                self.assertEqual(row_ws["name"], ws["name"])
                self.assertEqual(row_ws["path"], project_path)
                self.assertTrue(Path(project_path).is_dir())

                ws_by_path, err_wp = first_client.call_tool(
                    "cb_call",
                    {
                        "name": "cb_rename_workspace",
                        "arguments": {"path": project_path, "title": "By Path"},
                    },
                )
                self.assertFalse(err_wp, ws_by_path)
                self.assertEqual(ws_by_path["title"], "By Path")
                for arguments, code in (
                    ({"title": "   "}, "invalid_title"),
                    ({}, "invalid_title"),
                    ({"title": "x"}, "invalid_params"),
                    ({"title": "x", "workspace_id": "ws_missing"}, "workspace_not_found"),
                    ({"title": "x", "path": project_path + "-missing"}, "workspace_not_found"),
                ):
                    bad, is_err = first_client.call_tool(
                        "cb_call",
                        {"name": "cb_rename_workspace", "arguments": arguments},
                    )
                    self.assertTrue(is_err, (arguments, bad))
                    self.assertEqual(bad["error"]["code"], code, arguments)

                # Unknown proxy names only return the five-entry catalog; they
                # change nothing and cannot reach arbitrary tools or commands.
                sessions_before, _ = first_client.call_tool("cb_list_sessions", {})
                runs_before, _ = first_client.call_tool("cb_list_runs", {})
                for unknown_name in ("cb_health", "nope", "cb_call", "cb_read_session"):
                    bad, is_err = first_client.call_tool(
                        "cb_call", {"name": unknown_name, "arguments": {}}
                    )
                    self.assertTrue(is_err, (unknown_name, bad))
                    self.assertEqual(bad["error"]["code"], "unknown_tool")
                    message = bad["error"]["message"]
                    for allowed in (
                        "cb_list_runs",
                        "cb_session_activity",
                        "cb_update_queued",
                        "cb_rename_session",
                        "cb_rename_workspace",
                    ):
                        self.assertIn(allowed, message)
                    self.assertIn("inputSchema", message)
                for bad_call in (
                    {},
                    {"name": "cb_list_runs", "arguments": "not-an-object"},
                    {"name": 42},
                ):
                    bad, is_err = first_client.call_tool("cb_call", bad_call)
                    self.assertTrue(is_err, (bad_call, bad))
                    self.assertEqual(bad["error"]["code"], "invalid_params")
                sessions_after, _ = first_client.call_tool("cb_list_sessions", {})
                runs_after, _ = first_client.call_tool("cb_list_runs", {})
                self.assertEqual(
                    [s["session_id"] for s in sessions_before["sessions"]],
                    [s["session_id"] for s in sessions_after["sessions"]],
                )
                self.assertEqual(
                    [r["run_id"] for r in runs_before["runs"]],
                    [r["run_id"] for r in runs_after["runs"]],
                )

                # The five hidden helpers are reachable directly (like dsh_call
                # targets) even though tools/list stays compact.
                listed_tools = first_client.request("tools/list", {})
                listed_names = {tool["name"] for tool in listed_tools["tools"]}
                for hidden in (
                    "cb_list_runs",
                    "cb_session_activity",
                    "cb_update_queued",
                    "cb_rename_session",
                    "cb_rename_workspace",
                ):
                    self.assertNotIn(hidden, listed_names)
                direct_runs, err_dr = first_client.call_tool(
                    "cb_list_runs", {"session_id": sid}
                )
                self.assertFalse(err_dr, direct_runs)
                self.assertEqual(len(direct_runs["runs"]), 3)
                direct_activity, err_da = first_client.call_tool(
                    "cb_session_activity", {"session_id": sid}
                )
                self.assertFalse(err_da, direct_activity)
                self.assertFalse(direct_activity["busy"])
                unknown_session_activity, err_ua = first_client.call_tool(
                    "cb_session_activity", {"session_id": "missing"}
                )
                self.assertTrue(err_ua, unknown_session_activity)
                self.assertEqual(unknown_session_activity["error"]["code"], "session_not_found")

                # No message text or memory-only display title reached disk.
                disk_text = ""
                for path in Path(history_path).rglob("*"):
                    if path.is_file():
                        disk_text += path.read_text(encoding="utf-8", errors="ignore")
                for secret in ("tool-done", "tool run", "Sprint Alpha", "Project Display", "By Path"):
                    self.assertNotIn(secret, disk_text)
            finally:
                first_client.close()

            second_client = McpClient(
                {"CB_BATON_HISTORY_DIR": history_path, "CB_BATON_ROOTS": project_path}
            )
            try:
                second_client.initialize()
                listed, err_l = second_client.call_tool(
                    "cb_list_sessions", {"include_history": True}
                )
                self.assertFalse(err_l, listed)
                rows = [row for row in listed["sessions"] if row["session_id"] == sid]
                self.assertEqual(len(rows), 1)
                self.assertTrue(rows[0]["historical"])
                self.assertIsNone(rows[0]["title"])

                # read_session only reads this process's memory: a history entry
                # that has not been explicitly continued is not visible there.
                before_restore, err_br = second_client.call_tool(
                    "cb_read_session", {"session_id": sid}
                )
                self.assertTrue(err_br, before_restore)
                self.assertEqual(before_restore["error"]["code"], "session_not_found")
                self.assertIn("内存", before_restore["error"]["message"])

                # Renamed workspace titles are memory-only and gone on restart.
                ws_restarted, _ = second_client.call_tool("cb_list_workspaces", {})
                restarted_ws = ws_restarted["workspaces"][0]
                self.assertEqual(restarted_ws["path"], project_path)
                self.assertEqual(restarted_ws["title"], restarted_ws["name"])

                resumed, err_res = second_client.call_tool(
                    "cb_dispatch",
                    {
                        "message": "second-after-restart",
                        "session_id": sid,
                        "wait_timeout_s": 5,
                    },
                )
                self.assertFalse(err_res, resumed)
                self.assertEqual(resumed["state"], "completed")
                self.assertIn("second-after-restart", resumed["final_text"])
                after_restore, err_ar = second_client.call_tool(
                    "cb_read_session", {"session_id": sid}
                )
                self.assertFalse(err_ar, after_restore)
                self.assertEqual(after_restore["total_messages"], 2)
                after_json = json.dumps(after_restore, ensure_ascii=False)
                self.assertNotIn("tool-done", after_json)
                self.assertNotIn("tool run", after_json)
                self.assertEqual(
                    [m["text"] for m in after_restore["messages"] if m["role"] == "user"],
                    ["second-after-restart"],
                )
                self.assertIsNone(after_restore["title"])
            finally:
                second_client.close()

    def test_06_cancel_session_drops_queue_without_executing_it(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            active, _ = client.call_tool(
                "cb_send", {"message": "[slow:5] Hold-session"}
            )
            sid = active["session_id"]
            queued_one, _ = client.call_tool(
                "cb_send",
                {
                    "message": "After-session-cancel-1",
                    "session_id": sid,
                    "mode": "followup",
                },
            )
            queued_two, _ = client.call_tool(
                "cb_send",
                {
                    "message": "After-session-cancel-2",
                    "session_id": sid,
                    "mode": "followup",
                },
            )
            cancelled, err = client.call_tool("cb_cancel", {"session_id": sid})
            self.assertFalse(err, cancelled)
            self.assertEqual(cancelled["state"], "cancelled")
            self.assertEqual(
                set(cancelled["removed_from_queue"]),
                {queued_one["run_id"], queued_two["run_id"]},
            )
            active_wait, _ = client.call_tool(
                "cb_wait", {"run_id": active["run_id"], "timeout_s": 5}
            )
            self.assertEqual(active_wait["ended"][0]["state"], "cancelled")
            for run_id in (queued_one["run_id"], queued_two["run_id"]):
                waited, _ = client.call_tool(
                    "cb_wait", {"run_id": run_id, "timeout_s": 2}
                )
                self.assertEqual(waited["ended"][0]["state"], "cancelled")
                self.assertEqual(waited["ended"][0]["error"]["code"], "queue_cancelled")
            activity, _ = client.call_tool(
                "cb_call",
                {"name": "cb_session_activity", "arguments": {"session_id": sid}},
            )
            self.assertFalse(activity["busy"])
            self.assertEqual(activity["queue_length"], 0)
            read, _ = client.call_tool("cb_read_session", {"session_id": sid})
            serialized = json.dumps(read, ensure_ascii=False)
            self.assertNotIn("After-session-cancel-1", serialized)
            self.assertNotIn("After-session-cancel-2", serialized)
        finally:
            client.close()


class InProcessQueueShutdownTests(unittest.TestCase):
    def test_shutdown_cancels_active_and_queued_without_running_queue(self) -> None:
        from cb_baton.manager import BatonManager

        with tempfile.TemporaryDirectory(prefix="cb-baton-shutdown-") as root_dir:
            root = str(Path(root_dir).resolve())
            config = load_config({"CB_BATON_BACKEND": "mock", "CB_BATON_ROOTS": root})
            self.assertFalse(config.errors, config.errors)
            manager = BatonManager(config)
            try:
                first = manager.send("[slow:5] hold")
                sid = first["session_id"]
                queued = manager.send(
                    "SHUTDOWN_NEVER", session_id=sid, mode="followup"
                )
                self.assertTrue(queued.get("queued"), queued)
                manager.shutdown()
                with manager.lock:
                    queued_run = manager._runs[queued["run_id"]]
                    self.assertEqual(queued_run.state, "cancelled")
                    self.assertEqual(queued_run.error_code, "server_shutdown")
                    active_run = manager._runs[first["run_id"]]
                    self.assertEqual(active_run.state, "cancelled")
                    self.assertEqual(active_run.error_code, "server_shutdown")
                    session = manager._sessions[sid]
                    self.assertEqual(session.queue, [])
                    self.assertFalse(
                        any(
                            "SHUTDOWN_NEVER" in str(message.get("text", ""))
                            for message in session.transcript
                        )
                    )
            finally:
                manager.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
