"""Where a sentence of a reply ends, so speech can start before the whole reply is written.

A sentence ends at `.`, `!` or `?` followed by white space, or at a line break. Every end found
here is also a sentence end for `jarvis.agent.claims_action`, so a reply cut at these points is
checked the same in pieces as whole. An abbreviation ("Dr.", "e.g.", "a.m."), an initial ("J.") or
a list number ("1.") does not end a sentence, except "a.m." and "p.m." at the end of a line.
"""

import re

MAX_SPOKEN_CHARS = 2000
MIN_FIRST_CLAUSE_CHARS = 24  # a clause shorter than this is not worth a sound of its own

_END = re.compile(r"(?<=[.!?])\s+|\n+")
# A comma, semicolon or colon with space after ("1,000" and "7:30" have none), or a dash that
# sets off a clause: an em dash, or an en dash with space on both sides, once the word after it
# has begun. An unspaced en dash, or one before a figure, is a range said "to" (`speakable`).
_CLAUSE_END = re.compile(r"[,;:](?=\s)|(?:\u2014|(?<=\s)\u2013(?=\s))(?=\s*[^\W\d_])")
# A subtraction operand can end in emphasis or inline-code marks.
_TERM_BEFORE_DASH = re.compile(r"(?:(?<![A-Za-z])[A-Za-z]|[\d)])[*_`]*\s*$")
_ABBREVIATIONS = frozenset(
    {
        "mr.",
        "mrs.",
        "ms.",
        "dr.",
        "prof.",
        "st.",
        "sr.",
        "jr.",
        "vs.",
        "etc.",
        "e.g.",
        "i.e.",
        "approx.",
        "no.",
        "fig.",
        "ft.",
        "mt.",
        "inc.",
        "ltd.",
        "co.",
        "a.m.",
        "p.m.",
    }
)
_TIMES = frozenset({"a.m.", "p.m."})  # a line may end on them


def _real_end(text: str, end: int, *, line_end: bool) -> bool:
    """Return False when the full stop before `end` belongs to an abbreviation or a number.

    `line_end` says a line break follows, where "a.m." and "p.m." do end the sentence.
    """
    if text[end - 1] != ".":
        return True
    begin = end
    while begin > 0 and not text[begin - 1].isspace():
        begin -= 1  # back to the word's start only: a search from 0 made long replies slow
    word = text[begin:end].lower()
    word = word.lstrip("(\"'")
    if word in _ABBREVIATIONS:
        return line_end and word in _TIMES
    stem = word.rstrip(".")
    return not (stem.isdigit() or (len(stem) == 1 and stem.isalpha()))


def sentence_end(text: str, start: int = 0) -> int | None:
    """Return the index just past the first complete sentence at or after `start`, or None.

    The index points at the white space that follows the sentence, so `text[start:end]` is the
    sentence with no trailing space. A sentence is complete only once the white space after it
    has arrived, so a reply still being written never splits "3." from ".5".
    """
    for match in _END.finditer(text, start):
        end = match.start()
        while end > start and text[end - 1].isspace():
            end -= 1  # a line break after spaces: they are not the sentence's
        if (
            end > start
            and text[start:end].strip()
            and _real_end(text, end, line_end="\n" in match.group())
        ):
            return end
    return None


def _opened(text: str) -> bool:
    """Whether `text` ends inside brackets or quotes that are not closed yet."""
    return (
        text.count("(") > text.count(")")
        or text.count("[") > text.count("]")
        or text.count("\u201c") > text.count("\u201d")
        or text.count('"') % 2 == 1
    )


