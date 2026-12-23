"""The web server's speech on both of its paths: made in place, and by a speech process.

The process is a `SpeechProcess` on a thread of the test, reached over its socket. A fixture with
`params=PATHS` that yields `making(request.param)` runs each test that uses it on both.
"""

import contextlib
import itertools
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast, override

from jarvis.paths import runtime_dir
from jarvis_host.speechproc.client import RemoteEngine, SpeechClient
from jarvis_host.speechproc.engine import SpeechEngine
from jarvis_host.speechproc.server import serving
from jarvis_host.webchat.speech import Speech

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    import numpy as np
    from numpy.typing import NDArray

    from jarvis.config import Config
    from jarvis_host.audio.wake import WakeWord
    from jarvis_host.speechproc.bank import VoiceBank
    from jarvis_host.speechproc.base import Engine, Lane
    from jarvis_host.speechproc.turns import Turns
    from jarvis_host.voice.parts import VadModel

IN_PLACE, BY_PROCESS = PATHS = "in place", "speech process"


@dataclass(slots=True)
class Models:
    """What stands in for the models, None for the real one; a test may change it as it goes."""

    transcribe: Callable[[NDArray[np.int16]], str] | None = None
    live_words: Callable[[NDArray[np.int16]], str | None] | None = None
    vad: Callable[[], VadModel] | None = None
    wake: Callable[[], WakeWord] | None = None

    def engine(
        self,
        cfg: Config,
        lane: Lane = "web",
        bank: VoiceBank | None = None,
        turns: Turns | None = None,
    ) -> SpeechEngine:
        """Return an engine with these models."""

        def transcribe(samples: NDArray[np.int16]) -> str:
            return "" if self.transcribe is None else self.transcribe(samples)

        def live_words(samples: NDArray[np.int16]) -> str | None:
            return None if self.live_words is None else self.live_words(samples)

        def vad() -> VadModel:
            return cast("Callable[[], VadModel]", self.vad)()

        engine = _Engine(
            cfg,
            lane,
            bank=bank,
            turns=turns,
            transcribe=None if self.transcribe is None else transcribe,
            live_words=None if self.live_words is None else live_words,
            vad=None if self.vad is None else vad,
        )
        engine.models = self
        return engine


class _Engine(SpeechEngine):
    models: Models

    @override
    def detector(self) -> WakeWord:
        return super().detector() if self.models.wake is None else self.models.wake()


class SpeechMaker:
    """Makes a web server's `Speech`, or its engine alone, on one of the two paths."""

    def __init__(self, path: str, opened: contextlib.ExitStack) -> None:
        """Make them on `path`; what they need is closed with `opened`."""
        super().__init__()
        self.path = path
        self._opened = opened
        self._numbers = itertools.count()

    def engine(self, cfg: Config, models: Models | None = None) -> Engine:
        """Return an engine with `models` in place of its own."""
        models = models or Models()
        if self.path == IN_PLACE:
            return models.engine(cfg)
        socket = runtime_dir() / f"speech-{next(self._numbers)}.sock"
        self._opened.enter_context(serving(socket, models.engine))
        client = self._opened.enter_context(contextlib.closing(SpeechClient(cfg, "web", socket)))
        return RemoteEngine(client)

    def __call__(
        self,
        cfg: Config,
        models: Models | None = None,
        speaker: Callable[[str, str], bytes] | None = None,
    ) -> Speech:
        """Return the speech of a web server."""
        return Speech(cfg, speaker=speaker, engine=self.engine(cfg, models))


@contextlib.contextmanager
def making(path: str) -> Generator[SpeechMaker]:
    """Make speech on `path`."""
    with contextlib.ExitStack() as opened:
        yield SpeechMaker(path, opened)
