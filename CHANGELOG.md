# Changelog

## Unreleased

- Packet checks now refuse a revision number below 1 or above 2^63 - 1, the largest a ledger can store, and a `restored_from` that does not name an earlier revision, even when the packet's own digest is valid. `ucde verify-packet`, `ucde compare`, `ucde replay` and `replay_evidence_packet` all apply them.
- `MemoryStore.recording_watermark()` raises `ValidationError` when the stored watermark is missing or not normalized UTC. `export_evidence_packet` then reports "Unable to read evidence." instead of blaming the caller's arguments, and `ucde verify` reports a malformed clock watermark instead of comparing it as text.
- `ucde demo` stops with a one-line "departed from its story" error, not a `KeyError`, if the comparison no longer shows the expected changes.
- The MCP server description now matches the MCP Registry entry and mentions receipts. A test keeps the two equal.
- The build requires setuptools 84.2.1 instead of 81.0.0, which clears two Dependabot alerts on the build requirement.
- A new MCP test replays a packet from `ucde export` that exceeds the MCP export bounds, and the test that replays with the CLI no longer blocks the event loop.
- The threat model names what replay checks before it reruns a search.

## 0.3.0

- Add two read-only MCP tools that make answers checkable.
  - `export_evidence_packet` runs the same search as `search_evidence` and returns it as a portable packet with its SHA-256 digest. Without `known_at` it pins the recording cutoff to the ledger's latest recorded change, so the receipt replays unchanged as the ledger grows, and it keeps the observation ceiling and ranking of the search. It refuses a cutoff in the future.
  - `replay_evidence_packet` checks a quoted receipt. It requires the expected digest, accepts packets of up to 8 MiB, reruns the saved search on the server's ledger and reports what changed.
  - Errors are fixed texts that never echo the input. The server instructions tell agents to keep the packet with the digest, and that a receipt does not show that the sources are correct.
- Add `ucde demo`, a one-minute tour on a synthetic wheat ledger: an agent's receipt, a correction, a replay that still matches, a comparison, and a purge that replay detects. It uses a temporary ledger, or keeps one at a new `--db` path. The README shows its output.
- Add `MemoryStore.recording_watermark()`, the time of the ledger's latest recorded change, and `ucde.packet.DigestMismatchError`, raised when an intact packet does not match an expected digest.
- Add `SUPPORT.md` with the free and paid support paths. Add a support section to the README, a support link in the issue chooser, a specification note on agent receipts, and a threat-model row for packets supplied by an agent.

## 0.2.1

- Add `ucde --db PATH mcp`, which starts the read-only MCP server from the main command. It prints nothing of its own to standard output, which belongs to the protocol.
- Add `server.json` for the MCP Registry as `io.github.mqfarooqi1/ucde`, launched as `uvx --with mcp==2.3.0 ucde --db PATH mcp`. The release workflow checks that the entry and the README ownership marker match the package version, and after the PyPI upload it publishes the entry with a checksum-verified `mcp-publisher` 1.8.21 and GitHub OIDC. A test keeps the entry, the package version and the tested SDK pin in step.
- Rewrite the README around a cross-platform quick start, a time-travel example, and MCP setup for Claude Code, Claude Desktop, Cursor and VS Code. Links and the logo use absolute URLs so they work on PyPI.
- Add CodeQL code scanning for the Python package and the workflows, issue forms, a pull request checklist and a Glama maintainer file. Expand the package keywords, classifiers and project links.
- Direct vulnerability reports to GitHub private vulnerability reporting, and record the release date in `CITATION.cff`.

## 0.2.0

- Add opt-in schema 3 ledger chains, safe copy upgrades, and verification against independently saved chain heads.
- Package verified history archives as RO-Crate 1.2 with a checkpoint receipt and a W3C PROV-O graph.
- Export checkpoint history as a portable JSON Lines archive and verify it offline against a separately saved digest.
- Capture and compare read-only SHA-256 checkpoints of all retained revisions through a recording cutoff.
- Replay a verified packet against a read-only ledger and report whether the historical query reproduces its original results and digest.
- Compare verified historical packets offline and report field-level changes in evidence, citations, revisions, and ranking.
- Export versioned historical evidence packets with citations and verify their SHA-256 offline with `ucde verify-packet` or the Python SDK.
- Add atomic evidence batches, exact historical ID lookup, and verification against two archived JARVIS dataset releases.
- Add inclusive observation-date bounds and nearest-date ranking to the Python SDK, CLI, and MCP search tool.
- Add reproducible tests on pinned public research data, including an independent AGIcam date-window holdout and direct citation checks.
- Open every evidence file defensively. The schema stored in a file may not call functions or virtual tables that SQLite has not marked safe (`trusted_schema=OFF`), no statement can attach another database, and on Python 3.12+ SQLite's defensive mode blocks schema edits and direct writes to the search index's internal tables. A file that defines a trigger or view, or replaces a core table with a view or virtual table, is refused before use.
- Add `MemoryStore.verify()` and `ucde verify`, a read-only audit. It runs SQLite's integrity check, then re-derives the ledger invariants from the stored payloads: consecutive revisions per observation, recording times in order and within the clock watermark, valid retractions and restorations, payloads in validated form, and index columns, token counts, search entries and embedding dimensions that match them. `ucde verify` exits 1 when it finds a problem. A malformed file produces a report, not a traceback.
- Add `ucde.__version__`, `ucde --version` and `ucde-mcp --version`. The package metadata reads its version from `ucde.__version__`.
- Move the MCP server to the MCP Python SDK 2.x, pinned to the tested release (`mcp==2.3.0`). It serves the initialize handshake (protocol 2025-11-25) and the per-request protocol that `server/discover` selects (2026-07-28). Tools carry titles, complete annotations, documented arguments and exact output schemas, and every result repeats its JSON as text for older clients. An unknown tool name returns the JSON-RPC invalid-params error. The tool list and server description carry a one-hour public cache hint.
- CI tests Python 3.11 and 3.15 on Linux, Windows and macOS and 3.12 to 3.14 on Linux, runs `pip check`, ruff and mypy, and builds the container image, then round-trips evidence in it with no network and a read-only root file system. Dependabot proposes workflow action updates monthly.

## 0.1.0 (local milestone)

- Add an SQLite evidence ledger with compare-and-swap revisions, historical cutoffs, provenance, restoration and retraction.
- Add metadata-constrained BM25 and optional cosine retrieval with temporal ranking, baselines and ablations.
- Add Python and CLI access, a read-only MCP stdio server and an explicit Ollama loopback adapter.
- Add synthetic crop-trial and nonpatient assay examples, reproducible benchmarks, and Phase 0 research documentation.
