"""The switch of modes and of profiles by `jarvis-tools`, with a stand-in for the program."""

from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, override

import pytest

from jarvis import profiles
from jarvis.audit import AuditLog
from jarvis.config import Config, ToolsConfig
from jarvis.operations import OperationError, OperationRefusedError
from jarvis_host import modes, rustswitching, toolprogram
from jarvis_host.services import said
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from jarvis_host.modes import Switcher


class Program(ToolProgram):
    """Tells the test's lines, and then gives its answer."""

    def __init__(self, *lines: dict[str, Any]) -> None:
        super().__init__(Path("/nonexistent"))
        self.lines = lines
        self.says: Any = None
        self.heard: list[object] = []
        self.told: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    @override
    def call(self, name: str, args: dict[str, Any], **given: Any) -> dict[str, Any] | None:
        self.told.append((name, args, given))
        self.heard += [given["back"](line) for line in self.lines]
        if isinstance(self.says, Exception):
            raise self.says
        return self.says


@pytest.fixture(name="program")
def _program(monkeypatch: pytest.MonkeyPatch) -> Program:
    program = Program()
    monkeypatch.setattr(toolprogram, "shared", lambda _path: program)
    return program


def _switcher(tmp_path: Path, config: Config | None = None, *, busy: bool = False) -> Switcher:
    audit, none = AuditLog(tmp_path / "audit.jsonl"), cast("Any", None)
    return rustswitching.switcher_for(config or Config(), none, none, audit, busy=lambda: busy)


def test_the_models_switch_is_the_programs(tmp_path: Path, program: Program) -> None:
    program.lines = (
        {"type": "asks", "what": "busy"},
        {"type": "asks", "what": "hold"},
        {"type": "asks", "what": "audit", "event": "mode_switched", "about": {"to": "coding"}},
        {"type": "started", "text": "Loading."},
        {"type": "asks", "what": "of a later version"},
    )
    program.says = {"done": {"error": ""}}
    shown, held = list[str](), list[int]()
    switcher = _switcher(tmp_path, busy=True)
    done = switcher.switch("coding", "model", shown.append, rehold=lambda: held.append(1))
    assert (done.changed, done.error) == (True, "")
    assert program.heard == [{"go": True}, {"go": True}, None, None, None]
    assert (shown, held) == (["Loading."], [1])
    assert "mode_switched" in (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    ((name, args, given),) = program.told
    assert (name, args) == ("switch_model", {"mode": "coding"})
    assert given["setting"]["values"].keys() == {"strata", "coding", "model"}


def test_a_switch_that_failed_says_why(tmp_path: Path, program: Program) -> None:
    program.says = {"done": {"error": "There is no room."}}
    done = _switcher(tmp_path).switch("coding", "model")
    assert (done.changed, done.error) == (False, "There is no room.")


@pytest.mark.parametrize("says", [{}, TimeoutError()])
def test_a_switch_that_was_cut_off_is_mended_and_told(
    tmp_path: Path, program: Program, monkeypatch: pytest.MonkeyPatch, says: object
) -> None:
    mended: list[int] = []
    monkeypatch.setattr(modes.Switcher, "mend", lambda _self: mended.append(1))
    program.says = says
    mode = modes.read_state().mode
    done = _switcher(tmp_path).switch("coding", "model")
    assert (done.mode, done.error) == (mode, said("switch_cut_off", mode=mode))
    assert not _switcher(tmp_path).switch(mode, "model").error
    assert mended == [1, 1]


def test_any_other_switch_is_not_the_programs(
    tmp_path: Path, program: Program, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[object] = []

    def switch(_self: Switcher, _to: str, by: str, *_: object, **_more: object) -> None:
        asked.append(by)

    monkeypatch.setattr(modes.Switcher, "switch", switch)
    _switcher(tmp_path).switch("normal", "idle")
    assert program.told == []
    _switcher(tmp_path).switch("normal", "model")  # which the program does not take
    assert asked == ["idle", "model"]
    alone = _switcher(tmp_path, Config(tools=ToolsConfig(switching="python")))
    assert type(alone) is modes.Switcher


def test_the_profile_is_switched_by_the_program(program: Program) -> None:
    program.says = {"done": {"text": "Now sandbox.", "spoken": "Done."}}
    done = rustswitching.switch_profile(ToolsConfig(), "sandbox")
    assert done is not None
    assert (done.text, done.spoken) == ("Now sandbox.", "Done.")
    assert program.told[0][:2] == ("switch_profile", {"profile": "sandbox"})
    program.says = None
    assert rustswitching.switch_profile(ToolsConfig(), "sandbox") is None
    assert rustswitching.switch_profile(None, "sandbox") is None
    assert rustswitching.switch_profile(ToolsConfig(switching="python"), "sandbox") is None


@pytest.mark.parametrize(
    ("kind", "error"), [("refused", OperationRefusedError), ("failed", OperationError)]
)
def test_a_profile_that_is_not_switched_says_why(
    program: Program, kind: str, error: type[OperationError]
) -> None:
    program.says = {"failed": {"kind": kind, "text": "Ask the owner."}}
    with pytest.raises(error, match="Ask the owner") as why:
        rustswitching.switch_profile(ToolsConfig(), "sandbox")
    assert type(why.value) is error


def test_a_switch_of_the_profile_that_was_cut_off_goes_by_what_is_chosen_now(
    program: Program, monkeypatch: pytest.MonkeyPatch
) -> None:
    for before, after, words in (
        ("live", "sandbox", "profile_switched"),
        ("sandbox", "sandbox", "profile_same"),
        ("live", "live", ""),
    ):
        chosen = iter([before, after])
        monkeypatch.setattr(profiles, "chosen", lambda chosen=chosen: next(chosen))
        program.says = TimeoutError()
        if words:
            done = rustswitching.switch_profile(ToolsConfig(), "sandbox")
            assert done is not None
            assert done.text == said(words, to="sandbox")
        else:
            with pytest.raises(OperationError):
                rustswitching.switch_profile(ToolsConfig(), "sandbox")
