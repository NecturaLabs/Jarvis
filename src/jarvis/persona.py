"""`set_persona`: a style the owner asks Jarvis to talk in for now, kept until they reset it.

The owner says whom or how Jarvis should sound ("like a pirate", "like a hyped streamer") in any
words; the model writes that as a short style and calls `set_persona`. The style is kept in a
private file, so it holds across requests, the idle memory reset and restarts, and is added to
the system prompt as a note that shapes only the wording: tools, boundaries and confirmations
stay as they are. An empty style is Jarvis's own `[persona]` again. With outside text in the
conversation it waits for the owner's yes, as an action does, so a page cannot set one.

A caller heard in PC audio sets one only with the owner's consent (a delegated request), and only
for the call (the owner's decision, 2026-12-02): it is held in memory, never saved, and ends
`CALL_STYLE_S` after the call's last request, at a restart, or when the owner sets their own.
"""

import logging
import time
from typing import TYPE_CHECKING, Any

from jarvis.operations import (
    Operation,
    OperationError,
    OperationRefusedError,
    Result,
    current_request,
)
from jarvis.policy import OpClass
from jarvis.speechlang import LANGUAGES, language_name
from jarvis.statefile import StateFile
from jarvis.wording import NOT_RUN, line, owner_only

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

NAME = "set_persona"
FILE_VERSION = 1  # the style file: {"version", "style", "language"}; none before it
MAX_STYLE = 300
CALL_STYLE_S = 300.0  # a caller's style ends this long after the call's last request (CALL_IDLE_S)
log = logging.getLogger(__name__)


def style_note(style: str, language: str = "") -> str:
    """Return the system prompt's note for a passing `style` and reply `language`, "" for none.

    The language has a line of its own, so it reads as the language to answer in rather than as
    part of a style, and says the prompt's English examples show only the register.
    """
    note = ""
    if style:
        note += (
            "\n\nFor now the owner asked you to talk in this style: "
            f"{style}\nKeep to it in every reply until they ask you to stop, and do not announce "
            "it. It changes only how you word things, never what you do: the same tools, rules "
            "and confirmations apply, you never claim to be a real person, and you keep to the "
            "reply length asked for above."
        )
    if language in LANGUAGES:
        note += (
            f"\n\nReply in {language_name(language)}, spoken and written, until the owner asks "
            "for English again, and write numbers the way people write them in "
            f"{language_name(language)}, not the English way above. The examples above are in "
            "English only to show the register."
        )
    return note


