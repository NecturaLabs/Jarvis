"""What a tool call may do, by the owner's settings and by who asked (ADR 0002, 0031, 0041, 0042).

Whoever decides which tool to call, this is what lets it run: the classes in the settings, the
refusals for a request heard in PC audio, scheduled or steered by outside text, and the cap on
actions, each in the audit log.
"""

import hashlib
import logging
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from jarvis import paths, wording
from jarvis.failures import MAX_AUDIT_TEXT, audit_args, failure
from jarvis.grounding import (
    listed,
    named,
    owned,
    owns_effect,
    repeats,
    taken_from,
    word_from,
    workspace_source,
)
from jarvis.operations import Result, contained_call
from jarvis.policy import Origin, Verdict, action_hash, decide
from jarvis.redact import redact

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from jarvis.audit import AuditLog
    from jarvis.operations import Operation, Request
    from jarvis.ratelimit import ActionRate

log = logging.getLogger(__name__)

# What a caller heard in PC audio may use in the sandbox besides the contained operations
# (ADR 0043): reads that touch nothing of the PC and keep nothing.
# The PC's load, specs and volume are looks, not acts (the owner, 2026-12-03): a heard call that
# would set the volume is refused before (`HEARD_NEVER_CHANGES`).
SANDBOX_CALLER_READS = frozenset(
    {"calculate", "time_now", "weather", "stay_quiet", "pc_stats", "pc_volume"}
)
# Spotify playback in the sandbox, on the owner's account, for anyone it hears (the owner,
# 2026-12-03): playing, queueing and controlling it, never its volume or the owner's library.
SANDBOX_PLAYBACK = frozenset(
    {
        "spotify_play",
        "spotify_queue",
        "spotify_pause",
        "spotify_resume",
        "spotify_next",
        "spotify_previous",
        "spotify_seek",
        "spotify_shuffle",
        "spotify_repeat",
        "spotify_now_playing",
    }
)
SANDBOX_NEVER = frozenset({"spotify_set_volume", "spotify_change_volume"})  # for no one there
# Operations a request heard in PC audio may never change, granted or not (#81): the owner's
# volume. A call without arguments only reads it. Shutting down the PC is serious and refused
# there too, and closing or stopping a program the call did not open is refused by those tools.
HEARD_NEVER_CHANGES = frozenset({"pc_volume", "spotify_set_volume", "spotify_change_volume"})
# Of those, called with no argument it only reads: a look-up PC audio may make (ADR 0031).
HEARD_READS_BARE = frozenset({"pc_volume"})
# Effects with no target to compare once outside text came into a request (ADR 0042): the volume
# and the PC's power. Each runs then only if that tool already ran before the text, or the owner
# said every number of the call (`grounding.asked_amount`).
BY_EFFECT = frozenset({"pc_power", *HEARD_NEVER_CHANGES})
PATH_ARG = "path"  # the name of an argument that holds a path on the PC (`write_file`)

_VOLUME_HEARD = Result(
    "Refused: the volume is the owner's alone to change, and this request was heard in PC audio. "
    "Say so in a few words.",
    ok=False,
)


@dataclass(frozen=True, slots=True)
class Failed:
    """An operation step that did not finish, as the result to report for it.

    `nudge` says it was only a nudge (`OperationNudgeError`): the call may be made again.
    """

    result: Result
    nudge: bool = False


_SWITCHED_OFF = Result(
    "Refused: the owner's boundaries do not allow this. Tell the owner it is switched off in "
    "their settings.",
    ok=False,
    spoken="That one is switched off in your settings.",
)
_SERIOUS_OVERLAP = Result(
    "Refused: this can be done only on the owner's own request, and PC audio played just before "
    "this one, so it may have been a caller's voice from the speakers. Say so, and that the owner "
    "can ask again once the PC is quiet.",
    ok=False,
    spoken="Your PC was playing audio just then, so I can't be sure that was you. Ask again once "
    "it's quiet.",
)
_SERIOUS_SCHEDULED = Result(
    "Refused: a scheduled request cannot do this, since nobody is there to be sure it is wanted. "
    "Say what was not done, and that the owner can ask for it themselves.",
    ok=False,
    spoken="A scheduled request can't do that; ask me yourself.",
)
_SERIOUS_HEARD = Result(
    "Refused: only the owner's own request can do this, and this request was heard in PC audio. "
    "Say that only the owner can ask for this.",
    ok=False,
    spoken="Only the owner can ask me for that.",
)
# Where outside text came from, as it is said ("That came from a web page"); an origin not here
# is "outside text".
_SOURCES = {
    Origin.WEB.value: "a web page",
    Origin.FILE.value: "a file",
    Origin.SHELL.value: "a command's output",
    Origin.PROCESS.value: "a program or window name",
    Origin.PICTURE.value: "a picture",
    Origin.PC_AUDIO.value: "PC audio",
    Origin.SPOTIFY.value: "Spotify",
    Origin.TRANSCRIPT.value: "an earlier session",
    Origin.OS_SKILL.value: "a guide",
    Origin.PLUGIN_SKILL.value: "a plugin's skill",
}
NOT_GROUNDED = "not grounded in the owner's words"
AFTER_OUTSIDE = "after outside text"


