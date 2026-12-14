# Evidence and tracing

Use this reference when a claim rests on mocks, reconstructed fixtures, or narrow tests, when a command or closed-variant family crosses several production owners, or when interacting conditions govern neighboring operations. Apply the target project's own design authority when one exists; this reference stays self-contained when none exists and requires neither Pinboard nor another skill.

## Check what the evidence proves

For a cross-owner support or validation claim, first name the decision, its independently owned expected outcome, and the available evidence. Supplied snippets support an assessment of the described path; unrelated repository reads cannot establish that path's execution.

Trace one representative value from the supported entry point and actual producer to the consuming decision. Name the relevant effect owner and phase. Include the saved representation and fresh reader when the claim depends on persistence or later consumption. Keep the trace within the accepted claim.

Choose the cheapest opposing observation that could change the decision:

| Available evidence | What it establishes | What it bypasses / cheapest falsifier |
| --- | --- | --- |
| Caller mock | Caller handling of a supplied result | Actual effect contract: control the external effect through its phase owner and inspect surviving evidence at the consumer. |
| Reconstructed fixture, strict decoder, or pure arithmetic | Its declared shape or independently expected calculation | Producer and cross-owner agreement: exercise the actual producer only when the claim needs that relationship. Deliberate historical fixtures remain valid for their narrower claims. |
| Individually valid records | Each record's validity | Composition: combine valid inputs whose run, input, scenario, or other required identities disagree. |
| Equal replies or summaries | Equal presentation | Observation projection: hold the reply equal while varying the relevant observation, then inspect the consuming input. |
| Returned paid response followed by publication failure | A paid effect already occurred | Contrast setup failure before any paid call. Follow known, unknown, and absent usage through the supported accounting consumer. |
| Reader without a current writer | No current writer identified in the assessed path | Supported persisted data or external contract may still require the reader. Retire only when governing authority releases that responsibility; test-only seeding does not decide it. |

Use an existing regression when its actual path and assertion cover the distinction. Classify evidence as constructed boundary evidence, actual-path controlled evidence, runtime observation, or unresolved. Keep expected effects independent and control external work. This method grants no live effect, new guarantee, whole-repository scan, or paid evaluation.

Stop when the named claim is supported by its actual owners, falsified, or explicitly unresolved. Route a reproduced defect to its implementation owner and a consequential missing product decision to the human. Do not compensate for a known defect with more guidance or extend a narrower passing check into assurance for an unexercised path.

## Trace one supported value

Choose a representative command or variant with a real production entry point and effect. Follow it through boundary validation, product decisions, representation conversions, effects or persistence, and presentation. At every site, classify the owned responsibility or mark it as same-meaning pass-through or remapping. Names, imports, and direct calls should make the next owner predictable.

Repeat for another family only when it has a distinct routing shape, such as state mutation versus read projection or direct versus borrowed authority. Stop adding traces when a new shape exposes no new owner category. After a concrete alternative is selected, carry the exact typed value directly until another owner has a different decision or representation to own.

## Simulate one sibling change

Choose one plausible sibling with the same boundary and lifecycle shape. List every site that would need an edit. Count discover-and-edit sites, repeated decisions, and independently required boundary conversions separately from imports and source size.

Keep a site when it owns validation, policy, an independently required representation conversion, an effect, persistence, or presentation. Fold a site when it only repeats a selection made earlier. Test any proposed consolidation with the cheapest counterexample: a real consumer whose responsibility differs. Preserve nominal distinctions when another consumer or protocol genuinely distinguishes them.

Keep exhaustive branching where a closed boundary or owner genuinely distinguishes the family. Use direct calls or a required protocol when the caller should not distinguish implementations. Use dynamic dispatch only for a deliberately open family with one visible wiring owner, an explicit required surface, and explicit failure for missing support. Do not hide incomplete handling behind a catch-all, mapping default, optional callback, inherited implementation, or fallback handler.

## Preserve independent decision gates

Use this method when a change extends behavior whose availability or effect interacts with conditions on the same or neighboring behaviors. Before editing, enumerate the relevant existing conditions, such as permission, readiness, dependency, freshness, feature, or environment checks. Trace the changed behavior and at least one sibling from their decision owner to observable effects. A new permission for one behavior does not relax another condition unless accepted product scope explicitly changes it.

Seek the cheapest mixed counterexample where the new behavior is allowed while an independently gated sibling remains forbidden. When several conditions and operations interact, a small condition/operation table or state/action matrix can make that case visible. Do not impose a matrix or state-machine model on ordinary code with no such conditional interaction.

Preserve the distinction with one focused observable test at the cheapest real boundary, or with the cheapest equivalent static or integration evidence when a test is not appropriate. Stop when each behavior remains governed by its own conditions and the mixed counterexample would fail if the implementation accidentally coupled them.

## Generate routing candidates mechanically

Use this complete-surface sweep only when explicitly running a whole-repository audit. In representative mode, search only the traced family and its sibling for the same signals.

Choose the cheapest available path without changing required coverage:

