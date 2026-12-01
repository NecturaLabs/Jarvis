"""`validate_args` stands between the model's words and every operation, so it gets hostile input.

The arguments are JSON the model wrote: any shape, numbers that are not integers, text with half a
UTF-16 pair, keys no schema names. Whatever comes in, the only way out is an `ArgumentError`, and
what comes out is what an independent reading of the schema makes of the arguments, the same again
when it is checked a second time.
"""

import math
from typing import Any, cast

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from jarvis.operations import ArgumentError, Operation, Result, validate_args

ITEM = {
    "type": "object",
    "properties": {"name": {"type": "string", "minLength": 1}, "count": {"type": "integer"}},
    "required": ["name"],
}
PROPERTIES: dict[str, dict[str, Any]] = {
    "query": {"type": "string", "minLength": 1, "maxLength": 12},
    "text": {"type": "string"},
    "kind": {"type": "string", "enum": ["track", "album"]},
    "percent": {"type": "integer", "minimum": 0, "maximum": 100},
    "any_number": {"type": "integer"},
    "on": {"type": "boolean"},
    "tags": {"type": "array", "items": {"type": "string", "maxLength": 5}, "maxItems": 3},
    "marks": {"type": "array", "items": {"type": "integer", "minimum": 1}, "minItems": 1},
    "items": {"type": "array", "items": ITEM, "maxItems": 2},
    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
}
REQUIRED = ["query"]


def _op(verbatim: frozenset[str] = frozenset()) -> Operation:
    schema = {"type": "object", "properties": PROPERTIES, "required": REQUIRED}
    return Operation("op", "test", schema, lambda _args: Result("ok"), verbatim=verbatim)


# Every character the model can write: lone surrogates (a JSON "\ud800") and controls included.
CHARACTERS = st.characters(exclude_categories=())
TEXT = st.text(CHARACTERS, max_size=30)
# What a model writes that a schema must still refuse: half a UTF-16 pair, odd numbers.
AWKWARD = st.sampled_from(
    ["\ud800", "ab\udc00", True, False, math.nan, math.inf, -math.inf, 1e308, 2.5, 2**31, 2**63]
)
JSON = st.recursive(
    AWKWARD
    | st.none()
    | st.booleans()
    | st.integers(min_value=-(10**40), max_value=10**40)
    | st.floats()
    | TEXT,
    lambda children: (
        st.lists(children, max_size=3)
        | st.dictionaries(
            st.sampled_from([*PROPERTIES, "name", "count", "extra"]), children, max_size=4
        )
    ),
    max_leaves=8,
)


def _values(spec: dict[str, Any]) -> st.SearchStrategy[object]:
    """Values the schema takes or all but takes, so that enough calls pass to be tested."""
    match spec["type"]:
        case "string" if "enum" in spec:
            return st.sampled_from(spec["enum"]) | st.sampled_from(spec["enum"]).map(" {} ".format)
        case "string":
            words = st.text(
                st.characters(exclude_categories=("Cs",)),
                max_size=min(spec.get("maxLength", 200), 30) + 1,
            )
            return words.filter(str.strip) if spec.get("minLength") else words
        case "integer":
            low, high = spec.get("minimum", -3), spec.get("maximum", 120)
            return st.integers(low - 1, high + 1) | st.integers(low, high).map(float)
        case "boolean":
            return st.booleans()
        case "array":
            return st.lists(_values(spec["items"]), min_size=spec.get("minItems", 0), max_size=3)
        case _:
            return st.fixed_dictionaries(
                {"name": _values(spec["properties"]["name"])},
                optional={"count": _values(spec["properties"]["count"])},
            )


# Arguments the schema takes: the required ones and some of the others.
VALID = st.fixed_dictionaries(
    {key: _values(PROPERTIES[key]) for key in REQUIRED},
    optional={key: _values(spec) for key, spec in PROPERTIES.items() if key not in REQUIRED},
)


