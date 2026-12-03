"""Where a call's target came from: the owner's words or text from outside (ADR 0042).

Once outside text has come into a request, a side-effecting call is refused in code when the thing
it acts on came from that text and not from the owner (`taken_from`), or, for a call with nothing
to compare (power, a volume level), when the owner did not ask for that effect (`asked_amount`).
Both are comparisons of values, never of phrasings: no list of commands or keywords is read, and a
value the owner said, in any words, is theirs.

Values are compared in a plain form: lower case, punctuation and the address's scheme dropped,
words split on single spaces. A value is looked for whole, never as part of a longer word.
"""

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

# Characters (in plain form) a value needs before it is compared: a shorter one is in any text.
MIN_VALUE = 4
PROSE_WORDS = 6  # a value of this many words is also looked for in runs of RUN_WORDS of them
RUN_WORDS = 4
RUN_CHARS = 20  # a run shorter than this is a few small words, which any text holds
MAX_KEPT = 200_000  # characters of outside text a request keeps to compare with, the newest

_SCHEME = re.compile(r"\b(?:https?|ftp)://(?:www\.)?|\bwww\.", re.IGNORECASE)
_NOT_WORD = re.compile(r"[\W_]+")
_SEPARATORS = re.compile(r"[\\/]")
_COUNT = re.compile(r"\d{1,9}")
_LINE = re.compile(r"(?P<path>.+?)(?P<mark>[:-])\d+(?P=mark) ")  # `path:12: text`, `path-12- text`
_COUNTED = re.compile(r"(?P<path>.+): \d+")  # `path: 3`, a search's count of matches
_DETAIL = re.compile(r"  \S.*| \((?:link|unreadable)\)")  # a listing's size and date, or a note


def plain(text: str) -> str:
    """Return `text` in the form values are compared in, with a space on both ends."""
    return f" {' '.join(_NOT_WORD.sub(' ', _SCHEME.sub(' ', text).casefold()).split())} "


def pieces(value: str) -> Iterator[str]:
    """Yield the parts of one argument value that must come from the owner, in plain form.

    The whole value; the last part of a path (`~/Documents/notes.txt`: `notes.txt`), since a model
    writes the folder it knows and the file a page named; and, for a long text, each run of
    `RUN_WORDS` words, since a model rewords little of what it copies. A part shorter than
    `MIN_VALUE` is left out.
    """
    whole = plain(value)
    if len(whole.strip()) >= MIN_VALUE:
        yield whole
    parts = [p for p in _SEPARATORS.split(value) if p.strip()]
    if len(parts) > 1 and len((last := plain(parts[-1])).strip()) >= MIN_VALUE:
        yield last
    words = whole.split()
    if len(words) >= PROSE_WORDS:
        for start in range(len(words) - RUN_WORDS + 1):
            run = " ".join(words[start : start + RUN_WORDS])
            if len(run) >= RUN_CHARS:
                yield f" {run} "


def taken_from(value: str, owner: str, outside: Iterable[tuple[str, str]]) -> str:
    """Return the origin of the outside text `value` came from, or "" when it did not.

    `value` came from outside text when a part of it (`pieces`) is in some text of `outside` (pairs
    of origin and text) and that part is not in the owner's own words: a part the owner said is
    theirs wherever else it is written too.
    """
    said = plain(owner)
    texts = [(origin, plain(text)) for origin, text in outside]
    for part in pieces(value):
        if part in said:
            continue
        for origin, text in texts:
            if part in text:
                return origin
    return ""


def counts_in(words: str) -> set[int]:
    """Return the numbers the owner said as digits: `30`, `30%`, `30,`; none inside an address.

    A bare `10` is both `10` and `-10` (a level is said without a sign, "down by 10" is a
    negative one); `+10` is only `10` and `-10` only `-10`, so a sign the owner said is kept.
    """
    found: set[int] = set()
    for token in words.split():
        if "/" in token or "." in token.strip(".,;:!?)("):
            continue  # an address, a version or a decimal: not an amount to set
        bare = token.strip(".,;:!?()[]\"'").removesuffix("%")
        sign = bare[:1] if bare[:1] in "+-" else ""
        if _COUNT.fullmatch(bare.removeprefix(sign)):
            number = int(bare.removeprefix(sign))
            if sign != "-":
                found.add(number)
            if sign != "+":
                found.add(-number)
    return found


def asked_amount(amounts: Iterable[int], words: str) -> bool:
    """Whether a call has amounts and the owner said every one of them.

    A volume of 30 is the owner's when they said "30", whenever in the request, whatever else they
    said; digits only, since no list of number words is kept for every language. A call with no
    amount (power, mute) has nothing the owner could have said.
    """
    wanted = set(amounts)
    return bool(wanted) and wanted <= counts_in(words)


def repeats(args: dict[str, object], earlier: Iterable[dict[str, object]], words: str) -> bool:
    """Whether a call only does again what the owner's request already ran, before outside text.

    Some earlier call of the tool had the same non-numeric arguments (the action, mute), and each
    number of this call is the number of the same argument in an earlier call, or one the owner
    said (`counts_in`). A call with no arguments reads and changes nothing, so it is a repeat.
    """
    if not args:
        return True
    numbers, rest = split_numbers(args)
    said = counts_in(words)
    for call in earlier:
        before, same = split_numbers(call)
        if same == rest and all(v in said or before.get(k) == v for k, v in numbers.items()):
            return True
    return False


def split_numbers(args: dict[str, object]) -> tuple[dict[str, int], dict[str, object]]:
    """Return the integer arguments of a call and, apart, the others (an action, mute)."""
    numbers = {k: v for k, v in args.items() if isinstance(v, int) and not isinstance(v, bool)}
    return numbers, {k: v for k, v in args.items() if k not in numbers}


def printed_paths(tool: str, text: str) -> set[str]:
    """Return, in plain form, the paths and names a listing (`list_dir`, `search_files`) printed.

    Read from the listing's own lines: a folder's entries (`- name/`, `- name  size  when`) and a
    search's files (`path`, `path: 3`, and the path before the `:12:` of a matching line). What
    follows a line number is a file's text and is not read, nor is a line around a match. For each
    path its last part is printed too, as a model writes the folder it knows.
    """
    found: set[str] = set()
    for number, line in enumerate(text.splitlines()):
        if number == 0 or not line.strip() or line == "--" or line.startswith(("… ", "(")):
            continue  # the heading, a separator, the notes at the end
        if tool == "list_dir":
            if not line.startswith("- "):
                continue
            path = _DETAIL.split(line[2:], maxsplit=1)[0].removesuffix("/")
        elif match := _LINE.match(line):
            if match["mark"] == "-":
                continue  # a line around a match is a file's text
            path = match["path"]
        else:
            path = match["path"] if (match := _COUNTED.fullmatch(line)) else line
        for part in (path, *_SEPARATORS.split(path)[-1:]):
            if len(name := plain(part).strip()) >= MIN_VALUE:
                found.add(name)
    return found


def listed(value: str, printed: Iterable[str]) -> bool:
    """Whether a path (or the last part of one) is one a listing printed (`printed_paths`)."""
    return any(plain(part).strip() in printed for part in (value, _SEPARATORS.split(value)[-1]))
