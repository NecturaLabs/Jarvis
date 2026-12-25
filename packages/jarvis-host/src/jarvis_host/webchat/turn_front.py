"""The engine's part of a reply, done by `jarvis-web`.

The program that keeps the line and the run (`turn_worker.py`) also starts the engine and answers
it (`host-rs/web/src/runs/engine.rs`). It says in lines of JSON what happens, and this passes each
on to whoever listens here, in the order it came.
"""

from __future__ import annotations

import base64
import sys
import threading
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import certifi
import PIL

import jarvis
import jarvis_host
from jarvis import __version__, contract, logfiles, paths
from jarvis.model import REMOTE_CONNECT_S, ModelCancelledError, ModelError
from jarvis_host.hostprogram import log_level
from jarvis_host.webchat import filterswitch, steps, verification
from jarvis_host.webchat.reply_images import clean_reply_image
from jarvis_host.webchat.sandbox import SOURCE, find_agent_browser
from jarvis_host.webchat.usage import Spent
from jarvis_host.webchat.workspaces import WorkspaceError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from jarvis.model import StrataModel
    from jarvis.pictures import Picture
    from jarvis_host.webchat.engine import EngineSandbox
    from jarvis_host.webchat.steering import Steering
    from jarvis_host.webchat.store import Message
    from jarvis_host.webchat.turns import Keeper
    from jarvis_host.webchat.web_state import WebTurn

# The reverse engineering tool of the web chat, where it is installed.
REA: Final = Path(sys.prefix).parent / "tools/rea/node_modules/rea-agents"
NO_ENGINE: Final = "There is no usable engine."
# Whether the engine's sandbox gets a systemd scope, which limits its memory.
SCOPED: Final = True


def can_ask(model: StrataModel) -> bool:
    """Whether another program can ask the model. A test's stand-in answers in this process only."""
    return not (model.transport or model.resolve)


def model_server(model: StrataModel) -> dict[str, object]:
    """Return where the model server is, as `jarvis_model::server::Told` reads it."""
    patience = model.config.request_timeout_s
    return {
        "address": model.config.base_url,
        "key": model.api_key,
        "patience_s": patience,
        "connect_s": min(patience, REMOTE_CONNECT_S) if model.remote else patience,
        "is_remote": model.remote,
        "certificates": certifi.where() if model.tls_ca is None else str(model.tls_ca),
    }


def toolbox(agent_browser: Path | None, web: Path) -> dict[str, object]:
    """Return what the sandbox of a request's tools gets of this computer. `web` runs them."""
    browser = find_agent_browser(agent_browser)
    return {
        "host": str(SOURCE),
        "jarvis": str(Path(jarvis.__file__).resolve().parents[1]),
        "contracts": str(contract.FOLDER),
        "python": sys.prefix,
        "browser": str(browser) if browser else None,
        "program": str(web),
        "resolver": str(Path("/etc/resolv.conf").resolve()),
    }


