"""The look-ups that the Rust program `jarvis-web` has done here for a computer (ADR 0070).

The program lets the computer in, reads what it asks, has it judged and checks what a search may
carry off this PC. This process has the page reader. Each look-up holds one socket to the program
in the format of the speech process (`speechproc/wire.py`), and ends when the program closes it.
A process of its own can answer the same messages later.
"""

from __future__ import annotations

import logging
import select
from typing import TYPE_CHECKING, Any, Final, cast

from jarvis import contract, logfiles
from jarvis.operations import OperationStoppedError
from jarvis_host.speechproc import wire

if TYPE_CHECKING:
    import socket
    from collections.abc import Sequence

    from jarvis_host.webchat.server import Site

LOG = logging.getLogger(__name__)
# The program says within its own limit whether a site may be reached, also when nobody could judge.
REACHES_S: Final[float] = contract.LIMITS["look_up"]["reaches_s"] + 10


def look_up(site: Site, question: dict[str, object], held: socket.socket) -> None:
    """Do one look-up and say what it gave, unless the program leaves first."""
    line = wire.Wire(held)
    left = select.poll()
    left.register(held, select.POLLRDHUP)

    def stopped() -> bool:
        return bool(left.poll(0))

    def leaves(addresses: Sequence[str]) -> list[str]:
        return _may_reach(line, addresses)

    request, account = str(question["request"]), str(question["profile"])
    labels = logfiles.request_labels(channel="web", source="http", request=request, account=account)
    with labels:
        try:
            said = site.research.look_up(
                str(question["name"]),
                cast("dict[str, object]", question["args"]),
                leaves if question["judged"] is True else None,
                stopped,
            )
            text = str(said.pop("text", ""))
            # Half an emoji can be in a page, and in no answer.
            line.send(said, text.encode("utf-8", "replace"))
        except wire.WireError, OperationStoppedError:
            pass  # the program is gone, or no longer wants it
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - its words may repeat what was asked
            kind = type(exc).__name__
            LOG.error("A look-up broke off: %s", kind)  # ruff: ignore[logging-error-instead-of-exception] - as above
        finally:
            line.close()


def _may_reach(line: wire.Wire, addresses: Sequence[str]) -> list[str]:
    """Ask the program why each address may not be reached, "" when it may.

    Raises:
        ClosedError: it did not say. Nothing is reached then.
        GarbledError: what it said is no answer to that.
    """
    line.send({"reaches": list(addresses)})
    try:
        said, _ = line.receive(REACHES_S)
    except TimeoutError as exc:
        raise wire.ClosedError from exc
    why: Any = said.get("why")
    if not isinstance(why, list) or [type(one) for one in why] != [str] * len(addresses):
        raise wire.GarbledError
    return why
