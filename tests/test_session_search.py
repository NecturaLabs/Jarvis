"""`search_transcripts` in Python, held to the cases that Rust is held to as well."""

from operator import itemgetter
from typing import TYPE_CHECKING, Any

import pytest
from kept_tools import TranscriptSearch, kept_program
from session_search_cases import CASES, answer, folders, put

if TYPE_CHECKING:
    from pathlib import Path


__all__ = ["kept_program"]  # it works beside every test here


@pytest.mark.parametrize("case", CASES["asked"], ids=itemgetter("about"))
def test_every_shared_case_is_answered(tmp_path: Path, case: dict[str, Any]) -> None:
    put(tmp_path, case["kept"])
    (label, folder), *others = folders(tmp_path, case["call"].get("whose", "owner"))

    assert answer(TranscriptSearch(folder, label, others), case["call"]) == case["said"]
