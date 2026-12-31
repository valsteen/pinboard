# Contributing to Pinboard

This guide covers the supported development environment, repository checks, tests, and packaging. [Architecture](ARCHITECTURE.md) owns system boundaries and module responsibilities; [AGENTS.md](AGENTS.md) owns imperative guidance for coding agents working in this repository.

## Prepare the Pinboard source-development environment

The repository pins [Python in `.python-version`](.python-version) and [uv in `pyproject.toml`](pyproject.toml). Every uv command in this guide is a Pinboard source-development operation run from `<pinboard-source>`. `uv sync` and `uv run` create or use `<pinboard-source>/.venv`; `uv build` may use uv's isolated build environment. None of these commands prepares Pinboard's installed private runtime under `${XDG_CACHE_HOME:-$HOME/.cache}/pinboard/runtimes/<key>/environment` or uses an environment or dependency file from a `<managed-project>` repository. msgspec provides immutable records and strict JSON decoding at repository boundaries.

After cloning the repository or creating a new implementation worktree, prepare both locked development environments:

```sh
scripts/prepare-worktree
```

The command runs `uv sync --locked` and `npm ci --prefer-offline --no-audit --no-fund` from the selected `<pinboard-source>` checkout. Each checkout keeps its own ignored `.venv/` and `node_modules/` directories while uv and npm may reuse their package caches. The checked-in locks make setup repeatable. jscpd is the sole non-Python development dependency. Setup installs it locally with npm. See [the jscpd pin and Node.js requirement in `package.json`](package.json).

This setup is a shell command, so Pinboard MCP pre-approval does not cover it. Cache access or dependency downloads can need filesystem or network approval beyond the selected checkout. Inspect the exact diagnostic first: a missing prerequisite or locked-install failure needs a different remedy from a sandbox denial.

For a diagnosed Codex sandbox restriction during already-authorized setup, request one runtime approval for the exact `scripts/prepare-worktree` command in the same checkout. If approval is denied or unavailable, the retry fails, or the cause needs investigation, stop setup and return the diagnostic for a human decision. Do not relocate caches, change global settings, weaken locked installation or keep retrying. Claude's Bash permissions and sandbox controls are separate too; [installation troubleshooting](INSTALL.md#setup-commands-ask-for-cache-or-network-access) explains the scoped remedies and the distinction from installed-runtime preparation.

## Run the checks

After preparation, use the change-based checks for local work.

```sh
uv run --locked python -m scripts.verify verify-changed
uv run --locked python -m tests.runner tests.test_runner tests/test_verification.py
```

[`scripts/verify.py`](scripts/verify.py) compares committed changes with the merge base of the local `origin/main` reference and adds staged, unstaged, and non-ignored untracked paths. Pass a different local Git ref after `verify-changed` when needed. The receipt reports the changed paths, which checks ran or were skipped, and why. An unavailable Git comparison fails the command.

Changed paths run `verify-repo`. Python and type-check environment changes add `verify-types`. The local runner selects tests from Python imports and known consumers such as architecture checks, skill and instruction checks, and packaging tests. Shared, removed Python, and unmapped inputs can widen to the full runner without coverage. Package inputs select the wheel smoke check. For a known test set, pass module names or test file paths directly to `tests.runner`. The runner uses the same worker pool and defaults to no coverage.

PR CI runs routine full coverage (`verify-tests`) and wheel smoke checks (`verify-package`). Run a full group locally when the changed surface or required evidence calls for it, such as a package build change or a coverage check. Use `verify-all` when you need all of those groups.

Select one group for focused work, or stream all groups in order when debugging:

```sh
uv run --locked python -m scripts.verify verify-tests --jobs 2
uv run --locked python -m scripts.verify verify-all --sequential
```

`--jobs` passes the test worker count to `tests.runner`; omitting it retains that runner's default. Individual groups stream their output. Parallel verification records each group's complete combined output in a separate log within one per-run system temporary directory, prints the paths, and shows failed output with a final result for every group. Sequential verification streams the same output and keeps the same logs. Independent groups finish even when another fails; a failed command stops dependent work within its group, including wheel smoke checks after a failed build. Launch or log failures also fail verification. Temporary logs remain until OS cleanup; no retention duration is guaranteed.

