"""The languages Jarvis hears and speaks, for `jarvisctl language` and the chat's `/config`.

Heard: `audio.transcribe_languages`, each checked against what the configured speech-to-text
engine and model know. Which languages that is comes from Jarvis's own table below, never from a
Voxtype command (AGENTS.md lists the only ones Jarvis runs): Whisper's own list, and the
languages Voxtype 1.3.0's model catalogue gives each of its models (read 2026-12-03). An engine
or model the table does not know is "cannot tell": a language is then taken without a check, and
said so. Spoken: English and Kokoro's own languages (`speechlang.LANGUAGES`), which need no
setting: the persona's language picks among them.
"""

from dataclasses import dataclass
from pathlib import Path

from jarvis import config, speechlang
from jarvis_host import voices

# Whisper's languages by Voxtype's code (OpenAI's tokenizer list); a `.en` model hears English only.
_WHISPER_NAMES: dict[str, str] = {
    "af": "Afrikaans",
    "am": "Amharic",
    "ar": "Arabic",
    "as": "Assamese",
    "az": "Azerbaijani",
    "ba": "Bashkir",
    "be": "Belarusian",
    "bg": "Bulgarian",
    "bn": "Bengali",
    "bo": "Tibetan",
    "br": "Breton",
    "bs": "Bosnian",
    "ca": "Catalan",
    "cs": "Czech",
    "cy": "Welsh",
    "da": "Danish",
    "de": "German",
    "el": "Greek",
    "en": "English",
    "es": "Spanish",
    "et": "Estonian",
    "eu": "Basque",
    "fa": "Persian",
    "fi": "Finnish",
    "fo": "Faroese",
    "fr": "French",
    "gl": "Galician",
    "gu": "Gujarati",
    "ha": "Hausa",
    "haw": "Hawaiian",
    "he": "Hebrew",
    "hi": "Hindi",
    "hr": "Croatian",
    "ht": "Haitian Creole",
    "hu": "Hungarian",
    "hy": "Armenian",
    "id": "Indonesian",
    "is": "Icelandic",
    "it": "Italian",
    "ja": "Japanese",
    "jw": "Javanese",
    "ka": "Georgian",
    "kk": "Kazakh",
    "km": "Khmer",
    "kn": "Kannada",
    "ko": "Korean",
    "la": "Latin",
    "lb": "Luxembourgish",
    "ln": "Lingala",
    "lo": "Lao",
    "lt": "Lithuanian",
    "lv": "Latvian",
    "mg": "Malagasy",
    "mi": "Maori",
    "mk": "Macedonian",
    "ml": "Malayalam",
    "mn": "Mongolian",
    "mr": "Marathi",
    "ms": "Malay",
    "mt": "Maltese",
    "my": "Burmese",
    "ne": "Nepali",
    "nl": "Dutch",
    "nn": "Norwegian Nynorsk",
    "no": "Norwegian",
    "oc": "Occitan",
    "pa": "Punjabi",
    "pl": "Polish",
    "ps": "Pashto",
    "pt": "Portuguese",
    "ro": "Romanian",
    "ru": "Russian",
    "sa": "Sanskrit",
    "sd": "Sindhi",
    "si": "Sinhala",
    "sk": "Slovak",
    "sl": "Slovenian",
    "sn": "Shona",
    "so": "Somali",
    "sq": "Albanian",
    "sr": "Serbian",
    "su": "Sundanese",
    "sv": "Swedish",
    "sw": "Swahili",
    "ta": "Tamil",
    "te": "Telugu",
    "tg": "Tajik",
    "th": "Thai",
    "tk": "Turkmen",
    "tl": "Tagalog",
    "tr": "Turkish",
    "tt": "Tatar",
    "uk": "Ukrainian",
    "ur": "Urdu",
    "uz": "Uzbek",
    "vi": "Vietnamese",
    "yi": "Yiddish",
    "yo": "Yoruba",
    "yue": "Cantonese",
    "zh": "Chinese",
}
WHISPER = frozenset(_WHISPER_NAMES)
# Every language Jarvis has a name for: Whisper's, and the codes only other models in Voxtype's
# catalogue use.
NAMES: dict[str, str] = _WHISPER_NAMES | {"fil": "Filipino", "nb": "Norwegian Bokmål"}

