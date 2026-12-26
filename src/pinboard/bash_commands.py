"""Extract literal Bash command words for the read-only Git and PR reminders."""

import re
import shlex
from dataclasses import dataclass
from enum import Enum
from typing import assert_never

_ESCAPE = r"\\."
_SINGLE_QUOTED = r"'[^']*'"
_DOUBLE_QUOTED_LITERAL = r"""(?:\\.|[^"\\$]|\$(?!\())"""
_SIMPLE_SUBSTITUTION = rf"""\$\((?:{_SINGLE_QUOTED}|"{_DOUBLE_QUOTED_LITERAL}*"|\\.|[^()'"\\$\n]|\$(?!\())*\)"""
_DOUBLE_QUOTED = rf'"(?:{_SIMPLE_SUBSTITUTION}|{_DOUBLE_QUOTED_LITERAL})*"'
_LEXEME = re.compile(
    r"""(?P<space>[ \t]+|\\\n)|(?P<comment>\#[^\n]*)|"""
    r"""(?P<redirect><<<|<<-?|[<>](?:[<>&|])?)|(?P<boundary>\|\||\|&|[;&|\n()])|"""
    rf"""(?P<word>(?:{_SINGLE_QUOTED}|{_DOUBLE_QUOTED}|{_SIMPLE_SUBSTITUTION}|"""
    r"""\\[^\n]|[^\s'"\\$;&|()<>]|\$(?!\())+)""",
    re.DOTALL,
)
_WORD_SUBSTITUTIONS = re.compile(
    rf"(?P<substitution>{_SIMPLE_SUBSTITUTION})|(?P<quoted>{_DOUBLE_QUOTED})|{_SINGLE_QUOTED}|{_ESCAPE}",
    re.DOTALL,
)
_QUOTED_SUBSTITUTIONS = re.compile(rf"(?P<substitution>{_SIMPLE_SUBSTITUTION})|{_ESCAPE}", re.DOTALL)
_ASSIGNMENT = re.compile(r"[a-zA-Z_][a-zA-Z_0-9]*=")
_COMMAND_PREFIXES = frozenset({"{", "}", "!", "if", "then", "elif", "else", "while", "until", "do"})
_PIPE_OPERATORS = frozenset({"|", "|&"})


class SubshellBoundary(Enum):
    ENTER = "enter"
    LEAVE = "leave"


@dataclass(frozen=True, slots=True)
class LiteralWord:
    value: str
    shell_assignment: bool


type LiteralCommand = tuple[LiteralWord, ...] | SubshellBoundary


@dataclass(frozen=True, slots=True)
class _CommandWord:
    word: LiteralWord
    prefix: bool


@dataclass(frozen=True, slots=True)
class _CommandSeparator:
    value: str


@dataclass(frozen=True, slots=True)
class _CommandSubstitution:
    commands: tuple[LiteralCommand, ...]


class _CommandRedirection(Enum):
    OPERATOR = "operator"


type _CommandToken = _CommandWord | _CommandSeparator | _CommandSubstitution | _CommandRedirection


@dataclass(frozen=True, slots=True)
class _BraceGroup:
    first_command: int
    follows_pipe: bool


@dataclass(slots=True)
class _BraceScopes:
    open_groups: list[_BraceGroup]
    finished_group: _BraceGroup | None

    def accept_prefix(self, prefix: str, first_command: int, follows_pipe: bool) -> bool:
        if prefix == "{":
            self.open_groups.append(_BraceGroup(first_command, follows_pipe))
            return False
        if prefix == "}" and self.open_groups:
            self.finished_group = self.open_groups.pop()
        return follows_pipe

    def close_segment(self, commands: list[LiteralCommand], precedes_pipe: bool) -> None:
        # A brace group uses the parent shell unless it is a pipeline stage.
        group = self.finished_group
        if group is not None and (group.follows_pipe or precedes_pipe):
            commands.insert(group.first_command, SubshellBoundary.ENTER)
            commands.append(SubshellBoundary.LEAVE)
        self.finished_group = None


def is_assignment_argument(word: LiteralWord) -> bool:
    """Match the dequoted argument consumed by env."""
    return bool(_ASSIGNMENT.match(word.value))


