"""A web server with a speech process of its own, whose models are stand-ins (`front_sides`)."""

import contextlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest
from front_sides import serving

from jarvis.config import AudioConfig, Config
from jarvis_host.speechproc.client import RemoteEngine, SpeechClient
from jarvis_host.speechproc.server import serving as speech_process
from jarvis_host.webchat import front
from jarvis_host.webchat.speech import Speech

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator
    from pathlib import Path

    from front_sides import Side
    from speech_paths import Models

    from jarvis_host.speechproc.bank import VoiceBank
    from jarvis_host.speechproc.base import Lane
    from jarvis_host.speechproc.engine import SpeechEngine
    from jarvis_host.speechproc.server import SpeechProcess
    from jarvis_host.speechproc.turns import Turns

type Speaks = Callable[[str, str], tuple[bytes, int]]  # (voice, words) to sound and its rate


@dataclass
class Voices:
    """What stands in for the models; a test may change it as it goes."""

    models: Models
    speak: Speaks
    folder: Path  # where the models would be
    spoken: list[tuple[str, str]] = field(default_factory=list)
    loaded: list[str] = field(default_factory=list)

    def engine(self, cfg: Config, lane: Lane, bank: VoiceBank, turns: Turns) -> SpeechEngine:
        """Return an engine for the speech process that has these models."""
        engine = self.models.engine(cfg, lane, bank, turns)

        def stream(text: str, voice: str, **_how: object) -> Iterator[tuple[bytes, int]]:
            self.spoken.append((voice, text))
            yield self.speak(voice, text)

        def load(voice: str, **_how: object) -> None:
            self.loaded.append(voice)

        vars(engine).update(stream=stream, load=load)
        return engine


@dataclass
class Pair:
    """A server, and what hears and speaks for it in a speech process of its own."""

    side: Side
    voices: Voices
    process: SpeechProcess

    @property
    def models(self) -> Models:
        """What hears."""
        return self.voices.models

    @property
    def spoken(self) -> list[tuple[str, str]]:
        """What it was asked to speak."""
        return self.voices.spoken


@contextlib.contextmanager
def speaking(
    root: Path, voices: Voices, *, rust: bool, audio: AudioConfig | None = None
) -> Generator[Pair]:
    """Run a server at `root` that speaks and hears with `voices`, over a speech process."""
    socket = root / "run" / "speech.sock"
    (voices.folder / "voices" / "kokoro").mkdir(parents=True, exist_ok=True)
    cfg = Config(data_dir=voices.folder, audio=audio or AudioConfig(wake_words=["hey_there_v2"]))
    client = SpeechClient(cfg, "web", socket)
    with pytest.MonkeyPatch.context() as patched, contextlib.closing(client):
        patched.setattr(front, "speech_socket", lambda: socket)
        speech = Speech(cfg, engine=RemoteEngine(client))
        with (
            speech_process(socket, voices.engine) as process,
            serving(root, rust=rust, speech=speech) as side,
        ):
            yield Pair(side, voices, process)
