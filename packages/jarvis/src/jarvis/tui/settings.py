"""Searchable inline settings. Return a command for the existing slash handlers to run."""

from __future__ import annotations

import threading
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.utils import get_cwidth

from jarvis.client.client import GatewayError
from jarvis.tui.console import no_color_enabled
from jarvis.tui.panels import FULL_TABS, TABS, Row, columns, lines, status_rows, tabs, usage_rows
from jarvis.tui.viewport import InlineRows, fit

if TYPE_CHECKING:
    from collections.abc import Callable

    from prompt_toolkit.formatted_text import FormattedText
    from prompt_toolkit.key_binding.key_processor import KeyPressEvent

    from jarvis.tui.footer import StatusInfo


@dataclass(frozen=True)
class PanelData:
    """One snapshot, shared by redraws until the user refreshes it."""

    usage: dict[str, object] | None = None
    details: tuple[tuple[str, str], ...] = ()
    error: str = ""


@dataclass
class Settings:
    """Keep search and selection independent of terminal dimensions."""

    status: StatusInfo
    query: str = ""
    selected: int = 0
    searching: bool = False
    tab: str = "Config"
    usage: dict[str, object] | None = None
    details: tuple[tuple[str, str], ...] = ()
    error: str = ""
    load: Callable[[str], PanelData] | None = None
    loading: bool = False
    requests: dict[str, Future[PanelData]] = field(default_factory=dict)
    offset: int = 0
    page_rows: int = field(init=False, default=1)
    last_offset: int = field(init=False, default=0)

    def matches(self) -> list[tuple[str, str, str]]:
        """List only actions already available in the running session."""
        rows = [
            ("Thinking effort", self.status.effort, "/effort"),
            ("Wake listening", self.status.voice_state, "/wake"),
            ("Model", self.status.model, "/model"),
            ("Spotify", "linked" if self.status.spotify_linked else "status", "/spotify"),
            ("Trusted folders", "view", "/trust"),
            ("Session status", "view", "/status"),
            ("Usage", "view", "/usage"),
        ]
        return [row for row in rows if self.query.casefold() in row[0].casefold()]

    def render(self, width: int, height: int) -> FormattedText:
        """Pin tabs and hints around the rows that fit at the current size."""
        roomy = height >= _FULL_HEIGHT
        rows: list[Row] = []
        if roomy:
            rows.extend([[("dim", "─" * width)], []])
        if height >= _TITLE_HEIGHT:
            rows.append(tabs(self.tab, width))
        if roomy:
            rows.append([])
        if self.tab == "Config" and height >= _SEARCH_HEIGHT:
            query = (
                fit(self.query[::-1], width - 5)[::-1] + "▏"
                if self.searching
                else "Search settings"
            )
            rows.append([("ansicyan" if self.searching else "dim", "  / " + query)])
            if roomy:
                rows.append([])
        footer = self._footer(width, height)
        room = max(1, height - len(rows) - len(footer))
        self.page_rows = room
        rows.extend(self._body(width, room))
        if self.tab != "Config" and self.last_offset > 0 and footer:
            label = f"{self.offset + 1}-{self.offset + room}/{self.last_offset + room}"
            hint = footer[-1][0][1]
            if get_cwidth(hint) + len(label) + 2 > width:
                hint = " ↑↓ r Esc"
            footer[-1] = [("", hint + "  " + label)]
        return lines(rows + footer, width, color=not no_color_enabled())

    def _body(self, width: int, room: int) -> list[Row]:
        if self.tab == "Config":
            matches = self.matches()
            start = max(0, self.selected - room + 1)
            return [
                columns(name, value + " \u203a", width, selected=i == self.selected)
                for i, (name, value, _) in enumerate(matches[start : start + room], start)
            ] or [[("dim", "  No matches")]]
        if self.loading:
            return [[("dim", f"  Loading {self.tab.lower()}…")]]
        if self.error:
            body = status_rows((("Error", self.error),), width)
        elif self.tab == "Usage":
            body = usage_rows(self.usage or {}, width, room)
        else:
            body = status_rows(self.details, width)
        self.last_offset = max(0, len(body) - room)
        self.offset = min(self.offset, self.last_offset)
        return body[self.offset : self.offset + room]

    def _footer(self, width: int, height: int) -> list[Row]:
        if height < _HINT_HEIGHT:
            return []
        if self.tab == "Config":
            hint = "↑↓ move · Enter open" if self.searching else "↑↓ move · / search · Enter open"
        else:
            hint = "↑↓ scroll · PgUp/PgDn · r refresh"
        if self.searching:
            hint = (
                "  ↑↓ move · Enter open · Esc clear"
                if width >= FULL_TABS
                else " ↑↓ Enter Esc clear"
            )
        elif width >= len(hint) + len("  ←→ tabs ·  · Esc close"):
            hint = "  ←→ tabs · " + hint + " · Esc close"
        elif width >= FULL_TABS:
            action = "/ search" if self.tab == "Config" else "r refresh"
            hint = f"  ←→ tabs · ↑↓ move · {action} · Esc"
        else:
            hint = (
                " ←→ ↑↓ r refresh Esc"
                if self.tab != "Config" and width >= len(" ←→ ↑↓ r refresh Esc")
                else " ←→  ↑↓  Esc"
            )
        return ([[]] if height >= _FULL_HEIGHT else []) + [[("", hint)]]

    def _open(self, tab: str, app: Application[str | None], *, refresh: bool = False) -> None:
        self.tab = tab
        self.offset = self.last_offset = 0
        self.searching = bool(self.query) and tab == "Config"
        self.loading = False
        if tab == "Config" or self.load is None:
            return
        load = self.load
        current = self.requests.get(tab)
        if current is None or (refresh and current.done()):
            future = self.requests[tab] = Future[PanelData]()

            def fetch() -> None:
                try:
                    data = load(tab)
                except (GatewayError, OSError, ValueError) as exc:
                    data = PanelData(error=str(exc))
                future.set_result(data)

            threading.Thread(target=fetch, daemon=True, name="jarvis-settings").start()
            current = future
        self.loading = True
        if not current.done():
            current.add_done_callback(lambda _: app.invalidate())

    def _view(self) -> FormattedText:
        if self.loading and (pending := self.requests[self.tab]).done():
            snapshot = pending.result()
            self.usage, self.details, self.error = snapshot.usage, snapshot.details, snapshot.error
            self.loading = False
        size = get_app().output.get_size()
        return self.render(size.columns, size.rows)

    def choose(self) -> str | None:
        """Open in the normal terminal buffer and remove the panel on exit."""
        keys = KeyBindings()

        self._navigation(keys)

        @keys.add("enter")
        def submit(event: KeyPressEvent) -> None:
            if self.tab == "Config" and (matches := self.matches()):
                action = matches[self.selected][2]
                if self.load and action in {"/usage", "/status"}:
                    self._open(action[1:].title(), event.app)
                else:
                    event.app.exit(result=action)

        @keys.add("escape")
        @keys.add("c-c")
        @keys.add("c-d")
        def close(event: KeyPressEvent) -> None:
            if self.searching and event.key_sequence[-1].key == Keys.Escape:
                self.query, self.selected, self.searching = "", 0, False
            else:
                event.app.exit()

        @keys.add("backspace")
        @keys.add(Keys.Any)
        def search(event: KeyPressEvent) -> None:
            self._search(event)

        panel = Window(FormattedTextControl(self._view), wrap_lines=False, always_hide_cursor=True)
        app = Application[str | None](
            layout=Layout(InlineRows([panel])), key_bindings=keys, erase_when_done=True
        )
        return app.run(pre_run=lambda: self._open(self.tab, app))

    def _navigation(self, keys: KeyBindings) -> None:
        @keys.add("up")
        @keys.add("down")
        def move(event: KeyPressEvent) -> None:
            step = 1 if event.key_sequence[-1].key == Keys.Down else -1
            if self.tab == "Config":
                self.selected = (self.selected + step) % max(1, len(self.matches()))
            else:
                self.offset = min(self.last_offset, max(0, self.offset + step))

        @keys.add("pageup")
        @keys.add("pagedown")
        @keys.add("home")
        @keys.add("end")
        def jump(event: KeyPressEvent) -> None:
            self._jump(Keys(event.key_sequence[-1].key))

        @keys.add("left")
        @keys.add("right")
        @keys.add("tab")
        @keys.add("s-tab")
        def switch(event: KeyPressEvent) -> None:
            step = -1 if event.key_sequence[-1].key in {Keys.Left, Keys.BackTab} else 1
            target = TABS[(TABS.index(self.tab) + step) % len(TABS)]
            self._open(target, event.app)

    def _jump(self, key: Keys) -> None:
        config = self.tab == "Config"
        last = max(0, len(self.matches()) - 1) if config else self.last_offset
        current = self.selected if config else self.offset
        step = max(1, self.page_rows - 1)
        target = {
            Keys.Home: 0,
            Keys.End: last,
            Keys.PageUp: current - step,
            Keys.PageDown: current + step,
        }[key]
        if config:
            self.selected = min(last, max(0, target))
        else:
            self.offset = min(last, max(0, target))

    def _search(self, event: KeyPressEvent) -> None:
        if self.tab != "Config":
            if event.data == "r":
                self._open(self.tab, event.app, refresh=True)
            return
        if event.data == "/" and not self.searching:
            self.searching = True
        elif self.searching:
            if event.key_sequence[-1].key == Keys.Backspace:
                self.query = self.query[:-1]
            elif event.data.isprintable():
                self.query += event.data
            self.selected = 0


_FULL_HEIGHT = 12
_TITLE_HEIGHT = 3
_SEARCH_HEIGHT = 4
_HINT_HEIGHT = 2
