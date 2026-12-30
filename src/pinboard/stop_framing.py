"""Recognize consequential questions in a bounded final reply."""

import re
from dataclasses import dataclass
from enum import Enum
from typing import assert_never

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
_HEADING_PREFIX = r"[ \t]*(?:(?:#{1,6}|[-*])[ \t]+)?(?:\*\*)?"
_NUMBERED_DECISION = r"(?:decision[ \t]+)?\d+[.):][ \t]+"
_AUTHORIZATION_LABEL = r"(?:authorization check|approval required)\b"
_PRODUCT_LABEL = r"(?:genuine )?product (?:fork|choice|trade-off|tradeoff)\b"
_PENDING_HEADING = re.compile(rf"^{_HEADING_PREFIX}pending decisions(?:\*\*)?[ \t]*:?[ \t]*(?:\n|$)", re.IGNORECASE)
_DECISION_SECTION = re.compile(
    rf"(?=^{_HEADING_PREFIX}(?:{_NUMBERED_DECISION}|{_AUTHORIZATION_LABEL}|{_PRODUCT_LABEL}"
    r"|pending decisions(?:\*\*)?[ \t]*:?[ \t]*$))",
    re.IGNORECASE | re.MULTILINE,
)
_DECISION_LABEL_PREFIX = rf"^{_HEADING_PREFIX}(?:{_NUMBERED_DECISION}(?:\*\*)?)?"
_AUTHORIZATION_CHECK = re.compile(rf"{_DECISION_LABEL_PREFIX}{_AUTHORIZATION_LABEL}", re.IGNORECASE)
_PRODUCT_CHOICE = re.compile(rf"{_DECISION_LABEL_PREFIX}{_PRODUCT_LABEL}", re.IGNORECASE)
_ACTIONABLE_APPROVAL = re.compile(
    r"\b(?:(?:do|would|will|can|could) you|please) (?:approve|authorize)\b"
    r"|\b(?:may|can|should) i (?:change|amend|expand) (?:the |our )?(?:(?:accepted|agreed|current) )?"
    r"(?:brief|scope|contract)\b"
    r"|^[ \t]*(?:approve|authorize|confirm) (?:changing|amending|expanding)\b",
    re.IGNORECASE | re.MULTILINE,
)
_MATERIAL_CHANGE = re.compile(
    r"\b(?:scope|brief|contract|external (?:write|access|ceiling)|deployment|merge|publication|purchase"
    r"|(?:schema|breaking) change)\b",
    re.IGNORECASE,
)
_CONFLICT = re.compile(r"\b(?:conflicts?|contradicts?|collides?|exceeds?|incompatible)\b", re.IGNORECASE)
_OPTION = re.compile(
    r"^[ \t]*(?:[-*] +)?(?:\*\*)?(?:option +)?([A-Z])[.):](?:\*\*)?[ \t]+", re.IGNORECASE | re.MULTILINE
)
_AFFIRMATIVE = r"(?:approve|yes|authorize)"
_DECLINE = r"(?:keep current|skip|no|decline)"
_MARK_RECOMMENDED = r"(?:[ \t]+\(recommended\))?"
_BINARY_APPROVAL = re.compile(rf"\b{_AFFIRMATIVE}{_MARK_RECOMMENDED}[ \t]*/[ \t]*{_DECLINE}\b", re.IGNORECASE)
_ANSWER_KEYS = re.compile(
    rf"(?:\d+[.):][ \t]+)?(?:[A-Z]|{_AFFIRMATIVE}){_MARK_RECOMMENDED}"
    rf"(?:[ \t]*/[ \t]*(?:[A-Z]|{_DECLINE}){_MARK_RECOMMENDED})+"
    rf"(?:[ \t]+\((?:[A-Z]|{_AFFIRMATIVE}) recommended\))?[.!?]?",
    re.IGNORECASE,
)
_RECOMMENDATION = re.compile(
    r"\b(?:i recommend|my (?:recommendation|default|preference) is|i(?:['\u2019]d| would) (?:choose|pick)) +\S"
    r"|\brecommendation(?:\*\*)? *: *\S|\(recommended\)|\brecommended (?:option|path|choice)(?: is|:) +\S",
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


class _DecisionKind(Enum):
    AUTHORIZATION = "authorization"
    PRODUCT = "product"
    UNSPECIFIED = "unspecified"


class _Framing(Enum):
    NO_DECISION = "no-decision"
    FRAMED = "framed"
    NEEDS_NUDGE = "needs-nudge"


def _decision_kind(
    prose: str, *, pending: bool, binary: re.Match[str] | None, option_count: int
) -> _DecisionKind | None:
    material = _MATERIAL_CHANGE.search(prose) is not None
    actionable = material and _ACTIONABLE_APPROVAL.search(prose) is not None
    direct_approval = binary is not None and (material or not binary[0].lower().startswith("yes"))
    if not (direct_approval or actionable or "?" in prose):
        return None
    if direct_approval or actionable or _AUTHORIZATION_CHECK.match(prose):
        return _DecisionKind.AUTHORIZATION
    if _PRODUCT_CHOICE.match(prose) or (option_count >= 2 and material and _CONFLICT.search(prose)):
        return _DecisionKind.PRODUCT
    return _DecisionKind.UNSPECIFIED if pending else None


def _decision_framing(prose: str) -> _Framing:
    pending = False
    framing = _Framing.NO_DECISION
    for section in _DECISION_SECTION.split(prose):
        section = section.strip()
        if heading := _PENDING_HEADING.match(section):
            pending = True
            section = section[heading.end() :].strip()
        if pending and framing is _Framing.FRAMED and _ANSWER_KEYS.fullmatch(section):
            continue
        binary = _BINARY_APPROVAL.search(section)
        option_count = len({label.casefold() for label in _OPTION.findall(section)})
        match _decision_kind(section, pending=pending, binary=binary, option_count=option_count):
            case None:
                continue
            case _DecisionKind.AUTHORIZATION:
                choice_shape = binary is not None and option_count == 0
            case _DecisionKind.PRODUCT:
                choice_shape = option_count >= 2
            case _DecisionKind.UNSPECIFIED:
                return _Framing.NEEDS_NUDGE
            case _ as unreachable:
                assert_never(unreachable)
        locators = {locator.casefold() for locator in _LOCATOR.findall(section)}
        if (
            not choice_shape
            or len(locators) < 2
            or _RECOMMENDATION.search(section) is None
            or _STATUS_QUO_STRAWMAN.search(section)
        ):
            return _Framing.NEEDS_NUDGE
        framing = _Framing.FRAMED
    return framing


def stop_reply(message: str) -> StopReply:
    requests_input = "?" in message or bool(_WAITING_STATEMENT_RE.search(message))
    prose = _QUOTED_EXAMPLES.sub("", message)
    framing = _decision_framing(prose)
    return StopReply(
        requests_input or framing is not _Framing.NO_DECISION,
        _FRAMING_NUDGE if framing is _Framing.NEEDS_NUDGE else None,
    )
