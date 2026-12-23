"""Compose generated views from selected ledger facts and verified evidence."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import assert_never

from pinboard.adapters import review_operations
from pinboard.adapters.files.artifacts import ArtifactRepository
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
        match scope:
            case hotspot_map.AggregateViewScope.BOARD_ONLY:
                live = self.store.read_board_records(now)
                return query_models.BoardOnlySnapshot(self._portfolio(live, now), live.roadmap)
            case hotspot_map.AggregateViewScope.BOARD_AND_MAP:
                selected = self.store.read_aggregate_view_records(now)
                live = selected.live
                return query_models.BoardAndMapSnapshot(self._portfolio(live, now), live.roadmap, selected.map_facts)
            case _ as unreachable:
                assert_never(unreachable)

    def _portfolio(self, live: query_models.LiveBoardRecords, now: datetime) -> query_models.BoardPortfolio:
        history = review_operations.read_board_history(self.durable, self.store, live.records)
        return queries.project_live_portfolio(live.portfolio, history, now)


def affected_views_for_effect(effect: CommittedEffect) -> AffectedViews:
    return AffectedViews(effect.work_item_ids, effect.attempt_ids, (effect.receipt.history_id,), effect.aggregate_scope)


def refresh(
    durable: DurableRoots,
    store: ports.GeneratedViewReader,
    affected: AffectedViews,
    now: datetime,
) -> ViewRefreshResult | UnavailableViewRefresh:
    def load() -> ViewInputs | ViewRefreshResult:
        facts = store.read_generated_view_facts(affected.items, affected.attempts, affected.history_receipts, now)
        rendered = read_attempt_views(facts, ArtifactRepository(durable))
        if isinstance(rendered, ViewWarning):
            return ViewRefreshResult(
                facts.project_revision,
                ViewWarning(
                    f"The SQLite transition succeeded, but generated views need repair: {rendered.message}",
                    rendered.repair,
                ),
            )
        return ViewInputs(facts, rendered)

    try:
        return refresh_file_views(
            load, durable.work_root, ComposedBoardReader(durable, store), affected.aggregate_scope, now
        )
    except ports.WorkStoreError as error:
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
    facts: query_models.GeneratedViewFacts,
    artifacts: ArtifactRepository,
    attempt_briefs: Mapping[AttemptId, bytes],
) -> work_brief_models.BriefEvidenceResult[Mapping[AttemptId, bytes]]:
    rendered = dict(attempt_briefs)
    for selected in facts.attempts:
        if selected.archive is None:
            continue
        reference, original = selected.archive
        source_bytes = {value.artifact_ref_id: artifacts.read(value) for value in original.artifact_references}
        archive = history_archives.verify_archive(reference, artifacts.read(reference), original, source_bytes)
        if isinstance(archive, (work_brief_models.WorkBriefFailure, work_brief_models.ReviewEvidenceFailure)):
            return archive
        rendered[selected.attempt.attempt_id] = work_brief_views.render_archive(archive)
    return rendered


def read_attempt_views(
    facts: query_models.GeneratedViewFacts, artifacts: ArtifactRepository
) -> Mapping[AttemptId, bytes] | ViewWarning:
    """Verify the selected current briefs and historical archives before either publisher renders them."""

    briefs = work_brief_views.build_selected_attempt_brief_views(facts.attempts, artifacts)
    if isinstance(briefs, work_brief_models.WorkBriefFailure):
        return ViewWarning(briefs.message, "Resolve the accepted work-brief problem and run 'pinboard views rebuild'.")
    rendered = archive_attempt_views(facts, artifacts, briefs)
    if isinstance(rendered, (work_brief_models.WorkBriefFailure, work_brief_models.ReviewEvidenceFailure)):
        return ViewWarning(
            rendered.message, "Resolve the historical archive mismatch and run 'pinboard views rebuild'."
        )
    return rendered
