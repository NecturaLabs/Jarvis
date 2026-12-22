"""Speech to text on another machine of the owner's, so this PC's graphics card stays the model's.

The server is whisper.cpp's own `whisper-server` (`docs/speech-server.md`), which keeps its model
loaded: a request takes a few tenths of a second, where Voxtype loads the model for every one. It
has no password, so it must admit only this PC, and no encryption, so `audio.speech_server` takes
only an address on this PC or in Tailscale's range, and the latter is reached through Tailscale's
own link or not at all. When it does not answer, Voxtype transcribes here instead.
"""

import functools
import io
import json
import logging
import math
import socket
import threading
import time
from typing import TYPE_CHECKING

import httpx
import numpy as np

from jarvis.addresses import loopback
from jarvis.jsonutil import obj
from jarvis_host.audio.base import RATE
from jarvis_host.audio.stt import is_phantom, stop_asked, write_wav
from jarvis_host.audioerror import AudioError, AudioProgramStoppedError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from numpy.typing import NDArray

log = logging.getLogger(__name__)

CONNECT_S = 0.5  # a machine that is off costs a request this long, once in `REST_S`
READ_S = 5.0  # an answer takes under two seconds; one this late is better made here
READ_PER_S = 0.1  # more time for each second of sound
ANSWER_BYTES = 1_000_000  # far more than half a minute of words takes
REST_S = 30.0  # how long a server that failed is not asked again
WINDOW_S = 30  # what Whisper hears at once; a longer recording is sent in parts
PART_S = 25  # a part's length before its end moves to a quiet moment, at most
CUT_S = 5  # how far it may move
# With Tailscale down its addresses would go out on the ordinary network, unencrypted (some
# providers use the same range). httpcore ties the connection to Tailscale's link once it is open
# and before anything is written to it, so another machine may see a connection but no sound.
TAILSCALE_LINK = (socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"tailscale0")


