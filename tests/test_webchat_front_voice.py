"""The terminal client's voice through the Rust program, beside the Python server's own."""

import contextlib
import hashlib
import json
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING, cast, override

import numpy as np
import pytest
from front_program import needs_program
from front_sides import get, post, serving
from gateway_client import Computer, WebSocket
from speech_paths import Models
from speech_sides import Pair, Voices, speaking
from test_webchat_front_gateway import sign_in
from waiting import wait_until
from wsproto.events import CloseConnection, Ping, Pong, TextMessage

from jarvis_host.audio.base import FRAME, RATE
from jarvis_host.audioerror import HearingError
from jarvis_host.speechproc.server import SpeechProcess
from jarvis_host.voice.parts import VadModel
from jarvis_host.webchat import listen
from jarvis_host.webchat.wake_listen import BURST_CAP_S

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from front_sides import Side
    from numpy.typing import NDArray

    from jarvis_host.audio.wake import WakeWord

pytestmark = needs_program
LISTEN = "/gateway/v1/listen"
WAKE_LISTEN = "/gateway/v1/wake-listen"
VOICE = "/gateway/v1/speech"
LOUD = np.full(FRAME, 9_000, np.int16).tobytes()
QUIET = bytes(FRAME * 2)
NAME = np.full(FRAME, 20_000, np.int16).tobytes()  # what the wake word's stand-in hears as one
SECOND = RATE // FRAME
MODEL = b"public" * 300_000
DIGEST = hashlib.sha256(MODEL).hexdigest()


class _Vad(VadModel):
    """Loud is speech."""

    @override
    def speech_probability(self, frame: NDArray[np.int16]) -> float:
        return float(np.abs(frame).max() > 1_000)

    @override
    def reset(self) -> None:
        pass


class _Detector:
    """Hears the wake word in every frame of `NAME`."""

    def __init__(self) -> None:
        self.frames = 0

    def heard(self, frame: NDArray[np.int16]) -> bool:
        self.frames += 1
        return bool(frame[0] == 20_000)

    @staticmethod
    def take_detection() -> None:
        return None


def voices(folder: Path) -> Voices:
    """Return stand-ins that hear the same words in every sound, and speak with one tone."""
    detector = _Detector()
    models = Models(
        lambda _s: "play some jazz",
        lambda _s: "play jazz",
        _Vad,
        lambda: cast("WakeWord", detector),
    )
    return Voices(models, lambda _voice, _text: (LOUD * 400, RATE), folder)


@contextlib.contextmanager
def signed_in(root: Path, given: Voices, *, rust: bool) -> Generator[Pair]:
    """Run a server that speaks and hears with `given`, with the computers of three accounts."""
    with speaking(root, given, rust=rust) as pair:
        for who in ("owner", "tester", "second"):
            sign_in(pair.side, who)
        yield pair


@pytest.fixture
def pairs(tmp_path: Path) -> Generator[tuple[Pair, Pair]]:
    with (
        signed_in(tmp_path / "python", voices(tmp_path / "data"), rust=False) as python,
        signed_in(tmp_path / "rust", voices(tmp_path / "data"), rust=True) as rust,
    ):
        yield python, rust
        assert not [head for head in rust.side.handed_on if head.startswith(b"GET /gateway/v1/")]


def computer(pair: Pair, who: str = "tester") -> Computer:
    return Computer(f"http://127.0.0.1:{pair.side.port}", pair.side.kept[f"{who} computer"])


type Act = dict[str, str] | bytes | str


def act_out(ws: WebSocket, act: Act) -> None:
    if isinstance(act, bytes):
        ws.send_bytes(act)
    elif isinstance(act, str):
        ws.send_text(act)
    else:
        ws.send_json(act)


def until_it_ends(ws: WebSocket) -> list[object]:
    """Return all that is still said, and how the server ends it.

    Not the words on the way: there are none when the end is there before the sound is heard.
    """
    told: list[object] = []
    while not isinstance(event := ws.next(), CloseConnection):
        assert isinstance(event, TextMessage), event
        if (said := json.loads(event.data))["type"] != "words":
            told.append(said)
    return [*told, (int(event.code), event.reason or "")]


