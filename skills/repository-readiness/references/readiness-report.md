# Readiness report contract

Produce a human-consumed Markdown report identified by `Format: agentic-readiness-report/v1`. Present it in the conversation until the human chooses a save path, normally outside tracked files. Assessment is read-only on the repository. No canonical JSON twin is required until a tool consumes the report.

## Bind the report to its evidence

Record the repository identifier, full assessed commit, date, selected boundary, representative entry point and traced neighbors or whole-repository coverage, and relevant working-tree differences. A commit alone does not identify dirty evidence. State exclusions and whether each claim is static, observed, or inferred.

Record the project tier as **proposed**, or **confirmed** with its decision owner and current project-policy selector. Explain its evidence and reopening condition. A report proposes policy; it does not create policy or write a tier into the Pinboard ledger.

Findings are immutable observations of the assessed state. Actions cite findings and describe work units. Decisions identify a user or team owner; an agent cannot settle them by converting the report to work. Updated evidence produces a new dated finding rather than silently rewriting the original observation.

## Report shape

Use the following sections, scaled to the selected boundary:

- **How to act on this report:** include the consumer instructions below, including explicit selected-action authority.
- **Summary:** one row per capability with its status, evidence strength, and main action or no repair needed. Use the statuses from [agentic-readiness.md](agentic-readiness.md), without a score or certification.
- **Decisions needed:** stable `D1` identities, one concrete question, user or team owner, recommendation, alternatives, and practical consequences.
- **Actions:** stable `A1` identities and imperative titles; each carries the fields below.
- **Findings:** stable `F1` identities, capability, status, observation, repository-relative evidence selectors, consequence, unanswered question, and repair owner. Carry relevant authority → consumers → projections → validation relationships and acknowledged limitations here.

Each action records:

| Field | Meaning |
| --- | --- |
| Kind | `direct-fix`, `needs-decision` with decision identities, or `project` for larger work requiring preparation |
| Size | `S`, `M`, or `L`, relative to other actions in this report; no unsupported time estimate |
| Depends on | Action identities, or none; distinguish execution dependencies from open decisions |
| Resolves | Finding identities |
| Change | Concrete product or repository effect and repository-relative owners |
| Done when | Observable outcome and relevant existing validation command; at least one explicit obligation with an identity and `allowed` or `forbidden` deferral policy |
| Recheck | Exact underlying finding and assumption to verify at the consumer's current commit before any mutation |
| Urgency | Observed consequence or explicit absence of urgency evidence |
| Checkout policy | `main`, `isolated`, or `coordinator-selected`; use the last unless the human has selected otherwise |

Use repository-relative evidence paths and selectors. Do not include absolute paths, pasted private logs, or secrets. Describe an external report's locator relative to an explicitly named report bundle; distinguish that bundle from the assessed repository so a ticket consumer does not mistake it for a repository file.

## Consumer instructions

The report's “How to act on this report” section must tell any agent:

1. Treat this report as assessment evidence. Obtain explicit authority for the selected actions and intended destination before saving proposals or tickets, implementing fixes, publishing a PR, or changing project policy. Report generation alone authorizes none of those effects.
2. Recheck each selected action against the current commit and working tree. Skip an action whose findings no longer hold, and preserve changed or unresolved evidence. Resolve its open decisions through the named owner.
3. For a project already using Pinboard, offer to save the human's selected actions with `$pinboard-intake` and the mapping below. Never save automatically or initialize Pinboard implicitly. Saving proposals authorizes no implementation.
4. For tickets, create one per selected action only when that external write is authorized. Use its title, change, done-when, recheck, and cited findings; link dependency tickets.
5. For one PR, implement only selected authorized `direct-fix` actions with resolved decisions and dependencies. Keep work units reviewable, run their checks, and list resolved findings in the description. Obtain any missing commit or publication authority before those effects.
6. Leave `needs-decision` work pending its owner's answer. Larger `project` work needs its accepted scope and preparation; report conversion does not bypass them.

## Convert selected actions to proposals

For live-board inspection, anti-micro-item routing, bidirectional dependency rules (`follow-up` vs. `prerequisite`), initiative placement, and Pinboard authority boundaries, follow [Pinboard routing](../../investigate-and-plan/references/pinboard-routing.md) (if unavailable, save only human-selected actions through `$pinboard-intake`, save prerequisites before dependents, and never invent or mutate board state without confirmation). Always inspect the connected tool's current proposal schema before conversion rather than hardcoding a historical schema version.

Map readiness-report `F1`/`A1` identities into the current proposal fields as follows (keeping every text field single-line, deduplicating evidence, freshness assumptions, and obligation identities in order):

| Proposal concept | Readiness-report source |
| --- | --- |
| Proposal label / title | Action `A1` imperative title |
| Trigger | Human's actual selected-action request and report/`A1` identity (distinguishing intake request from assessment origin) |
| Provenance (`created_at`, `source_task_id`) | Actual intake timestamp and trusted identity of the task performing intake, not the assessment date or report author |
| Evidence | First the resolvable report-bundle locator and `A1`/`F1` selectors, then cited repository-relative evidence |
| Why it matters | Cited `F1` findings' consequences and affected capability |
| Effect & unlock | Action `Change` and observable `Done when` |
| Urgency & freshness | Action `Urgency` (explicitly noting when none was observed), plus assessed commit, dirty-evidence qualification, `F1` findings, and action `Recheck` |
| Checkout policy & obligations | Action `Checkout policy` (defaulting to `coordinator-selected`), and at least one `Done when` obligation with unique kebab-case `obligation_id`, single-line statement, and `allowed`/`forbidden` deferral policy |
| Execution dependencies | Map only execution dependencies between `A1` actions through the current intake relation and accepted-definition workflow; never encode an unanswered `D1` decision as a dependency item |

Do not invent a report path if the report exists only in conversation: either save the report at the human's chosen location first or cite a genuine retrievable conversation selector separately from repository evidence.
