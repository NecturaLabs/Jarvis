"""Live dictation: words while they are said, over the web chat's WebSocket."""

import base64
import contextlib
import errno
import hashlib
import os
import socket
import threading
import time
from dataclasses import replace
from email.message import Message
from typing import TYPE_CHECKING, cast, override
from unittest.mock import Mock

import httpx
import numpy as np
import pytest
from gateway_client import Computer, WebSocket
from speech_paths import PATHS, Models, SpeechMaker, making
from wsproto.events import BytesMessage, CloseConnection, Ping, Pong

from jarvis.config import AudioConfig, Config, ModelConfig
from jarvis.model import StrataModel
from jarvis_host import models
from jarvis_host.audio.base import FRAME, RATE
from jarvis_host.audioerror import AudioError, HearingError
from jarvis_host.speechproc.dictation import STEP_S, WINDOW_S, Dictation
from jarvis_host.speechproc.engine import SpeechEngine
from jarvis_host.voice.parts import VadModel
from jarvis_host.webchat import listen, maintenance, wake_listen
from jarvis_host.webchat.auth import SESSION_COOKIE, AuthStore, DiscordAuth, Identity
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.devices import Tokens
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.speech import (
    MAX_DICTATIONS,
    Speech,
    SpeechBusyError,
    SpeechError,
    speech_folder,
    wav_bytes,
)
from jarvis_host.webchat.terms import TERMS_VERSION
from jarvis_host.webchat.wake_listen import VAD_SETTINGS

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator
    from pathlib import Path

    from numpy.typing import NDArray

    from jarvis_host.audio.wake import WakeWord

_NO_MODEL = StrataModel(
    ModelConfig(base_url="http://127.0.0.1:9/v1", model="none"),
    "none",
    transport=httpx.MockTransport(lambda _request: httpx.Response(503)),
)
LOUD = np.full(FRAME, 9_000, np.int16)
QUIET = np.zeros(FRAME, np.int16)


class _Vad(VadModel):
    """Speech is any frame with sound in it."""

    @override
    def speech_probability(self, frame: NDArray[np.int16]) -> float:
        return float(np.abs(frame).max() > 100)

    @override
    def reset(self) -> None:
        """Nothing is remembered."""


class _Ears:
    """Counts seconds of sound instead of hearing words."""

    def __init__(self) -> None:
        self.live_calls: list[float] = []
        self.live_sound: list[NDArray[np.int16]] = []
        self.whole_calls: list[float] = []
        self.down = False

    def live(self, samples: NDArray[np.int16]) -> str | None:
        if self.down:
            return None
        self.live_calls.append(len(samples) / RATE)
        self.live_sound.append(samples)
        return f"live{len(self.live_calls)}"

    def hear_all(self, samples: NDArray[np.int16]) -> str:
        self.whole_calls.append(len(samples) / RATE)
        return f"whole{len(self.whole_calls)}"


def _dictation(
    clean: Callable[[NDArray[np.int16]], NDArray[np.int16]] | None = None,
) -> tuple[Dictation, _Ears]:
    ears = _Ears()
    return Dictation(ears, _Vad(), 0.5, clean), ears


def _say(dictation: Dictation, seconds: float, frame: NDArray[np.int16] = LOUD) -> None:
    for _ in range(round(seconds * RATE / FRAME)):
        dictation.add(frame.astype("<i2").tobytes())


def test_silence_is_never_transcribed() -> None:
    dictation, ears = _dictation()
    _say(dictation, 30, QUIET)
    assert not dictation.due
    assert not dictation.finish()
    assert ears.live_calls == ears.whole_calls == []


def test_a_pass_is_due_after_enough_new_speech() -> None:
    dictation, _ = _dictation()
    _say(dictation, STEP_S / 2)
    assert not dictation.due
    _say(dictation, STEP_S)
    assert dictation.due
    assert dictation.listen() == "live1"
    _say(dictation, 0.16, QUIET)
    assert not dictation.due
    _say(dictation, 0.16, QUIET)
    assert dictation.due  # the phrase is over: one pass with its soft ending
    dictation.listen()
    _say(dictation, STEP_S * 2, QUIET)
    assert not dictation.due


def test_the_silence_before_the_first_word_is_left_out() -> None:
    dictation, ears = _dictation()
    _say(dictation, 8, QUIET)
    _say(dictation, 2)
    dictation.listen()
    assert ears.live_calls[0] == pytest.approx(2.5, abs=0.2)


def test_words_heard_to_the_end_are_not_transcribed_again() -> None:
    dictation, ears = _dictation()
    _say(dictation, 2)
    _say(dictation, 0.4, QUIET)
    dictation.listen()
    assert dictation.finish() == "live1"
    assert ears.whole_calls == []


def test_words_said_after_the_last_pass_are_heard_at_the_end() -> None:
    dictation, ears = _dictation()
    _say(dictation, 2)
    dictation.listen()  # ends on the last word itself: its soft ending may be missing
    assert dictation.finish() == "whole1"
    assert ears.whole_calls == [pytest.approx(2, abs=0.1)]


