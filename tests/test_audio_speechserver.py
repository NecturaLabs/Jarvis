"""Speech to text on another machine of the owner's, which alone hears when it is set."""

import http.server
import io
import re
import socket
import threading
import time
import wave
from types import SimpleNamespace
from typing import TYPE_CHECKING, override

import httpx
import numpy as np
import pytest

from jarvis import config, paths
from jarvis_host import audio as audio_module
from jarvis_host.audio import speechserver
from jarvis_host.audio.speechserver import (
    AGAIN_S,
    PASSING_READ_S,
    PASSING_REST_S,
    TAILSCALE_LINK,
    SpeechServer,
    SpeechServerError,
    speech_server,
)
from jarvis_host.audio.stt import StopRun, stoppable
from jarvis_host.audioerror import AudioProgramStoppedError
from jarvis_host.cli import common, doctor
from jarvis_host.cli.run import transcribers
from jarvis_host.media import watch
from jarvis_host.speechproc import remote
from jarvis_host.speechproc.engine import SpeechEngine

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from numpy.typing import NDArray

URL = "http://100.64.0.9:8178"
SOUND = (np.sin(np.arange(16_000) / 9) * 9_000).astype(np.int16)


class _Server:
    """An in-process whisper-server that answers with `reply` and keeps what it was sent."""

    def __init__(self, reply: httpx.Response | Exception) -> None:
        self.reply = reply
        self.sent: list[bytes] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/inference"
        self.sent.append(request.read())
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _client(
    reply: httpx.Response | Exception, clock: list[float] | None = None
) -> tuple[SpeechServer, _Server]:
    server = _Server(reply)
    now = clock or [0.0]
    client = SpeechServer(
        URL, transport=httpx.MockTransport(server), clock=lambda: now[0], pause=_no_pause
    )
    return client, server


def _no_pause(_seconds: float) -> None:
    """Send a second time at once."""


def test_the_words_come_back_on_one_line() -> None:
    client, _ = _client(httpx.Response(200, json={"text": " Play jazz,\n and dim the lights.\n"}))
    assert client.transcribe(SOUND, ["en"]) == "Play jazz, and dim the lights."


def test_noise_heard_as_a_full_stop_is_nothing_heard() -> None:
    client, _ = _client(httpx.Response(200, json={"text": " .\n"}))
    assert not client.transcribe(SOUND, ["en"])


def test_it_sends_the_whole_recording_the_language_and_the_hint() -> None:
    client, server = _client(httpx.Response(200, json={"text": "hi"}))
    client.transcribe(SOUND, ["he"], prompt="Jarvis. Glass Harbor.")
    body = server.sent[0]
    start = body.index(b"RIFF")
    with wave.open(io.BytesIO(body[start:])) as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getnframes()) == (16_000, 1, SOUND.size)
    assert b'name="language"\r\n\r\nhe\r\n' in body
    assert b"Jarvis. Glass Harbor." in body
    assert b"audio_ctx" not in body  # a shorter window makes Whisper repeat itself


def _loud(seconds: float) -> NDArray[np.int16]:
    return np.full(int(seconds * 16_000), 9_000, np.int16)


def _sent_samples(body: bytes) -> NDArray[np.int16]:
    with wave.open(io.BytesIO(body[body.index(b"RIFF") :])) as wav:
        return np.frombuffer(wav.readframes(wav.getnframes()), np.int16)


def test_a_long_recording_is_sent_in_parts_cut_at_quiet_moments() -> None:
    # whisper-server without timestamps cuts at every 30 s, in the middle of a word or not, and the
    # words around the cut are lost (2026-12-10: 14 % of the words of one-minute readings).
    sound = _loud(62)
    for quiet_s in (18.0, 43.0):
        sound[int(quiet_s * 16_000) : int((quiet_s + 0.2) * 16_000)] = 0
    client, server = _client(httpx.Response(200, json={"text": " words\n"}))

    assert client.transcribe(sound, ["en"]) == "words words words"

    sent = [_sent_samples(body) for body in server.sent]
    assert [round(part.size / 16_000) for part in sent] == [18, 25, 19]
    assert np.array_equal(np.concatenate(sent), sound)  # nothing left out, nothing sent twice


