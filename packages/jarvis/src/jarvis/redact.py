"""Mask what looks like a secret in text that Jarvis keeps or shows (`contracts/masks.json`).

What the model reads is never masked: the owner asked for that file or page. Only shapes with a low
false-positive rate are matched: private-key blocks, the login in a URL, what follows `password=`
and the like, bearer tokens, and the keys of GitHub, OpenAI and the like, Slack and AWS, and JWTs.
Each becomes `[redacted]`, so the text shows that something was there. `cli-rs/secrets` holds the
same rule for the Rust programs, and `contracts/cases/masks.json` holds both to the same answers.

No part of a secret stays. Which key it was is told by what stands around it: in the audit log, by
the tool that ran and the file or page it read.
"""

import contextlib
import json
import re
import shlex
import threading
from typing import TYPE_CHECKING, Any, Final, cast

from jarvis import contract
from jarvis.jsonutil import obj, objs

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

MARK = "[redacted]"
# What the model types into a page may be a password, and its call does not say so. Until the page
# is asked (`BrowserOps.bind`, `typed`) nobody knows, so nothing that is kept or shown holds it.
TYPING: Final[dict[str, str]] = contract.GATE["tools"]["typing"]
TYPED: Final[str] = contract.GATE["tools"]["typed"]
BOUND: Final[str] = contract.GATE["tools"]["asked"]  # the argument that says the page was asked

_SECRETS = contract.MASKS["secrets"]


def _pattern(text: str) -> re.Pattern[str]:
    """Compile a shared pattern: with its white space filled in, and the case of plain letters only.

    Rust's patterns know no other case, so a dotless i is no `i` here either.
    """
    for space in ("space", "line_space"):
        text = text.replace(f"{{{space}}}", contract.MASKS[space])
    return re.compile(text, re.ASCII)


(
    _KEY_BLOCK,
    _URL_LOGIN,
    _BEARER,
    _TOKEN,
    _KEY_ID,
    _JWT,
    _TOKEN_OR_WORD,
    _KEY_BEGINS,
    _WORD_ENDS,
    _NO_SECRET,
    _FIELD,
) = (
    _pattern(_SECRETS[name])
    for name in (
        "key_block",
        "url_login",
        "bearer",
        "token",
        "key_id",
        "jwt",
        "token_or_word",
        "key_begins",
        "word_ends",
        "no_secret",
        "field",
    )
)
_NAMED = _pattern(f"{_SECRETS['named']}(?P<value>{_SECRETS['value']})")
_UNSEEN = re.compile(contract.MASKS["unseen"])
_NAMED_CUT = _pattern(contract.MASKS["named_cut"])
_RUN = re.compile(rf"[A-Za-z0-9]{{{_SECRETS['token_run']},}}")
_LONG_RUN = _SECRETS["long_token_run"]
_NEAR = 32  # characters looked at before a key for a colour or an escape
_DIGIT = re.compile(r"[0-9]")
_SMALL, _CAPITAL = re.compile(r"[a-z]"), re.compile(r"[A-Z]")
_LETTER, _GLUED = re.compile(r"[A-Za-z]"), re.compile(r"[A-Za-z0-9_-]")

_INPUT = contract.MASKS["password_input"]
_SUDO, _PASSWORD_OPTION = (_pattern(_INPUT[name]) for name in ("sudo", "option"))
_SHORT_VALUE = frozenset(_INPUT["short_with_value"])
_LONG_VALUE = frozenset(_INPUT["long_with_value"])
_LONGEST_COMMAND = _INPUT["longest"]


def _sudo_option(word: str) -> tuple[bool, bool]:
    """Return whether the option reads stdin and whether it takes the next word."""
    if word.startswith("--"):
        name, separator, _ = word.partition("=")
        return name == "--stdin", name in _LONG_VALUE and not separator
    flags = word[1:]
    for index, flag in enumerate(flags):
        if flag == "S":
            return True, False
        if flag in _SHORT_VALUE:
            return False, index == len(flags) - 1
    return False, False