STOP: Act = {"type": "stop"}
PING: Act = {"type": "ping"}
DICTATIONS: dict[str, tuple[str, list[Act]]] = {
    "a dictation": ("", [LOUD * 2 * SECOND, STOP]),
    "nothing": ("", [STOP]),
    "silence": ("", [QUIET * SECOND, STOP]),
    "half a sample": ("", [LOUD[:-1], LOUD, STOP]),
    "an empty message": ("", [b"", LOUD * 2 * SECOND, b"", STOP]),
    "a pause does not end it": ("", [LOUD * SECOND + QUIET * 2 * SECOND, LOUD * SECOND, STOP]),
    "it knows only a stop": ("", [PING, {"type": "cancel"}, "[]", "{bad", '{"type":1}', STOP]),
    "a request": ("?request=1", [LOUD * 2 * SECOND + QUIET * 2 * SECOND]),
    "a request of nothing": ("?request=1", [QUIET * 6 * SECOND]),
    "another query": ("?request=2", [LOUD * 2 * SECOND + QUIET * 2 * SECOND, STOP]),
}


def test_what_is_said_becomes_the_same_words(pairs: tuple[Pair, Pair], tmp_path: Path) -> None:
    for name, (query, acts) in DICTATIONS.items():
        told: list[list[object]] = []
        for pair in pairs:
            if name == "another query":  # which pass hears its end depends on when it comes
                pair.models.live_words = pair.models.transcribe
            with computer(pair).socket(LISTEN + query) as ws:
                assert ws.receive() == {"type": "ready"}
                for act in acts:
                    act_out(ws, act)
                told.append(until_it_ends(ws))
            settle_down(pair)
        assert told[1] == told[0], name
        assert told[1][-1] == (1000, ""), name
    assert not list(tmp_path.glob("*/profiles/*/state/jarvis/speech/pending/*"))


def test_words_come_while_they_are_said(pairs: tuple[Pair, Pair]) -> None:
    for pair in pairs:
        said = iter(("play", "play some"))
        pair.models.live_words = lambda _samples, said=said: next(said)
        with computer(pair).socket(LISTEN) as ws:
            assert ws.receive() == {"type": "ready"}
            for words in ("play", "play some"):
                ws.send_bytes(LOUD * SECOND)
                assert ws.receive() == {"type": "words", "text": words}
            ws.send_json(STOP)
            assert ws.receive() == {"type": "final", "text": "play some jazz", "clip": ""}


def settle_down(pair: Pair, who: str = "tester") -> None:
    """Wait until the account may dictate again."""

    def is_free() -> bool:
        with computer(pair, who).socket(LISTEN) as ws:
            if ws.status == 101:  # its own place is free once it has ended
                act_out(ws, STOP)
                until_it_ends(ws)
            return ws.status == 101

    assert wait_until(is_free)


def test_a_recording_nobody_can_make_out_is_told_the_same(pairs: tuple[Pair, Pair]) -> None:
    def fails(_samples: object) -> str:
        raise HearingError

    def breaks(_samples: object) -> str:
        raise OSError

    def works(_samples: object) -> str:
        return "play some jazz"

    for live, whole in ((fails, works), (works, fails), (works, breaks)):
        told: list[list[object]] = []
        for pair in pairs:
            pair.models.live_words, pair.models.transcribe = live, whole
            with computer(pair).socket(LISTEN) as ws:
                assert ws.receive() == {"type": "ready"}
                ws.send_bytes(LOUD * 2 * SECOND)
                if live is works:
                    ws.send_json(STOP)
                told.append(until_it_ends(ws))
            settle_down(pair)
        assert told[1] == told[0]
        assert cast("dict[str, str]", told[1][0])["type"] == "error"


NO_KIND = b"\x83\x80\x01\x02\x03\x04"
NO_UTF_8 = b"\x81\x81\x00\x00\x00\x00\xff"


def test_a_long_message_or_a_broken_one_ends_it(pairs: tuple[Pair, Pair]) -> None:
    for path in (LISTEN, WAKE_LISTEN):
        for sent in ("x" * 1025, "é" * 513, NO_KIND, NO_UTF_8):
            ends: list[object] = []
            for pair in pairs:
                with computer(pair).socket(path) as ws:
                    ws.receive()
                    if isinstance(sent, str):
                        ws.send_text(sent)
                    else:
                        ws.raw(sent)
                    ends.append(cast("CloseConnection", ws.next()).code)
            assert ends[1] == ends[0], (path, sent[:9])


