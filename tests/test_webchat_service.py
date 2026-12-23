"""The browser chat's line, transcripts, speech, terms of use and diagnostics."""

import base64
import contextlib
import hashlib
import io
import json
import os
import runpy
import socket
import sqlite3
import threading
import time
import wave
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, cast, override
from urllib.parse import parse_qs, urlsplit

import httpx
import numpy as np
import pytest
from speech_paths import PATHS, Models, SpeechMaker, making
from waiting import wait_until

from jarvis.config import AudioConfig, Config, ModelConfig, ToolsConfig
from jarvis.model import ModelStatus, StrataModel
from jarvis.pictures import Picture
from jarvis.transcript import SESSION_ID
from jarvis_host.audio.speechserver import SpeechServer
from jarvis_host.speechproc.bank import VoiceBank
from jarvis_host.web.searxng import Searxng
from jarvis_host.webchat import workspaces
from jarvis_host.webchat.auth import GoogleAuth
from jarvis_host.webchat.chat import (
    ChatBusyError,
    ChatService,
    ChatStoppedError,
)
from jarvis_host.webchat.images import (
    UPLOAD_WINDOW_S,
    UPLOADS_PER_WINDOW,
    ImageRateError,
    ImageUploadError,
    WebImages,
    uploads_folder,
)
from jarvis_host.webchat.memories import memory_store, notes_store
from jarvis_host.webchat.runs import state_folder, transcript_folder
from jarvis_host.webchat.server import Handler, Server, Site
from jarvis_host.webchat.services import ServiceMonitor
from jarvis_host.webchat.speech import Speech, read_wav, speech_folder, wav_bytes
from jarvis_host.webchat.store import Chats
from jarvis_host.webchat.terms import TERMS_VERSION

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from jarvis_host.webchat.runs import Run
    from jarvis_host.webchat.sandbox import Sandbox
    from jarvis_host.webchat.web_state import WebTurn


