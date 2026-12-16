"""VAD-gated wake-listen client connecting `jarvis` to `WS /gateway/v1/wake-listen` (ADR 0062)."""

from __future__ import annotations

import contextlib
import queue
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from jarvis.client.client import GatewayError, TokenSession, _extract_error, _json_object
from jarvis.voice_client import VoiceClientError
from jarvis.voice_client.mic import MicStream
from jarvis.voice_client.packages import prepare
from jarvis.voice_client.vad import (
    VAD_CHUNK,
    SileroVad,
    VadBurstGate,
    VadParams,
    ensure_vad_model,
)
from jarvis.voice_client.ws import GatewayWebSocket, build_ws_url

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

WAKE_DISCLOSURE: Final = (
    "Mic active: local Silero VAD filters silence on this computer; only speech bursts are sent "
    "to your Jarvis server for wake-word matching and transcription."
)
_PING_INTERVAL_S: Final = 60.0
_CHUNK_BYTES: Final = VAD_CHUNK * 2


@dataclass(frozen=True, slots=True)
class WakeCallbacks:
    """Lifecycle hooks for UI/CLI consumers of `WakeClient`."""

    on_state: Callable[[str], None] = lambda _s: None
    on_wake: Callable[[str], None] = lambda _p: None
    on_words: Callable[[str], None] = lambda _w: None
    on_final: Callable[[str], None] = lambda _t: None
    on_error: Callable[[str], None] = lambda _e: None


def fetch_wake_info(session: TokenSession) -> dict[str, object]:
    """Read `GET /gateway/v1/wake` metadata (availability, phrases, VAD tuning).

    Raises:
        VoiceClientError: gateway refused or speech is unavailable.
    """
    try:
        resp = session.request("GET", "/gateway/v1/wake", timeout=15.0)
    except GatewayError as exc:
        msg = f"Could not reach wake-listen endpoint: {exc}"
        raise VoiceClientError(msg) from exc
    if resp.is_error:
        _, message = _extract_error(resp)
        raise VoiceClientError(message)
    return _json_object(resp)