@pytest.mark.parametrize("seconds", [30.1, 59, 65, 127, 300])
def test_no_part_is_longer_than_whisper_hears_at_once(seconds: float) -> None:
    noise = np.random.default_rng(0).integers(-9_000, 9_000, int(seconds * 16_000), np.int16)
    client, server = _client(httpx.Response(200, json={"text": "words"}))

    client.transcribe(noise, ["en"])

    sizes = [_sent_samples(body).size for body in server.sent]
    assert sum(sizes) == noise.size
    assert min(sizes) >= 10 * 16_000
    assert max(sizes) <= 30 * 16_000


def test_every_part_carries_the_hint_and_its_own_language() -> None:
    def answer(text: str, spoken: str) -> httpx.Response:
        return httpx.Response(200, json={"text": text, "language_probabilities": {spoken: 0.9}})

    # The second part is taken for French, so it alone is heard again in the first language.
    answers = iter(
        [answer("one", "en"), answer("deux", "fr"), answer("two", "en"), answer("three", "he")]
    )
    sent: list[bytes] = []

    def serve(request: httpx.Request) -> httpx.Response:
        sent.append(request.read())
        return next(answers)

    client = SpeechServer(URL, transport=httpx.MockTransport(serve))

    assert client.transcribe(_loud(62), ["en", "he"], "Night Circuit.") == "one two three"
    assert len(sent) == 4
    assert all(b"Night Circuit." in body for body in sent)


def test_up_to_half_a_minute_is_sent_whole() -> None:
    client, server = _client(httpx.Response(200, json={"text": "words"}))
    client.transcribe(_loud(30), ["en"])
    assert len(server.sent) == 1


def test_a_part_of_a_long_recording_with_nothing_said_adds_no_words() -> None:
    # Whisper writes "Thank you." for a stretch of quiet.
    answers = iter([" Play jazz.", " Thank you.\n", " ."])
    client = SpeechServer(
        URL,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"text": next(answers)})),
    )
    assert client.transcribe(_loud(62), ["en"]) == "Play jazz."


def test_a_long_recording_is_given_up_when_one_part_gets_no_answer_twice() -> None:
    heard = httpx.Response(200, json={"text": "Play jazz."})
    answers = iter([heard, httpx.Response(500), httpx.Response(500)])
    client = SpeechServer(
        URL, transport=httpx.MockTransport(lambda _: next(answers)), pause=_no_pause
    )
    with pytest.raises(SpeechServerError):
        client.transcribe(_loud(62), ["en"])


def test_a_long_recording_stopped_between_parts_sends_no_more() -> None:
    stop = StopRun()
    sent: list[None] = []

    def serve(_request: httpx.Request) -> httpx.Response:
        sent.append(None)
        stop.stop()
        return httpx.Response(200, json={"text": "too late"})

    client = SpeechServer(URL, transport=httpx.MockTransport(serve))
    with stoppable(stop), pytest.raises(AudioProgramStoppedError):
        client.transcribe(_loud(62), ["en"])
    assert len(sent) == 1


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(500),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"error": "failed to read audio data"}),
        httpx.Response(200, json={"text": 4}),
        httpx.Response(302, headers={"location": "http://203.0.113.7/"}),
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
    ],
)
def test_an_answer_that_is_no_transcript_is_an_error(reply: httpx.Response | Exception) -> None:
    client, _ = _client(reply)
    with pytest.raises(SpeechServerError):
        client.transcribe(SOUND, ["en"])


def _answering(*replies: httpx.Response | Exception) -> tuple[SpeechServer, list[float]]:
    """Return a client of a server that answers with `replies` in turn, and its pauses."""
    left = list(replies)
    pauses: list[float] = []

    def serve(_request: httpx.Request) -> httpx.Response:
        reply = left.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    client = SpeechServer(URL, transport=httpx.MockTransport(serve), pause=pauses.append)
    return client, pauses


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("refused"),
        httpx.ConnectTimeout("no route"),
        httpx.ReadError("reset"),
        httpx.WriteError("broken pipe"),
        httpx.RemoteProtocolError("broke off"),
        httpx.Response(500),
        httpx.Response(503),
    ],
)
def test_a_recording_the_server_missed_is_sent_a_second_time(
    failure: httpx.Response | Exception,
) -> None:
    client, pauses = _answering(failure, httpx.Response(200, json={"text": "Play jazz."}))

    assert client.transcribe(SOUND, ["en"]) == "Play jazz."
    assert pauses == [AGAIN_S]


