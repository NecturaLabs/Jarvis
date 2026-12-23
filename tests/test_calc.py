"""The calculator: exact arithmetic on an expression the model writes, and nothing else."""

import json
import math
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import pytest

from jarvis import calc, numbersource
from jarvis.calc import CalcError, UnreadableError, evaluate, operations
from jarvis.config import FormatConfig
from jarvis.operations import (
    MAX_ONCE,
    ArgumentError,
    OperationNudgeError,
    OperationRefusedError,
    request_scope,
    validate_args,
)


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        ("48 * 31", "1488"),  # "how much is 48 times 31"
        ("30 / 120 * 100", "25"),  # "what percentage is 30 out of 120"
        ("15% * 80", "12"),  # "what is 15 percent of 80"
        ("200 * (1 + 7.5%)", "215"),  # "200 plus 7.5 percent"
        ("0.1 + 0.2", "0.3"),  # exact, not 0.30000000000000004
        ("7 / 2", "3.5"),
        ("1 / 3", "0.3333333333"),
        ("2 ** 10", "1024"),
        ("2 ^ 10", "1024"),  # said "to the power of", often written ^
        ("-3 + +4", "1"),
        ("17 // 5", "3"),
        ("17 mod 5", "2"),
        ("17 % 5", "2"),
        ("(3 + 4) * 2", "14"),
        ("3 + 4 * 2", "11"),
        ("max(5,100)", "100"),  # a comma between arguments is never a thousands separator
        ("log(1000,10)", "3"),
        ("log(10 ** 400, 10)", "400"),
        ("7 % -3", "-2"),  # % with space around it, before a signed number, is the remainder
        ("80 * 15% + 80", "92"),  # a percentage touching its number, then a plus, is a percentage
        ("100 - 20% - 5", "94.8"),
        ("15% + 5%", "0.2"),
        ("50% + 10", "10.5"),
        ("200 * 10% - 5", "15"),
        ("17 % + 5", "2"),  # spaced on both sides: the remainder of 17 by +5
        ("17%5", "2"),  # touching both numbers: the remainder
        ("17%(2 + 3)", "2"),
        ("(7 // 2)!", "6"),  # a floor division is a whole number like any other
        ("factorial(7 // 2)", "6"),
        ("round(2.567, 4 // 2)", "2.57"),
        ("10**18 // 7", "142857142857142857"),
        ("(10**18 + 1) // 1", "1000000000000000001"),
        ("7.5 // 2", "3"),
        ("10 ** 5000 / 10 ** 4999", "10"),
        ("1e3 + 1", "1001"),
        ("sqrt(144)", "12"),
        ("sqrt(2)", "1.414213562"),
        ("abs(-5)", "5"),
        ("round(2.567, 2)", "2.57"),
        ("floor(2.7) + ceil(2.1)", "5"),
        ("log10(1000)", "3"),
        ("log(8, 2)", "3"),
        ("ln(e)", "1"),
        ("log(100)", "2"),  # log alone is base 10, as on a calculator; ln is the natural one
        ("pi * 2", "6.283185307"),
        ("max(3, 9, 4) - min(3, 9, 4)", "6"),
        ("10!", "3628800"),
        ("factorial(5)", "120"),
        ("2 \u00d7 3 \u00f7 4 \u2212 1", "0.5"),  # the signs as typed: times, divide, minus
        ("1 / 3 * 3", "1"),
        ("123456789 * 987654321", "121932631112635269"),
        ("round(2.5)", "3"),  # a half rounds away from zero, as calculators do
        ("round(-2.5)", "-3"),
        ("round(0.125, 2)", "0.13"),
        ("round(cos(0) * 0.5)", "1"),
        ("cos(pi) ** 2", "1"),  # a negative number to a whole power is real
        ("(sin(4) * 2) ** 2", "2.291000068"),
        ("cos(pi) ** 3", "-1"),
        ("-7 // 2", "-4"),  # floor division rounds down, below zero too
        ("floor(-2.5) + ceil(-2.5)", "-5"),
        ("log2(8) + log2(0.5)", "2"),
        ("log(8, 2.5)", "2.269412392"),  # an inexact base is worked out in floating point
        ("2 ** 0.5", "1.414213562"),
    ],
)
def test_an_expression_is_worked_out_exactly(expression: str, value: str) -> None:
    assert evaluate(expression) == value


