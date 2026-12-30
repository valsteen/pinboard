"""Recognize consequential questions in a bounded final reply."""

import re
from dataclasses import dataclass

_WAITING_STATEMENT_RE = re.compile(
    r"\b(?:"
    r"waiting\s+for\s+your"
    r"|awaiting\s+your"
    r"|your\s+call"
    r"|let\s+me\s+know"
    r"|please\s+confirm"
    r"|before\s+i\s+proceed"
    r"|ready\s+when\s+you\s+are"
    r"|need\s+your\s+(?:decision|approval|confirmation|input|go-ahead)"
    r"|(?:pausing|paused|stopping)\s+here\b"
    r")",
    re.IGNORECASE,
)
_EXPLICIT_DECISION = re.compile(
    r"^\s*(?:#{1,6}\s+)?(?:\*\*)?Pending decisions(?:\*\*)?\s*:?[ \t]*$"
    r"|\b(?:authorization check|approval required|genuine product (?:fork|choice))\b",
    re.IGNORECASE | re.MULTILINE,
)
_AUTHORIZATION_CHECK = re.compile(r"\b(?:authorization check|approval required)\b", re.IGNORECASE)
_ACTIONABLE_APPROVAL = re.compile(
    r"\b(?:approve|authorize|confirm) (?:changing|amending|expanding) (?:the |our )?(?:brief|scope|contract)\b",
    re.IGNORECASE,
)
_OPTION = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?(?:option\s+)?([A-Z])[.):](?:\*\*)?\s+", re.IGNORECASE | re.MULTILINE)
_APPROVAL = re.compile(
    r"\b(?:approval|authorization|permission|approve|authorize|scope change|brief amendment)\b",
    re.IGNORECASE,
)
_BINARY_APPROVAL = re.compile(r"\b(?:approve|yes|authorize)\s*/\s*(?:keep current|skip|no|decline)\b", re.IGNORECASE)
_PRODUCT_CHOICE = re.compile(r"\b(?:product (?:fork|choice|trade-off)|trade-off|tradeoff)\b", re.IGNORECASE)
_RECOMMENDATION = re.compile(
    r"\b(?:i recommend|my (?:recommendation|default|preference) is|i(?:['\u2019]d| would) (?:choose|pick)) +\S"
    r"|\brecommendation(?:\*\*)? *: *\S|\(recommended\)|\brecommended (?:option|path|choice)\b",
    re.IGNORECASE,
)
_LOCATOR = re.compile(
    r"\b(?:[\w.-]+/)*[\w.-]+\.[a-z][a-z0-9]*(?::\d+|#[\w.-]+)"
    r"|\b(?i:(?:brief\s+)?(?:contract|clause|criterion|test case))\s+\d+\b"
    r"|\x60(?:[\w.]+\.)*[A-Z][a-zA-Z0-9]*[A-Z][a-zA-Z0-9]*\x60"
    r"|\x60(?:[\w.]+\.)?test_[a-z0-9_]+\x60"
    r"|https?://[^\s)>]+#[\w.-]+",
)
_STATUS_QUO_STRAWMAN = re.compile(
    r"\b(?:keep|leave)\b[^\n]{0,100}\band document\s+(?:the\s+)?(?:difference|mismatch|divergence)\b",
    re.IGNORECASE,
)
_QUOTED_EXAMPLES = re.compile(
    r"^\s*>[^\n]*$|^[ \t]*(?:`{3,}|~{3,}).*?^[ \t]*(?:`{3,}|~{3,})[^\n]*", re.MULTILINE | re.DOTALL
)
_FRAMING_NUDGE = (
    "Pinboard decision framing: cite both conflicting authorities by exact locator and state your recommendation. "
    "Ask for approval of the recommended route when only it serves the goal. Present alternatives with concrete "
    "product consequences for a genuine trade-off. Drop any option that only documents the mismatch."
)


@dataclass(frozen=True, slots=True)
class StopReply:
    requests_input: bool
    framing_reason: str | None


def stop_reply(message: str) -> StopReply:
    requests_input = "?" in message or bool(_WAITING_STATEMENT_RE.search(message))
    prose = _QUOTED_EXAMPLES.sub("", message)
    options = {label.casefold() for label in _OPTION.findall(prose)}
    binary = _BINARY_APPROVAL.search(prose)
    if not (binary or _EXPLICIT_DECISION.search(prose)) and not (
        requests_input and (len(options) >= 2 or _ACTIONABLE_APPROVAL.search(prose))
    ):
        return StopReply(requests_input, None)
    if _AUTHORIZATION_CHECK.search(prose) or (binary and _APPROVAL.search(prose)):
        choice_shape = binary is not None and len(options) < 2
    else:
        choice_shape = len(options) >= 2 and bool(_PRODUCT_CHOICE.search(prose))
    has_conflict = len(set(_LOCATOR.findall(prose))) >= 2
    framed = (
        choice_shape
        and has_conflict
        and _RECOMMENDATION.search(prose) is not None
        and not _STATUS_QUO_STRAWMAN.search(prose)
    )
    return StopReply(True, None if framed else _FRAMING_NUDGE)
