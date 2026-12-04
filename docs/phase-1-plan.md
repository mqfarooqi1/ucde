# Phase 1 implementation plan

The initial build delivers an offline evidence ledger and retrieval path through Python, CLI and a local MCP process. The memory specification defines the behavior and the benchmark holds eligibility constant across rankers. Python with embedded SQLite keeps deployment feasible on the inspected Windows host.

| Work package | Interfaces | Verification |
|---|---|---|
| Ledger and ranking | `MemoryStore`, `Evidence`, `Revision`, `SearchResult` in `python/ucde` | Historical correction and retraction, scope selectors, query quoting, bounded vectors, transaction conflict, reopen and purge |
| Entrypoints and local inference | `ucde` CLI, fixed-tool MCP stdio server, Ollama loopback adapter | CLI process round trip, MCP initialize/list/call via subprocess, HTTP protocol fixtures and rejected remote destinations |
| Benchmark and adoption examples | Reproducible labeled wheat and assay fixtures, runs across lexical/recency/RRF and adaptive ablations | Fixed seeds, evidence metrics, latency and versioned results, independently verify a baseline and failure cases |
| Packaging and operations | Offline wheel install, container recipe, CI, status, ADR and threat model | Build and install from local wheel, execute all tests and benchmark from the documented commands |

Work starts with tests for behavior and a verified failure. Each package runs directly on ordinary Python with SQLite FTS5. Planned dependent interfaces and future phase gates are in the root documentation and status log.

## Shared Python interface

- `from ucde import Evidence, MemoryStore, ConflictError, ValidationError` after installation or with `PYTHONPATH=python`.
- `Evidence(id, text, subject, variable, method, scale, observed_at, source, locator, context={}, confidence=0.5, importance=0.5, embedding=None, embedding_space=None, source_sha256=None)` is a dataclass. Use keyword arguments. Date inputs accept aware `datetime` or ISO 8601 strings. Context is a string map. Embedding vectors are finite and nonzero.
- `MemoryStore(path, *, clock=None, read_only=False)` accepts a filesystem path and optional `() -> datetime`. Each method owns its connection, and the store is usable from concurrent threads. The path is a file, with one file per access boundary.
- `put(evidence, *, expected_revision=0) -> Revision`, `history(id, *, after_revision=0, limit=None) -> tuple[Revision, ...]`, `retract(id, *, expected_revision, source, locator) -> Revision`, `restore(id, revision, *, expected_revision, source, locator) -> Revision`, `purge(id, *, expected_revision) -> bool`.
- `search(query, *, context=None, subject=None, variable=None, method=None, scale=None, known_at=None, observed_after=None, observed_before=None, target_at=None, limit=10, candidate_limit=200, vector_scan_limit=5000, strategy="adaptive", embedding=None, embedding_space=None) -> SearchResult`. Strategies are `adaptive`, `lexical`, `recent`, `dense`, `rrf`, `no-time`, `no-quality`, and `nearest`. Both optional observation bounds are inclusive. The `nearest` strategy requires `target_at`. ISO 8601 timestamps in outputs use UTC.
- `Revision` carries `evidence`, `revision`, `recorded_at`, `retracted`, `restored_from`. `SearchHit` carries `revision`, `score`, `lexical_rank`, `dense_similarity`, `temporal`, `quality`. `SearchResult` carries `hits`, `lexical_candidates`, `dense_candidates`, `vector_scan_truncated`. Use `dataclasses.asdict` for JSON serialization.
- `ConflictError` and `ValidationError` derive from `ValueError`. Invalid or unsupported data is rejected before any mutation.
