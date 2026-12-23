"""What a look-up may carry off this PC: the same from Python as from Rust.

`contracts/cases/outgoing.json` holds the cases: with `place` about the place of `time_now` and
`weather`, else about a search. The Rust test of the same file is in
`host-rs/tools-web/tests/outgoing.rs`.
"""

import itertools
import json
from pathlib import Path
from typing import Any

import pytest

from jarvis import contract
from jarvis.operations import OperationRefusedError, request_scope
from jarvis_host.web.outgoing import Measure, check_place, refusal

CASES = json.loads(Path("contracts/cases/outgoing.json").read_text(encoding="utf-8"))
SAID = contract.WEB["said"]["outgoing"]


@pytest.mark.parametrize("case", [c for c in CASES if "place" not in c], ids=itertools.count())
def test_a_query_leaves_as_the_shared_cases_say(case: dict[str, Any]) -> None:
    by = Measure(
        outside=case["outside"],
        mine=tuple(case.get("mine", ())),
        kept=tuple(case.get("kept", ())),
        said=case.get("said", ""),
    )
    why = refusal("".join(case["query"]), by)

    assert why == (SAID[case["why"]] if case["why"] else "")


@pytest.mark.parametrize("case", [c for c in CASES if "place" in c], ids=itertools.count())
def test_a_place_leaves_as_the_shared_cases_say(case: dict[str, Any]) -> None:
    refused = ""
    with request_scope(foreign=case["outside"]):
        try:
            check_place("".join(case["query"]))
        except OperationRefusedError as exc:
            refused = str(exc)

    assert refused == (SAID["place"].format(why=SAID[case["why"]]) if case["why"] else "")
