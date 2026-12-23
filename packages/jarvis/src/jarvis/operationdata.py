"""What each operation is, read from `contracts/operations/` (ADR 0068).

There is one file for each tool group. It holds what the model is told of an operation, what its
arguments may be and how it is treated; the code that does the work stays beside the operation
(`Operation.of`). `contracts/README.md` says how a text or a schema is filled in.
"""

import copy
import functools
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

_PLACE = re.compile(r"\{(\*?[a-z_][\w.]*)\}")
_ARGUMENT = re.compile(r"\{([a-z_]+)(?:\|([^{}]*))?\}")
_WHEN, _SAY = "$when", "$say"
_LEFT_OUT: Final = object()
# Fields whose text may be written in pieces, some of them said only under a condition.
_TEXTS: Final = frozenset({"description", "first_note"})
_SETS: Final = frozenset({"hashed", "verbatim", "clamped"})
# What a definition says besides the fields of an `Operation`.
_NOT_FIELDS: Final = frozenset({"summary", "web", "prepares"})


def _holds(when: str | list[str], given: Mapping[str, Any]) -> bool:
    flags = [when] if isinstance(when, str) else when
    return all(not given[flag[1:]] if flag.startswith("!") else bool(given[flag]) for flag in flags)


def _text(text: str, given: Mapping[str, Any]) -> Any:  # ruff: ignore[any-type] - a place alone gives its own value
    if (alone := _PLACE.fullmatch(text)) is not None:
        return given[alone[1]]
    return _PLACE.sub(lambda place: str(given[place[1]]), text)


def _list(items: list[Any], given: Mapping[str, Any]) -> list[Any]:
    made: list[Any] = []
    for item in items:
        if isinstance(item, str) and item.startswith("{*") and item.endswith("}"):
            made.extend(given[item[2:-1]])
        elif (value := _filled(item, given)) is not _LEFT_OUT:
            made.append(value)
    return made


def _filled(value: Any, given: Mapping[str, Any]) -> Any:  # ruff: ignore[any-type] - any JSON
    if isinstance(value, str):
        return _text(value, given)
    if isinstance(value, list):
        return _list(value, given)
    if not isinstance(value, dict):
        return value
    if _WHEN in value and not _holds(value[_WHEN], given):
        return _LEFT_OUT
    if _SAY in value:
        return _filled(value[_SAY], given)
    made: dict[str, Any] = {}
    for key, inner in value.items():
        if key == _WHEN:
            continue
        if (said := _filled(inner, given)) is not _LEFT_OUT:
            made[key] = "".join(said) if key in _TEXTS and isinstance(said, list) else said
    return made


def _elsewhere(path: str) -> Any:  # ruff: ignore[any-type] - any JSON
    """Return a value of another contract by its path (`schedule.repeats`)."""
    name, *rest = path.split(".")
    value: Any = contract.named(name)
    for step in rest:
        value = value[step]
    return value


def _open_places(value: object) -> set[str]:
    """Return the names a definition still needs: its places and the flags of its conditions."""
    if isinstance(value, str):
        return {name.removeprefix("*") for name in _PLACE.findall(value)}
    if isinstance(value, list):
        return set().union(*map(_open_places, value))
    if not isinstance(value, dict):
        return set()
    found = set().union(*(_open_places(inner) for key, inner in value.items() if key != _WHEN))
    when = value.get(_WHEN, [])
    return found | {flag.removeprefix("!") for flag in ([when] if isinstance(when, str) else when)}


def _resolved(value: Any) -> Any:  # ruff: ignore[any-type] - any JSON
    """Return `value` with what it takes from other contracts written in."""
    if isinstance(value, str):
        if (alone := _PLACE.fullmatch(value)) is not None and "." in alone[1]:
            found = _elsewhere(alone[1])
            return list(found) if isinstance(found, dict) else copy.copy(found)
        return _PLACE.sub(
            lambda place: str(_elsewhere(place[1])) if "." in place[1] else place[0], value
        )
    if isinstance(value, list):
        made: list[Any] = []
        for item in value:
            if isinstance(item, str) and item.startswith("{*") and "." in item:
                made.extend(_elsewhere(item[2:-1]))
            else:
                made.append(_resolved(item))
        return made
    if isinstance(value, dict):
        return {key: _resolved(inner) for key, inner in value.items()}
    return value


def _said(args: Mapping[str, Any], pattern: str) -> str:
    return _ARGUMENT.sub(lambda place: str(args.get(place[1], place[2] or "")), pattern)


@dataclass(frozen=True, slots=True)
class Definition:
    """One operation as its file has it: `needs` are the names it must be given."""

    fields: dict[str, Any]
    web: dict[str, Any]
    needs: frozenset[str]
    summary: Callable[[Mapping[str, Any]], str] | None = None
    made: dict[str, Any] = field(default_factory=dict[str, Any])

    def filled(self, given: Mapping[str, Any]) -> dict[str, Any]:
        """Return the fields of `Operation` with `given` in their places.

        Raises:
            ValueError: `given` lacks a name the definition needs, or has one it does not know.
        """
        if given.keys() != self.needs:
            msg = f"it needs {sorted(self.needs)}, and was given {sorted(given)}"
            raise ValueError(msg)
        return self._kept(given) if self.needs else dict(self.made)

    def _kept(self, given: Mapping[str, Any]) -> dict[str, Any]:
        made = _filled(self.fields, given)
        for name, value in made.items():
            if name in _SETS:
                made[name] = frozenset(value)
            elif name == "targets":
                made[name] = tuple(value)
        if self.summary is not None:
            made["spoken_summary"] = self.summary
        return made


def _defined(raw: dict[str, Any]) -> Definition:
    fields = {key: value for key, value in raw.items() if key not in _NOT_FIELDS}
    fields = _resolved(fields)
    pattern = raw.get("summary")
    summary = None if pattern is None else functools.partial(_said, pattern=pattern)
    needs = frozenset(_open_places(fields))
    said = Definition(fields, _resolved(raw.get("web", {})), needs, summary)
    if not needs:
        said.made.update(said._kept({}))  # ruff: ignore[private-member-access] - its own module
    return said


INDEX: Final[dict[str, Any]] = contract.operations("index")
# Every group's file, in the order the groups are declared.
GROUPS: Final[dict[str, dict[str, Any]]] = {
    name: contract.operations(name) for name in INDEX["groups"]
}
_RAW: Final[dict[str, dict[str, Any]]] = {
    name: raw for group in GROUPS.values() for name, raw in group["operations"].items()
}
NAMES: Final = tuple(_RAW)


@functools.cache
def definition(name: str) -> Definition:
    """Return what `contracts/operations/` says of the operation `name`.

    Raises:
        ValueError: no file defines it.
    """
    if name not in _RAW:
        msg = f"contracts/operations/ defines no operation {name!r}"
        raise ValueError(msg)
    return _defined(_RAW[name])


def limit(name: str, argument: str, rule: str) -> Any:  # ruff: ignore[any-type] - a number or a list
    """Return a rule of an argument (`maxLength`, `enum`), for the code that keeps to it too."""
    return definition(name).fields["parameters"]["properties"][argument][rule]


def for_web(name: str) -> dict[str, Any]:
    """Return what Jarvis Web says of an operation in other words, {} for none.

    `description` stands for its own, `arguments` for those of single arguments, and with `brief`
    the other arguments have none.
    """
    return definition(name).web if name in _RAW else {}
