"""What the Rust program `jarvis-web` asks of speech (ADR 0070).

The program holds the terminal client's voice sockets and answers its requests. The models, who has
the one dictation of an account, and what is said of a failure stay in this process. Each of these
holds one socket to the program and speaks as the speech process does (`speechproc/wire.py`): JSON
lines, each with raw sound. The first answer says that it is ready, or the status and the words of a
refusal.
"""

from __future__ import annotations

import contextlib
import logging
from http import HTTPStatus
from typing import TYPE_CHECKING

from jarvis import logfiles
from jarvis_host.audioerror import HearingError
from jarvis_host.speechproc import wire
from jarvis_host.webchat import gateway_voice, listen, wake_listen
from jarvis_host.webchat.speech import SpeechBusyError, SpeechError
from jarvis_host.webchat.weblog import speech_timed
from jarvis_host.webchat.workspace_api import Answer

if TYPE_CHECKING:
    import socket
    from collections.abc import Generator
    from pathlib import Path

    from jarvis_host.speechproc.base import Listening, WakeEar
    from jarvis_host.webchat.server import Site
    from jarvis_host.webchat.speech import Speech

LOG = logging.getLogger(__name__)
type Question = dict[str, object]


def _root(site: Site, question: Question) -> Path:
    return site.root / "profiles" / str(question["profile"])


def _refusal(answer: Answer) -> wire.Message:
    body = answer.body or {}
    return {"status": int(answer.status), "why": body.get("error")}


def wake_info(site: Site, _question: Question) -> dict[str, object]:
    """Say whether a wake word can be listened for here, or why nothing can."""
    answer = gateway_voice.wake_info(site.chat.speech)
    return dict(answer.body or {}) if answer.status == HTTPStatus.OK else _refusal(answer)


def voice(site: Site, _question: Question) -> dict[str, object]:
    """Say why nothing can be spoken here, or nothing."""
    speech = gateway_voice.with_voice(site.chat.speech)
    return _refusal(speech) if isinstance(speech, Answer) else {}


@contextlib.contextmanager
def _line(question: Question, held: socket.socket) -> Generator[wire.Wire]:
    """Talk over `held` until the program closes it, which is no failure."""
    line = wire.Wire(held)
    request, account = str(question["request"]), str(question["profile"])
    labels = logfiles.request_labels(channel="web", source="http", request=request, account=account)
    try:
        with labels, contextlib.suppress(OSError):
            yield line
    finally:
        line.close()


def _give(line: wire.Wire, answer: Answer) -> None:
    """Send an answer with its bytes, or why there is none."""
    if answer.body is not None:
        line.send(_refusal(answer))
        return
    line.send({"kind": answer.mime, "name": answer.name, "size": len(answer.data)})
    whole = memoryview(answer.data)
    for first in range(0, len(whole), wire.MAX_BYTES):
        line.send({}, whole[first : first + wire.MAX_BYTES])


def vad_model(site: Site, question: Question, held: socket.socket) -> None:
    """Give the public model that finds speech."""
    with _line(question, held) as line:
        _give(line, gateway_voice.vad_model(site.chat.speech))


def speak(site: Site, question: Question, held: socket.socket) -> None:
    """Speak a text in the voice the account chose."""
    with _line(question, held) as line:
        speech = gateway_voice.with_voice(site.chat.speech)
        if isinstance(speech, Answer):
            _give(line, speech)
            return
        text, opus = str(question["text"]), question["opus"] is True
        _give(line, gateway_voice.spoken(speech, _root(site, question), text, want_opus=opus))


def dictation(site: Site, question: Question, held: socket.socket) -> None:
    """Turn the sound that comes into words, until the program says it is over or closes `held`."""
    speech = site.chat.speech
    with _line(question, held) as line:
        if speech is None:
            line.send(_refusal(gateway_voice.wake_info(None)))
            return
        try:
            by_itself = question["ends_by_itself"] is True
            with speech.dictation(_root(site, question), request=by_itself) as listening:
                line.send({"ready": True})
                _hear(line, speech, listening)
        except SpeechBusyError:
            line.send(_refusal(Answer.error(*listen.BUSY)))
        except SpeechError:
            line.send(_refusal(Answer.error(*listen.DOWN)))


def _hear(line: wire.Wire, speech: Speech, listening: Listening) -> None:
    """Say what is heard while sound comes, and at its end all the words, or why there are none.

    Raises:
        WireError: the client is gone.
    """
    try:
        _follow(line, listening)
        with speech_timed("dictate"):
            words = listening.finish()
    except wire.WireError:
        raise
    except (HearingError, OSError) as exc:
        line.send({"error": listen.not_heard(speech, exc)})
    else:
        line.send({"final": words})


def _follow(line: wire.Wire, listening: Listening) -> None:
    while True:
        message, sound = line.receive()
        listening.add(sound)
        if message.get("end"):
            return
        heard = listening.hear()
        line.send({"words": heard.words, "ended": heard.ended})


def wake_ear(site: Site, question: Question, held: socket.socket) -> None:
    """Listen for a wake word in whole frames of sound, until the program closes `held`."""
    speech = site.chat.speech
    with _line(question, held) as line:
        if speech is None:
            line.send(_refusal(gateway_voice.wake_info(None)))
            return
        try:
            with speech.wake_session(_root(site, question)) as ear:
                line.send({"ready": True})
                _wait(line, ear)
        except SpeechBusyError:
            line.send(_refusal(Answer.error(*wake_listen.WAKE_BUSY)))
        except SpeechError:
            line.send(_refusal(Answer.error(*wake_listen.WAKE_DOWN)))
        except HearingError as exc:
            LOG.warning("wake-word listening ended: %s", exc)
            line.send({"error": wake_listen.WAKE_LOST})


def _wait(line: wire.Wire, ear: WakeEar) -> None:
    """Say of each piece of sound whether a wake word ended in it."""
    while True:
        _, sound = line.receive()
        frame = ear.heard(sound)
        line.send({} if frame is None else {"frame": frame, "phrase": ear.phrase()})
