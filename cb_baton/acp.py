"""Minimal ACP (Agent Client Protocol) client over newline-delimited JSON-RPC.

Only the methods needed by this MVP are implemented:
  * initialize
  * session/new
  * session/load (when the agent advertises loadSession)
  * session/prompt
  * session/cancel (notification)
  * session/update (notification from agent)
  * session/request_permission (request from agent, fail-closed handler)

As a client we advertise no fs/terminal capabilities.  Any incoming request
other than session/request_permission is answered with JSON-RPC -32601 rather
than being fulfilled.  Non-JSON lines on stdout are counted and discarded, never
logged or persisted (CodeBuddy may print an HTTP startup banner there).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from . import __version__
from .errors import AcpError, AcpRpcError, AcpTimeout
from .util import one_line

_UNSET = object()


@dataclass
class _Pending:
    event: threading.Event = field(default_factory=threading.Event)
    result: Any = _UNSET
    error: BaseException | None = None


class AcpProcess:
    """One owned ACP subprocess with a reader, writer lock, and cleanup."""

    def __init__(
        self,
        argv: list[str],
        *,
        cwd: str,
        env_extra: Mapping[str, str] | None = None,
        max_line_bytes: int = 4 * 1024 * 1024,
        kill_grace_s: float = 1.0,
        debug: bool = False,
        on_request: Callable[["AcpProcess", str, dict], dict] | None = None,
        on_notification: Callable[["AcpProcess", str, dict], None] | None = None,
        on_closed: Callable[["AcpProcess"], None] | None = None,
    ):
        self.argv = argv
        self.cwd = cwd
        self.env_extra = dict(env_extra or {})
        self.max_line_bytes = max_line_bytes
        self.kill_grace_s = kill_grace_s
        self.debug = debug
        self.on_request = on_request
        self.on_notification = on_notification
        self.on_closed = on_closed

        self._proc: subprocess.Popen | None = None
        self._state_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._pending: dict[Any, _Pending] = {}
        self._next_id = 0
        self._dead = False
        self._closing = False
        self._death_error: BaseException | None = None
        self._closed_notified = False
        self._stdin_thread_started = False
        self._reader: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None
        self._finalizer: threading.Thread | None = None

        # Diagnostic counters only; raw stdout/stderr lines are not retained.
        self.ignored_stdout_lines = 0
        self.oversized_stdout_lines = 0
        self.stderr_bytes = 0
        self.incoming_requests = 0
        self.protocol_errors = 0

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def alive(self) -> bool:
        with self._state_lock:
            if self._dead or self._closing or self._proc is None:
                return False
            return self._proc.poll() is None

    @property
    def exit_code(self) -> int | None:
        if self._proc is None:
            return None
        try:
            return self._proc.poll()
        except Exception:
            return None

    def _log(self, message: str) -> None:
        if self.debug:
            try:
                sys.stderr.write(f"[cb-baton] acp pid={self.pid}: {message}\n")
                sys.stderr.flush()
            except Exception:
                pass

    def start(self) -> "AcpProcess":
        env = os.environ.copy()
        env.update(self.env_extra)
        kwargs: dict[str, Any] = dict(
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.cwd,
            env=env,
            close_fds=True,
            bufsize=0,
        )
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
        try:
            self._proc = subprocess.Popen(self.argv, **kwargs)
        except FileNotFoundError:
            raise AcpError("spawn_failed", f"ACP 可执行文件不存在: {self.argv[0]}")
        except PermissionError:
            raise AcpError("spawn_failed", f"ACP 可执行文件没有执行权限: {self.argv[0]}")
        except OSError as exc:
            raise AcpError("spawn_failed", f"无法启动 ACP 子进程: {one_line(exc.strerror or str(exc), 200)}")
        self._log("started")
        self._reader = threading.Thread(target=self._reader_loop, name=f"acp-reader-{self._proc.pid}", daemon=True)
        self._stderr_reader = threading.Thread(
            target=self._stderr_loop, name=f"acp-stderr-{self._proc.pid}", daemon=True
        )
        self._reader.start()
        self._stderr_reader.start()
        return self

    def _send(self, obj: dict) -> bool:
        try:
            line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
            data = line.encode("utf-8")
        except (TypeError, ValueError, UnicodeError) as exc:
            raise AcpError("encode_failed", f"无法编码 ACP 消息: {exc.__class__.__name__}")
        proc = self._proc
        if proc is None or proc.stdin is None:
            return False
        with self._write_lock:
            with self._state_lock:
                if self._dead:
                    return False
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
                return True
            except (BrokenPipeError, OSError, ValueError):
                return False

    def _respond(self, request_id: Any, *, result: Any = None, error: dict | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result if result is not None else {}
        self._send(msg)

    def request(self, method: str, params: dict, timeout_s: float) -> Any:
        with self._state_lock:
            if self._dead or self._closing or self._proc is None:
                raise AcpError("acp_not_running", "ACP 子进程未运行")
            self._next_id += 1
            request_id = self._next_id
            pending = _Pending()
            self._pending[request_id] = pending
        ok = self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        if not ok:
            with self._state_lock:
                self._pending.pop(request_id, None)
            raise AcpError("acp_not_running", "ACP 子进程通道已关闭")
        if not pending.event.wait(timeout_s):
            with self._state_lock:
                self._pending.pop(request_id, None)
            raise AcpTimeout(f"ACP 请求 {method} 超时（{timeout_s:g}s）", method=method)
        if pending.error is not None:
            raise pending.error
        return None if pending.result is _UNSET else pending.result

    def notify(self, method: str, params: dict) -> bool:
        with self._state_lock:
            if self._dead or self._closing or self._proc is None:
                return False
        return self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def initialize(self, timeout_s: float) -> dict:
        result = self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "codebuddy-baton", "version": __version__},
            },
            timeout_s,
        )
        if not isinstance(result, dict):
            raise AcpError("acp_protocol_error", "initialize 响应不是对象")
        if result.get("protocolVersion") != 1:
            raise AcpError(
                "acp_protocol_unsupported",
                f"不支持对端 ACP protocolVersion={result.get('protocolVersion')!r}（本客户端仅支持 1）",
            )
        return result

    def _stderr_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                chunk = proc.stderr.read(4096)
                if not chunk:
                    break
                self.stderr_bytes += len(chunk)
        except Exception:
            pass

    def _reader_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                try:
                    raw = proc.stdout.readline(self.max_line_bytes + 1)
                except (OSError, ValueError):
                    break
                if not raw:
                    break
                if len(raw) > self.max_line_bytes:
                    self.oversized_stdout_lines += 1
                    if not raw.endswith(b"\n"):
                        try:
                            while True:
                                more = proc.stdout.readline(self.max_line_bytes + 1)
                                if not more or more.endswith(b"\n"):
                                    break
                        except (OSError, ValueError):
                            break
                    continue
                line = raw.strip()
                if not line:
                    continue
                if not line.startswith(b"{"):
                    self.ignored_stdout_lines += 1
                    continue
                try:
                    msg = json.loads(line.decode("utf-8", errors="replace"))
                except (UnicodeError, json.JSONDecodeError, ValueError):
                    self.ignored_stdout_lines += 1
                    continue
                if not isinstance(msg, dict):
                    self.ignored_stdout_lines += 1
                    continue
                self._dispatch_message(msg)
        finally:
            rc: int | None = None
            if proc.poll() is None:
                # stdout closed while the process is still alive: do not leave it.
                self._terminate_group(proc, min(0.2, self.kill_grace_s))
            rc = proc.poll()
            self._mark_dead(AcpError("acp_closed", f"ACP 子进程已关闭（exit={rc}）"))
            self._close_streams()
            self._log(f"reader finished exit={rc}")

    def _dispatch_message(self, msg: dict) -> None:
        method = msg.get("method")
        if isinstance(method, str):
            params = msg.get("params")
            if not isinstance(params, dict):
                params = {}
            if "id" in msg:
                self.incoming_requests += 1
                request_id = msg.get("id")
                if method == "session/request_permission":
                    if self.on_request is None:
                        self._respond(
                            request_id,
                            error={"code": -32603, "message": "permission handler unavailable"},
                        )
                        return
                    # Approval may wait for a human dialog. Never block the ACP
                    # reader thread: keep processing responses/cancel/shutdown.
                    threading.Thread(
                        target=self._handle_client_request,
                        args=(request_id, method, params),
                        name=f"acp-request-{self.pid}",
                        daemon=True,
                    ).start()
                else:
                    # Client advertises no fs/terminal/elicitation capabilities.
                    # Fail closed instead of attempting to satisfy unknown calls.
                    self.protocol_errors += 1
                    self._respond(
                        request_id,
                        error={"code": -32601, "message": "Method not supported by codebuddy-baton client"},
                    )
            else:
                if self.on_notification is not None:
                    try:
                        self.on_notification(self, method, params)
                    except Exception as exc:  # pragma: no cover - defensive
                        self._log(f"notification handler error {exc.__class__.__name__}")
            return

        if "id" in msg and ("result" in msg or "error" in msg):
            request_id = msg.get("id")
            with self._state_lock:
                pending = self._pending.pop(request_id, None)
            if pending is None:
                self._log("ignoring response with unknown id")
                return
            if "error" in msg and msg.get("error") is not None:
                err = msg.get("error")
                if isinstance(err, dict):
                    code = err.get("code")
                    message = one_line(err.get("message") or "ACP 错误", 500)
                else:
                    code = None
                    message = one_line(err, 500)
                pending.error = AcpRpcError(code, message)
            else:
                pending.result = msg.get("result")
            pending.event.set()
            return

        self.ignored_stdout_lines += 1

    def _handle_client_request(self, request_id: Any, method: str, params: dict) -> None:
        try:
            result = self.on_request(self, method, params) if self.on_request is not None else {}
        except AcpError as exc:
            self._respond(
                request_id,
                error={"code": -32603, "message": one_line(exc.message, 200)},
            )
            return
        except Exception as exc:  # pragma: no cover - defensive
            self._log(f"permission handler error {exc.__class__.__name__}")
            self._respond(
                request_id,
                error={"code": -32603, "message": "permission handler error"},
            )
            return
        self._respond(request_id, result=result)

    def _fail_pending(self, err: BaseException) -> None:
        with self._state_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for item in pending:
            item.error = err
            item.event.set()

    def _mark_dead(self, err: BaseException) -> None:
        notify = False
        with self._state_lock:
            if self._dead:
                return
            self._dead = True
            self._closing = True
            self._death_error = err
            if not self._closed_notified:
                self._closed_notified = True
                notify = True
        self._fail_pending(err)
        self._log(f"dead: {getattr(err, 'code', err.__class__.__name__)}")
        if notify and self.on_closed is not None:
            try:
                self.on_closed(self)
            except Exception as exc:  # pragma: no cover - defensive
                self._log(f"on_closed error {exc.__class__.__name__}")

    def _terminate_group(self, proc: subprocess.Popen, grace_s: float) -> None:
        if proc.poll() is not None:
            return
        try:
            if os.name != "nt":
                os.killpg(proc.pid, signal.SIGTERM)
            else:
                proc.terminate()
        except (ProcessLookupError, PermissionError, OSError):
            pass
        deadline = time.monotonic() + max(0.0, grace_s)
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return
            time.sleep(0.02)
        if proc.poll() is not None:
            return
        try:
            if os.name != "nt":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass

    def _close_streams(self) -> None:
        proc = self._proc
        if proc is None:
            return
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def close(self, grace_s: float | None = None) -> None:
        grace = self.kill_grace_s if grace_s is None else grace_s
        with self._state_lock:
            self._closing = True
            proc = self._proc
        if proc is None:
            self._mark_dead(AcpError("acp_closed", "ACP 子进程未启动"))
            return
        if proc.stdin is not None:
            with self._write_lock:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
        if proc.poll() is None:
            # Brief EOF grace, then TERM the process group, then KILL.
            deadline = time.monotonic() + min(0.15, max(0.01, grace * 0.15))
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
        if proc.poll() is None:
            self._terminate_group(proc, grace)
        self._mark_dead(AcpError("acp_closed", "ACP 子进程已关闭"))
        self._close_streams()
        current = threading.current_thread()
        for thread in (self._reader, self._stderr_reader):
            if thread is not None and thread is not current and thread.is_alive():
                thread.join(timeout=0.3)
        self._log("closed")