def test_a_recording_is_not_sent_a_third_time() -> None:
    client, server = _client(httpx.ConnectError("off"))
    with pytest.raises(SpeechServerError):
        client.transcribe(SOUND, ["en"])
    assert len(server.sent) == 2


@pytest.mark.parametrize(
    "reply",
    [
        httpx.ReadTimeout("slow"),
        httpx.WriteTimeout("slow"),
        httpx.Response(404),
        httpx.Response(200, text="not json"),
    ],
)
def test_what_a_second_try_would_not_mend_is_sent_once(reply: httpx.Response | Exception) -> None:
    client, server = _client(reply)
    with pytest.raises(SpeechServerError):
        client.transcribe(SOUND, ["en"])
    assert len(server.sent) == 1


def test_the_next_recording_is_sent_to_a_server_that_just_failed() -> None:
    client, server = _client(httpx.ConnectError("off"))
    with pytest.raises(SpeechServerError):
        client.transcribe(SOUND, ["en"])
    server.reply = httpx.Response(200, json={"text": "back"})
    assert client.transcribe(SOUND, ["en"]) == "back"


def test_small_calls_leave_a_server_that_failed_alone_for_a_while() -> None:
    clock = [100.0]
    client, server = _client(httpx.ConnectError("off"), clock)
    with pytest.raises(SpeechServerError):
        client.transcribe(SOUND, ["en"], passing=True)
    assert len(server.sent) == 1  # one try: another such call follows soon
    clock[0] += PASSING_REST_S - 1
    with pytest.raises(SpeechServerError):
        client.transcribe(SOUND, ["en"], passing=True)
    assert len(server.sent) == 1
    with pytest.raises(SpeechServerError):
        client.transcribe(SOUND, ["en"])
    assert len(server.sent) == 3  # a whole recording is sent whatever failed before it
    server.reply = httpx.Response(200, json={"text": "back"})
    clock[0] += PASSING_REST_S + 1
    assert client.transcribe(SOUND, ["en"], passing=True) == "back"


def test_a_recording_waits_for_a_busy_server_longer_than_a_small_call_does() -> None:
    waits: list[float] = []

    def serve(request: httpx.Request) -> httpx.Response:
        waits.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={"text": "hi"})

    client = SpeechServer(URL, transport=httpx.MockTransport(serve))
    client.transcribe(SOUND, ["en"])
    client.transcribe(SOUND, ["en"], passing=True)

    whole, passing = waits
    assert whole >= 20
    assert passing == pytest.approx(PASSING_READ_S + 0.1)


def test_a_stop_ends_the_wait_for_an_answer_at_once() -> None:
    stop = StopRun()
    answer = threading.Event()

    def hang(_request: httpx.Request) -> httpx.Response:
        stop.stop()
        answer.wait(5)
        return httpx.Response(200, json={"text": "too late"})

    client = SpeechServer(URL, transport=httpx.MockTransport(hang))
    began = time.monotonic()
    try:
        with stoppable(stop), pytest.raises(AudioProgramStoppedError):
            client.transcribe(SOUND, ["en"])
        assert time.monotonic() - began < 2
    finally:
        answer.set()


def test_the_end_of_the_service_ends_the_wait_for_an_answer_at_once() -> None:
    # systemd kills a service that has not ended 15 seconds after it was told to.
    asked, answer = threading.Event(), threading.Event()

    def hang(_request: httpx.Request) -> httpx.Response:
        asked.set()
        answer.wait(5)
        return httpx.Response(200, json={"text": "too late"})

    client = SpeechServer(URL, transport=httpx.MockTransport(hang))

    def end() -> None:
        asked.wait(5)
        client.stop()

    ending = threading.Thread(target=end)
    ending.start()
    began = time.monotonic()
    try:
        with pytest.raises(AudioProgramStoppedError):
            client.transcribe(SOUND, ["en"])
        assert time.monotonic() - began < 2
        with pytest.raises(AudioProgramStoppedError):  # nor is anything sent after it
            client.transcribe(SOUND, ["en"])
    finally:
        answer.set()
        ending.join(5)


def test_a_stop_before_the_second_try_sends_no_more() -> None:
    stop = StopRun()
    server = _Server(httpx.ConnectError("off"))
    client = SpeechServer(
        URL, transport=httpx.MockTransport(server), pause=lambda _seconds: stop.stop()
    )
    with stoppable(stop), pytest.raises(AudioProgramStoppedError):
        client.transcribe(SOUND, ["en"])
    assert len(server.sent) == 1


