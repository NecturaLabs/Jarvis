"""Trusted folder list for tester mode (ADR 0061).

Before Jarvis works in a folder on a tester's computer, the tester explicitly trusts it (or
runs with `--yolo`). Trusted canonical paths live in `paths.state_dir() / "trusted-folders.json"`.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Final

from jarvis import paths
from jarvis.client.creds import write_private_json
from jarvis.redact import MARK, redact

TRUST_FILE: Final = "trusted-folders.json"
_NAMED_SECRET = re.compile(r"(?i)(\b(?:[\w-]*token|api[_-]?key|password|secret)=)[^/\\]+")


def display_folder(path: str) -> str:
    """Mask credentials for display and auditing only. Trust always uses the full path."""
    return _NAMED_SECRET.sub(r"\1" + MARK, redact(path))


def trust_path(state_dir: Path | None = None) -> Path:
    """Return the path to `trusted-folders.json`."""
    return (state_dir or paths.state_dir()) / TRUST_FILE


def normalize_folder(folder: Path | str) -> str:
    """Resolve `folder` to its canonical absolute string path."""
    return str(Path(folder).expanduser().resolve())


def trusted_paths(state_dir: Path | None = None) -> list[str]:
    """Return every saved trusted folder path, sorted and deduplicated."""
    target = trust_path(state_dir)
    if not target.is_file():
        return []
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return []
    entries = raw.get("folders") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        return []
    return sorted(
        {
            item
            for item in entries
            if isinstance(item, str) and Path(item).is_absolute() and "\x00" not in item
        }
    )


def is_trusted(folder: Path | str, state_dir: Path | None = None) -> bool:
    """Return whether `folder` itself is on the trusted list."""
    key = normalize_folder(folder)
    return key in trusted_paths(state_dir)


def trust(folder: Path | str, state_dir: Path | None = None) -> str:
    """Record `folder` as trusted and return its normalized path."""
    key = normalize_folder(folder)
    folders = sorted({*trusted_paths(state_dir), key})
    write_private_json(trust_path(state_dir), {"folders": folders})
    return key


def untrust(folder: Path | str, state_dir: Path | None = None) -> bool:
    """Remove `folder` from the trusted list; return whether it was present."""
    key = normalize_folder(folder)
    current = trusted_paths(state_dir)
    if key not in current:
        return False
    remaining = [item for item in current if item != key]
    write_private_json(trust_path(state_dir), {"folders": remaining})
    return True
