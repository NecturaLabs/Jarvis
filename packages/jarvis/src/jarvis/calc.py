"""The calculator: works out an arithmetic expression exactly, so a sum is never guessed.

The model turns a sum the owner asked for, in whatever words, into an expression; this works it
out. Only arithmetic is read: numbers, + - * / // % **, brackets, a few named functions and
constants. The text is parsed into Python's syntax tree and walked here,
never run: a name, attribute, call or value outside that list is refused before anything is
worked out. Sums are kept as exact fractions, a decimal read from the digits written (0.1 + 0.2 is
0.3); a square root, logarithm or other function that has no exact value gives a float. Every step
is bounded, so no expression can hang Jarvis or fill its memory.
"""

import ast
import math
import re
from decimal import Decimal, localcontext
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
UNSOURCED = (
    "the numbers in that sum are not in what the user said or wrote, in a tool result or earlier"
    " in the conversation. If the user said them in words or showed them in a picture, make the"
    " same call again; if not, don't work out numbers you made up"
)
MAX_NODES = _MOST["nodes"]  # numbers, signs and calls in one expression
MAX_DEPTH = _MOST["brackets"]  # brackets inside brackets
MAX_BITS = _MOST["bits"]  # the size of an exact number (about 30,000 digits)
MAX_EXPONENT = _MOST["exponent"]
NEAR_ONE = (Fraction(1, 2), Fraction(2))  # where a logarithm is worked out from the distance to 1
MAX_FACTORIAL = _MOST["factorial"]
SIGNIFICANT = 10  # digits in an answer that is not a whole number
EXACT_DIGITS = 20  # a whole number up to this long is given in full
SNAP_ULPS = 4  # a sin, cos or tan this close to a whole number is that number
SNAP_LIMIT = 1e-9  # ...however large the argument

type Number = Fraction | float


class CalcError(ValueError):
    """The expression is not arithmetic, or cannot be worked out; the message says why."""


class UnreadableError(CalcError):
    """The expression is written in a way that cannot be read; writing it again can fix that."""


def _real(value: float) -> float:
    if isinstance(value, complex) or math.isnan(value):
        msg = _SAID["not_real"]
        raise CalcError(msg)
    if math.isinf(value):
        msg = _SAID["large"]
        raise CalcError(msg)
    return value


def _checked(value: Number) -> Number:
    if isinstance(value, Fraction):
        if max(value.numerator.bit_length(), value.denominator.bit_length()) > MAX_BITS:
            msg = _SAID["large"]
            raise CalcError(msg)
        return value
    return _real(value)


def _whole(value: Number, what: str) -> int:
    if isinstance(value, Fraction) and value.denominator == 1:
        return value.numerator
    if isinstance(value, float) and value.is_integer():
        return int(value)
    msg = _SAID["whole"].format(what=what)
    raise CalcError(msg)


def _float_call(function: Callable[..., float], *args: Number) -> float:
    try:
        value = function(*(float(arg) for arg in args))
    except OverflowError as exc:
        msg = _SAID["large"]
        raise CalcError(msg) from exc
    except ValueError as exc:  # math domain error
        msg = _SAID["not_real"]
        raise CalcError(msg) from exc
    return _real(value)


def _sqrt(x: Number) -> Number:
    if x < 0:
        msg = _SAID["root"]
        raise CalcError(msg)
    if isinstance(x, Fraction):
        top, bottom = math.isqrt(x.numerator), math.isqrt(x.denominator)
        if top * top == x.numerator and bottom * bottom == x.denominator:
            return Fraction(top, bottom)
    return _float_call(math.sqrt, x)


def _log(x: Number, base: Number | None = None) -> Number:
    if x <= 0 or (base is not None and (base <= 0 or base == 1)):
        msg = _SAID["log"]
        raise CalcError(msg)
    if base is None:
        return _real(_ln(x))
    below = _ln(base)
    if below == 0:
        msg = _SAID["base"]
        raise CalcError(msg)
    if isinstance(x, Fraction) and isinstance(base, Fraction):
        exact = _exact_log(x, base)
        if exact is not None:
            return exact
    return _real(_ln(x) / below)


