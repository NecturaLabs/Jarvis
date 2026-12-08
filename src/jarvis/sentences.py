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
        end = len(
            text[: match.start()].rstrip()
        )  # a line break after spaces: they are not the sentence's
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


# A model that loops writes one sentence, or one group of sentences, again and again until its
# reply limit. Words with a refrain repeat lines too, between others or a few times in a row, so
# a reply is cut only past these limits (#70).
MAX_SAME_RUN = 4  # copies of a sentence or group kept in a row ("Knock knock. Knock knock.")
MAX_RUN_SENTENCES = 12  # the longest group of sentences whose copies in a row are a loop
MAX_SAME_SENTENCE = 10  # copies of one sentence kept anywhere in a reply: a refrain's are fewer
MIN_LOOP_CHARS = 8  # shorter sentences ("Ha.", "No.") may come back on purpose


def _run_past_limit(keys: list[str]) -> int:
    """Return the size of the group the last sentence in `keys` copies once too often, or 0.

    The group is the last one to `MAX_RUN_SENTENCES` sentences, at least `MIN_LOOP_CHARS` long
    together, and the copy too many is the one ending at the last sentence.
    """
    last = len(keys) - 1
    for size in range(1, min(MAX_RUN_SENTENCES, len(keys) // (MAX_SAME_RUN + 1)) + 1):
        if keys[last] != keys[last - size]:
            continue
        group = keys[last - size + 1 :]
        if len("".join(group)) < MIN_LOOP_CHARS:
            continue
        span = size * (MAX_SAME_RUN + 1)
        if all(keys[last - n] == group[-1 - n % size] for n in range(span)):
            return size
    return 0


def looped_at(text: str) -> int | None:
    """Return where a reply starts to loop, or None.

    It loops at the start of the copy that makes more than `MAX_SAME_RUN` copies in a row of a
    sentence or a group of sentences (`MAX_RUN_SENTENCES`), and at a sentence said more than
    `MAX_SAME_SENTENCE` times in all. Sentences shorter than `MIN_LOOP_CHARS` never count on their
    own. The answer for a reply's start is the same as for the whole reply, so speech stopped
    there agrees with the reply as written.
    """
    keys: list[str] = []
    starts: list[int] = []
    counts: dict[str, int] = {}
    start, whole = 0, f"{text} "
    while (end := sentence_end(whole, start)) is not None:
        key = " ".join(whole[start:end].split()).casefold()
        keys.append(key)
        starts.append(start)
        if len(key) >= MIN_LOOP_CHARS:
            counts[key] = counts.get(key, 0) + 1
            if counts[key] > MAX_SAME_SENTENCE:
                return len(whole[:start].rstrip())
        if size := _run_past_limit(keys):
            return len(whole[: starts[len(keys) - size]].rstrip())
        start = end
    return None
