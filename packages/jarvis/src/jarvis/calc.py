"""The calculator's operation: whether anyone gave the numbers, and how an answer is written.

The model turns a sum the owner asked for, in whatever words, into an expression, and `jarvis-tools`
works it out (`cli-rs/local/src/calc.rs`). Here the expression is only read, into Python's syntax
tree, for the numbers in it: nothing of it is worked out or run.
"""

import ast
import math
import re
from fractions import Fraction
from typing import TYPE_CHECKING, Any, Final, cast

from jarvis import contract, wording
from jarvis.config import FormatConfig
from jarvis.operations import (
    Operation,
    OperationNudgeError,
    Result,
    current_request,
)

if TYPE_CHECKING:
    from collections.abc import Callable

_MOST: Final[dict[str, int]] = contract.CALCULATOR["most"]
_SAID: Final[dict[str, str]] = contract.CALCULATOR["said"]
MAX_CHARS = _MOST["characters"]  # a spoken sum is far shorter
# No digits in it: a refusal that repeated a number would be read as its source.
UNSOURCED = _SAID["unsourced"]
MAX_NODES = _MOST["nodes"]  # numbers, signs and calls in one expression
MAX_DEPTH = _MOST["brackets"]  # brackets inside brackets
MAX_EXPONENT = _MOST["exponent"]


class CalcError(ValueError):
    """The expression is not arithmetic, or cannot be worked out; the message says why."""


class UnreadableError(CalcError):
    """The expression is written in a way that cannot be read; writing it again can fix that."""


_EXPONENT = re.compile(r"[eE]([-+]?[\d_]+)")


def _written(text: str) -> Fraction:
    """Return the decimal `text` exactly (0.1 is one tenth, 1e-20 is not 0).

    Raises:
        CalcError: its power of ten is past MAX_EXPONENT.
    """
    found = _EXPONENT.search(text)
    if found and abs(int(found.group(1))) > MAX_EXPONENT:
        msg = _SAID["large_number"]
        raise CalcError(msg)
    return Fraction(text)


def _postfix_factorials(text: str) -> str:
    """Rewrite `n!`, `(…)!` and `f(…)!` as `factorial(…)`.

    Raises:
        CalcError: a `!` follows no number or bracket, or two follow each other (`5!!` is 15 as
            a double factorial but 120! read as two factorials, so it is not guessed).
    """
    if re.search(r"! *!", text):
        msg = _SAID["double"]
        raise CalcError(msg)
    while (mark := text.find("!")) != -1:
        end = len(text[:mark].rstrip())
        start = end
        if text[:end].endswith(")"):
            depth = 0
            for start in range(end - 1, -1, -1):  # start is used after the loop
                depth += {")": 1, "(": -1}.get(text[start], 0)
                if depth == 0:
                    break
        # The number, the constant, or the function whose answer it is.
        while start > 0 and (text[start - 1].isalnum() or text[start - 1] in "._"):
            start -= 1
        if start == end:
            msg = _SAID["mark"]
            raise CalcError(msg)
        text = f"{text[:start]}factorial({text[start:end]}){text[mark + 1 :]}"
    return text


_NUMBER = (
    r"(?:0[xX][\da-fA-F_]+|0[oObB][\d_]+"
    r"|(?:\d[\d_]*(?:\.[\d_]*)?|\.\d[\d_]*)(?:[eE][+-]?\d[\d_]*)?)"
)
# 15% is fifteen hundredths, and so is 15% + 80 (the % touches its number); 17 % 5, 17 % -5, 17%5
# and 17 % pi are remainders. A % with no number, bracket or name after it can only be a
# percentage. 7%-3 touches both sides and could be either, so it is refused.
_PERCENT = re.compile(
    rf"(?<![\w.])({_NUMBER})"
    r"(?:%(?! *(?!mod\b)[\d(.a-zA-Z_])| *%(?! *(?!mod\b)[-+\d(.a-zA-Z_]))"
)
_PERCENT_MINUS = re.compile(rf"(?<![\w.])(?:{_NUMBER})%-(?=[\d(.a-zA-Z_])")
_MOD = re.compile(r"(?:\b|(?<=\d))mod\b")
# 000 or 007: a thousands group read as a number. The 05 of 1e-05 is none.
_LEADING_ZERO = re.compile(r"(?<![\w.])(?<![\d.][eE][+-])0\d")
_SPOKEN = {  # signs as people type or paste them
    "\u00d7": "*",  # multiplication sign
    "\u00b7": "*",  # middle dot
    "\u00f7": "/",  # division sign
    "\u2212": "-",  # minus sign
    "\u2013": "-",  # en dash
    "^": "**",
}


def _normalised(expression: str) -> str:
    text = re.sub(r"\s", " ", expression.strip())
    for said, written in _SPOKEN.items():
        text = text.replace(said, written)
    if _PERCENT_MINUS.search(text):
        msg = _SAID["minus"]
        raise CalcError(msg)
    text = _PERCENT.sub(r"(\1/100)", text)
    text = _MOD.sub("%", text)  # only now: 3 mod is no percentage
    return _postfix_factorials(text)


