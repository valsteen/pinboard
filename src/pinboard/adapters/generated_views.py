"""Compose generated views from selected ledger facts and verified evidence."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import assert_never

from pinboard.adapters import review_status
from pinboard.adapters.artifact_repository import SnapshotArtifactReader
from pinboard.adapters.files.artifact_projections import materialize, remove_cold_projections
from pinboard.adapters.files.errors import ArtifactError
from pinboard.adapters.files.file_io import DurableRoots
from pinboard.adapters.files.models import AffectedViews, UnavailableViewRefresh, ViewRefreshResult, ViewWarning
from pinboard.adapters.files.views import ViewInputs
from pinboard.adapters.files.views import refresh_facts as refresh_file_views
from pinboard.application import (
    history_archives,
    hotspot_map,
    ports,
    queries,
    query_models,
    work_brief_models,
    work_brief_views,
)
from pinboard.application.mutation_models import CommittedEffect
from pinboard.domain.identifiers import AttemptId


@dataclass(frozen=True, slots=True)
class ComposedBoardReader:
    """Read board evidence and map metadata while the file owner holds publication order."""

    durable: DurableRoots
    store: ports.BoardStore

    def read_aggregate_snapshot(
        self, scope: hotspot_map.AggregateViewScope, now: datetime
    ) -> query_models.AggregateViewSnapshot:
        with self.store.board_projection(scope, now) as (selected, evidence):
            match selected:
                case query_models.LiveBoardRecords() as live:
                    return query_models.BoardOnlySnapshot(self._project_board(live, evidence, now), live.roadmap)
                case query_models.AggregateViewRecords(live=live, map_facts=map_facts):
                    return query_models.BoardAndMapSnapshot(
                        self._project_board(live, evidence, now), live.roadmap, map_facts
                    )
                case _ as unreachable:
                    assert_never(unreachable)

    def _project_board(
        self, live: query_models.LiveBoardRecords, evidence: ports.BoardEvidenceReader, now: datetime
    ) -> query_models.BoardPortfolio:
        history = review_status.read_board_history(self.durable, evidence, live.records, evidence.read_artifacts)
        return queries.project_live_portfolio(live.portfolio, history, now)


def affected_views_for_effect(effect: CommittedEffect) -> AffectedViews:
    return AffectedViews(
        effect.work_item_ids,
        effect.attempt_ids,
        (effect.receipt.history_id,),
        effect.aggregate_scope,
        effect.purged_artifact_digests,
    )


def refresh(
    durable: DurableRoots,
    store: ports.GeneratedViewReader,
    affected: AffectedViews,
    now: datetime,
) -> ViewRefreshResult | UnavailableViewRefresh:
    def load() -> ViewInputs | ViewRefreshResult:
        if purged := affected.purged_artifact_digests:
            available = store.read_available_sibling_digests(purged)
            remove_cold_projections(durable.work_root, purged - available, store.read_available_sibling_digests)
        snapshot = store.read_generated_view_snapshot(affected.items, affected.attempts, affected.history_receipts, now)
        facts = snapshot.facts
        rendered = read_attempt_views(snapshot)
        if isinstance(rendered, ViewWarning):
            return ViewRefreshResult(
                facts.project_revision,
                ViewWarning(
                    f"The SQLite transition succeeded, but generated views need repair: {rendered.message}",
                    rendered.repair,
                ),
            )
        materialize_current_briefs(durable, snapshot)
        return ViewInputs(facts, rendered, snapshot.payloads)

    try:
        return refresh_file_views(
            load, durable.work_root, ComposedBoardReader(durable, store), affected.aggregate_scope, now
        )
    except (ArtifactError, ports.WorkStoreError) as error:
        return UnavailableViewRefresh(
            ViewWarning(
                f"The ledger change committed, but generated views under '{durable.work_root}' could not read current projection facts: {error}",
                "Repair the named database condition, then run 'pinboard views rebuild'; do not replay the committed mutation.",
            )
        )


def refresh_effect(
    durable: DurableRoots, store: ports.GeneratedViewReader, effect: CommittedEffect, now: datetime
) -> ViewRefreshResult | UnavailableViewRefresh:
    return refresh(
        durable,
        store,
        affected_views_for_effect(effect),
        now,
    )


def archive_attempt_views(
    snapshot: query_models.GeneratedViewSnapshot,
    attempt_briefs: Mapping[AttemptId, bytes],
) -> work_brief_models.BriefEvidenceResult[Mapping[AttemptId, bytes]]:
    rendered = dict(attempt_briefs)
    facts = snapshot.facts
    payloads = snapshot.payloads
    for selected in facts.attempts:
        attempt = selected.attempt
        archive: work_brief_views.AttemptArchiveView
        if selected.archive is None:
            archive = "absent"
            receipts = selected.acceptance_receipts
        else:
            reference, original = selected.archive
            receipts = original.transition_receipts
            if reference.artifact_ref_id in payloads.purged:
                archive = "purged"
            else:
                verified = history_archives.verify_archive(
                    reference, payloads.available[reference.artifact_ref_id], original, payloads.available
                )
                if isinstance(verified, (work_brief_models.WorkBriefFailure, work_brief_models.ReviewEvidenceFailure)):
                    return verified
                archive = verified
        if (
            view := work_brief_views.render_attempt_history(
                attempt, selected.item_state, archive, payloads.purged, receipts
            )
        ) is not None:
            rendered[attempt.attempt_id] = view
    return rendered


def read_attempt_views(snapshot: query_models.GeneratedViewSnapshot) -> Mapping[AttemptId, bytes] | ViewWarning:
    """Render one selected ledger snapshot and its verified evidence."""

    artifacts = SnapshotArtifactReader.from_references(snapshot.references, snapshot.payloads.available)
    briefs = work_brief_views.build_selected_attempt_brief_views(snapshot.facts.attempts, artifacts)
    if isinstance(briefs, work_brief_models.WorkBriefFailure):
        return ViewWarning(briefs.message, "Resolve the accepted work-brief problem and run 'pinboard views rebuild'.")
    rendered = archive_attempt_views(snapshot, briefs)
    if isinstance(rendered, (work_brief_models.WorkBriefFailure, work_brief_models.ReviewEvidenceFailure)):
        return ViewWarning(
            rendered.message, "Resolve the historical archive mismatch and run 'pinboard views rebuild'."
        )
    return rendered


def materialize_current_briefs(durable: DurableRoots, snapshot: query_models.GeneratedViewSnapshot) -> None:
    """Provide disposable native copies of the live briefs selected for view publication."""
    for selected in snapshot.facts.attempts:
        if selected.brief_reference is not None:
            data = snapshot.payloads.available[selected.attempt.brief_artifact_ref_id]
            materialize(durable.work_root, data, ".json")
