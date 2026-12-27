Returns count within the current checkpoint. Accepting a checkpoint, or continuing after a recorded ready review, starts a new count. A base sync, rebind or resume leaves it unchanged. On the 2nd and each later `return-for-correction`, supply a typed `consolidation_decision`. Choose `kind: "consolidate"` with `seam` and `target_owner`, or `kind: "patch-forward"` with a `reason` why no shared seam exists. Evaluate consolidation before returning or dispatching another worker into churn, an expanded cross-file footprint or unfinished failing repair tests.

The 4th and each later proposed return in the checkpoint requires a human decision. An earlier return also requires one when the same path changed in both latest correction comparisons or consecutive returns choose `consolidate` for the same `target_owner`. Rewording the seam leaves its owner unchanged. Before a preemptive pause, call `pinboard_return_context` with `selection.kind` set to `proposed`, the fresh return action's `subject_revision` and your intended `consolidation_decision` (or null). Use its `observed` facts when `requires_human_continue` is true. After an escalation refusal, use its `observed` facts. If the read rejects a stale selection, rediscover the exact return action before reading again. If a ready-reviewed candidate only needs a new base, use `refresh-base` where legal or a base-sync `rebind-attempt` from review.

On either escalation path, leave the review protected. Present the four briefing parts in the following two sections.

**Architect**

- Give one line per round through the current review. Use the committed return headlines and receipt IDs, the current independent review and verified evidence. Identify unavailable historical reasons. Separate the current blocker from what already passed.
- If you give a brief factual assessment, include the caveat that an agent inside the loop may overestimate the need for another safeguard, especially on Git, Bash or filesystem edge cases.
- Give three neutral options and explain each consequence. Continue with this one bounded return, descope, bound or waive the remaining finding, or redesign.

**Process metadata**

Use one compact block immediately before **Pending decisions**. Say that Pinboard suspects a review loop and give each exact trigger, including any repeated paths or consolidation owner. Include the checkpoint return number, protected candidate, `subject_revision`, and links to the current review and result. State the triggers and governing rule only here. Keep process metadata out of the technical findings.

For approval to continue, supply `human_continue` with the `attempt_id`, selected action's `subject_revision`, protected `candidate`, and exact words in `human_decision`. A later return needs its own approval if it meets any trigger. Use existing scope authority for a human decision that changes scope.