QWEN3_ASR = frozenset(
    [
        "zh",
        "en",
        "yue",
        "ar",
        "de",
        "fr",
        "es",
        "pt",
        "id",
        "it",
        "ko",
        "ru",
        "th",
        "vi",
        "ja",
        "tr",
        "hi",
        "ms",
        "nl",
        "sv",
        "da",
        "fi",
        "pl",
        "cs",
        "fil",
        "fa",
        "el",
        "ro",
        "hu",
        "mk",
    ]
)
NEMOTRON = frozenset(
    [
        "en",
        "es",
        "fr",
        "it",
        "pt",
        "nl",
        "de",
        "tr",
        "ru",
        "ar",
        "hi",
        "ja",
        "ko",
        "vi",
        "uk",
        "pl",
        "sv",
        "cs",
        "nb",
        "da",
        "bg",
        "fi",
        "hr",
        "sk",
        "zh",
        "hu",
        "ro",
        "et",
    ]
)
PARAKEET_V3 = frozenset(
    [
        "bg",
        "hr",
        "cs",
        "da",
        "nl",
        "en",
        "et",
        "fi",
        "fr",
        "de",
        "el",
        "hu",
        "it",
        "lv",
        "lt",
        "mt",
        "pl",
        "pt",
        "ro",
        "sk",
        "sl",
        "es",
        "sv",
        "ru",
        "uk",
    ]
)
SENSEVOICE = frozenset({"zh", "yue", "en", "ja", "ko"})
ENGLISH = frozenset({"en"})

# The GGUF models of Voxtype's catalogue, by the start of their file name (lower case).
_GGUF_MODELS: tuple[tuple[str, frozenset[str]], ...] = (
    ("qwen3-asr-", QWEN3_ASR),
    ("moonshine-streaming-", ENGLISH),
    ("moonshine-base-ja", frozenset({"ja"})),
    ("gigaam-", frozenset({"ru"})),
    ("nemotron-", NEMOTRON),
    ("sensevoicesmall", SENSEVOICE),
)
# A GGUF file named otherwise, by its `general.architecture`, where that says the languages.
_GGUF_ARCHITECTURES: dict[str, frozenset[str]] = {
    "qwen3_asr": QWEN3_ASR,
    "moonshine_streaming": ENGLISH,
    "gigaam": frozenset({"ru"}),
    "sensevoice": SENSEVOICE,
}
_WHISPER_ENGINES = frozenset({"", "whisper", "openvino"})
MAX_HEARD = 10  # as `audio.transcribe_languages` allows


@dataclass(frozen=True, slots=True)
class Engine:
    """The speech-to-text engine and model in use, and the languages it hears.

    `codes` is None when Jarvis's table does not know the model: it cannot tell.
    """

    engine: str
    model: str
    codes: frozenset[str] | None
    why: str  # where `codes` comes from, or why it is not known

    @property
    def shown(self) -> str:
        """The engine and model as one says them: `whisper small.en`."""
        return f"{self.engine or 'whisper'} {Path(self.model).name or self.model}".strip()

    def hears(self, code: str) -> bool | None:
        """Whether the engine hears `code`; None when Jarvis cannot tell."""
        return None if self.codes is None else code in self.codes


def _gguf(model: str) -> tuple[frozenset[str] | None, str]:
    name = Path(model).name.lower()
    for start, codes in _GGUF_MODELS:
        if name.startswith(start):
            return codes, "its model's languages in Voxtype's catalogue"
    if model.startswith("/"):
        from jarvis_host.audio.stt import gguf_architecture  # ruff: ignore[import-outside-top-level] - loads the audio stack, only for a GGUF file

        architecture = gguf_architecture(Path(model))
        if architecture in _GGUF_ARCHITECTURES:
            return _GGUF_ARCHITECTURES[architecture], f"the {architecture} models' languages"
    return None, "Jarvis does not know this GGUF model's languages"


def _parakeet(model: str) -> tuple[frozenset[str] | None, str]:
    name = Path(model).name.lower()
    if "-v3" in name:
        return PARAKEET_V3, "Parakeet v3's 25 European languages"
    if "-v2" in name:
        return ENGLISH, "Parakeet v2 hears English only"
    return None, "Jarvis does not know this Parakeet model's languages"


