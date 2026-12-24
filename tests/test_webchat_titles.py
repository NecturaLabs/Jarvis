"""First-turn titles, their queue, and manual overrides."""

from typing import TYPE_CHECKING, cast

import pytest

from jarvis_host.webchat.titles import infer_title, provisional_title

if TYPE_CHECKING:
    from jarvis.model import StrataModel


class _TitleModel:
    """A model that answers every title request with the same line."""

    def __init__(self, line: str) -> None:
        self.line = line

    def chat(self, *_args: object, **_kwargs: object) -> dict[str, object]:
        return {"content": self.line}


def _inferred(request: str, line: str) -> str | None:
    model = cast("StrataModel", _TitleModel(line))
    return infer_title(model, request, "Here they are.", lambda: False)


def test_a_title_written_in_another_language_than_the_request_is_not_kept() -> None:
    # Asked in English for a song's lyrics, the model titled the chat in Chinese.
    assert _inferred("some song lyrics", "Some Song 歌词查询") is None
    assert _inferred("some song lyrics", "Some Song Lyrics") == "Some Song Lyrics"
    assert _inferred("תכנון גיבוי לשרת", "תכנון גיבוי") == "תכנון גיבוי"
    # Kana and kanji are written together: one is not another language for the other.
    assert _inferred("よるにかける の かし", "夜に駆ける 歌詞") == "夜に駆ける 歌詞"
    assert _inferred("パソコンの設定", "サーバー設定") == "サーバー設定"
    # A request with no words, such as a picture alone, can take any title.
    assert _inferred("📷", "Café Sunset") == "Café Sunset"


@pytest.mark.parametrize("hidden", ["\x01", "\u200b", "\u200d", "\x1b[0m"])
def test_a_title_shows_no_key_that_an_unseen_character_splits(hidden: str) -> None:
    assert provisional_title(f"use sk-abc{hidden}123def456 here") == "New chat"
