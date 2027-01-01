"""Instruction metadata checks startup composition and implementing-test links."""

import os
import tempfile
import unittest
from fnmatch import fnmatchcase
from pathlib import Path
from unittest.mock import patch

from msgspec.structs import replace
from scripts import instruction_catalog

from pinboard.mcp import design_note_operations

ALL_RUNTIMES = instruction_catalog.RUNTIMES
CHILD_HANDLE_RUNTIMES = ("claude-code", "antigravity")
BRIEF_ROUTES = (
    "prepare-{runtime}-standard-*",
    "activate-{runtime}-standard-*",
    "rebind-attempt-{runtime}-standard-*",
)
PREPARE_ROUTES = ("prepare-{runtime}-*",)
PREPARE_PROCEDURE_ROUTES = (
    *PREPARE_ROUTES,
    "activate-{runtime}-*",
    "rebind-attempt-{runtime}-*",
    "resume-{runtime}-*",
)
CHECKPOINT_ACCEPTANCE_ROUTES = (
    "accept-checkpoint-{runtime}-*-checkpoints",
    "accept-review-and-continue-{runtime}-*-checkpoints",
)
PAUSE_PROCEDURE_ROUTES = (
    "pause-{runtime}-*",
    "block-{runtime}-*",
    "resume-{runtime}-*",
    "rebind-attempt-{runtime}-*",
    "return-for-correction-{runtime}-*",
    "accept-checkpoint-{runtime}-*",
    "accept-review-and-continue-{runtime}-*",
)
REVIEW_COORDINATOR_ROUTES = (
    *CHECKPOINT_ACCEPTANCE_ROUTES,
    "review-candidate-{runtime}-*",
    "refresh-base-{runtime}-*",
    "return-for-correction-{runtime}-*",
)
INTEGRATE_ROUTES = ("complete-{runtime}-*", "close-{runtime}-*")
LAUNCH_ROUTES = ("dispatch-{runtime}-*", "review-candidate-{runtime}-*", "refresh-base-{runtime}-*")
ACTION_ROUTES = ("small-single", "small-checkpoints", "standard-single", "standard-checkpoints")
OPEN_SUBSTRATES = (
    "shell or PTY relay",
    "Git ref or history topology",
    "filesystem links",
    "syntactic source scanner",
)
ROLES = ("coordinator-{runtime}", "worker-{runtime}", "reviewer-{runtime}")
SHARED_RULE_ROUTES = {
    "shared.questions": (ALL_RUNTIMES, ("coordinator-{runtime}", "worker-{runtime}")),
    "shared.decision-roles": (ALL_RUNTIMES, ROLES),
    "shared.decision-framing": (
        ALL_RUNTIMES,
        ("coordinator-{runtime}", "worker-{runtime}", *PAUSE_PROCEDURE_ROUTES),
    ),
    "shared.pause-provenance": (ALL_RUNTIMES, ("worker-{runtime}", *PAUSE_PROCEDURE_ROUTES)),
    "shared.falsified-mechanisms": (ALL_RUNTIMES, (*ROLES, *PREPARE_PROCEDURE_ROUTES)),
    "shared.platform-ceilings": (ALL_RUNTIMES, (*ROLES, *BRIEF_ROUTES)),
    "shared.technical-limits": (ALL_RUNTIMES, (*ROLES, *BRIEF_ROUTES)),
    "shared.write-fences": (ALL_RUNTIMES, ROLES),
    "shared.design-note-precedence": (
        ALL_RUNTIMES,
        ("coordinator-{runtime}", "worker-{runtime}", *PREPARE_PROCEDURE_ROUTES),
    ),
    "shared.claim-basis": (ALL_RUNTIMES, ("worker-{runtime}", "reviewer-{runtime}", *BRIEF_ROUTES)),
    "shared.amendment-findings": (
        ALL_RUNTIMES,
        (
            "create-proposal-{runtime}-*",
            "merge-proposal-{runtime}-*",
            *REVIEW_COORDINATOR_ROUTES,
            "record-amendment-{runtime}-*",
        ),
    ),
    "shared.base-refresh": (ALL_RUNTIMES, (*REVIEW_COORDINATOR_ROUTES, *INTEGRATE_ROUTES)),
    "shared.consolidation-pause": (ALL_RUNTIMES, (*REVIEW_COORDINATOR_ROUTES, "dispatch-{runtime}-*")),
    "shared.checkpoint-advancement": (ALL_RUNTIMES, (*REVIEW_COORDINATOR_ROUTES, "inspect-codex-*")),
    "shared.atomic-landing": (
        ALL_RUNTIMES,
        (
            *INTEGRATE_ROUTES,
            *CHECKPOINT_ACCEPTANCE_ROUTES,
            "activate-{runtime}-*-checkpoints",
            "continue-{runtime}-*-checkpoints",
        ),
    ),
    "shared.runtime.verified-record-inputs": (
        ALL_RUNTIMES,
        (*PREPARE_ROUTES, "review-candidate-{runtime}-*", "refresh-base-{runtime}-*"),
    ),
    "shared.runtime.native-launch": (ALL_RUNTIMES, LAUNCH_ROUTES),
    "shared.runtime.launch-argument-retry": (CHILD_HANDLE_RUNTIMES, LAUNCH_ROUTES),
    "shared.runtime.worker-replacement": (
        CHILD_HANDLE_RUNTIMES,
        ("continue-{runtime}-*", "rebind-attempt-{runtime}-*"),
    ),
    "shared.runtime.prepared-prompt": (CHILD_HANDLE_RUNTIMES, ("continue-{runtime}-*",)),
    "shared.runtime.missing-child-identity": (CHILD_HANDLE_RUNTIMES, ("worker-{runtime}", "reviewer-{runtime}")),
    "shared.runtime.connected-tools": (
        ("codex", "claude-code"),
        ("worker-{runtime}", "reviewer-{runtime}", "inspect-{runtime}-*", *PREPARE_ROUTES),
    ),
    "shared.runtime.declaration-effect": (
        ALL_RUNTIMES,
        (*PREPARE_ROUTES, "complete-{runtime}-*", "dispatch-{runtime}-*"),
    ),
    "shared.runtime.unavailable-delivery": (ALL_RUNTIMES, ("create-proposal-{runtime}-*",)),
    "shared.completion-accounting": (ALL_RUNTIMES, (*REVIEW_COORDINATOR_ROUTES, "complete-{runtime}-*")),
    "native.antigravity.hooks": (
        ("antigravity",),
        ("worker-{runtime}", "inspect-{runtime}-*", "close-{runtime}-*"),
    ),
    "native.detail.codex.git-command-approval": (
        ("codex",),
        ("worker-{runtime}", "complete-{runtime}-*", *PREPARE_ROUTES),
    ),
    "native.detail.mcp-entry": (ALL_RUNTIMES, ("inspect-{runtime}-*",)),
    "native.detail.codex.escalation-request": (
        ("codex",),
        ("worker-{runtime}", "complete-{runtime}-*", *PREPARE_ROUTES),
    ),
}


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
        carrying = {key for key, (_body, owners) in compiled.items() if "procedure.small-inline" in owners}
        self.assertEqual(expected, carrying)

    def test_brief_author_routes_carry_proportionate_verification_and_workers_keep_required_checks(self) -> None:
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        author_actions = (
            "prepare",
            "activate",
            "dispatch",
            "accept-checkpoint",
            "accept-review-and-continue",
            "pause",
            "block",
            "resume",
            "revise-item",
            "rebind-attempt",
            "return-for-correction",
            "review-candidate",
            "refresh-base",
            "complete",
            "close",
        )
        expected = {
            f"{action}-{runtime}-{suffix}"
            for action in author_actions
            for runtime in ALL_RUNTIMES
            for suffix in ACTION_ROUTES
        } | {
            f"continue-{runtime}-{suffix}"
            for runtime in ALL_RUNTIMES
            for suffix in ACTION_ROUTES
            if runtime in CHILD_HANDLE_RUNTIMES or suffix != "standard-single"
        }
        carrying = {key for key, (_body, owners) in compiled.items() if "shared.brief-verification" in owners}
        self.assertEqual(expected, carrying)

        for route in sorted(expected):
            with self.subTest(route=route):
                body, _owners = compiled[route]
                self.assertEqual(body.count(b"change-scoped verifier (e.g. `verify-changed`)"), 1)
                self.assertIn(b"targeted checks for uncovered requirements", body)
                self.assertIn(b"Omit package runs it covers", body)
                self.assertIn(b"Justify broad local checks by coverage gaps or repository requirements", body)
                self.assertIn(b"Leave other broad coverage to hosted CI", body)

        for runtime in ALL_RUNTIMES:
            with self.subTest(runtime=runtime):
                standard_body, _owners = compiled[f"prepare-{runtime}-standard-single"]
                self.assertIn(b"authority for each required local check", standard_body)
                for action in ("prepare", "activate", "continue"):
                    inline_body, _owners = compiled[f"{action}-{runtime}-small-single"]
                    self.assertIn(b"run the brief's check and any further checks needed for uncovered", inline_body)
                worker_body, _owners = compiled[f"worker-{runtime}"]
                self.assertIn(b"every mandatory basis-bearing verification command", worker_body)
                self.assertIn(b"do not silently replace a complete command by a narrower", worker_body)

    def test_worker_documents_omit_duplicate_runtime_owners(self) -> None:
        table = instruction_catalog.source()
        compiled = instruction_catalog.compile_documents(table)
        for runtime in instruction_catalog.RUNTIMES:
            _body, owners = compiled[f"worker-{runtime}"]
            with self.subTest(runtime=runtime):
                self.assertIn("shared.protocol.worker-lease", owners)
                self.assertNotIn("shared.runtime.verified-record-inputs", owners)
                self.assertNotIn(f"shared.runtime.{runtime}.permission-declarations", owners)
                self.assertNotIn(f"shared.runtime.{runtime}.waiting", owners)
                if runtime == "antigravity":
                    self.assertIn("shared.runtime.antigravity.child-waiting", owners)
                    self.assertIn("shared.runtime.antigravity.child-checkout-and-shell", owners)
                    self.assertNotIn("shared.runtime.antigravity.checkout-isolation", owners)

    def test_reviewer_documents_omit_worker_and_parent_only_blocks_and_keep_antigravity_child_rules(self) -> None:
        table = instruction_catalog.source()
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
                self.assertNotIn("shared.runtime.verified-record-inputs", owners)
                self.assertNotIn(f"shared.runtime.{runtime}.permission-declarations", owners)
                self.assertNotIn(f"shared.runtime.{runtime}.waiting", owners)
                self.assertNotIn("shared question rules", text)
                self.assertNotIn("Renew a live preparation or worker lease", text)
                self.assertIn("Exercise affected contracts and production entries", text)
                self.assertIn("the command, outcome, relevant coverage and exact reviewed Git commit", text)
                self.assertIn(
                    "Follow the exact delta commission for checks and allowed widening.",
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

    def test_a_recorded_role_consumer_delivers_an_owner_to_exactly_that_role_and_runtime(self) -> None:
        table = instruction_catalog.source()
        key = "shared.write-fences"
        cases: tuple[tuple[str, set[str]], ...] = (
            ("worker", {f"worker-{runtime}" for runtime in ALL_RUNTIMES}),
            ("reviewer:codex", {"reviewer-codex"}),
            ("prepare:codex", {f"prepare-codex-{route}" for route in ACTION_ROUTES}),
        )
        for consumer, expected in cases:
            changed = replace(table, owners=table.owners | {key: replace(table.owners[key], consumers=(consumer,))})
            with (
                self.subTest(consumer=consumer),
                patch.object(instruction_catalog, "_document_budget", return_value=100_000),
            ):
                compiled = instruction_catalog.compile_documents(changed)
                self.assertEqual(expected, {route for route, (_body, owners) in compiled.items() if key in owners})

    def test_optional_engineering_health_is_referenced_by_preparation_and_carried_by_no_document(self) -> None:
        relative = "skills/pinboard/references/engineering-health.md"
        title = (instruction_catalog.ROOT / relative).read_text().splitlines()[0]
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        expected = {
            route
            for route in compiled
            for runtime in ALL_RUNTIMES
            if any(fnmatchcase(route, pattern.format(runtime=runtime)) for pattern in PREPARE_PROCEDURE_ROUTES)
        }
        texts = {route: body.decode() for route, (body, _owners) in compiled.items()}
        self.assertEqual(expected, {route for route, text in texts.items() if relative in text})
        self.assertEqual(set(), {route for route, text in texts.items() if title in text})

    def test_completion_documents_omit_review_and_correction_procedures(self) -> None:
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        for runtime in ALL_RUNTIMES:
            for route in ACTION_ROUTES:
                with self.subTest(runtime=runtime, route=route):
                    _body, owners = compiled[f"complete-{runtime}-{route}"]
                    for owner in (
                        "procedure.review-coordinator",
                        "shared.amendment-boundary",
                        "shared.amendment-findings",
                        "shared.consolidation-pause",
                        "shared.checkpoint-advancement",
                    ):
                        self.assertNotIn(owner, owners)

    def test_escalation_briefing_is_delivered_on_demand_within_startup_budgets(self) -> None:
        table = instruction_catalog.source()
        compiled = instruction_catalog.compile_documents(table)
        sizes = instruction_catalog.validate_startup_composition()
        owners = {"procedure.review-coordinator", "shared.consolidation-pause"}
        sections = (b"lead the human handoff and recorded reason with the observed trigger", b"\n**Architect**\n")
        for runtime in ALL_RUNTIMES:
            with self.subTest(runtime=runtime):
                startup, startup_owners = compiled[f"coordinator-{runtime}"]
                self.assertTrue(owners.isdisjoint(startup_owners))
                self.assertLessEqual(len(startup), 17_600)
                self.assertTrue(all(size <= 17_600 for name, size in sizes.items() if name.endswith(f":{runtime}")))
                for section in sections:
                    self.assertNotIn(section, startup)
                for route in ACTION_ROUTES:
                    with self.subTest(route=route):
                        body, route_owners = compiled[f"return-for-correction-{runtime}-{route}"]
                        self.assertTrue(owners.issubset(route_owners))
                        self.assertEqual([1, 1], [body.count(section) for section in sections])
                        self.assertLess(body.index(sections[0]), body.index(sections[1]))
                        self.assertNotIn(b"**Pending decisions**", body)
                        self.assertIn(b"review-loop-circuit-breaker", body[body.index(sections[1]) :])

    def test_preparation_and_completion_documents_have_their_own_size_limit(self) -> None:
        table = instruction_catalog.source()
        key = "shared.write-fences"
        for action in ("prepare", "complete"):
            with tempfile.TemporaryDirectory() as directory:
                oversized = Path(directory) / "oversized.md"
                oversized.write_text("x" * 20_000)
                owner = replace(table.owners[key], source=str(oversized), consumers=(f"{action}:codex",))
                with (
                    self.subTest(action=action),
                    self.assertRaisesRegex(ValueError, rf"^{action}-codex-[a-z-]+: \d+ bytes exceeds 20000$"),
                ):
                    instruction_catalog.compile_documents(replace(table, owners=table.owners | {key: owner}))

    def test_a_rule_that_no_document_delivers_is_rejected(self) -> None:
        table = instruction_catalog.source()
        key = "shared.write-fences"
        for consumers, diagnostic in (
            (
                ("worker", "worker:claud-code"),
                f"Recorded consumer selects no instruction document: {key}: worker:claud-code",
            ),
            (("coordinator", "reviewing"), f"Recorded consumer selects no instruction document: {key}: reviewing"),
            *(
                (("worker", consumer), f"Recorded consumer selects no instruction document: {key}: {consumer}")
                for consumer in (
                    "prepare:size_class=standrd",
                    "continue:codx",
                    "all-actions:human-question",
                    "inspct",
                )
            ),
            ((), f"Instruction owner reaches no document: {key}"),
        ):
            changed = replace(table, owners=table.owners | {key: replace(table.owners[key], consumers=consumers)})
            with (
                self.subTest(consumers=consumers),
                patch.object(instruction_catalog, "source", return_value=changed),
                self.assertRaisesRegex(ValueError, f"^{diagnostic}$"),
            ):
                instruction_catalog.validate_generated()

    def test_a_source_file_without_an_owner_is_rejected(self) -> None:
        table = instruction_catalog.source()
        owners = {key: owner for key, owner in table.owners.items() if key != "shared.write-fences"}
        with (
            patch.object(instruction_catalog, "source", return_value=replace(table, owners=owners)),
            self.assertRaisesRegex(ValueError, r"^Instruction source has no owner: shared\.write-fences\.md$"),
        ):
            instruction_catalog.validate_generated()

    def test_only_markdown_files_count_as_instruction_sources(self) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(instruction_catalog, "SOURCES", Path(directory)),
        ):
            (Path(directory) / ".DS_Store").touch()
            instruction_catalog.validate_generated()
            (Path(directory) / "shared.stray.md").touch()
            with self.assertRaisesRegex(ValueError, r"^Instruction source has no owner: shared\.stray\.md$"):
                instruction_catalog.validate_generated()

    def test_rules_recorded_for_all_actions_reach_preparation_and_completion(self) -> None:
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        question_details = {
            "codex": "native.detail.codex.question-tool-selection",
            "claude-code": "native.detail.claude-code.question-tool-availability",
            "antigravity": "native.detail.antigravity.question-tool-and-headless-mode",
        }
        for runtime, detail in question_details.items():
            for phase in ("prepare", "activate", "complete"):
                for route in ACTION_ROUTES:
                    with self.subTest(runtime=runtime, phase=phase, route=route):
                        self.assertIn(detail, compiled[f"{phase}-{runtime}-{route}"][1])

    def test_shared_rules_reach_every_carrying_route_once(self) -> None:
        table = instruction_catalog.source()
        compiled = instruction_catalog.compile_documents(table)
        for key, (runtimes, patterns) in SHARED_RULE_ROUTES.items():
            rule = (instruction_catalog.ROOT / table.owners[key].source).read_text()
            expected = {
                route
                for route in compiled
                for runtime in runtimes
                if any(fnmatchcase(route, pattern.format(runtime=runtime)) for pattern in patterns)
            }
            with self.subTest(owner=key):
                self.assertEqual(expected, {route for route, (_body, owners) in compiled.items() if key in owners})
                for route in expected:
                    self.assertEqual(1, compiled[route][0].decode().count(rule), route)

    def test_launch_with_different_arguments_has_one_recovery_per_runtime(self) -> None:
        # An invalid Codex launch consumes its task name, so only the other runtimes may reuse the returned recipe.
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        for runtime in ALL_RUNTIMES:
            patterns = [pattern.format(runtime=runtime) for pattern in LAUNCH_ROUTES]
            routes = [route for route in compiled if any(fnmatchcase(route, pattern) for pattern in patterns)]
            self.assertTrue(routes)
            retries = int(runtime in CHILD_HANDLE_RUNTIMES)
            for route in routes:
                with self.subTest(route=route):
                    text = compiled[route][0].decode()
                    self.assertEqual(
                        retries, text.count("changed neither source nor lifecycle, stop it and retry once")
                    )
                    self.assertEqual(
                        retries, text.count("otherwise, or if that retry fails, obtain a fresh valid recipe")
                    )
                    self.assertEqual(
                        int(route.startswith("dispatch-")),
                        text.count("apply this runtime's retry rule where one is given and otherwise obtain a fresh"),
                    )
        # Text every runtime receives defers to the runtime's rule instead of naming one recovery.
        self.assertIn(
            "follow the current runtime's dispatch or review instructions first",
            compiled["recovery-launch"][0].decode(),
        )
        description = (instruction_catalog.SOURCES / "tool-contract.DISPATCH_TOOL.md").read_text()
        self.assertIn("stop it and recover the launch as the dispatch instructions direct", description)

    def test_amendment_boundary_follows_revision_into_child_continuation(self) -> None:
        # Includes expand one level, so continuation must name what its included revision procedure includes.
        table = instruction_catalog.source()
        rule = (instruction_catalog.ROOT / table.owners["shared.amendment-boundary"].source).read_text()
        for route, (body, owners) in instruction_catalog.compile_documents(table).items():
            carries = any(
                owner in owners
                for owner in ("procedure.amendment", "procedure.revision", "procedure.review-coordinator")
            )
            with self.subTest(route=route):
                self.assertEqual(int(carries), body.decode().count(rule))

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
            "A sibling PR's exclusion is an unverified choice unless Pinboard records the human's decision",
            "If unrecorded, check its feasibility and independent reason",
            "ask if it changes the promised outcome or would introduce or widen a material limitation",
            "Before any human or host pause, check touched paths in local main past the recorded base",
            "without fetching",
        ):
            with self.subTest(element=element):
                self.assertIn(element, rule)

    def test_brief_routes_count_producers_and_silent_defaults_and_keep_one_site_local(self) -> None:
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        for runtime in ALL_RUNTIMES:
            for action in ("prepare", "activate", "rebind-attempt"):
                for checkpoints in ("single", "checkpoints"):
                    route = f"{action}-{runtime}-standard-{checkpoints}"
                    with self.subTest(route=route):
                        text = compiled[route][0].decode()
                        self.assertIn(
                            "Count the existing producers, harnesses and streams of each changed behavior", text
                        )
                        self.assertIn("each touched builder or constructor for a silent default", text)
                        self.assertIn("One site with no silent default stays local", text)
                        self.assertIn("consolidate or explicitly bound them before dispatch", text)
                        self.assertIn("After a committed failure inspect current state, never replay", text)

    def test_preparation_routes_declare_operating_envelopes_and_require_recorded_exclusions(self) -> None:
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        routes = [
            route
            for route in compiled
            for runtime in ALL_RUNTIMES
            if any(fnmatchcase(route, pattern.format(runtime=runtime)) for pattern in PREPARE_PROCEDURE_ROUTES)
        ]
        self.assertEqual(4 * len(ALL_RUNTIMES) * len(ACTION_ROUTES), len(routes))
        for route in routes:
            with self.subTest(route=route):
                text = compiled[route][0].decode()
                for element in (
                    *OPEN_SUBSTRATES,
                    "other work needs none",
                    "A v6 brief, including a small item's with checkpoints, cites the definition's exact envelope",
                    "If it has none, state one in scope prose from documented supported use and continue",
                    "A small brief without checkpoints uses free-text exclusions",
                    "Require the same envelope in the owning module's docstring",
                    "is an unverified implementation choice unless a Pinboard item definition, amendment or recorded "
                    "decision carries the human's words or decision",
                    "Recorded human decisions stand",
                    "only if it changes the promised outcome or introduces or widens a material limitation",
                ):
                    self.assertIn(element, text)

    def test_brief_reviewers_check_producers_envelopes_exclusions_and_local_main(self) -> None:
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        for runtime in ALL_RUNTIMES:
            with self.subTest(runtime=runtime):
                text = compiled[f"reviewer-{runtime}"][0].decode()
                for element in (
                    *OPEN_SUBSTRATES,
                    "count each changed behavior's producers, harnesses and streams in source",
                    "Return needs-correction when an uncounted parallel producer or silent default",
                    "a single site without one stays local",
                    "Also return needs-correction when work on a syntactic source scanner",
                    "lacks an operating envelope or its module-docstring requirement",
                    "only when a Pinboard definition, amendment, recorded decision or product_decision_and_provenance "
                    "carries the human's words or decision",
                    "Cite a supported path or in-scope contract to block, even inside an envelope",
                    "Report cases beyond those limits as observations",
                    "seek one in local main since the recorded base on touched paths, without fetching",
                ):
                    self.assertIn(element, text)

    def test_architect_audit_reaches_return_and_dispatch_with_inputs_ordered_output_and_launch_failure(self) -> None:
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        ordered_output = (
            "Require this output in order",
            "user or product consequence in 1 to 2 plain sentences",
            "exact file:line of the current finding",
            "count of remaining matching siblings (0, or N with each location)",
            "One recommended option among continue, descope or bound or waive, and redesign",
        )
        for runtime in ALL_RUNTIMES:
            for action in ("return-for-correction", "dispatch"):
                for route in ACTION_ROUTES:
                    with self.subTest(runtime=runtime, action=action, route=route):
                        text = compiled[f"{action}-{runtime}-{route}"][0].decode()
                        for element in (
                            "one fresh read-only Architect Audit subagent",
                            "One audit covers both for the same protected candidate",
                            "A second consecutive `consolidate` for the same `target_owner` is dispatched",
                            "protected candidate, current independent review, result, accepted brief and definition, "
                            "`observed` return facts and the recommendation rubric text",
                            "Do not give it your draft assessment or preferred option",
                            "Reopening already-reviewed code is not a permitted reason against redesign",
                            "the audit did not run and why",
                            *ordered_output,
                        ):
                            self.assertIn(element, text)
                        positions = [text.index(element) for element in ordered_output]
                        self.assertEqual(sorted(positions), positions)

    def test_reviewers_enumerate_the_whole_seam_in_every_candidate_review(self) -> None:
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        for runtime in ALL_RUNTIMES:
            with self.subTest(runtime=runtime):
                text = compiled[f"reviewer-{runtime}"][0].decode()
                self.assertIn("In every candidate review round and diff shape", text)
                self.assertIn(
                    "enumerate every matching site on the touched seam across the diff and owning module in one verdict",
                    text,
                )
                self.assertIn("Accepted `non_scope` and declared best-effort limits bound the sweep", text)
                self.assertIn("coverage gap permitting a sweep of that seam only", text)

    def test_workers_audit_four_seam_points_only_on_the_trigger(self) -> None:
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        for runtime in ALL_RUNTIMES:
            with self.subTest(runtime=runtime):
                text = compiled[f"worker-{runtime}"][0].decode()
                for element in (
                    "only when the candidate adds or reshapes an owner of shared state, lifecycle or projections",
                    "changes what an existing helper or snapshot signature means",
                    "or consolidates 2 or more callers",
                    "for each candidate, including correction rounds",
                    "Any other candidate skips the audit",
                    "no separate review agent is required",
                    "one closed owner decides each transition and returns outcomes its callers must handle",
                    "No parallel flag shadows its state",
                    "no optional identity or boolean is overloaded to carry policy",
                    "breaks that signature. Otherwise audit every production and test caller",
                    "partial or timed-out reads, consecutive quiet and fault lifecycle transitions, "
                    "and mid-flight mutations",
                    "Fix what the audit finds within accepted scope before submitting",
                ):
                    self.assertIn(element, text)

    def test_initial_reviewers_sweep_the_same_four_seam_points(self) -> None:
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        for runtime in ALL_RUNTIMES:
            with self.subTest(runtime=runtime):
                text = compiled[f"reviewer-{runtime}"][0].decode()
                for element in (
                    "In an initial candidate review, when the change",
                    "adds or reshapes a shared state, lifecycle or projection owner",
                    "changes an existing helper or snapshot signature's meaning",
                    "or consolidates 2+ callers",
                    "check 4 points on each such site in one verdict",
                    "one closed transition owner, outcomes callers must handle, no shadow flags",
                    "no optional identity or boolean carrying policy",
                    "changed meaning breaks the signature or all production and test callers are audited",
                    "tests for orthogonal interleavings",
                ):
                    self.assertIn(element, text)

    def test_reviewers_block_avoidable_closed_type_sites_and_keep_the_open_boundary_allowance(self) -> None:
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        for runtime in instruction_catalog.RUNTIMES:
            with self.subTest(runtime=runtime):
                body, _owners = compiled[f"reviewer-{runtime}"]
                text = body.decode()
                self.assertIn("Apply accepted `non_scope` when choosing the sibling.", text)
                self.assertIn(
                    "For a best-effort heuristic, select a case governed by the declared supported behavior", text
                )
                self.assertIn("searching for a sibling only when no such finding exists", text)
                self.assertIn("scan the touched subsystem for parallel hand-synced inventories or formatters", text)
                self.assertIn("or a new single-variant policy predicate", text)
                self.assertIn("On an already-closed enum or sealed type, return needs-correction", text)
                self.assertIn("would replace even 1 avoidable memory-enforced site", text)
                self.assertIn("A subset predicate that stays correct for any new variant satisfies this check", text)
                self.assertIn(
                    "At genuinely open or cross-layer boundaries, 0 to 2 memory-enforced sites satisfy this check", text
                )
                self.assertIn("At 3 or more in one layer, return a needs-correction verdict", text)
                self.assertIn("If either fix would change scope or an accepted contract", text)

    def test_recommendation_rubric_precedent_check_and_touched_file_cleanup_reach_target_routes(self) -> None:
        table = instruction_catalog.source()
        rubric = (instruction_catalog.ROOT / table.owners["core.recommendation-rubric"].source).read_text()
        compiled = instruction_catalog.compile_documents(table)
        for runtime in instruction_catalog.RUNTIMES:
            with self.subTest(role="coordinator", runtime=runtime):
                body, owners = compiled[f"coordinator-{runtime}"]
                text = body.decode()
                self.assertIn("core.recommendation-rubric", owners)
                self.assertEqual(1, text.count(rubric))
                self.assertIn("Product truth and live behavior come first", text)
                self.assertIn("Undecided product fork", text)
                self.assertIn("Settled-rule defect", text)
                self.assertIn("Routine local choice", text)
            for role in ("worker", "reviewer"):
                body, owners = compiled[f"{role}-{runtime}"]
                self.assertIn("core.recommendation-rubric", owners)
                self.assertEqual(1, body.decode().count(rubric))
            for route in (
                f"prepare-{runtime}-standard-single",
                f"prepare-{runtime}-standard-checkpoints",
                f"activate-{runtime}-standard-single",
                f"activate-{runtime}-standard-checkpoints",
                f"rebind-attempt-{runtime}-standard-single",
                f"rebind-attempt-{runtime}-standard-checkpoints",
            ):
                with self.subTest(role="brief", runtime=runtime, route=route):
                    text = compiled[route][0].decode()
                    self.assertIn("Precedent and Shared-Owner Check:", text)
                    self.assertIn("parallel inventories are consolidated onto one owner upfront", text)
            for route in (
                f"review-candidate-{runtime}-standard-single",
                f"refresh-base-{runtime}-standard-single",
                f"return-for-correction-{runtime}-standard-single",
                f"accept-checkpoint-{runtime}-standard-checkpoints",
                f"accept-review-and-continue-{runtime}-standard-checkpoints",
            ):
                with self.subTest(role="review-coordinator", runtime=runtime, route=route):
                    text = compiled[route][0].decode()
                    self.assertIn("non-contract tidy-ups that preserve behavior inside already-edited files", text)
                    self.assertIn("Hold the stop boundary for untouched files' pre-existing defects", text)
                    self.assertIn("Apply the fold-in rule", text)

    def test_decision_layer_precedence_fallbacks_and_exposed_ceilings_reach_target_routes(self) -> None:
        compiled = instruction_catalog.compile_documents(instruction_catalog.source())
        for runtime in instruction_catalog.RUNTIMES:
            with self.subTest(role="coordinator", runtime=runtime):
                body, _owners = compiled[f"coordinator-{runtime}"]
                text = body.decode()
                self.assertNotIn("Experiments decide neither adoption nor disposal", text)
                self.assertIn("Distinguish three decision roles: required product goals", text)
                self.assertIn("hard constraints verified read-only at the owning boundary", text)
                self.assertIn("falsified exploratory mechanism carries zero independent authority", text)
                self.assertIn("pre-authorized falsification fallback proceed autonomously without a pause", text)
                self.assertIn(
                    "Adopting an unrequested prototype or changing a required product goal remains strictly human-gated",
                    text,
                )
                self.assertIn("newly exposed pre-existing external platform ceiling", text)
                self.assertIn("introduced or widened limitation", text)
                self.assertIn("goal served, mechanism or budget and falsification fallback", text)
                self.assertIn("dominated dead-code or ungrounded investigation options", text)

            for route in (
                f"prepare-{runtime}-standard-single",
                f"prepare-{runtime}-small-single",
            ):
                with self.subTest(role="prepare", runtime=runtime, route=route):
                    body, _owners = compiled[route]
                    text = body.decode()
                    self.assertIn("pre-authorized falsification fallback proceed autonomously without a pause", text)
                    self.assertIn("Adopting an unrequested prototype or changing a required product goal", text)

            for route in (f"prepare-{runtime}-standard-single", f"prepare-{runtime}-standard-checkpoints"):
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
                self.assertIn(
                    "A falsified probe closes under its pre-authorized fallback when the external ceiling is "
                    "verified and documented.",
                    text,
                )
                self.assertIn("Block abandoned goals, unapproved prototypes and introduced or widened limits.", text)
                self.assertIn("newly exposed pre-existing external platform ceiling", text)
                self.assertIn("introduced or widened limitation", text)

    def test_design_note_authoring_rule_reaches_coordinators_and_tool_contract(self) -> None:
        table = instruction_catalog.source()
        rule = (instruction_catalog.ROOT / table.owners["core.design-note-authoring"].source).read_text()
        compiled = instruction_catalog.compile_documents(table)
        for runtime in instruction_catalog.RUNTIMES:
            with self.subTest(runtime=runtime):
                coordinator_body, coordinator_owners = compiled[f"coordinator-{runtime}"]
                self.assertIn("core.design-note-authoring", coordinator_owners)
                self.assertEqual(1, coordinator_body.decode().count(rule))
                for role in ("worker", "reviewer"):
                    _body, role_owners = compiled[f"{role}-{runtime}"]
                    self.assertNotIn("core.design-note-authoring", role_owners)
        contract_text = (instruction_catalog.SOURCES / "tool-contract.DESIGN_NOTE_TOOL.md").read_text().strip()
        self.assertEqual(design_note_operations.DESIGN_NOTE.description, contract_text)
        self.assertIn("verify each item obligation end-to-end at its owning boundary", contract_text)
        self.assertIn("start-blocking contradictions or missing prerequisites", contract_text)


