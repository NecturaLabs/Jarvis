"""What the Rust program `jarvis-web` asks of speech (ADR 0070).

The program holds the voice sockets of the page and of the terminal client, and answers their
requests. The models, the recordings, who has the one dictation of an account, and what is said of a
failure stay in this process. Each of these
holds one socket to the program and speaks as the speech process does (`speechproc/wire.py`): JSON
lines, each with raw sound. The first answer says that it is ready, or the status and the words of a
refusal.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import logging
import select
import socket
import threading
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, override

from jarvis import contract, logfiles
from jarvis_host.audioerror import HearingError
from jarvis_host.speechproc import wire
from jarvis_host.speechproc.turns import StoppedError
from jarvis_host.webchat import gateway_voice, listen, page_voice, wake_listen
from jarvis_host.webchat.speech import MAX_AUDIO_BYTES, SpeechBusyError, SpeechError, Worker
from jarvis_host.webchat.weblog import speech_timed
from jarvis_host.webchat.workspace_api import Answer

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from contextlib import AbstractContextManager
    from pathlib import Path

    from jarvis_host.speechproc.base import Listening, WakeEar
    from jarvis_host.webchat.server import Site
    from jarvis_host.webchat.speech import Speech

LOG = logging.getLogger(__name__)
type Question = dict[str, object]
PIECE = 64 * 1024  # of a recording that the program sends on as its client reads it
LARGEST_REPLY = 16 * 1024 * 1024  # bytes of a text to read aloud, far past what a model writes
SENDING_S: float = contract.LIMITS["speech"]["sending_s"]
LEFT_S = 30.0  # how long work goes on that nobody waits for, before it is given up
MOST_LEFT = 4  # of each kind that was given up and still goes on, over all accounts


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


class _Left:
    """The accounts of work that was given up and still goes on, by its kind."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._of = list[tuple[str, str]]()

    def add(self, kind: str, account: str) -> None:
        with self._guard:
            self._of.append((kind, account))

    def ended(self, kind: str, account: str) -> None:
        with self._guard:
            self._of.remove((kind, account))

    def allows(self, kind: str, account: str) -> bool:
        """Whether the account may begin more: it left none, and all together only a few."""
        with self._guard:
            accounts = [who for what, who in self._of if what == kind]
        return account not in accounts and len(accounts) < MOST_LEFT


_LEFT: Final = _Left()


class _Job[T]:
    """One piece of work on a thread of its own, and whether somebody still waits for it.

    `done` hears the other end close when it is done. `late` is told of what comes when nobody
    waits any more.
    """

    def __init__(
        self, work: Callable[[], T], late: Callable[[T], object] | None, whose: tuple[str, str]
    ) -> None:
        self.done, self._ends = socket.socketpair()
        self._work, self._late, self._whose = work, late, whose
        self._guard, self._waits = threading.Lock(), True
        self._came, self._raised = list[T](), list[BaseException]()

    def run(self) -> None:
        with contextlib.closing(self._ends):
            came, raised = list[T](), list[BaseException]()
            try:
                came.append(self._work())
            except BaseException as exc:  # ruff: ignore[catch-exception-or-base-exception] - raised where it is waited for
                raised.append(exc)
            with self._guard:
                if self._waits:
                    self._came, self._raised = came, raised
                    return
            try:
                if came and self._late is not None:
                    self._late(came[0])
            finally:
                _LEFT.ended(*self._whose)

    def leave(self) -> bool:
        """Leave it behind, unless it is done; say whether it was."""
        with self._guard:
            if self._came or self._raised:
                return False
            self._waits = False
            _LEFT.add(*self._whose)
            return True

    def result(self) -> T:
        """Return what came of it, or raise what it raised.

        Raises:
            ClosedError: it was stopped, as only happens once the program is gone.
        """
        if not self._raised:
            return self._came[0]
        if isinstance(self._raised[0], StoppedError):
            raise wire.ClosedError from self._raised[0]
        raise self._raised[0]


