# Roadmap

| Phase | Scope | Evidence to advance |
|---|---|---|
| 0. Research and design | Competitive review, research priorities, architecture, algorithm, benchmark and threat model | Phase 0 assessment and source-backed landscape |
| 1. Local evidence memory | Versioned SQLite ledger, temporal and hybrid ranking, Python, CLI, read-only MCP and explicit Ollama adapter | Offline test suite, working examples, synthetic benchmark and known limits |
| 2. Experimental data interoperability | Public wheat pilot, field-trial import, portable evidence export, contradiction-preserving consolidation, later federation | Two distinct independent source schemas, blind relevance labels, a calibrated import error rate and a justified additional engine |
| 3. Reliable agent execution | Durable checkpoints, quotas, policy and permission enforcement, reconciliation | Failure-injection results, auditable approvals and bounded retry/replay semantics |
| 4. Inference infrastructure | Hardware capabilities, routing, budgeted context assembly, optional distributed execution | Measured retrieval/inference bottleneck and cost or latency advantage under equal quality |
| 5. Enterprise adoption | Authenticated multi-user deployment, encryption, observability and extensible integrations | Security review, cost and operational validation, and independent design partners |

The first external validation should reproduce a researcher’s original citations from a versioned, public trial corpus, then measure how much time a curator spends locating original evidence. Use independently labeled judgments before changing retrieval weights. Add a second use case in nonclinical research to test the adapter boundary. Legal, privacy and review requirements apply to any later patient or other regulated deployment.

## Next steps

1. **Tamper-evident history (schema 3).** The opt-in [schema 3 ledger chain](specifications/ledger-chaining-v3.md) provides audited copy upgrades, opaque purge commitments, and verification against separately saved heads.

   The current schema supports [read-only ledger checkpoints](specifications/evidence-memory-v1.md#ledger-checkpoint-format) with independently saved digests. Checkpoint comparisons already detect changes to retained history at a pinned cutoff.
2. **Portable export.** [Checkpoint archives](specifications/evidence-memory-v1.md#portable-history-archives) carry retained revisions in a deterministic stream. [Research packages](specifications/evidence-memory-v1.md#research-package) wrap those archives in attached RO-Crate 1.2 metadata and add a PROV-O JSON-LD graph.
3. **Real-data benchmark.** The [two-domain pilot](DEVELOPMENT_STATUS.md) covers 21,280 AGIcam wheat rows and 1,103 JARVIS materials calculations. Evaluate a second field-trial source with independent expert relevance judgments and measure how long users take to find the cited source before changing ranking weights.
4. **Distribution.** UCDE is on PyPI through trusted publishing, and the repository is public. From 0.2.1 the release workflow also publishes the MCP server to the MCP Registry as `io.github.mqfarooqi1/ucde`, after the registry checks ownership against the README that PyPI serves for that release. From 0.3.0, Zenodo archives each release, and the DOI [10.5281/zenodo.24884835](https://doi.org/10.5281/zenodo.24884835) cites all versions. The public development history is what software journals look for.

## Future directions

These would extend the trust and interoperability model. Each needs a design note, tests and a measured use case before adoption.

- **External anchoring of chain heads.** A schema 3 head authenticates history only relative to a copy saved outside the ledger. Timestamping saved heads with an RFC 3161 time-stamp authority, a transparency log such as Sigstore Rekor, or OpenTimestamps would let a third party confirm when a head existed without trusting the operator.
- **Signed packets and archives.** Detached signatures, for example Sigstore keyless signing, would bind a packet or archive digest to a person or a CI identity.
- **Packets as MCP resources.** The `export_evidence_packet` and `replay_evidence_packet` tools shipped in 0.3.0, so an agent can attach a receipt to an answer and anyone can replay it later. Serving saved packets as MCP resources needs somewhere the server can read them without writing files.
- **Domain import adapters.** Map BrAPI (Breeding API) observations and MIAPPE-described phenotyping studies to evidence records, keeping their identifiers as source locators.
- **Columnar export.** Export a cutoff to Parquet for analysis in pandas, Polars or DuckDB, alongside the canonical JSON Lines archive.