def _quieter(samples: NDArray[np.int16]) -> NDArray[np.int16]:
    """Stand in for the noise removal."""
    return samples // 2


def _loudest(ears: _Ears) -> list[int]:
    return [int(samples.max()) for samples in ears.live_sound]


def test_a_dictation_is_heard_once_more_at_the_end_when_noise_is_turned_down() -> None:
    dictation, ears = _dictation(_quieter)
    _say(dictation, 2)
    _say(dictation, 0.4, QUIET)
    assert dictation.listen() == "live1"
    assert _loudest(ears) == [9_000]  # words that are only shown come as soon as they can
    assert dictation.finish() == "whole1"


def test_a_request_is_cleaned_at_its_pause_and_not_heard_again() -> None:
    dictation, ears = _dictation(_quieter)
    dictation.clean_pauses = True
    _say(dictation, 1)
    dictation.listen()
    _say(dictation, 0.4, QUIET)
    dictation.listen()
    assert _loudest(ears) == [9_000, 4_500]
    _say(dictation, 0.6, QUIET)
    assert dictation.finish() == "live2"
    assert ears.whole_calls == []


def test_a_request_that_goes_on_after_its_pause_is_heard_to_its_end() -> None:
    dictation, ears = _dictation(_quieter)
    dictation.clean_pauses = True
    _say(dictation, 1)
    _say(dictation, 0.4, QUIET)
    dictation.listen()
    _say(dictation, 1)
    assert dictation.finish() == "whole1"
    assert ears.whole_calls == [pytest.approx(2.4, abs=0.1)]


def test_words_settled_in_a_long_dictation_are_cleaned() -> None:
    dictation, ears = _dictation(_quieter)
    _say(dictation, WINDOW_S + 1)
    dictation.listen()
    assert _loudest(ears) == [4_500, 9_000]


def test_noise_is_turned_down_only_when_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jarvis_host.speechproc.engine.for_hearing", lambda _folder: _quieter)
    cfg = Config(data_dir=tmp_path)
    off = cfg.model_copy(update={"audio": cfg.audio.model_copy(update={"clean_speech": False})})
    for settings, expected in ((cfg, _quieter), (off, None)):
        with (
            Models(live_words=lambda _s: "", vad=_Vad)
            .engine(settings)
            .dictation(request=False) as listening
        ):
            assert listening.dictation.clean is expected


def test_a_long_dictation_is_cut_at_a_pause_and_never_heard_twice() -> None:
    dictation, ears = _dictation()
    _say(dictation, 14)
    _say(dictation, 0.4, QUIET)
    _say(dictation, WINDOW_S - 14)
    assert dictation.listen() == "live1 live2"
    assert ears.live_calls[0] == pytest.approx(14.2, abs=0.25)  # the pause
    assert ears.live_calls[1] == pytest.approx(6.2, abs=0.25)
    _say(dictation, 2)
    assert dictation.listen() == "live1 live3"
    assert dictation.finish() == "live1 whole1"


def test_pieces_the_server_could_not_hear_are_heard_at_the_end() -> None:
    dictation, ears = _dictation()
    ears.down = True
    _say(dictation, 25)
    assert dictation.listen() is None
    assert dictation.finish() == "whole1 whole2"
    assert sum(ears.whole_calls) == pytest.approx(25, abs=0.2)


def test_a_piece_missed_once_is_heard_by_the_next_pass() -> None:
    dictation, ears = _dictation()
    ears.down = True
    _say(dictation, 25)
    dictation.listen()
    ears.down = False
    _say(dictation, 1)
    words = dictation.listen()
    assert words is not None
    assert len(words.split()) == 2


def test_half_a_sample_at_the_end_of_a_message_is_kept_for_the_next() -> None:
    dictation, _ = _dictation()
    sound = LOUD.astype("<i2").tobytes()
    dictation.add(sound[:101])
    dictation.add(sound[101:])
    assert (dictation.samples() == LOUD).all()


# --- over the WebSocket -------------------------------------------------------------------------


class _Page(WebSocket):
    """The page's end of the socket."""

    def __init__(self, port: int, headers: dict[str, str], path: str = "/api/listen") -> None:
        super().__init__(f"http://127.0.0.1:{port}", path, headers)

    def say(self, seconds: float, frame: NDArray[np.int16] = LOUD) -> None:
        self.send_bytes(np.tile(frame, round(seconds * RATE / FRAME)).astype("<i2").tobytes())

    def text(self, **message: object) -> None:
        self.send_json(message)


@pytest.fixture(params=PATHS)
def speech_maker(request: pytest.FixtureRequest) -> Iterator[SpeechMaker]:
    with making(request.param) as maker:
        yield maker


@pytest.fixture
def ears() -> Models:
    """What hears here; a test may change it."""
    return Models(lambda _s: "play some jazz", lambda _s: "play jazz", _Vad)


@pytest.fixture
def speech(speech_maker: SpeechMaker, ears: Models) -> Speech:
    return speech_maker(Config(), ears)