def _ln(x: Number) -> float:
    """The natural logarithm of a positive number, a fraction of any size (math.log takes integers).

    Near 1 it is worked out from the distance to 1, which a difference of two logarithms loses.
    """
    if isinstance(x, float):
        return math.log(x)
    low, high = NEAR_ONE
    if low < x < high:
        return math.log1p(float(x - 1))
    return math.log(x.numerator) - math.log(x.denominator)


def _exact_log(x: Fraction, base: Fraction) -> Fraction | None:
    """Return the logarithm when it is a whole number (log10 of 1000 is exactly 3)."""
    guess = round(_ln(x) / _ln(base))
    size = max(base.numerator.bit_length(), base.denominator.bit_length())
    if abs(guess) > MAX_EXPONENT or size * abs(guess) > MAX_BITS:  # as `_power` bounds it
        return None
    return Fraction(guess) if base**guess == x else None


def _factorial(n: Number) -> Number:
    whole = _whole(n, "a factorial")
    if whole < 0:
        msg = _SAID["factorial"]
        raise CalcError(msg)
    if whole > MAX_FACTORIAL:
        msg = _SAID["large_factorial"].format(most=MAX_FACTORIAL)
        raise CalcError(msg)
    return Fraction(math.factorial(whole))


def _round(x: Number, places: Number | None = None) -> Number:
    digits = 0 if places is None else _whole(places, "rounding")
    if not 0 <= digits <= _MOST["places"]:
        msg = _SAID["places"].format(most=_MOST["places"])
        raise CalcError(msg)
    # Half away from zero, as calculators round: round(2.5) is 3, not Python's 2.
    scale = Fraction(10) ** digits
    whole = math.floor(abs(Fraction(x)) * scale + Fraction(1, 2))
    return Fraction(whole if x >= 0 else -whole) / scale


def _floor(x: Number) -> Number:
    return Fraction(math.floor(x))


def _ceil(x: Number) -> Number:
    return Fraction(math.ceil(x))


def _abs(x: Number) -> Number:
    return abs(x)


def _min(*values: Number) -> Number:
    return min(values)


def _max(*values: Number) -> Number:
    return max(values)


def _float_function(function: Callable[[float], float]) -> Callable[[Number], Number]:
    def call(x: Number) -> Number:
        return _float_call(function, x)

    return call


def _snapped(value: float, argument: float) -> Number:
    """Return the whole number `value` is within a few ulps of, else `value`.

    The ulps are the argument's own (sin(pi) is 1.2e-16 because pi is a float), never more than
    SNAP_LIMIT: a result that small beside a huge argument is not rounding noise.
    """
    nearest = round(value)
    if abs(value - nearest) <= min(SNAP_ULPS * math.ulp(argument), SNAP_LIMIT):
        return Fraction(nearest)
    return value


def _trigonometric(function: Callable[[float], float]) -> Callable[[Number], Number]:
    def call(x: Number) -> Number:
        value = _float_call(function, x)
        return _snapped(value, float(x))

    return call


_cos = _trigonometric(math.cos)


def _tan(x: Number) -> Number:
    if _cos(x) == 0:
        msg = _SAID["undefined"]
        raise CalcError(msg)
    return _trigonometric(math.tan)(x)


def _log10(x: Number) -> Number:
    return _log(x, Fraction(10))


def _calculator_log(x: Number, base: Number | None = None) -> Number:
    """`log`: to `base`, else to base 10 as on a calculator (`ln` is the natural logarithm)."""
    return _log(x, Fraction(10) if base is None else base)


def _log2(x: Number) -> Number:
    return _log(x, Fraction(2))