def engine(audio: config.AudioConfig) -> Engine:
    """Return the engine and model `audio` sets, with the languages Jarvis knows it hears."""
    if audio.speech_server:
        return Engine("speech server", "", None, "the speech server's own model decides that")
    name, model = audio.transcribe_engine, audio.transcribe_model
    file = Path(model).name.lower()
    codes: frozenset[str] | None
    if name in _WHISPER_ENGINES:
        if ".en" in file or "distil" in file:
            codes, why = ENGLISH, f"{Path(model).name} is an English-only Whisper model"
        else:
            codes, why = WHISPER, "Whisper's languages"
    elif name == "gguf":
        codes, why = _gguf(model)
    elif name == "parakeet":
        codes, why = _parakeet(model)
    elif name == "sensevoice":
        codes, why = SENSEVOICE, "SenseVoice's languages"
    elif name == "moonshine" and file in {"tiny", "base"}:
        codes, why = ENGLISH, f"Moonshine {file} hears English only"
    else:
        codes, why = None, f"Jarvis does not know the {name} engine's languages"
    return Engine(name, model, codes, why)


def name_of(code: str) -> str:
    """Return a language code's name, or the code itself when Jarvis has no name for it."""
    return NAMES.get(code, code)


def spoken(audio: config.AudioConfig) -> dict[str, str]:
    """Return the languages Jarvis speaks, by code: English, and Kokoro's with a Kokoro voice."""
    others = (
        {code: lang.name for code, lang in speechlang.LANGUAGES.items()}
        if audio.synth_voice.startswith(voices.KOKORO)
        else {}
    )
    return {"en": "English", **others}


def spoken_code(code: str, audio: config.AudioConfig) -> str | None:
    """Return the spoken language a heard code is (`pt` is `pt-br`), or None when it is not."""
    return next(
        (each for each in spoken(audio) if each == code or each.split("-")[0] == code), None
    )


def heard_code(text: str) -> str:
    """Return the code a heard language is given as: lower case, without a region (`pt-BR`)."""
    return text.strip().lower().replace("_", "-").split("-")[0]


class LanguageError(config.ConfigError):
    """A language cannot be added or removed; the message says why."""


def refusal(audio: config.AudioConfig, code: str) -> str | None:
    """Return why Jarvis cannot hear `code` with the engine `audio` sets, or None when it can.

    An engine Jarvis cannot check takes any code it knows a name for.
    """
    found = engine(audio)
    if found.hears(code) is False:
        return (
            f"{found.shown} does not hear {name_of(code)} ({code}): {found.why}. "
            "Choose a speech model that does (audio.transcribe_model, docs/configuration.md)"
        )
    if found.codes is None and code not in NAMES:
        return f"{code!r} is not a language code Jarvis knows (Voxtype's codes: en, fr, zh)"
    return None


def added(audio: config.AudioConfig, code: str) -> list[str]:
    """Return the heard languages with `code` added at the end (unchanged when it is there).

    Raises:
        LanguageError: `refusal` gives a reason, or the list is full.
    """
    heard = list(audio.transcribe_languages)
    if code in heard:
        return heard
    if (why := refusal(audio, code)) is not None:
        raise LanguageError(why)
    if len(heard) >= MAX_HEARD:
        msg = f"Jarvis hears at most {MAX_HEARD} languages; remove one first"
        raise LanguageError(msg)
    return [*heard, code]


def removed(audio: config.AudioConfig, code: str) -> list[str]:
    """Return the heard languages without `code` (unchanged when it is not there).

    Raises:
        LanguageError: it is the only one: Jarvis must hear at least one language.
    """
    heard = list(audio.transcribe_languages)
    if code not in heard:
        return heard
    if heard == [code]:
        msg = (
            f"{name_of(code)} is the only language Jarvis hears; add another first "
            "(`jarvisctl language add CODE`)"
        )
        raise LanguageError(msg)
    return [each for each in heard if each != code]


def checked(audio: config.AudioConfig, codes: list[str]) -> list[str]:
    """Return `codes` as a heard list, without repeats, each one checked as `added` checks it.

    Raises:
        LanguageError: one is refused, there are too many, or none is given.
    """
    heard = list(dict.fromkeys(codes))
    if not heard:
        msg = "name at least one language Jarvis hears, such as en"
        raise LanguageError(msg)
    if len(heard) > MAX_HEARD:
        msg = f"Jarvis hears at most {MAX_HEARD} languages"
        raise LanguageError(msg)
    for code in heard:
        if (why := refusal(audio, code)) is not None:
            raise LanguageError(why)
    return heard
