# Install Pinboard

Pinboard supports macOS and Linux. Codex is the primary, stress-tested integration; Claude Code installs the same plugin through its own marketplace mechanism, and Antigravity CLI (`agy`) installs the same repository as a native Antigravity plugin from a local clone.

## Launcher and environment paths

Pinboard uses these terms consistently:

- `<launcher-root>` is the directory that contains `scripts/pinboard`. Direct CLI commands invoke this launcher; the plugin's MCP declaration invokes the same launcher with `--mcp`.
- `${XDG_CACHE_HOME:-$HOME/.cache}/pinboard/runtimes/<key>/environment` is the private Python environment for an installed plugin, keyed by the canonical `<launcher-root>` path plus `pyproject.toml` and `uv.lock`, keeping `<launcher-root>` completely immutable and symlink-free.
- `<pinboard-source>/.venv` is the development environment for a prepared Pinboard source checkout. Repository-owned `uv sync` and `uv run` commands create or use this environment only for Pinboard development; `uv build` may use uv's isolated build environment.
- `<managed-project>` is the repository whose work Pinboard coordinates. CLI callers select it with `--project-root <managed-project>`; native tool requests carry explicit `project_root` and `work_root` fields. Pinboard never uses the managed project's Python environment, `.venv`, or dependency files.