CI runs the groups as parallel jobs. Linux runs every group. macOS runs `verify-package` and `verify-platform`, which runs only the platform-contract test modules named in [`tests/runner.py`](tests/runner.py) without coverage; main-branch updates run the full `verify-tests` on macOS instead of `verify-platform`. A macOS-only regression outside those modules therefore first shows up after merge. `verify-all` leaves `verify-platform` out because `verify-tests` already covers it. Repository verification gets full Git history for comparison with `origin/main`, and CI displays the raw native duplication report even on failure. The sensitive advisory duplication scan remains available separately below. Complete verification can need network access for the existing Claude manifest validation and isolated uv operations; it does not promise offline execution.

`scripts/check-types` runs strict Pyrefly, its 100% strict production type coverage check, and `uv check --locked` in that order. CI runs it on Linux. The entry stops on the first failed check; run the later commands separately when diagnosing an earlier failure. It is a developer command; worktree preparation only installs dependencies.

ty is a locked development dependency. Its configuration checks the same paths as Pyrefly, enables `[tool.ty.project-manager] project = "uv"`, and sets `all = "error"` (enforcing `unsound-yield` globally), with `unsound-return` enforced on `src/**` and ignored outside `src/**`, and `unsound-assignment` ignored. The rationale, upstream references, and reopening condition live beside those settings in `pyproject.toml`. Generic `type: ignore` suppression and ignore-file exclusions stay disabled within the checked paths; equality and generic narrowing remain conservative. `uv check` is experimental in the declared uv version. Diagnostics make the command fail; keep a failing strict baseline visible rather than suppressing errors or making CI advisory.

A `No Python files matched patterns` result from `pyrefly check` is a misconfiguration, not a pass.

The repository uses `unittest`. The metadata validator is the supported check for plugin and skill discovery consistency. `HOW_IT_WORKS.md` and its diagrams are generated from `docs/how_it_works/`; update their sources and rerun the renderer instead of editing the generated guide directly.

To change an instruction rule, edit its Markdown owner in `skills/pinboard/sources/`. When several documents need the same rule, compose one shared owner into them instead of copying its text; `scripts/validate-metadata.py` rejects copies. Update [the instruction source map](docs/pinboard-guidance-classification.json) when owner references, consumer relationships or implementing-test links change. Run `uv run --locked python scripts/generate-instructions.py`, then `uv run --locked python scripts/validate-metadata.py`. Review the owner diff and affected generated documents.

### Use the locked ty in PyCharm

Prepare the source checkout opened in PyCharm with `scripts/prepare-worktree`, then select its `.venv/bin/python` as the project interpreter. Verify the installed version from that checkout with `uv run --locked ty --version`.

