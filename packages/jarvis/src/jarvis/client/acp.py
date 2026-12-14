"""Gateway-backed ACP (Agent Client Protocol) JSON-RPC stdio server for `jarvis acp` (ADR 0062).

Allows any cross-platform `jarvis` user to connect editors (T3 Code, Zed, etc.) to Jarvis via
their signed-in gateway account without any host-only dependencies or local Strata server.
"""

from __future__ import annotations

import json
import sys
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, TextIO

from jarvis import __version__, config
from jarvis.agent import CallShown, Hooks
from jarvis.client import trust
from jarvis.client.client import GatewayError, Transport
from jarvis.client.runtime import RuntimeOptions, TesterNotSignedInError, build_tester_runtime
from jarvis.redact import redact
from jarvis.tui.tool_output import tool_badge
from jarvis.tui.viewport import fit

if TYPE_CHECKING:
    from jarvis.client.runtime import TesterRuntime

PROTOCOL_VERSION: Final = 1


@dataclass(slots=True)
class GatewayAcpServer:
    """Minimal JSON-RPC 2.0 ACP server over stdio backed by `jarvis.client.runtime`."""

    stdin: TextIO = field(default_factory=lambda: sys.stdin)
    stdout: TextIO = field(default_factory=lambda: sys.stdout)
    state_dir: Path | None = None
    transport: Transport | None = None
    yolo: bool = False
    read_only: bool = False
    _write_lock: threading.Lock = field(default_factory=threading.Lock)
    _workers: list[threading.Thread] = field(default_factory=list)
    _sessions: dict[str, TesterRuntime] = field(default_factory=dict)
    _active_cancel: dict[str, threading.Event] = field(default_factory=dict)

    def _send(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, separators=(",", ":")) + "\n"
        with self._write_lock:
            self.stdout.write(line)
            self.stdout.flush()

    def _reply(self, req_id: object, result: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _error(self, req_id: object, code: int, message: str) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def handle_message(self, msg: dict[str, Any], *, background: bool = False) -> None:
        """Dispatch one incoming JSON-RPC 2.0 ACP request or notification."""
        method = str(msg.get("method") or "")
        req_id = msg.get("id")
        params = msg.get("params")
        data = params if isinstance(params, dict) else {}

        if method == "initialize":
            self._reply(
                req_id,
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "agentInfo": {"name": "jarvis", "version": __version__},
                    "agentCapabilities": {"loadSession": False},
                },
            )
            return

        if method == "session/new":
            self._session_new(req_id, data)
            return

        if method == "session/prompt":
            self._session_prompt(req_id, data, background=background)
            return

        if method == "session/cancel":
            sid = str(data.get("sessionId") or "")
            if (ev := self._active_cancel.get(sid)) is not None:
                ev.set()
            if req_id is not None:
                self._reply(req_id, {"cancelled": True})
            return

        if req_id is not None:
            self._error(req_id, -32601, f"Method not found: {method}")

    def _session_new(self, req_id: object, params: dict[str, Any]) -> None:
        raw_cwd = params.get("cwd", ".")
        try:
            folder = Path(raw_cwd).expanduser().resolve(strict=True) if raw_cwd else None
        except OSError, RuntimeError, TypeError, ValueError:
            folder = None
        if folder is None or not folder.is_dir():
            self._error(req_id, -32602, "Choose an existing project folder.")
            return
        try:
            runtime = build_tester_runtime(
                folder,
                yolo=self.yolo,
                cfg=config.load(),
                options=RuntimeOptions(
                    state_dir=self.state_dir,
                    channel="editor",
                    read_only=self.read_only,
                    project_access=self.yolo or trust.is_trusted(folder, state_dir=self.state_dir),
                    prompt=lambda _msg: "n",  # non-interactive ACP denies unapproved shell
                    transport=self.transport,
                ),
            )
        except (TesterNotSignedInError, GatewayError) as exc:
            self._error(req_id, -32001, str(exc))
            return
        sid = f"jarvis-{uuid.uuid4().hex[:12]}"
        self._sessions[sid] = runtime
        self._reply(req_id, {"sessionId": sid})

    def _session_prompt(self, req_id: object, params: dict[str, Any], *, background: bool) -> None:
        sid = str(params.get("sessionId") or "")
        runtime = self._sessions.get(sid)
        if runtime is None:
            self._error(req_id, -32602, f"Unknown sessionId: {sid}")
            return
        prompt_text = _extract_prompt_text(params.get("prompt"))
        if not prompt_text:
            self._error(req_id, -32602, "Empty prompt.")
            return

        if sid in self._active_cancel:
            self._error(req_id, -32002, "A prompt is already running in this session.")
            return
        cancel = threading.Event()
        self._active_cancel[sid] = cancel
        if not background:
            self._respond(req_id, sid, prompt_text, cancel)
            return
        self._workers = [worker for worker in self._workers if worker.is_alive()]
        worker = threading.Thread(
            target=self._respond,
            args=(req_id, sid, prompt_text, cancel),
            name="jarvis-acp-prompt",
            daemon=True,
        )
        self._workers.append(worker)
        worker.start()

    def _tool_update(self, sid: str, call: CallShown, active: dict[str, str]) -> None:
        title, detail = tool_badge(call)
        new = call.digest not in active
        step_id = active.setdefault(call.digest, uuid.uuid4().hex)
        if call.text is not None:
            active.pop(call.digest, None)
        self._notify(
            "session/update",
            {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "tool_call" if new else "tool_call_update",
                    "toolCallId": step_id,
                    "title": fit(redact(f"{title} {detail}".strip()), 110),
                    "status": "in_progress"
                    if call.text is None
                    else ("completed" if call.ok else "failed"),
                },
            },
        )

    def _respond(self, req_id: object, sid: str, prompt_text: str, cancel: threading.Event) -> None:
        runtime = self._sessions[sid]
        sent_len = [0]
        active: dict[str, str] = {}

        def _on_preview(full: str) -> None:
            if cancel.is_set():
                return
            delta = full[sent_len[0] :]
            if delta:
                sent_len[0] = len(full)
                self._notify(
                    "session/update",
                    {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": delta},
                        },
                    },
                )

        def _on_call(call: CallShown) -> None:
            if call.op == "no_action" or cancel.is_set():
                return
            self._tool_update(sid, call, active)

        failure: tuple[int, str] | None = None
        try:
            runtime.refresh()
            reply = runtime.agent.handle(
                prompt_text,
                Hooks(cancelled=cancel.is_set, preview=_on_preview, call_shown=_on_call),
            )
            if reply and not sent_len[0]:
                _on_preview(reply)
        except GatewayError as exc:
            failure = (-32002, str(exc))
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - every RPC needs a response, even if the worker failed
            failure = (-32603, "Could not finish this request.")
        finally:
            # An editor can immediately send its next prompt as soon as we flush the reply.
            self._active_cancel.pop(sid, None)
        if failure:
            self._error(req_id, *failure)
        else:
            self._reply(req_id, {"stopReason": "cancelled" if cancel.is_set() else "end_turn"})

    def serve_forever(self) -> int:
        """Read newline-delimited JSON-RPC messages from stdin until EOF."""
        for raw in self.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                self._error(None, -32700, "Parse error")
                continue
            if not isinstance(parsed, dict):
                self._error(None, -32600, "Invalid request")
                continue
            self.handle_message(parsed, background=True)
        for worker in self._workers:
            worker.join()
        for runtime in self._sessions.values():
            runtime.agent.release_operations()
        return 0


def _extract_prompt_text(raw: object) -> str:
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, list):
        parts: list[str] = [
            item["text"]
            for item in raw
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ]
        return "\n".join(parts).strip()
    return ""
