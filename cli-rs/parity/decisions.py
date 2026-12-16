"""Exercise editor approval through real pipes with synthetic files and a loopback model."""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from .replay import (
    _REPLY,
    _client,
    _Gateway,
    _Handler,
    _MismatchError,
    _pairs,
    _prepare,
    _require,
    _unique,
)

if TYPE_CHECKING:
    from .replay import Frame, Trace, _Rpc

_ASK = "session/request_permission"
_FORM = "elicitation/create"


class Script(_Gateway):
    """Return one tool per round, then the ordinary final answer."""

    def __init__(self) -> None:
        """Install a scripted tool responder on the private gateway."""
        super().__init__()
        self.RequestHandlerClass = _Tools
        self.calls: list[tuple[str, Frame]] = []


class _Tools(_Handler):
    def _reply(self, body: bytes, mime: str = "application/json") -> None:
        gateway = self.gateway
        if (
            isinstance(gateway, Script)
            and gateway.calls
            and self.path.endswith("/chat/completions")
        ):
            name, args = gateway.calls.pop(0)
            tool = {
                "id": f"tool{len(gateway.history)}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
            message = {"role": "assistant", "content": "", "tool_calls": [tool]}
            if mime == "text/event-stream":
                tool["index"] = 0
                start = {"index": 0, "delta": message, "finish_reason": None}
                end = {"index": 0, "delta": {}, "finish_reason": "tool_calls"}
                body = (
                    b"".join(
                        b"data: " + json.dumps({"choices": [row]}).encode() + b"\n\n"
                        for row in (start, end)
                    )
                    + b"data: [DONE]\n\n"
                )
            else:
                row = {"index": 0, "message": message, "finish_reason": "tool_calls"}
                body = json.dumps({"choices": [row]}).encode()
        super()._reply(body, mime)


def _decision(rpc: _Rpc, sid: str, method: str, path: Path) -> tuple[str, Frame]:
    active: set[str] = set()
    while True:
        frame = json.loads(rpc.lines.get(timeout=5), object_pairs_hook=_unique)
        _require(frame["jsonrpc"] == "2.0" and frame["params"]["sessionId"] == sid, "scope")
        params = frame["params"]
        if frame["method"] == method:
            break
        _require(frame["method"] == "session/update", "update")
        update = params["update"]
        key = update["toolCallId"]
        if update["sessionUpdate"] == "tool_call":
            _require(key not in active, "duplicate call")
            active.add(key)
        else:
            _require(update["sessionUpdate"] == "tool_call_update", "tool result")
            _require(key in active and update["status"] == "completed", "read result")
            active.remove(key)
    if method == _FORM:
        key = params["toolCallId"]
        diff = json.loads(params["message"].split("\n", 1)[1])
        _require(diff["oldText"] == "old text", "preimage")
        result = {"action": "accept", "content": {"reviewed": True}}
    else:
        key = params["toolCall"]["toolCallId"]
        diff = params["toolCall"]["content"][0]
        (option,) = [o["optionId"] for o in params["options"] if o["kind"] == "allow_once"]
        result = {"outcome": {"outcome": "selected", "optionId": option}}
    _require(active == {key} and Path(diff["path"]) == path, "target")
    _require(diff["newText"] == "new text", "postimage")
    return key, {"jsonrpc": "2.0", "id": frame["id"], "result": result}


def _send(rpc: _Rpc, frame: Frame) -> None:
    rpc.writer.write(json.dumps(frame) + "\n")
    rpc.writer.flush()


def _setup(home: Path, gateway: Script, method: str, action: str) -> tuple[Path, bytes | None]:
    path = home / "project/demo"
    settings = home / "config/jarvis"
    settings.mkdir(parents=True)
    timeout = 0.1 if action == "expire" else 0
    (settings / "config.toml").write_text(f"[chat]\nask_timeout_s={timeout}\n", encoding="utf-8")
    replace = method == _FORM
    expected = b"old text" if replace else None
    if replace:
        path.write_bytes(b"old text")
        gateway.calls.append(("read_file", {"path": path.name}))
    args = {
        "path": path.name,
        "mode": "write" if replace else "create",
        "content": "new text",
        "reason": "Check the draft",
    }
    gateway.calls.append(("write_file", args))
    return path, expected


def _exercise(home: Path, exe: Path, gateway: Script, method: str, action: str) -> None:
    path, expected = _setup(home, gateway, method, action)
    trace: Trace = {}
    with _client(exe, home, trace) as rpc:
        rpc.call(
            "init",
            "initialize",
            protocolVersion=1,
            clientCapabilities={"elicitation": {"form": {}}},
        )
        sid = rpc.call("new", "session/new", cwd=str(path.parent), mcpServers=[])["sessionId"]
        ident = rpc.send("session/prompt", sessionId=sid, prompt="Check the project")
        key, answer = _decision(rpc, sid, method, path)
        if action == "eof":
            rpc.writer.close()
        else:
            if action == "cancel":
                _send(
                    rpc,
                    {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}},
                )
            elif action == "ambiguous":
                _send(rpc, {**answer, "params": {"sessionId": sid}})
            elif action == "change":
                expected = b"concurrent edit"
                path.write_bytes(expected)
                _send(rpc, answer)
            elif action == "accept":
                expected = b"new text"
                _send(rpc, answer)
            result = rpc.receive("turn", ident)
            stop = "cancelled" if action == "cancel" else "end_turn"
            _require(result == {"stopReason": stop}, "decision result")
            updates = [row["params"]["update"] for row in trace["turn"][:-1]]
            (settled,) = [u for u in updates if u["sessionUpdate"] == "tool_call_update"]
            _require(settled["toolCallId"] == key, "settled call")
            _require(
                settled["status"] == ("completed" if action == "accept" else "failed"), "status"
            )
            if action == "cancel":
                _require(len(updates) == 1, "cancelled answer")
            _send(rpc, answer)
            follow = rpc.call("next", "session/prompt", sessionId=sid, prompt="After")
            _require(follow == {"stopReason": "end_turn"}, "resume")
            _require(trace["next"][0]["params"]["update"]["content"]["text"] == _REPLY, "reply")
            rpc.call("close", "session/close", sessionId=sid)
    _require(not gateway.calls, "unused tool")
    _require((path.read_bytes() if path.exists() else None) == expected, "file after decision")


def _run(exe: Path, method: str, action: str) -> None:
    with tempfile.TemporaryDirectory(prefix="jarvis-review-") as scratch, Script() as gateway:
        home = Path(scratch).resolve()
        _prepare(home, gateway)
        thread = threading.Thread(target=gateway.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            _exercise(home, exe, gateway, method, action)
        finally:
            gateway.shutdown()
            thread.join()


def main() -> int:
    """Check each executable independently against the same expected effects."""
    for label, exe, _ in _pairs()[:2]:
        for method in (_ASK, _FORM):
            for action in ("cancel", "eof", "change", "ambiguous", "expire", "accept"):
                try:
                    _run(exe, method, action)
                except (
                    OSError,
                    queue.Empty,
                    subprocess.TimeoutExpired,
                    ValueError,
                    KeyError,
                    TypeError,
                    IndexError,
                ) as exc:
                    reason = str(exc) if isinstance(exc, _MismatchError) else type(exc).__name__
                    print(label, method, action, reason, file=sys.stderr)
                    return 1
                print(label, method, action, "ok", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