@dataclass(frozen=True, slots=True)
class FrontTurn:
    """One request that the program at `front` answers for `sandbox`."""

    sandbox: EngineSandbox
    front: Keeper

    def reply(  # ruff: ignore[too-many-parameters] - one request and who hears of it
        self,
        profile: Path,
        model: StrataModel,
        history: list[Message],
        words: str,
        *,
        cancelled: Callable[[], bool],
        web_turn: WebTurn,
        stats: dict[str, object],
        pictures: Sequence[Picture] = (),
        **more: Any,  # ruff: ignore[any-type] - who hears what, and what else a request has
    ) -> str:
        """Run one request and return its reply.

        The change of a site that it proposed is made by then, and the reply says so.
        """
        workspace = self.sandbox.setup.workspaces.mount(profile.name)
        asked = self._asked(profile, history, web_turn, more) | {
            "workspace": str(workspace),
            "words": words,
            "pictures": [
                {"name": one.name, "mime": one.mime, "data": base64.b64encode(one.data).decode()}
                for one in pictures
            ],
        }
        ended: dict[str, Any] = {}
        over = threading.Event()
        try:
            for said in self.front.follow(asked, self.server(model)):
                match said["say"]:
                    case "told":
                        self._hear(said["kind"], said["value"], web_turn, stats, more)
                    case "watch":
                        watch = partial(self._watch, workspace, said["call"], over, cancelled)
                        threading.Thread(target=watch, name="jarvis-web-video", daemon=True).start()
                    case _:
                        ended = said
        finally:
            over.set()
        return self._ends(ended, web_turn, stats)

    def compact(  # ruff: ignore[too-many-parameters] - one chat and who hears of it
        self,
        profile: Path,
        model: StrataModel,
        history: list[Message],
        focus: str,
        *,
        web_turn: WebTurn,
        stats: dict[str, object],
        **more: Any,  # ruff: ignore[any-type] - as `reply` has it
    ) -> None:
        """Have the engine sum the chat up, with `focus` kept in mind.

        The new summary is `web_turn.summary` then, or None when there was too little to sum up.
        `stats` has the tokens `before` and `after`. It raises what `reply` raises.
        """
        ended: dict[str, Any] = {}
        workspace = self.sandbox.setup.workspaces.mount(profile.name)
        asked = self._asked(profile, history, web_turn, more)
        asked |= {"workspace": str(workspace), "compact": focus}
        for said in self.front.follow(asked, self.server(model)):
            if said["say"] == "told":
                self._hear(said["kind"], said["value"], web_turn, stats, more)
            else:
                ended = said
        self._ends(ended, web_turn, stats)

    def _asked(
        self, profile: Path, history: list[Message], web_turn: WebTurn, more: dict[str, Any]
    ) -> dict[str, object]:
        """Return what the program is asked, without words."""
        known = logfiles.current()
        return {
            "profile": str(profile),
            "request": web_turn.run_id,
            "logged": known.get("request", ""),
            "account": known.get("account", ""),
            "session": more["session"],
            "words": "",
            "history": [
                {
                    "request": user["content"],
                    "reply": reply["content"],
                    "is_stopped": bool(reply.get("stopped")),
                    "memory": reply.get("memory"),
                }
                for user, reply in zip(history[::2], history[1::2], strict=True)
            ],
            "summary": web_turn.prior_summary,
            "known": web_turn.prior_known,
            "pictures": [],
            "effort": more["effort"],
            "timezone": web_turn.timezone,
            "sees": more.get("vision", False),
            "window": more["window"],
            "resume": more.get("resume"),
            "goes_on": web_turn.recovering,
            "web_state": web_turn.previous,
            "sites": [],  # it has them itself
            "chat_site": web_turn.chat_site,
            "chat_went_on": web_turn.chat_went_on,
            "is_owner": web_turn.web_owner,
            "watches": self.sandbox.setup.videos is not None,
            "todos": web_turn.todos,
        }

    def server(self, model: StrataModel) -> dict[str, object]:
        """Return what this server has for every request. Nothing in it is of one account."""
        sandbox, setup, cfg = self.sandbox, self.sandbox.setup, model.config
        thinking, limits = cfg.thinking_temperature, setup.limits
        return {
            "is_usable": sandbox.usable(),
            "engine": {
                "program": {
                    "engine": str(sandbox.program),
                    "pillow": str(Path(PIL.__file__).parent),
                    "packages": [sys.prefix],
                    "rea": str(REA) if (REA / "scripts/rea.mjs").is_file() else None,
                    "is_scoped": SCOPED,
                }
            },
            "tools": {"toolbox": toolbox(setup.agent_browser, sandbox.web)},
            "modules": str(Path(jarvis_host.__file__).parents[1]),
            "model": model_server(model),
            "served": {
                "name": cfg.model,
                "temperature": cfg.temperature,
                "thinking_temperature": None if thinking == "model" else thinking,
                "logit_bias": dict(model.bias()),
                "efforts": model.efforts.table(),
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
            "filters": str(filterswitch.file().absolute()),
            "folders": [
                str(folder)
                for folder in (
                    Path.home(),
                    paths.xdg_config_home(),
                    paths.xdg_state_home(),
                    paths.xdg_data_home(),
                )
            ],
        }

    def _hear(
        self,
        kind: str,
        value: Any,  # ruff: ignore[any-type] - each kind has its own
        turn: WebTurn,
        stats: dict[str, object],
        more: dict[str, Any],
    ) -> None:
        """Pass an event on to whoever listens for it."""
        match kind:
            case "spent":
                before, now = stats.get("spent"), Spent(*value)
                stats["spent"] = before + now if isinstance(before, Spent) else now
            case "picture":
                if (picture := clean_reply_image(*value)) is not None:
                    turn.images.append(picture)
            case "steered":
                steering: Steering = more["steering"]
                more["steered"](steering.took_all(value))
            case "checkpoint":
                if (keeps := more.get("checkpoint")) is not None:
                    keeps(value)
                self.front.say("took")
            case _:
                if (hears := more.get(kind)) is not None:
                    hears(value)

    def _watch(
        self,
        workspace: Path,
        call: dict[str, Any],
        over: threading.Event,
        cancelled: Callable[[], bool],
    ) -> None:
        """Watch a video for the tools of the request, until that is over."""
        answer: dict[str, Any] = {}
        try:
            if (videos := self.sandbox.setup.videos) is not None:
                answer = videos.answer(
                    {"id": "watch", **call}, workspace, lambda: over.is_set() or cancelled()
                )
                answer.pop("id", None)
        finally:
            if not over.is_set():
                self.front.say("watched", answer=answer)

    def _ends(self, said: dict[str, Any], turn: WebTurn, stats: dict[str, object]) -> str:
        """Return the reply, once what is left of the request is noted.

        Raises:
            ModelCancelledError: the request was stopped, or the program is gone.
            ModelError: there is no engine, or it ended early.
            WorkspaceError: its sandbox could not be made.
        """
        turn.memory, turn.summary = said.get("memory"), said.get("summary")
        turn.known = said.get("known")
        turn.current = said.get("web_state")
        turn.site = said.get("site") or {}
        turn.changed = said["text"] if said.get("is_changed") else ""
        stats.update(said.get("stats") or {})
        match said.get("end"):
            case "reply":
                return said["text"]
            case "stopped" | None:  # None: the program is gone, and the next one goes on
                raise ModelCancelledError
            case "workspace":
                raise WorkspaceError
            case _:
                msg = "The engine stopped before finishing."
                raise ModelError(msg if self.sandbox.usable() else NO_ENGINE)
