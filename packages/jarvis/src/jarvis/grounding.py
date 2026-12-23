"""Where a call's target came from: the owner's words or text from outside (ADR 0042).

Once outside text has come into a request, a side-effecting call is refused in code when the thing
it acts on came from that text and not from the owner (`taken_from`), or, for a call with nothing
to compare (power, a volume level), when the owner did not say that effect (`owns_effect`). A
request set for later is the owner's when at least half its words are words they said (`owned`),
with any short ending (`same_word`), and the page's when a word they did not say is in its text
(`word_from`).
All are comparisons of values, never of phrasings: no list of commands or keywords is read, and a
value the owner said, in any words, is theirs.

Values are compared in a plain form: letters folded to one form (compatibility decomposition, no
combining marks, format or control characters, lower case), punctuation and the address's scheme
dropped, words split on single spaces. A value is looked for whole, never as part of a longer word.
Both sides are folded alike, so a zero width space, a soft hyphen, a full-width or mathematical
letter or an accent in a page's copy does not hide it. A look-alike from another script (a Cyrillic
"o") is not folded to the Latin letter: a gap ADR 0042 names.
"""

import re
import unicodedata
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from jarvis.operations import Heard, Request

_COMPARED: Final[dict[str, Any]] = contract.GATE["compared"]
# Characters (in plain form) a value needs before it is compared: a shorter one is in any text.
MIN_VALUE: Final[int] = _COMPARED["characters"]
# A value of this many words or more is also looked for in runs of this many.
RUN_WORDS: Final[int] = _COMPARED["words"]
# Characters of outside text a request keeps to compare with, the newest.
MAX_KEPT: Final[int] = _COMPARED["kept"]
# The same on the user's own PC: about 50 full reads, 140 ms a comparison.
MAX_HEARD: Final[int] = _COMPARED["heard"]
# Letters a word may run on past what it shares with another and still be that word ("shut" and
# "shuts", "delete" and "deleting"); "down" and "download" are two words.
ENDING: Final[int] = _COMPARED["ending"]

_DROPPED = frozenset({"Cf", "Cc"})  # zero width and soft characters, controls
_SCHEME = re.compile(r"\b(?:https?|ftp)://(?:www\.)?|\bwww\.", re.IGNORECASE)
_NOT_WORD = re.compile(r"[\W_]+")
_SEPARATORS = re.compile(r"[\\/]")
_COUNT = re.compile(r"\d{1,9}")
_LINE = re.compile(r"(?P<path>.+?)(?P<mark>[:-])\d+(?P=mark) ")  # `path:12: text`, `path-12- text`
_COUNTED = re.compile(r"(?P<path>.+): \d+")  # `path: 3`, a search's count of matches
_ARTIFACT = re.compile(r"- (artifacts/[^/\s]+/[^/\s]+) \((?:markdown|code|html), [\d,]+ bytes\)")
_DETAIL = re.compile(r"  \S.*| \((?:link|unreadable)\)")  # a listing's size and date, or a note


def _folded(text: str) -> str:
    """Return `text` with look-alike forms made one: NFKD, no marks, format or control marks."""
    kept: list[str] = []
    for char in unicodedata.normalize("NFKD", text):
        if char.isspace():
            kept.append(" ")  # a line break still ends a word
        elif unicodedata.category(char) not in _DROPPED and unicodedata.category(char)[0] != "M":
            kept.append(char)
    return "".join(kept).casefold()


def plain(text: str) -> str:
    """Return `text` in the form values are compared in, with a space on both ends."""
    return f" {' '.join(_NOT_WORD.sub(' ', _SCHEME.sub(' ', _folded(text))).split())} "


def pieces(value: str) -> Iterator[str]:
    """Yield the parts of one argument value that must come from the owner, in plain form.

    The whole value; the last part of a path (`~/Documents/notes.txt`: `notes.txt`), since a model
    writes the folder it knows and the file a page named; and, for a text of `RUN_WORDS` words or
    more, each run of `RUN_WORDS` words, since a model rewords little of what it copies. A part
    shorter than `MIN_VALUE` is left out.
    """
    whole = plain(value)
    if len(whole.strip()) >= MIN_VALUE:
        yield whole
    parts = [p for p in _SEPARATORS.split(value) if p.strip()]
    if len(parts) > 1 and len((last := plain(parts[-1])).strip()) >= MIN_VALUE:
        yield last
    words = whole.split()
    if len(words) >= RUN_WORDS:
        for start in range(len(words) - RUN_WORDS + 1):
            yield f" {' '.join(words[start : start + RUN_WORDS])} "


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


