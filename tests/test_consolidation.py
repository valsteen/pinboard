"""Native campaign consolidation commits exactly its separately confirmed selected map."""

import io
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch

import msgspec

from pinboard.adapters.files.models import UnavailableViewRefresh, ViewWarning
from pinboard.adapters.sqlite import lifecycle
from pinboard.adapters.sqlite import state as sqlite_state
from pinboard.adapters.sqlite.artifact_blobs import ArtifactPurgedError
from pinboard.adapters.sqlite.store import SQLiteWorkStore
from pinboard.application import consolidation, consolidation_models, stored_state
from pinboard.domain import decision_models, work_models
from pinboard.domain.errors import DecisionFailure
from pinboard.domain.identifiers import ActionId, AttemptId, HistoryId, HistorySubjectId, HostId, TaskId, WorkItemId
from pinboard.mcp import common as mcp_common
from pinboard.mcp import execution
from pinboard.mcp import server as mcp_server
from tests.artifact_support import read_artifact_bytes
from tests.checkpoint_support import CheckpointFixture, CheckpointPackageSupport, predecessor_checkpoint_fixture
from tests.domain_support import expect_success
from tests.native_support import NativeTools
from tests.sqlite_support import (
    inspect_state,
)
from tests.support import HOLD_UNBLOCKER, JsonObject, JsonValue
from tests.test_proposals import proposal


class ConsolidationReceiptCompatibilityTest(TestCase):
    def test_v1_receipt_validates_original_bytes_and_v2_is_unsupported(self) -> None:
        preview = {
            "schema": "pinboard-consolidation-preview/v1",
            "selection": {"sources": ["source-a", "source-b"]},
            "selected_items": [],
            "campaign": {"item_id": "campaign", "revision": 1, "digest": "a" * 64, "definition": {"title": "Campaign"}},
            "dependents": [],
            "replacements": [],
            "attempt_authorities": [],
            "preparation_authorities": [],
            "live_attempt_authorities": [],
            "live_preparation_authorities": [],
            "queue_changes": [],
            "lifecycle_effect": "Supersede the selected sources.",
            "checkpoint_effect": "Consumers wait for the campaign.",
        }
        confirmation = "Yes, consolidate the selected sources."
        input_record = {
            "schema": "pinboard-consolidation/v1",
            "preview": preview,
            "binding": {
                "schema": "pinboard-consolidation-binding/v1",
                "work_root": "/example/.pinboard",
                "preview_sha256": sha256(msgspec.json.encode(preview, order="sorted")).hexdigest(),
            },
            "human_confirmation": confirmation,
        }
        outcome = {"outcome": "consolidated", "evidence": confirmation}
        receipt = stored_state.StoredTransitionReceipt(
            HistoryId(1),
            1,
            ActionId("consolidate:campaign"),
            decision_models.ActionKind.CONSOLIDATE,
            HistorySubjectId("campaign"),
            None,
            decision_models.AuthorizationKind.PROJECT,
            TaskId("human"),
            HostId("local"),
            "pinboard-consolidation/v1",
            work_models.CanonicalJson(msgspec.json.encode(input_record, order="sorted")),
            "transition-receipt/v1",
            work_models.CanonicalJson(msgspec.json.encode(outcome, order="sorted")),
            datetime(2026, 1, 1, tzinfo=UTC),
        )
        self.assertIsNone(consolidation.receipt_failure(receipt))
        self.assertEqual(
            "Consolidation receipt does not name its campaign.",
            consolidation.receipt_failure(replace(receipt, subject_id=HistorySubjectId("another-campaign"))),
        )
        self.assertEqual(
            "Consolidation input schema 'pinboard-consolidation/v2' is unsupported.",
            consolidation.receipt_failure(replace(receipt, input_schema="pinboard-consolidation/v2")),
        )


