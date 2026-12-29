Returns count within the current checkpoint. Accepting a checkpoint, or continuing after a recorded ready review, starts a new count. A base sync, rebind or resume leaves it unchanged. On the 2nd and each later `return-for-correction`, supply a typed `consolidation_decision`. Choose `kind: "consolidate"` with `seam` and `target_owner`, or `kind: "patch-forward"` with a `reason` why no shared seam exists. Evaluate consolidation before returning or dispatching another worker into churn, an expanded cross-file footprint or unfinished failing repair tests.

The 4th and each later proposed return in the checkpoint requires a human decision. An earlier return also requires one when the same path changed in both latest correction comparisons or consecutive returns choose `consolidate` for the same `target_owner`. Rewording the seam leaves its owner unchanged. Before a preemptive pause, call `pinboard_return_context` with `selection.kind` set to `proposed`, the fresh return action's `subject_revision` and your intended `consolidation_decision` (or null). Use its `observed` facts when `requires_human_continue` is true. After an escalation refusal, use its `observed` facts. If the read rejects a stale selection, rediscover the exact return action before reading again. If a ready-reviewed candidate only needs a new base, use `refresh-base` where legal or a base-sync `rebind-attempt` from review.

Commission one fresh read-only Architect Audit subagent, with no drafting history from this loop, before either of these events. One audit covers both for the same protected candidate.

- A human is asked to decide an escalation, after a proposed read with `requires_human_continue` true or after a refusal.
- A second consecutive `consolidate` for the same `target_owner` is dispatched.

Give the audit the protected candidate, current independent review, result, accepted brief and definition, `observed` return facts and the recommendation rubric text from your own startup document. Do not give it your draft assessment or preferred option. Require this output in order:

1. The user or product consequence in 1 to 2 plain sentences.
2. The exact file:line of the current finding and, from the audit's own sweep of the seam, the count of remaining matching siblings (0, or N with each location).
3. One recommended option among continue, descope or bound or waive, and redesign, ranked by the supplied rubric. Reopening already-reviewed code is not a permitted reason against redesign.

If a fresh subagent cannot be launched, do not audit in its place, and do not dispatch the repeated consolidation before the human decides. Say in the briefing that the audit did not run and why, and give the options without a recommendation.

On either escalation path, leave the review protected. Present the briefing in the following two sections. The audit result replaces your own factual assessment.

**Architect**

- State the audit's user or product consequence.
- Give its exact file:line and remaining-sibling count, with each location.
- Give three options, the consequence of each and the audit's recommendation. Continue with this one bounded return, descope, bound or waive the remaining finding, or redesign.
- Give one line per round through the current review. Use the committed return headlines and receipt IDs, the current independent review and verified evidence. Identify unavailable historical reasons. Separate the current blocker from what already passed.

**Process metadata**

Use one compact block immediately before asking the human to decide. Say that Pinboard suspects a review loop and give each exact trigger, including any repeated paths or consolidation owner. Include the checkpoint return number, protected candidate, `subject_revision`, and links to the current review and result. State the triggers and governing rule only here. Keep process metadata out of the technical findings.

When pausing on a review-loop escalation, call `pause` from `review` with a structured `decision_batch` so ledger state and hooks reflect the human wait. Once the human answers, call `resume` to return to `review` with the protected candidate intact (do not supply a revised brief on `resume`). To continue corrections, rediscover the fresh post-`resume` `return-for-correction` action (`subject_revision` advances on `pause` and `resume`) before supplying `human_continue` with the `attempt_id`, selected action's `subject_revision`, protected `candidate`, and exact words in `human_decision`. A later return needs its own approval if it meets any trigger. If the human chose descope or redesign, revise the item definition with `revise-item` and use stale-definition `rebind-attempt` to clear the superseded protected candidate (from `review` to `active`, or from `paused` to `paused` once any `decision_batch` is resolved). Use existing scope authority for a human decision that changes scope.
