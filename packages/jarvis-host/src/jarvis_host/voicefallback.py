"""Language-aware voice fallback across installed Kokoro and BlueTTS models.

When the active voice model cannot speak the language of a reply (inferred from its script or
explicitly requested), Jarvis falls back to the best installed model that can, matching the
active voice's gender (`female` or `male`). When no installed model can speak that language,
Jarvis says so in English using the active voice rather than garbling the text.
"""

import re
from typing import TYPE_CHECKING

from jarvis_host import voices

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.config import BlueTtsConfig, PocketTtsConfig

KOKORO_LANGS: frozenset[str] = frozenset({"", "en", "es", "fr", "hi", "it", "ja", "pt-br", "zh"})
BLUETTS_LANGS: frozenset[str] = frozenset({"", "en", "he", "es", "de", "it"})
POCKETTTS_LANGS: frozenset[str] = frozenset({"", "en"})

FALLBACK_BLUETTS: dict[str, str] = {"female": "bluetts:noa", "male": "bluetts:adam"}
FALLBACK_KOKORO: dict[str, str] = {"female": "kokoro:af_heart", "male": "kokoro:am_michael"}
UNSUPPORTED_NOTICE = "I don't have a voice that can speak that language yet."

_HEBREW = re.compile(r"[\u0590-\u05ff]")
_KANA = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff\uff66-\uff9f]")
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_DEVANAGARI = re.compile(r"[\u0900-\u097f]")
_ARABIC = re.compile(r"[\u0600-\u06ff]")
_CYRILLIC = re.compile(r"[\u0400-\u04ff]")
_HANGUL = re.compile(r"[\uac00-\ud7af]")


_SCRIPTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (_HEBREW, "he"),
    (_KANA, "ja"),
    (_DEVANAGARI, "hi"),
    (_ARABIC, "ar"),
    (_CYRILLIC, "ru"),
    (_HANGUL, "ko"),
)


def inferred_language(text: str, chosen: str = "") -> str:
    """Infer the language code needed to speak `text`, preferring non-Latin script over `chosen`."""
    code = chosen.strip().lower()
    for pattern, lang in _SCRIPTS:
        if pattern.search(text):
            return lang
    if _HAN.search(text):
        return "ja" if code == "ja" else "zh"
    return code or "en"


def can_speak(setting: str, lang: str) -> bool:
    """Say whether the voice model for `setting` supports language code `lang`."""
    code = lang.strip().lower()
    if setting.startswith(voices.KOKORO):
        return code in KOKORO_LANGS
    if setting.startswith(voices.BLUETTS):
        return code in BLUETTS_LANGS
    if setting.startswith(voices.POCKETTTS):
        return code in POCKETTTS_LANGS
    return code in {"", "en"}


def _preferred_gender(
    setting: str,
    bluetts: BlueTtsConfig | None = None,
    pockettts: PocketTtsConfig | None = None,
) -> str:
    found = voices.find(setting, bluetts=bluetts, pockettts=pockettts)
    if found is not None and found.gender == "male":
        return "male"
    return "female"


def _has_pockettts(data_dir: Path, voice_id: str, pockettts: PocketTtsConfig | None = None) -> bool:
    base = data_dir / "voices" / "pockettts"
    custom = pockettts.voices.get(voice_id) if pockettts is not None else None
    if custom is None:
        return False
    return (
        (base / "bundle.json").is_file()
        and (base / "text_conditioner.onnx").is_file()
        and custom.file.is_file()
    )


def _has_bluetts(data_dir: Path, voice_id: str, bluetts: BlueTtsConfig | None = None) -> bool:
    base = data_dir / "voices" / "bluetts"
    custom = bluetts.voices.get(voice_id) if bluetts is not None else None
    voice_path = custom.file if custom is not None else base / "voices" / f"{voice_id}.json"
    return (
        (base / "vocoder.onnx").is_file()
        and (base / "renikud_int8.onnx").is_file()
        and voice_path.is_file()
    )


def _has_kokoro(data_dir: Path) -> bool:
    base = data_dir / "voices" / "kokoro"
    return (base / "kokoro-v1.0.onnx").is_file() and (base / "voices-v1.0.bin").is_file()


def _is_installed(
    setting: str,
    data_dir: Path,
    bluetts: BlueTtsConfig | None = None,
    pockettts: PocketTtsConfig | None = None,
) -> bool:
    if setting.startswith(voices.BLUETTS):
        return _has_bluetts(data_dir, setting.removeprefix(voices.BLUETTS), bluetts)
    if setting.startswith(voices.POCKETTTS):
        return _has_pockettts(data_dir, setting.removeprefix(voices.POCKETTTS), pockettts)
    if setting.startswith(voices.KOKORO):
        return _has_kokoro(data_dir)
    return False


def resolve_voice(  # ruff: ignore[too-many-parameters] - language fallback and custom voice configs
    primary: str,
    text: str,
    chosen_lang: str,
    data_dir: Path,
    *,
    fallback: str = "",
    bluetts: BlueTtsConfig | None = None,
    pockettts: PocketTtsConfig | None = None,
) -> tuple[str, str]:
    """Return `(voice_setting, spoken_text)` for `text` under `primary` and `chosen_lang`.

    Uses `primary` when it supports the inferred language; otherwise prefers an explicit
    user-chosen `fallback` if installed and able to speak it; otherwise picks the best installed
    fallback model matching `primary`'s gender; otherwise returns `primary` with
    `UNSUPPORTED_NOTICE` so the user hears a clear English message instead of garbled audio.
    """
    lang = inferred_language(text, chosen_lang)
    if can_speak(primary, lang):
        return primary, text
    if (
        fallback
        and can_speak(fallback, lang)
        and _is_installed(fallback, data_dir, bluetts, pockettts)
    ):
        return fallback, text
    gender = _preferred_gender(primary, bluetts, pockettts)
    if lang in BLUETTS_LANGS:
        candidate = FALLBACK_BLUETTS[gender]
        if _has_bluetts(data_dir, candidate.removeprefix(voices.BLUETTS), bluetts):
            return candidate, text
    if lang in KOKORO_LANGS and _has_kokoro(data_dir):
        return FALLBACK_KOKORO[gender], text
    return primary, UNSUPPORTED_NOTICE
