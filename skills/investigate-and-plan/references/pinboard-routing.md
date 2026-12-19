# Pinboard routing (optional)

Use this reference when the repository already uses Pinboard and the human wants to warm up on a known item or route investigation outcomes against the live board. Use the connected tools with the exact checkout and work root.

## Architecture warmup for one item

1. Read the selected item with `pinboard_item_status` (`item`) and `pinboard_item_definition` (`current`). Follow direct relationships and affected owners as the audit needs them. For ready and blocked items, the audit and proposal leave the ledger, source files, authority and lifecycle unchanged. MCP reads may seed the local contributor-trace setting and write a private invocation trace when capture is enabled.
2. When note metadata exists, read the latest accepted revision using `pinboard_design_note` (`read`). The read verifies the bytes and checks the live definition and selected local Git ref (HEAD by default). `fresh` describes a matching definition and matching committed anchor entries in local Git with fetch disabled. Item status and views show metadata without polling. For `definition-changed`, reassess against the current definition. For `code-moved`, inspect the named paths and affected decisions. For `base-unreachable`, reassess from available local evidence. Check live code before reusing advice. Name missing item evidence or unavailable reads and carry unresolved claims as provisional. Without Pinboard, run the audit against accessible evidence and draft a tracker-neutral handoff with scope, constraints, code anchors, dependency decisions and checks in the reply.
3. Run the [four-axis architecture audit and clarification](architecture-planning.md#stage-1--run-a-read-only-four-axis-audit). Assess baseline fit, gaps and required refactors. Give each finding one destination and refer to it from related records as needed. Put product intent, scope, acceptance, durable ownership, invariants and contracts in the proposed item definitions. Express each required refactor as a stable obligation in its owning item or through a permitted whole-item prerequisite with its own coherent outcome. Put paths, symbols, sequencing, dismissed alternatives with reopening conditions, open checks and verification strategy in the advisory notes. A WorkBrief governs one later execution checkpoint.
4. Present one recommended proposal showing the definition revisions, splits or new items, dependency edits in both directions, and text or substance of each note. Use the anti-micro-item rules below. Check exact current definitions, lifecycle and legal actions before proposing writes. For each new item include its exact roadmap intent, using the current initiative choices, explicit off-roadmap intent or the no-initiatives case. Include one recommendation for each open decision. Check that a later agent could recover the product contract, required work, evidence and first checks from the resulting item and note alone. Wait for one explicit confirmation of the displayed changes and material choices.
5. Apply the confirmed batch through the existing Pinboard intake and `revise-item` routes with fresh action receipts. Create and verify each producer before linking it. An unstarted held dependent can gain a whole-item prerequisite. Started work cannot gain prerequisites. Preserve existing checkpoint dependency semantics and active-brief protections. A split grants no cancellation or closure. If current facts change, refresh routine receipts, and take only materially changed confirmed choices back to the human. Report committed warnings or partial effects and use the exact recovery before repeating any affected operation.
6. After the item and dependency changes, reread every resulting item's final accepted definition. Use `pinboard_design_note` (`publish` or `publish-file`) with that revision and digest and the full observed local commit to save the agreed volatile guidance for each item that has it. Repeat warmup uses the latest note and rechecks it in steps 2–3, then publishes the next accepted revision after confirmation. Read back the saved definitions and exact notes to verify their final pins and that they are usable without the conversation. Report the exact unavailable save or readback and its supported recovery. Ordinary warmup ends with this saved handoff.
7. An explicit warmup-and-prepare request uses the existing preparation and activation route for an unblocked ready item. Confirm the accepted brief and the active attempt with worker authority absent, then stop before dispatch or inline delivery. A hold, unsatisfied prerequisite or unavailable capability leaves preparation pending. Finish the authorized warmup and report the exact condition.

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
