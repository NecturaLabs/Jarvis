"""Argument validation and the operation registry: what a model's tool call must pass first."""

from dataclasses import replace
from typing import Any

import pytest

from jarvis.operations import (
    MAX_KNOWN_NUMBERS,
    MAX_NUMBER_CHARS,
    MAX_ONCE,
    ArgumentError,
    Operation,
    OperationError,
    Registry,
    Result,
    current_request,
    request_scope,
    validate_args,
)
from jarvis.policy import Origin
from jarvis.shortcuts import Shortcut


def _op(properties: dict[str, Any], required: list[str]) -> Operation:
    return Operation(
        "op",
        "test",
        {"type": "object", "properties": properties, "required": required},
        lambda _args: Result("ok"),
    )


PLAY = _op(
    {
        "query": {"type": "string", "minLength": 1, "maxLength": 10},
        "kind": {"type": "string", "enum": ["track", "album"]},
        "percent": {"type": "integer", "minimum": 0, "maximum": 100},
        "on": {"type": "boolean"},
    },
    ["query"],
)


@pytest.mark.parametrize("verbatim", [False, True])
def test_a_lone_surrogate_in_an_argument_is_an_argument_error(*, verbatim: bool) -> None:
    # CX-14: JSON may escape half a UTF-16 pair ("\\ud800"); such text cannot be written or sent.
    op = replace(PLAY, verbatim=frozenset({"query"}) if verbatim else frozenset())

    with pytest.raises(ArgumentError, match="query"):
        validate_args(op, {"query": "ab\ud800c"})


def test_a_lone_surrogate_in_an_array_item_is_an_argument_error() -> None:
    op = _op({"items": {"type": "array", "items": {"type": "string"}, "maxItems": 5}}, ["items"])

    with pytest.raises(ArgumentError, match="broken character"):
        validate_args(op, {"items": ["ok", "a\ud800"]})


def test_valid_arguments_are_cleaned() -> None:
    args = {"query": "  low tide ", "kind": "track", "percent": 40.0, "on": True}
    assert validate_args(PLAY, args) == {
        "query": "low tide",
        "kind": "track",
        "percent": 40,
        "on": True,
    }


@pytest.mark.parametrize(
    "args",
    [
        [],
        "query",
        {},
        {"query": "a", "extra": 1},
        {"query": 3},
        {"query": "   "},
        {"query": "x" * 11},
        {"query": "a", "kind": "song"},
        {"query": "a", "percent": 101},
        {"query": "a", "percent": -1},
        {"query": "a", "percent": 4.5},
        {"query": "a", "percent": True},
        {"query": "a", "percent": "40"},
        {"query": "a", "on": "yes"},
    ],
)
def test_invalid_arguments_are_rejected(args: object) -> None:
    with pytest.raises(ArgumentError):
        validate_args(PLAY, args)


@pytest.mark.parametrize("percent", [0, 100, 0.0, 100.0])
def test_the_ends_of_a_range_are_accepted(percent: float) -> None:
    assert validate_args(PLAY, {"query": "a", "percent": percent})["percent"] == int(percent)


@pytest.mark.parametrize(
    "percent",
    [float("nan"), float("inf"), float("-inf"), 1e300, 10**5000, -(10**5000)],
    ids=["nan", "inf", "-inf", "1e300", "5000 digits", "-5000 digits"],
)
def test_numbers_no_integer_can_hold_are_rejected(percent: float) -> None:
    with pytest.raises(ArgumentError):
        validate_args(PLAY, {"query": "a", "percent": percent})


@pytest.mark.parametrize(
    "number", [float("inf"), 1e300, 10**5000, 2**31], ids=["inf", "1e300", "5000 digits", "2**31"]
)
def test_an_integer_without_a_stated_range_still_has_one(number: float) -> None:
    op = _op({"position": {"type": "integer"}}, [])

    with pytest.raises(ArgumentError):
        validate_args(op, {"position": number})

    assert validate_args(op, {"position": 2**31 - 1}) == {"position": 2**31 - 1}


def test_a_string_without_a_stated_length_is_capped() -> None:
    op = _op({"note": {"type": "string"}}, [])

    assert validate_args(op, {"note": "x" * 200}) == {"note": "x" * 200}
    with pytest.raises(ArgumentError):
        validate_args(op, {"note": "x" * 201})


def test_an_omitted_argument_takes_the_schema_default() -> None:
    op = _op(
        {
            "query": {"type": "string", "minLength": 1},
            "count": {"type": "integer", "minimum": 1, "maximum": 20, "default": 1},
            "random_order": {"type": "boolean", "default": False},
        },
        ["query"],
    )

    assert validate_args(op, {"query": "a"}) == validate_args(
        op, {"query": "a", "count": 1, "random_order": False}
    )
    assert validate_args(op, {"query": "a", "count": 3})["count"] == 3


