"""`calculate`: whose the numbers of a sum are, and how its answer is written.

The sums themselves are in `contracts/cases/sums.json`, which holds the calculator in Rust to its
answers and to its reasons (`cli-rs/local/src/calc.rs`).
"""

import pytest
from sums import operations

from jarvis import calc
from jarvis.config import FormatConfig
from jarvis.operations import (
    MAX_ONCE,
    ArgumentError,
    OperationNudgeError,
    OperationRefusedError,
    request_scope,
    validate_args,
)


def test_the_operation_is_a_safe_pure_read() -> None:
    (op,) = operations()

    assert op.name == "calculate"
    assert op.side_effect is False


def test_the_operation_answers_with_the_sum_and_its_value_in_groups_of_three() -> None:
    (op,) = operations()

    result = op.run({"expression": "48 * 31"})

    assert result.ok
    assert result.text == "48 * 31 = 1,488"


@pytest.mark.parametrize(
    ("separator", "expression", "shown"),
    [
        (",", "1234567.25 * 2", "2,469,134.5"),
        (",", "-1000000", "-1,000,000"),
        (",", "999", "999"),
        (",", "10 ** 30", "1e+30"),
        (" ", "1234567", "1 234 567"),
        ("'", "1234567", "1'234'567"),
        ("", "1234567", "1234567"),
    ],
)
def test_the_thousands_separator_is_the_one_configured(
    separator: str, expression: str, shown: str
) -> None:
    (op,) = operations(FormatConfig.model_validate({"thousands_separator": separator}))

    assert op.run({"expression": expression}).text == f"{expression} = {shown}"


def test_the_separator_is_a_comma_unless_set() -> None:
    assert FormatConfig().thousands_separator == ","


def test_the_operation_reports_an_impossible_sum_as_a_failure() -> None:
    (op,) = operations()

    result = op.run({"expression": "1 / 0"})

    assert not result.ok
    assert "divide by zero" in result.text


@pytest.mark.parametrize(
    "args",
    [{}, {"expression": "1 + 1", "extra": 1}, {"expression": "1" * (calc.MAX_CHARS + 1)}],
)
def test_arguments_are_checked_before_anything_runs(args: dict[str, object]) -> None:
    (op,) = operations()

    with pytest.raises(ArgumentError):
        validate_args(op, args)


def test_the_description_says_what_percent_and_remainder_are() -> None:
    (op,) = operations()

    assert "n% is a percentage; use mod for the remainder" in op.description


@pytest.mark.parametrize(
    ("expression", "ends"),
    [
        ("1,000 + 5", "Write it again correctly and call it again."),
        ("2 +", "Write it again correctly and call it again."),
        ("1 / 0", "Tell the owner in a few words."),
    ],
)
def test_a_sum_that_fails_has_the_one_shape_and_one_next_step(expression: str, ends: str) -> None:
    (op,) = operations()

    result = op.run({"expression": expression})

    assert not result.ok
    assert result.text.startswith("Failed: ")
    assert result.text.endswith(ends)
    assert " I " not in result.text
    assert "'" not in result.text.replace("can't", "")


def _prepare(expression: str) -> dict[str, object]:
    """Run `calculate`'s `prepare` as the agent does before the call."""
    (op,) = operations()
    assert op.prepare is not None
    return op.prepare({"expression": expression})


def _refused(expression: str) -> None:
    with pytest.raises(OperationRefusedError):
        _prepare(expression)


def test_an_invented_sum_is_refused_once_and_then_runs_in_a_later_message() -> None:
    # Regression (#89): a request for the time ran `calculate 12345 * 6789` on invented numbers.
    with request_scope(foreign=False, words="what time is it") as request:
        request.next_message()
        with pytest.raises(OperationRefusedError) as refused:
            _prepare("12345 * 6789")

        request.next_message()

        assert _prepare("12345 * 6789") == {"expression": "12345 * 6789"}

    assert "make the same call again" in str(refused.value)
    assert not any(ch.isdigit() for ch in str(refused.value))  # it must not teach the numbers


def test_the_refusal_says_numbers_in_a_picture_work_on_a_second_call_too() -> None:
    with request_scope(foreign=False, words="what time is it") as request:
        request.next_message()
        with pytest.raises(OperationRefusedError) as refused:
            _prepare("12345 * 6789")

    assert "picture" in str(refused.value)


def test_two_spellings_of_one_sum_in_one_message_are_both_refused() -> None:
    # Review: the second spelling ran before the model had read the refusal of the first.
    with request_scope(foreign=False, words="what time is it") as request:
        request.next_message(2)
        _refused("12345+1")
        _refused(" 12345 + 1 ")
        _refused("(12345) + 1")

        request.next_message()

        assert _prepare("12345+1") == {"expression": "12345+1"}


def test_a_refusal_does_not_free_other_sums_on_the_same_invented_numbers() -> None:
    with request_scope(foreign=False, words="what time is it") as request:
        request.next_message()
        _refused("12345 * 6789")
        request.next_message()

        _refused("12345 * 6790")


