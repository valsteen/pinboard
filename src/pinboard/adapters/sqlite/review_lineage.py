"""Select only the artifact and receipt keys reachable from one brief review."""

import sqlite3
from typing import Literal

import msgspec

from pinboard.adapters.artifact_repository import SnapshotArtifactReader
from pinboard.adapters.sqlite.artifact_blobs import read_selected_blob_results, sqlite_json_payload
from pinboard.adapters.sqlite.artifacts import read_artifact_references_by_ids
from pinboard.adapters.sqlite.brief_lineage import read_brief_derivations_by_refs
from pinboard.adapters.sqlite.database import decode_row
from pinboard.adapters.sqlite.state import read_rebind_evidence_receipts
from pinboard.application import brief_review_lineage, work_brief_models
from pinboard.domain import work_models
from pinboard.domain.identifiers import ArtifactRefId, AttemptId

# The selected rows are candidate evidence. The application still verifies the
# typed pins, receipt, direction of each edge, and reviewed subject before use.
REVIEW_LINEAGE_SQL = """
WITH RECURSIVE
    reviews(witness_id, accepted_revision, evidence) AS (
        SELECT w.artifact_ref_id, w.accepted_revision,
               pinboard_review_json(b.content_encoding, b.payload, w.size_bytes, w.content_sha256)
        FROM artifact_refs AS w
        LEFT JOIN artifact_blobs AS b USING (artifact_ref_id)
        WHERE w.kind = 'evidence' AND w.artifact_key = :prefix || :reviewed AND w.artifact_revision = 1
          AND (:review IS NULL OR EXISTS (
              SELECT 1 FROM artifact_refs AS review
              JOIN artifact_blobs AS blob USING (artifact_ref_id)
              WHERE review.artifact_ref_id = :review
                AND pinboard_review_json(blob.content_encoding, blob.payload, review.size_bytes,
                                         review.content_sha256) ->> 'schema' = :delta_schema
          ))
        UNION
        SELECT w.artifact_ref_id, w.accepted_revision,
               pinboard_review_json(b.content_encoding, b.payload, w.size_bytes, w.content_sha256)
        FROM reviews AS r
        JOIN transition_history AS receipt ON receipt.project_revision = r.accepted_revision
          AND receipt.artifact_ref_id = r.witness_id AND receipt.action_kind = 'rebind-attempt'
          AND receipt.subject_id = :attempt
        JOIN artifact_refs AS review ON review.artifact_ref_id = r.evidence ->> '$.prior_review.artifact_ref_id'
          AND review.content_sha256 = r.evidence ->> '$.prior_review.sha256'
          AND review.kind = 'evidence' AND review.accepted_revision < r.accepted_revision
        JOIN artifact_blobs AS rb ON rb.artifact_ref_id = review.artifact_ref_id
        JOIN artifact_refs AS reviewed ON reviewed.artifact_ref_id = r.evidence ->> '$.reviewed_brief.artifact_ref_id'
          AND reviewed.content_sha256 = r.evidence ->> '$.reviewed_brief.sha256'
          AND reviewed.kind = 'brief' AND reviewed.artifact_key = :attempt
        JOIN artifact_refs AS w ON w.kind = 'evidence' AND w.artifact_revision = 1
          AND w.artifact_key = :prefix || reviewed.artifact_ref_id
          AND w.accepted_revision < r.accepted_revision
        LEFT JOIN artifact_blobs AS b ON b.artifact_ref_id = w.artifact_ref_id
        WHERE r.evidence ->> 'attempt_id' = :attempt
          AND EXISTS (SELECT 1 FROM artifact_ownership AS own
                      WHERE own.artifact_ref_id = review.artifact_ref_id AND own.attempt_id = :attempt)
          AND pinboard_review_json(rb.content_encoding, rb.payload, review.size_bytes,
                                   review.content_sha256) ->> 'schema' = :delta_schema
    ),
    origins(witness_id, accepted_revision, evidence) AS (
        SELECT witness_id, accepted_revision, evidence FROM reviews
        UNION
        SELECT w.artifact_ref_id, w.accepted_revision,
               pinboard_review_json(b.content_encoding, b.payload, w.size_bytes, w.content_sha256)
        FROM origins AS o
        JOIN transition_history AS receipt ON receipt.project_revision = o.accepted_revision
          AND receipt.artifact_ref_id = o.witness_id AND receipt.action_kind = 'rebind-attempt'
          AND receipt.subject_id = :attempt
        JOIN artifact_refs AS w ON w.artifact_ref_id = o.evidence ->> '$.origin.prior_witness.artifact_ref_id'
          AND w.content_sha256 = o.evidence ->> '$.origin.prior_witness.sha256'
          AND w.kind = 'evidence' AND w.artifact_revision = 1 AND w.accepted_revision < o.accepted_revision
          AND w.artifact_key = :prefix || (o.evidence ->> '$.origin.corrected_brief.artifact_ref_id')
        LEFT JOIN artifact_blobs AS b ON b.artifact_ref_id = w.artifact_ref_id
        WHERE o.evidence ->> 'attempt_id' = :attempt AND o.evidence ->> '$.origin.kind' = 'same-base-correction'
    ),
    subjects(effective_id, reviewed_id, review_id) AS (
        SELECT :brief, :reviewed, :review WHERE :review IS NOT NULL
        UNION
        SELECT brief.artifact_ref_id, reviewed.artifact_ref_id, review.artifact_ref_id
        FROM reviews AS r
        JOIN transition_history AS receipt ON receipt.project_revision = r.accepted_revision
          AND receipt.artifact_ref_id = r.witness_id AND receipt.action_kind = 'rebind-attempt'
          AND receipt.subject_id = :attempt
        JOIN artifact_refs AS brief ON brief.artifact_ref_id = r.evidence ->> '$.prior_brief.artifact_ref_id'
          AND brief.content_sha256 = r.evidence ->> '$.prior_brief.sha256'
          AND brief.kind = 'brief' AND brief.artifact_key = :attempt AND brief.accepted_revision < r.accepted_revision
        JOIN artifact_refs AS reviewed ON reviewed.artifact_ref_id = r.evidence ->> '$.reviewed_brief.artifact_ref_id'
          AND reviewed.content_sha256 = r.evidence ->> '$.reviewed_brief.sha256'
          AND reviewed.kind = 'brief' AND reviewed.artifact_key = :attempt
          AND reviewed.accepted_revision < r.accepted_revision
        JOIN artifact_refs AS review ON review.artifact_ref_id = r.evidence ->> '$.prior_review.artifact_ref_id'
          AND review.content_sha256 = r.evidence ->> '$.prior_review.sha256'
          AND review.kind = 'evidence' AND review.accepted_revision < r.accepted_revision
        WHERE r.evidence ->> 'attempt_id' = :attempt
    ),
    refresh_path(ref_id, reviewed_id, earliest_revision) AS (
        SELECT effective.artifact_ref_id, reviewed.artifact_ref_id, reviewed.accepted_revision
        FROM subjects AS s
        JOIN artifact_refs AS effective ON effective.artifact_ref_id = s.effective_id
        JOIN artifact_refs AS reviewed ON reviewed.artifact_ref_id = s.reviewed_id
        WHERE effective.artifact_key = :attempt AND reviewed.artifact_key = :attempt
          AND reviewed.accepted_revision < effective.accepted_revision
        UNION
        SELECT parent.artifact_ref_id, p.reviewed_id, p.earliest_revision
        FROM refresh_path AS p
        JOIN brief_derivations AS d ON d.brief_artifact_ref_id = p.ref_id
        JOIN artifact_refs AS child ON child.artifact_ref_id = p.ref_id
        JOIN artifact_refs AS parent ON parent.artifact_ref_id = d.parent_brief_artifact_ref_id
        WHERE p.ref_id <> p.reviewed_id AND parent.artifact_key = :attempt
          AND p.earliest_revision <= parent.accepted_revision AND parent.accepted_revision < child.accepted_revision
    ),
    payloads(ref_id) AS (
        SELECT witness_id FROM origins
        UNION SELECT effective_id FROM subjects WHERE effective_id <> :brief
        UNION SELECT reviewed_id FROM subjects WHERE reviewed_id <> :brief
        UNION SELECT review_id FROM subjects
        UNION
        SELECT brief.artifact_ref_id FROM origins AS o
        JOIN artifact_refs AS brief ON brief.artifact_ref_id = o.evidence ->> '$.origin.corrected_brief.artifact_ref_id'
          AND brief.content_sha256 = o.evidence ->> '$.origin.corrected_brief.sha256'
          AND brief.kind = 'brief' AND brief.artifact_key = :attempt
        UNION
        SELECT negative.artifact_ref_id FROM origins AS o
        JOIN artifact_refs AS negative ON negative.artifact_ref_id = o.evidence ->> '$.origin.negative_review.artifact_ref_id'
          AND negative.content_sha256 = o.evidence ->> '$.origin.negative_review.sha256'
          AND negative.kind = 'evidence' AND negative.accepted_revision < o.accepted_revision
    ),
    selected(ref_id, selection) AS (
        SELECT :brief, 'reference'
        UNION SELECT ref_id, 'reference' FROM refresh_path
        UNION SELECT ref_id, 'refresh' FROM refresh_path WHERE ref_id <> reviewed_id
        UNION SELECT ref_id, 'payload' FROM payloads WHERE ref_id IS NOT NULL
        UNION SELECT witness_id, 'receipt' FROM origins
    )
SELECT a.artifact_ref_id, s.selection
FROM selected AS s
JOIN artifact_refs AS a ON a.artifact_ref_id = s.ref_id
WHERE (a.kind = 'brief' AND a.artifact_key = :attempt)
   OR (a.kind = 'evidence' AND (a.artifact_ref_id = :review OR EXISTS (
       SELECT 1 FROM artifact_ownership AS own
       WHERE own.artifact_ref_id = a.artifact_ref_id AND own.attempt_id = :attempt
   )))
"""


