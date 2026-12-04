# Architecture

The unit of deployment is a Python process and one local evidence database. The SDK and CLI use the same typed ledger as the read-only MCP process. An optional, separately managed Ollama process supplies inference and explicit embeddings. No inference runtime is required to write or search observations.

```mermaid
flowchart LR
    F[Trial or assay records] --> S[Python SDK or CLI]
    S --> L[Versioned ledger]
    M[Local MCP over stdio] -->|Read-only| L
    L --> D[(SQLite revisions and FTS5)]
    D --> R[Snapshot, context selectors and ranker]
    R --> P[Ranked revisions and source locators]
    S -->|Explicit request only| O[Ollama on numeric loopback]
```

| Requested module | Phase 1 boundary | Next dependency |
|---|---|---|
| Cognitive Memory | Typed observations, immutable revisions, correction, retraction, restore and purge | Expiration, consolidation and portable export need workflow and retention requirements |
| Agentic Data | One embedded store with exact metadata and time filtering | A standards-aligned importer and a second source to justify federation |
| Inference | Optional loopback discovery, explicit generation and embedding | Real model runs before routing or scheduling |
| Retrieval | FTS5 candidates, eligible-corpus BM25, optional cosine, deterministic temporal re-ranking | Real retrieval labels, scale profiling and model-version resolution |
| Recovery | SQLite commits and optimistic revision checks | Durable workflow state and external idempotency boundaries |
| Verification and Provenance | Source, locator, optional checksum, clock times, retained revisions and a read-only integrity audit | Evidence relations, contradiction adjudication, independently verified provenance and a hash-chained history |
| Security | Local file and OS access boundaries, defensive SQLite connections, fixed read-only tools, no implicit egress | Authentication, delegated policy, signed audit and key management |
| Interoperability | Python SDK, CLI, MCP stdio for both the handshake and per-request protocols | Stable import/export formats and a profiled reason for REST, Rust or gRPC |

## Decisions

- **001. Python and SQLite first.** A typed, standard-library core gives offline installation and a small runtime surface. Use SQLite transactions with `BEGIN IMMEDIATE` for writes, `synchronous=FULL`, and an explicit read transaction per search. One writer at a time serializes compare-and-swap. Store the database on a local filesystem. Validate the application ID and schema before using a file.
- **002. Separate recording time from observation time.** Apply context filters after selecting the latest revision known at the cutoff. This prevents a superseded revision from resurfacing under its former context. Use filtered snapshot statistics for lexical ranking so future evidence cannot reorder historical results. Persist a transactional clock watermark and a post-purge revision floor. Physical deletion changes available history. A writable open upgrades the earlier pre-release schema. Historical timestamps already recorded by that schema are preserved.
- **003. Treat provenance as data.** Return stable source references without dereferencing them. Append independent observations under independent IDs. Retraction and restoration record their own source and link restoration to the restored revision. Systematically verifying claims and merging identifiers require later protocols.
- **004. Use narrow entrypoints.** MCP opens the specified database in read-only mode. CLI and SDK use local filesystem permissions. Inference cannot open the evidence store through its API. Each broader deployment needs its own identity, policy and resource controls.
- **005. Treat the database file as input.** A file can come from a backup, a colleague or an attacker, and its schema is SQL that SQLite runs. Every connection sets `trusted_schema=OFF`, allows no attached databases and, on Python 3.12+, enables SQLite's defensive mode. Opening refuses triggers, views and core tables that are not ordinary tables. `verify` re-derives ledger invariants from stored payloads. `checkpoint` compares a stream of retained revisions with a separately saved digest. The opt-in schema 3 chain also commits each write and purge in the same transaction as the corresponding evidence and index changes. Verification can check that chain against a [separately saved head](specifications/ledger-chaining-v3.md).

See the [formal retrieval specification](specifications/evidence-memory-v1.md), [benchmark methodology](benchmarks/README.md), and [security threat model](security/THREAT_MODEL.md).
