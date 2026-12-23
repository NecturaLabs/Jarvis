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

from jarvis import contract
from jarvis.addresses import no_control

# The stock BlueTTS v3 voices (notmax123/BlueV3-onnx, CC-BY-4.0 LibriTTS-R speaker styles): name,
# gender, gain in dB and what it sounds like. `jarvis_host.voices` lists them.
# Gains measured on 2026-12-06 against Kokoro's -22.04 dBFS speech level over the six lines of
# `tools/voice_loudness.py`, so switching between Kokoro and BlueTTS keeps the same volume.
STOCK_BLUETTS: tuple[tuple[str, Literal["female", "male"], float, str], ...] = tuple(
    (voice["id"], voice["gender"], voice["gain_db"], voice["about"])
    for voice in contract.VOICES["bluetts"]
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
