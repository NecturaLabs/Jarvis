"""Which numbers someone gave the model: by value, in the ways people write them (#89)."""

from fractions import Fraction
from typing import TYPE_CHECKING

import pytest

from jarvis import numbersource
from jarvis.numbersource import (
    MAX_DIGITS,
    MAX_KNOWN,
    Sources,
    keeps,
    needs_source,
    numbers_in,
    unsourced,
)
from jarvis.operations import MAX_ONCE, request_scope

if TYPE_CHECKING:
    from collections.abc import Iterator


def _many(first: int, count: int) -> str:
    """Return `count` different numbers, each worth a source, from the `first`-th."""
    return " ".join(str(n * 10 + 1) for n in range(first, first + count))


def _read(text: str) -> set[Fraction]:
    return set(numbers_in(text))


@pytest.mark.parametrize(
    ("value", "needed"),
    [
        (Fraction(100), False),
        (Fraction(1000), False),
        (Fraction(250), False),
        (Fraction(3600), False),
        (Fraction(1, 2), False),
        (Fraction(15, 100), False),
        (Fraction(365), True),
        (Fraction(1024), True),
        (Fraction(12345), True),
        (Fraction(125, 1000), True),
        (Fraction(10**6 + 1), True),
        (Fraction(10**2000), True),  # too big to tell: it is not waved through
    ],
)
def test_a_number_needs_a_source_from_three_significant_digits(
    value: Fraction, needed: bool
) -> None:
    assert needs_source(value) is needed


@pytest.mark.parametrize(
    "written", ["12,345", "12 345", "12'345", "12\u00a0345", "12\u202f345", "12.345", "1.2345e4"]
)
def test_a_number_is_the_same_in_every_grouping_and_exponent_form(written: str) -> None:
    assert Fraction(12345) in _read(f"it was {written} in all")


def test_a_decimal_point_or_comma_after_groups_or_alone_is_a_decimal() -> None:
    assert Fraction("12345.6") in _read("12,345.60")
    assert Fraction("12345.6") in _read("12.345,60")
    assert Fraction("3.14159") in _read("3.14159")
    assert Fraction("1.234") in _read("1,234")


def test_a_point_between_a_digit_and_three_digits_is_both_a_group_and_a_decimal() -> None:
    # Nothing here says which way the text meant `1.000`: either may be what the sum uses.
    assert {Fraction(1234), Fraction("1.234")} <= _read("1.234")


def test_each_run_of_digits_is_a_number_too_so_an_address_or_version_gives_its_parts() -> None:
    found = _read("version 10.20.345 at 192.168.100.201")
    assert {Fraction(345), Fraction(192), Fraction(168), Fraction(201)} <= found


@pytest.mark.parametrize("written", ["0.125", ".125", "0,125", "00.125", "it is .125 kg", "(.125)"])
def test_a_decimal_below_one_is_the_decimal_only_never_a_separate_integer(written: str) -> None:
    # Review: 0.125 credited a separate 125, so "125 * 2" ran; .125 was read as 125 only.
    assert _read(written) == {Fraction(1, 8)}


def test_a_decimal_below_one_does_not_swallow_the_number_after_it() -> None:
    assert _read("0.125 365") == {Fraction(1, 8), Fraction(365)}


@pytest.mark.parametrize(
    ("written", "value"), [("0xFF", 255), ("0XfF", 255), ("0b11111111", 255), ("0o377", 255)]
)
def test_a_literal_in_a_form_the_calculator_accepts_is_read_as_its_value(
    written: str, value: int
) -> None:
    assert _read(f"use {written} here") == {Fraction(value)}


def test_a_leading_point_in_an_exponent_is_part_of_the_number() -> None:
    assert _read(".12345e3") == {Fraction(12345, 100)}


