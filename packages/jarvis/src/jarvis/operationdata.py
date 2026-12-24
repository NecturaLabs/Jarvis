"""What each operation is, read from `contracts/operations/` (ADR 0068).

There is one file for each tool group. It holds what the model is told of an operation, what its
arguments may be and how it is treated; the code that does the work stays beside the operation
(`Operation.of`). `contracts/README.md` says how a text or a schema is filled in.
"""

import copy
import functools
import operator
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping

_PLACE = re.compile(r"\{(\*?[a-z_][\w.]*)\}")
_ARGUMENT = re.compile(r"\{([a-z_]+)(?:\|([^{}]*))?\}")
_WHEN, _SAY = "$when", "$say"
_LEFT_OUT: Final = object()
# Fields whose text may be written in pieces, some of them said only under a condition.
_TEXTS: Final = frozenset({"description", "first_note"})
_SETS: Final[dict[str, Callable[[list[str]], Collection[str]]]] = {
    "hashed": frozenset,
    "verbatim": frozenset,
    "clamped": frozenset,
    "targets": tuple,
}
# What a definition says besides the fields of an `Operation`.
_NOT_FIELDS: Final = frozenset({"summary", "web", "prepares", "offered", "runs_cut"})


type _Fill = Callable[[Mapping[str, Any]], Any]


@dataclass(frozen=True, slots=True)
class Open:
    """A part of a definition that still needs names: `fill` makes it, given them."""

    fill: _Fill
    needs: frozenset[str]


def _elsewhere(path: str) -> Any:  # ruff: ignore[any-type] - any JSON
    """Return what another contract has at a path (`schedule.repeats`): of an object, its names."""
    name, *rest = path.split(".")
    value: Any = contract.named(name)
    for step in rest:
        value = value[step]
    return list(value) if isinstance(value, dict) else copy.copy(value)


def _read_text(text: str) -> Any:  # ruff: ignore[any-type] - a place alone gives its own value
    if "{" not in text:
        return text
    if (alone := _PLACE.fullmatch(text)) is not None:
        name = alone[1]
        if "." not in name:
            return Open(operator.itemgetter(name), frozenset({name}))
        return _elsewhere(name)
    text = _PLACE.sub(
        lambda place: str(_elsewhere(place[1])) if "." in place[1] else place[0], text
    )
    if not (names := frozenset(_PLACE.findall(text))):
        return text
    return Open(lambda given: _PLACE.sub(lambda place: str(given[place[1]]), text), names)


def _needs(parts: Iterable[Any]) -> frozenset[str]:
    return frozenset().union(*(part.needs for part in parts if isinstance(part, Open)))


def _made(part: Any, given: Mapping[str, Any]) -> Any:  # ruff: ignore[any-type] - any JSON
    return part.fill(given) if isinstance(part, Open) else part


def _read_list(items: list[Any]) -> Any:  # ruff: ignore[any-type] - a list, or one still open
    parts: list[tuple[bool, Any]] = []  # whether the part is a list to put into this one
    for item in items:
        if isinstance(item, str) and item.startswith("{*") and item.endswith("}"):
            parts.append((True, _read_text("{" + item[2:])))
        else:
            parts.append((False, parts_of(item)))

    def fill(given: Mapping[str, Any]) -> list[Any]:
        made: list[Any] = []
        for spread, part in parts:
            value = _made(part, given)
            if spread:
                made.extend(value)
            elif value is not _LEFT_OUT:
                made.append(value)
        return made

    needs = _needs(part for _, part in parts)
    return Open(fill, needs) if needs else fill({})


def _read_object(raw: dict[str, Any]) -> Any:  # ruff: ignore[any-type] - an object, or one still open
    if _SAY in raw:
        inner = parts_of(raw[_SAY])
    else:
        inner = _read_fields({key: value for key, value in raw.items() if key != _WHEN})
    if _WHEN not in raw:
        return inner
    flags = [raw[_WHEN]] if isinstance(raw[_WHEN], str) else raw[_WHEN]
    wanted = [(flag.removeprefix("!"), not flag.startswith("!")) for flag in flags]

    def fill(given: Mapping[str, Any]) -> Any:  # ruff: ignore[any-type] - any JSON
        holds = all(bool(given[name]) is wants for name, wants in wanted)
        return _made(inner, given) if holds else _LEFT_OUT

    return Open(fill, _needs([inner]) | {name for name, _ in wanted})