class DuplicateProseTest(unittest.TestCase):
    RULE = "Stop the affected operation, report the exact missing input and wait for the owner."

    def test_a_copied_rule_names_both_owners_and_the_whole_repeated_passage(self) -> None:
        cases = (
            ("procedure.first.md", "shared.second.md"),
            ("shared.runtime.claude-code.launch.md", "shared.runtime.codex.launch.md"),
            ("procedure.first.md", "tool-contract.FIRST_TOOL.md"),
        )
        repeated = "stop the affected operation report the exact missing input and wait for the owner"
        for first, second in cases:
            with self.subTest(first=first, second=second), self.assertRaises(ValueError) as raised:
                instruction_catalog.check_duplicate_prose(
                    {
                        first: f"One owner introduces the rule. {self.RULE} Then it continues.",
                        second: self.RULE.upper().replace(" ", "\n").replace(",", ";"),
                    }
                )
            self.assertIn(f'{first} and {second} repeat "{repeated}"', str(raised.exception))

    def test_separate_copied_passages_are_each_reported(self) -> None:
        other = "Keep one writer in each checkout until the reviewer has returned a verdict."
        with self.assertRaises(ValueError) as raised:
            instruction_catalog.check_duplicate_prose(
                {"core.first.md": f"{self.RULE} Unrelated text. {other}", "role.second.md": f"{other} {self.RULE}"}
            )
        self.assertEqual(2, str(raised.exception).count("core.first.md and role.second.md repeat"))

    def test_two_tool_descriptions_may_share_wording(self) -> None:
        instruction_catalog.check_duplicate_prose(
            {"tool-contract.FIRST_TOOL.md": self.RULE, "tool-contract.SECOND_TOOL.md": self.RULE}
        )

    def test_short_shared_idioms_pass(self) -> None:
        idiom = "source-checkout, shared-work-root and git-metadata"
        instruction_catalog.check_duplicate_prose(
            {
                "procedure.first.md": f"Report {idiom} before cleanup.",
                "shared.second.md": f"The map is keyed by {idiom} with one status each.",
            }
        )

    def test_current_sources_have_one_owner_per_passage(self) -> None:
        instruction_catalog.validate_single_owner_prose()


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

    def test_stat_keyed_caches_invalidate_across_patched_roots_and_mutated_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = _startup_tree(root)
            sources = root / "skills/pinboard/sources"
            sources.mkdir(parents=True)
            rule = sources / "rule.md"
            rule.write_text("Stop the affected operation, report the exact missing input and wait for the owner.")
            other = sources / "other.md"
            other.write_text("Keep distinct instruction passages owned by one file.")
            test_file = root / "tests/test_sample.py"
            test_file.parent.mkdir(parents=True)
            test_file.write_text("class SampleTest:\n    def test_alpha(self) -> None:\n        pass\n")

            with (
                patch.object(instruction_catalog, "ROOT", root),
                patch.object(instruction_catalog, "OUTPUT", output),
                patch.object(instruction_catalog, "SOURCES", sources),
            ):
                instruction_catalog.validate_single_owner_prose()
                initial = instruction_catalog.validate_startup_composition()

                # Same-timestamp size change on hook and server ASTs must invalidate stat-keyed caches.
                server_path = root / "src/pinboard/mcp/server.py"
                server_mtime = server_path.stat().st_mtime_ns
                server_path.write_text("server(instructions='mcp-extended')\n")
                os.utime(server_path, ns=(server_mtime, server_mtime))

                claude_hook = root / "src/pinboard/claude_hook.py"
                hook_mtime = claude_hook.stat().st_mtime_ns
                claude_hook.write_text("def session_start_main():\n    context = 'hook-extended'\n")
                os.utime(claude_hook, ns=(hook_mtime, hook_mtime))

                updated = instruction_catalog.validate_startup_composition()
                self.assertEqual(initial["pinboard:codex"] + len("-extended"), updated["pinboard:codex"])
                self.assertEqual(
                    initial["pinboard:claude-code"] + 2 * len("-extended"),
                    updated["pinboard:claude-code"],
                )

                # Same-length, bumped-mtime edits on prose sources and implementing-test ASTs must invalidate too.
                other_mtime = other.stat().st_mtime_ns
                other.write_text(rule.read_text())
                os.utime(other, ns=(other_mtime + 1_000, other_mtime + 1_000))
                with self.assertRaisesRegex(ValueError, "Instruction prose is copied"):
                    instruction_catalog.validate_single_owner_prose()

                table = instruction_catalog.InstructionSources(
                    schema="pinboard-guidance-classification/v3",
                    owners={
                        "tool-returns.sample": instruction_catalog.Owner(
                            source="skills/pinboard/sources/rule.md",
                            consumers=(),
                            kind="tool-returns",
                            includes=(),
                            implementing_tests=("tests/test_sample.py::SampleTest.test_alpha",),
                        )
                    },
                )
                instruction_catalog._validate_test_links(table)
                test_mtime = test_file.stat().st_mtime_ns
                test_file.write_text("class SampleTest:\n    def test_bravo(self) -> None:\n        pass\n")
                os.utime(test_file, ns=(test_mtime + 1_000, test_mtime + 1_000))
                with self.assertRaisesRegex(ValueError, "Implementing-test selector does not resolve"):
                    instruction_catalog._validate_test_links(table)