def _model(states: list[str] | None = None) -> StrataModel:
    """A fake Strata: its model list walks through `states`, and every reply says "Ready."."""
    left = list(states or ["loaded"])

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            state = left.pop(0) if len(left) > 1 else left[0]
            return httpx.Response(
                200, json={"data": [{"id": "fixture-model", "status": {"value": state}}]}
            )
        piece = {"choices": [{"delta": {"content": "Ready."}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    return StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )


def _records(folder: Path) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for file in folder.glob("*.jsonl")
        for line in file.read_text(encoding="utf-8").splitlines()
    ]


@pytest.fixture(params=PATHS)
def speech_maker(request: pytest.FixtureRequest) -> Iterator[SpeechMaker]:
    with making(request.param) as maker:
        yield maker


def _speech(cfg: Config | None = None) -> Speech:
    return Speech(
        cfg or Config(),
        engine=Models(lambda _samples: "play something calm").engine(cfg or Config()),
        speaker=lambda setting, text: wav_bytes(bytes(4800), 24_000) + f"{setting}|{text}".encode(),
    )


def _recording(seconds: float = 1.0, rate: int = 16_000) -> bytes:
    return wav_bytes(bytes(2 * int(seconds * rate)), rate)


# --- the line --------------------------------------------------------------------------------


def test_requests_wait_in_line_first_come_first_served() -> None:
    service = ChatService(_model(), slots=1)
    order: list[str] = []
    places: dict[str, list[int]] = {"b": [], "c": []}
    first = threading.Event()
    release = threading.Event()

    def run(name: str) -> None:
        def told(place: int) -> bool:
            places[name].append(place)
            return False

        with service.claim(name, name, threading.Event(), told):
            order.append(name)

    with service.claim("a", "a", threading.Event()):
        first.set()
        b = threading.Thread(target=run, args=("b",))
        b.start()
        while service.line("b")["place"] != 1:
            release.wait(0.01)
        c = threading.Thread(target=run, args=("c",))
        c.start()
        while service.line("c")["place"] != 2:
            release.wait(0.01)
        line = service.line("c")
        assert (line["running"], line["waiting"], line["mine_running"]) == (1, 2, False)
    b.join(5)
    c.join(5)
    assert order == ["b", "c"]
    assert 1 in places["b"]
    assert places["c"][0] == 2


def test_a_profile_has_one_request_at_a_time_and_a_stopped_one_leaves_the_line() -> None:
    service = ChatService(_model(), slots=1)
    waiting = threading.Event()
    outcome: list[str] = []

    def queued() -> None:
        try:
            with service.claim("b", "req-b", waiting):
                outcome.append("ran")
        except ChatStoppedError:
            outcome.append("stopped")

    with service.claim("a", "req-a", threading.Event()):
        with pytest.raises(ChatBusyError), service.claim("a", "again", threading.Event()):
            pytest.fail("The same profile got a second request in line.")
        thread = threading.Thread(target=queued)
        thread.start()
        while service.line("b")["place"] != 1:
            waiting.wait(0.01)
        service.stop("b", "someone-else's")
        assert not waiting.is_set()
        service.stop("b", "req-b")
        thread.join(5)
        assert outcome == ["stopped"]
        assert service.line("b")["waiting"] == 0


def test_a_request_waits_while_the_model_server_is_loading(tmp_path: Path) -> None:
    service = ChatService(_model(["loading", "loaded"]), model_poll_s=0.0)
    events: list[tuple[str, dict[str, object]]] = []
    chats = Chats(tmp_path / "local" / "chat.sqlite3")
    service.reply(chats, None, "Hello", lambda: False, lambda kind, **v: events.append((kind, v)))
    kinds = [kind for kind, _ in events]
    assert kinds.count("waiting") == 1
    assert kinds[-1] == "done"
    timings = events[-1][1]["timings"]
    assert isinstance(timings, dict)
    assert set(timings) == {"waited_s", "model_wait_s", "reply_s"}


# --- transcripts and speech ---------------------------------------------------------------------


def test_each_chat_keeps_one_transcript_in_its_profile(tmp_path: Path) -> None:
    service = ChatService(_model())
    root = tmp_path / "profiles" / "local"
    chats = Chats(root / "chat.sqlite3")
    started: list[str] = []

    def send(kind: str, **values: object) -> None:
        if kind == "started":
            started.append(str(values["id"]))

    service.reply(chats, None, "First question", lambda: False, send)
    key = started[0]
    service.reply(chats, key, "Second question", lambda: False, send)
    service.reply(chats, None, "Another chat", lambda: False, send)
    files = sorted(transcript_folder(root).glob("*.jsonl"))
    assert len(files) == 2
    session = chats.session(key)
    assert SESSION_ID.fullmatch(session)
    kept = [
        json.loads(line)
        for line in (transcript_folder(root) / f"{session}.jsonl").read_text().splitlines()
    ]
    asked = [r["words"] for r in kept if r["type"] == "user"]
    assert asked == ["First question", "Second question"]
    assert [r["content"] for r in kept if r.get("subtype") == "reply"] == ["Ready.", "Ready."]
    assert not (tmp_path / "profiles" / "other").exists()


def test_the_page_gets_when_each_request_was_sent_and_the_prompt_does_not(
    tmp_path: Path,
) -> None:
    chats = Chats(tmp_path / "profiles" / "local" / "chat.sqlite3")
    chats.add("a" * 32, "Old", "Before times were kept", "Hello", 1)
    started: list[str] = []

    def send(kind: str, **values: object) -> None:
        if kind == "started":
            started.append(str(values["id"]))

    before = time.time_ns() // 1_000_000
    ChatService(_model()).reply(chats, "a" * 32, "Now", lambda: False, send, waited=2.0)
    after = time.time_ns() // 1_000_000
    shown = chats.get(started[0], with_images=True)
    assert shown is not None
    old, old_reply, new, new_reply = shown[1]
    assert "sent" not in old_reply
    assert "timings" not in old_reply
    assert before <= new_reply["sent"] <= after
    assert set(new_reply["timings"]) == {"reply_s"}
    assert "sent" not in old
    assert before - 2000 <= new["sent"] <= after - 2000
    prompt = chats.get(started[0])
    assert prompt is not None
    assert all("sent" not in message for message in prompt[1])
    assert all("timings" not in message for message in prompt[1])


def test_a_chat_saved_before_sessions_gets_one_and_unknown_chats_none(tmp_path: Path) -> None:
    chats = Chats(tmp_path / "chat.sqlite3")
    chats.add("a" * 32, "Old", "Hi", "Hello", 1)
    session = chats.session("a" * 32)
    assert SESSION_ID.fullmatch(session)
    assert chats.session("a" * 32) == session
    assert not chats.session("b" * 32)


def test_recordings_must_be_short_16_khz_mono_wav() -> None:
    assert len(read_wav(_recording())) == 2 * 16_000
    for bad in (
        _recording(0.1),
        _recording(301),
        _recording(1, 8_000),
        _recording(1)[:-1],  # cut in the middle of its last sample
        wav_bytes(bytes(64_000), 16_000)[:44] + b"\0" * 10,
        b"RIFF not a wave",
    ):
        with pytest.raises(ValueError):  # ruff: ignore[pytest-raises-too-broad] - the one error a bad recording raises
            read_wav(bad)


def test_a_spoken_request_is_kept_with_its_chat_and_named_in_the_transcript(
    tmp_path: Path,
) -> None:
    speech = _speech()
    service = ChatService(_model(), speech=speech)
    root = tmp_path / "local"
    words, clip = speech.hear(root, _recording())
    assert words == "play something calm"
    assert (speech_folder(root) / "pending" / f"{clip}.wav").is_file()
    chats = Chats(root / "chat.sqlite3")
    service.reply(
        chats, None, "play something calm, please", lambda: False, lambda *_a, **_k: None, clip=clip
    )
    assert list((speech_folder(root) / "pending").iterdir()) == []
    (kept,) = speech_folder(root).glob("*/*-request.wav")
    assert SESSION_ID.fullmatch(kept.parent.name)
    (named,) = [r for r in _records(transcript_folder(root)) if r.get("subtype") == "speech"]
    assert named["kind"] == "request"
    assert named["heard"] == "play something calm"
    assert named["file"] == f"speech/{kept.parent.name}/{kept.name}"


def test_a_reply_is_spoken_once_in_the_profile_voice_and_kept(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    speech = Speech(
        Config(),
        speaker=lambda setting, text: calls.append((setting, text)) or _recording(),
    )
    root = tmp_path / "local"
    settings = root / "config" / "jarvis" / "config.toml"
    settings.parent.mkdir(parents=True)
    settings.write_text('[audio]\nvoice = "kokoro:bf_emma"\n')
    session = "20261205-120000-abcdef"
    first = speech.say(root, session, "The answer is four.")
    again = speech.say(root, session, "The answer is four.")
    assert first == again
    assert calls == [("kokoro:bf_emma", "The answer is four.")]
    assert len(list((speech_folder(root) / session).glob("reply-*.wav"))) == 1
    (named,) = [r for r in _records(transcript_folder(root)) if r.get("subtype") == "speech"]
    assert named["kind"] == "reply"


# --- the site: terms, speech routes and diagnostics -------------------------------------------


@pytest.fixture
def site(tmp_path: Path) -> Iterator[tuple[Server, str]]:
    server = Server(0, Site("", tmp_path, ChatService(_model(), speech=_speech())))
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    server.site = replace(server.site, origin=origin, loopback=origin)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, origin
    server.shutdown()
    server.server_close()


def _call(
    origin: str, method: str, path: str, body: bytes = b"", kind: str = "application/json"
) -> tuple[int, str, bytes]:
    headers = {"Origin": origin, "Content-Type": kind} if method == "POST" else {}
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        response = client.request(method, path, content=body or None, headers=headers)
    return response.status_code, response.headers.get("Content-Type", ""), response.content


def _consent(origin: str) -> None:
    body = json.dumps({"version": TERMS_VERSION}).encode()
    assert _call(origin, "POST", "/api/consent", body)[0] == 200


def test_nothing_is_served_until_the_current_terms_are_accepted(site: tuple[Server, str]) -> None:
    _, origin = site
    status, _, body = _call(origin, "GET", "/api/me")
    me = json.loads(body)
    assert (me["consented"], me["terms"]) == (False, TERMS_VERSION)
    for method, path in (("GET", "/api/chats"), ("GET", "/api/diagnostics")):
        status, _, body = _call(origin, method, path)
        assert (status, json.loads(body).get("terms")) == (403, True)
    status, _, _ = _call(origin, "POST", "/api/transcribe", _recording(), "audio/wav")
    assert status == 403
    old = json.dumps({"version": "2000-01-01"}).encode()
    assert _call(origin, "POST", "/api/consent", old)[0] == 409
    assert _call(origin, "GET", "/terms")[0] == 200
    _consent(origin)
    assert json.loads(_call(origin, "GET", "/api/me")[2])["consented"] is True
    assert _call(origin, "GET", "/api/chats")[0] == 200
    # The page asks this every 15 seconds without a sign-in too: settings follow from it.
    polled = json.loads(_call(origin, "GET", "/api/usage?status=1")[2])
    assert (polled["subject"], polled["preferences"]) == (me["subject"], {})
    assert polled["status"]


def test_speech_routes_take_only_recordings_and_saved_replies(site: tuple[Server, str]) -> None:
    server, origin = site
    _consent(origin)
    status, _, body = _call(origin, "POST", "/api/transcribe", _recording(), "audio/wav")
    assert status == 200
    assert json.loads(body)["text"] == "play something calm"
    assert _call(origin, "POST", "/api/transcribe", b"{}", "application/json")[0] == 400
    assert _call(origin, "POST", "/api/transcribe", _recording(0.1), "audio/wav")[0] == 400
    chats = Chats(server.site.root / "profiles" / "local" / "chat.sqlite3")
    chats.add("c" * 32, "Sum", "What is 2 + 2?", "Four.", 1)
    speak = json.dumps({"chat": "c" * 32, "turn": 0}).encode()
    status, kind, audio = _call(origin, "POST", "/api/speak", speak)
    assert (status, kind) == (200, "audio/wav")
    assert audio.endswith(b"|Four.")
    # The page asks for the pieces as they are ready, as the reply stream sends them.
    streamed = json.dumps({"chat": "c" * 32, "turn": 0, "stream": True}).encode()
    status, kind, body = _call(origin, "POST", "/api/speak", streamed)
    assert (status, kind) == (200, "application/x-ndjson; charset=utf-8")
    events = [json.loads(line) for line in body.splitlines()]
    assert [event["type"] for event in events] == ["audio", "done"]
    assert base64.b64decode(events[0]["data"]) == audio  # the kept recording, as one piece
    assert events[0]["whole"] is True
    chats.add("e" * 32, "Two", "Say two things.", "One thing. Another thing.", 2)
    fresh = json.dumps({"chat": "e" * 32, "turn": 0, "stream": True}).encode()
    events = [
        json.loads(line) for line in _call(origin, "POST", "/api/speak", fresh)[2].splitlines()
    ]
    assert [(event["type"], "whole" in event) for event in events] == [
        ("audio", False),
        ("audio", False),
        ("done", False),
    ]
    for wrong in (
        {"chat": "c" * 32, "turn": 1},
        {"chat": "d" * 32, "turn": 0},
        {"chat": "c" * 32, "turn": True},
    ):
        assert _call(origin, "POST", "/api/speak", json.dumps(wrong).encode())[0] == 404


def test_a_kept_reply_is_sent_as_opus_to_a_page_that_plays_it(
    site: tuple[Server, str], stub_program: Callable[..., Path]
) -> None:
    server, origin = site
    _consent(origin)
    stub_program("ffmpeg", script="printf 'OggS opus'")
    chats = Chats(server.site.root / "profiles" / "local" / "chat.sqlite3")
    chats.add("c" * 32, "Sum", "What is 2 + 2?", "Four.", 1)
    chats.add("e" * 32, "Two", "Say two things.", "One thing. Another thing.", 2)
    assert (
        _call(origin, "POST", "/api/speak", json.dumps({"chat": "c" * 32, "turn": 0}).encode())[0]
        == 200
    )  # now kept

    def played(chat: str, audio: object) -> list[dict[str, object]]:
        body = json.dumps({"chat": chat, "turn": 0, "stream": True, "audio": audio}).encode()
        status, _, raw = _call(origin, "POST", "/api/speak", body)
        assert status == 200
        return [event for event in map(json.loads, raw.splitlines()) if event["type"] == "audio"]

    (kept,) = played("c" * 32, "opus")
    assert (kept["mime"], kept["whole"]) == ("audio/ogg; codecs=opus", True)
    assert base64.b64decode(str(kept["data"])) == b"OggS opus"
    spoken = played("e" * 32, "opus")  # not kept: spoken piece by piece, each one as Opus
    assert [event["mime"] for event in spoken] == ["audio/ogg; codecs=opus"] * 2
    assert played("c" * 32, "wav")[0]["mime"] == "audio/wav"
    for wrong in ("mp3", 1, True, [], {}, ["opus"]):  # never a crash on a value that cannot hash
        body = json.dumps({"chat": "c" * 32, "turn": 0, "stream": True, "audio": wrong}).encode()
        assert _call(origin, "POST", "/api/speak", body)[0] == 400


def test_send_refuses_an_unknown_audio_format(site: tuple[Server, str]) -> None:
    _, origin = site
    _consent(origin)
    for wrong in ("mp3", 1, None, [], {}, ["opus"]):
        body = {"message": "Hi", "request": "a" * 32, "speak": True, "audio": wrong}
        assert _call(origin, "POST", "/api/send", json.dumps(body).encode())[0] == 400


def test_a_post_from_another_site_is_refused(site: tuple[Server, str]) -> None:
    _, origin = site
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        response = client.post(
            "/api/consent",
            json={"version": TERMS_VERSION},
            headers={"Origin": "https://elsewhere.example"},
        )
    assert response.status_code == 403
    assert _call(origin, "GET", "/api/chats")[0] == 403


def test_diagnostics_show_each_service_but_no_model_name_or_path(site: tuple[Server, str]) -> None:
    server, origin = site
    _consent(origin)
    status, _, body = _call(origin, "GET", "/api/diagnostics")
    assert status == 200
    report = json.loads(body)
    assert [(row["id"], row["state"]) for row in report["services"]] == [
        ("web", "available"),
        ("model", "available"),
        ("hearing", "available"),
        ("voice", "available"),
        ("wake", "unavailable"),
    ]
    assert set(report) == {"version", "services", "recorded", "hardware", "terms"}
    assert "fixture-model" not in body.decode()
    assert report["recorded"] == {"transcripts": True, "speech": True, "images": False}
    assert str(server.site.root) not in body.decode()


def test_a_reply_streams_its_place_in_line_while_another_profile_runs(
    site: tuple[Server, str],
) -> None:
    server, origin = site
    _consent(origin)
    service = server.site.chat
    body = json.dumps({"message": "Hello", "request": "e" * 32}).encode()
    lines: list[str] = []
    heard = threading.Event()

    def send() -> None:
        headers = {"Origin": origin, "Content-Type": "application/json"}
        with (
            httpx.Client(base_url=origin, timeout=10, trust_env=False) as client,
            client.stream("POST", "/api/send", content=body, headers=headers) as response,
        ):
            for line in response.iter_lines():
                lines.append(line)
                heard.set()

    with service.claim("someone-else", "x", threading.Event()):
        thread = threading.Thread(target=send)
        thread.start()
        # Held until the page has its first line: let go as soon as the server counts the
        # request in line, the run could start before the place was written (a flaky test).
        assert heard.wait(10)
    thread.join(10)
    events = [json.loads(line) for line in lines if line]
    assert events[0] == {"type": "queued", "seq": 1, "place": 1}
    assert events[-1]["type"] == "done"


def test_a_page_hosted_apart_may_call_the_backend_and_nothing_else_may(
    site: tuple[Server, str],
) -> None:
    server, origin = site
    page = "https://chat.example.com"
    server.site = replace(server.site, page=page)
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        preflight = client.options(
            "/api/send", headers={"Origin": page, "Access-Control-Request-Method": "POST"}
        )
        assert preflight.status_code == 204
        assert preflight.headers["Access-Control-Allow-Origin"] == page
        assert preflight.headers["Access-Control-Allow-Credentials"] == "true"
        other = client.options(
            "/api/send",
            headers={
                "Origin": "https://elsewhere.example",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert other.status_code == 403
        accepted = client.post(
            "/api/consent", json={"version": TERMS_VERSION}, headers={"Origin": page}
        )
        assert accepted.status_code == 200
        assert accepted.headers["Access-Control-Allow-Origin"] == page
        me = client.get("/api/me", headers={"Origin": "https://elsewhere.example"})
        assert "Access-Control-Allow-Origin" not in me.headers


def test_anyone_may_see_whether_jarvis_can_answer_but_nothing_more(
    site: tuple[Server, str],
) -> None:
    _, origin = site
    status, _, body = _call(origin, "GET", "/api/status")
    assert status == 200
    report = json.loads(body)
    assert report["online"] is True
    assert report["model"] == {"reachable": True, "state": "loaded"}
    assert set(report["line"]) == {"slots", "running", "waiting"}
    assert isinstance(report["ui_build"], str)
    assert len(report["ui_build"]) == 8
    assert "fixture-model" not in body.decode()


def test_the_static_site_names_the_wake_word_files_by_their_hash(tmp_path: Path) -> None:
    tool = runpy.run_path(str(Path(__file__).parents[1] / "tools" / "webchat_site.py"))
    tool["build"]("https://chat-api.example.com", tmp_path)
    script = next(tmp_path.glob("chat.*.js")).read_text()
    files = [file.name for file in tmp_path.glob("*wake*")]
    assert len(files) == 2
    assert all(f'"/{name}"' in script for name in files)


def test_the_static_site_points_at_its_backend(tmp_path: Path) -> None:
    import importlib.util  # ruff: ignore[import-outside-top-level] - the tool is a script
    import re  # ruff: ignore[import-outside-top-level] - local regex check

    spec = importlib.util.spec_from_file_location(
        "webchat_site", Path(__file__).parents[1] / "tools" / "webchat_site.py"
    )
    assert spec is not None
    assert spec.loader is not None
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    tool.build("https://chat-api.example.com", tmp_path)
    html = (tmp_path / "index.html").read_text()
    assert '<meta name="jarvis-api" content="https://chat-api.example.com">' in html
    assert '<link rel="preconnect" href="https://chat-api.example.com" crossorigin>' in html
    version_data = json.loads((tmp_path / "version.json").read_text())
    build_id = version_data["build"]
    assert re.fullmatch(r"[0-9a-f]{8}", build_id)
    assert f'<meta name="jarvis-build" content="{build_id}">' in html
    headers = (tmp_path / "_headers").read_text()
    assert "connect-src 'self' https://chat-api.example.com wss://chat-api.example.com;" in headers
    assert "; frame-src https://chat-api.example.com/api/artifact/preview;" in headers
    assert "script-src 'self' 'wasm-unsafe-eval';" in headers
    assert "https://lh3.googleusercontent.com" in headers
    assert "microphone=(self)" in headers
    assert "Cache-Control: no-cache" in headers
    assert "Cache-Control: public, max-age=31536000, immutable" in headers
    assert (tmp_path / "terms.html").is_file()
    terms_html = (tmp_path / "terms.html").read_text()
    for prefix, ext in (
        ("chat", "css"),
        ("chat", "js"),
        ("theme", "js"),
        ("recorder", "js"),
        ("mark", "svg"),
        ("google-signin", "png"),
        ("schibsted-grotesk-latin", "woff2"),
        ("schibsted-grotesk-latin-ext", "woff2"),
        ("young-serif-jarvis", "woff2"),
        ("ibm-plex-sans-latin", "woff2"),
        ("ibm-plex-sans-latin-ext", "woff2"),
        ("ibm-plex-sans-hebrew-400", "woff2"),
        ("ibm-plex-sans-hebrew-600", "woff2"),
        ("ibm-plex-mono-400-latin", "woff2"),
        ("ibm-plex-mono-500-latin", "woff2"),
    ):
        matches = list(tmp_path.glob(f"{prefix}.*.{ext}"))
        assert len(matches) == 1
        hashed_name = matches[0].name
        assert re.fullmatch(rf"{prefix}\.[0-9a-f]{{8}}\.{ext}", hashed_name)
        assert f"/{hashed_name}\n  Cache-Control: public, max-age=31536000, immutable" in headers
        if prefix not in {
            "recorder",
            "google-signin",
            "schibsted-grotesk-latin-ext",
            "ibm-plex-sans-latin-ext",
            "ibm-plex-sans-hebrew-400",
            "ibm-plex-sans-hebrew-600",
            "ibm-plex-mono-400-latin",
            "ibm-plex-mono-500-latin",
        }:
            assert f'"/{hashed_name}"' in html
        if (prefix in {"chat", "theme", "mark"} and ext != "js") or prefix in {
            "theme",
            "ibm-plex-sans-latin",
            "schibsted-grotesk-latin",
            "young-serif-jarvis",
        }:
            assert f'"/{hashed_name}"' in terms_html
    chat_css = next(tmp_path.glob("chat.*.css")).read_text()
    for font_prefix in (
        "schibsted-grotesk-latin",
        "schibsted-grotesk-latin-ext",
        "young-serif-jarvis",
        "ibm-plex-sans-latin",
        "ibm-plex-sans-latin-ext",
        "ibm-plex-sans-hebrew-400",
        "ibm-plex-sans-hebrew-600",
        "ibm-plex-mono-400-latin",
        "ibm-plex-mono-500-latin",
    ):
        font_name = next(tmp_path.glob(f"{font_prefix}.*.woff2")).name
        assert f"/{font_name}" in chat_css
    chat_js = next(tmp_path.glob("chat.*.js")).read_text()
    recorder_name = next(tmp_path.glob("recorder.*.js")).name
    mark_name = next(tmp_path.glob("mark.*.svg")).name
    google_name = next(tmp_path.glob("google-signin.*.png")).name
    assert f'"/{recorder_name}"' in chat_js
    assert f'"/{mark_name}"' in chat_js
    assert f'"/{google_name}"' in chat_js
    assert (tmp_path / "voice-demos" / "af_heart.mp3").is_file()
    assert (tmp_path / "voice-demos" / "bm_lewis.mp3").is_file()
    assert "/voice-demos/*\n  Cache-Control: public, max-age=86400" in headers


def _files_the_page_loads(css: str, js: str) -> set[str]:
    """Name every file the stylesheet and script fetch by themselves: fonts and script chunks."""
    import re  # ruff: ignore[import-outside-top-level] - local regex check

    fonts = re.findall(r"url\(/([^)]+)\)", css)
    chunks = re.findall(r"import\(\"\./([^\"]+)\"\)", js)
    return set(fonts) | set(chunks)


def test_backend_serves_every_file_the_page_loads() -> None:
    from jarvis_host.webchat import server  # ruff: ignore[import-outside-top-level]

    ui = server.ASSET_DIR
    named = _files_the_page_loads(
        (ui / "chat.css").read_text(encoding="utf-8"), (ui / "chat.js").read_text(encoding="utf-8")
    )
    assert "KaTeX_Main-Regular.woff2" in named
    assert "chat-katex.js" in named
    for name in named:
        assert (ui / name).is_file(), name
        mime = "font/woff2" if name.endswith(".woff2") else "text/javascript; charset=utf-8"
        assert server.ASSETS.get(f"/{name}") == (name, mime)


def test_static_site_ships_every_file_the_page_loads(tmp_path: Path) -> None:
    import importlib.util  # ruff: ignore[import-outside-top-level] - the tool is a script
    import re  # ruff: ignore[import-outside-top-level] - local regex check

    spec = importlib.util.spec_from_file_location(
        "webchat_site", Path(__file__).parents[1] / "tools" / "webchat_site.py"
    )
    assert spec is not None
    assert spec.loader is not None
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    tool.build("https://chat-api.example.com", tmp_path)
    headers = (tmp_path / "_headers").read_text()
    named = _files_the_page_loads(
        next(tmp_path.glob("chat.*.css")).read_text(encoding="utf-8"),
        next(tmp_path.glob("chat.*.js")).read_text(encoding="utf-8"),
    )
    assert any(name.startswith("KaTeX_Main-Regular.") for name in named)
    assert any(name.startswith("chat-katex.") for name in named)
    for name in named:
        assert re.search(r"\.[0-9a-f]{8}\.(?:woff2|js)$", name), name
        assert (tmp_path / name).is_file(), name
        assert f"/{name}\n  Cache-Control: public, max-age=31536000, immutable" in headers


def test_static_site_script_runs_stdlib_only(tmp_path: Path) -> None:
    """The static-site script runs on hosts like Netlify using plain stdlib python3."""
    import subprocess  # ruff: ignore[import-outside-top-level]
    import sys  # ruff: ignore[import-outside-top-level]

    out = tmp_path / "isolated"
    subprocess.run(
        [
            sys.executable,
            "-I",
            str(Path(__file__).parents[1] / "tools" / "webchat_site.py"),
            "--api",
            "https://chat-api.example.com",
            "--out",
            str(out),
        ],
        check=True,
    )
    assert (out / "index.html").is_file()
    assert (out / "voice-demos" / "af_heart.mp3").is_file()


def test_read_cookie_ignores_unrelated_cookies_and_rejects_duplicates() -> None:
    from jarvis_host.webchat.auth import read_cookie  # ruff: ignore[import-outside-top-level]

    token = "A" * 43
    header = f"cf_clearance=odd:val; __Host-jarvis-chat={token}"
    assert read_cookie(header, "__Host-jarvis-chat") == token
    dup = f"__Host-jarvis-chat={token}; __Host-jarvis-chat={'B' * 43}"
    assert not read_cookie(dup, "__Host-jarvis-chat")


@pytest.fixture
def discord_site(tmp_path: Path) -> Iterator[tuple[Server, str, dict[str, str]]]:
    from jarvis_host.webchat.auth import (  # ruff: ignore[import-outside-top-level]
        AuthStore,
        DiscordAuth,
        Identity,
    )
    from jarvis_host.webchat.profile import SpotifyLink  # ruff: ignore[import-outside-top-level]

    store = AuthStore(tmp_path / "access.sqlite3")
    alice = Identity("1111", "Alice", email="alice@example.com")
    bob = Identity("2222", "Bob", email="bob@example.com")
    store.allow_discord(alice.principal, permitted=True, owner=True)
    store.allow_discord(bob.principal, permitted=True)
    alice_tok = store.grant(alice)
    bob_tok = store.grant(bob)
    assert alice_tok is not None
    assert bob_tok is not None
    auth = DiscordAuth("2000", "fixture", "http://127.0.0.1/auth/callback", store)
    server = Server(
        0,
        Site(
            "",
            tmp_path,
            ChatService(_model(), speech=_speech()),
            auth=auth,
            spotify=SpotifyLink("fixture", store),
        ),
    )
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    server.site = replace(server.site, origin=origin, loopback=origin)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield (
        server,
        origin,
        {
            "alice_tok": alice_tok,
            "bob_tok": bob_tok,
            "alice_profile": alice.profile,
            "bob_profile": bob.profile,
        },
    )
    server.shutdown()
    server.server_close()


def test_rendered_image_bytes_are_only_served_to_a_consented_owner_of_the_chat(
    discord_site: tuple[Server, str, dict[str, str]],
) -> None:
    from jarvis_host.webchat.auth import SESSION_COOKIE  # ruff: ignore[import-outside-top-level]

    server, origin, ids = discord_site
    chats = Chats(server.site.root / "profiles" / ids["alice_profile"] / "chat.sqlite3")
    chat = "a" * 32
    data = _png_bytes()
    (image,) = chats.add(
        chat,
        "Fixture",
        "Show a picture",
        "Here it is.",
        1,
        images=[Picture("Caption", "image/png", data, 10, 10)],
    )
    path = f"/api/reply-image?id={image['id']}"
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        assert client.get(path).status_code == 401
        for token in (ids["bob_tok"], ids["alice_tok"]):
            client.cookies.set(SESSION_COOKIE, token)
            assert client.get(path).status_code == 403
            accepted = client.post(
                "/api/consent", json={"version": TERMS_VERSION}, headers={"Origin": origin}
            )
            assert accepted.status_code == 200
            if token == ids["bob_tok"]:
                assert client.get(path).status_code == 404
        answer = client.get(f"/api/chat?chat={chat}").json()["messages"][-1]
        assert answer["reply_images"] == [image]
        active = client.get(f"/api/me?init=1&chat={chat}").json()["active"]
        assert active["messages"][-1]["reply_images"] == [image]
        assert client.get("/api/reply-image", params={"id": "not-an-id"}).status_code == 404
        response = client.get(path)
        assert response.status_code == 200
        assert response.content == data
        assert response.headers["content-type"] == "image/png"
        assert response.headers["cache-control"] == "no-store"
        assert chats.delete(chat)
        assert client.get(path).status_code == 404


def test_reply_image_lookup_ignores_non_blob_storage(tmp_path: Path) -> None:
    chats = Chats(tmp_path / "chat.sqlite3")
    (image,) = chats.add(
        "a" * 32,
        "Fixture",
        "Show a picture",
        "Here it is.",
        1,
        images=[Picture("Caption", "image/png", _png_bytes(), 10, 10)],
    )
    with contextlib.closing(sqlite3.connect(chats.file)) as db, db:
        db.execute("UPDATE reply_image SET data = ? WHERE id = ?", (42, image["id"]))
    assert chats.reply_image(image["id"]) is None


def test_me_subjects_and_spotify_consent_are_isolated_per_identity(
    discord_site: tuple[Server, str, dict[str, str]],
) -> None:
    from jarvis_host.webchat.auth import SESSION_COOKIE  # ruff: ignore[import-outside-top-level]

    _, origin, ids = discord_site
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        assert client.get("/api/me").json()["subject"] is None
        me_alice = client.get(
            "/api/me", headers={"Cookie": f"{SESSION_COOKIE}={ids['alice_tok']}"}
        ).json()
        me_bob = client.get(
            "/api/me", headers={"Cookie": f"{SESSION_COOKIE}={ids['bob_tok']}"}
        ).json()
        assert me_alice["subject"]
        assert me_bob["subject"]
        assert me_alice["subject"] != me_bob["subject"]
        assert "1111" not in json.dumps(me_alice)
        assert ids["alice_profile"] not in json.dumps(me_alice)
        spotify = client.get(
            "/spotify/start", headers={"Cookie": f"{SESSION_COOKIE}={ids['alice_tok']}"}
        )
        assert spotify.status_code == 403
        assert spotify.json().get("terms") is True


def test_web_turn_uses_the_authenticated_audience_not_the_request_body(
    discord_site: tuple[Server, str, dict[str, str]],
) -> None:
    from jarvis_host.webchat.auth import SESSION_COOKIE  # ruff: ignore[import-outside-top-level]

    audiences: list[bool] = []

    class FakeSandbox:
        @staticmethod
        def reply(*_args: object, web_turn: WebTurn, **_kwargs: object) -> str:
            audiences.append(web_turn.web_owner)
            return "Ready."

    server, origin, ids = discord_site
    server.site = replace(
        server.site, chat=ChatService(_model(), sandbox=cast("Sandbox", FakeSandbox()))
    )
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        for name, claimed_owner in (("alice", False), ("bob", True)):
            headers = {"Origin": origin, "Cookie": f"{SESSION_COOKIE}={ids[f'{name}_tok']}"}
            consent = client.post("/api/consent", json={"version": TERMS_VERSION}, headers=headers)
            assert consent.status_code == 200
            response = client.post(
                "/api/send",
                json={"message": "Hello", "request": "a" * 32, "web_owner": claimed_owner},
                headers=headers,
            )
            assert response.status_code == 200
            assert json.loads(response.text.splitlines()[-1])["type"] == "done"
    assert audiences == [True, False]


@pytest.fixture
def google_site(
    discord_site: tuple[Server, str, dict[str, str]],
) -> tuple[Server, str, dict[str, str], dict[str, object]]:
    server, origin, discord = discord_site
    auth = server.site.auth
    assert auth is not None
    claims: dict[str, object] = {
        "iss": "https://accounts.google.com",
        "aud": "fixture.apps.googleusercontent.com",
        "exp": int(time.time()) + 600,
        "sub": "1111",
        "email": "tester@example.com",
        "email_verified": True,
        "hd": "example.com",
        "name": "Alice",
        "picture": "https://lh3.googleusercontent.com/a/fixture=s96-c",
    }

    def google_token(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://oauth2.googleapis.com/token"
        body = parse_qs(request.content.decode())
        assert body["redirect_uri"] == [origin + GoogleAuth.callback]
        assert body["client_id"] == [claims["aud"]]
        assert body["client_secret"] == ["fixture"]
        verifier = body["code_verifier"][0]
        assert claims["nonce"] == hashlib.sha256(f"nonce:{verifier}".encode()).hexdigest()
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        return httpx.Response(200, json={"id_token": f"header.{payload}.signature"})

    google = GoogleAuth(
        str(claims["aud"]),
        "fixture",
        origin + GoogleAuth.callback,
        auth.store,
        httpx.MockTransport(google_token),
    )
    server.site = replace(server.site, google=google, page="https://chat.example")
    return server, origin, discord, claims


def _google_params(location: str, claims: dict[str, object]) -> dict[str, str]:
    url = urlsplit(location)
    params = parse_qs(url.query)
    assert url.netloc == "accounts.google.com"
    assert params["scope"] == ["openid email profile"]
    assert params["code_challenge_method"] == ["S256"]
    claims["nonce"] = params["nonce"][0]
    return {"code": "fixture", "state": params["state"][0]}


def _google_sign_in(client: httpx.Client, claims: dict[str, object]) -> httpx.Response:
    start = client.get("/auth/google/start")
    return client.get(GoogleAuth.callback, params=_google_params(start.headers["location"], claims))


def test_a_browser_stays_signed_in_until_it_is_unused_for_fourteen_days(
    google_site: tuple[Server, str, dict[str, str], dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jarvis_host.webchat import auth as web_auth  # ruff: ignore[import-outside-top-level]

    server, origin, _, claims = google_site
    auth = server.site.auth
    assert auth is not None
    auth.store.allow("tester@example.com", permitted=True)
    issued_at = int(time.time())
    now = issued_at
    monkeypatch.setattr(web_auth, "_now", lambda: now)
    with httpx.Client(base_url=origin, trust_env=False) as client:
        signed_in = _google_sign_in(client, claims)
        assert signed_in.status_code == 303
        session = next(
            value
            for value in signed_in.headers.get_list("set-cookie")
            if value.startswith("jarvis-chat=")
        )
        # The server counts the days. The browser keeps the cookie for as long as browsers do.
        assert "; Max-Age=34560000;" in session
        fortnight = 1_209_600
        for _ in range(4):
            now += fortnight - 1
            assert client.get("/api/me").json()["name"] == "Alice"
        now += fortnight
        assert client.get("/api/me").json()["name"] is None


@pytest.mark.parametrize(
    ("agent", "days"),
    [("Version/19.0 Safari/605.1.15", [394, 395, 396, 397, 398]), ("Firefox/140.0", range(1, 399))],
    ids=["safari", "firefox"],
)
def test_a_cookie_a_browser_may_soon_drop_is_given_again(
    google_site: tuple[Server, str, dict[str, str], dict[str, object]],
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    days: Sequence[int],
) -> None:
    """Safari keeps one from a background request for a week only: not before the long one ends."""
    from jarvis_host.webchat import auth as web_auth  # ruff: ignore[import-outside-top-level]

    server, origin, _, claims = google_site
    assert server.site.auth is not None
    server.site.auth.store.allow("tester@example.com", permitted=True)
    day, now = 86_400, int(time.time())
    issued_at = now
    monkeypatch.setattr(web_auth, "_now", lambda: now)
    with httpx.Client(base_url=origin, trust_env=False, headers={"User-Agent": agent}) as client:
        _google_sign_in(client, claims)
        token = client.cookies["jarvis-chat"]
        given: list[int] = []
        while now < issued_at + 398 * day:
            now += day
            reply = client.get("/api/me")
            assert reply.json()["name"] == "Alice"
            if again := reply.headers.get("set-cookie"):
                assert again.startswith(f"jarvis-chat={token}; Path=/; Max-Age=34560000; HttpOnly")
                given.append((now - issued_at) // day)
        assert given == list(days)
        assert "set-cookie" not in client.get("/api/me").headers
        assert "set-cookie" not in httpx.get(f"{origin}/api/me", trust_env=False).headers


def test_google_sign_in_requires_approval_and_keeps_unrelated_profile_separate(
    google_site: tuple[Server, str, dict[str, str], dict[str, object]],
) -> None:
    server, origin, discord, claims = google_site
    auth = server.site.auth
    assert auth is not None
    with httpx.Client(base_url=origin, trust_env=False) as client:
        assert client.get("/api/me").json()["login"] == {"discord": True, "google": True}

        def google_params() -> dict[str, str]:
            start = client.get("/auth/google/start")
            assert start.status_code == 303
            return _google_params(start.headers["location"], claims)

        params = google_params()
        wrong = client.get(
            "/auth/callback",
            params=params,
            headers={"Cookie": f"{auth.flow_cookie}={params['state']}"},
        )
        assert wrong.headers["location"] == "https://chat.example/?access=retry"
        denied = client.get(GoogleAuth.callback, params=params)
        assert denied.headers["location"] == "https://chat.example/?access=denied"
        assert client.get("/api/chats").status_code == 401
        assert (
            client.get(GoogleAuth.callback, params=params)
            .headers["location"]
            .endswith("?access=retry")
        )

        auth.store.allow("Tester@example.com", permitted=True)
        signed_in = client.get(GoogleAuth.callback, params=google_params())
        assert signed_in.headers["location"] == "https://chat.example/"
        me_google = client.get("/api/me").json()
        me_discord = client.get(
            "/api/me", headers={"Cookie": f"jarvis-chat={discord['alice_tok']}"}
        ).json()
        assert me_google["name"] == "Alice"
        assert me_google["avatar"] == claims["picture"]
        assert me_google["subject"] != me_discord["subject"]
        assert me_google["owner"] is False
        assert me_discord["owner"] is True
        assert client.get("/api/chats").status_code == 403  # terms still apply

        auth.store.allow("tester@example.com", permitted=False)
        assert client.get("/api/chats").status_code == 401
        assert auth.store.session(discord["alice_tok"]) is not None


def test_google_and_discord_share_a_profile_after_linking_in_the_same_session(
    google_site: tuple[Server, str, dict[str, str], dict[str, object]],
) -> None:
    server, origin, discord, claims = google_site
    auth = server.site.auth
    assert auth is not None
    server.site.terms().accept(discord["alice_profile"], TERMS_VERSION)
    claims["email"] = "alice@example.com"
    with httpx.Client(base_url=origin, trust_env=False) as client:
        assert _google_sign_in(client, claims).headers["location"] == "https://chat.example/"
        before_link = client.get("/api/me").json()["subject"]
        old_google = client.cookies.get("jarvis-chat")

        client.cookies.delete("jarvis-chat")
        client.cookies.set("jarvis-chat", discord["alice_tok"])
        discord_subject = client.get("/api/me").json()["subject"]
        assert discord_subject != before_link
        headers = {"Origin": "https://chat.example"}
        start = client.post("/auth/link", headers=headers, json={"provider": "google"})
        params = _google_params(start.json()["url"], claims)
        wrong_session = client.get(
            GoogleAuth.callback,
            params=params,
            headers={
                "Cookie": f"jarvis-chat={discord['bob_tok']}; jarvis-google={params['state']}"
            },
        )
        assert wrong_session.headers["location"].endswith("?link=failed")

        start = client.post("/auth/link", headers=headers, json={"provider": "google"})
        params = _google_params(start.json()["url"], claims)
        linked = client.get(GoogleAuth.callback, params=params)
        assert linked.headers["location"].endswith("?link=connected")
        assert client.get("/api/me").json()["linked_signins"] == ["discord", "google"]
        assert old_google is not None
        assert auth.store.session(old_google) is None

        client.cookies.delete("jarvis-chat")
        assert _google_sign_in(client, claims).headers["location"] == "https://chat.example/"
        me = client.get("/api/me").json()
        assert me["subject"] == discord_subject
        assert me["owner"] is True
        assert client.get("/api/chats").status_code == 200

        auth.store.allow_discord("1111", permitted=False)
        assert client.get("/api/chats").status_code == 401
        assert auth.store.session(discord["alice_tok"]) is None
        assert auth.store.session(discord["bob_tok"]) is not None


@pytest.mark.parametrize("disable_discord", [True, False])
def test_link_with_a_different_email_requires_an_enabled_source_session(
    google_site: tuple[Server, str, dict[str, str], dict[str, object]], disable_discord: bool
) -> None:
    server, origin, discord, claims = google_site
    site = server.site
    site.terms().accept(discord["alice_profile"], TERMS_VERSION)
    with httpx.Client(base_url=origin, trust_env=False) as client:
        client.cookies.set("jarvis-chat", discord["alice_tok"])
        start = client.post(
            "/auth/link", headers={"Origin": site.page}, json={"provider": "google"}
        )
        params = _google_params(start.json()["url"], claims)
        if disable_discord:
            server.site = replace(site, auth=None)
        result = client.get(GoogleAuth.callback, params=params)
        assert result.headers["location"].endswith(
            "?access=retry" if disable_discord else "?link=connected"
        )
        server.site = site
        me = client.get("/api/me").json()
        assert me["linked_signins"] == (["discord"] if disable_discord else ["discord", "google"])
        if not disable_discord:
            client.cookies.delete("jarvis-chat")
            assert _google_sign_in(client, claims).headers["location"] == "https://chat.example/"
            assert client.get("/api/me").json()["subject"] == me["subject"]


def test_logout_cancels_only_its_own_session_request(
    discord_site: tuple[Server, str, dict[str, str]],
) -> None:
    import hashlib  # ruff: ignore[import-outside-top-level]

    from jarvis_host.webchat.auth import SESSION_COOKIE  # ruff: ignore[import-outside-top-level]

    server, origin, ids = discord_site
    service = server.site.chat
    stop_a, stop_b = threading.Event(), threading.Event()

    def queue_session(profile: str, tok: str, stop_ev: threading.Event, req: str) -> None:
        try:
            digest = hashlib.sha256(tok.encode()).hexdigest()
            with service.claim(profile, req, stop_ev, session=digest):
                pass
        except ChatStoppedError:
            pass

    with service.claim("other", "r0", threading.Event()):
        t_a = threading.Thread(
            target=queue_session, args=(ids["alice_profile"], ids["alice_tok"], stop_a, "ra")
        )
        t_b = threading.Thread(
            target=queue_session, args=(ids["bob_profile"], ids["bob_tok"], stop_b, "rb")
        )
        t_a.start()
        t_b.start()
        while (
            service.line(ids["alice_profile"])["place"] == 0
            or service.line(ids["bob_profile"])["place"] == 0
        ):
            threading.Event().wait(0.01)
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            logout = client.post(
                "/auth/logout",
                json={},
                headers={"Origin": origin, "Cookie": f"{SESSION_COOKIE}={ids['alice_tok']}"},
            )
            assert logout.status_code == 204
        assert stop_a.is_set()
        assert not stop_b.is_set()
        stop_b.set()
    t_a.join(5)
    t_b.join(5)


def test_me_init_bundles_status_chats_and_active_only_when_admitted(
    discord_site: tuple[Server, str, dict[str, str]],
) -> None:
    from jarvis_host.webchat.auth import SESSION_COOKIE  # ruff: ignore[import-outside-top-level]

    server, origin, ids = discord_site
    alice_cookie = {"Cookie": f"{SESSION_COOKIE}={ids['alice_tok']}"}
    bob_cookie = {"Cookie": f"{SESSION_COOKIE}={ids['bob_tok']}"}
    alice_chats = Chats(server.site.root / "profiles" / ids["alice_profile"] / "chat.sqlite3")
    bob_chats = Chats(server.site.root / "profiles" / ids["bob_profile"] / "chat.sqlite3")
    alice_id = "1" * 32
    bob_id = "2" * 32
    alice_chats.add(alice_id, "Alice chat", "hi", "hello alice", 1)
    bob_chats.add(bob_id, "Bob chat", "yo", "hello bob", 2)

    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        anon = client.get(f"/api/me?init=1&chat={alice_id}").json()
        assert anon["status"]["online"] is True
        assert "chats" not in anon
        assert "active" not in anon

        unconsented = client.get(f"/api/me?init=1&chat={alice_id}", headers=alice_cookie).json()
        assert unconsented["status"]["online"] is True
        assert unconsented["consented"] is False
        assert "chats" not in unconsented
        assert "active" not in unconsented

        consent = client.post(
            "/api/consent",
            json={"version": TERMS_VERSION},
            headers={"Origin": origin, **alice_cookie},
        )
        assert consent.status_code == 200

        admitted = client.get(f"/api/me?init=1&chat={alice_id}", headers=alice_cookie).json()
        assert admitted["status"]["online"] is True
        assert admitted["chats"] == [{"id": alice_id, "title": "Alice chat"}]
        assert admitted["active"]["id"] == alice_id
        assert len(admitted["active"]["messages"]) == 2

        cross = client.get(f"/api/me?init=1&chat={bob_id}", headers=alice_cookie).json()
        assert cross["active"] is None
        assert all(item["id"] != bob_id for item in cross["chats"])

        bob_init = client.get(f"/api/me?init=1&chat={alice_id}", headers=bob_cookie).json()
        assert bob_init.get("chats") is None


def test_sandbox_draft_relay_waits_for_checked_answer_and_turn_index(tmp_path: Path) -> None:
    class FakeSandbox:
        @staticmethod
        def reply(*_args: object, draft: Callable[[str], None], **_kwargs: object) -> str:
            draft("Hi")
            draft("Hi there")
            draft("Hi there!")
            draft("Hello!")
            return "Hello!"

    service = ChatService(_model(), sandbox=cast("Sandbox", FakeSandbox()))
    chats = Chats(tmp_path / "local" / "chat.sqlite3")
    events: list[tuple[str, dict[str, object]]] = []
    service.reply(chats, None, "First", lambda: False, lambda kind, **v: events.append((kind, v)))
    stream_events = [(k, v["text"]) for k, v in events if k in {"draft", "text"}]
    assert stream_events == [("text", "Hello!")]
    assert all(v.get("accepted") is True for k, v in events if k == "text")
    assert events[-1][0] == "done"
    assert events[-1][1]["turn"] == 0
    chat_key = str(next(v["id"] for k, v in events if k == "started"))

    events2: list[tuple[str, dict[str, object]]] = []
    service.reply(
        chats, chat_key, "Second", lambda: False, lambda kind, **v: events2.append((kind, v))
    )
    assert events2[-1][0] == "done"
    assert events2[-1][1]["turn"] == 1


def test_streaming_send_disables_proxy_buffering_and_caches_preflight(
    site: tuple[Server, str],
) -> None:
    server, origin = site
    page = "https://chat.example.com"
    server.site = replace(server.site, page=page)
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        preflight = client.options(
            "/api/send", headers={"Origin": page, "Access-Control-Request-Method": "POST"}
        )
        assert preflight.status_code == 204
        assert preflight.headers["Access-Control-Max-Age"] == "7200"
        consent = client.post(
            "/api/consent", json={"version": TERMS_VERSION}, headers={"Origin": page}
        )
        assert consent.status_code == 200
        sent = client.post(
            "/api/send",
            json={"chat": None, "message": "Hello", "request": "a" * 32},
            headers={"Origin": page},
        )
        assert sent.status_code == 200
        assert sent.headers["X-Accel-Buffering"] == "no"
        assert "no-transform" in sent.headers["Cache-Control"]
        lines = [json.loads(line) for line in sent.text.splitlines() if line]
        assert lines[-1]["type"] == "done"
        assert lines[-1]["turn"] == 0


def test_send_reports_tps_and_context_window_in_done_and_me(tmp_path: Path) -> None:
    from jarvis_host.webchat.sandbox import clean_stats  # ruff: ignore[import-outside-top-level]

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "fixture-model",
                            "status": {"value": "loaded"},
                            "context_length": 32768,
                        }
                    ]
                },
            )
        piece = {
            "choices": [{"delta": {"content": "Ready."}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30},
            "timings": {"predicted_n": 30, "predicted_ms": 500.0},
        }
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )
    server = Server(0, Site("", tmp_path, ChatService(model, speech=_speech())))
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    server.site = replace(server.site, origin=origin, loopback=origin)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            unconsented = client.get("/api/me?init=1").json()
            assert "context_window" not in unconsented
            assert (
                client.post(
                    "/api/consent", json={"version": TERMS_VERSION}, headers={"Origin": origin}
                ).status_code
                == 200
            )
            me = client.get("/api/me?init=1").json()
            assert me["context_window"] == 32768
            before = time.time_ns() // 1_000_000
            sent = client.post(
                "/api/send",
                json={"chat": None, "message": "Hello", "request": "b" * 32},
                headers={"Origin": origin},
            )
            assert sent.status_code == 200
            done = [json.loads(line) for line in sent.text.splitlines() if line][-1]
            assert done["timings"]["tps"] == pytest.approx(60.0)
            assert before <= done["sent"] <= time.time_ns() // 1_000_000
            events = [json.loads(line) for line in sent.text.splitlines() if line]
            chat = next(e["id"] for e in events if e["type"] == "started")
            saved = client.get("/api/chat", params={"chat": chat}).json()["messages"][-1]
            assert saved["sent"] == done["sent"]
            assert saved["timings"] == {"tps": 60.0, "reply_s": done["timings"]["reply_s"]}
            replay = Chats(tmp_path / "profiles" / "local" / "chat.sqlite3").committed(
                chat, "b" * 32
            )
            assert replay is not None
            assert replay["sent"] == saved["sent"]
            assert replay["timings"] == saved["timings"]
            assert done["context"] == {"used": 150, "window": 32768, "turns": 1}
            diag = client.get("/api/diagnostics").json()
            assert set(diag["hardware"]) == {"cpu", "ram", "gpu"}
            assert "name" in diag["hardware"]["cpu"]
            assert "total" in diag["hardware"]["ram"]
    finally:
        server.shutdown()
        server.server_close()

    assert clean_stats(
        {"tps": 42.34, "context": {"used": 500, "window": 8192, "turns": 2}, "extra": "drop"}
    ) == {"tps": 42.3, "context": {"used": 500, "window": 8192, "turns": 2}}
    assert clean_stats({"tps": float("nan"), "context": {"used": -1, "window": 0}}) == {}


def test_voice_demos_are_served_as_static_mp3_assets(
    site: tuple[Server, str],
) -> None:
    _server, origin = site
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        demo = client.get("/voice-demos/af_heart.mp3")
        assert demo.status_code == 200
        assert demo.headers["Content-Type"] == "audio/mpeg"
        assert len(demo.content) > 1000

        missing = client.get("/voice-demos/nonexistent.mp3")
        assert missing.status_code == 404

        legacy = client.post(
            "/api/voice-preview", json={"voice": "kokoro:af_heart"}, headers={"Origin": origin}
        )
        assert legacy.status_code in {400, 403, 404}


def test_webchat_serves_http11_with_chunked_reply_streams(site: tuple[Server, str]) -> None:
    _server, origin = site
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        status = client.get("/api/status")
        assert status.http_version == "HTTP/1.1"
        assert (
            client.post(
                "/api/consent", json={"version": TERMS_VERSION}, headers={"Origin": origin}
            ).status_code
            == 200
        )
        with client.stream(
            "POST",
            "/api/send",
            json={"message": "hello", "request": "a" * 32},
            headers={"Origin": origin},
        ) as resp:
            assert resp.status_code == 200
            assert resp.http_version == "HTTP/1.1"
            assert resp.headers.get("transfer-encoding") == "chunked"
            lines = [json.loads(line) for line in resp.iter_lines() if line.strip()]
        assert any(ev.get("type") == "done" for ev in lines)


def _workspace_fixture(tmp_path: Path) -> tuple[Server, str]:
    from dataclasses import dataclass  # ruff: ignore[import-outside-top-level]

    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    (ws_root / "notes.txt").write_text("hello workspace\n", encoding="utf-8")
    (ws_root / "sub").mkdir()
    (ws_root / "sub" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (ws_root / "bin.dat").write_bytes(b"\x00\x01\x02\x03")
    (ws_root / "lost+found").mkdir()
    (ws_root / "lost+found" / "ignored.txt").write_text("hidden", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")
    (ws_root / "escape").symlink_to(outside)
    (ws_root / "root").symlink_to(tmp_path)

    @dataclass
    class FakeWorkspaces:
        root: Path

        def mount(self, _profile: str) -> Path:
            return self.root

        @staticmethod
        def used(_profile: str) -> int:
            return 4096

    @dataclass
    class FakeSandbox:
        workspaces: FakeWorkspaces

    server = Server(
        0,
        Site(
            "",
            tmp_path,
            ChatService(_model(), sandbox=cast("Sandbox", FakeSandbox(FakeWorkspaces(ws_root)))),
        ),
    )
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    server.site = replace(server.site, origin=origin, loopback=origin)
    return server, origin


def test_workspace_explorer_lists_and_reads_files_and_blocks_symlinks_and_traversal(
    tmp_path: Path,
) -> None:
    server, origin = _workspace_fixture(tmp_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            assert client.get("/api/files").status_code == 403
            assert (
                client.post(
                    "/api/consent", json={"version": TERMS_VERSION}, headers={"Origin": origin}
                ).status_code
                == 200
            )
            listing = client.get("/api/files")
            assert listing.status_code == 200
            body = listing.json()
            assert [entry["name"] for entry in body["entries"]] == ["sub", "bin.dat", "notes.txt"]
            assert body["used"] == 4096
            totals = client.get("/api/files?totals=1")
            assert totals.json()["folders"] == {"sub": {"files": 1, "bytes": 12}}

            sub_file = client.get("/api/file?path=sub/app.py")
            assert sub_file.status_code == 200
            assert sub_file.json()["content"] == "print('ok')\n"
            assert sub_file.json()["binary"] is False

            bin_file = client.get("/api/file?path=bin.dat")
            assert bin_file.status_code == 200
            assert bin_file.json()["binary"] is True
            assert not bin_file.json()["content"]

            for bad_url in (
                "/api/file?path=escape",
                "/api/files?path=root",
                "/api/file?path=root/secret.txt",
                "/api/file?path=../secret.txt",
                "/api/files?path=/etc",
                "/api/file?path=sub",
            ):
                assert client.get(bad_url).status_code == 404, bad_url
    finally:
        server.shutdown()
        server.server_close()


def test_workspace_download_serves_raw_files_and_safe_zips_without_symlinks(
    tmp_path: Path,
) -> None:
    import io  # ruff: ignore[import-outside-top-level]
    import zipfile  # ruff: ignore[import-outside-top-level]

    server, origin = _workspace_fixture(tmp_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            assert (
                client.post(
                    "/api/consent", json={"version": TERMS_VERSION}, headers={"Origin": origin}
                ).status_code
                == 200
            )
            for bad_url in (
                "/api/download?path=escape&format=raw",
                "/api/download?path=root&format=zip",
                "/api/download?path=../secret.txt&format=raw",
            ):
                assert client.get(bad_url).status_code == 404, bad_url

            raw = client.get("/api/download?path=sub/app.py&format=raw")
            assert raw.status_code == 200
            assert raw.content == b"print('ok')\n"
            assert 'filename="app.py"' in raw.headers["Content-Disposition"]

            zipped = client.get("/api/download?format=zip")
            assert zipped.status_code == 200
            assert zipped.headers["Content-Type"] == "application/zip"
            assert 'filename="workspace.zip"' in zipped.headers["Content-Disposition"]
            with zipfile.ZipFile(io.BytesIO(zipped.content)) as zf:
                assert sorted(zf.namelist()) == ["bin.dat", "notes.txt", "sub/app.py"]
                assert zf.read("sub/app.py") == b"print('ok')\n"

            sub_zip = client.get("/api/download?path=sub&format=zip")
            assert sub_zip.status_code == 200
            assert 'filename="sub.zip"' in sub_zip.headers["Content-Disposition"]
            with zipfile.ZipFile(io.BytesIO(sub_zip.content)) as zf:
                assert zf.namelist() == ["app.py"]
    finally:
        server.shutdown()
        server.server_close()


def _png_bytes() -> bytes:
    import io  # ruff: ignore[import-outside-top-level]

    from PIL import Image  # ruff: ignore[import-outside-top-level]

    buf = io.BytesIO()
    Image.new("RGB", (32, 24), color=(200, 40, 40)).save(buf, format="PNG")
    return buf.getvalue()


def test_image_upload_reencodes_attaches_and_enforces_limits(tmp_path: Path) -> None:
    from jarvis_host.webchat.images import (  # ruff: ignore[import-outside-top-level]
        MAX_PENDING_IMAGES,
        uploads_folder,
    )

    png_bytes = _png_bytes()
    seen_requests: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "fixture-model", "status": {"value": "loaded"}}]}
            )
        seen_requests.append(json.loads(request.content))
        piece = {"choices": [{"delta": {"content": "A red rectangle."}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )
    server = Server(0, Site("", tmp_path, ChatService(model, vision=True)))
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    server.site = replace(server.site, origin=origin, loopback=origin)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            headers_png = {"Origin": origin, "Content-Type": "image/png"}
            assert (
                client.post("/api/image", content=png_bytes, headers=headers_png).status_code == 403
            )
            assert (
                client.post(
                    "/api/consent", json={"version": TERMS_VERSION}, headers={"Origin": origin}
                ).status_code
                == 200
            )
            assert client.get("/api/me").json()["vision"] is True
            assert (
                client.post(
                    "/api/image",
                    content=b"not an image",
                    headers={"Origin": origin, "Content-Type": "text/plain"},
                ).status_code
                == 400
            )
            assert (
                client.post(
                    "/api/image", content=b"corrupt png bytes", headers=headers_png
                ).status_code
                == 422
            )
            info = client.post("/api/image", content=png_bytes, headers=headers_png).json()
            assert (info["width"], info["height"], info["mime"]) == (32, 24, "image/png")
            img_id = str(info["image"])

            assert (
                client.post(
                    "/api/send",
                    json={"chat": None, "message": "", "request": "c" * 32, "images": [img_id] * 5},
                    headers={"Origin": origin},
                ).status_code
                == 400
            )
            sent = client.post(
                "/api/send",
                json={"chat": None, "message": "", "request": "d" * 32, "images": [img_id]},
                headers={"Origin": origin},
            )
            assert [json.loads(line) for line in sent.text.splitlines() if line][-1][
                "type"
            ] == "done"
            # A new chat's title is asked for on a thread of its own, which may come last.
            asked = [r for r in seen_requests if "conversation title" not in json.dumps(r)]
            assert "data:image/png;base64," in json.dumps(asked[-1])
            root = tmp_path / "profiles" / "local"
            assert not list(uploads_folder(root).iterdir())  # taken, not copied
            kept = list((transcript_folder(root) / "pictures").iterdir())
            assert len(kept) == 1  # the one lasting copy, with the transcript

            replay = client.post(
                "/api/send",
                json={"chat": None, "message": "again", "request": "e" * 32, "images": [img_id]},
                headers={"Origin": origin},
            )
            assert [json.loads(line) for line in replay.text.splitlines() if line][-1][
                "type"
            ] == "error"

            for _ in range(MAX_PENDING_IMAGES + 1):  # 20 uploads in all, the rate's limit
                assert (
                    client.post("/api/image", content=png_bytes, headers=headers_png).status_code
                    == 200
                )
            assert len(list(uploads_folder(root).iterdir())) <= MAX_PENDING_IMAGES
            assert (
                client.post("/api/image", content=png_bytes, headers=headers_png).status_code == 429
            )
    finally:
        server.shutdown()
        server.server_close()


# --- review fixes: slow bodies, taken pictures, the persona, kept speech ----------------------


def _consented_site(tmp_path: Path, service: ChatService) -> tuple[Server, str]:
    server = Server(0, Site("", tmp_path, service))
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    server.site = replace(server.site, origin=origin, loopback=origin)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        accepted = client.post(
            "/api/consent", json={"version": TERMS_VERSION}, headers={"Origin": origin}
        )
    assert accepted.status_code == 200
    return server, origin


@pytest.mark.parametrize(
    ("path", "kind", "status"),
    [
        ("/api/image", "image/png", b" 408 Request Timeout"),
        ("/api/transcribe", "audio/wav", b" 408 Request Timeout"),
        ("/api/send", "application/json", b" 400 Bad Request"),
    ],
)
def test_a_body_sent_a_byte_at_a_time_is_refused_at_its_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, kind: str, status: bytes
) -> None:
    monkeypatch.setattr(Handler, "BODY_DEADLINE_S", 1.0)
    monkeypatch.setattr(Handler, "UPLOAD_DEADLINE_S", 1.0)
    server, origin = _consented_site(tmp_path, ChatService(_model(), speech=_speech(), vision=True))
    try:
        port = server.server_address[1]
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(
                f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: {origin}\r\n"
                f"Content-Type: {kind}\r\nContent-Length: 1000\r\n\r\n".encode()
            )
            began = time.monotonic()
            sock.settimeout(0.3)
            answer = b""
            while time.monotonic() - began < 10 and not answer:
                try:
                    answer = sock.recv(4096)
                except TimeoutError:
                    with contextlib.suppress(OSError):
                        sock.sendall(b"x")
            took = time.monotonic() - began
        assert answer.split(b"\r\n", 1)[0].endswith(status)
        assert took < 3.0
    finally:
        server.shutdown()
        server.server_close()


def test_an_upload_waits_for_no_body_while_its_profile_is_busy(tmp_path: Path) -> None:
    service = ChatService(_model(), vision=True)
    server, origin = _consented_site(tmp_path, service)
    try:
        with (
            service.images.admit("local"),
            httpx.Client(base_url=origin, timeout=5, trust_env=False) as client,
        ):
            busy = client.post(
                "/api/image",
                content=b"\0" * 1000,
                headers={"Origin": origin, "Content-Type": "image/png"},
            )
        assert busy.status_code == 429
    finally:
        server.shutdown()
        server.server_close()


def _failing_model(content: str | None) -> StrataModel:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "fixture-model", "status": {"value": "loaded"}}]}
            )
        if content is None:
            return httpx.Response(500, json={"error": "down"})
        piece = {"choices": [{"delta": {"content": content}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    return StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )


@pytest.mark.parametrize("content", [None, ""])
def test_a_failed_turn_keeps_its_pictures_only_with_its_transcript(
    tmp_path: Path, content: str | None
) -> None:
    root = tmp_path / "profiles" / "local"
    root.mkdir(parents=True)
    service = ChatService(_failing_model(content), vision=True)
    with service.images.admit("local"):
        image = str(service.images.store_pending(root, _png_bytes())["image"])
    events: list[tuple[str, dict[str, object]]] = []
    service.reply(
        Chats(root / "chat.sqlite3"),
        None,
        "what is this",
        lambda: False,
        lambda kind, **data: events.append((kind, data)),
        images=[image],
    )
    assert events[-1][0] == "error"
    assert not list(uploads_folder(root).iterdir())
    (kept,) = (transcript_folder(root) / "pictures").iterdir()  # the request, as it was sent
    (request,) = [r for r in _records(transcript_folder(root)) if r.get("type") == "user"]
    assert kept.name in json.dumps(request)
    others = [p for p in root.rglob("*") if p.is_file() and p.suffix in {".png", ".jpg"}]
    assert others == [kept]


def test_a_sandboxed_turn_gets_the_picture_bytes_and_no_file_in_its_profile(
    tmp_path: Path,
) -> None:
    root = tmp_path / "profiles" / "local"
    root.mkdir(parents=True)
    given: dict[str, object] = {}

    class FakeSandbox:
        @staticmethod
        def reply(*_args: object, **kwargs: object) -> str:
            given.update(kwargs)
            return "A red rectangle."

    service = ChatService(_model(), sandbox=cast("Sandbox", FakeSandbox()), vision=True)
    with service.images.admit("local"):
        image = str(service.images.store_pending(root, _png_bytes())["image"])
    events: list[tuple[str, dict[str, object]]] = []
    service.reply(
        Chats(root / "chat.sqlite3"),
        None,
        "",
        lambda: False,
        lambda kind, **data: events.append((kind, data)),
        images=[image],
    )
    assert events[-1][0] == "done"
    (picture,) = cast("list[Picture]", given["pictures"])
    assert picture.mime == "image/png"
    assert (picture.width, picture.height) == (32, 24)
    assert not list(uploads_folder(root).iterdir())
    assert not (root / "state").exists()


def test_uploads_wait_outside_the_profile_within_a_byte_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "profiles" / "local"
    images = WebImages()
    first = images.store_pending(root, _png_bytes())
    size = next(uploads_folder(root).iterdir()).stat().st_size
    assert not uploads_folder(root).is_relative_to(root)
    monkeypatch.setattr("jarvis_host.webchat.images.MAX_PENDING_BYTES", size * 2)
    images.store_pending(root, _png_bytes())
    images.store_pending(root, _png_bytes())
    left = {path.stem for path in uploads_folder(root).iterdir()}
    assert len(left) == 2
    assert first["image"] not in left  # the oldest made room
    monkeypatch.setattr("jarvis_host.webchat.images.MAX_PENDING_BYTES", size - 1)
    with pytest.raises(ImageUploadError, match="too large"):
        images.store_pending(root, _png_bytes())


def test_an_uploaded_picture_loses_its_colour_profile(tmp_path: Path) -> None:
    import io  # ruff: ignore[import-outside-top-level]

    from PIL import Image, ImageCms  # ruff: ignore[import-outside-top-level]

    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (1, 2, 3)).save(buf, format="PNG", icc_profile=srgb)
    assert b"iCCP" in buf.getvalue()
    root = tmp_path / "profiles" / "local"
    WebImages().store_pending(root, buf.getvalue())
    (stored,) = uploads_folder(root).iterdir()
    assert b"iCCP" not in stored.read_bytes()


def test_uploads_are_limited_per_profile_over_ten_minutes() -> None:
    now = [0.0]
    images = WebImages(clock=lambda: now[0])
    for _ in range(UPLOADS_PER_WINDOW):
        with images.admit("a"):
            pass
    with pytest.raises(ImageRateError), images.admit("a"):
        pass
    with images.admit("b"):  # another profile has its own count
        pass
    now[0] = UPLOAD_WINDOW_S
    with images.admit("a"):
        pass


def _persona_settings(root: Path, text: str) -> None:
    settings = root / "config" / "jarvis" / "config.toml"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    ("settings", "opening", "described", "absent"),
    [
        (
            '[persona]\nname = "Friday"\npersonality = "a quick-witted helper"\n',
            "You are Friday. ",
            "The user describes how you come across: a quick-witted helper.",
            "",
        ),
        (
            "",
            "You are Jarvis. ",
            "How you come across:",
            "runs this computer for the owner",
        ),
        (
            '[audio]\nvoice = "kokoro:am_adam"\n',
            "You are Jarvis. ",
            "your pronouns are he/him",
            "she/her",
        ),
    ],
)
def test_the_preview_answers_as_the_profile_named_its_assistant(
    tmp_path: Path, settings: str, opening: str, described: str, absent: str
) -> None:
    root = tmp_path / "profiles" / "local"
    root.mkdir(parents=True)
    if settings:
        _persona_settings(root, settings)
    seen: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "fixture-model", "status": {"value": "loaded"}}]}
            )
        seen.append(json.loads(request.content))
        piece = {"choices": [{"delta": {"content": "Hi."}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )
    ChatService(model).reply(
        Chats(root / "chat.sqlite3"), None, "who are you", lambda: False, lambda *_a, **_k: None
    )
    system = cast("list[dict[str, str]]", seen[-1]["messages"])[0]["content"]
    assert system.startswith(opening)
    assert described in system
    if absent:
        assert absent not in system
    assert "Every other rule here comes first" in system
    assert "Earlier replies in this chat may use another name" in system
    assert "its maker and the software you run on are not shared" in system
    assert "Strata" not in system


def test_the_preview_draws_what_the_signed_in_chat_draws(tmp_path: Path) -> None:
    """The loopback preview, where replies are looked at, gets the browser chat's drawing rules."""
    root = tmp_path / "profiles" / "local"
    root.mkdir(parents=True)
    seen: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "fixture-model", "status": {"value": "loaded"}}]}
            )
        seen.append(json.loads(request.content))
        piece = {"choices": [{"delta": {"content": "Hi."}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )
    ChatService(model).reply(
        Chats(root / "chat.sqlite3"), None, "chart it", lambda: False, lambda *_a, **_k: None
    )
    system = cast("list[dict[str, str]]", seen[-1]["messages"])[0]["content"]
    for rule in ("fenced `chart` JSON block", "fenced `mermaid` block", "fenced `lyrics` block"):
        assert rule in system
    assert "answer in text" not in system


def test_a_reply_is_spoken_again_after_the_voice_changes(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    speech = Speech(
        Config(), speaker=lambda setting, text: calls.append((setting, text)) or _recording()
    )
    root = tmp_path / "local"
    _persona_settings(root, '[audio]\nvoice = "kokoro:bf_emma"\n')
    session = "20261205-120000-abcdef"
    speech.say(root, session, "The answer is four.")
    _persona_settings(root, '[audio]\nvoice = "kokoro:am_adam"\n')
    speech.say(root, session, "The answer is four.")
    speech.say(root, session, "The answer is four.")
    assert [setting for setting, _ in calls] == ["kokoro:bf_emma", "kokoro:am_adam"]


def test_kept_speech_follows_no_link_the_sandbox_could_plant(tmp_path: Path) -> None:
    secret = tmp_path / "secret.wav"
    secret.write_bytes(b"not for the tester")
    calls: list[str] = []
    speech = Speech(Config(), speaker=lambda setting, _text: calls.append(setting) or _recording())
    root = tmp_path / "local"
    root.mkdir()
    session = "20261205-120000-abcdef"
    speech.say(root, "20261205-120000-aaaaaa", "Hello.")
    name = hashlib.sha256(f"{calls[0]}\0Hello.".encode()).hexdigest()[:16]
    folder = speech_folder(root) / session
    folder.mkdir(parents=True)
    (folder / f"reply-{name}.wav").symlink_to(secret)
    assert b"not for the tester" not in speech.say(root, session, "Hello.")
    assert secret.read_bytes() == b"not for the tester"

    pending = speech_folder(root) / "pending"
    pending.mkdir()
    clip = "c" * 32
    (pending / f"{clip}.wav").write_bytes(_recording())
    (pending / f"{clip}.txt").symlink_to(secret)
    Speech.keep_heard(root, session, clip)
    assert not [r for r in _records(transcript_folder(root)) if r.get("kind") == "request"]


# --- review fixes, second pass --------------------------------------------------------------


def test_a_recording_follows_no_link_the_sandbox_could_plant(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "notes.txt"
    victim.write_text("the owner's", encoding="utf-8")
    day_old = time.time() - 2 * 86_400
    os.utime(victim, (day_old, day_old))
    root = tmp_path / "profiles" / "p"
    speech_folder(root).mkdir(parents=True)
    (speech_folder(root) / "pending").symlink_to(outside)

    with pytest.raises(OSError):  # ruff: ignore[pytest-raises-too-broad] - any errno: the link is refused
        _speech().hear(root, _recording())

    assert sorted(path.name for path in outside.iterdir()) == ["notes.txt"]
    assert victim.read_text(encoding="utf-8") == "the owner's"


def test_an_expired_recording_is_dropped_and_a_fresh_one_kept(tmp_path: Path) -> None:
    root = tmp_path / "profiles" / "p"
    speech = _speech()
    _words, old_clip = speech.hear(root, _recording())
    pending = speech_folder(root) / "pending"
    day_old = time.time() - 2 * 86_400
    for item in pending.iterdir():
        os.utime(item, (day_old, day_old))
    _words, new_clip = speech.hear(root, _recording())
    assert sorted(path.stem for path in pending.iterdir()) == [new_clip, new_clip]
    assert old_clip != new_clip
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in pending.iterdir())


def _photo_with_comment(fmt: str) -> bytes:
    import io  # ruff: ignore[import-outside-top-level]

    from PIL import Image  # ruff: ignore[import-outside-top-level]

    buf = io.BytesIO()
    noise = Image.effect_noise((2000, 1800), 80).convert("RGB")  # still over 3 MB as PNG: JPEG
    noise.save(buf, format=fmt, comment=b"made with a named camera")
    return buf.getvalue()


@pytest.mark.parametrize("fmt", ["JPEG", "GIF"])
def test_an_uploaded_photo_loses_its_comment(tmp_path: Path, fmt: str) -> None:
    raw = _photo_with_comment(fmt)
    assert b"named camera" in raw
    root = tmp_path / "profiles" / "local"
    WebImages().store_pending(root, raw)
    (stored,) = uploads_folder(root).iterdir()
    assert stored.suffix == ".jpg"
    assert b"named camera" not in stored.read_bytes()


def test_a_large_download_reaches_a_slow_reader_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The write timeout bounded a whole response written in one call (Python's `sendall` counts
    # its timeout over all of it), so an 11 MB download read at a slow line's pace ended at 7 MB.
    monkeypatch.setattr(Handler, "WRITE_TIMEOUT_S", 0.25)
    server, origin = _workspace_fixture(tmp_path)
    big = os.urandom(24 * 1024 * 1024)
    (tmp_path / "ws" / "big.bin").write_bytes(big)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            consent = {"version": TERMS_VERSION}
            client.post("/api/consent", json=consent, headers={"Origin": origin})
            got = bytearray()
            with client.stream("GET", "/api/download?path=big.bin&format=raw") as resp:
                assert resp.status_code == 200
                for piece in resp.iter_raw(chunk_size=256 * 1024):
                    got.extend(piece)
                    time.sleep(0.01)  # a reader slower than the whole timeout allows
        assert len(got) == len(big)
        assert bytes(got) == big
    finally:
        server.shutdown()
        server.server_close()


def test_a_whole_workspace_downloads_however_many_files_it_holds(tmp_path: Path) -> None:
    import zipfile  # ruff: ignore[import-outside-top-level]

    # A cap of 1,000 files and 50 MB refused it whatever was left of the hourly allowance.
    server, origin = _workspace_fixture(tmp_path)
    many = tmp_path / "ws" / "many"
    many.mkdir()
    for number in range(1200):
        (many / f"{number}.txt").write_text(str(number), encoding="utf-8")
    big = os.urandom(1024 * 1024) * 52
    (tmp_path / "ws" / "big.bin").write_bytes(big)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=origin, timeout=30, trust_env=False) as client:
            consent = {"version": TERMS_VERSION}
            client.post("/api/consent", json=consent, headers={"Origin": origin})
            asked = client.get("/api/download?format=zip&check=1")
            assert asked.json()["files"] == 1204
            assert asked.json()["bytes"] > len(big) + 32 + 3690
            zipped = client.get("/api/download?format=zip")
            assert zipped.status_code == 200
            with zipfile.ZipFile(io.BytesIO(zipped.content)) as archive:
                assert archive.testzip() is None
                assert len(archive.namelist()) == 1204
                assert archive.read("many/1199.txt") == b"1199"
                assert archive.read("big.bin") == big
            raw = client.get("/api/download?path=big.bin")
            assert raw.headers["Content-Length"] == str(len(big))
            assert raw.content == big
            # Refused after the page asked: the browser stays on the page.
            gone = "/api/download?path=gone.txt"
            assert client.get(gone).status_code == 404
            opened = client.get(gone, headers={"Sec-Fetch-Mode": "navigate"})
            assert (opened.status_code, opened.content) == (204, b"")
            # Another site cannot spend the hour's allowance by sending the browser here.
            foreign = client.get(
                "/api/download?path=big.bin", headers={"Sec-Fetch-Site": "cross-site"}
            )
            assert foreign.status_code == 403
            (tmp_path / "ws" / "שלום.txt").write_text("hi", encoding="utf-8")
            named = client.get("/api/download", params={"path": "שלום.txt"})
            assert named.text == "hi"
            assert named.headers["Content-Disposition"].endswith(
                "filename*=UTF-8''%D7%A9%D7%9C%D7%95%D7%9D.txt"
            )
    finally:
        server.shutdown()
        server.server_close()


def test_a_large_upload_gets_time_for_its_size() -> None:
    from jarvis_host.webchat.images import MAX_IMAGE_BYTES  # ruff: ignore[import-outside-top-level]

    small = Handler.upload_deadline(1000)
    large = Handler.upload_deadline(MAX_IMAGE_BYTES)
    assert small == pytest.approx(Handler.UPLOAD_DEADLINE_S, abs=0.01)
    assert large >= MAX_IMAGE_BYTES / Handler.MIN_UPLOAD_RATE  # a slow line still gets through


def test_an_expired_upload_is_swept_from_every_profile_and_cannot_be_sent(tmp_path: Path) -> None:
    idle = tmp_path / "profiles" / "idle"
    active = tmp_path / "profiles" / "active"
    images = WebImages()
    left = str(images.store_pending(idle, _png_bytes())["image"])
    late = str(images.store_pending(active, _png_bytes())["image"])
    day_old = time.time() - 2 * 86_400
    for path in (*uploads_folder(idle).iterdir(), *uploads_folder(active).iterdir()):
        os.utime(path, (day_old, day_old))

    with pytest.raises(ImageUploadError, match="expired"):
        WebImages.take(active, [late])
    assert not uploads_folder(idle).exists()  # swept although that profile came back no more
    assert left

    images.store_pending(active, _png_bytes())
    assert len(list(uploads_folder(active).iterdir())) == 1


def test_sweeping_at_start_drops_expired_uploads(tmp_path: Path) -> None:
    from jarvis_host.webchat.images import sweep  # ruff: ignore[import-outside-top-level]

    root = tmp_path / "profiles" / "p"
    WebImages().store_pending(root, _png_bytes())
    (path,) = uploads_folder(root).iterdir()
    day_old = time.time() - 2 * 86_400
    os.utime(path, (day_old, day_old))
    sweep(tmp_path)
    assert not uploads_folder(root).exists()


def test_a_send_whose_pictures_are_gone_asks_for_them_again(tmp_path: Path) -> None:
    root = tmp_path / "profiles" / "local"
    root.mkdir(parents=True)
    events: list[tuple[str, dict[str, object]]] = []
    ChatService(_model(), vision=True).reply(
        Chats(root / "chat.sqlite3"),
        None,
        "what is this",
        lambda: False,
        lambda kind, **data: events.append((kind, data)),
        images=["a" * 32],
    )
    assert events == [
        (
            "error",
            {
                "error": "An attached image expired or could not be found. Attach it again.",
                "reattach": True,
            },
        )
    ]


def test_two_pictures_without_words_are_asked_about_together(tmp_path: Path) -> None:
    root = tmp_path / "profiles" / "local"
    root.mkdir(parents=True)
    seen: list[dict[str, object]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": "fixture-model", "status": {"value": "loaded"}}]}
            )
        seen.append(json.loads(request.content))
        piece = {"choices": [{"delta": {"content": "Two squares."}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "fixture",
        transport=httpx.MockTransport(respond),
    )
    service = ChatService(model, vision=True)
    with service.images.admit("local"):
        ids = [str(service.images.store_pending(root, _png_bytes())["image"]) for _ in range(2)]
    service.reply(
        Chats(root / "chat.sqlite3"), None, "", lambda: False, lambda *_a, **_k: None, images=ids
    )
    content = cast("list[dict[str, object]]", seen[-1]["messages"])[-1]["content"]
    assert cast("list[dict[str, str]]", content)[0]["text"] == "What is in these pictures?"


def test_an_upload_that_cannot_be_kept_is_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_args: object) -> dict[str, object]:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(WebImages, "store_pending", full)
    server, origin = _consented_site(tmp_path, ChatService(_model(), vision=True))
    try:
        with httpx.Client(base_url=origin, timeout=5, trust_env=False) as client:
            answer = client.post(
                "/api/image",
                content=_png_bytes(),
                headers={"Origin": origin, "Content-Type": "image/png"},
            )
        assert answer.status_code == 500
        assert answer.json()["error"] == "Jarvis couldn't keep that image. Try again."
        assert str(tmp_path) not in answer.text
    finally:
        server.shutdown()
        server.server_close()


def test_a_deleted_chat_leaves_the_list_and_keeps_its_transcript(tmp_path: Path) -> None:
    service = ChatService(_model())
    server, origin = _consented_site(tmp_path, service)
    root = tmp_path / "profiles" / "local"
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            headers = {"Origin": origin}
            sent = client.post(
                "/api/send",
                json={"chat": None, "message": "hello", "request": "a" * 32},
                headers=headers,
            )
            key = next(
                json.loads(line)["id"]
                for line in sent.text.splitlines()
                if json.loads(line)["type"] == "started"
            )
            other = client.post(
                "/api/send",
                json={"chat": None, "message": "keep me", "request": "b" * 32},
                headers=headers,
            )
            assert other.status_code == 200
            transcripts = sorted(transcript_folder(root).glob("*.jsonl"))

            with service.claim("local", "c" * 32, threading.Event()):  # a reply is running
                busy = client.post("/api/chats/delete", json={"chat": key}, headers=headers)
            assert busy.status_code == 409
            assert key in {chat["id"] for chat in client.get("/api/chats").json()}

            assert (
                client.post("/api/chats/delete", json={"chat": "nope"}, headers=headers)
            ).status_code == 400
            assert (
                client.post("/api/chats/delete", json={"chat": "f" * 32}, headers=headers)
            ).status_code == 404
            deleted_session = Chats(root / "chat.sqlite3").session(key)
            gone = client.post("/api/chats/delete", json={"chat": key}, headers=headers)
            assert gone.status_code == 200
            assert [chat["title"] for chat in client.get("/api/chats").json()] == ["keep me"]
            assert client.get(f"/api/chat?chat={key}").status_code == 404
            remaining = sorted(transcript_folder(root).glob("*.jsonl"))
            archived = sorted((transcript_folder(root) / "deleted").glob("*.jsonl"))
            assert len(remaining) == len(transcripts) - 1
            assert [p.stem for p in archived] == [deleted_session]
            assert not Chats(root / "chat.sqlite3").session(key)  # its session row went with it
            # Deleted chats are excluded from earlier-session indexing and search_transcripts.
            from jarvis.transcript import TranscriptSearch  # ruff: ignore[import-outside-top-level]

            index = TranscriptSearch(transcript_folder(root)).index("")
            assert deleted_session not in index.sessions
            assert "never bring them up unprompted" in index.text
    finally:
        server.shutdown()
        server.server_close()


def test_a_reopened_chat_shows_the_context_its_last_request_measured(tmp_path: Path) -> None:
    """A reload showed a guess from the chat's words alone, far below what a request carries."""
    chats = Chats(tmp_path / "profiles" / "local" / "chat.sqlite3")
    key, quiet = "a" * 32, "b" * 32
    chats.add(key, "Mine", "hello", "hi", 1, context={"used": 14954, "window": 66048, "turns": 1})
    chats.add(key, "Mine", "again", "hi", 2, context={"used": 16011, "window": 66048, "turns": 2})
    chats.add(key, "Mine", "once more", "hi", 3)  # a reply without a figure keeps the last one
    chats.add(quiet, "Older", "hello", "hi", 4)
    server, origin = _consented_site(tmp_path, ChatService(_model()))
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            detail = client.get(f"/api/chat?chat={key}").json()
            assert detail["context"] == {"used": 16011, "window": 66048}
            assert "context" not in client.get(f"/api/chat?chat={quiet}").json()
    finally:
        server.shutdown()
        server.server_close()
    for bad in ({"used": -1, "window": 66048}, {"used": 5, "window": 0}, {"used": "5"}, "16k"):
        chats.add(quiet, "Older", "hello", "hi", 5, context=bad)
        assert chats.context(quiet) is None


def test_only_the_authenticated_profiles_chat_can_be_renamed(tmp_path: Path) -> None:
    local = Chats(tmp_path / "profiles" / "local" / "chat.sqlite3")
    other = Chats(tmp_path / "profiles" / "other" / "chat.sqlite3")
    key = "a" * 32
    local.add(key, "Mine", "hello", "hello", 1)
    other.add("b" * 32, "Theirs", "hello", "hello", 1)
    service = ChatService(_model())
    server, origin = _consented_site(tmp_path, service)
    path = "/api/chats/rename"
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            assert client.post(path, json={"chat": key, "title": "Forbidden"}).status_code == 403
            headers = {"Origin": origin}
            assert (
                client.post(
                    path, json={"chat": "b" * 32, "title": "Other"}, headers=headers
                ).status_code
                == 404
            )
            for title in ("", "x" * 73, None):
                assert (
                    client.post(
                        path, json={"chat": key, "title": title}, headers=headers
                    ).status_code
                    == 400
                )
            with service.claim("local", "c" * 32, threading.Event()):
                renamed = client.post(
                    path, json={"chat": key, "title": " Our   title "}, headers=headers
                )
            assert renamed.status_code == 200
            assert renamed.json() == {"chat": key, "title": "Our title"}
            assert client.get("/api/chats").json() == [{"id": key, "title": "Our title"}]
            assert client.get(f"/api/chat?chat={key}").json()["title"] == "Our title"
            assert other.recent() == [{"id": "b" * 32, "title": "Theirs"}]
    finally:
        server.shutdown()
        server.server_close()


def test_a_chat_of_another_profile_cannot_be_deleted(tmp_path: Path) -> None:
    root = tmp_path / "profiles" / "other"
    Chats(root / "chat.sqlite3").add("e" * 32, "Theirs", "hi", "hello", 1)
    server, origin = _consented_site(tmp_path, ChatService(_model()))
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            answer = client.post(
                "/api/chats/delete", json={"chat": "e" * 32}, headers={"Origin": origin}
            )
        assert answer.status_code == 404
        assert Chats(root / "chat.sqlite3").get("e" * 32) is not None
    finally:
        server.shutdown()
        server.server_close()


def test_several_chats_are_deleted_at_once_and_only_the_profiles_own(tmp_path: Path) -> None:
    root = tmp_path / "profiles" / "local"
    mine = Chats(root / "chat.sqlite3")
    for key, title in (("a" * 32, "One"), ("b" * 32, "Two"), ("c" * 32, "Keep")):
        mine.add(key, title, "hi", "hello", 1)
    theirs = Chats(tmp_path / "profiles" / "other" / "chat.sqlite3")
    theirs.add("d" * 32, "Theirs", "hi", "hello", 1)
    service = ChatService(_model())
    server, origin = _consented_site(tmp_path, service)
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            headers = {"Origin": origin}
            path = "/api/chats/delete-many"
            for bad in ({"chats": []}, {"chats": "a" * 32}, {"chats": ["nope"]}, {}):
                assert client.post(path, json=bad, headers=headers).status_code == 400
            too_many = [f"{n:032x}" for n in range(101)]
            assert client.post(path, json={"chats": too_many}, headers=headers).status_code == 400
            with service.claim("local", "e" * 32, threading.Event()):  # a reply is running
                busy = client.post(path, json={"chats": ["a" * 32]}, headers=headers)
            assert busy.status_code == 409

            gone = client.post(
                path, json={"chats": ["a" * 32, "b" * 32, "a" * 32, "d" * 32]}, headers=headers
            )

            assert gone.status_code == 200
            assert gone.json() == {"deleted": ["a" * 32, "b" * 32]}
            assert [chat["title"] for chat in client.get("/api/chats").json()] == ["Keep"]
        assert theirs.get("d" * 32) is not None
    finally:
        server.shutdown()
        server.server_close()


def test_the_profiles_memories_are_listed_searched_and_forgotten(tmp_path: Path) -> None:
    root = tmp_path / "profiles" / "local"
    store = memory_store(root, ToolsConfig())
    store.save("The owner's sister is called Dana", topics=["family"])
    store.save("The owner prefers tea over coffee")
    elsewhere = memory_store(tmp_path / "profiles" / "other", ToolsConfig())
    elsewhere.save("Another tester's memory")
    server, origin = _consented_site(tmp_path, ChatService(_model()))
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            headers = {"Origin": origin}
            listed = client.get("/api/memories").json()
            assert listed["count"] == 2
            assert [m["text"] for m in listed["memories"]] == [
                "The owner prefers tea over coffee",
                "The owner's sister is called Dana",
            ]
            found = client.get("/api/memories", params={"q": "sister"}).json()
            assert [m["text"] for m in found["memories"]] == ["The owner's sister is called Dana"]
            assert found["memories"][0]["topics"] == ["family"]
            assert client.get("/api/memories", params={"offset": "-1"}).status_code == 400

            tea, sister = listed["memories"]
            stale = {"id": sister["id"], "stamp": "0" * 64}
            for bad in ({"memories": []}, {"memories": [{"id": "1"}]}, {}):
                answer = client.post("/api/memories/forget", json=bad, headers=headers)
                assert answer.status_code == 400
            answer = client.post(
                "/api/memories/forget",
                json={"memories": [{"id": tea["id"], "stamp": tea["stamp"]}, stale]},
                headers=headers,
            )

            assert answer.status_code == 200
            assert answer.json() == {
                "forgotten": [tea["id"]],
                "changed": [sister["id"]],
                "count": 1,
            }
            assert [m["text"] for m in client.get("/api/memories").json()["memories"]] == [
                "The owner's sister is called Dana"
            ]
        assert elsewhere.count() == 1
        audit = (state_folder(root) / "audit.jsonl").read_text(encoding="utf-8")
        assert '"memory_forgotten"' in audit
        assert "tea" not in audit  # the numbers only, never the words
    finally:
        server.shutdown()
        server.server_close()


def test_the_instructions_jarvis_keeps_are_listed_beside_memories_and_forgotten(
    tmp_path: Path,
) -> None:
    root = tmp_path / "profiles" / "local"
    notes = notes_store(root)
    notes.save(["The user likes short answers.", "Always answer in French."])
    notes_store(tmp_path / "profiles" / "other").save(["Another tester's note."])
    server, origin = _consented_site(tmp_path, ChatService(_model()))
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            headers = {"Origin": origin}
            listed = client.get("/api/memories").json()
            assert listed["count"] == 0
            assert listed["notes"] == [
                {"number": 1, "text": "The user likes short answers."},
                {"number": 2, "text": "Always answer in French."},
            ]
            found = client.get("/api/memories", params={"q": "french"}).json()
            assert found["notes"] == [{"number": 2, "text": "Always answer in French."}]
            assert client.get("/api/memories", params={"offset": "50"}).json()["notes"] == []

            for bad in ({"notes": []}, {"notes": [{"number": "1", "text": "x"}]}, {}):
                answer = client.post("/api/notes/forget", json=bad, headers=headers)
                assert answer.status_code == 400
            answer = client.post(
                "/api/notes/forget",
                json={
                    "notes": [
                        {"number": 1, "text": "The user likes short answers."},
                        {"number": 2, "text": "Changed since"},
                    ]
                },
                headers=headers,
            )

            assert answer.status_code == 200
            assert answer.json() == {"forgotten": [1], "changed": [2]}
            assert client.get("/api/memories").json()["notes"] == [
                {"number": 1, "text": "Always answer in French."}
            ]
        assert notes_store(tmp_path / "profiles" / "other").notes() == ["Another tester's note."]
        audit = (state_folder(root) / "audit.jsonl").read_text(encoding="utf-8")
        assert '"notes_forgotten"' in audit
        assert "short answers" not in audit  # the numbers only, never the words
    finally:
        server.shutdown()
        server.server_close()


def test_the_voice_choices_say_what_each_voice_is(tmp_path: Path) -> None:
    from jarvis_host.webchat.profile import preferences  # ruff: ignore[import-outside-top-level]

    listed = cast("list[dict[str, str]]", preferences(tmp_path / "p")["voices"])
    found = {voice["id"]: voice for voice in listed}
    assert found["kokoro:af_heart"] == {
        "id": "kokoro:af_heart",
        "name": "Heart",
        "engine": "kokoro",
        "gender": "female",
        "accent": "American",
        "languages": "English",
        "group": "American female",
        "about": "Warm and expressive, steady pace; the default.",
        "grade": "A",
    }
    assert found["bluetts:noa"]["engine"] == "bluetts"
    assert found["bluetts:noa"]["languages"] == "Hebrew & English"
    assert found["kokoro:bm_george"]["group"] == "British male"


def test_workspace_rename_requires_consent_same_origin_and_an_idle_profile(tmp_path: Path) -> None:
    server, origin = _workspace_fixture(tmp_path)
    root = tmp_path / "ws"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    body = {"path": "sub/app.py", "name": "cafe\u0301.py", "revision": "0" * 64}
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            rename = "/api/files/rename"
            headers = {"Origin": origin}
            assert "file_rename" not in client.get("/api/me").json()
            assert client.post(rename, json=body, headers=headers).status_code == 403
            assert (
                client.post(
                    "/api/consent", json={"version": TERMS_VERSION}, headers=headers
                ).status_code
                == 200
            )
            assert (
                client.post(
                    rename, json=body, headers={"Origin": "https://example.test"}
                ).status_code
                == 403
            )
            assert client.get("/api/me").json()["file_rename"] is True
            body["revision"] = client.get("/api/file", params={"path": body["path"]}).json()[
                "revision"
            ]
            with server.site.chat.claim("local", "request", threading.Event()):
                assert client.post(rename, json=body, headers=headers).status_code == 409
                assert (root / "sub" / "app.py").is_file()
            source = root / "sub" / "app.py"
            source.write_text("print('updated')\n", encoding="utf-8")
            assert client.post(rename, json=body, headers=headers).status_code == 409
            assert not (root / "sub" / "café.py").exists()
            body["revision"] = client.get("/api/file", params={"path": body["path"]}).json()[
                "revision"
            ]
            response = client.post(rename, json=body, headers=headers)
            assert response.status_code == 200
            assert response.json() == {"path": "sub/café.py"}
            assert (
                client.get("/api/file", params=response.json()).json()["content"]
                == "print('updated')\n"
            )
            assert not (root / "sub" / "app.py").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_workspace_rename_never_overwrites_or_follows_links(tmp_path: Path) -> None:
    server, origin = _workspace_fixture(tmp_path)
    root = tmp_path / "ws"
    (root / "alias").hardlink_to(root / "notes.txt")
    (root / "unshared.md").write_text("owned\n", encoding="utf-8")
    (root / "cafe\u0301.md").write_text("keep\n", encoding="utf-8")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            headers = {"Origin": origin}
            assert (
                client.post(
                    "/api/consent", json={"version": TERMS_VERSION}, headers=headers
                ).status_code
                == 200
            )
            rev = client.get("/api/file", params={"path": "unshared.md"}).json()["revision"]
            for path, name, code in (
                ("unshared.md", "bin.dat", 409),
                ("unshared.md", "café.md", 409),
                ("unshared.md", "escape", 409),
                ("unshared.md", "sub", 409),
                ("notes.txt", "another.md", 404),
                ("sub", "folder", 404),
                ("escape", "aliased.md", 404),
                ("root/secret.txt", "disclosed.md", 404),
                ("../secret.txt", "moved.md", 400),
                ("unshared.md", "", 400),
                ("unshared.md", "../a", 400),
                ("unshared.md", "a\uff0fb", 400),
                ("unshared.md", "a\u2215b", 400),
                ("unshared.md", "a\\b", 400),
                ("unshared.md", "a\uff3cb", 400),
                ("unshared.md", "\uff0e\uff0e", 400),
                ("unshared.md", " leading", 400),
                ("unshared.md", "a\u202eb.md", 400),
                ("unshared.md", "a\x00b", 400),
                ("unshared.md", "a\nb.md", 400),
                ("unshared.md", "é" * 128, 400),
            ):
                response = client.post(
                    "/api/files/rename",
                    json={"path": path, "name": name, "revision": rev},
                    headers=headers,
                )
                assert response.status_code == code, (path, name, response.text)
            assert (root / "unshared.md").read_text(encoding="utf-8") == "owned\n"
            assert (root / "bin.dat").read_bytes() == b"\x00\x01\x02\x03"
            assert (tmp_path / "secret.txt").read_text(encoding="utf-8") == "top-secret"
    finally:
        server.shutdown()
        server.server_close()


def test_workspace_save_checks_revision_size_origin_and_refuses_links(tmp_path: Path) -> None:
    from jarvis_host.webchat.workspaces import MAX_EDIT_BYTES  # ruff: ignore[import-outside-top-level]

    server, origin = _workspace_fixture(tmp_path)
    root = tmp_path / "ws"
    (root / "alias").hardlink_to(root / "notes.txt")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    save = "/api/files/save"
    headers = {"Origin": origin}
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            assert "file_edit" not in client.get("/api/me").json()
            assert (
                client.post(
                    save,
                    json={"path": "sub/app.py", "content": "x\n", "revision": "0" * 64},
                    headers=headers,
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/consent", json={"version": TERMS_VERSION}, headers=headers
                ).status_code
                == 200
            )
            assert client.get("/api/me").json()["file_edit"] is True
            assert (
                client.post(
                    save,
                    json={"path": "sub/app.py", "content": "x\n", "revision": "0" * 64},
                    headers={"Origin": "https://example.test"},
                ).status_code
                == 403
            )
            preview = client.get("/api/file", params={"path": "sub/app.py"}).json()
            rev = preview["revision"]

            # Busy profile is refused with 409
            with server.site.chat.claim("local", "request", threading.Event()):
                assert (
                    client.post(
                        save,
                        json={"path": "sub/app.py", "content": "print('busy')\n", "revision": rev},
                        headers=headers,
                    ).status_code
                    == 409
                )

            # Valid save updates file and returns fresh preview + new revision
            updated = client.post(
                save,
                json={"path": "sub/app.py", "content": "print('edited')\n", "revision": rev},
                headers=headers,
            )
            assert updated.status_code == 200
            data = updated.json()
            assert data["content"] == "print('edited')\n"
            assert data["revision"] != rev
            assert (root / "sub" / "app.py").read_text(encoding="utf-8") == "print('edited')\n"

            # Stale revision is rejected with 409
            stale = client.post(
                save,
                json={"path": "sub/app.py", "content": "print('stale')\n", "revision": rev},
                headers=headers,
            )
            assert stale.status_code == 409
            assert (root / "sub" / "app.py").read_text(encoding="utf-8") == "print('edited')\n"

            # Rejects NUL bytes, oversized payloads, hardlinks, symlinks, and traversal
            fresh_rev = data["revision"]
            assert (
                client.post(
                    save,
                    json={"path": "sub/app.py", "content": "bad\x00byte", "revision": fresh_rev},
                    headers=headers,
                ).status_code
                == 400
            )
            assert (
                client.post(
                    save,
                    json={
                        "path": "sub/app.py",
                        "content": "a" * (MAX_EDIT_BYTES + 1),
                        "revision": fresh_rev,
                    },
                    headers=headers,
                ).status_code
                == 413
            )
            for bad_path, expected in (
                ("notes.txt", 404),
                ("escape", 404),
                ("root/secret.txt", 404),
                ("../secret.txt", 400),
                ("lost+found/ignored.txt", 400),
            ):
                resp = client.post(
                    save,
                    json={"path": bad_path, "content": "nope", "revision": fresh_rev},
                    headers=headers,
                )
                assert resp.status_code == expected, (bad_path, resp.text)
            assert (tmp_path / "secret.txt").read_text(encoding="utf-8") == "top-secret"
    finally:
        server.shutdown()
        server.server_close()


def test_workspace_rename_keeps_original_if_removing_old_entry_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = tmp_path / "original.md"
    old.write_bytes(b"keep these bytes")

    def fail(*_args: object) -> None:
        raise PermissionError

    monkeypatch.setattr(workspaces, "_unlink_renamed", fail)
    revision = str(workspaces.read_preview(tmp_path, old.name)["revision"])
    with pytest.raises(PermissionError):
        workspaces.rename_file(tmp_path, old.name, "new.md", revision)
    assert old.read_bytes() == b"keep these bytes"
    assert not (tmp_path / "new.md").exists()


def test_workspace_rename_is_bound_to_the_authenticated_profile(
    discord_site: tuple[Server, str, dict[str, str]], tmp_path: Path
) -> None:
    from jarvis_host.webchat.auth import SESSION_COOKIE  # ruff: ignore[import-outside-top-level]

    server, origin, ids = discord_site
    roots = {ids["alice_profile"]: tmp_path / "alice", ids["bob_profile"]: tmp_path / "bob"}
    for root in roots.values():
        root.mkdir()
        (root / "notes.md").write_text(root.name, encoding="utf-8")

    class FakeWorkspaces:
        @staticmethod
        def mount(profile: str) -> Path:
            return roots[profile]

    class FakeSandbox:
        workspaces = FakeWorkspaces()

    server.site.chat.sandbox = cast("Sandbox", FakeSandbox())
    signed_in = {
        name: {"Origin": origin, "Cookie": f"{SESSION_COOKIE}={ids[f'{name}_tok']}"}
        for name in ("alice", "bob")
    }
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        endpoint = "/api/files/rename"
        file = {"path": "notes.md"}
        body = {**file, "name": "renamed.md", "profile": ids["bob_profile"]}
        assert client.post(endpoint, json=body, headers={"Origin": origin}).status_code == 401
        for headers in signed_in.values():
            consent = client.post("/api/consent", json={"version": TERMS_VERSION}, headers=headers)
            assert consent.status_code == 200
        revisions = {
            name: client.get("/api/file", params=file, headers=headers).json()["revision"]
            for name, headers in signed_in.items()
        }
        wrong = client.post(
            endpoint, json={**body, "revision": revisions["bob"]}, headers=signed_in["alice"]
        )
        assert wrong.status_code == 409
        renamed = client.post(
            endpoint, json={**body, "revision": revisions["alice"]}, headers=signed_in["alice"]
        )
        assert renamed.status_code == 200
    assert (roots[ids["bob_profile"]] / "notes.md").read_text(encoding="utf-8") == "bob"
    assert (roots[ids["alice_profile"]] / "renamed.md").read_text(encoding="utf-8") == "alice"


def test_owner_whitelist_manages_testers_tracks_activity_and_protects_owners(
    discord_site: tuple[Server, str, dict[str, str]],
) -> None:
    from jarvis_host.webchat.auth import SESSION_COOKIE  # ruff: ignore[import-outside-top-level]

    server, origin, ids = discord_site
    assert server.site.auth_store is not None
    alice_headers = {"Origin": origin, "Cookie": f"{SESSION_COOKIE}={ids['alice_tok']}"}
    bob_headers = {"Origin": origin, "Cookie": f"{SESSION_COOKIE}={ids['bob_tok']}"}

    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        for headers in (alice_headers, bob_headers):
            consent = client.post("/api/consent", json={"version": TERMS_VERSION}, headers=headers)
            assert consent.status_code == 200
        # Non-owners are denied read & write access to the whitelist.
        assert client.get("/api/access", headers=bob_headers).status_code == 403
        assert (
            client.post(
                "/api/access/allow",
                json={"provider": "google", "account": "new@example.com"},
                headers=bob_headers,
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/access/revoke",
                json={"provider": "discord", "id": "1111"},
                headers=bob_headers,
            ).status_code
            == 403
        )

        # Owner lists accounts with invited/joined/last_seen/last_activity fields.
        entries = client.get("/api/access", headers=alice_headers).json()["entries"]
        alice_row = next(e for e in entries if e["id"] == "1111")
        bob_row = next(e for e in entries if e["id"] == "2222")
        assert alice_row["owner"] is True
        assert alice_row["joined_at"] is not None
        assert alice_row["last_seen_at"] is not None
        assert bob_row["owner"] is False
        assert bob_row["invited_at"] is not None

        # Owner approves a Google tester; email is stored hashed, never plaintext.
        added_body = client.post(
            "/api/access/allow",
            json={"provider": "google", "account": "friend@example.com"},
            headers=alice_headers,
        ).json()
        assert added_body["already_approved"] is False
        assert "friend@example.com" not in json.dumps(added_body)
        pending = next(e for e in added_body["entries"] if e["id"] == added_body["id"])
        assert pending["provider"] == "google"
        assert pending["active"] is False
        assert pending["invited_at"] is not None
        assert pending["joined_at"] is None

        # Re-approving the same account signals already_approved without duplicating rows.
        duplicate = client.post(
            "/api/access/allow",
            json={"provider": "google", "account": "friend@example.com"},
            headers=alice_headers,
        ).json()
        assert duplicate["already_approved"] is True

        # Revoking an unknown email or Discord ID returns 404 instead of silent success.
        assert (
            client.post(
                "/api/access/revoke",
                json={"provider": "google", "id": "missing@example.com"},
                headers=alice_headers,
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/access/revoke",
                json={"provider": "discord", "id": "999999"},
                headers=alice_headers,
            ).status_code
            == 404
        )

        # A secondary Google email linked to the owner's profile inherits owner protection.
        owner_google = client.post(
            "/api/access/allow",
            json={"provider": "google", "account": "alice@example.com"},
            headers=alice_headers,
        ).json()
        # It joins the owner's own row instead of listing them twice.
        owner_google_row = next(e for e in owner_google["entries"] if e["id"] == owner_google["id"])
        assert owner_google_row["owner"] is True
        assert {"provider": "discord", "id": "1111"} in owner_google_row["approvals"]
        assert sum(e["owner"] for e in owner_google["entries"]) == 1
        assert (
            client.post(
                "/api/access/revoke",
                json={"provider": "google", "id": owner_google["id"]},
                headers=alice_headers,
            ).status_code
            == 400
        )

        # Owner cannot revoke themselves or another owner from the browser.
        assert (
            client.post(
                "/api/access/revoke",
                json={"provider": "discord", "id": "1111"},
                headers=alice_headers,
            ).status_code
            == 400
        )

        # Owner revokes Bob: Bob's session ends immediately.
        revoked = client.post(
            "/api/access/revoke",
            json={"provider": "discord", "id": "2222"},
            headers=alice_headers,
        )
        assert revoked.status_code == 200
        assert all(e["id"] != "2222" for e in revoked.json()["entries"])
        assert client.get("/api/chats", headers=bob_headers).status_code == 401


def test_web_profile_and_prompt_use_the_workspace_personality(tmp_path: Path) -> None:
    from jarvis_host import personaprompt  # ruff: ignore[import-outside-top-level]
    from jarvis_host.webchat.profile import change, preferences  # ruff: ignore[import-outside-top-level]

    root = tmp_path / "profile"
    root.mkdir()
    default = preferences(root)["personality"]
    assert isinstance(default, str)
    assert default != Config().persona.personality
    assert default == personaprompt.WEB_PERSONALITY
    assert default in personaprompt.persona_block(Config().persona, described=True)
    assert default not in personaprompt.persona_block(Config().persona)
    change(root, {"voice": "kokoro:af_heart"})
    assert preferences(root)["personality"] == default
    change(root, {"personality": ""})
    blank = preferences(root)["personality"]
    assert isinstance(blank, str)
    assert not blank


def test_profile_change_accepts_4000_char_personality_and_keeps_jarvis_name(
    tmp_path: Path,
) -> None:
    from jarvis_host.webchat.profile import change, preferences  # ruff: ignore[import-outside-top-level]

    root = tmp_path / "profile"
    root.mkdir()
    long_personality = "p" * 4000
    change(
        root,
        {
            "name": "NotJarvis",
            "personality": long_personality,
            "voice": "kokoro:af_heart",
        },
    )
    saved = preferences(root)
    assert saved["name"] == "Jarvis"
    assert saved["personality"] == long_personality
    assert saved["voice"] == "kokoro:af_heart"

    with pytest.raises(ValueError, match="Invalid personality"):
        change(root, {"personality": "p" * 4001, "voice": "kokoro:af_heart"})


@pytest.mark.parametrize(
    ("answers", "here", "state"),
    [(True, False, "available"), (False, True, "unavailable"), (False, False, "unavailable")],
)
def test_speech_to_text_is_unavailable_without_its_server(
    monkeypatch: pytest.MonkeyPatch,
    speech_maker: SpeechMaker,
    *,
    answers: bool,
    here: bool,
    state: str,
) -> None:
    monkeypatch.setattr(SpeechServer, "answers", lambda _self: answers)
    monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/voxtype" if here else None)
    cfg = Config(audio=AudioConfig(speech_server="http://100.64.0.1:8178"))
    assert speech_maker(cfg).hearing() == state


@pytest.mark.parametrize(
    ("status", "state"),
    [
        (ModelStatus(reachable=True, latency_ms=1, state="loaded"), "available"),
        (ModelStatus(reachable=True, latency_ms=1, state="loading"), "degraded"),
        (ModelStatus(reachable=True, latency_ms=1, state="unloaded"), "unavailable"),
        (ModelStatus(reachable=True, latency_ms=1, state="failed"), "unavailable"),
        (ModelStatus(reachable=False, latency_ms=1), "unavailable"),
    ],
)
def test_the_model_service_follows_the_model(
    monkeypatch: pytest.MonkeyPatch, status: ModelStatus, state: str
) -> None:
    chat = ChatService(_model())
    monkeypatch.setattr(ChatService, "model_status", lambda _self: status)
    assert ServiceMonitor().report(chat)[1] == {"id": "model", "state": state}


def test_a_line_for_the_model_is_degraded_performance(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = ModelStatus(reachable=True, latency_ms=1, state="loaded")
    monkeypatch.setattr(ChatService, "model_status", lambda _self: loaded)
    monkeypatch.setattr(ChatService, "line", lambda _self, _profile: {"waiting": 2})
    report = ServiceMonitor().report(ChatService(_model()))
    assert report[1] == {"id": "model", "state": "degraded"}


def test_services_elsewhere_are_asked_once_in_a_while(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [0.0]
    asked: list[int] = []
    monkeypatch.setattr(Searxng, "answers", lambda _self: asked.append(1) or True)
    monitor = ServiceMonitor("http://127.0.0.1:8888", clock=lambda: now[0])
    chat = ChatService(_model())
    for at in (0.0, 14.0, 15.0):
        now[0] = at
        assert {"id": "search", "state": "available"} in monitor.report(chat)
    assert len(asked) == 2


def _send_spoken(tmp_path: Path, **options: object) -> tuple[list[dict[str, object]], list[str]]:
    """Send one spoken request whose reply is two sentences; return its audio events and pieces.

    `options` go into the request's body beside the message (`audio`, the format the page plays).
    """
    from jarvis.model import Delta, ModelStatus  # ruff: ignore[import-outside-top-level]

    spoken_pieces: list[str] = []

    class _MultiSentenceModel:
        @staticmethod
        def probe() -> ModelStatus:
            return ModelStatus(reachable=True, state="loaded", latency_ms=1, name="fixture-model")

        @staticmethod
        def chat(
            _messages: list[dict[str, object]],
            _tools: list[dict[str, object]],
            *,
            on_delta: Callable[[Delta], None] | None = None,
            **_kwargs: object,
        ) -> dict[str, object]:
            text = "First sentence here. Second sentence follows."
            if on_delta is not None:
                for chunk in ("First sentence here. ", "Second sentence follows."):
                    on_delta(Delta(text=chunk))
            return {"content": text}

    speech = Speech(
        Config(),
        speaker=lambda _v, piece: spoken_pieces.append(piece) or _recording(),
    )
    server = Server(
        0,
        Site(
            "http://127.0.0.1",
            tmp_path,
            ChatService(cast("StrataModel", _MultiSentenceModel()), speech=speech),
        ),
    )
    port = server.server_address[1]
    origin = f"http://127.0.0.1:{port}"
    server.site = replace(server.site, origin=origin)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        _consent(origin)
        body = json.dumps({"message": "Hi", "request": "f" * 32, "speak": True, **options}).encode()
        status, _, raw = _call(origin, "POST", "/api/send", body)
        assert status == 200
        events = [json.loads(line) for line in raw.splitlines()]
        return [e for e in events if e.get("type") == "audio"], spoken_pieces
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_send_streams_tts_audio_chunks_as_sentences_arrive(tmp_path: Path) -> None:
    audio_events, spoken_pieces = _send_spoken(tmp_path)

    assert [e["seq"] for e in audio_events] == [0, 1]
    assert spoken_pieces == ["First sentence here.", "Second sentence follows."]


# A stand-in for FFmpeg encoding Opus: what it writes to standard output is the encoded audio.
_OPUS_FFMPEG = "printf 'OggS opus'"


def test_a_page_that_plays_opus_hears_the_reply_spoken_as_opus(
    tmp_path: Path, stub_program: Callable[..., Path]
) -> None:
    # The page plays reply speech as it streams; WAV is many times the size of the words, and on a
    # slow link it fell behind and held the reply's text back with it.
    stub_program("ffmpeg", script=_OPUS_FFMPEG)

    audio_events, _ = _send_spoken(tmp_path, audio="opus")

    assert [e["mime"] for e in audio_events] == ["audio/ogg; codecs=opus"] * 2
    assert {base64.b64decode(str(e["data"])) for e in audio_events} == {b"OggS opus"}


def test_a_page_that_plays_no_opus_hears_wav_and_so_does_one_without_ffmpeg(
    tmp_path: Path, stub_program: Callable[..., Path]
) -> None:
    audio_events, _ = _send_spoken(tmp_path / "no-opus")
    assert [e["mime"] for e in audio_events] == ["audio/wav"] * 2

    audio_events, _ = _send_spoken(tmp_path / "no-ffmpeg", audio="opus")
    assert [e["mime"] for e in audio_events] == ["audio/wav"] * 2  # nothing to encode with

    stub_program("ffmpeg", code=1)
    audio_events, _ = _send_spoken(tmp_path / "failed", audio="opus")
    assert [e["mime"] for e in audio_events] == ["audio/wav"] * 2


def test_the_page_that_sends_a_request_hears_audio_spoken_before_it_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The run may speak before the request's page starts reading its events: on a busy machine,
    # or with a fast model. Audio is never kept for later, so the page must follow from the start.
    start_run = ChatService.start_run

    def run_to_its_end(service: ChatService, *args: object, **kwargs: object) -> Run:
        run = start_run(service, *args, **kwargs)  # ty: ignore[invalid-argument-type]
        until = time.monotonic() + 10
        while not run.closed and time.monotonic() < until:
            time.sleep(0.01)
        return run

    monkeypatch.setattr(ChatService, "start_run", run_to_its_end)

    audio_events, _ = _send_spoken(tmp_path)

    assert [e["seq"] for e in audio_events] == [0, 1]


def test_worker_events_sanitizes_and_relays_step_events() -> None:
    from jarvis_host.webchat.sandbox import WorkerEvents, clean_step  # ruff: ignore[import-outside-top-level]

    assert clean_step({"kind": "invalid", "label": "Hi"}) is None
    assert clean_step({"kind": "tool", "label": "   "}) is None
    received: list[dict[str, object]] = []
    events = WorkerEvents(lambda _d: None, {}, None, step=received.append)
    assert (
        events.accept(json.dumps({"step": {"kind": "tool", "label": "Reading a page"}}).encode())
        is None
    )
    assert received == []
    assert clean_step("not-a-dict") is None
    assert clean_step(
        {
            "kind": "progress",
            "label": "Thinking",
            "ok": True,
            "tokens": "120",
            "rate": "60 tok/s",
            "step": 1,
        }
    ) == {
        "kind": "progress",
        "label": "Thinking",
        "tokens": "120",
        "rate": "60 tok/s",
        "step": 1,
    }
    assert clean_step(
        {"kind": "progress", "label": "private text", "tokens": "private", "rate": "format"}
    ) == {"kind": "progress", "label": "Preparing an action"}
    assert clean_step({"kind": "status", "label": "private"}) == {
        "kind": "status",
        "label": "Compacting the conversation",
    }
    assert clean_step({"kind": "status", "label": "Compacting the run's notes"}) == {
        "kind": "status",
        "label": "Compacting the run's notes",
    }


def test_stream_speaker_speaks_a_new_answer_from_its_start_and_keeps_only_it(
    tmp_path: Path,
) -> None:
    from jarvis.transcript import new_session_id  # ruff: ignore[import-outside-top-level]
    from jarvis_host.webchat.speech import StreamSpeaker  # ruff: ignore[import-outside-top-level]

    root = tmp_path / "profile"
    root.mkdir()
    session = new_session_id()
    said: list[str] = []
    first = threading.Event()
    kept: list[tuple[str, bytes]] = []

    class _Recorder(Speech):
        @override
        def say_piece(
            self, root: Path, text: str, *, stopped: Callable[[], bool] | None = None
        ) -> tuple[bytes, bytes | None, int]:
            del root, stopped
            said.append(text)
            first.set()
            pcm = np.full(len(text) * 10, len(said), dtype=np.int16).tobytes()
            return wav_bytes(pcm, 24000), pcm, 24000

        @override
        def keep_reply(self, root: Path, session: str, text: str, data: bytes) -> None:
            del root, session
            kept.append((text, data))

    speaker = StreamSpeaker(_Recorder(Config()), root, session, lambda: False, None)
    speaker.feed("Let me look that up. ")  # a step's words before it searched
    assert first.wait(5)
    final = "The answer is forty-two. It is final."
    speaker.feed("The answer is forty-two. ")  # the next step's answer starts over
    speaker.feed(final)
    speaker.finish(final)
    assert said == ["Let me look that up.", "The answer is forty-two.", "It is final."]
    ((text, data),) = kept
    assert text == final
    with wave.open(io.BytesIO(data)) as wav:
        frames = wav.readframes(wav.getnframes())
    marks = set(np.frombuffer(frames, dtype=np.int16).tolist())
    assert 1 not in marks  # the set-aside words are not in the kept reply
    assert {2, 3} <= marks


def test_stream_speaker_handles_fences_clauses_caching_errors_and_abort(tmp_path: Path) -> None:

    from jarvis.transcript import new_session_id  # ruff: ignore[import-outside-top-level]
    from jarvis_host.webchat.speech import (  # ruff: ignore[import-outside-top-level]
        SpeechError,
        StreamSpeaker,
    )

    root = tmp_path / "profile"
    root.mkdir()
    session = new_session_id()
    emitted: list[tuple[int, bytes]] = []
    pcm_chunk = bytes(480)

    from typing import override  # ruff: ignore[import-outside-top-level]

    class _PcmSpeech(Speech):
        @override
        def say_piece(
            self, root: Path, text: str, *, stopped: Callable[[], bool] | None = None
        ) -> tuple[bytes, bytes | None, int]:
            del root, text, stopped
            return wav_bytes(pcm_chunk, 24000), pcm_chunk, 24000

    speech = _PcmSpeech(Config())
    speaker = StreamSpeaker(
        speech, root, session, lambda: False, lambda s, b: emitted.append((s, b))
    )
    # Unclosed code fence holds back speaking past the fence until closed.
    speaker.feed("Intro clause with enough words, then more.\n```python\nprint('hi')")
    speaker.feed("Intro clause with enough words, then more.\n```python\nprint('hi')\n```\nDone.")
    speaker.finish("Intro clause with enough words, then more.\n```python\nprint('hi')\n```\nDone.")
    assert len(emitted) >= 2
    assert (speech_folder(root) / session).is_dir()

    # A draft that starts over is a new answer: it is spoken too, from its start.
    emitted2: list[tuple[int, bytes]] = []
    speaker2 = StreamSpeaker(
        speech, root, session, lambda: False, lambda s, b: emitted2.append((s, b))
    )
    speaker2.feed("First sentence. ")
    deadline = time.monotonic() + 5
    while not emitted2 and time.monotonic() < deadline:  # heard before the draft starts over
        time.sleep(0.01)
    speaker2.feed("Completely different text")
    speaker2.finish("Completely different text")
    assert len(emitted2) == 2

    # Error in say_piece stops cleanly without raising.
    class _FailingSpeech(Speech):
        @override
        def say_piece(
            self, root: Path, text: str, *, stopped: Callable[[], bool] | None = None
        ) -> tuple[bytes, bytes | None, int]:
            del root, text, stopped
            raise SpeechError

    err_speaker = StreamSpeaker(
        _FailingSpeech(Config()), root, session, lambda: False, lambda _s, _b: None
    )
    err_speaker.feed("One sentence. ")
    err_speaker.finish("One sentence. Two.")

    # Abort stops cleanly when cancelled.
    cancelled = threading.Event()
    abort_speaker = StreamSpeaker(speech, root, session, cancelled.is_set, lambda _s, _b: None)
    abort_speaker.feed("Wait here. ")
    cancelled.set()
    abort_speaker.abort()

    # Warm returns None when speaker stub is set or no voice files exist.
    assert Speech(Config(data_dir=tmp_path)).warm() is None
    assert Speech(Config(), speaker=lambda _v, _t: b"x").warm() is None


def test_speech_warm_mixed_rates_and_reply_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, speech_maker: SpeechMaker
) -> None:
    from typing import override  # ruff: ignore[import-outside-top-level]

    from jarvis.transcript import new_session_id  # ruff: ignore[import-outside-top-level]
    from jarvis_host.webchat.speech import (  # ruff: ignore[import-outside-top-level]
        SpeechError,
        StreamSpeaker,
    )

    root = tmp_path / "profile"
    root.mkdir()
    session = new_session_id()
    pcm_chunk = bytes(480)

    (tmp_path / "voices" / "kokoro").mkdir(parents=True)
    (tmp_path / "voices" / "bluetts").mkdir(parents=True)
    warmed: list[str] = []

    def load(_self: object, _cfg: object, setting: str, *_args: object) -> object:
        warmed.append(setting)
        return object()

    monkeypatch.setattr(VoiceBank, "get", load)
    warm_thread = speech_maker(Config(data_dir=tmp_path)).warm()
    assert warm_thread is not None
    assert wait_until(lambda: len(warmed) == 2)
    assert any(v.startswith("kokoro:") for v in warmed)
    assert any(v.startswith("bluetts:") for v in warmed)

    with pytest.raises(SpeechError):
        Speech(Config(), speaker=lambda _v, _t: b"").say_piece(root, "Hello.")

    rates = iter((24000, 44100))

    class _MixedSpeech(Speech):
        @override
        def say_piece(
            self, root: Path, text: str, *, stopped: Callable[[], bool] | None = None
        ) -> tuple[bytes, bytes | None, int]:
            del root, text, stopped
            rate = next(rates, 24000)
            return wav_bytes(pcm_chunk, rate), pcm_chunk, rate

    def _boom(_seq: int, _wav: bytes) -> None:
        raise OSError

    mixed_speech = _MixedSpeech(Config())
    boom_speaker = StreamSpeaker(mixed_speech, root, session, lambda: False, _boom)
    boom_speaker.feed("First sentence. ")
    boom_speaker.finish("First sentence. Second.")

    mixed = StreamSpeaker(mixed_speech, root, session, lambda: False, lambda _s, _b: None)
    mixed.feed("First sentence. Second sentence. ")
    mixed.finish("First sentence. Second sentence.")

    mixed_speech.keep_reply(root, "not-a-session", "hi", b"123")
    mixed_speech.keep_reply(root, session, "hi", b"")

    from jarvis.model import ModelStatus  # ruff: ignore[import-outside-top-level]
    from jarvis_host.webchat.store import Chats  # ruff: ignore[import-outside-top-level]

    class _EmptyModel:
        @staticmethod
        def probe() -> ModelStatus:
            return ModelStatus(reachable=True, state="loaded", latency_ms=1, name="fixture-model")

        @staticmethod
        def chat(*_args: object, **_kwargs: object) -> dict[str, object]:
            return {"content": "   "}

    svc = ChatService(cast("StrataModel", _EmptyModel()), speech=mixed_speech)
    chats = Chats(root / "chat.sqlite3")
    events_out: list[str] = []
    svc.reply(chats, None, "Hi", lambda: False, lambda k, **_kw: events_out.append(k), speak=True)
    svc.reply(chats, None, "Hi", lambda: True, lambda k, **_kw: events_out.append(k), speak=True)
    assert "error" in events_out
    assert "stopped" in events_out


def test_speech_say_piece_uses_kokoro_and_bluetts_direct_synthesis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, speech_maker: SpeechMaker
) -> None:
    from jarvis_host.webchat.speech import SpeechError  # ruff: ignore[import-outside-top-level]

    root = tmp_path / "profile"
    root.mkdir()
    out = [np.arange(240, dtype=np.int16)]

    class _Voice:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        @staticmethod
        def pieces(_text: str, _between: object) -> Iterator[np.ndarray]:
            yield from out

    monkeypatch.setattr("jarvis_host.kokoro.Kokoro", _Voice)
    monkeypatch.setattr("jarvis_host.bluetts.BlueTTS", _Voice)
    speech = speech_maker(Config(data_dir=tmp_path))
    wav, pcm, rate = speech.say_piece(root, "Hello world.")
    assert wav.startswith(b"RIFF")
    assert pcm == out[0].tobytes()
    assert rate == 24000

    out[:] = [np.zeros(0, dtype=np.int16)]
    with pytest.raises(SpeechError):
        speech.say_piece(root, "Hello world.")

    from jarvis_host import voices  # ruff: ignore[import-outside-top-level]
    from jarvis_host.webchat.profile import change  # ruff: ignore[import-outside-top-level]

    change(root, {"name": "Jarvis", "personality": "", "voice": voices.BLUETTS_VOICES[0].setting})
    out[:] = [np.arange(240, dtype=np.int16), np.arange(9, dtype=np.int16)]
    wav_b, pcm_b, rate_b = speech.say_piece(root, "Hello world.")
    assert wav_b.startswith(b"RIFF")
    assert pcm_b == b"".join(piece.tobytes() for piece in out)
    assert rate_b == 44100

    out[:] = []
    with pytest.raises(SpeechError):
        speech.say_piece(root, "Hello world.")


def test_archive_orphan_transcripts_hides_previously_deleted_chats(tmp_path: Path) -> None:
    from jarvis.transcript import new_session_id  # ruff: ignore[import-outside-top-level]

    root = tmp_path / "profile"
    chats = Chats(root / "chat.sqlite3")
    active_session = new_session_id()
    orphan_session = new_session_id()
    current_session = new_session_id()
    chats.add("a" * 32, "Keep", "hi", "hello", 1, session=active_session)
    folder = transcript_folder(root)
    folder.mkdir(parents=True, exist_ok=True)
    for sid in (active_session, orphan_session, current_session):
        (folder / f"{sid}.jsonl").write_text("{}\n", encoding="utf-8")
    (folder / "not-a-session.jsonl").write_text("{}\n", encoding="utf-8")

    moved = chats.archive_orphan_transcripts(keep=current_session)
    assert moved == 1
    assert (folder / f"{active_session}.jsonl").is_file()
    assert (folder / f"{current_session}.jsonl").is_file()
    assert (folder / "not-a-session.jsonl").is_file()
    assert not (folder / f"{orphan_session}.jsonl").exists()
    assert (folder / "deleted" / f"{orphan_session}.jsonl").is_file()

    # delete_many also archives transcripts of deleted chats.
    assert chats.delete_many(["a" * 32]) == ["a" * 32]
    assert not (folder / f"{active_session}.jsonl").exists()
    assert (folder / "deleted" / f"{active_session}.jsonl").is_file()


def test_send_streams_step_events_with_kind_field_over_http(tmp_path: Path) -> None:
    from typing import Any  # ruff: ignore[import-outside-top-level]

    from jarvis_host.webchat.sandbox import WorkerEvents  # ruff: ignore[import-outside-top-level]

    class _StepSandbox:
        @staticmethod
        def reply(
            *_args: object,
            step: Callable[[dict[str, object]], None] | None = None,
            draft: Callable[[str], None] | None = None,
            **_kwargs: object,
        ) -> str:
            if step is not None:
                worker = WorkerEvents(lambda _d: None, None, None, step=step)
                for event in (
                    {"kind": "progress", "label": "Thinking", "tokens": "12"},
                    {"kind": "tool", "op": "web_read", "step_id": 1, "detail": "docs.example.org"},
                    {"kind": "tool_done", "step_id": 1, "outcome": "done"},
                    {"kind": "tool", "op": "web_read", "step_id": 2, "detail": "example.org"},
                    {"kind": "tool_done", "step_id": 2, "outcome": "failed"},
                ):
                    worker.accept(json.dumps({"step": event}).encode())
            if draft is not None:
                draft("Sunny today.")
            return "Sunny today."

    service = ChatService(_model(), sandbox=cast("Any", _StepSandbox()))
    server, origin = _consented_site(tmp_path, service)
    try:
        body = json.dumps({"message": "Weather?", "request": "c" * 32}).encode()
        status, _, raw = _call(origin, "POST", "/api/send", body)
        assert status == 200
        events = [json.loads(line) for line in raw.splitlines()]
        step_events = [e for e in events if e.get("type") == "step"]
        assert [(evt["kind"], evt.get("step_id"), evt.get("outcome")) for evt in step_events] == [
            ("progress", None, None),
            ("tool", 1, None),
            ("tool_done", 1, "done"),
            ("tool", 2, None),
            ("tool_done", 2, "failed"),
        ]
        assert any(e.get("type") == "done" and e.get("text") == "Sunny today." for e in events)
        chat = next(e["id"] for e in events if e["type"] == "started")
        status, _, detail = _call(origin, "GET", f"/api/chat?chat={chat}")
        assert status == 200
        assert json.loads(detail)["messages"][-1]["steps"] == [
            {
                "step_id": 1,
                "action": "page",
                "status": "done",
                "label": "Reading a web page",
                "detail": "docs.example.org",
            },
            {
                "step_id": 2,
                "action": "page",
                "status": "failed",
                "label": "Reading a web page",
                "detail": "example.org",
            },
        ]
    finally:
        server.shutdown()
        server.server_close()


def test_worker_step_hooks_emit_tool_and_progress_events() -> None:
    from jarvis.agent import CallShown, Progress  # ruff: ignore[import-outside-top-level]
    from jarvis_host.webchat.worker import build_hooks  # ruff: ignore[import-outside-top-level]

    steps: list[dict[str, object]] = []
    hooks = build_hooks(lambda _t: None, None, steps.append)
    assert hooks.recorded is not None
    assert hooks.progress is not None
    assert hooks.call_shown is not None
    assert hooks.thought is not None
    hooks.progress(Progress(doing="thinking", tokens=120, seconds=2.0, step=1))
    hooks.thought("Search for it.")
    hooks.call_shown(CallShown("web_search", {"query": "weather"}, "a"))
    hooks.recorded({"event": "tool_call", "op": "web_search", "action": "a"})
    hooks.recorded({"event": "tool_call", "op": "web_search", "verdict": "deny"})
    hooks.call_shown(CallShown("web_search", {}, "a", "Sunny, 21 °C", ok=True))
    hooks.recorded({"event": "tool_result", "op": "web_search", "action": "a", "ok": True})
    hooks.recorded({"event": "tool_failed", "op": "web_read", "ok": False})
    hooks.recorded({"event": "memory_summarizing", "turns": 4})
    hooks.recorded({"event": "memory_summarized", "turns": 4})  # done: the page's line ends
    hooks.recorded({"event": "request_compacting", "before": 9000})
    hooks.progress(Progress(doing="reply", tokens=50, seconds=1.0, step=1))
    done = steps[5]
    assert isinstance(done.pop("seconds"), float)
    assert steps == [
        {"kind": "progress", "label": "Thinking", "tokens": "120", "rate": "60 tok/s", "step": 1},
        {"kind": "thought", "step_id": 1, "text": "Search for it.", "seconds": 2.0},
        {
            "kind": "tool",
            "op": "web_search",
            "action": "search",
            "step_id": 2,
            "label": "Searching the web",
            "name": "Search",
            "call": '"weather"',
            "input": "query: weather",
        },
        {
            "kind": "tool",
            "op": "web_search",
            "action": "search",
            "step_id": 3,
            "label": "Searching the web",
            "name": "Search",
            "outcome": "blocked",
        },
        {
            "kind": "tool_detail",
            "step_id": 2,
            "summary": "Sunny, 21 °C",
            "output": "Sunny, 21 °C",
        },
        {"kind": "tool_done", "step_id": 2, "outcome": "done", "ok": True, "label": "Thinking"},
        {"kind": "status", "label": "Compacting the conversation"},
        {"kind": "status", "label": "Compacting the run's notes"},
    ]


def test_send_rejects_non_boolean_speak_option(site: tuple[Server, str]) -> None:
    _, origin = site
    _consent(origin)
    body = json.dumps({"message": "Hi", "request": "a" * 32, "speak": "yes"}).encode()
    status, _, _ = _call(origin, "POST", "/api/send", body)
    assert status == 400


class _KeptSpeech(Speech):
    """Speaks each streamed piece as silence and counts a whole reply spoken outside a stream."""

    def __init__(self, cfg: Config, release: threading.Event | None = None) -> None:
        super().__init__(cfg)
        self.release = release
        self.pieces: list[str] = []
        self.whole: list[str] = []

    @override
    def can_speak(self) -> bool:
        return True

    @override
    def say_piece(
        self, root: Path, text: str, *, stopped: Callable[[], bool] | None = None
    ) -> tuple[bytes, bytes | None, int]:
        del root, stopped
        if self.release is not None:
            assert self.release.wait(10)
        self.pieces.append(text)
        pcm = bytes(480)
        return wav_bytes(pcm, 24_000), pcm, 24_000

    @override
    def _synthesize(
        self,
        setting: str,
        text: str,
        *,
        fallback: str = "",
        stopped: Callable[[], bool] | None = None,
    ) -> bytes:
        del setting, fallback, stopped
        self.whole.append(text)
        return wav_bytes(bytes(480), 24_000)


def test_a_reply_is_spoken_and_kept_as_it_streams_with_speak_off(tmp_path: Path) -> None:
    speech = _KeptSpeech(Config())
    service = ChatService(_model(), speech=speech)
    root = tmp_path / "profile"
    root.mkdir()
    chats = Chats(root / "chat.sqlite3")
    events: list[tuple[str, dict[str, object]]] = []
    service.reply(chats, None, "Hi", lambda: False, lambda kind, **kw: events.append((kind, kw)))
    kinds = [kind for kind, _ in events]
    assert "done" in kinds
    assert "audio" not in kinds
    key = next(str(kw["id"]) for kind, kw in events if kind == "started")
    session = chats.session(key)
    played = speech.say(root, session, "Ready.")
    (kept,) = (speech_folder(root) / session).glob("reply-*.wav")
    assert played == kept.read_bytes()
    assert speech.pieces == ["Ready."]
    assert speech.whole == []


def test_playing_a_reply_still_being_spoken_waits_for_it_instead_of_speaking_it_again(
    tmp_path: Path,
) -> None:
    from jarvis.transcript import new_session_id  # ruff: ignore[import-outside-top-level]
    from jarvis_host.webchat.speech import StreamSpeaker  # ruff: ignore[import-outside-top-level]

    release = threading.Event()
    speech = _KeptSpeech(Config(), release)
    root = tmp_path / "profile"
    root.mkdir()
    session = new_session_id()
    stream = StreamSpeaker(speech, root, session, lambda: False, None)
    stream.feed("First sentence. ")
    played: list[bytes] = []
    player = threading.Thread(target=lambda: played.append(speech.say(root, session, "First.")))
    player.start()
    player.join(1.0)
    assert player.is_alive()
    release.set()
    stream.finish("First.")
    player.join(10)
    (kept,) = (speech_folder(root) / session).glob("reply-*.wav")
    assert played == [kept.read_bytes()]
    assert speech.whole == []


def test_a_reply_with_speak_off_ends_its_turn_before_its_speech_is_done(tmp_path: Path) -> None:
    release = threading.Event()
    speech = _KeptSpeech(Config(), release)
    service = ChatService(_model(), speech=speech)
    root = tmp_path / "profile"
    root.mkdir()
    chats = Chats(root / "chat.sqlite3")
    events: list[tuple[str, dict[str, object]]] = []
    turn = threading.Thread(
        target=service.reply,
        args=(chats, None, "Hi", lambda: False, lambda kind, **kw: events.append((kind, kw))),
    )
    turn.start()
    turn.join(10)
    assert not turn.is_alive()
    assert speech.pieces == []
    release.set()
    key = next(str(kw["id"]) for kind, kw in events if kind == "started")
    speech.say(root, chats.session(key), "Ready.")
    assert speech.pieces == ["Ready."]
    assert speech.whole == []


def test_a_spoken_reply_frees_the_model_and_still_sends_its_last_sentences(tmp_path: Path) -> None:
    release = threading.Event()
    speech = _KeptSpeech(Config(), release)
    service = ChatService(_model(), speech=speech)
    root = tmp_path / "profile"
    root.mkdir()
    chats = Chats(root / "chat.sqlite3")
    kinds: list[str] = []
    speaking = service.reply(
        chats, None, "Hi", lambda: False, lambda kind, **_kw: kinds.append(kind), speak=True
    )
    assert speaking is not None
    assert "done" in kinds
    assert "audio" not in kinds
    release.set()
    speaking.join(10)
    assert kinds.index("audio") > kinds.index("done")


class _GatedSpeech(_KeptSpeech):
    """Speaks each piece only once the test lets that piece through."""

    def __init__(self, cfg: Config) -> None:
        super().__init__(cfg)
        self.gates: list[threading.Event] = [threading.Event() for _ in range(8)]

    @override
    def say_piece(
        self, root: Path, text: str, *, stopped: Callable[[], bool] | None = None
    ) -> tuple[bytes, bytes | None, int]:
        del root, stopped
        assert self.gates[len(self.pieces)].wait(10)
        self.pieces.append(text)
        pcm = np.full(240, len(self.pieces), np.int16).tobytes()
        return wav_bytes(pcm, 24_000), pcm, 24_000


def _mark(wav: bytes) -> set[int]:
    with wave.open(io.BytesIO(wav)) as kept:
        return set(np.frombuffer(kept.readframes(kept.getnframes()), dtype=np.int16).tolist())


def test_playing_a_reply_still_being_spoken_starts_with_what_is_spoken_already(
    tmp_path: Path,
) -> None:
    from jarvis.transcript import new_session_id  # ruff: ignore[import-outside-top-level]
    from jarvis_host.webchat.speech import StreamSpeaker  # ruff: ignore[import-outside-top-level]

    speech = _GatedSpeech(Config())
    root = tmp_path / "profile"
    root.mkdir()
    session = new_session_id()
    final = "First sentence here. Second sentence here."
    stream = StreamSpeaker(speech, root, session, lambda: False, None)
    stream.feed(final)
    speech.gates[0].set()
    finishing = stream.finish_later(final)
    heard = speech.say_pieces(root, session, final)
    assert _mark(next(heard)) == {1}  # the first piece plays while the second is still being made
    assert speech.pieces == ["First sentence here."]
    speech.gates[1].set()
    assert _mark(next(heard)) == {2}
    assert list(heard) == []
    finishing.join(10)
    (kept,) = (speech_folder(root) / session).glob("reply-*.wav")
    assert list(speech.say_pieces(root, session, final)) == [kept.read_bytes()]
    assert speech.whole == []


def test_a_reply_not_kept_is_spoken_piece_by_piece_then_kept(tmp_path: Path) -> None:
    from jarvis.transcript import new_session_id  # ruff: ignore[import-outside-top-level]

    speech = _GatedSpeech(Config())
    for gate in speech.gates:
        gate.set()
    root = tmp_path / "profile"
    root.mkdir()
    session = new_session_id()
    pieces = list(speech.say_pieces(root, session, "One thing first. Then another one."))
    assert [_mark(piece) for piece in pieces] == [{1}, {2}]
    (kept,) = (speech_folder(root) / session).glob("reply-*.wav")
    assert _mark(kept.read_bytes()) == {0, 1, 2}  # both pieces, with the pause between them
    assert list(speech.say_pieces(root, session, "One thing first. Then another one.")) == [
        kept.read_bytes()
    ]
    assert speech.whole == []


def test_opening_a_quiet_chat_restores_its_transcript(site: tuple[Server, str]) -> None:
    from jarvis.transcript import (  # ruff: ignore[import-outside-top-level]
        COLD_SUFFIX,
        Transcript,
        freeze_transcript,
    )

    server, origin = site
    _consent(origin)
    root = server.site.root / "profiles" / "local"
    chats = Chats(root / "chat.sqlite3")
    chats.add("c" * 32, "Old", "Hi", "Hello", 1)
    session = chats.session("c" * 32)
    Transcript(transcript_folder(root), "web").reply(session, "Hello", seconds=1.0)
    kept = transcript_folder(root) / f"{session}.jsonl"
    assert freeze_transcript(kept)
    status, _, _ = _call(origin, "GET", f"/api/chat?chat={'c' * 32}")
    assert status == 200
    assert kept.exists()
    assert not kept.with_name(f"{session}{COLD_SUFFIX}").exists()


def test_site_offers_one_installer_for_the_gateway_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = runpy.run_path(str(Path(__file__).parents[1] / "tools" / "webchat_site.py"))
    page, api = "https://chat.example.com", "https://api.example.com"
    client = tmp_path / "fixtures"
    client.mkdir()
    pins = {}
    for target in tool["TARGETS"]:
        binary = f"JARVIS-WEB:42:{target}:{page};".encode()
        pins[target] = hashlib.sha256(binary).hexdigest()
        name = f"jarvis-{target}" + (".exe" if target.endswith("-msvc") else "")
        (client / name).write_bytes(binary)
    for template in tool["CLIENT"].glob("*.in"):
        (client / template.name).write_bytes(template.read_bytes())
    (client / "sha256.json").write_text(json.dumps(pins))
    monkeypatch.setitem(tool["build"].__globals__, "CLIENT", client)
    tool["build"](api, tmp_path, page=page, client_dir=client)
    assert len(list((tmp_path / "cli").glob("*/*"))) == 6
    assert json.loads((tmp_path / "cli/release.json").read_text()) == {"build": 42, "sha256": pins}
    for target, digest in pins.items():
        suffix = "ps1" if target.endswith("-msvc") else "sh"
        assert digest in (tmp_path / f"install.{suffix}").read_text()
    with pytest.raises(ValueError, match="release identity"):
        tool["build"](api, tmp_path / "other", page="https://other.example.com", client_dir=client)
    monkeypatch.setitem(
        tool["build"].__globals__, "_binary", lambda _page, path: (tmp_path / path).read_bytes()
    )
    tool["build"](api, tmp_path / "rebuilt", page=page)
    next(client.glob("jarvis-*")).write_bytes(b"wrong")
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        tool["build"](api, tmp_path / "bad", page=page, client_dir=client)
    assert f'name="jarvis-install" content="{page}"' in (tmp_path / "index.html").read_text()
    assert not list(tmp_path.rglob("jarvis-*.whl"))
    assert not (tmp_path / "cli" / "latest.json").exists()
    for script in ("install.sh", "install.ps1"):
        installer = (tmp_path / script).read_text()
        assert api in installer
        assert page in installer
        assert "jarvis-rs" not in installer
        assert "cargo install" not in installer
        assert "@@" not in installer
        assert "sha256" in installer.lower()
    unix = (tmp_path / "install.sh").read_text()
    assert unix.index('mv -f "${work}/pending"') < unix.index('mv -f "${work}/jarvis"')
    windows = (tmp_path / "install.ps1").read_text()
    assert windows.index("Move-Item -LiteralPath $tempReceipt") < windows.index(
        "Move-Item -LiteralPath $tmp "
    )
    assert windows.index("Move-Item -LiteralPath $previous") < windows.index("Invoke-WebRequest")
    assert "ReparsePoint" in windows
    assert "Set-Content -LiteralPath $receipt " not in windows
    assert "Move-Item -LiteralPath $tempReceipt -Destination $receipt" in windows
    for bad in ("https://example.com';echo", "https://example.com/other", "https://a\nls"):
        with pytest.raises(ValueError, match="HTTPS origin"):
            tool["build"](api, tmp_path, page=bad)


def test_workspace_browser_upload_preserves_document_bytes_and_refuses_overwrite(
    tmp_path: Path,
) -> None:
    server, origin = _workspace_fixture(tmp_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    headers = {"Origin": origin}
    path = "forms/test.pdf"
    data = b"%PDF-1.4" + bytes(256 * 1024)
    body = {
        "version": 2,
        "path": path,
        "encoding": "base64",
        "content": base64.b64encode(data).decode(),
    }
    try:
        with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
            route = "/api/files/create"
            client.post(
                "/api/consent", json={"version": TERMS_VERSION}, headers=headers
            ).raise_for_status()
            assert client.post(route, json=body, headers=headers).is_success
            assert client.post(route, json={**body, "content": "AA=="}, headers=headers).is_error
            assert client.get("/api/download", params={"path": path}).content == data
    finally:
        server.shutdown()
        server.server_close()


def test_speech_uses_request_after_the_oldest_turn_is_evicted(site: tuple[Server, str]) -> None:
    server, origin = site
    _consent(origin)
    chats = Chats(server.site.root / "profiles" / "local" / "chat.sqlite3")
    chat = "c" * 32
    for i in range(101):
        chats.add(chat, "title", "question", f"answer {i}", i + 1, request=f"{i:032x}")
    for i, status in ((99, 200), (0, 404)):
        body = json.dumps({"chat": chat, "turn": 99, "request": f"{i:032x}"}).encode()
        code, _, audio = _call(origin, "POST", "/api/speak", body)
        assert code == status
        if code == 200:
            assert audio.endswith(b"|answer 99")


def test_reply_measurements_are_private_to_the_turn_and_removed_on_delete(tmp_path: Path) -> None:
    path = tmp_path / "profiles" / "fixture" / "chat.sqlite3"
    chats = Chats(path)
    key = "c" * 32
    chats.add(
        key,
        "Title",
        "One",
        "First",
        1_000_000_000,
        request="a" * 32,
        timings={"tps": 37.5, "reply_s": 2.75, "waited_s": 12.0},
    )
    chats.add(
        key,
        "Title",
        "Two",
        "Second",
        2_000_000_000,
        request="b" * 32,
        timings={"tps": float("inf"), "reply_s": -1.0},
    )
    chats.add(
        key,
        "Title",
        "Three",
        "Partial",
        3_000_000_000,
        request="d" * 32,
        timings={"tps": 70.0},
        stopped=True,
    )
    restored = Chats(path)
    shown = restored.get(key, with_images=True, identified=True, paged=True)
    assert shown is not None
    first, second, partial = shown[1][1::2]
    assert first["timings"] == {"tps": 37.5, "reply_s": 2.75}
    assert first["sent"] == 1000
    assert second["sent"] == 2000
    assert "timings" not in second
    assert "sent" not in partial
    assert "timings" not in partial
    recovered = restored.committed(key, "a" * 32)
    assert recovered is not None
    assert recovered["timings"] == first["timings"]
    assert recovered["sent"] == first["sent"]
    prompt = restored.get(key, with_memory=True)
    assert prompt is not None
    assert all("timings" not in item and "sent" not in item for item in prompt[1])
    assert restored.delete(key)
    with contextlib.closing(sqlite3.connect(path)) as db:
        assert not db.execute("SELECT * FROM turn_completion").fetchall()
