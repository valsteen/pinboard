# Backlog specification and active-session handover

Use this reference at Stage 3 of an architecture, UX, or bug investigation to produce coordinated handovers and follow-up specifications. It is completely tracker-agnostic: it works for Jira, Linear, GitHub Issues, local Markdown plans, or standalone agent prompts without requiring `.pinboard` or Pinboard MCP tools.

## Active-session unblocking handover

When an active coding session, branch, or pull request is already running while the audit discovers adjacent structural issues, give that active session a crisp handover selecting the exact action it should take next:

- **Active-session action:** state clearly whether the session should **continue with bounded alignment** (finish its remaining scope plus any approved in-contract fix), **pause pending a prerequisite** (hold until an upstream dependency lands), **rebase or merge base first before validating** (sync with moved target/foundation changes before re-testing), or **stop and archive a premature experiment** (preserve useful evidence without shipping dead machinery).
- **Newly owned out-of-scope concerns:** list each discovered issue that is explicitly carved out, naming its follow-up ticket, prompt, or owner so the active session does not silently widen or patch around it.
- **Boundaries to preserve:** list exact files, symbols, schemas, or invariants (including any agreed closed-family, non-default, non-fallback, must-use, or return-value contracts and deliberately dismissed `None`/`null`/`void` or local-patch choices) the active session must leave intact or avoid hardening in a way that conflicts with the follow-up.
- **Cheapest verification before closing the active step:** name the exact checks the active session needs to run for its own scope.
- **Affected sibling in-flight sessions:** when the human named a parallel session, or the work actually encountered one, that touches the same boundary, contract, or moved surface, produce a short alignment handover for it so it does not build on stale assumptions. Never search for other sessions, branches, or worktrees to find overlap; isolated parallel work reconciles overlapping edits when it syncs with the target.

## Architecture-rich follow-up specification

Write each follow-up ticket, issue, or standalone agent prompt so a fresh session can execute it without repeating the investigation:

- **Problem and root cause:** concise statement of the observed symptom, where it originates, and why existing checks caught it late or missed it.
- **Code anchors:** exact repository-relative file paths, symbols, line ranges, and commit or branch reference where the evidence was observed.
- **Target model and invariants:** the structural driver—what data shape, ownership boundary, or contract makes the desired UX or behavior hold by construction. When the target consolidates a recurring decision, state its forced-decision contract explicitly (closed family with structured variants and no open escape hatches, non-default construction, non-fallback handling with explicit provenance, must-use outcome enforcement, and deliberate return-value contracts per [structural-consolidation.md](structural-consolidation.md#design-consolidations-that-force-deliberate-decisions)), and record any deliberately dismissed choices (such as intentional `None`/`null`/`void` returns or bounded local patches left unconsolidated because generalization is still premature) so downstream sessions do not quietly re-introduce silent defaults or speculative wrappers.
- **Guardrails and durable owners:** where each recurring rule lands (code/types, tests/linters, canonical docs, scoped `AGENTS.md`, or on-demand skill), keeping each rule at its earliest durable owner.
- **Scope and explicit non-scope:** what is in bounds, what is intentionally excluded, and any explicit tagged exceptions or fallbacks agreed during clarification.
- **Bidirectional dependency notes:** state both directions clearly—which existing tickets or active work this item **depends on**, and which existing or planned items **depend on this item** (or need their description/links updated once this item exists).
- **Verification:** the cheapest falsifying checks, regression tests, or interactive checks that prove the outcome.

## Optional Pinboard routing

If the repository already uses Pinboard and the human wants to inspect live board state, avoid duplicate micro-items, or save proposals/updates on Pinboard, load [pinboard-routing.md](pinboard-routing.md). Do not load it or initialize Pinboard when working with Jira, Linear, GitHub Issues, or standalone prompts.
