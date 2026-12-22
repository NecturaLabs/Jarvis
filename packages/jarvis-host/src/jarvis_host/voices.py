"""The voices Jarvis can speak with, each with a short description (`jarvisctl voice`).

The catalogue is the Kokoro voices below plus the owner's RVC voices (`[audio.rvc.voices]`,
`jarvis_host.rvc`), each an RVC model that converts a Kokoro or Piper voice's speech.

Jarvis reads text with American English sounds for an `a*` voice and British (RP) for a `b*`
one (`kokoro.py`), so only those 28 voices of Kokoro's voice file are listed; the others are
voices for other languages and sound wrong with English sounds. The grade is the voice's overall
grade in Kokoro's own VOICES.md (how much and how good its training audio was), shown only in
`jarvisctl voice`; the description says what it sounds like, from listeners' write-ups, and says
nothing about grades. The model and the owner know a voice by its plain name ("Heart").

The voices speak at levels up to 8 dB apart, so each has a gain that brings its speech to the
median of all 28 (`tools/voice_loudness.py` measures them: the RMS of the 20 ms frames within
40 dB of the loudest, over six sentences, at speed 1.0, measured 2026-11-28 on voices-v1.0.bin).

A blend of listed voices (`bf_emma*0.6+af_nicole*0.4`) is a voice of its own: Kokoro speaks with
the weighted mean of their style vectors, at their weighted gain, with the accent of the heaviest.
"""

import math
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from jarvis import wording
from jarvis.config import MAX_SPEECH_SPEED, MIN_SPEECH_SPEED
from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Result,
    current_request,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import BlueTtsConfig, Config, PocketTtsConfig, RvcConfig

KOKORO = "kokoro:"
BLUETTS = "bluetts:"
POCKETTTS = "pockettts:"
RVC = "rvc:"
SET_VOICE = "set_voice"
DEFAULT_FEMALE = "af_heart"  # the voice "female" picks
DEFAULT_MALE = "am_michael"  # the voice "male" picks


@dataclass(frozen=True, slots=True)
class Voice:
    """One voice: its id, accent, gender, grade, what it sounds like and its gain in dB.

    An RVC voice has the `rvc:` prefix, no accent, the gender its settings give it (or none),
    and grade "RVC".
    """

    id: str
    accent: str
    gender: str
    grade: str
    about: str
    gain_db: float
    prefix: str = KOKORO

    @property
    def setting(self) -> str:
        """The voice as `audio.voice` takes it."""
        return self.prefix + self.id

    @property
    def choice(self) -> str:
        """The name `set_voice` and `jarvisctl voice` take: a Kokoro id, or `rvc:<name>`."""
        return self.id if self.prefix == KOKORO else self.setting

    @property
    def name(self) -> str:
        """The plain name the owner hears ("Heart" for `af_heart`); an RVC voice is its own.

        A blend is named by its parts, heaviest first ("Emma and Nicole").
        """
        if self.prefix == RVC:
            return self.id
        if self.prefix in {BLUETTS, POCKETTTS}:
            return self.id.capitalize()
        parts = blend_parts(self.id)
        if parts is not None:
            return " and ".join(_plain(part) for part, _weight in parts)
        return _plain(self.id)

    @property
    def summary(self) -> str:
        """What the voice is, in a few words."""
        if self.prefix == RVC:
            return f"{self.about or 'an RVC voice'} (RVC)"
        if self.prefix == BLUETTS:
            kind = f"BlueTTS {self.gender}" if self.gender else "BlueTTS"
            return f"{kind}, {self.about}"
        if self.prefix == POCKETTTS:
            kind = f"Pocket TTS {self.gender}" if self.gender else "Pocket TTS"
            return f"{kind}, {self.about}"
        return f"{self.accent} {self.gender}, {self.about}"


def _plain(voice_id: str) -> str:
    return voice_id.split("_", 1)[-1].capitalize()


