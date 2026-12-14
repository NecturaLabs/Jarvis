"""Espeak-ng, the phonemizer inside the `piper-tts` wheel, for everything in Jarvis that uses it.

Espeak keeps one global state (its voice and its buffers) and is not safe to call from two
threads at once. Every call here holds the lock Piper's own voices hold, so Kokoro, a Piper voice
and name matching never phonemize at the same time.
"""

import functools
import re
import unicodedata
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import threading

AMERICAN = "en-us"
MAX_CHARS = 200  # longer than any name; bounds the time espeak holds its lock
_LANG_SWITCH = re.compile(r"\([^)]+\)")  # "(fr)" ... "(en)" around a word read in another language
_LONE_A = re.compile(r"(?<![\w'\u2019-])A(?![\w'\u2019-])")
# the last character before "A" that is not a space, a quote or an opening bracket
_BEFORE = re.compile(r"[^\s\"\u201c\u201d'\u2018\u2019(\[]")
_NEXT_WORD = re.compile(r"\s+[\"\u201c'\u2018(\[]?([^\W\d_])")


def lock() -> threading.Lock:
    """Return the one lock every espeak call in the process holds: Piper's own."""
    from piper_tts import voice

    # Piper's voices take this lock; sharing it keeps their calls and ours apart.
    return voice._ESPEAK_PHONEMIZER_LOCK  # ruff: ignore[private-member-access] - Piper's own lock


def clauses(text: str, voice: str) -> list[tuple[str, str, bool]]:
    """Return espeak's phonemes for `text` in `voice`, clause by clause.

    Each clause comes with its terminator and whether a sentence ends there.
    """
    from piper_tts import espeakbridge
    from piper_tts.phonemize_espeak import ESPEAK_DATA_DIR

    with lock():
        espeakbridge.initialize(str(ESPEAK_DATA_DIR))
        espeakbridge.set_voice(voice)
        return espeakbridge.get_phonemes(text)


def letter_a(text: str) -> str:
    """Return English `text` with each lone capital "A" that is a letter written as espeak says it.

    espeak reads every lone "A" as the article, so "Option A or B" was said "option uh or bee".
    English writes the article in lower case inside a sentence, so a capital one there is the
    letter, unless a capitalised word follows ("A Day in the Life", a title). At a sentence's
    start it is the article before a word and the letter before nothing ("A." or "A, B or C").
    The letter is written "A-", which espeak reads as the letter with no pause.
    """

    def said(match: re.Match[str]) -> str:
        start = match.start()
        before = _BEFORE.findall(text[:start])
        follows = _NEXT_WORD.match(text, match.end())
        if follows and follows.group(1).isupper():
            return "A"  # a title's capitals, or a sentence's first word
        if (not before or before[-1] in ".!?") and follows:
            return "A"  # the article at a sentence's start
        return "A-"

    return _LONE_A.sub(said, text)


def _sound(symbol: str) -> bool:
    """Whether a phoneme symbol is a sound, not stress, length or a modifier."""
    category = unicodedata.category(symbol)
    return category.startswith("L") and category != "Lm"


def _latin(text: str) -> bool:
    """Whether every letter of `text` is a Latin one ("Måneskin" is, "東京" is not)."""
    return all(unicodedata.name(ch, "").startswith("LATIN") for ch in text if ch.isalpha())


@functools.lru_cache(maxsize=16384)
def sounds(text: str) -> str:
    """Return how `text` sounds in American English: its phonemes alone, as one string.

    Names that sound the same have the same sounds ("Kneel Moons" and "Neil Moons"), and a
    number is read as words. Only the first `MAX_CHARS` characters are read, and characters
    espeak cannot take (a NUL, a lone surrogate, a control character) are left out, since names
    come from Spotify. A name with letters of another script has no sounds: the English voice
    reads each such letter by its script's name, so every one would sound alike. Results are
    kept, since the same library names are compared again on every request.
    """
    readable = "".join(ch for ch in text[:MAX_CHARS] if ch.isprintable())
    if not any(ch.isalnum() for ch in readable) or not _latin(readable):
        return ""
    phonemes = "".join(clause for clause, _end, _sentence in clauses(readable, AMERICAN))
    return "".join(filter(_sound, unicodedata.normalize("NFC", _LANG_SWITCH.sub("", phonemes))))