class WakeClient:
    """Background VAD-gated wake-listen + STT client over one Bearer WebSocket."""

    def __init__(
        self,
        session: TokenSession,
        callbacks: WakeCallbacks | None = None,
        *,
        vad_cache_path: Path | None = None,
    ) -> None:
        """Create a wake-listen client bound to `session`."""
        self._session = session
        self._cb = callbacks or WakeCallbacks()
        self._vad_cache_path = vad_cache_path
        self._stop = threading.Event()
        self._cancel_flag = threading.Event()
        self._thread: threading.Thread | None = None
        self._audio_q: queue.Queue[bytes] = queue.Queue(maxsize=256)
        self._dictating = False

    @property
    def running(self) -> bool:
        """Whether the background wake-listen loop is active."""
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """Download/verify Silero VAD if needed and start the background wake-listen loop.

        Raises:
            VoiceClientError: server-side wake is unavailable or VAD download failed.
        """
        if self.running:
            return
        self._stop.clear()
        info = fetch_wake_info(self._session)
        if not info.get("available"):
            msg = "Server-side wake-word listening is not enabled on this server."
            raise VoiceClientError(msg)
        raw_vad = info.get("vad")
        vad_dict = raw_vad if isinstance(raw_vad, dict) else {}
        params = VadParams(
            thresh=float(vad_dict.get("thresh", 0.25)),
            neg_thresh=float(vad_dict.get("neg_thresh", 0.125)),
            pre_roll_s=float(vad_dict.get("pre_roll_s", 0.8)),
            hangover_s=float(vad_dict.get("hangover_s", 1.0)),
        )
        vad_path = ensure_vad_model(self._session, self._vad_cache_path)
        if self._stop.is_set():
            return
        self._cancel_flag.clear()
        self._thread = threading.Thread(
            target=self._run,
            args=(vad_path, params),
            name="jarvis-wake-client",
            daemon=True,
        )
        self._thread.start()

    def cancel_turn(self) -> None:
        """Cancel an in-flight post-wake dictation turn and return to wake-wait."""
        self._cancel_flag.set()

    def stop(self) -> None:
        """Stop listening, close the microphone and WebSocket."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            if not self._thread.is_alive():
                self._thread = None
        self._cb.on_state("off")

    def _enqueue_pcm(self, raw: bytes) -> None:
        with contextlib.suppress(queue.Full):
            self._audio_q.put_nowait(raw)

    def _run(self, vad_path: Path, params: VadParams) -> None:
        try:
            self._listen(vad_path, params)
        except (VoiceClientError, GatewayError) as exc:
            if not self._stop.is_set():
                self._cb.on_error(str(exc))
        finally:
            self._cb.on_state("off")

    def _listen(self, vad_path: Path, params: VadParams) -> None:
        prepare("audio")
        if self._stop.is_set():
            return
        vad = SileroVad(vad_path)
        if self._stop.is_set():
            return
        gate = VadBurstGate(params)
        cred = self._session.current()
        ws_url = build_ws_url(cred.server, "/gateway/v1/wake-listen")
        with GatewayWebSocket(ws_url, cred.access_token) as ws:
            if self._stop.is_set():
                return
            with MicStream(self._enqueue_pcm):
                self._cb.on_state("listening")
                self._pump(ws, vad, gate)

    def _pump(self, ws: GatewayWebSocket, vad: SileroVad, gate: VadBurstGate) -> None:
        pcm_buf = bytearray()
        last_ping = time.monotonic()
        while not self._stop.is_set():
            if self._cancel_flag.is_set():
                self._cancel_flag.clear()
                if self._dictating:
                    ws.send_json({"type": "cancel"})

            self._drain_audio(ws, vad, gate, pcm_buf)

            now = time.monotonic()
            if now - last_ping >= _PING_INTERVAL_S:
                last_ping = now
                ws.send_json({"type": "ping"})

            for event in ws.receive(timeout_s=0.05):
                self._event(event, vad, gate)

        ws.send_json({"type": "stop"})

    def _event(self, event: dict[str, object], vad: SileroVad, gate: VadBurstGate) -> None:
        kind = event.get("type")
        if kind == "wake":
            self._dictating = True
            gate.reset()
            self._cb.on_state("hearing")
            self._cb.on_wake(str(event.get("phrase") or "hey jarvis"))
        elif kind == "words":
            self._cb.on_words(str(event.get("text") or ""))
        elif kind == "final":
            self._dictating = False
            vad.reset()
            gate.reset()
            self._cb.on_state("listening")
            text = str(event.get("text") or "").strip()
            if text:
                self._cb.on_final(text)
        elif kind == "cancelled":
            self._dictating = False
            vad.reset()
            gate.reset()
            self._cb.on_state("listening")
        elif kind == "error":
            self._dictating = False
            self._cb.on_error(str(event.get("error") or "Voice error"))
            self._cb.on_state("listening")

    def _drain_audio(
        self,
        ws: GatewayWebSocket,
        vad: SileroVad,
        gate: VadBurstGate,
        pcm_buf: bytearray,
    ) -> None:
        import numpy as np  # ruff: ignore[import-outside-top-level] - only wake listening needs arrays

        while True:
            try:
                piece = self._audio_q.get_nowait()
            except queue.Empty:
                return
            if self._dictating:
                ws.send_bytes(piece)
                continue
            pcm_buf.extend(piece)
            while len(pcm_buf) >= _CHUNK_BYTES:
                raw = bytes(pcm_buf[:_CHUNK_BYTES])
                del pcm_buf[:_CHUNK_BYTES]
                samples = np.frombuffer(raw, dtype="<i2")
                prob = vad.probability(samples)
                for ev_kind, payload in gate.feed(raw, prob):
                    if ev_kind == "burst_start":
                        ws.send_json({"type": "burst_start"})
                    elif ev_kind == "burst_end":
                        ws.send_json({"type": "burst_end"})
                    elif ev_kind == "audio":
                        ws.send_bytes(payload)
