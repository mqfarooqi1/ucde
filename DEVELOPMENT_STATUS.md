# Development status

## 4 December 2026 · Phase 1 foundation

Phase 0 is documented in the [research assessment](research/phase-0-assessment.md), three competitive landscapes, the [formal specification](specifications/evidence-memory-v1.md), and the [threat model](security/THREAT_MODEL.md). The initial product is versioned experimental evidence memory. Crop observations and a fictional nonpatient assay use the same storage and retrieval API. Apache-2.0 and an embedded Python/SQLite core were selected for the initial implementation.

Phase 1 includes optimistic revision updates, history and replay, corrections, retraction and restoration, purge, exact comparability selectors, snapshot-specific BM25, a bounded optional cosine channel, a temporal ranker with baselines and ablations, a typed Python SDK, CLI, a ledger integrity audit, read-only MCP stdio tools, and a loopback Ollama adapter. The [walkthrough](examples/README.md) shows the original source, a correction that moves the observation to a different context, and an independent assay record. MCP was exercised with the official Python SDK 2.3 in a real stdio subprocess, through both the initialize handshake and the per-request protocol. Ollama endpoints were exercised against HTTP fixtures. The project wheel built and installed into a separate virtual environment without package index access.

The [AGIcam example](examples/README.md) exercises observed-date and row-level provenance on six published wheat records. The importer accepts the original checksummed files offline. The full source ingestion was subsequently exercised in the Phase 2 pilot below. The dataset provides capture days and hours. [AGIcam dataset](https://zenodo.org/records/17970104).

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

- The Phase 1 benchmark uses generated judgments and a small corpus. The Phase 2 pilot adds original research data and independent source-derived judgments. Domain-expert relevance judgments, external system comparisons, learned embedding performance, scale and novelty remain open.
- The prototype uses exact context IDs and never infers comparability, unit conversions, or causal effects. It returns source pointers without independently verifying them. Crop terminology informs the data model. MIAPPE/BrAPI conformance and biomedical interoperability are future adapter work.
- Hosted CI passed at commit e910588 on Ubuntu, Windows and macOS with Python 3.11 and 3.15, and on Ubuntu with 3.12 to 3.14. It exercised unit tests, a benchmark smoke run, the walkthrough, a wheel build and version checks. Ruff and mypy run in a separate job. A container job builds the Docker image, round-trips evidence with network access disabled and a read-only root file system, and runs the Compose service. Live Ollama model inference, Rust services and bindings, federated stores, durable external workflows, distributed inference, and enterprise security remain future work. See the [roadmap](ROADMAP.md).

## 4 December 2026 · Phase 2 public-data pilot

The [two-domain pilot](benchmarks/real_data/README.md) ran against 21,280 original AGIcam wheat CSV rows and 1,103 OptB88-vdW calculations from NIST JARVIS-DFT 2D v8. Both sets have 20 answerable questions and four negative controls. Their labels were prepared from the original files before retrieval. Domain-expert review remains open. The [raw report](benchmarks/results/real-data-pilot.json) recorded zero integrity errors. A separate audit resolved all 279 reported citations to 85 distinct raw dataset locators.

Adaptive and snapshot BM25 scored .600 nDCG@3 for AGIcam and 1.000 for JARVIS. Recency scored .600 and .921, respectively. The adaptive ranker missed every relevant record on the eight AGIcam target-date questions. Source inspection confirmed that lexical candidates contained all judged records. This surfaced a ranking weakness at the week scale before any weight changes. Human time-to-source measurements remain open.

## 4 December 2026 · Short date windows

The SDK, CLI, and MCP search now accept an inclusive lower observation bound alongside the inclusive upper bound. The opt-in `nearest` strategy orders eligible matches by exact distance from the target date before enforcing each candidate limit. Both bounds apply to the selected snapshot revision. The [search specification](specifications/evidence-memory-v1.md#nearest-observation-mode) describes score components, tie breaks, and the dense scan limit.

The [AGIcam holdout](benchmarks/real_data/README.md#held-out-date-windows) used 20 fresh answerable observation scopes, four negative controls, and the full 21,280-row corpus. On the held-out temporal labels, unbounded adaptive ranking scored .082 nDCG@3. Adaptive, BM25 and recency scored .844 with identical windows. Nearest reached 1.000, with all four windowed strategies returning a relevant result on every answerable case. A raw-file audit resolved 268 citations. The 64 automated tests passed. The holdout measures explicit time-proximity requests with supplied filters and source-derived labels.

## 4 December 2026 · Atomic release replay

The SDK groups writes and retractions into one SQLite transaction at a shared recording timestamp. A release becomes visible in full at that cutoff. Exact ID lookup can reconstruct any retained recording cutoff without searching or applying observation filters. All expected revisions are checked inside the transaction.

The [JARVIS replay](benchmarks/real_data/README.md#replay-two-published-jarvis-releases) verified 4,412 historical lookups and 1,103 histories across two official releases, with zero mismatches. Using the latest release to answer at the earlier cutoff would expose 27 future calculations and give all 1,076 shared IDs the later citation. Numerical band gaps stayed the same for the shared IDs. The controlled cases verified numeric changes, snapshot removals, and transaction rollback.

## 4 December 2026 · Portable evidence packets

The CLI and Python SDK export scoped text search results as versioned JSON with the historical cutoff, ordered revisions, and citations. A recipient can verify the packet offline and supply a separately obtained SHA-256 digest for comparison with a trusted copy.

Both [public examples](examples/README.md#portable-packets-from-published-datasets) matched their original values, locators, and source file digests. The JARVIS example exported the v7 value and formula label after both releases had been loaded. A second run regenerated both files byte-for-byte on this host. Verification accepted the detached originals and rejected a copy with an edited citation. All 84 automated tests passed.

## 4 December 2026 · Evidence packet comparison

The SDK and CLI verify two exported packets before comparing their search settings and results. The comparison reports field-level changes to evidence, source citations, revision metadata, and ranking for each shared ID. Records found on either side reflect the returned result sets.

An offline comparison of the pinned JARVIS v7 and v8 packets for `JVASP-6826` reported the formula label change from `Bi2Se2Te` to `Bi2TeSe2`, the later archive citation, and the move from revision 1 to revision 2. Both source records report a 1.167 eV OptB88-vdW band gap.
