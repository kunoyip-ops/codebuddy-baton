"""Offline tests for checks, team mode, structured Q&A and interrupt mode.

Uses only the local mock ACP backend and the test-only fake dialog server;
never invokes a real CLI, touches external configuration or uses the network.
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

from cb_baton.config import load_config  # noqa: E402
from cb_baton import interactive  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
