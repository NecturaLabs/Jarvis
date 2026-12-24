"""Typed, read-only research requests sent to the signed-in Jarvis gateway."""

from __future__ import annotations

from typing import Any, Final

from jarvis import contract

_LOOKUPS: Final[dict[str, Any]] = contract.WEB["lookups"]  # the Rust web server reads them, too
ROUTES: Final[dict[str, str]] = {lookup["path"]: name for name, lookup in _LOOKUPS.items()}
