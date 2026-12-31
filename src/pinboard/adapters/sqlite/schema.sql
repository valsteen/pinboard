-- SQLite authority schema version 23.
PRAGMA foreign_keys = ON;

CREATE TABLE project_meta (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    application TEXT NOT NULL CHECK (application = 'pinboard'),
    schema_version INTEGER NOT NULL CHECK (schema_version = 23),
    revision INTEGER NOT NULL CHECK (revision >= 0),
    queue_revision INTEGER NOT NULL CHECK (queue_revision >= 0 AND queue_revision <= revision),
    host_epoch INTEGER NOT NULL CHECK (host_epoch >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) STRICT;

CREATE TABLE attempt_decision_batches (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
    pause_history_id INTEGER NOT NULL UNIQUE REFERENCES transition_history(history_id),
    resume_history_id INTEGER UNIQUE REFERENCES transition_history(history_id),
    CHECK (resume_history_id IS NULL OR resume_history_id > pause_history_id)
) STRICT;

CREATE TABLE artifact_refs (
    artifact_ref_id INTEGER PRIMARY KEY,
    artifact_key TEXT NOT NULL,
    artifact_revision INTEGER NOT NULL CHECK (artifact_revision >= 1),
    kind TEXT NOT NULL CHECK (kind IN ('requirements', 'brief', 'result', 'evidence', 'design')),
    relative_path TEXT NOT NULL UNIQUE,
    content_sha256 TEXT NOT NULL CHECK (length(content_sha256) = 64),
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    accepted_revision INTEGER NOT NULL CHECK (accepted_revision >= 0),
    created_at TEXT NOT NULL,
    UNIQUE (kind, artifact_key, artifact_revision),
    UNIQUE (artifact_ref_id, kind)
) STRICT;

CREATE INDEX artifact_refs_by_digest ON artifact_refs(content_sha256, artifact_ref_id);

CREATE TABLE artifact_blobs (
    artifact_ref_id INTEGER PRIMARY KEY REFERENCES artifact_refs(artifact_ref_id),
    availability TEXT NOT NULL CHECK (availability IN ('available', 'purged')),
    content_encoding TEXT CHECK (content_encoding IN ('raw', 'zlib')),
    payload BLOB,
    CHECK ((availability = 'available' AND content_encoding IS NOT NULL AND payload IS NOT NULL)
        OR (availability = 'purged' AND content_encoding IS NULL AND payload IS NULL))
) STRICT;

CREATE INDEX artifact_blobs_available
ON artifact_blobs(artifact_ref_id) WHERE availability = 'available';

CREATE TABLE artifact_ownership (
    artifact_ref_id INTEGER NOT NULL REFERENCES artifact_refs(artifact_ref_id),
    attempt_id TEXT NOT NULL,
    ownership_json BLOB NOT NULL,
    item_id TEXT NOT NULL REFERENCES work_items(item_id),
    PRIMARY KEY (artifact_ref_id, ownership_json)
) STRICT;

CREATE INDEX artifact_ownership_by_attempt ON artifact_ownership(attempt_id, artifact_ref_id);
CREATE INDEX artifact_ownership_by_item ON artifact_ownership(item_id, artifact_ref_id);
CREATE INDEX artifact_ownership_by_identity ON artifact_ownership(ownership_json, artifact_ref_id);

CREATE TABLE work_items (
    item_id TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN (
        'intake', 'ready', 'active', 'paused', 'blocked', 'review',
        'done', 'superseded', 'dropped'
    )),
    timing TEXT CHECK (timing IN ('must-now', 'cheaper-now', 'safe-to-defer')),
    source TEXT,
    outcome_evidence TEXT,
    next_action TEXT,
    notes TEXT,
    subject_revision INTEGER NOT NULL CHECK (subject_revision >= 0),
    recorded_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    queue_position INTEGER UNIQUE CHECK (queue_position IS NULL OR queue_position >= 1),
    UNIQUE (item_id, state, outcome_evidence),
    CHECK ((state IN ('done', 'superseded', 'dropped')) = (outcome_evidence IS NOT NULL)),
    CHECK ((state IN ('done', 'superseded', 'dropped')) = (queue_position IS NULL))
) STRICT;

CREATE TABLE work_item_unblockers (
    item_id TEXT PRIMARY KEY REFERENCES work_items(item_id),
    unblocker_json TEXT NOT NULL CHECK (length(unblocker_json) >= 2)
) STRICT;

CREATE TABLE released_item_holds (
    history_id INTEGER NOT NULL REFERENCES transition_history(history_id),
    item_id TEXT NOT NULL REFERENCES work_items(item_id),
    previous_state TEXT NOT NULL CHECK (previous_state = 'blocked'),
    previous_subject_revision INTEGER NOT NULL CHECK (previous_subject_revision >= 0),
    unblocker_json TEXT NOT NULL CHECK (length(unblocker_json) >= 2),
    PRIMARY KEY (history_id, item_id)
) STRICT;

CREATE INDEX released_item_holds_by_item
ON released_item_holds(item_id, history_id);

CREATE TABLE work_item_state_counts (
    state TEXT PRIMARY KEY CHECK (state IN (
        'intake', 'ready', 'active', 'paused', 'blocked', 'review',
        'done', 'superseded', 'dropped'
    )),
    item_count INTEGER NOT NULL CHECK (item_count >= 0)
) STRICT;

