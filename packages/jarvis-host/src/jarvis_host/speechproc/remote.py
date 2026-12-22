"""The speech process as the voice service, songs and `jarvisctl say` use it.

Each of these has the shape of what it stands in for: a synthesizer (`make_synthesizer`), the noise
removal (`audio.clean.for_hearing`) and the Kokoro voice that says how long each sound lasts.
"""

import logging
import threading
from typing import TYPE_CHECKING, cast

import numpy as np

from jarvis_host.speechproc import wire
from jarvis_host.speechproc.client import STRANGE, LostError, SpeechClient, SpeechProcessError

if TYPE_CHECKING:
    from collections.abc import Callable

    from numpy.typing import NDArray

    from jarvis.config import Config
    from jarvis_host.kokoro import Timed
    from jarvis_host.speechproc.base import Lane

log = logging.getLogger(__name__)

SILENT_RATE = 24_000  # of a sentence with no sound, before any that had some

_clients: dict[tuple[str, str, Lane], SpeechClient] = {}
_making = threading.Lock()


def shared(cfg: Config, lane: Lane) -> SpeechClient:
    """Return this process's one client: it has the settings of the first `cfg`."""
    key = (str(wire.socket_path()), str(cfg.data_dir), lane)
    with _making:
        if key not in _clients:
            _clients[key] = SpeechClient(cfg, lane)
        return _clients[key]


def synthesizer(
    cfg: Config, language: Callable[[], str], *, load: bool
) -> Callable[[str], tuple[bytes, int]]:
    """Return text -> (int16 PCM bytes, sample rate) for the voice of `cfg`.

    With `load` the voice is loaded now, and one that cannot be is an `OSError`, as in place.
    Without it nothing is waited for: the voice is loaded once the process is there. A process that
    ends during a sentence is asked for it once more.
    """
    client, audio = shared(cfg, "voice"), cfg.audio
    voice, speed = audio.synth_voice, audio.speech_speed
    if load:
        client.load(voice, speed=speed, language=language())
    else:
        client.remember(voice, speed=speed, language=language())
        client.keep()
    last = SILENT_RATE  # of a sentence with no sound: the one before it had this

    def spoken(text: str) -> tuple[bytes, int]:
        nonlocal last
        pieces = list(
            client.spoken(
                text, voice, fallback=audio.fallback_voice, language=language(), speed=speed
            )
        )
        rate = pieces[-1][1] if pieces else last  # its own: another may be spoken meanwhile
        last = rate
        return b"".join(pcm for pcm, _ in pieces), rate

    def speak(text: str) -> tuple[bytes, int]:
        try:
            return spoken(text)
        except LostError as exc:
            log.warning("%s; asking again", exc)
            return spoken(text)

    return speak


def cleaner(client: SpeechClient) -> Callable[[NDArray[np.int16]], NDArray[np.int16]]:
    """Return what turns the noise in a recording down; without the process it stays as it is."""

    def clean(samples: NDArray[np.int16]) -> NDArray[np.int16]:
        try:
            pcm = _cleaned(client, samples.astype("<i2").tobytes())
        except OSError as exc:
            log.warning("a recording is transcribed as it is: %s", exc)
            return samples
        return np.frombuffer(pcm, "<i2").astype(np.int16)

    return clean


def _cleaned(client: SpeechClient, pcm: bytes) -> bytes:
    with client.request("clean", patient=False) as asked:
        if pcm:
            asked.send({}, pcm)
        asked.send({"end": True})
        back = bytearray()
        while len(back) <= len(pcm):
            more = asked.answer()[1]
            if not more:  # the end, or no answer to this
                break
            back += more
    if len(back) != len(pcm):
        msg = "the speech process gave back another length of sound"
        raise SpeechProcessError(msg)
    return bytes(back)


class RemoteKokoro:
    """A Kokoro voice of the speech process, with what `jarvis_host.kokoro.Kokoro` tells."""

    def __init__(self, client: SpeechClient, voice: str) -> None:
        """Speak with the voice setting `voice`, a Kokoro one."""
        super().__init__()
        self._client, self._voice = client, voice

    def timed(self, text: str, *, speed: float = 1.0) -> list[Timed]:
        """Return each chunk of `text` spoken, with how long each of its symbols lasts.

        Raises:
            SpeechProcessError: the process is gone, or its answer has no end.
        """
        chunks: list[Timed] = []
        sound, size = bytearray(), 0
        asked = {"voice": self._voice, "text": text, "speed": speed}
        with self._client.request("timed", asked) as request:
            while True:
                message, more = request.answer()
                if request.over:
                    return chunks
                sound += more
                size += len(more) + 1
                if size > wire.MAX_REPLY:
                    raise SpeechProcessError(STRANGE)
                if "frames" in message:
                    chunks.append(_chunk(bytes(sound), message))
                    sound.clear()

    def symbols(self, text: str) -> tuple[str, ...]:
        """Return the phoneme symbols `text` is said with."""
        answer = self._client.ask("symbols", {"voice": self._voice, "text": text})
        return _symbols(answer)


def _symbols(message: wire.Message) -> tuple[str, ...]:
    """Return the symbols an answer names.

    Raises:
        SpeechProcessError: it names none.
    """
    symbols = message.get("symbols")
    if not isinstance(symbols, list):
        raise SpeechProcessError(STRANGE)
    return tuple(cast("list[str]", symbols))


def _chunk(sound: bytes, message: wire.Message) -> Timed:
    """Return the chunk an answer ends.

    Raises:
        SpeechProcessError: it makes no sense.
    """
    from jarvis_host.kokoro import Timed

    try:
        return Timed(
            np.frombuffer(sound, "<f4").astype(np.float32),
            _symbols(message),
            np.array(message["frames"], dtype=np.int64),
            int(wire.number_of(message, "lead")),
        )
    except (TypeError, ValueError) as exc:
        raise SpeechProcessError(STRANGE) from exc
