"""One request of Jarvis Web, answered by the real Rust engine in its real sandbox.

For tools and tests: the model is the caller's, and so are the settings (`config.load`) and the
workspace (`webconfig.web_files`), which the engine's profile gets. The systemd scope around the
sandbox is left out, as it only limits memory.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, override
from unittest import mock

from jarvis import config
from jarvis.config import FilesConfig, ToolsConfig
from jarvis_host import enginelink
from jarvis_host.webchat import webconfig
from jarvis_host.webchat.engine import EngineSandbox
from jarvis_host.webchat.engine_receipts import Receipts
from jarvis_host.webchat.engine_tools import HostTools
from jarvis_host.webchat.sandbox import Limits, Sandbox, worker_command
from jarvis_host.webchat.web_state import WebTurn

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from jarvis.model import StrataModel
    from jarvis.operations import Result
    from jarvis_host.webchat.store import Message
    from jarvis_host.webchat.webfilter import Asks
    from jarvis_host.webchat.workspaces import Workspaces

SESSION = "20261222-101500-aaaaaa"
_LOAD = config.load


class _Workspace:
    """In place of `Workspaces`: the caller's own folder, not a mounted file."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def mount(self, _profile: str) -> Path:
        """Return the folder."""
        self.root.mkdir(parents=True, exist_ok=True)
        return self.root


def _settings(profile: Path, workspace: FilesConfig) -> None:
    """Write what the caller has set for the owner as the profile's own settings."""
    saved, plain = config.load(), config.Config()
    files = [*saved.files.deny, *workspace.deny]
    lines = [f"[files]\ndeny = {json.dumps(files, ensure_ascii=False)}", "[boundaries.classes]"]
    lines += [
        f"{json.dumps(name)} = {json.dumps(value)}"
        for name, value in saved.boundaries.classes.items()
        if value != plain.boundaries.classes.get(name)
    ]
    folder = profile / "config" / "jarvis"
    folder.mkdir(exist_ok=True)
    (folder / "config.toml").write_text("\n".join(lines) + "\n")


def unscoped(profile: Path, workspace: Path, **more: object) -> list[str]:
    """Return the command of the sandbox, without the scope around it."""
    command = cast("Callable[..., list[str]]", worker_command)(profile, workspace, **more)
    return command[command.index("--") + 1 :]


@dataclass(frozen=True, slots=True)
class _Fewer(EngineSandbox):
    """An engine that is not told of some tools."""

    shut: frozenset[str] = frozenset()

    @override
    def described(self, tools: HostTools, profile: Path) -> dict[str, Any]:
        """Return what `EngineSandbox` does, without those tools."""
        said = super(_Fewer, self).described(tools, profile)
        offered = [t for t in said["tools"] if t["schema"]["function"]["name"] not in self.shut]
        without = said["without"] | dict.fromkeys(self.shut, True)
        return {**said, "tools": offered, "without": without}


def _nothing(_name: str, _args: dict[str, Any]) -> Result | None:
    return None


@dataclass(slots=True)
class _Stood(HostTools):
    """The tools beside the engine, some of which a stand-in answers for. None of those run."""

    stands: Callable[[str, dict[str, Any]], Result | None] = _nothing

    @override
    def begin(self) -> None:
        """Answer those calls, and run the others that are ready."""
        together, self._together = self._together, []
        for call in together:
            name = str(call["name"])
            if (result := self.stands(name, call["args"])) is None:
                self._together.append(call)
                continue
            told = enginelink.told(result, None, ())
            told["acted"] = result.ok and name in self.acting
            self._over(str(call["id"]), told)
        super(_Stood, self).begin()

    @override
    def finish(self, reply: str, *, complete: bool, site: bool) -> None:
        """Leave the reply as it is: the tools know nothing of what was only answered for."""
        self._finished.put({"reply": reply, "notes": [], "checked": False})


def _noting(ended: Callable[[str, dict[str, Any], str], None]) -> Callable[..., None]:
    """Return what tells `ended` of each call that is over: its name, arguments and outcome."""
    real = Receipts.ended

    def noted(
        receipts: Receipts, name: str, args: dict[str, Any], code: str, exit_code: object
    ) -> None:
        real(receipts, name, args, code, exit_code)
        ended(name, args, code)

    return noted


def web_turn(  # ruff: ignore[too-many-parameters] - what a request of the web has
    model: StrataModel,
    history: list[Message],
    words: str,
    *,
    program: Path,
    profile: Path,
    kept: Path | None = None,
    turn: WebTurn | None = None,
    limits: Limits | None = None,
    search_url: str = "",
    browser: Path | None = None,
    filters: Asks | None = None,
    shut: Sequence[str] = (),
    stands: Callable[[str, dict[str, Any]], Result | None] | None = None,
    ended: Callable[[str, dict[str, Any], str], None] = lambda _name, _args, _outcome: None,
    **more: Any,  # ruff: ignore[any-type] - whatever `reply` takes
) -> str:
    """Return the reply of the engine at `program`. `more` goes to `EngineSandbox.reply`.

    `shut` are tools nobody is offered. `kept` is a state folder of Jarvis's, with its memory and
    its notes: the profile starts with a copy, and what the request changed is copied back.
    `stands` answers for the tools beside the engine, or returns None for one that is to run. The
    engine runs its own (`HERE` in `engine_turn`) in its sandbox, which reaches only the workspace.
    `ended` hears of each call that is over: its name, its arguments and how it ended. It does not
    hear of the engine's `OWN_TOOLS`.
    """
    workspace = webconfig.web_files(FilesConfig())
    root = Path(workspace.workspace)
    if root == Path("/workspace"):  # the caller sets none of its own
        root = profile.with_name(f"{profile.name}-workspace")
    for part in ("home", "config", "state", "data"):
        (profile / part).mkdir(parents=True, exist_ok=True)
    _settings(profile, workspace)
    state = profile / "state" / "jarvis"
    before = set[Path]()
    if kept is not None and kept.is_dir():
        shutil.copytree(kept, state, dirs_exist_ok=True)
        before = {path.relative_to(state) for path in state.rglob("*") if path.is_file()}
    python = Sandbox(
        cast("Workspaces", _Workspace(root)),
        limits=limits or Limits({}, {}),
        agent_browser=browser,
        search_url=search_url,
    )
    without = ToolsConfig.without_program()
    tools = HostTools if stands is None else partial(_Stood, stands=stands)
    box = _Fewer(python, program, tools=without, filters=filters, shut=frozenset(shut))
    with (
        mock.patch("jarvis_host.webchat.engine_sandbox.SCOPE", ()),
        mock.patch("jarvis_host.webchat.engine.worker_command", unscoped),
        mock.patch("jarvis_host.webchat.engine.HostTools", tools),
        mock.patch.object(Receipts, "ended", _noting(ended)),
        mock.patch.object(config, "load", _LOAD),  # the profile has those settings now
    ):
        reply = box.reply(
            profile,
            model,
            history,
            words,
            cancelled=more.pop("cancelled", lambda: False),
            draft=more.pop("draft", lambda _text: None),
            session=more.pop("session", SESSION),
            web_turn=turn or WebTurn(run_id="ab" * 16, web_owner=True),
            **more,
        )
    if kept is not None and state.is_dir():
        shutil.copytree(state, kept, dirs_exist_ok=True)
        for gone in before:
            if not (state / gone).exists():
                (kept / gone).unlink(missing_ok=True)
    return reply
