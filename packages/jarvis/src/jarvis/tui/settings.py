"""Searchable inline settings. Return a command for the existing slash handlers to run."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl

from jarvis.tui.viewport import fit

if TYPE_CHECKING:
    from prompt_toolkit.key_binding.key_processor import KeyPressEvent

    from jarvis.tui.footer import StatusInfo


@dataclass
class Settings:
    """Keep search and selection independent of terminal dimensions."""

    status: StatusInfo
    query: str = ""
    selected: int = 0
    searching: bool = False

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
        """Fit the highlighted row first, then its surrounding navigation."""
        matches = self.matches()
        wide = width >= len("  Settings   Config   / Search   Esc Close")
        parts = FormattedText()
        if height >= _TITLE_HEIGHT:
            parts.append(("bold", "  Settings  " if wide else ""))
            parts.append(("reverse", fit(" Config ", width)))
            parts.append(("", "\n"))
        if height >= _SEARCH_HEIGHT:
            search = "/ " + (self.query + "▏" if self.searching else "Search settings")
            parts.append(("dim", fit(search, width) + "\n"))
        room = max(1, height - len([p for p in parts if p[1].endswith("\n")]) - 1)
        start = max(0, self.selected - room + 1)
        for index, (name, value, _) in enumerate(matches[start : start + room], start):
            active = index == self.selected
            column = min(40, width * 3 // 5)
            prefix = " \u276f " if active else "   "
            label = fit(prefix + name, column - 1).ljust(column)
            line = fit(label + value, width)
            parts.append(("ansicyan" if active else "", line + "\n"))
        if not matches:
            parts.append(("dim", fit("No matches", width) + "\n"))
        if height >= _HINT_HEIGHT:
            hint = (
                "↑/↓ navigate · / search · Enter open · Esc close" if wide else "↑↓  /  Enter  Esc"
            )
            parts.append(("dim", fit(hint, width)))
        return parts

    def _view(self) -> FormattedText:
        size = get_app().output.get_size()
        return self.render(size.columns, size.rows)

    def choose(self) -> str | None:
        """Open in the normal terminal buffer and remove the panel on exit."""
        keys = KeyBindings()

        @keys.add("up")
        @keys.add("down")
        def move(event: KeyPressEvent) -> None:
            step = 1 if event.key_sequence[-1].key == Keys.Down else -1
            self.selected = (self.selected + step) % max(1, len(self.matches()))

        @keys.add("enter")
        def submit(event: KeyPressEvent) -> None:
            if matches := self.matches():
                event.app.exit(result=matches[self.selected][2])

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
        app = Application[str | None](layout=Layout(panel), key_bindings=keys, erase_when_done=True)
        return app.run()

    def _search(self, event: KeyPressEvent) -> None:
        if event.data == "/" and not self.searching:
            self.searching = True
        elif self.searching:
            if event.key_sequence[-1].key == Keys.Backspace:
                self.query = self.query[:-1]
            elif event.data.isprintable():
                self.query += event.data
            self.selected = 0


_TITLE_HEIGHT = 3
_SEARCH_HEIGHT = 4
_HINT_HEIGHT = 2
