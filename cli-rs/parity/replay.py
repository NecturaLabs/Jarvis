"""Check ACP replay across two trusted tester executables with a local scripted gateway."""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import IO

type Frame = dict[str, Any]
type Trace = dict[str, list[Frame]]
_REPLY = "Good day."
_MODELS = b'{"data":[{"id":"sample","display_name":"Sample","context_length":49152}]}'
_STREAM = (
    b'data: {"choices":[{"index":0,"delta":{"content":"Good"},"finish_reason":null}]}\n\n'
    b'data: {"choices":[{"index":0,"delta":{"content":" day."},"finish_reason":null}]}\n\n'
    b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
)
_SINGLE = (
    b'{"choices":[{"message":{"role":"assistant","content":"Good day."},"finish_reason":"stop"}]}'
)
_MAX_BODY = 2**20


class _MismatchError(ValueError):
    """Only report known fixture steps, never contents returned by the client."""


def _require(condition: object, label: str) -> None:
    if not condition:
        raise _MismatchError(label)


class _Gateway(ThreadingHTTPServer):
    def __init__(self) -> None:
        self.bearer = secrets.token_hex(16)
        self.history: list[list[tuple[str, str]]] = []
        super().__init__(("127.0.0.1", 0), _Handler)


class _Handler(BaseHTTPRequestHandler):
    timeout = 5

    @property
    def gateway(self) -> _Gateway:
        if not isinstance(self.server, _Gateway):
            raise TypeError
        return self.server

    def log_message(self, *args: object, **kwargs: object) -> None:
        pass

    def _allowed(self, endpoint: str) -> bool:
        if self.path != "/gateway/v1/" + endpoint:
            self.send_error(404)
            return False
        if self.headers.get("Authorization") != f"Bearer {self.gateway.bearer}":
            self.send_error(401)
            return False
        return True

    def _reply(self, body: bytes, mime: str = "application/json") -> None:
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self._allowed("models"):
            self._reply(_MODELS)

    def do_POST(self) -> None:
        if not self._allowed("chat/completions"):
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            _require(0 < size <= _MAX_BODY, "request size")
            data = json.loads(self.rfile.read(size))
            messages = [
                (m["role"], m["content"]) for m in data["messages"] if m["role"] != "system"
            ]
        except ValueError, KeyError, TypeError:
            self.send_error(400)
            return
        self.gateway.history.append(messages)
        if data.get("stream"):
            self._reply(_STREAM, "text/event-stream")
        else:
            self._reply(_SINGLE)


def _prepare(home: Path, gateway: _Gateway) -> None:
    project = home / "project"
    project.mkdir()
    state = home / "state/jarvis"
    state.mkdir(mode=0o700, parents=True)
    auth = {
        "server": f"http://127.0.0.1:{gateway.server_port}",
        "access_token": gateway.bearer,
        "refresh_token": secrets.token_hex(16),
        "login_id": secrets.token_hex(16),
        "expires_at": time.time() + 3600,
    }
    for name, data in (("tester-auth", auth), ("trusted-folders", {"folders": [str(project)]})):
        path = state / f"{name}.json"
        path.touch(mode=0o600)
        path.write_text(json.dumps(data), encoding="utf-8")


def _env(home: Path) -> dict[str, str]:
    return {
        **{k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ},
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home / "config"),
        "LOCALAPPDATA": str(home / "state"),
        "XDG_CONFIG_HOME": str(home / "config"),
        "XDG_CACHE_HOME": str(home / "cache"),
        "XDG_STATE_HOME": str(home / "state"),
        "XDG_DATA_HOME": str(home / "data"),
        "TMPDIR": str(home),
        "TMP": str(home),
        "TEMP": str(home),
        "PATH": os.defpath,
        "TERM": "dumb",
        "LANG": "C.UTF-8",
        "PYTHONUTF8": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "NO_PROXY": "*",
        "PIPEWIRE_REMOTE": "/nonexistent",
        "PULSE_SERVER": "unix:/nonexistent",
        "SDL_AUDIODRIVER": "dummy",
    }


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    _require(len(result) == len(pairs), "duplicate JSON field")
    return result


