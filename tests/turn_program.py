"""Answers a request of Jarvis Web with its turn in Rust, for tests that have no server.

The program is `host-rs/web/examples/turn.rs`. It says in lines of JSON what happens, and this
passes each on to whoever listens, as `turn_front.py` does.
"""

import base64
import contextlib
import os
import sys
import threading
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import certifi
import PIL
import pytest
from turn_line import Asks, Relay, TurnProgram, tools_command
from web_turn import AskedTurn

import jarvis_host
from jarvis import __version__, logfiles
from jarvis.model import ModelCancelledError, ModelError, StrataModel
from jarvis_host.hostprogram import log_level
from jarvis_host.webchat import filterswitch, steps, turn_front, verification
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.reply_images import clean_reply_image
from jarvis_host.webchat.sandbox import Sandbox
from jarvis_host.webchat.usage import Spent
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence

    from jarvis.pictures import Picture
    from jarvis_host.webchat.store import Message
    from jarvis_host.webchat.web_state import WebTurn
    from jarvis_host.webchat.workspaces import Workspaces

HOST = Path(__file__).parents[1] / "host-rs"
PROGRAM = Path(os.environ.get("JARVIS_TURN_PROGRAM", HOST / "target/debug/examples/turn"))
WEB = Path(os.environ.get("JARVIS_WEB_PROGRAM", HOST / "target/debug/jarvis-web"))
STOPS_S = 2
CHAT = vars(StrataModel)["chat"]  # what it is before a test puts its own in its place


@dataclass
class Instead:
    """What a test starts in the place of the real programs."""

    # The engine, and whether all that the user shut is kept from its commands.
    engine: tuple[list[str], bool] | None = None
    # The tools beside it: a command, or what makes one of the real command.
    tools: list[str] | Callable[[list[str]], list[str]] | None = None


INSTEAD = Instead()


def require_turn() -> None:
    """Skip where the program is not built, unless this run is to test it."""
    if not PROGRAM.is_file():
        why = "build the turn first: cargo build -p jarvis-web --example turn"
        if os.environ.get("JARVIS_NEEDS_SANDBOX"):
            pytest.fail(why)
        pytest.skip(why)


@dataclass
class _Nowhere:
    """In place of `Workspaces` where a request ends before it needs one."""

    folder: Path

    def mount(self, _profile: str) -> Path:
        return self.folder


