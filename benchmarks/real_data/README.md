# Two-domain public-data pilot

This pilot tests whether the same UCDE search and provenance interface works for agricultural field measurements and computed materials properties. The input files are pinned by publication version, publisher MD5 and SHA-256. The benchmark runs offline once those files are available.

| Corpus | Evidence unit | Exact source locator | Time meaning |
|---|---|---|---|
| AGIcam v1 | One published spring or winter wheat vegetation-index mean | Original CSV file and line | Capture day, with the publisher's hour retained as metadata and no inferred timezone |
| JARVIS-DFT 2D v8 | One calculated OptB88-vdW band gap in eV | Original `JVASP-*` calculation ID in the pinned release | Release day encoded as a required ledger timestamp. Per-calculation dates were unavailable. |

AGIcam's original sensor measurement tables are published by Sangjan and colleagues under CC BY 4.0. The pilot reads the two CSVs only. The JARVIS import reads the curated NIST archive with Figshare file ID `38521268`. It retains literal zero band gaps as reported and omits neither CSV nor archive source identifiers. Raw inputs are stored outside tracked source in `.pilot-data/`. [AGIcam versioned deposit](https://zenodo.org/records/17970104), [NIST JARVIS documentation](https://jarvis-materials-design.github.io/dbdocs/thedownloads/#2d-materials-curated-data), [JARVIS-DFT 2D v8](https://doi.org/10.6084/m9.figshare.6815705.v8).

## Reproduce

Run these commands from the repository root in PowerShell. Use Python with SQLite FTS5 and JSON support.

```powershell
$env:PYTHONPATH = 'python'
python -m benchmarks.real_data.sources
python -m benchmarks.real_data --output benchmarks/results/real-data-pilot-new.json
python -m benchmarks.real_data.audit benchmarks/results/real-data-pilot-new.json
```

For a POSIX shell, use `export PYTHONPATH=python`. The first command obtains the pinned files from public repositories, or validates existing files without a network request. You can pass `--data-dir` if the files are already elsewhere. The benchmark builds a fresh temporary database for each corpus. It uses SQLite ledger writes and the same Python lookup interface an application uses. It leaves any existing report intact. The citation audit resolves the report's pointers directly against the original CSV and ZIP files.

## Evaluation design

- Independent assistants prepared the two sets of source-derived judgments directly from the original data files before examining UCDE rankings. Each corpus has 20 answerable questions and four empty controls. The [AGIcam questions](agicam_questions.json) include exact citations, same-day comparisons, date targets and observation cutoffs. The [JARVIS questions](jarvis_questions.json) include exact IDs, formula and symmetry cohorts, and a reported-value lookup. Domain-expert relevance judgments remain future work.
- The three rankers receive identical keywords, exact filters and candidate limits. Compare adaptive ranking, snapshot BM25 (`lexical`) and a recency rerank over the same lexical matches (`recent`). The report separates query families and reports Recall@3, Precision@3, MRR@3 and nDCG@3 on answerable cases. Where a question has more than three correct records, Recall@3 has a ceiling below 1. Fixed keywords and given filters make this a retrieval test. Natural-language filter extraction and learned embeddings are outside the run.
- Each result is checked for source identifiers, locators and digests, version, comparability filters and both clock cutoffs. Repeated runs check the order of returned locators. Any nonzero integrity counter yields a failure exit code. Source integrity uses the pinned input bytes and their deterministic import mapping. Relevance grades for the targets come from the separate question files.
- The retrieval pilot imports one snapshot per corpus. It starts the recording clock at deposit availability and advances each inserted revision by a logical tick. The separate release replay below loads two published materials snapshots and assigns one recording timestamp to each complete release.
- Each strategy gets one scored pass and three interleaved timing sweeps by default. Latency measures in-process lookup through the public SDK. Ingestion is timed separately. Human time-to-source remains unmeasured.

## Results

The [saved run](../results/real-data-pilot.json) used Windows 11, Python 3.14.10, and SQLite 3.50.4. It loaded 21,280 AGIcam records in 208.3 seconds and 1,103 JARVIS records in 8.0 seconds. Each corpus had 24 questions and 72 timing samples per strategy. Each returned citation resolved directly to the pinned upstream files in a separate audit, including 279 returned citations and 85 distinct locators. All negative controls returned zero hits. The benchmark found no mismatched provenance, scope, versions, or explicit observation and publication cutoffs.

| Dataset | Ranker | Recall@3 | nDCG@3 | p95 lookup |
|---|---|---:|---:|---:|
| AGIcam | Adaptive | .600 | .600 | 247 ms |
| AGIcam | Snapshot BM25 | .600 | .600 | 211 ms |
| AGIcam | Recency | .600 | .600 | 218 ms |
| JARVIS-DFT 2D | Adaptive | .891 | 1.000 | 11.7 ms |
| JARVIS-DFT 2D | Snapshot BM25 | .891 | 1.000 | 11.5 ms |
| JARVIS-DFT 2D | Recency | .858 | .921 | 11.9 ms |

On AGIcam, all three rankers found the expected evidence for the 12 exact-source, same-day and observation-cutoff questions. All three missed the relevant records on the eight target-date questions. These cases use a ±4-day relevance window. They pass `target_at` as a ranking signal and apply no hard window filter. The adaptive ranker's top-three dates landed 11–48 days after the requested target. Its 180-day half-life provides little separation across the week-scale dates, and lexical rank dominates the final order.