In current PyCharm, open **Settings → Python → Tools → External Tools**, enable ty, and set its **Executable Path** explicitly to that checkout's `.venv/bin/ty`. Older versions expose **Python → Tools → ty** with an interpreter lookup option. Use the prepared interpreter there. This keeps the editor on the locked version instead of a PATH or uvx fallback. An environment marked “Not installed” means that selected checkout has not installed ty; prepare that checkout rather than using the IDE's global “Install latest” action. See [PyCharm's Python tools settings](https://www.jetbrains.com/help/pycharm/lsp-tools.html).

The executable and project rules are shared; editor dependency-graph diagnostics additionally require ty's experimental uv integration. Selecting `.venv/bin/ty` alone does not establish that PyCharm enables it. Use `scripts/check-types` for the authoritative complete local/CI check; see [ty's editor uv option](https://docs.astral.sh/ty/reference/editor-settings/#experimentaluseuv).

## Design tests around coherent behavior

Design a test around one behavior or coherent journey, with multiple useful assertions that explain its outcome. Use named cases and `subTest` labels when they improve diagnosis. Keep unrelated behaviors separate; fewer test methods is not a goal. A failed prerequisite or failed restoration must stop dependent checks rather than let them run against an invalid world.

Before adding or refactoring tests, inspect existing support and choose the smallest safe fixture, server and session lifetime. Reuse setup within a coherent scenario when its contract allows it, and register deterministic cleanup with context managers or `unittest` cleanup support. Existing patterns include:

- [`tests/native_support.py`](tests/native_support.py) shares one unconfigured process `MCPServer` and lazy SDK `Client` session across tests by default through `shared_native_tools`, `call_advertised_tool`, `advertised_reply`, `validate_advertised_result`, and `call_native_tool`. The shared client opens on the first advertised call and reuses cached JSON Schema validators across the worker process while exercising full advertised output-schema validation, and `call_native_tool` exercises the direct server boundary. Construct an isolated server, single-worker executor, and client session via `native_tools(reason)` only with an explicit `IsolationReason` (`IsolationReason.CONCURRENT_EXECUTOR` for concurrent or re-entrant requests that would contend on one `BoundedExecutor`, or `IsolationReason.CLIENT_NEGOTIATION` for custom `Client` transport-mode or host-profile handshakes), or call `mcp_server.create_server` directly when testing server startup, capture, or diagnostics.
- [`CheckpointFixture`](tests/checkpoint_support.py) binds the shared module-level `call_native_tool` and `call_advertised_tool` capabilities by default while copying the worker's base Git repository and initializing an independent SQLite ledger per fixture. Tests that exercise advertised transitions through `CheckpointFixture.call_native_tool` (such as [`test_pause_decisions.py`](tests/test_pause_decisions.py)) replace that field with `call_advertised_tool` on the shared session rather than opening a per-test server.
- The paging journey in [`test_brief_sources.py`](tests/test_brief_sources.py) keeps one real SDK session per isolated source case, checks every page and rejection, and closes the session before executor shutdown. Preserve fresh-process, stdio and fresh-client coverage wherever startup or isolation is the guarantee being tested.

Keep independent committed, rejection and failure worlds independent. Reuse a mutable world only when each case proves its clean precondition, restores the exact relevant state even on failure, and verifies restoration before another case starts. Do not default to state shared across tests or combine unrelated tests to save setup. Retain every relevant behavior, assertion, rejection, recovery and integration check; a faster direct call or schema shortcut cannot replace required SDK or stdio evidence.

Match verification to the change. Ordinary test additions need the relevant behavioral checks, not a new benchmark ritual. For a material setup or performance refactor, compare the same scenarios and checks before and after under matching awake, instrumentation and concurrency conditions, and compare exact production line and branch coverage. Explain any difference rather than relying on a coverage percentage. Report focused timings separately from parallel full-suite timings; a focused improvement does not establish a suite-wide speedup. Keep elapsed-time measurements out of unit-test assertions, and use deterministic clocks and controlled coordination for behavior tests.

[`tests.runner`](tests/runner.py) splits multi-method modules above `MAX_METHODS_PER_TARGET` into balanced method chunks across persistent worker processes and reports each module once when its last chunk finishes. Keep process-wide setup local to its tests and restore it during cleanup. List modules that require a fresh interpreter in `ISOLATED_MODULES`.

Add a test module to `PLATFORM_CONTRACT_MODULES` in [`tests/runner.py`](tests/runner.py) when its tests depend on operating-system behavior, such as file locks, SQLite contention, link or path resolution, signals, child processes, shell scripts, Git or installed plugin entry points. Pull requests run only those modules on macOS.

## Diagnose Pinboard invocations during contributor work

When the local board is confusing, request one structured diagnosis:

```sh
scripts/pinboard --project-root CHECKOUT --work-root WORK_ROOT diagnose --json
```

The command resolves the selected roots, validates the full project, and reads the project trace configuration without changing it. Its result includes:

- the installed version, SQLite schema, and runtime indicator when supplied;
- root selection mode, trace configuration path, and project trace mode or why it could not be observed;
- unfinished work, the ten most recent transition receipts, and any validation errors.

Validation checks accepted artifacts and generated views as well as the ledger, so this explicit read can take longer as retained history grows.

When a result or trace contains an unfamiliar code, `scripts/pinboard code-catalog --json --code CODE` explains its installed meaning and generic recovery. Run `scripts/pinboard code-catalog --json` to list the codes. These commands use the checkout prepared above. The returned result's resource, effect, retry, and exact next step take precedence over catalog guidance.

An initialized selected work root gets a `contributor-traces.config` Git config file on its first MCP invocation or first CLI call through `scripts/pinboard` on a prepared runtime. The default shared `.pinboard` work root is Git-ignored; an explicit work root keeps the setting and traces inside that exact root. Pinboard creates an absent file privately at mode `0600`, writes a missing project mode through a key-level Git config operation, then reads the stored mode. Existing item overrides and explicit modes remain. Its explicit default is:

```gitconfig
[pinboard "unsafe_persist_exact_pinboard_traces"]
    mode = off
```

Change the project `mode` to `on` to capture MCP calls and CLI calls made through `scripts/pinboard` without adding capture arguments to each call. A CLI call on an unprepared runtime, a direct call to the installed `pinboard` entry point, a call whose `--project-root` is not an existing directory, and a call whose process dies hard leave no trace. Add `[item "my-item"]` with `mode = on` or `mode = off` to override that project value; `mode = inherit` follows it. A call without an identifiable item uses the project value. Linked worktrees using the default work root share one setting. An explicit work root has its own setting, even when another root in the same repository has tracing enabled. Edit either value while work continues; the next supported invocation reads it again. Restore project `mode = off` or remove an item override to stop future automatic capture.

CLI trace setup rejects the same failures before the target runs: it exits with status 64 and its stderr names the settings resource, operation, settings effects and repair. MCP trace preflight rejects settings or destination failures before the target call. Its `TRACE_PREFLIGHT_FAILED` result names the observed failed resource and its recovery. Invalid modes or keys require correcting the named settings file; a settings read permission failure requires read access. When the service directly observes that its inherited working directory is unavailable, restart or reconnect Pinboard from an existing plugin directory before retrying the same request. An ambiguous Git failure retains its original diagnostic and supplies a configuration read command to establish the cause. It does not prove that the settings are invalid. Follow the named recovery and inspect any reported settings creation, acknowledged write or unconfirmed write before retrying; the callback did not run, but auxiliary effects may have occurred.

The name is deliberately blunt: **on means exact values may be persisted with secrets.** Pinboard does not detect or redact them. Set it only when the expected arguments and output are safe to keep on this computer. Automatic files live in the selected work root's `invocation-traces/` directory with mode `0700` and file mode `0600`; Pinboard retains the newest 100 automatic files and removes older automatic files. Check and delete sensitive traces yourself when they are no longer needed. The files are local diagnostic evidence, not accepted ledger evidence, and Pinboard records no environment snapshot. CLI files preserve the original invocation argv, stdout, stderr, and exit status; MCP files preserve strict decoded request and result values, while transport bytes and events before the callback remain unavailable. A failure after the target runs never authorizes replay.

The existing one-off `--capture-evidence ... --safe-to-persist-exactly --` CLI form and dedicated MCP capture startup still work. Those manual captures use the caller's selected destination and retention. During ordinary work on an enabled project or item, investigate consequential Pinboard anomalies using the relevant trace selector. Report the attempted outcome, observed behavior, recovery, confidence, available cost, and precise disposition without pasting raw secret-bearing values. Keep routine successful calls quiet. Fix and verify an actionable issue within authorized scope, or confirm an exact admitted item covers it and has saved priority. If neither authority exists, ask one admission or priority question at the task result boundary.

Run the project-local duplication checks after changing production Python:

```sh
npm run duplication
npm run duplication:ci
```

The intentionally sensitive local scan uses the limits in [`package.json`](package.json). Each match prompts the ownership review in [Collapse to a fixed point](DESIGN_PRINCIPLES.md#collapse-to-a-fixed-point), not mechanical elimination. The [CI checker](scripts/check_duplication.py) defines the CI scan limits and ceiling and rejects new clones relative to `origin/main`. The checker uses inclusive native line counts and deducts only separately reviewed, byte-certified exact pairs. Raw reports retain every match. Lower the ceiling after accepted cleanup reduces the baseline; do not raise it merely to admit new duplication.

Every pull request and main-branch update runs the supported checks on Linux, including plugin and skill validation, and the macOS subset described in [Run the checks](#run-the-checks).

## Evaluate guidance behavior

Drift estimates and behavioral comparisons apply strictly to text Pinboard exposes to consumers: skill sources, tool descriptions, tool result messages and generated instruction documents. Internal repository guidance, such as `AGENTS.md`, `DESIGN_PRINCIPLES.md`, `ARCHITECTURE.md` and this file, is accepted by ordinary review without drift estimates or behavioral tests. Each consumer-exposed guidance change records a drift estimate in its brief or pull request: which replies it targets, what a miss or an over-application would cost, and which neighboring rules it could crowd, contradict or reorder. When that estimate finds a plausible effect on authority, lifecycle, review, safety or other correctness-relevant behavior, or the change rewrites or reorders existing rules, it recommends measuring the change with the behavioral evaluation harness in `evals/behavioral/`; otherwise the same estimate and neighbor review accept it. Unit tests never measure guidance behavior.

Before recommending or running a paid comparison, match the drift estimate's targeted replies and checklist rules to the [shipped delivery scenario sets and coverage boundaries](evals/behavioral/README.md#shipped-delivery-scenario-sets-and-coverage-boundaries).

The harness exports a skills revision, runs a registered scenario set against a Claude Code, Codex, or Antigravity agent, blind-scores every reply with a frozen checklist, compares a baseline with a candidate per checklist rule, deciding on the total and the rules the scenario set declares as targeted, reports a separate tool-use verdict for a change to Pinboard tool text, and totals the spend:

```sh
uv run --locked python -m evals.behavioral export --revision <commit> --dest <exports>/<name>
uv run --locked python -m evals.behavioral run claude --export <exports>/<name> --scenario-set <set> --variant <label> --runs <n> --model <model> --out <out> --worlds <worlds> --cap-usd <usd> [--changed-tool <pinboard tool> ...]
uv run --locked python -m evals.behavioral score --out <out> --cap-usd <usd> [--model <model>] [--scores-per-run <n>]
uv run --locked python -m evals.behavioral compare --out <out> --scenario-set <set> --baseline <label> --candidate <label> [--changed-tool <pinboard tool> ...]
uv run --locked python -m evals.behavioral spend --out <out>
```

A behavioral comparison supports a product or landing decision only when the registered scenario set directly exercises the drift estimate's target behavior, predeclares the expected `targeted_rules`, meets the run-count and full-dollar accounting rules in [CRITERIA.md](evals/behavioral/CRITERIA.md#decision-weight-vs-diagnostic-only-evidence), and rests on facts observable in `ScorerInput` (`replies`, `world.snapshot`, and `hooks_log`). A change to a tool description, tool name or tool result message also names its changed tools with `--changed-tool`, runs on a set whose tool-exercise declaration covers them, and lands only when the [tool-use verdict](evals/behavioral/CRITERIA.md#tool-use-verdict) and the checklist verdict are both improved or no worse. A result from an untargeted regression set (`targeted_rules: []`) that misses the target behavior provides diagnostic evidence only. Preserve a bounded no-change conclusion in that case. Avoid running more paid sessions on the untargeted set, editing `evals/behavioral/data/checklist.md`, or tuning skill wording against held-out scenarios.

[The harness guide](evals/behavioral/README.md) covers Codex and Antigravity runs, the isolation probe, the `ScorerInput` evidence boundary, and the substance assessment. [CRITERIA.md](evals/behavioral/CRITERIA.md) sets the run count per scenario, the improved, no worse or inconclusive decision rule, contrasting-example judge accuracy limits, and the expected cost of one comparison; cite both by path and revision when a guidance change uses them as its acceptance check. Live runs call paid models and are verified on macOS. CI and the default checks only lint, type-check and unit-test the harness.

## Build and inspect the package

Build without workspace sources, then exercise `<pinboard-source>/scripts/pinboard`, the same launcher boundary used from an installed plugin root:

```sh
uv build --no-sources
scripts/pinboard --help
```

The build produces the installed application and plugin command. Pinboard is not a supported Python library, so internal modules and package exports are not public extension APIs.

## Publish plugin builds

Give each changed distributed build a fresh manifest version: `.codex-plugin/plugin.json` for Codex, `.claude-plugin/plugin.json` for Claude Code, and `.antigravity-plugin/plugin.json` for Antigravity. Keep each target's existing version format. The manifest version identifies plugin code; SQLite schema versions belong to the storage contract and advance only when that contract changes.

Publishing a version, refreshing an installation, preparing its runtime and migrating a selected project ledger are separate operations. Follow [installed-plugin upgrades](INSTALL.md#upgrade-an-installed-plugin) for refresh, reconnect and current schema checks. A version bump does not guarantee a running MCP service survives refresh.

## Match verification to the change

Run the checks that own the surfaces you changed. In particular, run the metadata validator after plugin or skill changes, and run the duplication scan after production Python changes. `verify-repo` also runs `scripts/check_persisted_schemas.py` against `scripts/persisted_schemas_manifest.json` to block unbumped transitive mutations to released `pinboard-*/vN` schemas, and runs `scripts/check_file_size_budget.py` against `scripts/file_size_budget_baseline.json` to enforce `src/` and `tests/` file-size ceilings and prevent net growth in grandfathered oversized files, and `verify-tests` exercises the independently produced supported fixture corpus in `tests/fixtures/predecessor_corpus/`. Before landing any persistence, migration, decoder, or validator change, also run read-only temporary-copy `migrate-schema`, `validate`, and `export` checks against authorized boards without mutating any live board. Confirm unsupported predecessor schemas fail unchanged when a compatibility boundary changes. Do not add a second Python dependency manager, test runner, formatter, linter, type checker, or global npm dependency without an accepted repository decision.