class _SelectedKey(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: ArtifactRefId
    selection: Literal["reference", "refresh", "payload", "receipt"]


def read_review_lineage(
    connection: sqlite3.Connection,
    attempt_id: AttemptId,
    brief_ref_id: ArtifactRefId,
    *,
    bound: work_models.BriefReviewBinding | None,
) -> brief_review_lineage.LoadedLineage:
    connection.create_function("pinboard_review_json", 4, sqlite_json_payload, deterministic=True)
    rows = connection.execute(
        REVIEW_LINEAGE_SQL,
        {
            "attempt": attempt_id,
            "brief": brief_ref_id,
            "reviewed": brief_ref_id if bound is None else bound.reviewed_brief_artifact_ref_id,
            "review": None if bound is None else bound.review_artifact_ref_id,
            "prefix": brief_review_lineage.EVIDENCE_KEY_PREFIX,
            "delta_schema": work_brief_models.DELTA_REVIEW_SCHEMA,
        },
    )
    selected = tuple(decode_row(row, _SelectedKey) for row in rows)
    references = read_artifact_references_by_ids(connection, tuple(key.artifact_ref_id for key in selected))
    receipts = read_rebind_evidence_receipts(
        connection, tuple(key.artifact_ref_id for key in selected if key.selection == "receipt")
    )
    derivations = read_brief_derivations_by_refs(
        connection, tuple(key.artifact_ref_id for key in selected if key.selection == "refresh")
    )
    payloads = tuple(references[key.artifact_ref_id] for key in selected if key.selection == "payload")
    reader = SnapshotArtifactReader.from_references(payloads, read_selected_blob_results(connection, payloads))
    return brief_review_lineage.LoadedLineage.from_selected(
        tuple(references.values()), receipts, derivations, reader.read
    )
