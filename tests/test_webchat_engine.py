"""Jarvis Web's requests on the Rust engine: the real program in its real sandbox."""

import json
import time
from typing import TYPE_CHECKING, Any

import pytest
from webchat_engine import ListModel, called, engine_sandbox, said, with_model

from jarvis.model import ModelCancelledError
from jarvis_host.webchat.turn_memory import stopped_turn
from jarvis_host.webchat.web_state import WebTurn
from jarvis_host.webchat.wire import ENGINE_CHECKPOINT, clean_checkpoint

if TYPE_CHECKING:
    from pathlib import Path


def test_a_request_reads_writes_and_runs_in_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = engine_sandbox(tmp_path, monkeypatch)
    profile = tmp_path / "profiles" / "p1"
    profile.mkdir(parents=True)
    workspace = sandbox.workspaces.mount("p1")
    (workspace / "a.txt").write_text("seven\n")
    model = ListModel(
        [
            called("read_file", path="a.txt"),
            called("run_command", command="cat a.txt > b.txt; echo done"),
            said("Copied it."),
        ]
    )
    steps: list[dict[str, Any]] = []
    checkpoints: list[dict[str, object]] = []
    stats: dict[str, object] = {}
    turn = WebTurn(run_id="ab" * 16)
    reply = sandbox.reply(
        profile,
        with_model(monkeypatch, model),
        [],
        "Copy a.txt to b.txt with a command.",
        cancelled=lambda: False,
        draft=lambda _text: None,
        session="s1",
        stats=stats,
        web_turn=turn,
        step=steps.append,
        checkpoint=checkpoints.append,
    )
    assert reply == "Copied it."
    assert (workspace / "b.txt").read_text() == "seven\n"
    done = [step for step in steps if step["kind"] == "tool_done"]
    assert [step["outcome"] for step in done] == ["done", "done"]
    outputs = [step["output"] for step in steps if step.get("output")]
    assert outputs == ["seven\n", "exit 0\ndone"]
    assert [step["call"] for step in steps if step["kind"] == "tool"] == [
        "a.txt",
        "cat a.txt > b.txt; echo done",
    ]
    assert stats["outcomes"] == {"ok": 2}
    assert turn.memory is not None
    assert turn.memory["request"] == "Copy a.txt to b.txt with a command."
    assert checkpoints[0]["state"] is None
    assert checkpoints[-1]["version"] == ENGINE_CHECKPOINT


def test_a_stop_ends_the_command_and_keeps_what_was_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, profile = engine_sandbox(tmp_path, monkeypatch), tmp_path / "profiles" / "p1"
    profile.mkdir(parents=True)
    workspace = sandbox.workspaces.mount("p1")
    model = ListModel([called("run_command", command="touch began; sleep 60; touch ended")])
    turn = WebTurn(run_id="ab" * 16)
    began = time.monotonic()
    with pytest.raises(ModelCancelledError):
        sandbox.reply(
            profile,
            with_model(monkeypatch, model),
            [],
            "Run the long command.",
            cancelled=(workspace / "began").exists,
            draft=lambda _text: None,
            session="s1",
            web_turn=turn,
        )
    assert time.monotonic() - began < 30
    assert not (workspace / "ended").exists()
    kept = stopped_turn(turn, "Run the long command.", "")
    assert kept is not None
    assert kept["unfinished"] == "stopped"
    assert "run_command" in kept["actions"]


def test_a_cut_request_goes_on_from_its_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, profile = engine_sandbox(tmp_path, monkeypatch), tmp_path / "profiles" / "p1"
    profile.mkdir(parents=True)
    workspace = sandbox.workspaces.mount("p1")
    saved: list[dict[str, object]] = []

    class RestartError(Exception):
        pass

    def restart(_messages: object) -> dict[str, Any]:
        raise RestartError

    first = ListModel([called("run_command", command="echo once >> log"), restart])
    words = "Add a line to the log."
    more: dict[str, Any] = {"cancelled": lambda: False, "draft": lambda _text: None}
    sandbox.reply(
        profile,
        with_model(monkeypatch, first),
        [],
        words,
        session="s1",
        web_turn=WebTurn(run_id="ab" * 16),
        checkpoint=lambda snapshot: saved.append(json.loads(json.dumps(snapshot))),
        **more,
    )
    kept = clean_checkpoint(saved[-1])
    assert kept is not None
    second = ListModel([said("It is added.")])
    reply = sandbox.reply(
        profile,
        with_model(monkeypatch, second),
        [],
        words,
        session="s1",
        web_turn=WebTurn(run_id="ab" * 16, recovering=True),
        resume=kept,
        **more,
    )
    assert reply == "It is added."
    assert (workspace / "log").read_text() == "once\n"
    assert any(message["role"] == "tool" for message in second.asked[0])
