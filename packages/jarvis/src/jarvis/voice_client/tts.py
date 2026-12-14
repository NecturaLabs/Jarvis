"""Gateway TTS synthesis and local playback for `jarvis` CLI (`POST /gateway/v1/speech`)."""

from __future__ import annotations

from jarvis.client.client import GatewayError, TokenSession, _extract_error
from jarvis.voice_client import VoiceClientError
from jarvis.voice_client.mic import play_wav


def synthesize_wav(session: TokenSession, text: str) -> bytes:
    """Request WAV speech synthesis for `text` from `/gateway/v1/speech`.

    Raises:
        VoiceClientError: gateway refused or speech synthesis failed.
    """
    cleaned = text.strip()
    if not cleaned:
        return b""
    try:
        resp = session.request(
            "POST",
            "/gateway/v1/speech",
            json_body={"text": cleaned, "format": "wav"},
            timeout=60.0,
        )
    except GatewayError as exc:
        msg = f"Could not synthesize speech: {exc}"
        raise VoiceClientError(msg) from exc
    if resp.is_error:
        _, message = _extract_error(resp)
        raise VoiceClientError(message)
    return resp.content


def speak_text(session: TokenSession, text: str) -> None:
    """Synthesize `text` via the gateway and play it through the local speaker."""
    wav = synthesize_wav(session, text)
    if wav:
        play_wav(wav)