def first_clause_end(text: str, start: int = 0) -> int | None:
    """Return the index just past the first clause break at or after `start`, or None.

    A clause break is a comma, semicolon or colon followed by white space, or a dash that sets
    off a clause (`_CLAUSE_END`), once at least `MIN_FIRST_CLAUSE_CHARS` of text precede it. Not
    right after a digit (a list of figures, a range), and not inside brackets or quotes. An
    en dash after a variable or closing parenthesis may be subtraction once more text arrives.
    Speaking a long first sentence from its first clause lets the first words start sooner.
    `text[start:end]` ends with the break.
    """
    for match in _CLAUSE_END.finditer(text, start):
        before = text[start : match.start()]
        if (
            len(before.strip()) + 1 >= MIN_FIRST_CLAUSE_CHARS
            and not before.rstrip()[-1:].isdigit()
            and not (match[0] == "\u2013" and _TERM_BEFORE_DASH.search(before))
            and not _opened(before)
        ):
            return match.end()
    return None


def split_sentences(text: str) -> list[str]:
    """Return `text` as its sentences, each without surrounding white space."""
    pieces: list[str] = []
    start = 0
    while (end := sentence_end(text, start)) is not None:
        pieces.append(text[start:end].strip())
        start = end
    rest = text[start:].strip()
    return [*pieces, rest] if rest else pieces


# A model that loops writes one sentence, or one group of sentences, again and again and never
# ends its reply: the reply limit does. Words with a refrain (a song, a poem, a list) repeat lines
# too, even many times in a row, but they end, so only a reply the limit cut can have looped, and
# only when it repeats right up to that cut (#70).
MAX_SAME_RUN = 4  # copies of a sentence or group kept from the run a cut reply ended in
MAX_RUN_SENTENCES = 12  # the longest group of sentences whose copies in a row are a loop
MIN_LOOP_CHARS = 8  # shorter groups ("Ha.", "No.") may come back on purpose


def _same(key: str, earlier: str, *, last: bool) -> bool:
    """Whether `key` copies `earlier`; the last sentence of a cut reply may be cut mid-way."""
    return key == earlier or (last and bool(key) and earlier.startswith(key))


def _tail_run(keys: list[str]) -> tuple[int, int] | None:
    """Return the size and first index of the run of copies the sentences in `keys` end in.

    The run is the longest stretch at the end that repeats one group of up to
    `MAX_RUN_SENTENCES` sentences, at least `MIN_LOOP_CHARS` long together, more than
    `MAX_SAME_RUN` times; the smallest such group wins. None when there is no such run.
    """
    last = len(keys) - 1
    for size in range(1, min(MAX_RUN_SENTENCES, len(keys) // (MAX_SAME_RUN + 1)) + 1):
        matched = 0
        while matched + size <= last and _same(
            keys[last - matched], keys[last - matched - size], last=matched == 0
        ):
            matched += 1
        begin = last - matched - size + 1
        if matched + size <= MAX_SAME_RUN * size:
            continue
        if len("".join(keys[begin : begin + size])) >= MIN_LOOP_CHARS:
            return size, begin
    return None


def looped_at(text: str) -> int | None:
    """Return where a reply that may have looped starts to repeat itself too often, or None.

    It does when its sentences end in more than `MAX_SAME_RUN` copies in a row of one sentence or
    group of sentences (`MAX_RUN_SENTENCES`), the last copy perhaps cut mid-way: the answer is the
    start of the first copy past `MAX_SAME_RUN`. Repeats anywhere earlier never count, so a reply
    that goes on to new words after a refrain is whole. Only a reply the reply limit cut can have
    looped: the caller asks only of that one, or holds back speech it would rather not say yet.
    """
    keys: list[str] = []
    starts: list[int] = []
    start, whole = 0, f"{text} "
    while (end := sentence_end(whole, start)) is not None:
        keys.append(" ".join(whole[start:end].split()).casefold())
        starts.append(start)
        start = end
    if rest := " ".join(whole[start:].split()).casefold():
        keys.append(rest)  # the words after the last sentence end: a cut reply stops mid-way
        starts.append(start)
    run = _tail_run(keys)
    if run is None:
        return None
    size, begin = run
    return len(whole[: starts[begin + MAX_SAME_RUN * size]].rstrip())