CREATE TABLE work_item_definition_revisions (
    item_id TEXT NOT NULL REFERENCES work_items(item_id) ON DELETE CASCADE,
    definition_revision INTEGER NOT NULL CHECK (definition_revision >= 1),
    definition_digest TEXT NOT NULL CHECK (length(definition_digest) = 64),
    definition_json BLOB NOT NULL,
    reason TEXT NOT NULL CHECK (length(reason) >= 1),
    source_task_id TEXT NOT NULL CHECK (length(source_task_id) >= 1),
    before_digest TEXT CHECK (before_digest IS NULL OR length(before_digest) = 64),
    after_digest TEXT NOT NULL CHECK (length(after_digest) = 64),
    accepted_project_revision INTEGER NOT NULL CHECK (accepted_project_revision >= 0),
    accepted_at TEXT NOT NULL,
    PRIMARY KEY (item_id, definition_revision),
    UNIQUE (item_id, definition_revision, definition_digest),
    CHECK (definition_digest = after_digest),
    CHECK ((definition_revision = 1) = (before_digest IS NULL))
) STRICT;

CREATE TABLE item_dependencies (
    item_id TEXT NOT NULL REFERENCES work_items(item_id) ON DELETE CASCADE,
    dependency_id TEXT NOT NULL REFERENCES work_items(item_id),
    position INTEGER NOT NULL CHECK (position >= 0), checkpoint_id TEXT CHECK (checkpoint_id IS NULL OR length(checkpoint_id) >= 1),
    PRIMARY KEY (item_id, dependency_id),
    UNIQUE (item_id, position),
    CHECK (item_id <> dependency_id)
) STRICT;

CREATE INDEX item_dependencies_by_dependency
ON item_dependencies(dependency_id, item_id);

CREATE TABLE planned_replacements (
    affected_item_id TEXT NOT NULL REFERENCES work_items(item_id),
    relation_revision INTEGER NOT NULL CHECK (relation_revision >= 1),
    replacement_item_id TEXT NOT NULL REFERENCES work_items(item_id),
    replacement_cost TEXT NOT NULL CHECK (length(replacement_cost) >= 1),
    status TEXT NOT NULL CHECK (status IN ('current', 'withdrawn')),
    recorded_by TEXT NOT NULL CHECK (length(recorded_by) >= 1),
    recorded_at TEXT NOT NULL,
    accepted_project_revision INTEGER NOT NULL CHECK (accepted_project_revision >= 1),
    PRIMARY KEY (affected_item_id, relation_revision),
    CHECK (affected_item_id <> replacement_item_id)
) STRICT;

CREATE TABLE replacement_dispositions (
    affected_item_id TEXT NOT NULL,
    relation_revision INTEGER NOT NULL,
    rationale TEXT NOT NULL CHECK (length(rationale) >= 1),
    accepted_cost TEXT NOT NULL CHECK (length(accepted_cost) >= 1),
    recorded_by TEXT NOT NULL CHECK (length(recorded_by) >= 1),
    recorded_at TEXT NOT NULL,
    accepted_project_revision INTEGER NOT NULL CHECK (accepted_project_revision >= 1),
    PRIMARY KEY (affected_item_id, relation_revision),
    FOREIGN KEY (affected_item_id, relation_revision)
        REFERENCES planned_replacements(affected_item_id, relation_revision)
) STRICT;

CREATE TABLE attempts (
    attempt_id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES work_items(item_id),
    state TEXT NOT NULL CHECK (state IN ('active', 'paused', 'blocked', 'review', 'done')),
    branch TEXT NOT NULL,
    base_revision TEXT NOT NULL,
    provenance TEXT NOT NULL,
    brief_artifact_ref_id INTEGER NOT NULL,
    brief_artifact_kind TEXT NOT NULL CHECK (brief_artifact_kind = 'brief'),
    result_artifact_ref_id INTEGER,
    result_artifact_kind TEXT CHECK (result_artifact_kind = 'result'),
    candidate_revision TEXT,
    candidate_recorded_at TEXT,
    accepted_scope_revision INTEGER NOT NULL CHECK (accepted_scope_revision >= 1),
    accepted_scope_digest TEXT NOT NULL CHECK (length(accepted_scope_digest) = 64),
    subject_revision INTEGER NOT NULL CHECK (subject_revision >= 0),
    recorded_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (attempt_id, item_id),
    FOREIGN KEY (brief_artifact_ref_id, brief_artifact_kind)
        REFERENCES artifact_refs(artifact_ref_id, kind),
    FOREIGN KEY (result_artifact_ref_id, result_artifact_kind)
        REFERENCES artifact_refs(artifact_ref_id, kind),
    CHECK ((result_artifact_ref_id IS NULL) = (result_artifact_kind IS NULL)),
    CHECK ((candidate_revision IS NULL) = (candidate_recorded_at IS NULL)),
    CHECK (
        (state = 'review' AND candidate_revision IS NOT NULL)
        OR state IN ('paused', 'done')
        OR (state IN ('active', 'blocked') AND candidate_revision IS NULL)
    )
) STRICT;

CREATE UNIQUE INDEX one_live_attempt_per_item
ON attempts(item_id)
WHERE state != 'done';

CREATE INDEX attempts_by_brief_ref
ON attempts(brief_artifact_ref_id, attempt_id);

CREATE INDEX attempts_by_result_ref
ON attempts(result_artifact_ref_id, attempt_id) WHERE result_artifact_ref_id IS NOT NULL;

