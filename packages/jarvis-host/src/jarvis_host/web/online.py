"""The web tools of one channel, and the program that answers them.

Apart from `jarvis_host.app`, so that `jarvis_host.reader` loads nothing else of Jarvis.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from jarvis.web.page import page_of
from jarvis_host.web.ops import WebOps

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import Config
    from jarvis.pictures import PictureCache
    from jarvis.web.page import Body, Page
    from jarvis_host.owner import OwnerDetails
    from jarvis_host.web.found import Found


def web_ops(  # ruff: ignore[too-many-parameters] - the config; the rest are optional, four keyword-only
    config: Config,
    shown: PictureCache | None = None,
    found: Found | None = None,
    *,
    spoken: bool = False,
    deepens: bool = False,
    owner: OwnerDetails | None = None,
    memories: Callable[[str], list[str]] | None = None,
    stopped: Callable[[], bool] | None = None,
    turn: Callable[[Body], Page] = page_of,
) -> WebOps:
    """Build the channel's web tools (`WebOps`). The program starts with the first call.

    `turn` makes the text of a page that was fetched.
    """
    from jarvis_host import toolprogram  # ruff: ignore[import-outside-top-level] - what starts a program, kept out of a plain tool import

    return WebOps(
        config,
        toolprogram.shared(toolprogram.chosen(config.tools)),
        shown=shown,
        found=found,
        spoken=spoken,
        deepens=deepens,
        owner=owner.details if owner is not None else None,
        memories=memories,
        stopped=stopped,
        turn=turn,
    )
