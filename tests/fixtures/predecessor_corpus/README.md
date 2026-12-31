# Sanitized released fixture corpus

`tests/test_predecessor_corpus.py` exercises supported historical SQLite input records and current evidence formats with independently produced bytes.

Use sanitized fixtures with documented predecessor provenance. Never overwrite a surviving fixture with output from the decoder or producer under test. An authorized retirement may remove fixtures for formats with no supported consumer.

- SQLite history inputs and definitions include covered completion v1, reviewed completion v2, the v1 dropped close decision and a v1 definition.
- Evidence inputs include small brief v1, brief review v3, the supported correction review wrappers, commit snapshot v1, working-tree snapshot v2, declared commit snapshot v3, and completion packages v2 and v4.

The independently produced v6 ledgers in `tests/fixtures/released_v6/` supply released proposal and lifecycle facts and a predecessor refusal test. Tests use disposable copies of the database images.
