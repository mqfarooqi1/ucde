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

These follow from the Phase 1 hardening and need no new research evidence.

1. **Tamper-evident history (schema 3).** Chain each revision to the one before it with a SHA-256 digest over its recording time, flags and canonical payload, and keep the chain head in `ledger_state`. `ucde verify` would recompute the chain, so a head recorded outside the file (a lab notebook, a commit, a timestamp service) exposes any later rewrite, including a consistent one. A purge would leave a tombstone with the removed revisions' digests so the chain still verifies after deletion. This changes the persistent format, so it starts as a written proposal (see [Contributing](CONTRIBUTING.md)).
2. **Portable export.** A deterministic export of revisions with their provenance, evaluated against RO-Crate and W3C PROV, so an archive can be checked without UCDE.
3. **Real-data benchmark.** The full source-pinned AGIcam import and a second, independently judged field-trial source, before any ranking weight changes.
4. **Distribution.** Publish the package to PyPI (the `ucde` name was unclaimed when checked on 4 December 2026), then list the MCP server in the MCP Registry. A public repository also starts the public development history that software journals look for.
