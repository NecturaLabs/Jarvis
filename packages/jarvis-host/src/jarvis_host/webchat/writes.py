"""Writing a response body so a slow reader still gets all of it."""

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Buffer, Iterable

WRITE_PIECE = 256 * 1024  # bytes of a response body written at once


class Writable(Protocol):
    """What a response body is written to: a handler's `wfile`."""

    def writelines(self, lines: Iterable[Buffer], /) -> None:
        """Write each of `lines` whole, one after another."""
        ...


def write_in_pieces(out: Writable, data: bytes) -> None:
    """Write a response body in pieces, so a socket's timeout bounds a stall, not the body.

    Python's `sendall` counts a socket's timeout over everything it sends, so one call with a
    large body ended a download a slow line was still reading (11 MB stopped at 7 MB).
    """
    view = memoryview(data)
    out.writelines(view[start : start + WRITE_PIECE] for start in range(0, len(view), WRITE_PIECE))
