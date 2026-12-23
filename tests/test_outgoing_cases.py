"""What a look-up may carry off this PC: the shared cases, for Python's check.

`contracts/cases/outgoing.json` holds them. A case with `place` is about the place of `time_now` and
`weather`, any other about a search. `withheld.json` says what the audit log keeps of an address.
"""

import itertools
import json
from pathlib import Path
from typing import Any

import pytest

from jarvis.operations import OperationRefusedError, request_scope
from jarvis_host.web.outgoing import check_place, hides, masked, refusal

CASES = json.loads(Path("contracts/cases/outgoing.json").read_text(encoding="utf-8"))
WITHHELD = json.loads(Path("contracts/cases/withheld.json").read_text(encoding="utf-8"))
WHY = {
    "": "",
    "secret": "it holds what looks like a key, a token, a password or a card number",
    "email": "it holds an e-mail address",
    "address": "it holds an address on this PC or a private network",
    "phone": "it holds a phone number",
    "detail": "it holds the owner's own details",
    "quote": "it quotes a kept memory",
}


@pytest.mark.parametrize("case", CASES, ids=itertools.count())
def test_a_look_up_leaves_as_the_shared_cases_say(case: dict[str, Any]) -> None:
    asked, why = "".join(case["query"]), WHY[case["why"]]
    if not case.get("place"):
        said = refusal(
            asked,
            mine=case.get("mine", ()),
            outside=case["outside"],
            kept=case.get("kept", ()),
            said=case.get("said", ""),
        )
        assert said == why
        return
    with request_scope(foreign=case["outside"]):
        if why:
            with pytest.raises(OperationRefusedError, match=why):
                check_place(asked)
        else:
            check_place(asked)


@pytest.mark.parametrize("case", WITHHELD, ids=itertools.count())
def test_the_audit_log_keeps_what_the_shared_cases_say(case: dict[str, Any]) -> None:
    text = "".join(case["text"])
    assert hides(text, whole=case.get("address", False)) == case["hidden"]
    assert masked(text) == case.get("kept", text)
