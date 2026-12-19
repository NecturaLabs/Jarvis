"""Which numbers someone gave the model, so `calculate` can tell them from ones it made up (#89).

A number is **given** when it is in the owner's words (pasted or attached text included), in a
result the model has already read, or in the conversation Jarvis remembers. Numbers are compared
by value, not by spelling: `12,345`, `12 345`, `12'345`, `12.345` (a thousands group) and `1.2345e4`
are the same number, and `1.000` is both one and a thousand, since nothing here knows which way
the text meant it. Only a number with `MIN_DIGITS` significant digits or more needs a source:
100, 1000, 250 and 0.5 are the owner's arithmetic, 365 and 12345 are facts.

This is a nudge against a model that invents a sum, not a boundary: the check is cheap, errs
toward letting a sum run, and every cap in it can only cost one more refusal; only the request's
memory of refusals (`Request.refuse_once`) lets a new sum through when it is full.
"""

import re
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from fractions import Fraction
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

MIN_DIGITS = 3  # significant digits a number needs a source from (trailing zeros dropped)
MAX_DIGITS = 40  # a number with more significant digits is not kept, so it cannot be a source
MAX_KNOWN = 4000  # the numbers kept from each kind of source at most
MAX_BITS = 4000  # a value past it is not looked at: about 1,200 digits
MAX_TOKEN = 64  # a run of digits and separators longer than this is read one number at a time
MAX_EXPONENT = 1000  # an exponent past it gives a number past MAX_BITS, which is never kept

# A number as people write it: digits in groups (comma, point, space, apostrophe), an exponent, a
# decimal below one (0.125, .125: the digits after the point are a fraction, not a number of their
# own) and every form the calculator reads, which is Python's own number grammar (`ast.parse`):
# single underscores between digits (1_234), 0xFF with its binary and octal kin, 125.e1.
_DIGITS = r"[0-9](?:_?[0-9])*"
_BASED = r"0[xX](?:_?[0-9a-fA-F])+|0[bB](?:_?[01])+|0[oO](?:_?[0-7])+"
_EXPONENT = rf"(?:{_DIGITS}(?:\.(?:{_DIGITS})?)?|\.{_DIGITS})[eE][+-]?{_DIGITS}"
_FRACTION = rf"(?<![0-9])(?:0(?:_?0)*[.,]|\.){_DIGITS}"
# After a comma or a space, 0.125 starts a number of its own; only 000 can be a thousands group.
_NEW_NUMBER = r"(?!000[.,])0(?:_?0)*[.,][0-9]"
_GROUPED = rf"{_DIGITS}(?:(?:\.|[,' \u00a0\u202f](?!{_NEW_NUMBER})){_DIGITS})*"
_TOKEN = re.compile(
    rf"(?P<based>{_BASED})|(?P<exponent>{_EXPONENT})|(?P<fraction>{_FRACTION})|(?P<grouped>{_GROUPED})"
)
_RUN = re.compile(r"[0-9]+")
_SEPARATORS = re.compile(r"[^0-9]")
_THOUSANDS = frozenset(".,' \u00a0\u202f")
_GROUP = 3  # digits in a thousands group


def _digits(text: str) -> int:
    """Return the significant digits of a plain number written `text` ("0.0250" has 3)."""
    return len(text.replace(".", "").strip("0")) if text.strip("0.") else 0


def _runs(token: str) -> Iterator[Fraction]:
    for run in _RUN.findall(token):
        written = run.lstrip("0")  # int() has a limit, and a run of zeroes is not one to be read
        if _digits(run) >= MIN_DIGITS and len(written) <= MAX_DIGITS:
            yield Fraction(int(written))


def _readings(token: str) -> Iterator[Fraction]:
    """Yield what a reader could take a number written `token` to be, each part and the whole."""
    yield from _runs(token)
    plain = token.replace("_", "")  # 1_234 is 1234, and its parts are given as well
    if plain != token:
        yield from _runs(plain)
    if len(token) > MAX_TOKEN:
        return
    parts = _RUN.findall(plain)
    marks = _SEPARATORS.findall(plain)
    if not marks:  # one digit run is all there is
        return
    if len(set(marks)) == 1 and marks[0] in _THOUSANDS and all(len(p) == _GROUP for p in parts[1:]):
        yield Fraction(int("".join(parts)))  # 12,345 and 1.234.567: groups of thousands
    last = marks[-1]
    head = parts[:-1]
    if last in ".,":  # 12,345.60 and 1.000: a decimal point, after groups or none
        grouped = len(head) == 1 or (
            len(set(marks[:-1])) == 1
            and marks[0] in _THOUSANDS
            and marks[0] != last
            and all(len(p) == _GROUP for p in head[1:])
        )
        if grouped:
            whole = int("".join(head))
            yield Fraction(whole) + Fraction(int(parts[-1]), 10 ** len(parts[-1]))