CREATE TABLE proposals (
    proposal_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    source_task_id TEXT NOT NULL,
    user_label TEXT NOT NULL,
    trigger TEXT NOT NULL,
    why_it_matters TEXT NOT NULL,
    relation_kind TEXT NOT NULL CHECK (relation_kind IN (
        'independent', 'prerequisite', 'follow-up', 'duplicate', 'contradiction', 'clarification',
        'planned-replacement'
    )),
    relation_item_id TEXT REFERENCES work_items(item_id),
    relation_replacement_cost TEXT,
    effect TEXT NOT NULL,
    unlock TEXT NOT NULL,
    urgency_evidence TEXT NOT NULL,
    disposition TEXT CHECK (disposition IN ('accepted', 'merged', 'returned', 'rejected')),
    disposition_target_item_id TEXT REFERENCES work_items(item_id),
    disposition_reason TEXT,
    subject_revision INTEGER NOT NULL CHECK (subject_revision >= 0),
    disposition_recorded_at TEXT, relation_checkpoint_id TEXT CHECK (relation_checkpoint_id IS NULL OR (relation_kind = 'follow-up' AND length(relation_checkpoint_id) >= 1)),
    CHECK ((disposition IS NULL) = (disposition_recorded_at IS NULL)),
    CHECK (
        (disposition IS NULL AND disposition_target_item_id IS NULL AND disposition_reason IS NULL)
        OR (disposition IN ('accepted', 'merged') AND disposition_target_item_id IS NOT NULL AND disposition_reason IS NULL)
        OR (disposition IN ('returned', 'rejected') AND disposition_target_item_id IS NULL AND disposition_reason IS NOT NULL)
    ),
    CHECK (
        (relation_kind IN ('independent', 'clarification')
            AND relation_item_id IS NULL AND relation_replacement_cost IS NULL)
        OR (relation_kind IN ('prerequisite', 'follow-up', 'duplicate', 'contradiction')
            AND relation_item_id IS NOT NULL AND relation_replacement_cost IS NULL)
        OR (relation_kind = 'planned-replacement' AND relation_item_id IS NOT NULL
            AND length(relation_replacement_cost) >= 1)
    )
) STRICT;

CREATE TABLE proposal_evidence (
    proposal_id TEXT NOT NULL REFERENCES proposals(proposal_id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK (position >= 0),
    selector TEXT NOT NULL,
    PRIMARY KEY (proposal_id, position)
) STRICT;

CREATE TABLE proposal_freshness (
    proposal_id TEXT NOT NULL REFERENCES proposals(proposal_id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK (position >= 0),
    assumption TEXT NOT NULL,
    PRIMARY KEY (proposal_id, position)
) STRICT;

CREATE TABLE attempt_lease_counters (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id) ON DELETE CASCADE,
    generation_high_water INTEGER NOT NULL CHECK (generation_high_water >= 0)
) STRICT;

CREATE TABLE attempt_lease_generations (
    attempt_id TEXT NOT NULL REFERENCES attempt_lease_counters(attempt_id) ON DELETE CASCADE,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    lease_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    host_id TEXT NOT NULL,
    PRIMARY KEY (attempt_id, generation),
    UNIQUE (attempt_id, lease_id, generation, task_id, host_id)
) STRICT;

CREATE INDEX attempt_lease_generations_by_lease
    ON attempt_lease_generations (lease_id, generation, attempt_id);

CREATE TABLE attempt_leases (
    attempt_id TEXT PRIMARY KEY REFERENCES attempt_lease_counters(attempt_id) ON DELETE CASCADE,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'released', 'revoked', 'expired')),
    FOREIGN KEY (attempt_id, generation)
        REFERENCES attempt_lease_generations(attempt_id, generation)
) STRICT;

CREATE TABLE preparation_lease_counters (
    item_id TEXT PRIMARY KEY REFERENCES work_items(item_id) ON DELETE CASCADE,
    generation_high_water INTEGER NOT NULL CHECK (generation_high_water >= 0)
) STRICT;

CREATE TABLE preparation_lease_generations (
    item_id TEXT NOT NULL REFERENCES preparation_lease_counters(item_id) ON DELETE CASCADE,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    lease_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    host_id TEXT NOT NULL,
    PRIMARY KEY (item_id, generation),
    UNIQUE (item_id, lease_id, generation, task_id, host_id)
) STRICT;

CREATE INDEX preparation_lease_generations_by_lease
    ON preparation_lease_generations (lease_id, generation, item_id);

CREATE TABLE preparation_leases (
    item_id TEXT PRIMARY KEY REFERENCES preparation_lease_counters(item_id) ON DELETE CASCADE,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    definition_revision INTEGER NOT NULL CHECK (definition_revision >= 1),
    definition_digest TEXT NOT NULL CHECK (length(definition_digest) = 64),
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'released', 'revoked', 'expired')),
    FOREIGN KEY (item_id, generation)
        REFERENCES preparation_lease_generations(item_id, generation),
    FOREIGN KEY (item_id, definition_revision, definition_digest)
        REFERENCES work_item_definition_revisions(item_id, definition_revision, definition_digest)
) STRICT;

CREATE TABLE transition_history (
    history_id INTEGER PRIMARY KEY,
    project_revision INTEGER NOT NULL UNIQUE CHECK (project_revision >= 1),
    action_id TEXT NOT NULL,
    action_kind TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    artifact_ref_id INTEGER,
    artifact_kind TEXT CHECK (artifact_kind = 'evidence'),
    authorization_kind TEXT NOT NULL,
    actor_task_id TEXT,
    actor_host_id TEXT,
    input_schema TEXT NOT NULL,
    input_json TEXT NOT NULL,
    outcome_schema TEXT NOT NULL,
    outcome_json TEXT NOT NULL,
    committed_at TEXT NOT NULL,
    FOREIGN KEY (artifact_ref_id, artifact_kind)
        REFERENCES artifact_refs(artifact_ref_id, kind),
    CHECK ((artifact_ref_id IS NULL) = (artifact_kind IS NULL))
) STRICT;

CREATE INDEX checkpoint_history_by_subject
ON transition_history(subject_id, history_id)
WHERE outcome_schema = 'checkpoint-acceptance/v2';

