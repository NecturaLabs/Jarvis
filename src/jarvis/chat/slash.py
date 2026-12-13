"""The chat window's slash commands."""

from datetime import datetime
from typing import TYPE_CHECKING

from rich.table import Table
from rich.text import Text
from textual.containers import VerticalScroll
from textual.widgets import Static

from jarvis.acpstore import ForgetError, forget_kept
from jarvis.chat import commands
from jarvis.chat.commands import FORMATS, VERBOSITY
from jarvis.chat.configure import VERBOSITY_ABOUT
from jarvis.chat.prompt import ChatPrompt
from jarvis.chat.widgets import meter, tokens_short
from jarvis.config import ConfigError
from jarvis.paths import (
    acp_sessions_dir,
    chat_conversation_file,
    conversation_file,
    logs_dir,
    state_dir,
    transcripts_dir,
    voice_library_dir,
)
from jarvis.privacy import forget_logs, forget_transcripts, forget_voice_library
from jarvis.statefile import set_aside_copies

if TYPE_CHECKING:
    from collections.abc import Callable

    from rich.console import RenderableType

    from jarvis.chat.archive import Archived


MAX_RESUME_LISTED = 15


RESUME_HINT = "/resume NUMBER continues one; /rename names this one; /forget all deletes them."


SHORTCUTS = (
    ("enter", "send"),
    ("shift+enter", "new line (or \\ then enter)"),
    ("esc", "stop the request, or close a menu"),
    ("↑ ↓", "earlier requests"),
    ("/", "commands, tab completes"),
    ("ctrl+v", "paste text or a picture"),
    ("ctrl+o", "show more or less of the work"),
    ("ctrl+t", "fold or open the todo list"),
    ("end", "from the end of a line, down to the newest entry"),
    ("ctrl+l", "redraw"),
    ("ctrl+c", "clear the input; twice to leave"),
)


def _forget_transcripts(_folder: object) -> int:
    """Delete the session transcripts; in live the sandbox's too, whatever the folder (ADR 0043)."""
    return forget_transcripts()


def _count(number: int, noun: str) -> str:
    """Return `3 sessions`, `1 session`."""
    return f"{number} {noun}{'' if number == 1 else 's'}"