@pytest.mark.parametrize(
    "expression",
    [
        "__import__('os').system('true')",
        "open('/etc/passwd')",
        "x + 1",
        "(1).__class__",
        "[1, 2]",
        "'a' * 3",
        "lambda: 1",
        "1 if 1 else 2",
        "1 < 2",
        "sqrt",
        "sqrt(x=4)",
        "sqrt(*[4])",
        "foo(1)",
        "acos(0.5)",
        "2 @ 3",
        "1 +",
        "eval('1')",
        "1; 2",
        "",
        "   ",
    ],
)
def test_anything_but_arithmetic_is_refused(expression: str) -> None:
    with pytest.raises(CalcError):
        evaluate(expression)


@pytest.mark.parametrize(
    ("expression", "says"),
    [
        ("1 / 0", "divide by zero"),
        ("5 mod 0", "divide by zero"),
        ("sqrt(-1)", "not a real number"),
        ("log(0)", "not a real number"),
        ("(-8) ** 0.5", "not a real number"),
        ("2.5!", "whole number"),
        ("(-1)!", "whole number"),
        ("log(-1)", "not a real number"),
        ("log(-2.5, 3)", "not a real number"),
        ("0 ** -1", "divide by zero"),
        ("(-8) ** (1/3)", "not a real number"),
        ("factorial(2.5)", "whole number"),
        ("round(1.25, 0.5)", "whole number"),
        ("round(2.5, 11)", "0 to 10 places"),
        ("min()", "1 to 20 numbers"),
        ("sqrt(1, 2)", "1 to 1 numbers"),
        ("!3", "number before the !"),
    ],
)
def test_an_impossible_sum_says_why(expression: str, says: str) -> None:
    with pytest.raises(CalcError, match=says):
        evaluate(expression)


@pytest.mark.parametrize(
    "expression",
    [
        "9 ** 9 ** 9",  # would take the process down
        "10 ** 100000",
        "2 ** 2 ** 2 ** 2 ** 2",
        "100000!",
        "factorial(10 ** 9)",
        "exp(1000)",
        "degrees(10 ** 308)",
        "2.0 ** 10000.5",
        "10 ** -10001",
        "(" * 60 + "1" + ")" * 60,
        "1 + " * 300 + "1",
    ],
)
def test_a_sum_too_big_to_work_out_is_refused_at_once(expression: str) -> None:
    with pytest.raises(CalcError, match="too"):
        evaluate(expression)


@pytest.mark.parametrize("expression", ["1,234 + 1", "1,000"])
def test_a_number_written_with_thousands_commas_is_refused(expression: str) -> None:
    # Requirement changed (review): a comma always separates arguments, so the model writes 1234.
    with pytest.raises(CalcError):
        evaluate(expression)


@pytest.mark.parametrize(
    ("expression", "value"),
    [("3 * 10 ** 5000", "3e+5000"), ("10 ** 400 / 3", "3.333333333e+399")],
)
def test_an_answer_past_python_s_own_limits_is_still_given(expression: str, value: str) -> None:
    assert evaluate(expression) == value


@pytest.mark.parametrize("expression", ["1e400", "sqrt(2 * 10 ** 700)"])
def test_a_float_too_big_says_so(expression: str) -> None:
    with pytest.raises(CalcError, match="too big"):
        evaluate(expression)


def test_a_very_large_or_small_answer_is_given_in_powers_of_ten() -> None:
    assert evaluate("10 ** 30") == "1e+30"
    assert evaluate("2 ** 100") == "1.2676506e+30"
    assert evaluate("1 / 10 ** 12") == "1e-12"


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


def _within(seconds: float, expression: str) -> str:
    """Return `evaluate(expression)` worked out in a child process stopped after `seconds`.

    A thread would not do: a big-integer power holds the interpreter lock until it ends.
    """
    code = "import sys; from jarvis.calc import evaluate; print(evaluate(sys.argv[1]))"
    try:
        done = subprocess.run(
            [sys.executable, "-c", code, expression],
            capture_output=True,
            text=True,
            timeout=seconds,
            check=True,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"{expression} was still being worked out after {seconds} s")
    return done.stdout.strip()