def _said(text: str, code: str) -> httpx.Response:
    return httpx.Response(200, json={"text": text, "language_probabilities": {code: 0.9}})


def test_speech_taken_for_another_language_is_heard_again_in_the_first() -> None:
    # Turkish letters pass for English ones, so only Whisper's own detection tells them apart.
    answers = iter([_said("Bunu sabah tekrar et", "tr"), _said("Remind me tomorrow", "en")])
    asked: list[bytes] = []

    def serve(request: httpx.Request) -> httpx.Response:
        asked.append(request.read())
        return next(answers)

    client = SpeechServer(URL, transport=httpx.MockTransport(serve))

    assert client.transcribe(SOUND, ["en", "he"]) == "Remind me tomorrow"
    heard = [re.search(rb'name="language"\r\n\r\n(\w+)', body) for body in asked]
    assert [found and found.group(1) for found in heard] == [b"auto", b"en"]


@pytest.mark.parametrize("languages", [["en", "he"], []])
def test_speech_in_a_language_asked_for_is_heard_once(languages: list[str]) -> None:
    client, server = _client(_said("שלום", "he"))

    assert client.transcribe(SOUND, languages) == "שלום"
    assert len(server.sent) == 1


class _Whisper(http.server.BaseHTTPRequestHandler):
    """A whisper-server on this PC, for the connection itself."""

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["content-length"]))
        body = b'{"text": "hello"}'
        self.send_response(200)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @override
    def log_request(self, code: object = "-", size: object = "-") -> None:
        """Say nothing."""


def test_a_proxy_in_the_environment_never_carries_the_sound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")  # nothing answers there
    with http.server.HTTPServer(("127.0.0.1", 0), _Whisper) as server:
        threading.Thread(target=server.handle_request, name="whisper", daemon=True).start()
        client = SpeechServer(f"http://127.0.0.1:{server.server_port}")

        assert client.transcribe(SOUND, ["en"]) == "hello"


@pytest.mark.parametrize(
    ("url", "options"), [(URL, [TAILSCALE_LINK]), ("http://127.0.0.1:8178", None)]
)
def test_a_tailscale_address_is_reached_through_tailscale_only(
    monkeypatch: pytest.MonkeyPatch, url: str, options: object
) -> None:
    made: list[object] = []

    def transport(**about: object) -> httpx.MockTransport:
        made.append(about["socket_options"])
        return httpx.MockTransport(_Server(httpx.Response(200, json={"text": "hi"})))

    monkeypatch.setattr(httpx, "HTTPTransport", transport)

    assert SpeechServer(url).transcribe(SOUND, ["en"]) == "hi"
    assert made == [options]

    made.clear()
    assert SpeechServer(url).transcribe(_loud(62), ["en"]) == "hi hi hi"
    assert made == [options] * 3  # every part of a long recording goes the same way


# httpcore drops the refused connection without closing it: Python closes it, with this warning.
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
def test_without_tailscales_link_a_machine_that_answers_gets_no_sound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = (socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"nosuchlink0")
    monkeypatch.setattr(speechserver, "TAILSCALE_LINK", link)
    monkeypatch.setattr(speechserver, "loopback", lambda _host: False)
    with socket.create_server(("127.0.0.1", 0)) as other:
        client = SpeechServer(f"http://127.0.0.1:{other.getsockname()[1]}")

        with pytest.raises(SpeechServerError):
            client.transcribe(SOUND, ["en"])

        connection, _ = other.accept()
        with connection:
            assert connection.recv(1) == b""


@pytest.mark.parametrize("reply", ["slow", "endless"])
def test_a_server_that_goes_on_answering_is_given_up(reply: str) -> None:
    # httpx's read timeout starts again with every byte, so it never ends such an answer.
    now = [0.0]
    given = [0]

    def body() -> Iterator[bytes]:
        for _ in range(10_000):
            given[0] += 1
            now[0] += 1.0 if reply == "slow" else 0.0
            yield b" " * (1 if reply == "slow" else 100_000)

    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=body()))
    client = SpeechServer(URL, transport=transport, clock=lambda: now[0])

    with pytest.raises(SpeechServerError):
        client.transcribe(SOUND, ["en"])
    assert given[0] < 30


