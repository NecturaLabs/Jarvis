"""What the chat window's footer and toolbar read, and the voice service's announcements."""

import contextlib
import logging
import threading
from typing import TYPE_CHECKING

from textual.css.query import NoMatches

from jarvis import announce
from jarvis.chat.feed import ChatFeed
from jarvis.media import download

if TYPE_CHECKING:
    from jarvis.chat.project import Project
    from jarvis.sysinfo import Stats

log = logging.getLogger(__name__)


ANNOUNCEMENTS_RETRY_S = 10.0  # how long to wait before looking again for the voice service


class ChatStatus(ChatFeed):
    """Reads the voice service, the model, the mode and the PC's load for the footer and toolbar."""

    def _follow_announcements(self) -> None:
        """Show what the voice service announces, on a thread of its own, until the window ends.

        How a download this window started ended is shown the same way (`media_download`).
        """
        download.SHARED.speak_with(lambda line: self._from_worker(self._note, f"Jarvis: {line}"))
        follow = self._services.announcements
        if follow is None:
            return

        def watch() -> None:
            while not self._announce_stop.is_set():
                try:
                    feed = follow()
                except OSError:
                    feed = None
                if feed is not None:
                    self._announce_feed = feed
                    try:
                        for item in feed:
                            self._from_worker(self._note, f"Jarvis: {announce.written(item)}")
                    except OSError, ValueError:
                        log.info("the announcements stopped", exc_info=True)
                    finally:
                        self._announce_feed = None
                        feed.close()
                self._announce_stop.wait(ANNOUNCEMENTS_RETRY_S)

        threading.Thread(target=watch, name="jarvis-chat-announcements", daemon=True).start()

    def _refresh_status(self) -> None:
        self.run_worker(self._read_status, thread=True, group="status", exclusive=True)

    def _read_status(self) -> None:
        try:
            line = self._services.status()
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - a status that fails says so
            line = f"status unknown: {type(exc).__name__}"
        self._from_worker(self._set_status, line)

    def _set_status(self, line: str) -> None:
        self._status = line
        self._tick()

    def _refresh_stats(self) -> None:
        if self._services.stats is not None and self._settings.toolbar:
            self.run_worker(self._read_stats, thread=True, group="stats", exclusive=True)
        else:
            with contextlib.suppress(NoMatches):  # a timer's call, as the window closes
                self._draw_toolbar()

    def _refresh_identity(self) -> None:
        """Read the footer's identity again now: a mode switch, a new effort or setting shows."""
        self._identity_read += 1
        read = self._identity_read
        self.run_worker(
            lambda: self._read_identity(read), thread=True, group="identity", exclusive=True
        )

    def _read_identity(self, read: int) -> None:
        """Read the mode, its model's name, its effort and, in coding mode, the project.

        Slow, so off the window's thread. The model is shown before the project is read, and what
        cannot be read stays as it was. A read that a newer one overtook (a switch while it ran)
        shows nothing.
        """
        known, named = self._who
        try:
            mode = self._services.mode()
        except Exception:
            log.debug("the mode could not be read for the footer", exc_info=True)
            mode = known
        try:
            choices = self._services.model_choices() if self._services.model_choices else {}
            name = choices.get(mode, ("", ""))[0]
        except Exception:
            log.debug("the models could not be read for the footer", exc_info=True)
            name = named if mode == known else ""
        effort = self._read_effort(mode)
        self._from_worker(self._set_who, read, (mode, name), effort)
        project = None
        wanted = mode == "coding" and self._settings.project_line
        if wanted and self._services.project is not None:
            try:
                project = self._services.project()
            except Exception:
                log.debug("the project could not be read for the footer", exc_info=True)
                return
        self._from_worker(self._set_project, read, project)

    def _read_effort(self, mode: str) -> str:
        """Return the effort the next request in `mode` starts at ("" when it cannot be read)."""
        effort = self._services.effort
        if effort is None:
            return self._settings.thinking
        try:
            return effort(mode, self._settings)
        except Exception:
            log.debug("the effort could not be read for the footer", exc_info=True)
            return ""

    def _set_who(self, read: int, who: tuple[str, str], effort: str) -> None:
        if read != self._identity_read:
            return  # a newer read is on its way
        self._who, self._effort = who, effort
        if who[0] != "coding":
            self._project = None  # the project is coding mode's alone
        self._tick()

    def _set_project(self, read: int, project: Project | None) -> None:
        if read != self._identity_read:
            return
        self._project = project
        self._tick()

    def _read_stats(self) -> None:
        sample = self._services.stats
        if sample is None:
            return
        try:
            stats = sample()
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - the toolbar leaves the figures out
            stats = None
        self._from_worker(self._set_stats, stats)

    def _set_stats(self, stats: Stats | None) -> None:
        self._stats = stats
        self._draw_toolbar()

    def on_resize(self) -> None:
        """Fit the footer and the toolbar to the new width."""
        self._tick()
        self._draw_toolbar()
        self._draw_todos()
