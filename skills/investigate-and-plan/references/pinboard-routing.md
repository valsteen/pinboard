# Pinboard routing (optional)

Use this reference when the repository already uses Pinboard and the human wants to warm up on a known item or route investigation outcomes against the live board. Use the connected tools with the exact checkout and work root.

## Architecture warmup for one item

1. Read the selected item with `pinboard_item_status` (`item`) and `pinboard_item_definition` (`current`). The current `WorkItemDefinition` governs product intent, scope and obligations. A dated `DesignNote` supplies advisory architecture evidence. The accepted `WorkBrief` defines execution for one checkpoint. A known-item warmup needs only the selected item's facts and relevant evidence.
2. When note metadata exists, use `pinboard_design_note` with `operation: read` and the selected `note_revision` to verify its bytes and check freshness against the live definition and selected local Git ref (HEAD by default). `history` lists revision metadata. A `fresh` result means the definition pin matches and the tracked anchor entries match at the two commits. The comparison covers committed anchored paths in local Git with fetch disabled. Item status and views show metadata without polling. Check relevant live code before reusing a recommendation.
3. If the read says `definition-changed`, reconsider the advice against the current definition. For `code-moved`, inspect the named paths and affected decisions. For `base-unreachable`, reassess from available local evidence. Missing notes or unavailable note reads still allow a warmup from the current definition and relevant code when accessible. Report the exact gap and treat unresolved claims as provisional.
4. By default, stop with findings or proposed note content in the reply. For ready and blocked items, this pass leaves the ledger, source files, authority and lifecycle unchanged. MCP reads may seed the local contributor-trace setting. When capture is enabled, those reads can write a private invocation trace. If explicitly authorized to save the note, use the tool's strict `publish` or `publish-file` leaf and the current definition revision and digest. A successful save records advisory evidence for that item. If the pin changed, reread and reassess before publishing. Report a committed warning or partial file effect and follow the tool's recovery.
5. If the human explicitly requests warmup and preparation, use the existing Pinboard preparation and activation route for an unblocked ready item. Confirm the accepted brief and the active attempt with worker authority absent, then stop before dispatch or inline delivery. If a hold, unsatisfied prerequisite or unavailable capability prevents preparation, finish the warmup and report the exact condition.

## Anchor broader routing in live Pinboard state

1. Use `$pinboard` (if unavailable, stop before editing `.pinboard` directly and report the missing skill or MCP tools) to inspect the live overview, active initiatives, dependency graph, and exact definitions of related items.
2. Use live SQLite/MCP state to determine the item's definition and lifecycle. Use current code to establish implementation facts.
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
