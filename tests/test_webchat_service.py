"""The browser chat's line, transcripts, speech, terms of use and diagnostics."""

import json
import threading
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, cast

import httpx
import numpy as np
import pytest

from jarvis.config import Config, ModelConfig
from jarvis.model import StrataModel
from jarvis.transcript import SESSION_ID
from jarvis.webchat.chat import ChatBusyError, ChatService, ChatStoppedError, transcript_folder
from jarvis.webchat.server import Server, Site
from jarvis.webchat.speech import Speech, read_wav, speech_folder, wav_bytes
from jarvis.webchat.store import Chats
from jarvis.webchat.terms import TERMS_VERSION

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from jarvis.webchat.sandbox import Sandbox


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


def _speech(cfg: Config | None = None) -> Speech:
    return Speech(
        cfg or Config(),
        transcribe=lambda _samples: "play something calm",
        speaker=lambda setting, text: (
            wav_bytes(np.zeros(2400, np.int16), 24_000) + f"{setting}|{text}".encode()
        ),
    )


def _recording(seconds: float = 1.0, rate: int = 16_000) -> bytes:
    return wav_bytes(np.zeros(int(seconds * rate), np.int16), rate)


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


def test_a_chat_saved_before_sessions_gets_one_and_unknown_chats_none(tmp_path: Path) -> None:
    chats = Chats(tmp_path / "chat.sqlite3")
    chats.add("a" * 32, "Old", "Hi", "Hello", 1)
    session = chats.session("a" * 32)
    assert SESSION_ID.fullmatch(session)
    assert chats.session("a" * 32) == session
    assert not chats.session("b" * 32)


def test_recordings_must_be_short_16_khz_mono_wav() -> None:
    assert len(read_wav(_recording())) == 16_000
    for bad in (
        _recording(0.1),
        _recording(61),
        _recording(1, 8_000),
        wav_bytes(np.zeros((16_000, 2), np.int16), 16_000)[:44] + b"\0" * 10,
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
    for wrong in (
        {"chat": "c" * 32, "turn": 1},
        {"chat": "d" * 32, "turn": 0},
        {"chat": "c" * 32, "turn": True},
    ):
        assert _call(origin, "POST", "/api/speak", json.dumps(wrong).encode())[0] == 404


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


def test_diagnostics_show_the_line_and_model_but_no_paths(site: tuple[Server, str]) -> None:
    server, origin = site
    _consent(origin)
    status, _, body = _call(origin, "GET", "/api/diagnostics")
    assert status == 200
    report = json.loads(body)
    assert report["model"]["name"] == "fixture-model"
    assert report["line"]["slots"] == 1
    assert report["speech"] == {"transcribe": True, "speak": True}
    assert report["recorded"] == {"transcripts": True, "speech": True}
    assert str(server.site.root) not in body.decode()


def test_a_reply_streams_its_place_in_line_while_another_profile_runs(
    site: tuple[Server, str],
) -> None:
    server, origin = site
    _consent(origin)
    service = server.site.chat
    body = json.dumps({"message": "Hello", "request": "e" * 32}).encode()
    with service.claim("someone-else", "x", threading.Event()):
        result: list[bytes] = []
        thread = threading.Thread(
            target=lambda: result.append(_call(origin, "POST", "/api/send", body)[2])
        )
        thread.start()
        while service.line("local")["place"] != 1:
            threading.Event().wait(0.01)
    thread.join(10)
    events = [json.loads(line) for line in result[0].splitlines()]
    assert events[0] == {"type": "queued", "place": 1}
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
    assert "connect-src 'self' https://chat-api.example.com;" in headers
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
    ):
        matches = list(tmp_path.glob(f"{prefix}.*.{ext}"))
        assert len(matches) == 1
        hashed_name = matches[0].name
        assert re.fullmatch(rf"{prefix}\.[0-9a-f]{{8}}\.{ext}", hashed_name)
        assert f"/{hashed_name}\n  Cache-Control: public, max-age=31536000, immutable" in headers
        if prefix != "recorder":
            assert f'"/{hashed_name}"' in html
        if (prefix in {"chat", "theme", "mark"} and ext != "js") or prefix == "theme":
            assert f'"/{hashed_name}"' in terms_html
    chat_js = next(tmp_path.glob("chat.*.js")).read_text()
    recorder_name = next(tmp_path.glob("recorder.*.js")).name
    mark_name = next(tmp_path.glob("mark.*.svg")).name
    assert f'"/{recorder_name}"' in chat_js
    assert f'"/{mark_name}"' in chat_js


