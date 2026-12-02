"""What the chat window shows of the audit log, and the remembered turns it opens on."""

import contextlib
from datetime import UTC, datetime
from pathlib import Path

from textual.css.query import NoMatches

from jarvis.activity import (
    VOICE_VIA,
    Shown,
    call_target,
    describe,
    full_text,
    when_said,
    working_label,
)
from jarvis.chat.base import ChatBase
from jarvis.chat.widgets import STAR, Chain, Entry, Note, PictureView, Reply, Request, worked_line
from jarvis.memory import NOTED, STEERED

RESUMED_TURNS = 12  # remembered turns shown when the window opens on an earlier conversation


MAX_CAPTION = 200


def _segments(request: str) -> list[tuple[str, str]]:
    """Split a remembered request into the owner's words ("you") and Jarvis's notes ("note").

    The conversation keeps the words typed while a request ran, and the notes that joined it,
    each after a line that names them (`STEERED`, `NOTED`).
    """
    found: list[tuple[str, list[str]]] = [("you", [])]
    for line in request.split("\n"):
        if line.startswith(NOTED):
            found.append(("note", [line.removeprefix(NOTED).strip()]))
        elif line.startswith(STEERED):
            found.append(("you", [line.removeprefix(STEERED).strip()]))
        else:
            found[-1][1].append(line)
    return [(kind, "\n".join(lines).strip()) for kind, lines in found if "".join(lines).strip()]


def _when(epoch: float, *, twelve_hour: bool) -> str:
    """Return when a remembered request was made, or "earlier" for one kept without a time."""
    if epoch <= 0:
        return "earlier"
    return when_said(datetime.fromtimestamp(epoch, UTC), twelve_hour=twelve_hour)


def joined(*parts: str) -> str:
    """Return the parts that say something, between dots."""
    return " · ".join(part for part in parts if part)


class ChatFeed(ChatBase):
    """Shows what other Jarvis processes did, read from the audit log, and the remembered turns."""

    def _show_remembered(self) -> None:
        if self._session is None:
            return
        memory = self._session.memory
        if memory.summary:
            self._mount(Note(self._labelled("Earlier, in short", memory.summary)))
        for turn in memory.turns[-RESUMED_TURNS:]:
            for kind, words in _segments(turn.request):
                if kind == "note":  # Jarvis's own note to the model, never what the owner said
                    self._note(words)
                else:
                    self._mount(
                        Request(words, _when(turn.when, twelve_hour=self._services.twelve_hour))
                    )
                    self._exchanges.append(("you", words))
            if turn.reply:  # a turn that ended in silence (`stay_quiet`) has none
                self._mount(Reply(turn.reply))
                self._exchanges.append(("jarvis", turn.reply))

    def _poll(self) -> None:
        """Show what the log gained; it runs from a timer, so not once the window is going."""
        with contextlib.suppress(NoMatches):
            self._show_log()

    def _new_entries(self) -> list[dict[str, object]]:
        """Return what the log gained; the voice agent's work only with `[channels] shared` on."""
        entries = self._tail.read()
        if not self._services.show_voice:
            return [entry for entry in entries if entry.get("via") != VOICE_VIA]
        return entries

    def _show_log(self) -> None:
        self._follow_down()  # a reply's Markdown grows after it is mounted
        for entry in self._new_entries():
            own = bool(self._session_id) and entry.get("session") == self._session_id
            if own:
                self._follow(entry)
                if self._services.archive is not None:
                    self._services.archive.record(entry)
                if entry.get("event") in {"request", "reply"}:
                    continue  # shown as it was sent, and as it was written
                if entry.get("event") == "tool_result" and entry.get("picture"):
                    self._show_shown(entry)
            shown = describe(entry, twelve_hour=self._services.twelve_hour)
            if shown is None:
                continue
            if self._chained(entry, shown):
                continue
            self._show_event(entry, shown)

    def _show_event(self, entry: dict[str, object], shown: Shown) -> None:
        """Add one event's own row: a request, a reply or anything else."""
        if shown.kind in {"you", "pc"}:
            pc = shown.kind == "pc"  # the request itself says "PC audio"
            self._mount(Request(shown.text, joined("" if pc else shown.note, shown.time), pc=pc))
            self._exchanges.append(("pc" if pc else "you", shown.text))
        elif shown.kind != "jarvis":
            self._mount(Entry(shown))
        elif shown.text:  # a request answered in silence (`stay_quiet`) has no reply to show
            self._mount(Reply(shown.text, self._worked_note(entry)))
            self._exchanges.append(("jarvis", shown.text))

    def _chained(self, entry: dict[str, object], shown: Shown) -> bool:
        """Fold a call into the chain of calls of its tool, or start one; True when it is shown.

        Calls of one tool in a row, and their results, show as one step that counts them. A call
        that asks first, a result that is not a success and anything else that is shown end the
        chain and keep their own rows; a detail (shown only with every detail) leaves it open.
        """
        chain = self._chain
        event, op = entry.get("event"), str(entry.get("op", ""))
        session = entry.get("session")
        if event == "tool_call" and shown.kind == "step":
            target = call_target(entry.get("args"))
            if chain is not None and chain.op == op and chain.session == session:
                chain.add_call(target)
            else:
                chain = Chain(shown, op, target, session)
                self._mount(chain)
                self._chain = chain
            return True
        if (
            event == "tool_result"
            and shown.kind == "result"
            and chain is not None
            and (chain.op, chain.session) == (op, session)
        ):
            chain.add_result(shown)
            return True
        return False

    def _show_shown(self, entry: dict[str, object]) -> None:
        """Draw a picture this window's agent showed, if it is in the chat's picture folder."""
        cache = self._services.shown
        path = Path(str(entry.get("picture")))
        if cache is None or not cache.holds(path):
            return
        caption = " ".join(full_text(entry.get("caption", "")).split())[:MAX_CAPTION]
        try:
            self._mount(PictureView(path, caption))
        except OSError:
            self._note("The picture couldn't be drawn.", "warn")

    def _worked_note(self, entry: dict[str, object]) -> str:
        """Return the line under a reply read from the log, as under one typed here."""
        seconds = entry.get("seconds")
        try:
            done = datetime.fromisoformat(str(entry.get("ts"))).astimezone()
        except ValueError:
            done = datetime.now().astimezone()
        spoken = "spoken" if entry.get("via") == VOICE_VIA else ""
        if not isinstance(seconds, int | float):
            return spoken
        line = worked_line(float(seconds), done, None, twelve_hour=self._services.twelve_hour)
        return f"{STAR} {line}" + (f" · {spoken}" if spoken else "")

    def _follow(self, entry: dict[str, object]) -> None:
        """Keep the working line on what this window's request is doing."""
        work = self._work
        label = working_label(entry)
        if work is not None and label is not None:
            work.relabel(label)
