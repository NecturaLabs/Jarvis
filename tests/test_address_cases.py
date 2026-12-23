"""Which addresses a look-up may open: the shared cases, for Python's check.

`contracts/cases/addresses.json` holds them. `given` are addresses that a search or a page gave,
`read` texts of pages, `words` the user's own, and `earlier` theirs of the request before; `cleared`
forgets all but `words` before the call. A case with `typed` is about words for a page's form, and
with `bare` what those hold stands in no address.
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
    "email": "it holds an e-mail address",
    "address": "it holds an address on this PC or a private network",
    "phone": "it holds a phone number",
    "detail": "it holds the owner's own details",
    "quote": "it quotes a kept memory",
    "long": "it is too long to be checked",
}


@pytest.mark.parametrize("case", CASES, ids=itertools.count())
def test_an_address_leaves_as_the_shared_cases_say(case: dict[str, Any]) -> None:
    found = Found()
    found.given.add(*("".join(parts) for parts in case.get("given", ())))
    found.given.read(*("".join(parts) for parts in case.get("read", ())))
    addresses = Addresses(found, lambda: case.get("mine", ()), lambda _text: case.get("kept", ()))
    addresses.heard("".join(case.get("earlier", ())))
    if case.get("cleared"):
        found.given.clear()
    asked = "".join(case.get("typed", case.get("address", ())))
    check = addresses.check_typed if "typed" in case else addresses.check
    with request_scope(foreign=False, words=case.get("words", "")) as request:
        if case["outside"]:
            request.outside.add("web")
        if not case["why"]:
            check(asked)
            return
        with pytest.raises(OperationRefusedError, match=WHY[case["why"]]) as refused:
            check(asked)
    assert "\n" not in str(refused.value)
    if "typed" in case:
        assert ("an address in it" in str(refused.value)) is not case.get("bare", False)
    assert not any(part in str(refused.value) for part in case.get("mine", ()))
