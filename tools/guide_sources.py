"""Synthetic, offline public-source fixtures shared by Web and the loopback gateway."""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, override
from unittest.mock import patch
from urllib.parse import urlsplit

from jarvis import contract, wording
from jarvis.operations import OperationError
from jarvis.policy import Origin
from jarvis_host.web.ops import WebOps

if TYPE_CHECKING:
    from collections.abc import Generator

_SAID = contract.WEB["said"]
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


class _Sources(WebOps):
    """The web tools with the fixture for a web. No program is asked: it would ask the real one."""

    names: tuple[str, ...] = ()

    @override
    def _said(self, name: str, args: dict[str, Any], seen: object = None) -> dict[str, Any]:
        """Answer as `jarvis-tools` words it.

        Raises:
            OperationError: the fixture has no such page, or nothing to find.
        """
        if name == "web_search":
            return self._listed(str(args["query"]))
        if name == "web_address":
            return {"text": args["admit"]}
        listed = dict(enumerate(map(address, self.names), 1))
        url = str(args.get("url") or listed.get(args.get("result", 0), ""))
        page = next((PAGES[one] for one in self.names if address(one) == url), None)
        if name != "web_read" or page is None:
            raise OperationError(_SAID["answers"]["unread"].format(why=_SAID["page"]["unread"]))
        title, text = page
        head = f"Page {title} ({urlsplit(url).hostname}):"
        return {"text": f"{head}\n{text}", "origin": Origin.WEB, "note": ""}

    def _listed(self, query: str) -> dict[str, Any]:
        if not self.names:
            raise OperationError(f"{_SAID['search']['down']}. {wording.NO_RETRY}")
        lines = [
            f"{number}. {PAGES[one][0]} (example.org)\n   {address(one)}\n   Open for details."
            for number, one in enumerate(self.names, 1)
        ]
        text = "\n".join([f"Results for {query!r}:", *lines])
        return {"text": text, "origin": Origin.WEB, "note": ""}


@contextmanager
def sources(names: list[str]) -> Generator[None]:
    """Replace the web before any service object is built."""
    made = type("_Sources", (_Sources,), {"names": tuple(names)})
    with patch("jarvis_host.web.online.WebOps", made):
        yield