def test_a_logarithm_of_a_huge_exact_base_is_worked_out_at_once() -> None:
    # 47 characters; the check for a whole answer raised the 100,000-bit base to the 9933rd power.
    answer = _within(10.0, "log(2.7, (10**10000 + 10**9996 + 1)/10**10000)")

    assert answer.startswith("9933.")


def test_a_logarithm_to_a_base_just_above_one_is_worked_out() -> None:
    assert evaluate("log(5, 1 + 1/10**30)") == "1.609437912e+30"


@pytest.mark.parametrize("expression", ["min(1,000, 2,500)", "000 + 1", "max(00, 5)"])
def test_a_number_with_a_leading_zero_is_refused(expression: str) -> None:
    # min(1,000, 2,500) read as min(1, 0, 2, 500) answered 0.
    with pytest.raises(CalcError, match="start with a zero"):
        evaluate(expression)


@pytest.mark.parametrize(
    ("expression", "value"),
    [("sqrt(9)!", "6"), ("abs(-3)!", "6"), ("round(3.2)! + 1", "7"), ("2 * max(1, 3)!", "12")],
)
def test_a_factorial_of_a_function_s_answer_is_worked_out(expression: str, value: str) -> None:
    assert evaluate(expression) == value


def test_a_double_factorial_is_refused_rather_than_guessed() -> None:
    # 5!! is 15 as a double factorial but 120! read as two factorials: say so, never guess.
    with pytest.raises(CalcError, match="double factorial"):
        evaluate("5!!")


def test_a_logarithm_to_a_base_too_close_to_one_says_so() -> None:
    with pytest.raises(CalcError, match="too close to 1"):
        evaluate("log(5, 1 + 1/10**400)")


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        ("log(pi, 1 + 1/10**20)", "1.144729886e+20"),
        ("log(pi, 1 - 1/10**80)", "-1.144729886e+80"),
        ("log(pi, 1/10**400)", "-0.001242874682"),
        ("log(1/10**400, pi)", "-804.586347"),
        ("log(pi, 1 + 1/10**10)", "1.144729886e+10"),
    ],
)
def test_a_logarithm_beside_a_float_keeps_a_fraction_exact(expression: str, value: str) -> None:
    # Regression: as a float the fraction was 0 or 1, which divided by zero or was no logarithm.
    assert evaluate(expression) == value


def test_every_shared_sum_has_its_answer() -> None:
    # The Rust calculator is held to the same file (`cli-rs/local/src/calc.rs`).
    def answer(expression: str) -> str | None:
        try:
            return evaluate(expression.strip())
        except CalcError:
            return None

    shared = json.loads(Path("contracts/cases/sums.json").read_text(encoding="utf-8"))

    assert [case for case in shared if answer(case["expression"]) != case["answer"]] == []


def test_an_answer_is_rounded_once() -> None:
    # Regression: 9.9999999965000000005e76 was rounded to 15 digits first, and that down.
    assert evaluate("99999999995 ** 7") == "9.999999997e+76"


@pytest.mark.parametrize(
    ("expression", "says"),
    [
        ("1,234 * 2", "hold a comma"),
        ("1 000 * 2", "hold a comma"),
        ("sqrt(1,234.5)", "1 to 1 numbers"),
        ("(1,234 + 1) * 2", "hold a comma"),
        ("5(3)", "can be read"),
        ("1 < 2", "can be read"),
        ("5j + 1", "can be read"),
        ("3 mod", "can be read"),
        ("cos365%", "can be read"),
        ("pi!", "whole number"),
        ("True + 1", "'True' is not arithmetic"),
    ],
)
def test_what_is_no_sum_says_so(expression: str, says: str) -> None:
    with pytest.raises(CalcError, match=says) as caught:
        evaluate(expression)

    assert isinstance(caught.value, UnreadableError) == ("read" in says or "comma" in says)


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        ("202 - 1e-05", "201.99999"),  # as programs write a small number
        ("965.% -3", "6.65"),
        ("5% mod 3", "0.05"),
        ("7mod-3", "-2"),
        ("1_000%", "10"),
        ("10 !", "3628800"),
        ("7\u00a0+\t3", "10"),
    ],
)
def test_a_number_is_read_however_it_is_written(expression: str, value: str) -> None:
    assert evaluate(expression) == value