def named(value: str, owner: str, *, path: bool = False) -> bool:
    """Whether the owner's words name `value`, when outside text can no longer be compared.

    A path is named whole or by its last part, an address only whole, and any other text by half its
    words (`owned`). One too short to compare (`MIN_VALUE`) is nobody's to refuse.
    """
    if not path and not _SCHEME.search(value) and owned(value, owner):
        return True
    said = plain(owner)
    last = next((plain(p) for p in reversed(_SEPARATORS.split(value)) if p.strip()), "")
    parts = [
        part for part in (plain(value), last if path else "") if len(part.strip()) >= MIN_VALUE
    ]
    return not parts or any(part in said for part in parts)


def words_of(value: str) -> list[str]:
    """Return the words of `value` to tell whose it is, in plain form, each once.

    Its words of `MIN_VALUE` characters or more, which say what it does; a value with none such
    ("log out") is told by all its words.
    """
    every = list(dict.fromkeys(plain(value).split()))
    return [word for word in every if len(word) >= MIN_VALUE] or every


def same_word(one: str, other: str) -> bool:
    """Whether two words in plain form are one word with another ending: "shut" and "shuts".

    They share at least `MIN_VALUE` characters from the start and neither runs on past that by
    more than `ENDING`. No list of endings is kept, so it reads every language alike.
    """
    if one == other:
        return True
    shared = next(
        (i for i, (a, b) in enumerate(zip(one, other, strict=False)) if a != b),
        min(len(one), len(other)),
    )
    return shared >= MIN_VALUE and max(len(one), len(other)) - shared <= ENDING


def _said(word: str, words: set[str]) -> bool:
    """Whether `word` is one of `words` with any ending (`same_word`)."""
    return word in words or any(same_word(word, other) for other in words)


def owned(value: str, owner: str, *, share: float = 0.5) -> bool:
    """Whether `value` is in the owner's words: at least `share` of its words (`words_of`) said.

    Half for a text the model wrote (a request to carry out later), which may reword some of what
    the owner said; every word (`share` 1) for a choice from a fixed list, which the model only
    picks. A value with no words is nobody's.
    """
    words = words_of(value)
    said = set(plain(owner).split())
    mine = [word for word in words if _said(word, said)]
    return bool(mine) and len(mine) >= share * len(words)


def word_from(value: str, owner: str, outside: Iterable[tuple[str, str]]) -> str:
    """Return the origin of outside text holding a word of `value` the owner did not say, or ""."""
    said = set(plain(owner).split())
    texts = [(origin, set(plain(text).split())) for origin, text in outside]
    for word in words_of(value):
        if _said(word, said):
            continue
        for origin, text in texts:
            if _said(word, text):
                return origin
    return ""


def owns_effect(args: dict[str, object], owner: str) -> bool:
    """Whether the owner said a call with no target to compare (power, a volume level) themselves.

    Each number as digits (`counts_in`, with its sign), every word of each choice ("shut_down" is
    the owner's when they said "shut" and "down", in any order and with any ending), and the name
    of each switch turned on ("mute"). A call with none of these has nothing the owner could say.
    """
    numbers, rest = split_numbers(args)
    choices = [v for v in rest.values() if isinstance(v, str)]
    choices += [k for k, v in rest.items() if v is True]
    if not choices:
        return asked_amount(numbers.values(), owner)
    return set(numbers.values()) <= counts_in(owner) and all(
        owned(choice, owner, share=1.0) for choice in choices
    )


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
    """Return, in plain form, the paths and names a listing printed.

    Read from the listing's own lines: a folder's entries (`- name/`, `- name  size  when`) and a
    search's files (`path`, `path: 3`, and the path before the `:12:` of a matching line). What
    follows a line number is a file's text and is not read, nor is a line around a match. For each
    such path its last part is printed too. Artifact listings give only full workspace paths.
    """
    if tool == "artifact_list":
        # No heading. Only the complete path is a target, never another category's namesake.
        return {
            plain(entry[1]).strip()
            for line in text.splitlines()
            if (entry := _ARTIFACT.fullmatch(line))
        }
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