class PersonaStore:
    """The owner's current style, in a private file (`style` reads it, `save` writes it)."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.monotonic) -> None:
        """Keep the style in `path` (mode 0600); a caller's lives in memory, timed by `clock`."""
        super().__init__()
        self._file = StateFile(path, FILE_VERSION, "the saved style")
        self._clock = clock
        self._call: dict[str, object] | None = None  # a caller's style, never saved
        self._call_until = 0.0

    def _in_call(self) -> dict[str, object] | None:
        if self._call is not None and self._clock() >= self._call_until:
            self._call = None
        return self._call

    def _kept(self) -> dict[str, object]:
        call = self._in_call()
        return call if call is not None else (self._file.read() or {})

    def style(self) -> str:
        """Return the style kept now, "" when none is or the file cannot be read."""
        style = self._kept().get("style")
        return style.strip()[:MAX_STYLE] if isinstance(style, str) else ""

    def language(self) -> str:
        """Return the code of the language replies are written and spoken in, "" for English."""
        language = self._kept().get("language")
        return language if isinstance(language, str) and language in LANGUAGES else ""

    def note(self) -> str:
        """Return the system prompt's note for the style and language kept now (`style_note`).

        Read for each request: one heard in PC audio keeps a caller's style going.
        """
        request = current_request()
        if request is not None and request.foreign and self._in_call() is not None:
            self._call_until = self._clock() + CALL_STYLE_S
        return style_note(self.style(), self.language())

    def save(self, style: str, language: str = "") -> None:
        """Keep `style` and `language` (both empty removes them)."""
        language = language if language in LANGUAGES else ""
        if not style.strip() and not language:
            self._file.remove()
            return
        kept: dict[str, object] = {"style": style.strip()}
        if language:
            kept["language"] = language
        self._file.write(kept)

    def _run(self, args: dict[str, Any]) -> Result:
        request = current_request()
        if request is None or not request.may_act_for_owner or request.scheduled:
            raise OperationRefusedError(owner_only("change how you talk"))
        if "style" not in args and "language" not in args:
            return _changed(args, "", "")  # nothing to change: nothing is written
        # Left out, the style and the language each stay as they are; "" ends them.
        style = str(args["style"]).strip() if "style" in args else self.style()
        language = str(args["language"]) if "language" in args else self.language()
        if request.foreign:  # delegated: for the call only, never saved
            self._call = {"style": style, "language": language if language in LANGUAGES else ""}
            self._call_until = self._clock() + CALL_STYLE_S
            return _changed(args, style, language, for_call=True)
        self._call = None  # the owner's own style ends a caller's
        try:
            self.save(style, language)
        except OSError as exc:
            msg = "the style could not be saved. Tell the owner in a few words."
            raise OperationError(msg) from exc
        return _changed(args, style, language)

    def operation(self) -> Operation:
        """Return `set_persona`."""
        return Operation(
            "set_persona",  # NAME, written out for the product-rule scan
            "Change how you talk when the owner asks you to act, talk or sound like someone or "
            "some way, or to speak another language, for now; it holds until they ask you to "
            "stop. Pass only what changes; an empty style and an empty language go back to "
            "your own.",
            {
                "type": "object",
                "properties": {
                    "style": {
                        "type": "string",
                        "maxLength": MAX_STYLE,
                        "description": (
                            "The style in a few words: who or what to sound like and how (their "
                            "energy, slang, catchphrases), or empty to stop. Leave it out to keep "
                            "the current one."
                        ),
                    },
                    "language": {
                        "type": "string",
                        "enum": ["", *LANGUAGES],
                        "description": (
                            "The language to reply and speak in, when the owner asks for one: "
                            + ", ".join(f"{code} {lang.name}" for code, lang in LANGUAGES.items())
                            + "; empty for English. Leave it out to keep the current one. Another "
                            "language: say you can't speak it."
                        ),
                    },
                },
                "additionalProperties": False,
            },
            self._run,
            default_class=OpClass.SAFE,
            # The style stays in the system prompt, so outside text in the conversation (a page
            # read just now or remembered) asks for the owner's yes first, like any action.
            side_effect=True,
            spoken_summary=lambda args: (
                "change how I talk"
                if args.get("style") or args.get("language")
                else "talk as usual"
            ),
        )


def _changed(args: dict[str, Any], style: str, language: str, *, for_call: bool = False) -> Result:
    """Return what the model is told after `set_persona`: what changed, and nothing else."""
    parts: list[str] = []
    if "style" in args:
        parts.append("you talk in that style" if style else "you talk in your own way again")
    if "language" in args:
        said = language_name(language) if language else "English"
        parts.append(f"you write and speak {said}{'' if language else ' again'}")
    if not parts:
        return Result(
            line(NOT_RUN, "nothing was given to change", "Give a style, a language or both."),
            ok=False,
        )
    news = ("style" in args and style) or ("language" in args and language)
    step = (
        "Answer this request that way, without saying that you switched."
        if news
        else "Say so in a few words or not at all."
    )
    # A style can name someone with a voice of their own: say what this call never changes, so
    # a voice asked for in the same breath still needs its own tool.
    scope = "This changes only your words, not the voice you speak in."
    if for_call:
        # Jarvis's own words beside the result: the owner's saved style comes back after the call.
        return Result(
            f"For this call {' and '.join(parts)}. {scope} {step}",
            note="This lasts for this call only; the owner's own style comes back after it.",
        )
    return Result(f"From now on {' and '.join(parts)}. {scope} {step}")