def _v(voice_id: str, grade: str, gain_db: float, about: str) -> Voice:
    accent = {"a": "American", "b": "British"}[voice_id[0]]
    gender = {"f": "female", "m": "male"}[voice_id[1]]
    return Voice(voice_id, accent, gender, grade, about, gain_db)


VOICES: tuple[Voice, ...] = (
    _v("af_heart", "A", +1.6, "warm and expressive, steady pace; the default"),
    _v("af_bella", "A-", +0.4, "warm and inviting, lively"),
    _v("af_nicole", "B-", +0.1, "calm and close, slow with long pauses"),
    _v("af_aoede", "C+", -3.4, "soft and melodic"),
    _v("af_kore", "C+", -2.5, "bright, youthful and energetic"),
    _v("af_sarah", "C+", -0.4, "friendly and easygoing"),
    _v("af_alloy", "C", -0.1, "even and neutral"),
    _v("af_nova", "C", +4.9, "high-energy, like a broadcaster"),
    _v("af_sky", "C-", +1.8, "airy, lower than the other female voices"),
    _v("af_jessica", "D", +1.0, "crisp and professional, reads fast"),
    _v("af_river", "D", +0.4, "calm and measured, reads fast"),
    _v("am_michael", "C+", +2.5, "polished and professional"),
    _v("am_fenrir", "C+", -1.6, "forceful and firm"),
    _v("am_puck", "C+", -2.6, "playful and light"),
    _v("am_echo", "D", +0.2, "even and plain, darker"),
    _v("am_eric", "D", -0.3, "warm storyteller, the highest of the male voices"),
    _v("am_liam", "D", +0.4, "young and laid-back"),
    _v("am_onyx", "D", +0.6, "very deep and theatrical"),
    _v("am_adam", "F+", -2.8, "deep and commanding"),
    _v("am_santa", "D-", +1.5, "deep and jolly"),
    _v("bf_emma", "B-", -0.4, "warm narrator, bright"),
    _v("bf_isabella", "C", -3.0, "youthful and animated"),
    _v("bf_alice", "D", -0.6, "refined classic British, much pitch movement"),
    _v("bf_lily", "D", -0.1, "gentle and airy"),
    _v("bm_george", "C", -0.3, "mature and authoritative"),
    _v("bm_fable", "C", +2.5, "storyteller"),
    _v("bm_lewis", "D+", +2.2, "natural and conversational"),
    _v("bm_daniel", "D", -0.1, "businesslike and clear, flat pitch"),
)


def _b(voice_id: str, gender: str, gain_db: float, about: str) -> Voice:
    return Voice(
        voice_id,
        "BlueTTS",
        gender,
        "v3",
        about,
        gain_db,
        BLUETTS,
    )


# BlueTTS v3 voices (notmax123/BlueV3-onnx, CC-BY-4.0 LibriTTS-R speaker styles).
# Gains measured on 2026-12-06 against Kokoro's -22.04 dBFS speech level over the six lines of
# `tools/voice_loudness.py`, so switching between Kokoro and BlueTTS keeps the same volume.
BLUETTS_VOICES: tuple[Voice, ...] = (
    _b("noa", "female", -7.1, "clear and expressive, Hebrew and English"),
    _b("maya", "female", -7.9, "warm and bright, Hebrew and English"),
    _b("lily", "female", -6.2, "soft and gentle, Hebrew and English"),
    _b("tamar", "female", -6.9, "calm and articulate, Hebrew and English"),
    _b("shira", "female", -7.7, "lively and crisp, Hebrew and English"),
    _b("yael", "female", -7.5, "steady and conversational, Hebrew and English"),
    _b("emma", "female", -9.2, "energetic and clear, Hebrew and English"),
    _b("sara", "female", -7.7, "even and friendly, Hebrew and English"),
    _b("adam", "male", -7.3, "warm and balanced, Hebrew and English"),
    _b("daniel", "male", -7.4, "steady and clear, Hebrew and English"),
    _b("david", "male", -5.5, "calm and measured, Hebrew and English"),
    _b("jonathan", "male", -6.0, "crisp and confident, Hebrew and English"),
    _b("ethan", "male", -6.4, "relaxed and natural, Hebrew and English"),
    _b("michael", "male", -7.6, "direct and articulate, Hebrew and English"),
    _b("ariel", "male", -7.5, "bright and expressive, Hebrew and English"),
)