def parts(samples: NDArray[np.int16]) -> list[NDArray[np.int16]]:
    """Return a recording as parts Whisper hears at once, cut at quiet moments.

    Asked for no timestamps, whisper-server cuts a longer one at every 30 seconds itself, in the
    middle of a word or not, and loses the words there.
    """
    found, tenth = [], RATE // 10
    while len(samples) > WINDOW_S * RATE:
        mark = len(samples) // math.ceil(len(samples) / (PART_S * RATE))
        low = mark - CUT_S * RATE
        near = samples[low : mark + CUT_S * RATE].astype(np.float32)
        energy = (near[: len(near) // tenth * tenth].reshape(-1, tenth) ** 2).mean(axis=1)
        end = low + int(np.argmin(energy)) * tenth + tenth // 2
        found.append(samples[:end])
        samples = samples[end:]
    return [*found, samples]


def _check_stop() -> None:
    """Give up when the run was stopped.

    Raises:
        AudioProgramStoppedError: it was.
    """
    if stop_asked():
        msg = "the transcription was stopped: its speech went on"
        raise AudioProgramStoppedError(msg)


class SpeechServerError(AudioError):
    """The speech server gave no transcript: the request is transcribed on this PC."""

    wordless = True


@functools.cache
def speech_server(url: str) -> SpeechServer | None:
    """Return the server at `url` (`audio.speech_server`), None when that is empty.

    One per address in this process, so what one caller learns of a server that is off spares the
    others the wait.
    """
    return SpeechServer(url) if url else None


class SpeechServer:
    """One `whisper-server`, asked for a whole recording's words at a time."""

    def __init__(
        self,
        url: str,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Ask the server at `url` (`audio.speech_server`); the other two are for tests."""
        super().__init__()
        self._url = url
        self._transport = transport
        self._clock = clock
        self._rests_until = float("-inf")

    def transcribe(
        self, samples: NDArray[np.int16], languages: Sequence[str] = (), prompt: str = ""
    ) -> str:
        """Return what `samples` say, in one of `languages` (none: any, as Whisper detects it).

        More than half a minute is sent in `parts`, so another recording can go between them.
        Speech that Whisper takes for another language is heard again in the first of `languages`.
        `prompt` hints Whisper with words to expect. Whisper's full window is always used: a
        shorter one makes it repeat itself. Inside a `stoppable` block that was stopped the words
        are dropped (`AudioProgramStoppedError`) and nothing more is sent; a part itself is too
        short to be worth cutting.

        Raises:
            SpeechServerError: no transcript came back, or the server failed a moment ago.
        """
        if self._clock() < self._rests_until:
            msg = "the speech server did not answer a moment ago"
            raise SpeechServerError(msg)
        heard: list[str] = []
        sound = parts(samples)
        for part in sound:
            try:
                text = self._words(part, languages, prompt)
            except (httpx.HTTPError, ValueError) as exc:
                self._rests_until = self._clock() + REST_S
                msg = f"the speech server gave no transcript: {type(exc).__name__}"
                raise SpeechServerError(msg) from exc
            _check_stop()
            # For a stretch of quiet Whisper writes a full stop, or a phrase such as "Thank you.".
            if any(map(str.isalnum, text)) and not (len(sound) > 1 and is_phantom(text)):
                heard += text.split()
        return " ".join(heard)

    def _words(self, samples: NDArray[np.int16], languages: Sequence[str], prompt: str) -> str:
        """Return what one part says, heard again in the first language if taken for another."""
        pinned = languages[0] if len(languages) == 1 else "auto"
        several = len(languages) > 1
        text, spoken = self._ask(samples, pinned, prompt, tell_language=several)
        if several and spoken and spoken not in languages:
            _check_stop()
            text, _ = self._ask(samples, languages[0], prompt)
        return text

    def wake(self, otherwise: Callable[[], object]) -> threading.Thread:
        """Have the server ready for a request being said; run `otherwise` if it does not answer.

        It is sent half a second of silence, on a thread of its own (returned): a graphics card
        left idle for a few seconds takes 0.2 to 0.4 s longer over its next recording.
        """

        def ping() -> None:
            try:
                self.transcribe(np.zeros(RATE // 2, np.int16), ["en"])
            except SpeechServerError as exc:
                log.warning("%s; the next request is transcribed on this PC", exc)
                otherwise()

        thread = threading.Thread(target=ping, name="jarvis-speech-server-wake", daemon=True)
        thread.start()
        return thread

    def answers(self) -> bool:
        """Whether the server answers now, transcribing nothing."""
        try:
            with self._client(CONNECT_S * 2) as client:
                return client.get("/health").status_code == httpx.codes.OK
        except httpx.HTTPError:
            return False

    def _link(self) -> httpx.HTTPTransport:
        here = loopback(httpx.URL(self._url).host)
        return httpx.HTTPTransport(
            trust_env=False, socket_options=None if here else [TAILSCALE_LINK]
        )

    def _client(self, read_s: float) -> httpx.Client:
        # No redirects and no proxy from the environment: the sound goes to this address only.
        return httpx.Client(
            base_url=self._url,
            timeout=httpx.Timeout(read_s, connect=CONNECT_S),
            transport=self._transport or self._link(),
            follow_redirects=False,
            trust_env=False,
        )

    def _ask(
        self,
        samples: NDArray[np.int16],
        language: str,
        prompt: str,
        *,
        tell_language: bool = False,
    ) -> tuple[str, str]:
        """Return the words and, with `tell_language`, its code ("" when the server does not say).

        Raises:
            ValueError: the answer is no transcript.
        """
        wav = io.BytesIO()
        write_wav(wav, samples)
        # Asked for the language too, the server listens twice: only where several are configured.
        fields = {
            "language": language,
            "temperature": "0",
            "temperature_inc": "0.2",
            "no_timestamps": "true",
            "response_format": "verbose_json" if tell_language else "json",
        } | ({"prompt": prompt} if prompt else {})
        allowed_s = READ_S + len(samples) / RATE * READ_PER_S
        give_up = self._clock() + allowed_s
        body = bytearray()
        with (
            self._client(allowed_s) as client,
            client.stream(
                "POST",
                "/inference",
                files={"file": ("speech.wav", wav.getvalue(), "audio/wav")},
                data=fields,
            ) as answer,
        ):
            if answer.status_code != httpx.codes.OK:
                msg = f"HTTP {answer.status_code}"
                raise ValueError(msg)
            # httpx's own timeout starts again with every byte that comes.
            for piece in answer.iter_bytes():
                body += piece
                if len(body) > ANSWER_BYTES or self._clock() > give_up:
                    msg = "the answer is too long or too slow"
                    raise ValueError(msg)
        said = obj(json.loads(body))
        text, heard_in = said.get("text"), obj(said.get("language_probabilities"))
        if not isinstance(text, str):
            msg = "no text in the answer"
            raise ValueError(msg)  # ruff: ignore[type-check-without-type-error] - a bad answer, not a bad argument
        likely = {code: p for code, p in heard_in.items() if isinstance(p, int | float)}
        return text, max(likely, key=likely.__getitem__, default="")
