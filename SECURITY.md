# Security

Report potential vulnerabilities privately to the repository maintainer or deployment operator, with the affected version and details needed to investigate. Use the repository's private vulnerability reporting mechanism once configured. Keep database files, provenance credentials, confidential records and model prompts out of public reports.

Phase 1 uses one trusted local operator and OS-managed file permissions. Review the [threat model](security/THREAT_MODEL.md) before opening a store to a local MCP client. Protect backups and avoid syncing an actively written SQLite database across machines. Run `ucde --db <file> verify` on a restored backup or a database from another source before using it. A purge removes revisions from the live database and search interface. Historical copies have separate retention requirements.
