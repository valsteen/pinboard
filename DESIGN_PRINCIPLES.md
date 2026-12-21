# Design principles

This is the reusable design method for maintainers and coding agents evolving Pinboard. Use it to keep decisions visible, place effects and conversions, choose a typed control-flow shape, and know when structural work is finished. The coding rules come first, then the rules for when to stop, then the method for checking decisions and evidence. [The architecture map](ARCHITECTURE.md) owns the concrete package and runtime responsibilities; this document owns the constraints used to shape and change them.

## Boundaries and data flow

### Optimize for visible decisions

The primary reader must be able to answer what can happen, under which condition, and with which effect. Put those branches in one explicit owner. Move representation conversion and persistence mechanics aside only when their contract remains obvious at the call site.

Preserve independent conditions on neighboring behavior unless accepted scope changes them. Permission for one operation must not enable, disable, or bypass a sibling with a different condition. Test one mixed counterexample where the new behavior is allowed and the sibling remains forbidden.

Keep correlated facts with the type or decision that makes them true. A schema constraint, effect flag, retry rule, or surface classification may be projected from that owner, but must not depend on a second class-name inventory that developers must update in parallel. Preserve genuinely variable correlations as explicit alternatives instead of forcing them into the fixed classification.

Agent-facing schemas, values, and entry points are product surfaces when agents can use them to steer work. Unless a public API or CLI already makes the contract obvious, keep the consumer, semantic effect or deliberate non-effect, and owner discoverable from the definition or direct entry point. Remove a surface that survives only because a schema can carry it. Procedural complexity may sit on the agent side when the human surface stays simple and safe.

### Separate decisions, conversions, and effects

A decision determines whether an operation is legal and what accepted change it describes. It should not read files, issue SQL, obtain time, or depend on a concrete adapter.

A conversion changes representation without changing meaning. Prefer a plain typed function beside the boundary model or in the outer module that knows both representations. It must not acquire resources or perform unrelated work.

An effect reads or changes an explicitly supplied resource. Its signature names that resource and every value that influences the effect. A thematic SQLite function, for example, receives an existing connection and supplied time; it does not secretly open a database or read the clock.

A helper that takes bread and cheese may return a sandwich. It must not also collect the mail, call another service, or decide whether the meal was authorized.

Do not combine these roles merely to save a call. Do not separate them when the new boundary would add more translation machinery than the distinction removes.

### Preserve typed observations and effect provenance

Translate an external protocol into operation-specific typed observations at its owning boundary. Carry the selected resource and operation with each observation so a consumer need not reconstruct provenance. Consumers should receive the distinctions needed for their decisions without interpreting process status, byte framing, SDK objects, or SQL cursors. Preserve missing versus invalid data, duplicate values when cardinality matters, and confirmed effects separately from uncertain effects. A successful write acknowledgment is not proof of durable storage or a verified value; claim the value only after the required readback succeeds.

MCP decodes strict request records and correlates typed results before application use. The Git-config adapter turns Git process and NUL-framed output into typed reads and write acknowledgment; each setting owner validates its values and reports its path and first-use effects. SQLite adapters convert rows and stale-write observations into operation-specific values. These boundaries need their own useful shapes, not one generic result wrapper.

### Leave evidence an agent can diagnose from

Treat logs and diagnostics as agent-facing interfaces when designing or changing an operation. Use stable event codes, a correlation identifier across participating processes, before and after identities, effect and retry disposition, and a short human message. Keep the code catalog at one owner; guidance refers to those codes rather than depending on message wording.

During feature implementation and review, assess each supported caller-visible outcome on the changed path as a fresh agent would, from the context available to its caller. Include success, expected refusal, malformed input, warnings, interruption and uncertain effects where they exist. Establish what happened to the named subject, which values came from the caller or a prior result, whether anything committed, and whether the outcome ends the request or needs another step; for a representative native success and expected rejection, also identify the entry preconditions, the retry or authority limit, and one supported next action or exact current-action lookup. A continuation names a supported action or exact discovery read whose arguments the caller can obtain; unavailable capability or authority requires a precise permission request or human diagnosis. When adding an agent-facing expected failure, make its installed result name the failed resource or condition, truthful effect and retry disposition, and one safe executable next step, exact permission request, or plain human diagnosis. Put that follow-up at the earliest boundary that has the facts. Preserve effect and retry limits, especially after possible committed work, and never suggest replay after a possible committed effect.

Confirm these claims from the advertised result and a focused behavior check. Trace the outcome from its decision or effect owner through the installed presentation. Verify that causes, resource identities, repair instructions and argument provenance survive that projection; a useful inner record alone does not prove a useful response. For native tools, exercise the advertised operation through the real SDK client and its output-schema validation, including an affected preflight as well as the target callback. When a schema change retains supported predecessors, include an exact predecessor that ordinary operations must refuse, and verify the caller receives its schema identities, truthful effects and supported explicit recovery or diagnosis without automatic migration. For new or changed follow-ups, construct and check the advertised next call using only original caller context, advertised results and public contracts. Fixture setup may use internal helpers; consumer request construction must not use them to manufacture otherwise unavailable inputs. Use a fresh-agent scenario only when this deterministic evidence leaves a real route ambiguity.

