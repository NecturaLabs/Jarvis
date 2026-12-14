"""Build-time settings for the standalone CLI (ADR 0062).

The source tree has no default server. `tools/build_user_wheel.py` writes the selected
`JARVIS_DEFAULT_SERVER_URL` into the wheel, leaving the checkout unchanged.
"""

from __future__ import annotations

from typing import Final

TESTER_BUILD: Final[bool] = False
DEFAULT_SERVER_URL: Final[str] = ""
UPDATE_SOURCE: Final[str] = ""
BUILD_NUMBER: Final[int] = 0
BUILD_DATE: Final[str] = ""
