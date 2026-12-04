# Development status

## 4 December 2026 · Phase 1 foundation

Phase 0 is documented in the [research assessment](research/phase-0-assessment.md), three competitive landscapes, the [formal specification](specifications/evidence-memory-v1.md), and the [threat model](security/THREAT_MODEL.md). The initial product is versioned experimental evidence memory. Crop observations and a fictional nonpatient assay use the same storage and retrieval API. Apache-2.0 and an embedded Python/SQLite core were selected for the initial implementation.

Phase 1 includes optimistic revision updates, history and replay, corrections, retraction and restoration, purge, exact comparability selectors, snapshot-specific BM25, a bounded optional cosine channel, a temporal ranker with baselines and ablations, a typed Python SDK, CLI, a ledger integrity audit, read-only MCP stdio tools, and a loopback Ollama adapter. The [walkthrough](examples/README.md) shows the original source, a correction that moves the observation to a different context, and an independent assay record. MCP was exercised with the official Python SDK 2.3 in a real stdio subprocess, through both the initialize handshake and the per-request protocol. Ollama endpoints were exercised against HTTP fixtures. The project wheel built and installed into a separate virtual environment without package index access.

The [AGIcam example](examples/README.md) exercises observed-date and row-level provenance on six published wheat records. The importer accepts the original checksummed files offline. This workspace verified the published excerpts and fixture-based checksum enforcement. Full source ingestion wasn’t run because the workspace shell could not resolve the source host. The dataset provides capture days and hours, with no source revision history for replay. [AGIcam dataset](https://zenodo.org/records/17970104).

## Measured retrieval results

The [raw benchmark report](benchmarks/results/phase1-synthetic.json) contains 288 observation IDs, 324 events, 180 queries with 36 negatives, and 720 timings per strategy. Six strategies shared a 12-candidate lexical cap and used `k=3`. A Windows 11 machine with an Intel Core 7 150U, 12 logical CPUs, Python 3.14.10 and SQLite 3.50.4 ran the benchmark without embeddings or a model server.

| Strategy | Recall@3 | Precision@3 | MRR@3 | nDCG@3 | p95 ms |
|---|---:|---:|---:|---:|---:|
| Adaptive | .7222 | .5301 | .8588 | .6908 | 3.917 |
| Snapshot BM25 | .6476 | .4560 | .7870 | .6154 | 4.067 |
| Recency | .7396 | .5417 | .7500 | .6756 | 4.029 |
| RRF | .6887 | .4954 | .7836 | .6481 | 3.835 |
| No time | .6476 | .4560 | .7870 | .6154 | 4.101 |
| No quality | .7245 | .5324 | .8623 | .6888 | 4.102 |

Adaptive beats BM25 by .0754 nDCG@3 on this synthetic mix, with a paired cohort bootstrap interval of [.0647, .0862]. The difference against recency is .0153 [−.0198, .0516]. Explicit target-date questions drive much of the improvement. Recency leads on untargeted audits and achieves higher overall recall. All integrity counters were zero across 2,052 returned hits, including scope, source pointer, version and cutoff checks. These checks validate the exercised fixtures. See the [benchmark method and limitations](benchmarks/README.md).

## Limits and continuation point

- The benchmark uses generated judgments and a small corpus. Real-data retrieval effectiveness, independent judgments, external system comparisons, learned embedding performance, scale and novelty remain open. The first continuation is the full source-pinned AGIcam import, a second biological experiment source with different contexts, and an independently judged question set. Benchmark the exact filters, snapshot BM25 and recency independently before tuning.
- The prototype uses exact context IDs and never infers comparability, unit conversions, or causal effects. It returns source pointers without independently verifying them. Crop terminology informs the data model. MIAPPE/BrAPI conformance and biomedical interoperability are future adapter work.
- Hosted CI passed at commit e910588 on Ubuntu, Windows and macOS with Python 3.11 and 3.15, and on Ubuntu with 3.12 to 3.14: unit tests, a benchmark smoke run, the walkthrough, a wheel build and version checks. Ruff and mypy run in a separate job. A container job builds the Docker image, round-trips evidence with no network and a read-only root file system, and runs the Compose service. Live Ollama model inference has not been exercised. Rust services and bindings, federated stores, durable external workflows, distributed inference, and enterprise security remain future phases. See the [roadmap](ROADMAP.md).