This review stays within accepted scope. It does not authorize new recovery behavior, a repository-wide audit, or a command-wide rewrite to close one gap.

Provide one diagnostic read that explains selected mode and configuration, versions, unfinished procedures, and recent events. Keep full validation distinct from ordinary reads. Recovery uses ordinary, previewable operations rather than hand-editing storage. Explain which state Pinboard owns and can recover, and which adjacent state it can only warn about or require the human to address first.

Size evidence to the state and effects the program owns. Keep routine diagnostics bounded under a declared retention policy; retain provenance according to its product-owned contract. Exact payload capture requires explicit opt-in because it may contain private data. These design requirements do not turn an assessment into authority to retrofit existing operations. Use the [cross-project agentic-readiness method](skills/repository-readiness/references/agentic-readiness.md) when assessing another repository.

### Make effect contracts locally complete

The caller should be able to determine whether a function can mutate state, perform external I/O, end a transaction, obtain ambient values, invoke caller-supplied behavior, or exit normally with an expected rejection.

Prefer these properties:

- resources and time are explicit parameters;
- transaction opening, commit, rollback, and close remain with one visible owner;
- cross-boundary functions return data instead of invoking callbacks;
- pure mapping functions depend only on their arguments;
- module-level contract text states the allowed effects and the effects it deliberately does not own;
- infrastructure and invariant failures are not silently normalized into ordinary outcomes.

When an optional diagnostic or setting resolver runs before every core operation, review its availability under the narrowest supported permissions. Ask whether a valid off-mode call reaches the packaged callback without creating or syncing a directory outside its selected writable root, and whether an on-mode failure is classified before or after the callback. Keep one representative installed-path check for that boundary; revisit the question when the preflight or permission model changes.

Every internal parameter must serve current behavior, validation, conversion, or a required interface. When a parameter has no such consumer, remove it and any transport-only arguments or resource sampling left in its caller chain. A no-op assignment or explanatory comment cannot justify keeping it.

### Make multi-step procedures previewable, resumable, and explainable

When designing or changing an operation spanning several steps, processes, or machines, return a plan before effects and execute only that exact plan. Bind the plan to its observed identities so changed preconditions reject rather than silently selecting a different procedure.

Give the procedure one commit point. Interruption before it leaves the prior authority valid and usable; interruption after it requires completion. Never leave two authorities, or none, accepting writes without a recorded step explaining the authority state. Durably record each step's produced identity and the next step, and make steps idempotent so a fresh agent can discover where execution stopped and continue safely.

Back up before migration. Keep predecessor data and its backups read-only until a separate human deletion decision, and perform reversal through the same previewable procedure. A procedure does not destroy retained data as an intermediate step. This rule governs data: retiring a migrator or compatibility reader under the compatibility rule in [AGENTS.md](AGENTS.md) removes code, never the predecessor data or backups it produced. Keep the plan, commit point, durable progress, and recovery together at the operation's effect owner; do not create a framework for an ordinary atomic effect.

### Keep resource work proportional to the result

Trace data scope end to end: command input, application selection, domain processing, storage reads and writes, generated projections, and returned output. A focused operation names the subject and relationships its result needs, and no intervening layer widens that selection merely because a complete-state API or convenient aggregate already exists. Reads, comparisons, validation, mutations, and file replacement all follow the same semantic scope.

A result that intentionally describes the current portfolio or complete project may scale with that advertised result. Name that wider scope at the entry point and capability boundary, exclude unrelated retained data, and keep the large dimension as narrow as the result permits. Process large selected collections progressively when practical; if full materialization remains deliberate, record its consequence and reopening condition in `ARCHITECTURE.md`.

Do not make one hot file, hidden cache, log, or projection accumulate without a product-owned retention or segmentation decision. Immutable evidence and normalized rows may grow when provenance is the product requirement, but ordinary work must reach them through keys, bounded pages, or explicit whole-project operations. Tests should grow unrelated retained data and observe that focused operations neither read, rewrite, nor republish it.

For SQLite-backed operations, bound statement count as selected records and relationships grow. Read selected keys with set queries or fixed-size batches, and check query plans separately from statement counts and returned-row scope. A keyed query repeated once per selected record is still unbounded work; an indexed batch that fetches unrelated retained rows is still too broad.

### Put glue at the outer owner

Dependencies point toward policy. Domain code owns product vocabulary and pure legality. Application code sequences use cases through storage-independent capabilities. Adapters implement those capabilities. Interfaces decode external input, compose concrete implementations, and present results.

When an operation genuinely needs two layers, the outer layer that already knows both owns the conversion or composition. Do not make both inner layers import each other, and do not create a shared module that makes every participant own the cross-dependency.

### Resolve configured resources once

A configured location or concrete effect capability is part of an operation's input even when every current installation happens to use the same value. Repeating a path literal or reconstructing the same adapter in several consumers creates an unnamed ambient dependency: each site can drift, tests can accidentally exercise a different resource, and the real composition boundary becomes difficult to see.