After the main run, a separate check loaded all original rows matching at least one of the eight target-date scopes. Each question's full lexical candidate list contained every judged source record, with 9–38 candidates per question under a cap of 200. Sorting those same candidates by absolute distance from the requested date gave 1.000 nDCG@3 on each of the eight questions. This is a diagnostic on the same labels. A date-window or time-scale change needs evaluation with newly judged questions before making a performance claim.

JARVIS has no per-calculation timestamps for this release, so its adaptive time component applies the same date to all records. Lexical relevance helped on some reported-value lookups. For formula groups with more than three valid calculations, the cutoff limits recall even when each of the three returned records is relevant.

## Held-out date windows

The [frozen AGIcam holdout](agicam_date_holdout.json) contains 20 answerable questions and four controls. The answerable cases cover both wheat CSVs, all seven vegetation indices, and 20 independently selected observation scopes disjoint from the earlier pilot's positive scopes. They include targets at each endpoint, targets within or away from a capture date, and equidistant captures. The allowed window spans one to four calendar days, measured as the difference between its inclusive endpoints. Graders derived relevance directly from the original rows before running retrieval. All closest dates receive the highest grade. Other rows within scope and the window receive lower grades as they get farther from the target.

Run the same verification after obtaining the pinned files.

```powershell
$env:PYTHONPATH = 'python'
python -m benchmarks.real_data.date_validation --output benchmarks/results/agicam-date-holdout-new.json
python -m benchmarks.real_data.audit benchmarks/results/agicam-date-holdout-new.json
```

The main comparison applies the same inclusive observation window and context to adaptive, BM25, recency, and nearest. The unbounded adaptive diagnostic removes the observation bounds from the 20 positive requests while keeping target dates and labels. This separates the effect of applying a hard window from the effect of changing the ordering. The labels deliberately measure temporal proximity for these requests. Human relevance judgments and outcomes on unrelated search intents are outside this holdout.

The [saved holdout run](../results/agicam-date-holdout.json) used all 21,280 AGIcam records. The audit found zero overlaps between the prior and holdout positive observation scopes. It also found zero source, scope, recording, observation, version, duplicate, or repeat-order errors. All four controls stayed empty for every windowed strategy. The separate citation audit resolved 268 hits across the comparisons to 110 distinct original CSV lines.

| Strategy | Observation window | Recall@3 | nDCG@3 | Positive questions with a relevant hit |
|---|---|---:|---:|---:|
| Adaptive diagnostic | Unbounded | .125 | .082 | 3/20 |
| Adaptive | Inclusive | .905 | .844 | 20/20 |
| Snapshot BM25 | Inclusive | .905 | .844 | 20/20 |
| Recency | Inclusive | .905 | .844 | 20/20 |
| Nearest | Inclusive | .905 | 1.000 | 20/20 |

On these date-distance labels, nearest achieved ideal top-three ordering in each question family. The biggest ranking gains within the same window came when the target was at the lower endpoint or exactly on an interior observation day. All four windowed strategies returned the same number of relevant hits at three. Some windows contain more than three relevant rows, which limits Recall@3. The nearest strategy's p95 lookup on this run was 234 ms. That timing includes the SDK search and the pinned ledger snapshot on the Windows test host.

## Replay two published JARVIS releases

The [release replay report](../results/jarvis-release-replay.json) reconstructs the OptB88-vdW band-gap corpus across two NIST JARVIS-DFT 2D releases. Each archive is pinned by Figshare file ID, publisher MD5, and SHA-256. The benchmark uses the published UTC instant as the ledger recording clock. For observation time it uses the release day, since calculation timestamps are unavailable in the projected records. The importer collapsed three extra, identical rows for `JVASP-60235` in v7. [JARVIS v7](https://doi.org/10.6084/m9.figshare.6815705.v7), [JARVIS v8](https://doi.org/10.6084/m9.figshare.6815705.v8).

| Recording cutoff (UTC) | Active calculations |
|---|---:|
| 2021-03-13 19:25:48.999999 | 0 |
| 2021-03-13 19:25:49 | 1,076 |
| 2022-12-12 18:44:40.999999 | 1,076 |
| 2022-12-12 18:44:41 | 1,103 |

The audit tested all 1,103 calculation IDs at each cutoff. All 4,412 lookups and 1,103 history checks matched the expected records, revisions, and source pointers. A latest-only view applied to the v7 cutoff would expose 27 calculations early and cite the v8 archive for all 1,076 shared calculations.

The shared records have identical numeric band gaps and crystal symmetry across the two releases. An independent check of the raw formulas found that all 175 label changes preserved element counts. No calculation IDs left the projected corpus. Synthetic tests cover numeric changes, absence from a later snapshot, and rollback of revisions, indexes, and the recording clock on a failed batch.

Run from the repository root. The source command verifies cached files or fetches missing archives. The replay then runs offline and creates a new report.

```powershell
$env:PYTHONPATH = 'python'
python -m benchmarks.real_data.sources --include-jarvis-previous
python -m benchmarks.real_data.release_replay --output benchmarks/results/jarvis-release-replay-new.json
```
