# Security

Report potential vulnerabilities privately through [GitHub private vulnerability reporting](https://github.com/mqfarooqi1/ucde/security/advisories/new), with the affected version and the details needed to investigate. Do not open a public issue for a vulnerability. For a deployment you do not maintain, also tell its operator. Keep database files, provenance credentials, confidential records and model prompts out of reports.

Phase 1 uses one trusted local operator and OS-managed file permissions. Review the [threat model](security/THREAT_MODEL.md) before opening a store to a local MCP client. Protect backups and avoid syncing an actively written SQLite database across machines. Run `ucde --db <file> verify` on a restored backup or a database from another source before using it. A purge removes revisions from the live database and search interface. Historical copies have separate retention requirements.
