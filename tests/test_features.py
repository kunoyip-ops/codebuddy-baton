"""Offline tests for checks, team mode, structured Q&A and interrupt mode.

Uses only the local mock ACP backend and the test-only fake dialog server;
never invokes a real CLI, touches external configuration or uses the network.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for entry in (str(ROOT), str(TESTS_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from cb_baton.config import load_config  # noqa: E402
from cb_baton import hybrid, interactive  # noqa: E402
from test_mcp_mock import McpClient, process_alive  # noqa: E402

CHECK_PY = "python -m unittest discover -s tests"
CHECK_PY3 = "python3 -m unittest discover -s tests"
FAKE_DIALOG_SERVER = str(TESTS_DIR / "fake_dialog_server.py")


def write_project_test(
    project: Path,
    *,
    passing: bool = True,
    marker: str | None = None,
    pid_file: str | None = None,
    sleep_s: float = 0.0,
) -> None:
    tests_dir = project / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        "import os, time, unittest",
        "from pathlib import Path",
        "",
        "class ProbeTest(unittest.TestCase):",
        "    def test_probe(self):",
    ]
    if marker:
        lines.append(f"        Path({marker!r}).write_text('executed', encoding='utf-8')")
    if pid_file:
        lines.append(f"        Path({pid_file!r}).write_text(str(os.getpid()), encoding='utf-8')")
    if sleep_s:
        lines.append(f"        time.sleep({sleep_s})")
    if passing:
        lines.append("        self.assertTrue(True)")
    else:
        lines.append("        self.fail('intentional check failure')")
    (tests_dir / "test_probe.py").write_text("\n".join(lines) + "\n", encoding="utf-8")


def wait_for(predicate: Any, timeout: float = 5.0, interval: float = 0.02) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("condition did not become true before timeout")


def dialog_client(
    control_dir: Path,
    *,
    approval: str = "native",
    mode: str = "allow",
    timeout: str = "5",
    extra_env: dict[str, str] | None = None,
) -> tuple[McpClient, dict[str, Path]]:
    files = {
        "capture": control_dir / "capture.jsonl",
        "count": control_dir / "count.txt",
        "release": control_dir / "release.txt",
        "marker": control_dir / "marker.txt",
    }
    env = {
        "CB_BATON_APPROVAL": approval,
        "CB_BATON_APPROVAL_TIMEOUT_S": timeout,
        "CB_TEST_DIALOG_MODE": mode,
        "CB_TEST_DIALOG_CAPTURE": str(files["capture"]),
        "CB_TEST_DIALOG_COUNT": str(files["count"]),
        "CB_TEST_DIALOG_RELEASE": str(files["release"]),
        "CB_TEST_DIALOG_MARKER": str(files["marker"]),
    }
    if extra_env:
        env.update(extra_env)
    client = McpClient(env, server_cmd=[sys.executable, FAKE_DIALOG_SERVER])
    return client, files


def dialog_captures(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


class FeatureConfigAndParserTests(unittest.TestCase):
    def _env(self, root: str, **extra: str) -> dict[str, str]:
        env = {"CB_BATON_BACKEND": "mock", "CB_BATON_ROOTS": root}
        env.update(extra)
        return env

    def test_team_spawn_flags_and_base_arg_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config(self._env(tmp))
            argv, _ = cfg.spawn_command("/state")
            self.assertNotIn("--swarm", argv)
            self.assertNotIn("--subagent-permission-mode", argv)
            team_argv, _ = cfg.spawn_command("/state", team=True)
            self.assertIn("--swarm", team_argv)
            self.assertEqual(
                team_argv[team_argv.index("--swarm") :],
                ["--swarm", "--subagent-permission-mode", "default"],
            )
            for bad_args, fragment in (
                (["--acp", "--swarm"], "--swarm"),
                (
                    ["--acp", "--subagent-permission-mode", "default"],
                    "--subagent-permission-mode",
                ),
            ):
                bad = load_config(
                    self._env(tmp, CB_BATON_CLI_ARGS_JSON=json.dumps(bad_args))
                )
                self.assertIsNone(bad.backend)
                self.assertTrue(bad.errors)
                self.assertIn(fragment, " ".join(bad.errors))

    def test_interactive_parser_is_strict_and_bounded(self) -> None:
        question, cleaned = interactive.parse_question_block(
            "prose\n```baton-question\n"
            '{"question":"选哪个？","options":[{"id":"a","label":"A"}],"allow_free_text":true}'
            "\n```\n"
        )
        assert question is not None
        self.assertEqual(question["question"], "选哪个？")
        self.assertEqual(cleaned, "prose")
        self.assertIsNone(interactive.parse_question_block("plain text")[0])
        with self.assertRaises(interactive.QuestionError):
            interactive.parse_question_block(
                '```baton-question\n{"question":"x","extra":1}\n```'
            )
        with self.assertRaises(interactive.QuestionError):
            interactive.parse_question_block(
                '```baton-question\n{"question":"' + "x" * 2500 + '","options":[]}\n```'
            )
        resolved = interactive.resolve_answer(question, option="a")
        self.assertEqual(resolved["kind"], "option")
        self.assertEqual(resolved["option_id"], "a")
        with self.assertRaises(interactive.QuestionError):
            interactive.resolve_answer(
                {
                    "question": "q",
                    "options": [{"id": "a", "label": "A"}],
                    "allow_free_text": False,
                },
                text="free",
            )

    def test_approval_channel_config_default_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            default = load_config(self._env(tmp))
            self.assertEqual(default.approval_channel, "auto")
            client_cfg = load_config(
                self._env(tmp, CB_BATON_APPROVAL_CHANNEL="client")
            )
            self.assertEqual(client_cfg.approval_channel, "client")
            self.assertTrue(client_cfg.ready_for_send)
            bad = load_config(self._env(tmp, CB_BATON_APPROVAL_CHANNEL="native"))
            self.assertEqual(bad.approval_channel, "invalid")
            self.assertIsNone(bad.backend)
            self.assertTrue(any("CB_BATON_APPROVAL_CHANNEL" in item for item in bad.errors))


class TeamModeTests(unittest.TestCase):
    def test_team_request_reported_not_guaranteed_and_mode_not_mixed(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            team_run, err = client.call_tool(
                "cb_dispatch",
                {"task": "[team] first", "team": True, "wait_timeout_s": 5},
            )
            self.assertFalse(err, team_run)
            self.assertEqual(team_run["state"], "completed")
            self.assertEqual(
                team_run["final_text"],
                "TEAM=on;SUBAGENT_PERMISSION_MODE=default;TURN=1",
            )
            self.assertTrue(team_run["team"])
            self.assertTrue(team_run["team_requested"])
            self.assertIs(team_run["team_guaranteed"], False)
            self.assertIn("不保证", team_run["team_note"])

            continued, err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "[team] second",
                    "session_id": team_run["session_id"],
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(err, continued)
            self.assertEqual(
                continued["final_text"],
                "TEAM=on;SUBAGENT_PERMISSION_MODE=default;TURN=2",
            )
            self.assertTrue(continued["team"])

            bad, bad_err = client.call_tool(
                "cb_send",
                {
                    "task": "mix",
                    "session_id": team_run["session_id"],
                    "team": False,
                },
            )
            self.assertTrue(bad_err, bad)
            self.assertEqual(bad["error"]["code"], "session_team_mismatch")

            normal, err = client.call_tool(
                "cb_dispatch",
                {"task": "[team] normal", "wait_timeout_s": 5},
            )
            self.assertFalse(err, normal)
            self.assertEqual(
                normal["final_text"],
                "TEAM=off;SUBAGENT_PERMISSION_MODE=none;TURN=1",
            )
            self.assertFalse(normal["team"])
            self.assertFalse(normal["team_requested"])
            self.assertIs(normal["team_guaranteed"], False)

            bad2, bad2_err = client.call_tool(
                "cb_send",
                {
                    "task": "mix",
                    "session_id": normal["session_id"],
                    "team": True,
                },
            )
            self.assertTrue(bad2_err, bad2)
            self.assertEqual(bad2["error"]["code"], "session_team_mismatch")

            invalid, invalid_err = client.call_tool(
                "cb_send", {"task": "x", "team": "yes"}
            )
            self.assertTrue(invalid_err, invalid)
            self.assertEqual(invalid["error"]["code"], "invalid_params")
        finally:
            client.close()


class InteractiveQuestionTests(unittest.TestCase):
    def test_opt_in_needs_input_answer_same_session(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            off, err = client.call_tool(
                "cb_dispatch",
                {"task": "[question] hello", "wait_timeout_s": 5},
            )
            self.assertFalse(err, off)
            self.assertEqual(off["state"], "completed")
            self.assertIn("baton-question", off["final_text"])
            self.assertNotIn("question", off)

            run, err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "[question] hello",
                    "interactive": True,
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(err, run)
            self.assertEqual(run["state"], "needs_input")
            self.assertEqual(run["needs_input"], "answer")
            self.assertFalse(run["wait_timed_out"])
            question = run["question"]
            self.assertEqual(question["question"], "请选择方案？")
            self.assertEqual([item["id"] for item in question["options"]], ["a", "b"])
            self.assertTrue(question["allow_free_text"])
            self.assertEqual(question["round"], 1)
            self.assertTrue(question["id"].startswith("q_"))
            self.assertNotIn("baton-question", run["final_text"])

            status, _ = client.call_tool("cb_status", {"run_id": run["run_id"]})
            self.assertEqual(status["state"], "needs_input")
            self.assertEqual(status["question"]["id"], question["id"])
            waited, _ = client.call_tool(
                "cb_wait", {"run_id": run["run_id"], "timeout_s": 1}
            )
            self.assertFalse(waited["timed_out"])
            self.assertEqual(waited["ended"][0]["state"], "needs_input")
            self.assertEqual(waited["ended"][0]["question"]["id"], question["id"])

            mismatch, mismatch_err = client.call_tool(
                "cb_answer",
                {
                    "run_id": run["run_id"],
                    "question_id": "q_stale",
                    "option": "a",
                },
            )
            self.assertTrue(mismatch_err, mismatch)
            self.assertEqual(mismatch["error"]["code"], "question_mismatch")

            answered, ans_err = client.call_tool(
                "cb_answer", {"run_id": run["run_id"], "option": "a"}
            )
            self.assertFalse(ans_err, answered)
            self.assertEqual(answered["state"], "running")
            self.assertTrue(answered["continued"])
            self.assertEqual(answered["question_id"], question["id"])
            self.assertEqual(answered["session_id"], run["session_id"])

            final, _ = client.call_tool(
                "cb_wait", {"run_id": run["run_id"], "timeout_s": 5}
            )
            self.assertFalse(final["timed_out"])
            ended = final["ended"][0]
            self.assertEqual(ended["state"], "completed")
            self.assertEqual(ended["session_id"], run["session_id"])
            self.assertIn("方案 A", ended["final_text"])
            self.assertIn("turn=2", ended["final_text"])
            self.assertEqual(
                ended["final_text"].count("[CodeBuddy Baton 交互式问答约定]"), 1
            )

            duplicate, dup_err = client.call_tool(
                "cb_answer", {"run_id": run["run_id"], "option": "a"}
            )
            self.assertTrue(dup_err, duplicate)
            self.assertEqual(duplicate["error"]["code"], "no_pending_question")

            free, err = client.call_tool(
                "cb_dispatch",
                {"task": "[question] free", "interactive": True, "wait_timeout_s": 5},
            )
            self.assertFalse(err, free)
            answered_text, err = client.call_tool(
                "cb_answer",
                {"session_id": free["session_id"], "text": "采用自定义文字"},
            )
            self.assertFalse(err, answered_text)
            done, _ = client.call_tool(
                "cb_wait", {"run_id": free["run_id"], "timeout_s": 5}
            )
            self.assertEqual(done["ended"][0]["state"], "completed")
            self.assertIn("采用自定义文字", done["ended"][0]["final_text"])

            strict, err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "[question-no-free] pick",
                    "interactive": True,
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(err, strict)
            self.assertEqual(strict["state"], "needs_input")
            bad_text, bad_text_err = client.call_tool(
                "cb_answer",
                {"run_id": strict["run_id"], "text": "不允许的文字"},
            )
            self.assertTrue(bad_text_err, bad_text)
            self.assertEqual(bad_text["error"]["code"], "free_text_not_allowed")
            ok_label, ok_err = client.call_tool(
                "cb_answer", {"run_id": strict["run_id"], "option": "方案 A"}
            )
            self.assertFalse(ok_err, ok_label)
            done_strict, _ = client.call_tool(
                "cb_wait", {"run_id": strict["run_id"], "timeout_s": 5}
            )
            self.assertEqual(done_strict["ended"][0]["state"], "completed")
        finally:
            client.close()

    def test_question_limits_invalid_output_cancel_and_no_stale_answer(self) -> None:
        client = McpClient({"CB_BATON_MAX_INTERACTIVE_ROUNDS": "2"})
        try:
            client.initialize()
            loop, err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "[question-loop] loop",
                    "interactive": True,
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(err, loop)
            self.assertEqual(loop["state"], "needs_input")
            self.assertEqual(loop["question"]["round"], 1)
            client.call_tool("cb_answer", {"run_id": loop["run_id"], "option": "yes"})
            second, _ = client.call_tool(
                "cb_wait", {"run_id": loop["run_id"], "timeout_s": 5}
            )
            second_run = second["ended"][0]
            self.assertEqual(second_run["state"], "needs_input")
            self.assertEqual(second_run["question"]["round"], 2)
            client.call_tool("cb_answer", {"run_id": loop["run_id"], "option": "yes"})
            limited, _ = client.call_tool(
                "cb_wait", {"run_id": loop["run_id"], "timeout_s": 5}
            )
            ended = limited["ended"][0]
            self.assertEqual(ended["state"], "failed")
            self.assertEqual(ended["error"]["code"], "interactive_round_limit")
            self.assertNotIn("question", ended)

            for marker, code in (
                ("[question-invalid] bad", "invalid_question"),
                ("[question-oversize] big", "question_too_large"),
                ("[question-multi] two", "invalid_question"),
            ):
                bad, err = client.call_tool(
                    "cb_dispatch",
                    {"task": marker, "interactive": True, "wait_timeout_s": 5},
                )
                self.assertFalse(err, bad)
                self.assertEqual(bad["state"], "failed")
                self.assertEqual(bad["error"]["code"], code)

            pending, _ = client.call_tool(
                "cb_dispatch",
                {"task": "[question] cancel", "interactive": True, "wait_timeout_s": 5},
            )
            self.assertEqual(pending["state"], "needs_input")
            cancelled, cancel_err = client.call_tool(
                "cb_cancel", {"run_id": pending["run_id"]}
            )
            self.assertFalse(cancel_err, cancelled)
            self.assertEqual(cancelled["state"], "cancelled")
            stale, stale_err = client.call_tool(
                "cb_answer", {"run_id": pending["run_id"], "option": "a"}
            )
            self.assertTrue(stale_err, stale)
            self.assertEqual(stale["error"]["code"], "no_pending_question")
            after, _ = client.call_tool(
                "cb_status", {"run_id": pending["run_id"]}
            )
            self.assertEqual(after["state"], "cancelled")
            self.assertNotIn("question", after)
        finally:
            client.close()

    def test_answer_never_substitutes_for_native_permission(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-feature-") as control:
            client, files = dialog_client(Path(control), approval="native", mode="gate")
            try:
                client.initialize()
                run, err = client.call_tool(
                    "cb_send", {"task": "[permission] needs human"}
                )
                self.assertFalse(err, run)
                wait_for(
                    lambda: client.call_tool(
                        "cb_status", {"run_id": run["run_id"]}
                    )[0]["state"]
                    == "waiting_approval"
                )
                bad, bad_err = client.call_tool(
                    "cb_answer",
                    {"session_id": run["session_id"], "answer": "allow-once"},
                )
                self.assertTrue(bad_err, bad)
                self.assertEqual(bad["error"]["code"], "no_pending_question")
                status, _ = client.call_tool(
                    "cb_status", {"run_id": run["run_id"]}
                )
                self.assertEqual(status["state"], "waiting_approval")
                self.assertIn("pending_approval", status)
                files["release"].write_text("deny", encoding="utf-8")
                done, _ = client.call_tool(
                    "cb_wait", {"run_id": run["run_id"], "timeout_s": 5}
                )
                self.assertEqual(done["ended"][0]["state"], "failed")
                self.assertEqual(done["ended"][0]["error"]["code"], "approval_required")
                self.assertEqual(len(dialog_captures(files["capture"])), 1)
            finally:
                client.close()

    def test_protocol_reaches_all_interactive_prompts_without_history_pollution(self) -> None:
        client = McpClient(
            {"CB_BATON_CANCEL_GRACE_S": "2", "CB_BATON_KILL_GRACE_S": "0.2"}
        )
        header = "[CodeBuddy Baton 交互式问答约定]"
        try:
            client.initialize()

            # Non-interactive prompts remain byte-for-byte unwrapped.
            plain, err = client.call_tool(
                "cb_dispatch",
                {"task": "plain noninteractive", "wait_timeout_s": 5},
            )
            self.assertFalse(err, plain)
            self.assertEqual(
                plain["final_text"], "MOCK_OK(turn=1): plain noninteractive"
            )
            self.assertNotIn(header, plain["final_text"])

            # Initial interactive task: actual ACP prompt has the contract once,
            # and its format example must not be misread as a question.
            initial, err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "[echo-prompt] initial questionless",
                    "interactive": True,
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(err, initial)
            self.assertEqual(initial["state"], "completed")
            text = initial["final_text"]
            self.assertIn("RECEIVED_PROMPT_BEGIN", text)
            self.assertEqual(text.count(header), 1)
            self.assertEqual(text.count("[echo-prompt] initial questionless"), 1)
            self.assertIn("baton-question", text)
            self.assertIn("allow_free_text", text)
            session, _ = client.call_tool(
                "cb_read_session",
                {"session_id": initial["session_id"], "last": 10},
            )
            user_texts = [
                item["text"]
                for item in session["messages"]
                if item["role"] == "user"
            ]
            self.assertEqual(user_texts, ["[echo-prompt] initial questionless"])
            self.assertTrue(
                all(header not in text for text in user_texts)
            )

            # Queued interactive follow-up is wrapped once at send time and
            # records only the original user text.
            slow, _ = client.call_tool(
                "cb_send", {"task": "[slow:0.4] queue owner"}
            )
            queued, qerr = client.call_tool(
                "cb_send",
                {
                    "task": "[echo-prompt] queued questionless",
                    "session_id": slow["session_id"],
                    "mode": "followup",
                    "interactive": True,
                },
            )
            self.assertFalse(qerr, queued)
            self.assertTrue(queued["queued"])
            client.call_tool(
                "cb_wait", {"run_id": slow["run_id"], "timeout_s": 5}
            )
            queued_done, _ = client.call_tool(
                "cb_wait", {"run_id": queued["run_id"], "timeout_s": 5}
            )
            queued_run = queued_done["ended"][0]
            self.assertEqual(queued_run["state"], "completed")
            qtext = queued_run["final_text"]
            self.assertIn("RECEIVED_PROMPT_BEGIN", qtext)
            self.assertEqual(qtext.count(header), 1)
            self.assertEqual(qtext.count("[echo-prompt] queued questionless"), 1)
            qsession, _ = client.call_tool(
                "cb_read_session",
                {"session_id": slow["session_id"], "last": 10},
            )
            quser = [
                item["text"]
                for item in qsession["messages"]
                if item["role"] == "user"
            ]
            self.assertIn("[echo-prompt] queued questionless", quser)
            self.assertEqual(
                [text for text in quser if header in text], []
            )

            # Interrupt replacement task with interactive=true gets the same
            # protocol after the cancellation-confirmation cooldown.
            old, _ = client.call_tool("cb_send", {"task": "[slow:5] interrupt old"})
            wait_for(
                lambda: "slow-working"
                in (
                    client.call_tool(
                        "cb_status", {"run_id": old["run_id"]}
                    )[0].get("progress_text")
                    or ""
                )
            )
            replacement, rerr = client.call_tool(
                "cb_send",
                {
                    "task": "[echo-prompt] interrupt questionless",
                    "session_id": old["session_id"],
                    "mode": "interrupt",
                    "interactive": True,
                },
            )
            self.assertFalse(rerr, replacement)
            client.call_tool(
                "cb_wait", {"run_id": old["run_id"], "timeout_s": 5}
            )
            repaired, _ = client.call_tool(
                "cb_wait", {"run_id": replacement["run_id"], "timeout_s": 5}
            )
            repaired_run = repaired["ended"][0]
            self.assertEqual(repaired_run["state"], "completed")
            rtext = repaired_run["final_text"]
            self.assertEqual(rtext.count(header), 1)
            self.assertEqual(
                rtext.count("[echo-prompt] interrupt questionless"), 1
            )
            rsession, _ = client.call_tool(
                "cb_read_session",
                {"session_id": old["session_id"], "last": 10},
            )
            ruser = [
                item["text"]
                for item in rsession["messages"]
                if item["role"] == "user"
            ]
            self.assertIn("[echo-prompt] interrupt questionless", ruser)
            self.assertTrue(all(header not in text for text in ruser))

            # Answer continuation carries the protocol too, exactly once.
            asked, aerr = client.call_tool(
                "cb_dispatch",
                {
                    "task": "[question] answer protocol",
                    "interactive": True,
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(aerr, asked)
            self.assertEqual(asked["state"], "needs_input")
            client.call_tool(
                "cb_answer", {"run_id": asked["run_id"], "option": "a"}
            )
            answered, _ = client.call_tool(
                "cb_wait", {"run_id": asked["run_id"], "timeout_s": 5}
            )
            answer_run = answered["ended"][0]
            self.assertEqual(answer_run["state"], "completed")
            atext = answer_run["final_text"]
            self.assertEqual(atext.count(header), 1)
            self.assertIn("用户回答: 方案 A (id=a)", atext)
            asession, _ = client.call_tool(
                "cb_read_session",
                {"session_id": asked["session_id"], "last": 10},
            )
            auser = [
                item["text"]
                for item in asession["messages"]
                if item["role"] == "user"
            ]
            self.assertEqual(
                auser,
                ["[question] answer protocol", "[回答] 方案 A (id=a)"],
            )
        finally:
            client.close()


class InterruptModeTests(unittest.TestCase):
    def _slow_ready(self, client: McpClient, run_id: str, needle: str = "") -> None:
        def ready() -> bool:
            payload, _ = client.call_tool("cb_status", {"run_id": run_id})
            if needle:
                return needle in (payload.get("progress_text") or "")
            return payload.get("state") == "running"

        wait_for(ready)

    def test_steer_still_unsupported_and_interrupt_positive_no_rollback(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            bad, err = client.call_tool("cb_send", {"task": "x", "mode": "steer"})
            self.assertTrue(err, bad)
            self.assertEqual(bad["error"]["code"], "steer_unsupported")
            self.assertIn("interrupt", bad["error"]["message"])
            missing, err = client.call_tool(
                "cb_send", {"task": "x", "mode": "interrupt"}
            )
            self.assertTrue(err, missing)
            self.assertEqual(missing["error"]["code"], "invalid_params")

            old, err = client.call_tool(
                "cb_send",
                {"task": "[interrupt-side-effect:keep.txt] old task"},
            )
            self.assertFalse(err, old)
            wait_for(lambda: (client.project / "keep.txt").exists())
            new, err = client.call_tool(
                "cb_send",
                {
                    "task": "new task after interrupt",
                    "session_id": old["session_id"],
                    "mode": "interrupt",
                },
            )
            self.assertFalse(err, new)
            self.assertEqual(new["state"], "pending_interrupt")
            self.assertEqual(new["mode"], "interrupt")
            self.assertTrue(new["interrupt_requested"])
            self.assertEqual(new["interrupt_of"], old["run_id"])
            self.assertEqual(new["session_id"], old["session_id"])

            old_done, _ = client.call_tool(
                "cb_wait", {"run_id": old["run_id"], "timeout_s": 5}
            )
            old_run = old_done["ended"][0]
            self.assertEqual(old_run["state"], "cancelled")
            self.assertEqual(old_run["stop_reason"], "cancelled")
            new_done, _ = client.call_tool(
                "cb_wait", {"run_id": new["run_id"], "timeout_s": 5}
            )
            new_run = new_done["ended"][0]
            self.assertEqual(new_run["state"], "completed")
            self.assertEqual(
                new_run["final_text"], "MOCK_OK(turn=2): new task after interrupt"
            )
            self.assertNotIn("old task", new_run["final_text"])
            self.assertEqual(
                (client.project / "keep.txt").read_text(encoding="utf-8"),
                "side-effect\n",
            )

            idle, idle_err = client.call_tool(
                "cb_send",
                {
                    "task": "idle interrupt",
                    "session_id": old["session_id"],
                    "mode": "interrupt",
                },
            )
            self.assertTrue(idle_err, idle)
            self.assertEqual(idle["error"]["code"], "interrupt_unavailable")
        finally:
            client.close()

    def test_interrupt_normal_completion_timeout_closed_and_race_never_send(self) -> None:
        client = McpClient(
            {"CB_BATON_CANCEL_GRACE_S": "2", "CB_BATON_KILL_GRACE_S": "0.2"}
        )
        try:
            client.initialize()
            normal, _ = client.call_tool(
                "cb_send", {"task": "[interrupt-normal:0.6] normal"}
            )
            self._slow_ready(client, normal["run_id"])
            pending, err = client.call_tool(
                "cb_send",
                {
                    "task": "must not send normal",
                    "session_id": normal["session_id"],
                    "mode": "interrupt",
                },
            )
            self.assertFalse(err, pending)
            refused, _ = client.call_tool(
                "cb_wait", {"run_id": pending["run_id"], "timeout_s": 5}
            )
            refused_run = refused["ended"][0]
            self.assertEqual(refused_run["state"], "failed")
            self.assertEqual(refused_run["error"]["code"], "interrupt_not_confirmed")
            self.assertNotIn("must not send normal", refused_run.get("final_text", ""))
            normal_done, _ = client.call_tool(
                "cb_wait", {"run_id": normal["run_id"], "timeout_s": 5}
            )
            self.assertEqual(normal_done["ended"][0]["state"], "completed")
            self.assertEqual(
                normal_done["ended"][0]["final_text"], "interrupt-normal-done"
            )

            closed, _ = client.call_tool(
                "cb_send", {"task": "[interrupt-die-on-cancel] die"}
            )
            self._slow_ready(client, closed["run_id"], "interrupt-waiting")
            pending_closed, err = client.call_tool(
                "cb_send",
                {
                    "task": "must not send closed",
                    "session_id": closed["session_id"],
                    "mode": "interrupt",
                },
            )
            self.assertFalse(err, pending_closed)
            closed_done, _ = client.call_tool(
                "cb_wait", {"run_id": pending_closed["run_id"], "timeout_s": 5}
            )
            closed_failed = closed_done["ended"][0]
            self.assertEqual(closed_failed["state"], "failed")
            self.assertEqual(
                closed_failed["error"]["code"], "interrupt_not_confirmed"
            )

            raced, _ = client.call_tool(
                "cb_send", {"task": "[interrupt-cancel-delay:0.3] race"}
            )
            self._slow_ready(client, raced["run_id"])
            pending_race, err = client.call_tool(
                "cb_send",
                {
                    "task": "must not send race",
                    "session_id": raced["session_id"],
                    "mode": "interrupt",
                },
            )
            self.assertFalse(err, pending_race)
            cancelled, cancel_err = client.call_tool(
                "cb_cancel", {"run_id": raced["run_id"]}
            )
            self.assertFalse(cancel_err, cancelled)
            self.assertEqual(cancelled["state"], "cancelled")
            race_done, _ = client.call_tool(
                "cb_wait", {"run_id": pending_race["run_id"], "timeout_s": 5}
            )
            race_run = race_done["ended"][0]
            self.assertEqual(race_run["state"], "failed")
            self.assertEqual(race_run["error"]["code"], "interrupt_not_confirmed")
            self.assertNotIn("must not send race", race_run.get("final_text", ""))
        finally:
            client.close()

        timeout_client = McpClient(
            {"CB_BATON_CANCEL_GRACE_S": "0.25", "CB_BATON_KILL_GRACE_S": "0.15"}
        )
        try:
            timeout_client.initialize()
            hung, _ = timeout_client.call_tool(
                "cb_send", {"task": "[unresponsive] hung"}
            )
            self._slow_ready(timeout_client, hung["run_id"])
            pending_timeout, err = timeout_client.call_tool(
                "cb_send",
                {
                    "task": "must not send timeout",
                    "session_id": hung["session_id"],
                    "mode": "interrupt",
                },
            )
            self.assertFalse(err, pending_timeout)
            timed_out, _ = timeout_client.call_tool(
                "cb_wait", {"run_id": pending_timeout["run_id"], "timeout_s": 5}
            )
            timeout_run = timed_out["ended"][0]
            self.assertEqual(timeout_run["state"], "failed")
            self.assertEqual(timeout_run["error"]["code"], "interrupt_timeout")
            self.assertNotIn("must not send timeout", timeout_run.get("final_text", ""))
        finally:
            timeout_client.close()

    def test_interrupt_rejected_with_approval_question_queue_and_checks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-feature-") as control:
            client, files = dialog_client(Path(control), approval="native", mode="gate")
            try:
                client.initialize()
                waiting, _ = client.call_tool("cb_send", {"task": "[permission] gate"})
                wait_for(
                    lambda: client.call_tool(
                        "cb_status", {"run_id": waiting["run_id"]}
                    )[0]["state"]
                    == "waiting_approval"
                )
                rejected, err = client.call_tool(
                    "cb_send",
                    {
                        "task": "not allowed",
                        "session_id": waiting["session_id"],
                        "mode": "interrupt",
                    },
                )
                self.assertTrue(err, rejected)
                self.assertEqual(rejected["error"]["code"], "interrupt_unavailable")
                status, _ = client.call_tool(
                    "cb_status", {"run_id": waiting["run_id"]}
                )
                self.assertEqual(status["state"], "waiting_approval")
                files["release"].write_text("deny", encoding="utf-8")
                client.call_tool(
                    "cb_wait", {"run_id": waiting["run_id"], "timeout_s": 5}
                )

                question, _ = client.call_tool(
                    "cb_dispatch",
                    {
                        "task": "[question] ask",
                        "interactive": True,
                        "wait_timeout_s": 5,
                    },
                )
                self.assertEqual(question["state"], "needs_input")
                rejected_q, err = client.call_tool(
                    "cb_send",
                    {
                        "task": "not allowed",
                        "session_id": question["session_id"],
                        "mode": "interrupt",
                    },
                )
                self.assertTrue(err, rejected_q)
                self.assertEqual(rejected_q["error"]["code"], "interrupt_unavailable")
                client.call_tool(
                    "cb_answer", {"run_id": question["run_id"], "option": "a"}
                )
                client.call_tool(
                    "cb_wait", {"run_id": question["run_id"], "timeout_s": 5}
                )

                slow, _ = client.call_tool("cb_send", {"task": "[slow:1] busy"})
                self._slow_ready(client, slow["run_id"])
                queued, qerr = client.call_tool(
                    "cb_send",
                    {
                        "task": "queued",
                        "session_id": slow["session_id"],
                        "mode": "followup",
                    },
                )
                self.assertFalse(qerr, queued)
                rejected_q2, err = client.call_tool(
                    "cb_send",
                    {
                        "task": "not allowed queue",
                        "session_id": slow["session_id"],
                        "mode": "interrupt",
                    },
                )
                self.assertTrue(err, rejected_q2)
                self.assertEqual(rejected_q2["error"]["code"], "interrupt_unavailable")
                client.call_tool("cb_cancel", {"run_id": slow["run_id"]})
            finally:
                client.close()

        with tempfile.TemporaryDirectory(prefix="cb-baton-feature-") as control:
            checks_client, files = dialog_client(
                Path(control), approval="native", mode="allow"
            )
            try:
                checks_client.initialize()
                pid_path = checks_client.project / "check.pid"
                write_project_test(
                    checks_client.project,
                    pid_file=str(pid_path),
                    sleep_s=30.0,
                )
                running, err = checks_client.call_tool(
                    "cb_send",
                    {
                        "task": "[slow:0.1] work then checks",
                        "checks": [CHECK_PY],
                    },
                )
                self.assertFalse(err, running)
                wait_for(lambda: pid_path.exists())
                wait_for(
                    lambda: checks_client.call_tool(
                        "cb_status", {"run_id": running["run_id"]}
                    )[0]["state"]
                    == "running_checks"
                )
                rejected_checks, err = checks_client.call_tool(
                    "cb_send",
                    {
                        "task": "not allowed checks",
                        "session_id": running["session_id"],
                        "mode": "interrupt",
                    },
                )
                self.assertTrue(err, rejected_checks)
                self.assertEqual(
                    rejected_checks["error"]["code"], "interrupt_unavailable"
                )
                pid = int(pid_path.read_text(encoding="utf-8").strip())
                cancelled, cancel_err = checks_client.call_tool(
                    "cb_cancel", {"run_id": running["run_id"]}
                )
                self.assertFalse(cancel_err, cancelled)
                self.assertEqual(cancelled["state"], "cancelled")
                wait_for(lambda: not process_alive(pid), timeout=5)
            finally:
                checks_client.close()

    def test_interrupt_cooldown_is_two_seconds_responsive_and_cancel_safe(self) -> None:
        client = McpClient(
            {"CB_BATON_CANCEL_GRACE_S": "2", "CB_BATON_KILL_GRACE_S": "0.2"}
        )
        try:
            client.initialize()
            old, err = client.call_tool("cb_send", {"task": "[slow:5] cooldown old"})
            self.assertFalse(err, old)
            self._slow_ready(client, old["run_id"], "slow-working")
            new, err = client.call_tool(
                "cb_send",
                {
                    "task": "cooldown new",
                    "session_id": old["session_id"],
                    "mode": "interrupt",
                },
            )
            self.assertFalse(err, new)
            old_done, _ = client.call_tool(
                "cb_wait", {"run_id": old["run_id"], "timeout_s": 5}
            )
            self.assertEqual(old_done["ended"][0]["state"], "cancelled")
            started = time.monotonic()

            # During cooldown the server stays responsive, the session stays
            # busy, and the replacement message is not sent yet.
            status, _ = client.call_tool("cb_status", {"run_id": new["run_id"]})
            self.assertEqual(status["state"], "pending_interrupt")
            self.assertTrue(status["cooldown"])
            self.assertGreater(status["cooldown_remaining_ms"], 0)
            early, early_err = client.call_tool(
                "cb_wait", {"run_id": new["run_id"], "timeout_s": 0.2}
            )
            self.assertFalse(early_err, early)
            self.assertTrue(early["timed_out"])
            self.assertEqual(early["still_running"][0]["state"], "pending_interrupt")
            busy, busy_err = client.call_tool(
                "cb_send",
                {
                    "task": "while cooling",
                    "session_id": old["session_id"],
                },
            )
            self.assertTrue(busy_err, busy)
            self.assertEqual(busy["error"]["code"], "session_busy")

            finished, _ = client.call_tool(
                "cb_wait", {"run_id": new["run_id"], "timeout_s": 5}
            )
            elapsed = time.monotonic() - started
            self.assertGreaterEqual(elapsed, 1.8)
            self.assertLess(elapsed, 4.5)
            result = finished["ended"][0]
            self.assertEqual(result["state"], "completed")
            self.assertEqual(result["final_text"], "MOCK_OK(turn=2): cooldown new")
        finally:
            client.close()

        client = McpClient()
        try:
            client.initialize()
            old, err = client.call_tool("cb_send", {"task": "[slow:5] cancel old"})
            self.assertFalse(err, old)
            self._slow_ready(client, old["run_id"], "slow-working")
            new, err = client.call_tool(
                "cb_send",
                {
                    "task": "must not send after cancel",
                    "session_id": old["session_id"],
                    "mode": "interrupt",
                },
            )
            self.assertFalse(err, new)
            old_done, _ = client.call_tool(
                "cb_wait", {"run_id": old["run_id"], "timeout_s": 5}
            )
            self.assertEqual(old_done["ended"][0]["state"], "cancelled")
            cancelled, cancel_err = client.call_tool(
                "cb_cancel", {"run_id": new["run_id"]}
            )
            self.assertFalse(cancel_err, cancelled)
            self.assertEqual(cancelled["state"], "cancelled")
            # Wait past the original cooldown deadline; nothing may be sent.
            time.sleep(2.2)
            after, _ = client.call_tool(
                "cb_status", {"run_id": new["run_id"]}
            )
            self.assertEqual(after["state"], "cancelled")
            probe, probe_err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "probe after cancel",
                    "session_id": old["session_id"],
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(probe_err, probe)
            self.assertEqual(probe["final_text"], "MOCK_OK(turn=2): probe after cancel")
        finally:
            client.close()

    def test_interrupt_cooldown_state_change_and_process_loss_never_send(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            old, _ = client.call_tool("cb_send", {"task": "[slow:5] state old"})
            self._slow_ready(client, old["run_id"], "slow-working")
            new, err = client.call_tool(
                "cb_send",
                {
                    "task": "must not send after queue change",
                    "session_id": old["session_id"],
                    "mode": "interrupt",
                },
            )
            self.assertFalse(err, new)
            old_done, _ = client.call_tool(
                "cb_wait", {"run_id": old["run_id"], "timeout_s": 5}
            )
            self.assertEqual(old_done["ended"][0]["state"], "cancelled")
            queued, qerr = client.call_tool(
                "cb_send",
                {
                    "task": "queued during cooldown",
                    "session_id": old["session_id"],
                    "mode": "followup",
                },
            )
            self.assertFalse(qerr, queued)
            self.assertTrue(queued["queued"])
            failed, _ = client.call_tool(
                "cb_wait", {"run_id": new["run_id"], "timeout_s": 5}
            )
            failed_run = failed["ended"][0]
            self.assertEqual(failed_run["state"], "failed")
            self.assertEqual(failed_run["error"]["code"], "interrupt_not_confirmed")
            self.assertNotIn(
                "must not send after queue change", failed_run.get("final_text", "")
            )
            queued_done, _ = client.call_tool(
                "cb_wait", {"run_id": queued["run_id"], "timeout_s": 5}
            )
            self.assertEqual(queued_done["ended"][0]["state"], "cancelled")
            probe, probe_err = client.call_tool(
                "cb_dispatch",
                {
                    "task": "probe state change",
                    "session_id": old["session_id"],
                    "wait_timeout_s": 5,
                },
            )
            self.assertFalse(probe_err, probe)
            self.assertEqual(
                probe["final_text"], "MOCK_OK(turn=2): probe state change"
            )
        finally:
            client.close()

        with tempfile.TemporaryDirectory(prefix="cb-baton-feature-") as control:
            pid_file = Path(control) / "mock.pid"
            client = McpClient({"CB_MOCK_PID_FILE": str(pid_file)})
            try:
                client.initialize()
                old, _ = client.call_tool(
                    "cb_send", {"task": "[slow:5] process old"}
                )
                self._slow_ready(client, old["run_id"], "slow-working")
                wait_for(lambda: pid_file.exists() and pid_file.read_text().strip())
                pid = int(pid_file.read_text(encoding="utf-8").strip())
                new, err = client.call_tool(
                    "cb_send",
                    {
                        "task": "must not send after process loss",
                        "session_id": old["session_id"],
                        "mode": "interrupt",
                    },
                )
                self.assertFalse(err, new)
                old_done, _ = client.call_tool(
                    "cb_wait", {"run_id": old["run_id"], "timeout_s": 5}
                )
                self.assertEqual(old_done["ended"][0]["state"], "cancelled")
                os.kill(pid, 9)
                failed, _ = client.call_tool(
                    "cb_wait", {"run_id": new["run_id"], "timeout_s": 5}
                )
                failed_run = failed["ended"][0]
                self.assertEqual(failed_run["state"], "failed")
                self.assertEqual(
                    failed_run["error"]["code"], "interrupt_not_confirmed"
                )
                self.assertNotIn(
                    "must not send after process loss",
                    failed_run.get("final_text", ""),
                )
            finally:
                client.close()


class ClientApprovalChannelTests(unittest.TestCase):
    def _client(
        self,
        control: Path,
        *,
        timeout: str = "5",
        approval: str = "hybrid",
        dialog_mode: str = "allow",
        extra_env: dict[str, str] | None = None,
    ) -> tuple[McpClient, dict[str, Path]]:
        env = {"CB_BATON_APPROVAL_CHANNEL": "client"}
        if extra_env:
            env.update(extra_env)
        return dialog_client(
            control,
            approval=approval,
            mode=dialog_mode,
            timeout=timeout,
            extra_env=env,
        )

    def test_hybrid_client_safe_docs_auto_and_command_cross_dir_require_form(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(
                Path(control),
                extra_env={
                    "CB_MOCK_PERMISSION_TOOL": "Read",
                    "CB_MOCK_PERMISSION_RAW_INPUT": json.dumps(
                        {"file_path": "{cwd}/safe.md"}
                    ),
                },
            )
            try:
                client.initialize({"elicitation": {"form": {}}})
                (client.project / "safe.md").write_text("docs\n", encoding="utf-8")
                payload, err = client.call_tool(
                    "cb_dispatch",
                    {
                        "task": "[permission-custom] safe read",
                        "wait_timeout_s": 5,
                    },
                )
                self.assertFalse(err, payload)
                self.assertEqual(payload["state"], "completed")
                self.assertEqual(payload["approval"]["decision"], "auto_allow_once")
                self.assertEqual(dialog_captures(files["capture"]), [])
                self.assertEqual(client.elicitation_requests, [])
                health, _ = client.call_tool("cb_health", {"probe": False})
                self.assertEqual(health["approval"]["mode"], "hybrid")
                self.assertEqual(health["approval"]["channel"], "client")
                self.assertTrue(health["approval"]["client_only"])
                self.assertFalse(health["approval"]["native_dialog_allowed"])
                self.assertTrue(health["approval"]["client_form_required"])
                self.assertTrue(
                    health["approval"]["policy"]["auto_allow_safe_read_documents"]
                )
            finally:
                client.close()

        # A command is never auto-approved; hybrid+client must use the client form.
        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(Path(control))
            try:
                client.initialize({"elicitation": {"form": {}}})
                client.elicitation_handler = lambda request: {
                    "action": "accept",
                    "content": {"allow_once": True},
                }
                payload, err = client.call_tool(
                    "cb_dispatch",
                    {
                        "task": "[permission] run command",
                        "wait_timeout_s": 5,
                    },
                )
                self.assertFalse(err, payload)
                self.assertEqual(payload["state"], "completed")
                self.assertEqual(payload["approval"]["decision"], "allow_once")
                self.assertEqual(payload["approval"]["reason"], "user_allowed_once")
                self.assertEqual(dialog_captures(files["capture"]), [])
                self.assertEqual(len(client.elicitation_requests), 1)
                message = client.elicitation_requests[0]["params"]["message"]
                self.assertIn("工作目录:", message)
                self.assertIn("操作: Mock execute command", message)
                schema = client.elicitation_requests[0]["params"]["requestedSchema"]
                self.assertEqual(
                    schema["properties"]["allow_once"]["type"], "boolean"
                )
                self.assertEqual(schema["required"], ["allow_once"])
            finally:
                client.close()

        # Cross-directory Read must still ask the human through the client form.
        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(
                Path(control),
                extra_env={
                    "CB_MOCK_PERMISSION_TOOL": "Read",
                    "CB_MOCK_PERMISSION_RAW_INPUT": json.dumps(
                        {"file_path": "{cwd}/../outside.md"}
                    ),
                },
            )
            try:
                client.initialize({"elicitation": {"form": {}}})
                client.elicitation_handler = lambda request: {
                    "action": "accept",
                    "content": {"allow_once": True},
                }
                (client.base / "outside.md").write_text("outside\n", encoding="utf-8")
                payload, err = client.call_tool(
                    "cb_dispatch",
                    {
                        "task": "[permission-custom] cross dir",
                        "wait_timeout_s": 5,
                    },
                )
                self.assertFalse(err, payload)
                self.assertEqual(payload["state"], "completed")
                self.assertEqual(payload["approval"]["decision"], "allow_once")
                self.assertEqual(len(client.elicitation_requests), 1)
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()

    def test_async_approval_before_wait_takes_over_and_bounded_timeout(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(Path(control))
            try:
                client.initialize({"elicitation": {"form": {}}})
                client.elicitation_handler = lambda request: {
                    "action": "accept",
                    "content": {"allow_once": True},
                }
                sent, err = client.call_tool(
                    "cb_send", {"task": "[permission] async approval first"}
                )
                self.assertFalse(err, sent)
                wait_for(
                    lambda: client.call_tool(
                        "cb_status", {"run_id": sent["run_id"]}
                    )[0].get("state")
                    == "waiting_approval"
                )
                status, _ = client.call_tool(
                    "cb_status", {"run_id": sent["run_id"]}
                )
                self.assertEqual(status["state"], "waiting_approval")
                self.assertIn("pending_approval", status)
                self.assertEqual(client.elicitation_requests, [])
                self.assertEqual(dialog_captures(files["capture"]), [])

                waited, werr = client.call_tool(
                    "cb_wait", {"run_id": sent["run_id"], "timeout_s": 5}
                )
                self.assertFalse(werr, waited)
                ended = waited["ended"][0]
                self.assertEqual(ended["state"], "completed")
                self.assertEqual(ended["approval"]["decision"], "allow_once")
                self.assertEqual(len(client.elicitation_requests), 1)
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()

        # No cb_wait arrives: bounded wait fails closed, with no unsolicited
        # elicitation and no native dialog.
        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(Path(control), timeout="0.4")
            try:
                client.initialize({"elicitation": {"form": {}}})
                sent, err = client.call_tool(
                    "cb_send", {"task": "[permission] async no waiter"}
                )
                self.assertFalse(err, sent)
                wait_for(
                    lambda: client.call_tool(
                        "cb_status", {"run_id": sent["run_id"]}
                    )[0].get("state")
                    == "waiting_approval"
                )
                wait_for(
                    lambda: client.call_tool(
                        "cb_status", {"run_id": sent["run_id"]}
                    )[0].get("state")
                    == "failed",
                    timeout=3.0,
                )
                waited, _ = client.call_tool(
                    "cb_wait", {"run_id": sent["run_id"], "timeout_s": 5}
                )
                ended = waited["ended"][0]
                self.assertEqual(ended["state"], "failed")
                self.assertEqual(ended["error"]["code"], "approval_required")
                self.assertEqual(ended["approval"]["decision"], "cancelled")
                self.assertIn("elicitation_timeout", ended["approval"]["reason"])
                self.assertEqual(client.elicitation_requests, [])
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()

    def test_wait_before_approval_uses_active_cb_wait_form(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(Path(control))
            try:
                client.initialize({"elicitation": {"form": {}}})
                client.elicitation_handler = lambda request: {
                    "action": "accept",
                    "content": {"allow_once": True},
                }
                sent, err = client.call_tool(
                    "cb_send", {"task": "[permission-delay:0.3] wait first"}
                )
                self.assertFalse(err, sent)
                waited, werr = client.call_tool(
                    "cb_wait", {"run_id": sent["run_id"], "timeout_s": 5}
                )
                self.assertFalse(werr, waited)
                ended = waited["ended"][0]
                self.assertEqual(ended["state"], "completed")
                self.assertEqual(ended["approval"]["decision"], "allow_once")
                self.assertEqual(len(client.elicitation_requests), 1)
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()

    def test_reject_empty_timeout_cancel_nocap_and_expired_fail_closed(self) -> None:
        cases: list[tuple[str, Any, str, str]] = [
            (
                "decline",
                lambda request: {"action": "decline"},
                "reject",
                "elicitation_declined",
            ),
            (
                "empty",
                lambda request: {"action": "accept", "content": {}},
                "reject",
                "elicitation_rejected",
            ),
            (
                "alias",
                lambda request: {"action": "accept", "content": {"allow": True}},
                "reject",
                "elicitation_rejected",
            ),
        ]
        for name, handler, decision, reason in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory(
                prefix="cb-baton-channel-"
            ) as control:
                client, files = self._client(Path(control))
                try:
                    client.initialize({"elicitation": {"form": {}}})
                    client.elicitation_handler = handler
                    payload, err = client.call_tool(
                        "cb_dispatch",
                        {"task": "[permission] reject form", "wait_timeout_s": 5},
                    )
                    self.assertFalse(err, payload)
                    self.assertEqual(payload["state"], "failed")
                    self.assertEqual(payload["error"]["code"], "approval_required")
                    self.assertEqual(payload["approval"]["decision"], decision)
                    self.assertIn(reason, payload["approval"]["reason"])
                    self.assertEqual(len(client.elicitation_requests), 1)
                    self.assertEqual(dialog_captures(files["capture"]), [])
                finally:
                    client.close()

        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(Path(control), timeout="0.3")
            try:
                client.initialize({"elicitation": {"form": {}}})
                client.elicitation_handler = lambda request: None
                payload, err = client.call_tool(
                    "cb_dispatch",
                    {"task": "[permission] timeout form", "wait_timeout_s": 5},
                )
                self.assertFalse(err, payload)
                self.assertEqual(payload["state"], "failed")
                self.assertEqual(payload["error"]["code"], "approval_required")
                self.assertEqual(payload["approval"]["decision"], "cancelled")
                self.assertIn("elicitation_timeout", payload["approval"]["reason"])
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()

        # No form capability: client-only channel fails closed and never opens
        # a native dialog.
        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(Path(control))
            try:
                client.initialize()
                payload, err = client.call_tool(
                    "cb_dispatch",
                    {"task": "[permission] no capability", "wait_timeout_s": 5},
                )
                self.assertFalse(err, payload)
                self.assertEqual(payload["state"], "failed")
                self.assertEqual(payload["error"]["code"], "approval_required")
                self.assertEqual(payload["approval"]["decision"], "reject")
                self.assertIn("elicitation_unavailable", payload["approval"]["reason"])
                self.assertEqual(client.elicitation_requests, [])
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()

        # Cancellation while a client form is pending.
        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(Path(control), timeout="10")
            try:
                client.initialize({"elicitation": {"form": {}}})
                release = threading.Event()

                def blocking_handler(request: dict[str, Any]) -> dict[str, Any]:
                    release.wait(5.0)
                    return {"action": "accept", "content": {"allow_once": True}}

                client.elicitation_handler = blocking_handler
                box: dict[str, Any] = {}

                def run_dispatch() -> None:
                    box["value"] = client.call_tool(
                        "cb_dispatch",
                        {
                            "task": "[permission] cancel form",
                            "wait_timeout_s": 10,
                        },
                        timeout=15.0,
                    )

                worker = threading.Thread(target=run_dispatch, daemon=True)
                worker.start()
                client.wait_elicitation(timeout=5.0)
                status, _ = client.call_tool("cb_status", {})
                run_id = status["active_runs"][0]["run_id"]
                cancelled, cancel_err = client.call_tool(
                    "cb_cancel", {"run_id": run_id}
                )
                self.assertFalse(cancel_err, cancelled)
                release.set()
                worker.join(timeout=5.0)
                self.assertFalse(worker.is_alive())
                payload, err = box["value"]
                self.assertFalse(err, payload)
                self.assertEqual(payload["state"], "cancelled")
                self.assertEqual(payload["error"]["code"], "cancelled")
                self.assertEqual(len(client.elicitation_requests), 1)
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()

        # A late accept after the associated cb_dispatch timed out is expired.
        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(Path(control), timeout="5")
            try:
                client.initialize({"elicitation": {"form": {}}})
                release = threading.Event()

                def late_accept(request: dict[str, Any]) -> dict[str, Any]:
                    release.wait(5.0)
                    return {"action": "accept", "content": {"allow_once": True}}

                client.elicitation_handler = late_accept
                box: dict[str, Any] = {}

                def run_dispatch_late() -> None:
                    box["value"] = client.call_tool(
                        "cb_dispatch",
                        {
                            "task": "[permission] expire form",
                            "wait_timeout_s": 0.6,
                        },
                        timeout=10.0,
                    )

                worker = threading.Thread(target=run_dispatch_late, daemon=True)
                worker.start()
                client.wait_elicitation(timeout=5.0)
                worker.join(timeout=5.0)
                self.assertFalse(worker.is_alive())
                payload, _ = box["value"]
                self.assertTrue(payload["wait_timed_out"])
                run_id = payload["run_id"]
                release.set()
                waited, werr = client.call_tool(
                    "cb_wait", {"run_id": run_id, "timeout_s": 5}
                )
                self.assertFalse(werr, waited)
                ended = waited["ended"][0]
                self.assertEqual(ended["state"], "failed")
                self.assertEqual(ended["error"]["code"], "approval_required")
                self.assertEqual(ended["approval"]["decision"], "reject")
                self.assertIn("elicitation_expired", ended["approval"]["reason"])
                self.assertEqual(len(client.elicitation_requests), 1)
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()

    def test_multi_run_and_concurrent_forms_do_not_cross_talk(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(Path(control), timeout="1")
            try:
                client.initialize({"elicitation": {"form": {}}})
                client.elicitation_handler = lambda request: {
                    "action": "accept",
                    "content": {"allow_once": True},
                }
                run_a, _ = client.call_tool(
                    "cb_send", {"task": "[permission] run A"}
                )
                run_b, _ = client.call_tool(
                    "cb_send", {"task": "[permission] run B"}
                )
                for run in (run_a, run_b):
                    wait_for(
                        lambda rid=run["run_id"]: client.call_tool(
                            "cb_status", {"run_id": rid}
                        )[0].get("state")
                        == "waiting_approval"
                    )
                # Only A's cb_wait is active; B must not borrow A's context.
                a_done, _ = client.call_tool(
                    "cb_wait", {"run_id": run_a["run_id"], "timeout_s": 5}
                )
                self.assertEqual(a_done["ended"][0]["state"], "completed")
                wait_for(
                    lambda: client.call_tool(
                        "cb_status", {"run_id": run_b["run_id"]}
                    )[0].get("state")
                    == "failed",
                    timeout=3.0,
                )
                b_done, _ = client.call_tool(
                    "cb_wait", {"run_id": run_b["run_id"], "timeout_s": 5}
                )
                b_ended = b_done["ended"][0]
                self.assertEqual(b_ended["state"], "failed")
                self.assertEqual(b_ended["error"]["code"], "approval_required")
                self.assertIn("elicitation_timeout", b_ended["approval"]["reason"])
                self.assertEqual(len(client.elicitation_requests), 1)
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()

        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(Path(control), timeout="5")
            try:
                client.initialize({"elicitation": {"form": {}}})
                client.elicitation_handler = lambda request: {
                    "action": "accept",
                    "content": {"allow_once": True},
                }
                run_c, _ = client.call_tool(
                    "cb_send", {"task": "[permission] run C"}
                )
                run_d, _ = client.call_tool(
                    "cb_send", {"task": "[permission] run D"}
                )
                for run in (run_c, run_d):
                    wait_for(
                        lambda rid=run["run_id"]: client.call_tool(
                            "cb_status", {"run_id": rid}
                        )[0].get("state")
                        == "waiting_approval"
                    )
                waited, _ = client.call_tool(
                    "cb_wait",
                    {
                        "run_ids": [run_c["run_id"], run_d["run_id"]],
                        "timeout_s": 5,
                    },
                )
                ended_ids = {item["run_id"] for item in waited["ended"]}
                remaining = [run_c, run_d]
                while not all(
                    item["run_id"] in ended_ids for item in (run_c, run_d)
                ):
                    target = next(
                        item for item in remaining
                        if item["run_id"] not in ended_ids
                    )
                    more, _ = client.call_tool(
                        "cb_wait",
                        {"run_id": target["run_id"], "timeout_s": 5},
                    )
                    ended_ids.update(item["run_id"] for item in more["ended"])
                self.assertEqual(len(ended_ids), 2)
                self.assertEqual(len(client.elicitation_requests), 2)
                self.assertEqual(
                    len({item.get("id") for item in client.elicitation_requests}), 2
                )
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()

    def test_checks_use_same_client_channel_or_safe_deny(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(Path(control))
            try:
                client.initialize({"elicitation": {"form": {}}})
                client.elicitation_handler = lambda request: {
                    "action": "accept",
                    "content": {"allow_once": True},
                }
                write_project_test(client.project)
                payload, err = client.call_tool(
                    "cb_dispatch",
                    {
                        "task": "run checks through client",
                        "checks": [CHECK_PY, CHECK_PY3],
                        "wait_timeout_s": 15,
                    },
                )
                self.assertFalse(err, payload)
                self.assertEqual(payload["state"], "completed")
                self.assertTrue(payload["checks_ok"])
                self.assertEqual(len(payload["checks"]), 2)
                self.assertEqual(len(client.elicitation_requests), 2)
                message = client.elicitation_requests[0]["params"]["message"]
                self.assertIn(f"命令: {CHECK_PY}", message)
                self.assertIn(f"工作目录: {client.project}", message)
                self.assertIn("执行任意代码", message)
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()

        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(Path(control))
            try:
                client.initialize()
                marker = str(client.project / "executed.txt")
                write_project_test(client.project, marker=marker)
                payload, err = client.call_tool(
                    "cb_dispatch",
                    {
                        "task": "checks without capability",
                        "checks": [CHECK_PY],
                        "wait_timeout_s": 10,
                    },
                )
                self.assertFalse(err, payload)
                self.assertEqual(payload["state"], "failed")
                self.assertEqual(payload["error"]["code"], "checks_not_authorized")
                self.assertFalse(Path(marker).exists())
                self.assertEqual(client.elicitation_requests, [])
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()

        # Async checks can also be confirmed by the active cb_wait form.
        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(Path(control), timeout="5")
            try:
                client.initialize({"elicitation": {"form": {}}})
                client.elicitation_handler = lambda request: {
                    "action": "accept",
                    "content": {"allow_once": True},
                }
                write_project_test(client.project)
                sent, err = client.call_tool(
                    "cb_send",
                    {"task": "async checks wait takeover", "checks": [CHECK_PY]},
                )
                self.assertFalse(err, sent)
                waited, werr = client.call_tool(
                    "cb_wait", {"run_id": sent["run_id"], "timeout_s": 15}
                )
                self.assertFalse(werr, waited)
                ended = waited["ended"][0]
                self.assertEqual(ended["state"], "completed")
                self.assertTrue(ended["checks_ok"])
                self.assertEqual(len(client.elicitation_requests), 1)
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()

        # Async checks without cb_wait are safely denied after the bounded wait.
        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(Path(control), timeout="0.4")
            try:
                client.initialize({"elicitation": {"form": {}}})
                client.elicitation_handler = lambda request: {
                    "action": "accept",
                    "content": {"allow_once": True},
                }
                marker = str(client.project / "executed.txt")
                write_project_test(client.project, marker=marker)
                sent, err = client.call_tool(
                    "cb_send",
                    {
                        "task": "async checks no wait",
                        "checks": [CHECK_PY],
                    },
                )
                self.assertFalse(err, sent)
                wait_for(
                    lambda: client.call_tool(
                        "cb_status", {"run_id": sent["run_id"]}
                    )[0].get("state")
                    == "failed",
                    timeout=3.0,
                )
                waited, _ = client.call_tool(
                    "cb_wait", {"run_id": sent["run_id"], "timeout_s": 5}
                )
                ended = waited["ended"][0]
                self.assertEqual(ended["state"], "failed")
                self.assertEqual(ended["error"]["code"], "checks_not_authorized")
                self.assertFalse(Path(marker).exists())
                self.assertEqual(client.elicitation_requests, [])
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()

    def test_client_channel_native_uses_form_and_reject_stays_reject(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(Path(control), approval="native")
            try:
                client.initialize({"elicitation": {"form": {}}})
                client.elicitation_handler = lambda request: {
                    "action": "accept",
                    "content": {"allow_once": True},
                }
                payload, err = client.call_tool(
                    "cb_dispatch",
                    {"task": "[permission] native client", "wait_timeout_s": 5},
                )
                self.assertFalse(err, payload)
                self.assertEqual(payload["state"], "completed")
                self.assertEqual(payload["approval"]["decision"], "allow_once")
                self.assertEqual(len(client.elicitation_requests), 1)
                self.assertEqual(dialog_captures(files["capture"]), [])
                health, _ = client.call_tool("cb_health", {"probe": False})
                self.assertEqual(health["approval"]["mode"], "native")
                self.assertEqual(health["approval"]["channel"], "client")
                self.assertEqual(
                    health["approval"]["manual_channel"],
                    "elicitation_for_active_cb_dispatch_or_cb_wait",
                )
            finally:
                client.close()

        with tempfile.TemporaryDirectory(prefix="cb-baton-channel-") as control:
            client, files = self._client(Path(control), approval="reject")
            try:
                client.initialize({"elicitation": {"form": {}}})
                client.elicitation_handler = lambda request: {
                    "action": "accept",
                    "content": {"allow_once": True},
                }
                payload, err = client.call_tool(
                    "cb_dispatch",
                    {"task": "[permission] reject client", "wait_timeout_s": 5},
                )
                self.assertFalse(err, payload)
                self.assertEqual(payload["state"], "failed")
                self.assertEqual(payload["error"]["code"], "approval_required")
                self.assertEqual(payload["approval"]["decision"], "reject")
                self.assertIn("mode_reject", payload["approval"]["reason"])
                self.assertEqual(client.elicitation_requests, [])
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()


class ChecksIntegrationTests(unittest.TestCase):
    def test_reject_mode_never_executes_and_invalid_checks_rejected(self) -> None:
        client = McpClient()
        try:
            client.initialize()
            marker = str(client.project / "executed.txt")
            write_project_test(client.project, marker=marker)
            bad, err = client.call_tool(
                "cb_send", {"task": "x", "checks": ["rm -rf /"]}
            )
            self.assertTrue(err, bad)
            self.assertEqual(bad["error"]["code"], "invalid_checks")
            bad2, err2 = client.call_tool(
                "cb_send", {"task": "x", "checks": "npm test"}
            )
            self.assertTrue(err2, bad2)
            self.assertEqual(bad2["error"]["code"], "invalid_checks")

            run, err = client.call_tool(
                "cb_dispatch",
                {"task": "complete", "checks": [CHECK_PY], "wait_timeout_s": 10},
            )
            self.assertFalse(err, run)
            self.assertEqual(run["state"], "failed")
            self.assertEqual(run["error"]["code"], "checks_not_authorized")
            self.assertEqual(len(run["checks"]), 1)
            self.assertFalse(run["checks"][0]["ok"])
            self.assertFalse(run["checks"][0]["executed"])
            self.assertFalse(Path(marker).exists())
        finally:
            client.close()

    def test_native_per_check_dialog_command_cwd_risk_and_pass_fail_deny(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-feature-") as control:
            client, files = dialog_client(Path(control), approval="native", mode="allow")
            try:
                client.initialize()
                marker = str(client.project / "executed.txt")
                write_project_test(client.project, marker=marker)
                run, err = client.call_tool(
                    "cb_dispatch",
                    {
                        "task": "do work",
                        "checks": [CHECK_PY, CHECK_PY3],
                        "wait_timeout_s": 20,
                    },
                )
                self.assertFalse(err, run)
                self.assertEqual(run["state"], "completed")
                self.assertTrue(run["checks_ok"])
                self.assertEqual(len(run["checks"]), 2)
                self.assertTrue(all(item["ok"] for item in run["checks"]))
                self.assertTrue(Path(marker).exists())
                captures = dialog_captures(files["capture"])
                self.assertEqual(len(captures), 2)
                for command, capture in zip((CHECK_PY, CHECK_PY3), captures):
                    message = capture["message"]
                    self.assertIn(f"命令: {command}", message)
                    self.assertIn(f"工作目录: {client.project}", message)
                    self.assertIn("执行任意代码", message)
                    self.assertIn("仅允许一次", message)
                    self.assertIn("检查命令确认", capture["title"])
            finally:
                client.close()

        with tempfile.TemporaryDirectory(prefix="cb-baton-feature-") as control:
            client, files = dialog_client(Path(control), approval="native", mode="deny")
            try:
                client.initialize()
                marker = str(client.project / "executed.txt")
                write_project_test(client.project, marker=marker)
                run, err = client.call_tool(
                    "cb_dispatch",
                    {"task": "do work", "checks": [CHECK_PY], "wait_timeout_s": 10},
                )
                self.assertFalse(err, run)
                self.assertEqual(run["state"], "failed")
                self.assertEqual(run["error"]["code"], "checks_not_authorized")
                self.assertFalse(Path(marker).exists())
                self.assertEqual(len(dialog_captures(files["capture"])), 1)
            finally:
                client.close()

        with tempfile.TemporaryDirectory(prefix="cb-baton-feature-") as control:
            client, files = dialog_client(
                Path(control), approval="native", mode="allow"
            )
            try:
                client.initialize()
                write_project_test(client.project, passing=False)
                run, err = client.call_tool(
                    "cb_dispatch",
                    {"task": "do work", "checks": [CHECK_PY], "wait_timeout_s": 15},
                )
                self.assertFalse(err, run)
                self.assertEqual(run["state"], "failed")
                self.assertEqual(run["error"]["code"], "checks_failed")
                self.assertFalse(run["checks_ok"])
                self.assertFalse(run["checks"][0]["ok"])
                self.assertNotEqual(run["checks"][0]["exit_code"], 0)
                self.assertIn("失败", run["checks"][0]["summary"])
            finally:
                client.close()

    def test_hybrid_checks_still_require_human_dialog_and_checks_only_after_success(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-feature-") as control:
            client, files = dialog_client(
                Path(control), approval="hybrid", mode="deny"
            )
            try:
                client.initialize()
                marker = str(client.project / "executed.txt")
                write_project_test(client.project, marker=marker)
                run, err = client.call_tool(
                    "cb_dispatch",
                    {"task": "do work", "checks": [CHECK_PY], "wait_timeout_s": 10},
                )
                self.assertFalse(err, run)
                self.assertEqual(run["state"], "failed")
                self.assertEqual(run["error"]["code"], "checks_not_authorized")
                self.assertFalse(Path(marker).exists())
                self.assertEqual(len(dialog_captures(files["capture"])), 1)

                before = len(dialog_captures(files["capture"]))
                failed, _ = client.call_tool(
                    "cb_dispatch",
                    {
                        "task": "[login] fail",
                        "checks": [CHECK_PY],
                        "wait_timeout_s": 5,
                    },
                )
                self.assertEqual(failed["state"], "failed")
                self.assertNotEqual(failed["error"]["code"], "checks_failed")
                self.assertEqual(len(dialog_captures(files["capture"])), before)
                self.assertFalse(Path(marker).exists())
            finally:
                client.close()

        with tempfile.TemporaryDirectory(prefix="cb-baton-feature-") as control:
            client, files = dialog_client(
                Path(control), approval="hybrid", mode="allow"
            )
            try:
                client.initialize()
                write_project_test(client.project)
                allowed, err = client.call_tool(
                    "cb_dispatch",
                    {"task": "do work", "checks": [CHECK_PY], "wait_timeout_s": 15},
                )
                self.assertFalse(err, allowed)
                self.assertEqual(allowed["state"], "completed")
                self.assertEqual(len(dialog_captures(files["capture"])), 1)
            finally:
                client.close()


class ProjectPreauthTests(unittest.TestCase):
    """Offline tests for opt-in CB_BATON_PREAUTH=project (hybrid+client only)."""

    def _config_env(self, root: str, **extra: str) -> dict[str, str]:
        env = {"CB_BATON_BACKEND": "mock", "CB_BATON_ROOTS": root}
        env.update(extra)
        return env

    def test_preauth_config_default_and_validation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-preauth-cfg-") as tmp:
            default = load_config(self._config_env(tmp))
            self.assertEqual(default.preauth, "off")
            project = load_config(
                self._config_env(tmp, CB_BATON_PREAUTH=" Project ")
            )
            self.assertEqual(project.preauth, "project")
            off = load_config(
                self._config_env(tmp, CB_BATON_PREAUTH="off")
            )
            self.assertEqual(off.preauth, "off")
            bad = load_config(
                self._config_env(tmp, CB_BATON_PREAUTH="all")
            )
            self.assertEqual(bad.preauth, "invalid")
            self.assertTrue(any("CB_BATON_PREAUTH" in e for e in bad.errors))

    def test_project_preauth_source_policy_positive_and_negative(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-preauth-policy-") as outer:
            outer_path = Path(outer).resolve()
            cwd = outer_path / "project"
            (cwd / "src").mkdir(parents=True)
            (cwd / "folder.py").mkdir()
            (cwd / "docs").mkdir()
            (cwd / "node_modules" / "pkg").mkdir(parents=True)
            cwd_s = str(cwd)
            app_text = "def main():\n    value = 1\n    print(value)\n"
            app = cwd / "app.py"
            app.write_text(app_text, encoding="utf-8")
            (cwd / "src" / "main.ts").write_text(
                "export const answer = 42;\n", encoding="utf-8"
            )
            (cwd / "docs" / "readme.md").write_text("doc\n", encoding="utf-8")
            (cwd / "duplicate.py").write_text("x = 1\nx = 1\n", encoding="utf-8")
            (cwd / "badutf.py").write_bytes(b"\xff\xfe\x00bad")
            (cwd / "large_read.py").write_text(
                "a" * (hybrid.MAX_AUTO_READ_BYTES + 1), encoding="utf-8"
            )
            (cwd / "large_edit.py").write_text(
                "a" * (hybrid.MAX_AUTO_EDIT_FILE_BYTES + 1), encoding="utf-8"
            )
            (cwd / "near_limit.py").write_text(
                "a" * (500 * 1024) + "\nUNIQUE\n", encoding="utf-8"
            )
            for name in (
                "config.py",
                "secrets.py",
                "setup.py",
                "install.ts",
                "Dockerfile",
                "package.json",
                "AGENTS.md",
                ".hidden.py",
                "notes.json",
                "notes.sh",
            ):
                (cwd / name).write_text("x\n", encoding="utf-8")
            (cwd / "node_modules" / "pkg" / "index.js").write_text(
                "x\n", encoding="utf-8"
            )
            outside = outer_path / "outside.py"
            outside.write_text("outside\n", encoding="utf-8")
            hardlink_base = cwd / "hardlink_base.py"
            hardlink_base.write_text("base\n", encoding="utf-8")
            hardlink = cwd / "hard.py"
            has_hardlink = False
            try:
                os.link(hardlink_base, hardlink)
                has_hardlink = True
            except OSError:
                pass
            symlink = cwd / "link.py"
            symlink_dir = cwd / "linkdir"
            has_symlink = os.name != "nt"
            if has_symlink:
                os.symlink(app, symlink)
                os.symlink(outer_path, symlink_dir)

            def check(
                tool: str, raw: Any, allowed: bool, reason_fragment: str = ""
            ) -> None:
                ok, reason = hybrid.evaluate_project_preauth(tool, raw, cwd_s)
                self.assertEqual(ok, allowed, (tool, raw, reason))
                if reason_fragment:
                    self.assertIn(reason_fragment, reason, (tool, raw, reason))

            # Read positive: source and original document extensions.
            check("Read", {"file_path": str(app)}, True, "safe_read_source")
            check("Read", {"file_path": str(cwd / "src" / "main.ts")}, True)
            check("Read", {"file_path": str(cwd / "docs" / "readme.md")}, True, "safe_read_document")
            check("Read", {"file_path": str(cwd / "docs" / "readme.md"), "offset": 0}, False, "unexpected_arguments")
            check("Read", {"file_path": str(cwd / "config.py")}, False, "hidden_or_sensitive")
            check("Read", {"file_path": str(cwd / "secrets.py")}, False, "hidden_or_sensitive")
            check("Read", {"file_path": str(cwd / "setup.py")}, False, "hidden_or_sensitive")
            check("Read", {"file_path": str(cwd / "install.ts")}, False, "hidden_or_sensitive")
            check("Read", {"file_path": str(cwd / "AGENTS.md")}, False, "hidden_or_sensitive")
            check("Read", {"file_path": str(cwd / ".hidden.py")}, False, "hidden_or_sensitive")
            check("Read", {"file_path": str(cwd / "node_modules" / "pkg" / "index.js")}, False, "hidden_or_sensitive")
            check("Read", {"file_path": str(cwd / "notes.json")}, False, "unsupported_extension")
            check("Read", {"file_path": str(cwd / "notes.sh")}, False, "unsupported_extension")
            check("Read", {"file_path": str(cwd / "Dockerfile")}, False, "unsupported_extension")
            check("Read", {"file_path": str(cwd / "large_read.py")}, False, "file_too_large")
            check("Read", {"file_path": str(outside)}, False, "outside_cwd")
            check("Read", {"file_path": "app.py"}, False, "path_not_absolute")
            check("Read", {"file_path": f"{cwd_s}/src/../app.py"}, False, "path_traversal")
            check("Read", {"file_path": str(cwd / "missing.py")}, False, "missing_path")
            check("Read", {"file_path": str(cwd / "folder.py")}, False, "not_regular_file")
            if has_hardlink:
                check("Read", {"file_path": str(hardlink)}, False, "hardlink")
            if has_symlink:
                check("Read", {"file_path": str(symlink)}, False, "link_or_reparse_point")
                check("Read", {"file_path": str(symlink_dir / "outside.py")}, False, "link_or_reparse_point")

            # Write positive: new small source or doc only.
            check("Write", {"file_path": str(cwd / "src" / "new.ts"), "content": "export {};\n"}, True, "new_safe_source")
            check("Write", {"file_path": str(cwd / "new.md"), "content": "hello\n"}, True, "new_safe_document")
            check("Write", {"file_path": str(app), "content": "overwrite"}, False, "overwrite_existing")
            check("Write", {"file_path": str(cwd / "config.py"), "content": "x"}, False, "hidden_or_sensitive")
            check("Write", {"file_path": str(cwd / ".hidden.py"), "content": "x"}, False, "hidden_or_sensitive")
            check("Write", {"file_path": str(cwd / "linkdir" / "new.py"), "content": "x"}, False, "link_or_reparse_point" if has_symlink else "outside_cwd")
            check("Write", {"file_path": str(cwd / "missing-dir" / "new.py"), "content": "x"}, False, "missing_path")
            check("Write", {"file_path": str(cwd / "src" / "new.ts"), "content": "x" * (hybrid.MAX_AUTO_WRITE_BYTES + 1)}, False, "unsafe_write_content")
            check("Write", {"file_path": str(cwd / "src" / "new.ts"), "content": "bad\x00text"}, False, "unsafe_write_content")
            check("Write", {"file_path": str(cwd / "src" / "new.ts"), "content": 123}, False, "unsafe_write_content")
            check("Write", {"file_path": str(cwd / "src" / "new.ts"), "content": "x", "mode": "append"}, False, "unexpected_arguments")
            check("Write", {"file_path": str(cwd / "src" / "new.sh"), "content": "echo x"}, False, "unsupported_extension")
            check("Write", {"file_path": str(outside), "content": "x"}, False, "outside_cwd")

            # Edit positive and strict negative cases.
            check("Edit", {"file_path": str(app), "old_string": "value = 1", "new_string": "value = 2"}, True, "safe_edit_source")
            check("Edit", {"file_path": str(app), "old_string": "", "new_string": "x"}, False, "empty_edit_string")
            check("Edit", {"file_path": str(app), "old_string": "value = 1", "new_string": ""}, False, "empty_edit_string")
            check("Edit", {"file_path": str(app), "old_string": "missing", "new_string": "x"}, False, "edit_old_not_found")
            check("Edit", {"file_path": str(cwd / "duplicate.py"), "old_string": "x = 1", "new_string": "x = 2"}, False, "edit_old_not_unique")
            check("Edit", {"file_path": str(app), "old_string": app_text, "new_string": "x"}, False, "whole_file_overwrite")
            check("Edit", {"file_path": str(app), "old_string": app_text.rstrip("\n"), "new_string": "x"}, False, "whole_file_overwrite")
            check("Edit", {"file_path": str(app), "old_string": app_text.strip(), "new_string": "x"}, False, "whole_file_overwrite")
            check("Edit", {"file_path": str(app), "old_string": "value = 1", "new_string": "x" * (hybrid.MAX_AUTO_EDIT_NEW_BYTES + 1)}, False, "unsafe_edit_new_string")
            check("Edit", {"file_path": str(app), "old_string": "x" * (hybrid.MAX_AUTO_EDIT_OLD_BYTES + 1), "new_string": "x"}, False, "unsafe_edit_old_string")
            check("Edit", {"file_path": str(app), "old_string": "value = 1", "new_string": "value = 2", "replace_all": True}, False, "unexpected_arguments")
            check("Edit", {"file_path": str(cwd / "docs" / "readme.md"), "old_string": "doc", "new_string": "x"}, False, "unsupported_extension")
            check("Edit", {"file_path": str(cwd / "config.py"), "old_string": "x", "new_string": "y"}, False, "hidden_or_sensitive")
            check("Edit", {"file_path": str(cwd / ".hidden.py"), "old_string": "x", "new_string": "y"}, False, "hidden_or_sensitive")
            check("Edit", {"file_path": str(cwd / "badutf.py"), "old_string": "a", "new_string": "b"}, False, "file_not_utf8")
            check("Edit", {"file_path": str(cwd / "large_edit.py"), "old_string": "a", "new_string": "b"}, False, "file_too_large")
            check("Edit", {"file_path": str(cwd / "near_limit.py"), "old_string": "UNIQUE", "new_string": "b" * (64 * 1024)}, False, "edit_result_too_large")
            check("Edit", {"file_path": str(cwd / "missing.py"), "old_string": "a", "new_string": "b"}, False, "missing_path")
            check("Edit", {"file_path": str(outside), "old_string": "outside", "new_string": "x"}, False, "outside_cwd")
            if has_hardlink:
                check("Edit", {"file_path": str(hardlink), "old_string": "base", "new_string": "x"}, False, "hardlink")
            if has_symlink:
                check("Edit", {"file_path": str(symlink), "old_string": "value = 1", "new_string": "x"}, False, "link_or_reparse_point")

    def test_project_preauth_readonly_command_grammar(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-preauth-bash-") as outer:
            outer_path = Path(outer).resolve()
            cwd = outer_path / "project"
            (cwd / "src").mkdir(parents=True)
            (cwd / "folder.py").mkdir()
            cwd_s = str(cwd)
            app = cwd / "app.py"
            app.write_text("def main():\n    print(1)\n", encoding="utf-8")
            (cwd / "src" / "main.ts").write_text("export {};\n", encoding="utf-8")
            (cwd / "docs").mkdir()
            (cwd / "docs" / "readme.md").write_text("doc\n", encoding="utf-8")
            (cwd / "config.py").write_text("x = 1\n", encoding="utf-8")
            (cwd / "T30-test.py").write_text("x = 1\n", encoding="utf-8")
            hard_base = cwd / "hard_base.py"
            hard_base.write_text("x = 1\n", encoding="utf-8")
            hard = cwd / "hard.py"
            has_hardlink = False
            try:
                os.link(hard_base, hard)
                has_hardlink = True
            except OSError:
                pass
            link = cwd / "link.py"
            link_dir = cwd / "linkdir"
            has_symlink = os.name != "nt"
            if has_symlink:
                os.symlink(app, link)
                os.symlink(outer_path, link_dir)
            outside = outer_path / "outside.py"
            outside.write_text("outside\n", encoding="utf-8")

            def check(command: Any, allowed: bool, reason_fragment: str = "") -> None:
                ok, reason = hybrid.evaluate_project_preauth(
                    "Bash", {"command": command}, cwd_s
                )
                self.assertEqual(ok, allowed, (command, reason))
                if reason_fragment:
                    self.assertIn(reason_fragment, reason, (command, reason))

            check(f'ls -la "{cwd_s}" && find "{cwd_s}" -maxdepth 3 -name "T30*" -o -maxdepth 2 -type f | head -80', True, "safe_readonly_command")
            check(f'ls -la "{cwd_s}/src"', True)
            check(f'ls -la1h "{cwd_s}" "{cwd_s}/src"', True)
            check(f'find "{cwd_s}" -maxdepth 2 -name "*.py" -type f', True)
            check(f'find -P "{cwd_s}" -mindepth 1 -maxdepth 3 -type f', True)
            check(f'find "{cwd_s}" -maxdepth 2 -iname "*.TS"', True)
            check(f'find "{cwd_s}" -maxdepth 2 -name "T30*"', True)
            check(f'head -n 5 "{cwd_s}/app.py"', True)
            check(f'head -5 "{cwd_s}/app.py"', True)
            check(f'head "{cwd_s}/docs/readme.md"', True)
            check(f'ls -la "{cwd_s}" | head -n 20', True)
            check(f'find "{cwd_s}" -maxdepth 2 -type f | head -80', True)
            check(f'ls -la "{cwd_s}" && head -n 2 "{cwd_s}/app.py"', True)

            # Git is intentionally never auto-approved.
            for command in (
                "git status",
                "git diff --stat",
                f'git -C "{cwd_s}" status --short',
                f'ls -la "{cwd_s}" && git status',
            ):
                check(command, False, "git_requires_manual_review")

            for command, fragment in [
                ("python3 -c 'print(1)'", "unsupported_command"),
                (f'bash -c "ls {cwd_s}"', "unsupported_command"),
                (f'cat "{cwd_s}/app.py"', "unsupported_command"),
                (f'echo hi && ls -la "{cwd_s}"', "unsupported_command"),
                (f'rm -rf "{cwd_s}/src"', "unsupported_command"),
                ("npm install", "unsupported_command"),
                ("pip install requests", "unsupported_command"),
                ("curl https://example.com", "unsupported_command"),
                ("eval ls", "unsupported_command"),
                ("x=1 ls", "unsupported_command"),
                (f'ls -la "{cwd_s}"; ls -la "{cwd_s}"', "command_metachar_rejected"),
                (f'ls -la "{cwd_s}" || true', "command_operator_rejected"),
                (f'ls -la "{cwd_s}" &', "command_operator_rejected"),
                (f'ls -la "$(pwd)"', "command_metachar_rejected"),
                (f'ls -la "{cwd_s}" > out.txt', "command_metachar_rejected"),
                (f'ls -la "{cwd_s}" < in.txt', "command_metachar_rejected"),
                ('ls -la `pwd`', "command_metachar_rejected"),
                (f'ls -la "$HOME"', "command_metachar_rejected"),
                (f'ls -la "{cwd_s}/"*', "bare_wildcard_rejected"),
                (f'find "{cwd_s}" -maxdepth 2 -name *.py', "bare_wildcard_rejected"),
                (f'ls -la "{cwd_s}"\nls -la "{cwd_s}"', "command_control_char"),
                (f'ls -la "{cwd_s}" # comment', "command_metachar_rejected"),
                (f'ls -la "{cwd_s}" &&', "invalid_command_syntax"),
                (f'ls -R "{cwd_s}"', "ls_unsupported_option"),
                (f'ls -L "{cwd_s}"', "ls_unsupported_option"),
                (f'ls --color "{cwd_s}"', "ls_unsupported_option"),
                (f'ls -la -- "{cwd_s}"', "ls_invalid_option"),
                ("ls -la", "ls_missing_path"),
                ("ls -la src", "path_not_absolute"),
                (f'ls -la "{cwd_s}/../outside.py"', "path_traversal"),
                (f'ls -la "{cwd_s}/.hidden.py"', "hidden_or_sensitive_path"),
                (f'ls -la "{cwd_s}/config.py"', "hidden_or_sensitive_path"),
                (f'ls -la "{outside}"', "outside_cwd"),
                (f'find "{cwd_s}" -maxdepth 2 -name "*.py" -delete', "find_unsupported_or_dangerous_option"),
                (f'find "{cwd_s}" -maxdepth 2 -exec cat', "find_unsupported_or_dangerous_option"),
                (f'find -L "{cwd_s}" -maxdepth 2 -type f', "find_dereference_option"),
                (f'find "{cwd_s}" -maxdepth 2 -follow -type f', "find_dereference_option"),
                (f'find "{cwd_s}" -type f', "find_maxdepth_required"),
                (f'find "{cwd_s}" -maxdepth 7 -type f', "find_depth_limit"),
                (f'find "{cwd_s}" -maxdepth -1 -type f', "find_invalid_depth"),
                (f'find "{cwd_s}" -maxdepth 2 -type l', "find_unsupported_type"),
                (f'find "{cwd_s}" -maxdepth 2 -o', "find_invalid_expression"),
                (f'find "{cwd_s}" -o -maxdepth 2', "find_invalid_expression"),
                (f'find "{cwd_s}" -maxdepth 2 -name "../x"', "find_invalid_name_pattern"),
                (f'find "{cwd_s}" -maxdepth 2 -name "/x"', "find_invalid_name_pattern"),
                (f'find "{cwd_s}" -maxdepth 2 -name ".hidden"', "find_invalid_name_pattern"),
                (f'find "{cwd_s}" -maxdepth 2 -name "*secret*"', "find_invalid_name_pattern"),
                (f'find "{outside}" -maxdepth 2 -type f', "outside_cwd"),
                (f'find "{cwd_s}/app.py" -maxdepth 2 -type f', "find_root_not_directory"),
                (f'head -n 201 "{cwd_s}/app.py"', "head_line_limit"),
                (f'head -n 0 "{cwd_s}/app.py"', "head_line_limit"),
                (f'head -c 5 "{cwd_s}/app.py"', "head_unsupported_option"),
                ("head", "head_missing_file"),
                (f'head -n 5 "{cwd_s}/folder.py"', "not_regular_file"),
                (f'head -n 5 "{cwd_s}/config.py"', "hidden_or_sensitive_path"),
                (f'head -n 5 "{outside}"', "outside_cwd"),
                (f'ls -la "{cwd_s}" | head -n 5 "{cwd_s}/app.py"', "head_pipe_file_not_allowed"),
                (f'head -n 5 "{cwd_s}/app.py" | head -n 2', "command_pipeline_not_allowed"),
                (f'ls -la "{cwd_s}" | cat', "command_pipeline_not_allowed"),
                (f'ls -la "{cwd_s}" | head | head', "command_pipeline_not_allowed"),
                (f'ls -la "{cwd_s}/linkdir"', "link_or_reparse_point" if has_symlink else "outside_cwd"),
            ]:
                check(command, False, fragment)

            if has_symlink:
                check(f'ls -la "{cwd_s}/link.py"', False, "link_or_reparse_point")
                check(f'find "{cwd_s}/linkdir" -maxdepth 2 -type f', False, "link_or_reparse_point")
                check(f'head -n 5 "{cwd_s}/link.py"', False, "link_or_reparse_point")
            if has_hardlink:
                check(f'ls -la "{cwd_s}/hard.py"', False, "hardlink")
                check(f'head -n 5 "{cwd_s}/hard.py"', False, "hardlink")

            ok, reason = hybrid.evaluate_project_preauth(
                "Bash", {"command": f'ls -la "{cwd_s}"', "timeout": 5}, cwd_s
            )
            self.assertFalse(ok)
            self.assertIn("unexpected_arguments", reason)
            real_command = (
                f'ls -la "{cwd_s}" && find "{cwd_s}" '
                "-maxdepth 2 -type f | head -80"
            )
            ok, reason = hybrid.evaluate_project_preauth(
                "Bash",
                {
                    "command": real_command,
                    "description": "列出 sandbox-project 目录并查找两层内文件",
                },
                cwd_s,
            )
            self.assertTrue(ok, reason)
            self.assertEqual(reason, "safe_readonly_command")
            # Description is never parsed as part of the command.
            ok, reason = hybrid.evaluate_project_preauth(
                "Bash",
                {
                    "command": real_command,
                    "description": "list files; $(id) `ignored` > not-executed",
                },
                cwd_s,
            )
            self.assertTrue(ok, reason)
            ok, reason = hybrid.evaluate_project_preauth(
                "Bash",
                {"command": real_command, "description": "x" * 512},
                cwd_s,
            )
            self.assertTrue(ok, reason)
            for description, fragment in [
                ("", "invalid_bash_description"),
                ("   ", "invalid_bash_description"),
                (None, "invalid_bash_description"),
                (123, "invalid_bash_description"),
                (True, "invalid_bash_description"),
                (["x"], "invalid_bash_description"),
                ({"x": "y"}, "invalid_bash_description"),
                ("line\nbreak", "unsafe_bash_description"),
                ("tab\tchar", "unsafe_bash_description"),
                ("nul\x00char", "unsafe_bash_description"),
                ("\u202e反向", "unsafe_bash_description"),
                ("x" * 513, "bash_description_too_long"),
            ]:
                ok, reason = hybrid.evaluate_project_preauth(
                    "Bash",
                    {"command": real_command, "description": description},
                    cwd_s,
                )
                self.assertFalse(ok, (description, reason))
                self.assertIn(fragment, reason, (description, reason))
            for extra in (
                {"timeout": 5},
                {"cwd": str(outer_path)},
                {"env": {"A": "B"}},
                {"shell": True},
            ):
                ok, reason = hybrid.evaluate_project_preauth(
                    "Bash",
                    {"command": real_command, "description": "safe", **extra},
                    cwd_s,
                )
                self.assertFalse(ok, (extra, reason))
                self.assertIn("unexpected_arguments", reason)
            ok, reason = hybrid.evaluate_project_preauth(
                "Bash",
                {"description": "missing command"},
                cwd_s,
            )
            self.assertFalse(ok)
            self.assertIn("unexpected_arguments", reason)
            ok, reason = hybrid.evaluate_project_preauth(
                "Bash",
                {"command": "git status", "description": "keep manual"},
                cwd_s,
            )
            self.assertFalse(ok)
            self.assertIn("git_requires_manual_review", reason)
            ok, reason = hybrid.evaluate_project_preauth(
                "Bash", {"command": "ls " + ("a" * 5000)}, cwd_s
            )
            self.assertFalse(ok)
            self.assertIn("command_too_long", reason)

    def test_request_consistency_and_tool_name_rules(self) -> None:
        raw = {"file_path": "/tmp/a.py"}
        self.assertEqual(
            hybrid.check_request_consistency("Read", raw, None),
            (True, "consistent"),
        )
        stored_ok = {
            "_metaToolName": "Read",
            "rawInput": {"file_path": "/tmp/a.py"},
        }
        self.assertEqual(
            hybrid.check_request_consistency("Read", raw, stored_ok),
            (True, "consistent"),
        )
        self.assertEqual(
            hybrid.check_request_consistency(
                "Write", raw, {"_metaToolName": "Read", "rawInput": raw}
            ),
            (False, "tool_name_mismatch"),
        )
        self.assertEqual(
            hybrid.check_request_consistency(
                "Read", raw, {"rawInput": {"file_path": "/tmp/b.py"}}
            ),
            (False, "raw_input_mismatch"),
        )
        self.assertEqual(
            hybrid.check_request_consistency(
                "Read",
                {"file_path": "/tmp/a.py", "offset": 1},
                {"rawInput": {"file_path": "/tmp/a.py", "offset": True}},
            ),
            (False, "raw_input_mismatch"),
        )
        self.assertEqual(
            hybrid.check_request_consistency(
                "Read", raw, {"_rawInputTooLarge": True}
            ),
            (False, "raw_input_truncated"),
        )
        bash_raw = {"command": "ls -la /tmp", "description": "list /tmp"}
        self.assertEqual(
            hybrid.check_request_consistency(
                "Bash", bash_raw, {"rawInput": dict(bash_raw)}
            ),
            (True, "consistent"),
        )
        self.assertEqual(
            hybrid.check_request_consistency(
                "Bash",
                bash_raw,
                {"rawInput": {"command": "ls -la /tmp", "description": "other"}},
            ),
            (False, "raw_input_mismatch"),
        )
        self.assertEqual(
            hybrid.check_request_consistency(None, raw, None),
            (False, "tool_name_missing"),
        )
        self.assertEqual(
            hybrid.check_request_consistency("Read", None, None),
            (False, "raw_input_missing"),
        )
        self.assertEqual(
            hybrid.check_request_consistency("Read", "x", None),
            (False, "raw_input_missing"),
        )
        self.assertIsNone(
            hybrid.request_tool_name(
                {"codebuddy.ai/toolName": "Read"},
                {"_meta": {"codebuddy.ai/toolName": 123}},
            )
        )
        self.assertIsNone(
            hybrid.request_tool_name(
                {"codebuddy.ai/toolName": "Read"},
                {"_meta": {"codebuddy.ai/toolName": ""}},
            )
        )
        self.assertEqual(
            hybrid.request_tool_name(
                {"codebuddy.ai/toolName": "Read"},
                {"_meta": {"codebuddy.ai/toolName": "Read"}},
            ),
            "Read",
        )

    def _project_client(
        self,
        control: Path,
        *,
        tool: str,
        raw_input: dict[str, Any],
        preauth: str = "project",
        approval: str = "hybrid",
        channel: str | None = "client",
        extra_env: dict[str, str] | None = None,
    ) -> tuple[McpClient, dict[str, Path]]:
        env = {
            "CB_BATON_PREAUTH": preauth,
            "CB_MOCK_PERMISSION_TOOL": tool,
            "CB_MOCK_PERMISSION_RAW_INPUT": json.dumps(raw_input),
        }
        if channel is not None:
            env["CB_BATON_APPROVAL_CHANNEL"] = channel
        if extra_env:
            env.update(extra_env)
        return dialog_client(
            control,
            approval=approval,
            mode="deny",
            timeout="5",
            extra_env=env,
        )

    def test_project_preauth_e2e_auto_allow_and_health(self) -> None:
        # Read source, new Write source, Edit source and safe Bash combo are
        # auto-approved once each with no elicitation and no native dialog.
        cases: list[tuple[str, dict[str, Any], bool, str]] = [
            (
                "Read",
                {"file_path": "{cwd}/app.py"},
                True,
                "preauth_project:safe_read_source",
            ),
            (
                "Write",
                {"file_path": "{cwd}/new_src.py", "content": "x = 1\n"},
                False,
                "preauth_project:new_safe_source",
            ),
            (
                "Edit",
                {
                    "file_path": "{cwd}/edit_me.py",
                    "old_string": "value = 1",
                    "new_string": "value = 2",
                },
                True,
                "preauth_project:safe_edit_source",
            ),
            (
                "Bash",
                {
                    "command": 'ls -la "{cwd}" && find "{cwd}" -maxdepth 3 -name "T30*" -o -maxdepth 2 -type f | head -80'
                },
                False,
                "preauth_project:safe_readonly_command",
            ),
        ]
        for index, (tool, raw_input, create_edit_file, expected_reason) in enumerate(cases):
            with self.subTest(tool=tool), tempfile.TemporaryDirectory(
                prefix=f"cb-baton-preauth-e2e-{index}-"
            ) as control:
                client, files = self._project_client(
                    Path(control), tool=tool, raw_input=raw_input
                )
                try:
                    client.initialize({"elicitation": {"form": {}}})
                    (client.project / "app.py").write_text(
                        "def main():\n    print(1)\n", encoding="utf-8"
                    )
                    if create_edit_file:
                        (client.project / "edit_me.py").write_text(
                            "value = 1\nother = 3\n", encoding="utf-8"
                        )
                    payload, err = client.call_tool(
                        "cb_dispatch",
                        {
                            "task": "[permission-custom] project preauth",
                            "wait_timeout_s": 5,
                        },
                    )
                    self.assertFalse(err, payload)
                    self.assertEqual(payload["state"], "completed", payload)
                    self.assertEqual(
                        payload["approval"]["decision"], "auto_allow_once", payload
                    )
                    self.assertEqual(
                        payload["approval"]["reason"], expected_reason, payload
                    )
                    self.assertEqual(payload["approval"]["option_id"], "allow-once")
                    self.assertEqual(client.elicitation_requests, [])
                    self.assertEqual(dialog_captures(files["capture"]), [])
                    health, _ = client.call_tool("cb_health", {"probe": False})
                    approval = health["approval"]
                    self.assertEqual(approval["preauth"]["setting"], "project")
                    self.assertTrue(approval["preauth"]["enabled"])
                    self.assertTrue(approval["preauth"]["strict_request_match"])
                    self.assertTrue(approval["preauth"]["auto_allow_source_read"])
                    self.assertTrue(approval["preauth"]["auto_allow_new_small_source_write"])
                    self.assertTrue(approval["preauth"]["auto_allow_unique_source_edit"])
                    self.assertTrue(approval["preauth"]["auto_allow_readonly_ls_find_head"])
                    self.assertFalse(approval["preauth"]["auto_allow_git_status_diff"])
                    self.assertEqual(approval["preauth"]["git_status_diff"], "manual_only")
                    self.assertIn(".py", approval["preauth"]["allowed_read_extensions"])
                    self.assertEqual(approval["preauth"]["readonly_commands"], ["ls", "find", "head"])
                    self.assertTrue(approval["policy"]["project_preauth"])
                    self.assertTrue(approval["policy"]["auto_allow_source_read"])
                    self.assertFalse(approval["policy"]["git_auto_allow"])
                    self.assertIn(".ts", approval["policy"]["allowed_source_extensions"])
                    self.assertEqual(approval["channel"], "client")
                    self.assertFalse(approval["native_dialog_allowed"])
                finally:
                    client.close()

    def test_project_preauth_default_off_and_mode_channel_gating(self) -> None:
        # Default off: a .py Read is NOT auto-approved; it uses the client form.
        with tempfile.TemporaryDirectory(prefix="cb-baton-preauth-off-") as control:
            client, files = self._project_client(
                Path(control),
                tool="Read",
                raw_input={"file_path": "{cwd}/app.py"},
                preauth="off",
            )
            try:
                client.initialize({"elicitation": {"form": {}}})
                (client.project / "app.py").write_text("print(1)\n", encoding="utf-8")
                client.elicitation_handler = lambda request: {
                    "action": "accept",
                    "content": {"allow_once": True},
                }
                payload, err = client.call_tool(
                    "cb_dispatch",
                    {"task": "[permission-custom] default off", "wait_timeout_s": 5},
                )
                self.assertFalse(err, payload)
                self.assertEqual(payload["state"], "completed")
                self.assertEqual(payload["approval"]["decision"], "allow_once")
                self.assertEqual(payload["approval"]["reason"], "user_allowed_once")
                self.assertEqual(len(client.elicitation_requests), 1)
                self.assertEqual(dialog_captures(files["capture"]), [])
                health, _ = client.call_tool("cb_health", {"probe": False})
                self.assertFalse(health["approval"]["preauth"]["enabled"])
                self.assertEqual(health["approval"]["preauth"]["setting"], "off")
                self.assertFalse(health["approval"]["policy"]["project_preauth"])
            finally:
                client.close()

        # native mode + client channel + project: preauth must stay disabled.
        with tempfile.TemporaryDirectory(prefix="cb-baton-preauth-native-") as control:
            client, files = self._project_client(
                Path(control),
                tool="Read",
                raw_input={"file_path": "{cwd}/app.py"},
                approval="native",
                channel="client",
            )
            try:
                client.initialize({"elicitation": {"form": {}}})
                (client.project / "app.py").write_text("print(1)\n", encoding="utf-8")
                client.elicitation_handler = lambda request: {
                    "action": "accept",
                    "content": {"allow_once": True},
                }
                payload, err = client.call_tool(
                    "cb_dispatch",
                    {"task": "[permission-custom] native gating", "wait_timeout_s": 5},
                )
                self.assertFalse(err, payload)
                self.assertEqual(payload["state"], "completed")
                self.assertEqual(payload["approval"]["decision"], "allow_once")
                self.assertEqual(payload["approval"]["reason"], "user_allowed_once")
                self.assertEqual(len(client.elicitation_requests), 1)
                health, _ = client.call_tool("cb_health", {"probe": False})
                self.assertFalse(health["approval"]["preauth"]["enabled"])
                self.assertFalse(health["approval"]["policy"]["project_preauth"])
            finally:
                client.close()

        # hybrid + auto channel + project: also must stay disabled (client required).
        with tempfile.TemporaryDirectory(prefix="cb-baton-preauth-auto-") as control:
            client, files = self._project_client(
                Path(control),
                tool="Read",
                raw_input={"file_path": "{cwd}/app.py"},
                channel=None,
            )
            try:
                client.initialize({"elicitation": {"form": {}}})
                (client.project / "app.py").write_text("print(1)\n", encoding="utf-8")
                client.elicitation_handler = lambda request: {
                    "action": "accept",
                    "content": {"allow_once": True},
                }
                payload, err = client.call_tool(
                    "cb_dispatch",
                    {"task": "[permission-custom] auto gating", "wait_timeout_s": 5},
                )
                self.assertFalse(err, payload)
                self.assertEqual(payload["state"], "completed")
                self.assertEqual(payload["approval"]["decision"], "allow_once")
                self.assertEqual(payload["approval"]["reason"], "user_allowed_once")
                self.assertEqual(len(client.elicitation_requests), 1)
                health, _ = client.call_tool("cb_health", {"probe": False})
                self.assertFalse(health["approval"]["preauth"]["enabled"])
                self.assertEqual(health["approval"]["channel"], "auto")
            finally:
                client.close()

    def test_project_preauth_manual_fallback_and_strict_matching(self) -> None:
        # Unsafe commands and mismatched meta/stored input must still go to the
        # client form, never auto-allow and never call native dialog.
        cases: list[tuple[str, dict[str, Any], dict[str, str]]] = [
            (
                "Read",
                {"file_path": "{cwd}/config.py"},
                {},
            ),
            (
                "Bash",
                {"command": 'ls -la "{cwd}" && git status'},
                {},
            ),
            (
                "Bash",
                {"command": 'ls -la "{cwd}"; rm -rf "{cwd}/src"'},
                {},
            ),
            (
                "Read",
                {"file_path": "{cwd}/app.py"},
                {"CB_MOCK_PERMISSION_CONFLICT_TOOL": "Write"},
            ),
            (
                "Read",
                {"file_path": "{cwd}/app.py"},
                {
                    "CB_MOCK_PERMISSION_STORED_RAW_INPUT": json.dumps(
                        {"file_path": "{cwd}/other.py"}
                    )
                },
            ),
            (
                "Read",
                {"file_path": "{cwd}/app.py"},
                {"CB_MOCK_PERMISSION_STORED_TOOL": "Write"},
            ),
        ]
        for index, (tool, raw_input, extra_env) in enumerate(cases):
            with self.subTest(case=index), tempfile.TemporaryDirectory(
                prefix=f"cb-baton-preauth-manual-{index}-"
            ) as control:
                client, files = self._project_client(
                    Path(control),
                    tool=tool,
                    raw_input=raw_input,
                    extra_env=extra_env,
                )
                try:
                    client.initialize({"elicitation": {"form": {}}})
                    (client.project / "app.py").write_text(
                        "print(1)\n", encoding="utf-8"
                    )
                    (client.project / "config.py").write_text(
                        "x = 1\n", encoding="utf-8"
                    )
                    (client.project / "src").mkdir()
                    client.elicitation_handler = lambda request: {
                        "action": "accept",
                        "content": {"allow_once": True},
                    }
                    payload, err = client.call_tool(
                        "cb_dispatch",
                        {
                            "task": "[permission-custom] manual required",
                            "wait_timeout_s": 5,
                        },
                    )
                    self.assertFalse(err, payload)
                    self.assertEqual(payload["state"], "completed", payload)
                    self.assertEqual(
                        payload["approval"]["decision"], "allow_once", payload
                    )
                    self.assertEqual(
                        payload["approval"]["reason"], "user_allowed_once", payload
                    )
                    self.assertEqual(len(client.elicitation_requests), 1)
                    self.assertEqual(dialog_captures(files["capture"]), [])
                finally:
                    client.close()

        # Multiple allow_once options: fail closed, no auto, no form/dialog.
        with tempfile.TemporaryDirectory(prefix="cb-baton-preauth-ambig-") as control:
            client, files = self._project_client(
                Path(control),
                tool="Read",
                raw_input={"file_path": "{cwd}/app.py"},
                extra_env={"CB_MOCK_PERMISSION_AMBIGUOUS": "1"},
            )
            try:
                client.initialize({"elicitation": {"form": {}}})
                (client.project / "app.py").write_text(
                    "print(1)\n", encoding="utf-8"
                )
                payload, err = client.call_tool(
                    "cb_dispatch",
                    {"task": "[permission-custom] ambiguous", "wait_timeout_s": 5},
                )
                self.assertFalse(err, payload)
                self.assertEqual(payload["state"], "failed")
                self.assertEqual(payload["error"]["code"], "approval_required")
                self.assertEqual(payload["approval"]["decision"], "reject")
                self.assertIn("ambiguous_options", payload["approval"]["reason"])
                self.assertEqual(client.elicitation_requests, [])
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()

    def test_project_preauth_bash_description_real_format_and_malicious_fields(
        self,
    ) -> None:
        real_command = (
            'ls -la "{cwd}" && find "{cwd}" -maxdepth 2 -type f | head -80'
        )
        real_description = "列出 sandbox-project 目录并查找两层内文件"
        # Actual CLI 2.191.3 rawInput shape: command + description.
        with tempfile.TemporaryDirectory(prefix="cb-baton-preauth-desc-real-") as control:
            client, files = self._project_client(
                Path(control),
                tool="Bash",
                raw_input={
                    "command": real_command,
                    "description": real_description,
                },
            )
            try:
                client.initialize({"elicitation": {"form": {}}})
                (client.project / "app.py").write_text(
                    "print(1)\n", encoding="utf-8"
                )
                payload, err = client.call_tool(
                    "cb_dispatch",
                    {
                        "task": "[permission-custom] real bash description",
                        "wait_timeout_s": 5,
                    },
                )
                self.assertFalse(err, payload)
                self.assertEqual(payload["state"], "completed", payload)
                self.assertEqual(
                    payload["approval"]["decision"], "auto_allow_once", payload
                )
                self.assertEqual(
                    payload["approval"]["reason"],
                    "preauth_project:safe_readonly_command",
                    payload,
                )
                self.assertEqual(payload["approval"]["option_id"], "allow-once")
                self.assertEqual(client.elicitation_requests, [])
                self.assertEqual(dialog_captures(files["capture"]), [])
                health, _ = client.call_tool("cb_health", {"probe": False})
                self.assertEqual(
                    health["approval"]["preauth"]["max_bash_description_chars"],
                    512,
                )
            finally:
                client.close()

        # Malicious/malformed description and extra fields must continue to
        # human confirmation through the client form, never auto-allow.
        manual_cases: list[tuple[str, dict[str, Any], dict[str, str]]] = [
            (
                "extra_timeout",
                {
                    "command": real_command,
                    "description": real_description,
                    "timeout": 5000,
                },
                {},
            ),
            (
                "extra_cwd",
                {
                    "command": real_command,
                    "description": real_description,
                    "cwd": "/tmp",
                },
                {},
            ),
            (
                "description_control",
                {"command": real_command, "description": "bad\nline"},
                {},
            ),
            (
                "description_non_string",
                {"command": real_command, "description": 123},
                {},
            ),
            (
                "description_too_long",
                {"command": real_command, "description": "x" * 513},
                {},
            ),
            (
                "stored_description_mismatch",
                {"command": real_command, "description": real_description},
                {
                    "CB_MOCK_PERMISSION_STORED_RAW_INPUT": json.dumps(
                        {
                            "command": real_command,
                            "description": "different stored description",
                        }
                    )
                },
            ),
        ]
        for name, raw_input, extra_env in manual_cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory(
                prefix=f"cb-baton-preauth-desc-{name}-"
            ) as control:
                client, files = self._project_client(
                    Path(control),
                    tool="Bash",
                    raw_input=raw_input,
                    extra_env=extra_env,
                )
                try:
                    client.initialize({"elicitation": {"form": {}}})
                    client.elicitation_handler = lambda request: {
                        "action": "accept",
                        "content": {"allow_once": True},
                    }
                    payload, err = client.call_tool(
                        "cb_dispatch",
                        {
                            "task": "[permission-custom] manual description",
                            "wait_timeout_s": 5,
                        },
                    )
                    self.assertFalse(err, payload)
                    self.assertEqual(payload["state"], "completed", payload)
                    self.assertEqual(
                        payload["approval"]["decision"], "allow_once", payload
                    )
                    self.assertEqual(
                        payload["approval"]["reason"], "user_allowed_once", payload
                    )
                    self.assertEqual(len(client.elicitation_requests), 1)
                    self.assertEqual(dialog_captures(files["capture"]), [])
                finally:
                    client.close()

        # Wrong session: fail closed, never auto.
        with tempfile.TemporaryDirectory(prefix="cb-baton-preauth-session-") as control:
            client, files = self._project_client(
                Path(control),
                tool="Read",
                raw_input={"file_path": "{cwd}/app.py"},
                extra_env={"CB_MOCK_PERMISSION_WRONG_SESSION": "1"},
            )
            try:
                client.initialize({"elicitation": {"form": {}}})
                (client.project / "app.py").write_text(
                    "print(1)\n", encoding="utf-8"
                )
                payload, err = client.call_tool(
                    "cb_dispatch",
                    {"task": "[permission-custom] wrong session", "wait_timeout_s": 5},
                )
                self.assertFalse(err, payload)
                self.assertEqual(payload["state"], "failed")
                self.assertEqual(payload["error"]["code"], "approval_required")
                self.assertEqual(payload["approval"]["decision"], "cancelled")
                self.assertIn("session_mismatch", payload["approval"]["reason"])
                self.assertEqual(client.elicitation_requests, [])
                self.assertEqual(dialog_captures(files["capture"]), [])
            finally:
                client.close()


if __name__ == "__main__":
    unittest.main()
