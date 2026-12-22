"""Mask what looks like a secret in text that Jarvis keeps or shows (`contracts/masks.json`).

What the model reads is never masked: the owner asked for that file or page. Only shapes with a low
false-positive rate are matched: private-key blocks, the login in a URL, what follows `password=`
and the like, bearer tokens, and the keys of GitHub, OpenAI and the like, Slack and AWS, and JWTs.
Each becomes `[redacted]`, so the text shows that something was there. `cli-rs/secrets` holds the
same rule for the Rust programs, and `contracts/cases/masks.json` holds both to the same answers.

No part of a secret stays. Which key it was is told by what stands around it: in the audit log, by
the tool that ran and the file or page it read.
"""

import re
import shlex
from typing import cast

from jarvis import contract

MARK = "[redacted]"

_SECRETS = contract.MASKS["secrets"]
_KEY_BLOCK, _URL_LOGIN, _BEARER, _TOKEN, _TOKEN_OR_WORD, _FIELD = (
    re.compile(_SECRETS[name])
    for name in ("key_block", "url_login", "bearer", "token", "token_or_word", "field")
)
_NAMED = re.compile(_SECRETS["named"] + _SECRETS["value"])
_RUN = re.compile(rf"[A-Za-z0-9]{{{_SECRETS['token_run']},}}")
_KINDS = tuple(re.compile(kind) for kind in ("[a-z]", "[A-Z]", "[0-9]"))
_GLUED = re.compile(r"[A-Za-z0-9_-]")

_INPUT = contract.MASKS["password_input"]
_SUDO, _PASSWORD_OPTION = (re.compile(_INPUT[name]) for name in ("sudo", "option"))
_SHORT_VALUE = frozenset(_INPUT["short_with_value"])
_LONG_VALUE = frozenset(_INPUT["long_with_value"])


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


def _sudo_stdin(args: str) -> bool:
    if any(char in args for char in "$`<>()\\"):
        # Shell expansion and redirections can change which words sudo receives.
        return bool(_PASSWORD_OPTION.search(args))
    try:
        words = iter(shlex.split(args))
    except ValueError:
        # A fragment can end inside a quoted argument. Keep the conservative mask.
        return bool(_PASSWORD_OPTION.search(args))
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


def _is_word(found: re.Match[str]) -> bool:
    """Whether a match is the end of an ordinary word, as in "risk-assessment", and no token.

    One that follows a letter, a digit, `_` or `-` counts only with a long run in it of at least two
    of small letters, capitals and digits. The `n` of a line break written as an escape is not such
    a letter.
    """
    text, start = found.string, found.start()
    if not start or not _GLUED.match(text, start - 1):
        return False
    escaped = text[start - 1] in "nrt" and text[start - 2 : start - 1] == "\\"
    if escaped:
        return False
    runs = _RUN.findall(found[0])
    return not any(sum(kind.search(run) is not None for kind in _KINDS) > 1 for run in runs)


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
    text = _TOKEN_OR_WORD.sub(lambda m: m[0] if _is_word(m) else MARK, text)
    return _NAMED.sub(rf"\g<before>{MARK}", text)


def is_secret_field(name: str) -> bool:
    """Whether a field of this name holds a password or key: its value alone may not look so."""
    return _FIELD.search(name.strip()) is not None


def redact_value(value: object) -> object:
    """Return `value` with every string in it masked, inside lists and dicts too.

    What a dict holds under the name of a secret is masked whatever it is, but for None and yes or
    no.
    """
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {
            redact(key) if isinstance(key, str) else key: (
                MARK
                if isinstance(key, str)
                and not (item is None or isinstance(item, bool))
                and is_secret_field(key)
                else redact_value(item)
            )
            for key, item in cast("dict[object, object]", value).items()
        }
    if isinstance(value, list | tuple):
        items = cast("list[object] | tuple[object, ...]", value)
        return [redact_value(item) for item in items]
    return value
