"""Build-time markers for the tester distribution (ADR 0060).

In the repository and owner build, `TESTER_BUILD` is False and `DEFAULT_SERVER_URL` is empty.
`tools/build_tester.py` rewrites this module inside the tester wheel, injecting
`TESTER_SERVER_URL` at release time so no private host address is ever committed to git.
"""

from __future__ import annotations

from typing import Final

TESTER_BUILD: Final[bool] = False
DEFAULT_SERVER_URL: Final[str] = ""
