"""Verify JSON and real MCP stdio calls without a model or API key."""

import asyncio
import json
import subprocess
import sys
import unittest
from importlib.util import find_spec
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory, TemporaryFile

CMD = [sys.executable, "-m", "sqlwhy.agent_cli"]
TOOL = "run_checks"
ARGS = {"limit": 1.0}
BAD = {"project": "private"}


class AgentCliTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        demo = Path(__file__).resolve().parents[1] / "examples/audit"
        folder = copytree(demo, root / "suite")
        self.sql = folder / "cte_report.sql"
        self.scope = ["--project", str(folder / "agent.toml")]

    def unsupported_query(self):
        self.sql.write_text("EXPLAIN SELECT id FROM orders WHERE id = 'private_literal'")

    def assert_unsupported_query(self, message):
        self.assertIn("Cannot execute checks", message)
        self.assertEqual(json.loads(message.split("Retry with ", 1)[1]), {"names": ["after"], "limit": 3})
        for hidden in ("before", "EXPLAIN", "SELECT", self.sql.name, "o.id", "violation_count", "failed_checks"):
            self.assertNotIn(hidden, message)

    def test_json_and_discovery(self):
        def cli(*args, data=b""):
            return subprocess.run([*CMD, *args], input=data, capture_output=True, timeout=60)

        schema = cli("--describe")
        self.assertEqual((schema.returncode, schema.stderr), (0, b""))
        tools = json.loads(schema.stdout)["tools"]
        self.assertEqual([t["name"] for t in tools], ["list_checks", TOOL])
        self.assertFalse(tools[-1]["inputSchema"]["additionalProperties"])
        call = [*self.scope, "--call", TOOL]
        run = cli(*call, data=json.dumps(ARGS).encode())
        self.assertEqual((run.returncode, run.stderr), (0, b""))
        result = json.loads(run.stdout)
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["failed_checks"], 1)
        self.assertEqual(result["checks"][0]["result"]["violation_count"], 2)
        self.assertEqual(len(result["checks"][0]["result"]["examples"]), 1)
        self.assertNotIn("order_id", str(result))
        for raw in (b"{", b"[]", b" " * 65537, b'{"limit":1.5}', b'{"limit":true}', json.dumps(BAD).encode()):
            err = cli(*call, data=raw)
            self.assertEqual((err.returncode, err.stdout), (2, b""))
            self.assertIn("error", json.loads(err.stderr))
            self.assertNotIn(b"private", err.stderr)
        self.unsupported_query()
        err = cli(*call, data=b"{}")
        self.assertEqual((err.returncode, err.stdout), (2, b""))
        failure = json.loads(err.stderr)
        self.assertEqual(failure["retry"], {"names": ["after"], "limit": 3})
        self.assert_unsupported_query(failure["error"])
        self.assertNotIn(b"private_literal", err.stderr)

    @unittest.skipUnless(find_spec("mcp"), "Install the mcp extra to test stdio")
    def test_mcp(self):
        asyncio.run(asyncio.wait_for(self.session(), timeout=60))

    async def session(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(command=CMD[0], args=[*CMD[1:], *self.scope, "--mcp"])
        logs = self.enterContext(TemporaryFile(mode="w+", encoding="utf-8"))
        async with stdio_client(params, errlog=logs) as streams:
            async with ClientSession(*streams) as client:
                info = await client.initialize()
                self.assertEqual(info.serverInfo.name, "sqlwhy")
                tools = (await client.list_tools()).tools
                self.assertEqual([t.name for t in tools], ["list_checks", TOOL])
                self.assertTrue(all(t.outputSchema and t.annotations.openWorldHint is False for t in tools))
                error = await client.call_tool(TOOL, BAD)
                self.assertTrue(error.isError)
                self.assertNotIn("private", str(error))
                catalog = (await client.call_tool("list_checks", {})).structuredContent
                self.assertEqual([c["name"] for c in catalog["checks"]], ["before", "after"])
                reply = await client.call_tool(TOOL, ARGS)
                self.assertFalse(reply.isError, reply.content)
                data = reply.structuredContent
                self.assertEqual(data, json.loads(reply.content[0].text))
                self.assertEqual(data["failed_checks"], 1)
                self.assertEqual(len(data["checks"][0]["result"]["examples"]), 1)
                self.assertTrue((await client.call_tool(TOOL, {"limit": 1.5})).isError)
                self.assertEqual(data["checks"][0]["result"]["examples"][0]["changes"][0]["stage"], "join")
                selected = await client.call_tool(TOOL, {"names": [catalog["checks"][1]["name"]]})
                self.assertEqual(selected.structuredContent["failed_checks"], 0)
                self.assertEqual(len(selected.structuredContent["checks"]), 1)
                self.unsupported_query()
                failure = await client.call_tool(TOOL, {})
                self.assertTrue(failure.isError)
                self.assertIsNone(failure.structuredContent)
                self.assert_unsupported_query(failure.content[0].text)
                self.assertNotIn("private_literal", str(failure))
        logs.seek(0)
        self.assertNotIn("private_literal", logs.read())