_FUNCTIONS: dict[str, tuple[Callable[..., Number], int, int]] = {
    # name: (function, fewest arguments, most arguments)
    "sqrt": (_sqrt, 1, 1),
    "abs": (_abs, 1, 1),
    "round": (_round, 1, 2),
    "floor": (_floor, 1, 1),
    "ceil": (_ceil, 1, 1),
    "log": (_calculator_log, 1, 2),
    "ln": (_log, 1, 1),
    "log10": (_log10, 1, 1),
    "log2": (_log2, 1, 1),
    "exp": (_float_function(math.exp), 1, 1),
    "sin": (_trigonometric(math.sin), 1, 1),
    "cos": (_cos, 1, 1),
    "tan": (_tan, 1, 1),
    "radians": (_float_function(math.radians), 1, 1),
    "degrees": (_float_function(math.degrees), 1, 1),
    "factorial": (_factorial, 1, 1),
    "min": (_min, 1, 20),
    "max": (_max, 1, 20),
}
_CONSTANTS: dict[str, Number] = {"pi": math.pi, "e": math.e, "tau": math.tau}


def _power(base: Number, exponent: Number) -> Number:
    if isinstance(base, Fraction) and isinstance(exponent, Fraction) and exponent.denominator == 1:
        power = exponent.numerator
        size = max(base.numerator.bit_length(), base.denominator.bit_length())
        if abs(power) > MAX_EXPONENT or size * abs(power) > MAX_BITS:
            msg = _SAID["large"]
            raise CalcError(msg)
        if base == 0 and power < 0:
            msg = _SAID["zero"]
            raise CalcError(msg)
        return base**power
    if base < 0 and not float(exponent).is_integer():
        msg = _SAID["power"]
        raise CalcError(msg)
    return _float_call(math.pow, base, exponent)


def _divide(op: ast.operator, left: Number, right: Number) -> Number:
    if right == 0:
        msg = _SAID["zero"]
        raise CalcError(msg)
    if isinstance(op, ast.Div):
        return left / right
    if isinstance(op, ast.FloorDiv):
        whole = left // right  # an int from two fractions, which is not a `Number`
        return Fraction(whole) if isinstance(whole, int) else whole
    return left % right


def _binary(op: ast.operator, left: Number, right: Number) -> Number:
    if isinstance(op, ast.Pow):
        return _power(left, right)
    if isinstance(op, ast.Div | ast.FloorDiv | ast.Mod):
        return _divide(op, left, right)
    if isinstance(left, float) or isinstance(right, float):
        left, right = float(left), float(right)
    if isinstance(op, ast.Add):
        return left + right
    if isinstance(op, ast.Sub):
        return left - right
    return left * right


def _call(node: ast.Call) -> Number:
    name = ast.unparse(node.func)
    if name not in _FUNCTIONS:
        msg = _SAID["no_function"].format(name=repr(name))
        raise CalcError(msg)
    function, fewest, most = _FUNCTIONS[name]
    if not fewest <= len(node.args) <= most:
        msg = _SAID["takes"].format(name=name, fewest=fewest, most=most)
        raise CalcError(msg)
    return function(*(_value(arg) for arg in node.args))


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


def _constant(value: object) -> Number:
    if isinstance(value, Fraction):  # a decimal `_parse` read from its digits
        return _checked(value)
    if isinstance(value, bool) or not isinstance(value, int | float):  # True, False or None
        msg = _SAID["name"].format(name=repr(repr(value)))
        raise CalcError(msg)
    if isinstance(value, int):
        return _checked(Fraction(value))
    if math.isinf(value):
        msg = _SAID["large_number"]
        raise CalcError(msg)
    return _checked(Fraction(repr(value)))


def _value(node: ast.expr) -> Number:
    if isinstance(node, ast.Constant):
        return _constant(node.value)
    if isinstance(node, ast.Name) and node.id in _CONSTANTS:
        return _CONSTANTS[node.id]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
        operand = _value(node.operand)
        return -operand if isinstance(node.op, ast.USub) else operand
    if isinstance(node, ast.BinOp):
        return _checked(_binary(node.op, _value(node.left), _value(node.right)))
    if isinstance(node, ast.Call):
        return _checked(_call(node))
    msg = _SAID["name"].format(name=repr(ast.unparse(node)))
    raise CalcError(msg)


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