Resolve deployment layout once at the nearest stable outer boundary, construct each effectful capability once for its invocation and lifetime, and pass the exact value inward. Inner workflows receive the narrow configured path, store, repository, connection, or protocol they use; they do not rediscover it from a broader root or instantiate a concrete replacement. State-independent routes should not construct stateful capabilities at all.

Prefer ordinary required parameters and a small immutable configuration record. Do not introduce module globals, mutable singletons, service locators, registries, optional dependency parameters, default constructors, or a dependency-injection framework. Split the composition only when collaborators genuinely have different lifetimes or owners, and keep that distinction explicit at their caller.

### Constrain composition fan-out

Being outermost permits a dependency direction; it does not justify collecting unrelated work. Keep the process entry point as a small composition root that owns only complete input decoding, one exhaustive route, and final result presentation. Put each cross-layer workflow in a thematic outer module named for the use case it composes.

Judge fan-out per module as well as per layer. A thematic composition module may know several concrete collaborators when all of them serve one visible operation. It becomes an architectural octopus when it owns unrelated command families, conversions, resource lifetimes, or presentation rules merely because it is allowed to import them.

Keep composition modules acyclic. Prefer direct module-qualified calls so navigation reveals the exact owner. Mechanically constrain the entry point's outward dependencies and the interface package's cycles; do not rely on directory placement as proof that the graph is clear.

Keep the production dependency graph mechanically checkable. Move uninstalled experiments to test-only prototypes rather than granting production code a reverse dependency for a hypothetical consumer.

## Types and control flow

### Make expected exits explicit

Use a typed result for outcomes a caller can act on: rejected command, proposal, or dispatch input; unavailable action; missing selected work; stale compare-and-set; or rejected lifecycle transition. Command, proposal, dispatch, domain, and state-machine rejection families are typed results, never exceptions, even when parsing observed them first.

Parsing, deserialization, and structural or canonical validation after deserialization may raise typed exceptions locally while values remain boundary representations. If invalid input is an advertised outcome, the boundary owner catches that exact parser failure and returns the use case's typed failure.

Keep an exception when the nearest contract has no supported recovery or diagnostic decision and execution cannot proceed as designed. Unreadable accepted internal files outside an advertised rejection contract, corrupt persistence, unclassified effects, genuine invariant defects, and programming-contract violations may retain their traceback only when no closed family stands behind the failure. A `match` arm or guard that raises for members of a closed family claims that those members cannot arrive: express the claim by narrowing what the producer declares it returns, return a typed result when the producer can return the case, and stop and report when that narrowing lies outside the current scope. Such an arm stays only as a declared exception at a named decoding or effect boundary. Effect-boundary failures such as SQLite I/O, locking, and filesystem failures can originate as adapter exceptions; convert them to a typed use-case failure at the receiving use case when it assigns effect, retry, recovery, or stable diagnostic meaning. Transaction ownership rolls back both returned failures and exceptions.

Define a custom exception only where the custom-exception gate in [AGENTS.md](AGENTS.md) admits it, and explain in its nearest contract why an exception is needed at that boundary; the conditions above for keeping a traceback do not widen that gate. If the immediate caller would catch it only to reconstruct the same returned failure, return that frozen failure directly in the result alias. A partial publication with known effects returns a typed failure to a caller that classifies those effects. Use ordinary early returns, not fluent result APIs, decorators, or boolean chains.

### Make impossible states unrepresentable

Supported typed code must not encode impossible states as exceptions, result variants, sentinels, fallbacks, placeholder initializers, coupled optionals, or fabricated malformed values. Use concrete records, nominal identifiers, closed unions, and exhaustive matching so invalid construction is rejected statically or has no callable surface.

A clean strict type check proves only invariants expressed by those types. Do not add guards or tests solely for states supported typed code cannot construct. Runtime validation remains necessary for external input, `Any` or cast boundaries, persisted relationships, filesystem and database effects, concurrency, staleness, and infrastructure failure.

Collection contracts follow the owner of construction. Keep `list`, `dict`, and `set` while a local operation builds or mutates them. At a read-only borrowed input, use `Sequence` for ordered access, `Mapping` for keyed lookup, and `Set` for membership. At an owned stable handoff, use `tuple` for order, `frozenset` for membership, and `MappingProxyType` over a private finished dictionary for keyed lookup. Convert once where construction ends; do not copy a borrowed collection merely to give it a read-only annotation. Exact JSON, schema, CLI, MCP, and SQLite representations may retain mutable built-ins where their boundary must construct, validate, or serialize that shape. Do not let those representation types grant mutation authority to a separate decision owner.

Never fabricate required persistence in a read fallback. Absence is valid only when the owning contract says so; otherwise the reader rejects the missing invariant. The schema initializer owns every row required for a valid empty database and seeds it in the same transaction; prove a new seed invariant from fresh initialization, not from populated fixtures.

Validate structured input once in the record that deserializes or converts it. Annotations own field and shape constraints; post-init validation owns same-record cross-field invariants that cannot be declarative. Consumers trust successful conversion. Validate later only when combining independent sources or current external state such as database identity, revision, time, filesystem state, or artifact agreement. Production decodes strict boundary records and converts them to plain domain or application values; it does not reuse direct boundary construction as an internal DTO path.