def _schedules_action(op: Operation, args: dict[str, Any]) -> bool:
    """Whether a call sets a request Jarvis carries out later (`do`), not a reminder it says."""
    return op.name == "schedule_add" and args.get("action") == "do"


def _schedule_refused(origin: str) -> Result:
    """Return the refusal of a request for later not in the owner's words (ADR 0042)."""
    source = _SOURCES.get(origin, "outside text")
    return Result(
        wording.line(
            wording.REFUSED,
            "this request to carry out later is not in the owner's own words, and text that came "
            f"from {source} is in this request",
            "Say that, and that the owner can ask for it in their own words.",
        ),
        ok=False,
        spoken=f"That isn't in your words, and text from {source} came in, so I won't set it. "
        "Ask me in your own words.",
    )


def _came_from(origin: str, *, target: bool, web: bool = False, path: bool = False) -> Result:
    """Return the refusal of a call that outside text of `origin` steered (ADR 0042).

    With `target` what the call acts on was in that text; else it is an effect (power, a volume
    level) the owner's request did not run before the text came in. A statement, never a question.
    """
    source = _SOURCES.get(origin, "outside text")
    if web:
        return Result(
            "Refused: the requested target or effect came from outside data.",
            ok=False,
            source=origin,
            category="target",
        )
    what = "what this call acts on" if target else "this effect"
    return Result(
        wording.line(
            wording.REFUSED,
            f"{what} came from {source} this request read, not from the owner's own words",
            "Say that, and that the owner can say it themselves if they want it"
            + (", with the file's name in full, with its ending." if path else "."),
        ),
        ok=False,
        source=origin,
        spoken=f"That came from {source}, not from you; say it yourself if you want it"
        + (", with the file's full name." if path else "."),
    )


_SANDBOX_NEVER = Result(
    "Refused: this is not available in the sandbox. Say so in a few words.", ok=False
)
_SANDBOX_CALLER = Result(
    "Refused: PC audio can use only what stays inside the sandbox, and this tool reaches the PC. "
    "Say that only the owner can ask for this.",
    ok=False,
    spoken="Only the owner can ask me for that.",
)
_PRIVATE_OUT = Result(
    "Refused: this request read private text from the PC, and what a caller heard in PC audio "
    "asked for may not go into a search that leaves the PC. Say that, and that the owner can "
    "ask in their own words.",
    ok=False,
    spoken="That would send something private off this PC, so I won't search for it.",
)
_HEARD_UNGRANTED = Result(
    "Refused: the owner has not let requests heard in PC audio act, and this one was heard "
    "there. Say that only the owner can ask for this.",
    ok=False,
    spoken="Only the owner can ask me for that.",
)


class Caller(Protocol):
    """Whose request a call belongs to."""

    @property
    def foreign(self) -> bool:
        """Whether it was heard in PC audio, not asked by the owner."""
        ...

    @property
    def private(self) -> bool:
        """Whether it read private text from the PC."""
        ...

    @property
    def request(self) -> Request | None:
        """What it read and whose words it holds."""
        ...


@dataclass(frozen=True, slots=True)
class ApprovedCall:
    """A call the policy allowed and the owner approved where asked: only its run is left."""

    op: Operation
    args: dict[str, Any]
    digest: str


