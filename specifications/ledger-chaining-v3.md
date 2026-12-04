# Persistent ledger commitments for schema 3

Schema 3 extends the read-only checkpoint in schema 2. A checkpoint identifies the history a file currently retains. The opt-in chain records the sequence of commits and purges so a verifier can compare it with a trusted head. The storage model retains opaque commitments and commit metadata after a purge.

## Commit and evidence representation

Give a ledger a random identifier at upgrade. Keep an append-only commit table with a sequence, normalized recording time, operation, previous head, and resulting head. An ordered member table maps each commit to the commitments of the revisions it added or to the member coordinates a purge removed. The chain order is the increasing commit sequence. Within a commit the member order is the write order. The ledger stores the latest committed head in its existing state row.

An evidence leaf is SHA-256 over the bytes `UCDE-LEDGER-LEAF-v3\0`, a fresh 32-byte nonce, and a compact UTF-8 JSON array containing the observation ID, revision number, recording time, observation time, retraction flag as an integer, restoration link, exact payload string, token count, and embedding space. Store the nonce alongside the retained revision. The ordered commit frame is the JSON array `[ledger_id, sequence, recorded_at, operation, previous_head, members]`. Hash the bytes `UCDE-LEDGER-COMMIT-v3\0` followed by that compact UTF-8 JSON encoding. Use `ensure_ascii=False`, `allow_nan=False`, and separators `(",", ":")`. The ledger identifier is 16 random bytes encoded as lowercase hexadecimal. Timestamps are UTC with six fractional digits. Commit sequences and member ordinals start at 1. The baseline's previous head is 64 zero characters. A release batch uses one frame with all its members and one recording time.

The writer checks all expected revision tokens first. Revision rows, FTS updates, member rows, new head, and clock watermark then commit together under the existing SQLite write transaction. A failed operation rolls them back together. Restoration adds a revision with its own commitment. Retraction adds a revision with explicit provenance and the retraction flag.

## Purge and verification

Purge removes the payload, nonce, normal index entries, and live links that identify the purged observation. It appends a `purge` frame whose members contain the original commit sequence and ordinal alone. Earlier `baseline` and `write` members retain their leaf digests. Counts, order, and recording times are durable metadata. The nonce makes it harder to test guesses about low-entropy values against a digest after the original row is erased. Copies and receipts held outside the ledger retain their own contents.

Verification recomputes each commit hash and checks every retained row against its committed leaf. It checks that each missing row was covered by exactly one later purge reference and that the head in the state row matches the final frame. The regular SQLite and index audit continues to check derived state. A separately saved ledger identifier, sequence, and head allows a verifier to detect a rewritten prefix or a restored older copy. The saved head authenticates that prefix. Subsequent commits are checked for internal consistency, and a newer saved head extends the independently anchored prefix.

## Upgrade and compatibility

The CLI uses `ucde --db SOURCE enable-chain --output NEW_DB` to create a SQLite backup snapshot at a new destination and enable schema 3 on that copy. The SDK can call `MemoryStore.enable_chain()` on an explicitly selected writable ledger. The operation audits the file first, converts the retained rows into a single migration baseline, and preserves their payload bytes, recording clocks, revision tokens, FTS entries, and source locators. The baseline orders revisions by SQLite binary ID and then ascending revision. Its recording time is the schema 2 watermark, or `0001-01-01T00:00:00.000000Z` on a never-written ledger. The first subsequent commit follows that time. Schema version and baseline commit in one transaction after verification.

Preserve schema 2 checkpoint results at fixed cutoffs over retained evidence. A baseline head has a different purpose from the old checkpoint digest. The old digest can still be verified against a portable archive, including an archive saved before an intentional purge.

## Acceptance before adoption

- Upgrade copies of a schema 1 file after its supported schema 2 conversion and native schema 2 files in UTF-8 and UTF-16. Compare historical retrieval, checkpoint and archive hashes before and after migration.
- Inject a failure before the migration commits and at each durable write boundary for batches, corrections, restores, retractions, and purges. Reopen the file and verify both ledger and chain state.
- Make a consistent citation edit, remove or reorder committed members, and restore a backup that predates an independently saved head. Confirm verification flags those changes.
- Verify that intentional purges leave only the permitted opaque commitment metadata in the ledger and preserve chain consistency. Measure migration cost and verification time on both pinned public corpora.

New ledgers use schema 2 until a caller explicitly enables the chain. Keep a saved `LedgerHead` receipt outside the database and use `ucde verify --head-file` with that receipt to check the corresponding prefix.
