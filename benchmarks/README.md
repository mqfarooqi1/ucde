# Evidence memory benchmark

The [two-domain public-data pilot](real_data/README.md) measures the same retrieval path on original AGIcam and NIST JARVIS-DFT records.

The offline benchmark runs UCDE's Python search path against two families of generated evidence. Wheat observations vary by method, scale, environment, trial and source collection. Instrument-verification observations use a fictional nonpatient assay. Both include archived and current views of corrected and withdrawn records, along with near-duplicate distractors.

## Reproduce

Run from the repository root. An installed UCDE wheel also works without setting `PYTHONPATH`.

```powershell
$env:PYTHONPATH = 'python'
python -m benchmarks.run_memory --output evidence-benchmark.json
```

```sh
PYTHONPATH=python python -m benchmarks.run_memory --output evidence-benchmark.json
```

Omit `--output` to send the report to standard output. The destination must be a new file. Each run creates a temporary SQLite file, uses a fixed UTC reference time and removes its databases on exit. The report includes the fixture digest, seed, interpreter and SQLite versions, processor details when exposed by the OS, and the complete ranking for each question. The default run uses 18 cohorts and 180 questions at k=3 with a shared candidate cap of 12. It runs a scored warm-up and four randomly interleaved timing sweeps. Pass `--help` for overrides. For an inexpensive smoke run, use `--cohorts 4 --repeats 1 --bootstrap-draws 50`.

## Evaluation

- Each cohort has an explicit target-date question, historical and current audit questions without a target date, a corrected-attribution lookup, a multi-season question, a recent reporting question, a source receipt lookup and a method-specific query. Empty-context and missing-lexeme questions exercise negative cases. Each evidence judgment is attached to a specific observation revision.
- The workload assigns relevance grades from scenario design before querying UCDE. Grade 3 directly answers the question, 2 corroborates it, and 1 adds context. Across answerable questions, average recall@k, precision@k, reciprocal rank of the first relevant result through k, and nDCG@k. Precision uses k as the denominator, including when an engine returns fewer results. nDCG uses gain `2^grade - 1` with logarithmic position discount. Evaluate empty questions as negative cases.
- Compare adaptive, lexical, pure recency, reciprocal rank fusion, no-time and no-quality under the same selectors and candidate cap. All rankers use the lexical channel in this benchmark. The quality hints are generated fixture priors that partially reflect record type. Separate per-question-type and per-domain results show which tasks benefit or regress.
- Independently replay fixture revisions to check scope, future recorded or observed dates, wrong revisions, retractions, source locator or content mismatch, and duplicate evidence. A hit on a negative query fails the integrity check. Timed repeats compare evidence order with the scored run. Return status 1 if any integrity counter is nonzero. These checks cover the benchmark's selected data and cutoff conditions.
- Measure p50 and p95 of in-process search calls, including connection and query overhead, and excluding fixture setup and metric calculation. Report paired adaptive-minus-baseline nDCG differences. The percentile interval resamples whole generated cohorts to preserve dependence among repeated question templates. Repeated timings capture variability in this process and machine. The paired interval describes sensitivity to this synthetic cohort mix.

Synthetic scenarios encode an expected relationship between the evidence and each question. Grade construction, workload mix and lexical distractors can affect which ranker wins. The report cannot establish effectiveness for real trials, learned embeddings, blocked access attempts across files, external search systems or concurrent users. Compare the target-date slice with the cross-season, exact-source and untargeted audit slices before selecting weights. Treat integrity failures as correctness bugs and ranking results as experimental.

## Public wheat corpus plan

The Electronic Rothamsted Archive publishes the CC BY 4.0 *Broadbalk Wheat annual grain and straw yields 1968–2022* dataset, including annual plots, cropping and treatment information, and CSV downloads with metadata. Its notes document the harvest-year convention, the dry-matter basis, plot renaming and missing yields for fallow plots. Broadbalk is a long-term field experiment suitable for a historical retrieval benchmark and should be supplemented with multi-environment breeding material before generalising to selection workflows. [Dataset, licence and attribution](https://www.era.rothamsted.ac.uk/dataset/rbk1/01-YLD6822).

1. Pin the DOI and download name, SHA-256 digest, retrieval date and citation in a corpus manifest. Use the archive's data dictionary and track unit and method coverage before exposing filters. Map a record to stable plot/section, harvest year, variable and published row reference. Record the harvest year at its actual precision. Import missing or fallow observations as explicit missingness where the source establishes it.
2. Publish a versioned import mapping and a question set split by plot or related trial group. Ask domain reviewers to label evidence grade, source pointer and comparability independently, then reconcile disagreements. Include both historical and undated questions, strict scope controls, and silent negatives with no citable record. Hold the final qrels out of ranker tuning.
3. For historical snapshots, use archived release dates and trustworthy change manifests where the archive supplies them. Preserve unknown recording dates as a dataset limitation and report simulated correction exercises separately. Require an adapted lexical and vector baseline with the same context and quality inputs before drawing a comparative conclusion.

The current benchmark and walkthrough contain only generated fixture content. No archived rows or public-corpus judgments are bundled.