def _joined(value: Any) -> Any:  # ruff: ignore[any-type] - a text, or one still open
    if isinstance(value, Open):
        return Open(lambda given: _joined(value.fill(given)), value.needs)
    return "".join(value) if isinstance(value, list) else value


def _read_fields(raw: dict[str, Any]) -> Any:  # ruff: ignore[any-type] - an object, or one still open
    known: dict[str, Any] = {}
    for key, value in raw.items():
        part = parts_of(value)
        known[key] = _joined(part) if key in _TEXTS else part
    needs = _needs(known.values())
    if not needs:
        return known

    def fill(given: Mapping[str, Any]) -> dict[str, Any]:
        made = {key: _made(part, given) for key, part in known.items()}
        return {key: value for key, value in made.items() if value is not _LEFT_OUT}

    return Open(fill, needs)


def parts_of(value: Any) -> Any:  # ruff: ignore[any-type] - any JSON, or a part still open
    """Return `value` with what other contracts hold in its places, ready for the open ones."""
    if isinstance(value, str):
        return _read_text(value)
    if isinstance(value, list):
        return _read_list(value)
    return _read_object(value) if isinstance(value, dict) else value


def _said(args: Mapping[str, Any], pattern: str) -> str:
    return _ARGUMENT.sub(lambda place: str(args.get(place[1], place[2] or "")), pattern)


@dataclass(frozen=True, slots=True)
class Definition:
    """One operation as its file has it: `needs` are the names it must be given."""

    raw: dict[str, Any]
    read: Any  # its fields, or what makes them
    needs: frozenset[str]
    web: dict[str, Any]
    summary: Callable[[Mapping[str, Any]], str] | None = None

    @property
    def fields(self) -> dict[str, Any]:
        """Its fields, each filled in as far as other contracts can: an open one is as written."""
        known = {key: parts_of(value) for key, value in self.raw.items() if key not in _NOT_FIELDS}
        return {key: self.raw[key] if isinstance(v, Open) else v for key, v in known.items()}

    def filled(self, given: Mapping[str, Any]) -> dict[str, Any]:
        """Return the fields of `Operation` with `given` in their places.

        Raises:
            ValueError: `given` lacks a name the definition needs, or has one it does not know.
        """
        if given.keys() != self.needs:
            msg = f"it needs {sorted(self.needs)}, and was given {sorted(given)}"
            raise ValueError(msg)
        made = dict(_made(self.read, given))
        for name in made.keys() & _SETS.keys():
            made[name] = _SETS[name](made[name])
        if self.summary is not None:
            made["spoken_summary"] = self.summary
        return made


INDEX: Final[dict[str, Any]] = contract.operations("index")
# Every group's file, in the order the groups are declared.
GROUPS: Final[dict[str, dict[str, Any]]] = {
    name: contract.operations(name) for name in INDEX["groups"]
}
DEFINED: Final[dict[str, dict[str, Any]]] = {
    name: raw for group in GROUPS.values() for name, raw in group["operations"].items()
}
NAMES: Final = tuple(DEFINED)


@functools.cache
def definition(name: str) -> Definition:
    """Return what `contracts/operations/` says of the operation `name`.

    Raises:
        ValueError: no file defines it.
    """
    if name not in DEFINED:
        msg = f"contracts/operations/ defines no operation {name!r}"
        raise ValueError(msg)
    raw = DEFINED[name]
    read = _read_fields({key: value for key, value in raw.items() if key not in _NOT_FIELDS})
    pattern = raw.get("summary")
    summary = None if pattern is None else functools.partial(_said, pattern=pattern)
    return Definition(raw, read, _needs([read]), parts_of(raw.get("web", {})), summary)


# What the agent itself asks of a look-up, beside the operation's own arguments.
AGENT_ARGUMENTS: Final[dict[str, dict[str, Any]]] = parts_of(INDEX["agent_arguments"])


def limit(name: str, argument: str, rule: str) -> Any:  # ruff: ignore[any-type] - a number or a list
    """Return a rule of an argument (`maxLength`, `enum`), for the code that keeps to it too."""
    return parts_of(DEFINED[name]["parameters"]["properties"][argument][rule])


def for_web(name: str) -> dict[str, Any]:
    """Return what Jarvis Web says of an operation in other words, {} for none.

    `description` stands for its own and `more` goes behind it. `properties` change the schema's,
    where null takes one away, `arguments` are other descriptions of single ones, and with `brief`
    the rest have none.
    """
    return definition(name).web if name in DEFINED else {}
