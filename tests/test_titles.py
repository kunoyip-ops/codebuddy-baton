"""Focused tests for optional persistent session/workspace display titles.

Run with: python3 -m unittest tests.test_titles -v
"""

from __future__ import annotations

import json
import os
import stat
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
from cb_baton.titles import (  # noqa: E402
    MAX_TITLE_FILE_BYTES,
    TitleStore,
    TitlesError,
)


def clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("CB_BATON_") or key.startswith("CB_MOCK_"):
            env.pop(key, None)
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONUNBUFFERED"] = "1"
    return env


class ServerProcess:
    """Minimal stdio MCP client for isolated mock server processes."""

    def __init__(self, extra_env: dict[str, str]):
        env = clean_env()
        env["CB_BATON_BACKEND"] = "mock"
        env.update(extra_env)
        self.stderr_lines: list[str] = []
        self._cond = threading.Condition()
        self._responses: dict[int, dict[str, Any]] = {}
        self._next_id = 0
        self._closed = False
        self._write_lock = threading.Lock()
        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "bin" / "codebuddy-baton")],
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self._stdout_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _read_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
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
            if len(self.stderr_lines) > 100:
                del self.stderr_lines[:50]

    def _write(self, obj: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        with self._write_lock:
            self.proc.stdin.write(
                json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
            self.proc.stdin.flush()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def request(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = 20.0
    ) -> dict[str, Any]:
        with self._cond:
            self._next_id += 1
            request_id = self._next_id
        self._write(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params or {},
            }
        )
        deadline = time.monotonic() + timeout
        with self._cond:
            while request_id not in self._responses:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._closed:
                    tail = "\n".join(self.stderr_lines[-20:])
                    raise AssertionError(
                        f"MCP response {request_id} timeout/closed={self._closed}; "
                        f"stderr tail:\n{tail}"
                    )
                self._cond.wait(min(remaining, 0.2))
            msg = self._responses.pop(request_id)
        if "error" in msg:
            raise AssertionError(f"MCP JSON-RPC error: {msg['error']}")
        return msg["result"]

    def initialize(self) -> dict[str, Any]:
        result = self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "title-unittest", "version": "1.0"},
            },
        )
        self.notify("notifications/initialized")
        return result

    def call_tool(
        self, name: str, arguments: dict[str, Any] | None = None, timeout: float = 20.0
    ) -> tuple[dict[str, Any], bool]:
        result = self.request(
            "tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout
        )
        assert result.get("content"), f"missing content: {result}"
        payload = json.loads(result["content"][0]["text"])
        return payload, bool(result.get("isError"))

    def close(self) -> None:
        if self.proc.poll() is None:
            try:
                if self.proc.stdin is not None:
                    self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=2.0)
        self._stdout_thread.join(timeout=1.0)
        self._stderr_thread.join(timeout=1.0)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass


class TitleStoreTests(unittest.TestCase):
    def test_store_roundtrip_explicit_titles_only(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-titles-store-") as tmp:
            history = Path(tmp).resolve() / "history"
            store = TitleStore(history)
            self.assertEqual(store.read_session_titles(), [])
            self.assertEqual(store.read_workspace_titles(), [])
            self.assertFalse(history.exists())
            self.assertIsNone(store.get_session_title("s1", "/work/a"))

            created = store.set_session_title("s1", "/work/a", "  会话标题  ")
            self.assertEqual(
                created, {"session_id": "s1", "cwd": "/work/a", "title": "会话标题"}
            )
            self.assertEqual(stat.S_IMODE(history.stat().st_mode), 0o700)
            state_file = history / "titles.json"
            self.assertEqual(stat.S_IMODE(state_file.stat().st_mode), 0o600)
            self.assertEqual(
                stat.S_IMODE((history / ".titles.lock").stat().st_mode), 0o600
            )
            data = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(
                data,
                {
                    "version": 1,
                    "sessions": [
                        {"session_id": "s1", "cwd": "/work/a", "title": "会话标题"}
                    ],
                    "workspaces": [],
                },
            )
            self.assertEqual(
                sorted(path.name for path in history.iterdir()),
                [".titles.lock", "titles.json"],
            )

            store.set_workspace_title("/work/a", "  工作区标题  ")
            self.assertEqual(store.get_session_title("s1", "/work/a"), "会话标题")
            self.assertIsNone(store.get_session_title("s1", "/work/b"))
            self.assertIsNone(store.get_session_title("other", "/work/a"))
            self.assertEqual(store.get_workspace_title("/work/a"), "工作区标题")
            self.assertIsNone(store.get_workspace_title("/work/b"))

            # Same session id rebound to another canonical cwd replaces old record.
            store.set_session_title("s1", "/work/b", "新标题")
            sessions = store.read_session_titles()
            self.assertEqual(
                sessions, [{"session_id": "s1", "cwd": "/work/b", "title": "新标题"}]
            )
            self.assertIsNone(store.get_session_title("s1", "/work/a"))
            self.assertEqual(store.get_session_title("s1", "/work/b"), "新标题")

            # Newest first; returned snapshots are copies.
            store.set_session_title("s2", "/work/a", "第二")
            sessions = store.read_session_titles()
            self.assertEqual([item["session_id"] for item in sessions], ["s2", "s1"])
            sessions[0]["title"] = "tampered"
            sessions.clear()
            self.assertEqual(
                [item["session_id"] for item in store.read_session_titles()],
                ["s2", "s1"],
            )
            self.assertEqual(store.get_session_title("s2", "/work/a"), "第二")

            store.set_workspace_title("/work/a", "工作区二")
            workspaces = store.read_workspace_titles()
            self.assertEqual(
                workspaces, [{"path": "/work/a", "title": "工作区二"}]
            )
            self.assertEqual(store.get_workspace_title("/work/a"), "工作区二")

    def test_store_validates_inputs_and_corruption(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-titles-invalid-") as tmp:
            history = Path(tmp).resolve() / "history"
            store = TitleStore(history)
            for bad_title in ("", "   ", "a" * 201, "ok\nnext", 123, None):
                with self.assertRaises(TitlesError):
                    store.set_session_title("s1", "/work/a", bad_title)
            for bad_sid in ("", " s1", "s1 ", "a" * 257, "s\n1", 5):
                with self.assertRaises(TitlesError):
                    store.set_session_title(bad_sid, "/work/a", "t")
            for bad_cwd in (
                "",
                "relative/path",
                "/work/../a",
                "/work/a/",
                " /work/a",
                "/work/\x00a",
                "/work/" + "a" * 4091,
            ):
                with self.assertRaises(TitlesError):
                    store.set_session_title("s1", bad_cwd, "t")
            with self.assertRaises(TitlesError):
                store.set_workspace_title("relative", "t")
            with self.assertRaises(TitlesError):
                store.set_workspace_title("/work/a", "bad\tTitle")
            self.assertFalse((history / "titles.json").exists())

            history.mkdir(parents=True, exist_ok=True)
            state = history / "titles.json"
            corrupt_payloads = (
                "{",
                "[]",
                '{"version": 2, "sessions": [], "workspaces": []}',
                '{"version": 1, "sessions": {}, "workspaces": []}',
                '{"version": 1, "sessions": "x", "workspaces": []}',
                '{"version": 1, "sessions": [], "workspaces": {}}',
            )
            for raw in corrupt_payloads:
                state.write_text(raw, encoding="utf-8")
                with self.assertRaises(TitlesError):
                    store.read_session_titles()
                with self.assertRaises(TitlesError):
                    store.set_session_title("s1", "/work/a", "t")

            payload = {
                "version": 1,
                "extra": "ignored",
                "sessions": [
                    {
                        "session_id": "ok",
                        "cwd": "/work/a",
                        "title": "有效",
                        "secret": "ignored",
                    },
                    {"session_id": "ok", "cwd": "/work/b", "title": "重复"},
                    {"session_id": "badcwd", "cwd": "relative", "title": "x"},
                    {"session_id": "badtitle", "cwd": "/work/a", "title": ""},
                    "not-a-dict",
                    {"session_id": "ok2", "cwd": "/work/b", "title": "有效2"},
                ],
                "workspaces": [
                    {"path": "/work/a", "title": "工作区"},
                    {"path": "/work/a", "title": "重复"},
                    {"path": "relative", "title": "坏路径"},
                ],
            }
            state.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(
                store.read_session_titles(),
                [
                    {"session_id": "ok", "cwd": "/work/a", "title": "有效"},
                    {"session_id": "ok2", "cwd": "/work/b", "title": "有效2"},
                ],
            )
            self.assertEqual(
                store.read_workspace_titles(), [{"path": "/work/a", "title": "工作区"}]
            )

    def test_store_is_bounded_in_count_and_bytes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-titles-bounds-") as tmp:
            base = Path(tmp).resolve()
            history = base / "history"
            store = TitleStore(history, max_sessions=3, max_workspaces=2)
            for index in range(5):
                store.set_session_title(f"s{index}", "/work/a", f"title-{index}")
            for index in range(4):
                store.set_workspace_title(f"/work/w{index}", f"ws-{index}")
            self.assertEqual(
                [item["session_id"] for item in store.read_session_titles()],
                ["s4", "s3", "s2"],
            )
            self.assertEqual(
                [item["path"] for item in store.read_workspace_titles()],
                ["/work/w3", "/work/w2"],
            )
            self.assertLessEqual(
                (history / "titles.json").stat().st_size, MAX_TITLE_FILE_BYTES
            )

            byte_history = base / "bytes"
            byte_limited = TitleStore(
                byte_history,
                max_sessions=10,
                max_workspaces=10,
                max_file_bytes=200,
            )
            for index in range(6):
                byte_limited.set_session_title(
                    f"b{index}", "/work/a", f"title-{index}"
                )
            self.assertLessEqual((byte_history / "titles.json").stat().st_size, 200)
            sessions = byte_limited.read_session_titles()
            self.assertTrue(sessions)
            self.assertEqual(
                sessions[0], {"session_id": "b5", "cwd": "/work/a", "title": "title-5"}
            )

            too_small = TitleStore(base / "tiny", max_file_bytes=50)
            with self.assertRaises(TitlesError):
                too_small.set_session_title("s1", "/work/a", "title")
            self.assertFalse((base / "tiny" / "titles.json").exists())
            self.assertEqual(
                [path.name for path in (base / "tiny").iterdir()], [".titles.lock"]
            )

            # Oversized on-disk state is rejected without reading all content.
            state = byte_history / "titles.json"
            state.write_text("x" * 201, encoding="utf-8")
            with self.assertRaises(TitlesError):
                byte_limited.read_session_titles()
            with self.assertRaises(TitlesError):
                byte_limited.set_session_title("s1", "/work/a", "t")
            self.assertEqual(state.read_text(encoding="utf-8"), "x" * 201)

    def test_store_rejects_symlinks_and_non_regular_paths(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-titles-links-") as tmp:
            base = Path(tmp).resolve()
            history = base / "history"
            history.mkdir()
            store = TitleStore(history)
            victim = base / "victim"
            victim.write_text("keep-me", encoding="utf-8")
            state = history / "titles.json"

            state.symlink_to(victim)
            with self.assertRaises(TitlesError):
                store.read_session_titles()
            with self.assertRaises(TitlesError):
                store.set_session_title("s1", "/work/a", "t")
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep-me")
            self.assertTrue(state.is_symlink())
            state.unlink()

            state.mkdir()
            with self.assertRaises(TitlesError):
                store.read_session_titles()
            with self.assertRaises(TitlesError):
                store.set_session_title("s1", "/work/a", "t")
            state.rmdir()

            lock = history / ".titles.lock"
            if lock.exists() or lock.is_symlink():
                lock.unlink()
            lock.symlink_to(victim)
            with self.assertRaises(TitlesError):
                store.set_session_title("s1", "/work/a", "t")
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep-me")
            self.assertFalse(state.exists())
            lock.unlink()

            real = base / "real"
            real.mkdir()
            link = base / "history-link"
            link.symlink_to(real, target_is_directory=True)
            linked = TitleStore(link)
            with self.assertRaises(TitlesError):
                linked.read_workspace_titles()
            with self.assertRaises(TitlesError):
                linked.set_workspace_title("/work/a", "t")
            self.assertFalse((real / "titles.json").exists())

    @unittest.skipIf(os.name == "nt", "POSIX process test")
    def test_store_cross_process_updates_merge(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-titles-proc-") as tmp:
            history = Path(tmp).resolve() / "history"
            code = "\n".join(
                [
                    "import sys",
                    "from pathlib import Path",
                    "from cb_baton.titles import TitleStore",
                    "store = TitleStore(Path(sys.argv[1]))",
                    "prefix = sys.argv[2]",
                    "for i in range(int(sys.argv[3])):",
                    "    store.set_session_title(prefix + '-' + str(i), '/work/' + prefix, prefix + ' title ' + str(i))",
                ]
            )
            env = clean_env()
            procs = [
                subprocess.Popen(
                    [sys.executable, "-c", code, str(history), f"p{index}", "5"],
                    cwd=str(ROOT),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for index in range(4)
            ]
            for proc in procs:
                stdout, stderr = proc.communicate(timeout=30)
                self.assertEqual(
                    proc.returncode, 0, f"stdout={stdout}\nstderr={stderr}"
                )
            store = TitleStore(history)
            sessions = store.read_session_titles()
            self.assertEqual(len(sessions), 20)
            by_id = {item["session_id"]: item for item in sessions}
            for index in range(4):
                for turn in range(5):
                    sid = f"p{index}-{turn}"
                    self.assertEqual(by_id[sid]["title"], f"p{index} title {turn}")
                    self.assertEqual(by_id[sid]["cwd"], f"/work/p{index}")
            self.assertEqual(
                stat.S_IMODE((history / "titles.json").stat().st_mode), 0o600
            )
            json.loads((history / "titles.json").read_text(encoding="utf-8"))


class TitleConfigTests(unittest.TestCase):
    def test_switch_requires_explicit_one_and_valid_history(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-titles-config-") as tmp:
            base = Path(tmp).resolve()
            root = base / "root"
            root.mkdir()
            history = base / "history"
            env = {
                "CB_BATON_ROOTS": str(root),
                "CB_BATON_HISTORY_DIR": str(history),
            }
            default = load_config(env)
            self.assertFalse(default.persist_titles)
            self.assertIsNone(default.history_error)

            enabled = load_config({**env, "CB_BATON_PERSIST_TITLES": "1"})
            self.assertTrue(enabled.persist_titles)
            self.assertEqual(enabled.history_dir, history)
            self.assertIsNone(enabled.history_error)

            for value in ("0", "true", "yes", "on", "2", "", "  ", "01"):
                self.assertFalse(
                    load_config(
                        {**env, "CB_BATON_PERSIST_TITLES": value}
                    ).persist_titles,
                    value,
                )
            self.assertTrue(
                load_config(
                    {**env, "CB_BATON_PERSIST_TITLES": " 1 "}
                ).persist_titles
            )

            no_history = load_config(
                {"CB_BATON_ROOTS": str(root), "CB_BATON_PERSIST_TITLES": "1"}
            )
            self.assertFalse(no_history.persist_titles)
            self.assertIsNone(no_history.history_dir)

            overlap = load_config(
                {
                    "CB_BATON_ROOTS": str(root),
                    "CB_BATON_HISTORY_DIR": str(root / "hist"),
                    "CB_BATON_PERSIST_TITLES": "1",
                }
            )
            self.assertFalse(overlap.persist_titles)
            self.assertIsNotNone(overlap.history_error)

            relative = load_config(
                {
                    "CB_BATON_ROOTS": str(root),
                    "CB_BATON_HISTORY_DIR": "relative-history",
                    "CB_BATON_PERSIST_TITLES": "1",
                }
            )
            self.assertFalse(relative.persist_titles)
            self.assertIsNotNone(relative.history_error)

            link = base / "link-history"
            link.symlink_to(history, target_is_directory=True)
            symlinked = load_config(
                {
                    "CB_BATON_ROOTS": str(root),
                    "CB_BATON_HISTORY_DIR": str(link),
                    "CB_BATON_PERSIST_TITLES": "1",
                }
            )
            self.assertFalse(symlinked.persist_titles)
            self.assertIsNotNone(symlinked.history_error)
            self.assertFalse((history / "titles.json").exists())


class _ServerTitleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="cb-titles-server-")
        self.base = Path(self._tmp.name).resolve()
        self.root = self.base / "root"
        self.root.mkdir()
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        self.history = self.base / "history"
        self.base_env = {
            "CB_BATON_ROOTS": str(self.root),
            "CB_BATON_HISTORY_DIR": str(self.history),
        }
        self.enabled = {**self.base_env, "CB_BATON_PERSIST_TITLES": "1"}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def start(self, env: dict[str, str] | None = None) -> ServerProcess:
        server = ServerProcess(dict(self.base_env if env is None else env))
        self.addCleanup(server.close)
        server.initialize()
        return server

    def dispatch(
        self,
        server: ServerProcess,
        task: str,
        *,
        cwd: Path | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "task": task,
            "wait_timeout_s": 10,
            "model": "deepseek-v4.1",
            "effort": "high",
        }
        if cwd is not None:
            args["cwd"] = str(cwd)
        if session_id is not None:
            args["session_id"] = session_id
        payload, err = server.call_tool("cb_dispatch", args)
        self.assertFalse(err, payload)
        self.assertEqual(payload["state"], "completed", payload)
        return payload

    def test_default_off_keeps_memory_only_and_no_title_store(self) -> None:
        server1 = self.start()
        sent = self.dispatch(server1, "[model] SECRET_DEFAULT_CANARY", cwd=self.workspace)
        sid = sent["session_id"]
        renamed, err = server1.call_tool(
            "cb_rename_session", {"session_id": sid, "title": "  Alpha Memory  "}
        )
        self.assertFalse(err, renamed)
        self.assertEqual(renamed["title"], "Alpha Memory")
        self.assertTrue(renamed["memory_only"])
        self.assertNotIn("titles_error", renamed)
        ws_renamed, ws_err = server1.call_tool(
            "cb_rename_workspace",
            {"path": str(self.root), "title": "  Beta Memory  "},
        )
        self.assertFalse(ws_err, ws_renamed)
        self.assertEqual(ws_renamed["title"], "Beta Memory")
        self.assertTrue(ws_renamed["memory_only"])
        self.assertFalse((self.history / "titles.json").exists())
        self.assertFalse((self.history / ".titles.lock").exists())
        read, read_err = server1.call_tool("cb_read_session", {"session_id": sid})
        self.assertFalse(read_err, read)
        self.assertEqual(read["title"], "Alpha Memory")
        server1.close()

        server2 = self.start()
        listed, list_err = server2.call_tool(
            "cb_list_sessions", {"include_history": True}
        )
        self.assertFalse(list_err, listed)
        self.assertFalse(listed["titles_enabled"])
        history_row = next(
            row for row in listed["history"] if row["session_id"] == sid
        )
        self.assertIsNone(history_row["title"])
        found, _ = server2.call_tool(
            "cb_list_sessions", {"include_history": True, "query": "Alpha Memory"}
        )
        self.assertEqual(found["sessions"], [])
        workspaces, _ = server2.call_tool("cb_list_workspaces", {})
        ws_row = next(
            item for item in workspaces["workspaces"] if item["path"] == str(self.root)
        )
        self.assertEqual(ws_row["title"], ws_row["name"])
        self.assertNotEqual(ws_row["title"], "Beta Memory")
        restored = self.dispatch(
            server2, "[model] after restart", cwd=self.workspace, session_id=sid
        )
        self.assertTrue(restored["continued_session"])
        read2, _ = server2.call_tool("cb_read_session", {"session_id": sid})
        self.assertIsNone(read2["title"])
        self.assertFalse((self.history / "titles.json").exists())

    def test_enabled_persists_explicit_titles_across_restart_and_restore(self) -> None:
        canary = "SECRET_TITLE_CANARY password=hunter2"
        session_title = "发布计划 Release-Alpha"
        workspace_title = "工作区 Beta"
        server1 = self.start(self.enabled)
        sent = self.dispatch(
            server1, f"[model] {canary}", cwd=self.workspace
        )
        sid = sent["session_id"]
        renamed, err = server1.call_tool(
            "cb_rename_session",
            {"session_id": sid, "title": f"  {session_title}  "},
        )
        self.assertFalse(err, renamed)
        self.assertEqual(renamed["title"], session_title)
        self.assertFalse(renamed["memory_only"])
        self.assertNotIn("titles_error", renamed)

        ws_renamed, ws_err = server1.call_tool(
            "cb_rename_workspace",
            {"path": str(self.root), "title": f"  {workspace_title}  "},
        )
        self.assertFalse(ws_err, ws_renamed)
        self.assertEqual(ws_renamed["id"], ws_renamed["workspace_id"])
        self.assertEqual(ws_renamed["title"], workspace_title)
        self.assertEqual(ws_renamed["path"], str(self.root))
        self.assertEqual(ws_renamed["name"], self.root.name)
        self.assertFalse(ws_renamed["memory_only"])
        self.assertNotIn("titles_error", ws_renamed)

        title_file = self.history / "titles.json"
        self.assertTrue(title_file.is_file())
        self.assertEqual(stat.S_IMODE(title_file.stat().st_mode), 0o600)
        self.assertEqual(
            stat.S_IMODE((self.history / ".titles.lock").stat().st_mode), 0o600
        )
        self.assertEqual(stat.S_IMODE(self.history.stat().st_mode), 0o700)
        raw = title_file.read_text(encoding="utf-8")
        data = json.loads(raw)
        self.assertEqual(set(data.keys()), {"version", "sessions", "workspaces"})
        self.assertEqual(data["version"], 1)
        self.assertEqual(
            data["sessions"],
            [
                {
                    "session_id": sid,
                    "cwd": str(self.workspace),
                    "title": session_title,
                }
            ],
        )
        self.assertEqual(
            data["workspaces"],
            [{"path": str(self.root), "title": workspace_title}],
        )
        self.assertNotIn("SECRET_TITLE_CANARY", raw)
        self.assertNotIn("hunter2", raw)
        self.assertNotIn("final_text", raw)
        for path in self.history.rglob("*"):
            if path.is_file():
                blob = path.read_bytes().decode("utf-8", errors="ignore")
                self.assertNotIn("SECRET_TITLE_CANARY", blob, path)
                self.assertNotIn("hunter2", blob, path)
        server1.close()

        server2 = self.start(self.enabled)
        listed, list_err = server2.call_tool(
            "cb_list_sessions", {"include_history": True}
        )
        self.assertFalse(list_err, listed)
        self.assertTrue(listed["titles_enabled"])
        self.assertNotIn("titles_error", listed)
        history_row = next(
            row for row in listed["history"] if row["session_id"] == sid
        )
        self.assertEqual(history_row["title"], session_title)
        session_row = next(
            row for row in listed["sessions"] if row["session_id"] == sid
        )
        self.assertEqual(session_row["title"], session_title)
        for needle in ("发布计划", "release-alpha"):
            found, _ = server2.call_tool(
                "cb_list_sessions",
                {"include_history": True, "query": needle},
            )
            self.assertEqual(
                [row["session_id"] for row in found["sessions"]], [sid], needle
            )
            self.assertEqual(found["sessions"][0]["title"], session_title)
        not_matched, _ = server2.call_tool(
            "cb_list_sessions", {"include_history": True, "query": "工作区 Beta"}
        )
        self.assertEqual(not_matched["sessions"], [])
        memory_only_query, _ = server2.call_tool(
            "cb_list_sessions", {"include_history": False, "query": "发布计划"}
        )
        self.assertEqual(memory_only_query["sessions"], [])

        workspaces, _ = server2.call_tool("cb_list_workspaces", {})
        self.assertTrue(workspaces["titles_enabled"])
        self.assertNotIn("titles_error", workspaces)
        ws_row = next(
            item for item in workspaces["workspaces"] if item["path"] == str(self.root)
        )
        self.assertEqual(ws_row["title"], workspace_title)
        self.assertEqual(ws_row["name"], self.root.name)

        restored = self.dispatch(
            server2,
            "[model] after restart",
            cwd=self.workspace,
            session_id=sid,
        )
        self.assertTrue(restored["continued_session"])
        read, _ = server2.call_tool("cb_read_session", {"session_id": sid, "last": 1})
        self.assertEqual(read["title"], session_title)
        status, status_err = server2.call_tool("cb_status", {"session_id": sid})
        self.assertFalse(status_err, status)
        self.assertEqual(status["title"], session_title)
        activity, activity_err = server2.call_tool(
            "cb_session_activity", {"session_id": sid}
        )
        self.assertFalse(activity_err, activity)
        self.assertEqual(activity["title"], session_title)
        memory, _ = server2.call_tool(
            "cb_list_sessions", {"query": "release-alpha"}
        )
        self.assertEqual([row["session_id"] for row in memory["sessions"]], [sid])
        self.assertEqual(memory["sessions"][0]["title"], session_title)
        listed_after, _ = server2.call_tool(
            "cb_list_sessions", {"include_history": True}
        )
        history_after = next(
            row for row in listed_after["history"] if row["session_id"] == sid
        )
        self.assertEqual(history_after["title"], session_title)
        session_after = next(
            row for row in listed_after["sessions"] if row["session_id"] == sid
        )
        self.assertEqual(session_after["title"], session_title)

    def test_session_title_binds_canonical_cwd(self) -> None:
        alias = self.base / "alias"
        alias.symlink_to(self.workspace, target_is_directory=True)
        server1 = self.start(self.enabled)
        sent = self.dispatch(server1, "[model] canonical cwd", cwd=alias)
        sid = sent["session_id"]
        self.assertEqual(sent["cwd"], str(self.workspace))
        renamed, err = server1.call_tool(
            "cb_rename_session", {"session_id": sid, "title": "规范目录标题"}
        )
        self.assertFalse(err, renamed)
        self.assertFalse(renamed["memory_only"])
        data = json.loads(
            (self.history / "titles.json").read_text(encoding="utf-8")
        )
        self.assertEqual(data["sessions"][0]["cwd"], str(self.workspace))
        server1.close()

        other = self.root / "other"
        other.mkdir()
        data["sessions"][0]["cwd"] = str(other)
        (self.history / "titles.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        server2 = self.start(self.enabled)
        listed, _ = server2.call_tool("cb_list_sessions", {"include_history": True})
        history_row = next(
            row for row in listed["history"] if row["session_id"] == sid
        )
        self.assertIsNone(history_row["title"])
        found, _ = server2.call_tool(
            "cb_list_sessions", {"include_history": True, "query": "规范目录标题"}
        )
        self.assertEqual(found["sessions"], [])
        restored = self.dispatch(
            server2, "[model] restore mismatch", cwd=self.workspace, session_id=sid
        )
        self.assertTrue(restored["continued_session"])
        read, _ = server2.call_tool("cb_read_session", {"session_id": sid})
        self.assertIsNone(read["title"])

    @unittest.skipIf(os.name == "nt", "POSIX symlink authorization test")
    def test_titles_require_current_authorization(self) -> None:
        server1 = self.start(self.enabled)
        sid = self.dispatch(server1, "[model] authorization", cwd=self.workspace)[
            "session_id"
        ]
        renamed, err = server1.call_tool(
            "cb_rename_session", {"session_id": sid, "title": "授权标题"}
        )
        self.assertFalse(err, renamed)
        ws_renamed, ws_err = server1.call_tool(
            "cb_rename_workspace",
            {"path": str(self.root), "title": "授权工作区"},
        )
        self.assertFalse(ws_err, ws_renamed)
        server1.close()

        other_root = self.base / "other-root"
        other_root.mkdir()
        server2 = self.start(
            {
                "CB_BATON_ROOTS": str(other_root),
                "CB_BATON_HISTORY_DIR": str(self.history),
                "CB_BATON_PERSIST_TITLES": "1",
            }
        )
        listed, _ = server2.call_tool("cb_list_sessions", {"include_history": True})
        history_row = next(
            row for row in listed["history"] if row["session_id"] == sid
        )
        self.assertIsNone(history_row["title"])
        found, _ = server2.call_tool(
            "cb_list_sessions", {"include_history": True, "query": "授权标题"}
        )
        self.assertEqual(found["sessions"], [])
        workspaces, _ = server2.call_tool("cb_list_workspaces", {})
        self.assertTrue(
            all(item["path"] != str(self.root) for item in workspaces["workspaces"])
        )
        self.assertNotIn("授权工作区", json.dumps(workspaces, ensure_ascii=False))
        denied, denied_err = server2.call_tool(
            "cb_dispatch",
            {
                "task": "[model] denied restore",
                "session_id": sid,
                "cwd": str(self.workspace),
                "wait_timeout_s": 5,
            },
        )
        self.assertTrue(denied_err, denied)
        server2.close()

        server3 = self.start(self.enabled)
        found3, _ = server3.call_tool(
            "cb_list_sessions", {"include_history": True, "query": "授权标题"}
        )
        self.assertEqual([row["session_id"] for row in found3["sessions"]], [sid])
        self.assertEqual(found3["sessions"][0]["title"], "授权标题")
        workspaces3, _ = server3.call_tool("cb_list_workspaces", {})
        ws_row = next(
            item
            for item in workspaces3["workspaces"]
            if item["path"] == str(self.root)
        )
        self.assertEqual(ws_row["title"], "授权工作区")

    def test_switch_with_invalid_history_stays_disabled(self) -> None:
        invalid_history = self.root / "inside-history"
        server = self.start(
            {
                "CB_BATON_ROOTS": str(self.root),
                "CB_BATON_HISTORY_DIR": str(invalid_history),
                "CB_BATON_PERSIST_TITLES": "1",
            }
        )
        sid = self.dispatch(server, "[model] invalid history", cwd=self.workspace)[
            "session_id"
        ]
        renamed, err = server.call_tool(
            "cb_rename_session", {"session_id": sid, "title": "不应保存"}
        )
        self.assertFalse(err, renamed)
        self.assertTrue(renamed["memory_only"])
        self.assertNotIn("titles_error", renamed)
        listed, _ = server.call_tool("cb_list_sessions", {"include_history": True})
        self.assertFalse(listed["titles_enabled"])
        self.assertFalse(listed["history_enabled"])
        self.assertFalse((invalid_history / "titles.json").exists())

    def test_corrupt_title_store_degrades_with_diagnostics_and_recovers(self) -> None:
        server1 = self.start(self.enabled)
        sid = self.dispatch(server1, "[model] degrade", cwd=self.workspace)[
            "session_id"
        ]
        renamed, err = server1.call_tool(
            "cb_rename_session", {"session_id": sid, "title": "原始标题"}
        )
        self.assertFalse(err, renamed)
        self.assertFalse(renamed["memory_only"])
        server1.close()

        title_file = self.history / "titles.json"
        title_file.write_text("{not-json", encoding="utf-8")
        server2 = self.start(self.enabled)
        listed, list_err = server2.call_tool(
            "cb_list_sessions", {"include_history": True}
        )
        self.assertFalse(list_err, listed)
        self.assertTrue(listed["titles_enabled"])
        self.assertIn("titles_error", listed)
        self.assertLessEqual(len(listed["titles_error"]), 200)
        history_row = next(
            row for row in listed["history"] if row["session_id"] == sid
        )
        self.assertIsNone(history_row["title"])
        found, _ = server2.call_tool(
            "cb_list_sessions", {"include_history": True, "query": "原始标题"}
        )
        self.assertEqual(found["sessions"], [])
        workspaces, _ = server2.call_tool("cb_list_workspaces", {})
        self.assertTrue(workspaces["titles_enabled"])
        self.assertIn("titles_error", workspaces)
        ws_row = next(
            item for item in workspaces["workspaces"] if item["path"] == str(self.root)
        )
        self.assertEqual(ws_row["title"], ws_row["name"])

        restored = self.dispatch(
            server2, "[model] degraded restore", cwd=self.workspace, session_id=sid
        )
        self.assertTrue(restored["continued_session"])
        read, _ = server2.call_tool("cb_read_session", {"session_id": sid})
        self.assertIsNone(read["title"])

        renamed2, err2 = server2.call_tool(
            "cb_rename_session", {"session_id": sid, "title": "内存降级名"}
        )
        self.assertFalse(err2, renamed2)
        self.assertTrue(renamed2["memory_only"])
        self.assertIn("titles_error", renamed2)
        read2, _ = server2.call_tool("cb_read_session", {"session_id": sid})
        self.assertEqual(read2["title"], "内存降级名")
        memory, _ = server2.call_tool(
            "cb_list_sessions", {"include_history": False, "query": "内存降级名"}
        )
        self.assertEqual([row["session_id"] for row in memory["sessions"]], [sid])

        ws_renamed, ws_err = server2.call_tool(
            "cb_rename_workspace",
            {"path": str(self.root), "title": "降级工作区"},
        )
        self.assertFalse(ws_err, ws_renamed)
        self.assertTrue(ws_renamed["memory_only"])
        self.assertIn("titles_error", ws_renamed)
        workspaces_failed, _ = server2.call_tool("cb_list_workspaces", {})
        ws_failed = next(
            item
            for item in workspaces_failed["workspaces"]
            if item["path"] == str(self.root)
        )
        self.assertEqual(ws_failed["title"], "降级工作区")
        server2.close()

        title_file.unlink()
        server3 = self.start(self.enabled)
        restored3 = self.dispatch(
            server3, "[model] recovered", cwd=self.workspace, session_id=sid
        )
        self.assertTrue(restored3["continued_session"])
        renamed3, err3 = server3.call_tool(
            "cb_rename_session", {"session_id": sid, "title": "恢复后标题"}
        )
        self.assertFalse(err3, renamed3)
        self.assertFalse(renamed3["memory_only"])
        self.assertNotIn("titles_error", renamed3)
        server3.close()

        server4 = self.start(self.enabled)
        listed4, _ = server4.call_tool("cb_list_sessions", {"include_history": True})
        self.assertNotIn("titles_error", listed4)
        history_row4 = next(
            row for row in listed4["history"] if row["session_id"] == sid
        )
        self.assertEqual(history_row4["title"], "恢复后标题")

    @unittest.skipIf(os.name == "nt", "POSIX symlink test")
    def test_symlink_title_store_is_rejected_without_touching_target(self) -> None:
        self.history.mkdir(mode=0o700)
        victim = self.base / "victim.json"
        victim.write_text('{"victim": true}', encoding="utf-8")
        state = self.history / "titles.json"
        state.symlink_to(victim)
        server = self.start(self.enabled)
        workspaces, _ = server.call_tool("cb_list_workspaces", {})
        self.assertTrue(workspaces["titles_enabled"])
        self.assertIn("titles_error", workspaces)
        renamed, err = server.call_tool(
            "cb_rename_workspace",
            {"path": str(self.root), "title": "不得写入"},
        )
        self.assertFalse(err, renamed)
        self.assertTrue(renamed["memory_only"])
        self.assertIn("titles_error", renamed)
        self.assertEqual(victim.read_text(encoding="utf-8"), '{"victim": true}')
        self.assertTrue(state.is_symlink())

    def test_two_processes_merge_session_titles(self) -> None:
        server1 = self.start(self.enabled)
        server2 = self.start(self.enabled)
        sid1 = self.dispatch(server1, "[model] process one", cwd=self.workspace)[
            "session_id"
        ]
        sid2 = self.dispatch(server2, "[model] process two", cwd=self.workspace)[
            "session_id"
        ]
        self.assertNotEqual(sid1, sid2)
        barrier = threading.Barrier(3)
        results: dict[str, tuple[dict[str, Any], bool]] = {}

        def rename(
            server: ServerProcess, sid: str, title: str, key: str
        ) -> None:
            barrier.wait(timeout=10)
            results[key] = server.call_tool(
                "cb_rename_session", {"session_id": sid, "title": title}
            )

        first = threading.Thread(
            target=rename, args=(server1, sid1, "进程一标题", "one")
        )
        second = threading.Thread(
            target=rename, args=(server2, sid2, "进程二标题", "two")
        )
        first.start()
        second.start()
        barrier.wait(timeout=10)
        first.join(timeout=10)
        second.join(timeout=10)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        for key in ("one", "two"):
            payload, err = results[key]
            self.assertFalse(err, payload)
            self.assertFalse(payload["memory_only"], payload)
            self.assertNotIn("titles_error", payload)
        data = json.loads(
            (self.history / "titles.json").read_text(encoding="utf-8")
        )
        by_sid = {item["session_id"]: item["title"] for item in data["sessions"]}
        self.assertEqual(by_sid.get(sid1), "进程一标题")
        self.assertEqual(by_sid.get(sid2), "进程二标题")


if __name__ == "__main__":
    unittest.main()