def test_the_refusal_is_for_one_request_only() -> None:
    for _ in range(2):  # the second request is refused too: the first one's refusal is not its own
        with request_scope(foreign=False, words="what time is it") as request:
            request.next_message()
            _refused("12345 * 6789")


def test_a_sum_on_the_owners_own_numbers_runs_at_once() -> None:
    with request_scope(foreign=False, words="what is 12345 times 6,789?"):
        assert _prepare("12345 * 6789") == {"expression": "12345 * 6789"}


def test_the_owners_numbers_typed_while_the_request_ran_count() -> None:
    with request_scope(foreign=False, words="work something out") as request:
        request.added("it is 4,812 plus 90")

        assert _prepare("4812 + 90") == {"expression": "4812 + 90"}


def test_a_percentage_of_the_owners_two_numbers_runs_at_once() -> None:
    # Review: the tool's own example, 30 / 120 * 100, was refused for its 100.
    with request_scope(foreign=False, words="30 is what percent of 120"):
        assert _prepare("30 / 120 * 100") == {"expression": "30 / 120 * 100"}


@pytest.mark.parametrize(
    "expression",
    ["48 * 31", "15% * 80", "0.25 * 8", "1.50 + 2", "2 ** 10", "1000 / 8", "250 + 3600"],
)
def test_numbers_of_fewer_than_three_significant_digits_need_no_source(expression: str) -> None:
    with request_scope(foreign=False):
        assert _prepare(expression) == {"expression": expression}


@pytest.mark.parametrize("expression", ["365 * 24", "1024 + 1", "12345 + 1", "0.125 * 2"])
def test_numbers_of_three_significant_digits_or_more_need_one(expression: str) -> None:
    with request_scope(foreign=False, words="what time is it") as request:
        request.next_message()

        _refused(expression)


def test_the_operands_are_the_calculators_own_not_a_run_of_digits() -> None:
    # Review: max(123,456) was read as 123456, so it was refused with both numbers said and
    # passed with only 123456 said.
    with request_scope(foreign=False, words="the larger of 123 and 456") as request:
        assert _prepare("max(123,456)") == {"expression": "max(123,456)"}

    with request_scope(foreign=False, words="the larger of 123456 and 7") as request:
        request.next_message()
        _refused("max(123,456)")


def test_a_hex_literal_is_the_number_it_evaluates_to() -> None:
    with request_scope(foreign=False, words="what time is it") as request:
        request.next_message()
        _refused("0xFF + 1")

    with request_scope(foreign=False, words="add 255 and 1"):
        assert _prepare("0xFF + 1") == {"expression": "0xFF + 1"}


def test_an_exponent_literal_is_the_number_it_evaluates_to() -> None:
    with request_scope(foreign=False, words="what time is it") as request:
        request.next_message()
        _refused("1.234e6 * 2")

    with request_scope(foreign=False, words="double 1234000"):
        assert _prepare("1.234e6 * 2") == {"expression": "1.234e6 * 2"}


@pytest.mark.parametrize(
    "said", ["12,345", "12 345", "12'345", "12\u00a0345", "12\u202f345", "12.345", "1.2345e4"]
)
def test_a_number_the_owner_wrote_in_any_grouping_or_exponent_form_is_given(said: str) -> None:
    with request_scope(foreign=False, words=f"add 1 to {said}"):
        assert _prepare("12345 + 1") == {"expression": "12345 + 1"}


@pytest.mark.parametrize("said", ["1.234", "1,234"])
def test_a_point_or_comma_between_digits_is_taken_both_as_a_group_and_as_a_decimal(
    said: str,
) -> None:
    with request_scope(foreign=False, words=f"double {said}"):
        assert _prepare("1234 * 2") == {"expression": "1234 * 2"}
        assert _prepare("1.234 * 2") == {"expression": "1.234 * 2"}


def test_a_sum_that_does_not_parse_is_left_to_fail_on_its_own() -> None:
    with request_scope(foreign=False, words="what time is it") as request:
        request.next_message()

        assert _prepare("12345 +* 2") == {"expression": "12345 +* 2"}


def test_a_full_refusal_memory_lets_a_new_sum_run_and_keeps_every_retry_open() -> None:
    # Review: past 64 refusals the oldest was dropped, so its retry was refused a second time.
    # The memory now never forgets: a new sum past the cap runs rather than evict one.
    with request_scope(foreign=False, words="what time is it") as request:
        for n in range(MAX_ONCE):
            request.next_message()
            _refused(f"12345 + {n}")

        request.next_message()
        assert _prepare("12345 + 999") == {"expression": "12345 + 999"}  # a new sum: it runs
        assert _prepare("12345 + 0") == {"expression": "12345 + 0"}  # the first one's retry too


def test_an_operand_too_long_to_keep_is_unsourced_even_said_by_the_owner() -> None:
    # Review: a 41-digit number was no number at all, so a sum on it ran at once.
    long = "1" * 41
    with request_scope(foreign=False, words=f"add 1 to {long}") as request:
        request.next_message()
        _refused(f"{long} + 1")
        request.next_message()

        assert _prepare(f"{long} + 1") == {"expression": f"{long} + 1"}