CREATE INDEX review_basis_history_by_subject
ON transition_history(subject_id, (action_kind = 'resume'), history_id)
WHERE action_kind IN ('submit-review', 'return-for-correction', 'rebind-attempt',
                      'accept-review-and-continue', 'accept-checkpoint', 'refresh-base')
    OR (action_kind = 'resume' AND input_schema != 'pinboard-same-brief-resume/v1');

CREATE TABLE brief_derivations (
    brief_artifact_ref_id INTEGER PRIMARY KEY,
    brief_artifact_kind TEXT NOT NULL CHECK (brief_artifact_kind = 'brief'),
    parent_brief_artifact_ref_id INTEGER NOT NULL,
    parent_brief_artifact_kind TEXT NOT NULL CHECK (parent_brief_artifact_kind = 'brief'),
    attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id),
    history_id INTEGER NOT NULL UNIQUE REFERENCES transition_history(history_id),
    FOREIGN KEY (brief_artifact_ref_id, brief_artifact_kind)
        REFERENCES artifact_refs(artifact_ref_id, kind),
    FOREIGN KEY (parent_brief_artifact_ref_id, parent_brief_artifact_kind)
        REFERENCES artifact_refs(artifact_ref_id, kind),
    CHECK (brief_artifact_ref_id <> parent_brief_artifact_ref_id)
) STRICT;

CREATE INDEX brief_derivations_by_attempt
ON brief_derivations(attempt_id, brief_artifact_ref_id);

CREATE INDEX brief_derivations_by_parent_ref
ON brief_derivations(parent_brief_artifact_ref_id, attempt_id);

CREATE TABLE brief_review_bindings (
    brief_artifact_ref_id INTEGER PRIMARY KEY,
    brief_artifact_kind TEXT NOT NULL CHECK (brief_artifact_kind = 'brief'),
    attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id),
    review_artifact_ref_id INTEGER NOT NULL,
    review_artifact_kind TEXT NOT NULL CHECK (review_artifact_kind = 'evidence'),
    reviewed_brief_artifact_ref_id INTEGER NOT NULL,
    reviewed_brief_artifact_kind TEXT NOT NULL CHECK (reviewed_brief_artifact_kind = 'brief'),
    binding_kind TEXT NOT NULL CHECK (binding_kind IN ('direct', 'carried', 'migrated-correction')),
    FOREIGN KEY (brief_artifact_ref_id, brief_artifact_kind)
        REFERENCES artifact_refs(artifact_ref_id, kind),
    FOREIGN KEY (review_artifact_ref_id, review_artifact_kind)
        REFERENCES artifact_refs(artifact_ref_id, kind),
    FOREIGN KEY (reviewed_brief_artifact_ref_id, reviewed_brief_artifact_kind)
        REFERENCES artifact_refs(artifact_ref_id, kind),
    CHECK (
        (binding_kind = 'direct' AND brief_artifact_ref_id = reviewed_brief_artifact_ref_id)
        OR (binding_kind = 'carried' AND brief_artifact_ref_id <> reviewed_brief_artifact_ref_id)
        OR (binding_kind = 'migrated-correction')
    )
) STRICT;

CREATE INDEX brief_review_bindings_by_attempt
ON brief_review_bindings(attempt_id, brief_artifact_ref_id);

CREATE INDEX brief_review_bindings_by_review_ref
ON brief_review_bindings(review_artifact_ref_id, attempt_id);

CREATE INDEX brief_review_bindings_by_reviewed_brief_ref
ON brief_review_bindings(reviewed_brief_artifact_ref_id, attempt_id);

CREATE TABLE attempt_amendments (
    history_id INTEGER PRIMARY KEY REFERENCES transition_history(history_id),
    attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id),
    prior_attempt_revision INTEGER NOT NULL CHECK (prior_attempt_revision >= 0),
    brief_artifact_ref_id INTEGER NOT NULL,
    brief_artifact_kind TEXT NOT NULL CHECK (brief_artifact_kind = 'brief'),
    amendment_class TEXT NOT NULL CHECK (amendment_class IN (
        'stale-documentation', 'flaky-or-broken-test', 'lint-or-tooling', 'comment-or-name',
        'mechanical-baseline-cleanup', 'in-scope-behavioral'
    )),
    change TEXT NOT NULL CHECK (length(trim(change)) >= 1),
    reason TEXT NOT NULL CHECK (length(trim(reason)) >= 1),
    human_decision TEXT NOT NULL CHECK (length(trim(human_decision)) >= 1),
    cleared_candidate_revision TEXT,
    cleared_snapshot_ref_id INTEGER,
    cleared_snapshot_kind TEXT CHECK (cleared_snapshot_kind = 'evidence'),
    base_candidate_revision TEXT,
    base_snapshot_ref_id INTEGER,
    base_snapshot_kind TEXT CHECK (base_snapshot_kind = 'evidence'),
    base_review_ref_id INTEGER,
    base_review_kind TEXT CHECK (base_review_kind = 'evidence'),
    FOREIGN KEY (brief_artifact_ref_id, brief_artifact_kind)
        REFERENCES artifact_refs(artifact_ref_id, kind),
    FOREIGN KEY (cleared_snapshot_ref_id, cleared_snapshot_kind)
        REFERENCES artifact_refs(artifact_ref_id, kind),
    FOREIGN KEY (base_snapshot_ref_id, base_snapshot_kind)
        REFERENCES artifact_refs(artifact_ref_id, kind),
    FOREIGN KEY (base_review_ref_id, base_review_kind)
        REFERENCES artifact_refs(artifact_ref_id, kind),
    CHECK (
        (cleared_candidate_revision IS NULL) = (cleared_snapshot_ref_id IS NULL)
        AND (cleared_snapshot_ref_id IS NULL) = (cleared_snapshot_kind IS NULL)
    ),
    CHECK (
        (base_candidate_revision IS NULL) = (base_snapshot_ref_id IS NULL)
        AND (base_snapshot_ref_id IS NULL) = (base_snapshot_kind IS NULL)
        AND (base_snapshot_ref_id IS NULL) = (base_review_ref_id IS NULL)
        AND (base_review_ref_id IS NULL) = (base_review_kind IS NULL)
    )
) STRICT;

