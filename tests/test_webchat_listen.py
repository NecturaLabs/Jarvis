"""Live dictation: words while they are said, over the web chat's WebSocket."""

import base64
import contextlib
import hashlib
import json
import os
import socket
import sys
import threading
import time
from dataclasses import replace
from email.message import Message
from typing import TYPE_CHECKING, override
from unittest.mock import MagicMock, Mock

import httpx
import numpy as np
import pytest
from wsproto import ConnectionType, WSConnection
from wsproto.events import (
    AcceptConnection,
    BytesMessage,
    CloseConnection,
    Ping,
    Pong,
    RejectConnection,
    Request,
    TextMessage,
)

from jarvis.client.client import GatewayError, TokenSession
from jarvis.client.creds import Credentials
from jarvis.config import Config, ModelConfig
from jarvis.model import StrataModel
from jarvis.voice_client import VoiceClientError, mic, ptt, tts, vad, wake
from jarvis.voice_client.ws import GatewayWebSocket, build_ws_url
from jarvis_host import models
from jarvis_host.audio.base import FRAME, RATE
from jarvis_host.voice.parts import VadModel
from jarvis_host.webchat import listen
from jarvis_host.webchat.auth import SESSION_COOKIE, AuthStore, DiscordAuth, Identity
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.devices import Tokens
from jarvis_host.webchat.dictation import STEP_S, WINDOW_S, Dictation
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
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from numpy.typing import NDArray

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
    monkeypatch.setattr("jarvis_host.audio.clean.for_hearing", lambda _folder: _quieter)
    cfg = Config(data_dir=tmp_path)
    off = cfg.model_copy(update={"audio": cfg.audio.model_copy(update={"clean_speech": False})})
    for settings, expected in ((cfg, _quieter), (off, None)):
        speech = Speech(settings, live_words=lambda _s: "", vad=_Vad)
        with speech.dictation(tmp_path / "local") as dictation:
            assert dictation.clean is expected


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


class _Page:
    """The page's end of the socket."""

    def __init__(self, port: int, headers: dict[str, str], path: str = "/api/listen") -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.ws = WSConnection(ConnectionType.CLIENT)
        asked = Request(host=f"127.0.0.1:{port}", target=path, extra_headers=[
            (name.encode(), value.encode()) for name, value in headers.items()
        ])  # fmt: skip
        self.sock.sendall(self.ws.send(asked))
        self.events: list[object] = []
        self.status = self._status()

    def _status(self) -> int:
        event = self.next()
        if isinstance(event, AcceptConnection):
            return 101
        assert isinstance(event, RejectConnection)
        return event.status_code

    def next(self) -> object:
        while not self.events:
            data = self.sock.recv(65_536)
            self.ws.receive_data(data or None)
            self.events += list(self.ws.events())
        return self.events.pop(0)

    def message(self) -> dict[str, object]:
        text = ""
        while True:
            event = self.next()
            assert isinstance(event, TextMessage), event
            text += event.data
            if event.message_finished:
                return json.loads(text)

    def say(self, seconds: float, frame: NDArray[np.int16] = LOUD) -> None:
        sound = np.tile(frame, round(seconds * RATE / FRAME)).astype("<i2").tobytes()
        self.sock.sendall(self.ws.send(BytesMessage(data=sound)))

    def text(self, **message: object) -> None:
        self.sock.sendall(self.ws.send(TextMessage(data=json.dumps(message))))

    def close(self) -> None:
        self.sock.close()


def _speech(words: Callable[[NDArray[np.int16]], str | None] = lambda _s: "play jazz") -> Speech:
    return Speech(Config(), transcribe=lambda _s: "play some jazz", live_words=words, vad=_Vad)