def rvc_voices(rvc: RvcConfig) -> tuple[Voice, ...]:
    """Return the owner's RVC voices, by name."""
    return tuple(
        Voice(name, "", voice.gender, "RVC", voice.about, 0.0, RVC)
        for name, voice in sorted(rvc.voices.items())
    )


def custom_bluetts_voices(bluetts: BlueTtsConfig | None) -> tuple[Voice, ...]:
    """Return the owner's configured local BlueTTS voices, by name."""
    if bluetts is None or not bluetts.voices:
        return ()
    stock_ids = {v.id for v in BLUETTS_VOICES}
    return tuple(
        Voice(
            name,
            voice.accent or "BlueTTS",
            voice.gender,
            "custom",
            voice.about or "a local BlueTTS voice",
            voice.gain_db or 0.0,
            BLUETTS,
        )
        for name, voice in sorted(bluetts.voices.items())
        if name not in stock_ids
    )


def custom_pockettts_voices(pockettts: PocketTtsConfig | None) -> tuple[Voice, ...]:
    """Return the owner's configured local Pocket TTS voices, by name."""
    if pockettts is None or not pockettts.voices:
        return ()
    return tuple(
        Voice(
            name,
            voice.accent or "Pocket TTS",
            voice.gender,
            "custom",
            voice.about or "a local Pocket TTS voice",
            voice.gain_db or 0.0,
            POCKETTTS,
        )
        for name, voice in sorted(pockettts.voices.items())
    )


def catalogue(
    rvc: RvcConfig | None = None,
    bluetts: BlueTtsConfig | None = None,
    pockettts: PocketTtsConfig | None = None,
) -> tuple[Voice, ...]:
    """Return every voice: Kokoro, BlueTTS (stock + custom), Pocket TTS, then RVC voices."""
    base = (
        VOICES
        + BLUETTS_VOICES
        + custom_bluetts_voices(bluetts)
        + custom_pockettts_voices(pockettts)
    )
    return base if rvc is None else base + rvc_voices(rvc)


MIN_BLEND = 2  # voices in one blend, at least
MAX_BLEND = 4  # and at most


def blend_parts(spec: str) -> tuple[tuple[str, float], ...] | None:
    """Return a blend's listed voices with weights that add up to 1, heaviest first.

    `spec` is `<id>*<weight>+<id>*<weight>...` (a weight left out is 1), with or without
    `kokoro:`. None when `spec` is not a blend of MIN_BLEND to MAX_BLEND listed voices, each
    named once with a positive weight.
    """
    text = spec.strip().lower().removeprefix(KOKORO)
    if "+" not in text:
        return None
    parts: list[tuple[str, float]] = []
    for piece in text.split("+"):
        voice_id, _star, weight = piece.strip().partition("*")
        try:
            share = float(weight) if weight.strip() else 1.0
        except ValueError:
            return None
        if not 0 < share < float("inf") or not any(v.id == voice_id.strip() for v in VOICES):
            return None
        parts.append((voice_id.strip(), share))
    ids = [voice_id for voice_id, _share in parts]
    if not MIN_BLEND <= len(parts) <= MAX_BLEND or len(set(ids)) != len(ids):
        return None
    total = sum(share for _id, share in parts)
    weighed = [(voice_id, share / total) for voice_id, share in parts]
    return tuple(sorted(weighed, key=lambda part: -part[1]))


def blend_id(parts: tuple[tuple[str, float], ...]) -> str:
    """Return the one way a blend is written, heaviest first, weights to two places."""
    return "+".join(f"{voice_id}*{weight:.2f}" for voice_id, weight in parts)


