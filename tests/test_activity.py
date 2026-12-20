import json
import unittest
from types import SimpleNamespace
from cb_baton.activity import capabilities, delegation
from cb_baton.manager import Run
from test_mcp_mock import McpClient


class ActivityTests(unittest.TestCase):
    def test_explicit_boolean_caps_only(self):
        caps = capabilities({"agentCapabilities": {
            "multitaskSupport": True, "delegateToolsSupport": "true",
            "mainAgentSupport": False, "_meta": {"private": "secret"}}})
        self.assertEqual(caps, {"multitaskSupport": True, "delegateToolsSupport": None,
                                "mainAgentSupport": False})

    def test_updates_dedup_and_no_untrusted_fields(self):
        r = Run(SimpleNamespace(), SimpleNamespace(), 0)
        for update in [
            {"toolCallId":"a","_meta":{"codebuddy.ai/toolName":"Task"},
             "status":"in_progress","rawInput":{"prompt":"secret"}},
            {"toolCallId":"a","status":"completed"},
            {"toolCallId":"b","title":"Task secret"},
            {"toolCallId":"c","name":"Agent","status":"secret"},
            {"toolCallId":"d","name":"Read","_meta":{"codebuddy.ai/toolName":"Task"}},
        ]:
            r._apply_tool_update("tool_call_update", update)
        result = delegation(r)
        self.assertEqual(result["observed_calls"], 2)
        self.assertEqual(result["by_status"], {"completed":1, "unknown":1})
        self.assertNotIn("secret", json.dumps(result))
        self.assertIsNone(result["agent_count"])
        r.tool_calls_seen += 1
        self.assertTrue(delegation(r)["window_truncated"])

    def test_swarm_request_is_not_agent_evidence(self):
        c = McpClient()
        self.addCleanup(c.close)
        c.initialize()
        sent, err = c.call_tool("cb_dispatch", {"team":True, "new_session":True,
                                "task":"[team] sample", "wait_timeout_s":5})
        self.assertFalse(err, sent)
        row, err = c.call_tool("cb_call", {"name":"cb_session_activity",
                              "arguments":{"session_id":sent["session_id"]}})
        self.assertFalse(err, row)
        self.assertEqual(row["delegation"]["run_id"], sent["run_id"])
        self.assertEqual(row["delegation"]["observed_calls"], 0)
        self.assertIsNone(row["delegation"]["agent_count"])
