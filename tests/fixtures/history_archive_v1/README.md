# Independent history certificates

Each pair contains a synthetic brief and the exact v1 certificate produced by Pinboard at `f91bbe3e56532eb3bb90d2f7d1b9c3ae7bcc8b01` before #328. The version in each filename identifies the brief. No board data was used.

The producer ran with locked uv in a clean Git archive of that revision. Starting with `tests.work_brief_support.work_a_brief`, set the owner to `synthetic-worker`, compatibility to “Read original evidence.” and non-goals to “Leave the transport unchanged.” For v2 and v3 move the checkpoint disposition’s remaining work to the root and remove the disposition. For v2 also omit checkout selection and obligation correspondence. Encode the declared version as sorted compact JSON with one trailing newline.

Use the predecessor's `tests.support.complete_sqlite_state()` with the terminal attempt, first source reference, continuation receipt and definition selected in `HistoryArchiveTest.test_predecessor_archives`. Run `select_archive_facts`, `derive_archive` with that single source and no captured checkpoints, then `canonical_archive_bytes`. The test reads the resulting files unchanged and exercises validation and export on a fresh SQLite board for each pair. Regenerating the certificates with the verifier under test would lose the upgrade check.
