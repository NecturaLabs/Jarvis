"""Making a reply sayable: the words a voice can speak, from text written to be read."""

import re

from jarvis.sentences import MAX_SPOKEN_CHARS

_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_MD_EMPHASIS = re.compile(r"(\*{1,3}|`+|(?<!\w)_{1,3})(\S(?:.*?\S)?)\1(?!\w)")
_MD_LINE_MARK = re.compile(r"^\s{0,3}(?:#{1,6}|[-*+]|\d+[.)]|>)\s+", re.MULTILINE)
_NOT_SPOKEN = re.compile(r"[\U0001F000-\U0001FAFF☀-➿️‍]")
_WEB_ADDRESS = re.compile(
    r"https?://(?:www\.)?([^\s/?#)\]>]+)[^\s)\]>]*?(?=[.,;:!?]*(?:[\s)\]>]|$))"
)
_FENCE = re.compile(r"^[ \t]*(?:```|~~~).*$", re.MULTILINE)
_TABLE_RULE = re.compile(
    r"^[ \t]*\|?[ \t]*:?-{2,}:?[ \t]*(?:\|[ \t]*:?-{2,}:?[ \t]*)*\|?[ \t]*$", re.MULTILINE
)
_TABLE_ROW = re.compile(r"^[ \t]*\|(.+?)\|?[ \t]*$", re.MULTILINE)
# The unit signs Jarvis's own tools write after a number, as the words a voice should say: the
# speech engine spells the signs out letter by letter ("k m slash h").
_UNIT_WORDS = {
    "°C": "degrees Celsius",
    "°F": "degrees Fahrenheit",
    "°": "degrees",
    "km/h": "kilometres per hour",
    "m/s": "metres per second",
    "mph": "miles per hour",
    "mm": "millimetres",
    "km": "kilometres",
    "KB": "kilobytes",
    "MB": "megabytes",
    "GB": "gigabytes",
    "TB": "terabytes",
    "KB/s": "kilobytes per second",
    "MB/s": "megabytes per second",
    "GB/s": "gigabytes per second",
    "Mbit/s": "megabits per second",
    "Gbit/s": "gigabits per second",
}
_SIGNS = "|".join(re.escape(sign) for sign in sorted(_UNIT_WORDS, key=len, reverse=True))
# Where a figure with its unit sign ends, as lookbehinds (a lookbehind needs one width each).
_AFTER_FIGURE = (
    "|".join(f"(?<=\\d{sign})" for sign in map(re.escape, _UNIT_WORDS))
    + "|(?<=[\\d%°])|(?<=[aApP]\\.[mM]\\.)|(?<=\\d[aApP][mM])"
)
_AFTER_SPACED_FIGURE = (
    "|".join(f"(?<=\\d {sign})" for sign in map(re.escape, _UNIT_WORDS))
    + "|(?<=°[CF])|(?<=\\d [aApP][mM])"
)
_NUMBER = r"\d+(?:[.,]\d+)*"
# An en dash read "to" where a figure touches it: after a figure, a time or a unit sign, or before
# a figure or a currency sign, spaced or not (Open 9am to 5pm, $5 to $10, -5 to -3, 5 km to 10 km).
_RANGE = re.compile(
    rf"(?:{_AFTER_FIGURE})[\u2012\u2013](?=[\w$€£\u2212+-])"
    r"|(?<=[\w°%])[\u2012\u2013](?=[$€£]|[\u2212+-]?\d)"
    rf"|(?:{_AFTER_FIGURE}|{_AFTER_SPACED_FIGURE})\s?[\u2012\u2013]\s?(?=[$€£\u2212+-]?\d)"
)
# An unspaced en dash between two capitalised words (Mon to Fri, Paris to London); between plain
# words it is a pause.
_NAMES = re.compile(r"\b([A-Z][^\W\d_]*)[\u2012\u2013]([A-Z][^\W\d_]*)")
# A hyphen between two figures with a unit sign or a percent after (5-10 km, 10-20%); a date, a
# version or an address range (more than two parts) is read as written.
_FIGURE = r"\d+(?:[.,]\d+)?"  # one figure; a dotted or dashed run of them is a date or a version
_HYPHEN_RANGE = re.compile(
    rf"(?<![\w.,:/+\-\u2212$€£])({_FIGURE})-({_FIGURE})(?![.,\-]\d)"
    rf"(?=\s?(?:{_SIGNS})(?![\w/°])|%)"
)
# A dash that takes one thing from another in a sum ends in "=" (3 - 2 = 1).
_TERM = r"(?:[\d.,()]+|[A-Za-z]\b)"
_MINUS = re.compile(
    rf"(?:(?<=[\d)])|(?<=(?<![A-Za-z])[A-Za-z]))\s?[\u2012\u2013]\s?(?={_TERM}(?:\s*[-+*/\u00d7\u00f7\u2212\u2013]\s*{_TERM})*\s*=)"
)
# A long dash anywhere, or a hyphen set off by spaces between words (between numbers it is a minus).
# The spaces before it are taken once (`*+`): shared out anew, a long gap would take seconds.
_DASH = re.compile(r"(?:\s*+,)?\s*+[\u2012-\u2015]\s*|(?<=[^\d\s]),?\s+-{1,2}\s+(?=\D)")
_MINUS_BEFORE = re.compile(r"(?<!\w)(\d*)([A-Za-z])$")
_MINUS_AFTER = re.compile(r"\d*[A-Za-z](?![\w'])")
_ARROW = re.compile(r"\s*(?:\u2192|->)\s*")
_ABOUT = re.compile(r"(?<![\w/])~(?=\d)")
_ABOUT_TILDE = re.compile(r"\b(about\s+)~(?=\d)", re.IGNORECASE)
_UNIT = re.compile(rf"(?<![\w.])({_NUMBER})\s?({_SIGNS})(?![\w/°])")
_SINGULAR = re.compile(
    r"^(degree|kilometre|metre|mile|millimetre|kilobyte|megabyte|gigabyte|terabyte"
    r"|megabit|gigabit)s"
)
_QUESTION_MARKS = re.compile(r"[\[\]()`*_]")
# A currency sign before its figure: espeak-ng reads "$50" as "dollar fifty".
CENT_DIGITS = 2  # "$4.99": dollars and cents, said "4 dollars 99"
_CURRENCY_WORDS = {"$": ("dollar", "dollars"), "€": ("euro", "euros"), "£": ("pound", "pounds")}
_CURRENCY = re.compile(
    r"(?<![\w$€£])([$€£])\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?"
    r"(?:\s?(thousand|million|billion|trillion)\b)?(?![\d.,]\d)"
)
# What a voice spells out sign by sign: a path, a file name, a hash, an ID. A path or a file is
# said as its name's words ("~/Music/mix-2026-11-28.wav" as "mix"); a hash or an ID is left out.
# A bare file name is one of these types; "Node.js" or "Next.js" is a name, so script types count
# only inside a path.
_FILE_TYPES = (
    "wav|ogg|mp3|flac|m4a|aac|opus|py|json|yaml|yml|toml|md|txt|csv|xlsx|xls|pdf|png|jpg|jpeg"
    "|gif|webp|svg|log|sql|sh|bash|zsh|java|rb|php|html|css|lock|tar|gz|zip|db|sqlite|onnx|bin"
    "|ini|conf|cfg|xml|docx|pptx|mp4|mkv|webm|desktop|service"
)
_PATH = re.compile(
    rf"(?<![\w/~.])(?:~|\.{{1,2}})?/(?:[\w.+-]+/)*([\w+-]+(?:\.[\w+-]+)*)"
    rf"|(?<![\w/.])([\w+-]+(?:\.[\w+-]+)*)\.(?:{_FILE_TYPES})(?![\w/])",
    re.IGNORECASE,
)
_UUID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.IGNORECASE)
_HASH = re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,64}\b", re.IGNORECASE)
_NAME_WORDS = re.compile(r"[^\W\d_]+")
_LEFT_GAP = re.compile(r"[ \t]+(?=[,.;:!?])|(?<=[ \t])[ \t]+")  # where a left-out word was
_FILE_TYPE = re.compile(rf"\.(?:{_FILE_TYPES}|js|jsx|ts|tsx|mjs|rs|go|c|h|cpp)$", re.IGNORECASE)


