# Planning and routing Pinboard work

Use the dependency check whenever you recommend work planned for Pinboard, including before approval and without live routing. For general investigation, handovers, and specifications, use [Investigate and plan](../SKILL.md) and [Backlog and handover](backlog-and-handover.md).

## Plan dependencies before recommending work

For each item, ask whether it could finish its entire agreed outcome if every other unfinished item stopped progressing when it started. Repeat the check in reverse for other items that may need its output. If any part of a consumer's outcome needs unfinished producer work, recommend the whole producer as a prerequisite to starting the consumer, even when only a late checkpoint needs the input. Leave independent items free to start. Two items can use the same available technical contract independently. An unfinished change to that contract creates an ordering requirement only for items that need the change to finish.

Use checkpoints for accepted progress and independent review within one item. Keep genuine human decisions available. Reject plans that depend on another item reaching a checkpoint, whether expressed as an edge, an obligation, evidence, brief prose, a hold, polling, or a request for the human to tell a worker when to proceed. If an undeclared input emerges after start, finish the independent accepted work, check current ownership and obligation coverage, and bring any uncovered outcome and its whole-item prerequisites to the human before moving the obligation.

Prefer a long item that can deliver autonomously and gather consequential decisions together. Recommend splitting only when a separately deliverable outcome has a substantial demonstrated benefit from being available earlier. Name what can ship independently, which work can actually run in parallel, and the added decisions, independent reviews, and coordination. When recommending a split of previously chosen scope, present the scope revision as an open human decision even in a recommendation-only reply. Name the prior scope choice, the additional outcome to define, the independent acceptance and review it requires, and the added coordination cost. Wait for human agreement before changing scope. Any resulting prerequisite still points to a whole item.

For example, an import campaign depends on a validator's final rules for its last replay check. The validator's first checkpoint supplies a draft and still has compatibility work to finish. Recommend finishing the whole validator before starting the import campaign. A report that uses the already shipped rules can proceed independently. If the final rules can ship on their own and let the import campaign and several other consumers run alongside the remaining validator work, explain that benefit and the extra acceptance decision before proposing a split for approval.

## Anchor live routing in current board state

1. Use `$pinboard` to read current board state. If the skill or MCP tools are unavailable, report the missing capability before any board edit. Use `pinboard_query` to find related items by text or look up direct prerequisites and dependents by exact item ID. Set terminal or all scope when the question requires older work. Use `pinboard_initiative` with `live-summary` for current initiative definitions and live placements, and `pinboard_overview` for broad orientation. Confirm consequential claims through exact item status, definition, or initiative reads.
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

- **Record both directions:** use `follow-up` when the new item needs an existing producer, and `prerequisite` when an existing unstarted item needs the new producer. When dependencies go beyond a single intake relation, show the full proposed graph for the outcome owner to approve and apply through item revision.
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
