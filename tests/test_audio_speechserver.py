"""Speech to text on another machine of the owner's, and when Voxtype hears instead."""

import http.server
import io
import re
import socket
import threading
import wave
from typing import TYPE_CHECKING, override

import httpx
import numpy as np
import pytest

from jarvis import config
from jarvis_host import audio as audio_module
from jarvis_host.audio import speechserver
from jarvis_host.audio.speechserver import (
    REST_S,
    TAILSCALE_LINK,
    SpeechServer,
    SpeechServerError,
    speech_server,
)
from jarvis_host.audio.stt import StopRun, stoppable
from jarvis_host.audioerror import AudioProgramStoppedError
from jarvis_host.cli import doctor
from jarvis_host.cli.run import transcribers
from jarvis_host.media import watch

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
    return SpeechServer(URL, transport=httpx.MockTransport(server), clock=lambda: now[0]), server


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


def test_a_long_recording_is_heard_here_when_one_part_gets_no_answer() -> None:
    answers = iter([httpx.Response(200, json={"text": "Play jazz."}), httpx.Response(500)])
    client = SpeechServer(URL, transport=httpx.MockTransport(lambda _: next(answers)))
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


def test_a_server_that_failed_is_left_alone_for_a_while() -> None:
    clock = [100.0]
    client, server = _client(httpx.ConnectError("off"), clock)
    with pytest.raises(SpeechServerError):
        client.transcribe(SOUND, ["en"])
    clock[0] += REST_S - 1
    with pytest.raises(SpeechServerError):
        client.transcribe(SOUND, ["en"])
    assert len(server.sent) == 1  # the second request went straight to the fallback
    server.reply = httpx.Response(200, json={"text": "back"})
    clock[0] += 2
    assert client.transcribe(SOUND, ["en"]) == "back"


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
    assert given[0] < 20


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
    ("reply", "read"), [(httpx.Response(200, json={"text": ""}), 0), (httpx.ConnectError("off"), 1)]
)
def test_the_wake_word_readies_the_server_or_the_model_here_when_it_is_off(
    reply: httpx.Response | Exception, read: int
) -> None:
    client, server = _client(reply)
    here: list[None] = []

    client.wake(lambda: here.append(None)).join(5)

    assert len(server.sent) == 1
    assert len(here) == read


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


# What Jarvis does with one: the server first, Voxtype on this PC when it gives no transcript.

LOCAL = "heard here"
SAMPLES = np.zeros(1600, dtype=np.int16)


class _Asked:
    """Stands in for the server: what it is asked, and the words (or the failure) it answers."""

    def __init__(self, *says: str | None) -> None:
        self.says = list(says)
        self.calls: list[tuple[str, str]] = []

    def transcribe(self, _samples: object, languages: Sequence[str] = (), prompt: str = "") -> str:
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


def test_a_request_the_server_does_not_answer_is_heard_here(
    monkeypatch: pytest.MonkeyPatch, voxtype: list[dict[str, object]]
) -> None:
    _with_server(monkeypatch, None)
    request, _ = transcribers(config.Config(audio=_audio()), lambda: "Jarvis.")

    assert request(SAMPLES) == LOCAL
    assert [(run["hint"], run["hide_card"]) for run in voxtype] == [("Jarvis.", True)]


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


def test_the_hint_goes_to_the_server_and_not_to_an_engine_here_that_cannot_use_it(
    monkeypatch: pytest.MonkeyPatch, voxtype: list[dict[str, object]]
) -> None:
    asked = _with_server(monkeypatch, None)
    audio = _audio(transcribe_engine="gguf", transcribe_model="/m/q.gguf")
    request, _ = transcribers(config.Config(audio=audio), lambda: "Jarvis.")

    assert request(SAMPLES) == LOCAL
    assert asked.calls == [("en", "Jarvis.")]
    assert not voxtype[0]["hint"]


def test_a_videos_sound_is_heard_by_the_server_in_any_language(
    monkeypatch: pytest.MonkeyPatch, voxtype: list[dict[str, object]]
) -> None:
    asked = _with_server(monkeypatch, "bonjour", None)
    heard = watch.transcriber(_audio())

    assert heard(SAMPLES.tobytes(), 90.0) == "bonjour"
    assert not voxtype
    assert heard(SAMPLES.tobytes(), 90.0) == LOCAL
    assert asked.calls == [("", "")] * 2
    assert voxtype[0]["timeout_s"] == pytest.approx(90.0)


@pytest.mark.parametrize("room", [True, False])
def test_a_videos_sound_keeps_off_a_card_without_room(
    monkeypatch: pytest.MonkeyPatch, voxtype: list[dict[str, object]], room: bool
) -> None:
    # 2026-12-10: a video's pieces each loaded Whisper onto the card beside the local model, which
    # the kernel then moved off it: the model stood still for seconds.
    monkeypatch.setattr("jarvis_host.audio.cardroom.on_card", lambda *_: room)

    watch.transcriber(config.AudioConfig())(SAMPLES.tobytes(), 90.0)

    assert voxtype[0]["hide_card"] is not room


@pytest.mark.parametrize("answers", [True, False])
def test_the_doctor_says_whether_the_server_answers(
    monkeypatch: pytest.MonkeyPatch, answers: bool
) -> None:
    asked = _with_server(monkeypatch)
    monkeypatch.setattr(asked, "answers", lambda: answers, raising=False)

    ((ok, what, fix),) = doctor.speech_server_check(config.Config(audio=_audio()))

    assert ok is answers
    assert URL in what
    assert "docs/speech-server.md" in fix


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
    """`jarvisctl update` rolls back when an essential check fails; Voxtype still hears."""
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
        server, "transcribe", lambda sound, *asked: sounds.append(sound) or answer(sound, *asked)
    )
    monkeypatch.setattr("jarvis_host.audio.clean.for_hearing", lambda _dir: lambda sound: sound + 7)

    request, _ = transcribers(config.Config(audio=_audio(clean_speech=wanted)), str)

    assert request(SAMPLES) == "hello"
    assert not voxtype
    np.testing.assert_array_equal(sounds[0], SAMPLES + given)
    assert not SAMPLES.any()  # the recording itself is left as it was