@dataclass
class _Ask:
    """A request as `reply` was given it."""

    sandbox: EngineSandbox
    profile: Path
    model: StrataModel
    history: list[Message]
    words: str
    turn: WebTurn | None
    pictures: Sequence[Picture]
    more: dict[str, Any]
    stats: dict[str, object]

    @property
    def setup(self) -> Sandbox:
        """The server's own. A test that has nothing prepared may give none."""
        setup = cast("Sandbox | None", self.sandbox.setup)
        return setup or Sandbox(cast("Workspaces", _Nowhere(self.profile)))

    @property
    def workspace(self) -> Path:
        return self.setup.workspaces.mount(self.profile.name)

    def asked(self) -> dict[str, object]:
        """What is asked for."""
        turn, more, known = self.turn, self.more, logfiles.current()
        return {
            "profile": str(self.profile),
            "workspace": str(self.workspace),
            "request": (turn.run_id if turn else "") or os.urandom(16).hex(),
            "logged": known.get("request", ""),
            "account": known.get("account", ""),
            "session": more.get("session", ""),
            "words": self.words,
            "history": [
                {
                    "request": user["content"],
                    "reply": reply["content"],
                    "is_stopped": bool(reply.get("stopped")),
                    "memory": reply.get("memory"),
                }
                for user, reply in zip(self.history[::2], self.history[1::2], strict=True)
            ],
            "summary": turn.prior_summary if turn else None,
            "known": turn.prior_known if turn else {},
            "compact": more.get("compact"),
            "pictures": [
                {"name": one.name, "mime": one.mime, "data": base64.b64encode(one.data).decode()}
                for one in self.pictures
            ],
            "effort": more.get("effort", ""),
            "sees": more.get("vision", False),
            "window": more.get("window"),
            "resume": more.get("resume"),
            "goes_on": bool(turn and turn.recovering),
            "web_state": turn.previous if turn else "",
            "sites": turn.sites if isinstance(turn, AskedTurn) else [],
            "is_owner": bool(turn and turn.web_owner),
            "watches": self.setup.videos is not None,
            "todos": turn.todos if turn else None,
        }

    def _tools(self) -> dict[str, object]:
        """How the tools beside the engine are started: as the server does, or by a command."""
        if isinstance(INSTEAD.tools, list):
            return {"command": INSTEAD.tools}
        toolbox = turn_front.toolbox(self.setup.agent_browser, WEB)
        if INSTEAD.tools is None and INSTEAD.engine is None:
            return {"toolbox": toolbox}
        real = tools_command(toolbox, self.profile, self.workspace, PROGRAM)
        return {"command": real if INSTEAD.tools is None else INSTEAD.tools(real)}

    def server(self, address: str) -> dict[str, object]:
        """What this server has. The model is asked at `address`."""
        sandbox, setup, cfg = self.sandbox, self.setup, self.model.config
        limits, thinking, home = setup.limits, cfg.thinking_temperature, Path.home()
        program = {
            "engine": str(sandbox.program),
            "pillow": str(Path(PIL.__file__).parent),
            "packages": [sys.prefix],
            "rea": None,
            "is_scoped": False,  # it only limits the memory, and a test has no systemd
        }
        return {
            "is_usable": sandbox.usable(),
            "engine": {"program": program}
            if INSTEAD.engine is None
            else {"command": [*INSTEAD.engine]},
            "tools": self._tools(),
            "modules": str(Path(jarvis_host.__file__).parents[1]),
            "model": {
                "address": address,
                "key": self.model.api_key,
                "patience_s": cfg.request_timeout_s,
                "connect_s": cfg.request_timeout_s,
                "is_remote": False,
                "certificates": certifi.where(),
            },
            "served": {
                "name": cfg.model,
                "temperature": cfg.temperature,
                "thinking_temperature": None if thinking == "model" else thinking,
                "logit_bias": dict(self.model.logit_bias),
                "efforts": self.model.efforts.table(),
                "patience_s": cfg.request_timeout_s,
            },
            "shown": {
                "private": steps.private_values(),
                "receipt_label": verification.LABEL,
                "receipt": verification.RECEIPT_SENTENCE.pattern,
            },
            "chat": limits.chat,
            "coding": limits.coding,
            "shell_s": limits.shell_s,
            "setup": {
                "version": __version__,
                "spotify": setup.spotify_client_id,
                "search_url": setup.search_url,
                "videos": setup.videos is not None and setup.videos.offered(),
            },
            "log_level": log_level(),
            "filters": str(filterswitch.file()),
            "folders": [str(home), *(str(home / name) for name in (".config", ".state", ".data"))],
        }

    def hear(self, kind: str, value: Any) -> None:  # ruff: ignore[any-type] - what the kind has
        """Pass an event on to whoever listens for it."""
        if kind == "spent":
            before, now = self.stats.get("spent"), Spent(*value)
            self.stats["spent"] = before + now if isinstance(before, Spent) else now
        elif kind == "picture":
            if self.turn is not None and (picture := clean_reply_image(*value)) is not None:
                self.turn.images.append(picture)
        elif kind == "steered" and (steering := self.more.get("steering")) is not None:
            taken, hears = steering.took(len(value)), self.more.get(kind)
            if taken is not None and hears is not None:
                hears(taken)
        elif (hears := self.more.get(kind)) is not None:
            hears(value)

    def ends(self, said: dict[str, Any]) -> str:
        """Return the reply.

        Raises:
            ModelCancelledError: the request was stopped.
            ModelError: there is no engine, or it ended early.
            WorkspaceError: its sandbox could not be made, or no engine says what came out of it.
        """
        if self.turn is not None:
            self.turn.memory, self.turn.summary = said.get("memory"), said.get("summary")
            self.turn.current = said.get("web_state")
            self.turn.known = said.get("known")
        if isinstance(self.turn, AskedTurn):
            self.turn.site_change = said.get("site_change") or {}
        self.stats.update(said.get("stats") or {})
        match said.get("end"):
            case "reply":
                return said["text"]
            case "stopped":
                raise ModelCancelledError
            case "workspace":
                raise WorkspaceError
            case _ if not self.sandbox.usable():
                msg = "There is no usable engine."
                raise ModelError(msg)
            case _:
                msg = "The engine stopped before finishing."
                raise ModelError(msg)


