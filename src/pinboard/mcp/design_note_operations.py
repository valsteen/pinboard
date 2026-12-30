"""Publish note evidence, or read the selected note and its local Git freshness."""

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import assert_never

import msgspec

from pinboard.adapters.artifact_repository import ArtifactRepository
from pinboard.adapters.files import file_io, root
from pinboard.adapters.files.errors import ArtifactError, RootError
from pinboard.adapters.files.models import AffectedViews
from pinboard.adapters.generated_views import refresh
from pinboard.adapters.sqlite import design_notes as storage
from pinboard.adapters.sqlite.artifact_blobs import ArtifactPurgedError
from pinboard.adapters.sqlite.errors import (
    SQLiteReadOnlyError,
    SQLiteSchemaError,
    SQLiteWalRecoveryRequired,
    StorageError,
)
from pinboard.application import design_notes
from pinboard.application.hotspot_map import AggregateViewScope
from pinboard.mcp import common, execution, input_diagnostics
from pinboard.mcp import design_note_contracts as contracts
from pinboard.mcp.contracts import DesignNoteAcceptanceUnconfirmed, JsonValue
from pinboard.mcp.tool_names import DESIGN_NOTE_TOOL

_SCHEMA = "pinboard-design-note-result/v1"


def _rejected(
    code: contracts.RejectionCode,
    message: str,
    recovery: str,
    pin: design_notes.DefinitionPin | None,
) -> execution.TypedOperationResult[contracts.Result]:
    return execution.TypedOperationResult(
        contracts.Rejected(
            schema=_SCHEMA,
            status="rejected",
            code=code,
            message=message,
            recovery=recovery,
            current_definition=pin,
            state_changed=False,
            effect="unchanged",
            retry="do-not-retry" if code == "stored-note-invalid" else "correct-input",
            changed_surfaces=(),
        ),
        "rejected",
        None,
    )


def _missing_item(missing: storage.MissingItem) -> execution.TypedOperationResult[contracts.Result]:
    return _rejected(
        "item-not-found",
        f"Item '{missing.item_id}' is absent.",
        "Check the item ID and work root with pinboard_item_definition before retrying.",
        None,
    )


def _publish(
    store: storage.SQLiteDesignNotes,
    durable: file_io.DurableRoots,
    request: contracts.Publish | contracts.PublishFile,
    note: design_notes.DesignNote,
) -> execution.TypedOperationResult[contracts.Result]:
    now = datetime.now(UTC)
    result = store.publish(request.item_id, note, now)
    match result:
        case storage.PublicationRefused():
            return _rejected(
                result.code,
                result.message,
                "Inspect the named condition and read the current item definition and note history before another publication.",
                result.current_pin,
            )
        case storage.PublicationUnconfirmed():
            return execution.TypedOperationResult(
                DesignNoteAcceptanceUnconfirmed(
                    _SCHEMA,
                    "write-outcome-unconfirmed",
                    "ARTIFACT_ACCEPTANCE_FAILED",
                    result.message,
                    None,
                    "unconfirmed",
                    "do-not-retry",
                    ("immutable-artifact",) if result.artifact_created else (),
                    (),
                    (),
                    result.selector,
                    "Read the note history for this item to verify whether this exact note was accepted before retrying.",
                ),
                "write-outcome-unconfirmed",
                result.selector,
            )
        case storage.UnacceptedArtifact():
            return execution.TypedOperationResult(
                contracts.ArtifactUnaccepted(
                    _SCHEMA,
                    "artifact-unaccepted",
                    result.selector,
                    result.message,
                    "Check note history and report the exact immutable file and ledger error. Once the storage "
                    "condition is resolved, publish a note pinned to the current definition. Preserve the file.",
                    True,
                    "committed",
                    "do-not-retry",
                    ("immutable-artifact",),
                ),
                "artifact-unaccepted",
                result.selector,
            )
        case storage.Publication():
            warning = refresh(
                durable,
                common.compose_store(durable),
                AffectedViews((request.item_id,), (), (), AggregateViewScope.BOARD_ONLY),
                now,
            ).warning
            publication = (result.note, result.committed_revision)
            new_surfaces: contracts.NewArtifactSurfaces = (
                "immutable-artifact",
                "accepted-artifact-reference",
                "ledger",
            )
            existing_surfaces: contracts.ExistingArtifactSurfaces = ("accepted-artifact-reference", "ledger")
            outcome: (
                contracts.Published
                | contracts.PublishedWithWarning
                | contracts.PublishedFromExistingBytes
                | contracts.PublishedFromExistingBytesWithWarning
            )
            if warning is None:
                outcome = (
                    contracts.Published(
                        _SCHEMA, *publication, True, "committed", "do-not-retry", "published", None, new_surfaces
                    )
                    if result.artifact_created
                    else contracts.PublishedFromExistingBytes(
                        _SCHEMA, *publication, True, "committed", "do-not-retry", "published", None, existing_surfaces
                    )
                )
            else:
                warning_value = contracts.ViewWarning(warning.message, warning.repair)
                outcome = (
                    contracts.PublishedWithWarning(
                        _SCHEMA,
                        *publication,
                        True,
                        "committed",
                        "do-not-retry",
                        "published-with-warning",
                        warning_value,
                        new_surfaces,
                    )
                    if result.artifact_created
                    else contracts.PublishedFromExistingBytesWithWarning(
                        _SCHEMA,
                        *publication,
                        True,
                        "committed",
                        "do-not-retry",
                        "published-with-warning",
                        warning_value,
                        existing_surfaces,
                    )
                )
            return execution.TypedOperationResult(outcome, outcome.status, result.note.selector)
        case _ as unreachable:
            assert_never(unreachable)


