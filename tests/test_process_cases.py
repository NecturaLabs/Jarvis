"""The processes of a PC are listed the same by Python as by Rust.

`contracts/cases/processes.json` holds the cases. The Rust test of the same file is in
`host-rs/tools-processes/tests/cases.rs`.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from process_trees import listed, write

CASES = json.loads(Path("contracts/cases/processes.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("pc", CASES, ids=range(len(CASES)))
def test_processes_are_listed_as_the_shared_cases_say(pc: dict[str, Any], tmp_path: Path) -> None:
    write(pc, tmp_path)

    for asked in pc["asked"]:
        args = asked.pop("args")
        assert listed(pc, tmp_path, args) == asked, args