def test_numbers_spoken_as_words_work_on_the_second_call() -> None:
    with request_scope(
        foreign=False, words="twelve thousand three hundred and forty five times six"
    ) as request:
        request.next_message()
        _refused("12345 * 6")
        request.next_message()

        assert _prepare("12345 * 6") == {"expression": "12345 * 6"}


@pytest.mark.parametrize("said", ["0.125", ".125", "0,125"])
def test_a_decimal_below_one_is_given_as_the_decimal_and_not_as_a_whole_number(said: str) -> None:
    # Review: 0.125 credited 125 as well, and .125 gave 125 and nothing else.
    with request_scope(foreign=False, words=f"double {said}") as request:
        request.next_message()

        assert _prepare("0.125 * 2") == {"expression": "0.125 * 2"}
        assert _prepare(".125 * 2") == {"expression": ".125 * 2"}
        _refused("125 * 2")


def test_a_literal_the_owner_wrote_in_a_form_the_calculator_reads_is_given() -> None:
    with request_scope(foreign=False, words="what is 0xFF plus one") as request:
        request.next_message()

        assert _prepare("0xFF + 1") == {"expression": "0xFF + 1"}
        assert _prepare("255 + 1") == {"expression": "255 + 1"}


def test_a_paste_of_thousands_of_digits_does_not_break_a_sum_on_another_number() -> None:
    # Review: int() of a 4,500-digit run raised, so the sum ended in an internal error.
    with request_scope(foreign=False, words="9" * 4500 + " and also 365") as request:
        request.next_message()

        assert _prepare("365 * 24") == {"expression": "365 * 24"}
        _refused("366 * 24")


def test_a_short_literal_of_thousands_of_digits_is_refused_once_by_its_text() -> None:
    # Review: ast.dump of 1.23e-5000 raised, so it got neither its refusal nor its retry.
    with request_scope(foreign=False, words="what time is it") as request:
        request.next_message()
        _refused("1.23e-5000 * 2")
        request.next_message()

        assert _prepare("1.23e-5000 * 2") == {"expression": "1.23e-5000 * 2"}


def test_a_zero_padded_paste_of_thousands_of_digits_does_not_break_a_sum() -> None:
    # Review 4: 4,500 zeroes before 365 raised from int() while the owner's words were read.
    with request_scope(foreign=False, words="0" * 4500 + "365, then double 456") as request:
        request.next_message()

        assert _prepare("456 * 2") == {"expression": "456 * 2"}
        assert _prepare("365 * 2") == {"expression": "365 * 2"}
        _refused("366 * 2")


@pytest.mark.parametrize("said", ["365,0.125", "365 0.125"])
def test_a_decimal_after_a_comma_or_space_is_given_with_the_number_before_it(said: str) -> None:
    # Review 4: `Add 365,0.125` kept 125 and 365 but not 0.125, so the sum was refused.
    with request_scope(foreign=False, words=f"Add {said}") as request:
        assert _prepare("365 + 0.125") == {"expression": "365 + 0.125"}
        request.next_message()
        _refused("125 * 2")


_SAMPLE_LITERALS = [
    "365",
    "12345",
    "1_234",
    "12_345_678",
    "0xFF",
    "0XfF",
    "0xAB_CD",
    "0x_ff",
    "0b1111_1111",
    "0B1_0101_0101",
    "0o3_77",
    "0O377",
    "125.e1",
    "125.",
    "1_25.0_5",
    "3.14159",
    ".125",
    "0.125",
    "0_0.125",
    "1.234E5",
    "1.2345e4",
    "1.25e1_0",
    ".125e1_0",
    "12345e-2",
    "1_0.2_5e1_0",
]


@pytest.mark.parametrize("literal", _SAMPLE_LITERALS)
def test_every_literal_the_calculator_reads_is_given_when_the_owner_wrote_it(literal: str) -> None:
    with request_scope(foreign=False, words="what time is it"):
        _refused(f"{literal} + 1")  # another request's words do not ground it
    with request_scope(foreign=False, words=f"work out {literal} plus 1"):
        assert _prepare(f"{literal} + 1") == {"expression": f"{literal} + 1"}


def test_a_refused_sum_is_not_refused_again_for_a_change_of_spacing() -> None:
    # Review 4: the fallback key was the text, so `1.23e-5000*2` was refused after `1.23e-5000 * 2`.
    with request_scope(foreign=False, words="what time is it") as request:
        request.next_message()
        _refused("1.23e-5000 * 2")
        request.next_message()

        assert _prepare("1.23e-5000*2") == {"expression": "1.23e-5000*2"}
        assert _prepare("1.23e-5000  *  2") == {"expression": "1.23e-5000  *  2"}


def test_a_refused_sum_is_a_nudge_the_agent_does_not_count_as_a_failed_target() -> None:
    (op,) = operations()
    assert op.prepare is not None
    with request_scope(foreign=False, words="what time is it") as request:
        request.next_message()
        with pytest.raises(OperationNudgeError):
            op.prepare({"expression": "12345 * 6789"})


def test_outside_a_request_nothing_is_checked() -> None:
    assert _prepare("12345 * 6789") == {"expression": "12345 * 6789"}
