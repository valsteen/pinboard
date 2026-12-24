"""Instruction metadata checks startup composition and implementing-test links."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from msgspec.structs import replace
from scripts import instruction_catalog


class GuidanceMetadataTest(unittest.TestCase):
    def test_mechanized_owner_requires_a_resolvable_implementing_test(self) -> None:
        table = instruction_catalog.source()
        key, owner = next((key, owner) for key, owner in table.owners.items() if owner.kind == "tool-returns")
        unresolved = "tests/test_instruction_catalog.py::GuidanceMetadataTest.missing_test"
        for links, diagnostic in (
            ((), "Mechanized owner has no implementing-test link"),
            ((unresolved,), "Implementing-test selector does not resolve"),
        ):
            changed = replace(table, owners=table.owners | {key: replace(owner, implementing_tests=links)})
            with (
                self.subTest(links=links),
                patch.object(instruction_catalog, "source", return_value=changed),
                self.assertRaisesRegex(ValueError, diagnostic),
            ):
                instruction_catalog.validate_generated()

    def test_small_inline_delivery_reaches_only_small_single_checkpoint_coordinators(self) -> None:
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        expected = {
            f"{phase}-{runtime}-small-single"
            for phase in ("prepare", "activate", "continue")
            for runtime in instruction_catalog.RUNTIMES
        }
        carrying = {
            key
            for key, (_body, owners) in compiled.items()
            if "procedure.small-inline" in owners and not key.startswith("brief-author-")
        }
        self.assertEqual(expected, carrying)

    def test_brief_author_routes_carry_proportionate_verification_and_workers_keep_required_checks(self) -> None:
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        for runtime in instruction_catalog.RUNTIMES:
            for route in (
                f"brief-author-{runtime}",
                f"brief-author-small-{runtime}",
                f"prepare-{runtime}-standard-single",
                f"prepare-{runtime}-small-single",
            ):
                with self.subTest(runtime=runtime, route=route):
                    body, _owners = compiled[route]
                    text = body.decode()
                    self.assertIn("Use focused checks for a single-root change", text)
                    self.assertIn("only for a named coverage gap or repository requirement", text)
                    self.assertIn("Leave other broad coverage to hosted CI", text)
                    self.assertIn("Keep every check required locally by the repository or accepted scope", text)

            with self.subTest(runtime=runtime):
                standard_body, _owners = compiled[f"brief-author-{runtime}"]
                self.assertIn(b"calls for each broad local check", standard_body)
                self.assertIn(b"keep locally required checks in the brief", standard_body)
                worker_body, _owners = compiled[f"worker-{runtime}"]
                self.assertIn(b"every mandatory basis-bearing verification command", worker_body)
                self.assertIn(b"do not silently replace a complete command by a narrower", worker_body)

    def test_worker_documents_omit_optional_engineering_health_and_duplicate_runtime_owners(self) -> None:
        table = instruction_catalog.source()
        self.assertEqual(
            table.owners["role.worker.engineering-health"].consumers,
            ("worker:explicit-brief-selection-only",),
        )
        self.assertNotIn("role.worker.engineering-health", table.composition.worker)
        compiled = instruction_catalog.compile_documents(table)
        for runtime in instruction_catalog.RUNTIMES:
            _body, owners = compiled[f"worker-{runtime}"]
            with self.subTest(runtime=runtime):
                self.assertIn("shared.protocol.worker-lease", owners)
                self.assertNotIn("role.worker.engineering-health", owners)
                self.assertNotIn(f"shared.runtime.{runtime}.verified-record-inputs", owners)
                self.assertNotIn(f"shared.runtime.{runtime}.permission-declarations", owners)
                self.assertNotIn(f"shared.runtime.{runtime}.waiting", owners)
                if runtime == "antigravity":
                    self.assertIn("shared.runtime.antigravity.child-waiting", owners)
                    self.assertIn("shared.runtime.antigravity.child-checkout-and-shell", owners)
                    self.assertNotIn("shared.runtime.antigravity.checkout-isolation", owners)

    def test_reviewer_documents_omit_worker_and_parent_only_blocks_and_keep_antigravity_child_rules(self) -> None:
        table = instruction_catalog.source()
        self.assertNotIn("shared.questions", table.composition.reviewer)
        compiled = instruction_catalog.compile_documents(table)
        question_detail_owners = {
            "codex": "native.detail.codex.question-tool-selection",
            "claude-code": "native.detail.claude-code.question-tool-availability",
            "antigravity": "native.detail.antigravity.question-tool-and-headless-mode",
        }
        for runtime in instruction_catalog.RUNTIMES:
            body, owners = compiled[f"reviewer-{runtime}"]
            text = body.decode()
            with self.subTest(runtime=runtime):
                self.assertNotIn("shared.protocol.worker-lease", owners)
                self.assertNotIn("shared.questions", owners)
                self.assertNotIn(question_detail_owners[runtime], owners)
                self.assertNotIn(f"shared.runtime.{runtime}.checkout-isolation", owners)
                self.assertNotIn(f"shared.runtime.{runtime}.verified-record-inputs", owners)
                self.assertNotIn(f"shared.runtime.{runtime}.permission-declarations", owners)
                self.assertNotIn(f"shared.runtime.{runtime}.waiting", owners)
                self.assertNotIn("shared question rules", text)
                self.assertNotIn("Renew a live preparation or worker lease", text)
                self.assertIn("run a targeted check or exercise a counterexample", text)
                self.assertIn("the command, outcome, relevant coverage and exact reviewed Git commit", text)
                self.assertIn(
                    "For `amendment-delta` and `merge-delta`, follow the exact commissioned prompt "
                    "for which checks to run and when to widen them.",
                    text,
                )
                if runtime == "antigravity":
                    self.assertIn("shared.runtime.antigravity.child-waiting", owners)
                    self.assertIn("shared.runtime.antigravity.child-checkout-and-shell", owners)
                    self.assertIn("WaitMsBeforeAsync", text)
                    self.assertIn("send_message", text)
                    self.assertIn("BypassSandbox:true", text)
                    self.assertIn("Each run_command starts a fresh shell", text)
                    self.assertNotIn("After `invoke_subagent`", text)
                    self.assertNotIn("The parent stays in its primary workspace", text)

    def test_target_sync_rule_reaches_startup_and_every_base_change_route_once(self) -> None:
        table = instruction_catalog.source()
        rule = (instruction_catalog.ROOT / table.owners["core.target-sync"].source).read_text()
        compiled = instruction_catalog.compile_documents(table)
        phases = (
            "refresh-base",
            "review-candidate",
            "complete",
            "close",
            "return-for-correction",
            "revise-item",
            "rebind-attempt",
            "resume",
        )
        for runtime in instruction_catalog.RUNTIMES:
            routes = [
                f"coordinator-{runtime}",
                f"brief-author-{runtime}",
                f"integrator-{runtime}",
                *(
                    f"{phase}-{runtime}-standard-{checkpoints}"
                    for phase in ("prepare", "activate")
                    for checkpoints in ("single", "checkpoints")
                ),
                *(
                    f"{phase}-{runtime}-{size}-checkpoints"
                    for phase in ("accept-checkpoint", "accept-review-and-continue")
                    for size in ("standard", "small")
                ),
                *(
                    f"{phase}-{runtime}-{size}-{checkpoints}"
                    for phase in (*phases, *(() if runtime == "codex" else ("continue",)))
                    for size in ("standard", "small")
                    for checkpoints in ("single", "checkpoints")
                ),
            ]
            for route in routes:
                with self.subTest(route=route):
                    body, _owners = compiled[route]
                    text = body.decode()
                    self.assertEqual(1, text.count(rule))
                    # A restated copy beside the shared owner would name the note assumptions again.
                    self.assertEqual(1, text.count("DesignNote assumptions"))

    def test_target_sync_rule_keeps_its_triggers_limits_and_pause(self) -> None:
        table = instruction_catalog.source()
        rule = (instruction_catalog.ROOT / table.owners["core.target-sync"].source).read_text()
        for element in (
            "every target sync, base change or rebind",
            "before editing brief contracts or `testing_strategy`",
            "`fresh` covers only anchored paths",
            "landed behavior against branch additions, even on disjoint paths",
            "Integrate what they bypass, not just conflicts",
            "Pause for the human on genuine product conflicts or missing authority or access",
        ):
            with self.subTest(element=element):
                self.assertIn(element, rule)

    def test_reviewers_block_avoidable_closed_type_sites_and_keep_the_open_boundary_allowance(self) -> None:
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        for runtime in instruction_catalog.RUNTIMES:
            with self.subTest(runtime=runtime):
                body, _owners = compiled[f"reviewer-{runtime}"]
                text = body.decode()
                self.assertIn(
                    "On an already-closed enum or sealed type, 1 or more avoidable memory-enforced sites block", text
                )
                self.assertIn("A subset predicate that stays correct for any new variant is not such a site", text)
                self.assertIn(
                    "At genuinely open or cross-layer boundaries, 0 to 2 memory-enforced sites satisfy this check", text
                )
                self.assertIn("At 3 or more in one layer, return a needs-correction verdict", text)
                self.assertIn("If either fix would change scope or an accepted contract", text)

    def test_decision_layer_precedence_fallbacks_and_exposed_ceilings_reach_target_routes(self) -> None:
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        for runtime in instruction_catalog.RUNTIMES:
            with self.subTest(role="coordinator", runtime=runtime):
                body, _owners = compiled[f"coordinator-{runtime}"]
                text = body.decode()
                self.assertNotIn("Experiments decide neither adoption nor disposal", text)
                self.assertIn("Distinguish three decision roles: required product goals", text)
                self.assertIn("hard constraints verified read-only at the owning boundary", text)
                self.assertIn("falsified mechanism carries zero independent authority", text)
                self.assertIn("pre-authorized falsification fallback without a redundant pause", text)
                self.assertIn(
                    "Adopting an unrequested prototype or changing a required product goal remains strictly human-gated",
                    text,
                )
                self.assertIn("newly exposed pre-existing external platform ceilings", text)
                self.assertIn("introduced or widened limitations", text)
                self.assertIn("goal served, mechanism or budget and falsification fallback", text)
                self.assertIn("dominated dead-code or ungrounded investigation options", text)

            for route in (
                f"brief-author-{runtime}",
                f"brief-author-small-{runtime}",
                f"prepare-{runtime}-standard-single",
                f"prepare-{runtime}-small-single",
            ):
                with self.subTest(role="prepare", runtime=runtime, route=route):
                    body, _owners = compiled[route]
                    text = body.decode()
                    self.assertIn("drop falsified exploratory mechanisms autonomously", text)
                    self.assertIn("prototype adoption, required-goal changes", text)

            for route in (f"brief-author-{runtime}", f"prepare-{runtime}-standard-single"):
                with self.subTest(role="brief", runtime=runtime, route=route):
                    body, _owners = compiled[route]
                    text = body.decode()
                    self.assertIn("newly exposed pre-existing external platform ceiling", text)
                    self.assertIn("introduced or widened limitation", text)
                    self.assertIn("goal-vs-scope fork", text)

            with self.subTest(role="worker", runtime=runtime):
                body, _owners = compiled[f"worker-{runtime}"]
                text = body.decode()
                self.assertIn("falsified exploratory mechanism carries zero independent authority", text)
                self.assertIn("pre-authorized falsification fallback", text)
                self.assertIn("strictly human-gated", text)
                self.assertIn("newly exposed pre-existing external platform ceiling", text)
                self.assertIn("introduced or widened limitation", text)
                self.assertIn("goal-vs-scope fork", text)

            with self.subTest(role="reviewer", runtime=runtime):
                body, _owners = compiled[f"reviewer-{runtime}"]
                text = body.decode()
                self.assertIn("falsified exploratory mechanism carries zero independent authority", text)
                self.assertIn("legitimately discharges the bounded probe", text)
                self.assertIn("silent abandonment of a required product goal", text)
                self.assertIn("newly exposed pre-existing external platform ceilings", text)
                self.assertIn("introduced or widened limitations", text)


def _startup_tree(root: Path) -> Path:
    """Lay out minimal coordinator entry skills, generated coordinators, MCP server and hooks under root."""
    output = root / "src/pinboard/instructions"
    output.mkdir(parents=True)
    for runtime in instruction_catalog.RUNTIMES:
        (output / f"coordinator-{runtime}.md").write_text("coordinator")
    (root / "src/pinboard/mcp").mkdir()
    (root / "src/pinboard/mcp/server.py").write_text("server(instructions='mcp')\n")
    for hook in ("claude_hook.py", "antigravity_hook.py"):
        (root / "src/pinboard" / hook).write_text("def session_start_main():\n    context = 'hook'\n")
    for entry in instruction_catalog.COORDINATOR_ENTRIES:
        (root / "skills" / entry).mkdir(parents=True)
        (root / "skills" / entry / "SKILL.md").write_text(
            "Read `../../src/pinboard/instructions/coordinator-{codex|claude-code|antigravity}.md`."
        )
    return output


def _tree_bytes(root: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


class StartupCompositionTest(unittest.TestCase):
    def test_generated_documents_reject_unresolvable_relative_links(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative in ("worker-codex.md", "documents/action.md"):
                with self.subTest(document=relative):
                    document = root / relative
                    document.parent.mkdir(parents=True, exist_ok=True)
                    body = b"Follow [recovery](missing.md#recovery).\n"
                    document.write_bytes(body)
                    with (
                        patch.object(instruction_catalog, "expected_files", return_value={document: body}),
                        self.assertRaisesRegex(ValueError, "missing.md"),
                    ):
                        instruction_catalog.validate_generated()

    def test_intake_and_transitive_reads_count_toward_each_runtime_budget(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = _startup_tree(root)
            intake = root / "skills/pinboard-intake/SKILL.md"
            intake.write_text("Read [Pinboard](../pinboard/SKILL.md) and [extra](extra.md).")
            extra = intake.parent / "extra.md"
            extra.write_text("extra startup rules")
            with patch.object(instruction_catalog, "ROOT", root), patch.object(instruction_catalog, "OUTPUT", output):
                sizes = instruction_catalog.validate_startup_composition()
                for runtime in instruction_catalog.RUNTIMES:
                    self.assertEqual(
                        intake.stat().st_size + extra.stat().st_size,
                        sizes[f"pinboard-intake:{runtime}"] - sizes[f"pinboard:{runtime}"],
                    )
                extra.write_text("x" * instruction_catalog.ROLE_BUDGETS["coordinator"])
                with self.assertRaisesRegex(ValueError, "pinboard-intake:codex"):
                    instruction_catalog.validate_startup_composition()

    def test_generation_over_the_startup_budget_writes_and_deletes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = _startup_tree(root)
            (output / "documents").mkdir()
            (output / "documents/stale.md").write_text("stale action document")

            def computed(coordinator: bytes) -> dict[Path, bytes]:
                return {
                    **{output / f"coordinator-{runtime}.md": coordinator for runtime in instruction_catalog.RUNTIMES},
                    output / "documents/new.md": b"new action document\n",
                    output / "catalog.json": b"{}\n",
                }

            before = _tree_bytes(root)
            over_budget = computed(b"x" * instruction_catalog.ROLE_BUDGETS["coordinator"])
            with (
                patch.object(instruction_catalog, "ROOT", root),
                patch.object(instruction_catalog, "OUTPUT", output),
                patch.object(instruction_catalog, "expected_files", return_value=over_budget),
                self.assertRaisesRegex(ValueError, "coordinator startup is"),
            ):
                instruction_catalog.generate()
            self.assertEqual(before, _tree_bytes(root))

            within_budget = computed(b"coordinator\n")
            with (
                patch.object(instruction_catalog, "ROOT", root),
                patch.object(instruction_catalog, "OUTPUT", output),
                patch.object(instruction_catalog, "expected_files", return_value=within_budget),
            ):
                instruction_catalog.generate()
            self.assertEqual(within_budget, {path: path.read_bytes() for path in within_budget})
            self.assertFalse((output / "documents/stale.md").exists())
