Returns count within the current checkpoint. Accepting a checkpoint, or continuing after a recorded ready review, starts a new count. A base sync, rebind or resume leaves it unchanged. On the 2nd and each later `return-for-correction`, supply a typed `consolidation_decision`. Choose `kind: "consolidate"` with `seam` and `target_owner`, or `kind: "patch-forward"` with a `reason` why no shared seam exists. Evaluate consolidation before returning or dispatching another worker into churn, an expanded cross-file footprint or unfinished failing repair tests.

The 4th and each later proposed return in the checkpoint requires a human decision. An earlier return also requires one when the same path changed in both latest correction comparisons or consecutive returns choose `consolidate` for the same `target_owner`. Rewording the seam leaves its owner unchanged. Before a preemptive pause, call `pinboard_return_context` with `selection.kind` set to `proposed`, the fresh return action's `subject_revision` and your intended `consolidation_decision` (or null). A ready preview with `requires_human_continue` true confirms escalation. Use its `pause_reason` observation. A refusal confirms escalation when `observed` contains an `escalation_trigger` entry. Use its first line and observations. Address ordinary refusals using their own evidence. If the read rejects a stale selection, rediscover the exact return action before reading again. If a ready-reviewed candidate only needs a new base, use `refresh-base` where legal or a base-sync `rebind-attempt` from review.

Commission one fresh read-only Architect Audit subagent, with no drafting history from this loop, before either of these events. One audit covers both for the same protected candidate.

- A human is asked to decide a return with the escalation evidence above.
- A second consecutive `consolidate` for the same `target_owner` is dispatched.

Give the audit the protected candidate, current independent review, result, accepted brief and definition, `observed` return facts and the recommendation rubric text from your own startup document. Do not give it your draft assessment or preferred option. Require this output in order:

1. The user or product consequence in 1 to 2 plain sentences.
2. The exact file:line of the current finding and, from the audit's own sweep of the seam, the count of remaining matching siblings (0, or N with each location).
3. One recommended option among continue, descope or bound or waive, and redesign, ranked by the supplied rubric. Reopening already-reviewed code is not a permitted reason against redesign.

If a fresh subagent cannot be launched, do not audit in its place, and do not dispatch the repeated consolidation before the human decides. Say in the briefing that the audit did not run and why, and give the options without a recommendation.

For a confirmed escalation, lead the human handoff and recorded reason with the observed trigger in one line. Give the return number and each triggered ceiling, repeated path or repeated owner. Bind that observation to the protected candidate and selected return revision, and link the current review and result. Keep the trigger separate from the technical findings.

**Architect**

- State the audit's user or product consequence.
- Give its exact file:line and remaining-sibling count, with each location.
- Give the consequence of each viable option and the audit's recommendation. Consider one bounded return, descope, bound or waive the remaining finding, or redesign.
- Give one line per round using the recorded return headlines and receipt IDs, the current independent review and verified evidence. Identify unavailable historical reasons. Separate the current blocker from what already passed.

For a confirmed escalation, use the project's REVIEW pause with a structured `review-loop-circuit-breaker` decision. The decision batch and pending unblocker preserve the candidate. After the answer, resume with `brief_artifact_ref_id: null` to resolve the batch and return to review with the bound brief. For a bounded return, discover the fresh post-resume `return-for-correction` action. Supply `human_continue` with that action's subject revision, exact attempt, protected candidate and the human's words. Each later triggered return needs fresh approval. If scope changed, revise the definition and rebind from review with the matching new brief. Apply the existing requirement hierarchy and scope authority.
