import asyncio
import importlib.util
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import ucde
from ucde import Evidence, MemoryStore, export_packet, replay_packet


ROOT = Path(__file__).resolve().parents[1]
MCP_INSTALLED = importlib.util.find_spec("mcp") is not None
# The initialize handshake, and the per-request protocol that a server/discover probe selects.
ERAS = ("handshake", "modern")
TOOL_NAMES = {"search_evidence", "evidence_history", "export_evidence_packet", "replay_evidence_packet"}
# Schemas already checked against the JSON Schema metaschema. A check takes about 20 ms on the event
# loop, so repeating it for every result can trip asyncio's slow-callback warning in debug mode.
_CHECKED_SCHEMAS: set[str] = set()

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
        key = json.dumps(schema, sort_keys=True)
        if key not in _CHECKED_SCHEMAS:
            Draft202012Validator.check_schema(schema)
            _CHECKED_SCHEMAS.add(key)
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
                    self.assertEqual(set(tools), TOOL_NAMES)
                    for tool in tools.values():
                        self.assertTrue(tool.title)
                        self.assertTrue(tool.annotations.read_only_hint)
                        self.assertFalse(tool.annotations.destructive_hint)
                        self.assertTrue(tool.annotations.idempotent_hint)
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
                    self.assertEqual({tool.name for tool in listed.tools}, TOOL_NAMES)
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
            ("export_evidence_packet", {"query": "yield", "db": "sensitive-other-store.db"}),
            ("export_evidence_packet", {"query": "yield", "limit": 51}),
            ("export_evidence_packet", {"query": "yield", "candidate_limit": 1000}),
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

    async def test_export_tool_returns_the_sdk_packet(self):
        # ucde export calls export_packet as well (cli._export), so this also pins the CLI's digest.
        arguments = {"query": "yield", "known_at": "2025-02-15T00:00:00Z", "context": {"site": "north"},
                     "strategy": "lexical", "limit": 1}
        expected = json.loads(json.dumps(export_packet(MemoryStore(self.db, read_only=True), **arguments)))
        for era in ERAS:
            with self.subTest(era=era):
                async with self.session(era) as session:
                    tool = {t.name: t for t in (await session.list_tools()).tools}["export_evidence_packet"]
                    self.assertEqual(tool.title, "Export evidence receipt")
                    result = await session.call_tool("export_evidence_packet", arguments)
                    self.assertFalse(result.is_error, result.content)
                    self.assertConforms(result.structured_content, tool.output_schema)
                    self.assertEqual(result.structured_content, expected)
                    self.assertEqual(json.loads(result.content[0].text), expected)

    async def test_export_pins_an_omitted_cutoff_to_the_latest_write(self):
        async with self.session("modern") as session:
            result = await session.call_tool("export_evidence_packet", {"query": "yield"})
        self.assertFalse(result.is_error, result.content)
        packet = result.structured_content
        self.assertEqual(packet["payload"]["request"]["known_at"], "2025-03-01T00:00:00.000000Z")
        original = MemoryStore(self.db, read_only=True).history("observation-1")[0].evidence
        MemoryStore(self.db, clock=lambda: datetime(2025, 4, 1, tzinfo=timezone.utc)).put(
            replace(original, id="observation-2", text="Yield was 5.0 kg per plot"))
        report = replay_packet(MemoryStore(self.db, read_only=True), json.dumps(packet),
                               expected_sha256=packet["sha256"])
        self.assertTrue(report["matched"])

    async def test_export_without_a_cutoff_returns_the_hits_search_returned(self):
        # Written long before the call: search anchors ranking at the call time, not at the latest write,
        # and still counts a record whose observation date falls after that write.
        ledger = self.directory / "aged ledger.db"
        store = MemoryStore(ledger, clock=lambda: datetime(2025, 3, 1, tzinfo=timezone.utc))
        older = Evidence(id="older-relevant", text="Yield yield yield in plot 3", subject="trial-line-7",
                         variable="yield", method="weighing", scale="kg per plot",
                         observed_at="2023-03-01T00:00:00Z", source="field trial ledger", locator="row 3",
                         confidence=1.0, importance=1.0)
        store.put(older)
        store.put(replace(older, id="newer-less", text="Yield noted in plot 4 during the north block survey",
                          observed_at="2025-02-28T00:00:00Z", locator="row 4"))
        store.put(replace(older, id="observed-later",
                          text="Yield recorded for plot 5 after the late harvest in the north field",
                          observed_at="2025-06-01T00:00:00Z", locator="row 5"))
        async with self.session("modern", ["-m", "ucde.mcp_server", "--db", str(ledger)]) as session:
            searched = await session.call_tool("search_evidence", {"query": "yield"})
            exported = await session.call_tool("export_evidence_packet", {"query": "yield"})
        self.assertFalse(searched.is_error, searched.content)
        self.assertFalse(exported.is_error, exported.content)
        packet = exported.structured_content
        searched_hits = searched.structured_content["hits"]
        exported_hits = packet["payload"]["result"]["hits"]
        self.assertEqual(len(searched_hits), 3)
        self.assertEqual([hit["revision"]["evidence"]["id"] for hit in exported_hits],
                         [hit["revision"]["evidence"]["id"] for hit in searched_hits])
        for exported_hit, searched_hit in zip(exported_hits, searched_hits, strict=True):
            self.assertAlmostEqual(exported_hit["score"], searched_hit["score"], places=6)
        reader = MemoryStore(ledger, read_only=True)
        self.assertEqual(packet["payload"]["request"]["known_at"], reader.recording_watermark())
        self.assertTrue(replay_packet(reader, json.dumps(packet), expected_sha256=packet["sha256"])["matched"])

    async def test_export_without_a_cutoff_treats_a_future_floor_like_search(self):
        # An observation floor after the pinned ceiling is an empty search, not an argument error.
        arguments = {"query": "yield", "observed_after": "2999-01-01T00:00:00Z"}
        async with self.session("modern") as session:
            searched = await session.call_tool("search_evidence", arguments)
            exported = await session.call_tool("export_evidence_packet", arguments)
        self.assertFalse(searched.is_error, searched.content)
        self.assertEqual(searched.structured_content["hits"], [])
        self.assertFalse(exported.is_error, exported.content)
        self.assertEqual(exported.structured_content["payload"]["result"]["hits"], [])

    async def test_instructions_tell_agents_to_keep_the_packet(self):
        # The server stores no packets, and a digest alone cannot be replayed.
        async with self.session("modern") as session:
            instructions = session.instructions
        self.assertIn("checking a receipt needs the packet as well as the digest", instructions)

    async def test_server_description_matches_the_registry_entry(self):
        registry = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
        async with self.session("modern") as session:
            description = session.server_info.description
        self.assertEqual(description, registry["description"])
        self.assertIn("receipts", description)

    async def test_export_reports_a_malformed_ledger_watermark_as_unreadable(self):
        # A crafted file's watermark is not an argument error, and it must not widen the future-cutoff check.
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute("UPDATE ledger_state SET last_recorded = 'MARKER'")
            connection.commit()
        async with self.session("modern") as session:
            omitted = await session.call_tool("export_evidence_packet", {"query": "yield"})
            future = await session.call_tool("export_evidence_packet",
                                             {"query": "yield", "known_at": "2999-01-01T00:00:00Z"})
        for result in (omitted, future):
            self.assertTrue(result.is_error)
            self.assertEqual(result.content[0].text, "Unable to read evidence.")
            self.assertNotIn("MARKER", str(result.content))

    async def test_export_refuses_a_future_cutoff_without_echoing_it(self):
        async with self.session("modern") as session:
            result = await session.call_tool("export_evidence_packet",
                                             {"query": "yield", "known_at": "2999-01-01T00:00:00Z"})
        self.assertTrue(result.is_error)
        self.assertEqual(result.content[0].text, "known_at must not be in the future.")
        self.assertNotIn("2999", str(result.content))

    async def test_export_future_check_uses_normalized_time(self):
        # Compared as raw text, both cases below would get the wrong answer.
        now = datetime.now(timezone.utc)
        past = (now - timedelta(minutes=1)).astimezone(timezone(timedelta(hours=14))).isoformat()
        future = (now + timedelta(hours=1)).astimezone(timezone(timedelta(hours=-12))).isoformat()
        async with self.session("modern") as session:
            accepted = await session.call_tool("export_evidence_packet", {"query": "yield", "known_at": past})
            refused = await session.call_tool("export_evidence_packet", {"query": "yield", "known_at": future})
        self.assertFalse(accepted.is_error, accepted.content)
        self.assertTrue(accepted.structured_content["payload"]["request"]["known_at"].endswith("Z"))
        self.assertTrue(refused.is_error)

    async def test_export_text_block_replays_with_the_cli(self):
        async with self.session("modern") as session:
            result = await session.call_tool("export_evidence_packet", {"query": "yield"})
        receipt = self.directory / "receipt.json"
        receipt.write_text(result.content[0].text, encoding="utf-8")
        # A worker thread keeps the blocking CLI run off the event loop.
        replay = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "ucde", "--db", str(self.db), "replay", str(receipt),
             "--expected-sha256", result.structured_content["sha256"]],
            cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT / "python"), "PYTHONUTF8": "1"},
            capture_output=True, encoding="utf-8", timeout=15, check=False,
        )
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertTrue(json.loads(replay.stdout)["matched"])

    async def test_export_pins_an_empty_ledger_to_the_baseline(self):
        empty = self.directory / "empty ledger.db"
        MemoryStore(empty)
        async with self.session("modern", ["-m", "ucde.mcp_server", "--db", str(empty)]) as session:
            tool = {t.name: t for t in (await session.list_tools()).tools}["export_evidence_packet"]
            result = await session.call_tool("export_evidence_packet", {"query": "yield"})
        self.assertFalse(result.is_error, result.content)
        packet = result.structured_content
        self.assertConforms(packet, tool.output_schema)
        self.assertEqual(packet["payload"]["request"]["known_at"], "0001-01-01T00:00:00.000000Z")
        self.assertEqual(packet["payload"]["result"]["hits"], [])
        self.assertTrue(replay_packet(MemoryStore(empty, read_only=True), json.dumps(packet))["matched"])

    async def test_replay_tool_checks_receipts_across_corrections_and_purges(self):
        store = MemoryStore(self.db, read_only=True)
        early = export_packet(store, "yield", known_at="2025-02-15T00:00:00Z")
        current = export_packet(store, "yield", known_at="2025-03-01T00:00:00Z")
        async with self.session("modern") as session:
            tool = {t.name: t for t in (await session.list_tools()).tools}["replay_evidence_packet"]
            self.assertEqual(tool.title, "Replay evidence receipt")
            self.assertIn("receipt", session.instructions)
            self.assertIn("not that the sources are correct", session.instructions)
            for packet, digest in ((current, current["sha256"]), (early, early["sha256"]),
                                   (early, early["sha256"].upper())):
                result = await session.call_tool("replay_evidence_packet", {"packet": packet, "expected_sha256": digest})
                self.assertFalse(result.is_error, result.content)
                self.assertConforms(result.structured_content, tool.output_schema)
                self.assertTrue(result.structured_content["matched"])
        self.assertTrue(MemoryStore(self.db).purge("observation-1", expected_revision=2))
        async with self.session("handshake") as session:
            result = await session.call_tool("replay_evidence_packet", {"packet": early, "expected_sha256": early["sha256"]})
        self.assertFalse(result.is_error, result.content)
        self.assertConforms(result.structured_content, tool.output_schema)
        self.assertFalse(result.structured_content["matched"])
        self.assertEqual([hit["id"] for hit in result.structured_content["comparison"]["before_only"]], ["observation-1"])

    async def test_replay_tool_checks_cli_packets_beyond_the_export_bounds(self):
        # ucde export can save searches the export tool cannot request; replay keeps only the search caps.
        packet = export_packet(MemoryStore(self.db, read_only=True), "yield", known_at="2025-03-01T00:00:00Z",
                               strategy="rrf", limit=200, candidate_limit=1000)
        async with self.session("modern") as session:
            tool = {t.name: t for t in (await session.list_tools()).tools}["replay_evidence_packet"]
            result = await session.call_tool("replay_evidence_packet",
                                             {"packet": packet, "expected_sha256": packet["sha256"]})
        self.assertFalse(result.is_error, result.content)
        self.assertConforms(result.structured_content, tool.output_schema)
        self.assertTrue(result.structured_content["matched"])

    async def test_replay_errors_are_fixed_and_never_echo_input(self):
        packet = export_packet(MemoryStore(self.db, read_only=True), "yield", known_at="2025-02-15T00:00:00Z")
        edited = json.loads(json.dumps(packet))
        edited["payload"]["result"]["hits"][0]["revision"]["evidence"]["text"] = "MARKER-EDITED"

        def sealed(document):
            copy = json.loads(json.dumps(document))
            copy["sha256"] = hashlib.sha256(json.dumps(
                {"format": copy["format"], "payload": copy["payload"]},
                ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
            return copy

        resealed = sealed(edited)
        impossible = json.loads(json.dumps(packet))
        impossible["payload"]["result"]["hits"][0]["revision"]["revision"] = 0
        impossible = sealed(impossible)
        oversized = {"format": "ucde.evidence-packet.v1", "payload": {"padding": "MARKER" * (1536 * 1024)},
                     "sha256": "0" * 64}
        mismatch = "Evidence packet does not match the expected digest."
        invalid_arguments = "Invalid evidence tool arguments."
        cases = (
            ({"packet": packet, "expected_sha256": "b" * 64}, mismatch),
            ({"packet": resealed, "expected_sha256": packet["sha256"]}, mismatch),
            ({"packet": edited, "expected_sha256": packet["sha256"]}, "Invalid evidence packet."),
            ({"packet": impossible, "expected_sha256": impossible["sha256"]}, "Invalid evidence packet."),
            ({"packet": oversized, "expected_sha256": "0" * 64},
             "Evidence packet exceeds 8 MiB. Check it with the ucde replay command instead."),
            ({"packet": packet}, invalid_arguments),
            ({"packet": packet, "expected_sha256": packet["sha256"], "db": "MARKER.db"}, invalid_arguments),
            ({"packet": json.dumps(packet), "expected_sha256": packet["sha256"]}, invalid_arguments),
            ({"packet": packet, "expected_sha256": "MARKER"}, invalid_arguments),
        )
        async with self.session("modern") as session:
            for arguments, message in cases:
                with self.subTest(message=message, keys=sorted(arguments)):
                    result = await session.call_tool("replay_evidence_packet", arguments)
                    self.assertTrue(result.is_error)
                    self.assertEqual(result.content[0].text, message)
                    self.assertNotIn("MARKER", str(result.content))
            self.db.write_bytes(b"not a database" * 64)
            result = await session.call_tool("replay_evidence_packet",
                                             {"packet": packet, "expected_sha256": packet["sha256"]})
            self.assertTrue(result.is_error)
            self.assertEqual(result.content[0].text, "Unable to read evidence.")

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
