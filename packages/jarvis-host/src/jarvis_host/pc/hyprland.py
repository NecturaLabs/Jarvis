"""Hyprland's own socket: what the window and program tools ask the compositor.

Jarvis talks to `$XDG_RUNTIME_DIR/hypr/$HYPRLAND_INSTANCE_SIGNATURE/.socket.sock` directly, the
socket `hyprctl` uses, so reading windows or placing one starts no program of Jarvis's own. Every
answer is read whole, up to `MAX_HYPR_BYTES`, within `HYPR_TIMEOUT_S`.
"""

import json
import os
import re
import socket
from pathlib import Path
from typing import Final, cast

from jarvis import contract
from jarvis.jsonutil import obj, objs

HYPR_TIMEOUT_S: Final[float] = contract.DESKTOP["limits"]["answer_s"]
# For a start: what became of one that is not waited for is not known, and it takes longer.
START_S: Final[float] = contract.DESKTOP["limits"]["start_s"]
# A window's stable id, as `grim -T` takes it.
STABLE_ID: Final = re.compile(contract.DESKTOP["stable_id"])
MAX_HYPR_BYTES: Final[int] = contract.DESKTOP["limits"]["answer_bytes"]


class NoAnswerError(OSError):
    """Hyprland was asked, and did not answer. It may have done what it was told."""


def socket_path() -> Path | None:
    """Return this session's Hyprland socket, None when Jarvis runs outside Hyprland."""
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
    if not runtime or not signature or "/" in signature or signature in {".", ".."}:
        return None
    return Path(runtime) / "hypr" / signature / ".socket.sock"


def ask(path: Path, request: bytes, timeout_s: float = HYPR_TIMEOUT_S) -> bytes:
    """Return Hyprland's whole answer to one socket request.

    A socket that cannot be reached raises `OSError`, and an answer longer than `MAX_HYPR_BYTES`
    raises `ValueError`.

    Raises:
        NoAnswerError: the request was sent, and no whole answer came in time.
    """
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout_s)
        conn.connect(str(path))
        conn.sendall(request)
        try:
            return _answer(conn)
        except OSError as exc:
            raise NoAnswerError from exc


def _answer(conn: socket.socket) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while chunk := conn.recv(65536):
        size += len(chunk)
        if size > MAX_HYPR_BYTES:
            msg = "Hyprland's answer is too long to read"
            raise ValueError(msg)
        chunks.append(chunk)
    return b"".join(chunks)


def listing(request: bytes, timeout_s: float = HYPR_TIMEOUT_S) -> list[dict[str, object]] | None:
    """Return the objects Hyprland lists for one `j/…` request; None when it cannot answer.

    None, not [], so a caller that must act safely can tell "nothing there" from "unknown".
    """
    path = socket_path()
    if path is None:
        return None
    try:
        found: object = json.loads(ask(path, request, timeout_s))
    except OSError, ValueError:
        return None
    if not isinstance(found, list):
        return None
    return objs(cast("list[object]", found))


def clients(timeout_s: float = HYPR_TIMEOUT_S) -> list[dict[str, object]]:
    """Return Hyprland's windows as it describes them (`j/clients`); [] when it cannot answer."""
    return listing(b"j/clients", timeout_s) or []


def monitors(timeout_s: float = HYPR_TIMEOUT_S) -> list[dict[str, object]]:
    """Return Hyprland's monitors as it describes them (`j/monitors`); [] when it cannot answer."""
    return listing(b"j/monitors", timeout_s) or []


def workspace_of(found: object) -> str | None:
    """Return which workspace a window or monitor lists: "3", or "special:jarvis"; None for none.

    Its `address` says that. Its `name` is only what is shown and can be changed, and was both
    before Hyprland had the other.
    """
    listed = obj(found)
    address, name = listed.get("address"), listed.get("name")
    if isinstance(address, str) and address:
        return address
    return name if isinstance(name, str) else None


def lua_string(text: str) -> str:
    """Return `text` as a Lua string literal, every byte that could end or bend it escaped.

    Lua reads a decimal escape as one byte, so a character escaped is escaped byte by byte in UTF-8.
    """
    escaped = "".join(
        ch
        if ch.isprintable() and ch not in "\\\"'"
        else "".join(f"\\{byte:03d}" for byte in ch.encode("utf-8", "surrogatepass"))
        for ch in text
    )
    return f'"{escaped}"'


def run_lua(lua: str, timeout_s: float = HYPR_TIMEOUT_S) -> bool:
    """Tell Hyprland to run one Lua statement (`hyprctl eval`); False when not told or refused.

    True is no proof: it answers `ok` for a window that is gone, and when it does not answer it may
    have done it all the same. So whoever calls this looks at the windows afterwards.
    """
    path = socket_path()
    if path is None:
        return False
    try:
        answer = ask(path, b"eval " + lua.encode("utf-8"), timeout_s)
    except NoAnswerError, ValueError:
        return True
    except OSError:
        return False
    return answer.strip() in {b"", b"ok"}


def start(command: str) -> bool:
    """Have Hyprland start a command line; True when it took it, False when nothing was started.

    Raises:
        NoAnswerError: it was told to, and did not say whether it did.
    """
    path = socket_path()
    if path is None:
        return False
    try:
        answer = ask(path, f"eval hl.exec_cmd({lua_string(command)})".encode(), START_S).strip()
    except NoAnswerError:
        raise
    except ValueError as exc:
        raise NoAnswerError from exc
    except OSError:
        return False
    if not answer:
        raise NoAnswerError
    return answer == b"ok"
