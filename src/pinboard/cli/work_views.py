"""Read accepted view evidence for validation and reconcile generated views on explicit rebuild."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from pinboard.adapters import review_status
from pinboard.adapters.files.artifact_projections import prune_stale_projections
from pinboard.adapters.files.file_io import DurableRoots
from pinboard.adapters.files.models import UnavailableViewRefresh, ViewRefreshResult, ViewWarning
from pinboard.adapters.files.views import ViewInputs
from pinboard.adapters.files.views import rebuild_facts as rebuild_file_views
from pinboard.adapters.generated_views import ComposedBoardReader, materialize_current_briefs, read_attempt_views
from pinboard.adapters.generated_views import refresh_effect as refresh_effect
from pinboard.application import (
    ports,
    queries,
    query_models,
    stored_state,
    work_brief_models,
)
from pinboard.application.artifact_publication import ArtifactReader
from pinboard.application.work_brief_views import build_attempt_brief_views
from pinboard.domain import work_models
from pinboard.domain.identifiers import AttemptId


@dataclass(frozen=True, slots=True)
class _LoadedReviewReferences:
    """Look up accepted candidate-review references in one loaded SQLite snapshot."""

    references: Mapping[str, stored_state.ArtifactReference]

    def read_candidate_review_references(self, keys: tuple[str, ...]) -> Mapping[str, stored_state.ArtifactReference]:
        return {key: reference for key in keys if (reference := self.references.get(key)) is not None}


def read_loaded_board_history(
    durable: DurableRoots, state: stored_state.StoredWorkState, artifacts: ArtifactReader
) -> query_models.BoardHistoryFacts:
    """Decode the board facts of a loaded snapshot with the same file reads and ready-review decision as a refresh."""

    return review_status.read_board_history(
        durable,
        _LoadedReviewReferences(
            {
                reference.key: reference
                for reference in state.artifact_references
                if reference.kind == work_models.ArtifactKind.EVIDENCE and reference.revision == 1
            }
        ),
        queries.select_board_records(state),
        lambda _selected: artifacts,
    )


def read_attempt_brief_views(
    state: stored_state.StoredWorkState,
    artifacts: ArtifactReader,
) -> work_brief_models.WorkBriefResult[Mapping[AttemptId, bytes]]:
    return build_attempt_brief_views(state, artifacts)


def rebuild(
    durable: DurableRoots, store: ports.GeneratedViewSetReader, now: datetime
) -> ViewRefreshResult | UnavailableViewRefresh:
    def load() -> ViewInputs | ViewRefreshResult:
        prune_stale_projections(
            durable.work_root, store.read_available_artifact_digests(), store.read_available_sibling_digests
        )
        snapshot = store.read_all_generated_view_snapshot(now)
        facts = snapshot.facts
        rendered = read_attempt_views(snapshot)
        if isinstance(rendered, ViewWarning):
            return ViewRefreshResult(
                facts.project_revision,
                ViewWarning(f"Generated views could not be rebuilt: {rendered.message}", rendered.repair),
            )
        materialize_current_briefs(durable, snapshot)
        return ViewInputs(facts, rendered, snapshot.payloads)

    return rebuild_file_views(load, durable.work_root, ComposedBoardReader(durable, store), now)
