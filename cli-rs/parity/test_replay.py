"""Check replay contracts without starting a client or making network requests."""

import io
import json
import socket
import sys
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from . import replay

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    "line",
    [
        '{"jsonrpc":"2.0","id":1,"error":{"code":1}}\n',
        '{"jsonrpc":"2.0","id":1,"result":{}}',
        '{"jsonrpc":"2.0","id":true,"result":{}}\n',
        '{"jsonrpc":"2.0","id":1,"id":1,"result":{}}\n',
        '{"jsonrpc":"2.0","id":2,"result":{}}\n',
    ],
)
def test_invalid_response(line: str) -> None:
    rpc = replay._Rpc(io.StringIO(), io.StringIO(line), {})
    with pytest.raises(ValueError, match=r"init|duplicate"):
        rpc.call("init", "initialize")


def test_immutable_history_and_updates() -> None:
    def chunk(role: str, text: str) -> replay.Frame:
        update = {
            "sessionUpdate": f"{role}_message_chunk",
            "content": {"type": "text", "text": text},
        }
        return {"params": {"sessionId": "sid", "update": update}}

    agent = chunk("agent", "Good day.")
    end = {"result": {"stopReason": "end_turn"}}
    config = {"result": {"configOptions": [{"id": "effort", "currentValue": "low"}]}}
    trace: replay.Trace = {
        "config": [config],
        "answer": [agent, end],
        "load": [chunk("user", "Hello"), agent, config],
        "more": [agent, end],
    }
    first = ("user", "Hello")
    history = [
        [first],
        [
            first,
            ("assistant", "[actions taken: none (nothing was changed)] Good day."),
            ("user", "Next"),
        ],
    ]
    replay._check(trace, "sid", history)
    with pytest.raises(ValueError, match="gateway history"):
        replay._check(trace, "sid", [history[0], history[1][1:]])
    trace["load"].pop(0)
    with pytest.raises(ValueError, match="load"):
        replay._check(trace, "sid", history)


def test_state_must_include_continued_turn(tmp_path: Path) -> None:
    folder = tmp_path / "state/jarvis/sessions/editor"
    folder.mkdir(parents=True)
    (folder / "jarvis-id.json").write_text('{"trusted":true,"effort":"low"}', encoding="utf-8")
    turns = [{"request": "Hello", "reply": "Good day."}]
    (folder / "id.conv.json").write_text(json.dumps({"turns": turns}), encoding="utf-8")
    replay._saved(tmp_path, "jarvis-id", ["Hello"])
    with pytest.raises(ValueError, match="saved turns"):
        replay._saved(tmp_path, "jarvis-id", ["Hello", "Next"])


def test_private_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVIS_AGENT_FORMAT", "json")
    env = replay._env(tmp_path)
    assert "JARVIS_AGENT_FORMAT" not in env
    assert env["HOME"] == env["USERPROFILE"] == str(tmp_path)
    assert env["XDG_STATE_HOME"] == str(tmp_path / "state")
    assert env["PIPEWIRE_REMOTE"] == "/nonexistent"
    assert env["PULSE_SERVER"] == "unix:/nonexistent"


def test_pairs_are_serial_and_detect_last_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []

    def run(first: Path, second: Path) -> dict[str, str]:
        seen.append((first, second))
        return {"load": "changed" if len(seen) == 4 else "match"}

    monkeypatch.setattr(sys, "argv", ["replay", "--python", sys.executable, "--self-check"])
    monkeypatch.setattr(replay, "_run", run)
    assert replay.main() == 0
    assert len(seen) == 2
    seen.clear()
    monkeypatch.setattr(sys, "argv", ["replay", "--python", sys.executable, "--rust", __file__])
    monkeypatch.setattr(replay.os, "access", lambda *_: True)
    assert replay.main() == 1
    py, rs = sys.executable, __file__
    assert [(str(a), str(b)) for a, b in seen] == [(py, py), (rs, rs), (py, rs), (rs, py)]


def test_gateway_requires_fixture_bearer(capsys: pytest.CaptureFixture[str]) -> None:
    gateway = object.__new__(replay._Gateway)
    gateway.bearer = "synthetic"
    gateway.history = []
    body = b'{"messages":[{"role":"user","content":"Hello"}]}'

    def send(auth: bytes) -> bytes:
        request = io.BytesIO(
            b"POST /gateway/v1/chat/completions HTTP/1.0\r\n"
            + auth
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        response = io.BytesIO()
        connection = Mock(spec=socket.socket)
        connection.makefile.return_value = request
        connection.sendall.side_effect = response.write
        replay._Handler(connection, ("127.0.0.1", 0), gateway)
        return response.getvalue()

    for auth in (b"", b"Authorization: Bearer wrong\r\n"):
        assert send(auth).startswith(b"HTTP/1.0 401 ")
        assert not gateway.history

    assert send(b"Authorization: Bearer synthetic\r\n").startswith(b"HTTP/1.0 200 ")
    assert gateway.history == [[("user", "Hello")]]
    assert capsys.readouterr() == ("", "")
