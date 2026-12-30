#!/usr/bin/env python3
"""Render a self-contained edge-case showcase board using Pinboard's production renderers.

All items, initiatives, and history are invented (modelled on the scale and shape of a real
~25-item board). No real Bitwig project data is read or committed.

Usage:
    uv run --locked python scripts/render-showcase-board.py <output-dir>
"""

import argparse
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pinboard.adapters.files import views as views_module
from pinboard.adapters.sqlite.database import APPLICATION, SCHEMA_VERSION
from pinboard.application import (
    decision_batches,
    queries,
    query_models,
    roadmap,
    stored_state,
    work_brief_models,
)
from pinboard.domain import authority_models, history, initiatives, work_models
from pinboard.domain.identifiers import (
    ArtifactRefId,
    AttemptId,
    HistoryId,
    HostId,
    LeaseId,
    TaskId,
    WorkItemId,
)

BASE_TIME = datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC)


def _definition(
    item_id: str,
    title: str,
    dependencies: tuple[work_models.Dependency, ...] = (),
    checkpoints: tuple[work_models.CheckpointId, ...] = (),
) -> stored_state.ItemDefinitionRevision:
    definition = work_models.WorkItemDefinition(
        title=title,
        objective=f"Deliver {title.lower()} through the production workflow.",
        hypothesis="Demonstrates a concrete board edge case for human visual review.",
        evidence=("Invented showcase fixture for visual inspection in light and dark mode.",),
        scope=(f"Implement and verify {item_id}.",),
        non_scope=("Unrelated subsystems outside this showcase item.",),
        acceptance_criteria=(f"{item_id} renders cleanly on board.html and board.md.",),
        dependencies=dependencies,
        effect=f"{title} is available to users.",
        unlock=f"Unlocks downstream showcase items depending on {item_id}.",
        checkout_policy=work_models.CheckoutPolicy.ISOLATED,
        obligations=(
            work_models.WorkObligation(
                work_models.ObligationId("primary"),
                f"Deliver {item_id} cleanly.",
                work_models.ObligationDeferralPolicy.FORBIDDEN,
            ),
        ),
        checkpoints=checkpoints,
        route_facts=work_models.RouteFacts(
            work_models.SizeClass.STANDARD,
            work_models.ArchitectureImpact.NONE,
            work_models.ExternalEffects.NONE,
            bool(checkpoints),
        ),
    )
    digest = history.work_item_definition_digest(definition)
    assert isinstance(digest, str)
    return stored_state.ItemDefinitionRevision(
        WorkItemId(item_id),
        1,
        digest,
        definition,
        "Original showcase scope.",
        TaskId("showcase-author"),
        None,
        digest,
        1,
        BASE_TIME - timedelta(days=5),
    )


