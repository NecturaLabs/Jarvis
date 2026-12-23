"""Security-hardening and coverage tests for webchat auth, speech, reply images, and site."""

import argparse
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, override

import httpx
import pytest
from PIL import Image
from speech_paths import Models

from jarvis.config import Config, ModelConfig
from jarvis.model import StrataModel
from jarvis_host.webchat.auth import AuthStore
from jarvis_host.webchat.chat import ChatService
from jarvis_host.webchat.reply_images import (
    MAX_ENCODED_IMAGE,
    MAX_REPLY_IMAGE_BYTES,
    ShownImages,
    clean_reply_image,
)
from jarvis_host.webchat.server import Server, Site
from jarvis_host.webchat.shell import ISOLATED
from jarvis_host.webchat.speech import (
    HERE,
    MAX_PENDING_CLIPS,
    RATE,
    Speech,
    SpeechBusyError,
    Worker,
    wav_bytes,
)
from jarvis_host.webchat.terms import TERMS_VERSION

if TYPE_CHECKING:
    from types import ModuleType

    import numpy as np
    from numpy.typing import NDArray


def _load_webchat_site() -> ModuleType:
    path = Path(__file__).parents[1] / "tools" / "webchat_site.py"
    spec = importlib.util.spec_from_file_location("webchat_site", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _png_bytes(size: tuple[int, int] = (16, 16)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (40, 80, 120)).save(buf, format="PNG")
    return buf.getvalue()


def _sample_wav(seconds: float = 0.5) -> bytes:
    return wav_bytes(bytes(2 * int(RATE * seconds)), RATE)


def _keep_flows(store: AuthStore, name: str, verifier: str, count: int) -> None:
    """Put `count` sign-ins in the store with one write; `begin` flushes the disk for each."""
    expires = int(time.time()) + 600
    rows = [
        (hashlib.sha256(f"{name}-{n}".encode()).hexdigest(), f"{verifier}-{n}", expires)
        for n in range(count)
    ]
    with contextlib.closing(sqlite3.connect(store.file)) as db, db:
        db.executemany("INSERT INTO flow VALUES (?, ?, ?)", rows)


def test_auth_store_keeps_bound_and_unbound_oauth_flow_pools_separate(tmp_path: Path) -> None:
    store = AuthStore(tmp_path / "access.sqlite3")
    store.begin("spotify-state", "profile-1:verifier")
    _keep_flows(store, "login-state", "plain-verifier", 256)
    store.begin("login-last", "plain-last")

    # Flood of unbound login states must not evict the bound Spotify/link state.
    assert store.take("spotify-state") == "profile-1:verifier"
    # Unbound pool was trimmed to 256 entries: only the oldest is gone.
    assert store.take("login-state-0") is None
    assert store.take("login-state-1") == "plain-verifier-1"
    assert store.take("login-last") == "plain-last"

    # Conversely, flood of bound states must not evict an unbound login state.
    store.begin("login-keep", "plain-keep")
    _keep_flows(store, "bound-state", "p:v", 256)
    store.begin("bound-last", "p:last")
    assert store.take("login-keep") == "plain-keep"
    assert store.take("bound-state-0") is None
    assert store.take("bound-state-1") == "p:v-1"
    assert store.take("bound-last") == "p:last"


def test_shell_isolation_drops_all_capabilities() -> None:
    idx = ISOLATED.index("--cap-drop")
    assert ISOLATED[idx + 1] == "ALL"


def test_speech_pending_trim_and_per_profile_busy_guard(tmp_path: Path) -> None:
    profile = tmp_path / "profile-a"
    speech = Speech(
        Config(),
        engine=Models(lambda _s: "hello").engine(Config()),
        speaker=lambda _v, _t: _sample_wav(),
    )
    wav = _sample_wav()

    for _ in range(MAX_PENDING_CLIPS + 4):
        speech.hear(profile, wav)

    pending = profile / "state" / "jarvis" / "speech" / "pending"
    assert len(list(pending.glob("*.wav"))) == MAX_PENDING_CLIPS
    assert len(list(pending.glob("*.txt"))) == MAX_PENDING_CLIPS

    entered = threading.Event()
    release = threading.Event()

    def slow_transcribe(_samples: NDArray[np.int16]) -> str:
        entered.set()
        assert release.wait(5)
        return "done"

    busy_speech = Speech(
        Config(), engine=Models(slow_transcribe).engine(Config()), speaker=lambda _v, _t: wav
    )
    result: list[tuple[str, str]] = []
    worker = threading.Thread(target=lambda: result.append(busy_speech.hear(profile, wav)))
    worker.start()
    assert entered.wait(5)
    try:
        with pytest.raises(SpeechBusyError):
            busy_speech.hear(profile, wav)
    finally:
        release.set()
        worker.join(timeout=5)
    assert result
    assert result[0][0] == "done"

    entered.clear()
    release.clear()

    def slow_speak(_voice: str, _text: str) -> bytes:
        entered.set()
        assert release.wait(5)
        return wav

    speak_busy = Speech(Config(), speaker=slow_speak)
    spoken: list[bytes] = []
    t2 = threading.Thread(
        target=lambda: spoken.append(speak_busy.say(profile, "2026-12-05-000000-aaaaaaaa", "Hello"))
    )
    t2.start()
    assert entered.wait(5)
    try:
        with pytest.raises(SpeechBusyError):
            speak_busy.say(profile, "2026-12-05-000000-bbbbbbbb", "World")
    finally:
        release.set()
        t2.join(timeout=5)
    assert spoken == [wav]


def test_server_daemon_threads_and_speech_busy_returns_429(tmp_path: Path) -> None:
    assert Server.daemon_threads is True

    class _BusySpeech(Speech):
        @override
        def hear(self, root: Path, data: bytes, worker: Worker = HERE) -> tuple[str, str]:
            del root, data, worker
            raise SpeechBusyError

        @override
        def say(self, root: Path, session: str, text: str, worker: Worker = HERE) -> bytes:
            del root, session, text, worker
            raise SpeechBusyError

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "m", "status": {"value": "loaded"}}]})
        piece = {"choices": [{"delta": {"content": "Hi"}, "finish_reason": "stop"}]}
        return httpx.Response(200, content=f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n")

    model = StrataModel(
        ModelConfig(base_url="http://127.0.0.1:9999/v1", model="alias"),
        "k",
        transport=httpx.MockTransport(respond),
    )
    speech = _BusySpeech(Config(), speaker=lambda _v, _t: b"")
    site = Site("", tmp_path, ChatService(model, speech=speech))
    with Server(0, site) as srv:
        port = srv.server_address[1]
        origin = f"http://127.0.0.1:{port}"
        srv.site = Site(origin, tmp_path, srv.site.chat)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx.Client(trust_env=False) as client:
                consent = client.post(
                    f"{origin}/api/consent",
                    headers={"Origin": origin},
                    json={"version": TERMS_VERSION},
                )
                assert consent.status_code == 200
                r_hear = client.post(
                    f"{origin}/api/transcribe",
                    headers={"Origin": origin, "Content-Type": "audio/wav"},
                    content=_sample_wav(),
                )
                assert r_hear.status_code == 429

                send = client.post(
                    f"{origin}/api/send",
                    headers={"Origin": origin},
                    json={"message": "hi", "request": "c" * 32},
                )
                events = [json.loads(line) for line in send.text.splitlines() if line.strip()]
                chat_key = next(e["id"] for e in events if e["type"] == "started")

                r_speak = client.post(
                    f"{origin}/api/speak",
                    headers={"Origin": origin},
                    json={"chat": chat_key, "turn": 0},
                )
                assert r_speak.status_code == 429
        finally:
            srv.shutdown()
            thread.join(timeout=5)


def test_reply_images_rejects_malformed_and_non_cache_inputs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert clean_reply_image(123, "cap") is None
    assert clean_reply_image("", "cap") is None
    assert clean_reply_image("a" * (MAX_ENCODED_IMAGE + 4), "cap") is None
    assert clean_reply_image("!!!not-base64!!!", "cap") is None
    assert clean_reply_image(base64.b64encode(b"not-a-png").decode("ascii"), "cap") is None
    corrupt_png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32).decode("ascii")
    assert clean_reply_image(corrupt_png, "cap") is None
    valid_b64 = base64.b64encode(_png_bytes()).decode("ascii")
    pic = clean_reply_image(valid_b64, "Cat\x00meme")
    assert pic is not None
    assert pic.name == "Catmeme"

    cache = tmp_path / "pictures"
    cache.mkdir()
    monkeypatch.setattr("jarvis.paths.chat_pictures_dir", lambda: cache)

    shown = ShownImages()
    shown.record({"event": "tool_result", "op": "show_image", "ok": True, "picture": 123})
    shown.record(
        {"event": "tool_result", "op": "show_image", "ok": True, "picture": str(tmp_path / "a.png")}
    )
    shown.record(
        {"event": "tool_result", "op": "show_image", "ok": True, "picture": str(cache / "bad.png")}
    )
    missing = cache / ("a" * 24 + ".png")
    shown.record({"event": "tool_result", "op": "show_image", "ok": True, "picture": str(missing)})
    subdir = cache / ("b" * 24 + ".png")
    subdir.mkdir()
    shown.record({"event": "tool_result", "op": "show_image", "ok": True, "picture": str(subdir)})
    empty = cache / ("c" * 24 + ".png")
    empty.write_bytes(b"")
    shown.record({"event": "tool_result", "op": "show_image", "ok": True, "picture": str(empty)})
    assert not capsys.readouterr().out

    good = cache / ("d" * 24 + ".png")
    good.write_bytes(_png_bytes())
    shown.record(
        {
            "event": "tool_result",
            "op": "show_image",
            "ok": True,
            "picture": str(good),
            "caption": "Good",
        }
    )
    emitted = json.loads(capsys.readouterr().out.strip())
    assert emitted["caption"] == "Good"
    assert len(base64.b64decode(emitted["shown_image"])) <= MAX_REPLY_IMAGE_BYTES

    shot = cache / ("e" * 24 + ".png")
    shot.write_bytes(_png_bytes())
    shown.record(
        {
            "event": "tool_result",
            "op": "browser_screenshot",
            "ok": True,
            "picture": str(shot),
            "caption": "Preview screen",
        }
    )
    emitted_shot = json.loads(capsys.readouterr().out.strip())
    assert emitted_shot["caption"] == "Preview screen"
    assert len(base64.b64decode(emitted_shot["shown_image"])) <= MAX_REPLY_IMAGE_BYTES

    other = cache / ("f" * 24 + ".png")
    other.write_bytes(_png_bytes())
    shown.record({"event": "tool_result", "op": "pc_screenshot", "ok": True, "picture": str(other)})
    assert not capsys.readouterr().out