@pytest.fixture
def speech() -> Speech:
    return _speech()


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
    assert page.message() == {"type": "ready"}
    page.say(1)
    assert page.message() == {"type": "words", "text": "play jazz"}
    page.say(1)
    page.text(type="stop")
    final = page.message()
    assert (final["type"], final["text"]) == ("final", "play some jazz")
    assert isinstance(page.next(), CloseConnection)
    (pending,) = tmp_path.glob("profiles/*/state/jarvis/speech/pending/*.wav")
    assert pending.stem == final["clip"]
    assert pending.with_suffix(".txt").read_text() == "play some jazz"


def test_a_dictation_with_no_words_keeps_nothing(page: _Page, tmp_path: Path) -> None:
    page.message()
    page.say(2, QUIET)
    page.text(type="stop")
    assert page.message() == {"type": "final", "text": "", "clip": ""}
    assert not list(tmp_path.glob("profiles/*/state/jarvis/speech/pending/*"))


def test_closing_the_socket_drops_what_was_said(
    page: _Page, site: tuple[Server, str], tmp_path: Path
) -> None:
    page.message()
    page.say(1)
    page.message()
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
    page.message()
    second = _Page(site[0].server_address[1], {"Origin": site[1]})
    assert second.status == 429
    second.close()


def test_a_dictation_that_fails_says_so(
    page: _Page, speech: Speech, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_self: Speech, _samples: NDArray[np.int16]) -> str:
        raise SpeechError

    monkeypatch.setattr(Speech, "hear_all", broken)
    speech.live_words = lambda _s: None
    page.message()
    page.say(1)
    page.text(type="stop")
    assert page.message()["type"] == "error"


