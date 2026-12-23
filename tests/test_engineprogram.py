"""The one engine a program keeps: started once, waiting for free, started again after a crash."""

import json
import queue
import sys
from typing import TYPE_CHECKING, Any

import pytest

from jarvis.config import ModelConfig
from jarvis.model import Delta, StrataModel
from jarvis_host import engineprogram
from jarvis_host.enginelink import NAME, PROTOCOL, ask_model, delta
from jarvis_host.engineprogram import CRASHES, EngineLostError, EngineProgram, Line

if TYPE_CHECKING:
    from pathlib import Path

# Stands for the engine: says what it is told, and ends when it is told to.
STAND_IN = f"""#!{sys.executable}
import json, os, sys
if sys.argv[1:] == ["--version"]:
    print("{NAME} 0.1.0 protocol {PROTOCOL}")
    sys.exit()
for line in sys.stdin:
    said = json.loads(line)
    if said["type"] == "hello":
        said = {{"type": "hello", "version": VERSION, "engine": "0.1.0"}}
    if said["type"] == "crash":
        os._exit(7)
    if said["type"] == "environment":
        said["found"] = sorted(set(os.environ) - {{"LC_CTYPE"}})
        said["folder"] = os.getcwd()
    if said["type"] == "deep":
        print("[" * 200_000, flush=True)
        continue
    print("nonsense" if said["type"] == "nonsense" else json.dumps(said), flush=True)
"""


def _program(folder: Path, *, version: int = PROTOCOL) -> EngineProgram:
    path = folder / NAME
    path.write_text(STAND_IN.replace("VERSION", str(version)), encoding="utf-8")
    path.chmod(0o755)
    return EngineProgram(path)


def _next(line: Line) -> dict[str, Any] | None:
    return line.said.get(timeout=10)


def test_it_is_started_once_and_kept(tmp_path: Path) -> None:
    program = _program(tmp_path)
    assert program.pid == 0  # nothing runs before it is asked for

    line = program.line()
    line.send({"type": "one", "text": "é"})
    assert _next(line) == {"type": "one", "text": "é"}

    assert program.line() is line
    assert program.pid == line.process.pid
    program.close()
    assert line.process.poll() is not None
    assert program.pid == 0


def test_it_gets_no_environment_and_no_folder_of_ours(tmp_path: Path) -> None:
    program = _program(tmp_path)
    line = program.line()

    line.send({"type": "environment"})

    assert _next(line) == {"type": "environment", "found": [], "folder": "/"}
    program.close()


def test_after_a_crash_the_request_is_told_and_the_next_gets_a_new_one(tmp_path: Path) -> None:
    program = _program(tmp_path)
    lost = program.line()

    lost.send({"type": "crash"})

    assert _next(lost) is None  # whoever waits for an answer learns that none will come
    fresh = program.line()
    assert fresh is not lost
    fresh.send({"type": "one"})
    assert _next(fresh) == {"type": "one"}
    program.close()


def test_what_cannot_be_read_ends_it(tmp_path: Path) -> None:
    program = _program(tmp_path)
    line = program.line()

    line.send({"type": "nonsense"})

    assert _next(line) is None
    assert program.line() is not line
    program.close()


def test_one_that_keeps_crashing_is_left_alone_for_a_while(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = _program(tmp_path)
    for _ in range(CRASHES):
        line = program.line()
        line.send({"type": "crash"})
        assert _next(line) is None

    with pytest.raises(EngineLostError):
        program.line()
    monkeypatch.setattr(engineprogram, "CRASH_WINDOW_S", 0.0)
    assert program.line().process.poll() is None  # and later it is tried again
    program.close()


def test_one_that_never_gets_ready_is_not_started_without_end(tmp_path: Path) -> None:
    path = tmp_path / NAME
    started = tmp_path / "started"
    path.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = --version ]; then echo {NAME} 0.1.0 protocol {PROTOCOL}; exit; fi\n'
        f'echo once >> "{started}"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)
    program = EngineProgram(path)

    for _ in range(CRASHES + 2):
        with pytest.raises(EngineLostError):
            program.line()

    assert len(started.read_text(encoding="utf-8").splitlines()) == CRASHES


def test_the_next_request_never_gets_a_line_that_was_cut(tmp_path: Path) -> None:
    program = _program(tmp_path)
    line = program.line()

    line.cut()  # its end may not be seen yet
    fresh = program.line()

    assert fresh is not line
    fresh.send({"type": "one"})
    assert _next(fresh) == {"type": "one"}
    program.close()


def test_half_a_character_does_not_stop_a_request(tmp_path: Path) -> None:
    program = _program(tmp_path)
    line = program.line()

    line.send({"type": "one", "text": "caf\udce9.txt"})

    assert _next(line) == {"type": "one", "text": "caf\ufffd.txt"}
    program.close()


def test_a_line_too_deep_to_read_ends_it(tmp_path: Path) -> None:
    program = _program(tmp_path)
    line = program.line()

    line.send({"type": "deep"})

    assert _next(line) is None
    program.close()


def test_closing_it_is_no_crash(tmp_path: Path) -> None:
    program = _program(tmp_path)
    for _ in range(CRASHES + 1):
        line = program.line()
        program.close()
        assert _next(line) is None
        with pytest.raises(EngineLostError):
            line.send({"type": "one"})


def test_without_a_program_or_with_another_version_there_is_none(tmp_path: Path) -> None:
    with pytest.raises(EngineLostError):
        EngineProgram(tmp_path / "nothing").line()
    with pytest.raises(EngineLostError):
        _program(tmp_path, version=PROTOCOL + 1).line()


def test_an_engine_that_does_not_read_is_cut_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(engineprogram, "SEND_S", 0.2)
    path = tmp_path / NAME
    path.write_text(
        STAND_IN.replace("VERSION", str(PROTOCOL)).replace(
            "for line in sys.stdin:\n",
            "for line in sys.stdin:\n    import time; time.sleep('one' in line and 60 or 0)\n",
        ),
        encoding="utf-8",
    )
    path.chmod(0o755)
    program = EngineProgram(path)
    line = program.line()

    line.send({"type": "one"})
    with pytest.raises(EngineLostError):
        line.send({"type": "two", "text": "x" * 20_000_000})

    line.process.kill()
    program.close()


@pytest.mark.parametrize(
    ("piece", "sent"),
    [
        (Delta(text="Hi"), {"content": "Hi"}),
        (Delta(thinking=True, thought=3), {"reasoning_content": "   "}),
        (
            Delta(call=1, name="weather", arguments="{"),
            {"tool_calls": [{"index": 1, "function": {"arguments": "{", "name": "weather"}}]},
        ),
        (
            Delta(call=1, arguments="}"),
            {"tool_calls": [{"index": 1, "function": {"arguments": "}"}}]},
        ),
    ],
)
def test_a_piece_of_an_answer_is_told_as_the_server_sends_it(
    piece: Delta, sent: dict[str, object]
) -> None:
    assert delta(piece) == sent


def test_a_model_that_must_load_first_is_given_the_time(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()

    def chat(_model: StrataModel, _messages: object, _tools: object, **more: object) -> object:
        asked.put(more)
        return {"content": "Hi"}

    monkeypatch.setattr(StrataModel, "chat", chat)
    model = StrataModel(ModelConfig(), "key")
    body = json.loads('{"messages": [], "max_tokens": 5}')

    ask_model(model, body, seconds=3.0, cancelled=lambda: False, load_s=60.0)
    ask_model(model, body, seconds=3.0, cancelled=lambda: False)

    assert asked.get()["load_s"] == pytest.approx(60.0)
    assert "load_s" not in asked.get()
