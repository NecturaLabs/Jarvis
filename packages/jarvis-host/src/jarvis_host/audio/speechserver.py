"""Speech to text on another machine of the owner's, so this PC's graphics card stays the model's.

The server is whisper.cpp's own `whisper-server` (`docs/speech-server.md`), which keeps its model
loaded: a request takes a few tenths of a second, where Voxtype loads the model for every one. It
has no password, so it must admit only this PC, and no encryption, so `audio.speech_server` takes
only an address on this PC or in Tailscale's range, and the latter is reached through Tailscale's
own link or not at all. While it is set it alone turns speech into text: what it does not hear is
not heard.
"""

import functools
import io
import json
import logging
import math
import socket
import threading
import time
from concurrent.futures import Future, wait
from typing import TYPE_CHECKING

import httpx
import numpy as np

from jarvis.addresses import loopback
from jarvis.jsonutil import obj
from jarvis_host.audio.base import RATE
from jarvis_host.audio.stt import is_phantom, stop_asked, write_wav
from jarvis_host.audioerror import AudioProgramStoppedError, SpeechServerError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from numpy.typing import NDArray

log = logging.getLogger(__name__)

CONNECT_S = 0.5  # a machine that is off costs each try this long
# The server hears one recording at a time, in under two seconds each. This long covers a wait
# behind the eight the web chat may be dictating and a video's part, or for a server just started:
# nothing else can hear a recording, so giving up early only loses its words.
READ_S = 20.0
READ_PER_S = 0.1  # more time for each second of sound
AGAIN_S = 0.5  # the pause before a recording is sent a second time
STOP_POLL_S = 0.05  # how often a wait for an answer looks whether the run was stopped
# Live words and the wake word's ping are made again soon, so a server that is off or stuck must
# not hold up the recordings behind them.
PASSING_READ_S = 5.0
PASSING_REST_S = 5.0  # how long after a failure none of them is made
ANSWER_BYTES = 1_000_000  # far more than half a minute of words takes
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


def _unless_stopped[T](ask: Callable[[], T], check_stop: Callable[[], None]) -> T:
    """Return what `ask` does, or stop waiting for it once `check_stop` raises.

    It runs on a thread of its own, since a socket being read can't be told to give up: a stopped
    one is left to end by itself, its answer dropped.
    """
    check_stop()
    answer: Future[T] = Future()

    # Each side drops the future once it has a failure: the failure holds their frames, and the
    # cycle would keep its connection open until the garbage collector came round.
    def run(answer: Future[T]) -> None:
        try:
            answer.set_result(ask())
        except BaseException as exc:  # ruff: ignore[catch-exception-or-base-exception] - raised again by the caller
            answer.set_exception(exc)
            del answer

    threading.Thread(
        target=run, args=(answer,), name="jarvis-speech-server-ask", daemon=True
    ).start()
    try:
        while not wait([answer], STOP_POLL_S).done:
            check_stop()
        return answer.result()
    finally:
        del answer


class _ServerFaultError(ValueError):
    """The server answered that it failed (5xx)."""

    wordless = True


