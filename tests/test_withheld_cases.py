"""What the audit log keeps of an address, by the shared cases (`contracts/cases/withheld.json`)."""

import itertools
import json
from pathlib import Path
from typing import Any

import pytest

from jarvis_host.web.outgoing import hides, masked

WITHHELD = json.loads(Path("contracts/cases/withheld.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", WITHHELD, ids=itertools.count())
def test_the_audit_log_keeps_what_the_shared_cases_say(case: dict[str, Any]) -> None:
    text = "".join(case["text"])
    assert hides(text, whole=case.get("address", False)) == case["hidden"]
    assert masked(text) == case.get("kept", text)
