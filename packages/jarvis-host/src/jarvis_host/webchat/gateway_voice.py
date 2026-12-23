"""Bearer-authenticated voice gateway routes for the `jarvis` user CLI (ADR 0062).

Provides:
  - `GET  /gateway/v1/vad/model`   — public MIT `silero_vad.onnx` (verified sha256; never wake
  weights)
  - `GET  /gateway/v1/wake`        — wake availability & VAD settings metadata (no weights/paths)
  - `WS   /gateway/v1/wake-listen` — server-side VAD-gated wake-listen + STT on one socket
  - `WS   /gateway/v1/listen`      — direct push-to-talk WebSocket STT
  - `POST /gateway/v1/speech`      — TTS synthesis in the account's Jarvis Web voice preference
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

from jarvis import contract
from jarvis_host.webchat import gateway_workspace, listen, wake_listen, workspace_api
from jarvis_host.webchat.coldstore import opus_from_wav
from jarvis_host.webchat.gateway import TEXTS, bearer
from jarvis_host.webchat.speech import (
    HERE,
    MAX_SPOKEN_CHARS,
    OPUS,
    WAV,
    SpeechBusyError,
    SpeechError,
)

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Generator
    from email.message import Message
    from pathlib import Path

    from jarvis_host.webchat.chat import ChatService
    from jarvis_host.webchat.device_api import Standing
    from jarvis_host.webchat.devices import DeviceStore
    from jarvis_host.webchat.speech import Speech, Worker

VAD_MODEL_ROUTE: Final = "/gateway/v1/vad/model"
WAKE_INFO_ROUTE: Final = "/gateway/v1/wake"
WAKE_LISTEN_ROUTE: Final = "/gateway/v1/wake-listen"
LISTEN_ROUTE: Final = "/gateway/v1/listen"
SPEECH_ROUTE: Final = "/gateway/v1/speech"

GET_ROUTES: Final = frozenset({VAD_MODEL_ROUTE, WAKE_INFO_ROUTE})
WS_ROUTES: Final = frozenset({WAKE_LISTEN_ROUTE, LISTEN_ROUTE})
POST_ROUTES: Final = frozenset({SPEECH_ROUTE})
MAX_SPEECH_BODY: Final[int] = contract.LIMITS["speech"]["request_bytes"]
_NONE: Final = "Speech is not available on this server."


def wake_info(speech: Speech | None) -> workspace_api.Answer:
    """Say whether a wake word can be listened for here, and how the client finds speech."""
    if speech is None:
        return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, _NONE)
    return workspace_api.Answer(HTTPStatus.OK, speech.wake_info())


def vad_model(speech: Speech | None) -> workspace_api.Answer:
    """Give the public model that finds speech, once its bytes are the ones they must be."""
    if speech is None:
        return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, _NONE)
    loaded = speech.vad_model_bytes()
    if loaded is None:
        return workspace_api.Answer.error(
            HTTPStatus.NOT_FOUND, "Silero VAD model is not installed on this server."
        )
    raw, digest = loaded
    return workspace_api.Answer(
        HTTPStatus.OK,
        data=raw,
        mime="application/octet-stream",
        name="silero_vad.onnx",
        extra=(("ETag", f'"{digest}"'), ("X-Content-SHA256", digest)),
    )


def with_voice(speech: Speech | None) -> Speech | workspace_api.Answer:
    """Return `speech` when a voice is installed here, or what is said without one.

    A voice whose process restarts is asked: it comes back, or the answer is that it is down.
    """
    if speech is not None and (speech.can_speak() or speech.has_voice()):
        return speech
    return workspace_api.Answer.error(
        HTTPStatus.NOT_FOUND, "Speech synthesis is not available on this server."
    )


@dataclass(frozen=True, slots=True)
class VoiceGateway:
    """Serves `/gateway/v1/{vad/model,wake,wake-listen,listen,speech}` for `jarvis` CLI users."""

    devices: DeviceStore
    chat: ChatService
    root: Path

    def _alive_checker(
        self, headers: Message, profile: str, standing: Callable[[str], Standing]
    ) -> Callable[[], bool]:
        token = bearer(headers)

        def alive() -> bool:
            computer = self.devices.check(token)
            return (
                computer is not None and computer.profile == profile and standing(profile) == "ok"
            )

        return alive

    def serve_get(
        self, headers: Message, path: str, standing: Callable[[str], Standing]
    ) -> workspace_api.Answer:
        """Answer `GET /gateway/v1/vad/model` or `GET /gateway/v1/wake`."""
        auth = gateway_workspace.authenticate(self.devices, headers, standing)
        if isinstance(auth, workspace_api.Answer):
            return auth
        if path == WAKE_INFO_ROUTE:
            return wake_info(self.chat.speech)
        if path == VAD_MODEL_ROUTE:
            return vad_model(self.chat.speech)
        return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, "No such route.")

    def serve_ws(
        self,
        sock: socket.socket,
        headers: Message,
        path: str,
        query: str,
        standing: Callable[[str], Standing],
    ) -> workspace_api.Answer | None:
        """Upgrade and handle `WS /gateway/v1/wake-listen` or `WS /gateway/v1/listen`."""
        auth = gateway_workspace.authenticate(self.devices, headers, standing)
        if isinstance(auth, workspace_api.Answer):
            return auth
        speech = self.chat.speech
        if speech is None:
            return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, _NONE)
        root = self.root / "profiles" / auth
        alive = self._alive_checker(headers, auth, standing)
        if path == WAKE_LISTEN_ROUTE:
            listener = wake_listen.WakeListener(speech, root, alive, keep_pending=False)
            refused = wake_listen.serve(sock, headers, listener)
            return workspace_api.Answer.error(*refused) if refused else None
        if path == LISTEN_ROUTE:
            stt_listener = listen.Listener(
                speech, root, alive, request=query == "request=1", keep_pending=False
            )
            refused = listen.serve(sock, headers, stt_listener)
            return workspace_api.Answer.error(*refused) if refused else None
        return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, "No such route.")

    def serve_post(
        self,
        headers: Message,
        path: str,
        read_body: Callable[[int], bytes],
        standing: Callable[[str], Standing],
    ) -> workspace_api.Answer:
        """Answer `POST /gateway/v1/speech` for bearer-authenticated TTS synthesis."""
        auth = gateway_workspace.authenticate(self.devices, headers, standing)
        if isinstance(auth, workspace_api.Answer):
            return auth
        if path != SPEECH_ROUTE:
            return workspace_api.Answer.error(HTTPStatus.NOT_FOUND, "No such route.")
        speech = with_voice(self.chat.speech)
        if isinstance(speech, workspace_api.Answer):
            return speech
        request = _speech_request(read_body)
        if isinstance(request, workspace_api.Answer):
            return request
        text, want_opus = request
        root = self.root / "profiles" / auth
        return spoken(speech, root, text, want_opus=want_opus)


def spoken(speech: Speech, root: Path, text: str, *, want_opus: bool) -> workspace_api.Answer:
    """Speak `text` in the voice an account chose."""
    with speaking(speech, root, text, want_opus=want_opus) as answer:
        return answer


@contextlib.contextmanager
def speaking(
    speech: Speech,
    root: Path,
    text: str,
    *,
    want_opus: bool,
    worker: Worker = HERE,
) -> Generator[workspace_api.Answer]:
    """Give `text` spoken in the voice an account chose, and keep its place until the block ends."""
    with contextlib.ExitStack() as place:
        try:
            wav = place.enter_context(speech.spoken(root, text.strip(), worker))
        except SpeechBusyError:
            answer = workspace_api.Answer.error(
                HTTPStatus.TOO_MANY_REQUESTS, "Jarvis is already speaking a reply for you."
            )
        except SpeechError:
            answer = workspace_api.Answer.error(HTTPStatus.SERVICE_UNAVAILABLE, TEXTS["unspoken"])
        else:
            encoded = opus_from_wav(wav) if want_opus else None
            answer = workspace_api.Answer(
                HTTPStatus.OK,
                data=wav if encoded is None else encoded,
                mime=WAV if encoded is None else OPUS,
                name="reply.wav" if encoded is None else "reply.ogg",
            )
        yield answer


def _speech_request(read_body: Callable[[int], bytes]) -> tuple[str, bool] | workspace_api.Answer:
    try:
        body = json.loads(read_body(MAX_SPEECH_BODY))
    except ValueError, TimeoutError:
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, "Invalid request.")
    if not isinstance(body, dict):
        return workspace_api.Answer.error(HTTPStatus.BAD_REQUEST, "Invalid request.")
    text = body.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_SPOKEN_CHARS:
        return workspace_api.Answer.error(
            HTTPStatus.BAD_REQUEST, TEXTS["no_words"].format(most=MAX_SPOKEN_CHARS)
        )
    fmt = body.get("format", "wav")
    want_opus = fmt == "opus"
    return text.strip(), want_opus
