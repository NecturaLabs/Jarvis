"""The chat window's `/config` panel and the setters of the chat's own settings."""

from typing import TYPE_CHECKING

from textual import on

from jarvis.chat import commands
from jarvis.chat.configrows import SECTIONS, SETTINGS, SHARED_ROW
from jarvis.chat.settings import (
    NEXT_CHAT,
    NEXT_CHAT_AND_ON_CLOSE,
    NOW,
    ON_CLOSE,
    TOOL_ROW,
    TOOLS,
    Pending,
    Row,
    Section,
    SettingsPanel,
    tool_rows,
)
from jarvis.chat.status import ChatStatus
from jarvis.chat.widgets import Chain, Entry
from jarvis.cli.shared import PC_AUDIO_SETTING
from jarvis.config import ChatConfig

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.chat.services import SharedSetting
    from jarvis.toolswitch import ToolSetting


VERBOSITY_ABOUT = {
    "replies": "requests and replies only",
    "steps": "every step and its result",
    "everything": "every step, model call and detail",
}


class ChatConfigure(ChatStatus):
    """Opens, fills and closes `/config`, and changes and saves the settings it shows."""

    def _set_verbosity(self, level: str) -> None:
        self._settings = self._settings.model_copy(update={"verbosity": level})
        self._apply_verbosity()
        self._save_settings()
        self.notify(f"Showing {VERBOSITY_ABOUT[level]}", timeout=2)

    def _apply_verbosity(self) -> None:
        level = self._settings.verbosity
        self.screen.set_class(level == "steps", "-steps")
        self.screen.set_class(level == "everything", "-everything")
        for row in self.query(".entry").results(Entry):
            row.fit()
        for chain in self.query(Chain):
            chain.fit()
        self._tick()

    def _set_format(self, chosen: str) -> None:
        """Make `chosen` how replies are written: saved, and the model's from its next request."""
        self._settings = ChatConfig.model_validate(
            self._settings.model_dump() | {"response_format": chosen}
        )
        render = self._services.system_prompt
        if self._session is not None and render is not None:
            self._session.set_system(render(self._settings))
        self._save_settings()

    def _effort_line(self) -> str:
        now, ceiling = self._settings.thinking, self._settings.thinking_max
        if ceiling == now:
            return f"Thinking effort: {now}."
        return f"Thinking effort: {now}; the model may raise it up to {ceiling} for a hard request."

    def _set_effort(self, level: str) -> None:
        """Make `level` the chat's thinking effort: saved, and the agent's from its next request.

        A ceiling below it is raised to it, as the config requires.
        """
        efforts = commands.EFFORT_LEVELS
        ceiling = self._settings.thinking_max
        if efforts.index(ceiling) < efforts.index(level):
            ceiling = level
        self._settings = ChatConfig.model_validate(
            self._settings.model_dump() | {"thinking": level, "thinking_max": ceiling}
        )
        if self._session is not None:
            self._session.set_thinking(self._settings)
        self._save_settings()

    def _open_settings(self) -> None:
        """Open the settings screen in the transcript's place, on its first setting."""
        self._pending = None
        panel = self.query_one("#settings", SettingsPanel)
        panel.open()
        self._fill_settings()
        self.query_one("#stage").display = False
        panel.display = True
        self._sync_panels()
        self._draw_todos()
        panel.options.focus()
        self._tick()

    def _sections(self) -> list[Section]:
        """Return the settings by tab: the chat's own first, then Jarvis's, then the tools."""
        chat = tuple(
            Row(
                setting.key,
                setting.label,
                setting.about,
                setting.values,
                getattr(self._settings, setting.key),
                NOW if setting.live else NEXT_CHAT,
                unit=setting.unit,
                zero=setting.zero,
            )
            for setting in SETTINGS
        )
        sections = [Section("Chat", chat)]
        shared = self._shared()
        for title in SECTIONS:
            rows = tuple(
                Row(
                    f"{SHARED_ROW}{item.key}",
                    item.label,
                    item.about,
                    item.values,
                    item.value,
                    NOW
                    if item.key == PC_AUDIO_SETTING
                    else NEXT_CHAT_AND_ON_CLOSE
                    if item.text
                    else ON_CLOSE,
                    risky=item.risky,
                    unit=item.unit,
                    zero=item.zero,
                    edit=item.text,
                )
                for item in shared
                if item.section == title
            )
            if title == "Chat":
                sections[0] = Section("Chat", chat + rows)
            elif rows:
                sections.append(Section(title, rows))
        tools = self._read_tools(quiet=True)
        if tools is not None:
            sections.append(Section(TOOLS, tool_rows(tools)))
        return sections

    def _fill_settings(self, highlighted: str | None = None) -> None:
        panel = self.query_one("#settings", SettingsPanel)
        panel.show(self._sections(), highlighted, self._pending, restart=self._changed_jarvis)

    def _read_tools(self, *, quiet: bool = False) -> list[ToolSetting] | None:
        read = self._services.tools
        if read is None:
            return None
        try:
            return read()
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - the window stays open
            if not quiet:
                self.notify(f"Couldn't read the tools: {type(exc).__name__}", severity="warning")
            return None

    def _change_tool(self, name: str, by: int = 1) -> None:
        move = self._services.next_tool_setting
        if move is None:
            return
        try:
            move(name, by)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - the setting stays as it was
            self.notify(f"Couldn't change {name}: {exc}", severity="warning")
            return
        self._changed_jarvis = True
        self._fill_settings(f"{TOOL_ROW}{name}")

    def _close_settings(self) -> None:
        apply = self._services.apply
        if self._changed_jarvis and apply is not None:
            self._changed_jarvis = False
            self.notify("Restarting the voice service to take the changes")
            self.run_worker(lambda: self._apply(apply), thread=True, group="apply")
        self._pending = None
        self.query_one("#settings").display = False
        self.query_one("#stage").display = True
        self._sync_panels()
        self._draw_todos()
        self._focus_main()
        self._tick()
        self.call_after_refresh(self._follow_down)

    def _apply(self, apply: Callable[[], str | None]) -> None:
        """Restart the voice service on a worker, never blocking the window; say if it failed."""
        try:
            said = apply()
            if said:
                self._from_worker(self._note, said)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - shown in the window, never raised
            self._from_worker(self._note, f"Settings saved, but {exc}", "warn")

    def _shared(self) -> list[SharedSetting]:
        read = self._services.shared
        if read is None:
            return []
        try:
            return read()
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - the window stays open
            self.notify(
                f"Couldn't read Jarvis's settings: {type(exc).__name__}", severity="warning"
            )
            return []

    def _step_setting(
        self, key: str, by: int, chosen: object = None, *, picked: bool = False
    ) -> None:
        """Move one setting's value `by` places (1 on, -1 back), or to `chosen` from a list.

        A risky setting is turned on only by a second step to the same value once the footer has
        said what it means; a step to another value asks about that one instead, and any other
        key, or Esc, leaves it off. Enter on a setting that asked takes the value it asked about.
        """
        if key.startswith(TOOL_ROW):
            self._change_tool(key.removeprefix(TOOL_ROW), by or 1)
            return
        row = self._row(key)
        if row is None:
            return
        asked = self._pending
        if asked is not None and asked.key == key and not picked and by == 0:
            following, by = asked.value, asked.by
        else:
            following = chosen if picked else row.step(by)
        if row.turns_on(following) and (
            asked is None
            or (asked.key, asked.value) != (key, following)
            or (asked.by == 0 and by != 0)  # a picked value is confirmed by Enter alone
        ):
            self._pending = Pending(key, following, by)
            self._fill_settings(key)
            return
        self._pending = None
        if following == row.value:
            self._fill_settings(key)
            return
        if key.startswith(SHARED_ROW):
            failed = self._change_shared(key.removeprefix(SHARED_ROW), following)
            if failed:
                self.notify(f"Couldn't change it: {failed}", severity="warning")
        else:
            self._change_setting(key, following)
        self._fill_settings(key)

    def _row(self, key: str) -> Row | None:
        panel = self.query_one("#settings", SettingsPanel)
        return next((r for s in panel.sections for r in s.rows if r.id == key), None)

    def _change_shared(self, key: str, value: object) -> str:
        """Save one of Jarvis's own settings; return why it was refused, else "" if it is saved."""
        change = self._services.set_shared
        if change is None:
            return ""
        try:
            change(key, value)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - the setting stays as it was
            return str(exc) or type(exc).__name__
        if key != PC_AUDIO_SETTING:
            self._changed_jarvis = True
        return ""

    def _change_setting(self, key: str, value: object) -> None:
        if key == "thinking":
            self._set_effort(str(value))
            return
        if key == "response_format":
            self._set_format(str(value))
            return
        if key == "ask_timeout_s" and self._services.questions is not None:
            self._services.questions.timeout_s = float(str(value))  # the next question's
        self._settings = self._settings.model_copy(update={key: value})
        if key == "verbosity":
            self._apply_verbosity()
        if key == "toolbar":
            self.query_one("#toolbar").display = bool(value)
            self._refresh_stats()
        self._save_settings()

    def _save_settings(self) -> None:
        save = self._services.save_settings
        if save is not None:
            try:
                save(self._settings)
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - the change still holds for now
                self.notify(f"Couldn't save the setting: {type(exc).__name__}", severity="warning")
        self._refresh_identity()  # an effort or project setting shows at once

    @on(SettingsPanel.Stepped)
    def _settings_stepped(self, event: SettingsPanel.Stepped) -> None:
        """← → on a setting."""
        self._step_setting(event.row_id, event.by)

    @on(SettingsPanel.Activated)
    def _settings_activated(self, event: SettingsPanel.Activated) -> None:
        """Enter or space on a setting, or a value picked from its list."""
        if event.picked:
            self._step_setting(event.row_id, 0, event.value, picked=True)
        else:
            row = self._row(event.row_id)
            self._step_setting(event.row_id, 1 if row is not None and row.toggle else 0)

    @on(SettingsPanel.Edited)
    def _settings_edited(self, event: SettingsPanel.Edited) -> None:
        """Enter on a text setting: saved if it changed and is accepted, else the field says why."""
        panel = self.query_one("#settings", SettingsPanel)
        row = self._row(event.row_id)
        if row is None or event.text == str(row.value):
            panel.escape()  # nothing to save: the field closes
            return
        failed = self._change_shared(event.row_id.removeprefix(SHARED_ROW), event.text)
        if failed:
            panel.refuse(failed)
        else:
            self._fill_settings(event.row_id)  # the list again, with the field closed

    @on(SettingsPanel.Redrawn)
    def _settings_redrawn(self) -> None:
        """The screen's keys may have changed, and the hint line says which work."""
        self._tick()

    @on(SettingsPanel.Moved)
    def _settings_moved(self, event: SettingsPanel.Moved) -> None:
        """Moving off a risky setting that asked to be turned on leaves it off."""
        pending = self._pending
        if pending is not None and pending.key != event.row_id:
            self._pending = None
            self._fill_settings(event.row_id or pending.key)