class _Rpc:
    def __init__(self, writer: IO[str], reader: IO[str], trace: Trace) -> None:
        self.writer = writer
        self.trace = trace
        self.lines: queue.Queue[str] = queue.Queue()
        self.counter = 0
        self.thread = threading.Thread(target=self._read, args=(reader,), daemon=True)
        self.thread.start()

    def _read(self, stream: IO[str]) -> None:
        try:
            for line in stream:
                self.lines.put(line)
        finally:
            self.lines.put("")

    def call(self, name: str, method: str, *, error: int | None = None, **params: object) -> Frame:
        self.counter += 1
        request = {"jsonrpc": "2.0", "id": self.counter, "method": method, "params": params}
        self.writer.write(json.dumps(request) + "\n")
        self.writer.flush()
        frames = self.trace[name] = []
        deadline = time.monotonic() + 15
        while True:
            line = self.lines.get(timeout=max(0, deadline - time.monotonic()))
            _require(line.endswith("\n"), name)
            frame = json.loads(line, object_pairs_hook=_unique)
            _require(isinstance(frame, dict) and frame.get("jsonrpc") == "2.0", name)
            frames.append(frame)
            if "id" in frame:
                break
            _require(frame.get("method") == "session/update", name)
        _require(type(frame["id"]) is int and frame["id"] == self.counter, name)
        if error is not None:
            _require("result" not in frame and frame["error"]["code"] == error, name)
            return {}
        _require("error" not in frame and isinstance(frame.get("result"), dict), name)
        return frame["result"]


@contextmanager
def _client(exe: Path, home: Path, trace: Trace) -> Generator[_Rpc]:
    with subprocess.Popen(
        [exe, "acp"],
        env=_env(home),
        cwd=home / "project",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        encoding="utf-8",
    ) as proc:
        if proc.stdin is None or proc.stdout is None:
            raise RuntimeError("missing pipes")
        rpc = _Rpc(proc.stdin, proc.stdout, trace)
        try:
            yield rpc
            proc.stdin.close()
            _require(proc.wait(timeout=5) == 0, "client exit")
            rpc.thread.join(timeout=5)
            _require(not rpc.lines.get(timeout=1), "trailing frames")
        finally:
            if proc.poll() is None:
                proc.kill()


def _saved(home: Path, sid: str, requests: list[str]) -> None:
    folder = home / "state/jarvis/sessions/editor"
    meta = json.loads((folder / f"{sid}.json").read_text(encoding="utf-8"))
    path = folder / f"{sid.removeprefix('jarvis-')}.conv.json"
    turns = json.loads(path.read_text(encoding="utf-8"))["turns"]
    _require(meta["trusted"] is True and meta["effort"] == "low", "saved settings")
    actual = [(t["request"], t["reply"]) for t in turns]
    _require(actual == [(text, _REPLY) for text in requests], "saved turns")


def _check(trace: Trace, sid: str, history: list[list[tuple[str, str]]]) -> None:
    for step in ("answer", "more"):
        _require(trace[step][-1]["result"] == {"stopReason": "end_turn"}, step)
    for step in ("config", "load"):
        options = trace[step][-1]["result"]["configOptions"]
        _require(any(o["id"] == "effort" and o["currentValue"] == "low" for o in options), step)
    agent = ("agent_message_chunk", _REPLY)
    for name, expected in (
        ("answer", [agent]),
        ("load", [("user_message_chunk", "Hello"), agent]),
        ("more", [agent]),
    ):
        updates = []
        for frame in trace[name][:-1]:
            _require(frame["params"]["sessionId"] == sid, name)
            update = frame["params"]["update"]
            _require(update["content"]["type"] == "text", name)
            updates.append((update["sessionUpdate"], update["content"]["text"]))
        _require(updates == expected, name)
    first = ("user", "Hello")
    response = ("assistant", f"[actions taken: none (nothing was changed)] {_REPLY}")
    expected_history = [[first], [first, response, ("user", "Next")]]
    _require(history == expected_history, "gateway history")


