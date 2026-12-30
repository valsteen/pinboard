"""Recognize consequential questions in a bounded final reply."""

import re
from collections.abc import Iterator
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
_AUTHORIZATION_LABEL = r"(?:authorization check|approval required)\b"
_PRODUCT_LABEL = r"(?:genuine )?product (?:fork|choice|trade-off|tradeoff)\b"
_PENDING_HEADING = re.compile(
    rf"^{_HEADING_PREFIX}pending decisions(?:\*\*)?[ \t]*:?[ \t]*(?:\n|$)", re.IGNORECASE | re.MULTILINE
)
_DECISION_START = re.compile(
    rf"^{_HEADING_PREFIX}(?:"
    r"(?P<call>❓[ \t]*(?:\*\*)?your call\b)(?:[ \t:]+(?P<call_number>\d+)\b)?[.): \t]*(?:\*\*)?[ \t]*"
    r"|(?:decision[ \t]+)?(?P<number>\d+)[.):][ \t]+"
    rf"|(?={_AUTHORIZATION_LABEL}|{_PRODUCT_LABEL}))",
    re.IGNORECASE | re.MULTILINE,
)
_AUTHORIZATION_CHECK = re.compile(rf"^(?:\*\*)?{_AUTHORIZATION_LABEL}", re.IGNORECASE)
_PRODUCT_CHOICE = re.compile(rf"^(?:\*\*)?{_PRODUCT_LABEL}", re.IGNORECASE)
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
_BINARY = rf"(?P<affirmative>{_AFFIRMATIVE}){_MARK_RECOMMENDED}[ \t]*/[ \t]*{_DECLINE}{_MARK_RECOMMENDED}"
_BINARY_APPROVAL = re.compile(rf"\b{_BINARY}(?!\w)", re.IGNORECASE)
_BINARY_REQUEST = re.compile(rf"(?:^|[.!?][ \t]+){_BINARY}[ \t]*\?", re.IGNORECASE | re.MULTILINE)
_NUMBERED_ANSWER = re.compile(rf"{_HEADING_PREFIX}(\d+)[.):][ \t]+(.+)")
_ANSWER_TRAILER = rf"(?:[ \t]+\((?:[A-Z]|{_AFFIRMATIVE}) recommended\))?[.!?]?"
_ANSWER_KEYS = re.compile(
    rf"((?:[A-Z]|{_AFFIRMATIVE}){_MARK_RECOMMENDED}"
    rf"(?:[ \t]*/[ \t]*(?:[A-Z]|{_DECLINE}){_MARK_RECOMMENDED})+"
    rf"){_ANSWER_TRAILER}",
    re.IGNORECASE,
)
_RECOMMENDATION = re.compile(
    r"\b(?:i recommend|my (?:recommendation|default|preference) is|i(?:['\u2019]d| would) (?:choose|pick)) +\S"
    rf"|\brecommendation(?:\*\*)? *: *\S|\((?:(?:[A-Z]|{_AFFIRMATIVE}) )?recommended\)"
    r"|\brecommended (?:option|path|choice)(?: is|:) +\S",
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


@dataclass(frozen=True, slots=True)
class _Answer:
    keys: str
    text: str


def _decision_kind(prose: str, *, addressed: bool, answer: _Answer | None, option_count: int) -> _DecisionKind | None:
    material = _MATERIAL_CHANGE.search(prose) is not None
    actionable = material and _ACTIONABLE_APPROVAL.search(prose) is not None
    if binary_request := _BINARY_REQUEST.search(prose):
        actionable = actionable or material or binary_request["affirmative"].casefold() != "yes"
    if not (addressed or answer is not None or actionable or "?" in prose):
        return None
    if _PRODUCT_CHOICE.match(prose):
        return _DecisionKind.PRODUCT
    if actionable or _AUTHORIZATION_CHECK.match(prose):
        return _DecisionKind.AUTHORIZATION
    if option_count >= 2 and (addressed or answer is not None or (material and _CONFLICT.search(prose))):
        return _DecisionKind.PRODUCT
    if answer is not None and _BINARY_APPROVAL.fullmatch(answer.keys):
        return _DecisionKind.AUTHORIZATION
    return _DecisionKind.UNSPECIFIED if addressed or answer is not None else None


def _numbered_sections(body: str, answers: dict[str, _Answer]) -> Iterator[tuple[str, _Answer | None, bool]]:
    start = 0
    answer = None
    is_addressed = False
    boundaries = tuple(_DECISION_START.finditer(body))
    for boundary in boundaries:
        yield body[start : boundary.start()].strip(), answer, is_addressed
        number = boundary["call_number"] or boundary["number"]
        if number is None and len(boundaries) == len(answers) == 1:
            # A single decision can leave its body unnumbered and still use the required numbered footer.
            number = "1"
        answer = answers.get(number) if number is not None else None
        is_addressed = boundary["call"] is not None
        start = boundary.end()
    yield body[start:].strip(), answer, is_addressed


def _decision_sections(prose: str) -> Iterator[tuple[str, _Answer | None, bool]]:
    answers: dict[str, _Answer] = {}
    pending_body: list[str] = []
    heading = _PENDING_HEADING.search(prose)
    if heading is not None:
        for line in prose[heading.end() :].splitlines():
            row = _NUMBERED_ANSWER.fullmatch(line.strip())
            keys = None if row is None else _ANSWER_KEYS.fullmatch(row[2])
            if row is not None and keys is not None:
                answers[row[1]] = _Answer(keys[1], row[2])
            else:
                pending_body.append(line)
        prose = prose[: heading.start()]
    yield from _numbered_sections(prose, answers)
    for section, answer, is_addressed in _numbered_sections("\n".join(pending_body), {}):
        yield section, answer, is_addressed or "?" in section


def _decision_framing(prose: str) -> _Framing:
    framing = _Framing.NO_DECISION
    for section, answer, addressed in _decision_sections(prose):
        if not section:
            continue
        options = {label.casefold() for label in _OPTION.findall(section)}
        match _decision_kind(section, addressed=addressed, answer=answer, option_count=len(options)):
            case None:
                continue
            case _DecisionKind.AUTHORIZATION:
                binary = _BINARY_APPROVAL.search(section) if answer is None else _BINARY_APPROVAL.fullmatch(answer.keys)
                choice_shape = binary is not None and not options
            case _DecisionKind.PRODUCT:
                choice_shape = len(options) >= 2 and (
                    answer is None or options == {key.split()[0].casefold() for key in answer.keys.split("/")}
                )
            case _DecisionKind.UNSPECIFIED:
                return _Framing.NEEDS_NUDGE
            case _ as unreachable:
                assert_never(unreachable)
        locators = {locator.casefold() for locator in _LOCATOR.findall(section)}
        if (
            not choice_shape
            or len(locators) < 2
            or (
                _RECOMMENDATION.search(section) is None
                and (answer is None or _RECOMMENDATION.search(answer.text) is None)
            )
            or _STATUS_QUO_STRAWMAN.search(section)
        ):
            return _Framing.NEEDS_NUDGE
        framing = _Framing.FRAMED
    return framing


def stop_reply(message: str) -> StopReply:
    requests_input = "?" in message or bool(_WAITING_STATEMENT_RE.search(message))
    prose = _QUOTED_EXAMPLES.sub("", message)
    match _decision_framing(prose):
        case _Framing.NO_DECISION:
            return StopReply(requests_input, None)
        case _Framing.FRAMED:
            return StopReply(True, None)
        case _Framing.NEEDS_NUDGE:
            return StopReply(True, _FRAMING_NUDGE)
        case _ as unreachable:
            assert_never(unreachable)
