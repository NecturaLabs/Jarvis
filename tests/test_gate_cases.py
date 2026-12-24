"""Which paths a listing prints, the same in Python as in Rust (`contracts/cases/gate.json`).

Whether a call may run is decided in Rust: `host-rs/gate/tests/cases.rs` runs the calls of the same
file.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from jarvis import grounding

type Json = dict[str, Any]
FOLDER = Path(__file__).parents[1] / "contracts/cases"
CALLS: Json = json.loads((FOLDER / "gate.json").read_text(encoding="utf-8"))


def test_a_listing_prints_the_paths_of_the_shared_cases() -> None:
    for case in CALLS["printed"]:
        assert sorted(grounding.printed_paths(case["tool"], case["text"])) == case["paths"], case
        assert grounding.unprinted(case["tool"], case["text"]) == case["besides"], case
    for case in CALLS["read"]:
        assert sorted(grounding.read_path(case["path"])) == case["paths"], case
