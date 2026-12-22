"""Which regular expressions `search_files` refuses, because they could take forever to check.

Python's matcher steps back and tries again, so a few characters can cost it minutes. The Rust copy
is `host-rs/tools-pc/src/pattern.rs`.
"""

from __future__ import annotations

import re
import string
from dataclasses import dataclass, field
from typing import Final

from jarvis import contract

# Open-ended repeats (`*`, `+`) in one expression, and the `m` of `{n,m}` that costs as much as one.
MAX_OPEN_REPEATS: Final[int] = contract.FILES["limits"]["open_repeats"]
_WIDE_REPEAT: Final[int] = contract.FILES["limits"]["wide_repeat"]
_WORDS: Final[dict[str, str]] = contract.FILES["searched"]
# `(?x)`, `(?i-s:`: the flags turned on, those turned off, and `:` when a group follows.
_FLAGS = re.compile(r"\(\?([aiLmsux]*)(?:-([imsx]+))?([:)])")
_REPEAT_COUNT = re.compile(r"\{(\d*)(,?)(\d*)\}")


@dataclass(slots=True)
class _Group:
    """A group of a regular expression as `why_costly` reads it."""

    alts: list[str] = field(default_factory=list[str])  # each alternative's first character
    open_repeat: bool = False  # holds a repeat that is open-ended or large
    starting: bool = True  # the next thing read is the start of an alternative
    spaced: bool = False  # spaces and comments say nothing in it (`(?x)`)


def _note(group: _Group, token: str) -> None:
    """Record the first thing of an alternative: a plain character, or "*" for anything else."""
    if group.starting:
        group.alts.append(token)
        group.starting = False


def _repeat(pattern: str, at: int) -> tuple[int, bool] | None:
    """Return the length of the repeat that starts at `at` and whether it is open-ended or large."""
    char = pattern[at]
    wide, length = char in "*+", 1
    if char == "{":
        found = _REPEAT_COUNT.match(pattern, at)
        if found is None or found.group() == "{}":
            return None
        low, comma, high = found.groups()
        wide = (bool(comma) and (not high or int(high) > _WIDE_REPEAT)) or (
            not comma and int(low) > _WIDE_REPEAT
        )
        length = found.end() - at
    elif char != "?" and not wide:
        return None
    if pattern[at + length : at + length + 1] in {"?", "+"}:  # lazy or possessive
        length += 1
    return length, wide


def _class_end(pattern: str, at: int) -> int:
    """Return where the character class that starts at `at` ends."""
    end = at + 1
    if pattern[end : end + 1] == "^":
        end += 1
    if pattern[end : end + 1] == "]":
        end += 1
    while end < len(pattern) and pattern[end] != "]":
        end += 2 if pattern[end] == "\\" else 1
    return end + 1


def _past(pattern: str, at: int, end: str) -> int:
    """Return the place after the next `end`. One behind a backslash ends nothing, as in `re`."""
    while at < len(pattern) and pattern[at] != end:
        at += 2 if pattern[at] == "\\" else 1
    return min(at + 1, len(pattern))


def _said_nothing(pattern: str, at: int, *, spaced: bool) -> int:
    """Return where a space or comment at `at` ends, or `at` when something else is there."""
    if pattern.startswith("(?#", at):
        return _past(pattern, at, ")")
    if spaced and pattern[at] == "#":
        return _past(pattern, at, "\n")
    return at + 1 if spaced and pattern[at] in string.whitespace else at


def _group_start(pattern: str, at: int) -> tuple[int, bool]:
    """Return where the `(` at `at` ends and whether it opens a group (a flag does not)."""
    if not pattern.startswith("(?", at):
        return at + 1, True
    kind, after = pattern[at + 2 : at + 3], pattern[at + 3 : at + 4]
    if kind in {":", "=", "!", ">"}:
        return at + 3, True
    if kind == "<" and after in {"=", "!"}:
        return at + 4, True
    if kind == "<" or (kind == "P" and after == "<"):
        return pattern.index(">", at) + 1, True
    flags = _FLAGS.match(pattern, at)
    if flags is not None:
        return flags.end(), flags.group(3) == ":"
    # A conditional, `(?(1)yes|no)`, is a group whose condition ends here; a named back-reference is
    # no group.
    return pattern.index(")", at) + 1, kind == "("


def _open(groups: list[_Group], pattern: str, at: int) -> int:
    """Open the group whose `(` is at `at`, or take its flags on, and return where it goes on."""
    outer = groups[-1]
    _note(outer, "*")
    spaced = outer.spaced
    flags = _FLAGS.match(pattern, at)
    if flags is not None:
        spaced = "x" in flags.group(1) or (spaced and "x" not in (flags.group(2) or ""))
    at, opens = _group_start(pattern, at)
    if opens:
        groups.append(_Group(spaced=spaced))
    else:
        outer.spaced = spaced
    return at


def _close(groups: list[_Group]) -> _Group | None:
    """Close the innermost group and return it, or None for a `)` that closes none."""
    if len(groups) == 1:
        return None
    done = groups.pop()
    _note(done, "*")
    groups[-1].open_repeat = groups[-1].open_repeat or done.open_repeat
    return done


def why_costly(pattern: str) -> str:
    """Return why a regular expression is refused as too costly to run, or "" when it is fine.

    Python's matcher backtracks, so a repeat inside a repeat (`(a+)+`), alternatives that start
    alike inside a repeat (`(a|aa)*`), or several open-ended repeats on one line can take
    longer than any search may. These are refused; a plain-text search has none of them.
    The pattern has compiled already, so its brackets match.
    """
    groups = [_Group()]
    closed: _Group | None = None  # the group just closed: a repeat after it applies to it
    open_ended, at = 0, 0
    while at < len(pattern):
        end = _said_nothing(pattern, at, spaced=groups[-1].spaced)
        if end > at:  # what stands before it may still be repeated
            at = end
            continue
        char = pattern[at]
        found = _repeat(pattern, at) if char in "*+?{" else None
        if found is not None:
            length, wide = found
            if wide:
                open_ended += 1
                if closed is not None and (closed.open_repeat or _overlapping(closed)):
                    return _WORDS["nested"]
                groups[-1].open_repeat = True
            closed, at = None, at + length
        elif char == "|":
            _note(groups[-1], "*")
            groups[-1].starting, closed, at = True, None, at + 1
        elif char == ")":
            closed, at = _close(groups), at + 1
        elif char == "(":
            closed, at = None, _open(groups, pattern, at)
        else:
            _note(groups[-1], char if char not in ".^$[\\" else "*")
            closed = None
            at = _class_end(pattern, at) if char == "[" else at + (2 if char == "\\" else 1)
    if open_ended > MAX_OPEN_REPEATS:
        return _WORDS["repeats"].format(most=MAX_OPEN_REPEATS)
    return ""


def _overlapping(group: _Group) -> bool:
    """Return whether two alternatives of a group can start alike (an empty one always can)."""
    starts = [alt.casefold() for alt in group.alts]
    return len(starts) > 1 and (len(set(starts)) < len(starts) or "*" in starts)