def test_webchat_site_rejects_userinfo_and_emits_hsts_and_status_favicons(tmp_path: Path) -> None:
    site_mod = _load_webchat_site()
    for bad in ("https://user@example.com", "https://Example.com", "http://example.com"):
        with pytest.raises(argparse.ArgumentTypeError):
            site_mod.origin(bad)
    assert site_mod.origin("https://chat-api.example.com") == "https://chat-api.example.com"

    out = tmp_path / "dist"
    site_mod.build("https://chat-api.example.com", out)
    headers = (out / "_headers").read_text(encoding="utf-8")
    assert "Strict-Transport-Security: max-age=86400" in headers
    assert any(p.name.startswith("mark-busy.") and p.suffix == ".svg" for p in out.iterdir())
    assert any(p.name.startswith("mark-ready.") and p.suffix == ".svg" for p in out.iterdir())


def test_webchat_prompt_and_bundle_support_safe_visuals_without_raw_html() -> None:
    from jarvis_host import app  # ruff: ignore[import-outside-top-level]

    prompt = app.system_prompt(Config(), "chat", via="web")
    assert "Never embed remote images in" in prompt
    assert "`chart`" in prompt
    assert "`mermaid`" in prompt
    assert "`ascii`" in prompt

    ui_src = Path(__file__).parents[1] / "webchat-ui" / "src"
    for ts_file in sorted(ui_src.rglob("*.ts*")):
        text = ts_file.read_text(encoding="utf-8")
        assert "dangerouslySetInnerHTML" not in text, f"raw HTML injection found in {ts_file}"
        assert ".innerHTML" not in text, f"innerHTML assignment found in {ts_file}"
