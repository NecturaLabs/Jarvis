"""The web tools of one channel, with the clients the settings choose.

Apart from `jarvis_host.app`, so that `jarvis_host.reader` loads nothing else of Jarvis.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from jarvis.web.guard import public_client
from jarvis.web.page import PageReader, page_of
from jarvis_host.web import rustanswers, rustclients
from jarvis_host.web.arctic import ArcticShift
from jarvis_host.web.openmeteo import OpenMeteo
from jarvis_host.web.ops import Clients
from jarvis_host.web.searxng import Searxng

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.config import Config
    from jarvis.pictures import PictureCache
    from jarvis.web.page import Body, Page
    from jarvis_host.owner import OwnerDetails
    from jarvis_host.web.found import Found
    from jarvis_host.web.ops import WebOps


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
    """Build the channel's web tools (`WebOps`). Its clients open nothing until they are used.

    `turn` makes the text of a page that was fetched.
    """
    python = Clients(
        search=Searxng(config.research.searxng_url),
        weather=OpenMeteo(factory=public_client),
        reddit=ArcticShift(factory=public_client),
        pages=PageReader(factory=public_client),
    )
    clients = rustclients.chosen_clients(config, python, stopped)
    clients.pages.turn = turn
    return rustanswers.chosen_ops(config.tools)(
        config,
        clients,
        shown=shown,
        found=found,
        spoken=spoken,
        deepens=deepens,
        owner=owner.details if owner is not None else None,
        memories=memories,
    )
