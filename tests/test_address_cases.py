"""Which addresses a look-up may open: the shared cases, for Python's check.

`contracts/cases/addresses.json` holds them. `given` are addresses that a search or a page gave,
`read` texts of pages, files and commands, `words` the user's own, and `earlier` theirs of the
request before; `cleared` forgets all but `words` before the call. Text from outside changes none.
"""

import itertools
import json
from pathlib import Path
from typing import Any

import pytest

from jarvis.operations import OperationRefusedError, request_scope
from jarvis_host.web.found import Found
from jarvis_host.web.outgoing import Addresses

CASES = json.loads(Path("contracts/cases/addresses.json").read_text(encoding="utf-8"))
WHY = {
    "secret": "it holds what looks like a key, a token, a password or a card number",
    "long": "it is too long to be checked",
}


@pytest.mark.parametrize("outside", [False, True])
@pytest.mark.parametrize("case", CASES, ids=itertools.count())
def test_an_address_leaves_as_the_shared_cases_say(case: dict[str, Any], *, outside: bool) -> None:
    found = Found()
    found.given.add(*("".join(parts) for parts in case.get("given", ())))
    found.given.read(*("".join(parts) for parts in case.get("read", ())))
    addresses = Addresses(found)
    addresses.heard("".join(case.get("earlier", ())))
    if case.get("cleared"):
        found.given.clear()
    asked = "".join(case["address"])
    with request_scope(foreign=False, words=case.get("words", "")) as request:
        if outside:
            request.saw("web", "Herons live near water.")
        if not case["why"]:
            addresses.check(asked)
            return
        with pytest.raises(OperationRefusedError, match=WHY[case["why"]]) as refused:
            addresses.check(asked)
    assert "\n" not in str(refused.value)
    assert not any(len(part) > 9 and part in str(refused.value) for part in case["address"])
