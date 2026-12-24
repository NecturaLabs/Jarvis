"""The document tools of a web request: what the Rust program is asked, and what comes of it.

What it does to a file is in `test_document_cases.py`, `test_client_office.py`,
`test_client_pdf.py` and `cli-rs/documents/tests`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

import pytest
from rust_relay import RELAYED, Nowhere, Relay

from jarvis.operations import OperationRefusedError
from jarvis_host import rustdocuments
from jarvis_host.toolprogram import ToolProgram

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    type Answer = dict[str, Any] | TimeoutError | None

FORM: Final[dict[str, Any]] = {
    "title": "Visit",
    "output": "forms/visit.docx",
    "fields": [{"name": "Mail", "value": "mira@example.org"}],
}


@pytest.fixture
def relay(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Relay[Any]]:
    if not RELAYED:
        pytest.skip("JARVIS_TOOLS_RELAYED names no program")
    one = Relay(Nowhere(), tmp_path_factory.mktemp("relay"))
    yield one
    one.close()


def test_the_program_writes_nothing_once_it_is_too_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relay: Relay[Any]
) -> None:
    monkeypatch.setattr(rustdocuments, "WITHIN_S", 0.0)
    asked = (relay.program, tmp_path, lambda: True, "create_document", FORM)
    assert relay.program.call("time_now", {}, session="", within=9.0) != {}
    monkeypatch.setattr(
        relay.program,
        "call",
        lambda *given, within, **more: ToolProgram.call(
            relay.program, *given, within=within + 9, **more
        ),
    )
    with pytest.raises(OperationRefusedError):
        rustdocuments.made(*asked)
    assert not list(tmp_path.iterdir())