class ConsolidationTest(CheckpointPackageSupport):
    def roots(self, fixture: CheckpointFixture) -> JsonObject:
        return {"project_root": str(fixture.project), "work_root": str(fixture.work)}

    def current(self, fixture: CheckpointFixture, item: str) -> JsonObject:
        return fixture.call_advertised_tool(
            mcp_server.ITEM_DEFINITION_TOOL,
            {"request": {**self.roots(fixture), "operation": "current", "item_id": item}},
        )

    def create(self, fixture: CheckpointFixture, item: str) -> None:
        value = proposal()
        value["proposal_id"] = item
        result = fixture.call_advertised_tool(
            mcp_server.PROPOSAL_CREATE_TOOL,
            {**self.roots(fixture), "proposal": value, "actor_task_id": "human", "actor_host_id": "local"},
        )
        self.assertEqual("committed", result["status"], result)

    def revise(self, fixture: CheckpointFixture, item: str, changes: JsonObject) -> JsonObject:
        current = self.current(fixture, item)
        definition = {**self.json_object(current["definition"]), **changes}
        if "checkpoints" in changes and "route_facts" not in changes:
            definition["route_facts"] = {
                **self.json_object(definition["route_facts"]),
                "declares_checkpoints": bool(changes["checkpoints"]),
            }
        return fixture.call_advertised_tool(
            mcp_server.TRANSITION_TOOL,
            self.native_transition_request(
                fixture,
                self.project_action(fixture, f"revise-item:{item}"),
                {
                    "schema": "pinboard-item-revision/v1",
                    "expected_revision": current["definition_revision"],
                    "expected_digest": current["definition_digest"],
                    "source_task": "human",
                    "reason": "Keep the accepted work current.",
                    "definition": definition,
                },
            ),
        )

    def selection(
        self, fixture: CheckpointFixture, sources: tuple[str, ...], campaign: str, create: bool
    ) -> JsonObject:
        definition = self.json_object(self.current(fixture, sources[0] if create else campaign)["definition"])
        definition = {
            **definition,
            "title": "Combined campaign",
            "dependencies": [],
            "checkpoints": [*self.json_array(definition.get("checkpoints", [])), "usable"],
            "route_facts": {
                **self.json_object(definition["route_facts"]),
                "size_class": "campaign",
                "declares_checkpoints": True,
            },
        }
        return {
            "sources": [
                {"item_id": item, "replacement_cost": "The campaign owns this source's complete work."}
                for item in sources
            ],
            "campaign": {"item_id": campaign, "create": create, "definition": definition},
            "checkpoint_targets": [],
            "membership_intent": {"kind": "no-initiatives"},
        }

    def preview(self, fixture: CheckpointFixture, selection: JsonObject) -> JsonObject:
        return fixture.call_advertised_tool(
            mcp_server.CONSOLIDATE_TOOL,
            {
                "request": {
                    **self.roots(fixture),
                    "operation": "preview",
                    "selection": selection,
                    "actor_task_id": "human",
                }
            },
        )

    def confirm_request(self, fixture: CheckpointFixture, selection: JsonObject, preview: JsonObject) -> JsonObject:
        return {
            "request": {
                **self.roots(fixture),
                "operation": "confirm",
                "selection": selection,
                "binding": preview["binding"],
                "human_confirmation": "Yes, consolidate this complete displayed map.",
                "actor_task_id": "human",
                "actor_host_id": "local",
            }
        }

    def confirm(self, fixture: CheckpointFixture, selection: JsonObject, preview: JsonObject) -> JsonObject:
        return fixture.call_advertised_tool(
            mcp_server.CONSOLIDATE_TOOL, self.confirm_request(fixture, selection, preview)
        )

    def create_initiative(self, fixture: CheckpointFixture, initiative_id: str) -> None:
        result = fixture.call_advertised_tool(
            mcp_server.INITIATIVE_TOOL,
            {
                "request": {
                    **self.roots(fixture),
                    "operation": "create",
                    "initiative_id": initiative_id,
                    "title": initiative_id,
                    "goal": "Keep the selected work aligned",
                    "rationale": "Make campaign scope explicit",
                    "success_signal": "The selected work remains grouped",
                    "project_references": [],
                    "human": "Project owner",
                    "date": "2026-10-16",
                    "reason": "Define the initiative",
                    "actor_task_id": "human",
                    "actor_host_id": "local",
                }
            },
        )
        self.assertEqual("committed", result["status"], result)

    def test_source_membership_change_invalidates_preview_without_partial_consolidation(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        for item in ("source-a", "source-b"):
            self.create(fixture, item)
        self.create_initiative(fixture, "campaign-scope")
        self.create_initiative(fixture, "source-scope")
        selection = self.selection(fixture, ("source-a", "source-b"), "campaign", True)
        selection["membership_intent"] = {
            "kind": "initiative",
            "initiative_id": "campaign-scope",
            "expected_revision": 1,
            "attribution": {
                "human": "Project owner",
                "date": "2026-10-16",
                "reason": "Keep the campaign in scope",
            },
        }
        preview = self.preview(fixture, selection)
        self.assertEqual("ok", preview["status"], preview)
        self.assertIn("source_dispositions", self.json_object(preview["preview"]))

        changed = fixture.call_advertised_tool(
            mcp_server.INITIATIVE_TOOL,
            {
                "request": {
                    **self.roots(fixture),
                    "operation": "member-add",
                    "initiative_id": "source-scope",
                    "expected_revision": 1,
                    "item_id": "source-a",
                    "human": "Project owner",
                    "date": "2026-10-17",
                    "reason": "Assign the source explicitly",
                    "actor_task_id": "human",
                    "actor_host_id": "local",
                }
            },
        )
        self.assertEqual("committed", changed["status"], changed)
        before_confirm = inspect_state(fixture.store)
        rejected = self.confirm(fixture, selection, preview)
        self.assertEqual("ACTION_NOT_AVAILABLE", rejected["code"], rejected)
        self.assertEqual(before_confirm, inspect_state(fixture.store))

    def test_reopened_source_off_roadmap_episode_invalidates_preview(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.create(fixture, "source")
        marked = fixture.call_advertised_tool(
            mcp_server.INITIATIVE_TOOL,
            {
                "request": {
                    **self.roots(fixture),
                    "operation": "mark-off-roadmap",
                    "item_id": "source",
                    "expected_disposition_revision": 0,
                    "human": "Project owner",
                    "date": "2026-10-16",
                    "reason": "Keep the source outside initiatives",
                    "actor_task_id": "human",
                    "actor_host_id": "local",
                }
            },
        )
        self.assertEqual("committed", marked["status"], marked)
        first = next(
            episode
            for episode in inspect_state(fixture.store).off_roadmap_episodes
            if episode.item_id == WorkItemId("source") and episode.closed is None
        )
        selection = self.selection(fixture, ("source",), "campaign", True)
        preview = self.preview(fixture, selection)
        self.assertEqual("ok", preview["status"], preview)
        source_disposition = self.json_object(
            self.json_array(self.json_object(preview["preview"])["source_dispositions"])[0]
        )
        self.assertEqual(first.episode, source_disposition["active_off_roadmap_episode"])

        cleared = fixture.call_advertised_tool(
            mcp_server.INITIATIVE_TOOL,
            {
                "request": {
                    **self.roots(fixture),
                    "operation": "clear-off-roadmap",
                    "item_id": "source",
                    "expected_disposition_revision": first.opened.project_revision,
                    "expected_episode": first.episode,
                    "human": "Project owner",
                    "date": "2026-10-17",
                    "reason": "Return the source to planning",
                    "actor_task_id": "human",
                    "actor_host_id": "local",
                }
            },
        )
        self.assertEqual("committed", cleared["status"], cleared)
        closed = next(
            episode
            for episode in inspect_state(fixture.store).off_roadmap_episodes
            if episode.item_id == WorkItemId("source") and episode.episode == first.episode
        )
        assert closed.closed is not None
        reopened = fixture.call_advertised_tool(
            mcp_server.INITIATIVE_TOOL,
            {
                "request": {
                    **self.roots(fixture),
                    "operation": "mark-off-roadmap",
                    "item_id": "source",
                    "expected_disposition_revision": closed.closed.project_revision,
                    "human": "Project owner",
                    "date": "2026-10-18",
                    "reason": "Reopen off-roadmap disposition",
                    "actor_task_id": "human",
                    "actor_host_id": "local",
                }
            },
        )
        self.assertEqual("committed", reopened["status"], reopened)

        before_confirm = inspect_state(fixture.store)
        rejected = self.confirm(fixture, selection, preview)
        self.assertEqual("ACTION_NOT_AVAILABLE", rejected["code"], rejected)
        self.assertEqual(before_confirm, inspect_state(fixture.store))

    def test_new_campaign_carries_distinct_origins_and_converging_waits_through_reload(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        for item in ("source-a", "source-b", "consumer"):
            self.create(fixture, item)
        self.assertEqual(
            "committed", self.revise(fixture, "consumer", {"dependencies": ["source-a", "source-b"]})["status"]
        )
        self.assertEqual(
            "committed",
            self.revise(
                fixture,
                "source-b",
                {
                    "obligations": [
                        {
                            "obligation_id": "sqlite-persistence",
                            "statement": "The proposal persists through SQLite.",
                            "deferral_policy": "allowed",
                        }
                    ]
                },
            )["status"],
        )
        selection = self.selection(fixture, ("source-a", "source-b"), "campaign", True)
        before = inspect_state(fixture.store)
        files_before = {
            path.relative_to(fixture.work): path.read_bytes()
            for path in fixture.work.rglob("*")
            if path.is_file() and path.suffix != ".sqlite3"
        }
        preview = self.preview(fixture, selection)
        self.assertEqual("ok", preview["status"], preview)
        self.assertEqual(before, inspect_state(fixture.store))
        self.assertEqual(
            files_before,
            {
                path.relative_to(fixture.work): path.read_bytes()
                for path in fixture.work.rglob("*")
                if path.is_file() and path.suffix != ".sqlite3"
            },
        )
        queue_before = fixture.store.read_overview_page(0, 1).queue_revision
        result = self.confirm(fixture, selection, preview)
        self.assertEqual("committed", result["status"], result)
        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
        self.assertEqual(queue_before + 1, fresh.read_overview_page(0, 1).queue_revision)
        after = inspect_state(fresh)
        record = msgspec.json.decode(
            bytes(after.transition_receipts[-1].input_payload), type=consolidation_models.Record
        )
        self.assertEqual(
            msgspec.json.encode(preview["preview"], order="sorted"), msgspec.json.encode(record.preview, order="sorted")
        )
        self.assertIsNone(consolidation.receipt_failure(after.transition_receipts[-1]))
        source_definitions: dict[WorkItemId, stored_state.ItemDefinitionRevision] = {
            value.item_id: value
            for value in after.lifecycle.definition_revisions
            if value.item_id in {"source-a", "source-b"}
        }
        campaign = self.json_object(self.current(fixture, "campaign")["definition"])
        carried = [
            self.json_object(value)
            for value in self.json_array(campaign["obligations"])
            if self.json_object(value).get("origin") is not None
        ]
        self.assertEqual(2, len(carried))
        self.assertEqual({"source-a", "source-b"}, {self.json_object(value["origin"])["item_id"] for value in carried})
        for value in carried:
            origin = self.json_object(value["origin"])
            source = source_definitions[WorkItemId(str(origin["item_id"]))]
            self.assertIsInstance(source.definition, work_models.WorkItemDefinition)
            assert isinstance(source.definition, work_models.WorkItemDefinition)
            self.assertEqual(source.revision, origin["definition_revision"])
            self.assertEqual(source.definition.obligations[0].statement, value["statement"])
            self.assertEqual(source.definition.obligations[0].deferral_policy.value, value["deferral_policy"])
            coverage = fixture.call_advertised_tool(
                mcp_server.OBLIGATION_COVERAGE_TOOL,
                {
                    "request": {
                        **self.roots(fixture),
                        "operation": "pair",
                        "source_item": origin["item_id"],
                        "replacement_item": "campaign",
                    }
                },
            )
            self.assertTrue(
                all(
                    self.json_object(row)["status"] == "covered"
                    for row in self.json_array(self.json_object(coverage["coverage"])["obligations"])
                )
            )
        self.assertEqual(
            ["campaign"], self.json_object(self.current(fixture, "consumer")["definition"])["dependencies"]
        )
        dependent = fresh.read_item_status(WorkItemId("consumer"))
        assert dependent is not None
        self.assertFalse(dependent.dependencies[0].satisfied)
        statuses = {value.item_id: value.state for value in after.lifecycle.work_items}
        self.assertEqual(stored_state.StoredWorkItemState.SUPERSEDED, statuses[WorkItemId("source-a")])
        self.assertEqual(stored_state.StoredWorkItemState.SUPERSEDED, statuses[WorkItemId("source-b")])
        overview = fixture.call_advertised_tool(
            mcp_server.OVERVIEW_TOOL, self.roots(fixture) | {"max_items": 25, "continuation": None}
        )
        self.assertIn("campaign", str(overview))
        views_before = {
            path.relative_to(fixture.work): path.read_bytes()
            for path in (fixture.work / "views").rglob("*")
            if path.is_file()
        }
        self.assertEqual(0, self.run_cli(*fixture.common, "views", "rebuild")[0])
        self.assertEqual(
            views_before,
            {selector: (fixture.work / selector).read_bytes() for selector in views_before},
        )
        self.assertEqual(0, self.run_cli(*fixture.common, "validate")[0])
        exported = self.run_json_cli(*fixture.common, "export")
        self.assertIn("pinboard-consolidation/v3", str(exported))

    def test_authored_exact_origin_is_retained_once_while_unauthored_sources_still_carry(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        for item in ("source-a", "source-b", "control-source"):
            self.create(fixture, item)
        source_a = self.current(fixture, "source-a")
        source_a_obligation = self.json_object(
            self.json_array(self.json_object(source_a["definition"])["obligations"])[0]
        )
        source_b = self.current(fixture, "source-b")
        source_b_obligation = self.json_object(
            self.json_array(self.json_object(source_b["definition"])["obligations"])[0]
        )
        selection = self.selection(fixture, ("source-a", "source-b"), "campaign", True)
        campaign = self.json_object(selection["campaign"])
        definition = self.json_object(campaign["definition"])
        authored_origin: JsonObject = {
            "item_id": "source-a",
            "definition_revision": source_a["definition_revision"],
            "obligation_id": source_a_obligation["obligation_id"],
        }
        selection["campaign"] = {
            **campaign,
            "definition": {
                **definition,
                "schema": "pinboard-work-item-definition/v5",
                "obligations": [
                    {
                        **source_a_obligation,
                        "origin": authored_origin,
                    }
                ],
            },
        }
        preview = self.preview(fixture, selection)
        self.assertEqual("ok", preview["status"], preview)
        preview_campaign = self.json_object(
            self.json_object(self.json_object(preview["preview"])["campaign"])["definition"]
        )
        expected_obligations: list[JsonValue] = [
            {
                **source_a_obligation,
                "origin": authored_origin,
            },
            {
                "obligation_id": "carried-2",
                "statement": source_b_obligation["statement"],
                "deferral_policy": source_b_obligation["deferral_policy"],
                "origin": {
                    "item_id": "source-b",
                    "definition_revision": source_b["definition_revision"],
                    "obligation_id": source_b_obligation["obligation_id"],
                },
            },
        ]
        self.assertEqual(expected_obligations, self.json_array(preview_campaign["obligations"]))
        committed = self.confirm(fixture, selection, preview)
        self.assertEqual("committed", committed["status"], committed)

        control_selection = self.selection(fixture, ("control-source",), "control-campaign", True)
        control_preview = self.preview(fixture, control_selection)
        self.assertEqual("ok", control_preview["status"], control_preview)
        self.assertEqual("committed", self.confirm(fixture, control_selection, control_preview)["status"])

        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
        after = inspect_state(fresh)
        reloaded_campaign = next(
            value for value in after.lifecycle.definition_revisions if value.item_id == WorkItemId("campaign")
        )
        assert isinstance(reloaded_campaign.definition, work_models.WorkItemDefinition)
        self.assertEqual(
            (
                work_models.CarriedWorkObligation(
                    work_models.ObligationId(str(source_a_obligation["obligation_id"])),
                    str(source_a_obligation["statement"]),
                    work_models.ObligationDeferralPolicy(str(source_a_obligation["deferral_policy"])),
                    work_models.ObligationOrigin(
                        WorkItemId("source-a"),
                        int(str(source_a["definition_revision"])),
                        work_models.ObligationId(str(source_a_obligation["obligation_id"])),
                    ),
                ),
                work_models.CarriedWorkObligation(
                    work_models.ObligationId("carried-2"),
                    str(source_b_obligation["statement"]),
                    work_models.ObligationDeferralPolicy(str(source_b_obligation["deferral_policy"])),
                    work_models.ObligationOrigin(
                        WorkItemId("source-b"),
                        int(str(source_b["definition_revision"])),
                        work_models.ObligationId(str(source_b_obligation["obligation_id"])),
                    ),
                ),
            ),
            reloaded_campaign.definition.obligations,
        )
        self.assertEqual(
            expected_obligations,
            self.json_array(self.json_object(self.current(fixture, "campaign")["definition"])["obligations"]),
        )
        for source_id, carrying_id in (("source-a", source_a_obligation["obligation_id"]), ("source-b", "carried-2")):
            with self.subTest(source_id=source_id):
                coverage = fixture.call_advertised_tool(
                    mcp_server.OBLIGATION_COVERAGE_TOOL,
                    {
                        "request": {
                            **self.roots(fixture),
                            "operation": "pair",
                            "source_item": source_id,
                            "replacement_item": "campaign",
                        }
                    },
                )
                rows = self.json_array(self.json_object(coverage["coverage"])["obligations"])
                self.assertEqual(1, len(rows))
                row = self.json_object(rows[0])
                self.assertEqual("covered", row["status"])
                carriers = self.json_array(row["carrying"])
                self.assertEqual(1, len(carriers))
                self.assertEqual(carrying_id, self.json_object(carriers[0])["obligation_id"])

        control_obligations = self.json_array(
            self.json_object(self.current(fixture, "control-campaign")["definition"])["obligations"]
        )
        self.assertEqual(2, len(control_obligations))
        self.assertIsNone(self.json_object(control_obligations[0])["origin"])
        self.assertEqual(
            "control-source",
            self.json_object(self.json_object(control_obligations[1])["origin"])["item_id"],
        )
        self.assertEqual(0, self.run_cli(*fixture.common, "validate")[0])

    def test_existing_owner_folds_internal_edges_and_keeps_unrelated_saved_checkpoint_wait(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        for item in ("source-a", "source-b", "owner", "consumer", "external"):
            self.create(fixture, item)
        self.assertEqual("committed", self.revise(fixture, "external", {"checkpoints": ["ready"]})["status"])
        self.assertEqual("committed", self.revise(fixture, "owner", {"checkpoints": ["owner-keep"]})["status"])
        dependency_cases: tuple[tuple[str, list[JsonValue]], ...] = (
            ("source-b", ["source-a", "external"]),
            ("owner", ["source-a"]),
            ("consumer", [{"item": "external", "checkpoint": "ready"}, "source-b", "zz-proposal-a"]),
        )
        with predecessor_checkpoint_fixture():
            for item, dependencies in dependency_cases:
                self.assertEqual("committed", self.revise(fixture, item, {"dependencies": dependencies})["status"])
        selection = self.selection(fixture, ("source-a", "source-b"), "owner", False)
        selection["checkpoint_targets"] = [
            {
                "consumer": "consumer",
                "checkpoint": "usable",
                "covers_carried_work": "This checkpoint delivers all work previously required from both sources.",
            }
        ]
        before = inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3"))
        refused = self.preview(fixture, selection)
        self.assertEqual(("rejected", "ITEM_DEFINITION_INVALID"), (refused["status"], refused["code"]))
        self.assertIn("'owner' checkpoint 'usable'", str(refused["message"]))
        self.assertIn("Remove the checkpoint mapping", str(refused["message"]))
        self.assertEqual(before, inspect_state(SQLiteWorkStore(fixture.work / "state.sqlite3")))
        no_mappings: list[JsonValue] = []
        selection["checkpoint_targets"] = no_mappings
        preview = self.preview(fixture, selection)
        self.assertEqual("ok", preview["status"], preview)
        self.assertEqual("committed", self.confirm(fixture, selection, preview)["status"])
        owner = self.json_object(self.current(fixture, "owner")["definition"])
        self.assertEqual(["external"], owner["dependencies"])
        self.assertEqual(["owner-keep", "usable"], owner["checkpoints"])
        self.assertIn("original prerequisites source-a, external", str(owner["evidence"]))
        self.assertEqual(
            [{"item": "external", "checkpoint": "ready"}, "owner", "zz-proposal-a"],
            self.json_object(self.current(fixture, "consumer")["definition"])["dependencies"],
        )
        facts = fixture.store.read_item_status(WorkItemId("consumer"))
        self.assertIsNotNone(facts)
        assert facts is not None
        self.assertFalse(facts.dependencies[0].satisfied)
        self.assertFalse(facts.dependencies[1].satisfied)
        self.assertEqual(0, self.run_cli(*fixture.common, "validate")[0])

    def test_refused_new_checkpoint_wait_recovers_through_separate_whole_item_revision(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        for item in ("source", "existing-consumer", "new-consumer"):
            self.create(fixture, item)
        self.assertEqual("committed", self.revise(fixture, "existing-consumer", {"dependencies": ["source"]})["status"])
        status_request: JsonObject = {
            "request": {**self.roots(fixture), "operation": "item", "item_id": "new-consumer"}
        }
        ready = fixture.call_advertised_tool(mcp_server.ITEM_STATUS_TOOL, status_request)
        self.assertEqual(("ready", []), (ready["state"], ready["dependencies"]))

        selection = self.selection(fixture, ("source",), "campaign", True)
        selection["checkpoint_targets"] = [
            {
                "consumer": "new-consumer",
                "checkpoint": "usable",
                "covers_carried_work": "This checkpoint supplies the required campaign work.",
            }
        ]
        before = inspect_state(fixture.store)
        refused = self.preview(fixture, selection)
        self.assertEqual(("rejected", "ITEM_DEFINITION_INVALID"), (refused["status"], refused["code"]), refused)
        self.assertEqual(
            ("correct-input", "unchanged", False, []),
            (refused["retry"], refused["effect"], refused["state_changed"], refused["changed_surfaces"]),
        )
        message = str(refused["message"])
        self.assertIn("'new-consumer' on 'campaign' checkpoint 'usable'", message)
        self.assertIn("Remove the checkpoint mapping", message)
        self.assertIn("existing waits on absorbed sources", message)
        self.assertIn("authorized revise-item", message)
        self.assertIn("after it exists and before the consumer starts", message)
        self.assertEqual(before, inspect_state(fixture.store))

        no_mappings: list[JsonValue] = []
        selection["checkpoint_targets"] = no_mappings
        preview = self.preview(fixture, selection)
        self.assertEqual("ok", preview["status"], preview)
        dependents = self.json_array(self.json_object(preview["preview"])["dependents"])
        self.assertEqual(["existing-consumer"], [self.json_object(value)["item_id"] for value in dependents])
        self.assertEqual("committed", self.confirm(fixture, selection, preview)["status"])
        existing = self.json_object(self.current(fixture, "existing-consumer")["definition"])
        self.assertEqual(["campaign"], existing["dependencies"])
        still_ready = fixture.call_advertised_tool(mcp_server.ITEM_STATUS_TOOL, status_request)
        self.assertEqual(("ready", []), (still_ready["state"], still_ready["dependencies"]))

        revised = self.revise(fixture, "new-consumer", {"dependencies": ["campaign"]})
        self.assertEqual("committed", revised["status"], revised)
        waiting = fixture.call_advertised_tool(mcp_server.ITEM_STATUS_TOOL, status_request)
        self.assertEqual(
            [{"target": "campaign", "satisfied": False, "checkpoint_accepted": False}], waiting["dependencies"]
        )

    def test_selected_freshness_wrong_board_and_malformed_confirmation_reject_unchanged(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.create(fixture, "source")
        selection = self.selection(fixture, ("source",), "campaign", True)
        preview = self.preview(fixture, selection)
        self.assertEqual("ok", preview["status"], preview)
        self.assertEqual("committed", self.revise(fixture, "source", {"title": "Changed source"})["status"])
        before = inspect_state(fixture.store)
        stale = self.confirm(fixture, selection, preview)
        self.assertEqual(("rejected", "refresh-action"), (stale["status"], stale["retry"]), stale)
        self.assertIn("fresh pinboard_consolidate preview", str(stale["recovery"]))
        self.assertIn("separate explicit human confirmation", str(stale["recovery"]))
        self.assertEqual(before, inspect_state(fixture.store))
        fresh = self.preview(fixture, selection)
        for patch_value in (
            {"human_confirmation": " "},
            {"unexpected": True},
            {"binding": {**self.json_object(fresh["binding"]), "work_root": "/another-board"}},
        ):
            with self.subTest(patch=patch_value):
                request = self.confirm_request(fixture, selection, fresh)
                request["request"] = {**self.json_object(request["request"]), **patch_value}
                result = fixture.call_advertised_tool(mcp_server.CONSOLIDATE_TOOL, request)
                self.assertEqual("rejected", result["status"], result)
                self.assertEqual(before, inspect_state(fixture.store))
        self.assertEqual("committed", self.revise(fixture, "zz-proposal-a", {"title": "Unrelated change"})["status"])
        self.assertEqual("committed", self.confirm(fixture, selection, fresh)["status"])

    def test_late_failure_rolls_back_and_coordinated_confirmations_accept_once(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.create(fixture, "source")
        selection = msgspec.convert(
            self.selection(fixture, ("source",), "campaign", True), type=consolidation_models.Selection
        )
        now = datetime(2026, 10, 31, tzinfo=UTC)
        preview = expect_success(consolidation.preview(fixture.store, selection, TaskId("human"), now))
        binding = consolidation.binding(preview, fixture.work)
        before = inspect_state(fixture.store)
        with (
            patch.object(sqlite_state, "append_history", side_effect=RuntimeError("late write failed")),
            self.assertRaisesRegex(RuntimeError, "late write failed"),
        ):
            consolidation.confirm(
                fixture.store,
                selection,
                binding,
                "Confirm this map.",
                TaskId("human"),
                HostId("local"),
                now,
                fixture.work,
            )
        self.assertEqual(before, inspect_state(fixture.store))
        barrier = Barrier(2)

        def confirm(_index: int) -> bool:
            barrier.wait(timeout=10)
            return not isinstance(
                consolidation.confirm(
                    fixture.store,
                    selection,
                    binding,
                    "Confirm this map.",
                    TaskId("human"),
                    HostId("local"),
                    now,
                    fixture.work,
                ),
                DecisionFailure,
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = tuple(executor.map(confirm, range(2)))
        self.assertEqual([False, True], sorted(outcomes))
        self.assertEqual(len(before.transition_receipts) + 1, len(inspect_state(fixture.store).transition_receipts))

    def test_source_lifecycle_conditions_and_preserved_attempt_fencing(self) -> None:
        for stage in ("active", "review", "paused", "blocked"):
            with self.subTest(stage=stage):
                fixture = self.checkpoint_fixture(local=True) if stage == "review" else self.active_fixture()
                self.native_attempt_acquire(fixture, "source-worker")
                if stage in {"paused", "blocked"}:
                    action = "pause" if stage == "paused" else "block"
                    self.assertEqual(
                        "committed",
                        self.transition_result(
                            fixture,
                            self.project_action(fixture, f"{action}:work-a-1"),
                            {"reason": "Move this work into its campaign.", "unblocker": HOLD_UNBLOCKER}
                            if action == "pause"
                            else {"unblocker": HOLD_UNBLOCKER},
                        )["status"],
                    )
                selection = self.selection(fixture, ("work-a",), "campaign", True)
                before = inspect_state(fixture.store)
                preview = self.preview(fixture, selection)
                if stage in {"active", "review"}:
                    self.assertEqual("rejected", preview["status"], preview)
                    self.assertEqual(before, inspect_state(fixture.store))
                    continue
                self.assertEqual("ok", preview["status"], preview)
                self.assertEqual("committed", self.confirm(fixture, selection, preview)["status"])
                after = inspect_state(fixture.store)
                previous = next(value for value in before.lifecycle.attempts if value.attempt_id == "work-a-1")
                retained = next(value for value in after.lifecycle.attempts if value.attempt_id == "work-a-1")
                self.assertEqual(
                    (previous.brief_artifact_ref_id, previous.result_artifact_ref_id, previous.candidate_revision),
                    (retained.brief_artifact_ref_id, retained.result_artifact_ref_id, retained.candidate_revision),
                )
                self.assertEqual(work_models.AttemptState.DONE, retained.state)
                brief = SQLiteWorkStore(fixture.work / "state.sqlite3").read_artifact_reference_by_id(
                    retained.brief_artifact_ref_id
                )
                assert brief is not None
                with self.assertRaises(ArtifactPurgedError):
                    read_artifact_bytes(fixture.work, brief.selector)
                authority = fixture.store.read_attempt_authority_status(AttemptId("work-a-1"))
                assert authority is not None
                self.assertEqual("revoked", authority.status.value)
                inspection = fixture.call_advertised_tool(
                    mcp_server.ATTEMPT_INSPECT_TOOL,
                    {**self.roots(fixture), "attempt_id": "work-a-1", "reconciliation": None},
                )
                self.assertEqual("superseded", self.json_object(inspection["continuation"])["state"])

    def test_started_campaign_or_consumer_refuses_added_edges_and_keeps_authority(self) -> None:
        for stage in ("active", "review"):
            for target in ("campaign", "dependent"):
                with self.subTest(stage=stage, target=target):
                    fixture = self.checkpoint_fixture(local=True) if stage == "review" else self.active_fixture()
                    for item in ("source", "external"):
                        self.create(fixture, item)
                    self.native_attempt_acquire(fixture, "target-worker")
                    selection = self.selection(
                        fixture, ("source",), "work-a" if target == "campaign" else "campaign", target != "campaign"
                    )
                    original = self.preview(fixture, selection)
                    self.assertEqual("ok", original["status"], original)
                    if target == "dependent":
                        with predecessor_checkpoint_fixture():
                            self.assertEqual(
                                "committed", self.revise(fixture, "work-a", {"dependencies": ["source"]})["status"]
                            )
                    else:
                        self.assertEqual(
                            "committed", self.revise(fixture, "source", {"dependencies": ["external"]})["status"]
                        )
                    fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
                    before = inspect_state(fresh)
                    authority = fresh.read_attempt_authority_status(AttemptId("work-a-1"))
                    for operation in ("preview", "confirm"):
                        with self.subTest(operation=operation):
                            refused = (
                                self.preview(fixture, selection)
                                if operation == "preview"
                                else self.confirm(fixture, selection, original)
                            )
                            self.assertEqual(
                                ("rejected", "ITEM_DEFINITION_LIFECYCLE_INVALID", "correct-input"),
                                (refused["status"], refused["code"], refused["retry"]),
                            )
                            self.assertIn("Started item 'work-a'", str(refused["message"]))
                            self.assertIn("correct the selection before", str(refused["recovery"]))
                            self.assertEqual(
                                (False, "unchanged", []),
                                (refused["state_changed"], refused["effect"], refused["changed_surfaces"]),
                            )
                            self.assertEqual(before, inspect_state(fresh))
                            self.assertEqual(authority, fresh.read_attempt_authority_status(AttemptId("work-a-1")))

    def test_consolidation_refuses_retargeting_an_existing_checkpoint_wait(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        for item in ("source", "consumer"):
            self.create(fixture, item)
        self.assertEqual("committed", self.revise(fixture, "source", {"checkpoints": ["survey"]})["status"])
        with predecessor_checkpoint_fixture():
            self.assertEqual(
                "committed",
                self.revise(
                    fixture,
                    "consumer",
                    {
                        "dependencies": [{"item": "source", "checkpoint": "survey"}],
                    },
                )["status"],
            )
        fresh = SQLiteWorkStore(fixture.work / "state.sqlite3")
        before = inspect_state(fresh)
        selection = self.selection(fixture, ("source",), "campaign", True)
        refused = self.preview(fixture, selection)
        self.assertEqual(("rejected", "ITEM_DEFINITION_INVALID"), (refused["status"], refused["code"]))
        self.assertIn("'consumer' waiting for 'source' checkpoint 'survey'", str(refused["message"]))
        self.assertEqual(before, inspect_state(fresh))
        internal = self.preview(fixture, self.selection(fixture, ("consumer",), "source", False))
        self.assertEqual(("rejected", "ITEM_DEFINITION_INVALID"), (internal["status"], internal["code"]))
        self.assertIn("'consumer' waiting for 'source' checkpoint 'survey'", str(internal["message"]))
        self.assertEqual(before, inspect_state(fresh))

    def test_preparation_invalid_targets_and_cycle_refusals_leave_state_unchanged(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        for item in ("source", "owner", "consumer", "external"):
            self.create(fixture, item)
        self.assertEqual("committed", self.revise(fixture, "consumer", {"dependencies": ["source"]})["status"])
        selection = self.selection(fixture, ("source",), "owner", False)
        campaign = self.json_object(selection["campaign"])
        definition = self.json_object(campaign["definition"])
        cases: tuple[tuple[list[JsonValue], list[JsonValue]], ...] = (
            (["owner"], []),
            (["consumer"], []),
            (["missing"], []),
            ([{"item": "external", "checkpoint": "missing"}], []),
            ([], [{"consumer": "consumer", "checkpoint": "missing", "covers_carried_work": "All carried work."}]),
        )
        for dependencies, targets in cases:
            with self.subTest(dependencies=dependencies, targets=targets):
                invalid: JsonObject = {
                    **selection,
                    "campaign": {**campaign, "definition": {**definition, "dependencies": dependencies}},
                    "checkpoint_targets": targets,
                }
                before = inspect_state(fixture.store)
                self.assertEqual("rejected", self.preview(fixture, invalid)["status"])
                self.assertEqual(before, inspect_state(fixture.store))
        prepared = fixture.call_advertised_tool(
            mcp_server.PREPARATION_AUTHORITY_TOOL,
            {
                "request": {
                    **self.roots(fixture),
                    "operation": "start",
                    "item_id": "source",
                    "task_id": "preparer",
                    "host_id": "local",
                    "ttl_seconds": 3600,
                }
            },
        )
        self.assertEqual("committed", prepared["status"], prepared)
        before = inspect_state(fixture.store)
        self.assertEqual("rejected", self.preview(fixture, selection)["status"])
        self.assertEqual(before, inspect_state(fixture.store))

    def test_focused_preview_and_committed_view_warning_repair(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.create(fixture, "source")
        for index in range(8):
            self.create(fixture, f"unrelated-{index}")
        selection = self.selection(fixture, ("source",), "campaign", True)
        decoded = []
        original = lifecycle.decode_definition_revision

        def decode(row: sqlite3.Row) -> stored_state.ItemDefinitionRevision:
            value = original(row)
            decoded.append(value.item_id)
            return value

        with (
            patch.object(lifecycle, "decode_definition_revision", side_effect=decode),
            patch.object(
                sqlite_state, "_read_history", side_effect=AssertionError("focused preview read retained history")
            ),
        ):
            preview = self.preview(fixture, selection)
        self.assertEqual("ok", preview["status"], preview)
        self.assertFalse(any(str(value).startswith("unrelated-") for value in decoded))
        with patch.object(
            mcp_common,
            "_refresh_affected_views",
            return_value=UnavailableViewRefresh(ViewWarning("Views need repair.", "Run 'pinboard views rebuild'.")),
        ):
            committed = self.confirm(fixture, selection, preview)
        self.assertEqual(
            ("committed-with-warning", "committed", "do-not-retry"),
            (committed["status"], committed["effect"], committed["retry"]),
        )
        self.assertEqual("rejected", self.confirm(fixture, selection, preview)["status"])
        self.assertEqual(0, self.run_cli(*fixture.common, "views", "rebuild")[0])
        self.assertEqual(0, self.run_cli(*fixture.common, "validate")[0])

    def test_live_prose_replacement_repairs_exact_current_origins_and_terminal_stays_read_only(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        for item in ("source", "replacement"):
            self.create(fixture, item)
        self.assertEqual("committed", self.revise(fixture, "source", {"title": "Current source"})["status"])
        relation: JsonObject = {
            "schema": "pinboard-planned-replacement/v1",
            "expected_relation_revision": 0,
            "replacement_item": "replacement",
            "replacement_cost": "Replacement carries this work.",
            "status": "current",
            "recorded_by": "human",
        }
        self.assertEqual(
            "committed",
            self.transition_result(fixture, self.project_action(fixture, "record-replacement:source"), relation)[
                "status"
            ],
        )
        request: JsonObject = {
            "request": {**self.roots(fixture), "operation": "planned-replacement", "item_id": "source"}
        }
        before_coverage = fixture.call_advertised_tool(mcp_server.OBLIGATION_COVERAGE_TOOL, request)
        self.assertIn("uncovered", str(before_coverage["coverage"]))
        source = self.current(fixture, "source")
        definition = self.json_object(self.current(fixture, "replacement")["definition"])
        obligation = self.json_object(self.json_array(definition["obligations"])[0])
        exact: JsonObject = {
            **obligation,
            "origin": {
                "item_id": "source",
                "definition_revision": source["definition_revision"],
                "obligation_id": "sqlite-persistence",
            },
        }
        bad: JsonObject = {
            **exact,
            "origin": {"item_id": "source", "definition_revision": 999, "obligation_id": "sqlite-persistence"},
        }
        before = inspect_state(fixture.store)
        self.assertEqual(
            "rejected",
            self.revise(fixture, "replacement", {"schema": "pinboard-work-item-definition/v5", "obligations": [bad]})[
                "status"
            ],
        )
        self.assertEqual(before, inspect_state(fixture.store))
        self.assertEqual(
            "committed",
            self.revise(fixture, "replacement", {"schema": "pinboard-work-item-definition/v5", "obligations": [exact]})[
                "status"
            ],
        )
        covered = fixture.call_advertised_tool(mcp_server.OBLIGATION_COVERAGE_TOOL, request)
        self.assertNotIn("uncovered", str(covered["coverage"]))
        current = self.current(fixture, "replacement")
        stale_action = self.project_action(fixture, "revise-item:replacement")
        close = fixture.call_advertised_tool(
            mcp_server.CLOSE_TOOL,
            {
                **self.roots(fixture),
                "receipt": {
                    "action_id": self.project_action(fixture, "close:replacement")["action_id"],
                    "subject_revision": self.project_action(fixture, "close:replacement")["subject_revision"],
                },
                "payload": {
                    "outcome": "done",
                    "reason": "Replacement delivered.",
                    "human_decision": "Close the completed replacement.",
                },
                "actor_task_id": "human",
                "actor_host_id": "local",
            },
        )
        self.assertEqual("committed", close["status"], close)
        after = inspect_state(fixture.store)
        rejected = self.transition_result(
            fixture,
            stale_action,
            {
                "schema": "pinboard-item-revision/v1",
                "expected_revision": current["definition_revision"],
                "expected_digest": current["definition_digest"],
                "source_task": "human",
                "reason": "Attempt terminal revision.",
                "definition": current["definition"],
            },
        )
        self.assertEqual("rejected", rejected["status"])
        self.assertEqual(after, inspect_state(fixture.store))
        self.assertEqual(
            covered["coverage"], fixture.call_advertised_tool(mcp_server.OBLIGATION_COVERAGE_TOOL, request)["coverage"]
        )

    def test_changed_dependent_relation_and_authority_invalidate_the_selected_map(self) -> None:
        for changed in ("dependent", "relation", "authority"):
            with self.subTest(changed=changed):
                fixture = self.checkpoint_fixture(local=True)
                for item in ("source", "consumer", "other-owner"):
                    self.create(fixture, item)
                self.assertEqual("committed", self.revise(fixture, "consumer", {"dependencies": ["source"]})["status"])
                selection = self.selection(fixture, ("source",), "work-a", False)
                preview = self.preview(fixture, selection)
                self.assertEqual("ok", preview["status"], preview)
                if changed == "dependent":
                    self.assertEqual(
                        "committed", self.revise(fixture, "consumer", {"title": "Changed consumer"})["status"]
                    )
                elif changed == "relation":
                    relation: JsonObject = {
                        "schema": "pinboard-planned-replacement/v1",
                        "expected_relation_revision": 0,
                        "replacement_item": "other-owner",
                        "replacement_cost": "Another replacement was selected.",
                        "status": "current",
                        "recorded_by": "human",
                    }
                    self.assertEqual(
                        "committed",
                        self.transition_result(
                            fixture, self.project_action(fixture, "record-replacement:source"), relation
                        )["status"],
                    )
                else:
                    self.native_attempt_acquire(fixture, "new-target-worker")
                before = inspect_state(fixture.store)
                self.assertEqual("rejected", self.confirm(fixture, selection, preview)["status"])
                self.assertEqual(before, inspect_state(fixture.store))

    def test_automatic_preflight_refuses_without_running_confirmation(self) -> None:
        fixture = self.checkpoint_fixture(local=True)
        self.create(fixture, "source")
        selection = self.selection(fixture, ("source",), "campaign", True)
        preview = self.preview(fixture, selection)
        before = inspect_state(fixture.store)
        settings = fixture.work / "contributor-traces.config"
        original_settings = settings.read_bytes() if settings.exists() else None
        settings.write_text("[trace]\nmode = invalid\n")
        executor = execution.BoundedExecutor(worker_count=1, unfinished_limit=1)
        self.addCleanup(executor.shutdown)
        try:
            native = NativeTools(
                mcp_server.create_server(
                    executor,
                    execution.Diagnostics(io.StringIO(), event_limit=4, line_limit=256),
                    execution.AutomaticCapture(mcp_common.select_capture_item),
                )
            )
            self.addCleanup(native.close)
            refused = native.call_advertised_tool(
                mcp_server.CONSOLIDATE_TOOL, self.confirm_request(fixture, selection, preview)
            )
        finally:
            if original_settings is None:
                settings.unlink()
            else:
                settings.write_bytes(original_settings)
        self.assertEqual("TRACE_PREFLIGHT_FAILED", refused["code"], refused)
        self.assertIs(False, refused["target_ran"])
        self.assertEqual(before, inspect_state(fixture.store))