The launcher selects the environment based on its own directory. Use [source setup](#direct-cli-use-from-a-source-checkout) for development or [installed runtime preparation](#the-launcher-says-runtime-preparation-is-required) for a plugin.

## Codex

Add the GitHub repository as a Codex marketplace, then install Pinboard:

```sh
codex plugin marketplace add valsteen/pinboard
codex plugin add pinboard@pinboard
```

Start a Codex task in the repository where you want to use Pinboard and ask:

> Set up Pinboard here and explain how I can use it from one task or several tasks.

The plugin manifest selects `mcp-codex.json` at the plugin root and registers `hooks/codex-hooks.json`. Codex resolves its `cwd` to that root and starts `sh ./scripts/pinboard --mcp`. The connected Pinboard tools take explicit project and work roots for each request; they do not use the client's current directory as a board selection.

Because the Codex plugin bundles `hooks/codex-hooks.json`, Codex may show a plugin hook trust prompt when installing or enabling Pinboard. Both hooks read local `.pinboard` and Git state, write nothing, use no network and fail open. The non-blocking `PostToolUse` hook gives Git sync and PR review reminders on `Bash`. The `Stop` hook can nudge a turn ending once per turn with a flat `{"decision":"block","reason":"..."}` response. Both hooks use caller identity to select attempts on shared branches. [ARCHITECTURE.md](ARCHITECTURE.md#mcp) describes their ownership and reminder rules.

Codex starts [runtime preparation](#the-launcher-says-runtime-preparation-is-required) through that MCP connection. If tools stay unavailable, see [reconnecting](#reconnect-when-pinboard-stays-unavailable).

### Use Investigate and Plan

In a Codex task, invoke `$investigate-and-plan` for a read-only engineering, UX, bug, or architecture investigation and planning pass, or for a diffuse or multi-session open inquiry. For codebase, branch, session, or UX clues, the skill audits primary evidence, clarifies scope and tradeoffs, and produces an active-session handover and follow-up specifications usable with Pinboard or off-Pinboard trackers such as Jira, Linear, or GitHub Issues. For a clear bounded open inquiry, name the result, sources, audience, and output format; the skill begins without requiring an inquiry home or a different outcome, and for a diffuse question it offers a few evidence-grounded results so you can choose the direction.

For an open inquiry that needs later sessions, choose a local home outside the evidence-source repositories. The skill maintains a human-readable note there, and a later task reads it before revising direction or producing another audience output. The note is optional for a bounded request. Keep original sources and private locators under your control.

### Optionally pre-approve Pinboard tools

Codex can ask for approval on individual Pinboard calls even after you authorize the work. With [Auto-review](https://learn.chatgpt.com/docs/sandboxing/auto-review), the reviewer can reject a routine step such as returning a candidate for correction because it treats each round as a new decision.

For unattended work, you can pre-approve the installed Pinboard server in `~/.codex/config.toml` (or `$CODEX_HOME/config.toml`). Keep your existing approval policy and reviewer for other tools. This setting covers **all current and future tools on this server** unless you override them individually. Leave it unset if you prefer Codex to assess calls under its usual policy. With `approval_policy = "never"`, Codex cannot ask for missing approvals.

```toml
[plugins."pinboard@pinboard".mcp_servers.pinboard]
default_tools_approval_mode = "approve"
```

`pinboard@pinboard` is the plugin identity installed by the marketplace commands above. Use your installed identity if it differs. To keep [close](#close-confirmation) and cancellation subject to approval, add these exceptions under an interactive policy. Your configured reviewer handles the requests, which can still be Auto-review.

```toml
[plugins."pinboard@pinboard".mcp_servers.pinboard.tools.pinboard_close]
approval_mode = "prompt"

[plugins."pinboard@pinboard".mcp_servers.pinboard.tools.pinboard_cancel]
approval_mode = "prompt"
```

These exceptions do not cover whole-item completion. Codex settings apply to a tool by name. Submission for review, return for correction and completion all use `pinboard_transition`, so they share one setting. Pinboard still requires your explicit decision to complete an item.

Approving a selected list of tools covers only those names; another or newly added tool still follows the server default. Review existing per-tool settings when prompts continue. See [Codex plugin MCP policy](https://developers.openai.com/plugins/build/plugins#bundled-mcp-servers-and-lifecycle-hooks).

MCP approval controls whether Codex may call the tool. It does not grant filesystem or network access, approve setup commands or Git actions, or authorize an effect you have not requested. Keep the narrow profile below; use the separate [Git approval](#git-actions-you-request) and [setup recovery](#setup-commands-ask-for-cache-or-network-access) when those boundaries need approval.

### Allow routine project-data writes

For normal commands from a primary checkout, create a named [Codex permission profile](https://learn.chatgpt.com/docs/permissions) that grants write access only to Pinboard's repository-local data:

```toml
default_permissions = "pinboard"

[permissions.pinboard]
extends = ":workspace"

[permissions.pinboard.filesystem.":workspace_roots"]
".pinboard" = "write"
```

Remove legacy `sandbox_mode` and `sandbox_workspace_write` settings before relying on this profile because they override permission profiles.

### First setup

The first default initialization adds only `/.pinboard/` to the repository's local `.git/info/exclude`, then creates the Pinboard data directory. Approve that exact initialization once; it needs the narrow Git-metadata write only for this setup. Pinboard does not edit `.gitignore`, and `.codex` remains available for unrelated project configuration.

Linked worktrees share the same repository-local exclusion, so repeating setup remains idempotent. If setup stops after making a durable change, Pinboard reports which surface changed so the coding agent can inspect it before retrying.

### Git actions you request

Keep the narrow profile above and enable approval requests in your Codex configuration:

```toml
approval_policy = "on-request"
approvals_reviewer = "user"
```

When you request a commit, merge, push, fetch, branch change or worktree creation, the agent can request runtime approval for that exact command in the selected checkout. Your request authorizes the intended Git effect; Codex approval separately decides whether the command may cross the sandbox boundary. Approve the exact invocation, including its destination and target, without granting persistent `.git` access or a reusable broad command rule. Worktree creation needs approval for its Git metadata and selected destination; the linked checkout still uses the narrow shared-data rule below.

[Auto-review](https://learn.chatgpt.com/docs/sandboxing/auto-review) is optional: set `approvals_reviewer = "auto_review"` to send eligible requests to a separate reviewer while keeping `approval_policy = "on-request"` and the same profile. It changes who reviews the request, not your authority or the default filesystem and network boundary. With `approval_policy = "never"`, the agent cannot request this approval.

A failed Git command can still have changed a commit, ref, worktree, or push destination. See [Codex Git effect verification](skills/pinboard/sources/native.detail.codex.git-effect-verification.md) for how Pinboard handles failed and denied actions.

### Linked worktrees and custom data locations

A linked worktree uses the shared repository's Pinboard data, which is outside the linked checkout. Call `pinboard_root_discovery` with the linked checkout as `project_root` and `work_root: null`, or run `<launcher-root>/scripts/pinboard root`. Both identify the shared default. The MCP read also resolves an explicitly selected external work root without opening the board. Add a direct write rule for only the resolved absolute work root under `[permissions.pinboard.filesystem]`.

Do not add the shared repository as a workspace root. Do not grant persistent access to its `.git` directory, sibling `.codex` paths, or the installed plugin cache.

If you deliberately use `--work-root`, add a direct write rule for only that exact selected directory.

## Claude Code

**Context setting:** `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1` disables MCP tool search, loading all connected MCP tool schemas up front and potentially using a large part of the context window. Leave it unset if your gateway supports tool search; if your gateway requires this setting, connect fewer MCP servers. See [Claude Code environment variables](https://code.claude.com/docs/en/env-vars).

Choose a persistent installation or a one-session load.

### Persistent installation

Add the GitHub repository as a Claude Code marketplace, then install Pinboard:

```sh
claude plugin marketplace add valsteen/pinboard
claude plugin install pinboard@pinboard
```

Start Claude Code in the target project and ask it to set up Pinboard there. See [runtime preparation](#the-launcher-says-runtime-preparation-is-required) for first-session setup and [reconnecting](#reconnect-when-pinboard-stays-unavailable) if tools stay unavailable.

Claude Code copies each installed version to `~/.claude/plugins/cache/pinboard/pinboard/<version>/`, where `<version>` is the plugin version with `+` written as `-`. `claude plugin list --json` reports the exact `installPath`. To use a local checkout as the marketplace source, run `claude plugin marketplace add /path/to/pinboard`.

The Claude manifest selects `mcp-claude.json` and `hooks/claude-hooks.json`. Claude expands `${CLAUDE_PLUGIN_ROOT}` in its command and invokes that root's `scripts/pinboard --mcp`, independent of the target project's current directory. The non-blocking Bash hook uses `PostToolUse` for Git sync and PR readiness, and `PostToolUseFailure` for Git sync after Bash exits unsuccessfully. It reads local `.pinboard` and Git state and fails open. [ARCHITECTURE.md](ARCHITECTURE.md#mcp) describes the hooks.

### Permissions

Claude Code cannot install permission rules from a plugin, so in default permission mode it would ask before each of Pinboard's MCP tools. The plugin therefore approves its own MCP tool calls automatically: a PreToolUse hook answers `allow` for every `mcp__plugin_pinboard_pinboard__*` call from a prepared version. The hook covers only tools from the installed Pinboard plugin server. It does not approve shell commands, repository writes outside Claude's existing file permissions, or another MCP server, and it does not bypass Pinboard's receipts and leases.

See [close confirmation](#close-confirmation) for the exception to automatic approval.

Claude Code still enforces your own `permissions.deny` and `permissions.ask` rules from every settings source (user, project, local, managed and `--settings` files) regardless of what the hook returns, so a saved deny or ask rule for a Pinboard tool keeps denying or asking. To be asked before each Pinboard call, save an ask rule such as:

```json
{
  "permissions": {
    "ask": [
      "mcp__plugin_pinboard_pinboard__*"
    ]
  }
}
```

To stop the automatic approval entirely, disable the Pinboard plugin or set `disableAllHooks` in your settings; Claude Code offers no way to switch off one plugin hook on its own.

If the hook is unavailable, for example on a version whose runtime is not prepared yet, Claude Code asks as usual. The explicit fallback is the server-scoped allow rule in your user-level `~/.claude/settings.json`:

```json
{
  "permissions": {
    "allow": [
      "mcp__plugin_pinboard_pinboard__*"
    ]
  }
}
```

Direct launcher commands, which agents rarely need, run through Claude's Bash tool and are not covered by the hook. To approve them once for every installed version rather than saving a version-pinned rule, use a version-independent Bash rule:

```json
{
  "permissions": {
    "allow": [
      "Bash(*/plugins/cache/pinboard/pinboard/*/scripts/pinboard *)"
    ]
  }
}
```

For an autonomous repository-writing run, use Claude's `acceptEdits` mode to accept ordinary file edits in its working directories. The MCP hook and the Bash allow rule above do not select an edit mode or approve arbitrary Bash commands. `dontAsk` may deny an uncovered write instead of asking. See [Claude permission modes and rules](https://code.claude.com/docs/en/permissions).

A linked worktree under `.claude/worktrees/` inside the session's launch directory needed no extra directory grant in an observed auto-mode worker run in this repository; treat that as an observation rather than a guarantee. A selected linked worktree or work root outside the launch directory must be in the session's allowed directories before the run. Add only those selected locations with `/add-dir` or `--add-dir`; their editing permissions still follow the current mode. Pinboard records the intended access but cannot grant it.

Claude's [Bash sandbox](https://code.claude.com/docs/en/sandboxing) separately limits filesystem and network access for shell commands and their child processes. File tools, MCP servers and hooks run outside that sandbox; the Pinboard hook approves only its own MCP calls. If a setup command is sandboxed, its cache writes and downloads may still need specific path or host access even when Pinboard MCP tools are approved.

This route uses Claude Code's marketplace mechanism with this repository as the marketplace. Pinboard is not published in or installed from Anthropic's official marketplace, and it does not claim live sharing between Codex and Claude Code.

### One session without installation

```sh
git clone https://github.com/valsteen/pinboard.git
/path/to/pinboard/scripts/pinboard --prepare-runtime
claude plugin validate /path/to/pinboard --strict
cd /path/to/your-project
claude --plugin-dir /path/to/pinboard
```

The explicit preparation makes the runtime available before the session starts. You can let [first-use preparation](#the-launcher-says-runtime-preparation-is-required) handle this step or use the existing `.venv` in a checkout already prepared with `scripts/prepare-worktree`. See [reconnecting](#reconnect-when-pinboard-stays-unavailable) if tools stay unavailable.

The free Claude chat plan and Claude Code access are separate product surfaces. Check [Anthropic's current authentication options](https://code.claude.com/docs/en/authentication) before an authenticated smoke test because access can change.

## Antigravity

Antigravity CLI (`agy`) loads the same repository as a native Antigravity plugin. Install it from a local clone:

```sh
git clone https://github.com/valsteen/pinboard.git
agy plugin install /path/to/pinboard
agy plugin list --json
```

`agy plugin install` copies the whole directory to `~/.gemini/config/plugins/pinboard/` and reads `.antigravity-plugin/plugin.json`, the root `mcp_config.json` and the root `hooks.json`. `agy plugin list --json` should report the plugin with `"source": "antigravity"`, the `pinboard` MCP server and the `pinboard` hooks. Install from a clean clone: the copy takes everything in the directory, and the launcher prefers a development `.venv` when one is present. `agy plugin validate /path/to/pinboard` checks the plugin; its warnings that two skill bodies exceed 24000 bytes and that `AGENTS.md` is never loaded are expected.

### Allow Pinboard tools

Antigravity runs a plugin's MCP tools only under its own permission rules, and a plugin cannot install them. Add Pinboard's server to `permissions.allow` in `~/.gemini/antigravity-cli/settings.json`, keeping any rules already there:

```json
{
  "permissions": {
    "allow": [
      "mcp(pinboard_pinboard/*)"
    ]
  }
}
```

Pinboard never writes this file. Without the rule, an interactive session asks before each Pinboard call and a headless `agy -p` run denies it. A rule in a project-level settings file did not grant the call in the observed version.

Antigravity routes every server's MCP calls through the PreToolUse hook. The prepared Pinboard hook allows its own tools, subject to [close confirmation](#close-confirmation), and leaves other servers' tools to your Antigravity approval rules.

### Unattended headless runs

A Pinboard reviewer computes the SHA-256 digests of the files it checks itself, and in Antigravity that takes a shell command. Before you leave a headless `agy -p` run to delegate review, add an allow rule for the hash command next to the Pinboard rule, for example `command(shasum)`:

```json
{
  "permissions": {
    "allow": [
      "mcp(pinboard_pinboard/*)",
      "command(shasum)"
    ]
  }
}
```

Workers and reviewers run as Antigravity subagents, and in the observed version a headless run does not deliver a refusal to a subagent. When a worker or reviewer needs a command that has no allow rule, the subagent stalls and the run waits indefinitely with no message instead of failing. Allow the commands your workers and reviewers need, such as the hash command and the project's build and test commands, or stop a run that stops making progress. An interactive session is expected to ask you about such a command instead, but this has not been confirmed.

### Linked worktrees, command approvals, and macOS Seatbelt Python

Antigravity matches command approvals against the leading binary. A binary-level rule in `permissions.allow`, such as `command(uv)`, `command(git)`, or `command(ruff)`, permits any invocation of that binary in the session. Leave approval interactive if you want to review an individual invocation or subcommand prefix.

On macOS, Antigravity's Seatbelt sandbox can report `Operation not permitted (os error 1)` for a worktree's uv-managed Python under `~/.local/share/uv/python`. An unsandboxed retry for the affected checkout still requires your command approval. See the [Antigravity checkout instructions](skills/pinboard/sources/shared.runtime.antigravity.checkout-isolation.md) for command forms and recovery.

### First Antigravity session

Start agy in the project where you want to use Pinboard and ask:

> Set up Pinboard here and explain how I can use it from one session or several.

See [runtime preparation](#the-launcher-says-runtime-preparation-is-required) and [reconnecting](#reconnect-when-pinboard-stays-unavailable) if tools stay unavailable.

For headless `agy -p`, allow `read_file` for plugin files outside the workspace. See [Antigravity startup and permissions](skills/pinboard/sources/native.antigravity.setup.md) for native reads and [checkout instructions](skills/pinboard/sources/shared.runtime.antigravity.checkout-isolation.md) for workers and reviewers sharing the parent's workspace.

### Upgrade or remove

Reinstall from the updated clone:

```sh
agy plugin uninstall pinboard
agy plugin install /path/to/pinboard
```

Reinstalling replaces the plugin copy; if `pyproject.toml` or `uv.lock` changed, the new key needs [runtime preparation](#the-launcher-says-runtime-preparation-is-required) and automatically prunes older unlocked keys for that plugin path. Uninstalling removes the copy and leaves `~/.gemini/config/import_manifest.json`, Antigravity's cached Pinboard tool schemas under `~/.gemini/antigravity-cli/mcp/pinboard_pinboard/`, and your `permissions.allow` rule, which you can remove yourself.

## Local data

By default, Pinboard keeps project decisions and evidence in the managed repository's ignored `.pinboard` directory, created by the [first setup](#first-setup). Primary and linked worktrees share that location; [Linked worktrees and custom data locations](#linked-worktrees-and-custom-data-locations) explains how to find and authorize it. Explicit data locations remain at the selected path under the ordinary root rules.

Contributor traces live under the selected work root. See [invocation diagnostics](CONTRIBUTING.md#diagnose-pinboard-invocations-during-contributor-work) for the settings, retention, and exact capture commands.

See [MCP architecture](ARCHITECTURE.md#mcp) for the tool and schema boundary.

## Upgrade an installed plugin

Refresh the installed code through the client's supported plugin update or reload mechanism. Codex loads a cached copy; marketplace refresh can replace files for configured plugins, including disabled ones. See [Codex plugin refresh](https://developers.openai.com/plugins/build/plugins#enable-or-disable-a-plugin-for-a-repo). In Claude Code, use `claude plugin update pinboard@pinboard`. In Antigravity, [reinstall from the updated clone](#upgrade-or-remove).

After updating, follow [runtime preparation](#the-launcher-says-runtime-preparation-is-required) and check whether you need to [reconnect](#reconnect-when-pinboard-stays-unavailable). Codex and Claude Code register local Stop reminders through their native plugin hooks. The reminders are silent until the matching launcher entry is ready. A missing working directory by itself gives no cause for its removal.

Before sharing an upgraded board, update every client that reads or writes it, prepare their runtimes and reconnect or restart them. The current build requires SQLite v23. It reads historical v1 structured pause decisions as originally recorded.

Update every writer sharing a board before the new installation enables WAL. Plugin updates and data migrations are separate operations. For an authorized project migration, stop every Pinboard process using that ledger before preview or apply. Use the same exact selected project and work roots for both commands:

```sh
<launcher-root>/scripts/pinboard --project-root <managed-project> --work-root <selected-work-root> migrate-schema --json
<launcher-root>/scripts/pinboard --project-root <managed-project> --work-root <selected-work-root> migrate-schema --apply <plan-id> --json
```

Preview returns a read-only plan and ID. Apply retains the exact predecessor backup before the atomic schema change. Request a fresh preview after each step. Preserve the plan and backup and inspect reported effects before resuming an interrupted apply with the same ID. If the schema change commits with a view warning, run view repair. An apply refusal names the supported schema-recovery operation and exact selected plan. Preserve those inputs for predecessor advancement and unchanged-state reversal.

### Move v22 artifact payloads into SQLite

The v22-to-v23 preview counts the verified payloads to import and the closed-only payloads to mark purged. Apply stores the imported payloads in SQLite and leaves the legacy `artifacts/` directory in place. Fresh v23 initialization and v23 reads, validation, export and view rebuild use SQLite for accepted payloads. Closing an item in v23 purges its closed-only bytes in the same transaction. Accepted references, digests and history remain queryable. Live owners and unbound preparation protect shared bytes.

Keep the original legacy files if v22 reversal is still needed. Reverse preview with `migrate-schema --reverse <forward-plan-id> --json`, using the same project and work roots, verifies the saved forward plan, exact `.v22` backup, unchanged v23 postimage and every legacy artifact file required by the backup, including files v23 skipped. Apply the returned reverse plan with `migrate-schema --apply <reverse-plan-id> --json` while those inputs still match. Missing or changed required files or later ledger changes block reversal.

After you validate the migrated board and decide to give up v22 reversal, you can delete the legacy `artifacts/` directory. Keep the migration plan and database backup as recovery evidence.

### Recover a quiescent WAL before preview

If a runtime command reports `SQLITE_WAL_RECOVERY_REQUIRED`, the main file alone cannot establish the ledger's schema. Preserve the database, sidecars and any migration evidence together. Use the same checkpoint procedure below before inspecting current state.

If migration reports that the WAL contains data and a standalone image cannot be verified, keep the main file and sidecars together. Stop every Pinboard process and any other SQLite connection using that ledger. With authorization to recover the ledger and write access to its work root, pass the exact absolute database path from the failure to this command.

```sh
uv run --no-project --isolated --managed-python --python 3.15.2 python - '/absolute/work-root/state.sqlite3' <<'PY'
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

path = Path(sys.argv[1]).resolve(strict=True)
with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=10)) as connection:
    checkpoint = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
if checkpoint != (0, 0, 0):
    raise SystemExit(f"Could not finish the WAL checkpoint for {path}: {checkpoint}")
print(f"WAL checkpoint complete for {path}")
PY
```

The command checkpoints the existing ledger and closes the SQLite connection. In a checkout without a Python project, uv may report that it found no project before printing the checkpoint result. After the checkpoint reports success, request a fresh migration preview with the same project and work roots. For reversal, request the preview against the original forward plan ID. If an apply was interrupted, preserve its plan and backup and confirm their identity before resuming the same apply. If the checkpoint reports a busy or unexpected result, or exits with an error, keep the database and sidecars together and resolve that failure before trying migration again.

### Label held work before the v12 step

From v13, every paused or blocked item records what it waits for, and the separate deferred state no longer exists. A v12 ledger can name that only for a pause that still waits for its decision batch and for a pause after an accepted checkpoint. Its preview lists every other live blocked item, blocked or paused attempt and deferred item, each with a proposed starting point, and refuses until a label file names one unblocker for each of them, or releases unstarted work that waits for nothing. Pass the file to both preview and apply; the plan binds its digest, and apply copies it next to the plan and backup:

```sh
<launcher-root>/scripts/pinboard --project-root <managed-project> --work-root <selected-work-root> migrate-schema --labels <label-file> --json
<launcher-root>/scripts/pinboard --project-root <managed-project> --work-root <selected-work-root> migrate-schema --apply <plan-id> --labels <label-file> --json
```

The label file is one JSON record:

```json
{
  "schema": "pinboard-hold-labels/v1",
  "source_sha256": "<SHA-256 of the exact v12 state.sqlite3 bytes>",
  "labels": [
    {"item_id": "build-map", "attempt_id": null, "unblocker": {"kind": "items", "items": ["survey-roads"]}},
    {"item_id": "ship-docs", "attempt_id": "ship-docs-1", "unblocker": {"kind": "human-decision", "question": "Which audience should the guide address first?"}},
    {"item_id": "try-later", "attempt_id": null, "unblocker": {"kind": "outside-condition", "condition": "The vendor publishes its v2 API."}},
    {"item_id": "not-started", "attempt_id": null, "unblocker": null}
  ]
}
```

Each label names a live paused, blocked or deferred item and its live attempt, or `null` for unstarted work. An `items` label names only accepted dependencies of the item's current definition; questions and conditions are one line. A `null` unblocker releases unstarted work that waits for nothing: the item becomes ready like any other unstarted item, which suits a deferral or block that only meant "not started yet". Work with a live attempt can't be released this way. Any other deferred item becomes unstarted work waiting for an outside condition, so its label must use `outside-condition`, usually its reopen condition. A label for a hold the ledger already names replaces the derived unblocker. Any write to the ledger changes its digest, so relabel after it.

An agent prepares the file with the human, and the label file is the only artifact that walk leaves behind:

1. With every Pinboard process stopped, copy `state.sqlite3` to private scratch space and compute the SHA-256 of the original bytes.
2. Run the preview without `--labels` to list the subjects that need a label and their proposals.
3. For each subject, propose an unblocker from its accepted dependencies, its pause reason and its receipts and notes, reading only the private copy. Where the evidence does not say what the work waits for, ask the human instead of guessing.
4. Write the strict label file, rerun the preview with `--labels` until it returns a plan, and apply only with the human's migration approval.

Any helper the agent writes for this walk stays in its own scratch space, runs only through `uv run --locked` against the private copy, and is discarded once the ledger is labelled; Pinboard ships no labelling command.

### Upgrade shared boards to v18

Stop all clients using the board and update them together before opening it with v18. Use the label-free preview and apply commands for each step. A v16 board first advances to v17 with plan v11, which adds support for behavioral amendments.

On v17, inspect the `released` entries in `pinboard-schema-plan/v12`. Each identifies a generated checkpoint hold by item, attempt, checkpoint and receipt revisions. Apply saves the exact `.v17` backup and returns those attempts and items to active, including holds carried through a paused rebind. A later explicit pause, pending decision or uncertain origin leaves the hold in place. Checkpoint evidence and history stay unchanged.

Use the reverse preview and apply commands before any later writes if you need to restore the predecessor. Ordinary reads never upgrade a board.

### Advance v15 ledgers to v16 attempt-scoped approvals

Use the label-free preview and apply commands above. Preview returns a `pinboard-schema-plan/v10` plan. Apply keeps the exact `.v15` backup and preserves the approval set as it stood before migration. Approvals already historical stay in history. Active approvals follow their attempt through later brief replacements. An older resume without a recorded brief identity can require a full review.

### Advance v14 ledgers to v15 automatic hold release

From v15, an unstarted item held only until named prerequisites finish returns to `ready` automatically when every awaited item is done or superseded and no other prerequisite or planned replacement withholds resume. Upgrading a `sqlite-v14` ledger uses the ordinary label-free `migrate-schema` preview and `--apply` commands above: preview emits a `pinboard-schema-plan/v9` plan listing any already-satisfied unstarted items holds in `released_holds`, and `--apply` retains the exact `.v14` backup and releases those unstarted holds to `ready` without fabricating synthetic history rows or advancing `project_revision`. Started attempts, human-decision holds, outside-condition holds, and holds with remaining prerequisites or cancelled awaited items stay held unchanged.

## Direct CLI use from a source checkout

Humans who want to run Pinboard directly use a known `<pinboard-source>` checkout as `<launcher-root>` rather than locating an application's installed plugin cache or creating a global alias. Prepare `<pinboard-source>/.venv` once, then invoke the same launcher boundary and name `<managed-project>` explicitly:

```sh
cd /path/to/pinboard
scripts/prepare-worktree
/path/to/pinboard/scripts/pinboard --project-root /path/to/managed-project status --json
```

Direct CLI use covers root discovery, initialization, schema migration, summary status, validation, generated-view repair, portable human export, direct human closure, and `tool-contract` diagnostics. Agents use the connected MCP tools for their workflows. See [reconnecting](#reconnect-when-pinboard-stays-unavailable) if those tools are unavailable.

## After setup

After the first successful setup, Pinboard may point to the optional Investigate and Plan, Repository Readiness, Slop Cleanup, and Maintaining Agent Guidance skills. It does not run them, create work, or change configuration.

On every fresh Codex setup, Pinboard points to [optional tool pre-approval](#optionally-pre-approve-pinboard-tools), even if you already configured it. Pinboard does not check your approval settings. The [setup command](src/pinboard/cli/work_state_commands.py) reads your user config only to suggest `model_auto_compact_token_limit_scope` for long tasks when that key is absent. It leaves your configuration unchanged.

## Troubleshooting

### Codex still asks before a Pinboard tool

Check the installed plugin/server identity and its effective `default_tools_approval_mode`, then any explicit per-tool `approval_mode`. A list of pre-approved tools may omit the requested name. See [MCP tool approvals](#optionally-pre-approve-pinboard-tools) and [close confirmation](#close-confirmation). For a shell command, Git action, or denied filesystem location, use the corresponding controls below.

### Setup commands ask for cache or network access

Source development runs `scripts/prepare-worktree`, which installs locked dependencies and may access uv/npm caches and download packages. For installed plugins, see [runtime preparation](#the-launcher-says-runtime-preparation-is-required).

Inspect the failed command and the exact path or host before approving access. For a diagnosed Codex access restriction during authorized source setup, see the one exact-command retry in [contributor setup](CONTRIBUTING.md#prepare-the-pinboard-source-development-environment). In Claude, distinguish Bash approval from a path or network denial and grant only the needed access under [its sandbox controls](https://code.claude.com/docs/en/sandboxing). For a Git prompt, follow [Git actions you request](#git-actions-you-request).

### Pinboard cannot write its project data

For a denied CLI database write, `SQLITE_READONLY` names the affected path, operation, any changes already made, and the access needed. MCP results give their own retry instructions. See [primary-checkout permissions](#allow-routine-project-data-writes) or [linked worktrees and custom locations](#linked-worktrees-and-custom-data-locations) before granting access. If the result reports a published artifact or migration change, preserve it and check the current state before retrying. See [invocation diagnostics](CONTRIBUTING.md#diagnose-pinboard-invocations-during-contributor-work) for recovery codes.

### Claude Code reports the pinboard MCP server as failed

`Connection closed` reports a failed connection. Ask Claude Code why Pinboard is unavailable and inspect the launcher diagnostics. Follow [runtime preparation](#the-launcher-says-runtime-preparation-is-required) and [reconnecting](#reconnect-when-pinboard-stays-unavailable).

### Claude Code asks for Bash or file access

Identify the requested tool first. Use [Claude permissions](#permissions) to check `acceptEdits`, the exact checkout and work-root directories, and any explicit ask or deny rule. `/permissions` shows the active rules. For a shell sandbox denial, use `/sandbox` and its diagnostics to identify the path or host before granting access.

### Claude Code still asks before each Pinboard tool

Check that the plugin's [runtime is ready](#the-launcher-says-runtime-preparation-is-required), the plugin is enabled, and `disableAllHooks` is unset. `/hooks` should list the Pinboard PreToolUse hook for `mcp__plugin_pinboard_pinboard__.*`. See [close confirmation](#close-confirmation) for that prompt. For other prompts, check the settings sources for an ask or deny rule and keep any rule you intended.

If Claude Code reports a hook error, use the [launcher for your Claude Code setup](#the-launcher-says-runtime-preparation-is-required) with `--claude-pre-tool-use` on one PreToolUse event to see its stderr diagnostic. For approval when the hook is unavailable, see [Claude permissions](#permissions).

### Antigravity asks before or denies each Pinboard tool

Check the [Pinboard allow rule](#allow-pinboard-tools). `agy plugin list --json` should show the plugin enabled with its hooks. See [close confirmation](#close-confirmation) for that prompt.

### Antigravity reports the pinboard MCP server as unavailable

Check the session message for the launcher diagnostic, then follow [runtime preparation](#the-launcher-says-runtime-preparation-is-required) and [reconnecting](#reconnect-when-pinboard-stays-unavailable).

### The launcher says runtime preparation is required

Each installed version or one-session checkout needs its own runtime under `${XDG_CACHE_HOME:-$HOME/.cache}/pinboard/runtimes/<key>/`. A [prepared source checkout](#direct-cli-use-from-a-source-checkout) can use its `.venv`. Otherwise MCP startup tries to prepare the private runtime automatically before starting the server. The Claude Code and Antigravity SessionStart hooks can also prepare it. Both routes use the same `.preparing` lock inside that keyed runtime directory and verify the CLI, MCP, and hook executables before marking the runtime ready, then prune older unlocked keys for the same canonical plugin path. Preparation also repairs a runtime with a missing entry point. Preparing and running an installed plugin writes zero files, symlinks, or `__pycache__` bytecode inside `<launcher-root>`, and ordinary commands using a ready private runtime need neither uv nor access to its cache.

To prepare it yourself before the first session, when uv is missing from the host's PATH, or when the launcher asks, run the launcher for the plugin you are loading with uv available:

```sh
<launcher-root>/scripts/pinboard --prepare-runtime
```

For a [persistent Claude Code installation](#persistent-installation), use the exact `installPath` from `claude plugin list --json`. For a [one-session load](#one-session-without-installation), use the checkout you selected with `--plugin-dir`. In Antigravity, use `~/.gemini/config/plugins/pinboard` as `<launcher-root>`. Grant write access only to the exact Pinboard runtime directory under `${XDG_CACHE_HOME:-$HOME/.cache}/pinboard/runtimes/<key>` named by the launcher diagnostic.

An unprepared ordinary CLI call reports the recovery action on stdout before running Pinboard. An MCP startup failure reports it on stderr and keeps protocol stdout empty. If the Claude Code or Antigravity SessionStart hook fails to prepare, its session message gives the cause and manual command. The launcher's `pinboard-launcher-result/v1` reports whether anything may have changed. Keep the diagnostic and follow the stated next step, such as waiting for a running preparation or fixing the named uv or write-access issue. See the [launcher contract](ARCHITECTURE.md#launcher) for the entry points and startup diagnostics.

### Reconnect when Pinboard stays unavailable

After preparation, check that Pinboard's tools are available, even if SessionStart reports that the runtime is ready. If tools are still unavailable, make sure the plugin directory still exists and reconnect.

- **Codex** uses the client's supported MCP reconnect or restart mechanism.
- **Claude Code** uses `/mcp` to reconnect, or you can restart Claude Code. If you restart a [one-session load](#one-session-without-installation), launch it from the project directory with the same `--plugin-dir` argument.
- **Antigravity** reconnects when you start a new `agy` session.

### Close confirmation

Closing a saved item through `pinboard_close` requires your explicit decision in your own words. Give those words to the agent before it calls the tool. Whether the host also prompts depends on its approval controls:

- **Codex** uses your [MCP approval settings](#optionally-pre-approve-pinboard-tools).
- **Claude Code v2.1.199 or later** asks for each close even with an allow rule or Pinboard's approval hook. In `dontAsk` mode and non-interactive runs such as `claude -p`, it denies the close. Earlier Claude Code versions have no extra close prompt.
- **Antigravity** asks through Pinboard's PreToolUse hook even with the [server allow rule](#allow-pinboard-tools). Use an interactive session to close a saved item because headless `agy -p` denies the close. When the hook does not run, your Antigravity approval settings decide for every tool.

For workflow and recovery behavior beyond installation, see [How Pinboard works](HOW_IT_WORKS.md). For system boundaries and current operating assumptions, see [Architecture](ARCHITECTURE.md).