def test_a_run_of_digits_past_python_s_limit_is_skipped_and_the_rest_read() -> None:
    # Review: int() of a 4,500-digit paste raised, so an unrelated paste broke every sum.
    paste = "7" * 4500
    assert _read(f"{paste} then 365") == {Fraction(365)}
    assert _read(f"{paste}.5 and 365") == {Fraction(365)}
    assert _read(f"0.{paste}") == set()
    assert _read(f"{paste}e5 and 365") == {Fraction(365)}
    assert _read(f"0x{'F' * 4500} and 365") == {Fraction(365)}
    assert _read(f"1e{paste} and 365") == {Fraction(365)}


def test_a_zero_padded_run_past_python_s_limit_is_read_by_its_value() -> None:
    # Review 4: the length was checked without the zeroes, then int() got all 4,500 of them.
    padded = "0" * 4500
    assert _read(f"{padded}365, then double 456") == {Fraction(365), Fraction(456)}
    assert _read(f"{padded}365") == {Fraction(365)}
    assert _read(f"{padded}.5 and 365") == {Fraction(365)}


@pytest.mark.parametrize(
    "written",
    ["365,0.125", "365 0.125", "365\u00a00.125", "365\u202f0.125", "365'0.125", "365,00.125"],
)
def test_a_comma_or_space_before_a_decimal_below_one_starts_a_new_number(written: str) -> None:
    # Review 4: `365,0.125` was one grouped token, so 365 was kept and 0.125 was not.
    assert _read(written) == {Fraction(365), Fraction(1, 8)}


@pytest.mark.parametrize(
    ("written", "value"),
    [
        ("1,000.25", "1000.25"),
        ("1 000.5", "1000.5"),
        ("1 000,25", "1000.25"),
        ("12,000.5", "12000.5"),
    ],
)
def test_a_group_of_three_zeroes_before_a_decimal_is_still_a_group(
    written: str, value: str
) -> None:
    assert Fraction(value) in _read(written)


@pytest.mark.parametrize(
    ("written", "value"),
    [
        ("1_234", "1234"),
        ("12_345_678", "12345678"),
        ("0xAB_CD", "43981"),
        ("0x_ff", "255"),
        ("0b1111_1111", "255"),
        ("0o3_77", "255"),
        ("125.e1", "1250"),
        ("125.", "125"),
        ("1_25.0_5", "125.05"),
        ("1.25e1_0", "12500000000"),
        (".125e1_0", "1250000000"),
        ("0_0.125", "0.125"),
    ],
)
def test_a_literal_in_python_s_number_grammar_is_read_as_its_value(
    written: str, value: str
) -> None:
    # Review 4: the calculator reads `1_234`, `0xAB_CD` and `125.e1`; only fragments were read.
    assert Fraction(value) in _read(f"it is {written} now")


def test_the_parts_of_an_underscored_number_are_given_too() -> None:
    assert {Fraction(123), Fraction(456), Fraction(123456)} <= _read("job_123_456")


def test_numbers_with_fewer_than_three_significant_digits_are_not_kept() -> None:
    assert _read("7, 42, 100, 2500, 0.5, 1000") == set()


def test_a_number_too_long_to_keep_is_not_read() -> None:
    assert _read("1" * (MAX_DIGITS + 1)) == set()
    assert _read("1" * MAX_DIGITS) == {Fraction(int("1" * MAX_DIGITS))}
    assert not keeps(Fraction(1, 3))  # not written in digits at all


def test_a_huge_exponent_is_not_expanded() -> None:
    assert _read("1.5e999999999 and 2.5e400") == set()


def test_a_big_number_in_scientific_notation_is_a_source() -> None:
    # 64! printed by Python: a short number, written with a large exponent
    sources = Sources()
    sources.stage("64! = 1.268869322e+89")
    sources.commit()

    assert unsourced(sources, [Fraction("1.268869322e89")]) == []
    assert unsourced(sources, [Fraction("1.268869323e89"), Fraction("1.268869322e90")]) == [
        Fraction("1.268869323e89"),
        Fraction("1.268869322e90"),
    ]


def test_a_tiny_number_in_scientific_notation_is_a_source() -> None:
    assert _read("h = 6.62607015e-34") == {Fraction("6.62607015e-34")}


