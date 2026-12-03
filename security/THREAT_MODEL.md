# Threat model

Phase 1 trusts the local process operator and OS account. Separate databases and OS permissions provide isolation between principals. Files, observations, model output and tool arguments are data under this model. The package has no hosted endpoint or server-side identity provider.

| Asset or threat | Phase 1 boundary | Remaining risk |
|---|---|---|
| Source content includes instructions | Search returns structured records and never runs text, opens a source URI or invokes a model. MCP provides fixed read-only tools for the selected database. | A host can still treat retrieved text as instructions. It must enforce tool authorization independent of model output. |
| Cross-project disclosure | Use dedicated database files and start MCP with one explicit path. Tool arguments cannot choose an arbitrary path or runtime endpoint. | The database file, journals and backups are readable by any principal the OS permits. |
| Untrusted observations and corrections | Source and locator required. Correction uses an expected revision and historical evidence is retained. | Source attribution is caller-provided. Local privileged writers can bypass the application. No signed or tamper-evident log. |
| Query abuse | Bind SQL parameters, build FTS using quoted tokens, cap text, results and vector scans. | Snapshot work and storage can grow with retained versions. Add per-principal quotas and worker isolation before shared hosting. |
| Destructive operations | Retraction is append-only. Only the local CLI or SDK can purge. CLI purge requires explicit confirmation. | Backups, filesystem snapshots, temporary files and external exports can retain data. Policy and encrypted storage are operator concerns. |
| Inference network boundary | Optional adapter sends only to numeric loopback and disallows redirects. Inference has no access to the evidence file by design of the adapter. | A local runtime can proxy elsewhere. Disable runtime cloud support and use an OS network policy for an air-gapped installation. |
| Sensitive medical records | Examples and evaluations use non-patient evidence. | Encryption, credential management, access logs and deployment-specific privacy controls require separate design and validation. |

Later phases need independently authenticated identities, per-operation policy, bounded resources, external authorization, signed audit trails, coordinated data deletion, and an adversarial security review. [OWASP prompt injection guidance](https://cheatsheetseries.owasp.org/cheatsheets/LLM_Prompt_Injection_Prevention_Cheat_Sheet.html), [SQLite secure deletion](https://sqlite.org/pragma.html#pragma_secure_delete), [Ollama FAQ](https://docs.ollama.com/faq).
