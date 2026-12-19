# ruff: file-ignore[ambiguous-unicode-character-string] - the tests hold IPA phoneme symbols and CJK text
"""Which language each piece of a reply is spoken in, and the phonemes Kokoro gets for it."""

import pytest

from jarvis.speechlang import LANGUAGES, language_name, phonemes_for_kokoro, prepared, runs
from jarvis_host import espeak

CHINESE_REPLY = "好的，从现在开始我用中文回答。还有绿松菇（Green Loosecap）这几类。"
CHINESE_LETTER = "tʃˈaɪniːz"  # what English espeak says for each Han character


def _espeak_phonemes(text: str, voice: str) -> list[str]:
    return [phonemes for phonemes, _end, _sentence in espeak.clauses(text, voice)]


def test_english_text_is_one_piece_in_the_voices_english() -> None:
    assert list(runs("Hello there, it is sunny.", "", "en-gb-x-rp")) == [
        ("en-gb-x-rp", "Hello there, it is sunny.")
    ]


def test_han_characters_are_read_as_mandarin_and_latin_names_in_english() -> None:
    pieces = list(runs(CHINESE_REPLY, "", "en-us"))

    assert [voice for voice, _ in pieces] == ["cmn", "en-us", "cmn"]
    assert pieces[1][1].strip(" ()") == "Green Loosecap"
    assert "。" not in pieces[0][1]  # full-width marks are espeak's own clause ends


def test_a_reply_in_chinese_never_comes_out_as_the_words_chinese_letter() -> None:
    # The owner heard "Chinese letter" for every character when English espeak read the reply.
    assert CHINESE_LETTER in "".join(_espeak_phonemes("你好", espeak.AMERICAN))

    spoken = "".join(
        "".join(_espeak_phonemes(prepared(piece, voice), voice))
        for voice, piece in runs(CHINESE_REPLY, "", espeak.AMERICAN)
    )
    assert CHINESE_LETTER not in spoken


def test_kana_makes_the_sentence_japanese_and_its_kanji_are_read_as_kana() -> None:
    pieces = list(runs("今日はいい天気ですね。", "", "en-us"))

    assert [voice for voice, _ in pieces] == ["ja"]
    assert "てんき" in prepared(pieces[0][1], "ja")
    assert CHINESE_LETTER not in "".join(_espeak_phonemes(prepared(pieces[0][1], "ja"), "ja"))


def test_han_alone_is_japanese_when_japanese_was_chosen() -> None:
    assert [voice for voice, _ in runs("天気", "ja", "en-us")] == ["ja"]
    assert [voice for voice, _ in runs("天气", "", "en-us")] == ["cmn"]


def test_latin_text_is_read_in_the_chosen_language_and_devanagari_as_hindi() -> None:
    assert list(runs("Hola, ¿qué tal?", "es", "en-us")) == [("es", "Hola, ¿qué tal?")]
    assert [voice for voice, _ in runs("नमस्ते। Hello", "", "en-us")] == ["hi", "en-us"]


def test_mandarin_tones_become_kokoros_arrows_and_japanese_vowels_its_plain_ones() -> None:
    assert phonemes_for_kokoro("ni2χau3 ma5 ta1 ʂʅ4", "cmn") == "ni↗χau↓ ma ta→ ʂʅ↘"
    assert phonemes_for_kokoro("hä", "ja") == "ha"
    assert phonemes_for_kokoro("ola2", "es") == "ola2"  # other languages pass as espeak gives them


@pytest.mark.parametrize("code", list(LANGUAGES))
def test_every_language_has_an_espeak_voice_that_reads_it(code: str) -> None:
    assert espeak.clauses("a", LANGUAGES[code].espeak)
    assert language_name(code) == LANGUAGES[code].name


def test_an_unknown_language_is_english() -> None:
    assert language_name("") == language_name("de") == "English"
    assert list(runs("Hallo", "de", "en-us")) == [("en-us", "Hallo")]