def numbers_in(text: str) -> Iterator[Fraction]:
    """Yield the numbers a reader could take from `text`: only ones that are kept (`keeps`).

    Lazily, so a reader can stop at its cap.
    """
    for found in _TOKEN.finditer(text):
        token = found[0]
        if found["grouped"]:
            candidates = _readings(token)
        elif len(token) > MAX_TOKEN:  # too long to matter, and past what int() reads
            continue
        elif found["based"]:
            candidates = iter((Fraction(int(token, 0)),))
        elif found["fraction"]:
            digits = _RUN.findall(token.replace("_", ""))[-1]
            candidates = iter((Fraction(f"0.{digits}"),))
        else:
            mantissa, _, power = token.lower().partition("e")
            if abs(int(power)) > MAX_EXPONENT:
                continue
            candidates = iter((Fraction(mantissa) * Fraction(10) ** int(power),))
        yield from (value for value in candidates if keeps(value))


def _significant(value: Fraction) -> int | None:
    """Return the significant digits of `value`; None if it is too big to look at.

    The decimal is exact for anything written in digits (a denominator of 2s and 5s).
    """
    if max(value.numerator.bit_length(), value.denominator.bit_length()) > MAX_BITS:
        return None
    with localcontext() as context:
        context.prec = 1300  # MAX_BITS bits are 1,205 digits
        exact = (Decimal(abs(value.numerator)) / Decimal(value.denominator)).normalize()
    return len(exact.as_tuple().digits) if exact else 0


def needs_source(value: Fraction) -> bool:
    """Whether a number is worth a source: `MIN_DIGITS` significant digits, or too big to tell."""
    digits = _significant(value)
    return digits is None or digits >= MIN_DIGITS


def keeps(value: Fraction) -> bool:
    """Whether a number is one that is kept as a source: it needs one and has few enough digits.

    Significant digits count, not the length written out: 1.268869322e+89 (64!) is ten digits a
    result printed, and the model may well use it.
    """
    digits = _significant(value)
    return digits is not None and MIN_DIGITS <= digits <= MAX_DIGITS


@dataclass(slots=True)
class _Bag:
    """Numbers kept up to `MAX_KNOWN`; a full bag stops taking them, or drops its oldest."""

    _evict: bool = False
    _kept: dict[Fraction, None] = field(default_factory=dict[Fraction, None])

    def __contains__(self, value: Fraction) -> bool:
        return value in self._kept

    def take(self, text: str) -> None:
        """Keep the numbers of `text`, reading no further once the bag is full and keeps no more."""
        for number in numbers_in(text):
            if number in self._kept:
                continue
            if len(self._kept) >= MAX_KNOWN:
                if not self._evict:
                    return
                del self._kept[next(iter(self._kept))]
            self._kept[number] = None


@dataclass(slots=True)
class Sources:
    """The numbers given to the model in one request, read when first asked about.

    Texts are only collected as they come: nothing is scanned until `given` is asked, and each
    text is scanned once. Three kinds are kept apart, each with its own room: the owner's words
    and what they pasted, the conversation remembered, and the results read in this request
    (`stage`, then `commit`), which drop their oldest number for a newer one. A result counts
    from the model's next message on: the calls it wrote could not have used a number they had
    not yet read.
    """

    _owner: _Bag = field(default_factory=_Bag)
    _memory: _Bag = field(default_factory=_Bag)
    _results: _Bag = field(default_factory=lambda: _Bag(_evict=True))
    _owner_texts: list[str] = field(default_factory=list[str])
    _memory_texts: list[str] = field(default_factory=list[str])
    _result_texts: list[str] = field(default_factory=list[str])
    _staged: list[str] = field(default_factory=list[str])

    def give(self, text: str) -> None:
        """Take `text` as the owner's own: their words, or text they pasted or attached."""
        if text:
            self._owner_texts.append(text)

    def remember(self, text: str) -> None:
        """Take `text` of the remembered conversation, the newest first: the room is short."""
        if text:
            self._memory_texts.append(text)

    def stage(self, text: str) -> None:
        """Take `text`, a result the model is about to read: it counts from its next message."""
        if text:
            self._staged.append(text)

    def commit(self) -> None:
        """Count the staged results: the model's next message comes after reading them."""
        self._result_texts.extend(self._staged)
        self._staged.clear()

    def given(self, value: Fraction) -> bool:
        """Whether `value` is a number someone gave the model, by value in any spelling."""
        for bag, texts in (
            (self._owner, self._owner_texts),
            (self._memory, self._memory_texts),
            (self._results, self._result_texts),
        ):
            while texts:
                bag.take(texts.pop(0))
        value = abs(value)
        return value in self._owner or value in self._memory or value in self._results


def unsourced(sources: Sources, operands: Iterable[Fraction]) -> list[Fraction]:
    """Return the operands that need a source and have none (one too long to keep has none)."""
    return [v for v in operands if needs_source(v) and not (keeps(v) and sources.given(v))]