def _words(args: str) -> list[str] | None:
    """Return the words of a command, None when it ends inside quotes.

    Only the start of a very long one is split, which would take `shlex` seconds: the options of
    `sudo` come first. A quote that is open where it is cut is closed there.
    """
    ends = ("", "'", '"') if len(args) > _LONGEST_COMMAND else ("",)
    for end in ends:
        with contextlib.suppress(ValueError):
            return shlex.split(args[:_LONGEST_COMMAND] + end)
    return None


def _sudo_stdin(args: str) -> bool:
    if any(char in args for char in "$`<>()\\"):
        # Shell expansion and redirections can change which words sudo receives.
        return bool(_PASSWORD_OPTION.search(args))
    split = _words(args)
    if split is None:
        # A fragment can end inside a quoted argument. Keep the conservative mask.
        return bool(_PASSWORD_OPTION.search(args))
    words = iter(split)
    for word in words:
        if re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", word):
            continue
        if not word.startswith("-") or word in {"-", "--"}:
            # Options belonging to the invoked program are not sudo options.
            break
        reads_stdin, takes_value = _sudo_option(word)
        if reads_stdin:
            return True
        if takes_value:
            next(words, None)
    return False


def credential_input(text: str) -> bool:
    """Detect commands requesting password input through standard input."""
    return any(_sudo_stdin(match[1]) for match in _SUDO.finditer(text))


def _follows(found: re.Match[str], letters: re.Pattern[str]) -> bool:
    """Whether a match goes on from one of `letters`, so that it can be a part of a word.

    No word goes on after a terminal's colour or a line break written as an escape, whose last
    letter is none of a word's.
    """
    text, start = found.string, found.start()
    if not start or not letters.match(text, start - 1):
        return False
    return not _WORD_ENDS.search(text, max(0, start - _NEAR), start)


def _is_word(found: re.Match[str]) -> bool:
    """Whether a match is the end of an ordinary word, as in "risk-assessment", and no token.

    One that follows `_`, `-` or a digit needs only a digit in it to count, so that
    "en-sk-model-name" stays. One that follows a letter counts only with a run that no word has:
    small letters, capitals and digits together, or a very long one of digits and one of the others.
    """
    if not _follows(found, _LETTER):
        return not _DIGIT.search(found[0]) and _follows(found, _GLUED)
    for run in _RUN.findall(found[0]):
        letters = [_SMALL.search(run), _CAPITAL.search(run)]
        if _DIGIT.search(run) and (all(letters) or (any(letters) and len(run) >= _LONG_RUN)):
            return False
    return True


def _is_key_id(found: re.Match[str]) -> bool:
    """Whether a match is a key's ID, and not a part of a word such as "southeastasia…".

    No word has a digit in it. Without one, only capitals that do not go on from another count.
    """
    if _DIGIT.search(found[0]):
        return True
    return found[0][0] == "A" and not _follows(found, _CAPITAL)


def redact(text: str) -> str:
    """Return `text` with every secret in it masked that has the shape of one."""
    if not text:
        return text
    if credential_input(text):
        return MARK
    text = _KEY_BLOCK.sub(MARK, text)
    text = _URL_LOGIN.sub(rf"\g<before>{MARK}\g<after>", text)
    text = _BEARER.sub(rf"\g<before>{MARK}", text)
    text = _TOKEN.sub(MARK, text)
    text = _KEY_ID.sub(lambda m: MARK if _is_key_id(m) else m[0], text)
    text = _JWT.sub(lambda m: MARK if m["signed"] else m[0], text)
    text = _TOKEN_OR_WORD.sub(lambda m: m[0] if _is_word(m) else MARK, text)
    return _NAMED.sub(
        lambda m: m[0] if _NO_SECRET.match(m["value"]) else f"{m['before']}{MARK}", text
    )


def visible(text: str) -> str:
    """Return `text` without what a reader does not see: control and format characters.

    A terminal's sequences go whole, such as a colour. Line breaks and tabs stay, and so do the
    joiners within an emoji or a word. Taken out before `redact`, since one of them in the middle
    of a key hides it from the patterns and not from the reader. Where one stood between a word and
    a key, a space takes its place: the key would look like the end of that word.
    """
    parts = _UNSEEN.split(_NAMED_CUT.sub(r"\g<before>\g<after>", text))
    if len(parts) == 1:
        return parts[0]
    clean = "".join(parts)
    shown, start, at = [], 0, 0
    for part in parts[:-1]:
        at += len(part)
        if at > start and _GLUED.match(clean, at - 1) and _KEY_BEGINS.match(clean, at):
            shown += [clean[start:at], " "]
            start = at
    return "".join([*shown, clean[start:]])