CREATE INDEX attempt_amendments_by_attempt ON attempt_amendments(attempt_id, history_id);

CREATE INDEX attempt_amendments_by_brief_ref
ON attempt_amendments(brief_artifact_ref_id, attempt_id);

CREATE INDEX attempt_amendments_by_cleared_snapshot_ref
ON attempt_amendments(cleared_snapshot_ref_id, attempt_id) WHERE cleared_snapshot_ref_id IS NOT NULL;

CREATE INDEX attempt_amendments_by_base_snapshot_ref
ON attempt_amendments(base_snapshot_ref_id, attempt_id) WHERE base_snapshot_ref_id IS NOT NULL;

CREATE INDEX attempt_amendments_by_base_review_ref
ON attempt_amendments(base_review_ref_id, attempt_id) WHERE base_review_ref_id IS NOT NULL;

CREATE TABLE attempt_amendment_ends (
    history_id INTEGER PRIMARY KEY REFERENCES attempt_amendments(history_id),
    superseding_history_id INTEGER REFERENCES transition_history(history_id),
    human_decision TEXT,
    CHECK (
        (superseding_history_id IS NULL AND human_decision IS NULL)
        OR (superseding_history_id IS NOT NULL AND superseding_history_id > history_id
            AND human_decision IS NOT NULL AND length(trim(human_decision)) >= 1)
    )
) STRICT;

CREATE TABLE checkpoint_acceptances (
    history_id INTEGER PRIMARY KEY REFERENCES transition_history(history_id),
    item_id TEXT NOT NULL REFERENCES work_items(item_id),
    checkpoint_id TEXT NOT NULL CHECK (length(checkpoint_id) >= 1)
) STRICT;

CREATE INDEX checkpoint_acceptances_by_dependency
ON checkpoint_acceptances(item_id, checkpoint_id, history_id);

CREATE TABLE initiatives (
    initiative_id TEXT PRIMARY KEY,
    subject_revision INTEGER NOT NULL CHECK (subject_revision >= 1)
) STRICT;

CREATE TABLE initiative_contexts (
    initiative_id TEXT NOT NULL REFERENCES initiatives(initiative_id),
    evaluation_context INTEGER NOT NULL CHECK (evaluation_context >= 1),
    goal TEXT NOT NULL CHECK (length(goal) >= 1),
    success_signal TEXT NOT NULL CHECK (length(success_signal) >= 1),
    PRIMARY KEY (initiative_id, evaluation_context)
) STRICT;

CREATE TABLE initiative_revisions (
    initiative_id TEXT NOT NULL REFERENCES initiatives(initiative_id),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    evaluation_context INTEGER NOT NULL,
    definition_json BLOB NOT NULL,
    provenance_json BLOB NOT NULL,
    PRIMARY KEY (initiative_id, revision),
    FOREIGN KEY (initiative_id, evaluation_context) REFERENCES initiative_contexts(initiative_id, evaluation_context)
) STRICT;

CREATE TABLE initiative_memberships (
    initiative_id TEXT NOT NULL REFERENCES initiatives(initiative_id),
    item_id TEXT NOT NULL REFERENCES work_items(item_id),
    episode INTEGER NOT NULL CHECK (episode >= 1),
    added_json BLOB NOT NULL,
    removed_json BLOB,
    PRIMARY KEY (initiative_id, item_id, episode)
) STRICT;

CREATE UNIQUE INDEX initiative_active_member ON initiative_memberships(initiative_id, item_id) WHERE removed_json IS NULL;
CREATE INDEX initiative_memberships_by_item ON initiative_memberships(item_id, initiative_id);

CREATE TABLE item_off_roadmap_episodes (
    item_id TEXT NOT NULL REFERENCES work_items(item_id),
    episode INTEGER NOT NULL CHECK (episode >= 1),
    opened_json BLOB NOT NULL,
    closed_json BLOB,
    PRIMARY KEY (item_id, episode)
) STRICT;

CREATE UNIQUE INDEX item_active_off_roadmap ON item_off_roadmap_episodes(item_id) WHERE closed_json IS NULL;

CREATE TABLE initiative_decisions (
    initiative_id TEXT NOT NULL REFERENCES initiatives(initiative_id),
    project_revision INTEGER NOT NULL CHECK (project_revision >= 1),
    decision TEXT NOT NULL CHECK (length(decision) >= 1),
    links_json BLOB NOT NULL,
    provenance_json BLOB NOT NULL,
    PRIMARY KEY (initiative_id, project_revision)
) STRICT;

CREATE TABLE initiative_assessments (
    initiative_id TEXT NOT NULL REFERENCES initiatives(initiative_id),
    project_revision INTEGER NOT NULL CHECK (project_revision >= 1),
    evaluation_context INTEGER NOT NULL,
    judgment TEXT NOT NULL CHECK (judgment IN ('met', 'not-met')),
    links_json BLOB NOT NULL,
    provenance_json BLOB NOT NULL,
    PRIMARY KEY (initiative_id, project_revision),
    FOREIGN KEY (initiative_id, evaluation_context) REFERENCES initiative_contexts(initiative_id, evaluation_context)
) STRICT;

