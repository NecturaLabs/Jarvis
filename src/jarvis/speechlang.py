"""The languages Jarvis speaks with a Kokoro voice, and which one each piece of a reply is in.

Kokoro reads espeak-ng's phonemes, and the espeak-ng data that comes with `piper-tts` holds every
language Kokoro was trained on, so a language needs no voice of its own: the speaking voice's
style reads the other language's sounds, and keeps its own timbre (an RVC voice converts it after).

Which language a piece of text is in comes from its script where the script says it: Han
characters are Mandarin, or Japanese when kana is in the sentence or Japanese is chosen; kana is
Japanese; Devanagari is Hindi. Latin text is read in the language the owner chose
(`set_persona`'s `language`), else in the voice's English. Without this, English espeak reads
each Han character as the words "Chinese letter".
"""

import functools
import re
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Iterator


@dataclass(frozen=True, slots=True)
class Language:
    """One language: its name, the espeak-ng voice that reads it, and what people call it.

    `called` holds the words that name it, in English and in the language itself (`named_in`).
    """

    name: str
    espeak: str
    called: tuple[str, ...] = ()


# Kokoro's own languages besides English (its voice pack's e, f, h, i, j, p and z voices).
LANGUAGES: dict[str, Language] = {
    "es": Language("Spanish", "es", ("Spanish", "Castilian", "Español", "Castellano")),
    "fr": Language("French", "fr", ("French", "Français")),
    "hi": Language("Hindi", "hi", ("Hindi", "हिन्दी", "हिंदी")),
    "it": Language("Italian", "it", ("Italian", "Italiano")),
    "ja": Language("Japanese", "ja", ("Japanese", "日本語", "にほんご", "Nihongo")),
    "pt-br": Language("Brazilian Portuguese", "pt-br", ("Portuguese", "Português")),
    "zh": Language(
        "Mandarin Chinese",
        "cmn",
        ("Mandarin", "Chinese", "中文", "汉语", "漢語", "普通话", "Putonghua"),
    ),
}

# Jarvis's own sentence after a reply in another language when an action did not go through, as
# the English reply guard says it (`agent.UNDONE`, `MAYBE_DONE`, `NOT_ALL`): that guard reads
# English only, so these are said whatever the reply claims (practices audit A-05).
STATUS_LINES: dict[str, dict[str, str]] = {
    "es": {
        "undone": "Eso no se hizo.",
        "maybe": "No estoy seguro de que eso se haya hecho.",
        "not_all": "No se hizo todo.",
    },
    "fr": {
        "undone": "Cela n'a pas été fait.",
        "maybe": "Je ne suis pas sûr que cela ait fonctionné.",
        "not_all": "Tout n'a pas été fait.",
    },
    "hi": {
        "undone": "वह नहीं हुआ।",
        "maybe": "मुझे पक्का नहीं पता कि वह हुआ या नहीं।",
        "not_all": "सब कुछ नहीं हुआ।",
    },
    "it": {
        "undone": "Non è stato fatto.",
        "maybe": "Non sono sicuro che sia andato a buon fine.",
        "not_all": "Non è stato fatto tutto.",
    },
    "ja": {
        "undone": "それは実行されませんでした。",
        "maybe": "うまくいったかどうか分かりません。",
        "not_all": "すべては実行されませんでした。",
    },
    "pt-br": {
        "undone": "Isso não foi feito.",
        "maybe": "Não tenho certeza se deu certo.",
        "not_all": "Nem tudo foi feito.",
    },
    "zh": {
        "undone": "那没有完成。",
        "maybe": "我不确定那是否成功了。",
        "not_all": "并非全部完成。",
    },
}

