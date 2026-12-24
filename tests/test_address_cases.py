"""Which addresses a look-up may open: the shared cases, for what Python keeps and logs.

The program decides (`cli-rs/outgoing` runs the same cases). Python tells it which addresses the
conversation gave, and keeps out of the audit log each that is refused.

`contracts/cases/addresses.json` holds them. `given` are addresses that a search or a page gave,
`read` texts of pages, files and commands, `words` the user's own, and `earlier` theirs of the
request before; `cleared` forgets all but `words` before the call. Text from outside changes none.
"""

import itertools
import json
import re
from pathlib import Path
from typing import Any

import pytest

from jarvis.operations import request_scope
from jarvis_host.web import outgoing
from jarvis_host.web.found import Found
from jarvis_host.web.outgoing import Addresses

CASES = json.loads(Path("contracts/cases/addresses.json").read_text(encoding="utf-8"))
ON_THIS_PC = re.compile(
    r"https?://(?:[^/?#@]*@)?(?:[a-z0-9-]+\.)*(?:localhost|127\.|\[::1\])", re.IGNORECASE
)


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
        addresses.listen()
    is_given, hidden = asked in found.given, outgoing.hides(asked, whole=True)
    assert hidden or not case["why"]
    # One that opens although the log must not show it was given, or leads to this PC.
    assert is_given is False if case["why"] else is_given or not hidden or ON_THIS_PC.match(asked)
