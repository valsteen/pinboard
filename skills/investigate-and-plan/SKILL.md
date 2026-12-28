---
name: investigate-and-plan
description: Guide a read-only, evidence-led investigation and planning pass, whether warming up a Pinboard item or creating/refreshing its advisory DesignNote to catch start-blocking gaps before implementation, auditing codebase, session, UX, bug, or architectural clues to produce a handover or follow-up plan, or running a diffuse, non-code, or continuing multi-session inquiry. Do not use for trivial one-line edits, ordinary implementation delivery, or one-off factual lookups.
---

# Investigate and plan

Build a grounded understanding from primary evidence before anyone changes code, writes tickets, or commits to a direction. Remain read-only by default: do not edit repository files, mutate trackers, or start delivery work without explicit human authorization.

## Shared evidence discipline

Apply these rules across every investigation:

- **Primary sources first:** verify claims against actual code, tests, schemas, logs, transcripts, or live artifacts rather than memory, secondary summaries, or comments treated as truth.
- **Checkable locators:** record exact file paths, line ranges, commit hashes, symbols, or source time windows with short checkable excerpts when useful.
- **Separate epistemic states:** distinguish **observed**, **inferred**, **proposed**, **human-agreed**, **disputed**, and **unknown**. Correlation or temporal sequence alone does not establish cause.
- **Coverage gaps are not negative evidence:** record inaccessible or unsearched sources explicitly as coverage gaps rather than claiming absence.
- **Record dismissed leads:** note what was ruled out, the evidence that ruled it out, and what observation would reopen it so later sessions do not silently re-investigate it.
- **Surface urgent findings without mutating:** report urgent evidence promptly without editing production state, sending external messages, or launching delivery work on that basis alone.

## Route to one flavor

Load only the reference that matches the request; do not mix mode-specific rules in one pass unless the human asks to switch.

- **Architecture warmup and DesignNote creation/refresh for a known Pinboard item:** the skill name and an item identifier (or a request to create or refresh an item's `DesignNote`) are enough. Use [the one-item route](references/pinboard-routing.md#architecture-warmup-for-one-item), its four-axis audit, and its [pre-start false-start audit](references/pinboard-routing.md#pre-start-false-start-audit), including for blocked items; refreshing a `DesignNote` is never a line-number resync of old anchors. Stay read-only until the human confirms the proposed saved handoff. An explicit warmup-and-prepare request for an unblocked ready item stops at an active attempt before worker delivery. Without Pinboard, audit the available item evidence and draft a tracker-neutral handoff in the reply.
- **Engineering, UX, bug, or architecture planning:** when the user brings codebase, session/thread, branch, diff, handover, screenshot, or architectural clues to diagnose a problem, evaluate a design, or plan follow-up work, read [references/architecture-planning.md](references/architecture-planning.md).
- **Open or multi-session inquiry:** when the user brings a diffuse question, non-code research topic, cross-source synthesis, or continuing multi-session inquiry that may need a local inquiry note and independently revised audience outputs, read [references/open-inquiry.md](references/open-inquiry.md) (and [references/inquiry-note.md](references/inquiry-note.md) when a concrete note shape helps).

## Shared on-demand lenses

Load these references only when the active pass needs them:

- [references/evidence-and-tracing.md](references/evidence-and-tracing.md) — check what mocks, fixtures, and narrow tests actually prove; trace one supported value end-to-end; simulate a sibling change; preserve independent decision gates.
- [references/structural-consolidation.md](references/structural-consolidation.md) — audit semantic ownership candidates, synonymous representations, closed vocabularies, exhaustive dispatch, structural residue, and explicit test seams.
- [references/backlog-and-handover.md](references/backlog-and-handover.md) — produce tracker-agnostic active-session handovers and architecture-rich follow-up tickets or prompts (works for Jira, Linear, GitHub Issues, or standalone prompts without Pinboard).
- [references/pinboard-routing.md](references/pinboard-routing.md) — apply the whole-item dependency check before recommending Pinboard work, including plans without live routing. Inspect the live board only when the task calls for it.

Optional sibling skills (`$maintaining-agent-guidance`, `$repository-readiness`, `$slop-cleanup`, `$technical-writing`, `$pinboard`) deepen specialized work when installed. Every optional link carries a one-line inline fallback so this skill works standalone if copied without sibling skills or Pinboard.