def test_a_text_may_come_in_parts_and_pings_are_answered(pairs: tuple[Pair, Pair]) -> None:
    for pair in pairs:
        with computer(pair).socket(LISTEN) as ws:
            assert ws.receive() == {"type": "ready"}
            ws.send(Ping(payload=b"there?"))
            assert ws.next() == Pong(payload=b"there?")
            ws.send(TextMessage(data='{"type":', message_finished=False))
            ws.send(Ping(payload=b"still?"))
            ws.send(TextMessage(data='"stop"}'))
            assert ws.next() == Pong(payload=b"still?")
            assert ws.receive() == {"type": "final", "text": "", "clip": ""}


BEGIN: Act = {"type": "burst_start"}
END: Act = {"type": "burst_end"}
# What a client does while the wake word is listened for, and after which answers.
WAKES: dict[str, list[tuple[Act, int]]] = {
    "a request": [(BEGIN, 0), (LOUD + NAME, 1), (LOUD * 2 * SECOND, 0), (STOP, 0)],
    "cancelled": [(BEGIN, 0), (NAME, 1), (PING, 1), ({"type": "cancel"}, 1)],
    "sound after its name": [(BEGIN, 0), (NAME + LOUD * 2 * SECOND + b"\x01", 1), (STOP, 0)],
    "it ends by itself": [(BEGIN, 0), (NAME, 1), (LOUD * 2 * SECOND + QUIET * 2 * SECOND, 0)],
    "in small pieces": [
        (BEGIN, 0),
        *((bytes(100), 0) for _ in range(26)),
        (NAME * 2, 1),
        (STOP, 0),
    ],
}


OVER = {"final", "cancelled"}


def test_the_wake_word_and_the_request_after_it_are_heard_the_same(
    pairs: tuple[Pair, Pair],
) -> None:
    told: list[list[object]] = [[], []]
    for pair, all_of_it in zip(pairs, told, strict=True):
        with computer(pair).socket(WAKE_LISTEN) as ws:
            for acts in WAKES.values():
                all_of_it.append(ws.receive())
                for act, answers in acts:
                    act_out(ws, act)
                    all_of_it.extend(ws.receive() for _ in range(answers))
                while (said := cast("dict[str, str]", all_of_it[-1]))["type"] not in OVER:
                    if said["type"] == "words":
                        all_of_it.pop()
                    all_of_it.append(ws.receive())
            all_of_it.append(ws.receive())
            for act in (LOUD, END, PING):  # sound of no burst is not listened to
                act_out(ws, act)
            all_of_it.append(ws.receive())
            for act in (BEGIN, LOUD * 3, END, NAME, BEGIN, LOUD + b"\x01", PING, STOP):
                act_out(ws, act)
            all_of_it.extend(until_it_ends(ws))
    assert told[1] == told[0]
    assert told[1][-1] == (1000, "stopped")
    kinds = [cast("dict[str, str]", said)["type"] for said in told[1][:-1]]
    assert kinds.count("wake") == len(WAKES)
    assert kinds.count("final") == len(WAKES) - 1


def test_a_burst_without_an_end_is_not_listened_to(pairs: tuple[Pair, Pair]) -> None:
    for pair in pairs:
        with computer(pair).socket(WAKE_LISTEN) as ws:
            ws.receive()
            ws.send_json(BEGIN)
            for _ in range(BURST_CAP_S):
                ws.send_bytes(LOUD * SECOND + LOUD[: RATE * 2 - len(LOUD) * SECOND])
            ws.send_bytes(NAME * 2)
            ws.send_json(PING)
            assert ws.receive() == {"type": "pong"}
            ws.send_json(BEGIN)
            ws.send_bytes(NAME)
            assert ws.receive() == {"type": "wake", "phrase": "hey jarvis"}


def test_wake_listening_that_breaks_off_says_so(pairs: tuple[Pair, Pair]) -> None:
    class Gone:
        @staticmethod
        def heard(_frame: object) -> bool:
            raise HearingError

    for pair in pairs:
        pair.models.wake = lambda: cast("WakeWord", Gone())
        with computer(pair).socket(WAKE_LISTEN) as ws:
            ws.receive()
            ws.send_json(BEGIN)
            ws.send_bytes(LOUD)
            assert until_it_ends(ws) == [
                {"type": "error", "error": "Jarvis stopped listening for its wake word."},
                (1000, "stopped listening"),
            ]


