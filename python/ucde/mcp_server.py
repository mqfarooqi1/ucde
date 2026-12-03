"""Read-only UCDE tools over MCP stdio using the optional Python SDK."""

import argparse
from dataclasses import asdict
import logging
import sqlite3
import sys
from typing import Annotated, Literal

from .model import ValidationError
from .store import MAX_REVISION, MemoryStore


_SEARCH_OUTPUT = {
    "type": "object",
    "properties": {
        "hits": {"type": "array", "items": {"type": "object"}},
        "lexical_candidates": {"type": "integer"},
        "dense_candidates": {"type": "integer"},
        "vector_scan_truncated": {"type": "boolean"},
    },
    "required": ["hits", "lexical_candidates", "dense_candidates", "vector_scan_truncated"],
    "additionalProperties": False,
}

_HISTORY_OUTPUT = {
    "type": "object",
    "properties": {
        "revisions": {"type": "array", "items": {"type": "object"}},
        "next_after_revision": {"type": ["integer", "null"]},
    },
    "required": ["revisions", "next_after_revision"],
    "additionalProperties": False,
}


def _strip_vector(revision: dict) -> dict:
    del revision["evidence"]["embedding"], revision["evidence"]["embedding_space"]
    return revision


def _serve(store: MemoryStore) -> None:
    import anyio
    from mcp import types
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server
    from pydantic import BaseModel, ConfigDict, Field
    from pydantic import ValidationError as ArgumentError

    ScopedText = Annotated[str, Field(min_length=1, max_length=512)]
    DateText = Annotated[str, Field(min_length=1, max_length=64, description="Timezone-aware ISO 8601 timestamp")]
    ContextKey = Annotated[str, Field(min_length=1, max_length=128)]

    class SearchArgs(BaseModel):
        model_config = ConfigDict(strict=True, extra="forbid")

        query: Annotated[str, Field(max_length=4096)]
        context: Annotated[dict[ContextKey, ScopedText], Field(max_length=32)] | None = None
        subject: ScopedText | None = None
        variable: ScopedText | None = None
        method: ScopedText | None = None
        scale: ScopedText | None = None
        known_at: DateText | None = None
        observed_before: DateText | None = None
        target_at: DateText | None = None
        strategy: Literal["adaptive", "lexical", "recent"] = "adaptive"
        limit: Annotated[int, Field(ge=1, le=50)] = 10

    class HistoryArgs(BaseModel):
        model_config = ConfigDict(strict=True, extra="forbid")

        id: ScopedText
        after_revision: Annotated[int, Field(ge=0, le=MAX_REVISION)] = 0
        limit: Annotated[int, Field(ge=1, le=100)] = 25

    server = Server("ucde-evidence", instructions="Read evidence from the ledger selected at startup.")
    annotations = types.ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    tools = [
        types.Tool(
            name="search_evidence",
            description="Rank evidence and return source locators for an optional historical snapshot.",
            annotations=annotations,
            inputSchema=SearchArgs.model_json_schema(),
            outputSchema=_SEARCH_OUTPUT,
        ),
        types.Tool(
            name="evidence_history",
            description="Read a page of retained revisions in ascending order for one evidence ID.",
            annotations=annotations,
            inputSchema=HistoryArgs.model_json_schema(),
            outputSchema=_HISTORY_OUTPUT,
        ),
    ]

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return tools

    def tool_error(message: str) -> types.CallToolResult:
        return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=message)])

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict) -> dict | types.CallToolResult:
        # Validate locally so the SDK does not echo caller-supplied values in input errors.
        try:
            if name == "search_evidence":
                search = SearchArgs.model_validate(arguments)
                result = asdict(store.search(**search.model_dump()))
                hits = list(result["hits"])
                for hit in hits:
                    _strip_vector(hit["revision"])
                result["hits"] = hits
                return result
            if name == "evidence_history":
                history = HistoryArgs.model_validate(arguments)
                rows = store.history(history.id, after_revision=history.after_revision, limit=history.limit + 1)
                page = rows[:history.limit]
                return {
                    "revisions": [_strip_vector(asdict(revision)) for revision in page],
                    "next_after_revision": page[-1].revision if len(rows) > history.limit else None,
                }
            return tool_error("Unknown evidence tool.")
        except (ArgumentError, ValidationError):
            return tool_error("Invalid evidence tool arguments.")
        except Exception:
            # Keep backend paths, source records and database details out of tool errors.
            return tool_error("Unable to read evidence.")

    async def run() -> None:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())

    # The SDK's protocol logs can include untrusted request metadata.
    logging.getLogger("mcp").setLevel(logging.CRITICAL)
    anyio.run(run)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve a UCDE evidence ledger read-only over MCP stdio.")
    parser.add_argument("--db", required=True, help="Path to an initialized evidence store")
    args = parser.parse_args(argv)
    try:
        store = MemoryStore(args.db, read_only=True)
    except (OSError, sqlite3.Error, ValueError):
        print("Unable to open the evidence store read-only. Select an initialized UCDE ledger.", file=sys.stderr)
        return 1
    try:
        _serve(store)
    except ImportError:
        print("MCP support requires the optional ucde[mcp] dependencies.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