def _exercise(home: Path, first: Path, second: Path, gateway: _Gateway) -> dict[str, str]:
    trace: Trace = {}
    project = str(home / "project")
    with _client(first, home, trace) as rpc:
        rpc.call("init", "initialize", protocolVersion=1)
        sid = rpc.call("new", "session/new", cwd=project, mcpServers=[])["sessionId"]
        _require(bool(re.fullmatch(r"jarvis-[0-9a-f]{32}", sid)), "session identifier")
        rpc.call("cancel", "session/cancel", sessionId=sid)
        rpc.call("bad", "session/prompt", sessionId=sid, prompt=[{"type": "audio"}], error=-32602)
        rpc.call(
            "config", "session/set_config_option", sessionId=sid, configId="effort", value="low"
        )
        rpc.call("answer", "session/prompt", sessionId=sid, prompt="Hello")
        rpc.call("close", "session/close", sessionId=sid)
        rpc.call("second_close", "session/close", sessionId=sid)
        rpc.call("missing", "session/prompt", sessionId=sid, prompt="Never", error=-32002)
    _saved(home, sid, ["Hello"])
    with _client(second, home, trace) as rpc:
        rpc.call("restart", "initialize", protocolVersion=1)
        loaded = rpc.call("load", "session/load", sessionId=sid, cwd=project, mcpServers=[])
        _require(loaded["sessionId"] == sid, "loaded identifier")
        rpc.call("more", "session/prompt", sessionId=sid, prompt="Next")
        rpc.call("finish", "session/close", sessionId=sid)
    _saved(home, sid, ["Hello", "Next"])
    _check(trace, sid, gateway.history)
    return {
        name: json.dumps(frames, sort_keys=True, allow_nan=False).replace(
            f'"sessionId": "{sid}"', '"sessionId": "ID"'
        )
        for name, frames in trace.items()
    }


def _run(first: Path, second: Path) -> dict[str, str]:
    with tempfile.TemporaryDirectory(prefix="jarvis-replay-") as scratch, _Gateway() as gateway:
        home = Path(scratch).resolve()
        _prepare(home, gateway)
        thread = threading.Thread(target=gateway.serve_forever, daemon=True)
        thread.start()
        try:
            return _exercise(home, first, second, gateway)
        finally:
            gateway.shutdown()
            thread.join()


def _pairs() -> list[tuple[str, Path, Path]]:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", type=Path, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--rust", type=Path)
    group.add_argument("--self-check", action="store_true")
    args = parser.parse_args()
    py, rs = args.python, args.rust
    for exe in (py, rs or py):
        if not exe.is_absolute() or not exe.is_file() or not os.access(exe, os.X_OK):
            parser.error("provide absolute paths to installed tester executables")
    if rs and py.samefile(rs):
        parser.error("identical executables require --self-check")
    pairs = [("Python/Python", py, py)]
    if args.self_check:
        pairs.append(("Python repeat", py, py))
    else:
        pairs.extend([("Rust/Rust", rs, rs), ("Python/Rust", py, rs), ("Rust/Python", rs, py)])
    return pairs


def main() -> int:
    """Compare all four writer and reader pairs or repeat the Python baseline."""
    baseline = None
    for label, writer, reader in _pairs():
        try:
            result = _run(writer, reader)
        except (OSError, queue.Empty, subprocess.TimeoutExpired) as exc:
            print(f"{label} aborted ({type(exc).__name__})", file=sys.stderr)
            return 2
        except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
            reason = str(exc) if isinstance(exc, _MismatchError) else type(exc).__name__
            print(f"{label} invalid replay ({reason})", file=sys.stderr)
            return 1
        if baseline is None:
            baseline = result
        for step, frames in baseline.items():
            if result.get(step) != frames:
                print(f"{label} differs at {step}", file=sys.stderr)
                return 1
        print(f"{label} replay ok", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