def _is_read(node: ast.AST) -> bool:
    """Tell whether `node` can be part of a sum; Python also reads 1 < 2 and 5(3)."""
    match node:
        case ast.BinOp(op=op):
            return isinstance(
                op, ast.Add | ast.Sub | ast.Mult | ast.Div | ast.FloorDiv | ast.Mod | ast.Pow
            )
        case ast.UnaryOp(op=op):
            return isinstance(op, ast.USub | ast.UAdd)
        case ast.Call():
            return isinstance(node.func, ast.Name) and not node.keywords
        case ast.Constant(value=value):
            return value is None or isinstance(value, int | float)
        case _:
            parts = ast.Name | ast.Expression | ast.operator | ast.unaryop | ast.expr_context
            return isinstance(node, parts)


def _nodes(tree: ast.Expression) -> list[ast.AST]:
    """Return what a sum is made of.

    Raises:
        UnreadableError: it is too much, or no sum.
    """
    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_NODES:
        msg = _SAID["long"]
        raise UnreadableError(msg)
    for node in nodes:
        if not _is_read(node):
            is_comma = isinstance(node, ast.Tuple) and node.elts  # 1,000
            msg = _SAID["comma" if is_comma else "unread"]
            raise UnreadableError(msg)
    return nodes


def _nesting(text: str) -> int:
    depth = deepest = 0
    for char in text:
        depth += {"(": 1, ")": -1}.get(char, 0)
        deepest = max(deepest, depth)
    return deepest


def _parse(expression: str) -> ast.expr:
    if len(expression) > MAX_CHARS:
        msg = _SAID["characters"].format(most=MAX_CHARS)
        raise UnreadableError(msg)
    text = _normalised(expression)
    if not text:
        msg = _SAID["empty"]
        raise UnreadableError(msg)
    if _LEADING_ZERO.search(text):
        msg = _SAID["comma"]
        raise UnreadableError(msg)
    if _nesting(text) > MAX_DEPTH:
        msg = _SAID["brackets"]
        raise UnreadableError(msg)
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        msg = _SAID["unread"]
        raise UnreadableError(msg) from exc
    for node in _nodes(tree):  # a float came from the digits written: take its value from them
        if isinstance(node, ast.Constant) and type(node.value) is float:
            written = ast.get_source_segment(text, node)
            if written and not math.isinf(node.value):
                cast("Any", node).value = _written(written)  # `_constant` takes a Fraction
    return tree.body


def operands(tree: ast.expr) -> list[Fraction]:
    """Return the numbers written in a parsed expression, as the calculator reads them.

    `0xFF` is 255 and `1e3` is 1000; the digits of `max(123,456)` are 123 and 456.
    """
    return [
        Fraction(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and type(node.value) is not bool
        and isinstance(node.value, (int, Fraction))
    ]


def _grouped(text: str, separator: str) -> str:
    """Put `separator` between groups of three digits in the whole part of `text`."""
    if not separator or "e" in text:
        return text
    sign, digits = ("-", text[1:]) if text.startswith("-") else ("", text)
    whole, point, fraction = digits.partition(".")
    return f"{sign}{int(whole):,}".replace(",", separator) + point + fraction


def operations(
    config: FormatConfig | None = None, *, work_out: Callable[[str], str]
) -> list[Operation]:
    """Return `calculate`, writing answers as `config` says (groups of three by default).

    `work_out` returns the answer of an expression, or raises a `CalcError` that says why not.
    """
    separator = (config or FormatConfig()).thousands_separator

    def calculate(args: dict[str, Any]) -> Result:
        expression = str(args["expression"]).strip()
        try:
            value = work_out(expression)
        except CalcError as exc:
            step = _SAID["again"] if isinstance(exc, UnreadableError) else wording.TELL_OWNER
            reason = _SAID["not_worked_out"].format(expression=expression, why=exc)
            return Result(wording.line(wording.FAILED, reason, step), ok=False)
        return Result(f"{expression} = {_grouped(value, separator)}")

    def prepare(args: dict[str, Any]) -> dict[str, Any]:
        """Refuse once a sum whose numbers no one gave the model: it made them up (#89).

        Only a nudge, so a sum that cannot be read is left to fail on its own, as it would.

        Raises:
            OperationNudgeError: a number with 3 or more significant digits is in no source,
                and this sum was not refused in an earlier message of the model.
        """
        request = current_request()
        if request is None:
            return args
        try:
            tree = _parse(str(args["expression"]).strip())
        except CalcError, RecursionError, ValueError:
            return args
        try:
            key = ast.dump(tree)
        except ValueError:  # a number too long for Python to write out: its text will do
            key = "".join(str(args["expression"]).split())  # whatever the spacing
        if request.unsourced(operands(tree)) and request.refuse_once(f"calculate:{key}"):
            raise OperationNudgeError(UNSOURCED)
        return args

    return [
        Operation.of(
            "calculate",
            calculate,
            prepare=prepare,
            answer_of=lambda text: text.rpartition(" = ")[2],
        )
    ]
