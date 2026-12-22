# Sanitized Golden Predecessor Fixture Corpus

This directory is an append-only corpus of sanitized predecessor evidence used by `tests/test_predecessor_corpus.py` in `verify-tests` to exercise decoders, `migrate-schema`, `validate`, and `project_export` against released historical shapes without using private board data.

## Policy

- **Append-only**: Never overwrite or silently regenerate existing frozen predecessor files when changing decoders, validators, or SQLite schemas. Add new epoch or schema fixtures beside existing ones.
- **No private board data**: Every file here is synthetic and carries no real repository paths, user identifiers, or private work-ledger content.
- **Independent predecessor origin**: Frozen SQLite predecessor boards are generated from a clean Git archive of the released predecessor revision before the migration under test rather than downgraded by the candidate code.

## Contents

- `artifacts/`: Sanitized canonical JSON fixtures covering released persisted schemas, mixed nested wrappers, historical candidate snapshots, and historical transition receipts:
  - Briefs: `work-brief-v2.json`, `work-brief-v3.json`, `work-brief-v4.json`, `work-brief-v5.json`, `small-work-brief-v1.json`.
  - Brief reviews and mixed correction wrappers: `work-brief-review-v2.json`, `work-brief-review-v3.json`, `correction-source-review-v1-wrapping-v2.json`, `correction-source-review-v1-wrapping-v3.json`, `correction-source-review-v2.json`, `current-correction-source-review-v1.json`.
  - Candidate snapshots: `candidate-snapshot-v1-working-tree.json` (retired patch-only `working-tree-sha256` snapshot), `candidate-snapshot-v1-commit.json`, `candidate-snapshot-v2-working-tree.json`, `candidate-snapshot-v3-commit.json`.
  - Completion packages: `completion-review-package-v1.json`, `completion-review-package-v2.json`, `completion-review-package-v3.json` (sealed pre-v19), `completion-review-package-v4.json` (v19 chain-aware).
  - Historical receipts and definitions: `covered-completion-receipt-v1.json`, `reviewed-completion-receipt-v2.json`, `close-decision-dropped-v1.json`, `definition-v1.json`.
- `sqlite_v18_board/`: Authentic `sqlite-v18` board produced with locked `uv` in a clean Git archive of predecessor revision `3072512e5d9409595aae0f5cac0d0ff131550ea7` (before sqlite-v19). It contains a completed attempt with a pause decision-batch resolution on brief revision 1, a `refresh-base` to brief revision 2, a sealed pre-v19 `pinboard-completion-review-package/v3` whose `landing.decisions.resolutions` used single-brief derivation, and an owned `pinboard-correction-source-review/v1` wrapping `pinboard-work-brief-review/v2`.
- `sqlite_v19_board/`: The exact v19 ledger produced by the released `521c16ca3d989b1870d6208c70d7a3d0ac368268` code in a clean Git archive, using its locked CLI to advance a disposable copy of `sqlite_v18_board/`. The released application accepted a v1 history archive for the completed attempt. The released CLI validated the result and exported v9 successfully. The ledger reuses the unchanged v18 artifacts alongside the released certificate under this directory.
- `sqlite_v19_state.sqlite3`: Produced by applying the installed v18-to-v19 migration from a locked clean Git archive of revision `4234daf07d1e4436d14fbba49e5a8bc121168890` to a disposable copy of the sanitized v18 corpus above. Its SHA-256 is `a81846756143ce350f9aeaf43e614f94604d3b37956bebe49c378cccf4a2aec2`. Reuse the v18 corpus's unchanged supporting artifact files when opening this database. The test verifies v20 preview, stale and altered input rejection, migration, validation, portable export and exact reversal.
- `sqlite_v20_state.sqlite3` and `main-project-export-v10.json`: Produced by the locked CLI on clean main revision `a9eff0e6079e03bcb9360f6a82c0186b7cbfdca2` by advancing a disposable copy of `sqlite_v19_state.sqlite3` with the unchanged v18 artifacts. The database SHA-256 is `c1391017f535184faa044a451680dc798613efa780890c2b76db54b7c2754564`. Main validated the result and exported v10 with project and queue revisions 28 and one sealed v3 completion package. The v14 plan postimage digest and v10 export are independently produced baselines for migration, reversal and export equivalence.
