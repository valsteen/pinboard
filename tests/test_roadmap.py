"""Disposable versions of the reviewed 15-appearance/12-member graph plus live classification and tree tests.

The grouping is hypothetical; the original read-only Bitwig observations were at
revision 1084. These scenarios never open that project or claim its current state.
"""

import re
import unittest
from dataclasses import replace

from pinboard.adapters.files import roadmap as renderer
from pinboard.application import roadmap, stored_state, unblockers
from pinboard.domain import initiatives, work_models
from pinboard.domain.identifiers import HostId, TaskId, WorkItemId
from tests.support import SQLITE_NOW


class RoadmapTest(unittest.TestCase):
    def initiative(self, name: str, members: tuple[str, ...]) -> initiatives.Initiative:
        identity = initiatives.InitiativeId(name)
        provenance = initiatives.Provenance(
            initiatives.HumanReason("Owner", SQLITE_NOW.date(), "Observed workflow"),
            TaskId("test"),
            HostId("local"),
            SQLITE_NOW,
            1,
        )
        revision = initiatives.Revision(
            identity, 1, 1, initiatives.Definition(name, "Goal", "Rationale", "Success signal", ()), provenance
        )
        return initiatives.Initiative(
            identity,
            1,
            (revision,),
            tuple(initiatives.Membership(identity, WorkItemId(member), 1, provenance, None) for member in members),
            (),
            (),
        )

    def facts(self, completed: frozenset[str]) -> roadmap.Facts:
        dependencies = {
            "o": (),
            "p": (),
            "a": (),
            "k": (),
            "c": (),
            "t": (),
            "r": ("o",),
            "d": ("o",),
            "v": ("d",),
            "m": ("o",),
            "s": ("v", "r", "k"),
            "b": ("v",),
        }
        items = tuple(
            roadmap.Item(
                WorkItemId(identity),
                identity,
                stored_state.StoredWorkItemState.DONE
                if identity in completed
                else stored_state.StoredWorkItemState.BLOCKED
                if identity == "b"
                else stored_state.StoredWorkItemState.READY,
                tuple(WorkItemId(value) for value in prerequisites),
                None if identity in completed else position,
                False,
                False,
                work_models.WaitingForItemsToFinish(tuple(WorkItemId(value) for value in prerequisites))
                if identity == "b" and identity not in completed
                else None,
                None,
            )
            for position, (identity, prerequisites) in enumerate(dependencies.items(), start=1)
        )
        return roadmap.Facts(
            1084,
            (
                self.initiative("find-and-revisit", ("o", "r", "d", "v", "s", "b")),
                self.initiative("control-targets", ("o", "d", "m", "t")),
                self.initiative("keyboard-navigation", ("p", "a", "k", "c", "s")),
            ),
            items,
            frozenset(),
            (),
        )

    def test_shared_unique_counts_live_statuses_and_slim_initiative_record(self) -> None:
        for completed, expected_can_start in (
            (frozenset(), {"o", "p", "a", "k", "c", "t"}),
            (frozenset({"o"}), {"p", "a", "k", "c", "t", "r", "d", "m"}),
            (frozenset({"o", "d"}), {"p", "a", "k", "c", "t", "r", "v", "m"}),
        ):
            with self.subTest(completed=completed):
                facts = self.facts(completed)
                value = roadmap.project(facts)
                self.assertEqual(15, sum(len(lane.memberships) for lane in facts.initiatives))
                self.assertEqual(12, len(value.current_members))
                self.assertEqual(roadmap.Counts(len(completed), 0, 0, 12 - len(completed)), value.totals)
                can_start = {
                    str(item_id)
                    for item_id, status in value.statuses.items()
                    if isinstance(status, roadmap.CanStartNow)
                }
                self.assertEqual(expected_can_start, can_start)
                self.assertIsInstance(value.statuses[WorkItemId("s")], roadmap.WaitingOnOtherWork)
                self.assertIsInstance(value.statuses[WorkItemId("b")], roadmap.OnHold)
                markdown, html = renderer.render(value)
                text = markdown.decode()
                page = html.decode()
                # Slim initiative record lists no live items and mentions no waves.
                self.assertNotIn("wave", text.lower())
                self.assertNotIn("wave", page.lower())
                self.assertNotIn("[`s`](items/s.md)", text)
                for done_id in completed:
                    self.assertIn(f"[`{done_id}`](items/{done_id}.md)", text)
                self.assertIn("Not assessed", page)

    def test_a_held_item_states_its_hold_and_classifies_as_on_hold(self) -> None:
        for completed, started, replacement, expected, resume_needed in (
            (frozenset(), False, None, "Work has not started. It waits for v to finish.", False),
            (
                frozenset({"o", "d", "v"}),
                False,
                None,
                "It waited for v, which has finished, so it can continue once someone resumes it.",
                True,
            ),
            (
                frozenset({"o", "d", "v"}),
                True,
                None,
                "Work started, but nobody is working on it now because it is on hold.",
                True,
            ),
            (
                frozenset({"o", "d", "v"}),
                False,
                WorkItemId("t"),
                "but it still waits for its planned replacement by t to be resolved.",
                False,
            ),
        ):
            with self.subTest(completed=sorted(completed), started=started, replacement=replacement):
                facts = self.facts(completed)
                held = tuple(
                    replace(item, started=started, unresolved_replacement=replacement)
                    if item.item_id == WorkItemId("b")
                    else item
                    for item in facts.items
                )
                value = roadmap.project(replace(facts, items=held))
                self.assertEqual(roadmap.OnHold(), value.statuses[WorkItemId("b")])
                self.assertEqual(resume_needed, value.holds[WorkItemId("b")].resume_needed)
                self.assertIn(expected, unblockers.sentence_text(value.holds[WorkItemId("b")].parts))

    def test_offline_theme_choices_default_to_system_and_keep_content_escaped(self) -> None:
        facts = self.facts(frozenset({"o"}))
        unsafe = replace(facts.items[0], title='</style><script>alert("title")</script>')
        html = renderer.render(roadmap.project(replace(facts, items=(unsafe, *facts.items[1:]))))[1].decode()
        controls = re.findall(r"<label>(<input[^>]+>) (System|Light|Dark)</label>", html)
        self.assertEqual(["System", "Light", "Dark"], [label for _, label in controls])
        self.assertIn('<fieldset class="theme"><legend>Theme</legend>', html)
        for control, label in controls:
            with self.subTest(theme=label):
                self.assertIn('type="radio"', control)
                self.assertIn('name="theme"', control)
                self.assertIn(f'id="theme-{label.lower()}"', control)
                self.assertEqual(label == "System", " checked" in control)
        self.assertIn(":root { color-scheme: light dark;", html)
        self.assertIn(":root:has(#theme-light:checked) { color-scheme: light; }", html)
        self.assertIn(":root:has(#theme-dark:checked) { color-scheme: dark; }", html)
        self.assertIn("light-dark(", html)
        self.assertIn("&lt;/style&gt;&lt;script&gt;", html)
        self.assertNotIn("<script", html)
        self.assertNotRegex(html, r"<(?:link|script|iframe)\b|url\(")
        self.assertIn('href="items/o.md"', html)

    def test_supersession_satisfies_without_delivery_and_dropped_paths_cannot_proceed(self) -> None:
        facts = self.facts(frozenset())
        superseded = replace(
            facts,
            items=tuple(
                replace(item, state=stored_state.StoredWorkItemState.SUPERSEDED, queue_position=None)
                if item.item_id == "d"
                else item
                for item in facts.items
            ),
        )
        value = roadmap.project(superseded)
        self.assertEqual(roadmap.Counts(0, 0, 1, 11), value.totals)
        self.assertEqual(roadmap.CanStartNow(), value.statuses[WorkItemId("v")])
        dropped = replace(
            facts,
            items=tuple(
                replace(item, state=stored_state.StoredWorkItemState.DROPPED, queue_position=None)
                if item.item_id == "o"
                else item
                for item in facts.items
            ),
        )
        value = roadmap.project(dropped)
        for identity in ("r", "d", "v", "m", "s"):
            status = value.statuses[WorkItemId(identity)]
            self.assertIsInstance(status, roadmap.CannotProceed)
            assert isinstance(status, roadmap.CannotProceed)
            self.assertIsInstance(status.reason, roadmap.CancelledPrerequisite)
            assert isinstance(status.reason, roadmap.CancelledPrerequisite)
            self.assertEqual("o", status.reason.path[-1])
        # Held item b stays OnHold even when an ancestor is cancelled.
        self.assertEqual(roadmap.OnHold(), value.statuses[WorkItemId("b")])
        self.assertEqual(roadmap.Counts(0, 1, 0, 11), value.totals)

    def test_completed_member_removal_and_readdition_preserve_episodes_without_other_lane_effect(self) -> None:
        facts = self.facts(frozenset({"o", "d"}))
        first, second, third = facts.initiatives
        original = first.memberships[0]
        removed = replace(original, removed=original.added)
        first = replace(first, memberships=(removed, *first.memberships[1:]))
        value = roadmap.project(replace(facts, initiatives=(first, second, third)))
        self.assertEqual(2, value.totals.delivered)
        html = renderer.render(value)[1]
        self.assertIn(b"Removed membership earns no delivery credit", html)
        self.assertEqual(
            1,
            sum(
                member.item_id == "o" and member.removed is None
                for lane in value.facts.initiatives
                for member in lane.memberships
            ),
        )
        readded = replace(original, episode=2)
        first = replace(first, memberships=(*first.memberships, readded))
        value = roadmap.project(replace(facts, initiatives=(first, second, third)))
        self.assertEqual(2, value.totals.delivered)
        self.assertEqual(
            2,
            sum(
                member.item_id == "o" and member.removed is None
                for lane in value.facts.initiatives
                for member in lane.memberships
            ),
        )
        self.assertIn(b"episode 2", renderer.render(value)[1])

    def test_removed_only_terminal_history_is_not_external_prerequisite_context(self) -> None:
        facts = self.facts(frozenset())
        first, *others = facts.initiatives
        ended = replace(first.memberships[0], item_id=WorkItemId("retired-history"), removed=first.memberships[0].added)
        first = replace(first, memberships=(*first.memberships, ended))
        historical = roadmap.Item(
            WorkItemId("retired-history"),
            "Retired history",
            stored_state.StoredWorkItemState.DONE,
            (),
            None,
            False,
            False,
            None,
            None,
        )
        value = roadmap.project(replace(facts, initiatives=(first, *others), items=(*facts.items, historical)))
        self.assertNotIn(WorkItemId("retired-history"), value.external_prerequisites)
        self.assertEqual(roadmap.Counts(0, 0, 0, 12), value.totals)
        self.assertIn(b"retired-history", renderer.render(value)[1])

    def test_missing_cycle_and_unresolved_replacement_classify_as_cannot_proceed(self) -> None:
        facts = self.facts(frozenset())
        missing = replace(facts.items[0], dependencies=(WorkItemId("missing"),))
        cyclic = replace(facts.items[1], dependencies=(WorkItemId("a"),))
        other_cycle = replace(facts.items[2], dependencies=(WorkItemId("p"),))
        replaced = replace(facts.items[3], unresolved_replacement=WorkItemId("t"))
        invalid = replace(facts, items=(missing, cyclic, other_cycle, replaced, *facts.items[4:]))
        value = roadmap.project(invalid)
        for identity in ("o", "r", "d", "v", "s"):
            status = value.statuses[WorkItemId(identity)]
            self.assertIsInstance(status, roadmap.CannotProceed)
            assert isinstance(status, roadmap.CannotProceed)
            self.assertEqual(roadmap.MissingPrerequisite(WorkItemId("missing")), status.reason)
        for identity in ("p", "a"):
            status = value.statuses[WorkItemId(identity)]
            self.assertIsInstance(status, roadmap.CannotProceed)
            assert isinstance(status, roadmap.CannotProceed)
            self.assertIsInstance(status.reason, roadmap.DependencyCycle)
        self.assertEqual(
            roadmap.CannotProceed(roadmap.UnresolvedReplacement(WorkItemId("t"))),
            value.statuses[WorkItemId("k")],
        )

    def test_off_roadmap_prerequisite_prevents_can_start_now_and_off_roadmap_item_is_classified(self) -> None:
        provenance = initiatives.Provenance(
            initiatives.HumanReason("Owner", SQLITE_NOW.date(), "Off-roadmap upkeep"),
            TaskId("test"),
            HostId("local"),
            SQLITE_NOW,
            1,
        )
        off_item = roadmap.Item(
            WorkItemId("off-prereq"),
            "Off-roadmap prerequisite",
            stored_state.StoredWorkItemState.READY,
            (),
            1,
            False,
            False,
            None,
            None,
        )
        dependent = roadmap.Item(
            WorkItemId("on-roadmap-item"),
            "Waits on off-roadmap",
            stored_state.StoredWorkItemState.READY,
            (WorkItemId("off-prereq"),),
            2,
            False,
            False,
            None,
            None,
        )
        facts = roadmap.Facts(
            10,
            (self.initiative("core", ("on-roadmap-item",)),),
            (off_item, dependent),
            frozenset(),
            (initiatives.OffRoadmapEpisode(WorkItemId("off-prereq"), 1, provenance, None),),
        )
        value = roadmap.project(facts)
        self.assertEqual(roadmap.CanStartNow(), value.statuses[WorkItemId("off-prereq")])
        self.assertEqual(
            roadmap.WaitingOnOtherWork((WorkItemId("off-prereq"),)),
            value.statuses[WorkItemId("on-roadmap-item")],
        )
        self.assertEqual((WorkItemId("on-roadmap-item"),), value.direct_dependents[WorkItemId("off-prereq")])

    def test_preparing_ready_item_classifies_as_in_progress(self) -> None:
        facts = self.facts(frozenset())
        preparing_items = tuple(
            replace(item, preparing=True) if item.item_id == WorkItemId("o") else item for item in facts.items
        )
        value = roadmap.project(replace(facts, items=preparing_items))
        self.assertEqual(roadmap.InProgress(True), value.statuses[WorkItemId("o")])
        self.assertEqual(roadmap.CanStartNow(), value.statuses[WorkItemId("p")])

    def test_dependency_tree_transitive_reduction_counts_ordering_pointers_and_independent(self) -> None:
        def make_item(name: str, deps: tuple[str, ...], pos: int) -> roadmap.Item:
            return roadmap.Item(
                WorkItemId(name),
                f"Title {name}",
                stored_state.StoredWorkItemState.READY,
                tuple(WorkItemId(d) for d in deps),
                pos,
                False,
                False,
                None,
                None,
            )

        # Chain A -> B -> C with redundant direct edge A -> C; independent root X -> Y;
        # multi-prereq M waits on C and Y (neither implies the other); standalone Z.
        items = (
            make_item("x", (), 1),
            make_item("a", (), 2),
            make_item("b", ("a",), 3),
            make_item("c", ("a", "b"), 4),
            make_item("y", ("x",), 5),
            make_item("m", ("c", "y"), 6),
            make_item("z", (), 7),
        )
        value = roadmap.project(roadmap.Facts(1, (), items, frozenset(), ()))
        tree = value.tree
        # Independent list contains z only.
        self.assertEqual((WorkItemId("z"),), tree.independent)
        # Roots ordered by descending unlock_count: a unlocks {b, c, m} = 3; x unlocks {y, m} = 2.
        self.assertEqual([WorkItemId("a"), WorkItemId("x")], [root.item_id for root in tree.roots])
        root_a, root_x = tree.roots
        self.assertEqual(3, root_a.unlock_count)
        self.assertEqual(2, root_x.unlock_count)
        # Under a: only b (transitive reduction removes direct a -> c).
        self.assertEqual([WorkItemId("b")], [child.item_id for child in root_a.children])
        node_b = root_a.children[0]
        assert isinstance(node_b, roadmap.TreeNode)
        self.assertEqual(2, node_b.unlock_count)
        node_c = node_b.children[0]
        assert isinstance(node_c, roadmap.TreeNode)
        self.assertEqual(WorkItemId("c"), node_c.item_id)
        self.assertEqual(1, node_c.unlock_count)
        # m has deeper prerequisite c (depth 2) than y (depth 1), so m is full under c and pointer under y.
        self.assertEqual((roadmap.TreeNode(WorkItemId("m"), 0, ()),), node_c.children)
        node_y = root_x.children[0]
        assert isinstance(node_y, roadmap.TreeNode)
        self.assertEqual((roadmap.TreePointer(WorkItemId("m"), WorkItemId("c")),), node_y.children)
