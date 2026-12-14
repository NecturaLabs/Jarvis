"""Cross-platform microphone capture and WAV playback via `sounddevice` (lazy import)."""

from __future__ import annotations

import io
import os
import wave
from typing import TYPE_CHECKING, Any, Self

from jarvis.voice_client import VoiceClientError
from jarvis.voice_client.vad import RATE, VAD_CHUNK

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import TracebackType


def _audio_muted() -> bool:
    return (
        os.environ.get("PIPEWIRE_REMOTE") == "/nonexistent"
        or os.environ.get("PULSE_SERVER") == "unix:/nonexistent"
    )


class MicStream:
    """16 kHz mono 16-bit PCM microphone stream backed by PortAudio (`sounddevice`)."""

    def __init__(
        self,
        on_pcm: Callable[[bytes], None],
        *,
        samplerate: int = RATE,
        blocksize: int = VAD_CHUNK,
    ) -> None:
        """Prepare a mic stream that invokes `on_pcm` with 16-bit LE mono PCM bytes."""
        self._on_pcm = on_pcm
        self._samplerate = samplerate
        self._blocksize = blocksize
        self._stream: Any = None

    def start(self) -> None:
        """Open and start the microphone input stream.

        Raises:
            VoiceClientError: audio is disabled, PortAudio is unavailable, or no mic exists.
        """
        if _audio_muted():
            msg = "Audio input is disabled in this environment."
            raise VoiceClientError(msg)
        try:
            import sounddevice as sd
        except (ImportError, OSError) as exc:
            msg = f"Microphone capture unavailable (sounddevice/PortAudio): {exc}"
            raise VoiceClientError(msg) from exc

        def _callback(indata: bytes, _frames: int, _time_info: object, _status: object) -> None:
            raw = bytes(indata)
            if raw:
                self._on_pcm(raw)

        try:
            self._stream = sd.RawInputStream(
                samplerate=self._samplerate,
                blocksize=self._blocksize,
                channels=1,
                dtype="int16",
                callback=_callback,
            )
            self._stream.start()
        except Exception as exc:
            self._stream = None
            msg = f"Could not open microphone: {exc}"
            raise VoiceClientError(msg) from exc

    def stop(self) -> None:
        """Stop and close the microphone stream."""
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()

    def __enter__(self) -> Self:
        """Enter the stream context."""
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Release the stream on exit."""
        self.stop()


def play_wav(data: bytes) -> None:
    """Play a 16-bit PCM WAV buffer through the system speaker; no-op when audio is muted.

    Raises:
        VoiceClientError: audio playback failed or the WAV buffer is malformed.
    """
    if _audio_muted() or not data:
        return
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            rate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
    except (wave.Error, EOFError) as exc:
        msg = f"Invalid WAV audio from gateway: {exc}"
        raise VoiceClientError(msg) from exc
    if width != 2:  # ruff: ignore[magic-value-comparison] - 16-bit PCM
        msg = f"Unsupported WAV sample width: {width}"
        raise VoiceClientError(msg)
    import numpy as np  # ruff: ignore[import-outside-top-level] - only playback needs arrays

    samples = np.frombuffer(frames, dtype="<i2")
    if channels > 1:
        samples = samples.reshape(-1, channels)
    try:
        import sounddevice as sd

        sd.play(samples, samplerate=rate, blocking=True)
    except Exception as exc:
        msg = f"Could not play audio: {exc}"
        raise VoiceClientError(msg) from exc
