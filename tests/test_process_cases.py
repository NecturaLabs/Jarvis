"""The processes of a PC are listed the same by Python as by Rust, and kept from the same stops.

`contracts/cases/processes.json` and `stops.json` hold the cases. The Rust tests of the same files
are in `host-rs/tools-processes/tests/cases.rs`.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from process_trees import checked, listed, write

CASES = json.loads(Path("contracts/cases/processes.json").read_text(encoding="utf-8"))
STOPS = json.loads(Path("contracts/cases/stops.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("pc", CASES, ids=range(len(CASES)))
def test_processes_are_listed_as_the_shared_cases_say(pc: dict[str, Any], tmp_path: Path) -> None:
    write(pc, tmp_path)

    for asked in pc["asked"]:
        args = asked.pop("args")
        assert listed(pc, tmp_path, args) == asked, args


@pytest.mark.parametrize("pc", STOPS, ids=range(len(STOPS)))
def test_processes_are_stopped_as_the_shared_cases_say(pc: dict[str, Any], tmp_path: Path) -> None:
    write(pc, tmp_path)

    for listed_, why in pc["asked"]:
        assert checked(pc, tmp_path, listed_) == why, (pc["about"], listed_)