def _blend(parts: tuple[tuple[str, float], ...]) -> Voice:
    listed = {v.id: v for v in VOICES}
    heaviest = listed[parts[0][0]]
    genders = {listed[voice_id].gender for voice_id, _weight in parts}
    level = sum(weight * 10 ** (listed[voice_id].gain_db / 20) for voice_id, weight in parts)
    shares = ", ".join(f"{round(w * 100)}% {_plain(voice_id)}" for voice_id, w in parts)
    return Voice(
        blend_id(parts),
        heaviest.accent,
        genders.pop() if len(genders) == 1 else "mixed",
        "blend",
        f"a blend of {shares}",
        20 * math.log10(level),
    )


def find(
    name: str,
    rvc: RvcConfig | None = None,
    bluetts: BlueTtsConfig | None = None,
    pockettts: PocketTtsConfig | None = None,
) -> Voice | None:
    """Return the catalogue voice called `name`, else None.

    A Kokoro voice is named by its id or its plain name ("heart"), with or without `kokoro:`;
    an RVC voice with or without `rvc:` (a Kokoro voice of the same name wins without it).
    "female" and "male" are the default voice of each. A blend of listed voices
    (`blend_parts`) is found as itself.
    """
    wanted = name.strip().lower()
    if wanted.startswith(RVC):
        return next((v for v in rvc_voices(rvc) if v.setting == wanted), None) if rvc else None
    if wanted.startswith(BLUETTS):
        all_blue = BLUETTS_VOICES + custom_bluetts_voices(bluetts)
        return next((v for v in all_blue if v.setting == wanted), None)
    if wanted.startswith(POCKETTTS):
        return next((v for v in custom_pockettts_voices(pockettts) if v.setting == wanted), None)
    parts = blend_parts(wanted)
    if parts is not None:
        return _blend(parts)
    wanted = wanted.removeprefix(KOKORO)
    wanted = {"female": DEFAULT_FEMALE, "male": DEFAULT_MALE}.get(wanted, wanted)
    kokoro_match = next(
        (v for v in VOICES if v.id == wanted or v.name.casefold() == wanted),
        None,
    )
    if kokoro_match is not None or name.strip().lower().startswith(KOKORO):
        return kokoro_match
    extra = catalogue(rvc, bluetts, pockettts)[len(VOICES) :]
    by_id = next((v for v in extra if v.id == wanted), None)
    return by_id or next((v for v in extra if v.name.casefold() == wanted), None)


def with_voice(config: Config, setting: str) -> Config:
    """Return the same configuration with a different speaking voice."""
    audio = type(config.audio).model_validate(config.audio.model_dump() | {"voice": setting})
    return config.model_copy(update={"audio": audio})


def _owner_only(args: dict[str, Any]) -> dict[str, Any]:
    request = current_request()
    if (
        request is None
        or not request.may_act_for_owner
        or not (request.delegated or request.sandboxed or request.words.strip())
        or request.scheduled
    ):
        because = ""
        if request is not None and request.foreign:
            because = wording.HEARD
        elif request is not None and request.scheduled:
            because = wording.SCHEDULED
        raise OperationRefusedError(wording.owner_only("change the speaking voice", because))
    return args


