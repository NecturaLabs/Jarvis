"""Mask token-shaped secrets in text that Jarvis keeps (the audit log and what is copied from it).

What the model reads is never masked: the owner asked for that file or page. Only a fixed set of
shapes with a low false-positive rate is matched: private-key blocks, GitHub, OpenAI-style `sk-`,
Slack and AWS access keys, bearer tokens, JWTs and the password in a URL. A long token keeps its
first 6 and last 4 characters so the log still says which one it was; a short one is masked whole.
Each mask carries `[redacted]`, so the log shows that something was there.
"""

import re
from typing import cast

MARK = "[redacted]"
_KEEP_FROM = 18  # a token this long or longer keeps its ends

_KEY_BLOCK = re.compile(
    r"-----BEGIN[A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END[A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.DOTALL
)
_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|sk-[A-Za-z0-9_-]{20,}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|A[KS]IA[0-9A-Z]{16}"
    r"|eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r")"
)
_BEARER = re.compile(r"(?i)(\bbearer\s+)([A-Za-z0-9._~+/-]{16,}=*)")
_URL_PASSWORD = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^\s:/@]+:)([^\s/@]+)(@)")


_PASSWORD_INPUT = re.compile(
    r"(?:^|[|;&\n])\s*!?\s*(?:[^\s|;&]*/)?sudo\b[^\n|;&]*?\s(?:--stdin\b|-[a-zA-Z]*S)"
)


def credential_input(text: str) -> bool:
    """Detect commands requesting password input through standard input."""
    return bool(_PASSWORD_INPUT.search(text))


def _mask(token: str) -> str:
    if len(token) < _KEEP_FROM:
        return MARK
    return f"{token[:6]}{MARK}{token[-4:]}"


def redact(text: str) -> str:
    """Return `text` with every token-shaped secret in it masked; other text is unchanged."""
    if not text:
        return text
    if credential_input(text):
        return MARK
    text = _KEY_BLOCK.sub(f"{MARK} private key", text)
    text = _TOKEN.sub(lambda m: _mask(m.group()), text)
    text = _BEARER.sub(lambda m: m.group(1) + _mask(m.group(2)), text)
    return _URL_PASSWORD.sub(lambda m: m.group(1) + MARK + m.group(3), text)


def redact_value(value: object) -> object:
    """Return `value` with `redact` applied to every string in it, inside lists and dicts too."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {
            redact(key) if isinstance(key, str) else key: redact_value(item)
            for key, item in cast("dict[object, object]", value).items()
        }
    if isinstance(value, list | tuple):
        return [redact_value(item) for item in cast("list[object] | tuple[object, ...]", value)]
    return value
