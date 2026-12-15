"""Searchable inline settings. Return a command for the existing slash handlers to run."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.utils import get_cwidth

from jarvis import config
from jarvis.client.client import GatewayError
from jarvis.client.timestamps import format_clock
from jarvis.tui.console import no_color_enabled
from jarvis.tui.frames import FrameOutput, configure_escape
from jarvis.tui.panels import TABS, Row, columns, lines, shortcuts, status_rows, tabs, usage_rows
from jarvis.tui.viewport import choice_height, choice_layout, fit, input_style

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
    editing: str = ""
    parent_index: int = 0
    choices: list[tuple[str, str, str]] = field(default_factory=list)
    selected: int = 0
    searching: bool = False
    tab: str = "Config"
    heading: bool = False
    usage: dict[str, object] | None = None
    details: tuple[tuple[str, str], ...] = ()
    error: str = ""
    load: Callable[[str], PanelData] | None = None
    loading: bool = False
    requests: dict[str, Future[PanelData]] = field(default_factory=dict)
    offset: int = 0
    clock_tick: asyncio.TimerHandle | None = field(init=False, default=None)
    page_rows: int = field(init=False, default=1)
    last_offset: int = field(init=False, default=0)

    def matches(self) -> list[tuple[str, str, str]]:
        """List only actions already available in the running session."""
        if self.editing == "Time format":
            now = datetime.now().astimezone()
            return [
                (f"{label} ({format_clock(now, mode)})", hint, action)
                for (label, hint, action), mode in zip(self.choices, ("12h", "24h"), strict=True)
            ]
        if self.editing:
            return self.choices
        rows = [
            ("Thinking effort", self.status.effort, "/effort"),
            ("Wake listening", self.status.voice_state, "/wake"),
            ("Model", self.status.model, "/model"),
            ("Time format", self.status.time_format, "/time-format"),
            ("Enter while working", self.status.while_working, "/followups"),
            ("Spotify", "linked" if self.status.spotify_linked else "status", "/spotify"),
            ("Trusted folders", "view", "/trust"),
            ("Session status", "view", "/status"),
            ("Usage", "view", "/usage"),
        ]
        return [row for row in rows if self.query.casefold() in row[0].casefold()]

    def _edit(self, name: str, command: str) -> bool:
        if command == "/effort":
            values = [(value, value) for value in config.EFFORTS]
            current = self.status.effort
        elif command == "/time-format":
            values = [("12h", "12-hour"), ("24h", "24-hour")]
            current = self.status.time_format
        elif command == "/followups":
            values = [("steer", "Steer this turn"), ("queue", "Queue for the next turn")]
            current = self.status.while_working
        elif command == "/wake":
            values = [("off", "Off"), ("on", "On")]
            current = "off" if self.status.voice_state == "off" else "on"
        elif command == "/spotify":
            values = [("status", "Check connection")]
            values.append(
                ("logout", "Disconnect Spotify")
                if self.status.spotify_linked
                else ("login", "Connect Spotify")
            )
            current = ""
        else:
            return False
        self.editing, self.parent_index = name, self.selected
        self.choices = [
            (label, "Current" if value == current else "", f"{command} {value}")
            for value, label in values
        ]
        self.selected = next((i for i, (value, _) in enumerate(values) if value == current), 0)
        return True

    def _back(self) -> None:
        if self.editing:
            self.selected, self.editing = self.parent_index, ""
            self.choices.clear()

    def _search_box(self, width: int, height: int) -> list[Row]:
        size = min(40, max(0, width - 4))
        room = max(0, size - 6)
        query = (
            fit(self.query[::-1], room - 1)[::-1] + "▏"
            if self.searching
            else fit("Search settings", room)
        )
        edge = "ansicyan" if self.searching else "dim"
        field = [
            (edge, "  │ "),
            ("nodim", "/ "),
            ("nodim" if self.searching else "dim", query),
            (edge, " " * (room - get_cwidth(query)) + " │"),
        ]
        if height < _BOX_HEIGHT:
            return [field]
        bar = "─" * (size - 2)
        return [[(edge, "  ╭" + bar + "╮")], field, [(edge, "  ╰" + bar + "╯")]]

    def _header(self, width: int, height: int) -> list[Row]:
        roomy = height >= _FULL_HEIGHT
        rows: list[Row] = [[]] if roomy else []
        if height == _TITLE_HEIGHT and self.searching and not self.editing and not self.heading:
            rows.extend(self._search_box(width, height))
        elif height >= _TITLE_HEIGHT:
            rows.append(tabs(self.tab, width, focused=self.heading))
        if self.tab == "Config" and not self.editing and height >= _SEARCH_HEIGHT:
            rows.extend(self._search_box(width, height))
        else:
            if roomy:
                rows.append([])
            if self.editing and height >= _SEARCH_HEIGHT:
                rows.append([("bold", "  " + self.editing)])
                if roomy:
                    rows.append([])
        return rows

    def render(self, width: int, height: int) -> FormattedText:
        """Pin tabs and hints around the rows that fit at the current size."""
        roomy = height >= _FULL_HEIGHT
        rows = self._header(width, height)
        footer: list[Row] = [[]] if roomy else []
        if height >= _HINT_HEIGHT:
            footer.append([])
        room = max(1, height - len(rows) - len(footer))
        self.page_rows = room
        rows.extend(self._body(width, room))
        if footer:
            label = ""
            if self.tab != "Config" and self.last_offset > 0:
                label = f"{self.offset + 1}-{self.offset + room}/{self.last_offset + room}"
            footer[-1] = shortcuts(self._keys(), width, label)
        return lines(rows + footer, width, color=not no_color_enabled())

    def _body(self, width: int, room: int) -> list[Row]:
        if self.tab == "Config":
            matches = self.matches()
            start = max(0, self.selected - room + 1)
            return [
                columns(
                    name,
                    value if self.editing else value + " \u203a",
                    width,
                    selected=not self.heading and i == self.selected,
                )
                for i, (name, value, _) in enumerate(matches[start : start + room], start)
            ] or [[("dim", "  No matches")]]
        if self.loading:
            return [[("dim", f"  Loading {self.tab.lower()}…")]]
        if self.error:
            body = status_rows((("Error", self.error),), width)
        elif self.tab == "Usage":
            body = usage_rows(self.usage or {}, width, room, self.status.time_format)
        else:
            body = status_rows(self.details, width)
        self.last_offset = max(0, len(body) - room)
        self.offset = min(self.offset, self.last_offset)
        return body[self.offset : self.offset + room]

    def _keys(self) -> list[tuple[str, str]]:
        if self.heading:
            actions = [("←→", "section"), ("↓", "items"), ("ENTER", "open")]
            if self.tab != "Config":
                actions.append(("R", "refresh"))
            return [*actions, ("ESC", "close")]
        if self.editing:
            return [("↑↓", "move"), ("ENTER", "select"), ("←", "back")]
        if self.tab != "Config":
            return [("←→", "sections"), ("↑↓", "scroll"), ("R", "refresh"), ("ESC", "close")]
        actions = [("↑↓", "move"), ("→", "open"), ("ENTER", "select")]
        if not self.searching:
            actions.append(("/", "search"))
        actions.append(("ESC", "clear" if self.searching else "close"))
        return actions

    def _open(self, tab: str, app: Application[str | None], *, refresh: bool = False) -> None:
        self._back()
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
        if self.clock_tick:
            self.clock_tick.cancel()
        if self.editing == "Time format":
            # Redraw at the next local minute without polling the closed or idle panel.
            self.clock_tick = asyncio.get_running_loop().call_later(
                60 - time.time() % 60, get_app().invalidate
            )
        if self.loading and (pending := self.requests[self.tab]).done():
            snapshot = pending.result()
            self.usage, self.details, self.error = snapshot.usage, snapshot.details, snapshot.error
            self.loading = False
        size = get_app().output.get_size()
        return self.render(size.columns, choice_height(size.rows))

    def choose(self) -> str | None:
        """Open in the normal terminal buffer and remove the panel on exit."""
        keys = KeyBindings()

        keys.add("enter")(self._submit)
        self._navigation(keys)

        @keys.add("escape")
        @keys.add("c-c")
        @keys.add("c-d")
        def close(event: KeyPressEvent) -> None:
            if self.editing and event.key_sequence[-1].key == Keys.Escape:
                self._back()
            elif self.searching and event.key_sequence[-1].key == Keys.Escape:
                self.query, self.selected, self.searching = "", 0, False
            else:
                event.app.exit()

        @keys.add("backspace")
        @keys.add(Keys.Any)
        def search(event: KeyPressEvent) -> None:
            if not self.editing:
                self._search(event)

        panel = Window(FormattedTextControl(self._view), wrap_lines=False, always_hide_cursor=True)
        app = Application[str | None](
            layout=choice_layout(panel, self.status, settings=True),
            mouse_support=isinstance(get_app().output, FrameOutput),
            style=input_style(),
            key_bindings=keys,
            erase_when_done=True,
        )
        configure_escape(app)
        try:
            return app.run(pre_run=lambda: self._open(self.tab, app))
        finally:
            if self.clock_tick:
                self.clock_tick.cancel()
                self.clock_tick = None

    def _submit(self, event: KeyPressEvent) -> None:
        if self.heading:
            self.heading = False
            return
        if self.tab == "Config" and (matches := self.matches()):
            name, _, action = matches[self.selected]
            if self._edit(name, action):
                return
            if self.load and action in {"/usage", "/status"}:
                self.heading = True
                self._open(action[1:].title(), event.app)
            else:
                event.app.exit(result=action)

    def _navigation(self, keys: KeyBindings) -> None:
        @keys.add("up")
        @keys.add("down")
        def move(event: KeyPressEvent) -> None:
            step = 1 if event.key_sequence[-1].key == Keys.Down else -1
            self._move(step)

        @keys.add("pageup")
        @keys.add("pagedown")
        @keys.add("home")
        @keys.add("end")
        def jump(event: KeyPressEvent) -> None:
            self._jump(Keys(event.key_sequence[-1].key))

        @keys.add("left")
        @keys.add("right")
        def switch(event: KeyPressEvent) -> None:
            key = event.key_sequence[-1].key
            if self.tab == "Config" and not self.heading:
                if self.editing:
                    if key == Keys.Left:
                        self._back()
                elif key == Keys.Right:
                    self._submit(event)
                else:
                    self.heading = True
                return
            step = -1 if key == Keys.Left else 1
            target = TABS[(TABS.index(self.tab) + step) % len(TABS)]
            self.heading = True
            self._open(target, event.app)

    def _move(self, step: int) -> None:
        if self.heading:
            if step > 0:
                self.heading = False
            return
        position = self.selected if self.tab == "Config" else self.offset
        if step < 0 and not position and not self.editing:
            self.heading = True
        elif self.tab == "Config":
            count = max(1, len(self.matches()))
            self.selected = (self.selected + step) % count
        else:
            self.offset = min(self.last_offset, max(0, self.offset + step))

    def _jump(self, key: Keys) -> None:
        self.heading = False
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
            if event.data in {"r", "R"}:
                self._open(self.tab, event.app, refresh=True)
            return
        if event.data == "/" and not self.searching:
            self.heading = False
            self.searching = True
        elif self.searching:
            self.heading = False
            if event.key_sequence[-1].key == Keys.Backspace:
                self.query = self.query[:-1]
            elif event.data.isprintable():
                self.query += event.data
            self.selected = 0


_BOX_HEIGHT = 7
_FULL_HEIGHT = 12
_TITLE_HEIGHT = 3
_SEARCH_HEIGHT = 4
_HINT_HEIGHT = 2
