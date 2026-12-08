"""Render the slim initiative record offline; user text is always escaped."""

from html import escape
from urllib.parse import quote, urlsplit

from pinboard.application import roadmap, stored_state
from pinboard.domain import initiatives
from pinboard.domain.identifiers import WorkItemId

_PAGE_HEAD = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pinboard initiative record</title>
<style>
:root { color-scheme: light dark;
  --bg: light-dark(#fbfbfa, #171716); --fg: light-dark(#1d1d1b, #ececea);
  --muted: light-dark(#6a6a64, #a2a29b); --line: light-dark(#deded8, #3a3a37);
  --card: light-dark(#ffffff, #20201f); --accent: light-dark(#2f5fb3, #8fb0ea); }
:root:has(#theme-light:checked) { color-scheme: light; }
:root:has(#theme-dark:checked) { color-scheme: dark; }
* { box-sizing: border-box; }
body { font: 15px/1.6 system-ui, -apple-system, "Segoe UI", sans-serif; color: var(--fg); background: var(--bg);
  margin: auto; padding: clamp(1rem, 3vw, 2.5rem); max-width: 64rem; }
a { color: var(--accent); overflow-wrap: anywhere; }
h1, h2, h3 { line-height: 1.25; }
header { margin-bottom: 1.75rem; border-bottom: 1px solid var(--line); padding-bottom: 1rem; }
.header-top { display: flex; flex-wrap: wrap; gap: 0.75rem 1.5rem; align-items: baseline; justify-content: space-between; }
.theme { display: inline-flex; flex-wrap: wrap; gap: 0.4rem 0.9rem; border: 1px solid var(--line);
  border-radius: 6px; padding: 0.35rem 0.75rem; margin: 0; font-size: 0.88rem; }
.theme legend { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); }
.theme label { cursor: pointer; white-space: nowrap; }
.theme input { accent-color: var(--accent); }
main { display: flex; flex-direction: column; gap: 1.25rem; }
.lane { background: var(--card); border: 1px solid var(--line); border-radius: 8px;
  padding: 1.15rem 1.25rem; min-width: 0; }
.lane:target { border-color: var(--accent); box-shadow: 0 0 0 2px color-mix(in srgb, var(--accent) 25%, transparent); }
.lane h2 { margin-top: 0; }
article.member { border-top: 1px solid var(--line); padding: 0.55rem 0; }
article.member:first-of-type { border-top: none; }
.member-head { display: flex; flex-wrap: wrap; gap: 0.35rem 0.75rem; align-items: baseline; }
.member-id { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.88rem; font-weight: 600; }
.member-title { margin: 0.2rem 0 0 0.9rem; }
details { margin: 0.75rem 0; }
summary { cursor: pointer; font-weight: 600; }
p, li { overflow-wrap: anywhere; white-space: pre-wrap; }
.muted { color: var(--muted); }
ul { padding-left: 1.25rem; }
li { margin: 0.4rem 0; }
</style>
</head><body><header>"""


def _link(target: str, label: str) -> str:
    try:
        scheme = urlsplit(target).scheme
    except ValueError:
        return escape(label)
    if scheme not in ("", "file", "https", "http"):
        return escape(label)
    return f'<a href="{escape(target, quote=True)}">{escape(label)}</a>'


def _note(note: initiatives.Provenance) -> str:
    reason = note.reason
    return f"{reason.date.isoformat()} · {reason.human}: {reason.reason} (recorded revision {note.project_revision}, {note.committed_at.isoformat()}, {note.task_id}@{note.host_id})"


def _item_target(item_id: WorkItemId) -> str:
    return f"items/{quote(item_id, safe='')}.md"


def _counts(value: roadmap.Counts) -> str:
    return f"{value.delivered} Delivered · {value.unfinished} unfinished · {value.cancelled} cancelled · {value.superseded} superseded"


def render(projection: roadmap.Projection) -> tuple[bytes, bytes]:  # noqa: C901, PLR0912, PLR0915 - one ordered complete offline initiative record
    """Return readable Markdown and self-contained HTML for the slim initiative record of one immutable snapshot."""

    items = {item.item_id: item for item in projection.facts.items}
    appearances: dict[WorkItemId, int] = {}
    for initiative in projection.facts.initiatives:
        for member in initiative.memberships:
            if member.removed is None:
                appearances[member.item_id] = appearances.get(member.item_id, 0) + 1
    title = f"Initiative record · snapshot revision {projection.facts.project_revision}"
    freshness = (
        "Read-only snapshot. Reload this file to see regenerated output. Live work is shown on the work board. "
        "Initiative membership grants no lifecycle or execution authority. Delivered records successful item completion, "
        "with no deployment or integration claim. Goal success requires a dated human assessment."
    )
    totals_note = "Project totals select distinct current initiative members plus unassigned live items; removed-only history and external prerequisite context receive no credit."
    text = [
        f"# {title}",
        "",
        freshness,
        "",
        totals_note,
        "",
        _counts(projection.totals),
        "",
        "[Open the work board](board.md)",
        "",
    ]
    page = [
        _PAGE_HEAD,
        '<div class="header-top">',
        f"<h1>{escape(title)}</h1>",
        '<fieldset class="theme"><legend>Theme</legend>'
        '<label><input type="radio" name="theme" id="theme-system" value="system" checked> System</label>'
        '<label><input type="radio" name="theme" id="theme-light" value="light"> Light</label>'
        '<label><input type="radio" name="theme" id="theme-dark" value="dark"> Dark</label></fieldset>',
        "</div>",
        f'<p class="muted">{escape(freshness)}</p><p class="muted">{escape(totals_note)}</p>'
        f'<p><strong>{escape(_counts(projection.totals))}</strong> · <a href="board.html">Open the work board</a></p></header><main>',
    ]

    def terminal_member(item_id: WorkItemId) -> None:
        item = items.get(item_id)
        if item is None:
            message = f"Item '{item_id}' is unavailable."
            text.append(f"- {message}")
            page.append(f'<article class="member"><p>{escape(message)}</p></article>')
            return
        shared = " · Shared across initiatives" if appearances.get(item_id, 0) > 1 else ""
        shared_html = f'<span class="muted">{escape(shared.removeprefix(" · "))}</span>' if shared else ""
        target = _item_target(item_id)
        text.append(f"- [`{item_id}`]({target}){shared}")
        text.append(f"  {item.title}")
        page.append(
            f'<article class="member"><div class="member-head">'
            f'<span class="member-id">{_link(target, item_id)}</span>'
            f"{shared_html}"
            f'</div><p class="member-title">{escape(item.title)}</p></article>'
        )

    def note(value: str) -> None:
        text.append(f"- {value}")
        page.append(f"<li>{escape(value)}</li>")

    for initiative in projection.facts.initiatives:
        revision = initiative.revisions[-1]
        definition = revision.definition
        anchor = f"initiative-{initiative.initiative_id}"
        current = tuple(member.item_id for member in initiative.memberships if member.removed is None)
        judgment = roadmap.latest_assessment_label(initiative)
        initiative_counts = _counts(roadmap.counts(tuple(items[item_id] for item_id in current if item_id in items)))
        text.extend(
            (
                f'<a id="{anchor}"></a>',
                f"## {definition.title}",
                "",
                f"Goal: {definition.goal}",
                f"Rationale: {definition.rationale}",
                f"Success signal: {definition.success_signal}",
                f"Goal assessment: {judgment}",
                initiative_counts,
                "",
            )
        )
        page.append(
            f'<section class="lane" id="{escape(anchor, quote=True)}">'
            f"<h2>{escape(definition.title)}</h2>"
            f"<p><strong>Goal:</strong> {escape(definition.goal)}</p>"
            f"<p>{escape(definition.rationale)}</p>"
            f"<p><strong>Success signal:</strong> {escape(definition.success_signal)}</p>"
            f"<p><strong>Goal assessment:</strong> {escape(judgment)}</p>"
            f'<p class="muted">{escape(initiative_counts)}</p>'
        )
        if definition.project_references:
            text.append("Project references: " + ", ".join(definition.project_references))
            text.append("")
            page.append(
                "<p>Project references: "
                + ", ".join(_link(reference, reference) for reference in definition.project_references)
                + "</p>"
            )
        for label, state in (
            ("Delivered", stored_state.StoredWorkItemState.DONE),
            ("Cancelled", stored_state.StoredWorkItemState.DROPPED),
            ("Superseded", stored_state.StoredWorkItemState.SUPERSEDED),
        ):
            selected = tuple(item_id for item_id in current if item_id in items and items[item_id].state == state)
            text.extend((f"### {label} ({len(selected)})", ""))
            page.append(f"<details><summary>{label} ({len(selected)})</summary>")
            for item_id in selected:
                terminal_member(item_id)
            if not selected:
                text.append("- None.")
                page.append('<p class="muted">None.</p>')
            text.append("")
            page.append("</details>")
        text.extend(("### Membership history", ""))
        page.append("<details><summary>Complete membership history</summary><ul>")
        for member in initiative.memberships:
            note(f"{member.item_id}, episode {member.episode}, added: {_note(member.added)}")
            if member.removed is not None:
                note(
                    f"{member.item_id}, episode {member.episode}, removed: {_note(member.removed)}. Removed membership earns no delivery credit."
                )
        text.append("")
        page.append("</ul></details><details><summary>Complete decisions and assessment history</summary><ul>")
        text.extend(("### Decisions and assessment history", ""))
        for decision in initiative.decisions:
            note(f"Decision: {decision.decision}. {_note(decision.provenance)}")
            for link in decision.supporting_links:
                page.append(f"<li>{_link(link, link)}</li>")
                text.append(f"- Evidence: {link}")
        for value in initiative.assessments:
            note(
                f"Assessment: {value.judgment.value}. Evaluated goal: {value.evaluated_goal}. Evaluated success signal: {value.evaluated_signal}. Context {value.evaluation_context}. {_note(value.provenance)}"
            )
            for link in value.supporting_links:
                page.append(f"<li>{_link(link, link)}</li>")
                text.append(f"- Evidence: {link}")
        text.append("")
        page.append("</ul></details><details><summary>Initiative revision history</summary><ul>")
        text.extend(("### Initiative revision history", ""))
        for value in initiative.revisions:
            note(
                f"Revision {value.revision}, context {value.evaluation_context}: {value.definition.title}. Goal: {value.definition.goal}. Rationale: {value.definition.rationale}. Success signal: {value.definition.success_signal}. References: {', '.join(value.definition.project_references)}. {_note(value.provenance)}"
            )
        text.append("")
        page.append("</ul></details></section>")

    text.extend(("## Off-roadmap history", ""))
    page.append('<section class="lane" id="off-roadmap-history"><h2>Off-roadmap history</h2>')
    page.append("<details><summary>Complete off-roadmap history</summary><ul>")
    for episode in projection.facts.off_roadmap_episodes:
        note(f"{episode.item_id}, episode {episode.episode}, opened: {_note(episode.opened)}")
        if episode.closed is not None:
            note(f"{episode.item_id}, episode {episode.episode}, cleared: {_note(episode.closed)}")
    if not projection.facts.off_roadmap_episodes:
        text.append("- None recorded.")
        page.append('<li class="muted">None recorded.</li>')
    text.append("")
    page.append("</ul></details></section>")
    page.append("</main></body></html>")
    return ("\n".join(text) + "\n").encode(), "\n".join(page).encode()
