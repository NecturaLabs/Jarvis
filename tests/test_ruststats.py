"""What `pc_stats` does with what `jarvis-tools` says of the PC, and without the program."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from scripted_program import scripts

from jarvis.operations import OperationError
from jarvis.policy import Origin
from jarvis_host.pc import stats
from jarvis_host.pc.processes import ProcessOps
from jarvis_host.pc.stats import StatsOps

if TYPE_CHECKING:
    from collections.abc import Iterator

    from scripted_program import Make, Scripted

_REPORT = {"text": "All of it.", "spoken": "Said.", "written": "Laid out.", "outside": False}


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Make]:
    monkeypatch.delenv("HYPRLAND_INSTANCE_SIGNATURE", raising=False)
    with scripts(tmp_path, monkeypatch) as make:
        yield make


def _ops(script: Scripted) -> StatsOps:
    return StatsOps(ProcessOps(script.link), system=Path("/made/sys"), unit="fahrenheit")


def test_the_program_is_told_where_to_look_and_its_words_are_the_answer(program: Make) -> None:
    script = program(f"answer(hear(), done={_REPORT!r})\nhear()\n")

    said = _ops(script).stats({"programs": False, "about": "cpu"})

    assert (said.text, said.spoken, said.written) == ("All of it.", "Said.", "Laid out.")
    assert said.origin is Origin.TOOL_STATUS
    call = script.told[1]
    assert (call["name"], call["args"]) == ("pc_stats", {"programs": False, "about": "cpu"})
    setting = call["setting"]
    assert (setting["system"], setting["unit"]) == ("/made/sys", "fahrenheit")
    assert setting["disks"] == [["~", str(Path.home())], ["/", "/"]]


def test_a_report_that_names_programs_or_drives_is_process_data(program: Make) -> None:
    script = program(f"answer(hear(), done={_REPORT | {'outside': True}!r})\nhear()\n")

    assert _ops(script).stats({}).origin is Origin.PROCESS


@pytest.mark.parametrize(
    "body",
    ["hear()\n", "answer(hear(), done={'text': 'private words'})\nhear()\n", "reply(hear(), None)"],
)
@pytest.mark.parametrize("about", ["cpu", "disk_health"])
def test_without_the_programs_figures_none_are_given(
    program: Make, caplog: pytest.LogCaptureFixture, body: str, about: str
) -> None:
    with pytest.raises(OperationError, match="did not give its figures"):
        _ops(program(body)).stats({"programs": False, "about": about})

    assert "private words" not in caplog.text


def test_without_the_program_there_are_no_figures(program: Make) -> None:
    script = program("")
    script.path.unlink()

    with pytest.raises(OperationError, match="did not give its figures"):
        _ops(script).stats({})


def test_a_program_that_hangs_is_waited_for_once(
    program: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stats, "WITHIN_S", 0.3)
    ops = _ops(program("hear()\nhear()\n"))

    with pytest.raises(OperationError, match="did not give its figures"):
        ops.stats({"programs": False})
