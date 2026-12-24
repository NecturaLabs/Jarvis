"""The model server on another machine (ADR 0020): roles, the client's server, the backend's setup.

Nothing here reaches a real server: the client's requests are answered by httpx mock transports,
and systemd by stand-ins. The SSH recipe is inspected as text.
"""

import io
import json
from dataclasses import replace
from typing import TYPE_CHECKING

import httpx
import pytest
from python_commands import main as python_main
from strata_key import make_remote_key

from jarvis import config
from jarvis.model import ModelError, StrataModel
from jarvis_host import app, services

if TYPE_CHECKING:
    from pathlib import Path

PYTHON = config.AgentConfig(engine="python")  # the engine is no part of what these tests are about


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every XDG folder at `tmp_path`."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    return tmp_path


pytestmark = pytest.mark.usefixtures("host_namespace", "home")


TUNNEL = "http://127.0.0.1:18080"
KEY = "fixture-key"
LISTED = {"id": "flash", "status": {"value": "loaded"}, "context_length": 8192, "vision": True}


def _remote(**settings: object) -> config.Config:
    return config.Config(
        strata=config.StrataConfig.model_validate({"mode": "remote", "url": TUNNEL, **settings}),
        spotify=config.SpotifyConfig(client_id="abc"),
    )


@pytest.mark.parametrize(
    ("url", "base"),
    [
        (TUNNEL + "/", TUNNEL + "/v1"),
        ("http://[::1]:18080/v1", "http://[::1]:18080/v1"),
        ("https://model.example.test/strata/v1/", "https://model.example.test/strata/v1"),
    ],
)
def test_remote_base_url(url: str, base: str) -> None:
    assert _remote(url=url).model_base_url() == base


@pytest.mark.parametrize(
    "url",
    [
        "",
        "ftp://192.168.1.20",
        "http://user:secret@127.0.0.1:18080",
        TUNNEL + "/v1?key=secret",
        TUNNEL + "/v1#key=secret",
        TUNNEL + "/v1\nx",
        TUNNEL + ":1",
        "http://:8080",
        "http://0.0.0.0:8080",
        "http://224.0.0.1:8080",
        "http://192.0.2.1:8080",
        "http://model.example.test:8080",
        "https://8.8.8.8:8080",
    ],
)
def test_refuses_unsafe_or_invalid_remote_urls(url: str) -> None:
    with pytest.raises(ValueError, match=r"strata\.url|control characters") as exc:
        _remote(url=url, allow_plain_http=True)
    assert "secret" not in str(exc.value)
    assert "extra_forbidden" not in str(exc.value)


@pytest.mark.parametrize("host", ["192.168.1.20", "100.101.102.103", "[fd00::20]"])
def test_plain_http_to_a_private_ip_is_opt_in(host: str) -> None:
    url = f"http://{host}:8080"
    with pytest.raises(ValueError, match="allow_plain_http"):
        _remote(url=url)
    assert _remote(url=url, allow_plain_http=True).model_base_url() == f"{url}/v1"


def test_local_config_does_not_accept_remote_settings() -> None:
    with pytest.raises(ValueError, match="need remote mode"):
        config.StrataConfig.model_validate({"url": TUNNEL})


@pytest.mark.parametrize(
    "listen",
    ["0.0.0.0", "::", "8.8.8.8", "224.0.0.1", "model.example.test"],  # ruff: ignore[hardcoded-bind-all-interfaces] - rejected bind
)
def test_backend_rejects_nonprivate_bind_addresses(listen: str) -> None:
    with pytest.raises(ValueError, match="listen"):
        config.StrataConfig.model_validate({"mode": "backend", "listen": listen})


def _fake_strata(
    monkeypatch: pytest.MonkeyPatch,
    transport: httpx.MockTransport,
) -> None:
    real = app.strata_model

    def make(cfg: config.Config, key: str) -> StrataModel:
        return replace(real(cfg, key), transport=transport)

    monkeypatch.setattr(app, "strata_model", make)


def test_remote_metadata_sets_limits_picture_support_and_about(
    monkeypatch: pytest.MonkeyPatch, with_tools: None
) -> None:
    del with_tools
    cfg = _remote()
    make_remote_key(cfg, KEY)
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"data": [LISTED]})
        return httpx.Response(200, json={"choices": [{"message": {"content": "hello"}}]})

    _fake_strata(monkeypatch, httpx.MockTransport(respond))
    built = app.build(cfg, via="ask", switches_modes=True)
    assert built.modes is not None
    for mode in ("normal", "coding"):
        setup = built.modes.setup(mode)
        assert setup.limits.context_tokens == 8192
        assert setup.pictures
        about = setup.registry.get("about_jarvis")
        assert about is not None
        assert "flash" in about.run({}).text
        assert "8192" in about.run({}).text
    built.model.chat([], [])
    assert json.loads(seen[-1].content)["model"] == "flash"


def test_missing_remote_metadata_uses_the_local_client_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _remote(context=4096, remote_pictures=True)
    make_remote_key(cfg, KEY)
    _fake_strata(
        monkeypatch,
        httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"data": [{"status": {"value": "loaded"}}]})
        ),
    )
    built = app.build(cfg, switches_modes=True)
    assert built.modes is not None
    setup = built.modes.setup("coding")
    assert setup.limits.context_tokens == 4096
    assert setup.pictures
    assert built.model.config.model == "jarvis"


def test_remote_connect_failure_is_tried_once_without_polling_or_loading() -> None:
    cfg = _remote()
    seen: list[httpx.Request] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.extensions["timeout"]["connect"] <= 2.0
        raise httpx.ConnectError("offline", request=request)

    model = replace(app.strata_model(cfg, KEY), transport=httpx.MockTransport(refuse))
    assert model.probe().reachable is False
    assert not model.warm()
    assert not model.load()
    assert not model.unload()
    with pytest.raises(ModelError, match="remote model server"):
        model.chat([], [])
    # One probe, whose failure is remembered for a few seconds; the chat then does not wait out
    # the same dead server twice (a chat with no recent probe retries once: test_remote_hardening).
    assert [(r.method, r.url.path) for r in seen] == [
        ("GET", "/v1/models"),
        ("POST", "/v1/chat/completions"),
    ]


def test_a_redirect_cannot_send_the_remote_key_to_another_address() -> None:
    seen: list[str] = []

    def redirect(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(302, headers={"Location": "https://other.example.test/v1/models"})

    model = replace(app.strata_model(_remote(), KEY), transport=httpx.MockTransport(redirect))
    assert not model.probe().reachable
    assert seen == ["127.0.0.1"]


def test_an_unreachable_remote_model_prints_what_failed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config.save(_remote().model_copy(update={"agent": PYTHON}))
    make_remote_key(config.load(), KEY)

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    _fake_strata(monkeypatch, httpx.MockTransport(refuse))
    monkeypatch.setattr("sys.stdin", io.StringIO())
    assert python_main(["-p", "hello"]) == 0
    assert "remote model server" in capsys.readouterr().out


def test_an_endpoint_change_cannot_send_the_previous_servers_key() -> None:
    make_remote_key(_remote(), KEY)

    assert services.read_key(_remote()) == KEY
    assert services.read_key(_remote(url="http://127.0.0.1:18081")) is None
