# Architecture, UX, and bug planning

Use this workflow when investigating codebase, session, branch, diff, handover, media, or UX clues to diagnose a structural issue and plan coordinated next steps. Keep the investigation read-only until the human explicitly authorizes edits or tracker updates.

## Stage 0 — Gather minimal clues

Start from whatever lightweight pointers the user provides: a brief symptom or UX friction, a branch or commit, a diff, a handover note, a screenshot or recording, or an optional session or thread pointer (from Claude Code, Codex, Antigravity, or another tool).

Keep clue collection app-agnostic. Never assume or hardcode vendor-specific log directory paths. If a referenced session, transcript, issue, or media artifact is inaccessible in the current runtime, record it as an explicit coverage gap, ask for the needed excerpt if it is essential, or proceed from the accessible repository sources with that limit stated.

Challenge the originating agent's framing: do not take a reporting agent's scope excuse ("already on main", "brief rules it out", "left alone on purpose", "save as a micro-item") or claimed technical limitation at face value. Verify the actual constraint, ownership boundary, and feasibility against primary code and current authority first.

## Stage 1 — Run a read-only four-axis audit

Inspect primary sources across four axes before proposing changes:

1. **Origin and late-detection blind spots:** trace where the defect, drift, or UX friction entered and why existing types, schemas, tests, linters, or reviews missed it or caught it late. When a claim depends on mocks, reconstructed fixtures, or narrow unit checks, load [evidence-and-tracing.md](evidence-and-tracing.md) and check what the evidence actually proves.
2. **Full-stack and sibling footprint:** trace every producer, consumer, persistence or wire boundary, primary UI or CLI surface, dev tool, helper script, test harness, document, secondary UI or app, and sibling path that shares the same concept or assumption. Check neighboring components for silent divergence or copied decisions. When ownership, closed vocabularies, or duplicated structures are tangled, load [structural-consolidation.md](structural-consolidation.md).
3. **Structural driver (architecture enforces UX and consistency):** identify the underlying data model, invariant, or ownership boundary that makes the desired UX and behavioral consistency hold by construction rather than by ad-hoc patches or caller discipline. Treat consolidation as an empirical loop—add a feature, test it, observe "this is not right", and ask whether generalization is still premature or a real precedent just surfaced. Whenever a design or defect forces the question "should this be the same or not?", treat it as a closed-choice trigger favoring active dismissal over memory so callers and branches decide explicitly rather than relying on someone remembering a convention. Load [structural-consolidation.md](structural-consolidation.md#design-consolidations-that-force-deliberate-decisions) to design forced-decision shapes and return-value contracts.
4. **Guardrail ladder (earliest durable owner):** classify each recurring rule to its earliest stable owner using [Maintaining Agent Guidance](../../maintaining-agent-guidance/SKILL.md#choose-the-durable-owner) (if unavailable, prefer code, types, and module boundaries first; then lint, tests, and validation; then canonical docs; then scoped `AGENTS.md`; then on-demand skills; and keep local one-off facts in the task brief or unpersisted).

Keep personal or machine-local model and quota allocation rules (such as routing between named models or effort tiers) out of the audit and resulting plan.

For a selected item's warmup, apply all four axes together with the [pre-start false-start audit](pinboard-routing.md#pre-start-false-start-audit) to the item's promised outcome and the observed baseline. Say whether the current structure can support the outcome robustly. Name each gap, the owner and consequence, and the refactor required to close it. Load lenses only when they help resolve an observed question.

## Stage 2 — Clarify and reframe collaboratively

Before recommending work planned for Pinboard, apply the [whole-item dependency check](pinboard-routing.md#plan-dependencies-before-recommending-work) to each proposed outcome in both directions. Use the stated outcomes for a planning-only discussion and name any missing fact that could change the order.

Present observed facts with checkable locators, the structural root cause, the sibling footprint, and concrete options with their structural tradeoffs. Align every recommendation with Pinboard's single-owned recommendation rubric (`skills/pinboard/sources/core.recommendation-rubric.md`): weigh user-facing UX and product fidelity first, then structural durability and single ownership, then composability and reversibility. Do not use process friction (extra reviews, plan revisions, amendments, diff size) or accidental legacy asymmetry as the deciding factor. Pause for alignment before drafting execution handovers or tickets. For a known-item warmup, use [the one-item proposal](pinboard-routing.md#architecture-warmup-for-one-item) and its [pre-start false-start audit](pinboard-routing.md#pre-start-false-start-audit) to include diagnosis, clarification and the draft saved handoff in one read-only proposal.

Apply these checks during clarification:

- **Third-option synthesis and inline caveats:** before offering an either/or choice, test whether a third option resolves both concerns cleanly without splitting ownership. Keep material evidence gaps, caveats, and review warnings right next to the recommendation they affect instead of tucking them into footnotes or links.

- **Proactive scope-reframing (permission gate):** when the audit shows that a wider refactor or consolidation across neighboring components, skills, or backlog items would land a cleaner, more durable foundation than a narrow local patch, surface that wider option explicitly with its structural benefit and approximate footprint. Always ask explicit human permission before widening scope; never silently expand scope or begin implementing the wider change without approval.
- **Premature-vs-precedent consolidation check:** when empirical testing surfaces "this is not right", decide explicitly whether the issue is still a one-off (keep a bounded local patch and record the active dismissal rather than inventing speculative abstraction) or a real precedent across siblings (consolidate into a forced-decision structure under [structural-consolidation.md](structural-consolidation.md#design-consolidations-that-force-deliberate-decisions) so future callers actively decide "same or not?" instead of relying on memory).
- **Interactive A/B sittings and exploratory bets:** when a UX, visual, interaction, or workaround tradeoff cannot be settled reliably on paper, propose a bounded interactive A/B comparison or exploratory bet rather than guessing in prose. Every exploratory or A/B option must declare upfront the goal served, the mechanism or budget, and the falsification fallback or decision rule so one approval covers both the bounded attempt and clean withdrawal without a redundant pause. Verify hard constraints read-only at the owning boundary before escalating a scope fork, keep adoption of unrequested prototypes human-gated, and never offer dominated dead-code options or ungrounded investigation options.
- **UX orientation and mistake-cost check (interactive UX only):** when the investigation involves interactive screens, flows, or navigation, check spatial orientation ("where am I, how did I land here, how do I go back, how do I get here again?") and mistake cost ("is an accidental action consequential, and how is recovery made cheap?"). Skip this check for non-interactive backend, library, or CLI-only work.
- **Uniformity stress-test:** challenge any proposed uniform rule or consolidation against real counterexamples. Distinguish cases that genuinely belong under one shared rule from cases that need an explicit tagged exception or bounded fallback; keep exceptions named and typed rather than hidden in catch-alls or silent defaults.
- **Guard against rule over-generalization:** when proposing a durable prose rule, pair it with its motivating example and explicit applicability boundary so future agents do not misapply it in unrelated contexts.

## Stage 3 — Handover and follow-up routing

Once the human settles the direction and scope boundaries, load [backlog-and-handover.md](backlog-and-handover.md) to produce:

- a coordinated **active-session unblocking handover** (when an active branch or session is currently underway) that cleanly separates in-scope work from newly owned out-of-scope concerns; and
- **architecture-rich follow-up specifications** (for Jira, Linear, GitHub Issues, local plans, or standalone agent prompts) carrying root cause, code anchors, target model and invariants, guardrails, and bidirectional dependency notes.

If the repository already uses Pinboard and the human wants to inspect or route work against the live board, also load [pinboard-routing.md](pinboard-routing.md).

If the audit reveals dead code or abandoned features to remove recursively, point to `$slop-cleanup` (if unavailable, trace every removed concept from production roots through callers, schemas, tests, docs, dependencies, and CI until a fresh pass finds no residue). If an unfamiliar repository needs an authority-to-validation map or agentic-readiness diagnosis, point to `$repository-readiness` (if unavailable, map authority → consumers → projections → validation on one representative change path). For substantial human-facing design docs or RFCs after decisions settle, point to `$technical-writing` (if unavailable, lead with the claim and decision, separate evidence from inference, and keep caveats beside the conclusions they bound).