def _shown(value: Number) -> str:
    """Return the answer as people write it: whole, or to ten significant digits."""
    if isinstance(value, Fraction):
        if value.denominator == 1 and abs(value.numerator) < 10**EXACT_DIGITS:
            return str(value.numerator)
        with localcontext() as exact:  # Decimal, not str or float: no size limit of either
            exact.prec = SIGNIFICANT  # rounded here, and only once
            quotient = Decimal(value.numerator) / Decimal(value.denominator)
        text = format(quotient, f".{SIGNIFICANT}g")
    else:
        number = float(value)
        if number.is_integer() and abs(number) < 10**EXACT_DIGITS:
            return str(int(number))
        text = format(Decimal(repr(number)), f".{SIGNIFICANT}g")
    mantissa, _, power = text.partition("e")
    if "." in mantissa:
        mantissa = mantissa.rstrip("0").rstrip(".")
    return f"{mantissa}e{power}" if power else mantissa


def _grouped(text: str, separator: str) -> str:
    """Put `separator` between groups of three digits in the whole part of `text`."""
    if not separator or "e" in text:
        return text
    sign, digits = ("-", text[1:]) if text.startswith("-") else ("", text)
    whole, point, fraction = digits.partition(".")
    return f"{sign}{int(whole):,}".replace(",", separator) + point + fraction


def evaluate(expression: str) -> str:
    """Work out `expression` and return the answer as text.

    Raises:
        CalcError: it is not arithmetic, is too long or too big, or has no real answer (a
            division by zero, the square root of a negative number).
    """
    try:
        return _shown(_value(_parse(expression)))
    except CalcError:
        raise
    except RecursionError as exc:
        msg = _SAID["long"]
        raise CalcError(msg) from exc
    except ZeroDivisionError as exc:  # a float divided by a number that is 0 as one
        msg = _SAID["small"]
        raise CalcError(msg) from exc
    except (OverflowError, ValueError) as exc:  # a float past its range, or a Python size limit
        msg = _SAID["large"]
        raise CalcError(msg) from exc


def operations(
    config: FormatConfig | None = None, *, work_out: Callable[[str], str] | None = None
) -> list[Operation]:
    """Return `calculate`, writing answers as `config` says (groups of three by default).

    `work_out` stands in for `evaluate`, and raises what that raises.
    """
    work_out = work_out or evaluate
    separator = (config or FormatConfig()).thousands_separator

    def calculate(args: dict[str, Any]) -> Result:
        expression = str(args["expression"]).strip()
        try:
            value = work_out(expression)
        except CalcError as exc:
            step = (
                "Write it again correctly and call it again."
                if isinstance(exc, UnreadableError)
                else wording.TELL_OWNER
            )
            reason = f'"{expression}" could not be worked out: {exc}'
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
        Operation(
            "calculate",
            "Exact arithmetic, only for a sum the user requested or numbers a tool returned."
            " Never use invented numbers. Write it as an expression, numbers without commas:"
            " 48 * 31; 30 / 120 * 100 for a percentage; 15% * 80; 100 * (1 - 20%) for 20 percent"
            " off. n% is a percentage; use mod for the remainder. Has // ** ! mod sqrt"
            " round(x, places) log(x, base; 10 if none) ln sin cos tan min max pi e.",
            {
                "type": "object",
                "properties": {
                    "expression": {"type": "string", "minLength": 1, "maxLength": MAX_CHARS}
                },
                "required": ["expression"],
                "additionalProperties": False,
            },
            calculate,
            side_effect=False,
            prepare=prepare,
            answer_of=lambda text: text.rpartition(" = ")[2],
            spoken_summary=lambda args: f"work out {args.get('expression', 'that')}",
        )
    ]
