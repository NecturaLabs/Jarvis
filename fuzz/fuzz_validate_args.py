"""Atheris harness for `jarvis.operations.validate_args`, the gate every tool call passes.

Usage: uv run python fuzz/fuzz_validate_args.py [-max_total_time=SECONDS] [libFuzzer options]

The fuzzer's bytes describe the JSON arguments of a call to an operation that takes every kind of
argument. Whatever the JSON holds, the only way out is an `ArgumentError`, and arguments that pass
pass again unchanged. A failure is printed with the input that caused it.
"""

import sys
from typing import TYPE_CHECKING

import atheris

with atheris.instrument_imports(include=["jarvis"]):
    from jarvis.operations import ArgumentError, Operation, Result, validate_args

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

ITEM = {
    "type": "object",
    "properties": {"name": {"type": "string", "minLength": 1}, "count": {"type": "integer"}},
    "required": ["name"],
}
OPERATION = Operation(
    "fuzzed",
    "an operation that takes every kind of argument",
    {
        "type": "object",
        "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 12},
            "kind": {"type": "string", "enum": ["track", "album"]},
            "percent": {"type": "integer", "minimum": 0, "maximum": 100},
            "on": {"type": "boolean"},
            "tags": {"type": "array", "items": {"type": "string", "maxLength": 5}, "maxItems": 3},
            "items": {"type": "array", "items": ITEM, "maxItems": 2},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
        },
        "required": ["query"],
    },
    lambda _args: Result("ok"),
    verbatim=frozenset({"query"}),
)
NAMES = (*OPERATION.parameters["properties"], "name", "count", "extra")
# What a model writes that a schema must still refuse, beside the plain values.
ODD = (float("nan"), float("inf"), -float("inf"), 1e308, 2.5, 2**31, 2**63, "\ud800", "ab\udc00")
DEPTH = 3


def choose[T](provider: atheris.FuzzedDataProvider, options: Sequence[T]) -> T:
    """Return one of `options`, as the fuzzer's bytes say."""
    return options[provider.ConsumeIntInRange(0, len(options) - 1)]


def words(provider: atheris.FuzzedDataProvider, most: int) -> str:
    """Return up to `most` characters of text, without lone surrogates."""
    return provider.ConsumeUnicodeNoSurrogates(provider.ConsumeIntInRange(0, most))


def leaf(provider: atheris.FuzzedDataProvider) -> object:
    """Return a JSON value that holds no other: null, a boolean, a number or text."""
    builders: tuple[Callable[[], object], ...] = (
        lambda: None,
        provider.ConsumeBool,
        lambda: provider.ConsumeIntInRange(-5, 120),
        lambda: choose(provider, ODD),
        lambda: words(provider, 15),
        lambda: f"  {words(provider, 6)} ",
    )
    return choose(provider, builders)()


def members(provider: atheris.FuzzedDataProvider, depth: int, most: int) -> dict[str, object]:
    """Return an object of up to `most` keys, mostly the names the operation takes."""
    return {
        choose(provider, NAMES): json_value(provider, depth)
        for _ in range(provider.ConsumeIntInRange(0, most))
    }


def json_value(provider: atheris.FuzzedDataProvider, depth: int = DEPTH) -> object:
    """Return a JSON value the fuzzer's bytes describe, with at most `depth` levels inside it."""
    if depth == 0 or provider.ConsumeBool():
        return leaf(provider)
    if provider.ConsumeBool():
        return [json_value(provider, depth - 1) for _ in range(provider.ConsumeIntInRange(0, 3))]
    return members(provider, depth - 1, 3)


def test_one_input(data: bytes) -> None:
    """Validate arguments the fuzzer's bytes describe, as the keys of an object or as any JSON.

    Raises:
        AssertionError: arguments that passed did not pass again unchanged.
    """
    provider = atheris.FuzzedDataProvider(data)
    args = json_value(provider) if provider.ConsumeBool() else members(provider, DEPTH, 5)
    try:
        cleaned = validate_args(OPERATION, args)
    except ArgumentError:
        return
    if validate_args(OPERATION, cleaned) != cleaned:
        msg = f"{args!r} passed as {cleaned!r}, which changed when checked again"
        raise AssertionError(msg)


def main() -> None:
    """Run the fuzzer with the command line's libFuzzer options."""
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