class Work(Worker):
    """Does what a model does on threads of their own, so that this one sees the program leave.

    The program closes its end when its client leaves, is signed out or has waited too long. The
    account's place is given back once the work has ended, so that nobody can have more of it going
    than places. Work that does not end by then either is left behind, and until it ends its account
    can begin no other of the same kind.
    """

    def __init__(self, held: socket.socket, kind: str, account: str) -> None:
        """Do it for whoever is at the other end of `held`."""
        self._held = held
        self._whose = kind, account
        self._begun = False

    @override
    def is_over(self) -> bool:
        """Whether the program has closed its end."""
        return self._held.fileno() < 0 or _closed(self._held, 0)

    @override
    def do[T](self, work: Callable[[], T], late: Callable[[T], object] | None = None) -> T:
        """Return what `work` does. `late` is told of what comes when nobody waits any more.

        Raises:
            ClosedError: the program is gone.
            SpeechBusyError: this is the first of it, and there is too much left behind.
        """
        if not self._begun and not _LEFT.allows(*self._whose):
            raise SpeechBusyError
        self._begun = True
        job, context = _Job(work, late, self._whose), contextvars.copy_context()
        threading.Thread(
            target=context.run, args=(job.run,), name="jarvis-web-speech", daemon=True
        ).start()
        with job.done as done:
            ends = _closed(done, None, unless=self._held) or _closed(done, LEFT_S)
            if not ends and job.leave():
                LOG.error("A speech model did not stop. Its work was left behind.")
                raise wire.ClosedError
        return job.result()

    @override
    @contextlib.contextmanager
    def entered[T](self, opening: AbstractContextManager[T]) -> Generator[T]:
        """Enter `opening` as work of its own; what is left behind is left once it has begun."""
        given = self.do(opening.__enter__, lambda _given: opening.__exit__(None, None, None))
        try:
            yield given
        finally:
            opening.__exit__(None, None, None)


def _closed(
    mine: socket.socket, within: float | None, *, unless: socket.socket | None = None
) -> bool:
    """Wait until the other end of `mine` is closed; False when that of `unless` is first."""
    waiting = select.poll()
    waiting.register(mine, select.POLLRDHUP)
    if unless is not None:
        waiting.register(unless, select.POLLRDHUP)
    over = {found for found, _ in waiting.poll(None if within is None else within * 1000)}
    return mine.fileno() in over


def _work(question: Question, held: socket.socket, kind: str) -> Work:
    return Work(held, kind, str(question["profile"]))


@contextlib.contextmanager
def _line(
    question: Question, held: socket.socket, patience_s: float = wire.WRITE_S
) -> Generator[wire.Wire]:
    """Talk over `held` until the program closes it, which is no failure."""
    line = wire.Wire(held, patience_s)
    request, account = str(question["request"]), str(question["profile"])
    labels = logfiles.request_labels(channel="web", source="http", request=request, account=account)
    try:
        with labels, contextlib.suppress(OSError):
            yield line
    finally:
        line.close()


def _give(line: wire.Wire, answer: Answer, **about: object) -> None:
    """Send an answer with its bytes, or why there is none."""
    if answer.body is not None:
        line.send(_refusal(answer))
        return
    about |= {"kind": answer.mime, "name": answer.name, "size": len(answer.data)}
    _send(line, about, answer.data)


def _send(line: wire.Wire, about: wire.Message, data: bytes) -> None:
    line.send(about)
    whole = memoryview(data)
    for first in range(0, len(whole), PIECE):
        line.send({}, whole[first : first + PIECE])


def _whole(line: wire.Wire, most: int) -> bytes:
    """Return what the program sends until it says that this is all.

    Raises:
        GarbledError: it is more than `most` bytes.
    """
    whole = bytearray()
    while True:
        message, piece = line.receive()
        whole += piece
        if len(whole) > most:
            raise wire.GarbledError
        if message.get("end"):
            return bytes(whole)


def vad_model(site: Site, question: Question, held: socket.socket) -> None:
    """Give the public model that finds speech."""
    with _line(question, held) as line:
        answer = gateway_voice.vad_model(site.chat.speech)
        _give(line, answer, digest=dict(answer.extra).get("X-Content-SHA256"))


def speak(site: Site, question: Question, held: socket.socket) -> None:
    """Speak a text in the voice the account chose, which has one place until that is sent."""
    with _line(question, held, SENDING_S) as line:
        speech = gateway_voice.with_voice(site.chat.speech)
        if isinstance(speech, Answer):
            _give(line, speech)
            return
        text, opus = str(question["text"]), question["opus"] is True
        work, root = _work(question, held, "speak"), _root(site, question)
        spoken = gateway_voice.speaking(speech, root, text, want_opus=opus, worker=work)
        with spoken as answer:
            _give(line, answer)
            _closed(held, SENDING_S)


def hear(site: Site, question: Question, held: socket.socket) -> None:
    """Turn a recording into words, and keep it until its request is sent.

    Raises:
        WireError: the page is gone, or the program.
    """
    with _line(question, held) as line:
        speech = site.chat.speech
        if speech is None:
            line.send(_refusal(Answer.error(HTTPStatus.NOT_FOUND, page_voice.SAID["none"])))
            return
        recording = _whole(line, MAX_AUDIO_BYTES)
        work, root = _work(question, held, "hear"), _root(site, question)
        try:
            answer = page_voice.transcribed(speech, root, recording, work)
        except wire.WireError:
            raise
        except OSError as exc:
            answer = page_voice.not_kept(exc)
        line.send((answer.body or {}) if answer.status == HTTPStatus.OK else _refusal(answer))