def _literal_word(raw: str) -> tuple[str, list[_CommandSubstitution]]:
    substitutions: list[_CommandSubstitution] = []

    def replace(match: re.Match[str]) -> str:
        if match.lastgroup == "quoted":
            return _QUOTED_SUBSTITUTIONS.sub(replace, match[0])
        if match.lastgroup == "substitution":
            commands = literal_commands(match[0][2:-1])
            if commands:
                substitutions.append(_CommandSubstitution(commands))
            # Keep a dynamic portion of the outer argument opaque.
            return "$()"
        return match[0]

    (word,) = shlex.split(_WORD_SUBSTITUTIONS.sub(replace, raw))
    return word, substitutions


def _after_here_documents(command: str, offset: int, documents: list[tuple[str, bool]]) -> int | None:
    for delimiter, strip_tabs in documents:
        while offset < len(command):
            line_end = command.find("\n", offset)
            if line_end == -1:
                line_end = len(command)
            line = command[offset:line_end]
            offset = min(line_end + 1, len(command))
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                break
        else:
            return None
    return offset


def _lex_commands(command: str) -> list[_CommandToken]:
    """Scan command tokens while consuming redirect operands and here-document bodies."""
    tokens: list[_CommandToken] = []
    documents: list[tuple[str, bool]] = []
    redirect: str | None = None
    offset = 0
    while offset < len(command):
        match = _LEXEME.match(command, offset)
        if match is None:
            return []
        token = match[0]
        offset = match.end()
        kind = match.lastgroup
        if redirect is not None and kind in {"redirect", "boundary"}:
            return []
        match kind:
            case "redirect":
                redirect = token
                tokens.append(_CommandRedirection.OPERATOR)
            case "word":
                if redirect in {"<<", "<<-"}:
                    (delimiter,) = shlex.split(token)
                    documents.append((delimiter, redirect == "<<-"))
                else:
                    word, substitutions = _literal_word(token)
                    tokens.extend(substitutions)
                    if redirect is None:
                        tokens.append(
                            _CommandWord(LiteralWord(word, bool(_ASSIGNMENT.match(token))), token in _COMMAND_PREFIXES)
                        )
                redirect = None
            case "boundary":
                tokens.append(_CommandSeparator(token))
                if token == "\n" and documents:
                    after = _after_here_documents(command, offset, documents)
                    if after is None:
                        return []
                    offset = after
                    documents.clear()
            case _:
                # Whitespace and comments do not contribute command words.
                continue
    return [] if redirect is not None or documents else tokens


def _append_segment_words(commands: list[LiteralCommand], words: list[LiteralWord], in_pipeline: bool) -> None:
    if not words:
        return
    command_words = tuple(words)
    if in_pipeline:
        commands.extend((SubshellBoundary.ENTER, command_words, SubshellBoundary.LEAVE))
    else:
        commands.append(command_words)
    words.clear()


def literal_commands(command: str) -> tuple[LiteralCommand, ...]:
    """Split literal command positions and expose subshell boundaries for checkout discovery."""
    commands: list[LiteralCommand] = []
    words: list[LiteralWord] = []
    brace_scopes = _BraceScopes([], None)
    subshell_depth = 0
    follows_pipe = False
    segment_occupied = False
    tokens = _lex_commands(command)
    tokens.append(_CommandSeparator("\n"))
    for token in tokens:
        match token:
            case _CommandSubstitution():
                commands.extend((SubshellBoundary.ENTER, *token.commands, SubshellBoundary.LEAVE))
            case _CommandWord():
                if words or not token.prefix:
                    words.append(token.word)
                    segment_occupied = True
                else:
                    follows_pipe = brace_scopes.accept_prefix(token.word.value, len(commands), follows_pipe)
            case _CommandRedirection.OPERATOR:
                segment_occupied = True
            case _CommandSeparator(value=separator):
                if separator == "(" and words:
                    return ()
                precedes_pipe = separator in _PIPE_OPERATORS
                brace_scopes.close_segment(commands, precedes_pipe)
                _append_segment_words(commands, words, follows_pipe or precedes_pipe)
                # A newline only continues a pipe while the next segment is still empty.
                follows_pipe = follows_pipe if not segment_occupied and separator == "\n" else precedes_pipe
                segment_occupied = False
                if separator == "(":
                    commands.append(SubshellBoundary.ENTER)
                    subshell_depth += 1
                elif separator == ")":
                    if subshell_depth == 0:
                        return ()
                    commands.append(SubshellBoundary.LEAVE)
                    subshell_depth -= 1
            case _ as unreachable:
                assert_never(unreachable)
    return () if subshell_depth else tuple(commands)
