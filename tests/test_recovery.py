"""Focused offline tests for read-only interrupted-session discovery.

Run with: python3 -m unittest tests.test_recovery -v
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
for entry in (str(ROOT), str(TESTS)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from cb_baton import recovery  # noqa: E402
from cb_baton.history import ALLOWED_STATES, HistoryStore  # noqa: E402
from test_mcp_mock import EXPECTED_TOOLS, McpClient  # noqa: E402


def wait_until(
    predicate: Callable[[], Any], timeout: float = 6.0, message: str = "condition"
) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError(f"timeout waiting for {message}")


def read_history(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((path / "sessions.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def wait_history_entry(
    path: Path, session_id: str, state: str | None = None, timeout: float = 6.0
) -> dict[str, Any]:
    def check() -> dict[str, Any] | None:
        data = read_history(path)
        if not isinstance(data, dict) or not isinstance(data.get("sessions"), list):
            return None
        for entry in data["sessions"]:
            if (
                isinstance(entry, dict)
                and entry.get("session_id") == session_id
                and (state is None or entry.get("last_state") == state)
            ):
                return entry
        return None

    return wait_until(check, timeout, f"history {session_id} state={state}")


def snapshot_tree(root: Path) -> dict[str, tuple[Any, ...]]:
    """Snapshot file types, sizes, mtimes and content hashes under root."""
    result: dict[str, tuple[Any, ...]] = {}
    if not root.exists():
        return result
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        try:
            st = path.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            result[rel] = ("link", os.readlink(path))
        elif stat.S_ISDIR(st.st_mode):
            result[rel] = ("dir",)
        elif stat.S_ISREG(st.st_mode):
            result[rel] = (
                "file",
                st.st_size,
                st.st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
        else:
            result[rel] = ("other", st.st_mode)
    return result


def hard_kill_client(client: McpClient) -> None:
    """Simulate an unexpected service crash (no graceful shutdown path)."""
    client.proc.kill()
    client.proc.wait(timeout=5.0)


def call_recovery(client: McpClient, **arguments: Any) -> tuple[dict[str, Any], bool]:
    return client.call_tool(
        "cb_call",
        {"name": "cb_recovery_report", "arguments": arguments},
    )


class RecoveryHelperTests(unittest.TestCase):
    def test_classification_branches_cover_all_four_categories(self) -> None:
        cases = [
            (
                {"in_memory": True, "local_active": True, "local_lock_held": True, "lock_probe": "unknown"},
                "running",
                ("active_local", "local_active"),
            ),
            (
                {"in_memory": True, "local_active": False, "local_lock_held": True, "lock_probe": "unknown"},
                "running",
                ("indeterminate", "local_session_idle"),
            ),
            (
                {"in_memory": False, "local_active": False, "local_lock_held": True, "lock_probe": "free"},
                "needs_input",
                ("indeterminate", "local_lock_without_session"),
            ),
            (
                {"in_memory": False, "local_active": False, "local_lock_held": False, "lock_probe": "held"},
                "running_checks",
                ("locked_by_other_process", "lock_held_by_other_process"),
            ),
            (
                {"in_memory": False, "local_active": False, "local_lock_held": False, "lock_probe": "unknown"},
                "running",
                ("indeterminate", "lock_probe_unknown"),
            ),
            (
                {"in_memory": False, "local_active": False, "local_lock_held": False, "lock_probe": "free"},
                "waiting_approval",
                ("suspected_interrupted", "lock_free_nonterminal_state"),
            ),
            (
                {"in_memory": False, "local_active": False, "local_lock_held": False, "lock_probe": "free"},
                "idle",
                ("indeterminate", "nonterminal_without_running_evidence"),
            ),
        ]
        for kwargs, state, expected in cases:
            with self.subTest(state=state, **kwargs):
                self.assertEqual(
                    recovery.classify_recovery_entry(state, **kwargs), expected
                )
        self.assertEqual(
            set(recovery.CATEGORY_LABELS.values()),
            {"本进程活跃", "其他进程锁占用", "疑似中断", "不可判定"},
        )

    def test_history_store_accepts_new_states_and_keeps_five_field_format(self) -> None:
        self.assertIn("needs_input", ALLOWED_STATES)
        self.assertIn("running_checks", ALLOWED_STATES)
        with tempfile.TemporaryDirectory(prefix="cb-recovery-history-") as tmp:
            history = Path(tmp).resolve()
            store = HistoryStore(history)
            for state in ("running_checks", "needs_input"):
                sid = f"sess_{state}"
                store.upsert(
                    {
                        "session_id": sid,
                        "cwd": str(history),
                        "model": "deepseek-v4.1-flash",
                        "effort": None,
                        "last_state": state,
                    }
                )
                got = store.get(sid)
                self.assertIsNotNone(got)
                assert got is not None
                self.assertEqual(got["last_state"], state)
                self.assertEqual(
                    set(got),
                    {"session_id", "cwd", "model", "effort", "last_state"},
                )
            raw = json.loads((history / "sessions.json").read_text(encoding="utf-8"))
            self.assertEqual(raw["version"], 1)
            self.assertEqual(
                {item["last_state"] for item in raw["sessions"]},
                {"running_checks", "needs_input"},
            )
            for item in raw["sessions"]:
                self.assertEqual(
                    set(item),
                    {"session_id", "cwd", "model", "effort", "last_state"},
                )

    def test_lock_probe_never_creates_files_and_flags_non_regular_lock(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-recovery-probe-") as tmp:
            history = Path(tmp).resolve()
            store = HistoryStore(history)
            # No directory/locks yet: probing is read-only and reports free.
            self.assertEqual(recovery.probe_session_lock(store, "sess_probe"), "free")
            self.assertFalse((history / ".locks").exists())
            self.assertFalse((history / "sessions.json").exists())
            locks = history / ".locks"
            locks.mkdir()
            digest = hashlib.sha256(b"sess_probe").hexdigest()[:32]
            (locks / f"{digest}.lock").mkdir()
            self.assertEqual(recovery.probe_session_lock(store, "sess_probe"), "unknown")


class RecoveryReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temps: list[tempfile.TemporaryDirectory[str]] = []
        self.project = self._temp("cb-recovery-project-")
        self.outside = self._temp("cb-recovery-outside-")
        self.history = self._temp("cb-recovery-history-")
        self.env = {
            "CB_BATON_BACKEND": "mock",
            "CB_BATON_ROOTS": str(self.project),
            "CB_BATON_HISTORY_DIR": str(self.history),
        }

    def tearDown(self) -> None:
        for temp in reversed(self._temps):
            try:
                temp.cleanup()
            except OSError:
                pass

    def _temp(self, prefix: str) -> Path:
        temp = tempfile.TemporaryDirectory(prefix=prefix)
        self._temps.append(temp)
        return Path(temp.name).resolve()

    def test_hidden_tool_validation_catalog_and_disabled_history(self) -> None:
        client = McpClient(self.env)
        try:
            client.initialize()
            tools = client.request("tools/list", {})["tools"]
            names = {tool["name"] for tool in tools}
            self.assertEqual(names, EXPECTED_TOOLS)
            self.assertEqual(len(tools), len(EXPECTED_TOOLS))
            self.assertNotIn("cb_recovery_report", names)
            compact = json.dumps(
                {"tools": tools}, ensure_ascii=False, separators=(",", ":")
            )
            self.assertLess(len(compact), 4200, len(compact))
            unknown, unknown_err = client.call_tool(
                "cb_call", {"name": "nope", "arguments": {}}
            )
            self.assertTrue(unknown_err, unknown)
            self.assertEqual(unknown["error"]["code"], "unknown_tool")
            self.assertIn("cb_recovery_report", unknown["error"]["message"])

            report, err = call_recovery(client)
            self.assertFalse(err, report)
            self.assertTrue(report["ok"], report)
            self.assertTrue(report["read_only"])
            self.assertFalse(report["auto_resume"])
            self.assertTrue(report["history_enabled"])
            self.assertEqual(report["sessions"], [])
            self.assertEqual(report["summary"]["matched"], 0)
            self.assertEqual(report["summary"]["returned"], 0)
            self.assertEqual(report["returned"], 0)
            self.assertEqual(report["total_matched"], 0)
            joined = "\n".join(report["guidance"])
            self.assertIn("cb_send", joined)
            self.assertIn("expected_cwd", joined)
            self.assertIn("核对副作用", joined)
            self.assertEqual(client.elicitation_requests, [])

            for bad_limit in (0, 101, -1, True, "3", 1.5):
                payload, is_err = call_recovery(client, limit=bad_limit)
                self.assertTrue(is_err, (bad_limit, payload))
                self.assertEqual(payload["error"]["code"], "invalid_params")
            for bad_sid in ("", " padded", "bad\nsid", 7, [], {}):
                payload, is_err = call_recovery(client, session_id=bad_sid)
                self.assertTrue(is_err, (bad_sid, payload))
                self.assertEqual(payload["error"]["code"], "invalid_params")
            missing, missing_err = call_recovery(
                client, session_id="missing-session", limit=1
            )
            self.assertFalse(missing_err, missing)
            self.assertEqual(missing["sessions"], [])
            self.assertEqual(missing["total_matched"], 0)
        finally:
            client.close()

        client_off = McpClient({"CB_BATON_ROOTS": str(self.project)})
        try:
            client_off.initialize()
            off, off_err = call_recovery(client_off)
            self.assertFalse(off_err, off)
            self.assertFalse(off["history_enabled"])
            self.assertEqual(off["sessions"], [])
            self.assertTrue(off["read_only"])
            self.assertFalse(off["auto_resume"])
            self.assertNotIn("history_error", off)
        finally:
            client_off.close()

        overlapping = self.project / "overlap-history"
        client_bad = McpClient(
            {
                "CB_BATON_ROOTS": str(self.project),
                "CB_BATON_HISTORY_DIR": str(overlapping),
            }
        )
        try:
            client_bad.initialize()
            bad, bad_err = call_recovery(client_bad)
            self.assertFalse(bad_err, bad)
            self.assertFalse(bad["history_enabled"])
            self.assertIn("history_error", bad)
            self.assertTrue(bad["read_only"])
            self.assertEqual(bad["sessions"], [])
            self.assertFalse(overlapping.exists())
        finally:
            client_bad.close()

    def test_corrupt_history_is_reported_read_only_without_execution(self) -> None:
        (self.history / "sessions.json").write_text("{not-json", encoding="utf-8")
        client = McpClient(self.env)
        try:
            client.initialize()
            before = snapshot_tree(self.history)
            report, report_err = call_recovery(client)
            self.assertFalse(report_err, report)
            self.assertTrue(report["ok"], report)
            self.assertTrue(report["read_only"])
            self.assertFalse(report["auto_resume"])
            self.assertTrue(report["history_enabled"])
            self.assertIn("history_error", report)
            self.assertIn("损坏", report["history_error"])
            self.assertEqual(report["sessions"], [])
            self.assertEqual(report["summary"]["matched"], 0)
            self.assertEqual(snapshot_tree(self.history), before)
            health, health_err = client.call_tool("cb_health", {"probe": False})
            self.assertFalse(health_err, health)
            self.assertEqual(health["active_sessions"], 0)
            self.assertEqual(health["active_runs"], 0)
            self.assertEqual(client.elicitation_requests, [])
        finally:
            client.close()

    def test_forced_kill_restart_reports_suspected_interrupted_and_zero_auto(self) -> None:
        client_a = McpClient(self.env)
        try:
            client_a.initialize()
            sent, err = client_a.call_tool(
                "cb_send",
                {"task": "[slow:30] SECRET_RECOVERY_CANARY password=hunter2"},
            )
            self.assertFalse(err, sent)
            sid = sent["session_id"]
            wait_history_entry(self.history, sid, "running")
            time.sleep(0.15)  # let the mock prompt run begin
            hard_kill_client(client_a)
        finally:
            try:
                client_a.close()
            except Exception:
                pass

        entry = wait_history_entry(self.history, sid, "running")
        self.assertEqual(entry["last_state"], "running")
        sessions_bytes = (self.history / "sessions.json").read_bytes()
        self.assertNotIn(b"SECRET_RECOVERY_CANARY", sessions_bytes)
        self.assertNotIn(b"hunter2", sessions_bytes)

        client_b = McpClient(self.env)
        try:
            client_b.initialize()
            before = snapshot_tree(self.history)
            report, report_err = call_recovery(client_b, session_id=sid)
            after = snapshot_tree(self.history)
            self.assertFalse(report_err, report)
            self.assertTrue(report["ok"], report)
            self.assertTrue(report["read_only"])
            self.assertFalse(report["auto_resume"])
            self.assertTrue(report["history_enabled"])
            self.assertEqual(report["total_matched"], 1)
            self.assertEqual(report["returned"], 1)
            self.assertEqual(len(report["sessions"]), 1)
            row = report["sessions"][0]
            self.assertEqual(row["session_id"], sid)
            self.assertEqual(row["cwd"], str(self.project))
            self.assertIsInstance(row["workspace_id"], str)
            self.assertTrue(row["workspace_id"].startswith("ws_"))
            self.assertEqual(row["last_state"], "running")
            self.assertEqual(row["category"], "suspected_interrupted")
            self.assertEqual(row["category_label"], "疑似中断")
            self.assertEqual(row["reason"], "lock_free_nonterminal_state")
            self.assertIn("cb_send", row["suggestion"])
            self.assertIn("session_id", row["suggestion"])
            self.assertIn("expected_cwd", row["suggestion"])
            self.assertIn("核对副作用", row["suggestion"])
            self.assertEqual(row["resume"]["via"], "cb_send")
            self.assertEqual(row["resume"]["session_id"], sid)
            self.assertEqual(row["resume"]["expected_cwd"], str(self.project))
            self.assertTrue(row["resume"]["explicit_only"])
            self.assertTrue(row["resume"]["verify_side_effects_first"])
            self.assertEqual(report["summary"]["suspected_interrupted"], 1)
            self.assertEqual(report["summary"]["matched"], 1)
            self.assertEqual(report["summary"]["returned"], 1)
            # Pure read-only: no history/lock/mock-state file touched, no new file.
            self.assertEqual(after, before)
            self.assertEqual(
                (self.history / "sessions.json").read_bytes(), sessions_bytes
            )
            serialized = json.dumps(report, ensure_ascii=False)
            self.assertNotIn("SECRET_RECOVERY_CANARY", serialized)
            self.assertNotIn("hunter2", serialized)
            self.assertNotIn("final_text", serialized)

            health, health_err = client_b.call_tool("cb_health", {"probe": False})
            self.assertFalse(health_err, health)
            self.assertEqual(health["active_sessions"], 0)
            self.assertEqual(health["active_runs"], 0)
            runs, runs_err = client_b.call_tool(
                "cb_call", {"name": "cb_list_runs", "arguments": {}}
            )
            self.assertFalse(runs_err, runs)
            self.assertEqual(runs["runs"], [])
            self.assertEqual(client_b.elicitation_requests, [])

            # Wrong expected_cwd is rejected before restoring or sending anything.
            wrong, wrong_err = client_b.call_tool(
                "cb_dispatch",
                {
                    "task": "[model] wrong-cwd-must-not-run",
                    "session_id": sid,
                    "expected_cwd": str(self.outside),
                    "wait_timeout_s": 3,
                },
            )
            self.assertTrue(wrong_err, wrong)
            self.assertEqual(wrong["error"]["code"], "expected_cwd_mismatch")
            self.assertEqual(
                wait_history_entry(self.history, sid, "running")["last_state"],
                "running",
            )

            # Only an explicit resume request with matching expected_cwd continues.
            resumed, resumed_err = client_b.call_tool(
                "cb_dispatch",
                {
                    "task": "[model] explicit-resume",
                    "session_id": sid,
                    "expected_cwd": str(self.project),
                    "wait_timeout_s": 10,
                },
            )
            self.assertFalse(resumed_err, resumed)
            self.assertEqual(resumed["state"], "completed")
            self.assertTrue(resumed["continued_session"])
            self.assertEqual(resumed["session_id"], sid)
            self.assertIn("TURN=2", resumed["final_text"])
        finally:
            client_b.close()

    def test_other_process_lock_is_reported_and_not_preempted(self) -> None:
        client_a = McpClient(self.env)
        client_b: McpClient | None = None
        try:
            client_a.initialize()
            sent, err = client_a.call_tool(
                "cb_send", {"task": "[slow:15] held-session-canary"}
            )
            self.assertFalse(err, sent)
            sid = sent["session_id"]
            wait_history_entry(self.history, sid, "running")

            client_b = McpClient(self.env)
            client_b.initialize()
            before = snapshot_tree(self.history)
            report, report_err = call_recovery(client_b, session_id=sid)
            after = snapshot_tree(self.history)
            self.assertFalse(report_err, report)
            self.assertEqual(len(report["sessions"]), 1)
            row = report["sessions"][0]
            self.assertEqual(row["session_id"], sid)
            self.assertEqual(row["last_state"], "running")
            self.assertEqual(row["category"], "locked_by_other_process")
            self.assertIsNone(row["resume"])
            self.assertEqual(row["category_label"], "其他进程锁占用")
            self.assertEqual(row["reason"], "lock_held_by_other_process")
            self.assertIn("禁止抢占", row["suggestion"])
            self.assertIn("cb_send", row["suggestion"])
            self.assertIn("expected_cwd", row["suggestion"])
            self.assertEqual(report["summary"]["locked_by_other_process"], 1)
            self.assertEqual(report["summary"]["active_local"], 0)
            self.assertEqual(after, before)

            health, health_err = client_b.call_tool("cb_health", {"probe": False})
            self.assertFalse(health_err, health)
            self.assertEqual(health["active_sessions"], 0)
            self.assertEqual(health["active_runs"], 0)

            blocked, blocked_err = client_b.call_tool(
                "cb_dispatch",
                {
                    "task": "[model] must-not-preempt",
                    "session_id": sid,
                    "expected_cwd": str(self.project),
                    "wait_timeout_s": 3,
                },
            )
            self.assertTrue(blocked_err, blocked)
            self.assertEqual(blocked["error"]["code"], "session_busy")
            self.assertEqual(client_b.elicitation_requests, [])

            # The original owner still controls its run; stop it to finish fast.
            cancelled, cancel_err = client_a.call_tool(
                "cb_cancel", {"run_id": sent["run_id"]}
            )
            self.assertFalse(cancel_err, cancelled)
            done, done_err = client_a.call_tool(
                "cb_wait", {"run_id": sent["run_id"], "timeout_s": 5}
            )
            self.assertFalse(done_err, done)
            self.assertEqual(done["ended"][0]["state"], "cancelled")
            wait_history_entry(self.history, sid, "cancelled")

            # Once terminal, the session is no longer an unfinished candidate.
            final, final_err = call_recovery(client_b, session_id=sid)
            self.assertFalse(final_err, final)
            self.assertEqual(final["sessions"], [])
            self.assertEqual(final["total_matched"], 0)
            self.assertEqual(final["counts"]["skipped_terminal"], 1)
        finally:
            if client_b is not None:
                client_b.close()
            client_a.close()

    def test_authorized_cwd_filter_categories_limit_and_zero_side_effects(self) -> None:
        project = self.project
        missing = project / "removed-cwd"
        symlink = project / "escape-link"
        created_link = False
        try:
            os.symlink(str(self.outside), str(symlink))
            created_link = True
        except (OSError, NotImplementedError):
            pass

        lock_dir = self.history / ".locks"
        lock_dir.mkdir(parents=True)
        bad_digest = hashlib.sha256(b"sess_local_running").hexdigest()[:32]
        (lock_dir / f"{bad_digest}.lock").mkdir()

        def seeded(session_id: str, cwd: Path, last_state: str) -> dict[str, Any]:
            return {
                "session_id": session_id,
                "cwd": str(cwd),
                "model": "deepseek-v4.1-flash",
                "effort": None,
                "last_state": last_state,
            }

        entries = [
            seeded("sess_local_running", project, "running"),
            seeded("sess_local_run_ok", project, "running"),
            seeded("sess_local_approval", project, "waiting_approval"),
            seeded("sess_local_checks", project, "running_checks"),
            seeded("sess_local_input", project, "needs_input"),
            seeded("sess_idle", project, "idle"),
            seeded("sess_done", project, "completed"),
            seeded("sess_outside", self.outside, "running"),
            seeded("sess_missing", missing, "running"),
        ]
        if created_link:
            entries.append(seeded("sess_symlink", symlink, "running"))
        store = HistoryStore(self.history)
        for item in reversed(entries):
            store.upsert(item)
        raw = json.loads(
            (self.history / "sessions.json").read_text(encoding="utf-8")
        )
        self.assertEqual(raw["version"], 1)
        for item in raw["sessions"]:
            self.assertEqual(
                set(item),
                {"session_id", "cwd", "model", "effort", "last_state"},
            )

        client = McpClient(self.env)
        try:
            client.initialize()
            before = snapshot_tree(self.history)
            report, report_err = call_recovery(client)
            self.assertFalse(report_err, report)
            expected_ids = [
                "sess_local_running",
                "sess_local_run_ok",
                "sess_local_approval",
                "sess_local_checks",
                "sess_local_input",
                "sess_idle",
            ]
            self.assertEqual(
                [row["session_id"] for row in report["sessions"]], expected_ids
            )
            self.assertEqual(report["total_matched"], 6)
            self.assertEqual(report["returned"], 6)
            rows = {row["session_id"]: row for row in report["sessions"]}
            self.assertEqual(rows["sess_local_running"]["category"], "indeterminate")
            self.assertEqual(
                rows["sess_local_running"]["reason"], "lock_probe_unknown"
            )
            for sid in (
                "sess_local_run_ok",
                "sess_local_approval",
                "sess_local_checks",
                "sess_local_input",
            ):
                self.assertEqual(
                    rows[sid]["category"], "suspected_interrupted", rows[sid]
                )
                self.assertEqual(
                    rows[sid]["reason"], "lock_free_nonterminal_state", rows[sid]
                )
            self.assertEqual(rows["sess_idle"]["category"], "indeterminate")
            self.assertEqual(
                rows["sess_idle"]["reason"],
                "nonterminal_without_running_evidence",
            )
            self.assertEqual(report["summary"]["active_local"], 0)
            self.assertEqual(report["summary"]["locked_by_other_process"], 0)
            self.assertEqual(report["summary"]["suspected_interrupted"], 4)
            self.assertEqual(report["summary"]["indeterminate"], 2)
            self.assertEqual(report["summary"]["matched"], 6)
            self.assertEqual(report["summary"]["returned"], 6)
            self.assertEqual(report["counts"]["history_entries"], len(entries))
            self.assertEqual(report["counts"]["skipped_terminal"], 1)
            self.assertEqual(
                report["counts"]["skipped_unauthorized"],
                2 + (1 if created_link else 0),
            )
            serialized = json.dumps(report, ensure_ascii=False)
            for hidden in (
                "sess_done",
                "sess_outside",
                "sess_missing",
                "sess_symlink",
                str(self.outside),
            ):
                self.assertNotIn(hidden, serialized)

            limited, limited_err = call_recovery(client, limit=2)
            self.assertFalse(limited_err, limited)
            self.assertEqual(len(limited["sessions"]), 2)
            self.assertEqual(
                [row["session_id"] for row in limited["sessions"]],
                expected_ids[:2],
            )
            self.assertEqual(limited["total_matched"], 6)
            self.assertEqual(limited["returned"], 2)
            self.assertEqual(limited["summary"]["matched"], 6)
            self.assertEqual(limited["summary"]["returned"], 2)
            self.assertEqual(limited["summary"]["suspected_interrupted"], 4)
            self.assertEqual(limited["summary"]["indeterminate"], 2)

            one, one_err = call_recovery(
                client, session_id="sess_local_input", limit=10
            )
            self.assertFalse(one_err, one)
            self.assertEqual(len(one["sessions"]), 1)
            self.assertEqual(one["sessions"][0]["last_state"], "needs_input")
            self.assertEqual(
                one["sessions"][0]["category"], "suspected_interrupted"
            )
            self.assertEqual(one["total_matched"], 1)
            self.assertIn("问答", one["sessions"][0]["suggestion"])

            done, done_err = call_recovery(client, session_id="sess_done")
            self.assertFalse(done_err, done)
            self.assertEqual(done["sessions"], [])
            self.assertEqual(done["total_matched"], 0)
            self.assertEqual(done["counts"]["skipped_terminal"], 1)

            secret, secret_err = call_recovery(client, session_id="sess_outside")
            self.assertFalse(secret_err, secret)
            self.assertEqual(secret["sessions"], [])
            self.assertEqual(secret["total_matched"], 0)
            secret_serialized = json.dumps(secret, ensure_ascii=False)
            self.assertNotIn("sess_outside", secret_serialized)
            self.assertNotIn(str(self.outside), secret_serialized)

            after = snapshot_tree(self.history)
            self.assertEqual(after, before)
            health, health_err = client.call_tool("cb_health", {"probe": False})
            self.assertFalse(health_err, health)
            self.assertEqual(health["active_sessions"], 0)
            self.assertEqual(health["active_runs"], 0)
            self.assertEqual(client.elicitation_requests, [])
        finally:
            client.close()

    def test_needs_input_active_local_then_restart_reports_interrupted(self) -> None:
        client_a = McpClient(self.env)
        try:
            client_a.initialize()
            sent, err = client_a.call_tool(
                "cb_send",
                {
                    "task": "[question] QUESTION_SECRET_CANARY",
                    "interactive": True,
                },
            )
            self.assertFalse(err, sent)
            sid = sent["session_id"]
            entry = wait_history_entry(self.history, sid, "needs_input")
            self.assertEqual(entry["last_state"], "needs_input")
            self.assertEqual(
                set(entry),
                {"session_id", "cwd", "model", "effort", "last_state"},
            )
            raw = (self.history / "sessions.json").read_text(encoding="utf-8")
            self.assertNotIn("QUESTION_SECRET_CANARY", raw)

            before = snapshot_tree(self.history)
            report, report_err = call_recovery(client_a, session_id=sid)
            self.assertFalse(report_err, report)
            self.assertEqual(len(report["sessions"]), 1)
            row = report["sessions"][0]
            self.assertEqual(row["last_state"], "needs_input")
            self.assertEqual(row["category"], "active_local")
            self.assertEqual(row["category_label"], "本进程活跃")
            self.assertEqual(row["reason"], "local_active")
            self.assertIn("问答", row["suggestion"])
            self.assertIn("cb_send", row["suggestion"])
            self.assertEqual(report["summary"]["active_local"], 1)
            self.assertEqual(snapshot_tree(self.history), before)
            self.assertEqual(client_a.elicitation_requests, [])

            status, status_err = client_a.call_tool(
                "cb_status", {"session_id": sid}
            )
            self.assertFalse(status_err, status)
            self.assertEqual(status["run"]["state"], "needs_input")
            hard_kill_client(client_a)
        finally:
            try:
                client_a.close()
            except Exception:
                pass

        self.assertEqual(
            wait_history_entry(self.history, sid, "needs_input")["last_state"],
            "needs_input",
        )
        client_b = McpClient(self.env)
        try:
            client_b.initialize()
            before = snapshot_tree(self.history)
            report, report_err = call_recovery(client_b, session_id=sid)
            self.assertFalse(report_err, report)
            row = report["sessions"][0]
            self.assertEqual(row["session_id"], sid)
            self.assertEqual(row["last_state"], "needs_input")
            self.assertEqual(row["category"], "suspected_interrupted")
            self.assertEqual(row["reason"], "lock_free_nonterminal_state")
            self.assertIn("问答", row["suggestion"])
            self.assertEqual(report["summary"]["suspected_interrupted"], 1)
            self.assertEqual(snapshot_tree(self.history), before)
            health, health_err = client_b.call_tool("cb_health", {"probe": False})
            self.assertFalse(health_err, health)
            self.assertEqual(health["active_sessions"], 0)
            self.assertEqual(health["active_runs"], 0)
            self.assertEqual(client_b.elicitation_requests, [])
        finally:
            client_b.close()


if __name__ == "__main__":
    unittest.main()
