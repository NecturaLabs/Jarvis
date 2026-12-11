"""The settings the chat's `/config` shares with the config file, the `[persona]` ones too."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from pydantic import ValidationError

from jarvis import config, languages, paths
from jarvis.audit import AuditLog
from jarvis.cli.settings import apply_pc_audio

if TYPE_CHECKING:
    import argparse

    from pydantic import BaseModel

    from jarvis.chat.app import SharedSetting


def setup_persona(args: argparse.Namespace, current: config.PersonaConfig) -> config.PersonaConfig:
    """Return `[persona]` with the flags given set; the rest stays as it is.

    Raises:
        ConfigError: a value is refused; the message names the key and the limit.
    """
    given: dict[str, object] = {
        key: value
        for key, value in {
            "name": args.name,
            "personality": args.personality,
            "traits": None if args.traits is None else _traits_of(args.traits),
            "address": args.address,
        }.items()
        if value is not None
    }
    try:
        return config.PersonaConfig.model_validate(current.model_dump() | given)
    except ValidationError as exc:
        raise config.ConfigError(_refused(exc)) from exc


PC_AUDIO_SETTING = "audio.listen_to_pc"
PERSONA = "Persona"  # the /config tab the persona's text settings are under
_PERSONA_WORDS = (  # how /config names each `[persona]` key in a refusal, longest key first
    ("each of persona.traits", "Each trait"),
    ("persona.personality", "The personality"),
    ("persona.traits", "The traits list"),
    ("persona.address", "The form of address"),
    ("persona.name", "The name"),
)
TRAIT_SEPARATOR = ";"  # between traits in one text field: the default traits hold commas


@dataclass(frozen=True, slots=True)
class _Shared:
    """One of Jarvis's own settings the chat's /config shows beside its own."""

    section: str  # the config section it is in; dotted for a section inside one ("coding.chat")
    key: str
    label: str
    values: tuple[object, ...]
    heading: str  # the tab /config shows it under
    about: str
    risky: str = ""  # what turning it on means, said before it is turned on
    unit: str = ""  # "seconds": shown as 30 s, 10 min, 4 h
    zero: str = ""  # the word /config shows for 0 (or for empty text), where it means something


SHARED_SETTINGS: tuple[_Shared, ...] = (
    _Shared(
        "audio",
        "speech_speed",
        "Speaking speed",
        (0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0),
        "Voice",
        "How fast Jarvis speaks its replies; 1.0 is the voice's own pace.",
    ),
    _Shared(
        "audio",
        "listen_to_pc",
        "Take requests from PC audio",
        (False, True),
        "Listening",
        "Jarvis also hears requests spoken in the PC's own audio, such as a call or a video. "
        "They change nothing without PC audio authority.",
        "Jarvis will take requests from voices in the PC's audio, such as a call or a video; "
        "they change nothing unless you give PC audio authority.",
    ),
    _Shared(
        "audio",
        "pc_audio_recall_s",
        "Recall PC audio",
        (0, 10, 30, 60),
        "Listening",
        "Keep the last seconds of PC audio in memory so Jarvis can hear what was just said "
        "(needs PC audio on); none keeps nothing.",
        "Jarvis will keep the last seconds of the PC's audio in memory.",
        "seconds",
        "none",
    ),
    _Shared(
        "audio",
        "transcribe_languages",
        "Languages heard",
        (),
        "Listening",
        "Codes of the languages Jarvis hears (en, es), first preferred; the speech model must "
        "know each.",
    ),
    _Shared(
        "browser",
        "idle_close_s",
        "Close the browser after",
        (30.0, 60.0, 120.0, 300.0),
        "Chat",
        "How long the headless browser stays open after its last use, in the chat and by "
        "voice; the chat takes it when it opens again.",
        unit="seconds",
    ),
    _Shared(
        "agent",
        "browser",
        "Headless browser by voice",
        (False, True),
        "Voice",
        "Spoken requests can open and read pages in the headless browser too. Needs agent-browser.",
    ),
    _Shared(
        "coding",
        "back_after_s",
        "Leave coding mode after",
        (0.0, 600.0, 1800.0, 3600.0, 14400.0),
        "Mode",
        "After coding mode goes unused this long, Jarvis goes back to normal mode. never: it "
        "stays until you switch (/model normal).",
        unit="seconds",
        zero="never",
    ),
    _Shared(
        "coding.chat",
        "auto",
        "Switch mode by itself in the chat",
        (False, True),
        "Mode",
        "The model moves programming work to coding mode and back. Off: only /model and "
        "`jarvis model` switch. The chat takes it when it next opens.",
    ),
    _Shared(
        "coding.voice",
        "auto",
        "Switch mode by itself for speech",
        (False, True),
        "Mode",
        "The same for spoken requests. With a coding model of its own, a switch loads another "
        "model, so the request waits in silence for the load.",
        "Spoken requests that are programming work will switch the mode by themselves, and "
        "Jarvis is silent while a separate coding model loads.",
    ),
    _Shared(
        "persona",
        "name",
        "Name",
        (),
        PERSONA,
        "What the assistant calls itself, up to 40 characters. The wake word does not follow it.",
    ),
    _Shared(
        "persona",
        "personality",
        "Personality",
        (),
        PERSONA,
        'What it is, in one line of up to 300 characters: the prompt opens "You are <name>, '
        '<personality>."',
    ),
    _Shared(
        "persona",
        "traits",
        "Traits",
        (),
        PERSONA,
        "How it comes across: up to 8 traits of up to 100 characters, separated by semicolons. "
        "They shape only its wording.",
    ),
    _Shared(
        "persona",
        "address",
        "Form of address",
        (),
        PERSONA,
        "How it addresses you now and then, such as sir, up to 30 characters; empty uses none.",
        zero="none",
    ),
)


def _section(cfg: BaseModel, dotted: str) -> BaseModel:
    """Return the config section a dotted name such as "coding.chat" names."""
    found = cfg
    for part in dotted.split("."):
        found = getattr(found, part)
    return found


def _with_setting(model: BaseModel, dotted: str, name: str, value: object) -> BaseModel:
    """Return `model` with `name` set to `value` in its section `dotted`, each level copied."""
    head, _, rest = dotted.partition(".")
    inner = getattr(model, head)
    changed = (
        _with_setting(inner, rest, name, value) if rest else inner.model_copy(update={name: value})
    )
    return model.model_copy(update={head: changed})


def shared_settings() -> list[SharedSetting]:
    """Return the shared settings with their values in the config on disk."""
    from jarvis.chat.app import SharedSetting

    cfg = config.load()
    return [
        SharedSetting(
            f"{item.section}.{item.key}",
            item.label,
            item.values,
            _text_of(getattr(_section(cfg, item.section), item.key)),
            item.heading,
            _about(item, cfg),
            item.risky,
            item.unit,
            item.zero,
        )
        for item in SHARED_SETTINGS
    ]


def _about(item: _Shared, cfg: config.Config) -> str:
    """Return what a setting does; the languages heard also name the ones Jarvis speaks."""
    if item.key != "transcribe_languages":
        return item.about
    spoken = ", ".join(languages.spoken(cfg.audio))
    return f"{item.about} Speaks: {spoken}."


def _text_of(value: object) -> object:
    """Return a setting's value as /config shows it: a list as one text, the rest as it is."""
    if isinstance(value, tuple):
        return f"{TRAIT_SEPARATOR} ".join(str(part) for part in cast("tuple[object, ...]", value))
    if isinstance(value, list):
        return ", ".join(str(part) for part in cast("list[object]", value))
    return value