Outgoing results and internal projections narrow statically instead. A record Pinboard constructs and sends declares only the values its producer creates and carries no post-init check, because such a check either never fires or turns a producer defect into a crash after the work succeeded. When the admissible operations or actions depend on a state, partition the producer and the record by that state: each state has its own record naming only what that state can select, and the producer selects through an exhaustive match on the state, so a cross-state combination fails the type check rather than the request. Generate the advertised schema from those types instead of patching it afterwards. Test such a contract with a producer-to-wire-to-schema matrix: build the facts for every reachable combination of the inputs that select its variant, run each through the producer, its projection and the wire encoding, validate each distinct payload against the advertised schema, and state the reachability rule behind every excluded combination.

Test an invariant at the cheapest owner that can disprove it. Another layer earns a test only for distinct wiring, representation, effects, failure handling, concurrency, or compatibility. The same rule applies to signatures: removing a defensive branch is incomplete while an optional, broad union, general authorization value, or test helper still admits the state. Use separate closed variants when required data differs rather than reconstructing the distinction from nullable fields.

### Expose predicate-shaped types before extending them

A **predicate-shaped type** represents one semantic fact only as a boolean wall over fields of a broader record. **Validation accretion** adds another condition after each forgotten field. These are judgment smells. Lossless generic persistence, transport, export, or presentation remains ordinary record handling until it assigns semantic meaning to selected fields.

Before adding another condition to a multi-field semantic predicate, name the type it claims to prove, its owning boundary, the smallest conversion, and the footprint. Make a proportionate local conversion autonomously. Ask for human judgment when it crosses owners, dependency direction, persistence or wire contracts, public behavior, or broad-change thresholds; present current effect, proposed refactor, footprint and risk, and the smaller fallback.

Convert once at the semantic owner. Every source field is validated, carried into the value, or explicitly irrelevant. Pass closed variants downstream so Pyrefly checks construction and exhaustiveness. Keep runtime checks for external or stored facts, independent relationships, current state, concurrency, and production wiring.

Use each tool only for its guarantee. Pyrefly checks the types expressed after the boundary is chosen. Ruff or an opt-in check may surface a shape but cannot find every semantic consumer. Runtime tests prove observable integration. Semantic review identifies likely sites, judges the boundary and footprint, and challenges omissions; none prevents every workaround.

### Prefer closed, direct Python

