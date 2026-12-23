"""What the page's own voice addresses answer, for this server and for the Rust program.

`server.py` answers with these itself, and `front_speech.py` gives them to `jarvis-web`.
"""

from __future__ import annotations

import logging
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

from jarvis import contract
from jarvis_host.webchat import runs
from jarvis_host.webchat.speech import HERE, WAV, SpeechBusyError, SpeechError, reason
from jarvis_host.webchat.workspace_api import Answer

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from jarvis_host.webchat.speech import Speech, Worker

LOG = logging.getLogger(__name__)
SAID: Final = contract.TEXTS["voice"]


def transcribed(speech: Speech, root: Path, data: bytes, worker: Worker = HERE) -> Answer:
    """Turn a recording into words and keep it until its request is sent."""
    try:
        words, clip = speech.hear(root, data, worker)
    except ValueError:
        return Answer.error(HTTPStatus.BAD_REQUEST, SAID["length"])
    except SpeechBusyError:
        return Answer.error(HTTPStatus.TOO_MANY_REQUESTS, SAID["hearing"])
    except SpeechError:
        return Answer.error(*speech.not_heard())
    return Answer(HTTPStatus.OK, {"text": words, "clip": clip})


def not_kept(why: OSError) -> Answer:
    """Say that a recording could not be received or kept. The log gets no path."""
    LOG.warning("A web recording could not be received or kept: %s", reason(why))
    return Answer.error(HTTPStatus.INTERNAL_SERVER_ERROR, SAID["not_kept"])


def sample(speech: Speech | None, voice: str, worker: Worker = HERE) -> Answer:
    """Speak a few words in one of the owner's own voices."""
    if speech is None:
        return Answer.error(HTTPStatus.NOT_FOUND, SAID["no_samples"])
    try:
        return Answer(HTTPStatus.OK, data=speech.preview_voice(voice, worker), mime=WAV)
    except SpeechBusyError:
        return Answer.error(HTTPStatus.TOO_MANY_REQUESTS, SAID["speaking"])
    except SpeechError:
        return Answer.error(HTTPStatus.NOT_FOUND, SAID["no_sample"])


def whole_reply(
    speech: Speech, root: Path, session: str, text: str, worker: Worker = HERE
) -> Answer:
    """Speak a saved reply as one recording."""
    try:
        return Answer(HTTPStatus.OK, data=speech.say(root, session, text, worker), mime=WAV)
    except SpeechBusyError:
        return Answer.error(HTTPStatus.TOO_MANY_REQUESTS, SAID["speaking"])
    except SpeechError:
        return Answer.error(HTTPStatus.SERVICE_UNAVAILABLE, SAID["unspoken"])


def read_aloud(  # ruff: ignore[too-many-parameters] - who reads what, and how
    speech: Speech, root: Path, session: str, text: str, *, opus: bool, worker: Worker = HERE
) -> Generator[bytes]:
    """Give a saved reply's speech as the page's events, each as soon as it is there."""
    try:
        for piece in speech.reply_audio(root, session, text, opus=opus, worker=worker):
            yield runs.event_line({"type": "audio", **piece})
    except SpeechBusyError:
        yield runs.event_line({"type": "error", "error": SAID["speaking"]})
    except SpeechError:
        yield runs.event_line({"type": "error", "error": SAID["unspoken"]})
    else:
        yield runs.event_line({"type": "done"})