- **Analyzer path:** use a repository-declared syntax or semantic analyzer when it can enumerate a category completely (such as trivial callable bodies, equivalent match arms, exhaustive pass-through matches, and duplicated branch structures).
- **Language-portable fallback:** for any category left partial or unsupported, use an existing syntax tool or disposable extractor outside the repository to enumerate the relevant constructs across the complete production surface. Save a compact structural ledger (`category | universe method | fingerprint method | roots | universe | fingerprinted | excluded | failures | duplicate selectors | disposition`) in private scratch space so `universe = fingerprinted + excluded + failed` with zero unexplained extraction failures. Build an independent construct-universe denominator before fingerprinting, conserve lexical cues across the complete token stream when no parser is available, and query only duplicate groups, unmatched selectors, and extraction failures into context. Do not add a production dependency or permanent parser for the audit.

Header enumeration, raw search-result counts, representative declaration reads, and semantic spot checks are candidate-generation aids, not evidence that bodies were compared. Keep structural coverage (the reconciled construct universe) separate from candidate precision when comparing a fallback sweep against a richer analyzer: a reconciled universe proves that constructs were visited, not that every smell predicate selected the same leads.

Search the production surface for these signals, verifying each with the trace and sibling simulation rather than treating a signal as proof:

- a route, tag, or enum immediately remapped to a correspondingly named typed value;
- duplicate or near-duplicate exhaustive branches over the same family, or an exhaustive branch whose arms all read the same field or invoke the same operation;
- repeated `match`, `isinstance`, ternary, or membership tests over the same closed family along one use-case path;
- a closed family handled through `else`, `case _`, mapping defaults, inherited behavior, optional callbacks, or a default registry handler;
- single-expression callables that only return one attribute, reapply a constructor, or delegate unchanged arguments;
- the same effect, transition, or presentation choice selected independently by neighboring modes or routes;
- fixture-only production behavior and indirect test access, evaluated under [the test-seam distinction](structural-consolidation.md#choose-explicit-test-seams);
- base and composite protocols whose required members overlap without distinct substitution consumers;
- separate vocabularies with identical members (collapse only when they name the same fact and all current owners interpret it identically; keep nominally separate vocabularies when they prevent cross-family assignment or evolve independently);
- archaeological or misleading names, defaults, versions, and capability labels (for dedicated human-comprehension and name-promise audits, see [storytelling readability](../../repository-readiness/references/storytelling-readability.md); if unavailable, compare what each name claims in ordinary English against its demonstrated responsibility).

Before claiming a whole-repository fixed point, record one separate receipt row (method, exact scope, candidate count and selectors or explicit zero, and disposition) for each of these eight categories:

| Category | Required scope |
| --- | --- |
| Same-meaning remaps and pass-through delegation | Complete production surface and every traced route |
| Repeated traversal and projection scans | Neighboring consumers of each production collection |
| Duplicated mode, route, effect, or presentation selection | Complete production surface for each closed family |
| Equivalent closed-family branches | Every branch over each inventoried closed family |
| Defaults, fallbacks, optional handlers, and inherited behavior | Every closed dispatch mechanism and protocol implementation |
| Fixture-only production behavior and test coupling | Production definitions reached from tests, transitive callees, explicit dependency seams, and indirect test access |
| Base and composite protocol overlap | All production protocols and their concrete substitution consumers |
| Archaeological and misleading names, defaults, versions, identities, and capability labels | Every inventoried production, API, wire, schema, storage, history, generated, presentation, documentation, metadata, and tooling name |

## Example: CLI leaf routing

Suppose one command travels through:

```text
argparse leaf
  -> CliRoute enum
  -> route-to-command decoder match
  -> typed command union
  -> exhaustive command-family router
  -> handler
```

Simulating a sibling command shows that `CliRoute` and the route-to-command match repeat the parser leaf's selection and own no additional validation or product decision. Let the parser leaf carry inert metadata naming its exact command model, keeping a small explicit decoder branch only for leaves whose coupled options genuinely select between multiple command records. Keep the typed command union and the exhaustive command-family router: the union prevents invalid handler inputs, and the router owns a real closed dispatch decision. Do not attach executable decoder callbacks to parser state; that hides construction behind dynamic behavior and hurts static navigation.

The same test can justify superficially repeated work: selecting an advertised capability before decoding its payload and validating it again under a write lock are different observations when concurrency may intervene. Keep both, name the distinction clearly, and remove only remapping that does not own it.

## Evidence and stop condition

After a focused repair, inspect each changed owner and its adjacent producers and consumers for pass-throughs, obsolete routes, or duplicated decisions introduced or exposed by the change, then rerun the trace. Report the before-and-after traces, sibling edit sites, kept exhaustive sites with their owned distinction, applicable sweep receipts, and removed pass-through sites.

In representative mode, stop when a sibling adds edits only at owners with distinct responsibilities and the route stays predictable. In whole-repository mode, also require every distinct routing shape to have an English-only trace and every sweep row above to close with zero new in-scope candidates.