def test_read_cookie_ignores_unrelated_cookies_and_rejects_duplicates() -> None:
    from jarvis.webchat.auth import read_cookie  # ruff: ignore[import-outside-top-level]

    token = "A" * 43
    header = f"cf_clearance=odd:val; __Host-jarvis-chat={token}"
    assert read_cookie(header, "__Host-jarvis-chat") == token
    dup = f"__Host-jarvis-chat={token}; __Host-jarvis-chat={'B' * 43}"
    assert not read_cookie(dup, "__Host-jarvis-chat")


@pytest.fixture
def discord_site(tmp_path: Path) -> Iterator[tuple[Server, str, dict[str, str]]]:
    from jarvis.webchat.auth import (  # ruff: ignore[import-outside-top-level]
        AuthStore,
        DiscordAuth,
        Identity,
    )
    from jarvis.webchat.profile import SpotifyLink  # ruff: ignore[import-outside-top-level]

    store = AuthStore(tmp_path / "access.sqlite3")
    alice, bob = Identity("1111", "Alice"), Identity("2222", "Bob")
    store.allow(alice.discord_id, permitted=True, owner=True)
    store.allow(bob.discord_id, permitted=True)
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


def test_me_subjects_and_spotify_consent_are_isolated_per_identity(
    discord_site: tuple[Server, str, dict[str, str]],
) -> None:
    from jarvis.webchat.auth import SESSION_COOKIE  # ruff: ignore[import-outside-top-level]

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


def test_logout_cancels_only_its_own_session_request(
    discord_site: tuple[Server, str, dict[str, str]],
) -> None:
    import hashlib  # ruff: ignore[import-outside-top-level]

    from jarvis.webchat.auth import SESSION_COOKIE  # ruff: ignore[import-outside-top-level]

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
    from jarvis.webchat.auth import SESSION_COOKIE  # ruff: ignore[import-outside-top-level]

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


def test_sandbox_draft_relay_sends_incremental_deltas_and_turn_index(tmp_path: Path) -> None:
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
    assert stream_events == [
        ("draft", "Hi"),
        ("text", " there"),
        ("text", "!"),
        ("draft", "Hello!"),
    ]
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
    from jarvis.webchat.sandbox import clean_stats  # ruff: ignore[import-outside-top-level]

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
            sent = client.post(
                "/api/send",
                json={"chat": None, "message": "Hello", "request": "b" * 32},
                headers={"Origin": origin},
            )
            assert sent.status_code == 200
            done = [json.loads(line) for line in sent.text.splitlines() if line][-1]
            assert done["timings"]["tps"] == pytest.approx(60.0)
            assert done["context"] == {"used": 150, "window": 32768, "turns": 1}
            diag = client.get("/api/diagnostics").json()
            assert diag["model"]["context"] == 32768
            assert diag["line"]["last"]["tps"] == pytest.approx(60.0)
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


def test_voice_preview_speaks_fixed_sample_caches_and_rejects_unknown(
    site: tuple[Server, str],
) -> None:
    from jarvis.webchat.speech import PREVIEW_LINE  # ruff: ignore[import-outside-top-level]

    server, origin = site
    calls: list[tuple[str, str]] = []

    def fake_speaker(setting: str, text: str) -> bytes:
        calls.append((setting, text))
        return wav_bytes(np.zeros(2400, np.int16), 24_000)

    assert server.site.chat.speech is not None
    server.site.chat.speech.speaker = fake_speaker
    with httpx.Client(base_url=origin, timeout=10, trust_env=False) as client:
        assert (
            client.post(
                "/api/consent", json={"version": TERMS_VERSION}, headers={"Origin": origin}
            ).status_code
            == 200
        )
        first = client.post(
            "/api/voice-preview", json={"voice": "kokoro:af_heart"}, headers={"Origin": origin}
        )
        second = client.post(
            "/api/voice-preview", json={"voice": "kokoro:af_heart"}, headers={"Origin": origin}
        )
        assert first.status_code == 200
        assert first.headers["Content-Type"] == "audio/wav"
        assert second.status_code == 200
        assert first.content == second.content
        assert calls == [("kokoro:af_heart", PREVIEW_LINE)]

        bad = client.post(
            "/api/voice-preview", json={"voice": "kokoro:nonexistent"}, headers={"Origin": origin}
        )
        assert bad.status_code == 400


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