For a closed family, use concrete records or flat unions, exhaustive `match` statements, and direct function calls. The source should reveal which variant calls which effect. Choose the dispatch shape by [ownership and failure mode](#choose-dispatch-by-ownership-and-failure-mode).

When a module owns a coherent vocabulary, import the module and qualify its members at use sites. This keeps the owner visible and prevents long member-import lists from disguising cross-module coupling.

Generics and protocols are useful when they preserve exact types across a real reusable boundary; they are not reasons to create one.

### Make exhaustive sites earn their place

Exhaustiveness belongs at an owner that must distinguish a real closed family or convert an independently required wire, storage, or presentation shape. It is not a quota for every layer traversed by that family. After one owner has selected a concrete alternative, pass that typed value directly until another owner has a different decision or representation to own.

Treat all consumers of a shared persisted or protocol invariant as one closed family. An unchanged sibling needs a stated domain distinction or an approved limitation row to justify different behavior. When changing the invariant, test a matrix of the same accepted and rejected values through every consumer, including rechecks. When an upstream verifier can prove a condition, have it issue a witness carrying the checked facts. Callers must never choose a verified or unverified flag themselves.

To measure change amplification, and whenever a command or variant family crosses several production owners, trace one representative supported value from its supported entry point to its effect, then simulate adding one sibling or changing one setting. Record every place a developer must discover and every place they must edit, and record repeated decisions and independently required conversions separately from imports and source size. A site earns retention when it adds validation, policy, protocol conversion, presentation, or an effect; a route enum, conversion table, wrapper variant, or exhaustive branch that only restates an already selected fact is duplicate ownership. Remove a repeat only when one owner already carries its meaning; the cheapest falsifier is a concrete consumer or boundary that still needs the distinction.

Use that result to collapse same-meaning remaps and improve names and direct call paths, and stop at the [fixed point](#collapse-to-a-fixed-point). The target is a navigable closed design: each necessary distinction is explicit once per owner, and a developer can predict the next owner without reconstructing a parallel routing system.

Apply the same ownership test to read paths. When neighboring projections repeatedly scan one collection by the same key to reconstruct the same relationship, build one local explicit index and reuse it for that operation. Keep separate traversals when they answer different questions or when sharing the index would give it a broader lifetime or owner than the operation requires.

### Choose dispatch by ownership and failure mode

The primary hazard is implicit fallback, not dynamic dispatch by itself. For every dispatch site, ask whether the alternatives are closed, whether this owner must distinguish them, where a new alternative should force an edit, and what happens for an unsupported value. Reject catch-all `else` branches, mapping `.get()` defaults, optional handlers, inherited default implementations, and generic registrations that silently accept an unknown alternative. Reject on sight a `match` arm over a closed family whose body only raises, whether it names members, combines them, or is a wildcard, and whatever exception it raises; the `verify-repo` check in `scripts/check_raising_arms.py` rejects such an arm mechanically, together with every `if` guard that tests `isinstance` and only raises `AssertionError`, and exempts only the decoding and effect-boundary arms and guards it lists with their reasons.

Do not replace a closed decision or boundary conversion with a handler registry, reflective attribute access, inheritance-based dispatch, callbacks, polymorphism, or a callback pipeline merely to shorten the branch or reduce the number of exhaustive matches. Dynamic dispatch is appropriate when behavior is genuinely open at runtime or the caller should not know the concrete implementation.

Name a known empty or absent outcome in the closed owner's arm. Return a typed rejection for an expected invalid request. When persisted or independently combined facts contradict the selected operation's invariant, reject them at the owning boundary with the operation, subject, expected and observed relationship, and effect context. Use `case _ as unreachable:` with `assert_never`, never an arm that raises in its place, only after every supported typed alternative is named; the central coverage rule excludes that statically impossible arm from line and branch coverage, while tests exercise invalid states reachable through real boundaries.

| Situation | Preferred shape | Why | Avoid |
| --- | --- | --- | --- |
| Incoming payload, CLI leaf, storage row, or protocol tag selects a closed representation | Decode directly to an exact record or tagged union; use one exhaustive `match` when coupled fields select among records | Validation and completeness belong at the boundary, and a new supported shape must update that owner | General namespaces past the boundary, stringly route enums, permissive fallback records |
| A closed product decision, effect, persistence projection, or presentation genuinely differs by variant | Exhaustive `match` with `assert_never` in that owner | The branch is the readable specification and fails static checking when the family changes | Handler dictionaries, catch-all branches, repeated matches in pass-through layers |
| A selecting site has already chosen a concrete same-shaped command model | Carry inert type metadata or the typed value and use one common operation | Navigation stays direct without restating the closed choice | Executable callbacks hidden in parser state, a second route enum, name-to-name conversion tables |
| Pure in-module code delegates behavior that the caller should not distinguish | Direct method or function call; a small protocol is acceptable when every concrete implementation is explicitly wired nearby | The behavior owner is one jump away and another exhaustive caller adds no completeness | Base-class fallback behavior, reflective lookup, optional callback defaults |
| A library, plugin, driver, or dependency-inversion seam is intentionally open | Protocol, required callback, abstract interface, or explicit registry at one composition root | Dynamic dispatch expresses the supported extension boundary | A default implementation that makes an unregistered or incomplete implementation appear supported |
| A closed key selects inert data rather than behavior | Prefer an enum-keyed total record or exhaustive function when completeness matters; use a mapping only when it is genuinely data-driven and missing keys fail explicitly | Data tables can be clearer than control flow, but Python mappings do not prove totality | `.get()` fallbacks, default dictionaries, a behavior registry disguised as data |

At Python dynamic seams, make completeness observable: protocols declare the required surface, every supported implementation supplies it explicitly, wiring is centralized and discoverable, and unsupported inputs fail at the boundary. Abstract base methods should not provide a usable fallback body. When those properties cannot be seen locally and the family is closed, prefer an exhaustive branch.

## Structure and stopping

### Split by theme and preserve useful symmetry

Group models, conversions, reads, and effects by the product concept they serve. Corresponding layers should use corresponding themes when the responsibilities genuinely match, so a reader can predict where lifecycle, proposal, artifact, or authority behavior lives.

Symmetry is a navigation aid, not a quota. A layer may keep a specialized module when only that layer has the responsibility. Do not create empty or ceremonial counterparts merely to make directory listings align.

Avoid generic `utils`, `writer`, `manager`, and `handlers` modules. A module earns its name from the concept and contract it owns.

Use a module cohesion budget as a review trigger, not a pass/fail metric. At 1,500 source lines or 24 direct imports, inventory the module's top-level responsibilities and import neighborhoods. Split it when two groups can name independent product effects or verbs and each can depend on fewer collaborators. Keep a larger declarative catalog or one closed decision family together when extraction would add re-exports, translation, cycles, or scattered branching. Stop when every remaining module has one thematic owner and another move would increase dependency fan-out.

### Make code and guide tell the same story

Make production code and tests readable by the next coding agent. Names, structure, and local contracts must expose purpose, input provenance, decisions, effects, expected failures, important constraints, and the next owner without author coaching or delivery history. Leave established findings at their owning code or contract, not only in an audit or conversation.

Describe the current supported contract in production code, comments, and public and product documentation, so each stays meaningful outside its delivery history. Explain what happens now in terms a new reader can use without knowing a removed workflow or the change that introduced the current one. Keep implementation-plan task or checkpoint numbers, attempt names, milestone labels, and speculative future file paths in private planning artifacts. Keep historical explanation only at a named supported compatibility or migration boundary, decision record, or evidence artifact with a real reader; identify the retained responsibility and its removal condition where one applies.

Repair misleading names and hidden control flow before adding prose. Comments are for verified invariants or reasons structure cannot express. Dynamic dispatch, selection tables, callbacks, and exceptions must reveal their wiring, supported alternatives, and exits at the responsible owner; preserve a genuinely open boundary. Consequential unresolved intent stays a human question, not a documented guess.

Reviewers trace the changed path's purpose, decisions, effects, and exits from local implementation and named authorities. Tests name the observable guarantee and violating regression. Prefer fixed inputs and behavioral outcomes; interaction counts require a supported requirement that depends on those interactions and must not preserve obsolete production work.

The product overview and one representative implementation path should tell the same ordered story to a computer-literate reader. Use verbs for work and provenance nouns for values. For a state-changing path, the diagnostic grammar is: decode an exact command, observe context, resolve supplied claims into a requested change, reread locked state, decide legality, project the accepted change, commit it, refresh replaceable views, and present the result. Omit absent stages and combine stages one owner genuinely performs.

Keep distinctions that answer different questions visible. An observed snapshot is not locked state; a supplied claim is not resolved authority; an accepted decision is not a durable commit; a failed view refresh does not undo authority; expected rejection and infrastructure failure leave differently. Names, composition, and resource boundaries should reveal these facts before comments or type inspection.

Names are behavioral promises about provenance, timing, success, durability, authority, and demonstrated capability. Change misleading internal names directly. Stable public, wire, schema, storage, history, or compatibility spellings require truthful boundary translation or an explicit migration or versioning decision. Product and personal identities require human disposition. Keep a naming problem and its reading cost visible until disposition and safe reopening are explicit.

Use named arguments and role-specific names when same-shaped values cross a meaningful boundary. Split a multi-stage function only where the pieces own clear verbs, inputs, effects, and exits; do not manufacture a workflow framework merely to regularize the sequence. Function length, smell categories, and split-by-default style are weak prompts. Restructure when sequence, effect boundary, or next ownership becomes easier to predict, and keep a cohesive longer function when splitting would scatter one responsibility.

Review guide and code in both directions. Change whichever tells the less accurate story until vocabulary, order, effects, and exits agree. A fresh reader should be able to trace one real path from the overview; if not, repair the earliest misleading owner: code first, current-story documentation second, recurring contributor guidance last.

Ordinary delivery uses one representative path. Repository Readiness offers the stronger repository-wide lens only when explicitly selected: enumerate every supported runtime, agent, documentation, tooling, packaging, CI, and test-evidence surface; derive each distinct narrative shape; reconcile code and documentation; give each shape a plain-language trace and the sibling simulation in [Make exhaustive sites earn their place](#make-exhaustive-sites-earn-their-place); close its eight semantic receipt categories; then repeat the inventory once. A repository-wide claim requires that fresh pass to find no new candidate.

Story ambiguity does not authorize behavior change. Check accepted requirements, observable tests, and consumers; when intent remains unresolved, name the product question and prefer behavior-preserving structure or vocabulary. Stop ordinary work when the representative path is coherent, matching siblings use the same grammar, and another refactor would only restate a distinction or add ceremony. Use the complete-surface fixed point only for an explicitly selected repository-wide pass.

### Budget durable explanation

Reader attention is finite. When adding durable documentation, first identify the reader, the decision or action the material supports, and its smallest authoritative owner. New material should replace, consolidate, or displace lower-value detail at that owner rather than accumulate beside it.

In visitor-facing prose, dialogue, and diagrams, describe goals, saved changes, review results, and choices in ordinary language. Use workflow terminology only where an exact technical distinction needs it.

Net growth is justified only when a genuinely new reader need has no existing owner. An exhaustive hybrid document such as the architecture map or this design method preserves every operative semantic distinction, not every paragraph accumulated while discovering it. Semantic completeness may require detail; it does not require repeated rationale, delivery history, or locally complete inventories at each consumer. The document's length follows what its readers need. When `verify-repo` flags a long paragraph in a hand-written top-level guide, split the paragraph and preserve every operative distinction.

Stop when the reader can make the supported decision from one authoritative account and further removal would hide a necessary distinction. Reopen the document when behavior, audience, ownership, evidence, or a material limitation changes; ordinary desire to add context is not enough.

Give each README section a distinct visitor job; whether material belongs in the README at all follows the README rule in [AGENTS.md](AGENTS.md). Move operational procedure to its narrower guide or installation owner. Recheck placement when a section repeats another reader job, promises more than current use supports, or hides a material tradeoff.

### Collapse to a fixed point

Use a reversible pilot before applying a new decomposition broadly:

1. Identify the decision surface and one repetitive family around it.
2. State the proposed function and module contract, including hidden effects it forbids.
3. Move the smallest representative family and preserve observable behavior.
4. Measure the result on the [independent axes](#evaluate-the-result-on-independent-axes).
5. Stop if the extraction duplicates legality, adds dynamic indirection, or makes the effect contract harder to see.
6. If it succeeds, apply the same ownership rule to every matching family.
7. Recompute producers, consumers, imports, callers, dead variants, tests, and documentation after each collapse.
8. Recount every affected closed family. Treat a one-member vocabulary or variant hierarchy as a cleanup candidate: replace it with the concrete value or result it now represents unless an independently owned external or persisted contract requires that exact singleton shape.
9. Repeat until a fresh pass finds no matching residue.

Stop when another fold would erase a product distinction, scatter one exhaustive decision, create a generic dumping ground, or add more conversion machinery than the invalid states, repeated decisions, or repeated ownership it removes.

Duplication matches prompt an ownership review, not automatic consolidation. Share repeated behavior only when a reversible pilot gives a real decision, invariant or conversion one clearer owner. Do not move code across an ownership or layer boundary merely to lower the count, and do not abstract independent tests, required boundary shapes, or exhaustive closed-family branches merely to silence the detector. Retain an exact independently reviewed occurrence when sharing would weaken a required boundary shape or couple independent decisions. Name the concrete owners, required distinction and falsifying evidence; recompute the matched occurrences and direct residue after the last fold. Byte certification preserves that reviewed occurrence identity, not the truth of the semantic judgment.

### Evaluate the result on independent axes

Do not use one metric as a proxy for architecture quality. File size, total lines, function length, imports, and duplication counts are separate signals, not objectives; a reduction helps only when it concentrates real alternatives or removes repetition without hiding control flow. Never trade clear layer ownership for a smaller function or a lower count. Report at least:

- where the core decisions are and how many places own them;
- which expected outcomes are explicit result paths;
- which boundary conversions remain and where they live;
- production dependency direction and import fan-out;
- source lines by thematic owner and in total;
- observable behavior, concurrency, rollback, and fresh-reload evidence.

A successful change may reduce the orchestration file while increasing explicit result propagation. That trade is acceptable only when the new lines make control flow or ownership clearer and no smaller plain-Python expression preserves the same guarantees.

## Decisions and evidence

### Validate the premise before changing the rule

When a rule blocks apparently valid work, first verify that the information reaching it accurately represents the situation. Trace what changed, what the decision considers, and what relevant information was omitted or lost.

When a consequential constraint or surprising change footprint shapes the explanation, establish its provenance before proposing a larger remedy. Use the smallest source, invocation, history, or observation that can settle the relevant relationship:

- Identify the actually selected value, executing invocation, resource, and scope: one operation, one turn, or the whole workflow may have different constraints.
- Locate the owner that enforces the constraint and trace how the selected value reaches that effect. A declared setting or instruction alone does not establish actual enforcement.
- Recover where the policy was introduced. Reused execution components do not make a wrapper's added policy inherited; Git addition status and equal values do not establish origin either.
- Identify the accepted human, project, or runtime authority for that policy. Apply the same check to human and agent decisions; an earlier summary is a claim to verify, not substitute authority.
- Separate the configured constraint from its observed consequence. Correlation in time is not cause until evidence connects them, and a prepared change establishes nothing about its destination until its application is verified.

Keep unavailable origin, authority, enforcement, or cause unknown. Once the premise is corrected, use existing authority for the supported next step and surface only a remaining consequential choice, such as an unapproved cutoff that would truncate the agreed outcome. Stop tracing when the evidence settles that decision; this is not a general history inventory or runtime-tracing requirement.

Correct an incomplete or misleading representation at its owner. Change the rule only when the accurately represented situation demonstrates that the rule itself is wrong.

Include the information needed for the decision—not everything indiscriminately. A checksum, label, or status is evidence about what it represents, not proof that the representation is sufficient.

Before relying on an identity, summary, label, or status to authorize an effect or establish equivalence, name the decision it supports and the distinctions that decision requires.

Challenge the representation with two valid situations that produce the same represented value but require different decisions. Vary relevant surrounding context, not only the information already included in the representation. If such a pair exists, correct the representation or make the missing relationship explicit at its owner before relying on it.

For an enforceable invariant, retain the counterexample as a behavioral regression test. Keep the challenge focused on the changed decision boundary; it does not require an exhaustive search of unrelated states. Derive every expected decision from the supported contract, independently of the representation or implementation under test. A test may take canonical settings as inputs, constructing its cases from the selected setting, but must not call the implementation under test to manufacture its expectation. Independently owned scientific, spending, external, historical and deliberate fixture contracts retain their authority. Equal values are leads, not proof of shared meaning.

### Carry context in a semantic scaffold

When context must survive several reasoning stages, prefer a strict semantic scaffold. Give outcome, provenance, scope, non-goals, acceptance criteria, reviewed sources, verification, and remaining work stable places when those distinctions matter. Validate shape, references, identity, and canonical bytes without claiming that structure proves semantic truth.

Use that context to propose affected code, documentation, architecture, and principles. Reviewed authorities and coverage should reveal likely owners without an exhaustive repository scan; read outward when changed meaning exposes another owner. This mapping remains judgment, confirmed by human acceptance and independent review. Add a hard-coded impact map only for a repository-owned deterministic contract, never as a second source of truth.

### Keep one supported reality and canonical name

Machinery is supported only when it traces to a current product root and a real producer and consumer, supported persisted data or an external protocol, or one explicit retained exception. A declaration, textual reference, test, serializer, schema, comment, shared word, duplicated vocabulary, or line count is evidence to inspect, not proof that the machinery belongs or is defective.

Give one durable concept one canonical owner and name. Preserve different complete names for genuinely different product roles, including source and target, affected and replacement, supplied and resolved, observed and locked, current and historical, or input and accepted output. When an independently required wire, storage, presentation, or compatibility shape uses another spelling, keep one named exhaustive conversion at that boundary rather than spreading the duplicate vocabulary through the domain.

Trace a candidate to its supported root, actual producer and consumer, retained data or protocol responsibility, accepted authority, and cheapest falsifying observation. Keep relational roles and nominal identities distinct when their consumers need them. Remove repeated enforcement only when an earlier owner guarantees the same fact; checks combining independent sources or current state have a separate responsibility. Measure change amplification with the sibling simulation in [Make exhaustive sites earn their place](#make-exhaustive-sites-earn-their-place). Investigate and Plan's [structural consolidation and semantic ownership](skills/investigate-and-plan/references/structural-consolidation.md) and [evidence and tracing](skills/investigate-and-plan/references/evidence-and-tracing.md) own the shared audit and tracing lenses, while Slop Cleanup's [reachability inventory](skills/slop-cleanup/references/reachability-inventory.md) owns the applied cleanup inventory.

A retained exception names its present responsibility and falsifiable reopening condition. An independently required translation, supported retained data, independently changing external consumer or protocol, or accepted product or assurance obligation with a current consequence can justify it. Historical intent, possible future use, analyzer limits and test-only reachability cannot. Keep consequential unresolved decisions open; finish an audit only after its fresh declared-root inventory has no new in-scope selectors and every candidate has a supported disposition.

### Make architectural limitations explicit

Treat a limitation as an implemented constraint or operating assumption with a practical consequence, not as a synonym for every tradeoff or possible improvement. Classify the condition before deciding what to do:

- An **existing limitation** is already present. Preserve its current architecture entry and prior acknowledgement without interrupting the human again unless this change materially alters its consequence, affected boundary, or reopening condition.
- An **introduced or widened limitation** is created or made materially more restrictive by the proposed change. Evaluate it before implementation, even when the requested feature itself is already authorized.
- A **defect** violates accepted behavior, an invariant, or a supported contract. Fix or report it as a defect; do not relabel broken behavior as a deliberate limitation to obtain acceptance.
- A **speculative risk** has no evidence-backed effect on a supported path. A case constructed in a disposable fixture and never observed in a supported layout stays speculative even when it reproduces. Keep it out of current architecture and mandatory work unless an observable trigger turns it into a real decision.

A limitation is material when its consequence meaningfully changes supported scale, resource growth, correctness, durability, compatibility, deployment, platform support, trust, or the cost of removing a foundational constraint later. Use concrete evidence and the supported product boundary; do not invent numerical thresholds or adversarial scenarios.

For trusted-local filesystem work, distinguish an ordinary caller or environment error from a hand-corrupted filesystem entry or a compound failure involving an unrelated path. A fixture can use a supported path name and still model an unsupported condition. When the OS, Git, or SQLite rejects that unsupported condition without mutating state, record it as an observation. A real incident on a supported path is the basis for reconsidering per-tool prechecks, degraded fallbacks, or synthetic symlink matrices. Ordinary errors such as a wrong or uninitialized root, a missing selected file, or a deleted working directory still need their supported handling and tests. Evaluate broken links at the shared adapter that owns the selected path.

Before choosing a local remedy, trace the proposed change to the foundation that creates the pressure. A patch that preserves, masks, or deepens an unacknowledged material limitation still requires the architecture decision even if its own diff is small; fixing one symptom does not settle the foundation that produces it. A genuinely bounded local correction that leaves the foundation and its consequences unchanged proceeds without a checkpoint.

A guard against a scenario outside the supported boundary widens the product obligation. Bring it to the human for the same architecture decision as acknowledging a material limitation before adding the guard.

When a proposed change would introduce, widen, preserve, mask, or deepen an unacknowledged material limitation, the task that owns the outcome pauses before implementation and presents the decision in this order:

**Architecture checkpoint**

1. State the concrete current and proposed behavior, affected supported paths, operational or maintenance consequences, and observable reopening condition.
2. Distinguish what the decision enables from what remains outside accepted scope.
3. Give a recommendation and its evidence.

**Practical consequence: state plainly what accepting this exact limitation means for the product and future work.**

Ask a familiar approval question about that exact decision, such as “Do you want me to proceed with this limitation?” An ordinary explicit answer is sufficient; never require the human to repeat a legalistic acknowledgement phrase. Silence or generic authority for the surrounding task is not acceptance. Approval covers only the stated limitation and does not authorize adjacent features, hardening, or cleanup.

Once accepted, record the limitation as current truth in `ARCHITECTURE.md` in the same candidate that implements or preserves it, including its consequence and reopening condition. Keep the reusable method here and automatic routing in `AGENTS.md`; do not duplicate the limitations inventory or full procedure in those layers. Reopen an accepted limitation only when its recorded consequence or trigger changes materially.
