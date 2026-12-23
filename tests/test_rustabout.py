"""What the program is sent of Jarvis, and what comes of its answers."""

import json
from typing import Any

import pytest

from jarvis import __version__
from jarvis.agent import Limits
from jarvis.config import Config, PersonaConfig, ToolsConfig
from jarvis.operations import OperationError
from jarvis.policy import Origin
from jarvis_host import toolprogram
from jarvis_host.about import AboutOps, about_ops
from jarvis_host.app import files_boundary

LIMITS = Limits(tool_text_chars=3000, context_tokens=4321)


class Said:
    """A program that answers each call with `said`, or hangs when that is an error."""

    def __init__(self, said: dict[str, Any] | TimeoutError | None) -> None:
        super().__init__()
        self.said = said
        self.asked: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def call(
        self, name: str, args: dict[str, Any], *, setting: dict[str, Any], **_how: object
    ) -> dict[str, Any] | None:
        """Note the call and answer it, or hang."""
        self.asked.append((name, args, setting))
        if isinstance(self.said, TimeoutError):
            raise self.said
        return self.said


def _ops(
    program: Said,
    monkeypatch: pytest.MonkeyPatch,
    config: Config | None = None,
    *,
    web: bool = False,
    reported_model: str | None = None,
) -> AboutOps:
    config = config or Config()
    monkeypatch.setattr(toolprogram, "shared", lambda _path: program)
    return about_ops(
        ToolsConfig(),
        lambda: config,
        "chat",
        LIMITS,
        files_boundary(config),
        web=web,
        reported_model=reported_model,
    )


def test_what_the_program_says_is_passed_on(monkeypatch: pytest.MonkeyPatch) -> None:
    ops = _ops(Said({"done": "From the program."}), monkeypatch)

    about, read = ops.about({}), ops.read({"file": "config"})

    assert (about.text, about.origin) == ("From the program.", Origin.TOOL_STATUS)
    assert (read.text, read.origin) == ("From the program.", Origin.FILE)


def test_a_refusal_is_the_programs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said = {"failed": {"kind": "operation", "text": "it is kept private"}}

    with pytest.raises(OperationError, match="it is kept private"):
        _ops(Said(said), monkeypatch).read({"file": "config"})


def test_a_refusal_with_words_of_the_file_is_marked_as_such(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said = {"failed": {"kind": "operation", "text": "it has: x", "is_data": True}}

    with pytest.raises(OperationError, match="it has: x") as refused:
        _ops(Said(said), monkeypatch).read({"file": "config", "section": "y"})

    assert refused.value.origin is Origin.FILE


def test_for_the_web_the_program_is_asked_for_no_file(monkeypatch: pytest.MonkeyPatch) -> None:
    program = Said({"done": "[audio]"})

    with pytest.raises(OperationError, match="config is not set up"):
        _ops(program, monkeypatch, web=True).read({"file": "config"})

    assert program.asked == []


@pytest.mark.parametrize("said", [None, {}, {"done": 5}, {"other": "x"}, TimeoutError()])
@pytest.mark.parametrize("web", [False, True])
def test_without_an_answer_the_model_is_told_to_go_on(
    monkeypatch: pytest.MonkeyPatch, said: dict[str, Any] | TimeoutError | None, *, web: bool
) -> None:
    asked = _ops(Said(said), monkeypatch, web=web)

    with pytest.raises(OperationError, match="could not be read just now"):
        asked.about({})
    with pytest.raises(OperationError, match="not set up" if web else "could not be read just now"):
        asked.read({"file": "config"})


def test_for_the_web_the_program_is_sent_what_diagnostics_shows_and_no_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    program = Said({"done": "x"})
    config = Config(persona=PersonaConfig(name="Ada"))

    _ops(program, monkeypatch, config, web=True, reported_model="some-model").about({})

    sent = {"web": {"name": "Ada", "version": __version__, "context": 4321}}
    assert program.asked == [("about_jarvis", {}, sent)]


def test_the_program_is_sent_only_the_sections_it_tells_of(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    program = Said({"done": "x"})
    ops = _ops(program, monkeypatch)
    ops.about({})
    ops.read({"file": "config"})

    (_, _, about), (_, _, read) = program.asked
    told = {"persona", "audio", "strata", "model", "boundaries", "shell", "files", "acp", "privacy"}
    assert about["here"]["settings"].keys() == told | {"data_dir"}
    assert about["here"]["files"] == read
    assert "settings" not in read
    json.dumps(program.asked)