def _unit_words(found: re.Match[str]) -> str:
    number, words = found.group(1), _UNIT_WORDS[found.group(2)]
    return f"{number} {_SINGULAR.sub(r'\1', words) if number == '1' else words}"


def _is_term(before: str) -> bool:
    """Whether the text ends in a letter standing for a number ("x", "3x").

    A capital counts only after no word: after a word it is a name ("Vitamin C", "Option B"),
    and a dash after it is a pause.
    """
    term = _MINUS_BEFORE.search(before)
    if term is None:
        return False
    digits, letter = term.groups()
    if digits or letter.islower():
        return True
    earlier = before[: term.start()].rstrip()
    return not earlier or not earlier[-1].isalnum()


def _pause(found: re.Match[str]) -> str:
    """Return a dash as a pause; a spaced hyphen between single-letter terms is a minus."""
    before, after = found.string[: found.start()], found.string[found.end() :]
    if "-" in found.group() and _is_term(before) and _MINUS_AFTER.match(after):
        return found.group()
    return " " if before.endswith((".", ",", ";", ":", "!", "?")) else ", "


def _money(found: re.Match[str]) -> str:
    """Return a sum of money as words after its figure.

    "$4.99" is "4 dollars 99", "$1" is "1 dollar" and "$2.5 million" is "2.5 million dollars".
    """
    one, many = _CURRENCY_WORDS[found.group(1)]
    whole, part, scale = found.group(2), found.group(3), found.group(4)
    if scale:
        figure = f"{whole}.{part}" if part else whole
        return f"{figure} {scale} {many}"
    word = one if whole == "1" else many
    if part and len(part) == CENT_DIGITS:
        return f"{whole} {word}" if part == "00" else f"{whole} {word} {part}"
    return f"{whole}.{part} {many}" if part else f"{whole} {word}"


