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

    def shape_query(self):
        self.sql.with_name("cte_broken.sql").write_text("SELECT o.id FROM orders o")
        self.sql.write_text("""
            WITH marker_cte AS (
                SELECT marker_function(marker_alias.marker_column) AS marker_output
                FROM marker_table AS marker_alias WHERE marker_column = 'marker_literal'
            ) SELECT * FROM marker_cte /* marker_comment */
        """)

    def test_hints_describe_audit_limits_without_report_edits(self):
        from sqlwhy.agent import _DETAIL_HINTS, _SHAPE_HINTS

        for reason, hint in (_SHAPE_HINTS | _DETAIL_HINTS).items():
            with self.subTest(reason=reason):
                self.assertIn("owner", hint)
                self.assertLessEqual(len(hint), 110)
                scope = {"group_by": "totals", "window_function": "ranks"}
                if reason in scope:
                    self.assertIn("separate query before", hint)
                    self.assertIn("not " + scope[reason], hint)
                self.assertNotRegex(hint, r"(?i)\b(remove|rewrite|replace|simplify|drop|change|edit|delete|use)\b")

    def test_key_errors_stay_plain_in_check_cli(self):
        config = Path(self.scope[1])
        template = config.read_text()
        for key in ("id,id", "t.id"):
            with self.subTest(key=key):
                config.write_text(template.replace("o.id", key))
                result = subprocess.run([sys.executable, "-m", "sqlwhy", "check", str(config)],
                                        capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 2)
                self.assertIn("source", result.stderr)
                self.assertNotIn("sqlwhy diff", result.stderr)
                self.assertNotIn("unsupported SQL shape", result.stderr)

    def test_shape_error(self):
        from sqlwhy.agent import CheckError, run_checks

        self.shape_query()
        project = self.scope[1]
        self.assertEqual(run_checks(project, ["before"])["failed_checks"], 0)
        with self.assertRaises(CheckError) as caught:
            run_checks(project)
        error = caught.exception
        self.assertNotIn("marker_", str(error).lower())
        self.assertEqual(error.reason, "expression")
        self.assertEqual(error.retry, {"names": ["after"], "limit": 3})
        reply = subprocess.run([*CMD, *self.scope, "--call", TOOL], input=b"{}", capture_output=True, timeout=60)
        self.assertEqual((reply.returncode, reply.stdout), (2, b""))
        self.assertNotIn(b"marker_", reply.stderr.lower())
        self.assertEqual(json.loads(reply.stderr), dict(schema_version=1, error=error.hint,
                                                       retry=error.retry, reason=error.reason,
                                                       next={"names": ["before"], "limit": 3}))
        result = subprocess.run([*CMD, *self.scope, "--call", TOOL], capture_output=True, timeout=60,
                                input=json.dumps(json.loads(reply.stderr)["next"]).encode(), check=True)
        self.assertEqual(json.loads(result.stdout)["failed_checks"], 0)

    def ordered_errors(self):
        self.sql.with_name("orders.csv").write_text(
            "id,primary_payment_id,s\n41,102,1\n42,,marker_bad\n")
        yield "SELECT o.id, CAST(s AS INT) AS n FROM orders o WHERE s <> 'marker_literal' ORDER BY n", None
        yield "SELECT o.id FROM orders o WHERE id <> 41 ORDER BY +o.id", "expression"

    def test_ordered_errors(self):
        for sql, reason in self.ordered_errors():
            self.sql.write_text(sql)
            reply = subprocess.run([*CMD, *self.scope, "--call", TOOL], input=b'{"names":["after"]}',
                                   capture_output=True, timeout=60)
            self.assertEqual((reply.returncode, reply.stdout), (2, b""))
            self.assertNotIn(b"marker_", reply.stderr)
            failure = json.loads(reply.stderr)
            self.assertEqual(failure.get("reason"), reason)
            self.assertNotIn("next", failure)
            if reason:
                self.assertIn("Stop", failure["error"])
            self.assertEqual(failure["retry"], {"names": ["after"], "limit": 3})

    def unsupported_query(self):
        self.sql.write_text("EXPLAIN SELECT id FROM orders WHERE id = 'private_literal'")

    def assert_unsupported_query(self, message):
        self.assertIn("Cannot execute checks", message)
        self.assertIn("No results. Stop.", message)
        self.assertIn("Verify configured sources, queries and columns.", message)
        self.assertEqual(json.loads(message.split("Retry only after correction: ", 1)[1]),
                         {"names": ["after"], "limit": 3})
        for hidden in ("before", "EXPLAIN", "SELECT", self.sql.name, "o.id", "violation_count", "failed_checks"):
            self.assertNotIn(hidden, message)

    def test_json_and_discovery(self):
        def cli(*args, data=b""):
            return subprocess.run([*CMD, *args], input=data, capture_output=True, timeout=60)

        schema = cli("--describe")
        self.assertEqual((schema.returncode, schema.stderr), (0, b""))
        tools = json.loads(schema.stdout)["tools"]
        self.assertEqual([t["name"] for t in tools], ["list_checks", TOOL])
        description = tools[-1]["description"]
        self.assertLessEqual(len(description), 307)
        self.assertIn("A pass covers only the stated scope.", description)
        self.assertIn("matched_pairs counts pairs.", description)
        self.assertIn("At the join stage, a left join keeps unmatched left rows. An inner join drops them.", description)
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
        self.assertNotIn("reason", failure)
        self.assertNotIn("next", failure)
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
                config = Path(self.scope[1])
                original = config.read_text()
                config.write_text(original.replace('key = "o.id"', 'key = ["o.id", "o.primary_payment_id"]'))
                self.sql.write_text("SELECT o.* FROM orders o WHERE o.primary_payment_id IS NOT NULL")
                pair = await client.call_tool(TOOL, {"names": ["after"]})
                self.assertFalse(pair.isError, pair.content)
                counts = pair.structuredContent["checks"][0]["result"]
                self.assertEqual((counts["source_keys"], counts["violation_count"]), (2, 1))
                self.assertNotIn("primary_payment_id", str(pair))
                self.assertNotIn("target", str(pair))
                self.sql.write_text("SELECT * FROM orders o JOIN payments p USING (id)")
                using = await client.call_tool(TOOL, {"names": ["after"]})
                self.assertFalse(using.isError, using.content)
                counts = using.structuredContent["checks"][0]["result"]
                self.assertEqual((counts["source_keys"], counts["violation_count"]), (2, 2))
                self.assertNotIn("USING", str(using))
                config.write_text(original)
                self.unsupported_query()
                failure = await client.call_tool(TOOL, {})
                self.assertTrue(failure.isError)
                self.assertIsNone(failure.structuredContent)
                self.assert_unsupported_query(failure.content[0].text)
                self.assertNotIn("private_literal", str(failure))
                self.shape_query()
                shape = await client.call_tool(TOOL, {})
                self.assertTrue(shape.isError)
                self.assertIsNone(shape.structuredContent)
                self.assertNotIn("marker_", str(shape).lower())
                message = shape.content[0].text
                self.assertIn("Reason: expression.", message)
                self.assertIn("saved-output diff", message)
                self.assertIn('value = "MEASURE"', message)
                self.assertIn("misses changed totals", message)
                self.assertIn("No results. Next includes earlier checks.", message)
                retry = message.split("Retry after correction: ")[1].split(" Next:")[0]
                self.assertEqual(json.loads(retry), {"names": ["after"], "limit": 3})
                next_call = json.loads(message.split("Next: ")[1])
                self.assertEqual(next_call, {"names": ["before"], "limit": 3})
                result = await client.call_tool(TOOL, next_call)
                self.assertEqual(result.structuredContent["failed_checks"], 0)
                for sql, reason in self.ordered_errors():
                    self.sql.write_text(sql)
                    failure = await client.call_tool(TOOL, {"names": ["after"]})
                    self.assertTrue(failure.isError)
                    self.assertIsNone(failure.structuredContent)
                    self.assertNotIn("marker_", str(failure))
                    message = failure.content[0].text
                    self.assertIn("Reason: expression." if reason else "Cannot execute checks", message)
                    if reason:
                        self.assertIn("Stop", message)
                        self.assertNotIn("Next:", message)
                self.sql.write_text(
                    "WITH a AS (SELECT o.id FROM orders o WHERE s::INT > 0 AND id > 0) "
                    "SELECT id FROM a WHERE id = 41")
                self.sql.with_name("cte_broken.sql").write_text("SELECT o.id FROM orders o")
                config.write_text(original.replace("expect_rows = 1", "expect_rows = 0"))
                failure = await client.call_tool(TOOL, {"limit": 2})
                self.assertTrue(failure.isError)
                message = failure.content[0].text
                self.assertNotIn("marker_", message)
                self.assertIn("limit: 0", message)
                retry, remaining = message.split("Retry: ")[1].split(" Next: ")
                self.assertEqual(json.loads(remaining), {"names": ["before"], "limit": 2})
                self.assertEqual(json.loads(retry), {"names": ["after"], "limit": 0})
                totals = await client.call_tool(TOOL, json.loads(retry))
                self.assertEqual(totals.structuredContent["failed_checks"], 1)
        logs.seek(0)
        output = logs.read()
        self.assertNotIn("private_literal", output)
        self.assertNotIn("marker_", output.lower())
