"""Cross-platform voice client for `jarvis` (local Silero VAD, wake-listen, push-to-talk, TTS)."""

from __future__ import annotations


class VoiceClientError(RuntimeError):
    """Raised when local microphone/speaker capture or voice gateway streaming fails."""
