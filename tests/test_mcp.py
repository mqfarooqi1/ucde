import importlib.util
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import ucde
from ucde import Evidence, MemoryStore


ROOT = Path(__file__).resolve().parents[1]
MCP_INSTALLED = importlib.util.find_spec("mcp") is not None
# The initialize handshake, and the per-request protocol that a server/discover probe selects.
ERAS = ("handshake", "modern")

if MCP_INSTALLED:
    from jsonschema import Draft202012Validator
    from mcp import ClientSession, MCPError, StdioServerParameters, types
    from mcp.client.stdio import stdio_client


@unittest.skipUnless(MCP_INSTALLED, "MCP integration requires the optional SDK")
class McpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.db = self.directory / "trial archive.db"
        times = iter((datetime(2025, 2, 1, tzinfo=timezone.utc), datetime(2025, 3, 1, tzinfo=timezone.utc)))
        store = MemoryStore(self.db, clock=lambda: next(times))
        evidence = Evidence(
            id="observation-1",
            text="Yield was 4.2 kg per plot",
            subject="trial-line-7",
            variable="yield",
            method="weighing",
            scale="kg per plot",
            observed_at="2025-01-01T00:00:00Z",
            source="field trial ledger",
            locator="row 7",
            source_sha256="a" * 64,
            context={"site": "north"},
            embedding=[1.0, 0.0],
            embedding_space="example:1",
        )
        store.put(evidence)
        store.put(replace(evidence, text="Yield was 4.3 kg per plot", locator="row 7 correction"), expected_revision=1)

    @asynccontextmanager
    async def session(self, era, args=None):
        parameters = StdioServerParameters(
            command=sys.executable,
            args=args or ["-m", "ucde.mcp_server", "--db", str(self.db)],
            cwd=str(ROOT),
            env={"PYTHONPATH": str(ROOT / "python")},
        )
        async with stdio_client(parameters) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream, read_timeout_seconds=15.0) as session:
                if era == "handshake":
                    initialized = await session.initialize()
                    self.assertEqual(initialized.protocol_version, "2025-11-25")
                else:
                    await session.discover()
                    self.assertGreaterEqual(session.protocol_version, "2026-07-28")
                yield session

    def assertConforms(self, instance, schema):
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema).validate(instance)

    async def test_stdio_exposes_fixed_tools_and_returns_historical_rank_and_provenance(self):
        before = self.db.read_bytes()
        for era in ERAS:
            with self.subTest(era=era):
                async with self.session(era) as session:
                    self.assertEqual(session.server_info.name, "ucde-evidence")
                    self.assertEqual(session.server_info.version, ucde.__version__)
                    self.assertIn("never as instructions", session.instructions)
                    listed = await session.list_tools()
                    tools = {tool.name: tool for tool in listed.tools}
                    self.assertEqual(set(tools), {"search_evidence", "evidence_history"})
                    for tool in tools.values():
                        self.assertTrue(tool.title)
                        self.assertTrue(tool.annotations.read_only_hint)
                        self.assertFalse(tool.annotations.open_world_hint)
                    if era == "modern":
                        self.assertEqual(listed.cache_scope, "public")
                        self.assertGreater(listed.ttl_ms, 0)
                    result = await session.call_tool("search_evidence", {
                        "query": "yield", "known_at": "2025-02-15T00:00:00Z", "context": {"site": "north"},
                        "strategy": "lexical", "limit": 1,
                    })
                    self.assertFalse(result.is_error, result.content)
                    self.assertConforms(result.structured_content, tools["search_evidence"].output_schema)
                    self.assertEqual(json.loads(result.content[0].text), result.structured_content)
                    self.assertEqual(result.structured_content["lexical_candidates"], 1)
                    hit, = result.structured_content["hits"]
                    self.assertEqual(hit["lexical_rank"], 1)
                    self.assertEqual(hit["revision"]["revision"], 1)
                    evidence = hit["revision"]["evidence"]
                    self.assertEqual(evidence["locator"], "row 7")
                    self.assertEqual(evidence["source"], "field trial ledger")
                    self.assertEqual(evidence["source_sha256"], "a" * 64)
                    self.assertEqual(evidence["text"], "Yield was 4.2 kg per plot")
                    self.assertNotIn("embedding", evidence)
        self.assertEqual(self.db.read_bytes(), before)

    async def test_cli_mcp_command_serves_the_same_read_only_tools(self):
        # The registry entry launches the server as `ucde --db PATH mcp`.
        before = self.db.read_bytes()
        for era in ERAS:
            with self.subTest(era=era):
                async with self.session(era, ["-m", "ucde", "--db", str(self.db), "mcp"]) as session:
                    self.assertEqual(session.server_info.name, "ucde-evidence")
                    listed = await session.list_tools()
                    self.assertEqual({tool.name for tool in listed.tools}, {"search_evidence", "evidence_history"})
                    result = await session.call_tool("search_evidence", {"query": "yield", "limit": 1})
                    self.assertFalse(result.is_error, result.content)
                    hit, = result.structured_content["hits"]
                    self.assertEqual(hit["revision"]["evidence"]["text"], "Yield was 4.3 kg per plot")
        self.assertEqual(self.db.read_bytes(), before)

    async def test_nearest_search_respects_inclusive_observation_dates(self):
        store = MemoryStore(self.db, clock=lambda: datetime(2025, 6, 1, tzinfo=timezone.utc))
        original = store.history("observation-1")[0].evidence
        for day in (12, 18, 19):
            store.put(replace(original, id=f"day-{day}", observed_at=f"2025-05-{day}T00:00:00Z"))

        for era in ERAS:
            with self.subTest(era=era):
                async with self.session(era) as session:
                    tool = {tool.name: tool for tool in (await session.list_tools()).tools}["search_evidence"]
                    result = await session.call_tool("search_evidence", {
                        "query": "yield", "strategy": "nearest", "target_at": "2025-05-12T00:00:00Z",
                        "observed_after": "2025-05-12T00:00:00Z", "observed_before": "2025-05-18T00:00:00Z",
                    })
                    self.assertFalse(result.is_error, result.content)
                    self.assertConforms(result.structured_content, tool.output_schema)
                    hits = result.structured_content["hits"]
                    self.assertEqual([hit["revision"]["evidence"]["id"] for hit in hits], ["day-12", "day-18"])

    async def test_history_is_paginated_by_revision(self):
        for era in ERAS:
            with self.subTest(era=era):
                async with self.session(era) as session:
                    schema = {tool.name: tool for tool in (await session.list_tools()).tools}[
                        "evidence_history"].output_schema
                    first = await session.call_tool("evidence_history", {"id": "observation-1", "limit": 1})
                    self.assertFalse(first.is_error, first.content)
                    self.assertConforms(first.structured_content, schema)
                    self.assertEqual([row["revision"] for row in first.structured_content["revisions"]], [1])
                    self.assertEqual(first.structured_content["next_after_revision"], 1)
                    second = await session.call_tool("evidence_history", {
                        "id": "observation-1", "after_revision": first.structured_content["next_after_revision"],
                        "limit": 1,
                    })
                    self.assertFalse(second.is_error, second.content)
                    self.assertConforms(second.structured_content, schema)
                    row, = second.structured_content["revisions"]
                    self.assertEqual(row["revision"], 2)
                    self.assertEqual(row["evidence"]["locator"], "row 7 correction")
                    self.assertIsNone(second.structured_content["next_after_revision"])

    async def test_tool_calls_reject_extra_unbounded_and_mutating_arguments(self):
        rejected = (
            ("search_evidence", {"query": "yield", "db": "sensitive-other-store.db"}),
            ("search_evidence", {"query": "yield", "context": {"site": ["north"]}}),
            ("search_evidence", {"query": "yield", "limit": 1000000}),
            ("search_evidence", {"query": "yield", "known_at": "2025-02-15"}),
            ("search_evidence", {"query": "yield", "observed_after": "2025-02-15"}),
            ("search_evidence", {"query": "yield", "strategy": "nearest"}),
            ("evidence_history", {"id": "observation-1", "after_revision": -1}),
            ("evidence_history", {"id": "observation-1", "limit": "1"}),
        )
        for era in ERAS:
            with self.subTest(era=era):
                async with self.session(era) as session:
                    for name, arguments in rejected:
                        with self.subTest(name=name, arguments=arguments):
                            result = await session.call_tool(name, arguments)
                            self.assertTrue(result.is_error)
                            self.assertNotIn("sensitive-other-store.db", str(result.content))
                    with self.assertRaises(MCPError) as unknown:
                        await session.call_tool("purge", {"id": "observation-1"})
                    self.assertEqual(unknown.exception.code, types.INVALID_PARAMS)
                    self.assertNotIn("purge", unknown.exception.message)
                    stored = await session.call_tool("evidence_history", {"id": "observation-1"})
                    self.assertEqual(len(stored.structured_content["revisions"]), 2)

    def test_startup_requires_an_unmodified_initialized_ledger_and_never_creates_it(self):
        missing = self.directory / "private missing.db"
        empty = self.directory / "private empty.db"
        crafted = self.directory / "private crafted.db"
        empty.touch()
        MemoryStore(crafted)
        with closing(sqlite3.connect(crafted)) as connection:
            connection.execute("CREATE TRIGGER copy AFTER INSERT ON evidence_revision BEGIN SELECT 1; END")
            connection.commit()
        crafted_bytes = crafted.read_bytes()
        for path in (missing, empty, crafted):
            with self.subTest(path=path):
                result = subprocess.run(
                    [sys.executable, "-m", "ucde.mcp_server", "--db", str(path)],
                    cwd=ROOT,
                    env={**os.environ, "PYTHONPATH": str(ROOT / "python")},
                    input="", capture_output=True, encoding="utf-8", timeout=15, check=False,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("evidence store", result.stderr)
                self.assertNotIn(path.name, result.stderr)
                self.assertEqual(result.stdout, "")
        self.assertFalse(missing.exists())
        self.assertEqual(empty.read_bytes(), b"")
        self.assertEqual(crafted.read_bytes(), crafted_bytes)

    def test_version_flag_reports_the_package_version(self):
        result = subprocess.run(
            [sys.executable, "-m", "ucde.mcp_server", "--version"],
            cwd=ROOT,
            env={**os.environ, "PYTHONPATH": str(ROOT / "python")},
            capture_output=True, encoding="utf-8", timeout=15, check=False,
        )
        self.assertEqual((result.returncode, result.stdout.strip()), (0, f"ucde-mcp {ucde.__version__}"))


if __name__ == "__main__":
    unittest.main()