class ChatSlash(ChatPrompt):
    """Runs the slash commands typed in the input."""

    def _command(self, text: str) -> None:
        head, _, argument = text.partition(" ")
        command = commands.find(head)
        if command is None:
            self._note(f"No command {head}; / lists them.", "warn")
            return
        handlers: dict[str, Callable[[str], None]] = {
            "/help": lambda _a: self._help(),
            "/clear": lambda _a: self._clear(),
            "/compact": lambda _a: self._compact(),
            "/context": lambda _a: self._context_note(),
            "/verbosity": self._verbosity_command,
            "/effort": self._effort_command,
            "/model": self._model_command,
            "/format": self._format_command,
            "/resume": self._resume_command,
            "/rename": self._rename_command,
            "/forget": self._forget_command,
            "/config": lambda _a: self._open_settings(),
            "/status": lambda _a: self._status_note(),
            "/usage": lambda _a: self._usage_note(),
            "/copy": lambda _a: self._copy(),
            "/export": lambda _a: self._export(),
            "/image": self._image_command,
            "/exit": lambda _a: self.exit(),
        }
        try:
            handlers[command.name](argument.strip())
        except ConfigError as exc:
            # A command that reads the settings file meets one it cannot read: one written for
            # a newer Jarvis while this window stayed open, or a bad edit. The chat stays open.
            reason = str(exc).splitlines()[0]
            self._note(
                f"{command.name} could not read the settings ({reason}). If Jarvis was just "
                "updated, reopen this chat; otherwise run jarvis doctor.",
                "warn",
            )

    def _help(self) -> None:
        grid = Table.grid(padding=(0, 2))
        grid.add_column(no_wrap=True)
        grid.add_column()
        for command in commands.COMMANDS:
            grid.add_row(
                Text(f"{command.name} {command.hint}".strip(), style="bold"),
                Text(command.about, style="bright_black"),
            )
        grid.add_row("", "")
        for key, about in SHORTCUTS:
            grid.add_row(Text(key, style="bold"), Text(about, style="bright_black"))
        self._note(
            self._panel(
                "Commands",
                grid,
                "Type a request as you would say it. What you say to Jarvis out loud shows here "
                "too.",
            )
        )

    def _clear(self) -> None:
        if self._work is not None:
            self._note("Wait for the request to finish, or press esc to stop it.", "warn")
            return
        self._poll()  # the log's last events belong to the conversation that ends here
        self._archive_now()
        if self._services.archive is not None:
            self._services.archive.start()
        self._forget_here()
        self._note("Started a new conversation.")
        self._draw_toolbar()

    def _forget_here(self) -> None:
        """Forget the conversation in the window and the agent's memory; start a new one."""
        if self._session is not None:
            self._session.forget()
        transcript = self.query_one("#transcript", VerticalScroll)
        for child in list(transcript.children)[1:]:
            child.remove()
        self._exchanges = []
        self._picture_number = 0
        self._input().set_text("")
        self.query_one("#welcome", Static).update(self._welcome())

    def _compact(self) -> None:
        session = self._session
        if session is None:
            self._note(f"Typed requests are off: {self._unavailable}", "warn")
            return
        if not self._start("Compacting the conversation"):
            return
        work = self._work

        def run() -> None:
            folded = False
            if work is not None:
                work.began = True
            try:
                folded = session.compact(everything=True)
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - shown in the window
                self._from_worker(self._note, f"Couldn't compact: {type(exc).__name__}", "error")
            else:
                note = (
                    "Compacted the conversation into a summary."
                    if folded
                    else "Nothing to compact yet, or the model couldn't summarize it."
                )
                self._from_worker(self._note, note)
            finally:
                self._ran(work, changed=folded)  # the summary is the conversation now
                if work is not None and work.archive:
                    self._from_worker(self._archive_now)
                self._finish(work)

        self.run_worker(run, thread=True, group="request")

    def _context_note(self) -> None:
        if self._session is None:
            self._note(f"Typed requests are off: {self._unavailable}", "warn")
            return
        use = self._session.context_use()
        memory = self._session.memory
        free = max(0, use.window - use.fixed - use.memory)
        grid = Table.grid(padding=(0, 2))
        grid.add_column(no_wrap=True)
        grid.add_column(no_wrap=True, justify="right")
        grid.add_column()
        grid.add_row(
            meter(use.used / use.window if use.window else 0, 20),
            Text(f"{tokens_short(use.used)}/{tokens_short(use.window)}", style="bold"),
            Text(f"{round(100 * use.used / use.window) if use.window else 0}% used", "dim"),
        )
        grid.add_row(Text("prompt and tools"), Text(tokens_short(use.fixed)), Text(""))
        summary = " and a summary" if memory.summary else ""
        grid.add_row(
            Text("conversation"),
            Text(tokens_short(use.memory)),
            Text(
                f"{use.turns} turn{'' if use.turns == 1 else 's'}{summary}; compacts past "
                f"{tokens_short(use.memory_budget)}",
                style="bright_black",
            ),
        )
        grid.add_row(Text("free"), Text(tokens_short(free)), Text(""))
        self._note(self._panel("Context", grid, "/compact summarizes now; /clear starts anew."))

    def _verbosity_command(self, argument: str) -> None:
        argument = argument.lower()
        if argument in VERBOSITY:
            self._set_verbosity(argument)
        elif argument:
            self._note(f"Verbosity is one of {', '.join(VERBOSITY)}.", "warn")
        else:
            level = self._settings.verbosity
            self._note(f"Showing {VERBOSITY_ABOUT[level]} ({level}). ctrl+o changes it.")

    def _effort_command(self, argument: str) -> None:
        """Show how hard the model thinks, or set it for the requests from now on."""
        if not argument:
            self._note(self._effort_line())
            return
        level = argument.lower()
        if level not in commands.EFFORT_LEVELS:
            self._note(f"No effort {argument}; it is none, low, medium or high.", "warn")
            return
        self._set_effort(level)
        self._note(f"{self._effort_line()} From the next request on.")

    def _model_command(self, argument: str) -> None:
        """Show the mode and each mode's model, or switch between normal and coding mode.

        A switch may restart the model server and load another model, so it runs like a request:
        not beside one, and with its working line.
        """
        report, switch = self._services.model_report, self._services.switch_model
        if report is None or switch is None:
            self._note("This chat cannot switch the model.", "warn")
            return
        if not argument:
            self._note("\n".join(report()))
            return
        mode = argument.lower()
        if mode not in commands.MODES:
            self._note(f"No mode {argument}; it is normal or coding.", "warn")
            return
        if not self._start(f"Switching to {mode} mode"):
            return
        work = self._work

        def run() -> None:
            try:
                # Esc, or closing the window, while the switch waits for its locks cancels it.
                line = switch(
                    mode,
                    lambda said: self._from_worker(self._note, said),
                    lambda: not (self._closing or work is None or work.stop.is_set()),
                )
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - shown in the window
                self._from_worker(self._note, f"Couldn't switch: {type(exc).__name__}", "error")
            else:
                stopped = not line and work is not None and work.stop.is_set()
                self._from_worker(self._note, "Stopped." if stopped else line)
            finally:
                self._finish(work)
                self._from_worker(self._refresh_identity)  # the new mode and its effort, at once

        self.run_worker(run, thread=True, group="request")

    def _resume_command(self, argument: str) -> None:
        """List the archived conversations, or continue the one numbered `argument`."""
        archive = self._services.archive
        if archive is None or self._session is None:
            self._note("The archive is off (chat.archive_keep is 0).", "warn")
            return
        if self._work is not None:
            self._note("Wait for the request to finish, or press esc to stop it.", "warn")
            return
        self._poll()  # the log's last events belong to the conversation left here
        self._archive_now()
        kept = [a for a in archive.listed() if a.id != archive.current]
        if not argument:
            self._note(
                self._panel("Earlier conversations", self._archived_table(kept), RESUME_HINT)
            )
            return
        chosen = next((a for a in kept if argument in {a.id, a.name}), None)
        if chosen is None and argument.isdigit() and 0 < int(argument) <= len(kept):
            chosen = kept[int(argument) - 1]
        if chosen is None:
            self._note(f"No earlier conversation {argument}; /resume lists them.", "warn")
            return
        if not archive.resume(chosen.id, self._session.resume):
            self._note("That conversation could not be read.", "warn")
            return
        transcript = self.query_one("#transcript", VerticalScroll)
        for child in list(transcript.children)[1:]:
            child.remove()
        self._exchanges = []
        self._show_remembered()
        self._note(f"Continuing {archive.name}.")
        self._draw_toolbar()

    @staticmethod
    def _archived_table(kept: list[Archived]) -> RenderableType:
        if not kept:
            return Text(
                "None yet: a conversation is kept once it has a request.", style="bright_black"
            )
        grid = Table.grid(padding=(0, 2))
        for _ in range(4):
            grid.add_column(no_wrap=True)
        for number, item in enumerate(kept[:MAX_RESUME_LISTED], start=1):
            grid.add_row(
                Text(str(number), style="bold"),
                Text(f"{item.updated.astimezone():%b %d %H:%M}", style="bright_black"),
                Text(item.name, style="bold" if item.named else ""),
                Text(
                    f"{item.requests} request{'' if item.requests == 1 else 's'}",
                    style="bright_black",
                ),
            )
        return grid

    def _rename_command(self, argument: str) -> None:
        archive = self._services.archive
        if archive is None:
            self._note("The archive is off (chat.archive_keep is 0).", "warn")
            return
        if not argument:
            self._note(f"This conversation: {archive.name}. /rename NAME names it.")
            return
        archive.rename(argument)
        self._archive_now()
        later = "" if archive.kept or self._busy() else "; it is archived once it has a request"
        self._note(f"Named this conversation {archive.name}{later}.")

    def _forget_command(self, argument: str) -> None:
        archive = self._services.archive
        if argument != "all":
            self._note(
                "/forget all deletes every archived conversation, the session transcripts (the "
                "sandbox's too, from live), the voice library and the kept T3 Code sessions, "
                "and forgets this one too, as /clear does, so none of it is archived again."
                + ("" if archive is not None else " The archive is off (chat.archive_keep is 0)."),
            )
            return
        if self._busy():
            self._note("Wait for the request to finish, or press esc to stop it.", "warn")
            return
        self._poll()  # the log's last events are forgotten too, not recorded into the next one
        kept = acp_sessions_dir()
        try:
            t3 = forget_kept(kept)  # T3 Code's sessions are archived too; first, so a failure
        except ForgetError as exc:  # before anything was deleted leaves everything in place
            self._note(
                f"Couldn't delete all of T3 Code's kept sessions ({type(exc.cause).__name__}); "
                f"deleted so far: {_count(exc.gone, 'kept T3 Code session')}. The archive was left "
                f"as it was. Their folder is {kept}.",
                "error",
            )
            return
        except OSError as exc:
            self._note(
                f"Couldn't delete T3 Code's kept sessions ({type(exc).__name__}); nothing was "
                f"forgotten. Their folder is {kept}.",
                "error",
            )
            return
        gone = t3
        if archive is not None:
            try:
                gone += archive.forget()
            except OSError as exc:
                partial = exc.gone if isinstance(exc, ForgetError) else 0
                cause = exc.cause if isinstance(exc, ForgetError) else exc
                deleted = [
                    _count(n, what)
                    for n, what in (
                        (t3, "kept T3 Code session"),
                        (partial, "archived conversation"),
                    )
                    if n
                ]
                self._note(
                    f"Couldn't delete the archive ({type(cause).__name__}); "
                    + (
                        f"deleted so far: {' and '.join(deleted)}. This conversation was not "
                        "forgotten"
                        if deleted
                        else "nothing was forgotten"
                    )
                    + f". Its folder is {archive.folder}.",
                    "error",
                )
                return
        self._forget_here()  # first: forgetting notes the end in the transcript being deleted
        self._delete_set_aside_conversations()
        also = self._forget_recorded()
        if also is None:
            return
        if archive is None:
            deleted = (
                f"Deleted {t3} kept T3 Code session{'' if t3 == 1 else 's'}"
                if t3
                else "No T3 Code sessions were kept"
            )
            self._note(
                f"{deleted}, and this conversation is forgotten: a new conversation starts. "
                f"The archive is off (chat.archive_keep is 0).{also}"
            )
        else:
            self._note(
                f"Deleted {gone} archived conversation{'' if gone == 1 else 's'} and forgot this "
                f"one: a new conversation starts.{also}"
            )
        self._draw_toolbar()

    def _forget_recorded(self) -> str | None:
        """Delete the transcripts, the voice library and the logs; say what went, None on a failure.

        A failure is noted in the window, and what comes after it is left.
        """
        deleted = ""
        for what, folder, forget, noun in (
            (
                "the session transcripts",
                transcripts_dir(),
                _forget_transcripts,
                "session transcript",
            ),
            (
                "the voice library",
                voice_library_dir(),
                forget_voice_library,
                "voice library recording",
            ),
            ("the diagnostic logs", logs_dir(), forget_logs, "log file"),
        ):
            try:
                gone = forget(folder)
            except OSError as exc:
                self._note(
                    f"This conversation is forgotten, but not all of {what} could be deleted "
                    f"({type(exc).__name__}); the folder is {folder}.",
                    "error",
                )
                return None
            deleted += f" Deleted {_count(gone, noun)}." if gone else ""
        return deleted

    def _delete_set_aside_conversations(self) -> None:
        """Delete the copies of the voice's and the chat's conversation that were set aside."""
        try:
            for saved in (conversation_file(), chat_conversation_file()):
                for copy in set_aside_copies(saved):
                    copy.unlink(missing_ok=True)
        except OSError as exc:
            self._note(
                f"A conversation set aside earlier could not be deleted ({type(exc).__name__}); "
                f"its folder is {state_dir()}.",
                "error",
            )

    def _format_command(self, argument: str) -> None:
        """Show how replies are written, or set it for the requests from now on."""
        if not argument:
            self._note(f"Replies: {self._settings.response_format}. /format sets it.")
            return
        chosen = argument.lower()
        if chosen not in FORMATS:
            self._note(f"No format {argument}; it is concise, normal or verbose.", "warn")
            return
        self._set_format(chosen)
        self._note(f"Replies: {chosen}, from the next request on.")

    def _usage_note(self) -> None:
        """Show tester usage bars and local reset times when signed in to a gateway."""
        if self._services.usage is None:
            self._note("Usage limits apply only when signed in with `jarvis login`.")
            return
        lines = self._services.usage()
        body = "\n".join(lines) if lines else "No usage data available."
        self._note(self._panel("Usage", Text(body)))

    def _status_note(self) -> None:
        grid = Table.grid(padding=(0, 2))
        grid.add_column(no_wrap=True, style="bright_black")
        grid.add_column()
        grid.add_row("services", self._status or "checking…")
        try:
            details = self._services.details()
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - a status that fails says so
            details = [("details", f"unknown: {type(exc).__name__}")]
        for key, value in details:
            grid.add_row(key, value)
        self._note(self._panel("Status", grid))
        self._refresh_status()

    def _copy(self) -> None:
        last = next((words for who, words in reversed(self._exchanges) if who == "jarvis"), "")
        if not last:
            self._note("There is no reply to copy yet.", "warn")
            return
        self.copy_to_clipboard(last)
        self._note("Copied the last reply.")

    def _export(self) -> None:
        if not self._exchanges:
            self._note("There is nothing to save yet.", "warn")
            return
        stamp = datetime.now().astimezone().strftime("%Y-%m-%d-%H%M%S")
        folder = self._services.export_dir
        path = folder / f"jarvis-chat-{stamp}.md"
        parts = [f"# {self._persona_name} chat, {stamp}\n"]
        for who, words in self._exchanges:
            label = {"you": "**You:** ", "pc": "**PC audio:** "}.get(who, "")
            parts.append(f"{label}{words}\n")
        try:
            folder.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as handle:
                handle.write("\n".join(parts))
        except OSError as exc:
            self._note(f"Couldn't save it: {exc.strerror or type(exc).__name__}", "error")
            return
        self._note(f"Saved the conversation to {path}")