CREATE TABLE item_design_notes (
    item_id TEXT NOT NULL REFERENCES work_items(item_id),
    note_revision INTEGER NOT NULL CHECK (note_revision >= 1),
    artifact_ref_id INTEGER NOT NULL UNIQUE,
    artifact_kind TEXT NOT NULL CHECK (artifact_kind = 'design'),
    definition_revision INTEGER NOT NULL CHECK (definition_revision >= 1),
    definition_digest TEXT NOT NULL CHECK (length(definition_digest) = 64),
    observed_base_revision TEXT NOT NULL,
    PRIMARY KEY (item_id, note_revision),
    FOREIGN KEY (artifact_ref_id, artifact_kind) REFERENCES artifact_refs(artifact_ref_id, kind),
    FOREIGN KEY (item_id, definition_revision, definition_digest)
        REFERENCES work_item_definition_revisions(item_id, definition_revision, definition_digest)
) STRICT;

-- Only typed ownership tables decide byte availability. Proposal selectors and receipts
-- are historical evidence, with no ownership inferred from their contents.
CREATE VIEW artifact_closed_items AS
SELECT item_id
FROM work_items
WHERE state IN ('done', 'dropped', 'superseded');

CREATE VIEW artifact_closed_attempts AS
SELECT attempt_id
FROM attempts JOIN artifact_closed_items USING (item_id)
WHERE state = 'done';

CREATE VIEW artifact_attempt_child_bindings(artifact_ref_id, attempt_id) AS
SELECT owners.artifact_ref_id, owners.attempt_id
FROM artifact_ownership AS owners JOIN attempts USING (attempt_id)
UNION ALL SELECT brief_artifact_ref_id, attempt_id FROM brief_derivations
UNION ALL SELECT parent_brief_artifact_ref_id, attempt_id FROM brief_derivations
UNION ALL SELECT brief_artifact_ref_id, attempt_id FROM brief_review_bindings
UNION ALL SELECT review_artifact_ref_id, attempt_id FROM brief_review_bindings
UNION ALL SELECT reviewed_brief_artifact_ref_id, attempt_id FROM brief_review_bindings
UNION ALL SELECT brief_artifact_ref_id, attempt_id FROM attempt_amendments
UNION ALL SELECT cleared_snapshot_ref_id, attempt_id FROM attempt_amendments WHERE cleared_snapshot_ref_id IS NOT NULL
UNION ALL SELECT base_snapshot_ref_id, attempt_id FROM attempt_amendments WHERE base_snapshot_ref_id IS NOT NULL
UNION ALL SELECT base_review_ref_id, attempt_id FROM attempt_amendments WHERE base_review_ref_id IS NOT NULL;

CREATE VIEW artifact_attempt_bindings(artifact_ref_id, attempt_id) AS
SELECT brief_artifact_ref_id, attempt_id FROM attempts
UNION ALL SELECT result_artifact_ref_id, attempt_id FROM attempts WHERE result_artifact_ref_id IS NOT NULL
UNION ALL SELECT artifact_ref_id, attempt_id FROM artifact_attempt_child_bindings;

CREATE VIEW artifact_owner_liveness(artifact_ref_id, is_live) AS
SELECT artifact_ref_id, NOT EXISTS (
    SELECT 1 FROM artifact_closed_attempts AS closed WHERE closed.attempt_id = bindings.attempt_id
)
FROM artifact_attempt_bindings AS bindings
UNION ALL
SELECT artifact_ref_id, NOT EXISTS (
    SELECT 1 FROM artifact_closed_items AS closed WHERE closed.item_id = notes.item_id
)
FROM item_design_notes AS notes
UNION ALL
SELECT artifact_ref_id, NOT EXISTS (
    SELECT 1 FROM artifact_closed_items AS closed WHERE closed.item_id = owners.item_id
)
FROM artifact_ownership AS owners
WHERE NOT EXISTS (SELECT 1 FROM attempts WHERE attempt_id = owners.attempt_id);

-- Keep both checks keyed by reference so closure and the guards can select
-- direct owners without grouping unrelated history.
CREATE VIEW artifact_closed_only AS
SELECT artifact_ref_id FROM artifact_refs AS refs
WHERE NOT EXISTS (
        SELECT 1 FROM artifact_owner_liveness AS owners
        WHERE owners.artifact_ref_id = refs.artifact_ref_id AND owners.is_live
    );

CREATE TRIGGER artifact_ownership_available_insert
BEFORE INSERT ON artifact_ownership
WHEN (EXISTS (
        SELECT 1 FROM attempts WHERE attempt_id = NEW.attempt_id AND item_id != NEW.item_id
    ) OR EXISTS (
        SELECT 1 FROM artifact_ownership WHERE attempt_id = NEW.attempt_id AND item_id != NEW.item_id
    ) OR (NOT EXISTS (SELECT 1 FROM artifact_closed_attempts WHERE attempt_id = NEW.attempt_id)
        AND (EXISTS (SELECT 1 FROM attempts WHERE attempt_id = NEW.attempt_id)
            OR NOT EXISTS (SELECT 1 FROM artifact_closed_items WHERE item_id = NEW.item_id))
        AND EXISTS (
            SELECT 1 FROM artifact_blobs
            WHERE artifact_ref_id = NEW.artifact_ref_id
              AND availability = 'purged'
        )))
BEGIN
    SELECT CASE WHEN EXISTS (
        SELECT 1 FROM attempts WHERE attempt_id = NEW.attempt_id AND item_id != NEW.item_id
    ) OR EXISTS (
        SELECT 1 FROM artifact_ownership WHERE attempt_id = NEW.attempt_id AND item_id != NEW.item_id
    ) THEN RAISE(ABORT, 'Artifact ownership item differs from its attempt owner.') END;
    SELECT RAISE(ABORT, 'Live artifact owner cannot reference purged content.');