@pytest.fixture
def site(tmp_path: Path, speech: Speech) -> Iterator[tuple[Server, str]]:
    server = Server(0, Site("", tmp_path, ChatService(_NO_MODEL, speech=speech)))
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    server.site = replace(server.site, origin=origin, loopback=origin)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server, origin
    server.shutdown()
    server.server_close()


def _accept_terms(origin: str) -> None:
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        body = {"version": TERMS_VERSION}
        answer = client.post("/api/consent", json=body, headers={"Origin": origin})
    assert answer.status_code == 200


@pytest.fixture
def page(site: tuple[Server, str]) -> Iterator[_Page]:
    server, origin = site
    _accept_terms(origin)
    page = _Page(server.server_address[1], {"Origin": origin})
    assert page.status == 101
    yield page
    page.close()


_PERSON = Identity("1200", "Tester", email="tester@example.com")


@pytest.fixture
def signed_in(site: tuple[Server, str], tmp_path: Path) -> tuple[Server, str, AuthStore, str]:
    """A server people sign in to, its sign-ins, and the cookie of one who did."""
    server, origin = site
    store = AuthStore(tmp_path / "access.sqlite3")
    store.allow_discord(_PERSON.principal, permitted=True)
    token = store.grant(_PERSON)
    assert token
    auth = DiscordAuth("2000", "fixture", f"{origin}/auth/callback", store)
    server.site = replace(server.site, auth=auth)
    cookie = f"{SESSION_COOKIE}={token}"
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        headers = {"Origin": origin, "Cookie": cookie}
        body = {"version": TERMS_VERSION}
        assert client.post("/api/consent", json=body, headers=headers).status_code == 200
    return server, origin, store, cookie


def test_words_come_while_they_are_said_and_the_recording_is_kept(
    page: _Page, tmp_path: Path
) -> None:
    assert page.receive() == {"type": "ready"}
    page.say(1)
    assert page.receive() == {"type": "words", "text": "play jazz"}
    page.say(1)
    page.text(type="stop")
    final = page.receive()
    assert (final["type"], final["text"]) == ("final", "play some jazz")
    assert isinstance(page.next(), CloseConnection)
    (pending,) = tmp_path.glob("profiles/*/state/jarvis/speech/pending/*.wav")
    assert pending.stem == final["clip"]
    assert pending.with_suffix(".txt").read_text() == "play some jazz"


def test_a_dictation_with_no_words_keeps_nothing(page: _Page, tmp_path: Path) -> None:
    page.receive()
    page.say(2, QUIET)
    page.text(type="stop")
    assert page.receive() == {"type": "final", "text": "", "clip": ""}
    assert not list(tmp_path.glob("profiles/*/state/jarvis/speech/pending/*"))


def test_closing_the_socket_drops_what_was_said(
    page: _Page, site: tuple[Server, str], tmp_path: Path
) -> None:
    page.receive()
    page.say(1)
    page.receive()
    page.close()
    _until(lambda: _listens_again(site))
    assert not list(tmp_path.glob("profiles/*/state/jarvis/speech/pending/*"))


def _until(done: Callable[[], bool]) -> None:
    end = time.monotonic() + 5
    while not done():
        assert time.monotonic() < end
        time.sleep(0.01)


def _listens_again(site: tuple[Server, str]) -> bool:
    """Whether the person's last dictation is over: only then is another let in."""
    page = _Page(site[0].server_address[1], {"Origin": site[1]})
    page.close()
    return page.status == 101


def test_a_second_dictation_of_the_same_person_is_refused(
    page: _Page, site: tuple[Server, str]
) -> None:
    page.receive()
    second = _Page(site[0].server_address[1], {"Origin": site[1]})
    assert second.status == 429
    second.close()


def test_a_dictation_that_fails_says_so(page: _Page, ears: Models) -> None:
    def broken(_samples: NDArray[np.int16]) -> str:
        raise AudioError

    ears.transcribe = broken
    ears.live_words = lambda _s: None
    page.receive()
    page.say(1)
    page.text(type="stop")
    assert page.receive()["type"] == "error"


def test_a_recording_that_cannot_be_written_for_its_transcription_says_so(
    page: _Page, ears: Models
) -> None:
    def full(_samples: NDArray[np.int16]) -> str:
        raise OSError(errno.ENOSPC, "no space left")

    ears.transcribe = full
    ears.live_words = lambda _s: None
    page.receive()
    page.say(1)
    page.text(type="stop")
    assert page.receive()["type"] == "error"


