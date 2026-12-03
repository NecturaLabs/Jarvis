"""The chat window's questions: the model's own questions to the owner (`ask_owner`)."""

import contextlib
from typing import TYPE_CHECKING

from rich.text import Text
from textual import on
from textual.css.query import NoMatches
from textual.widgets import Input, Static

from jarvis.chat.configure import ChatConfigure
from jarvis.chat.widgets import AskList

if TYPE_CHECKING:
    from jarvis.askowner import Question

ARM_S = 0.4  # a choice made sooner than this after a question appears was meant for something else


class ChatAsking(ChatConfigure):
    """Asks the owner the model's questions, in the picker."""

    def _open_ask(self, question: Question) -> None:
        """Show a question: its words as plain text, the recommended option first.

        The window keeps the question only once the picker is drawn, so a failure here leaves
        the input as it was.
        """
        self.query_one("#ask").border_title = Text(f"{self._persona_name} asks: {question.header}")
        words = Text(question.text, style="bold")
        if question.outside:
            words.append("\nWritten after reading outside text.", style="bright_black")
        self.query_one("#ask-text", Static).update(words)
        self.query_one("#ask-other", Input).value = ""
        self._ask_marked = set()
        self._ask_typing = False
        self._ask = question
        try:
            self._fill_ask(0)
            self._ask_shown = self._clock()
            self._sync_panels()
        except Exception:
            self._ask = None
            self._sync_panels()
            raise
        self._focus_main()
        self._draw_ask_hint()
        self._tick()

    def _fill_ask(self, highlighted: int) -> None:
        question = self._ask
        if question is None:
            return
        rows: list[tuple[str, ...]] = []
        ids: list[str] = []
        for place, original in enumerate(question.order, 1):
            option = question.options[original]
            box = (f"[{'x' if original in self._ask_marked else ' '}] ") if question.multi else ""
            rec = " (Recommended)" if original == question.recommended else ""
            rows.append((f"{place}. {box}{option.label}{rec}", option.description))
            ids.append(f"opt-{original}")
        rows.append((f"{len(rows) + 1}. Other (type an answer)", ""))
        ids.append("other")
        if question.multi:
            rows.append(("   Done", ""))
            ids.append("done")
        choices = self.query_one("#ask-choices", AskList)
        choices.display = not self._ask_typing
        choices.show(rows, ("", "bright_black"), ids, highlighted=highlighted)
        self.query_one("#ask-other").display = self._ask_typing

    def _draw_ask_hint(self) -> None:
        question, asks = self._ask, self._services.questions
        if question is None or asks is None:
            return
        left = asks.remaining(question)
        if left is None:
            clock = ""
        else:
            minutes, seconds = divmod(int(left + 0.999), 60)
            clock = f" · answer within {minutes}:{seconds:02d}"
        if self._ask_typing:
            keys = "enter sends · esc goes back"
        elif question.multi:
            keys = "1-9 or space marks · enter on Done sends · esc closes"
        else:
            keys = "1-9 or enter picks · esc closes"
        with contextlib.suppress(NoMatches):
            self.query_one("#ask-hint", Static).update(Text(keys + clock, style="bright_black"))

    def _ask_tick(self) -> None:
        """Run the question's clock; it closes itself when the time is up."""
        asks = self._services.questions
        if asks is None:
            return
        asks.expire()
        self._draw_ask_hint()

    def _ask_armed(self) -> bool:
        """Whether a key may pick: one pressed as the picker appeared was meant for elsewhere."""
        return self._clock() - self._ask_shown >= ARM_S

    def _ask_select(self, row: str | None, *, from_number: bool = False) -> None:
        """Act on a row of the picker: an option, Other, or Done."""
        question, asks = self._ask, self._services.questions
        if question is None or asks is None or not self._ask_armed() or not self._ask_visible():
            return
        if row == "other":
            self._ask_typing = True
            self._fill_ask(0)
            self.query_one("#ask-other", Input).focus()
            self._draw_ask_hint()
            return
        if row == "done":
            if self._ask_marked:
                asks.answer(question, sorted(self._ask_marked))
            return
        if row is None or not row.startswith("opt-"):
            return
        original = int(row.removeprefix("opt-"))
        if not question.multi:
            asks.answer(question, [original])
            return
        self._ask_marked ^= {original}
        pointed = self.query_one("#ask-choices", AskList).highlighted or 0
        self._fill_ask(pointed if not from_number else min(pointed, len(question.options)))

    def _ask_row(self, place: int) -> str | None:
        """Return the id of the row `place` (from 0) in the picker, as listed."""
        choices = self.query_one("#ask-choices", AskList)
        if 0 <= place < choices.option_count:
            return choices.get_option_at_index(place).id
        return None

    def _ask_number(self, place: int) -> None:
        self._ask_select(self._ask_row(place), from_number=True)

    def _ask_space(self) -> None:
        question = self._ask
        choices = self.query_one("#ask-choices", AskList)
        if question is not None and question.multi and choices.highlighted is not None:
            self._ask_select(self._ask_row(choices.highlighted))

    @on(Input.Submitted, "#ask-other")
    def _ask_typed(self, event: Input.Submitted) -> None:
        """Enter in the picker's own input: send the typed answer, with any options marked."""
        question, asks = self._ask, self._services.questions
        if question is None or asks is None or not self._ask_armed():
            return
        event.stop()
        asks.answer(question, sorted(self._ask_marked), event.value)

    def _ask_escape(self) -> None:
        """Esc: leave the typed answer, else close the question; Jarvis then goes on on its own."""
        question, asks = self._ask, self._services.questions
        if question is None or asks is None:
            return
        if self._ask_typing:
            self._ask_typing = False
            self._fill_ask(0)
            self._focus_main()
            self._draw_ask_hint()
            return
        asks.dismiss(question)

    def _close_ask(self, question: Question, note: str) -> None:
        """The question ended (answered, closed, timed out or dropped): take the picker down."""
        if self._ask is question:
            self._ask = None
            self._ask_typing = False
            self._sync_panels()
            self._focus_main()
            self._tick()
        if note:
            self._note(note)
