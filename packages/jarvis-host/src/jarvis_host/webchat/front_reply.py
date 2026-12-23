"""A reply that is spoken while it is written, for the Rust program `jarvis-web` (ADR 0070).

The turn that writes a reply is in this process, and so is its speech (`StreamSpeaker`). The program
speaks every other reply itself. It asks here first, over a socket of its own in the format of the
speech process (`speechproc/wire.py`), so that who plays such a reply hears it from its beginning.
"""

from __future__ import annotations

import contextlib
import select
from typing import TYPE_CHECKING, Final

from jarvis import contract
from jarvis_host.speechproc import wire

if TYPE_CHECKING:
    import socket

    from jarvis_host.webchat.server import Site

type Question = dict[str, object]
PIECE: Final = 64 * 1024  # of a recording that the program sends on as its client reads it
LARGEST_REPLY: Final = 16 * 1024 * 1024  # bytes of a text, far past what a model writes
SENDING_S: Final[float] = contract.LIMITS["speech"]["sending_s"]


def spoken(site: Site, question: Question, held: socket.socket) -> None:
    """Give each piece of the reply as it `streams`, or say only when it is over."""
    line = wire.Wire(held, SENDING_S)
    root = site.root / "profiles" / str(question["profile"])
    session, speech = str(question["session"]), site.chat.speech

    def is_over() -> bool:
        return _is_closed(held)

    with contextlib.closing(line), contextlib.suppress(OSError):  # the program is gone
        text = _whole(line)
        if speech is not None and question["streams"]:
            for wav in speech.live_pieces(root, session, text, is_over):
                line.send({"piece": len(wav)})
                for first in range(0, len(wav), PIECE):
                    line.send({}, wav[first : first + PIECE])
        elif speech is not None:
            speech.await_streams(root, session, is_over)
        line.send({"over": True})


def _whole(line: wire.Wire) -> str:
    """Return the text that the program sends.

    Raises:
        GarbledError: it is longer than any reply, or no text.
    """
    whole = bytearray()
    while True:
        message, piece = line.receive(wire.SILENT_S)
        whole += piece
        if len(whole) > LARGEST_REPLY:
            raise wire.GarbledError
        if message.get("end"):
            try:
                return whole.decode()
            except UnicodeDecodeError as exc:
                raise wire.GarbledError from exc


def _is_closed(held: socket.socket) -> bool:
    """Whether the program has closed its end."""
    if held.fileno() < 0:
        return True
    waiting = select.poll()
    waiting.register(held, select.POLLRDHUP)
    return bool(waiting.poll(0))