def test_an_account_has_one_dictation_and_one_wake_word(pairs: tuple[Pair, Pair]) -> None:
    for pair in pairs:
        tester = computer(pair)
        with tester.socket(LISTEN) as first, tester.socket(WAKE_LISTEN) as wake:
            assert first.receive() == {"type": "ready"}
            assert wake.receive()["mode"] == "wake"
            for path in (LISTEN, WAKE_LISTEN):
                with tester.socket(path) as second:
                    assert second.status == 429
            with computer(pair, "owner").socket(LISTEN) as other:
                assert other.status == 101
            wake.send_json(BEGIN)
            wake.send_bytes(NAME)
            assert wake.receive()["type"] == "wake"
            assert wake.receive() == {"type": "error", "error": listen.BUSY[1]}
            assert wake.receive()["mode"] == "wake"
            wake.send_json(STOP)
            assert wake.closed().reason == "stopped"
            first.abort()
        settle_down(pair)


def test_the_next_dictation_may_begin_as_soon_as_one_is_told(pairs: tuple[Pair, Pair]) -> None:
    for _ in range(20):
        with computer(pairs[1]).socket(LISTEN) as ws:
            assert ws.status == 101
            ws.receive()
            ws.send_json(STOP)
            assert ws.receive()["type"] == "final"


def test_a_lost_client_lets_go_of_what_listened_to_it(pairs: tuple[Pair, Pair]) -> None:
    for pair in pairs:
        for path in (LISTEN, WAKE_LISTEN):
            ws = computer(pair).socket(path)
            ws.receive()
            ws.abort()

            def is_free(pair: Pair = pair, path: str = path) -> bool:
                with computer(pair).socket(path) as again:
                    return again.status == 101

            wait_until(is_free)


def test_who_loses_the_right_to_use_it_is_cut_off(pairs: tuple[Pair, Pair]) -> None:
    for pair in pairs:
        store, profile = pair.side.site.usage_store(), pair.side.kept["tester profile"]
        for path in (LISTEN, WAKE_LISTEN):
            with computer(pair).socket(path) as ws:
                ws.receive()
                store.pause(profile, paused=True, actor="x")
                assert ws.closed().reason == "signed out"
            store.pause(profile, paused=False, actor="x")
            settle_down(pair)


def _bearer(who: str) -> Callable[[Side], str]:
    return lambda side: f"Authorization: Bearer {side.kept.get(f'{who} computer', who)}\r\n"


def _alike(pairs: tuple[Pair, Pair], method: str, path: str, who: str, body: object = None) -> str:
    replies: list[str] = []
    for pair in pairs:
        extra = _bearer(who)(pair.side)
        if method == "GET":
            request = get(path, extra=extra)(pair.side)
        else:
            request = post(path, body, extra=extra)(pair.side)
        reply = pair.side.send(request).decode("latin-1")
        replies.append(re.sub(r"\r\nDate: [^\r]*", "", reply))
    assert replies[1] == replies[0], (path, who, body)
    return replies[1]