def _read(
    store: storage.SQLiteDesignNotes, durable: file_io.DurableRoots, checkout: Path, request: contracts.Read
) -> execution.TypedOperationResult[contracts.Result]:
    selection = store.read(request.item_id, None if request.note_revision is msgspec.UNSET else request.note_revision)
    if isinstance(selection, storage.MissingItem):
        return _missing_item(selection)
    selected, pin = selection.note, selection.current_pin
    if selected is None:
        return _rejected(
            "note-not-found",
            f"Item '{request.item_id}' has no selected design note.",
            "Use design-note history to select an accepted revision, or publish a note for the current definition.",
            pin,
        )
    try:
        content = ArtifactRepository(durable).read(selected.reference)
    except ArtifactPurgedError as error:
        return _rejected("artifact-purged", str(error), "Use design-note history for its accepted metadata.", pin)
    note = design_notes.verify_note(selected.link, selected.reference, content)
    if pin is None:
        return _rejected(
            "stored-note-invalid",
            f"Item '{request.item_id}' has a design-note link without a current definition.",
            "Report the exact ledger and note reference. Preserve the accepted bytes.",
            None,
        )
    freshness: contracts.Freshness
    if pin != note.definition_pin:
        freshness = contracts.DefinitionChanged(pin)
    else:
        target = "HEAD" if request.local_ref is msgspec.UNSET else request.local_ref
        try:
            observation = root.observe_design_anchors(
                checkout, note.observed_base_revision, target, tuple(anchor.path for anchor in note.code_anchors)
            )
        except (RootError, OSError) as error:
            return _rejected("git-observation-unavailable", str(error), "Check the local checkout and named ref.", pin)
        match observation:
            case root.DesignAnchorTargetUnresolved():
                return _rejected(
                    "local-ref-unresolved",
                    f"'{observation.target}' does not name a local commit in '{checkout}'.",
                    "Select HEAD or an available local ref and repeat the read.",
                    pin,
                )
            case root.DesignAnchorBaseUnreachable():
                freshness = contracts.BaseUnreachable(observation.target_revision, note.observed_base_revision)
            case root.DesignAnchorComparison():
                paths = observation.drifted_paths
                freshness = (
                    contracts.CodeMoved(observation.target_revision, paths, observation.commit_distance)
                    if paths
                    else contracts.Fresh(observation.target_revision, observation.commit_distance)
                )
            case _ as unreachable:
                assert_never(unreachable)
    return execution.TypedOperationResult(
        contracts.ReadResult(
            schema=_SCHEMA,
            status="read",
            metadata=design_notes.metadata(selected.link, selected.reference),
            note=note,
            freshness=freshness,
            state_changed=False,
            effect="unchanged",
            changed_surfaces=(),
            retry="safe-to-repeat",
        ),
        "read",
        None,
    )