def test_a_stopped_request_is_not_heard_again_in_another_language() -> None:
    stop = StopRun()
    sent: list[None] = []

    def serve(_request: httpx.Request) -> httpx.Response:
        sent.append(None)
        stop.stop()
        return httpx.Response(200, json={"text": "deux", "language_probabilities": {"fr": 0.9}})

    client = SpeechServer(URL, transport=httpx.MockTransport(serve))
    with stoppable(stop), pytest.raises(AudioProgramStoppedError):
        client.transcribe(SOUND, ["en", "he"])
    assert len(sent) == 1


def test_a_stopped_request_gives_no_words() -> None:
    client, _ = _client(httpx.Response(200, json={"text": "too late"}))
    stop = StopRun()
    stop.stop()
    with stoppable(stop), pytest.raises(AudioProgramStoppedError):
        client.transcribe(SOUND, ["en"])


@pytest.mark.parametrize(
    "reply", [httpx.Response(200, json={"text": ""}), httpx.ConnectError("off")]
)
def test_the_wake_word_readies_the_server_with_one_try(
    reply: httpx.Response | Exception,
) -> None:
    client, server = _client(reply)

    client.wake().join(5)

    assert len(server.sent) == 1


def test_an_address_has_one_client_in_the_process_and_none_without_one() -> None:
    assert speech_server("") is None
    assert speech_server(URL) is speech_server(URL)


@pytest.mark.parametrize("url", ["", URL, "http://127.0.0.1:8178", "http://[::1]:8178"])
def test_a_speech_server_of_the_owners_is_accepted(url: str) -> None:
    assert config.AudioConfig(speech_server=url).speech_server == url


@pytest.mark.parametrize(
    "url",
    [
        "http://203.0.113.7:8178",  # a public address
        "http://speech.example.com:8178",  # a name: it may lead anywhere
        "http://localhost:8178",
        "https://100.64.0.9:8178",  # no authority signs a private address
        "http://192.168.1.5:8178",  # the owner's voice unencrypted on the local network
        "ftp://100.64.0.9:8178",
        "http://user:pw@100.64.0.9:8178",
        "http://100.64.0.9:8178/?a=1",
        "http://100.64.0.9:8178/other",
        "100.64.0.9:8178",
        "http://100.64.0.9:99999",
    ],
)
def test_any_other_address_is_refused(url: str) -> None:
    with pytest.raises(ValueError, match="speech_server"):
        config.AudioConfig(speech_server=url)


# What Jarvis does with one: the server alone hears; Voxtype on this PC only when none is set.

LOCAL = "heard here"
SAMPLES = np.zeros(1600, dtype=np.int16)


class _Asked:
    """Stands in for the server: what it is asked, and the words (or the failure) it answers."""

    def __init__(self, *says: str | None) -> None:
        self.says = list(says)
        self.calls: list[tuple[str, str]] = []

    def transcribe(
        self,
        _samples: object,
        languages: Sequence[str] = (),
        prompt: str = "",
        *,
        passing: bool = False,
    ) -> str:
        assert not passing  # a whole recording is never a passing call
        self.calls.append((",".join(languages), prompt))
        text = self.says.pop(0)
        if text is None:
            msg = "the speech server is off"
            raise SpeechServerError(msg)
        return text