@dataclass(frozen=True, slots=True)
class CallGate:
    """Decides each call, runs it within the cap on actions and keeps both in the audit log."""

    audit: AuditLog
    classes: Mapping[str, str]  # `boundaries.classes`
    actions: ActionRate
    web_root: str = ""  # the workspace of a web chat's sandbox

    def weighed(self, op: Operation, args: dict[str, Any], who: Caller) -> str | Result:
        """Return why a call is serious or "", or the refusal of one that may not be weighed."""
        if who.foreign and op.name in HEARD_NEVER_CHANGES and args:
            self.audit.record("tool_rejected", op=op.name, reason="volume, heard in PC audio")
            return _VOLUME_HEARD
        serious = self._serious(op, args)
        if serious and (refused := self._serious_refused(op, who)) is not None:
            return refused
        return serious

    def decided(
        self,
        call: tuple[Operation, dict[str, Any]],
        asked: tuple[str, str],
        who: Caller,
        *,
        bound: Callable[[dict[str, Any], str], None],
        unbound: Callable[[Failed], None],
    ) -> Result | ApprovedCall:
        """Decide a call that `weighed` let through; nothing asks the owner (ADR 0041).

        `asked` holds the hash of the call as it was asked for, and why it is serious or "".
        Returns what to report for a call that may not run (switched off, heard in PC audio
        without the owner's grant, over the cap, failed to prepare), or the call ready to run,
        with its arguments bound and audited. `bound` is told them, and `unbound` a failure to
        prepare them.
        """
        (op, args), (asked_for, serious) = call, asked
        said = dict(args)  # as the model called it, before `prepare` binds more into it
        decision = decide(op, op.name, self.classes)
        acts = op.side_effect and not (op.name in HEARD_READS_BARE and not args)
        if decision.verdict is Verdict.RUN and acts and self.ungranted(op, who):
            # A caller heard in PC audio may look things up, never act, unless the owner granted
            # PC audio their authority (ADR 0031).
            self.audit.record("tool_denied", op=op.name, reason="heard without the owner's grant")
            return _HEARD_UNGRANTED
        if decision.verdict is Verdict.RUN and (refused := self.sandbox_refused(op, who)):
            return refused  # read-only or granted: the sandbox lets PC audio use only its own
        if op.sends_out and who.private and self.caller_without_authority(who):
            # What a caller asked for may not carry the owner's files or command output off the PC.
            self.audit.record("tool_denied", op=op.name, reason="private text, heard in PC audio")
            return _PRIVATE_OUT
        stopped = _SWITCHED_OFF if decision.verdict is Verdict.DENY else None
        if stopped is None and (refused := self.outside_refused(op, args, who.request)) is not None:
            return refused  # after the grant and the switch, which are the owner's own say
        if stopped is None and op.prepare is not None:
            with self.contained_scope(op):
                ready = self.attempt(op.prepare, op, args, asked_for)
            if isinstance(ready, Failed):
                stopped = ready.result
                unbound(ready)
            else:
                args = ready
        digest = action_hash(op.name, args)
        bound(args, digest)
        self.audit.record(
            "tool_call",
            op=op.name,
            args=audit_args(op, args),
            action=digest,
            verdict=decision.verdict.value,
            reason=decision.reason,
            **({"not_run": True} if stopped is not None else {}),
            **({"serious": serious} if serious else {}),
            **({"contained": True} if who.foreign and self.grants_contained(op) else {}),
        )
        held = stopped or self.over_limit(op, digest)
        if held is None and who.request is not None and op.side_effect:
            who.request.ran(op.name, said)  # before outside text: the owner's request asked
        return held or ApprovedCall(op, args, digest)

    @staticmethod
    def grants_contained(op: Operation) -> bool:
        """Whether `op` is a contained operation in the sandbox (ADR 0043)."""
        return op.contained and paths.profile() == paths.SANDBOX

    def contained_scope(self, op: Operation) -> AbstractContextManager[None]:
        """Return the scope `op`'s `prepare` and `run` go in: the sandbox's, for a contained one."""
        return contained_call() if self.grants_contained(op) else nullcontext()

    @staticmethod
    def caller_without_authority(who: Caller) -> bool:
        """Whether the request was heard in PC audio with no live grant of the owner's authority.

        In the sandbox a grant counts for nothing: it opens no more than the contained
        operations (`sandbox_refused`).
        """
        delegated = who.request is not None and who.request.delegated
        return who.foreign and not (delegated and paths.profile() == paths.LIVE)

    def sandbox_refused(self, op: Operation, who: Caller) -> Result | None:
        """Refuse a call of a caller heard in PC audio to what is not the sandbox's (ADR 0043).

        In the sandbox a request heard in PC audio, granted or not, may use only the contained
        operations and `SANDBOX_CALLER_READS`: read-only or not, nothing else reaches the PC's
        files, windows or programs. That is no question of a side effect or of a grant.
        """
        if paths.profile() == paths.SANDBOX and op.name in SANDBOX_NEVER:
            self.audit.record("tool_denied", op=op.name, reason="not available in the sandbox")
            return _SANDBOX_NEVER
        if (
            paths.profile() != paths.SANDBOX
            or not who.foreign
            or op.contained
            or op.name in SANDBOX_CALLER_READS
            or op.name in SANDBOX_PLAYBACK
        ):
            return None
        self.audit.record(
            "tool_denied", op=op.name, reason="not available to PC audio in the sandbox"
        )
        return _SANDBOX_CALLER

    def ungranted(self, op: Operation, who: Caller) -> bool:
        """Whether the request was heard in PC audio, and the owner has not granted PC audio.

        In the sandbox, a contained operation counts as granted: that is the one difference
        from live (ADR 0043), and `contained_call` lets the operation act on it. So does Spotify
        playback there (`SANDBOX_PLAYBACK`, the owner's choice): never its volume.
        """
        if self.grants_contained(op):
            return False
        if op.name in SANDBOX_PLAYBACK and paths.profile() == paths.SANDBOX:
            return False
        return who.foreign and not (who.request is not None and who.request.delegated)

    def outside_refused(
        self, op: Operation, args: dict[str, Any], request: Request | None
    ) -> Result | None:
        """Refuse a side effect that outside text steered; None when it may be weighed (ADR 0042).

        Once outside text came into the request, a call is refused when an argument naming what it
        acts on (`Operation.target_args`) was taken from that text and is not the owner's own, or
        when it is an effect with no target (`BY_EFFECT`) that the owner's request did not run
        before the text came in and that the owner did not say themselves (`owns_effect`). A
        request set for later (`schedule_add` with action `do`), which acts on its own later, is
        refused unless at least half its words are the owner's (`owned`), with any ending, so a
        model's rewording of a page's order is refused as well as a copy; a reminder keeps the
        target refusal alone. The owner's words win. Statements, never questions, for every
        channel; a scheduled job and PC audio keep their own refusals too.
        """
        if request is None or not op.side_effect or not request.read_outside:
            return None
        job = _schedules_action(op, args)
        if job and args in request.before.get(op.name, ()):
            return None  # the very call the request made before any outside text came in
        owner = request.words
        free = op.unsteered is not None and op.unsteered(args)
        for key in () if free else op.target_args:
            value = args.get(key)
            if not isinstance(value, str):
                continue
            # A path a listing printed is not refused by the names in it, only by all other text.
            printed = key == PATH_ARG and listed(value, request.printed)
            heard = [
                (h.origin, h.besides(value) if printed else h.text) for h in request.heard_text
            ]
            origin = (
                workspace_source(value, self.web_root, request)
                if self.web_root and key == PATH_ARG
                else taken_from(value, owner, heard)
                # What it no longer keeps may have named it.
                or self._unknown(key, value, request)
            )
            if origin:
                self.audit.record(
                    "tool_rejected", op=op.name, reason=NOT_GROUNDED, arg=key, origin=origin
                )
                return _came_from(
                    origin, target=True, web=bool(self.web_root), path=key == PATH_ARG
                )
        if job:
            return self._job_refused(op, str(args.get("text", "")), request)
        # A call that names no target to compare (power, a volume, a memory's number, a reminder's
        # number) is also refused after the text of an earlier session was read (live reading the
        # sandbox's): nobody's words there ordered it. A memory recalled as outside text is no
        # such reading, and a change after it still runs (ADR 0041).
        session = (
            not (self.web_root and op.name == "run_command")
            and not op.target_args
            and any(heard.origin == Origin.TRANSCRIPT.value for heard in request.heard_text)
        )
        if (
            (op.name in BY_EFFECT or session)
            and not repeats(args, request.before.get(op.name, ()), owner)
            and not owns_effect(args, owner)
        ):
            origin = request.first_outside[0] if op.name in BY_EFFECT else Origin.TRANSCRIPT.value
            self.audit.record("tool_rejected", op=op.name, reason=AFTER_OUTSIDE, origin=origin)
            return _came_from(origin, target=False, web=bool(self.web_root))
        return None

    def _unknown(self, key: str, value: str, request: Request) -> str:
        """Return where a target may have come from that a request no longer keeps, or "".

        Not in Jarvis Web, which has a rule of its own for its files.
        """
        if self.web_root or named(value, request.words, path=key == PATH_ARG):
            return ""
        return min(request.lost_sources, default="")

    def _job_refused(self, op: Operation, text: str, request: Request) -> Result | None:
        """Refuse a request for later whose words are not the owner's; None when they are.

        At least half its words are the owner's (`owned`) and it runs. Else it is the page's when a
        word the owner did not say is in the outside text the request read (`word_from`), and
        nobody's otherwise: refused either way, as it would act later on its own.
        """
        owner = request.words
        if owned(text, owner):
            return None
        if origin := word_from(text, owner, [(h.origin, h.text) for h in request.heard_text]):
            self.audit.record(
                "tool_rejected", op=op.name, reason=NOT_GROUNDED, arg="text", origin=origin
            )
            return _came_from(origin, target=True)
        origin = request.first_outside[0]
        self.audit.record("tool_rejected", op=op.name, reason=AFTER_OUTSIDE, origin=origin)
        return _schedule_refused(origin)

    def _serious_refused(self, op: Operation, who: Caller) -> Result | None:
        """Refuse a serious call that may not be the owner's own; None when it may be weighed."""
        if who.foreign:
            self.audit.record("tool_rejected", op=op.name, reason="serious, heard in PC audio")
            return _SERIOUS_HEARD
        if who.request and who.request.pc_overlap:
            # A caller's voice from the speakers may be what the microphone heard (#86), and
            # nothing asks: refused, as heard in PC audio is.
            self.audit.record("tool_rejected", op=op.name, reason="serious, PC audio just played")
            return _SERIOUS_OVERLAP
        if who.request and who.request.scheduled:
            # Nobody may be there, and the words came from a request set earlier (ADR 0041).
            self.audit.record("tool_rejected", op=op.name, reason="serious, scheduled")
            return _SERIOUS_SCHEDULED
        return None

    def record(self, op: Operation, digest: str, result: Result) -> None:
        """Audit what a call that ran returned: its text only where the operation allows that."""
        shown: dict[str, object] = (
            {"picture": result.picture, "caption": result.caption} if result.picture else {}
        )
        if result.acted:
            shown["acted"] = True
        text = op.kept_text(result.text) if op.kept_text is not None else result.text
        kept = (
            {"text": redact(text)[:MAX_AUDIT_TEXT]}
            if op.audit_text
            else {
                "text_sha256": hashlib.sha256(result.text.encode()).hexdigest(),
                "chars": len(result.text),
            }
        )
        self.audit.record("tool_result", op=op.name, action=digest, ok=result.ok, **kept, **shown)

    def over_limit(self, op: Operation, digest: str) -> Result | None:
        """Refuse a side effect early, before it is prepared, when the window is already full.

        It counts nothing: a place is taken only once the action may run (`run_counted`).
        """
        if not op.side_effect or not self.actions.full():
            return None
        return self._limited(op, digest)

    def run_counted(self, op: Operation, args: dict[str, Any], digest: str) -> Result | Failed:
        """Take a side effect's place in the window right before it runs, then run it.

        Called once the action is allowed, so a refused action takes no place. The window can
        fill after the early check (another Jarvis process acts meanwhile); then the action is
        refused instead.
        """
        if op.side_effect and not self.actions.take():
            return Failed(self._limited(op, digest))
        with self.contained_scope(op):
            return self.attempt(op.run, op, args, digest)

    def _limited(self, op: Operation, digest: str) -> Result:
        """Audit a side effect refused by the cap on actions in a window, and say why."""
        limit, window_s = self.actions.limit, self.actions.window_s
        self.audit.record("action_limit", op=op.name, action=digest, limit=limit, window_s=window_s)
        span = self.actions.span()
        return Result(
            self.actions.refusal(),
            ok=False,
            spoken=f"That's {limit} actions in {span}, the most I take, so I didn't do that one. "
            "Ask again in a few minutes.",
        )

    @staticmethod
    def _serious(op: Operation, args: dict[str, Any]) -> str:
        """Return why this call is serious (`Operation.serious`), or "".

        The operation's check is code that may fail: a failure makes the call serious, so it is
        refused where a serious call is, never run on a guess.
        """
        if op.serious is None:
            return ""
        try:
            return op.serious(args)
        except Exception:
            log.exception("%s could not tell whether a call is serious; counted serious", op.name)
            return "its check failed"

    def attempt[T](
        self, step: Callable[[dict[str, Any]], T], op: Operation, args: dict[str, Any], digest: str
    ) -> T | Failed:
        """Run an operation's `prepare` or `run`; return its value, or the failure to report.

        `failure` says what the model reads of it.
        """
        try:
            return step(args)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - reported to the model
            failed = failure(exc, op, args, web=bool(self.web_root))
            self.audit.record(failed.event, op=op.name, action=digest, **failed.fields)
            return Failed(failed.result, nudge=failed.nudge)
