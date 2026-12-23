"""The languages Jarvis hears and speaks, for `jarvisctl language` and the chat's `/config`.

Heard: `audio.transcribe_languages`, each checked against what the configured speech-to-text engine
and model know. Which languages that is comes from Jarvis's own table (`contracts/languages.json`),
never from a Voxtype command (AGENTS.md lists the only ones Jarvis runs): Whisper's own list, and
the languages Voxtype 1.3.0's model catalogue gives each of its models (read 2026-12-03). An engine
or model the table does not know is "cannot tell": a language is then taken without a check, and
said so. Spoken: English and Kokoro's own languages (`speechlang.LANGUAGES`), which need no
setting: the persona's language picks among them.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Final

from jarvis import config, contract, speechlang
from jarvis_host import voices

_LISTED: Final = contract.LANGUAGES
_SAID: Final[dict[str, str]] = _LISTED["said"]
# Whisper's languages by Voxtype's code (OpenAI's tokenizer list); a `.en` model hears English only.
WHISPER: Final[frozenset[str]] = frozenset(_LISTED["whisper"])
# Every language Jarvis has a name for: Whisper's, and the codes only other models in Voxtype's
# catalogue use.
NAMES: Final[dict[str, str]] = _LISTED["whisper"] | _LISTED["others"]
_MODELS: Final = {name: frozenset(codes) for name, codes in _LISTED["models"].items()}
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
    for start, known in _LISTED["gguf_names"]:
        if name.startswith(start):
            return _MODELS[known], _SAID["gguf_name"]
    if model.startswith("/"):
        from jarvis_host.audio.stt import gguf_architecture  # ruff: ignore[import-outside-top-level] - loads the audio stack, only for a GGUF file

        architecture = gguf_architecture(Path(model))
        if known := _LISTED["gguf_architectures"].get(architecture):
            return _MODELS[known], _SAID["gguf_architecture"].format(architecture=architecture)
    return None, _SAID["gguf_unknown"]


def _parakeet(model: str) -> tuple[frozenset[str] | None, str]:
    name = Path(model).name.lower()
    if "-v3" in name:
        return _MODELS["parakeet_v3"], _SAID["parakeet_v3"]
    if "-v2" in name:
        return _MODELS["english"], _SAID["parakeet_v2"]
    return None, _SAID["parakeet_unknown"]


def engine(audio: config.AudioConfig) -> Engine:
    """Return the engine and model `audio` sets, with the languages Jarvis knows it hears."""
    if audio.speech_server:
        return Engine("speech server", "", None, _SAID["speech_server"])
    name, model = audio.transcribe_engine, audio.transcribe_model
    file = Path(model).name.lower()
    codes: frozenset[str] | None
    if name in _LISTED["whisper_engines"]:
        if ".en" in file or "distil" in file:
            codes, why = (
                _MODELS["english"],
                _SAID["whisper_english"].format(model=Path(model).name),
            )
        else:
            codes, why = WHISPER, _SAID["whisper"]
    elif name == "gguf":
        codes, why = _gguf(model)
    elif name == "parakeet":
        codes, why = _parakeet(model)
    elif name == "sensevoice":
        codes, why = _MODELS["sensevoice"], _SAID["sensevoice"]
    elif name == "moonshine" and file in {"tiny", "base"}:
        codes, why = _MODELS["english"], _SAID["moonshine"].format(model=file)
    else:
        codes, why = None, _SAID["engine_unknown"].format(engine=name)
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
        return _SAID["not_heard"].format(
            engine=found.shown, name=name_of(code), code=code, why=found.why
        )
    if found.codes is None and code not in NAMES:
        return _SAID["no_language"].format(code=repr(code))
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
        raise LanguageError(_SAID["too_many"].format(most=MAX_HEARD))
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
        raise LanguageError(_SAID["only_one"].format(name=name_of(code)))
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
