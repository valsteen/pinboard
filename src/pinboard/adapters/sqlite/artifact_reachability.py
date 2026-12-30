"""Select payloads that can be proven to serve only terminal state."""

import sqlite3

import msgspec

from pinboard.adapters.sqlite.database import decode_row
from pinboard.application.released_receipt_compatibility import HistoricalActionKind, historical_action_subject
from pinboard.domain import decision_models
from pinboard.domain.identifiers import ArtifactRefId


class _ArtifactId(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    artifact_ref_id: ArtifactRefId


def closed_only_artifacts(connection: sqlite3.Connection) -> frozenset[ArtifactRefId]:
    """Resolve typed ownership and dependencies without inspecting legacy files.

    An unbound preparation reference, an unknown owner or a live relation keeps
    bytes available. A receipt can bind extra accepted identities in its typed
    input or outcome alongside its primary foreign-key reference.
    """

    action_subject_kinds = msgspec.json.encode(
        {
            **{
                kind.value: decision_models.action_semantics(kind).subject_kind.value
                for kind in decision_models.ActionKind
            },
            **{kind.value: historical_action_subject(kind).value for kind in HistoricalActionKind},
        }
    ).decode()
    rows = connection.execute(
        """
        WITH
        subjects(subject_kind, subject_id, is_live) AS (
            SELECT 'item', item_id, state NOT IN ('done', 'dropped', 'superseded') FROM work_items
            UNION ALL
            SELECT 'attempt', a.attempt_id, a.state != 'done' OR w.state NOT IN ('done', 'dropped', 'superseded')
            FROM attempts a JOIN work_items w USING (item_id)
            UNION ALL
            SELECT 'proposal', p.proposal_id,
                   CASE
                       WHEN p.disposition IS NULL THEN 1
                       ELSE w.state NOT IN ('done', 'dropped', 'superseded')
                   END
            FROM proposals p
            LEFT JOIN work_items w ON w.item_id = COALESCE(p.disposition_target_item_id, p.proposal_id)
        ),
        receipt_subjects(subject_kind, subject_id, artifact_ref_id, input_json, outcome_json) AS (
            SELECT CASE
                       WHEN h.action_kind = 'continue' AND h.input_schema = 'preparation-authority/v1' THEN 'item'
                       WHEN h.action_kind = 'inspect' AND h.input_schema = 'proposal-intake/v1' THEN 'proposal'
                       ELSE actions.value
                   END,
                   h.subject_id, h.artifact_ref_id, h.input_json, h.outcome_json
            FROM transition_history h LEFT JOIN json_each(?) actions ON actions.key = h.action_kind
        ),
        receipt_payloads(subject_kind, subject_id, body) AS (
            SELECT subject_kind, subject_id, input_json FROM receipt_subjects
            UNION ALL
            SELECT subject_kind, subject_id, outcome_json FROM receipt_subjects
        ),
        bindings(artifact_ref_id, subject_kind, subject_id) AS (
            SELECT artifact_ref_id, 'attempt', attempt_id FROM artifact_ownership
            UNION ALL SELECT brief_artifact_ref_id, 'attempt', attempt_id FROM attempts
            UNION ALL SELECT result_artifact_ref_id, 'attempt', attempt_id FROM attempts
            UNION ALL SELECT artifact_ref_id, 'item', item_id FROM item_design_notes
            UNION ALL SELECT artifact_ref_id, subject_kind, subject_id FROM receipt_subjects
            UNION ALL SELECT brief_artifact_ref_id, 'attempt', attempt_id FROM brief_derivations
            UNION ALL SELECT parent_brief_artifact_ref_id, 'attempt', attempt_id FROM brief_derivations
            UNION ALL SELECT brief_artifact_ref_id, 'attempt', attempt_id FROM brief_review_bindings
            UNION ALL SELECT review_artifact_ref_id, 'attempt', attempt_id FROM brief_review_bindings
            UNION ALL SELECT reviewed_brief_artifact_ref_id, 'attempt', attempt_id FROM brief_review_bindings
            UNION ALL SELECT brief_artifact_ref_id, 'attempt', attempt_id FROM attempt_amendments
            UNION ALL SELECT cleared_snapshot_ref_id, 'attempt', attempt_id FROM attempt_amendments
            UNION ALL SELECT base_snapshot_ref_id, 'attempt', attempt_id FROM attempt_amendments
            UNION ALL SELECT base_review_ref_id, 'attempt', attempt_id FROM attempt_amendments
            UNION ALL
            SELECT r.artifact_ref_id, 'proposal', p.proposal_id
            FROM proposal_evidence p JOIN artifact_refs r ON r.relative_path = p.selector
            UNION ALL
            SELECT field.atom, payload.subject_kind, payload.subject_id
            FROM receipt_payloads payload, json_tree(payload.body) field
            WHERE field.type = 'integer'
              AND (field.key = 'artifact_ref_id' OR field.key GLOB '*_artifact_ref_id'
                OR field.key GLOB '*snapshot_ref_id' OR field.key GLOB '*review_ref_id')
        )
        SELECT artifact_ref_id
        FROM bindings LEFT JOIN subjects USING (subject_kind, subject_id)
        WHERE artifact_ref_id IS NOT NULL
        GROUP BY artifact_ref_id
        HAVING MAX(COALESCE(is_live, 1)) = 0
        """,
        (action_subject_kinds,),
    )
    return frozenset(decode_row(row, _ArtifactId).artifact_ref_id for row in rows)