def test_a_string_must_match_its_pattern() -> None:
    op = _op({"pitch": {"type": "string", "pattern": "^(?:rest|[A-G][#b]?[0-8])$"}}, [])

    assert validate_args(op, {"pitch": "F#4"}) == {"pitch": "F#4"}
    assert validate_args(op, {"pitch": " rest "}) == {"pitch": "rest"}
    for bad in ("H4", "C", "4", "rest now"):
        with pytest.raises(ArgumentError, match="pitch"):
            validate_args(op, {"pitch": bad})


def test_a_pattern_must_match_the_whole_value_even_when_written_without_anchors() -> None:
    op = _op({"pitch": {"type": "string", "pattern": "[A-G][0-8]"}}, [])

    assert validate_args(op, {"pitch": "C4"}) == {"pitch": "C4"}
    for partial in ("C4 and more", "xC4", "C44"):
        with pytest.raises(ArgumentError, match="pitch"):
            validate_args(op, {"pitch": partial})


def test_a_number_is_checked_against_its_bounds() -> None:
    op = _op({"beats": {"type": "number", "minimum": 0.125, "maximum": 8}}, ["beats"])

    assert validate_args(op, {"beats": 0.5}) == {"beats": 0.5}
    assert validate_args(op, {"beats": 2}) == {"beats": 2.0}
    for bad in (0.1, 8.5, "1", True, None, float("nan"), float("inf"), 10**5000):
        with pytest.raises(ArgumentError, match="beats"):
            validate_args(op, {"beats": bad})


def test_a_number_without_a_stated_range_still_has_one() -> None:
    op = _op({"level": {"type": "number"}}, [])

    assert validate_args(op, {"level": 1.5}) == {"level": 1.5}
    with pytest.raises(ArgumentError):
        validate_args(op, {"level": 1e300})


def test_unsupported_schema_type_is_rejected() -> None:
    op = _op({"items": {"type": "array"}}, [])
    with pytest.raises(ArgumentError):
        validate_args(op, {"items": []})


def test_registry_offers_only_its_operations() -> None:
    registry = Registry([PLAY])
    assert registry.get("op") is PLAY
    assert registry.get("other") is None
    assert [t["function"]["name"] for t in registry.tool_schemas()] == ["op"]


def test_an_operation_error_is_trusted_status_unless_it_says_otherwise() -> None:
    assert OperationError("no device").origin is Origin.TOOL_STATUS
    assert OperationError("Spotify said: x", origin=Origin.SPOTIFY).origin is Origin.SPOTIFY
    assert str(OperationError("no device")) == "no device"


def test_a_result_has_no_spoken_sentence_unless_given_one() -> None:
    assert not Result("status: paused").spoken
    assert Result("status: paused", spoken="Paused.").spoken == "Paused."


def test_registry_lists_each_operation_shortcut_with_its_name() -> None:
    pause = Shortcut("pause")
    louder = Shortcut("volume up", lambda _groups: {"delta": 10})
    registry = Registry(
        [
            Operation(
                "pause", "p", {"type": "object"}, lambda _a: Result("ok"), shortcuts=(pause,)
            ),
            Operation(
                "volume", "v", {"type": "object"}, lambda _a: Result("ok"), shortcuts=(louder,)
            ),
            PLAY,
        ]
    )

    assert registry.shortcuts() == [("pause", pause), ("volume", louder)]


def test_an_operation_has_no_prepare_step_unless_given_one() -> None:
    assert PLAY.prepare is None


def test_a_string_shorter_than_its_min_length_is_refused() -> None:
    op = _op({"code": {"type": "string", "minLength": 4}}, ["code"])

    with pytest.raises(ArgumentError, match="at least 4"):
        validate_args(op, {"code": " abc "})
    assert validate_args(op, {"code": "abcd"}) == {"code": "abcd"}


def test_there_is_no_current_request_outside_one() -> None:
    assert current_request() is None


def test_each_request_is_its_own_and_ends_with_its_scope() -> None:
    with request_scope(foreign=False) as first:
        assert current_request() is first
        assert not first.foreign
    with request_scope(foreign=True) as second:
        assert current_request() is second
        assert second.foreign
    assert first is not second
    assert first != second
    assert current_request() is None


def test_a_request_scope_ends_even_when_the_request_fails() -> None:
    with pytest.raises(RuntimeError), request_scope(foreign=False):
        raise RuntimeError
    assert current_request() is None


