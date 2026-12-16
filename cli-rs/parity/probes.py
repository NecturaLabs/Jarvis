"""Compare signed-in client commands without generating text or opening audio devices."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING, override

from .replay import _env, _Gateway, _Handler, _pairs, _prepare, _require, _unique

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .replay import Frame

_MODEL = {"id": "sample", "status": {"value": "loaded"}, "vision": True, "context_length": 49152}
_WINDOW = {"used": 1500, "limit": 20000, "resets_at": 1800000000}
_USAGE = {
    "tier": "T1",
    "paused": True,
    **dict.fromkeys(("week", "five_hours", "upload", "download"), _WINDOW),
}


class _Probe(_Gateway):
    def __init__(self) -> None:
        super().__init__()
        self.RequestHandlerClass = _Status
        self.requests: list[str] = []
        self.replies: dict[str, Frame] = {
            "models": {"data": [_MODEL]},
            "spotify/status": {"configured": True, "linked": False},
            "usage": _USAGE,
            "wake": {"available": True, "phrases": [], "vad": {}},
        }


class _Status(_Handler):
    @override
    def do_GET(self) -> None:
        gateway = self.gateway
        if not isinstance(gateway, _Probe):
            raise TypeError
        route = self.path.removeprefix("/gateway/v1/")
        gateway.requests.append(route)
        if self._allowed(route):
            if route == "vad/model":
                self._reply(b"not a model", "application/octet-stream")
            elif route in gateway.replies:
                self._reply(json.dumps(gateway.replies[route]).encode())
            else:
                self.send_error(404)

    @override
    def do_POST(self) -> None:
        self.gateway.history.append([])
        self.send_error(405)


def _read(exe: Path, home: Path, gateway: _Probe, args: tuple[str, ...]) -> tuple[object, ...]:
    gateway.requests.clear()
    result = subprocess.run(
        [exe, *args],
        input=b"",
        capture_output=True,
        cwd=home / "project",
        env={**_env(home), "TZ": "UTC"},
        timeout=12,
        check=False,
    )
    _require(not gateway.history and not result.stderr, "unexpected generation or stderr")
    raw = result.stdout.decode().replace(str(home), "<home>")
    if "--agent" in args:
        answer = json.loads(raw, object_pairs_hook=_unique)
        _require(
            raw.count("\n") == 1
            and answer["exit"] == result.returncode
            and answer["ok"] is (result.returncode == 0),
            "agent envelope",
        )
        raw = json.dumps(answer, sort_keys=True, allow_nan=False)
    elif args == ("model",):
        raw = re.sub(r"\b[0-9]+ ms\)", "<time> ms)", raw)
    return result.returncode, raw, sorted(gateway.requests)


def _cases(gateway: _Probe) -> Iterator[tuple[str, str]]:
    for command in (
        "status",
        "model",
        "doctor",
        "usage",
        "spotify status",
        "wake status",
        "wake test",
    ):
        yield "loaded", command
    for label, data in (
        ("empty", []),
        ("invalid", [{}]),
        ("partial", [{"id": "test", "vision": "no", "context_length": "bad", "status": []}]),
    ):
        gateway.replies["models"] = {"data": data}
        for command in ("model", "status", "doctor"):
            yield label, command
    for label, configured, linked in (("off", False, False), ("linked", True, True)):
        gateway.replies["spotify/status"] = {"configured": configured, "linked": linked}
        yield label, "spotify status"
    gateway.replies["wake"] = {"available": False}
    yield "off", "wake status"


def _compare(first: Path, second: Path, home: Path, gateway: _Probe) -> int:
    homes = (home / "reference", home / "candidate")
    for root in homes:
        root.mkdir()
        _prepare(root, gateway)
        cache = root / "cache/jarvis/vad"
        cache.mkdir(parents=True)
        (cache / "silero_vad.onnx").write_bytes(b"previous cache")
    failures = 0
    for state, command in _cases(gateway):
        for flags in ((), ("--agent",)):
            args = (*flags, *command.split())
            left = _read(first, homes[0], gateway, args)
            right = _read(second, homes[1], gateway, args)
            if left != right:
                print(state, *args, "differ", flush=True)
                failures += 1
            for root in homes:
                _require(
                    (root / "cache/jarvis/vad/silero_vad.onnx").read_bytes() == b"previous cache",
                    "cache replaced",
                )
    return failures


def main() -> int:
    """Check command responses and route counts with a local peer only."""
    pairs = _pairs()
    with tempfile.TemporaryDirectory(prefix="jarvis-probes-") as tmp, _Probe() as gateway:
        thread = threading.Thread(target=gateway.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            failures = _compare(pairs[0][1], pairs[1][1], Path(tmp).resolve(), gateway)
        finally:
            gateway.shutdown()
            thread.join()
    print(f"Probe differences: {failures}")
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
