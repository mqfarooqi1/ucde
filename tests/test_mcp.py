import importlib.util
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from ucde import Evidence, MemoryStore


ROOT = Path(__file__).resolve().parents[1]
MCP_INSTALLED = importlib.util.find_spec("mcp") is not None

if MCP_INSTALLED:
    from mcp import ClientSession, StdioServerParameters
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
    async def session(self):
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "ucde.mcp_server", "--db", str(self.db)],
            cwd=str(ROOT),
            env={"PYTHONPATH": str(ROOT / "python")},
        )
        async with stdio_client(parameters) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream, read_timeout_seconds=timedelta(seconds=15)) as session:
                initialized = await session.initialize()
                self.assertEqual(initialized.protocolVersion, "2025-11-25")
                yield session

    async def test_stdio_exposes_fixed_tools_and_returns_historical_rank_and_provenance(self):
        before = self.db.read_bytes()
        async with self.session() as session:
            tools = (await session.list_tools()).tools
            self.assertEqual({tool.name for tool in tools}, {"search_evidence", "evidence_history"})
            for tool in tools:
                self.assertTrue(tool.annotations.readOnlyHint)
                self.assertFalse(tool.annotations.openWorldHint)
                self.assertIsNotNone(tool.outputSchema)
            result = await session.call_tool("search_evidence", {
                "query": "yield", "known_at": "2025-02-15T00:00:00Z", "context": {"site": "north"},
                "strategy": "lexical", "limit": 1,
            })
            self.assertFalse(result.isError, result.content)
            self.assertEqual(result.structuredContent["lexical_candidates"], 1)
            hit, = result.structuredContent["hits"]
            self.assertEqual(hit["lexical_rank"], 1)
            self.assertEqual(hit["revision"]["revision"], 1)
            evidence = hit["revision"]["evidence"]
            self.assertEqual(evidence["locator"], "row 7")
            self.assertEqual(evidence["source"], "field trial ledger")
            self.assertEqual(evidence["source_sha256"], "a" * 64)
            self.assertEqual(evidence["text"], "Yield was 4.2 kg per plot")
            self.assertNotIn("embedding", evidence)
        self.assertEqual(self.db.read_bytes(), before)

    async def test_history_is_paginated_by_revision(self):
        async with self.session() as session:
            first = await session.call_tool("evidence_history", {"id": "observation-1", "limit": 1})
            self.assertFalse(first.isError, first.content)
            self.assertEqual([row["revision"] for row in first.structuredContent["revisions"]], [1])
            self.assertEqual(first.structuredContent["next_after_revision"], 1)
            second = await session.call_tool("evidence_history", {
                "id": "observation-1", "after_revision": first.structuredContent["next_after_revision"], "limit": 1,
            })
            self.assertFalse(second.isError, second.content)
            row, = second.structuredContent["revisions"]
            self.assertEqual(row["revision"], 2)
            self.assertEqual(row["evidence"]["locator"], "row 7 correction")
            self.assertIsNone(second.structuredContent["next_after_revision"])

    async def test_tool_calls_reject_extra_unbounded_and_mutating_arguments(self):
        rejected = (
            ("search_evidence", {"query": "yield", "db": "sensitive-other-store.db"}),
            ("search_evidence", {"query": "yield", "context": {"site": ["north"]}}),
            ("search_evidence", {"query": "yield", "limit": 1000000}),
            ("search_evidence", {"query": "yield", "known_at": "2025-02-15"}),
            ("evidence_history", {"id": "observation-1", "after_revision": -1}),
            ("evidence_history", {"id": "observation-1", "limit": "1"}),
            ("purge", {"id": "observation-1"}),
        )
        async with self.session() as session:
            for name, arguments in rejected:
                with self.subTest(name=name, arguments=arguments):
                    result = await session.call_tool(name, arguments)
                    self.assertTrue(result.isError)
                    self.assertNotIn("sensitive-other-store.db", str(result.content))
            stored = await session.call_tool("evidence_history", {"id": "observation-1"})
            self.assertEqual(len(stored.structuredContent["revisions"]), 2)

    def test_startup_requires_an_initialized_ledger_and_never_creates_it(self):
        missing = self.directory / "private missing.db"
        empty = self.directory / "private empty.db"
        empty.touch()
        for path in (missing, empty):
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


if __name__ == "__main__":
    unittest.main()
