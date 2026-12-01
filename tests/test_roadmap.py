"""Disposable versions of the reviewed 15-appearance/12-member and 4→3→2 examples.

The grouping is hypothetical; the original read-only Bitwig observations were at
revision 1084. These scenarios never open that project or claim its current state.
"""

import re
import unittest
from dataclasses import replace

from pinboard.adapters.files import roadmap as renderer
from pinboard.application import roadmap, stored_state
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
        # Exact independently reviewed graph, including search's stored prerequisite order.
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

    def test_shared_unique_counts_and_global_remaining_waves_reflow_without_assessment(self) -> None:
        for completed, remaining_waves in ((frozenset(), 4), (frozenset({"o"}), 3), (frozenset({"o", "d"}), 2)):
            with self.subTest(completed=completed):
                facts = self.facts(completed)
                value = roadmap.project(facts)
                self.assertEqual(15, sum(len(lane.memberships) for lane in facts.initiatives))
                self.assertEqual(12, len(value.current_members))
                self.assertEqual(roadmap.Counts(len(completed), 0, 0, 12 - len(completed)), value.totals)
                self.assertEqual(
                    remaining_waves,
                    max(
                        placement.number
                        for placement in value.placements.values()
                        if isinstance(placement, roadmap.Wave)
                    ),
                )
                self.assertEqual(roadmap.Wave(remaining_waves), value.placements[WorkItemId("s")])
                self.assertEqual(roadmap.Wave(remaining_waves), value.placements[WorkItemId("b")])
                markdown, html = renderer.render(value)
                self.assertEqual(2, markdown.count(b"[s](items/s.md)"))
                self.assertIn(b"Not assessed", html)
                self.assertTrue(all(not lane.assessments for lane in facts.initiatives))
                self.assertEqual(stored_state.StoredWorkItemState.BLOCKED, facts.items[-1].state)

    def test_a_held_item_states_its_hold_and_never_presents_dependency_order_as_the_hold(self) -> None:
        for completed, started, replacement, expected, resume_needed in (
            (frozenset(), False, None, "Work has not started. It waits for [v](items/v.md) to finish.", False),
            (
                frozenset({"o", "d", "v"}),
                False,
                None,
                "It waited for [v](items/v.md), which has finished, so it can continue once someone resumes it.",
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
                "but it still waits for its planned replacement by [t](items/t.md) to be resolved.",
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
                self.assertEqual(resume_needed, value.holds[WorkItemId("b")].resume_needed)
                markdown, html = renderer.render(value)
                line = next(row for row in markdown.decode().splitlines() if row.startswith("- [b](items/b.md)"))
                self.assertIn(expected, line)
                self.assertNotIn("blocked · Remaining wave", line)
                self.assertNotIn("Remaining wave", line)
                self.assertIn('href="items/v.md"', html.decode())

    def test_offline_theme_choices_default_to_system_and_keep_content_escaped(self) -> None:
        facts = self.facts(frozenset())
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

    def test_supersession_satisfies_without_delivery_and_dropped_paths_stay_blocked(self) -> None:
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
        self.assertEqual(roadmap.Wave(1), value.placements[WorkItemId("v")])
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
        for identity in ("r", "d", "v", "m", "s", "b"):
            placement = value.placements[WorkItemId(identity)]
            self.assertIsInstance(placement, roadmap.Blocked)
            assert isinstance(placement, roadmap.Blocked)
            self.assertEqual("o", placement.path[-1])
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

    def test_external_dependency_closure_context_unassigned_and_unknown_graph_are_explicit(self) -> None:
        facts = self.facts(frozenset())
        keyboard = replace(facts, initiatives=(facts.initiatives[-1],))
        value = roadmap.project(keyboard)
        self.assertEqual(roadmap.Wave(4), value.placements[WorkItemId("s")])
        self.assertEqual(7, len(value.unassigned))
        self.assertEqual(12, value.totals.unfinished)
        missing = replace(facts.items[0], dependencies=(WorkItemId("missing"),))
        cyclic = replace(facts.items[1], dependencies=(WorkItemId("a"),))
        other_cycle = replace(facts.items[2], dependencies=(WorkItemId("p"),))
        invalid = replace(facts, items=(missing, cyclic, other_cycle, *facts.items[3:]))
        value = roadmap.project(invalid)
        for identity in ("o", "r", "d", "v", "s", "b", "p", "a"):
            self.assertIsInstance(value.placements[WorkItemId(identity)], roadmap.Unknown)
        self.assertIn(b"Missing prerequisite", renderer.render(value)[1])
        self.assertIn(b"Cyclic or invalid", renderer.render(value)[1])
        self.assertEqual(facts.items, keyboard.items)

    def test_preparing_status_renders_in_unheld_and_held_roadmap_cards(self) -> None:
        facts = self.facts(frozenset())
        preparing_items = tuple(
            replace(item, preparing=True) if item.item_id in {WorkItemId("o"), WorkItemId("b")} else item
            for item in facts.items
        )
        markdown, html = renderer.render(roadmap.project(replace(facts, items=preparing_items)))
        text = markdown.decode("utf-8")
        page = html.decode("utf-8")
        self.assertIn("- [o](items/o.md) · ready · preparing · Remaining wave 1", text)
        self.assertIn("ready · preparing · Remaining wave 1", page)
        self.assertIn("- [b](items/b.md) · ", text)
        self.assertIn(" · preparing\n  Dependency order: Remaining wave 4", text)
        self.assertIn("Recorded state: blocked · preparing · Dependency order: Remaining wave 4", page)
        # Non-preparing item omits preparing.
        self.assertIn("- [p](items/p.md) · ready · Remaining wave 1", text)
        self.assertNotIn("[p](items/p.md) · ready · preparing", text)
