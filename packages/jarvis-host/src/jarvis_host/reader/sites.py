"""Which sites one look-up may reach: the Rust program is asked, once for each (ADR 0079, 0087)."""

from __future__ import annotations

import re
import threading
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis_host.speechproc import wire
from jarvis_host.web.found import one_site

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

UNCHECKED: Final[str] = contract.TEXTS["filter"]["unchecked"]
# The program says within its own limit whether a site may be reached, also when nobody could judge.
REACHES_S: Final[float] = contract.LIMITS["look_up"]["reaches_s"] + 10

# Chrome connects to its search engine when it starts, whatever page it is to open.
_OF_CHROME: Final = "www.google.com"
_HOST: Final = re.compile(r"[A-Za-z0-9._:-]+")


def may_reach(line: wire.Wire, addresses: Sequence[str]) -> list[str]:
    """Ask the program why each address may not be reached, "" when it may.

    Raises:
        ClosedError: it did not say. Nothing is reached then.
        GarbledError: what it said is no answer to that.
    """
    line.send({"reaches": list(addresses)})
    try:
        said, _ = line.receive(REACHES_S)
    except TimeoutError as exc:
        raise wire.ClosedError from exc
    why: Any = said.get("why")
    if not isinstance(why, list) or [type(one) for one in why] != [str] * len(addresses):
        raise wire.GarbledError
    return why


class Sites:
    """Asks for one look-up, for as many of its browser's connections as wait.

    One question is under way at a time. What is asked for meanwhile goes into the next one, so a
    page that loads from twenty sites waits for two answers and not for twenty. After a question
    without an answer nothing is asked any more: a late answer would be taken for the next one's.
    """

    def __init__(self, ask: Callable[[Sequence[str]], Sequence[str]]) -> None:
        """Ask with `ask`."""
        super().__init__()
        self._ask = ask
        self._told: dict[str, str] = {}  # why not, by site
        self.waiting: dict[str, str] = {}  # an address of each site to ask about, by site
        self._named: set[str] = set()
        self._has_opened = False  # the browser went to an address that was named
        self._asks = False
        self._is_over = False
        self._changed = threading.Condition()

    def named(self, url: str) -> None:
        """Know the site of an address that the look-up named, so that it needs no question."""
        with self._changed:
            site = one_site(url)
            self._told[site] = ""
            self._named.add(site)

    def why_not(self, addresses: Sequence[str]) -> list[str]:
        """Return why each address may not be reached, or "". It waits until that is known."""
        return [self._why_not(address) for address in addresses]

    def refuse(self, host: str) -> str:
        """Return why the browser may not reach `host`, or "".

        What Chrome itself asks for before it opens the page is refused, and nobody is asked.
        """
        if not _HOST.fullmatch(host):  # in an address it could name another
            return UNCHECKED
        named = f"[{host}]" if ":" in host else host
        address = f"https://{named}/"
        with self._changed:
            if one_site(address) in self._named:
                self._has_opened = True
            elif host.lower() == _OF_CHROME and not self._has_opened:
                return UNCHECKED
        return self._why_not(address)

    def _why_not(self, address: str) -> str:
        site = one_site(address)
        if not site:
            return UNCHECKED
        with self._changed:
            if site not in self._told:
                self.waiting.setdefault(site, address)
            while site not in self._told and self._asks:
                self._changed.wait()
            if site in self._told:
                return self._told[site]
            if self._is_over:
                return UNCHECKED
            asked, self.waiting, self._asks = self.waiting, {}, True
        why = [UNCHECKED] * len(asked)
        try:
            why = list(self._ask(list(asked.values())))
        except wire.WireError:  # nobody can say yes any more
            self._is_over = True
        finally:
            with self._changed:
                self._told.update(zip(asked, why, strict=True))
                self._asks = False
                self._changed.notify_all()
        return self._told[site]
