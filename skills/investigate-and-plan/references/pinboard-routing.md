# Pinboard routing (optional)

Load this reference only when the repository already uses Pinboard and the human wants to route investigation or cleanup outcomes onto the live board. The universal investigation, handover, and specification rules remain in `../SKILL.md` and [backlog-and-handover.md](backlog-and-handover.md); this file only maps those outcomes into Pinboard.

## Anchor in live Pinboard state

1. Use `$pinboard` (if unavailable, stop before editing `.pinboard` directly and report the missing skill or MCP tools) to inspect the live overview, active initiatives, dependency graph, and exact definitions of related items.
2. Treat live SQLite/MCP state as authoritative over branches, old plans, transcript memory, or topic notes.
3. Never edit `.pinboard` SQLite tables, leases, canonical lifecycle fields, or generated views directly. Let `$pinboard` or `$pinboard-intake` apply legal workflow operations after human confirmation.
4. Keep active attempts protected: do not silently widen an active attempt's brief with newly discovered work. Keep active work on its accepted brief unless the outcome owner explicitly uses the replacement or amendment workflow.

## Anti-micro-item routing

Before proposing a new Pinboard item, classify each discovered concern against the live board:

1. **Keep in active session:** keep a bounded in-contract alignment fix on the active branch or attempt (via amendment or rebind if needed) rather than splitting out a micro-item.
2. **Fold:** attach the finding or obligation to an existing unstarted item or cleanup/refactoring campaign that already owns the same structural boundary.
3. **Extract-merge:** consolidate overlapping concerns split awkwardly across two or more live items into one coherent item.
4. **Create:** propose a new standalone item only for an independently valuable product decision, distinct-authority migration, or self-contained deliverable.
5. **Drop:** drop speculative, low-value, or superseded ideas rather than parking noise on the board.

## Bidirectional dependencies and initiative placement

- **Dependencies in both directions:** check both what the proposed item depends on (`follow-up` on an existing item) and which existing live items should wait on it (`prerequisite` blocking an existing item). When multiple dependencies exist beyond a single intake relation, record the full dependency graph explicitly for the outcome owner to apply through item revision.
- **Initiative placement:** check whether the work belongs inside an existing initiative's goal or stands outside initiatives, and include that recommendation for human confirmation. Prefer the owning product initiative when the change shapes a user-facing capability; reserve generic upkeep or infrastructure initiatives for genuinely cross-cutting hygiene or tooling.

## Authority boundary and brief shaping

Routing recommendations authorize no board writes, item revisions, reordering, or implementation starts. Present the proposed dispositions (keep in active session, fold, extract-merge, create, or drop), bidirectional dependencies, and initiative placement to the human first; invoke `$pinboard-intake` (or `$pinboard` revision/consolidation) only after explicit human confirmation.

When shaping a Pinboard item or brief for a recursive cleanup or multi-stage refactor, include:

- supported production roots and the current product effect;
- exact approved delete, isolate, keep-as-exception, or productize dispositions plus any unresolved human choices;
- whether discovery is bounded or recursive (noting that direct dependents of an approved deletion stay in scope while materially different product decisions become separate concerns);
- persistence, compatibility, packaging, migration, and recoverability boundaries;
- exact verification commands for surviving behavior and any required fresh fixed-point pass.

Once a checkpoint has an accepted brief, hand execution to `$pinboard-deliver` rather than restating semantics in a freeform launch prompt. Pinboard improves continuity and reviewability; it never replaces explicit human approval for ambiguous feature removal, live-data migration, compatibility bridge removal, or scope widening.
