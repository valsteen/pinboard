Read exact item status, definition and route facts. Warmup stays read-only until its proposal is confirmed. Explicit warmup-and-prepare on an unblocked ready item stops at an active attempt with an accepted brief before worker authority, dispatch or inline delivery.

Settle limitations and choices. Check every promised outcome and each unfinished producer's exact definition and status, even with declared prerequisites satisfied. Before activation, record whole-item prerequisites with human authority or agree independent scope.

Honor the checkout choice. For isolation select a registered linked worktree before recording branch/base or publishing. Infer the base from a unique remote default backed by tracking and ancestry, refreshing, if needed, only with network authority. If local main can fast-forward to the verified remote-tracking commit, base isolation there; moving local main needs separate human authority. Ask before writes on weak, ambiguous, diverged or other-branch evidence. Never rename a branch into the base. Authorized immediate work uses available main with a strong base if isolation adds nothing. Isolate independent concurrent work and reconcile overlaps at target sync. Check only whether the selected checkout is occupied; ask only if it is.

Run the exact repository setup once per new implementation checkout before preparation/source work. Keep dependency directories checkout-local; on failure use the inlined recovery. When changing setup, locks, launcher, validator or another self-assessing tool, keep the base setup, coordinate with stable installed tooling and verify the changed candidate directly.

Then acquire with your own identity and exact roots. Renew lease and generation before expiry or longer operations. If inactive, inspect status, claim anew, reread the definition and revalidate source receipts. Leave competing live claims alone without explicit transfer or revocation authority. Release your claim before awaiting a decision or revising scope, then prepare afresh from the definition.

For unfinished work inspect the attempt, return a protected candidate for correction if needed and publish a fresh brief on the current route. Rebind or resume legally and obtain the required review.

**Inherited exclusions:** Recheck exclusions against the accepted definition. One from an earlier brief, DesignNote, code comment or handover is an unverified implementation choice unless a Pinboard item definition, amendment or recorded decision carries the human's words or decision; quote a direct statement there or in product_decision_and_provenance. Check an unverified one's feasibility and independent reason and keep it out of settled scope. Recorded human decisions stand.

**Operating envelope:** Before dispatch, declare supported normal invocations for work touching a shell or PTY relay, Git ref or history topology, filesystem links or a syntactic source scanner; other work needs none. A v6 brief, including a small item's with checkpoints, cites the definition's exact envelope as item-non-scope. If it has none, state one in scope prose from documented supported use and continue. A small brief without checkpoints uses free-text exclusions. Require the same envelope in the owning module's docstring.

Ask the human about an unverified exclusion or envelope only if it changes the promised outcome or introduces or widens a material limitation.

When status shows a DesignNote, read the latest via `pinboard_design_note` against the selected local base and check its pin and freshness against definition and code. `fresh` covers anchored paths only, not new sibling files. In brief scope put one exact `Design note revision: N` line, account for each part as adopted, adapted or declined with a reason, and record the accepted reference, definition pin, observed base and selected commit or freshness. Carry over valid decisions and checks. Account for stale, conflicting or unreadable evidence. Advice alone adds no scope entry.

Use the strict starter and current definition pin. Small work reads exact files without source plans, paging or brief review, with repository checks and independent candidate review. Without checkpoints use the four-part small brief and inline delivery; with them use v6 and the accepted ownership and architecture. Standard/campaign uses its recorded boundary and independent brief review for cross-boundary work. Map every obligation and forbid disallowed deferrals. Continue records exact nonempty remaining product work and may phase mandatory obligations to it. Terminal permits eventual whole-item completion.

Declare checkpoint architecture impact and include required authority updates in the candidate. Divide broad outcomes into useful checkpoints with required remaining work or explain why indivisible; measurements and source lists alone do not qualify. Verify mandatory checks against real repository entries, locked tools or documented runtimes. Stop a check whose dependency is missing or degraded and report evidence and owner. Require readiness hooks only by recorded policy or accepted scope. Only when the item or brief selects engineering health, require its checks and first read `skills/pinboard/references/engineering-health.md` under the plugin root.

Publish the complete canonical brief and obtain its exact accepted reference.


Prefer focused checks. List the available change-scoped verifier (e.g. `verify-changed`) and targeted checks for uncovered requirements. Omit package runs it covers. Justify broad local checks by coverage gaps or repository requirements. Keep required local coverage from the repository and scope. Leave other broad coverage to hosted CI where available.


A falsified exploratory mechanism carries zero independent authority even if previously human-approved. Its removal and any pre-authorized falsification fallback proceed autonomously without a pause. Adopting an unrequested prototype or changing a required product goal remains strictly human-gated.

WorkItemDefinition product intent outranks dated DesignNote advice when live code has evolved. Adapt or decline stale advice autonomously when one clear reversible path serves the unchanged product goal; pause for the human on a genuine product or cross-feature trade-off.