@pytest.fixture
def voxtype(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Voxtype's runs on this PC, which hear `LOCAL`, with no room on the graphics card."""
    runs: list[dict[str, object]] = []

    def transcribe(
        _samples: object, _engine: str, _model: str, hint: str = "", **options: object
    ) -> str:
        runs.append({"hint": hint, **options})
        return LOCAL

    monkeypatch.setattr(audio_module, "transcribe", transcribe)
    monkeypatch.setattr("jarvis_host.audio.cardroom.on_card", lambda *_: False)
    return runs


def _with_server(monkeypatch: pytest.MonkeyPatch, *says: str | None) -> _Asked:
    asked = _Asked(*says)
    monkeypatch.setattr("jarvis_host.audio.speechserver.speech_server", lambda _url: asked)
    return asked


def _audio(**changes: object) -> config.AudioConfig:
    return config.AudioConfig.model_validate({"speech_server": URL, **changes})


def test_a_request_is_heard_by_the_server_and_nothing_runs_here(
    monkeypatch: pytest.MonkeyPatch, voxtype: list[dict[str, object]]
) -> None:
    asked = _with_server(monkeypatch, "play jazz", "yes")
    request, answer = transcribers(config.Config(audio=_audio()), lambda: "Jarvis.")

    assert (request(SAMPLES), answer(SAMPLES)) == ("play jazz", "yes")
    assert asked.calls == [("en", "Jarvis."), ("en", "")]
    assert not voxtype


def test_only_words_heard_while_they_are_said_are_passing(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[bool] = []

    def transcribe(*_heard: object, passing: bool = False) -> str:
        asked.append(passing)
        return "play jazz"

    server = SimpleNamespace(transcribe=transcribe)
    monkeypatch.setattr("jarvis_host.audio.speechserver.speech_server", lambda _url: server)
    cfg = config.Config(audio=_audio())
    request, answer = transcribers(cfg, lambda: "")

    live = SpeechEngine(cfg).live(SAMPLES)
    assert live == request(SAMPLES) == answer(SAMPLES) == "play jazz"
    assert asked == [True, False, False]


def _voxtype_files() -> list[str]:
    return [path.name for path in paths.config_dir().glob("voxtype*.toml")]


def test_a_request_the_server_does_not_answer_is_not_heard_here(
    monkeypatch: pytest.MonkeyPatch, voxtype: list[dict[str, object]]
) -> None:
    _with_server(monkeypatch, None)
    request, _ = transcribers(config.Config(audio=_audio()), lambda: "Jarvis.")

    with pytest.raises(SpeechServerError):
        request(SAMPLES)
    assert not voxtype
    assert not _voxtype_files()


@pytest.mark.usefixtures("voxtype")
def test_without_a_server_voxtype_hears_on_settings_of_jarviss_own() -> None:
    request, _ = transcribers(config.Config(), lambda: "")

    assert request(SAMPLES) == LOCAL
    assert "voxtype.toml" in _voxtype_files()


def test_the_server_detects_among_several_languages_and_hears_another_again_in_the_first(
    monkeypatch: pytest.MonkeyPatch, voxtype: list[dict[str, object]]
) -> None:
    asked = _with_server(monkeypatch, "Talvez amanhã eu possa ir ao mercado.", "Maybe tomorrow.")
    audio = _audio(transcribe_languages=["en", "he"])
    _, answer = transcribers(config.Config(audio=audio), lambda: "")

    assert answer(SAMPLES) == "Maybe tomorrow."
    assert [language for language, _ in asked.calls] == ["en,he", "en"]
    assert not voxtype


def test_a_language_not_configured_is_not_taken_from_the_server_either(
    monkeypatch: pytest.MonkeyPatch, voxtype: list[dict[str, object]]
) -> None:
    _with_server(monkeypatch, "\u4f60\u597d")
    _, answer = transcribers(config.Config(audio=_audio()), lambda: "")

    assert not answer(SAMPLES)
    assert not voxtype


def test_the_hint_goes_to_the_server_whatever_engine_voxtype_is_set_to(
    monkeypatch: pytest.MonkeyPatch, voxtype: list[dict[str, object]]
) -> None:
    asked = _with_server(monkeypatch, "play jazz")
    audio = _audio(transcribe_engine="gguf", transcribe_model="/m/q.gguf")
    request, _ = transcribers(config.Config(audio=audio), lambda: "Jarvis.")

    assert request(SAMPLES) == "play jazz"
    assert asked.calls == [("en", "Jarvis.")]
    assert not voxtype


def test_a_videos_sound_is_heard_by_the_server_in_any_language(
    monkeypatch: pytest.MonkeyPatch, voxtype: list[dict[str, object]]
) -> None:
    asked = _with_server(monkeypatch, "bonjour", None)
    heard = watch.transcriber(_audio())

    assert heard(SAMPLES.tobytes(), 90.0) == "bonjour"
    with pytest.raises(SpeechServerError):
        heard(SAMPLES.tobytes(), 90.0)
    assert asked.calls == [("", "")] * 2
    assert not voxtype
    assert not _voxtype_files()


@pytest.mark.parametrize("room", [True, False])
def test_a_videos_sound_keeps_off_a_card_without_room(
    monkeypatch: pytest.MonkeyPatch, voxtype: list[dict[str, object]], room: bool
) -> None:
    # 2026-12-10: a video's pieces each loaded Whisper onto the card beside the local model, which
    # the kernel then moved off it: the model stood still for seconds.
    monkeypatch.setattr("jarvis_host.audio.cardroom.on_card", lambda *_: room)

    watch.transcriber(config.AudioConfig())(SAMPLES.tobytes(), 90.0)

    assert voxtype[0]["hide_card"] is not room
    assert voxtype[0]["timeout_s"] == pytest.approx(90.0)


def test_with_a_server_no_speech_model_here_is_counted_or_looked_for() -> None:
    audio = _audio(transcribe_model="/models/speech.bin", transcribe_pin=True)

    assert common.speech_model_file(audio) is None
    assert common.pinned_bytes(audio) == 0
    checks, _ = doctor.essential_checks(config.Config(audio=audio))
    assert not any("speech model" in what for _, what, _ in checks)
    alone, _ = doctor.essential_checks(
        config.Config(audio=config.AudioConfig(transcribe_model="/models/speech.bin"))
    )
    assert any("speech model" in what for _, what, _ in alone)


@pytest.mark.parametrize("answers", [True, False])
def test_the_doctor_says_whether_the_server_answers(
    monkeypatch: pytest.MonkeyPatch, answers: bool
) -> None:
    asked = _with_server(monkeypatch)
    monkeypatch.setattr(asked, "answers", lambda: answers, raising=False)

    ((ok, what, fix),), _ = doctor.speech_server_check(config.Config(audio=_audio()))

    assert ok is answers
    assert URL in what
    assert "docs/speech-server.md" in fix
    assert "Voxtype" not in fix


@pytest.mark.parametrize(
    ("server", "is_noted"),
    [(URL, True), ("http://127.0.0.1:8178", False), ("http://[::1]:8178", False)],
)
def test_a_server_of_another_computer_that_is_off_does_not_end_an_installation(
    monkeypatch: pytest.MonkeyPatch, server: str, is_noted: bool
) -> None:
    asked = _with_server(monkeypatch)
    monkeypatch.setattr(asked, "answers", lambda: False, raising=False)
    cfg = config.Config(audio=_audio(speech_server=server))

    checks, notes = doctor.speech_server_check(cfg, essential=True)

    assert (len(checks), len(notes)) == ((0, 1) if is_noted else (1, 0))
    if is_noted:
        assert "Jarvis hears no speech until that computer is on" in notes[0]
    assert doctor.speech_server_check(cfg)[1] == []


@pytest.mark.parametrize(
    ("reply", "answers"),
    [
        (httpx.Response(200, json={"status": "ok"}), True),
        (httpx.Response(404), False),  # another program at that address
        (httpx.Response(503), False),
        (httpx.ConnectError("off"), False),
    ],
)
def test_asking_whether_it_answers_sends_no_sound(
    reply: httpx.Response | Exception, answers: bool
) -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path, request.read()) == ("GET", "/health", b"")
        if isinstance(reply, Exception):
            raise reply
        return reply

    assert SpeechServer(URL, transport=httpx.MockTransport(serve)).answers() is answers


def test_an_update_is_not_failed_by_a_server_that_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`jarvisctl update` rolls back when an essential check fails, and no update mends a server."""
    asked = _with_server(monkeypatch)
    monkeypatch.setattr(asked, "answers", lambda: False, raising=False)

    checks, _ = doctor.essential_checks(config.Config(audio=_audio()))

    assert not any(URL in what for _, what, _ in checks)


@pytest.mark.parametrize(("wanted", "given"), [(True, 7), (False, 0)])
def test_noise_is_turned_down_before_transcribing_only_when_wanted(
    monkeypatch: pytest.MonkeyPatch, voxtype: list[dict[str, object]], wanted: bool, given: int
) -> None:
    sounds: list[NDArray[np.int16]] = []
    server = _with_server(monkeypatch, "hello")
    answer = server.transcribe
    monkeypatch.setattr(
        server,
        "transcribe",
        lambda sound, *asked, **how: sounds.append(sound) or answer(sound, *asked, **how),
    )
    monkeypatch.setattr(remote, "cleaner", lambda _client: lambda sound: sound + 7)

    request, _ = transcribers(config.Config(audio=_audio(clean_speech=wanted)), str)

    assert request(SAMPLES) == "hello"
    assert not voxtype
    np.testing.assert_array_equal(sounds[0], SAMPLES + given)
    assert not SAMPLES.any()  # the recording itself is left as it was
