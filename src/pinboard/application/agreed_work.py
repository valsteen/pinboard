"""Compare the agreed work of two briefs while their base-dependent text is free to change."""

from typing import assert_never

from pinboard.application import work_brief_models


def changed_agreed_work(
    reviewed: work_brief_models.AcceptedBrief, replacement: work_brief_models.AcceptedBrief
) -> tuple[str, ...]:
    """Name each agreed-work field a replacement brief changes; a different kind or boundary is different work.

    The stated outcome is agreed work: it says what is delivered and does not depend on the base. Titles, scope
    statements, contracts, verification, reviewed authorities and similar text may follow the new base.
    """

    match reviewed, replacement:
        case work_brief_models.WorkBrief(), work_brief_models.WorkBrief():
            return (
                *_changed_identity(reviewed, replacement),
                *_changed(
                    ("exclusions", reviewed.exclusions == replacement.exclusions),
                    (
                        "obligation_correspondence",
                        reviewed.obligation_correspondence == replacement.obligation_correspondence,
                    ),
                ),
                *_changed_checkpoint(reviewed.checkpoint, replacement.checkpoint),
            )
        case work_brief_models.SmallWorkBrief(), work_brief_models.SmallWorkBrief():
            return (
                *_changed_identity(reviewed, replacement),
                *_changed(
                    ("exclusions", reviewed.exclusions == replacement.exclusions),
                    (
                        "scope.obligations",
                        frozenset(work_brief_models.small_brief_obligation_ids(reviewed))
                        == frozenset(work_brief_models.small_brief_obligation_ids(replacement)),
                    ),
                ),
            )
        case (
            (work_brief_models.WorkBrief(), work_brief_models.SmallWorkBrief())
            | (work_brief_models.SmallWorkBrief(), work_brief_models.WorkBrief())
            | (work_brief_models.CompatibilityWorkBriefV4(), _)
            | (work_brief_models.CompatibilityWorkBriefV5(), _)
            | (_, work_brief_models.CompatibilityWorkBriefV4())
            | (_, work_brief_models.CompatibilityWorkBriefV5())
        ):
            return ("brief kind",)
        case _ as unreachable:
            assert_never(unreachable)


def _changed_identity(
    reviewed: work_brief_models.CurrentBrief, replacement: work_brief_models.CurrentBrief
) -> tuple[str, ...]:
    return _changed(
        ("item_id", reviewed.item_id == replacement.item_id),
        ("attempt_id", reviewed.attempt_id == replacement.attempt_id),
        ("accepted_scope", reviewed.accepted_scope == replacement.accepted_scope),
        ("outcome", reviewed.outcome == replacement.outcome),
    )


def _changed_checkpoint(
    reviewed: work_brief_models.WorkBriefCheckpoint, replacement: work_brief_models.WorkBriefCheckpoint
) -> tuple[str, ...]:
    return _changed(
        ("checkpoint.boundary", type(reviewed) is type(replacement)),
        ("checkpoint.checkpoint_id", reviewed.checkpoint_id == replacement.checkpoint_id),
        ("checkpoint.outcome_description", reviewed.outcome_description == replacement.outcome_description),
        ("checkpoint.acceptance_criteria", reviewed.acceptance_criteria == replacement.acceptance_criteria),
        ("checkpoint.deferrals", reviewed.deferrals == replacement.deferrals),
        ("checkpoint.disposition", reviewed.disposition == replacement.disposition),
    )


def _changed(*fields: tuple[str, bool]) -> tuple[str, ...]:
    return tuple(name for name, unchanged in fields if not unchanged)
