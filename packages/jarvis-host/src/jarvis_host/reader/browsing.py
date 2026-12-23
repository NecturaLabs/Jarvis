"""The headless browser of one look-up, used by nobody else and gone with it (ADR 0087)."""

from __future__ import annotations

import functools
from dataclasses import dataclass
from typing import TYPE_CHECKING

from jarvis.web.page import PageError
from jarvis_host.web.browser import CLOSE_LIMIT_S, Browser, BrowserError, PageBrowser, run_program
from jarvis_host.web.proxy import EgressProxy

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from pathlib import Path

    from jarvis.web.page import Hidden, Page
    from jarvis_host.reader.pages import Pages
    from jarvis_host.reader.sites import Sites


@dataclass(frozen=True)
class Browsing:
    """Makes the browser for each page that needs one."""

    program: str  # agent-browser's full path
    root: Path  # where a browser keeps its files until it closes
    pages: Pages

    def maker(
        self, stopped: Callable[[], bool], left: Callable[[], float] | None = None
    ) -> Callable[..., Browser]:
        """Return what makes a browser that `stopped` ends, its pages looked at in the sandbox.

        `left` says how many seconds its request still has.
        """
        return functools.partial(
            Browser,
            run=functools.partial(_run, stopped),
            hidden=functools.partial(self._hidden, stopped),
            time_left=left,
        )

    def reads(
        self,
        sites: Sites | None,
        stopped: Callable[[], bool],
        left: Callable[[], float] | None = None,
    ) -> Callable[[str], Page]:
        """Return what reads a page for one look-up in a browser of its own.

        Before the browser reaches a site other than the page's, `sites` asks. Without it nobody
        judges this look-up. The browser closes once `stopped` says that nobody waits. `left` is
        as in `maker`.
        """

        def read(url: str) -> Page:
            refuse = None
            if sites is not None:
                sites.named(url)
                refuse = sites.refuse

            def made() -> Browser:
                return self.maker(stopped, left)(
                    self.program,
                    self.root,
                    idle_close_s=CLOSE_LIMIT_S,
                    proxy=lambda: EgressProxy(refuse=refuse),
                    actions=("evaluate",),
                )

            return PageBrowser(self.program, self.root, make=made).read(url)

        return read

    def _hidden(self, stopped: Callable[[], bool], html: str, name_chars: int) -> Hidden:
        try:
            return self.pages.hidden(html, name_chars, stopped)
        except PageError as exc:
            raise BrowserError(str(exc)) from exc


def _run(  # ruff: ignore[too-many-parameters] - who waits, and what `Runner` is given
    stopped: Callable[[], bool],
    argv: Sequence[str],
    *,
    stdin: str,
    env: Mapping[str, str],
    cwd: Path,
    timeout: float,
) -> str:
    """Run agent-browser until nobody waits any more. What closes the browser runs to its end."""
    is_last = argv[-1] == "close"
    more = {} if is_last else {"stopped": stopped}
    return run_program(argv, stdin=stdin, env=env, cwd=cwd, timeout=timeout, **more)