def build_showcase_state() -> tuple[  # noqa: PLR0915 - self-contained showcase fixture covering all edge cases
    stored_state.StoredWorkState,
    dict[str, query_models.BoardAttemptProgress],
    datetime,
]:
    """Construct an invented StoredWorkState covering every edge case required by the accepted scope."""

    now = BASE_TIME
    items: list[stored_state.StoredWorkItem] = []
    definitions: list[stored_state.ItemDefinitionRevision] = []
    dependencies: list[stored_state.ItemDependency] = []
    unblockers: list[stored_state.StoredUnblocker] = []
    attempts: list[stored_state.StoredAttempt] = []
    prep_leases: list[stored_state.StoredPreparationLease] = []
    prep_generations: list[stored_state.PreparationLeaseGeneration] = []
    checkpoint_acceptances: list[stored_state.CheckpointAcceptance] = []
    planned_replacements: list[stored_state.StoredPlannedReplacement] = []
    pos_counter = 0

    def add_item(
        item_id: str,
        title: str,
        state: stored_state.StoredWorkItemState,
        deps: tuple[work_models.Dependency, ...] = (),
        *,
        days_ago: int = 1,
        unblocker: work_models.Unblocker | None = None,
        checkpoints: tuple[work_models.CheckpointId, ...] = (),
    ) -> None:
        nonlocal pos_counter
        is_live = state not in {
            stored_state.StoredWorkItemState.DONE,
            stored_state.StoredWorkItemState.DROPPED,
            stored_state.StoredWorkItemState.SUPERSEDED,
        }
        qpos: int | None = None
        if is_live:
            pos_counter += 1
            qpos = pos_counter
        updated = now - timedelta(days=days_ago)
        items.append(
            stored_state.StoredWorkItem(
                WorkItemId(item_id),
                state,
                None,
                "showcase",
                f"Review {item_id} layout." if is_live else None,
                "Invented showcase entry." if is_live else None,
                "Delivered in showcase." if state == stored_state.StoredWorkItemState.DONE else None,
                10,
                updated - timedelta(days=2),
                updated,
                qpos,
            )
        )
        definitions.append(_definition(item_id, title, deps, checkpoints))
        for idx, dep in enumerate(deps):
            if isinstance(dep, work_models.CheckpointDependency):
                dependencies.append(
                    stored_state.ItemDependency(WorkItemId(item_id), dep.item_id, idx, checkpoint_id=dep.checkpoint_id)
                )
            else:
                dependencies.append(stored_state.ItemDependency(WorkItemId(item_id), dep, idx, checkpoint_id=None))
        if unblocker is not None:
            unblockers.append(stored_state.StoredUnblocker(WorkItemId(item_id), unblocker))

    # --- Terminal items (for initiative totals, finished prereqs, cancelled/superseded cases) ---
    add_item(
        "engine-bootstrap",
        "Bootstrap core audio transport and clock sync",
        stored_state.StoredWorkItemState.DONE,
        days_ago=14,
    )
    add_item(
        "midi-clock-bridge",
        "Bridge external MIDI clock events into transport",
        stored_state.StoredWorkItemState.DONE,
        days_ago=11,
    )
    add_item(
        "legacy-osc-probe",
        "Legacy OSC probe prototype (cancelled after protocol change)",
        stored_state.StoredWorkItemState.DROPPED,
        days_ago=10,
    )
    add_item(
        "old-panel-layout",
        "Initial single-pane panel layout (superseded by workspace campaign)",
        stored_state.StoredWorkItemState.SUPERSEDED,
        days_ago=9,
    )
    add_item(
        "theme-tokens-v1",
        "Publish baseline light and dark surface tokens",
        stored_state.StoredWorkItemState.DONE,
        days_ago=8,
    )
    add_item(
        "accessibility-audit-v1",
        "Baseline keyboard focus ring audit",
        stored_state.StoredWorkItemState.DONE,
        days_ago=7,
    )

    # --- In progress: active (with checkpoint accepted + deep chain root), in review, being prepared ---
    add_item(
        "transport-campaign",
        "Transport campaign: live tempo sync, cue jumping, and bar-grid quantize",
        stored_state.StoredWorkItemState.ACTIVE,
        days_ago=0,
        checkpoints=(work_models.CheckpointId("cp-tempo"), work_models.CheckpointId("cp-cues")),
    )
    add_item(
        "mixer-metering-bridge",
        "Stream per-track peak and RMS meter snapshots to the companion panel",
        stored_state.StoredWorkItemState.REVIEW,
        (WorkItemId("engine-bootstrap"),),
        days_ago=0,
    )
    add_item(
        "preset-browser-indexing",
        "Index factory and user preset tags for instant local filtering",
        stored_state.StoredWorkItemState.READY,
        (WorkItemId("engine-bootstrap"),),
        days_ago=1,
    )

    # --- Can start now: accepted checkpoint prereq, multi-initiative, unassigned, off-roadmap, long id/title, flat ---
    add_item(
        "tempo-tap-widget",
        "Add tap-tempo button once transport tempo checkpoint is accepted",
        stored_state.StoredWorkItemState.READY,
        (work_models.CheckpointDependency(WorkItemId("transport-campaign"), work_models.CheckpointId("cp-tempo")),),
        days_ago=2,
    )
    add_item(
        "shared-shortcut-registry",
        "Unified keyboard shortcut registry shared across navigation and editing workflows",
        stored_state.StoredWorkItemState.READY,
        (WorkItemId("theme-tokens-v1"),),
        days_ago=2,
    )
    add_item(
        "off-roadmap-sdk-upgrade",
        "Upgrade local plugin SDK toolchain to patch build warnings",
        stored_state.StoredWorkItemState.READY,
        days_ago=3,
    )
    add_item(
        "unassigned-crash-diagnostics",
        "Collect crash dump summary when background helper exits unexpectedly",
        stored_state.StoredWorkItemState.READY,
        days_ago=4,
    )
    add_item(
        "extremely-long-identifier-for-testing-table-of-contents-wrapping-and-horizontal-overflow-behavior",
        "Verify that a very long work item title with detailed technical phrasing, nested punctuation, and multiple clauses wraps cleanly without pushing the right-hand initiative tags or change timestamp off screen",
        stored_state.StoredWorkItemState.READY,
        days_ago=1,
    )
    add_item(
        "standalone-telemetry-opt-in",
        "Local-only performance timing log toggle (nothing waits on this)",
        stored_state.StoredWorkItemState.READY,
        days_ago=5,
    )

    # --- Waiting on other work: deep chain + implied dependency + multi-prereq + unaccepted checkpoint + off-roadmap prereq ---
    add_item(
        "cue-marker-navigation",
        "Jump between cue markers using keyboard shortcuts",
        stored_state.StoredWorkItemState.READY,
        (work_models.CheckpointDependency(WorkItemId("transport-campaign"), work_models.CheckpointId("cp-cues")),),
        days_ago=1,
    )
    # Deep chain + implied edge: cue-marker-timeline waits on transport-campaign AND cue-marker-navigation
    add_item(
        "cue-marker-timeline",
        "Show cue marker timeline strip with live playhead tracking",
        stored_state.StoredWorkItemState.READY,
        (WorkItemId("transport-campaign"), WorkItemId("cue-marker-navigation")),
        days_ago=1,
    )
    add_item(
        "arranger-loop-presets",
        "Save and recall loop ranges anchored to cue markers",
        stored_state.StoredWorkItemState.READY,
        (WorkItemId("cue-marker-timeline"),),
        days_ago=2,
    )
    add_item(
        "live-set-scene-launcher",
        "Launch full scenes synchronized with saved loop presets",
        stored_state.StoredWorkItemState.READY,
        (WorkItemId("arranger-loop-presets"),),
        days_ago=2,
    )
    # Multi-prerequisite (independent branches): waits on cue-marker-timeline AND shared-shortcut-registry
    add_item(
        "command-palette-jump",
        "Command palette quick-jump combining cue timeline and shared shortcuts",
        stored_state.StoredWorkItemState.READY,
        (WorkItemId("cue-marker-timeline"), WorkItemId("shared-shortcut-registry")),
        days_ago=1,
    )
    # Mixed finished (engine-bootstrap) and unfinished (mixer-metering-bridge, tempo-tap-widget, hold-decision-item) prereqs
    add_item(
        "studio-hud-overlay",
        "Compact studio HUD combining live meters, tap tempo, and hold status",
        stored_state.StoredWorkItemState.READY,
        (
            WorkItemId("engine-bootstrap"),
            WorkItemId("mixer-metering-bridge"),
            WorkItemId("tempo-tap-widget"),
            WorkItemId("hold-decision-item"),
        ),
        days_ago=1,
    )
    # Waiting only on an unfinished off-roadmap prerequisite (must NOT be in Can start now)
    add_item(
        "plugin-build-verification",
        "Verify clean plugin build after off-roadmap SDK toolchain upgrade",
        stored_state.StoredWorkItemState.READY,
        (WorkItemId("off-roadmap-sdk-upgrade"),),
        days_ago=2,
    )

    # --- On hold: all 3 hold kinds (items, human-decision, outside-condition) ---
    add_item(
        "hold-items-finished",
        "Resume post-bootstrap verification once explicitly resumed",
        stored_state.StoredWorkItemState.PAUSED,
        (WorkItemId("engine-bootstrap"),),
        days_ago=2,
        unblocker=work_models.WaitingForItemsToFinish((WorkItemId("engine-bootstrap"),)),
    )
    add_item(
        "hold-decision-item",
        "Choose default meter ballistics curve for companion panel",
        stored_state.StoredWorkItemState.PAUSED,
        days_ago=1,
        unblocker=work_models.WaitingForHumanDecision("Should peak hold default to 1.5s or infinite hold?"),
    )
    add_item(
        "hold-outside-condition",
        "Enable hardware controller LED feedback on firmware 2.4",
        stored_state.StoredWorkItemState.BLOCKED,
        days_ago=3,
        unblocker=work_models.WaitingForOutsideCondition(
            "Vendor releases controller firmware 2.4 with sysex LED support."
        ),
    )

    # --- Cannot proceed: direct cancelled, transitive cancelled, missing, cycle, unresolved replacement ---
    add_item(
        "cannot-direct-cancelled",
        "Map legacy OSC probe channels into mixer view",
        stored_state.StoredWorkItemState.READY,
        (WorkItemId("legacy-osc-probe"),),
        days_ago=4,
    )
    add_item(
        "cannot-transitive-cancelled",
        "Export OSC channel presets to JSON",
        stored_state.StoredWorkItemState.READY,
        (WorkItemId("cannot-direct-cancelled"),),
        days_ago=4,
    )
    add_item(
        "cannot-missing-prereq",
        "Attach archived spectral analyzer module",
        stored_state.StoredWorkItemState.READY,
        days_ago=5,
    )
    add_item(
        "cannot-cycle-a",
        "Auto-layout dock panel sizing (cycle member A)",
        stored_state.StoredWorkItemState.READY,
        (WorkItemId("cannot-cycle-b"),),
        days_ago=5,
    )
    add_item(
        "cannot-cycle-b",
        "Dock panel persisted geometry (cycle member B)",
        stored_state.StoredWorkItemState.READY,
        (WorkItemId("cannot-cycle-a"),),
        days_ago=5,
    )
    add_item(
        "cannot-unresolved-replacement",
        "Legacy preset importer awaiting replacement disposition",
        stored_state.StoredWorkItemState.READY,
        days_ago=3,
    )

    # --- Attempts, preparation lease, checkpoint acceptance, planned replacement ---
    attempts.append(
        stored_state.StoredAttempt(
            AttemptId("att-transport-1"),
            WorkItemId("transport-campaign"),
            work_models.AttemptState.ACTIVE,
            "transport-campaign",
            "0" * 40,
            "showcase",
            ArtifactRefId(1),
            None,
            None,
            None,
            1,
            definitions[6].digest,
            12,
            now - timedelta(days=2),
            now,
        )
    )
    attempts.append(
        stored_state.StoredAttempt(
            AttemptId("att-metering-1"),
            WorkItemId("mixer-metering-bridge"),
            work_models.AttemptState.REVIEW,
            "mixer-metering-bridge",
            "0" * 40,
            "showcase",
            ArtifactRefId(2),
            None,
            "1" * 40,
            now - timedelta(hours=2),
            1,
            definitions[7].digest,
            13,
            now - timedelta(days=1),
            now,
        )
    )
    attempts.append(
        stored_state.StoredAttempt(
            AttemptId("att-hold-decision-1"),
            WorkItemId("hold-decision-item"),
            work_models.AttemptState.PAUSED,
            "hold-decision-item",
            "0" * 40,
            "showcase",
            ArtifactRefId(3),
            None,
            None,
            None,
            1,
            definitions[23].digest,
            14,
            now - timedelta(days=1),
            now,
        )
    )
    prep_generations.append(
        stored_state.PreparationLeaseGeneration(
            WorkItemId("preset-browser-indexing"),
            1,
            LeaseId("lease-prep-1"),
            TaskId("prep-agent-1"),
            HostId("Mac"),
        )
    )
    prep_leases.append(
        stored_state.StoredPreparationLease(
            WorkItemId("preset-browser-indexing"),
            1,
            1,
            definitions[8].digest,
            now - timedelta(minutes=10),
            now + timedelta(minutes=20),
            authority_models.PreparationLeaseStatus.ACTIVE,
        )
    )
    checkpoint_acceptances.append(
        stored_state.CheckpointAcceptance(
            HistoryId(101),
            WorkItemId("transport-campaign"),
            work_models.CheckpointId("cp-tempo"),
        )
    )
    planned_replacements.append(
        stored_state.StoredPlannedReplacement(
            WorkItemId("cannot-unresolved-replacement"),
            1,
            WorkItemId("preset-browser-indexing"),
            "Keeping the legacy importer duplicates preset indexing maintenance.",
            work_models.PlannedReplacementStatus.CURRENT,
            TaskId("showcase"),
            now - timedelta(days=1),
            11,
        )
    )

    # --- Initiatives: fully delivered (assessed met), mixed (delivered/cancelled/superseded/live, assessed partially-met), not started (unassessed) ---
    prov1 = initiatives.Provenance(
        initiatives.HumanReason("Alex", now.date() - timedelta(days=14), "Establish showcase initiative"),
        TaskId("showcase"),
        HostId("Mac"),
        now - timedelta(days=14),
        1,
    )
    prov2 = initiatives.Provenance(
        initiatives.HumanReason("Alex", now.date() - timedelta(days=3), "Refine initiative scope"),
        TaskId("showcase"),
        HostId("Mac"),
        now - timedelta(days=3),
        5,
    )
    init_foundations = initiatives.InitiativeId("foundations")
    init_companion = initiatives.InitiativeId("desktop-companion")
    init_shortcuts = initiatives.InitiativeId("keyboard-workflow")
    init_future = initiatives.InitiativeId("spatial-audio")

    initiatives_tuple = (
        initiatives.Initiative(
            init_foundations,
            4,
            (
                initiatives.Revision(
                    init_foundations,
                    1,
                    1,
                    initiatives.Definition(
                        "Foundations & accessibility",
                        "Deliver baseline transport, tokens, and keyboard focus checks.",
                        "Every companion feature depends on predictable transport and contrast tokens.",
                        "All three foundation items complete and verified.",
                        ("docs/foundations.md",),
                    ),
                    prov1,
                ),
            ),
            (
                initiatives.Membership(init_foundations, WorkItemId("engine-bootstrap"), 1, prov1, None),
                initiatives.Membership(init_foundations, WorkItemId("theme-tokens-v1"), 1, prov1, None),
                initiatives.Membership(init_foundations, WorkItemId("accessibility-audit-v1"), 1, prov1, None),
            ),
            (),
            (
                initiatives.Assessment(
                    init_foundations,
                    1,
                    "Deliver baseline transport, tokens, and keyboard focus checks.",
                    "All three foundation items complete and verified.",
                    initiatives.Judgment.MET,
                    ("https://example.invalid/foundations-signoff",),
                    prov2,
                ),
            ),
        ),
        initiatives.Initiative(
            init_companion,
            6,
            (
                initiatives.Revision(
                    init_companion,
                    1,
                    1,
                    initiatives.Definition(
                        "Desktop companion",
                        "Operate transport, metering, and cue navigation from one desktop panel.",
                        "Avoid switching windows during arrangement and mixing.",
                        "Live transport, metering, and cue navigation work end-to-end.",
                        ("docs/companion-design.md",),
                    ),
                    prov1,
                ),
                initiatives.Revision(
                    init_companion,
                    2,
                    1,
                    initiatives.Definition(
                        "Desktop companion",
                        "Operate transport, metering, and cue navigation from one desktop panel.",
                        "Updated rationale: include studio HUD and command palette integration.",
                        "Live transport, metering, and cue navigation work end-to-end.",
                        ("docs/companion-design.md", "docs/hud-notes.md"),
                    ),
                    prov2,
                ),
            ),
            (
                initiatives.Membership(init_companion, WorkItemId("midi-clock-bridge"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("legacy-osc-probe"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("old-panel-layout"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("transport-campaign"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("mixer-metering-bridge"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("preset-browser-indexing"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("tempo-tap-widget"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("shared-shortcut-registry"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("cue-marker-navigation"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("cue-marker-timeline"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("arranger-loop-presets"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("live-set-scene-launcher"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("command-palette-jump"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("studio-hud-overlay"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("hold-decision-item"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("cannot-direct-cancelled"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("cannot-transitive-cancelled"), 1, prov1, None),
                initiatives.Membership(init_companion, WorkItemId("cannot-unresolved-replacement"), 1, prov1, None),
            ),
            (
                initiatives.Decision(
                    init_companion,
                    "Retire legacy OSC probe in favor of direct companion protocol.",
                    ("docs/companion-design.md",),
                    prov2,
                ),
            ),
            (
                initiatives.Assessment(
                    init_companion,
                    1,
                    "Operate transport, metering, and cue navigation from one desktop panel.",
                    "Live transport, metering, and cue navigation work end-to-end.",
                    initiatives.Judgment.NOT_MET,
                    (),
                    prov2,
                ),
            ),
        ),
        initiatives.Initiative(
            init_shortcuts,
            3,
            (
                initiatives.Revision(
                    init_shortcuts,
                    1,
                    1,
                    initiatives.Definition(
                        "Keyboard workflow",
                        "Make every navigation and jump action reachable without a mouse.",
                        "Fast keyboard recall cuts friction during editing.",
                        "Zero mouse-only navigation steps in daily editing.",
                        (),
                    ),
                    prov1,
                ),
            ),
            (
                initiatives.Membership(init_shortcuts, WorkItemId("shared-shortcut-registry"), 1, prov1, None),
                initiatives.Membership(init_shortcuts, WorkItemId("command-palette-jump"), 1, prov1, None),
                initiatives.Membership(
                    init_shortcuts,
                    WorkItemId(
                        "extremely-long-identifier-for-testing-table-of-contents-wrapping-and-horizontal-overflow-behavior"
                    ),
                    1,
                    prov1,
                    None,
                ),
            ),
            (),
            (),
        ),
        initiatives.Initiative(
            init_future,
            2,
            (
                initiatives.Revision(
                    init_future,
                    1,
                    1,
                    initiatives.Definition(
                        "Spatial audio",
                        "Support surround panning and binaural monitoring.",
                        "Not started yet; waits on firmware and core layout stabilization.",
                        "User can pan tracks in 3D space with binaural folddown.",
                        (),
                    ),
                    prov1,
                ),
            ),
            (
                initiatives.Membership(init_future, WorkItemId("hold-outside-condition"), 1, prov1, None),
                initiatives.Membership(init_future, WorkItemId("cannot-missing-prereq"), 1, prov1, None),
                initiatives.Membership(init_future, WorkItemId("cannot-cycle-a"), 1, prov1, None),
                initiatives.Membership(init_future, WorkItemId("cannot-cycle-b"), 1, prov1, None),
            ),
            (),
            (),
        ),
    )

    off_roadmap_episodes = (initiatives.OffRoadmapEpisode(WorkItemId("off-roadmap-sdk-upgrade"), 1, prov1, None),)

    # Latest decision batch on hold-decision-item
    batch = decision_batches.DecisionBatchView(
        HistoryId(201),
        now - timedelta(hours=6),
        TaskId("worker-1"),
        HostId("Mac"),
        "Need human choice on meter ballistics default before finishing the companion meter widget.",
        decision_batches.DecisionViews(
            (
                decision_batches.CurrentDecisionView(
                    "meter-peak-hold",
                    "Which default peak-hold duration should the companion meter panel use?",
                    ("1.5 seconds (Recommended)", "Infinite hold until clicked"),
                    "1.5 seconds (Recommended)",
                    "Unblocks hold-decision-item and studio-hud-overlay.",
                    "Deferring leaves peak hold unconfigured.",
                    work_models.PauseStopKind.PRODUCT_TRADEOFF,
                    ("Brief Contract 1", "Meter display spec, peak hold"),
                ),
            ),
        ),
        None,
    )
    attempt_progress: dict[str, query_models.BoardAttemptProgress] = {
        "transport-campaign": query_models.BoardAttemptProgress(
            query_models.BoardCheckpoint(
                "cp-cues",
                "Implement cue jumping and bar-grid quantize",
                2,
                now - timedelta(hours=4),
                query_models.RecordedRemainingWork("Follow up with cue marker timeline once cp-cues lands."),
            ),
            query_models.CheckpointAcceptedCondition(
                now - timedelta(hours=5), "cp-tempo", "Tempo sync verified against live clock."
            ),
            (
                query_models.BoardMilestone(
                    HistoryId(101),
                    now - timedelta(hours=5),
                    "cp-tempo",
                    "Tempo sync verified against live clock.",
                ),
            ),
            None,
        ),
        "mixer-metering-bridge": query_models.BoardAttemptProgress(
            query_models.BoardCheckpoint(
                "delivery",
                "Deliver per-track meter streaming",
                1,
                now - timedelta(hours=10),
                work_brief_models.FinalHumanStepsDisposition(
                    (
                        work_brief_models.FinalHumanStep(
                            "human-visual-check",
                            "Confirm meter refresh rate feels smooth in light and dark themes.",
                        ),
                    )
                ),
            ),
            query_models.ReviewedReadyCondition(now - timedelta(hours=2), now - timedelta(hours=1)),
            (),
            None,
        ),
        "hold-decision-item": query_models.BoardAttemptProgress(
            query_models.BoardCheckpoint(
                "delivery",
                "Configure default meter ballistics",
                1,
                now - timedelta(days=1),
                query_models.FinalCheckpoint(),
            ),
            query_models.PausedCondition(now - timedelta(hours=6), "Waiting on peak-hold default choice."),
            (),
            batch,
        ),
    }

    state = stored_state.StoredWorkState(
        lifecycle=stored_state.LifecycleRecords(
            project=stored_state.ProjectRecord(APPLICATION, SCHEMA_VERSION, 42, 1, now - timedelta(days=14), now),
            decision_batch_references=(),
            checkpoint_acceptances=tuple(checkpoint_acceptances),
            unblockers=tuple(unblockers),
            amendments=(),
            released_holds=(),
            brief_derivations=(),
            brief_review_bindings=(),
            work_items=tuple(items),
            dependencies=tuple(dependencies),
            attempts=tuple(attempts),
            definition_revisions=tuple(definitions),
        ),
        proposals=stored_state.ProposalRecords((), ()),
        replacements=stored_state.ReplacementRecords(
            planned_replacements=tuple(planned_replacements),
            dispositions=(),
        ),
        artifact_references=(),
        authority=stored_state.AuthorityRecords(
            attempt_leases=(),
            preparation_generations=tuple(prep_generations),
            preparation_leases=tuple(prep_leases),
        ),
        transition_receipts=(),
        initiatives=initiatives_tuple,
        off_roadmap_episodes=off_roadmap_episodes,
        design_notes=(),
    )
    return state, attempt_progress, now


def render_showcase(output_dir: Path) -> dict[str, Path]:
    """Render production views for the showcase state into ``output_dir``."""

    state, attempt_progress, now = build_showcase_state()
    def_histories = tuple(
        query_models.BoardDefinitionHistory(d.item_id, (d,)) for d in state.lifecycle.definition_revisions
    )
    empty_history = query_models.BoardHistoryFacts((), def_histories)
    expected = views_module.derive_expected_view_bytes(state, {}, empty_history, now=now)
    assert not expected.damaged, expected.damaged
    base_board = queries.project_board_portfolio(state, empty_history, now)
    enriched_board = query_models.BoardPortfolio(
        tuple(
            replace(item, attempt=attempt_progress[item.overview.item_id])
            if item.overview.item_id in attempt_progress
            else item
            for item in base_board.items
        )
    )
    base_projection = roadmap.from_state(state, now)
    facts_with_missing = replace(
        base_projection.facts,
        items=tuple(
            replace(item, dependencies=(WorkItemId("removed-spectral-core"),))
            if item.item_id == WorkItemId("cannot-missing-prereq")
            else item
            for item in base_projection.facts.items
        ),
    )
    projection = roadmap.project(facts_with_missing)
    rendered = dict(expected.views)
    rendered[views_module.BOARD_MARKDOWN] = views_module._render_board_markdown(enriched_board, projection)
    rendered[views_module.BOARD_HTML] = views_module._render_board_html(enriched_board, projection)
    written: dict[str, Path] = {}
    for selector, content in rendered.items():
        target = output_dir / selector
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        written[selector] = target
    return written


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Render Pinboard's production edge-case showcase board.")
    parser.add_argument(
        "output_dir",
        type=Path,
        help="Directory where board.html, board.md, map.html, and item views are written.",
    )
    args = parser.parse_args(argv)
    written = render_showcase(args.output_dir.resolve())
    print(f"Rendered {len(written)} production views into {args.output_dir.resolve()}")
    for name in ("board.html", "board.md", "map.html"):
        if name in written:
            print(f"  {written[name]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
