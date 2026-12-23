"""What a search may carry off this PC: the same from Python as from Rust.

`contracts/cases/outgoing.json` holds the cases. The Rust test of the same file is in
`host-rs/tools-web/tests/outgoing.rs`.
"""

import itertools
import json
from pathlib import Path
from typing import Any

import pytest

from jarvis import contract
from jarvis_host.web.outgoing import Measure, refusal

CASES = json.loads(Path("contracts/cases/outgoing.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CASES, ids=itertools.count())
def test_a_query_leaves_as_the_shared_cases_say(case: dict[str, Any]) -> None:
    by = Measure(
        outside=case["outside"],
        mine=tuple(case.get("mine", ())),
        kept=tuple(case.get("kept", ())),
        said=case.get("said", ""),
    )
    why = refusal("".join(case["query"]), by)

    assert why == (contract.WEB["said"]["outgoing"][case["why"]] if case["why"] else "")
