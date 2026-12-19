"""Configurable push-to-talk clip dictation over `WS /gateway/v1/listen` (ADR 0062)."""

from __future__ import annotations

import contextlib
import queue
import threading
from typing import TYPE_CHECKING

from jarvis.client.client import GatewayError, TokenSession
from jarvis.voice_client import VoiceClientError
from jarvis.voice_client.mic import MicStream
from jarvis.voice_client.packages import prepare
from jarvis.voice_client.ws import GatewayWebSocket, build_ws_url

if TYPE_CHECKING:
    from collections.abc import Callable


class PushToTalkSession:
    """Records microphone audio on demand until `stop()` and returns the transcribed text."""

    def __init__(
        self,
        session: TokenSession,
        *,
        on_words: Callable[[str], None] | None = None,
        on_recording: Callable[[], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        """Create a push-to-talk dictation session bound to `session`."""
        self._session = session
        self._on_words = on_words
        self._on_recording = on_recording
        self._on_error = on_error
        self._recording = threading.Event()
        self._audio_q: queue.Queue[bytes] = queue.Queue(maxsize=256)
        self._done = threading.Event()
        self._stop_req = threading.Event()
        self._cancel_req = threading.Event()
        self._thread: threading.Thread | None = None
        self._result = ""
        self._error: str | None = None

    @property
    def active(self) -> bool:
        """Whether push-to-talk is currently recording."""
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """Open the microphone and `WS /gateway/v1/listen` in a background thread."""
        if self.active:
            return
        self._recording.clear()
        self._done.clear()
        self._stop_req.clear()
        self._cancel_req.clear()
        self._result = ""
        self._error = None
        self._thread = threading.Thread(target=self._run, name="jarvis-ptt", daemon=True)
        self._thread.start()

    def finish(self, *, timeout_s: float = 30.0) -> str:
        """Stop recording, wait for the final transcript from the gateway, and return it.

        Raises:
            VoiceClientError: microphone or gateway dictation failed.
        """
        self._stop_req.set()
        self._done.wait(timeout=timeout_s)
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            if not self._thread.is_alive():
                self._thread = None
        if self._error is not None:
            raise VoiceClientError(self._error)
        return self._result

    def cancel(self) -> None:
        """Abort recording and discard audio without waiting for transcription."""
        self._cancel_req.set()
        self._stop_req.set()
        if not self._recording.is_set():
            return
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            if not self._thread.is_alive():
                self._thread = None

    def _enqueue(self, pcm: bytes) -> None:
        with contextlib.suppress(queue.Full):
            self._audio_q.put_nowait(pcm)

    def _run(self) -> None:
        try:
            self._record()
        except (VoiceClientError, GatewayError) as exc:
            if not self._cancel_req.is_set():
                self._error = str(exc)
                if self._on_error:
                    self._on_error(self._error)
        finally:
            self._done.set()

    def _record(self) -> None:
        prepare("audio")
        if self._cancel_req.is_set() or self._stop_req.is_set():
            return
        cred = self._session.current()
        ws_url = build_ws_url(cred.server, "/gateway/v1/listen")
        with GatewayWebSocket(ws_url, cred.access_token) as ws:
            if self._stop_req.is_set():
                return
            with MicStream(self._enqueue):
                self._recording.set()
                if self._on_recording and not self._stop_req.is_set():
                    self._on_recording()
                self._stream(ws)

    def _flush(self, ws: GatewayWebSocket) -> None:
        while True:
            try:
                piece = self._audio_q.get_nowait()
            except queue.Empty:
                break
            ws.send_bytes(piece)

    def _stream(self, ws: GatewayWebSocket) -> None:
        sent_stop = False
        while not self._cancel_req.is_set():
            if not sent_stop:
                self._flush(ws)
                if self._stop_req.is_set():
                    ws.send_json({"type": "stop"})
                    sent_stop = True
            for event in ws.receive(timeout_s=0.05):
                kind = event.get("type")
                if kind == "words" and self._on_words is not None:
                    self._on_words(str(event.get("text") or ""))
                elif kind == "final":
                    self._result = str(event.get("text") or "").strip()
                    return
                elif kind == "error":
                    self._error = str(event.get("error") or "Transcription failed.")
                    return