def _typed(key: str, text: str, cfg: config.Config) -> object:
    """Return a typed text setting's value: the traits and the languages heard as their lists.

    A language the speech model cannot hear is a `ConfigError` (`languages.checked`).
    """
    if key == "traits":
        return _traits_of(text)
    if key == "transcribe_languages":
        codes = [languages.heard_code(part) for part in text.split(",") if part.strip()]
        return languages.checked(cfg.audio, codes)
    return text


def _traits_of(text: str) -> tuple[str, ...]:
    """Return the traits one text holds: the parts between semicolons, none of them empty."""
    return tuple(part for part in (part.strip() for part in text.split(TRAIT_SEPARATOR)) if part)


def _refused(exc: ValidationError) -> str:
    """Return what a refused config value says: the first problem, without pydantic's wrapping."""
    return str(exc.errors()[0]["msg"]).removeprefix("Value error, ")


def _plain_refusal(exc: ValidationError) -> str:
    """Return `_refused` in plain words ("The name must not be empty."), not by the config key."""
    message = _refused(exc)
    for key, words in _PERSONA_WORDS:
        if message.startswith(key):
            return f"{words}{message.removeprefix(key)}."
    return f"{message}."


def set_shared(key: str, value: object) -> None:
    """Write one shared setting from the chat into the config on disk and audit it.

    The voice service is restarted once, when the chat's settings close (`_apply_from_chat`).

    Raises:
        ConfigError: no shared setting has that key, the value is not one of its choices, or a
            text setting is refused (nothing is written; the message is for the owner).
    """
    found = next((s for s in SHARED_SETTINGS if f"{s.section}.{s.key}" == key), None)
    text = found is not None and not found.values and isinstance(value, str)
    if found is None or not (text or value in found.values):
        msg = f"the chat cannot set {key} to {value!r}"
        raise config.ConfigError(msg)
    cfg = config.load()
    was = _text_of(getattr(_section(cfg, found.section), found.key))
    if text:
        value = _typed(found.key, str(value), cfg)
    changed = _with_setting(cfg, found.section, found.key, value)
    try:
        valid = config.Config.model_validate(changed.model_dump())
    except ValidationError as exc:
        raise config.ConfigError(_plain_refusal(exc)) from exc
    config.save(valid, base=cfg)
    value = _text_of(value)
    audit = AuditLog(paths.audit_file(), privacy=cfg.privacy)
    audit.record("setting_changed", setting=key, was=was, to=value, source="chat")
    if key == PC_AUDIO_SETTING:
        apply_pc_audio()