END;

CREATE TRIGGER artifact_ownership_available_update
BEFORE UPDATE OF attempt_id, artifact_ref_id, item_id ON artifact_ownership
WHEN (EXISTS (
        SELECT 1 FROM attempts WHERE attempt_id = NEW.attempt_id AND item_id != NEW.item_id
    ) OR EXISTS (
        SELECT 1 FROM artifact_ownership WHERE attempt_id = NEW.attempt_id AND item_id != NEW.item_id
    ) OR (NOT EXISTS (SELECT 1 FROM artifact_closed_attempts WHERE attempt_id = NEW.attempt_id)
        AND (EXISTS (SELECT 1 FROM attempts WHERE attempt_id = NEW.attempt_id)
            OR NOT EXISTS (SELECT 1 FROM artifact_closed_items WHERE item_id = NEW.item_id))
        AND EXISTS (
            SELECT 1 FROM artifact_blobs
            WHERE artifact_ref_id = NEW.artifact_ref_id
              AND availability = 'purged'
        )))
BEGIN
    SELECT CASE WHEN EXISTS (
        SELECT 1 FROM attempts WHERE attempt_id = NEW.attempt_id AND item_id != NEW.item_id
    ) OR EXISTS (
        SELECT 1 FROM artifact_ownership WHERE attempt_id = NEW.attempt_id AND item_id != NEW.item_id
    ) THEN RAISE(ABORT, 'Artifact ownership item differs from its attempt owner.') END;
    SELECT RAISE(ABORT, 'Live artifact owner cannot reference purged content.');
END;

CREATE TRIGGER brief_derivations_available_insert
BEFORE INSERT ON brief_derivations
WHEN NOT EXISTS (SELECT 1 FROM artifact_closed_attempts WHERE attempt_id = NEW.attempt_id)
    AND EXISTS (
        SELECT 1 FROM artifact_blobs
        WHERE artifact_ref_id IN (NEW.brief_artifact_ref_id, NEW.parent_brief_artifact_ref_id)
          AND availability = 'purged'
    )
BEGIN
    SELECT RAISE(ABORT, 'Live artifact owner cannot reference purged content.');
END;

CREATE TRIGGER brief_derivations_available_update
BEFORE UPDATE OF attempt_id, brief_artifact_ref_id, parent_brief_artifact_ref_id ON brief_derivations
WHEN NOT EXISTS (SELECT 1 FROM artifact_closed_attempts WHERE attempt_id = NEW.attempt_id)
    AND EXISTS (
        SELECT 1 FROM artifact_blobs
        WHERE artifact_ref_id IN (NEW.brief_artifact_ref_id, NEW.parent_brief_artifact_ref_id)
          AND availability = 'purged'
    )
BEGIN
    SELECT RAISE(ABORT, 'Live artifact owner cannot reference purged content.');
END;

CREATE TRIGGER brief_review_bindings_available_insert
BEFORE INSERT ON brief_review_bindings
WHEN NOT EXISTS (SELECT 1 FROM artifact_closed_attempts WHERE attempt_id = NEW.attempt_id)
    AND EXISTS (
        SELECT 1 FROM artifact_blobs
        WHERE artifact_ref_id IN (NEW.brief_artifact_ref_id, NEW.review_artifact_ref_id, NEW.reviewed_brief_artifact_ref_id)
          AND availability = 'purged'
    )
BEGIN
    SELECT RAISE(ABORT, 'Live artifact owner cannot reference purged content.');
END;

CREATE TRIGGER brief_review_bindings_available_update
BEFORE UPDATE OF attempt_id, brief_artifact_ref_id, review_artifact_ref_id, reviewed_brief_artifact_ref_id ON brief_review_bindings
WHEN NOT EXISTS (SELECT 1 FROM artifact_closed_attempts WHERE attempt_id = NEW.attempt_id)
    AND EXISTS (
        SELECT 1 FROM artifact_blobs
        WHERE artifact_ref_id IN (NEW.brief_artifact_ref_id, NEW.review_artifact_ref_id, NEW.reviewed_brief_artifact_ref_id)
          AND availability = 'purged'
    )
BEGIN
    SELECT RAISE(ABORT, 'Live artifact owner cannot reference purged content.');
END;

CREATE TRIGGER attempt_amendments_available_insert
BEFORE INSERT ON attempt_amendments
WHEN NOT EXISTS (SELECT 1 FROM artifact_closed_attempts WHERE attempt_id = NEW.attempt_id)
    AND EXISTS (
        SELECT 1 FROM artifact_blobs
        WHERE artifact_ref_id IN (NEW.brief_artifact_ref_id, NEW.cleared_snapshot_ref_id, NEW.base_snapshot_ref_id, NEW.base_review_ref_id)
          AND availability = 'purged'
    )
BEGIN
    SELECT RAISE(ABORT, 'Live artifact owner cannot reference purged content.');
END;

CREATE TRIGGER attempt_amendments_available_update
BEFORE UPDATE OF attempt_id, brief_artifact_ref_id, cleared_snapshot_ref_id, base_snapshot_ref_id, base_review_ref_id ON attempt_amendments
WHEN NOT EXISTS (SELECT 1 FROM artifact_closed_attempts WHERE attempt_id = NEW.attempt_id)
    AND EXISTS (
        SELECT 1 FROM artifact_blobs
        WHERE artifact_ref_id IN (NEW.brief_artifact_ref_id, NEW.cleared_snapshot_ref_id, NEW.base_snapshot_ref_id, NEW.base_review_ref_id)
          AND availability = 'purged'
    )
BEGIN
    SELECT RAISE(ABORT, 'Live artifact owner cannot reference purged content.');