@pytest.mark.parametrize(
    ("server", "status", "said"),
    [
        ("http://100.64.0.9:8178", 503, "Speech is unavailable."),
        ("", 422, "Jarvis couldn't make out that recording."),
    ],
)
def test_a_recording_nothing_turns_into_words_says_why(
    speech_maker: SpeechMaker,
    ears: Models,
    tmp_path: Path,
    *,
    server: str,
    status: int,
    said: str,
) -> None:
    def fail(_samples: NDArray[np.int16]) -> str:
        msg = "the speech server gave no transcript: ConnectError"
        raise AudioError(msg)

    ears.transcribe = fail
    ears.live_words = lambda _s: None
    speech = speech_maker(Config(audio=AudioConfig(speech_server=server)), ears)
    web = Server(0, Site("", tmp_path, ChatService(_NO_MODEL, speech=speech)))
    origin = f"http://127.0.0.1:{web.server_address[1]}"
    web.site = replace(web.site, origin=origin, loopback=origin)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    try:
        _accept_terms(origin)
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            answer = client.post(
                "/api/transcribe",
                content=wav_bytes(bytes(32_000), RATE),
                headers={"Origin": origin, "Content-Type": "audio/wav"},
            )
        assert (answer.status_code, answer.json()["error"]) == (status, said)
        page = _Page(web.server_address[1], {"Origin": origin})
        assert page.receive() == {"type": "ready"}
        page.say(1)
        page.text(type="stop")
        assert page.receive() == {"type": "error", "error": said}
        page.close()
    finally:
        web.shutdown()
        web.server_close()