def _history(
    store: storage.SQLiteDesignNotes, request: contracts.History
) -> execution.TypedOperationResult[contracts.Result]:
    selection = store.history(
        request.item_id,
        request.limit + 1,
        None if request.before_revision is msgspec.UNSET else request.before_revision,
    )
    if isinstance(selection, storage.MissingItem):
        return _missing_item(selection)
    result = selection[: request.limit]
    return execution.TypedOperationResult(
        contracts.HistoryResult(
            schema=_SCHEMA,
            status="history",
            notes=result,
            next_before_revision=result[-1].note_revision if len(selection) > request.limit else None,
            state_changed=False,
            effect="unchanged",
            changed_surfaces=(),
            retry="safe-to-repeat",
        ),
        "history",
        None,
    )


def _publish_file(
    store: storage.SQLiteDesignNotes, durable: file_io.DurableRoots, request: contracts.PublishFile
) -> execution.TypedOperationResult[contracts.Result]:
    content = file_io.read_verified_input(Path(request.note_path), request.note_sha256)
    if isinstance(content, file_io.SelectedInputFailure):
        return _rejected(
            "input-file-unreadable" if content.code == "INPUT_FILE_UNREADABLE" else "input-file-digest-mismatch",
            content.message,
            "Read the exact selected file and use its raw SHA-256 before retrying.",
            None,
        )
    try:
        note = msgspec.json.decode(content, type=design_notes.DesignNote, strict=True)
    except (msgspec.DecodeError, ValueError) as error:
        return _rejected("input-invalid", str(error), "Supply a complete pinboard-design-note/v1 record.", None)
    return _publish(store, durable, request, note)


def operate(
    arguments: Mapping[str, JsonValue], token: execution.CancellationToken
) -> execution.TypedOperationResult[contracts.Result]:
    envelope = input_diagnostics.decode_request_envelope(arguments, contracts.Envelope, DESIGN_NOTE_TOOL)
    if isinstance(envelope, input_diagnostics.InputDecodeFailure):
        return _rejected(
            "input-invalid",
            envelope.message,
            "Correct the request against the tool's strict schema.",
            None,
        )
    request = envelope.request
    token.checkpoint()
    try:
        checkout, durable = common.resolve_mcp_roots(request.project_root, request.work_root)
    except (RootError, OSError, ValueError) as error:
        return _rejected("root-invalid", str(error), "Supply the exact Git checkout and initialized work root.", None)
    store = storage.SQLiteDesignNotes(durable.database_path)
    try:
        match request:
            case contracts.Publish():
                return _publish(store, durable, request, request.note)
            case contracts.PublishFile():
                return _publish_file(store, durable, request)
            case contracts.Read():
                return _read(store, durable, checkout, request)
            case contracts.History():
                return _history(store, request)
            case _ as unreachable:
                assert_never(unreachable)
    except SQLiteSchemaError, SQLiteReadOnlyError, SQLiteWalRecoveryRequired:
        raise
    except (StorageError, ArtifactError, ValueError) as error:
        return _rejected(
            "stored-note-invalid",
            str(error),
            "Report the exact database or accepted artifact at the selected work root. Preserve the accepted bytes.",
            None,
        )


DESIGN_NOTE: execution.ToolContract[contracts.Envelope, contracts.Result] = execution.ToolContract(
    DESIGN_NOTE_TOOL,
    "Publish, read or list versioned advisory item design notes. Put all fields inside request. "
    "Publish-file verifies note_path against note_sha256 before decoding. "
    "Read compares anchored paths in local committed Git against HEAD or local_ref. "
    "Before publishing or refreshing, verify each item obligation end-to-end at its owning boundary "
    "for start-blocking contradictions or missing prerequisites.",
    contracts.Envelope,
    contracts.Result,
    operate,
    None,
)
