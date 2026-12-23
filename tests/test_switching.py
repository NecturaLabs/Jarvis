"""The switch of modes and of profiles by `jarvis-tools`, with a stand-in for the program."""

import itertools
from pathlib import Path
from typing import Any, override

import pytest

from jarvis import profiles
from jarvis.audit import AuditLog
from jarvis.config import CodingConfig, Config, StrataConfig, ToolsConfig
from jarvis.operations import OperationError, OperationRefusedError
from jarvis.secretfile import write_private_json
from jarvis_host import modes, switching, toolprogram
from jarvis_host.services import said
from jarvis_host.switching import Switched, Switcher
from jarvis_host.toolprogram import ToolProgram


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
    audit = AuditLog(tmp_path / "audit.jsonl")
    return Switcher(config or Config(), audit, busy=lambda: busy)


def _note(**state: object) -> None:
    write_private_json(modes.state_file(), {"version": 1, **state})


def test_the_models_switch_is_the_programs(tmp_path: Path, program: Program) -> None:
    program.lines = (
        {"type": "asks", "what": "busy"},
        {"type": "asks", "what": "hold"},
        {"type": "asks", "what": "audit", "event": "mode_switched", "about": {"to": "coding"}},
        {"type": "started", "text": "Loading."},
        {"type": "asks", "what": "of a later version"},
    )
    program.says = {"done": {"error": "", "mode": "coding", "changed": True, "line": "Now."}}
    shown, held = list[str](), list[int]()
    switcher = _switcher(tmp_path, busy=True)
    done = switcher.switch("coding", "model", shown.append, rehold=lambda: held.append(1))
    assert done == Switched("coding", changed=True, line="Now.")
    assert program.heard == [{"go": True}, {"go": True}, None, None, None]
    assert (shown, held) == (["Loading."], [1])
    assert "mode_switched" in (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    ((name, args, given),) = program.told
    assert (name, args) == ("switch_model", {"mode": "coding"})
    assert given["setting"]["values"].keys() == {"strata", "coding", "model"}
    assert given["setting"]["by"] == "model"


def test_a_switch_that_failed_says_why(tmp_path: Path, program: Program) -> None:
    program.says = {"done": {"error": "There is no room."}}
    done = _switcher(tmp_path).switch("coding", "model")
    assert (done.changed, done.error) == (False, "There is no room.")


@pytest.mark.parametrize("says", [{}, TimeoutError()])
def test_a_switch_that_was_cut_off_is_mended_and_told(
    tmp_path: Path, program: Program, says: object
) -> None:
    program.says = says
    done = _switcher(tmp_path).switch("coding", "model")
    assert (done.mode, done.error) == ("normal", said("switch_cut_off", mode="normal"))
    assert not _switcher(tmp_path).switch("normal", "model").error  # it came that far
    assert [given["setting"]["by"] for _, _, given in program.told] == ["model", "model"]

    _note(mode="normal", pending="coding")
    _switcher(tmp_path).switch("coding", "owner")
    asked = [(args["mode"], given["setting"]["by"]) for _, args, given in program.told[2:]]
    assert asked == [("coding", "owner"), ("normal", "mend")]


def test_nothing_is_switched_without_the_program(tmp_path: Path, program: Program) -> None:
    program.says = None
    done = _switcher(tmp_path).switch("coding", "owner")
    assert done == Switched("normal", error=said("switch_no_program"))


def test_only_a_switch_that_was_killed_is_mended(tmp_path: Path, program: Program) -> None:
    program.says = {"done": {"error": ""}}
    switcher = _switcher(tmp_path)
    assert switcher.mend() is None
    _note(mode="normal", pending="coding")
    remote = Config(strata=StrataConfig(mode="remote", url="http://127.0.0.1:9"))
    assert _switcher(tmp_path, remote).mend() is None
    assert program.told == []
    assert switcher.mend() is not None


def test_a_mend_that_fails_is_tried_again_ever_later(program: Program) -> None:
    now = [1000.0]
    switcher = Switcher(Config(), AuditLog(None), clock=lambda: now[0])
    _note(mode="normal", pending="coding")
    program.says = {"done": {"error": "It did not come back."}}
    tried: list[float] = []
    while now[0] < 1000.0 + 6 * 3600:  # as the voice service looks
        before = len(program.told)
        switcher.mend_when_due()
        tried += [now[0]] * (len(program.told) > before)
        now[0] += 60.0
    waits = [later - one for one, later in itertools.pairwise(tried)]
    assert waits == sorted(waits)
    assert waits[0] == switching.MEND_AGAIN_S
    assert max(waits) >= switching.MEND_MOST_S
    assert len(tried) < 30

    program.says = {"done": {"error": modes.BUSY}}  # which the next look may find over
    now[0] += switching.MEND_MOST_S
    switcher.mend_when_due()
    before = len(program.told)
    switcher.mend_when_due()
    assert len(program.told) == before + 1


def test_coding_mode_is_left_only_once_its_time_is_up(tmp_path: Path, program: Program) -> None:
    program.says = {"done": {"error": "", "mode": "normal", "changed": True}}
    now = [1000.0]
    cfg = Config(coding=CodingConfig(back_after_s=600.0))
    switcher = Switcher(cfg, AuditLog(tmp_path / "audit.jsonl"), now=lambda: now[0])
    _note(mode="coding", used=1000.0)
    now[0] += 599.0
    assert switcher.back_if_idle() is None
    assert program.told == []
    now[0] += 2.0
    assert switcher.back_if_idle() == Switched("normal", changed=True)
    ((_, args, given),) = program.told
    assert (args, given["setting"]["by"]) == ({"mode": "normal"}, "idle")


def test_the_profile_is_switched_by_the_program(program: Program) -> None:
    program.says = {"done": {"text": "Now sandbox.", "spoken": "Done."}}
    done = switching.switch_profile(ToolsConfig(), "sandbox")
    assert (done.text, done.spoken) == ("Now sandbox.", "Done.")
    assert program.told[0][:2] == ("switch_profile", {"profile": "sandbox"})
    program.says = None
    with pytest.raises(OperationError, match=said("profile_failed")):
        switching.switch_profile(ToolsConfig(), "sandbox")


@pytest.mark.parametrize(
    ("kind", "error"), [("refused", OperationRefusedError), ("failed", OperationError)]
)
def test_a_profile_that_is_not_switched_says_why(
    program: Program, kind: str, error: type[OperationError]
) -> None:
    program.says = {"failed": {"kind": kind, "text": "Ask the owner."}}
    with pytest.raises(error, match="Ask the owner") as why:
        switching.switch_profile(ToolsConfig(), "sandbox")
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
            done = switching.switch_profile(ToolsConfig(), "sandbox")
            assert done.text == said(words, to="sandbox")
        else:
            with pytest.raises(OperationError):
                switching.switch_profile(ToolsConfig(), "sandbox")