def test_a_number_with_too_many_significant_digits_is_not_kept_whatever_its_exponent() -> None:
    assert not keeps(Fraction(int("1" * (MAX_DIGITS + 1))) * 10**50)
    assert keeps(Fraction(int("1" * MAX_DIGITS)) * 10**50)


def test_what_the_owner_gave_is_found_after_it_is_read_once() -> None:
    sources = Sources()
    sources.give("add 4,812 and 9000.5")

    assert sources.given(Fraction(4812))
    assert sources.given(Fraction("9000.5"))
    assert not sources.given(Fraction(4813))


def test_a_staged_result_counts_only_from_the_next_message() -> None:
    sources = Sources()
    sources.stage("Balance: 45,678")

    assert not sources.given(Fraction(45678))

    sources.commit()

    assert sources.given(Fraction(45678))


def test_the_owners_numbers_are_kept_apart_from_what_the_model_read() -> None:
    sources = Sources()
    for _ in range(3):  # results past the room drop the oldest, never the owner's own
        sources.give("the code is 777")
        sources.stage(_many(1000, 2 * MAX_KNOWN))
        sources.commit()

    assert sources.given(Fraction(777))


def test_a_result_past_the_room_drops_its_oldest_number_for_a_newer_one() -> None:
    sources = Sources()
    sources.stage(_many(1000, MAX_KNOWN))
    sources.commit()
    sources.stage("and then 54321")
    sources.commit()

    assert sources.given(Fraction(54321))
    assert not sources.given(Fraction(10001))
    assert sources.given(Fraction((1000 + MAX_KNOWN - 1) * 10 + 1))


def test_the_remembered_conversation_stops_at_its_room_and_never_opens_the_gate() -> None:
    sources = Sources()
    sources.remember(_many(1000, 2 * MAX_KNOWN))

    assert sources.given(Fraction(10001))
    assert not sources.given(Fraction((1000 + 2 * MAX_KNOWN - 1) * 10 + 1))


def test_a_number_that_cannot_be_kept_is_unsourced_even_when_the_owner_wrote_it() -> None:
    long = int("7" * (MAX_DIGITS + 1))
    sources = Sources()
    sources.give(str(long))

    assert unsourced(sources, [Fraction(long), Fraction(12), Fraction(100)]) == [Fraction(long)]


def test_the_text_is_read_once_not_again_for_each_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []
    real = numbersource.numbers_in

    def watched(text: str) -> Iterator[Fraction]:
        reads.append(text)
        return real(text)

    monkeypatch.setattr(numbersource, "numbers_in", watched)
    sources = Sources()
    sources.give("77777")

    for _ in range(5):
        assert sources.given(Fraction(77777))

    assert reads == ["77777"]


def test_a_request_refuses_a_key_once_and_lets_it_run_in_a_later_message() -> None:
    with request_scope(foreign=False) as request:
        request.next_message()
        assert request.refuse_once("a")
        assert request.refuse_once("a")  # the same message: the model has not read the refusal

        request.next_message()

        assert not request.refuse_once("a")
        assert not request.refuse_once("a")


def test_a_request_holds_a_bounded_number_of_refusals_and_forgets_none() -> None:
    # Deliberate change (owner's decision, #89 round 3): a full memory lets a new key run rather
    # than evict, so a refused key can always be retried.
    with request_scope(foreign=False) as request:
        for number in range(MAX_ONCE):
            request.next_message()
            assert request.refuse_once(f"key {number}")

        request.next_message()
        assert not request.refuse_once("key new")  # full: it runs
        assert len(request.refused) == MAX_ONCE
        assert not request.refuse_once("key 0")  # remembered: the retry runs


def test_the_owners_words_and_what_they_typed_while_it_ran_are_read_when_asked() -> None:
    with request_scope(foreign=False, words="add 4,812") as request:
        assert request.unsourced([Fraction(4812)]) == []
        request.added("and 9000")
        request.added("and 12345")
        assert request.unsourced([Fraction(4812), Fraction(12345)]) == []
        assert request.unsourced([Fraction(54321)]) == [Fraction(54321)]
