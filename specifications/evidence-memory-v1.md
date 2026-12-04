# Evidence memory v1

UCDE retrieves versioned observations with their experimental context and source records. The first users are plant breeders and genetics researchers who need to recover evidence across seasons, sites and methods. A parallel synthetic assay example tests reuse in biomedical research. The core accepts structured evidence plus narrative text and has no crop-specific or clinical dependencies.

## Experimental identity and time

Each observation has an operator-supplied identifier, subject, variable, method, scale, portable `context` string map, `text`, `source`, source `locator`, and timezone-aware observation timestamp (`observed_at`). A variable name alone does not imply comparability. Search can require exact subject, variable, method, scale and any supplied context keys. Values and thresholds remain in the source narrative in v1. Preserve explicit identifiers and the original scale in adapters. Do not infer unit equivalence, genetic identity, or causal effect.

Revisions are immutable. Each carries a UTC recording time (`recorded_at`), an increasing per-observation revision token and the source fields. A correction or retraction requires the expected previous token. Use the returned value for the next write. New observations use expected token `0`. The first stored token can exceed `1` after a purge or an upgrade. Purge advances a database-wide revision floor so a stale writer cannot match a recreated ID. It retains no per-ID record.

To reconstruct a snapshot for cutoff `K`, choose the highest revision with `recorded_at ≤ K` for each observation. Exclude retracted revisions. Apply the inclusive observation upper bound `O` (`observed_before`), optional inclusive lower bound (`observed_after`), and exact selectors after selecting the snapshot. Both bounds use normalized UTC timestamps. `O` defaults to `K`. If the caller supplies both observation bounds, the lower bound must be at or before the upper bound. A corrected observation must not cause an earlier revision to reappear merely because the newer revision fails a context or window constraint. Recording times increase strictly across new commits to one ledger. If the wall-clock reading ties, the ledger advances the prior logical time by one microsecond. A backwards wall clock causes a write conflict. An omitted `known_at` uses the later of the current clock and last recorded time. Independent observations keep distinct IDs even when they disagree. Restoration appends a revision from historical content with new restoration provenance. Purge removes all revisions and local index entries. Replay depends on the records the ledger still holds.

`apply_batch` takes an ordered iterable of `EvidenceWrite(evidence, expected_revision=0)` and `EvidenceRetraction(id, expected_revision, source, locator, source_sha256=None)`. Each ID may appear once per batch. The ledger allocates one recording timestamp and commits the revisions, index changes, and recording clock together. A conflict or validation error rolls the batch back. The returned revisions follow the input order. An empty batch returns an empty tuple. An inclusive recording cutoff at the batch time sees the complete batch. `get(id, known_at=...)` resolves one active revision by ID and recording time, independent of its observation time. Retractions suppress earlier revisions at and after their recording time.

## Ledger invariants

After its first token, each later revision of an observation takes the next consecutive token, and recording times never decrease within an observation. A retraction follows an active revision. A restoration names an earlier active revision of the same observation. Each stored payload is in validated form, and its indexed columns, token count and search entry are derived from it. No recording time exceeds the ledger's clock watermark. `verify` checks these invariants and SQLite's own integrity check in one read transaction, without writing. A violation means the file was damaged or changed outside the ledger API.

## Candidate selection

1. Build the eligible snapshot and apply hard scope and context constraints.
2. Use bound, quoted SQLite FTS5 term queries to match eligible observations, then choose the top `B` by BM25. Compute term document frequencies and average length inside the eligible snapshot so later or incompatible observations cannot change the historical order. For observations with an optional embedding from the requested embedding space, consider at most `V` eligible vectors in recent-observation order and find the `B` nearest with positive cosine similarity. Use the union of lexical and dense candidates. If there are no matches and the query is empty, select by observed date. A nonempty query may return zero results.
3. Treat a compatible embedding space as a model/version identifier and fixed vector dimension. Callers assign that identifier. Never compare vectors across spaces. Dense retrieval is optional, and the engine never makes an inference request during search.
4. By default, return at most 10 results from at most 200 candidates per channel. Bound the exact scan and report whether it was truncated. Candidate generation can miss relevant older or weakly worded observations. SQLite snapshot work may exceed the candidate cap.

## Reference ranker