def is_secret_field(name: str) -> bool:
    """Whether a field of this name holds a password or key: its value alone may not look so."""
    return _FIELD.search(visible(name)) is not None


def redact_value(value: object, mask: Callable[[str], str] = redact) -> object:
    """Return `value` with `mask` over every string in it, inside lists and dicts too.

    What a dict holds under the name of a secret is masked whatever it is, but for None and yes or
    no. What is shown needs a `mask` that takes out what is not seen first (`visible`): with half of
    a key masked, the other half no longer looks like one.
    """
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, dict):
        return {
            mask(key) if isinstance(key, str) else key: (
                MARK
                if isinstance(key, str)
                and not (item is None or isinstance(item, bool))
                and is_secret_field(key)
                else redact_value(item, mask)
            )
            for key, item in cast("dict[object, object]", value).items()
        }
    if isinstance(value, list | tuple):
        items = cast("list[object] | tuple[object, ...]", value)
        return [redact_value(item, mask) for item in items]
    return value


# A name of a tool or an argument: words, with one short number at most.
_NAME = re.compile(r"[A-Za-z_-]+(?:[0-9]{1,3}[A-Za-z_-]*)?")
_LONGEST_NAME = 60


# How words were typed: whether as a password. The words are not kept, only their `hash`, which
# differs in each process.
_MOST_TYPED = 500
_typed: dict[int, bool] = {}
_typing = threading.Lock()


def typed(words: object, *, password: bool) -> None:
    """Note what words for a page are, once the page was asked. A password stays one."""
    known = _known(words)
    with _typing:
        _typed[known] = _typed.pop(known, False) or password
        while len(_typed) > _MOST_TYPED:
            del _typed[next(iter(_typed))]


def typed_how(tool: str, args: Mapping[str, Any]) -> dict[str, object]:
    """Return, for another process, whether a call typed a password; empty when nobody knows."""
    password = _typed.get(_known(args.get(TYPING[tool]))) if tool in TYPING else None
    return {} if password is None else {"typed": "password" if password else "words"}


def typed_there(tool: str, args: Mapping[str, Any], how: object) -> None:
    """Note what `typed_how` returned in the process where the call ran."""
    if tool in TYPING and how in {"password", "words"}:
        typed(args.get(TYPING[tool]), password=how == "password")


def _known(words: object) -> int:
    return hash(str(words).strip())


def untyped(tool: str, args: Mapping[str, Any]) -> dict[str, Any]:
    """Return a call's arguments as the model gave them, without a password it types into a page.

    Words that no page was asked about yet are left out too: they may be one.
    """
    key = TYPING.get(tool)
    if key is None or key not in args or _typed.get(_known(args[key])) is False:
        return dict(args)
    return {**args, key: TYPED}


def untyped_call(function: Mapping[str, Any]) -> object:
    """Return the arguments of a call in a model's message, without a password (`untyped`)."""
    raw = function.get("arguments")
    if (tool := str(function.get("name", ""))) not in TYPING:
        return raw
    if isinstance(raw, dict):
        return untyped(tool, cast("dict[str, Any]", raw))
    try:
        args = json.loads(str(raw))
    except ValueError, RecursionError:
        return TYPED
    if not isinstance(args, dict):
        return TYPED
    return json.dumps(untyped(tool, cast("dict[str, Any]", args)))


def untyped_message(message: Mapping[str, Any]) -> dict[str, Any]:
    """Return a model's message as it is kept: its calls without a password (`untyped`)."""
    calls = objs(message.get("tool_calls"))
    if not any(str(obj(call.get("function")).get("name", "")) in TYPING for call in calls):
        return dict(message)
    return {
        **message,
        "tool_calls": [
            {**call, "function": {**function, "arguments": untyped_call(function)}}
            for call in calls
            for function in (obj(call.get("function")),)
        ],
    }


def named_plainly(name: str) -> bool:
    """Whether a tool's or argument's name is one, and nothing the model hid in its place."""
    return len(name) <= _LONGEST_NAME and _NAME.fullmatch(name) is not None
