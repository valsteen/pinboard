"""Render initiative project references and collapsed initiative and off-roadmap history for the HTML board."""

from html import escape
from urllib.parse import quote, urlsplit

from pinboard.application import roadmap, stored_state
from pinboard.domain import initiatives
from pinboard.domain.identifiers import WorkItemId


def _link(target: str, label: str) -> str:
    try:
        scheme = urlsplit(target).scheme
    except ValueError:
        return escape(label)
    if scheme not in ("", "file", "https", "http"):
        return escape(label)
    return f'<a href="{escape(target, quote=True)}">{escape(label)}</a>'


def _provenance(note: initiatives.Provenance) -> str:
    reason = note.reason
    return f"{reason.date.isoformat()} · {reason.human}: {reason.reason} (recorded revision {note.project_revision}, {note.committed_at.isoformat()}, {note.task_id}@{note.host_id})"


def _notes(title: str, entries: list[str]) -> str:
    return (
        f"<details><summary>{title}</summary><ul>"
        + ("".join(f"<li>{entry}</li>" for entry in entries) or '<li class="empty">None recorded.</li>')
        + "</ul></details>"
    )


def _member_content(item: roadmap.Item, shared: bool) -> str:
    target = f"items/{quote(item.item_id, safe='')}.md"
    note = " · Shared across initiatives" if shared else ""
    return f'<span class="id">{_link(target, item.item_id)}</span>{note}<p>{escape(item.title)}</p>'


def _record(initiative: initiatives.Initiative, items: dict[WorkItemId, roadmap.Item], shared: set[WorkItemId]) -> str:
    current = tuple(
        items[member.item_id] for member in initiative.memberships if member.removed is None and member.item_id in items
    )
    sections: list[str] = []
    for label, state in (
        ("Delivered", stored_state.StoredWorkItemState.DONE),
        ("Cancelled", stored_state.StoredWorkItemState.DROPPED),
        ("Superseded", stored_state.StoredWorkItemState.SUPERSEDED),
    ):
        entries = [_member_content(item, item.item_id in shared) for item in current if item.state == state]
        sections.append(_notes(f"{label} ({len(entries)})", entries))

    memberships: list[str] = []
    for member in initiative.memberships:
        identity = f"{member.item_id}, episode {member.episode}"
        memberships.append(escape(f"{identity}, added: {_provenance(member.added)}"))
        if member.removed is not None:
            memberships.append(
                escape(
                    f"{identity}, removed: {_provenance(member.removed)}. Removed membership earns no delivery credit."
                )
            )
    sections.append(_notes("Complete membership history", memberships))

    decisions: list[str] = []
    for decision in initiative.decisions:
        decisions.append(escape(f"Decision: {decision.decision}. {_provenance(decision.provenance)}"))
        decisions.extend(_link(link, link) for link in decision.supporting_links)
    for value in initiative.assessments:
        decisions.append(
            escape(
                f"Assessment: {value.judgment.value}. Evaluated goal: {value.evaluated_goal}. Evaluated success signal: {value.evaluated_signal}. Context {value.evaluation_context}. {_provenance(value.provenance)}"
            )
        )
        decisions.extend(_link(link, link) for link in value.supporting_links)
    sections.append(_notes("Complete decisions and assessment history", decisions))

    revisions: list[str] = []
    for value in initiative.revisions:
        definition = value.definition
        revisions.append(
            escape(
                f"Revision {value.revision}, context {value.evaluation_context}: {definition.title}. Goal: {definition.goal}. Rationale: {definition.rationale}. Success signal: {definition.success_signal}. References: {', '.join(definition.project_references)}. {_provenance(value.provenance)}"
            )
        )
    sections.append(_notes("Initiative revision history", revisions))
    identity = escape(str(initiative.initiative_id), quote=True)
    history = f'<template id="initiative-history-{identity}">{"".join(sections)}</template>'
    references = initiative.revisions[-1].definition.project_references
    if not references:
        return history
    links = ", ".join(_link(reference, reference) for reference in references)
    return (
        f'<template id="initiative-references-{identity}">'
        f"<p><strong>Project references:</strong> {links}</p></template>" + history
    )


def render(projection: roadmap.Projection) -> bytes:
    items = {item.item_id: item for item in projection.facts.items}
    seen: set[WorkItemId] = set()
    shared: set[WorkItemId] = set()
    for initiative in projection.facts.initiatives:
        current = {member.item_id for member in initiative.memberships if member.removed is None}
        shared.update(seen & current)
        seen.update(current)
    history = [_record(initiative, items, shared) for initiative in projection.facts.initiatives]
    episodes: list[str] = []
    for episode in projection.facts.off_roadmap_episodes:
        identity = f"{episode.item_id}, episode {episode.episode}"
        episodes.append(escape(f"{identity}, opened: {_provenance(episode.opened)}"))
        if episode.closed is not None:
            episodes.append(escape(f"{identity}, cleared: {_provenance(episode.closed)}"))
    history.append(
        '<section id="off-roadmap-history"><h2>Off-roadmap history</h2>'
        + _notes("Complete off-roadmap history", episodes)
        + "</section>"
    )
    return "\n".join(history).encode()
