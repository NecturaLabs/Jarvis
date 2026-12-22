"""Owner-configured local BlueTTS and Pocket TTS voice settings."""

from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_serializer,
    model_validator,
)

from jarvis.addresses import no_control

# The stock BlueTTS v3 voices (notmax123/BlueV3-onnx, CC-BY-4.0 LibriTTS-R speaker styles): name,
# gender, gain in dB and what it sounds like. `jarvis_host.voices` lists them.
# Gains measured on 2026-12-06 against Kokoro's -22.04 dBFS speech level over the six lines of
# `tools/voice_loudness.py`, so switching between Kokoro and BlueTTS keeps the same volume.
STOCK_BLUETTS: tuple[tuple[str, Literal["female", "male"], float, str], ...] = (
    ("noa", "female", -7.1, "clear and expressive, Hebrew and English"),
    ("maya", "female", -7.9, "warm and bright, Hebrew and English"),
    ("lily", "female", -6.2, "soft and gentle, Hebrew and English"),
    ("tamar", "female", -6.9, "calm and articulate, Hebrew and English"),
    ("shira", "female", -7.7, "lively and crisp, Hebrew and English"),
    ("yael", "female", -7.5, "steady and conversational, Hebrew and English"),
    ("emma", "female", -9.2, "energetic and clear, Hebrew and English"),
    ("sara", "female", -7.7, "even and friendly, Hebrew and English"),
    ("adam", "male", -7.3, "warm and balanced, Hebrew and English"),
    ("daniel", "male", -7.4, "steady and clear, Hebrew and English"),
    ("david", "male", -5.5, "calm and measured, Hebrew and English"),
    ("jonathan", "male", -6.0, "crisp and confident, Hebrew and English"),
    ("ethan", "male", -6.4, "relaxed and natural, Hebrew and English"),
    ("michael", "male", -7.6, "direct and articulate, Hebrew and English"),
    ("ariel", "male", -7.5, "bright and expressive, Hebrew and English"),
)
STOCK_BLUETTS_VOICES: frozenset[str] = frozenset(name for name, *_ in STOCK_BLUETTS)


def _safe_path(value: Path) -> Path:
    no_control(str(value))
    return value


type _Text = Annotated[str, AfterValidator(no_control)]
type _Path = Annotated[Path, AfterValidator(_safe_path)]
RVC_VOICE_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,31}$"
RvcVoiceName = Annotated[str, StringConstraints(pattern=RVC_VOICE_PATTERN)]


class _LocalVoiceSection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class BlueTtsVoiceConfig(_LocalVoiceSection):
    """One owner-configured local BlueTTS voice: a style JSON file on disk."""

    file: _Path
    about: _Text = Field(default="", max_length=200)
    gender: Literal["", "female", "male"] = ""
    accent: _Text = Field(default="", max_length=40)
    espeak_voice: _Text = Field(default="", max_length=40)
    gain_db: float | None = Field(default=None, ge=-24.0, le=18.0)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.file.is_absolute() or self.file.suffix.lower() != ".json":
            msg = "a BlueTTS voice's file must be the absolute path of a .json file"
            raise ValueError(msg)
        return self


class BlueTtsConfig(_LocalVoiceSection):
    """Owner-configured local BlueTTS voices (`bluetts:<name>`)."""

    voices: dict[RvcVoiceName, BlueTtsVoiceConfig] = Field(
        default_factory=dict[str, BlueTtsVoiceConfig]
    )

    @field_serializer("voices", when_used="json")
    @staticmethod
    def _dump_voices(voices: dict[str, BlueTtsVoiceConfig]) -> dict[str, dict[str, Any]]:
        return {
            name: voice.model_dump(mode="json", exclude_none=True) for name, voice in voices.items()
        }

    @model_validator(mode="after")
    def _no_stock_collision(self) -> Self:
        overlap = sorted(set(self.voices) & STOCK_BLUETTS_VOICES)
        if overlap:
            msg = f"custom BlueTTS voice name conflicts with built-in voice: {', '.join(overlap)}"
            raise ValueError(msg)
        return self


class PocketTtsVoiceConfig(_LocalVoiceSection):
    """One owner-configured local Pocket TTS voice (`[audio.pockettts.voices.<name>]`)."""

    file: _Path
    about: _Text = Field(default="", max_length=200)
    gender: Literal["", "female", "male"] = ""
    accent: _Text = Field(default="", max_length=40)
    gain_db: float | None = Field(default=None, ge=-24.0, le=18.0)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    lsd_steps: int | None = Field(default=None, ge=1, le=16)
    precision: Literal["", "mixed", "int8", "fp32"] = ""

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.file.is_absolute() or self.file.suffix.lower() != ".npz":
            msg = "a Pocket TTS voice's file must be the absolute path of a .npz file"
            raise ValueError(msg)
        return self


class PocketTtsConfig(_LocalVoiceSection):
    """Owner-configured local Pocket TTS voices (`pockettts:<name>`)."""

    voices: dict[RvcVoiceName, PocketTtsVoiceConfig] = Field(
        default_factory=dict[str, PocketTtsVoiceConfig]
    )

    @field_serializer("voices", when_used="json")
    @staticmethod
    def _dump_voices(voices: dict[str, PocketTtsVoiceConfig]) -> dict[str, dict[str, Any]]:
        return {
            name: voice.model_dump(mode="json", exclude_none=True) for name, voice in voices.items()
        }