@functools.cache
def speech_server(url: str) -> SpeechServer | None:
    """Return the server at `url` (`audio.speech_server`), None when that is empty.

    One per address in this process, so what one caller learns of a server that is off spares the
    others' small calls the wait.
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
        pause: Callable[[float], None] = time.sleep,
    ) -> None:
        """Ask the server at `url` (`audio.speech_server`); the other three are for tests."""
        super().__init__()
        self._url = url
        self._transport = transport
        self._clock = clock
        self._pause = pause
        self._rests_until = float("-inf")
        self._ended = threading.Event()

    def stop(self) -> None:
        """End every wait for the server, and ask it nothing more: this process is ending."""
        self._ended.set()

    def _check_stop(self) -> None:
        """Give up when the run was stopped, or the process is ending.

        Raises:
            AudioProgramStoppedError: it was, or it is.
        """
        if stop_asked() or self._ended.is_set():
            msg = "the transcription was stopped: its speech went on, or Jarvis is ending"
            raise AudioProgramStoppedError(msg)

    def transcribe(
        self,
        samples: NDArray[np.int16],
        languages: Sequence[str] = (),
        prompt: str = "",
        *,
        passing: bool = False,
    ) -> str:
        """Return what `samples` say, in one of `languages` (none: any, as Whisper detects it).

        More than half a minute is sent in `parts`, so another recording can go between them.
        Speech that Whisper takes for another language is heard again in the first of `languages`.
        `prompt` hints Whisper with words to expect. Whisper's full window is always used: a
        shorter one makes it repeat itself. Inside a `stoppable` block that was stopped the words
        are dropped (`AudioProgramStoppedError`) at once and nothing more is sent.

        A part whose connection fails or breaks off, or that gets a 5xx, is sent once more after
        `AGAIN_S`; one whose answer takes too long is not. A `passing` call, one that another soon
        replaces (live words, the wake word's ping), is tried once, waited for less, and not made
        for `PASSING_REST_S` after a failure.

        Raises:
            SpeechServerError: no transcript came back, or a `passing` call was not made.
        """
        if passing and self._clock() < self._rests_until:
            msg = "the speech server did not answer a moment ago"
            raise SpeechServerError(msg)
        heard: list[str] = []
        sound = parts(samples)
        for part in sound:
            try:
                text = self._words(part, languages, prompt, passing=passing)
            except (httpx.HTTPError, ValueError) as exc:
                self._rests_until = self._clock() + PASSING_REST_S
                msg = f"the speech server gave no transcript: {type(exc).__name__}"
                raise SpeechServerError(msg) from exc
            self._check_stop()
            # For a stretch of quiet Whisper writes a full stop, or a phrase such as "Thank you.".
            if any(map(str.isalnum, text)) and not (len(sound) > 1 and is_phantom(text)):
                heard += text.split()
        return " ".join(heard)

    def _words(
        self,
        samples: NDArray[np.int16],
        languages: Sequence[str],
        prompt: str,
        *,
        passing: bool,
    ) -> str:
        """Return what one part says, heard again in the first language if taken for another."""
        pinned = languages[0] if len(languages) == 1 else "auto"
        several = len(languages) > 1
        ask = functools.partial(self._answered, samples, prompt=prompt, passing=passing)
        text, spoken = ask(pinned, tell_language=several)
        if several and spoken and spoken not in languages:
            text, _ = ask(languages[0])
        return text

    def _answered(
        self,
        samples: NDArray[np.int16],
        language: str,
        *,
        prompt: str,
        passing: bool,
        tell_language: bool = False,
    ) -> tuple[str, str]:
        """Return what `_ask` does, asked a second time when that can mend it.

        Raises:
            httpx.TransportError: the connection failed and it is not tried again.
            _ServerFaultError: the server failed and it is not tried again.
        """
        ask = functools.partial(
            self._ask,
            samples,
            language,
            prompt,
            read_s=PASSING_READ_S if passing else READ_S,
            tell_language=tell_language,
        )
        try:
            return _unless_stopped(ask, self._check_stop)
        except (httpx.TransportError, _ServerFaultError) as exc:
            if passing or isinstance(exc, httpx.ReadTimeout | httpx.WriteTimeout):
                raise
        self._pause(AGAIN_S)
        return _unless_stopped(ask, self._check_stop)

    def wake(self) -> threading.Thread:
        """Have the server ready for a request being said.

        It is sent half a second of silence, on a thread of its own (returned): a graphics card
        left idle for a few seconds takes 0.2 to 0.4 s longer over its next recording.
        """

        def ping() -> None:
            try:
                self.transcribe(np.zeros(RATE // 2, np.int16), ["en"], passing=True)
            except SpeechServerError as exc:
                log.warning("%s", exc)
            except AudioProgramStoppedError:
                log.debug("the speech server was not woken: Jarvis is ending")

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
        read_s: float,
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
        allowed_s = read_s + len(samples) / RATE * READ_PER_S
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
                raise (_ServerFaultError if answer.is_server_error else ValueError)(msg)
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
