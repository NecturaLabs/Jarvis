"""Whole requests of the voice and `-p`, with the tools in Rust, as by default, and in Python.

`JARVIS_TOOLS_PROGRAM=<host-rs target>/release/jarvis-tools uv run pytest
tests/test_tools_default.py`.
A model that plays a list of calls asks each front end for each tool. What the model was offered,
what it read of each result and what the audit log keeps must be the same whichever side ran it. Two
answers differ on purpose, which `_MEANT` names.
"""

import json
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, cast, override

import pytest
from webchat_engine import PROGRAM as ENGINE
from webchat_engine import ListModel, called, require_engine, said, with_model

from jarvis import paths
from jarvis.agent import Hooks
from jarvis.config import AgentConfig, Config, ToolsConfig
from jarvis_host import toolprogram
from jarvis_host.app import build
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

PROGRAM: Final = Path(os.environ.get("JARVIS_TOOLS_PROGRAM", "/nonexistent"))
GROUPS: Final = (*("desktop", "processes"),)
# What has no switch any more, and is the program's work in both.
ALWAYS: Final = {
    *("media_download", "watch_video"),
    *("pc_shell", "bind_project", "run_command", "start_command", "stop_command", "stop_commands"),
    *("list_dir", "read_file", "search_files", "bind_file", "write_file"),
    *("calculate", "about_jarvis", "read_jarvis_file"),
    *("artifact_made", "artifact_create", "artifact_list", "artifact_delete"),
    *(
        "schedule_add",
        "schedule_add_summary",
        "schedule_list",
        "schedule_cancel",
        "schedule_cancel_summary",
    ),
    *("memory_save", "memory_search", "memory_forget", "memory_recall", "remember"),
    *("set_persona", "set_owner_details", "search_transcripts"),
    *("list_guides", "guides_prompt", "read_skill", "os_skill"),
}
# Of each switched group: calls that change nothing outside the test's own home.
CALLS: Final[list[tuple[str, dict[str, Any]]]] = [
    ("calculate", {"expression": "1234 * 3"}),
    ("calculate", {"expression": "1234 / 0"}),
    ("write_file", {"path": "list.txt", "content": "milk\nbread\n", "mode": "create"}),
    ("write_file", {"path": "list.txt", "content": "x", "mode": "create"}),
    ("read_file", {"path": "list.txt"}),
    ("read_file", {"path": "~/.ssh/id_ed25519"}),
    ("search_files", {"path": "~", "pattern": "milk"}),
    ("list_dir", {"path": "~/Documents"}),
    ("list_dir", {"path": "~/nowhere"}),
    ("memory_save", {"text": "The bike is red.", "topics": ["cycling"]}),
    ("memory_search", {"query": "bike"}),
    ("memory_forget", {"id": 1}),
    ("remember", {"note": "Answer in short sentences."}),
    ("set_persona", {"style": "Talk like a sailor."}),
    ("set_owner_details", {"about": "Grows tomatoes."}),
    ("search_transcripts", {"query": "sailing boats"}),
    ("schedule_add", {"text": "water the plants", "at": "07:30"}),
    ("schedule_list", {}),
    ("schedule_cancel", {"id": "1"}),
    ("schedule_cancel", {"id": "9"}),
    (
        "artifact_create",
        {"title": "Beds", "category": "notes", "kind": "markdown", "content": "Two."},
    ),
    ("artifact_list", {}),
    ("artifact_delete", {"path": "artifacts/notes/beds.md"}),
    ("read_skill", {"name": "files"}),
    ("read_skill", {"name": "pc"}),
    ("read_jarvis_file", {"file": "config"}),
    ("about_jarvis", {}),
    ("find_processes", {"name": "no-such-program"}),
    ("stop_process", {"pid": 4194303, "force": True}),
    ("open_app", {"app": "no such program"}),
    ("pc_windows", {}),
    ("pc_window_close", {"window": 3}),
]
# What is meant to differ: `pc_stats` reads the health of the drives in Rust only.
_MEANT: Final = {
    "temperatures, disks, disk health and uptime": "temperatures, disks and uptime",
    ', "disk_health"': "",
}
_FRONTS: Final = ("jarvis", "ask")


class _Player(ListModel):
    """A `ListModel` that Python's own agent can ask too."""

    @override
    def chat(
        self, messages: list[dict[str, Any]], tools: list[Any], **more: object
    ) -> dict[str, Any]:
        return super().chat(messages, tools, **{"cancelled": bool, **more})


@pytest.fixture(autouse=True)  # ruff: ignore[pytest-fixture-autouse] - each test asks the program
def _program() -> Iterator[None]:
    if why := toolprogram.problem(PROGRAM):
        if "JARVIS_TOOLS_PROGRAM" in os.environ:
            pytest.fail(why)
        pytest.skip(why)
    yield
    _close()