def test_a_person_whose_access_is_withdrawn_is_cut_off(
    signed_in: tuple[Server, str, AuthStore, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server, origin, store, cookie = signed_in
    monkeypatch.setattr(listen, "CHECK_S", 0.0)
    page = _Page(server.server_address[1], {"Origin": origin, "Cookie": cookie})
    assert page.message() == {"type": "ready"}
    store.allow_discord(_PERSON.principal, permitted=False)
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
    with speech.dictation(tmp_path):
        pass


def test_a_page_that_sends_next_to_nothing_is_let_go(
    page: _Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(listen, "MAX_HEARD_S", 0.5)
    monkeypatch.setattr(listen, "LATE_S", 0.5)
    page.message()
    page.sock.settimeout(0.05)
    ends: list[dict[str, object]] = []

    def ended() -> bool:
        page.sock.sendall(page.ws.send(BytesMessage(data=b"x")))
        with contextlib.suppress(TimeoutError):
            ends.append(page.message())
        return bool(ends)

    _until(ended)
    assert ends == [{"type": "final", "text": "", "clip": ""}]


def test_a_page_that_stops_sending_is_let_go(
    page: _Page, site: tuple[Server, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    page.message()
    monkeypatch.setattr(listen, "IDLE_S", 0.1)
    _until(lambda: _listens_again(site))


def test_a_dictation_ends_by_itself_at_its_limit(
    page: _Page, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(listen, "MAX_HEARD_S", 1)
    page.message()
    page.say(2)
    while (message := page.message())["type"] == "words":
        pass
    assert message["type"] == "final"


def test_an_endless_text_message_is_cut_off(page: _Page, site: tuple[Server, str]) -> None:
    page.message()
    page.text(type="x" * 5_000)
    _until(lambda: _listens_again(site))


def test_a_ping_is_answered(page: _Page) -> None:
    page.message()
    page.sock.sendall(page.ws.send(Ping(payload=b"hi")))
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
            others.enter_context(speech.dictation(tmp_path / str(number)))
        with pytest.raises(SpeechBusyError), speech.dictation(tmp_path / "one more"):
            pass
    with speech.dictation(tmp_path / "one more"):
        pass


def test_no_live_words_while_a_whole_recording_is_heard() -> None:
    hearing, heard = threading.Event(), threading.Event()

    def slowly(_samples: NDArray[np.int16]) -> str:
        hearing.set()
        assert heard.wait(5)
        return "a whole recording"

    speech = replace(_speech(), transcribe=slowly)
    whole = threading.Thread(target=speech.hear_all, args=(LOUD,))
    whole.start()
    assert hearing.wait(5)
    assert speech.live(LOUD) is None
    heard.set()
    whole.join()
    assert speech.live(LOUD) == "play jazz"


def test_without_a_speech_server_there_are_no_live_words() -> None:
    assert Speech(Config()).live(LOUD) is None


def test_words_in_another_language_are_left_to_the_whole_recording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    says = ["Продолжение следует", "play jazz"]
    monkeypatch.setattr(
        "jarvis_host.cli.run.on_server", lambda _audio: lambda _s, _hint: says.pop(0)
    )
    speech = Speech(Config())
    assert speech.live(LOUD) is None
    assert speech.live(LOUD) == "play jazz"


def test_a_missing_speech_detection_model_is_said(tmp_path: Path) -> None:
    speech = Speech(Config(data_dir=tmp_path))
    with pytest.raises(SpeechError), speech.dictation(tmp_path / "local"):
        pass
    assert not speech_folder(tmp_path / "local").exists()


# --- hands-free: a request after the wake word --------------------------------------------------


@pytest.fixture
def request_page(site: tuple[Server, str]) -> Iterator[_Page]:
    _accept_terms(site[1])
    page = _Page(site[0].server_address[1], {"Origin": site[1]}, "/api/listen?request=1")
    assert page.message() == {"type": "ready"}
    yield page
    page.close()


def _final(page: _Page) -> dict[str, object]:
    while (message := page.message())["type"] == "words":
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


def test_words_whisper_hears_in_noise_are_no_request(tmp_path: Path) -> None:
    speech = _speech(lambda _s: "Thank you for watching.")
    server = Server(0, Site("", tmp_path, ChatService(_NO_MODEL, speech=speech)))
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    server.site = replace(server.site, origin=origin, loopback=origin)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        _accept_terms(origin)
        page = _Page(server.server_address[1], {"Origin": origin}, "/api/listen?request=1")
        page.message()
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


def test_wake_socket_discards_unmatched_bursts(
    site: tuple[Server, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server, origin = site
    _accept_terms(origin)
    frames = []

    class Detector:
        @staticmethod
        def heard(frame: NDArray[np.int16]) -> bool:
            frames.append(frame.copy())
            return False

    monkeypatch.setattr(Speech, "open_wake_detector", lambda _self: Detector())
    monkeypatch.setattr(Speech, "transcribe", lambda *_args: pytest.fail("unmatched audio"))
    page = _Page(server.server_address[1], {"Origin": origin}, "/api/wake-listen")
    try:
        assert page.status == 101
        assert page.message()["mode"] == "wake"
        for _ in range(2):
            page.text(type="burst_start")
            page.say(0.08)
            page.text(type="burst_end")
            page.text(type="ping")
            assert page.message()["type"] == "pong"
            page.say(0.08)  # late audio of a finished request comes after its burst
        page.text(type="ping")
        assert page.message()["type"] == "pong"
        assert len(frames) == 2
        page.text(type="stop")
    finally:
        page.close()


@pytest.fixture
def computer(signed_in: tuple[Server, str, AuthStore, str]) -> TokenSession:
    server, origin, store, cookie = signed_in
    account = store.session(cookie.split("=", 1)[1])
    assert account
    devices = server.site.computers()
    device, code = devices.start("terminal", "Linux", "1")
    assert devices.decide(code, "session", account.profile, allow=True)
    tokens = devices.poll(device)
    assert isinstance(tokens, Tokens)
    return TokenSession(Credentials(origin, tokens.access, tokens.refresh, 9e9))


def test_voice_download_verifies_before_replacing_cache(
    computer: TokenSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "model"
    cache.write_bytes(b"old")
    assert not wake.fetch_wake_info(computer)["available"]
    with pytest.raises(VoiceClientError):
        vad.ensure_vad_model(computer, cache)
    raw = b"fixture model"
    digest = hashlib.sha256(raw).hexdigest()
    monkeypatch.setattr(Speech, "vad_model_bytes", lambda _self: (raw, digest))
    with pytest.raises(VoiceClientError, match="SHA-256"):
        vad.ensure_vad_model(computer, cache)
    assert cache.read_bytes() == b"old"
    monkeypatch.setattr(vad, "SILERO_VAD_SHA256", digest)
    assert vad.ensure_vad_model(computer, cache).read_bytes() == raw
    monkeypatch.setattr(Speech, "vad_model_bytes", lambda _self: pytest.fail("downloaded twice"))
    assert vad.ensure_vad_model(computer, cache) == cache


def test_voice_gateway_speaks_only_valid_requests(
    computer: TokenSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Speech, "can_speak", lambda _self: True)
    calls: list[str] = []

    def say(_self: Speech, _root: Path, _session: str, text: str) -> bytes:
        calls.append(text)
        return b"wave"

    monkeypatch.setattr(Speech, "say", say)
    for invalid in ([], {}, {"text": " "}):
        assert computer.request("POST", "/gateway/v1/speech", json_body=invalid).status_code == 400
    assert tts.synthesize_wav(computer, " ") == b""
    assert tts.synthesize_wav(computer, " hello ") == b"wave"
    assert calls == ["hello"]


def test_wake_match_then_cancel_then_dictate_on_same_connection(
    computer: TokenSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Detector:
        @staticmethod
        def heard(_frame: NDArray[np.int16]) -> bool:
            return True

        @staticmethod
        def take_detection() -> None:
            return None

    monkeypatch.setattr(Speech, "open_wake_detector", lambda _self: Detector())
    url = build_ws_url(computer.server, "/gateway/v1/wake-listen")
    with GatewayWebSocket(url, computer.current().access_token) as ws:
        events: list[dict[str, object]] = []

        def read() -> dict[str, object]:
            end = time.monotonic() + 5
            while not events:
                assert time.monotonic() < end
                events.extend(ws.receive())
            return events.pop(0)

        for action in ("cancel", "stop"):
            assert read()["mode"] == "wake"
            ws.send_json({"type": "burst_start"})
            ws.send_bytes(LOUD.tobytes())
            assert read() == {"type": "wake", "phrase": "hey jarvis"}
            if action == "stop":
                ws.send_bytes(LOUD.tobytes() * 25)
            ws.send_json({"type": action})
            result = read()
            while result["type"] == "words":
                result = read()
            if action == "cancel":
                assert result == {"type": "cancelled"}
            else:
                assert result == {"type": "final", "text": "play some jazz", "clip": ""}
        assert read()["mode"] == "wake"
        ws.send_json({"type": "stop"})
    assert not list(tmp_path.rglob("*.wav"))


def test_push_to_talk_returns_the_final_words(
    computer: TokenSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = threading.Event()

    def mic(callback: Callable[[bytes], None]) -> contextlib.AbstractContextManager[None]:
        callback(LOUD.tobytes() * 25)
        recording.set()
        return contextlib.nullcontext()

    monkeypatch.setattr(ptt, "MicStream", mic)
    session = ptt.PushToTalkSession(computer)
    session.start()
    assert recording.wait(3)
    assert session.finish(timeout_s=5) == "play some jazz"
    assert not session.active


def test_final_transcript_and_close_in_one_read(monkeypatch: pytest.MonkeyPatch) -> None:
    peer = WSConnection(ConnectionType.SERVER)

    class Socket:
        closed = False

        def settimeout(self, _timeout: float) -> None:
            pass

        @staticmethod
        def sendall(raw: bytes) -> None:
            peer.receive_data(raw)

        @staticmethod
        def recv(_size: int) -> bytes:
            if list(peer.events()):
                return peer.send(AcceptConnection())
            return peer.send(TextMessage(data='{"type":"final","text":"hello"}')) + peer.send(
                CloseConnection(code=1000)
            )

        def close(self) -> None:
            self.closed = True

    sock = Socket()
    monkeypatch.setattr(socket, "create_connection", lambda *_args, **_kwargs: sock)
    with GatewayWebSocket("ws://localhost/listen", "") as conn:
        assert conn.receive() == [{"type": "final", "text": "hello"}]
        with pytest.raises(VoiceClientError, match="closed"):
            conn.receive()
    assert sock.closed


def test_wake_client_filters_silence_and_resumes_after_transcription(
    computer: TokenSession, speech: Speech, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    speech.live_words = lambda _samples: None
    states: list[str] = []
    final: list[str] = []
    errors: list[str] = []
    ready = threading.Event()
    frames: list[bytes] = []
    frames_at_end: list[int] = []

    def transcribed(_samples: object) -> str:
        frames_at_end.append(len(frames))
        return "play some jazz"

    speech.transcribe = transcribed
    model = tmp_path / "vad.onnx"
    model.write_bytes(b"fixture")
    monkeypatch.setattr(vad, "SILERO_VAD_SHA256", hashlib.sha256(model.read_bytes()).hexdigest())
    monkeypatch.setattr(Speech, "wake_available", lambda _self: True)

    class Detector:
        @staticmethod
        def heard(frame: NDArray[np.int16]) -> bool:
            frames.append(frame.tobytes())
            return True

        @staticmethod
        def take_detection() -> None:
            return None

    monkeypatch.setattr(Speech, "open_wake_detector", lambda _self: Detector())
    inference = Mock()
    inference.run.side_effect = lambda _, args: (
        np.array([float(args["input"][0, -1] > 0)]),
        args["state"],
    )
    monkeypatch.setattr("onnxruntime.InferenceSession", lambda *_args, **_kwargs: inference)
    feed: list[Callable[[bytes], None]] = []

    def microphone(callback: Callable[[bytes], None]) -> contextlib.AbstractContextManager[None]:
        feed.append(callback)
        callback(QUIET.tobytes() * 20 + LOUD.tobytes())
        return contextlib.nullcontext()

    monkeypatch.setattr(wake, "MicStream", microphone)

    def heard(phrase: str) -> None:
        assert phrase == "hey jarvis"
        feed[0](LOUD.tobytes() * 25 + QUIET.tobytes() * 18)

    def done(text: str) -> None:
        final.append(text)
        ready.set()

    client = wake.WakeClient(
        computer,
        wake.WakeCallbacks(
            on_wake=heard, on_final=done, on_state=states.append, on_error=errors.append
        ),
        vad_cache_path=model,
    )
    client.start()
    try:
        assert ready.wait(5), errors
        assert client.running
    finally:
        client.stop()
    assert not errors
    assert states[:3] == ["listening", "hearing", "listening"]
    assert states[-1] == "off"
    assert final == ["play some jazz"]
    # Counted as the request is transcribed: after it, a late frame is listened to again.
    assert frames_at_end == [1]
    assert inference.run.call_count == 52
    assert not client.running


def test_mic_and_speaker_use_pcm_and_release_the_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Mock()
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    frames: list[bytes] = []
    with pytest.raises(VoiceClientError, match="disabled"):
        mic.MicStream(frames.append).start()
    mic.play_wav(b"muted")
    fake.RawOutputStream.assert_not_called()
    # Only the in-memory driver above can receive audio.
    monkeypatch.setattr(mic, "_audio_muted", lambda: False)
    with mic.MicStream(frames.append):
        settings = fake.RawInputStream.call_args.kwargs
        assert settings["channels"] == 1
        assert settings["samplerate"] == RATE
        settings["callback"](LOUD.tobytes(), FRAME, None, None)
    assert frames == [LOUD.tobytes()]
    fake.RawInputStream.return_value.stop.assert_called_once()
    fake.RawInputStream.return_value.close.assert_called_once()
    with pytest.raises(VoiceClientError, match="Invalid WAV"):
        mic.play_wav(b"invalid")
    output = MagicMock()
    fake.RawOutputStream.return_value = output
    mic.play_wav(wav_bytes(LOUD, RATE))
    output.__enter__.return_value.write.assert_called_once_with(LOUD.tobytes())
    output.__exit__.assert_called_once()
    fake.RawOutputStream.assert_called_once_with(samplerate=RATE, channels=1, dtype="int16")
    fake.RawOutputStream.side_effect = OSError("gone")
    with pytest.raises(VoiceClientError, match="gone"):
        mic.play_wav(wav_bytes(LOUD, RATE))
    fake.RawInputStream.side_effect = OSError("no device")
    with pytest.raises(VoiceClientError, match="no device"):
        mic.MicStream(frames.append).start()


def test_unavailable_voice_endpoints_refuse_without_a_microphone(
    computer: TokenSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(VoiceClientError, match="not enabled"):
        wake.WakeClient(computer).start()
    with pytest.raises(VoiceClientError, match="401"):
        GatewayWebSocket(build_ws_url(computer.server, "gateway/v1/listen"), "bad")
    monkeypatch.setattr(Speech, "can_speak", lambda _self: True)
    for error, status in [(SpeechBusyError, 429), (SpeechError, 503)]:
        monkeypatch.setattr(Speech, "say", Mock(side_effect=error))
        assert (
            computer.request("POST", "/gateway/v1/speech", json_body={"text": "ok"}).status_code
            == status
        )
        with pytest.raises(VoiceClientError):
            tts.speak_text(computer, "test")


def test_vad_is_pinned_and_wake_weights_are_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    speech = Speech(Config(data_dir=tmp_path))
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
    with pytest.raises(SpeechError, match="no wake word"):
        speech.open_wake_detector()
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
    monkeypatch.setattr("jarvis_host.audio.wake.WakeWord", detector)
    with speech.wake_session(tmp_path) as active:
        assert active is detector.return_value
        detector.return_value.note_detections.assert_called_once()
        with pytest.raises(SpeechBusyError), speech.wake_session(tmp_path):
            pytest.fail("duplicate wake session")
    detector.side_effect = ValueError("invalid model")
    with pytest.raises(SpeechError):
        speech.open_wake_detector()


@pytest.mark.parametrize(
    ("engine", "extension", "factory"),
    [("pockettts", "npz", "PocketTTS"), ("bluetts", "json", "BlueTTS")],
)
def test_custom_voice_previews_use_cached_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str, extension: str, factory: str
) -> None:
    path = tmp_path / f"sample.{extension}"
    path.touch()
    audio = {engine: {"voices": {"sample": {"file": path}}}}
    speech = Speech(Config.model_validate({"data_dir": tmp_path, "audio": audio}))
    synth = Mock()
    synth.return_value.synthesize.return_value = LOUD
    monkeypatch.setattr(f"jarvis_host.{engine}.{factory}", synth)
    setting = f"{engine}:sample"
    with pytest.raises(SpeechError, match="previewed"):
        speech.preview_voice("kokoro:af_heart")
    wav = speech.preview_voice(setting)
    assert wav.startswith(b"RIFF")
    assert speech.preview_voice(setting) == wav
    synth.assert_called_once()
    assert synth.call_args.args[1] == path
    synth.return_value.synthesize.assert_called_once()
    synth.return_value.synthesize.return_value = QUIET[:0]
    with pytest.raises(SpeechError, match="preview failed"):
        Speech(speech.cfg).preview_voice(setting)


@pytest.mark.parametrize(
    "failure", [OSError("offline"), b"", b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n"]
)
def test_voice_handshake_releases_socket(
    failure: OSError | bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    sock = Mock()
    sock.recv.side_effect = [failure]
    monkeypatch.setattr(socket, "create_connection", Mock(return_value=sock))
    with pytest.raises(VoiceClientError):
        GatewayWebSocket("ws://localhost/listen?mode=voice", "test")
    sock.close.assert_called_once()


def test_voice_transport_failures_and_playback(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Mock()
    session.request.side_effect = GatewayError("offline")
    with pytest.raises(VoiceClientError, match="offline"):
        wake.fetch_wake_info(session)
    with pytest.raises(VoiceClientError, match="offline"):
        tts.synthesize_wav(session, "hi")
    session.request.side_effect = None
    session.request.return_value = httpx.Response(503, json={"error": "unavailable"})
    with pytest.raises(VoiceClientError):
        wake.fetch_wake_info(session)
    play = Mock()
    monkeypatch.setattr(tts, "play_wav", play)
    tts.speak_text(session, " ")
    play.assert_not_called()
    session.request.return_value = httpx.Response(200, content=b"audio")
    tts.speak_text(session, " hello ")
    play.assert_called_once_with(b"audio")
    assert session.request.call_args.kwargs["json_body"] == {"text": "hello", "format": "wav"}


@pytest.mark.parametrize("fault", ["read", "write", "eof", "close", "protocol"])
def test_ws_releases_tls_after_failure(fault: str, monkeypatch: pytest.MonkeyPatch) -> None:
    peer = WSConnection(ConnectionType.SERVER)
    tls = Mock()
    context = Mock()
    context.wrap_socket.return_value = tls
    monkeypatch.setattr(socket, "create_connection", Mock())
    monkeypatch.setattr("ssl.create_default_context", Mock(return_value=context))
    tls.sendall.side_effect = peer.receive_data

    def accept(_size: int) -> bytes:
        [req] = peer.events()
        assert isinstance(req, Request)
        return peer.send(AcceptConnection())

    tls.recv.side_effect = accept
    with GatewayWebSocket("wss://example.com/voice", "access") as conn:
        context.wrap_socket.assert_called_once()
        tls.recv.side_effect = [
            TimeoutError(),
            peer.send(Ping()) + peer.send(TextMessage(data="[]")),
        ]
        assert conn.receive() == []
        assert conn.receive() == []
        assert any(isinstance(event, Pong) for event in peer.events())
        if fault == "write":
            tls.sendall.side_effect = OSError("lost")
            with pytest.raises(VoiceClientError, match="lost"):
                conn.send_bytes(b"audio")
        else:
            data = {
                "read": OSError("lost"),
                "eof": b"",
                "close": peer.send(CloseConnection(code=1000)),
                "protocol": b"\xff\xff\xff\xff",
            }
            tls.recv.side_effect = [data[fault]]
            with pytest.raises(VoiceClientError):
                conn.receive()
        conn.send_json({"type": "stop"})
        conn.send_bytes(b"more")
    tls.close.assert_called_once()


def test_push_to_talk_partial_error_and_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Mock()
    session.current.return_value.server = "https://example.com"
    words: list[str] = []
    client = ptt.PushToTalkSession(session, on_words=words.append)
    sock = MagicMock()
    stream = sock.return_value.__enter__.return_value
    stream.receive.return_value = [
        {"type": "words", "text": "partial"},
        {"type": "error", "error": "denied"},
    ]
    monkeypatch.setattr(ptt, "GatewayWebSocket", sock)
    monkeypatch.setattr(ptt, "MicStream", MagicMock())
    received = threading.Event()
    stream.receive.side_effect = lambda **_: (received.set(), stream.receive.return_value)[1]
    client.start()
    assert received.wait(2)
    with pytest.raises(VoiceClientError, match="denied"):
        client.finish(timeout_s=2)
    assert words == ["partial"]
    connecting = threading.Event()

    def disconnect(*_args: object) -> None:
        connecting.set()
        raise VoiceClientError("disconnected")

    sock.side_effect = disconnect
    client.start()
    assert connecting.wait(2)
    with pytest.raises(VoiceClientError, match="disconnected"):
        client.finish(timeout_s=2)
    sock.side_effect = None
    waiting = threading.Event()

    def wait(*, timeout_s: float) -> list[object]:
        waiting.set()
        time.sleep(timeout_s)
        return []

    stream.receive.side_effect = wait
    client.start()
    try:
        assert waiting.wait(2)
        client.start()
    finally:
        client.cancel()
    assert not client.active
    assert sock.call_count == 3


def test_wake_event_lifecycle_and_connection_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = Mock()
    session.current.return_value.server = "https://example.com"
    session.request.return_value = httpx.Response(200, json={"available": True})
    sock = MagicMock()
    stream = sock.return_value.__enter__.return_value
    monkeypatch.setattr(wake, "ensure_vad_model", lambda *_: tmp_path)
    monkeypatch.setattr(wake, "SileroVad", Mock())
    monkeypatch.setattr(wake, "GatewayWebSocket", sock)
    monkeypatch.setattr(wake, "MicStream", MagicMock())
    states: list[str] = []
    errors: list[str] = []
    words: list[str] = []
    done = threading.Event()

    def state(value: str) -> None:
        states.append(value)
        if value == "off":
            done.set()

    callbacks = wake.WakeCallbacks(
        on_state=state,
        on_error=errors.append,
        on_words=words.append,
        on_wake=lambda _phrase: client.cancel_turn(),
    )
    client = wake.WakeClient(session, callbacks)
    stream.receive.side_effect = [
        [{"type": "wake"}, {"type": "words", "text": "part"}],
        [{"type": "cancelled"}, {"type": "error", "error": "busy"}],
        VoiceClientError("offline"),
    ]
    client.start()
    try:
        assert done.wait(2)
    finally:
        client.stop()
    assert words == ["part"]
    assert errors == ["busy", "offline"]
    stream.send_json.assert_any_call({"type": "cancel"})
    assert states[:4] == ["listening", "hearing", "listening", "listening"]


def test_wake_ready_in_handshake_needs_no_second_socket_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    peer = WSConnection(ConnectionType.SERVER)

    class Socket:
        def settimeout(self, _timeout: float) -> None:
            pass

        @staticmethod
        def sendall(raw: bytes) -> None:
            peer.receive_data(raw)

        @staticmethod
        def recv(_size: int) -> bytes:
            assert list(peer.events()), "waited for another packet despite buffered ready"
            return peer.send(AcceptConnection()) + peer.send(
                TextMessage(data='{"type":"ready","mode":"wake"}')
            )

        def close(self) -> None:
            pass

    monkeypatch.setattr(socket, "create_connection", lambda *_args, **_kwargs: Socket())
    with GatewayWebSocket("ws://localhost/wake-listen", "") as conn:
        assert conn.receive() == [{"type": "ready", "mode": "wake"}]


def test_cancel_while_preparing_voice_never_opens_microphone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = ptt.PushToTalkSession(Mock())
    entered = threading.Event()
    release = threading.Event()

    def prepare(_group: str) -> None:
        entered.set()
        assert release.wait(5)

    stream = MagicMock()
    monkeypatch.setattr(ptt, "prepare", prepare)
    monkeypatch.setattr(ptt, "MicStream", stream)
    client.start()
    assert entered.wait(2)
    client.cancel()
    release.set()
    client.finish(timeout_s=2)
    stream.assert_not_called()


def test_stop_during_wake_model_download_does_not_start_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session = Mock()
    session.request.return_value = httpx.Response(200, json={"available": True})
    client = wake.WakeClient(session)

    def stop(*_args: object) -> Path:
        client.stop()
        return tmp_path

    thread = Mock()
    monkeypatch.setattr(wake, "ensure_vad_model", stop)
    monkeypatch.setattr(wake.threading, "Thread", thread)
    client.start()
    thread.assert_not_called()
