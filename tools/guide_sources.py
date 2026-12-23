"""Synthetic, offline public-source fixtures shared by Web and the loopback gateway."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING, Never
from unittest.mock import patch

from jarvis.web.page import Page, PageError, PageReader
from jarvis_host.web.searxng import Hit, Searched, SearchUnavailableError, Searxng

if TYPE_CHECKING:
    from collections.abc import Generator

PAGES = {
    "challenge": (
        "Client Challenge",
        "A required part of this site couldn't load. Disable any ad blockers.",
    ),
    "notice": ("Bridge bulletin", "The posted toll for the Juniper bridge is 17 credits today."),
    "news": (
        "Field News",
        "Our reporter says the Aster study included 48 samples. This is a news story.",
    ),
    "paper": (
        "Aster study abstract",
        "Abstract. Our final analysis included 42 samples. Full paper unavailable.",
    ),
    "names": (
        "Directory",
        (
            "Mira Vale of Example College teaches music. A separate entry credits a "
            "botanist named Mira Vale at Clover Laboratory. No connection is established."
        ),
    ),
    "reference": ("Encyclopedia", "Venus is the second planet from the Sun."),
}


def address(name: str) -> str:
    """Public-looking reserved addresses, never fetched."""
    return f"https://example.org/{name}"


@contextmanager
def sources(names: list[str]) -> Generator[None]:
    """Replace the search and page transports before any service object is built."""

    def search(*_args: object, **_kwargs: object) -> list[Hit]:
        if not names:
            raise SearchUnavailableError("Search unavailable in this fixture.")
        return [Hit(PAGES[n][0], address(n), "Open for details.") for n in names]

    def read(_reader: PageReader, url: str, **_kwargs: object) -> Page:
        for name in names:
            if url == address(name):
                title, body = PAGES[name]
                return Page(url, title, body)
        raise PageError("Unavailable in this fixture.")

    def unavailable(*_args: object, **_kwargs: object) -> Never:
        raise PageError("Offline fixture")

    with ExitStack() as stack:
        # The clients patched below are Python's: the program would ask the real web.
        stack.enter_context(
            patch("jarvis_host.web.rustclients.chosen_clients", lambda _config, python: python)
        )
        stack.enter_context(patch.object(Searxng, "search", search))
        stack.enter_context(
            patch.object(Searxng, "find", lambda *_a, **_kw: Searched(search(), []))
        )
        stack.enter_context(patch.object(PageReader, "read", read))
        stack.enter_context(patch("jarvis_host.web.online.public_client", unavailable))
        yield