@pytest.mark.parametrize("sum_", ["pi / 1e-400", "pi // 1e-400", "e mod 51.5e-400"])
def test_a_float_divided_by_a_number_too_small_for_one_says_so(sum_: str) -> None:
    # Regression: as above.
    with pytest.raises(CalcError, match="too small to divide by"):
        evaluate(sum_)


def test_the_description_says_what_percent_and_remainder_are() -> None:
    (op,) = operations()

    assert "n% is a percentage; use mod for the remainder" in op.description
    assert evaluate("15% * 80") == "12"
    assert evaluate("7 mod 3") == evaluate("7 % 3") == "1"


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


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        # A decimal is read from the digits written, never from a binary float (WEB-1).
        ("123456789012345678.5 - 123456789012345678", "0.5"),
        ("1.00000000000000000001 - 1", "1e-20"),
        ("0.1234567890123456789 * 10**19", "1234567890123456789"),
        ("1e-400 * 10**400", "1"),
        ("1e-400", "1e-400"),
        ("1_000.5 * 2", "2001"),
        ("1.e2 + .5", "100.5"),
    ],
)
def test_a_decimal_literal_is_exact_to_every_digit_written(expression: str, value: str) -> None:
    assert evaluate(expression) == value


@pytest.mark.parametrize("expression", ["1e999999999", "1e-999999999", "5e-20000"])
def test_a_literal_with_a_huge_exponent_is_refused_at_once(expression: str) -> None:
    with pytest.raises(CalcError, match="too big"):
        evaluate(expression)


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        # A result that is a whole number to within the argument's own rounding is that number
        # (WEB-3).
        ("sin(pi)", "0"),
        ("cos(radians(90))", "0"),
        ("sin(radians(180))", "0"),
        ("sin(radians(90))", "1"),
        ("tan(pi / 4)", "1"),
        ("tan(pi)", "0"),
        ("sin(radians(30))", "0.5"),
        ("sin(pi) * 10 ** 10", "0"),
        ("sin(1e-16)", "1e-16"),  # tiny because the argument is, not through rounding
        ("sin(1e15)", f"{math.sin(1e15):.10g}"),  # a huge argument is never snapped
    ],
)
def test_a_trig_answer_that_is_whole_is_not_shown_with_float_noise(
    expression: str, value: str
) -> None:
    assert evaluate(expression) == value


@pytest.mark.parametrize("expression", ["tan(radians(90))", "tan(pi / 2)", "tan(radians(270))"])
def test_a_tangent_at_an_odd_multiple_of_a_quarter_turn_is_undefined(expression: str) -> None:
    with pytest.raises(CalcError, match="undefined"):
        evaluate(expression)


def test_a_snapped_zero_is_a_real_zero_afterwards() -> None:
    with pytest.raises(CalcError, match="divide by zero"):
        evaluate("1 / sin(pi)")


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        # `mod` or `%` before a name or function is a remainder (WEB-4).
        ("17 mod sqrt(4)", "1"),
        ("17 mod e", f"{17 % math.e:.10g}"),
        ("17 % pi", f"{17 % math.pi:.10g}"),
        ("17 %pi", f"{17 % math.pi:.10g}"),
        ("17%sqrt(4)", "1"),
        (".5% * 80", "0.4"),
        ("7 % -3", "-2"),
        ("7 %-3", "-2"),
        ("7% -3", "-2.93"),  # a percentage touching its number, then a minus
    ],
)
def test_a_percent_sign_before_a_name_is_a_remainder(expression: str, value: str) -> None:
    assert evaluate(expression) == value


@pytest.mark.parametrize("expression", ["7%-3", "20%-5", "7%-(1 + 1)", "7%-pi", "10 mod 4%-3"])
def test_a_percent_touching_a_minus_sign_is_refused_as_unclear(expression: str) -> None:
    with pytest.raises(CalcError, match="unclear"):
        evaluate(expression)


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
    assert numbersource.needs_source(Fraction(calc.evaluate(literal)))  # worth a source...
    with request_scope(foreign=False, words="what time is it"):
        _refused(f"{literal} + 1")  # ...so another request's words do not ground it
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
