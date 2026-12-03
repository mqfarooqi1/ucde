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