def _named(found: re.Match[str]) -> str:
    """Return a path or a file as the words of its name, without its type."""
    name = _FILE_TYPE.sub("", found.group(1) or found.group(2) or "")
    return " ".join(_NAME_WORDS.findall(name))


def _table_row(found: re.Match[str]) -> str:
    return ", ".join(cell.strip() for cell in found.group(1).split("|") if cell.strip())


def speakable(text: str) -> str:
    """Return a reply as the words a voice can say, lines joined as sentences.

    Markdown marks, emoji, code fences and a table's rules are left out; a table row is read
    cell by cell and a web address as its site. A dash becomes a pause (between figures, or
    capitalised names, "to"; in a sum, "minus"), and a unit sign after a number its word, since
    the speech engine runs on over the first and spells out the second.
    """
    text = _MD_LINK.sub(r"\1", text[:MAX_SPOKEN_CHARS])
    text = _WEB_ADDRESS.sub(r"\1", text)
    text = _LEFT_GAP.sub("", _HASH.sub("", _UUID.sub("", _PATH.sub(_named, text))))
    text = _TABLE_RULE.sub("", _FENCE.sub("", text))
    text = _TABLE_ROW.sub(_table_row, text)
    text = _MD_LINE_MARK.sub("", text)
    for _ in range(3):
        text = _MD_EMPHASIS.sub(r"\2", text)
    text = _NOT_SPOKEN.sub("", text)
    text = _RANGE.sub(" to ", _MINUS.sub(" minus ", text))
    text = _NAMES.sub(r"\1 to \2", _HYPHEN_RANGE.sub(r"\1 to \2", text))
    text = _UNIT.sub(_unit_words, text)  # a range before its unit signs
    text = _CURRENCY.sub(_money, text)
    text = _ARROW.sub(" to ", text)
    text = _ABOUT.sub("about ", _ABOUT_TILDE.sub(r"\1", _DASH.sub(_pause, text)))
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    joined = " ".join(line if line[-1] in ".!?:;," else f"{line}." for line in lines[:-1])
    return f"{joined} {lines[-1]}".strip() if lines else ""