def sample(site: Site, question: Question, held: socket.socket) -> None:
    """Speak a few words in one of the owner's own voices."""
    with _line(question, held, SENDING_S) as line:
        work = _work(question, held, "sample")
        _give(line, page_voice.sample(site.chat.speech, str(question["voice"]), work))


def reply(site: Site, question: Question, held: socket.socket) -> None:
    """Read a saved reply aloud: as one recording, or as the page's events when it `streams`."""
    with _line(question, held, SENDING_S) as line:
        speech = site.chat.speech
        if speech is None:
            line.send(_refusal(Answer.error(HTTPStatus.NOT_FOUND, page_voice.SAID["no_reply"])))
            return
        line.send({"ready": True})
        text = _whole(line, LARGEST_REPLY).decode()
        root, session = _root(site, question), str(question["session"])
        work = _work(question, held, "reply")
        if not question["streams"]:
            _give(line, page_voice.whole_reply(speech, root, session, text, work))
            return
        opus = question["opus"] is True
        events = page_voice.read_aloud(speech, root, session, text, opus=opus, worker=work)
        with contextlib.closing(events):
            for event in events:
                _send(line, {"event": len(event)}, event)
        line.send({"over": True})


def dictation(site: Site, question: Question, held: socket.socket) -> None:
    """Turn the sound that comes into words, until the program says it is over or closes `held`."""
    speech = site.chat.speech
    with _line(question, held) as line:
        if speech is None:
            line.send(_refusal(gateway_voice.wake_info(None)))
            return
        by_itself = question["ends_by_itself"] is True
        work, root = _work(question, held, "dictation"), _root(site, question)
        keeps = root if question["keeps"] is True else None
        try:
            opened = speech.dictation(root, request=by_itself, worker=work)
            with opened as listening:
                line.send({"ready": True})
                _hear(line, speech, listening, work, keeps)
        except SpeechBusyError:
            line.send(_refusal(Answer.error(*listen.BUSY)))
        except SpeechError:
            line.send(_refusal(Answer.error(*listen.DOWN)))


def _hear(
    line: wire.Wire, speech: Speech, listening: Listening, work: Work, keeps: Path | None
) -> None:
    """Say what is heard while sound comes, and at its end all the words, or why there are none.

    A page's recording is kept for the account whose folder is `keeps`, until its request is sent.

    Raises:
        WireError: the client is gone.
    """
    try:
        _follow(line, listening, work)
        with speech_timed("dictate"):
            words = work.do(listening.finish)
        kept = keeps is not None and words and not work.is_over()
        clip = speech.keep_pending(keeps, listening.recording(), words) if kept else ""
    except wire.WireError:
        raise
    except (HearingError, OSError) as exc:
        line.send({"error": listen.not_heard(speech, exc)})
    else:
        line.send({"final": words, "clip": clip})


def _follow(line: wire.Wire, listening: Listening, work: Work) -> None:
    while True:
        message, sound = line.receive()
        listening.add(sound)
        if message.get("end"):
            return
        heard = work.do(listening.hear)
        line.send({"words": heard.words, "ended": heard.ended})


def wake_ear(site: Site, question: Question, held: socket.socket) -> None:
    """Listen for a wake word in whole frames of sound, until the program closes `held`."""
    speech = site.chat.speech
    with _line(question, held) as line:
        if speech is None:
            line.send(_refusal(gateway_voice.wake_info(None)))
            return
        try:
            work = _work(question, held, "wake")
            with speech.wake_session(_root(site, question), work) as ear:
                line.send({"ready": True})
                _wait(line, ear, work)
        except SpeechBusyError:
            line.send(_refusal(Answer.error(*wake_listen.WAKE_BUSY)))
        except SpeechError:
            line.send(_refusal(Answer.error(*wake_listen.WAKE_DOWN)))
        except HearingError as exc:
            LOG.warning("wake-word listening ended: %s", exc)
            line.send({"error": wake_listen.WAKE_LOST})


def _wait(line: wire.Wire, ear: WakeEar, work: Work) -> None:
    """Say of each piece of sound whether a wake word ended in it."""
    while True:
        _, sound = line.receive()
        frame = work.do(functools.partial(ear.heard, sound))
        line.send({} if frame is None else {"frame": frame, "phrase": ear.phrase()})
