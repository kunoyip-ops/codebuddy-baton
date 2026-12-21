"""Offline tests for ACP prompt guidance in hybrid+silent+project mode.

Only the local mock ACP backend is used; no real CLI, dialog or network.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for entry in (str(ROOT), str(TESTS_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from cb_baton import interactive  # noqa: E402
from cb_baton.manager import (  # noqa: E402
    SILENT_PROJECT_GUIDANCE,
    SILENT_PROJECT_GUIDANCE_HEADER,
)
from test_mcp_mock import McpClient  # noqa: E402

INTERACTIVE_HEADER = "[CodeBuddy Baton 交互式问答约定]"
ANSWER_HEADER = "[CodeBuddy Baton 交互式问答回答]"
CONTRACT = interactive.build_contract(max_json_chars=4000)
TASK = "[echo-prompt] silent project guidance probe"


def make_client(
    *, approval: str, channel: str, preauth: str, extra_env: dict[str, str] | None = None
) -> McpClient:
    env = {
        "CB_BATON_APPROVAL": approval,
        "CB_BATON_APPROVAL_CHANNEL": channel,
        "CB_BATON_PREAUTH": preauth,
        "CB_BATON_CANCEL_GRACE_S": "2",
        "CB_BATON_KILL_GRACE_S": "0.2",
    }
    if extra_env:
        env.update(extra_env)
    client = McpClient(env)
    client.initialize()
    return client


def echoed_prompt(final_text: str) -> str:
    begin = "RECEIVED_PROMPT_BEGIN\n"
    end = "\nRECEIVED_PROMPT_END"
    if not (final_text.startswith(begin) and final_text.endswith(end)):
        raise AssertionError(f"unexpected echoed prompt: {final_text!r}")
    return final_text[len(begin) : -len(end)]


def user_texts(client: McpClient, session_id: str) -> list[str]:
    session, err = client.call_tool(
        "cb_read_session", {"session_id": session_id, "last": 20}
    )
    if err:
        raise AssertionError(f"cb_read_session failed: {session!r}")
    return [
        item["text"] for item in session["messages"] if item.get("role") == "user"
    ]


class SilentProjectGuidanceTests(unittest.TestCase):
    def test_in_place_does_not_request_shell_tests(self):
        client = make_client(approval="hybrid", channel="silent", preauth="project")
        self.addCleanup(client.close)
        r, err = client.call_tool("cb_dispatch", {"task": TASK, "delivery": "in_place", "wait_timeout_s": 5})
        self.assertFalse(err, r)
        self.assertNotIn("自行运行必要的自测", r["final_text"])
        self.assertIn("仅做只读复核", r["final_text"])

    def test_target_mode_first_prompt_injects_once_and_keeps_raw_record(self) -> None:
        client = make_client(approval="hybrid", channel="silent", preauth="project")
        try:
            result, err = client.call_tool(
                "cb_dispatch", {"task": TASK, "wait_timeout_s": 5}
            )
            self.assertFalse(err, result)
            self.assertEqual(result["state"], "completed", result)
            prompt = echoed_prompt(result["final_text"])

            self.assertEqual(prompt.count(SILENT_PROJECT_GUIDANCE), 1)
            self.assertEqual(prompt.count(SILENT_PROJECT_GUIDANCE_HEADER), 1)
            self.assertEqual(prompt.count(TASK), 1)
            self.assertLess(
                prompt.index(TASK), prompt.index(SILENT_PROJECT_GUIDANCE_HEADER)
            )
            self.assertNotIn(INTERACTIVE_HEADER, prompt)
            for needle in (
                "cwd已定位",
                "cd",
                "git status",
                "echo",
                "链式",
                "管道",
                "Read/Edit/Write",
                "ls、find、head",
                "单独执行",
                "合规只读",
                "必须带明确绝对路径",
                "拆解",
                "绕过",
                "立即停止",
                "不要重试",
            ):
                self.assertIn(needle, prompt)

            # The transcript keeps only the original task, never the injected
            # guidance or any interactive protocol text.
            users = user_texts(client, result["session_id"])
            self.assertEqual(users, [TASK])
            self.assertTrue(
                all(SILENT_PROJECT_GUIDANCE_HEADER not in text for text in users)
            )
            self.assertTrue(all(INTERACTIVE_HEADER not in text for text in users))
        finally:
            client.close()

    def test_target_mode_injects_once_into_interactive_prompt_and_preserves_format(
        self,
    ) -> None:
        task = "[echo-prompt] interactive silent project probe"
        client = make_client(approval="hybrid", channel="silent", preauth="project")
        try:
            result, err = client.call_tool(
                "cb_dispatch",
                {"task": task, "interactive": True, "wait_timeout_s": 5},
            )
            self.assertFalse(err, result)
            self.assertEqual(result["state"], "completed", result)
            prompt = echoed_prompt(result["final_text"])

            self.assertEqual(prompt.count(SILENT_PROJECT_GUIDANCE), 1)
            self.assertEqual(prompt.count(SILENT_PROJECT_GUIDANCE_HEADER), 1)
            self.assertEqual(prompt.count(INTERACTIVE_HEADER), 1)
            self.assertEqual(prompt.count(CONTRACT), 1)
            self.assertTrue(prompt.rstrip().endswith(CONTRACT))
            self.assertLess(
                prompt.index(SILENT_PROJECT_GUIDANCE_HEADER),
                prompt.index(INTERACTIVE_HEADER),
            )
            self.assertEqual(user_texts(client, result["session_id"]), [task])
        finally:
            client.close()

    def test_target_mode_injects_into_interactive_answer_continuation_once(self) -> None:
        task = "[question] answer continuation probe"
        client = make_client(approval="hybrid", channel="silent", preauth="project")
        try:
            asked, err = client.call_tool(
                "cb_dispatch",
                {"task": task, "interactive": True, "wait_timeout_s": 5},
            )
            self.assertFalse(err, asked)
            self.assertEqual(asked["state"], "needs_input", asked)
            client.call_tool(
                "cb_answer", {"run_id": asked["run_id"], "option": "a"}
            )
            waited, _ = client.call_tool(
                "cb_wait", {"run_id": asked["run_id"], "timeout_s": 5}
            )
            answer_run = waited["ended"][0]
            self.assertEqual(answer_run["state"], "completed", answer_run)
            # The mock echoes the continuation prompt with its MOCK_OK prefix.
            prompt = answer_run["final_text"]

            self.assertEqual(prompt.count(SILENT_PROJECT_GUIDANCE), 1)
            self.assertEqual(prompt.count(SILENT_PROJECT_GUIDANCE_HEADER), 1)
            self.assertEqual(prompt.count(INTERACTIVE_HEADER), 1)
            self.assertEqual(prompt.count(CONTRACT), 1)
            self.assertTrue(prompt.rstrip().endswith(CONTRACT))
            self.assertIn(ANSWER_HEADER, prompt)
            self.assertIn("用户回答: 方案 A (id=a)", prompt)
            self.assertLess(
                prompt.index(SILENT_PROJECT_GUIDANCE_HEADER),
                prompt.index(INTERACTIVE_HEADER),
            )

            users = user_texts(client, asked["session_id"])
            self.assertEqual(
                users, [task, "[回答] 方案 A (id=a)"]
            )
            self.assertTrue(
                all(SILENT_PROJECT_GUIDANCE_HEADER not in text for text in users)
            )
            self.assertTrue(all(INTERACTIVE_HEADER not in text for text in users))
        finally:
            client.close()

    def test_target_mode_injects_into_idle_session_followup_once(self) -> None:
        client = make_client(approval="hybrid", channel="silent", preauth="project")
        try:
            first, err = client.call_tool(
                "cb_dispatch", {"task": "[echo-prompt] first turn", "wait_timeout_s": 5}
            )
            self.assertFalse(err, first)
            self.assertEqual(first["state"], "completed", first)

            followup_task = "[echo-prompt] idle followup"
            queued, err = client.call_tool(
                "cb_send",
                {"task": followup_task, "session_id": first["session_id"]},
            )
            self.assertFalse(err, queued)
            waited, _ = client.call_tool(
                "cb_wait", {"run_id": queued["run_id"], "timeout_s": 5}
            )
            run = waited["ended"][0]
            self.assertEqual(run["state"], "completed", run)
            prompt = echoed_prompt(run["final_text"])
            self.assertEqual(prompt.count(SILENT_PROJECT_GUIDANCE), 1)
            self.assertEqual(prompt.count(SILENT_PROJECT_GUIDANCE_HEADER), 1)
            self.assertIn(followup_task, prompt)
            self.assertNotIn(INTERACTIVE_HEADER, prompt)
            self.assertEqual(
                user_texts(client, first["session_id"]),
                ["[echo-prompt] first turn", followup_task],
            )
        finally:
            client.close()

    def test_target_mode_does_not_duplicate_existing_guidance(self) -> None:
        task = TASK + SILENT_PROJECT_GUIDANCE
        client = make_client(approval="hybrid", channel="silent", preauth="project")
        try:
            result, err = client.call_tool(
                "cb_dispatch", {"task": task, "wait_timeout_s": 5}
            )
            self.assertFalse(err, result)
            self.assertEqual(result["state"], "completed", result)
            prompt = echoed_prompt(result["final_text"])
            self.assertEqual(prompt.count(SILENT_PROJECT_GUIDANCE), 1)
            self.assertEqual(prompt.count(SILENT_PROJECT_GUIDANCE_HEADER), 1)
        finally:
            client.close()

    def test_non_target_modes_keep_prompt_format_untouched(self) -> None:
        cases = [
            ("hybrid", "client", "project", False),
            ("hybrid", "auto", "project", False),
            ("hybrid", "silent", "off", False),
            ("native", "silent", "project", False),
            ("reject", "silent", "project", False),
            ("hybrid", "client", "project", True),
        ]
        for approval, channel, preauth, is_interactive in cases:
            with self.subTest(
                approval=approval,
                channel=channel,
                preauth=preauth,
                interactive=is_interactive,
            ):
                client = make_client(
                    approval=approval, channel=channel, preauth=preauth
                )
                try:
                    task = "[echo-prompt] non-target probe"
                    args = {"task": task, "wait_timeout_s": 5}
                    if is_interactive:
                        args["interactive"] = True
                    result, err = client.call_tool("cb_dispatch", args)
                    self.assertFalse(err, result)
                    self.assertEqual(result["state"], "completed", result)
                    prompt = echoed_prompt(result["final_text"])

                    self.assertNotIn(SILENT_PROJECT_GUIDANCE_HEADER, prompt)
                    self.assertNotIn(SILENT_PROJECT_GUIDANCE, prompt)
                    if is_interactive:
                        self.assertEqual(prompt.count(INTERACTIVE_HEADER), 1)
                        self.assertEqual(prompt.count(CONTRACT), 1)
                        self.assertTrue(prompt.rstrip().endswith(CONTRACT))
                        self.assertEqual(
                            prompt, task.rstrip() + "\n" + CONTRACT
                        )
                    else:
                        # Non-target prompts remain byte-for-byte word-for-word
                        # identical to the original task.
                        self.assertEqual(prompt, task)
                    self.assertEqual(
                        user_texts(client, result["session_id"]), [task]
                    )
                finally:
                    client.close()

    def test_target_mode_still_rejects_and_does_not_retry_or_reroute(self) -> None:
        command = "cd . && git status --short && echo ready && ls"
        client = make_client(
            approval="hybrid",
            channel="silent",
            preauth="project",
            extra_env={
                "CB_MOCK_PERMISSION_TOOL": "Bash",
                "CB_MOCK_PERMISSION_RAW_INPUT": json.dumps({"command": command}),
            },
        )
        try:
            task = "[permission-custom] silent preflight"
            result, err = client.call_tool(
                "cb_dispatch", {"task": task, "wait_timeout_s": 5}
            )
            self.assertFalse(err, result)
            self.assertEqual(result["state"], "failed", result)
            self.assertEqual(result["error"]["code"], "approval_required")
            self.assertEqual(result["approval"]["decision"], "reject")
            self.assertEqual(
                result["approval"]["reason"], "silent_reject:unsupported_command"
            )
            self.assertEqual(result["silent_rejection"], {"reason": "silent_reject:unsupported_command", "retry": False})
            # Exactly one approval request and no automatic re-dispatch.
            self.assertNotIn("approval_count", result)
            self.assertEqual(client.elicitation_requests, [])
            self.assertEqual(user_texts(client, result["session_id"]), [task])
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