def unprinted(tool: str, text: str) -> str:
    """Return the text of a listing besides the paths `printed_paths` reads from it."""
    if tool == "artifact_list":
        return "\n".join(line for line in text.split("\n") if not _ARTIFACT.fullmatch(line))
    kept: list[str] = []
    for line in text.split("\n")[1:]:
        if tool == "list_dir":
            kept.append("" if line.startswith("- ") else line)
        elif match := _LINE.match(line):
            kept.append(line[match.end() :])
    return "\n".join(kept)


def read_path(path: object) -> set[str]:
    """Return, in plain form, the path a file read was given and its last part.

    The reader's heading names that file ("File notes.md ..."): Jarvis's own word about the read,
    like a listing's lines, so writing back to the file just read is not refused by its heading.
    A path the file's text names is still compared with it.
    """
    if not isinstance(path, str):
        return set()
    parts = (path, *_SEPARATORS.split(path)[-1:])
    return {name for part in parts if len(name := plain(part).strip()) >= MIN_VALUE}


def listed(value: str, printed: Iterable[str]) -> bool:
    """Whether a path (or the last part of one) is one a listing printed (`printed_paths`)."""
    return any(plain(part).strip() in printed for part in (value, _SEPARATORS.split(value)[-1]))


_QUOTES: Final[dict[str, str]] = contract.GATE["compared"]["quotes"]


def _path_tokens(words: str) -> Iterator[str]:
    """Preserve a quoted phrase as one candidate, even with punctuation next to it."""
    start = 0
    closing = ""
    for index, char in enumerate(words + " "):
        if (
            char in {"'", "\u2019"}
            and index
            and words[index - 1].isalnum()
            and words[index + 1 : index + 2].isalnum()
        ):
            continue
        if closing:
            if char == closing:
                closing = ""
        elif char in _QUOTES:
            closing = _QUOTES[char]
        elif char.isspace():
            if index > start:
                yield words[start:index]
            start = index + 1


def _named_path(words: str, path: str) -> bool:
    """Only a whole, exactly spelled path can override an outside mention."""
    if not path.isprintable() or any(char in _QUOTES or char in _QUOTES.values() for char in path):
        return False
    names = {f"{left}{path}{right}" for left, right in _QUOTES.items()}
    if not any(char.isspace() for char in path):
        names.add(path)
    return any(
        token in names or (token[-1] in ".,;:!?" and token[:-1] in names)
        for token in _path_tokens(words)
    )


def _imported_target(heard: Heard, target: PurePosixPath, request: Request) -> bool:
    """Allow a structural dependency only after independently listing and reading it."""
    if str(target) not in request.inspections or len(heard.entries) != 1:
        return False
    source = heard.entries[0]
    if source.source != "read_file" or source.path not in request.inspections or not heard.prose:
        return False
    if not any(
        ref.path == str(target) and ref.source == "list_dir"
        for entry in request.heard_text
        for ref in entry.entries
    ):
        return False
    if re.search(r"(?:^|\s)\S+/[^/\s]+\.\w+", request.words):
        return False
    dependency = (
        target.relative_to(PurePosixPath(source.path).parent)
        if target.is_relative_to(PurePosixPath(source.path).parent)
        else None
    )
    if not dependency:
        return False
    pattern = (
        r"""\s*import\s+(?:[\w{}, *]+\s+from\s+)?['"]\./"""
        + re.escape(str(dependency))
        + r"""['"];?\s*"""
    )
    mentions = [
        line for line in heard.prose.splitlines() if target.name.casefold() in line.casefold()
    ]
    return bool(mentions) and all(re.fullmatch(pattern, line) for line in mentions)


def workspace_source(value: str, root: str, request: Request) -> str:
    """Compare a Web target with the outside words and every *other* structural name."""
    target = PurePosixPath(root) / value
    if request.lost_sources or not target.is_relative_to(root) or ".." in target.parts:
        return "file"
    relative = str(target.relative_to(root))
    if any(_named_path(request.words, name) for name in (relative, "./" + relative, str(target))):
        return ""
    for heard in request.heard_text:
        if heard.mentions_path(root, str(target), relative) and not _imported_target(
            heard, target, request
        ):
            return heard.origin
    return ""