ROWS = _op(
    {
        "rows": {
            "type": "array",
            "maxItems": 3,
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "minLength": 1, "maxLength": 5},
                    "state": {"type": "string", "enum": ["a", "b"]},
                },
                "required": ["name", "state"],
            },
        }
    },
    ["rows"],
)


def test_an_array_of_objects_is_checked_item_by_item() -> None:
    good = {"rows": [{"name": " one ", "state": "a"}, {"name": "two", "state": "b"}]}

    assert validate_args(ROWS, good) == {
        "rows": [{"name": "one", "state": "a"}, {"name": "two", "state": "b"}]
    }
    for bad in (
        {"rows": ["one"]},  # not an object
        {"rows": [{"name": "one"}]},  # a missing key
        {"rows": [{"name": "one", "state": "c"}]},  # outside the enum
        {"rows": [{"name": "toolong", "state": "a"}]},  # too long
        {"rows": [{"name": "one", "state": "a", "extra": 1}]},  # an unknown key
        {"rows": [{"name": "x", "state": "a"}] * 4},  # too many
    ):
        with pytest.raises(ArgumentError):
            validate_args(ROWS, bad)


def test_an_item_that_fails_is_named_by_its_place_in_the_list() -> None:
    with pytest.raises(ArgumentError, match=r"rows\[2\]\.state must be one of"):
        validate_args(
            ROWS, {"rows": [{"name": "one", "state": "a"}, {"name": "two", "state": "c"}]}
        )


def test_time_a_call_waited_for_the_owner_is_taken_once() -> None:
    with request_scope(foreign=False) as request:
        request.waited(30.0)
        request.waited(12.5)
        request.waited(-4.0)  # never takes time away

        assert request.take_waited() == pytest.approx(42.5)
        assert request.take_waited() == pytest.approx(0.0)


def test_a_request_begun_by_jarvis_going_on_alone_is_not_the_owners_own() -> None:
    wanted = {"": True, "answer": True, "timed_out": False, "closed": False}
    for noted, expected in wanted.items():
        with request_scope(foreign=False, noted=noted) as request:
            assert request.owner_asked is expected, noted
    with request_scope(foreign=True) as request:
        assert not request.owner_asked


def test_a_verbatim_argument_is_kept_as_written_and_the_others_are_trimmed() -> None:
    op = replace(
        _op({"text": {"type": "string", "minLength": 1}, "name": {"type": "string"}}, ["text"]),
        verbatim=frozenset({"text"}),
    )

    args = validate_args(op, {"text": "  indented\n", "name": "  Ada  "})

    assert args == {"text": "  indented\n", "name": "Ada"}
    with pytest.raises(ArgumentError, match="must not be empty"):
        validate_args(op, {"text": " \n "})


def test_a_result_never_holds_a_broken_character() -> None:
    # A lone surrogate (a non-UTF-8 file name) could not be sent, saved or logged as UTF-8.
    result = Result("- caf\udce9.txt", spoken="Found caf\udce9.", written="**caf\udce9**")

    assert (result.text, result.spoken, result.written) == (
        "- caf�.txt",
        "Found caf�.",
        "**caf�**",
    )
    assert Result("plain").text == "plain"


def test_a_request_knows_the_numbers_of_the_text_it_was_given_in_any_written_form() -> None:
    with request_scope(foreign=False) as request:
        request.note_numbers("Paid 12,345.60 on 2026-12-02, version 10.20.300, room 7")

        assert request.unsourced("12345.6 + 2026 + 300") == []
        assert request.unsourced("12 + 345 + 7") == []  # under 3 digits or a group of a number
        assert request.unsourced("54321 + 2026") == ["54321"]


def test_a_request_reads_the_owners_words_when_asked_not_only_when_noted() -> None:
    with request_scope(foreign=False, words="add 4,812") as request:
        assert request.unsourced("4812 + 1") == []
        request.added("and 9000")
        assert request.unsourced("4812 + 9000") == []


def test_a_request_keeps_a_bounded_set_of_short_numbers() -> None:
    with request_scope(foreign=False) as request:
        request.note_numbers(" ".join(str(n) for n in range(1000, 1000 + 3 * MAX_KNOWN_NUMBERS)))
        request.note_numbers("9" * (MAX_NUMBER_CHARS + 1))

        assert len(request.numbers) == MAX_KNOWN_NUMBERS
        assert all(len(number) <= MAX_NUMBER_CHARS for number in request.numbers)


def test_a_refusal_is_given_once_per_key_and_the_keys_are_bounded() -> None:
    with request_scope(foreign=False) as request:
        assert request.first_time("a")
        assert not request.first_time("a")
        for number in range(MAX_ONCE * 2):
            request.first_time(f"key {number}")

        assert len(request.refused) == MAX_ONCE
        assert not request.first_time("one more")