class VoiceControl:
    """The voice actually in use by the running speaker."""

    def __init__(  # ruff: ignore[too-many-parameters] - voice setting, callbacks and custom voice catalogues
        self,
        setting: str,
        switch: Callable[[Voice], None] | None = None,
        rvc: RvcConfig | None = None,
        *,
        respeed: Callable[[float], None] | None = None,
        bluetts: BlueTtsConfig | None = None,
        pockettts: PocketTtsConfig | None = None,
    ) -> None:
        """Start with `setting`; `rvc`, `bluetts` and `pockettts` add custom voices.

        `switch` changes the voice and `respeed` how fast it speaks (`audio.speech_speed`).
        """
        super().__init__()
        self._setting = setting
        self._changing = threading.Lock()
        self._switch = switch
        self._respeed = respeed
        self._voices = catalogue(rvc, bluetts, pockettts)
        self._rvc = rvc
        self._bluetts = bluetts
        self._pockettts = pockettts

    def setting(self) -> str:
        """Return the current speaking voice setting (for example, `kokoro:bf_emma`)."""
        return self._setting

    def reload(self, change: Callable[[str], str]) -> None:
        """Apply a saved output setting and remember the resulting voice."""
        with self._changing:
            self._setting = change(self._setting)

    def _run(self, args: dict[str, Any]) -> Result:
        _owner_only(args)
        with self._changing:
            return self._change(args)

    def _change(self, args: dict[str, Any]) -> Result:
        """Apply a spoken change while holding the voice settings lock.

        Raises:
            OperationError: A requested setting is invalid or unavailable.
        """
        if "voice" not in args and "speed" not in args:
            msg = "name a voice or a speed to change."
            raise OperationError(msg)
        said: list[str] = []
        if "speed" in args:
            if self._respeed is None:
                msg = "the speed can only be changed while the voice service runs"
                raise OperationError(msg)
            speed = float(args["speed"])
            self._respeed(speed)
            said.append(f"The speaking speed is now {speed:g} times the voice's own pace.")
        if "voice" in args:
            if self._switch is None:
                msg = "the voice can only be switched while the voice service runs"
                raise OperationError(msg)
            chosen = find(str(args["voice"]), self._rvc, self._bluetts, self._pockettts)
            if chosen is None:
                msg = "that voice is not in the catalogue. Choose one of the listed voices."
                raise OperationError(msg)
            self._switch(chosen)
            self._setting = chosen.setting
            said.insert(0, f"The speaking voice is now {chosen.name}.")
        return Result(" ".join(said), acted=True)

    def _summary(self, args: dict[str, Any]) -> str:
        """The words of a question about a voice: its plain name, never its ID."""
        if "voice" not in args:
            return f"speak at {float(args.get('speed', 1.0)):g} times the voice's pace"
        chosen = find(str(args["voice"]), self._rvc, self._bluetts, self._pockettts)
        return f"switch my speaking voice to {chosen.name if chosen else args['voice']}"

    def operation(self) -> Operation:
        """Let Jarvis select a fixed catalogue voice for a spoken request."""
        listed = "\n".join(f"{v.choice} ({v.name}): {v.summary}" for v in self._voices)
        return Operation(
            "set_voice",
            "Change the speaking voice or its speed (1 normal) when the owner asks. Pick the ID "
            "that fits their description; name a voice by its name, never its ID:\n" + listed,
            {
                "type": "object",
                "properties": {
                    "voice": {"type": "string", "enum": [v.choice for v in self._voices]},
                    "speed": {
                        "type": "number",
                        "minimum": MIN_SPEECH_SPEED,
                        "maximum": MAX_SPEECH_SPEED,
                    },
                },
                "additionalProperties": False,
            },
            self._run,
            prepare=_owner_only,
            # The voice is saved in the config: an action like any other.
            side_effect=True,
            spoken_summary=self._summary,
            contained=True,
            clamped=frozenset({"speed"}),
        )


def gender(
    setting: str,
    rvc: RvcConfig | None = None,
    bluetts: BlueTtsConfig | None = None,
    pockettts: PocketTtsConfig | None = None,
) -> str:
    """Return the gender of the voice `setting` names: "female", "male", "mixed", or "" for none."""
    found = find(setting, rvc, bluetts, pockettts)
    return "" if found is None else found.gender


def gain(voice_id: str) -> float:
    """Return the factor that brings Kokoro voice `voice_id` to the common level (1: unlisted)."""
    found = find(voice_id)
    return 1.0 if found is None else 10 ** (found.gain_db / 20)