_HAN = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_KANA = r"\u3040-\u30ff\u31f0-\u31ff\uff66-\uff9f"
_DEVANAGARI = r"\u0900-\u097f"
_CJK_PUNCT = r"\u3000-\u303f\uff01-\uff0f\uff1a-\uff20"  # ideographic and full-width marks
# A run of one script, with the punctuation and spaces that follow it.
_RUN = re.compile(
    rf"(?P<han>[{_HAN}{_KANA}][{_HAN}{_KANA}{_CJK_PUNCT}\s]*)"
    rf"|(?P<deva>[{_DEVANAGARI}][{_DEVANAGARI}\s]*)"
    rf"|(?P<other>[^{_HAN}{_KANA}{_DEVANAGARI}]+)"
)
_HAS_KANA = re.compile(rf"[{_KANA}]")
# espeak's Mandarin marks tones with digits after a syllable; Kokoro learnt them as arrows.
_TONES = str.maketrans({"1": "→", "2": "↗", "3": "↓", "4": "↘", "5": None})
# Japanese vowels espeak marks as centralised or lowered; Kokoro knows the plain ones.
_JAPANESE = str.maketrans({"\u00e4": "a", "\u031e": None})  # ä, and the lowering mark
# Full-width punctuation as the ASCII marks espeak ends clauses at.
_PUNCT = str.maketrans(
    {
        "\u3002": ".",  # ideographic full stop
        "\u3001": ",",  # ideographic comma
        "\uff0c": ",",
        "\uff01": "!",
        "\uff1f": "?",
        "\uff1a": ":",
        "\uff1b": ";",
        "\uff08": "(",
        "\uff09": ")",
    }
)
_DANDA = str.maketrans({"\u0964": ".", "\u0965": "."})  # Devanagari's sentence marks


def language_name(code: str) -> str:
    """Return the name of a language code, "English" for "" and unknown codes."""
    found = LANGUAGES.get(code)
    return "English" if found is None else found.name


_AFTER_LATIN = "\u0250"  # the first letter after the Latin blocks


def _plain(text: str) -> str:
    """Return `text` in lower case without accents, so "Français" and "francais" compare equal."""
    parts = unicodedata.normalize("NFKD", text.casefold())
    return unicodedata.normalize(
        "NFC", "".join(ch for ch in parts if not unicodedata.combining(ch))
    )


def named_in(words: str, code: str) -> bool:
    """Whether `words` name the language `code`: in English, in the language itself, or by its code.

    A name in Latin letters counts as a word of its own, with or without its accents ("French",
    "en espanol"), not inside another ("Frenchify"); one in another script counts anywhere in
    them, as Japanese and Chinese put no spaces between words. The code counts written in
    capitals ("FR", "PT-BR"), as codes are written: in lower case "it" and "hi" are English words.
    """
    language = LANGUAGES.get(code)
    if language is None:
        return False
    plain, folded = _plain(words), unicodedata.normalize("NFC", words.casefold())
    for name in language.called:
        if all(ch < _AFTER_LATIN for ch in name):
            if re.search(rf"(?<!\w){re.escape(_plain(name))}(?!\w)", plain):
                return True
        elif unicodedata.normalize("NFC", name.casefold()) in folded:
            return True
    return re.search(rf"(?<![\w-]){re.escape(code.upper())}(?![\w-])", words) is not None


def runs(text: str, chosen: str, english: str) -> Iterator[tuple[str, str]]:
    """Yield each piece of `text` with the espeak voice that reads it.

    `chosen` is the language code the owner chose ("" for English) and `english` the espeak
    voice of the speaking voice's English (`en-us` or `en-gb-x-rp`).
    """
    latin = LANGUAGES[chosen].espeak if chosen in LANGUAGES else english
    japanese = chosen == "ja" or bool(_HAS_KANA.search(text))
    for match in _RUN.finditer(text):
        piece = match.group()
        if match.lastgroup == "han":
            code = "ja" if japanese else "zh"
            yield LANGUAGES[code].espeak, piece.translate(_PUNCT)
        elif match.lastgroup == "deva":
            yield LANGUAGES["hi"].espeak, piece.translate(_DANDA)
        elif piece.strip():
            yield latin, piece.translate(_PUNCT)


@functools.cache
def _kakasi() -> Any:  # ruff: ignore[any-type] - pykakasi has no types
    import pykakasi  # ruff: ignore[import-outside-top-level] - loads its dictionaries, only for Japanese

    return pykakasi.kakasi()


def prepared(text: str, espeak_voice: str) -> str:
    """Return `text` as espeak reads it best: Japanese kanji written in kana."""
    if espeak_voice != LANGUAGES["ja"].espeak:
        return text
    items = cast("list[dict[str, str]]", _kakasi().convert(text))
    return "".join(item["hira"] for item in items)


def phonemes_for_kokoro(phonemes: str, espeak_voice: str) -> str:
    """Return espeak's phonemes of one language in the symbols Kokoro was trained on."""
    if espeak_voice == LANGUAGES["zh"].espeak:
        return phonemes.translate(_TONES)
    if espeak_voice == LANGUAGES["ja"].espeak:
        return phonemes.translate(_JAPANESE)
    return phonemes
