"""Keep inline terminal transitions atomic until the replacement layout has its height."""

from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING, override

from prompt_toolkit.application import create_app_session, get_app_or_none, get_app_session
from prompt_toolkit.output.vt100 import Vt100_Output

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import TextIO


SYNC_BEGIN = "\x1b[?2026h"
SYNC_END = "\x1b[?2026l"


class FrameOutput(Vt100_Output):
    """One output for editor, panels, questions and streaming, including resize erases."""

    pending = False
    drawing = False
    history_rows = 0
    restored = 0

    @override
    def ask_for_cpr(self) -> None:
        self.restored = 0
        super().ask_for_cpr()

    def recover(self, available: int, controls: int) -> int:
        """Pull displaced history back above the editor with Kitty's CSI + T.

        Count only committed Jarvis lines. Wrapped lines can take more space but
        never less, so enlarging a window cannot pull the shell command back.
        """
        if self.term != "xterm-kitty":
            return available
        visible = self.get_size().rows - available
        count = max(0, min(self.history_rows - visible, available - controls))
        if count > self.restored:
            delta = count - self.restored
            self.write_raw(f"\x1b[{delta}+T\x1b[{delta}B")
            self.restored = count
        return max(controls, available - self.restored)

    @override
    def erase_down(self) -> None:
        # A resize and an application handoff both flush an erase before repaint.
        if not self.pending:
            self.write_raw(SYNC_BEGIN)
            self.pending = True
        super().erase_down()

    @override
    def hide_cursor(self) -> None:
        self.drawing = True
        super().hide_cursor()

    @override
    def flush(self) -> None:
        if self.pending and self.drawing:
            app = get_app_or_none()
            if app and not app.is_done and not app.renderer.waiting_for_cpr:
                self.finish()
        self.drawing = False
        super().flush()

    def finish(self) -> None:
        """Always leave synchronized output on exit, even if a render failed."""
        if self.pending:
            self.write_raw(SYNC_END)
            self.pending = False
            super().flush()


@contextmanager
def terminal(stream: TextIO) -> Generator[FrameOutput | None]:
    """Retain the input mode between prompts so arrow sequences never echo as text."""
    if (
        not sys.stdin.isatty()
        or not stream.isatty()
        or os.name != "posix"
        or os.environ.get("TERM") == "dumb"
    ):
        yield None
        return
    output = FrameOutput.from_pty(stream, term=os.environ.get("TERM"))
    if not isinstance(output, FrameOutput):
        yield None
        return
    with (
        create_app_session(input=get_app_session().input, output=output) as session,
        session.input.raw_mode(),
    ):
        try:
            yield output
        finally:
            output.finish()