def python_answers(model: StrataModel) -> Asks | None:
    """What answers by the Python class where a test has changed it, or None where none has."""
    if vars(StrataModel)["chat"] is CHAT:
        return None

    def chat(asked: dict[str, Any], *, wanted: bool | str) -> dict[str, Any]:
        try:
            if wanted == "verdict":
                from webchat_engine import judged  # ruff: ignore[import-outside-top-level] - it has `RustEngine` from here

                return judged(model.chat, asked)
            return model.chat(
                asked["messages"],
                asked.get("tools", []),
                require_tool=wanted,
                max_tokens=asked["max_tokens"],
                cancelled=lambda: False,
            )
        except ModelCancelledError:
            time.sleep(STOPS_S)  # The request is stopped before it hears more.
            raise

    return chat


@contextlib.contextmanager
def _address(model: StrataModel) -> Generator[str]:
    """Where the model is asked: at its server, or here if a test answers in its place."""
    chat = python_answers(model)
    if chat is None and model.transport is None:
        yield model.config.base_url
        return
    with Relay(model, chat=chat) as relay:
        yield relay.address


def _follow(program: TurnProgram, ask: _Ask, server: dict[str, object]) -> dict[str, Any]:
    """Do what its lines ask for, and return the last one."""
    for said in program.follow(ask.asked(), server):
        match said["say"]:
            case "watch":
                watch = partial(_watch, program, ask, said["call"])
                threading.Thread(target=watch, daemon=True).start()
            case "told":
                ask.hear(said["kind"], said["value"])
                if said["kind"] == "checkpoint":
                    program.say("took")
            case _:
                return said
    return {}


def _watch(program: TurnProgram, ask: _Ask, call: dict[str, Any]) -> None:
    """Watch a video as the server does, until the request is over."""
    answer: dict[str, Any] = {}
    if videos := ask.setup.videos:
        answer = videos.answer({"id": "watch", **call}, ask.workspace, program.over.is_set)
    answer.pop("id", None)
    program.say("watched", answer=answer)


def reply(  # ruff: ignore[too-many-parameters] - one request and who hears of it
    self: EngineSandbox,
    profile: Path,
    model: StrataModel,
    history: list[Message],
    words: str,
    *,
    cancelled: Callable[[], bool],
    pictures: Sequence[Picture] = (),
    stats: dict[str, object] | None = None,
    web_turn: WebTurn | None = None,
    **more: Any,  # ruff: ignore[any-type] - whatever else a request has
) -> str:
    """Run one request and return its reply. It raises what `FrontTurn.reply` raises."""
    told = stats if stats is not None else {}
    ask = _Ask(self, profile, model, history, words, web_turn, pictures, more, told)
    with _address(model) as address:
        steering, is_lost = more.get("steering"), bool(more.get("lost"))
        program = TurnProgram(PROGRAM, cancelled, steering, is_lost=is_lost)
        said = _follow(program, ask, ask.server(address))
    return ask.ends(said)


def compact(  # ruff: ignore[too-many-parameters] - one chat and who hears of it
    self: EngineSandbox,
    profile: Path,
    model: StrataModel,
    history: list[Message],
    focus: str,
    *,
    web_turn: WebTurn,
    stats: dict[str, object],
    **more: Any,  # ruff: ignore[any-type] - whatever else a request has
) -> None:
    """Have the engine sum a chat up. It raises what `FrontTurn.compact` raises."""
    reply(
        self,
        profile,
        model,
        history,
        "",
        cancelled=lambda: False,
        web_turn=web_turn,
        stats=stats,
        compact=focus,
        **more,
    )


class RustEngine(EngineSandbox):
    """An `EngineSandbox` that answers without a server."""

    compact = compact

    reply = reply  # ty: ignore[incompatible-method-override] - a request is always asked so
