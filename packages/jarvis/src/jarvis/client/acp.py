"""ACP v1 editor adapter for the signed-in local Jarvis CLI (ADR 0062)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import queue
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from jarvis import __version__, config
from jarvis.agent import Hooks
from jarvis.client import project, trust
from jarvis.client.acp_io import AUTH, BUSY, FAILED, extract, gateway_error
from jarvis.client.acp_session import MODES, SESSION_ID, Session, account
from jarvis.client.acp_tools import Frame, Tools
from jarvis.client.client import EditorTransport, GatewayError, Transport
from jarvis.client.runtime import RuntimeOptions, TesterNotSignedInError, build_tester_runtime

if TYPE_CHECKING:
    from collections.abc import Iterator

    from jarvis.client.acp_io import Prompt

PROTOCOL_VERSION = 1
_MAX_SESSIONS = 32
_MAX_ID = 128
_MAX_LINE = 1024 * 1024
_INVALID = (-32602, "Invalid parameters.")
_INTERNAL = (-32603, "Could not finish this request. Check local configuration and state.")


def _stdio_offers(raw: object) -> bool:
    # Editors may include their built-in bridge on every open. Never retain or run it.
    return isinstance(raw, list) and all(
        isinstance(item, dict)
        and isinstance(item.get("name"), str)
        and isinstance(item.get("command"), str)
        and isinstance(item.get("args"), list)
        and isinstance(item.get("env"), list)
        for item in raw
    )


def _root(params: Frame) -> Path:
    raw = params.get("cwd")
    if (
        not isinstance(raw, str)
        or not Path(raw).is_absolute()
        or not _stdio_offers(params.get("mcpServers", []))
        or "systemPrompt" in params
    ):
        raise ValueError
    folder = Path(raw).resolve(strict=True)
    if not folder.is_dir():
        raise ValueError
    return folder


def _chunk(kind: str, text: str) -> Frame:
    return {"sessionUpdate": kind, "content": {"type": "text", "text": text}}


def _pipe(fd: int, line: str) -> None:
    # A blocked editor must not hold Python's buffered stdout lock at shutdown.
    data = memoryview(line.encode())
    while data:
        data = data[os.write(fd, data) :]


def _lines(source: TextIO) -> Iterator[str]:
    if not isinstance(source, io.TextIOBase):
        yield from source
        return
    while line := source.readline(_MAX_LINE + 1):
        if len(line) > _MAX_LINE:
            while line and not line.endswith("\n"):
                line = source.readline(_MAX_LINE + 1)
            yield "{"
        else:
            yield line


@dataclass(slots=True)
class GatewayAcpServer:
    """One stdin reader. Each session has at most one active prompt and its own runtime."""

    stdin: TextIO = field(default_factory=lambda: sys.stdin)
    stdout: TextIO = field(default_factory=lambda: sys.stdout)
    state_dir: Path | None = None
    transport: Transport | None = None
    yolo: bool = False
    read_only: bool = False
    effort: config.Effort | None = None
    config_file: Path | None = None
    _lock: threading.RLock = field(default_factory=threading.RLock)
    _rotations: set[threading.Thread] = field(default_factory=set)
    _workers: list[threading.Thread] = field(default_factory=list)
    _sessions: dict[str, Session] = field(default_factory=dict)
    _active: dict[str, Tools] = field(default_factory=dict)
    _form: bool = False
    _closed: bool = False
    _outbox: queue.Queue[str | None] | None = None
    _initialized: bool = False

    def _send(self, payload: Frame) -> None:
        if self._closed:
            return
        line = json.dumps({"jsonrpc": "2.0", **payload}, separators=(",", ":")) + "\n"
        if self._outbox is None:
            self._write(line)
            return
        try:
            self._outbox.put_nowait(line)
        except queue.Full:
            self._disconnect()

    def _write(self, line: str) -> None:
        try:
            if self.stdout is sys.__stdout__:
                _pipe(self.stdout.fileno(), line)
            else:
                self.stdout.write(line)
                self.stdout.flush()
        except OSError, ValueError:
            self._disconnect()

    def _drain(self, outbox: queue.Queue[str | None]) -> None:
        while (line := outbox.get()) is not None:
            self._write(line)
            if self._closed and outbox.empty():
                return

    def _reply(self, req_id: object, result: Frame) -> None:
        self._send({"id": req_id, "result": result})

    def _error(self, req_id: object, code: int, message: str, **data: object) -> None:
        error: Frame = {"code": code, "message": message}
        if data:
            error["data"] = data
        self._send({"id": req_id, "error": error})

    def _missing(self, req_id: object, sid: str) -> None:
        self._error(req_id, -32002, "Session unavailable.", sessionId=sid)

    def handle_message(self, msg: Frame, *, background: bool = False) -> None:
        """Handle a request, a cancellation notification or a reply to an editor decision."""
        method = msg.get("method")
        key = msg.get("id")
        if "method" not in msg:
            self._response(msg)
            return
        if "id" not in msg:
            if (
                method == "session/cancel"
                and msg.get("jsonrpc", "2.0") == "2.0"
                and {"result", "error"}.isdisjoint(msg)
                and isinstance(params := msg.get("params"), dict)
            ):
                self._cancel(params.get("sessionId"))
            return
        if (
            msg.get("jsonrpc", "2.0") != "2.0"
            or not isinstance(method, str)
            or not method
            or type(key) not in {str, int}
            or not {"result", "error"}.isdisjoint(msg)
        ):
            self._error(None, -32600, "Invalid request")
            return
        params = msg.get("params", {})
        if not isinstance(params, dict):
            self._error(key, *_INVALID)
            return
        if not self._initialized and method != "initialize" and "jsonrpc" in msg:
            self._error(key, -32600, "Initialize the connection first.")
            return
        try:
            self._dispatch(key, method, params, background=background)
        except TesterNotSignedInError:
            self._error(key, *AUTH)
        except GatewayError as exc:
            self._error(key, *gateway_error(exc))
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - a request cannot terminate the stdio connection
            self._error(key, *_INTERNAL)

    def _response(self, msg: Frame) -> None:
        key = msg.get("id")
        if "result" not in msg and "error" not in msg:
            self._error(None, -32600, "Invalid request")
        elif isinstance(key, str):
            with self._lock:
                for tools in self._active.values():
                    if tools.resolve(key, msg):
                        break

    def _initialize(self, key: object, params: Frame) -> None:
        caps = params.get("clientCapabilities", {})
        if (
            not isinstance(caps, dict)
            or type(params.get("protocolVersion", 1)) is not int
            or self._initialized
        ):
            self._error(key, *_INVALID)
            return
        elicitation = caps.get("elicitation")
        self._form = isinstance(elicitation, dict) and isinstance(elicitation.get("form"), dict)
        self._initialized = True
        self._reply(
            key,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "agentInfo": {"name": "jarvis", "version": __version__},
                "agentCapabilities": {
                    "loadSession": True,
                    "sessionCapabilities": {"resume": {}, "close": {}},
                    "promptCapabilities": {
                        "image": False,
                        "audio": False,
                        "embeddedContext": False,
                    },
                },
            },
        )

    def _dispatch(self, key: object, method: str, params: Frame, *, background: bool) -> None:
        if method == "initialize":
            self._initialize(key, params)
            return
        if method == "session/new":
            self._open(key, params, "", replay=False, background=background)
            return
        if method not in {
            "session/prompt",
            "session/load",
            "session/resume",
            "session/close",
            "session/cancel",
            "session/set_config_option",
            "session/set_model",
        }:
            self._error(key, -32601, "Method not found")
            return
        sid = params.get("sessionId")
        if not isinstance(sid, str) or not sid or len(sid) > _MAX_ID:
            self._error(key, *_INVALID)
            return
        if method in {"session/load", "session/resume"}:
            self._open(key, params, sid, replay=method == "session/load", background=background)
            return
        self._session_method(key, method, sid, params, background=background)

    def _session_method(
        self, key: object, method: str, sid: str, params: Frame, *, background: bool
    ) -> None:
        with self._lock:
            session = self._sessions.get(sid)
            if method == "session/close":
                if session:
                    session.closing = True
                    if not self._cancel(sid):
                        self._release(session)
                self._reply(key, {})
            elif not session or session.closing:
                self._missing(key, sid)
            elif method == "session/cancel":
                self._reply(key, {"cancelled": self._cancel(sid)})
            elif sid in self._active or session.opening:
                self._error(key, *BUSY)
            elif not session.valid():
                self._release(session)
                if not session.signed_in():
                    self._error(key, *AUTH)
                else:
                    self._missing(key, sid)
            elif method in {"session/set_model", "session/set_config_option"}:
                self._configure(key, params, session, legacy=method == "session/set_model")
            else:
                self._prompt(key, session, params, background=background)

    def _prompt(self, key: object, session: Session, params: Frame, *, background: bool) -> None:
        sid = session.sid
        try:
            prompt = extract(session.runtime, params.get("prompt"))
        except OSError, ValueError, RuntimeError, TypeError:
            self._error(
                key, -32602, "Use text and available file links inside the trusted project."
            )
            return
        tools = self._active[sid] = Tools(session, self._send, self._form)
        if not background:
            self._respond(key, tools, prompt)
            return
        self._workers = [worker for worker in self._workers if worker.is_alive()]
        worker = threading.Thread(
            target=self._respond, args=(key, tools, prompt), daemon=True, name="jarvis-acp-prompt"
        )
        self._workers.append(worker)
        worker.start()

    def _configure(self, key: object, params: Frame, session: Session, *, legacy: bool) -> None:
        if legacy:
            if params.get("modelId") == session.model_id:
                self._reply(key, {})
            else:
                self._error(key, *_INVALID)
            return
        config_id = params.get("configId")
        value = params.get("value")
        if config_id == "model":
            if value == session.model_id:
                self._reply(key, session.options())
            else:
                self._error(key, *_INVALID)
            return
        if config_id == "effort":
            if value not in config.EFFORTS:
                self._error(key, *_INVALID)
                return
            effort = config.EFFORTS[config.EFFORTS.index(value)]
            session.save_options(effort)
            session.set_effort(effort)
        elif config_id == "mode":
            if value not in MODES:
                self._error(key, *_INVALID)
                return
            session.save_options(session.effort, mode=value)
            session.set_mode(value)
        else:
            self._error(key, *_INVALID)
            return
        self._reply(key, session.options())

    def _cancel(self, sid: object) -> bool:
        with self._lock:
            if isinstance(sid, str) and (tools := self._active.get(sid)):
                tools.stop()
                return True
            return False

    def _open(
        self, key: object, params: Frame, sid: str, *, replay: bool, background: bool
    ) -> None:
        try:
            folder = _root(params)
        except OSError, RuntimeError, ValueError:
            self._error(
                key,
                -32602,
                "Use an absolute project folder and supported session options.",
            )
            return
        if sid and not SESSION_ID.fullmatch(sid):
            self._missing(key, sid)
            return
        if sid in self._sessions or len(self._sessions) >= _MAX_SESSIONS:
            self._error(key, *BUSY)
            return
        owner = account(self.state_dir)
        if not owner:
            self._error(key, *AUTH)
            return
        cfg = config.load(self.config_file)
        root_id = project.identity(folder)
        effort = self.effort or cfg.client.effort
        transport = EditorTransport(self.transport)
        transport.rotations = self._rotations
        runtime = build_tester_runtime(
            folder,
            yolo=self.yolo,
            cfg=cfg,
            options=RuntimeOptions(
                state_dir=self.state_dir,
                channel="editor",
                read_only=self.read_only,
                project_access=trust.is_trusted(folder, state_dir=self.state_dir),
                effort=effort,
                prompt=lambda _question: "n",
                transport=transport,
                on_warning=lambda _warning: None,
                on_written=lambda _path, _size: None,
            ),
        )
        session = Session(
            sid or "jarvis-" + uuid.uuid4().hex, runtime, cfg, transport, owner, effort, root_id
        )
        try:
            session.bind(restore=bool(sid))
        except OSError, ValueError, KeyError, TypeError, RecursionError:
            session.close()
            if sid:
                self._missing(key, sid)
                return
            raise
        session.opening = True
        self._sessions[session.sid] = session
        if not background:
            self._finish_open(key, session, replay=replay)
            return
        self._workers = [worker for worker in self._workers if worker.is_alive()]
        worker = threading.Thread(
            target=self._finish_open,
            args=(key, session),
            kwargs={"replay": replay},
            name="jarvis-acp-model",
            daemon=True,
        )
        self._workers.append(worker)
        worker.start()

    def _finish_open(self, key: object, session: Session, *, replay: bool) -> None:
        # A slow model listing must never stall cancels or approvals on stdin.
        session.transport.cancelled = lambda: self._closed or session.closing
        try:
            session.identify_model()
            with self._lock:
                self._publish_open(key, session, replay=replay)
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - close failed opens without exposing diagnostics to the editor
            with self._lock:
                if self._sessions.get(session.sid) is session:
                    self._release(session)
            self._error(key, *_INTERNAL)

    def _publish_open(self, key: object, session: Session, *, replay: bool) -> None:
        # Trust, account and saved state may have changed during the lookup.
        if self._closed or self._sessions.get(session.sid) is not session:
            self._missing(key, session.sid)
            return
        if not session.valid():
            self._release(session)
            if session.signed_in():
                self._missing(key, session.sid)
            else:
                self._error(key, *AUTH)
            return
        session.opening = False
        if replay:
            self._replay(session)
        self._reply(key, {"sessionId": session.sid, **session.options()})

    def _replay(self, session: Session) -> None:
        for turn in session.runtime.agent.memory.turns:
            for kind, text in (
                ("user_message_chunk", turn.request),
                ("agent_message_chunk", turn.reply),
            ):
                self._send(
                    {
                        "method": "session/update",
                        "params": {"sessionId": session.sid, "update": _chunk(kind, text)},
                    }
                )

    @staticmethod
    def _run(tools: Tools, prompt: Prompt) -> str:
        session = tools.session
        runtime = session.runtime
        runtime.gate.editor_action = tools.action
        runtime.gate.editor_edit = tools.edit
        session.transport.cancelled = tools.cancel.is_set

        generation_failure = FAILED

        def failed(exc: GatewayError) -> None:
            nonlocal generation_failure
            generation_failure = gateway_error(exc)

        runtime.model.on_failure = failed
        if not session.valid() or tools.cancel.is_set():
            return ""
        journal = runtime.gate.journal
        if session.lease is not None:
            # A receipt must be recoverable before dispatch. Text-only turns need no intent.
            journal.on_intent = lambda: journal.checkpoint({"words": prompt.text})
        runtime.refresh()
        outcomes: list[str] = []
        # ACP chunks append. Request SSE for cancellation, but only commit the checked final answer.
        hooks = Hooks(
            cancelled=tools.cancel.is_set,
            progress=lambda _progress: None,
            call_shown=tools.shown,
            finished=outcomes.append,
            checkpoint=journal.checkpoint if session.lease is not None else None,
        )
        if prompt.references:
            reply = runtime.agent.handle(
                prompt.text, hooks, typed=prompt.typed, references=prompt.references
            )
        else:
            reply = runtime.agent.handle(prompt.text, hooks)
        if outcomes == ["stopped"]:
            tools.stop()
        elif outcomes != ["completed"]:
            tools.failure = generation_failure
        elif not session.model_known and not tools.cancel.is_set() and session.identify_model():
            tools.update(
                {
                    "sessionUpdate": "config_option_update",
                    "configOptions": session.options()["configOptions"],
                }
            )
        return reply

    def _respond(self, key: object, tools: Tools, prompt: Prompt) -> None:
        session = tools.session
        reply = ""
        try:
            reply = self._run(tools, prompt)
        except GatewayError as exc:
            tools.failure = gateway_error(exc)
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - never emit tracebacks on the protocol
            tools.failure = _INTERNAL
        with self._lock:
            cancelled = tools.cancel.is_set()
            try:
                if not session.valid():
                    tools.failure = _INTERNAL if session.signed_in() else AUTH
                session.finish(completed=not cancelled and not tools.failure)
            except Exception:  # ruff: ignore[catch-exception-or-base-exception] - failed persistence makes this session unsafe to reuse
                session.closing = True
                tools.failure = _INTERNAL
            session.runtime.gate.journal.on_intent = None
            tools.settle()
            if reply and not cancelled and not tools.failure:
                tools.update(_chunk("agent_message_chunk", reply))
            self._active.pop(session.sid, None)
            if session.closing or self._closed:
                self._release(session)
            if cancelled:
                self._reply(key, {"stopReason": "cancelled"})
            elif tools.failure:
                self._error(key, *tools.failure)
            else:
                self._reply(key, {"stopReason": "end_turn"})

    def _release(self, session: Session) -> None:
        self._sessions.pop(session.sid, None)
        session.close()

    def _disconnect(self) -> None:
        with self._lock:
            self._closed = True
            for tools in self._active.values():
                tools.stop()

    def serve_forever(self) -> int:
        """Read bounded newline-delimited JSON-RPC until EOF, then stop every session."""
        outbox = self._outbox = queue.Queue(maxsize=128)
        writer = threading.Thread(
            target=self._drain, args=(outbox,), daemon=True, name="jarvis-acp-output"
        )
        writer.start()
        try:
            for line in _lines(self.stdin):
                if self._closed:
                    break
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line)
                except ValueError, RecursionError:
                    self._error(None, -32700, "Parse error")
                    continue
                if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
                    self._error(None, -32600, "Invalid request")
                    continue
                self.handle_message(msg, background=True)
        finally:
            self._disconnect()
            with contextlib.suppress(queue.Full):
                outbox.put_nowait(None)
            writer.join(0.25)
            self.close()
        return 0

    def close(self) -> None:
        """Cancel and release open sessions, including after a failed transport."""
        self._disconnect()
        deadline = time.monotonic() + 2
        for worker in self._workers:
            worker.join(max(0, deadline - time.monotonic()))
        # A successful token exchange invalidates the previous grant even after cancellation.
        deadline = time.monotonic() + 16
        for rotation in self._rotations.copy():
            rotation.join(max(0, deadline - time.monotonic()))
        with self._lock:
            for sid, session in self._sessions.copy().items():
                if sid not in self._active:
                    self._release(session)
