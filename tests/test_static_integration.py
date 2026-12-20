"""Exercise the MCP boundary with mock ACP; never start project code."""
import os
import unittest
from test_mcp_mock import McpClient


class StaticIntegration(unittest.TestCase):
    def client(self, preauth="project"):
        client = McpClient({"CB_BATON_APPROVAL": "hybrid",
                            "CB_BATON_APPROVAL_CHANNEL": "silent",
                            "CB_BATON_PREAUTH": preauth})
        self.addCleanup(client.close)
        client.initialize()
        return client

    def dispatch(self, client, checks):
        result, err = client.call_tool("cb_dispatch", {
            "task": "offline static verification", "checks": checks, "wait_timeout_s": 10})
        self.assertFalse(err, result)
        self.assertFalse(client.elicitation_requests)
        return result

    @unittest.skipUnless(os.name == "posix", "requires safe directory descriptors")
    def test_static_no_execution(self):
        c = self.client()
        (c.project / "demo.py").write_text("open('executed', 'w').close()\n")
        data = c.project / "sample.json"
        data.write_text('{"valid": true}')
        result = self.dispatch(c, ["builtin:python-syntax", "builtin:json"])
        self.assertEqual(result["state"], "completed", result)
        self.assertTrue(result["checks_ok"])
        self.assertEqual(len(result["checks"]), 2)
        self.assertFalse((c.project / "executed").exists())
        data.write_text("{")
        bad = self.dispatch(c, ["builtin:json"])
        self.assertEqual(bad["error"]["code"], "checks_failed")
        self.assertFalse(bad["checks_ok"])

    @unittest.skipUnless(os.name == "posix", "requires safe directory descriptors")
    def test_static_prompt_delegates_checks_to_bridge(self):
        c = self.client()
        (c.project / "task.py").write_text("x = 1")
        run, err = c.call_tool("cb_dispatch", {
            "task": "[echo-prompt] example", "delivery": "in_place",
            "checks": ["builtin:python-syntax"], "wait_timeout_s": 10})
        self.assertFalse(err, run)
        self.assertIn("静态验收由 Baton", run["final_text"])
        self.assertTrue(run["checks_ok"])

    @unittest.skipUnless(os.name == "posix", "requires safe directory descriptors")
    def test_four_checks_and_fail_fast(self):
        c = self.client()
        checks = ["builtin:python-syntax", "builtin:json", "builtin:toml", "builtin:conflicts"]
        (c.project / "demo.py").write_text("raise RuntimeError()")
        (c.project / "demo.json").write_text("{}")
        config = c.project / "demo.toml"
        config.write_text("enabled = true")
        passed = self.dispatch(c, checks)
        self.assertTrue(passed["checks_ok"], passed)
        self.assertEqual([row["command"] for row in passed["checks"]], checks)
        config.write_text("enabled = PRIVATE_VALUE")
        bad = self.dispatch(c, checks[2:])
        self.assertEqual(bad["error"]["code"], "checks_failed")
        self.assertEqual(len(bad["checks"]), 1)
        self.assertNotIn("PRIVATE_VALUE", str(bad))
        (c.project / "demo.js").write_text("<<<<<<< PRIVATE_BRANCH\n")
        conflict = self.dispatch(c, ["builtin:conflicts"])
        self.assertEqual(conflict["error"]["code"], "checks_failed")
        self.assertNotIn("PRIVATE_BRANCH", str(conflict))

    def test_no_preauth_and_no_mixing(self):
        c = self.client("off")
        result = self.dispatch(c, ["builtin:conflicts", "builtin:toml"])
        self.assertEqual(result["error"]["code"], "checks_not_authorized")
        self.assertFalse(result["checks"][0]["executed"])
        for item in ["npm test", "builtin:other", "builtin:json"]:
            bad, err = c.call_tool("cb_send", {
                "task": "never send", "checks": ["builtin:json", item]})
            self.assertTrue(err)
            self.assertEqual(bad["error"]["code"], "invalid_checks")