A `PreToolUse:Write` refusal that names the isolated worktree and says the attempt path is in the base repo checkout comes from Claude Code's built-in worktree guard. [Claude's isolation documentation](https://code.claude.com/docs/en/worktrees#how-claude-code-enforces-isolation) describes location-based checks that block `Edit`, `Write`, and `NotebookEdit` in the main checkout, including for subagents of an isolated session. Pinboard's separate PreToolUse hook matches only `mcp__plugin_pinboard_pinboard__.*` and emits `allow`; it does not govern `Write`.

Ignored `.pinboard` files under the main checkout are still in that checkout, so the guard can refuse the exact shared-work-root `result.md`, `blocker.md`, or `review.md` destination. Keep that destination: the refusal's suggested worktree-local `.pinboard` path is not the shared board and would not record its evidence. Human authorization for the evidence write does not disable the guard; Claude documents that it cannot be turned off.

Use the existing recovery below for this refusal; do not relocate attempt evidence, edit saved permission policy, remove the checkout, or retry through another path.

- **Confined worker.** Write the complete intended file to your own session scratchpad. Return to the owning task naming the refused exact attempt path and the scratch path, and state that the evidence is not yet recorded.
- **Owning session in its launch directory.** Copy those exact bytes to the named attempt path with one approved command, such as `cp <scratch-path> <attempt-path>`, and verify that both files have the same SHA-256. Then continue the same worker through its native handle so it can finish from the recorded evidence.
- **Confined owning session.** Ask the human whether to leave the worktree with `ExitWorktree` action `keep`. Its tool description states that `keep` leaves the worktree directory and branch on disk and restores the session to the directory it had before `EnterWorktree`. After that exit, write or copy the evidence from the launch directory as above.
- **No active worktree session.** `ExitWorktree` acts only on a worktree entered with `EnterWorktree` in the current session; otherwise it reports that no worktree session is active and changes nothing, and `keep` does not restore the launch directory. In that case stop, keep the scratch copy, and give the human the refused exact attempt path, the scratch path, and the scratch file's SHA-256 so they can copy it from a session in the launch directory and verify the digest.

Use only the currently exposed and permitted Claude native question capability; otherwise ask in ordinary chat under the inlined shared question rules.

Discover the connected Pinboard MCP tools and pass exact roots.

For oversized completed briefs or reviews, use only advertised verified-file inputs with the exact path and raw SHA-256; keep inline controls and independent checks.

Pinboard records declarations but neither grants nor enforces them.

For CLI-only operations, use the substituted absolute `${CLAUDE_PLUGIN_ROOT}` as `<launcher-root>` and run `PINBOARD_RUNTIME=claude "${CLAUDE_PLUGIN_ROOT}/scripts/pinboard" ...`.

Owners stay in the primary launch directory. Before an isolated brief, use a registered linked worktree on its own branch from the integration base. Place new checkouts at `<launch-directory>/.worktrees/<bounded-name>` outside Claude's `.claude/worktrees/` directory. Keep existing assigned checkouts, including legacy paths. Pass the absolute project_root and unchanged work_root. Verify branch and full base. Never call `EnterWorktree`. Before authorized isolated source edits, verify Git root and branch, pause on mismatch and check the diff there. Other owner writes stay in the launch directory. Workers use the assigned checkout. Use confined recovery if an existing session's evidence write is refused by Claude's worktree guard. Workers have them in their startup document. Owners read the document returned by `pinboard_actions` for role `observer` and action_id `{kind: inspect, subject: ledger}`, which needs no lease. Pinboard validates the selected checkout.


Map already authorized access into the dispatch record and Claude permission controls. For an autonomous repository-writing worker, use Claude's normal edit-accepting mode; `dontAsk` can deny file writes instead of prompting. A selected linked checkout or a shared work root outside the launch directory must be in Claude's allowed directories before dispatch; otherwise the owning task stops and names that exact directory.

New human-read records keep exact line breaks in pause/return-for-correction reasons, accept-checkpoint/accept-review-and-continue evidence, revise-item reasons, a continue checkpoint's remaining_work, an amendment's change, reason and human words, and a completion's exact nonempty human_decision. All other text stays one line, including completion evidence, unblocker questions, outside conditions, reject-proposal/close reasons, close human_decision, definitions and identities. JSON encodes line breaks as \n. Open with one plain lead sentence; after a blank line use only needed short labelled lists. Returns use Problem:, Fix:, Keep:, Not authorized:, Fails:. Acceptance uses Verified:, Accepted limits:, Next:, Not claimed:. Remaining work is a numbered list in execution order. Preserve exact IDs, criterion/checkpoint numbers and quoted requirements; put digests/file references on one final References: line. Never rewrite history. Human replies use only the lead sentence.

Use current Pinboard native parent task_id/host_id injected by the installed SessionStart hook: actual local session_id and sampled socket.gethostname, refreshed by native SessionStart delivery. If absent, use trusted current local runtime context or read only CLAUDE_CODE_SESSION_ID in this parent's own Bash tool with trusted host. Remote Control links and a possibly stale MCP startup environment are no identity source. Missing trusted context stops attribution; never invent identity or enumerate environment.

For that single diagnosed permission retry, use the current runtime's native permission request when available. Do not invent a permission API or treat a dispatch declaration as an execution grant.

Run the exact repository setup command normally first. Retry only after diagnostics or one cheapest observation proves a permission restriction. Use this runtime's one reviewed retry of that same command/checkout, without another chat approval. Stop and report if approval is denied/unavailable, retry fails, the cause is not permission or remedy changes scope; ask the human to abort, authorize bounded retry/investigation or revise scope/evidence. No repeated retry, cache relocation, global configuration, weakened locks or approval bypass. Preserve the result and continue only after successful setup.
