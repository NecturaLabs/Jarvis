"""`jarvisctl -p`: one typed request, answered directly against local Strata."""

from __future__ import annotations

import secrets
import sys
import time
from typing import TYPE_CHECKING

from jarvis import contract
from jarvis.agent import Hooks
from jarvis_host.activity import progress_label
from jarvis_host.app import SetupError, build
from jarvis_host.cli.common import load_config
from jarvis_host.cli.units import StrataUnits
from jarvis_host.logsetup import setup_logging

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.agent import Progress

_PRINT: dict[str, str] = contract.jarvisctl()["print"]
# How often a long answer in progress says so.
PACE_EVERY_S: float = contract.jarvisctl()["progress"]["still_at_it_s"]
# The work of writing the reply, which is printed whole in the end.
REPLY_WORK = frozenset({"reply", "no_action"})


class Pace:
    """Turn the answer's progress into a few lines for the terminal.

    One line when what is written changes, and one every PACE_EVERY_S while it goes on, so a
    long think never looks stalled. Writing the reply says no line.
    """

    def __init__(
        self, say: Callable[[str], None], clock: Callable[[], float] = time.monotonic
    ) -> None:
        """Say each line with `say`."""
        super().__init__()
        self._say = say
        self._clock = clock
        self._doing = ""
        self._said: float | None = None

    def heard(self, progress: Progress) -> None:
        """Take the latest progress; say a line when the work changed or a while has passed."""
        now = self._clock()
        changed = progress.doing != self._doing
        if not changed and self._said is not None and now - self._said < PACE_EVERY_S:
            return
        self._doing = progress.doing
        self._said = now
        if progress.doing in REPLY_WORK:
            return
        self._say(progress_label(progress.doing, progress.tokens, progress.rate))


def _read_prompt(prompt_arg: str) -> str:
    """Combine `-p` prompt text with piped stdin when stdin is not a TTY."""
    piped = ""
    if not sys.stdin.isatty():
        piped = sys.stdin.read().strip()
    given = prompt_arg.strip()
    if given and piped:
        return f"{given}\n\n{piped}"
    return given or piped


def cmd_print(prompt_arg: str) -> int:
    """Answer one typed request directly against local Strata (`jarvisctl -p`)."""
    text = _read_prompt(prompt_arg)
    if not text:
        print(f"jarvisctl: {_PRINT['no_words']}", file=sys.stderr)
        return 2
    setup_logging("print", stderr="warnings")
    try:
        jarvis = build(
            load_config(),
            via="ask",
            session=secrets.token_hex(8),
            units=StrataUnits(),
            model_off=StrataUnits.turned_off,
        )
    except SetupError as exc:
        print(f"jarvisctl: {exc}", file=sys.stderr)
        return 2
    progress = (
        Pace(lambda line: print(line, file=sys.stderr)).heard if sys.stderr.isatty() else None
    )
    reply = jarvis.agent.handle(
        text,
        Hooks(waking=lambda: print(_PRINT["waking"], file=sys.stderr), progress=progress),
    )
    print(reply)
    return 0