END;

CREATE TRIGGER item_design_notes_available_insert
BEFORE INSERT ON item_design_notes
WHEN NOT EXISTS (SELECT 1 FROM artifact_closed_items WHERE item_id = NEW.item_id)
    AND EXISTS (
        SELECT 1 FROM artifact_blobs
        WHERE artifact_ref_id = NEW.artifact_ref_id
          AND availability = 'purged'
    )
BEGIN
    SELECT RAISE(ABORT, 'Live artifact owner cannot reference purged content.');
END;

CREATE TRIGGER item_design_notes_available_update
BEFORE UPDATE OF item_id, artifact_ref_id ON item_design_notes
WHEN NOT EXISTS (SELECT 1 FROM artifact_closed_items WHERE item_id = NEW.item_id)
    AND EXISTS (
        SELECT 1 FROM artifact_blobs
        WHERE artifact_ref_id = NEW.artifact_ref_id
          AND availability = 'purged'
    )
BEGIN
    SELECT RAISE(ABORT, 'Live artifact owner cannot reference purged content.');
END;

CREATE TRIGGER attempts_available_insert
BEFORE INSERT ON attempts
WHEN EXISTS (
        SELECT 1 FROM artifact_ownership WHERE attempt_id = NEW.attempt_id AND item_id != NEW.item_id
    ) OR ((NEW.state != 'done' OR NOT EXISTS (SELECT 1 FROM artifact_closed_items WHERE item_id = NEW.item_id))
    AND EXISTS (
        SELECT 1 FROM artifact_blobs
        WHERE artifact_ref_id IN (NEW.brief_artifact_ref_id, NEW.result_artifact_ref_id)
          AND availability = 'purged'
        UNION ALL
        SELECT 1 FROM artifact_ownership
        JOIN artifact_blobs USING (artifact_ref_id)
        WHERE attempt_id = NEW.attempt_id AND availability = 'purged'
    ))
BEGIN
    SELECT CASE WHEN EXISTS (
        SELECT 1 FROM artifact_ownership WHERE attempt_id = NEW.attempt_id AND item_id != NEW.item_id
    ) THEN RAISE(ABORT, 'Artifact ownership item differs from its bound attempt.') END;
    SELECT RAISE(ABORT, 'Live artifact owner cannot reference purged content.');
END;

CREATE TRIGGER attempts_available_update
BEFORE UPDATE OF state, item_id, attempt_id, brief_artifact_ref_id, result_artifact_ref_id ON attempts
WHEN EXISTS (
        SELECT 1 FROM artifact_ownership WHERE attempt_id = NEW.attempt_id AND item_id != NEW.item_id
    ) OR ((NEW.state != 'done' OR NOT EXISTS (SELECT 1 FROM artifact_closed_items WHERE item_id = NEW.item_id))
    AND EXISTS (
        SELECT 1 FROM artifact_blobs
        WHERE artifact_ref_id IN (NEW.brief_artifact_ref_id, NEW.result_artifact_ref_id)
          AND availability = 'purged'
        UNION ALL
        SELECT 1 FROM artifact_attempt_child_bindings
        JOIN artifact_blobs USING (artifact_ref_id)
        WHERE attempt_id = NEW.attempt_id AND availability = 'purged'
    ))
BEGIN
    SELECT CASE WHEN EXISTS (
        SELECT 1 FROM artifact_ownership WHERE attempt_id = NEW.attempt_id AND item_id != NEW.item_id
    ) THEN RAISE(ABORT, 'Artifact ownership item differs from its bound attempt.') END;
    SELECT RAISE(ABORT, 'Live artifact owner cannot reference purged content.');
END;

CREATE TRIGGER work_items_available_update
BEFORE UPDATE OF state ON work_items
WHEN OLD.state IN ('done', 'dropped', 'superseded')
    AND NEW.state NOT IN ('done', 'dropped', 'superseded')
    AND EXISTS (
        SELECT 1 FROM artifact_blobs AS blobs
        JOIN item_design_notes AS notes USING (artifact_ref_id)
        WHERE notes.item_id = NEW.item_id AND blobs.availability = 'purged'
        UNION ALL
        SELECT 1 FROM artifact_ownership AS owners
        JOIN artifact_blobs AS blobs USING (artifact_ref_id)
        WHERE owners.item_id = NEW.item_id AND blobs.availability = 'purged'
          AND NOT EXISTS (SELECT 1 FROM attempts WHERE attempt_id = owners.attempt_id)
        UNION ALL
        SELECT 1 FROM attempts
        JOIN artifact_attempt_bindings AS bindings USING (attempt_id)
        JOIN artifact_blobs AS blobs USING (artifact_ref_id)
        WHERE attempts.item_id = NEW.item_id AND blobs.availability = 'purged'
    )
BEGIN
    SELECT RAISE(ABORT, 'Live artifact owner cannot reference purged content.');
END;

CREATE TRIGGER artifact_blobs_closed_insert
BEFORE INSERT ON artifact_blobs
WHEN NEW.availability = 'purged'
    AND NOT EXISTS (SELECT 1 FROM artifact_closed_only WHERE artifact_ref_id = NEW.artifact_ref_id)
BEGIN
    SELECT RAISE(ABORT, 'Artifact cannot be purged while owned by live work.');
END;

CREATE TRIGGER artifact_blobs_closed_update
BEFORE UPDATE OF artifact_ref_id, availability ON artifact_blobs
WHEN NEW.availability = 'purged'
    AND NOT EXISTS (SELECT 1 FROM artifact_closed_only WHERE artifact_ref_id = NEW.artifact_ref_id)
BEGIN
    SELECT RAISE(ABORT, 'Artifact cannot be purged while owned by live work.');
END;