def _close() -> None:
    for use in ("", "commands", "schedule", "media"):
        toolprogram.shared(PROGRAM, use).close() if use else toolprogram.shared(PROGRAM).close()


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Note each call that the program answered."""
    names: list[str] = []
    ask = ToolProgram.call

    def call(self: ToolProgram, name: str, args: dict[str, Any], **more: Any) -> object:  # ruff: ignore[any-type] - as `ToolProgram.call`
        answer = ask(self, name, args, **more)
        if answer:
            names.append(name)
        return answer

    monkeypatch.setattr(ToolProgram, "call", call)
    return names


def _told(
    front: str, side: str, engine: str, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """Ask a front end for each of `CALLS` in a new home, and return all that came of it."""
    home = folder / side[:4]  # names of one length, as a text is cut by its length
    for made in ("Documents", ".ssh"):
        (home / made).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    for name, place in {"CONFIG": ".config", "STATE": ".state", "DATA": ".data"}.items():
        monkeypatch.setenv(f"XDG_{name}_HOME", str(home / place))

    def plain(text: str) -> str:
        return _plain(text.replace(str(home), "<home>"))

    paths.select_app(paths.HOST_APP)
    chosen = dict.fromkeys(GROUPS, side)
    config = Config(
        agent=AgentConfig(engine=cast("Any", engine), engine_program=str(ENGINE)),
        tools=ToolsConfig.model_validate({**chosen, "web": "python", "program": str(PROGRAM)}),
    )
    paths.config_dir().mkdir(parents=True, exist_ok=True)
    model = _Player([said("Hello.")])
    jarvis = build(config, via=front, session="s", model_client=with_model(monkeypatch, model))
    jarvis.agent.handle("Hello.", Hooks())
    offered = {tool["function"]["name"] for tool in model.given[0]["tools"]}
    results: list[str] = []
    for name, args in CALLS:
        if name not in offered:
            continue
        call = called(name)
        call["tool_calls"][0]["function"]["arguments"] = json.dumps(args)
        model.answers = [call, *[said("Done.")] * 4]
        begun = len(model.asked)
        words = f"Please do this: {json.dumps(args)}. Stop it, forget it, cancel it, yes."
        reply = jarvis.agent.handle(words, Hooks())
        read = (
            [m for m in model.asked[-1] if m.get("role") == "tool"] if model.asked[begun:] else []
        )
        shown = plain(json.dumps([message["content"] for message in read[-1:]]))
        results.append(f"{name}: {shown} -> {reply}")
    first = model.asked[0][0]["content"]
    return {
        "offered": plain(json.dumps(model.given[0]["tools"], sort_keys=True)),
        "prompt": plain(json.dumps(first)),
        "results": results,
        "names": offered,
        "audit": _audited(paths.audit_file(), plain),
    }


def _audited(file: Path, plain: Callable[[str], str]) -> list[str]:
    """Return what the audit log keeps, without what changes from one moment to the next."""
    events = [json.loads(line) for line in file.read_text("utf-8").splitlines()]
    for event in events:
        for name in ("ts", "request_id", "seconds"):
            event.pop(name, None)
    # A digest is of a text that names the home, or of a memory with its time.
    return [re.sub(r"[0-9a-f]{64}", "<digest>", plain(json.dumps(event))) for event in events]


def _plain(text: str) -> str:
    """Return a text without what changes from one moment to the next."""
    text = re.sub(r"\d{8}-\d{6}-[0-9a-f]{6}", "<session>", text)
    for one, other in _MEANT.items():
        text = text.replace(one, other).replace(one.replace('"', '\\"'), other)
    return text


@pytest.mark.parametrize("engine", ["python", "rust"])
@pytest.mark.parametrize("front", _FRONTS)
def test_a_request_is_answered_alike_by_both_sides(
    front: str, engine: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, asked: list[str]
) -> None:
    if engine == "rust":
        require_engine()
    python = _told(front, "python", engine, tmp_path, monkeypatch)
    assert {*asked} <= ALWAYS  # Python did all the rest
    _close()  # the next one lives in the other home
    rust = _told(front, "rust", engine, tmp_path, monkeypatch)

    assert rust["names"] == python["names"]
    assert rust["offered"] == python["offered"]
    assert rust["prompt"] == python["prompt"]
    for kept in ("results", "audit"):
        for ours, theirs in zip(rust[kept], python[kept], strict=True):
            assert ours == theirs
    assert len(rust["audit"]) > len(rust["results"])
    # And it was the program that answered: a call of each group.
    assert {
        *("write_file", "pc_windows", "memory_save", "remember", "set_persona", "calculate"),
        *("find_processes", "artifact_create", "schedule_add", "about_jarvis"),
        *("search_transcripts", "set_owner_details", "read_skill", "read_jarvis_file"),
    } <= {*asked, *({"artifact_create"} if "artifact_create" not in rust["names"] else set())}
