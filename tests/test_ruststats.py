"""What Python does with what `jarvis-tools` says of the PC, and without the program."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from scripted_program import scripts
from test_pc_stats import pc_tree

from jarvis.operations import OperationError
from jarvis.policy import Origin
from jarvis_host.pc import ruststats
from jarvis_host.pc.processes import ProcessOps
from jarvis_host.pc.rustprocesses import RustProcesses
from jarvis_host.pc.ruststats import RustStats, stats_ops
from jarvis_host.pc.stats import StatsOps
from jarvis_host.sysinfo import Sampler

if TYPE_CHECKING:
    from collections.abc import Iterator

    from scripted_program import Make, Scripted

_REPORT = {"text": "All of it.", "spoken": "Said.", "written": "Laid out.", "outside": False}


@pytest.fixture
def program(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Make]:
    monkeypatch.delenv("HYPRLAND_INSTANCE_SIGNATURE", raising=False)
    with scripts(tmp_path, monkeypatch) as make:
        yield make


def _ops(script: Scripted, folder: Path) -> RustStats:
    (folder / "pc").mkdir()
    proc, sys = pc_tree(folder / "pc")
    return RustStats(
        RustProcesses(script.link, proc=proc),
        Sampler(proc, sys),
        proc=proc,
        wait=lambda _seconds: None,
        disks=list,
        unit="fahrenheit",
    )


def test_the_program_is_told_where_to_look_and_its_words_are_the_answer(
    program: Make, tmp_path: Path
) -> None:
    script = program(f"answer(hear(), done={_REPORT!r})\nhear()\n")

    said = _ops(script, tmp_path).stats({"programs": False, "about": "cpu"})

    assert (said.text, said.spoken, said.written) == ("All of it.", "Said.", "Laid out.")
    assert said.origin is Origin.TOOL_STATUS
    call = script.told[1]
    assert (call["name"], call["args"]) == ("pc_stats", {"programs": False, "about": "cpu"})
    setting = call["setting"]
    assert (setting["system"], setting["unit"]) == (str(tmp_path / "pc/sys"), "fahrenheit")
    assert setting["disks"] == [["~", str(Path.home())], ["/", "/"]]


def test_a_report_that_names_programs_or_drives_is_process_data(
    program: Make, tmp_path: Path
) -> None:
    script = program(f"answer(hear(), done={_REPORT | {'outside': True}!r})\nhear()\n")

    assert _ops(script, tmp_path).stats({}).origin is Origin.PROCESS


@pytest.mark.parametrize(
    "body",
    ["hear()\n", "answer(hear(), done={'text': 'private words'})\nhear()\n", "reply(hear(), None)"],
)
def test_python_reads_the_figures_when_the_program_has_none(
    program: Make, tmp_path: Path, caplog: pytest.LogCaptureFixture, body: str
) -> None:
    said = _ops(program(body), tmp_path).stats({"programs": False})

    assert "Test CPU 9000" in said.text
    assert "private words" not in caplog.text


@pytest.mark.parametrize("body", ["hear()\n", "reply(hear(), None)"])
def test_without_the_program_the_health_of_the_drives_is_said_to_be_unknown(
    program: Make, tmp_path: Path, body: str
) -> None:
    said = _ops(program(body), tmp_path).stats({"programs": False, "about": "disk_health"})

    assert said.text.startswith(ruststats.NO_HEALTH)
    assert "Test CPU 9000" in said.text
    assert (said.spoken, said.written) == (ruststats.NO_HEALTH, "")


def test_only_with_the_program_can_the_health_of_the_drives_be_asked_for(program: Make) -> None:
    [plain] = stats_ops(ProcessOps(), "celsius").operations()
    [rust] = stats_ops(RustProcesses(program("").link), "celsius").operations()

    abouts = [one.parameters["properties"]["about"]["enum"] for one in (plain, rust)]
    assert abouts[1] == [*abouts[0], "disk_health"]
    assert "disk health" not in plain.description
    assert rust.description == plain.description.replace("disks", "disks, disk health")


def test_a_program_that_hangs_is_not_followed_by_the_same_wait_in_python(
    program: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ruststats, "WITHIN_S", 0.3)
    ops = _ops(program("hear()\nhear()\n"), tmp_path)

    with pytest.raises(OperationError, match="in time"):
        ops.stats({"programs": False})


def test_the_figures_go_where_the_process_tools_go(program: Make) -> None:
    assert type(stats_ops(ProcessOps(), "celsius")) is StatsOps
    assert type(stats_ops(RustProcesses(program("").link), "celsius")) is RustStats