@st.composite
def arguments(draw: st.DrawFn) -> dict[str, object]:
    """Return arguments the schema takes, or with one value any JSON or one key a stranger's."""
    args: dict[str, object] = dict(draw(VALID))
    if draw(st.booleans()):
        args[draw(st.sampled_from([*PROPERTIES, "extra"]))] = draw(JSON)
    return args


OPERATIONS = st.sampled_from([_op(), _op(frozenset({"text", "query"}))])


class RefusedError(Exception):
    """The schema does not take this value."""


def _string(spec: dict[str, Any], value: object, *, verbatim: bool) -> str:
    if not isinstance(value, str) or any("\ud800" <= char <= "\udfff" for char in value):
        raise RefusedError
    text = value if verbatim else value.strip()
    least = spec.get("minLength", 0)
    if (least > 0 and not text.strip()) or not least <= len(text) <= spec.get("maxLength", 200):
        raise RefusedError
    if "enum" in spec and text not in spec["enum"]:
        raise RefusedError
    return text


def _integer(spec: dict[str, Any], value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise RefusedError
    if isinstance(value, float) and not (math.isfinite(value) and value.is_integer()):
        raise RefusedError
    if not spec.get("minimum", -(2**31) + 1) <= value <= spec.get("maximum", 2**31 - 1):
        raise RefusedError
    return int(value)


def _list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise RefusedError
    return cast("list[object]", value)


def _dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise RefusedError
    return cast("dict[str, object]", value)


def _array(spec: dict[str, Any], value: object) -> list[object]:
    items = _list(value)
    if not spec.get("minItems", 0) <= len(items) <= spec.get("maxItems", 10):
        raise RefusedError
    return [_expected(spec["items"], item) for item in items]


def _object(spec: dict[str, Any], value: object) -> dict[str, object]:
    members = _dict(value)
    if set(members) - set(spec["properties"]) or set(spec["required"]) - set(members):
        raise RefusedError
    return {key: _expected(spec["properties"][key], item) for key, item in members.items()}


def _expected(spec: dict[str, Any], value: object, *, verbatim: bool = False) -> object:
    """Return what the schema makes of `value` by its rules.

    Raises:
        RefusedError: the schema does not take it.
    """
    match spec["type"]:
        case "string":
            return _string(spec, value, verbatim=verbatim)
        case "integer":
            return _integer(spec, value)
        case "boolean":
            if not isinstance(value, bool):
                raise RefusedError
            return value
        case "array":
            return _array(spec, value)
        case _:
            return _object(spec, value)


def _expected_arguments(args: object, verbatim: frozenset[str]) -> dict[str, object]:
    given = _dict(args)
    if set(given) - set(PROPERTIES) or set(REQUIRED) - set(given):
        raise RefusedError
    cleaned = {
        key: _expected(PROPERTIES[key], value, verbatim=key in verbatim)
        for key, value in given.items()
    }
    defaults = {key: spec["default"] for key, spec in PROPERTIES.items() if "default" in spec}
    return {**defaults, **cleaned}


@settings(max_examples=1500, derandomize=True, database=None, deadline=None)
@given(op=OPERATIONS, args=st.one_of(JSON, arguments()))
def test_arguments_pass_as_the_schema_says_and_only_an_argument_error_comes_out(
    op: Operation, args: object
) -> None:
    before = repr(args)
    try:
        expected = _expected_arguments(args, op.verbatim)
    except RefusedError:
        with pytest.raises(ArgumentError):
            validate_args(op, args)
    else:
        cleaned = validate_args(op, args)
        assert cleaned == expected
        assert validate_args(op, cleaned) == cleaned  # checking what passed changes nothing
    assert repr(args) == before  # the model's arguments are read, not changed


@pytest.mark.parametrize("number", [math.nan, math.inf, -math.inf, 1e308, 2.5, 2**31, -(2**31)])
def test_a_number_that_is_not_a_whole_one_in_range_is_refused(number: float) -> None:
    with pytest.raises(ArgumentError):
        validate_args(_op(), {"query": "x", "any_number": number})