def test_what_a_computer_asks_of_voice_is_answered_the_same(
    pairs: tuple[Pair, Pair], tmp_path: Path
) -> None:
    asked: list[tuple[str, str, object]] = [
        ("GET", "/gateway/v1/wake", None),
        ("GET", "/gateway/v1/wake?a=1", None),
        ("GET", "/gateway/v1/vad/model", None),
        *(
            ("POST", VOICE, body)
            for body in (
                {"text": " Hello \x1c there. "},
                {"text": "Hello.", "format": "ogg"},
                {"text": "Hello.", "format": ["opus"]},
                {"text": "x" * 4000},
                {"text": "x" * 4001},
                {"text": " \x1f "},
                {"text": None},
                {"text": 5},
                {},
            )
        ),
    ]
    statuses: list[str] = []
    for who in ("nobody", "second", "tester"):
        statuses += [_alike(pairs, *one[:2], who, one[2]).split()[1] for one in asked]
    refused = [head for head in pairs[1].side.handed_on if VOICE.encode() in head]
    assert len(refused) == 2 * 9  # without a sign-in or the terms their bodies are not read here
    assert statuses[-len(asked) :] == ["200", "200", "404", *["200"] * 4, *["400"] * 5]
    assert pairs[1].spoken == pairs[0].spoken

    wake = tmp_path / "data" / "wake"
    wake.mkdir(parents=True)
    (wake / "hey_there_v2.onnx").write_bytes(b"private")
    assert '["hey there v2"]' in _alike(pairs, "GET", "/gateway/v1/wake", "tester")
    model = tmp_path / "data" / "vad" / "silero_vad.onnx"
    model.parent.mkdir()
    model.write_bytes(b"not the one of its release")
    assert " 404 " in _alike(pairs, "GET", "/gateway/v1/vad/model", "tester")

    def says_nothing(_voice: str, _text: str) -> tuple[bytes, int]:
        return b"", RATE

    def fails(_voice: str, _text: str) -> tuple[bytes, int]:
        raise FileNotFoundError

    hello = {"text": "Hello."}
    for speaks in (says_nothing, fails):
        for pair in pairs:
            pair.voices.speak = speaks
        assert " 503 " in _alike(pairs, "POST", VOICE, "tester", hello)
    for pair in pairs:
        pair.process.close()
    assert " 503 " in _alike(pairs, "POST", VOICE, "tester", hello)
    (tmp_path / "data" / "voices" / "kokoro").rmdir()
    assert " 404 " in _alike(pairs, "POST", VOICE, "tester", hello)
    assert " 404 " in _alike(pairs, "POST", VOICE, "tester", {})
    assert len(pairs[1].side.handed_on) == len(refused)
    large = {"text": "\u00e9" * 3000}  # escaped, it is more than such a request may be
    assert " 404 " in _alike(pairs, "POST", VOICE, "tester", large)


@pytest.mark.skipif(not Path("/usr/bin/ffmpeg").exists(), reason="ffmpeg makes the Opus")
def test_a_voice_comes_as_opus_to_who_plays_that(pairs: tuple[Pair, Pair]) -> None:
    side = pairs[1].side
    request = post(VOICE, {"text": "Hello.", "format": "opus"}, extra=_bearer("tester")(side))
    head, _, body = side.send(request(side)).partition(b"\r\n\r\n")
    assert b"Content-Type: audio/ogg; codecs=opus" in head
    assert b'filename="reply.ogg"' in head
    assert body.startswith(b"OggS")
    assert f"Content-Length: {len(body)}".encode() in head


def test_without_speech_a_computer_is_told_the_same(tmp_path: Path) -> None:
    with (
        serving(tmp_path / "python", rust=False) as python,
        serving(tmp_path / "rust", rust=True) as rust,
    ):
        given = voices(tmp_path / "data")
        nobody = SpeechProcess(tmp_path / "speech.sock", given.engine)  # it is not started
        pairs = [Pair(side, given, nobody) for side in (python, rust)]
        for side in (python, rust):
            sign_in(side, "tester")
        both = pairs[0], pairs[1]
        for path in ("/gateway/v1/wake", "/gateway/v1/vad/model"):
            assert " 404 " in _alike(both, "GET", path, "tester")
        for body in ({"text": "Hello."}, {"text": 5}, {}):
            assert " 404 " in _alike(both, "POST", VOICE, "tester", body)
        for path in (LISTEN, WAKE_LISTEN):
            for pair in both:
                with computer(pair).socket(path) as ws:
                    assert ws.status == 404


def test_a_voice_that_is_busy_is_told_the_same(pairs: tuple[Pair, Pair]) -> None:
    goes_on = threading.Event()

    def waits(_voice: str, _text: str) -> tuple[bytes, int]:
        assert goes_on.wait(20)
        return LOUD, RATE

    first: list[str] = []
    asking = []
    for pair in pairs:
        pair.voices.speak = waits
        request = post(VOICE, {"text": "Hello."}, extra=_bearer("tester")(pair.side))(pair.side)
        asks = threading.Thread(
            target=lambda pair=pair, request=request: first.append(
                pair.side.send(request).decode("latin-1")
            )
        )
        asks.start()
        asking.append(asks)
        assert wait_until(lambda pair=pair: bool(pair.spoken))
    assert " 429 " in _alike(pairs, "POST", VOICE, "tester", {"text": "Hello."})
    goes_on.set()
    for asks in asking:
        asks.join(10)
    assert [" 200 " in reply for reply in first] == [True, True]
