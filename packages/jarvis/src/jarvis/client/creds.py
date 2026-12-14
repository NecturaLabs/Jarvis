"""Stored credentials for a tester's signed-in computer (ADR 0061).

Tokens live in `paths.state_dir() / "tester-auth.json"` with mode 0600 on POSIX, written
atomically whenever a refresh token rotates. Only HTTPS origins (or local loopback for testing)
are accepted as gateway servers.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from jarvis import paths

AUTH_FILE: Final = "tester-auth.json"
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})


def normalize_server_url(raw: str) -> str:
    """Validate and normalize a gateway server origin (HTTPS, or loopback HTTP for testing).

    Raises:
        ValueError: the URL is malformed, uses non-HTTPS for a remote host, or carries userinfo.
    """
    cleaned = raw.strip().rstrip("/")
    parts = urlsplit(cleaned)
    host = (parts.hostname or "").lower()
    if not host or "@" in parts.netloc or parts.query or parts.fragment:
        msg = "Use the server's https:// address."
        raise ValueError(msg)
    if not (parts.scheme == "https" or (parts.scheme == "http" and host in _LOOPBACK)):
        msg = "Use an https:// server address (plain http:// is allowed only for localhost)."
        raise ValueError(msg)
    path = parts.path.rstrip("/")
    return f"{parts.scheme}://{parts.netloc.lower()}{path}"


@dataclass(frozen=True, slots=True)
class Credentials:
    """One computer's saved gateway URL and bearer/refresh token pair."""

    server: str
    access_token: str
    refresh_token: str
    expires_at: float

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "server": self.server,
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, data: object) -> Credentials | None:
        """Deserialize from parsed JSON, returning None when malformed."""
        if not isinstance(data, dict):
            return None
        server = data.get("server")
        access = data.get("access_token")
        refresh = data.get("refresh_token")
        expires = data.get("expires_at")
        strings_ok = (
            isinstance(server, str)
            and isinstance(access, str)
            and isinstance(refresh, str)
            and bool(access)
            and bool(refresh)
        )
        if not strings_ok or not isinstance(expires, (int, float)):
            return None
        try:
            normalized = normalize_server_url(server)
        except ValueError:
            return None
        return cls(
            server=normalized,
            access_token=access,
            refresh_token=refresh,
            expires_at=float(expires),
        )


def auth_path(state_dir: Path | None = None) -> Path:
    """Return the path to `tester-auth.json`."""
    return (state_dir or paths.state_dir()) / AUTH_FILE


def _flush_temp(fd: int, text: str) -> None:
    if hasattr(os, "fchmod"):
        os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())


def write_private_json(path: Path, payload: object) -> None:
    """Write `payload` as UTF-8 JSON atomically, restricted to owner (0600 on POSIX)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if hasattr(os, "chmod") and os.name != "nt":
        with contextlib.suppress(OSError):
            path.parent.chmod(0o700)
    text = json.dumps(payload, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        _flush_temp(fd, text)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def load(state_dir: Path | None = None) -> Credentials | None:
    """Read saved credentials, or None if not signed in or unreadable."""
    target = auth_path(state_dir)
    if not target.is_file():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return Credentials.from_dict(raw)


def save(creds: Credentials, state_dir: Path | None = None) -> Path:
    """Persist `creds` atomically with private file permissions."""
    target = auth_path(state_dir)
    write_private_json(target, creds.to_dict())
    return target


def clear(state_dir: Path | None = None) -> bool:
    """Delete saved credentials; return whether a file was removed."""
    target = auth_path(state_dir)
    try:
        target.unlink()
    except FileNotFoundError:
        return False
    return True