def test_a_person_whose_access_is_withdrawn_is_cut_off(
    signed_in: tuple[Server, str, AuthStore, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server, origin, store, cookie = signed_in
    monkeypatch.setattr(listen, "CHECK_S", 0.0)
    page = _Page(server.server_address[1], {"Origin": origin, "Cookie": cookie})
    assert page.receive() == {"type": "ready"}
    store.allow_discord(_PERSON.principal, permitted=False)
    page.say(0.1)
    assert isinstance(page.next(), CloseConnection)
    page.close()


def test_a_person_who_is_not_the_owner_is_cut_off_when_maintenance_begins(
    signed_in: tuple[Server, str, AuthStore, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server, origin, _, cookie = signed_in
    monkeypatch.setattr(listen, "CHECK_S", 0.0)
    page = _Page(server.server_address[1], {"Origin": origin, "Cookie": cookie})
    assert page.receive() == {"type": "ready"}
    maintenance.switch(server.site.root, closed=True)
    page.say(0.1)
    assert isinstance(page.next(), CloseConnection)
    page.close()


def test_listening_and_its_wake_words_need_a_sign_in(
    signed_in: tuple[Server, str, AuthStore, str],
) -> None:
    server, origin, _, _ = signed_in
    for cookie in ({}, {"Cookie": f"{SESSION_COOKIE}=made-up"}):
        page = _Page(server.server_address[1], {"Origin": origin, **cookie})
        assert page.status == 401
        page.close()
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            for path in ("/api/wake", "/api/vad/model"):
                assert client.get(path, headers=cookie).status_code == 401


def test_the_page_hosted_apart_may_listen_and_no_other_site(
    signed_in: tuple[Server, str, AuthStore, str],
) -> None:
    server, _, _, cookie = signed_in
    server.site = replace(server.site, page="https://page.example")
    for origin, status in (("https://page.example", 101), ("https://page.example.evil", 403)):
        page = _Page(server.server_address[1], {"Origin": origin, "Cookie": cookie})
        assert page.status == status
        page.close()


def test_a_page_gone_before_it_is_answered_frees_its_place(tmp_path: Path, speech: Speech) -> None:
    server, page = socket.socketpair()
    page.close()
    handshake = Message()
    for name, value in (
        ("Connection", "Upgrade"),
        ("Upgrade", "websocket"),
        ("Sec-WebSocket-Version", "13"),
        ("Sec-WebSocket-Key", base64.b64encode(os.urandom(16)).decode()),
    ):
        handshake[name] = value
    with server:
        listener = listen.Listener(speech, tmp_path, lambda: True)
        assert listen.serve(server, handshake, listener) is None
    with speech.dictation(tmp_path, request=False):
        pass


def test_a_page_that_sends_next_to_nothing_is_let_go(
    page: _Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(listen, "MAX_HEARD_S", 0.5)
    monkeypatch.setattr(listen, "LATE_S", 0.5)
    page.receive()
    ends: list[dict[str, object]] = []

    def ended() -> bool:
        page.send(BytesMessage(data=b"x"))
        with contextlib.suppress(TimeoutError):
            ends.append(page.receive(timeout_s=0.05))
        return bool(ends)

    _until(ended)
    assert ends == [{"type": "final", "text": "", "clip": ""}]


def test_a_page_that_stops_sending_is_let_go(
    page: _Page, site: tuple[Server, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    page.receive()
    monkeypatch.setattr(listen, "IDLE_S", 0.1)
    _until(lambda: _listens_again(site))


def test_a_dictation_ends_by_itself_at_its_limit(
    page: _Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(listen, "MAX_HEARD_S", 1)
    page.receive()
    page.say(2)
    while (message := page.receive())["type"] == "words":
        pass
    assert message["type"] == "final"


def test_an_endless_text_message_is_cut_off(page: _Page, site: tuple[Server, str]) -> None:
    page.receive()
    page.text(type="x" * 5_000)
    _until(lambda: _listens_again(site))


def test_a_ping_is_answered(page: _Page) -> None:
    page.receive()
    page.send(Ping(payload=b"hi"))
    event = page.next()
    assert isinstance(event, Pong)
    assert bytes(event.payload) == b"hi"


@pytest.mark.parametrize(
    "headers", [{}, {"Origin": "https://evil.example"}, {"Origin": "null"}], ids=str
)
def test_another_site_can_not_listen(site: tuple[Server, str], headers: dict[str, str]) -> None:
    _accept_terms(site[1])
    page = _Page(site[0].server_address[1], headers)
    assert page.status == 403
    page.close()


def test_the_terms_come_first(site: tuple[Server, str]) -> None:
    page = _Page(site[0].server_address[1], {"Origin": site[1]})
    assert page.status == 403
    page.close()


@pytest.mark.parametrize(
    "broken",
    [
        {"Upgrade": "h2c"},
        {"Connection": "close"},
        {"Sec-WebSocket-Version": "8"},
        {"Sec-WebSocket-Key": "short"},
        {"Sec-WebSocket-Key": "not base64!"},
    ],
    ids=str,
)
def test_anything_but_a_websocket_is_refused(
    site: tuple[Server, str], broken: dict[str, str]
) -> None:
    _accept_terms(site[1])
    headers = {
        "Origin": site[1],
        "Upgrade": "websocket",
        "Connection": "keep-alive, Upgrade",
        "Sec-WebSocket-Version": "13",
        "Sec-WebSocket-Key": base64.b64encode(os.urandom(16)).decode(),
    }
    with httpx.Client(base_url=site[1], timeout=10, trust_env=False) as client:
        assert client.get("/api/listen", headers=headers | broken).status_code == 400


def test_only_so_many_people_dictate_at_once(tmp_path: Path, speech: Speech) -> None:
    with contextlib.ExitStack() as others:
        for number in range(MAX_DICTATIONS):
            others.enter_context(speech.dictation(tmp_path / str(number), request=False))
        with (
            pytest.raises(SpeechBusyError),
            speech.dictation(tmp_path / "one more", request=False),
        ):
            pass
    with speech.dictation(tmp_path / "one more", request=False):
        pass


def test_no_live_words_while_a_whole_recording_is_heard() -> None:
    hearing, heard = threading.Event(), threading.Event()

    def slowly(_samples: NDArray[np.int16]) -> str:
        hearing.set()
        assert heard.wait(5)
        return "a whole recording"

    engine = Models(slowly, lambda _s: "play jazz").engine(Config())
    whole = threading.Thread(target=engine.hear_all, args=(LOUD,))
    whole.start()
    assert hearing.wait(5)
    assert engine.live(LOUD) is None
    heard.set()
    whole.join()
    assert engine.live(LOUD) == "play jazz"


def test_without_a_speech_server_there_are_no_live_words() -> None:
    assert SpeechEngine(Config()).live(LOUD) is None


def test_words_in_another_language_are_left_to_the_whole_recording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    says = ["Продолжение следует", "play jazz"]
    monkeypatch.setattr(
        "jarvis_host.cli.run.on_server", lambda _audio, **_how: lambda _s, _hint: says.pop(0)
    )
    engine = SpeechEngine(Config())
    assert engine.live(LOUD) is None
    assert engine.live(LOUD) == "play jazz"


def test_a_missing_speech_detection_model_is_said(
    tmp_path: Path, speech_maker: SpeechMaker
) -> None:
    speech = speech_maker(Config(data_dir=tmp_path))
    with pytest.raises(SpeechError), speech.dictation(tmp_path / "local", request=False):
        pass
    assert not speech_folder(tmp_path / "local").exists()


# --- hands-free: a request after the wake word --------------------------------------------------


@pytest.fixture
def request_page(site: tuple[Server, str]) -> Iterator[_Page]:
    _accept_terms(site[1])
    page = _Page(site[0].server_address[1], {"Origin": site[1]}, "/api/listen?request=1")
    assert page.receive() == {"type": "ready"}
    yield page
    page.close()


def _final(page: WebSocket) -> dict[str, object]:
    while (message := page.receive())["type"] == "words":
        pass
    return message


def test_a_request_ends_by_itself_when_the_person_stops_talking(request_page: _Page) -> None:
    request_page.say(2)
    request_page.say(Config().audio.end_silence_s + 0.2, QUIET)
    final = _final(request_page)
    assert final["type"] == "final"
    assert final["text"] in {"play jazz", "play some jazz"}
    assert final["clip"]


def test_a_wake_word_with_nothing_after_it_is_no_request(request_page: _Page) -> None:
    request_page.say(2 * FRAME / RATE)  # the wake word's own end
    request_page.say(Config().audio.no_speech_timeout_s, QUIET)
    assert _final(request_page) == {"type": "final", "text": "", "clip": ""}


def test_a_request_has_the_voice_services_length_limit() -> None:
    dictation, _ = _dictation()
    audio = Config().audio
    _say(dictation, audio.max_utterance_s - 1)
    assert not dictation.ended(audio)
    _say(dictation, 1.1)
    assert dictation.ended(audio)


def test_a_short_pause_does_not_end_a_request() -> None:
    dictation, _ = _dictation()
    audio = Config().audio
    _say(dictation, 2)
    _say(dictation, audio.end_silence_s / 2, QUIET)
    assert not dictation.ended(audio)
    _say(dictation, audio.end_silence_s / 2 + 0.1, QUIET)
    assert dictation.ended(audio)


def test_words_whisper_hears_in_noise_are_no_request(
    tmp_path: Path, speech: Speech, ears: Models
) -> None:
    ears.live_words = lambda _s: "Thank you for watching."
    server = Server(0, Site("", tmp_path, ChatService(_NO_MODEL, speech=speech)))
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    server.site = replace(server.site, origin=origin, loopback=origin)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        _accept_terms(origin)
        page = _Page(server.server_address[1], {"Origin": origin}, "/api/listen?request=1")
        page.receive()
        page.say(1)
        page.say(Config().audio.end_silence_s + 0.2, QUIET)
        assert not _final(page)["text"]
        page.close()
    finally:
        server.shutdown()
        server.server_close()


# --- server-side wake metadata and public Silero VAD serving ------------------------------------


@pytest.fixture
def wake_models(speech: Speech, tmp_path: Path) -> dict[str, bytes]:
    folder = tmp_path / "data" / "wake"
    folder.mkdir(parents=True)
    files = {"hey_there_v2": os.urandom(256), "other": b"not configured"}
    for name, data in files.items():
        (folder / f"{name}.onnx").write_bytes(data)
    cfg = Config.model_validate({
        "data_dir": tmp_path / "data",
        "audio": {"wake_words": ["hey_there_v2", "gone"], "wake_thresholds": {"hey_there_v2": 0.6}},
    })  # fmt: skip
    speech.cfg = cfg
    return files


def test_the_page_gets_wake_metadata_only_never_raw_wake_weights(
    site: tuple[Server, str], wake_models: dict[str, bytes]
) -> None:
    _accept_terms(site[1])
    digest = hashlib.sha256(wake_models["hey_there_v2"]).hexdigest()
    with httpx.Client(base_url=site[1], timeout=10, trust_env=False) as client:
        assert client.get("/api/me").json()["hands_free"] is True
        info = client.get("/api/wake").json()
        assert info == {
            "available": True,
            "phrases": ["hey there v2"],
            "vad": dict(VAD_SETTINGS),
        }
        assert client.get(f"/api/wake/model?id={digest}&part=0").status_code == 404


def test_wake_and_vad_endpoints_come_after_the_terms(site: tuple[Server, str]) -> None:
    with httpx.Client(base_url=site[1], timeout=10, trust_env=False) as client:
        assert client.get("/api/wake").status_code == 403
        assert client.get("/api/vad/model").status_code == 403
        assert client.get("/api/me").json()["hands_free"] is False


def test_wake_socket_discards_unmatched_bursts(site: tuple[Server, str], ears: Models) -> None:
    server, origin = site
    _accept_terms(origin)
    frames = []

    class Detector:
        @staticmethod
        def heard(frame: NDArray[np.int16]) -> bool:
            frames.append(frame.copy())
            return False

    ears.wake = lambda: cast("WakeWord", Detector())
    ears.transcribe = lambda _s: pytest.fail("unmatched audio")
    page = _Page(server.server_address[1], {"Origin": origin}, "/api/wake-listen")
    try:
        assert page.status == 101
        assert page.receive()["mode"] == "wake"
        for _ in range(2):
            page.text(type="burst_start")
            page.say(0.08)
            page.text(type="burst_end")
            page.text(type="ping")
            assert page.receive()["type"] == "pong"
            page.say(0.08)  # late audio of a finished request comes after its burst
        page.text(type="ping")
        assert page.receive()["type"] == "pong"
        assert len(frames) == 2
        page.text(type="stop")
    finally:
        page.close()


@pytest.fixture
def computer(signed_in: tuple[Server, str, AuthStore, str]) -> Computer:
    server, origin, store, cookie = signed_in
    account = store.session(cookie.split("=", 1)[1])
    assert account
    devices = server.site.computers()
    device, code = devices.start("terminal", "Linux", "1")
    assert devices.decide(code, "session", account.profile, allow=True)
    tokens = devices.poll(device)
    assert isinstance(tokens, Tokens)
    return Computer(origin, tokens.access)


def test_a_computer_gets_the_wake_settings_and_the_speech_model_with_its_digest(
    computer: Computer, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = b"fixture model"
    digest = hashlib.sha256(raw).hexdigest()
    with Computer(computer.origin, "bad").http() as wrong:
        for route in ("wake", "vad/model"):
            assert wrong.get(f"/gateway/v1/{route}").status_code == 401
    with computer.http() as client:
        info = client.get("/gateway/v1/wake").json()
        assert info == {"available": False, "phrases": [], "vad": dict(VAD_SETTINGS)}
        assert client.get("/gateway/v1/vad/model").status_code == 404
        monkeypatch.setattr(Speech, "vad_model_bytes", lambda _self: (raw, digest))
        model = client.get("/gateway/v1/vad/model")
    assert model.status_code == 200
    assert model.content == raw
    assert model.headers["X-Content-SHA256"] == digest


def test_voice_gateway_speaks_only_valid_requests(
    computer: Computer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Speech, "can_speak", lambda _self: True)
    calls: list[str] = []

    @contextlib.contextmanager
    def spoken(_self: Speech, _root: Path, text: str, _worker: object) -> Generator[bytes]:
        calls.append(text)
        yield b"wave"

    monkeypatch.setattr(Speech, "spoken", spoken)
    with computer.http() as client:
        for invalid in ([], {}, {"text": " "}):
            assert client.post("/gateway/v1/speech", json=invalid).status_code == 400
        reply = client.post("/gateway/v1/speech", json={"text": " hello ", "format": "wav"})
    assert reply.status_code == 200
    assert reply.content == b"wave"
    assert calls == ["hello"]


class _Awake:
    """A wake word heard in every frame, which counts what it is given."""

    def __init__(self) -> None:
        self.frames = 0

    def heard(self, _frame: NDArray[np.int16]) -> bool:
        self.frames += 1
        return True

    @staticmethod
    def take_detection() -> None:
        return None


def test_wake_match_then_cancel_then_dictate_on_same_connection(
    computer: Computer, ears: Models, tmp_path: Path
) -> None:
    ears.wake = lambda: cast("WakeWord", _Awake())
    with computer.socket("/gateway/v1/wake-listen") as ws:
        for action in ("cancel", "stop"):
            assert ws.receive()["mode"] == "wake"
            ws.send_json({"type": "burst_start"})
            ws.send_bytes(LOUD.tobytes())
            assert ws.receive() == {"type": "wake", "phrase": "hey jarvis"}
            if action == "stop":
                ws.send_bytes(LOUD.tobytes() * 25)
            ws.send_json({"type": action})
            result = _final(ws)
            if action == "cancel":
                assert result == {"type": "cancelled"}
            else:
                assert result == {"type": "final", "text": "play some jazz", "clip": ""}
        assert ws.receive()["mode"] == "wake"
        ws.send_json({"type": "stop"})
        assert ws.closed().reason == "stopped"
    assert not list(tmp_path.rglob("*.wav"))


def test_the_wake_socket_cuts_sound_as_the_detector_takes_it() -> None:
    # Written apart, as the web server loads no detector; a copy that drifts would hear nothing.
    assert LOUD.nbytes == wake_listen.FRAME_BYTES


def test_wake_listening_that_breaks_off_says_so(computer: Computer, ears: Models) -> None:
    class Gone:
        """A detector whose process has ended for good."""

        @staticmethod
        def heard(_frame: NDArray[np.int16]) -> bool:
            raise HearingError

    ears.wake = lambda: cast("WakeWord", Gone())
    with computer.socket("/gateway/v1/wake-listen") as ws:
        assert ws.receive()["mode"] == "wake"
        ws.send_json({"type": "burst_start"})
        ws.send_bytes(LOUD.tobytes())
        assert ws.receive()["type"] == "error"
        assert ws.closed().reason == "stopped listening"


def test_a_request_after_the_wake_word_is_never_scored_as_one(
    computer: Computer, ears: Models
) -> None:
    detector = _Awake()
    frames_at_end: list[int] = []

    def transcribed(_samples: object) -> str:
        frames_at_end.append(detector.frames)
        return "play some jazz"

    ears.live_words = lambda _samples: None
    ears.transcribe = transcribed
    ears.wake = lambda: cast("WakeWord", detector)
    with computer.socket("/gateway/v1/wake-listen") as ws:
        for turn in (1, 2):  # after a request ends by itself, the wake word is listened for again
            assert ws.receive()["mode"] == "wake"
            ws.send_bytes(LOUD.tobytes())  # late sound of the last request, in no burst
            ws.send_json({"type": "ping"})
            assert ws.receive() == {"type": "pong"}
            ws.send_json({"type": "burst_start"})
            ws.send_bytes(LOUD.tobytes())
            assert ws.receive() == {"type": "wake", "phrase": "hey jarvis"}
            ws.send_bytes(LOUD.tobytes() * 25 + QUIET.tobytes() * 18)
            assert ws.receive() == {"type": "final", "text": "play some jazz", "clip": ""}
            assert frames_at_end == list(range(1, turn + 1))


def test_a_computer_dictates_and_its_recording_is_not_kept(
    computer: Computer, tmp_path: Path
) -> None:
    with computer.socket("/gateway/v1/listen") as ws:
        assert ws.receive() == {"type": "ready"}
        ws.send_bytes(LOUD.tobytes() * 25)
        ws.send_json({"type": "stop"})
        assert _final(ws) == {"type": "final", "text": "play some jazz", "clip": ""}
        assert isinstance(ws.next(), CloseConnection)
    assert not list(tmp_path.glob("profiles/*/state/jarvis/speech/pending/*"))


def test_unavailable_voice_endpoints_refuse_a_computer(
    computer: Computer, monkeypatch: pytest.MonkeyPatch
) -> None:
    with computer.socket("/gateway/v1/wake-listen") as ws:
        assert ws.status == 503
    for route in ("listen", "wake-listen"):
        with Computer(computer.origin, "bad").socket(f"/gateway/v1/{route}") as ws:
            assert ws.status == 401
    monkeypatch.setattr(Speech, "can_speak", lambda _self: True)
    with computer.http() as client:
        for error, status in [(SpeechBusyError, 429), (SpeechError, 503)]:
            monkeypatch.setattr(Speech, "spoken", Mock(side_effect=error))
            answer = client.post("/gateway/v1/speech", json={"text": "ok"})
            assert answer.status_code == status


def test_a_voice_whose_process_restarts_is_down_not_missing(
    signed_in: tuple[Server, str, AuthStore, str],
    computer: Computer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("jarvis_host.speechproc.client.COMING_S", 0.1)
    cfg = Config(data_dir=tmp_path / "models", audio=AudioConfig(speech_process=True))
    chat = signed_in[0].site.chat
    chat.speech = Speech(cfg)  # no speech process is there
    with computer.http() as client:
        missing = client.post("/gateway/v1/speech", json={"text": "ok"})
        (cfg.data_dir / "voices" / "kokoro").mkdir(parents=True)
        down = client.post("/gateway/v1/speech", json={"text": "ok"})
    assert (missing.status_code, down.status_code) == (404, 503)


def test_vad_is_pinned_and_wake_weights_are_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, speech_maker: SpeechMaker
) -> None:
    speech = speech_maker(Config(data_dir=tmp_path))
    pinned = next(m for m in models.KNOWN_MODELS if m.role == "vad")
    digest = hashlib.sha256(b"public").hexdigest()
    monkeypatch.setattr(models, "KNOWN_MODELS", [replace(pinned, file="vad.onnx", sha256=digest)])
    vad_file = tmp_path / "vad.onnx"
    vad_file.write_bytes(b"wrong model")
    assert speech.vad_model_bytes() is None
    vad_file.write_bytes(b"public")
    assert speech.vad_model_bytes() == (b"public", digest)
    vad_file.unlink()
    assert speech.vad_model_bytes() == (b"public", digest)
    with pytest.raises(SpeechError) as missing, speech.wake_session(tmp_path):
        pytest.fail("there is no wake word model")
    assert "no wake word" in str(missing.value.__cause__)
    folder = tmp_path / "wake"
    folder.mkdir()
    word = speech.cfg.audio.wake_words[0]
    private = folder / f"{word}.onnx"
    private.write_bytes(b"private")
    assert speech.wake_info() == {
        "available": True,
        "phrases": [word.replace("_", " ")],
        "vad": dict(VAD_SETTINGS),
    }
    detector = Mock()
    monkeypatch.setattr("jarvis_host.speechproc.engine.WakeWord", detector)
    with speech.wake_session(tmp_path) as active:
        detector.return_value.heard.side_effect = [False, True]
        detector.return_value.take_detection.return_value = None
        assert active.heard(LOUD.tobytes() * 3) == 1
        detector.return_value.note_detections.assert_called_once()
        with pytest.raises(SpeechBusyError), speech.wake_session(tmp_path):
            pytest.fail("duplicate wake session")
    detector.side_effect = ValueError("invalid model")
    with pytest.raises(SpeechError), speech.wake_session(tmp_path):
        pytest.fail("the wake word model is no model")


@pytest.mark.parametrize(
    ("engine", "extension", "factory"),
    [("pockettts", "npz", "PocketTTS"), ("bluetts", "json", "BlueTTS")],
)
def test_custom_voice_previews_use_cached_audio(  # ruff: ignore[too-many-positional-parameters] - three of them are the case
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    speech_maker: SpeechMaker,
    engine: str,
    extension: str,
    factory: str,
) -> None:
    path = tmp_path / f"sample.{extension}"
    path.touch()
    audio = {engine: {"voices": {"sample": {"file": path}}}}
    speech = speech_maker(Config.model_validate({"data_dir": tmp_path, "audio": audio}))
    synth = Mock()
    synth.return_value.pieces.return_value = [LOUD]
    monkeypatch.setattr(f"jarvis_host.{engine}.{factory}", synth)
    setting = f"{engine}:sample"
    with pytest.raises(SpeechError, match="previewed"):
        speech.preview_voice("kokoro:af_heart")
    wav = speech.preview_voice(setting)
    assert wav.startswith(b"RIFF")
    assert speech.preview_voice(setting) == wav
    synth.assert_called_once()
    assert synth.call_args.args[1] == path
    synth.return_value.pieces.assert_called_once()
    synth.return_value.pieces.return_value = [QUIET[:0]]
    with pytest.raises(SpeechError, match="preview failed"):
        speech_maker(speech.cfg).preview_voice(setting)