Let `L=1/(1+0.1(r−1))` for lexical rank `r`, zero if absent. Let `D=max(0, cosine)` for an eligible dense match, zero if absent. Define relevance `R=max(L,D)`. Let `Q=(confidence+importance)/2`, two caller priors in `[0,1]` which carry no statistical calibration. `T=2^(−|observed_at−target|/h)` for an explicit target, using half-life `h=180` days. Without a target date, use `T=2^(−max(0,O−observed_at)/365 days)`. `O` defaults to `K`. Return rank components with every hit.

`score = R × (w_r + w_t T + w_q Q)`

| Ranker | `w_r` | `w_t` | `w_q` |
|---|---:|---:|---:|
| Adaptive, with a target date | .45 | .45 | .10 |
| Adaptive, without a target date | .70 | .15 | .15 |
| No time | `w_r + w_t` | 0 | `w_q` |
| No quality | `w_r + w_q` | `w_t` | 0 |

Other baselines are lexical rank, pure recency, cosine and reciprocal rank fusion over lexical and recency ranks with `k=60`. All use the same snapshot and selectors. Recency breaks score ties, followed by observation identifier. Return exact score contributions, candidate counts and the truncation flag. Rank weights are hypotheses. Similarity, quality and recency cannot rescue incompatible experimental context.

## Nearest observation mode

The `nearest` strategy requires `target_at`. It orders eligible results by the absolute observation-time distance `Δ` from that instant and reports `score=1/(1+Δ_days)`. At equal distances, prefer the better snapshot BM25 rank if present, then higher dense similarity, more recent observation time, and ascending ID. Lexical acquisition computes BM25 positions across the eligible lexical matches and applies the candidate limit after selecting by date distance. An empty text query without matches in either retrieval channel browses eligible records by distance. For embeddings, distance selects among positive matches in the scanned vector subset. The existing vector scan limit can exclude closer vectors, and the response flags that truncation.

For `N` versions, `E` eligible observations, `d` embedding dimensions, and `C≤2B` retrieved candidates, the dense dot products are `O(min(E,V)·d)` and final sort is `O(C log C)`. The rolling dense top list uses `O(B·d)` space and incurs up to `O(V log B)` heap work. The SQLite snapshot may scan `O(N)` rows plus ordering or index work. With `M` matching texts and `W` tokens in those texts, lexical ranking counts `O(W)` tokens and stores `O(Mq)` term counts for `q` query terms. The cap bounds returned candidates but not the number of matching documents inspected for historical statistics. Search does not reverse the effect of a physical purge.

## Portable evidence packets

`export_packet` runs a text search at a required recording cutoff. Version `ucde.evidence-packet.v1` stores `format`, `payload`, and `sha256`. The payload contains the request, including UTC cutoff, observation bounds, selectors, and ranking parameters, and the ordered search result with its citation and ranking fields. The evidence projection contains the text, experimental context, and source locator and digest. Observation time follows the search defaults when a request bound is `null`.

Compute the receipt over `{"format": format, "payload": payload}` encoded as UTF-8 JSON with Python's `sort_keys=True`, `ensure_ascii=False`, `allow_nan=False`, and separators `(",", ":")`. This preserves array order and permits whitespace and object key order to change at transport. The embedded SHA-256 checks packet content integrity. An independently obtained digest enables comparison with a trusted copy. Verification checks the packet and its citation fields offline. Checking the upstream source uses its locator and source digest.

`compare_packets` verifies both packets and matches their returned hits by evidence ID. Its report, `ucde.evidence-comparison.v1`, includes the two packet digests, recording cutoffs, effective observation ceilings, and any differing request settings. Shared hits report field-level changes in evidence, citation, revision metadata, and ranking, including one-based result position. IDs are sorted by identifier in the output. Membership applies to the two returned result sets, whose ranking and size limits can exclude eligible records.

## Claim and limits

Hypothesis H1. Hard experimental comparability constraints plus target-aware time ranking improve retrieval of citable evidence from a historical snapshot over lexical, recency and RRF baselines under an equal candidate budget. Use oracle labels assigned from experimental context and the question before inspecting rankings. Measure false context matches separately. Test on synthetic confounders first, then a public, independently labeled dataset. A synthetic win shows a mechanism on that fixture. A field result requires independently curated questions, real datasets, and comparison with an adapted competitor. The engine surfaces conflicting rows and correction provenance, with scientific interpretation left to the researcher.
