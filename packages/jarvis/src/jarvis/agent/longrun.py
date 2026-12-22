"""The `Agent` layer for work that goes on for hours: its context in room, its progress watched.

Web summarizes early. Other channels trim arguments and results first. After a summary
the run goes on at once, as many times as it needs, with the owner's words, the todo list and what
was read still marked as they were (ADR 0033, 0042). A request is also told to stop and report once
it goes nowhere (`Limits.no_progress_calls`). Each step tells the front end how full the context
is, and a snapshot is handed out now and then to carry the work on in a new process
(`Hooks.checkpoint`, `Agent.handle(..., resume=...)`).
"""

import contextlib
import copy
import hashlib
import json
import logging
import os
import re
import secrets
import stat
from typing import TYPE_CHECKING, Any, override

from jarvis.agent.claims import asked_args
from jarvis.agent.constants import (
    CARRY_ON,
    CHECKPOINT_EVERY,
    CLEAR_ROOM_SHARE,
    CLEARED_KEEP,
    COMPACTED_HEAD,
    CONTEXT_MARGIN,
    CUT_ARG_KEEP,
    CUT_ARG_OVER,
    KEEP_EXCHANGES,
    KEEP_TAIL_SHARE,
    LEDGER_KEEP,
    LEDGER_LINE,
    MIN_FOLD,
    NO_ACTION,
    SUMMARY_CHUNK_SHARE,
    SUMMARY_GOAL_SHARE,
    SUMMARY_TOKENS,
    TOUCHED_KEEP,
    WORK_SUMMARY_PROMPT,
    WORK_SUMMARY_TOKENS,
)
from jarvis.agent.content import message_cost, message_text
from jarvis.agent.digest import (
    excerpt,
    rendered,
    result_limit,
    short_reply,
    short_result,
    summary_tokens,
)
from jarvis.agent.limits import call_name
from jarvis.agent.turn import REPEATED, kept_work
from jarvis.agent.usage import AgentUsage
from jarvis.callgate import PATH_ARG
from jarvis.jsonutil import obj, objs
from jarvis.memory import CHARS_PER_TOKEN, HEARD_STEERED, NOTED, STEERED, tokens
from jarvis.model import ModelCancelledError
from jarvis.operations import REMEMBERED_ORIGINS, FileReference, Heard, inert, validate_args
from jarvis.policy import Origin
from jarvis.todos import NAME as TODO_WRITE
from jarvis.todos import Status

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from jarvis.agent.hooks import Hooks
    from jarvis.agent.turn import TurnState
    from jarvis.operations import Operation, Request, Result

log = logging.getLogger(__name__)

SNAPSHOT_VERSION = 1
_WORDS = (
    STEERED,
    STEERED.replace("owner", "user"),
    NOTED,
    HEARD_STEERED,
)  # what starts a line the owner or PC audio added
_MARKS = {Status.COMPLETED.value: "x", Status.IN_PROGRESS.value: ">", Status.PENDING.value: " "}
RESUMED = (
    "Jarvis was restarted while you worked, so your messages were lost; the files you wrote are "
    "still there."
)
FRESH = "Nothing of your work was kept: read the request again and begin with the todo list."


_CLEAR_NOTE = " (the rest was cleared to make room)"
_MIN_PERSIST_PREVIEW = 96
_SAFE_PART = re.compile(r"[^A-Za-z0-9_-]+")
_MAX_PERSIST_BYTES = 16 * 1024 * 1024


def _open_private_dir(parent_fd: int, name: str) -> int:
    """Open or create a private 0700 subdirectory without following symlinks."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open(name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        os.mkdir(name, 0o700, dir_fd=parent_fd)
        fd = os.open(name, flags, dir_fd=parent_fd)
    os.fchmod(fd, 0o700)
    return fd


def _reuse_persisted(session_fd: int, filename: str) -> bool:
    """Return whether `filename` already exists as an owner-private regular single-link file."""
    try:
        st = os.stat(filename, dir_fd=session_fd, follow_symlinks=False)
    except OSError:
        return False
    return (
        stat.S_ISREG(st.st_mode)
        and st.st_nlink == 1
        and st.st_uid == os.getuid()
        and (st.st_mode & 0o077) == 0
    )


def _write_persisted_file(root_fd: int, session: str, call_id: str, text: str) -> str:
    tmp_fd = results_fd = session_fd = -1
    try:
        tmp_fd = _open_private_dir(root_fd, ".tmp")
        results_fd = _open_private_dir(tmp_fd, "tool-results")
        safe_session = _SAFE_PART.sub("", session)[:48] or "session"
        session_fd = _open_private_dir(results_fd, safe_session)
        stem = _SAFE_PART.sub("", call_id)[:32] or "tool"
        raw = text.encode("utf-8", errors="replace")[:_MAX_PERSIST_BYTES]
        digest = hashlib.sha256(f"{call_id}:{len(raw)}".encode() + raw).hexdigest()[:12]
        filename = f"{stem}-{digest}.txt"
        if not _reuse_persisted(session_fd, filename):
            stage = f".stage-{secrets.token_hex(8)}"
            out_fd = os.open(
                stage,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=session_fd,
            )
            try:
                os.fchmod(out_fd, 0o600)
                view = memoryview(raw)
                while view:
                    written = os.write(out_fd, view)
                    view = view[written:]
            except BaseException:
                os.close(out_fd)
                with contextlib.suppress(OSError):
                    os.unlink(stage, dir_fd=session_fd)
                raise
            os.close(out_fd)
            os.replace(stage, filename, src_dir_fd=session_fd, dst_dir_fd=session_fd)
        return f"/tmp/tool-results/{safe_session}/{filename}"  # ruff: ignore[hardcoded-temp-file] - sandboxed scratch path
    finally:
        for fd in (session_fd, results_fd, tmp_fd):
            if fd >= 0:
                os.close(fd)


def persist_web_output(
    web_root: str | os.PathLike[str], session: str, call_id: str, text: str
) -> str | None:
    """Save a cleared Web tool output into `<web_root>/.tmp/tool-results/<session>/`."""
    try:
        root_fd = os.open(web_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        return _write_persisted_file(root_fd, session, call_id, text)
    except OSError:
        return None
    finally:
        os.close(root_fd)


def _cut_arguments(raw: object) -> str | None:
    """Return a call's arguments with every long string cut to its ends and size, else None."""
    if not isinstance(raw, str) or len(raw) <= CUT_ARG_OVER:
        return None
    try:
        args = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(args, dict):
        return None
    changed = False
    for key, value in args.items():
        if isinstance(value, str) and len(value) > CUT_ARG_OVER:
            half = CUT_ARG_KEEP // 2
            args[key] = (
                f"{value[:half]} … [cut to make room: {len(value)} characters] … {value[-half:]}"
            )
            changed = True
    return json.dumps(args, ensure_ascii=False) if changed else None


def _is_note(message: Mapping[str, Any]) -> bool:
    """Whether a message is Jarvis's own note on a condensed request (replaced each time)."""
    content = message.get("content")
    return (
        message.get("role") == "user"
        and isinstance(content, str)
        and (
            content.startswith((COMPACTED_HEAD, COMPACTED_HEAD.replace("owner", "user")))
            or content == CARRY_ON
        )
    )


def _is_words(message: Mapping[str, Any]) -> bool:
    """Whether a message is words that joined the request: the owner's steers, notes, PC audio."""
    content = message.get("content")
    return message.get("role") == "user" and isinstance(content, str) and content.startswith(_WORDS)


def _strings(value: object) -> list[str]:
    """Return the strings of a list a checkpoint holds, nothing else."""
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _line(name: str, args: str, *, ok: bool) -> str:
    return f"{name} {args}".strip()[:LEDGER_LINE] + ("" if ok else " (failed)")


def heard_row(heard: Heard, *, structural: bool = True) -> dict[str, object]:
    """Return an outside text as a checkpoint keeps it; `heard_again` reads it.

    `structural` says that a listing's names were kept apart from its text.
    """
    row: dict[str, object] = {
        "origin": heard.origin,
        "text": heard.text,
        "listing": heard.listing,
    }
    if structural and heard.listing:
        row.update(entries=[list(ref) for ref in heard.entries], prose=heard.prose)
    return row


def heard_again(row: dict[str, Any]) -> Heard:
    """Return the outside text of a row `heard_row` wrote, or of an older one."""
    origin, text = str(row.get("origin", "")), str(row.get("text", ""))
    entries = row.get("entries")
    if not isinstance(entries, list) or not isinstance(row.get("prose"), str):
        return Heard(
            origin,
            text,
            bool(row.get("listing")),
            (),
            text,
        )
    refs: list[FileReference] = []
    for ref in entries:
        if (
            not isinstance(ref, list)
            or len(ref) != len(FileReference._fields)
            or not all(isinstance(v, str) for v in ref)
        ):
            return Heard(origin, text)
        refs.append(FileReference(*ref))
    return Heard(origin, text, bool(row.get("listing")), tuple(refs), row["prose"])


def take_in(request: Request, heard: Heard) -> None:
    """Note outside text that another part of the request's work read."""
    request.saw(
        heard.origin,
        heard.text,
        printed=() if heard.listing else None,
        entries=heard.entries,
        prose=heard.prose,
    )


def clear_tool_result(
    text: str,
    *,
    web_root: str | os.PathLike[str] | None = None,
    session: str = "",
    call_id: str = "",
) -> str | None:
    """Return a strictly shorter cleared/persisted tool output, or `None` if already compact.

    Already-cleared or already-persisted results are skipped so prefix caches and original paths
    stay intact.
    """
    if len(text) <= CLEARED_KEEP or "<persisted-output " in text or text.endswith(_CLEAR_NOTE):
        return None
    saved_path = (
        persist_web_output(web_root, session or "session", call_id or "tool", text)
        if web_root
        else None
    )
    if saved_path:
        note = (
            f'\n<persisted-output path="{saved_path}">'
            f"Full output saved to {saved_path}; use read_file to inspect."
            "</persisted-output>"
        )
        preview_room = min(CLEARED_KEEP, len(text) - len(note) - 16)
        replacement = (
            short_result(text, preview_room) + note
            if preview_room >= _MIN_PERSIST_PREVIEW
            else short_result(text, CLEARED_KEEP - len(_CLEAR_NOTE)) + _CLEAR_NOTE
        )
    else:
        replacement = short_result(text, CLEARED_KEEP - len(_CLEAR_NOTE)) + _CLEAR_NOTE
    return replacement if len(replacement) < len(text) else None


class AgentLongRun(AgentUsage):
    """Keeping a long request in room, watching its progress, and handing out its checkpoints."""

    # --- telling the front end -------------------------------------------------------------------

    @staticmethod
    def _tell[T](hook: Callable[[T], None] | None, payload: T) -> None:
        """Hand `payload` to a front end's hook; a hook that fails never ends the request."""
        if hook is None:
            return
        try:
            hook(payload)
        except Exception:  # a front end's hook never ends a request
            log.exception("a hook of the request failed")

    def _tell_context(
        self, turn: TurnState, *, used: int | None = None, estimated: bool = True
    ) -> None:
        """Tell the front end how full the context is: from a call's own count, or an estimate."""
        if used is not None:
            turn.used = used
        hooks = turn.hooks
        if hooks is None or hooks.context is None:
            return
        self._tell(
            hooks.context,
            {
                "used": turn.used,
                "window": self._limits.context_tokens,
                "estimated": estimated,
                **({"prompt_tokens": turn.prompt_tokens} if not estimated else {}),
            },
        )

    def _call_made(self, turn: TurnState, counts: Mapping[str, int]) -> None:
        """Count a model call that answered and tell the front end the context it took.

        The count is the call's own (prompt and output) when the server gave one, else what the call
        was estimated to send.
        """
        turn.model_calls += 1
        if "prompt_tokens" in counts and "completion_tokens" in counts:
            turn.prompt_tokens = counts["prompt_tokens"]
            used = counts["prompt_tokens"] + counts["completion_tokens"]
            self._tell_context(turn, used=used, estimated=False)
        else:
            self._tell_context(turn, used=turn.estimate)

    def _tool_result_added(self, turn: TurnState, message: Mapping[str, Any]) -> None:
        """Count a tool result that joined the request in the context, and tell the front end."""
        turn.used = (turn.used or turn.estimate) + message_cost(message)
        self._tell_context(turn)

    # --- progress ---------------------------------------------------------------------------------

    def _note_call(
        self, turn: TurnState, call: Mapping[str, Any], op: Operation | None, result: Result
    ) -> None:
        """Note what one call did for the run: whether it was new, the call itself and its file.

        A call is new when its name and arguments (but the agent's own, such as the line it says
        beside them) were not made before in this request, and it worked.
        """
        name = call_name(call)
        function = obj(call.get("function"))
        try:
            args = obj(self._arguments(function))
        except ValueError, TypeError, RecursionError:
            args = {}
        own = op.agent_args() if op is not None else frozenset[str]()
        kept = {key: value for key, value in args.items() if key not in own}
        if result.ok and result is not REPEATED and name != NO_ACTION:
            key = hashlib.sha256(
                f"{name}\0{json.dumps(kept, sort_keys=True, default=str)}".encode()
            ).hexdigest()
            if key not in turn.made:
                turn.made.add(key)
                turn.progressed = True
        if self._registry.web_root:
            # The checkpoint already keeps delivered outside data. Do not turn a call's
            # argument echoes into new outside instructions on resumption.
            turn.ledger.append(_line(op.name if op else "unknown", "", ok=result.ok))
        else:
            turn.ledger.append(_line(name, asked_args(function), ok=result.ok))
        del turn.ledger[:-LEDGER_KEEP]
        path = kept.get(PATH_ARG)
        if result.ok and op is not None and op.side_effect and isinstance(path, str) and path:
            turn.touched.pop(path, None)
            turn.touched[path] = None
            while len(turn.touched) > TOUCHED_KEEP:
                del turn.touched[next(iter(turn.touched))]

    def _todo_rows(self, call: Mapping[str, Any]) -> list[dict[str, object]]:
        """Track the same validated rows that the plan operation accepted."""
        op = self._registry.get(TODO_WRITE)
        if op is None:
            return []
        try:
            args = self._arguments(obj(call.get("function")))
            rows = objs(validate_args(op, args).get("todos"))
        except ValueError, TypeError, RecursionError:
            return []
        return [
            {
                key: value
                for key, value in row.items()
                if key in {"content", "status", "activeForm"} and isinstance(value, str)
            }
            for row in rows
        ]

    def _after_step(self, turn: TurnState, hooks: Hooks) -> None:
        """Count a model call that did not end the request toward the guard, and checkpoint it."""
        turn.idle = 0 if turn.progressed else turn.idle + 1
        turn.progressed = False
        if hooks.checkpoint_each_step or turn.model_calls - turn.checkpointed >= CHECKPOINT_EVERY:
            self._checkpoint(turn, hooks)

    # --- keeping the request in room -----------------------------------------------------

    @staticmethod
    def _exchanges(turn: TurnState) -> list[int]:
        """Return where each call the model made in this request begins, in its messages."""
        return [
            at
            for at in range(turn.first + 1, len(turn.messages))
            if turn.messages[at].get("role") == "assistant" and turn.messages[at].get("tool_calls")
        ]

    def _tail(self, turn: TurnState, room: int) -> int:
        """Return where the newest exchanges, kept whole, begin.

        The last `KEEP_EXCHANGES`, fewer when they would take more than `KEEP_TAIL_SHARE` of the
        room; the very last is kept whatever it takes. The end of the messages when none was made.
        """
        starts = self._exchanges(turn)
        for keep in range(min(KEEP_EXCHANGES, len(starts)), 0, -1):
            at = starts[-keep]
            if sum(message_cost(m) for m in turn.messages[at:]) <= room * KEEP_TAIL_SHARE:
                return at
        return starts[-1] if starts else len(turn.messages)

    @staticmethod
    def _drop_old_thinking(turn: TurnState, tail: int, used: int) -> int:
        """Drop reasoning text from older tool-call messages before cutting arguments or results."""
        saved = 0
        for at in range(turn.first + 1, tail):
            message = turn.messages[at]
            if message.get("role") != "assistant" or not message.get("reasoning_content"):
                continue
            smaller = {k: v for k, v in message.items() if k != "reasoning_content"}
            saved += message_cost(message) - message_cost(smaller)
            turn.messages[at] = smaller
        return used - saved

    def _cut_old_arguments(self, turn: TurnState, tail: int, used: int) -> int:
        """Cut what old calls carried (a file's text, a long command) to its start and size.

        What identifies a call (its path, its mode) stays, and so does every call's shape: the
        arguments are still a JSON object. Return what the request takes after it.
        """
        saved = cut = 0
        for at in range(turn.first + 1, tail):
            message = turn.messages[at]
            calls = objs(message.get("tool_calls"))
            if message.get("role") != "assistant" or not calls:
                continue
            fresh: list[dict[str, Any]] = []
            changed = False
            for call in calls:
                function = obj(call.get("function"))
                arguments = _cut_arguments(function.get("arguments"))
                changed = changed or arguments is not None
                fresh.append(
                    call
                    if arguments is None
                    else {**call, "function": {**function, "arguments": arguments}}
                )
            if changed:
                smaller = {**message, "tool_calls": fresh}
                saved += message_cost(message) - message_cost(smaller)
                turn.messages[at] = smaller
                cut += 1
        if cut:
            self._audit.record("arguments_cut", calls=cut, tokens=saved)
        return used - saved

    @staticmethod
    def _outside_origin(turn: TurnState) -> str:
        """Return where the outside text this request read came from ("" when it read none)."""
        if turn.outside:
            return turn.outside
        if turn.request is None:
            return ""
        origins = sorted(o for o in turn.request.outside if o not in REMEMBERED_ORIGINS)
        return origins[0] if origins else ""

    def _work_note(
        self,
        turn: TurnState,
        summary: str,
        *,
        calls: Sequence[str] = (),
        dropped: int = 0,
        resumed: str = "",
    ) -> dict[str, str]:
        """Return the message that stands for the work condensed away.

        It holds the summary, the todo list and the files written, as data when anything it was
        written from was outside text.
        """
        parts = [summary.strip()] if summary.strip() else []
        if resumed:
            parts.append(resumed)
        if dropped:
            parts.append(
                f"(Older work could not be summarised, so {dropped} of its calls were dropped "
                "from here; the files written and the todo list below still stand.)"
            )
        if calls:
            parts.append("Calls made since, oldest first:\n" + "\n".join(f"- {c}" for c in calls))
        if turn.todo_rows:
            rows = (
                f"- [{_MARKS.get(str(row.get('status')), ' ')}] {row.get('content', '')}"
                for row in turn.todo_rows
            )
            parts.append("Todo list as you last set it:\n" + "\n".join(rows))
        if turn.touched:
            paths = list(turn.touched)[-5:] if self._registry.web_root else list(turn.touched)
            parts.append("Files you wrote or changed: " + ", ".join(paths))
        body = "\n\n".join(parts) or FRESH
        origin = self._outside_origin(turn)
        if origin:
            body = f'<data origin="{origin}">{inert(body)}</data>'
        if turn.request is not None and origin:
            # Web keeps the original evidence through compaction. The model summary
            # and todo text remain outside data. Host bookkeeping is not a new source.
            outside = [summary, *(str(row.get("content", "")) for row in turn.todo_rows)]
            turn.request.saw(origin, "\n".join(outside if self._registry.web_root else parts))
        header = (
            COMPACTED_HEAD.replace("owner", "user") if self._registry.web_root else COMPACTED_HEAD
        )
        return {"role": "user", "content": f"{header}\n{body}"}

    def _goal(self, turn: TurnState) -> str:
        """Return what every summary of the work starts with: the request and what led to it.

        A request can be one word ("sure") whose meaning is in the exchange before it. What PC
        audio said and what that exchange took from outside stay marked as data.
        """
        room = int(self._limits.context_tokens / self._ratio * CHARS_PER_TOKEN * SUMMARY_GOAL_SHARE)
        who = "user" if self._registry.web_root else "owner"
        if turn.pc_words:
            said = excerpt(inert("\n".join(turn.pc_words)), room // 2)
            words = f'<data origin="{Origin.PC_AUDIO.value}">{said}</data>'
        else:
            words = excerpt(turn.words, room // 2)
        parts = [f"The request, the goal of the work:\n{words}"]
        if turn.steered:
            parts.append(f"The {who} added since:\n" + excerpt("\n".join(turn.steered), room // 6))
        earlier = turn.messages[1 : turn.first]
        answered = next(
            (
                at
                for at in range(len(earlier) - 1, 0, -1)
                if earlier[at].get("role") == "assistant" and not earlier[at].get("tool_calls")
            ),
            0,
        )
        asked = next(
            (
                at
                for at in range(answered - 1, -1, -1)
                if earlier[at].get("role") == "user" and not _is_words(earlier[at])
            ),
            None,
        )
        if answered and asked is not None:
            parts.append(
                "The exchange before the request:\n"
                f"{who}: {short_reply(message_text(earlier[asked]), room // 6)}\n"
                f"assistant: {short_reply(message_text(earlier[answered]), room // 6)}"
            )
        return "\n\n".join(parts) + "\n\n"

    def _chunk_room(self, goal: str) -> int:
        """Return the characters of work one summary call reads beside `goal`."""
        window = int(self._limits.context_tokens / self._ratio)
        written = summary_tokens(self._limits.context_tokens, WORK_SUMMARY_TOKENS)
        fits = max(500, min(int(window * SUMMARY_CHUNK_SHARE), window - 2 * written - 600))
        return max(1500, int(fits * CHARS_PER_TOKEN) - len(goal))

    @staticmethod
    def _chunks(lines: list[str], room: int) -> list[str]:
        """Split the lines into pieces of work the model can read at once with its summary."""
        chunks: list[str] = []
        current: list[str] = []
        size = 0
        for line in lines:
            if current and size + len(line) > room:
                chunks.append("\n".join(current))
                current, size = [], 0
            current.append(line)
            size += len(line) + 1
        if current:
            chunks.append("\n".join(current))
        return chunks

    def _summarise(self, turn: TurnState, folded: list[dict[str, Any]]) -> tuple[str, bool, int]:
        """Return the summary of the work so far with `folded` in it.

        Also whether any of it was lost, and how many model calls it took.

        It reads the old summary and the work in pieces. Outside Web a failed piece is retried;
        failing again, the rest is dropped and what was summarised so far stands.
        """
        summary, calls = turn.summary, 0
        if turn.summary_failed:
            return summary, True, 0
        goal = self._goal(turn)
        room = self._chunk_room(goal)
        limit = result_limit(folded, room)
        lines = [line for message in folded if (line := rendered(message, limit))]
        written = summary_tokens(self._limits.context_tokens, WORK_SUMMARY_TOKENS)
        prompt = WORK_SUMMARY_PROMPT.format(words=max(120, written * 3 // 5))
        if self._registry.web_root:
            prompt = prompt.replace("owner", "user")
        for piece in self._chunks(lines, room):
            text = (
                goal
                + (f"Summary of the work so far:\n{summary}\n\n" if summary else "")
                + f"Work since then:\n{piece}"
            )
            got = None
            for _ in range(1 if self._registry.web_root else 2):
                calls += 1
                turn.summary_cost += tokens(prompt) + tokens(text)
                got = self._summary_call(prompt, text, tokens=written)
                if got:
                    turn.summary_cost += tokens(got)
                if got is not None:
                    break
            if got is None:
                turn.summary_failed = bool(self._registry.web_root)
                return summary, True, calls
            summary = got
        return summary, False, calls

    def _compact_request(self, turn: TurnState, schemas: int, room: int, used: int) -> int:
        """Condense the request's own work so far, so it goes on by itself; return what it takes.

        The messages after the system prompt, the remembered conversation and the owner's request
        become: the words that joined the request (kept verbatim), a note holding the model's
        summary of the work, the todo list and the files written, the newest exchanges whole and
        one line to carry on. Nothing is asked of the owner and no reply is made; the request,
        its clock, what it read and where from (`Request`) are the same ones. A summary that
        fails drops the oldest exchanges instead. Nothing is done when too little of the
        work is old enough to fold.
        """
        tail = self._tail(turn, room)
        region = turn.messages[turn.first + 1 : tail]
        words = [m for m in region if _is_words(m)]
        folded = [m for m in region if not (_is_words(m) or _is_note(m))]
        if sum(1 for m in folded if m.get("tool_calls")) < MIN_FOLD:
            return used
        # Before the summary calls, which take a while: a front end shows it is compacting.
        if (
            self._registry.web_root
            and not turn.summary_failed
            and sum(message_cost(m) for m in folded) < WORK_SUMMARY_TOKENS
        ):
            return used
        if not turn.summary_failed:
            self._audit.record("request_compacting", before=used)
        started = self._clock()
        turn.summary_cost = 0
        summary, dropped, asked = self._summarise(turn, folded)
        elapsed = round((self._clock() - started) * 1000)
        if (
            self._registry.web_root
            and asked
            and (
                dropped
                or not summary
                or tokens(summary) + 256 >= sum(message_cost(m) for m in folded)
            )
        ):
            # Leave every exchange intact. The hard-limit fallback may still trim
            # old outputs, but a failed chunk must never replace a valid summary.
            turn.summary_failed = True
            self._audit.record("request_summary_failed", before=used, elapsed_ms=elapsed)
            if turn.hooks is not None:
                self._tell(
                    turn.hooks.compacted,
                    {
                        "before": used,
                        "after": used,
                        "failed": True,
                        "estimated": True,
                        "summary_tokens": turn.summary_cost,
                        "elapsed_ms": elapsed,
                    },
                )
            return used
        turn.summary = summary
        for message in folded:
            self._release_read(turn, message)
        newest = [m for m in turn.messages[tail:] if not _is_note(m)]
        note = self._work_note(
            turn, summary, dropped=sum(1 for m in folded if m.get("tool_calls")) if dropped else 0
        )
        turn.messages[turn.first + 1 :] = [
            *words,
            note,
            *newest,
            {"role": "user", "content": CARRY_ON},
        ]
        turn.ledger.clear()
        turn.compactions += 1
        turn.last_compaction_call = turn.model_calls
        after = schemas + sum(message_cost(m) for m in turn.messages)
        self._audit.record(
            "request_compacted",
            before=used,
            after=after,
            folded=len(folded),
            kept=len(newest),
            summary_calls=asked,
            dropped=dropped,
            n=turn.compactions,
        )
        hooks = turn.hooks
        if hooks is not None:
            detail = {"before": used, "after": after}
            if self._registry.web_root:
                detail.update(
                    estimated=True,
                    trimmed=dropped,
                    elapsed_ms=elapsed,
                    summary_tokens=turn.summary_cost,
                    fixed_tokens=schemas
                    + sum(message_cost(m) for m in turn.messages[: turn.first + 1]),
                )
            self._tell(hooks.compacted, detail)
            self._tell_context(turn, used=after)
            self._checkpoint(turn, hooks)
        return after

    @override
    def _fit_memory(self, turn: TurnState, hooks: Hooks) -> None:
        """Summarize a full Web chat before anything of it is left out, as Claude Code does.

        The older requests go first, with what their tools returned, then the newest one's own
        work. What still does not fit, or could not be summarized, is trimmed as elsewhere.
        """
        if self._registry.web_root and turn.answered and not (turn.foreign or hooks.cancelled()):
            before, done = self._read_cost(), list[str]()
            older = sum(t.cost() for t in self._memory.turns[:-1])
            if self._crowded() and older > SUMMARY_TOKENS and self.compact(everything=True):
                done.append("summarized earlier requests")
            if self._crowded() and self._condense_latest(turn):
                done.append("summarized the newest request's work")
            self._settle_fit(before, done, hooks)
        super()._fit_memory(turn, hooks)

    def _condense_latest(self, turn: TurnState) -> bool:
        """Replace the work kept with the request just answered by a summary of it.

        The newest exchange stays word for word; only its tool calls and results are condensed,
        as the next request would otherwise find no room, or lose them unread.
        """
        kept = self._memory.turns[-1]
        folded = [m for m in kept.work if not (_is_words(m) or _is_note(m))]
        before = sum(message_cost(m) for m in kept.work)
        if turn.summary_failed or not folded or before < 2 * WORK_SUMMARY_TOKENS:
            return False
        self._audit.record("request_compacting", before=before)
        try:
            summary, lost, _ = self._summarise(turn, folded)
        except ModelCancelledError:
            return False
        turn.outside = turn.outside or kept.outside  # it may have drawn on remembered text
        note = self._work_note(turn, summary)
        if lost or not summary or message_cost(note) + 256 >= before:
            return False
        kept.work = [*(m for m in kept.work if _is_words(m)), note]
        self._audit.record("request_compacted", before=before, after=kept.cost(), n=1)
        return True

    @staticmethod
    def _refit_history(turn: TurnState, used: int, limit: int) -> int:
        messages = turn.messages
        # Calibration may have reduced the window after the first model call.
        # Shed complete old exchanges, never a tool call without its result.
        summary_end = 3
        start = (
            summary_end
            if turn.first >= summary_end
            and message_text(messages[1]).startswith("(A summary of our conversation so far.)")
            else 1
        )
        while used > limit and turn.first > 1:
            if start >= turn.first:
                start = 1
            end = next(
                (
                    i
                    for i in range(start + 1, turn.first)
                    if messages[i].get("role") == "user" and not _is_words(messages[i])
                ),
                turn.first,
            )
            used -= sum(message_cost(m) for m in messages[start:end])
            del messages[start:end]
            turn.first -= end - start
        for message in [*messages[turn.first + 1 :], messages[turn.first]]:
            if used <= limit:
                break
            if message.get("role") == "user" and isinstance(message.get("content"), list):
                before = message_cost(message)
                message["content"] = message_text(message) or "(Earlier image omitted.)"
                used -= before - message_cost(message)
        return used

    def _make_room(self, turn: TurnState, schemas: int) -> None:
        """Make the next call fit the window, cutting the oldest of this request's own work first.

        Web tries to summarize at the configured occupancy or earlier for reply headroom.
        When the call still does not fit, trim stale arguments and results first,
        then fall back to dropping whole exchanges. Keep recent tool pairs intact.
        """
        limit = int(
            max(0, self._limits.context_tokens - CONTEXT_MARGIN - self._limits.answer_tokens)
            / self._ratio
        )
        messages = turn.messages
        used = schemas + sum(message_cost(m) for m in messages)  # the messages hold the prompt
        turn.estimate = used
        # Decide before trimming. Otherwise many small cuts can indefinitely defer
        # a summary and the next Web worker inherits every tool exchange.
        window = int(self._limits.context_tokens / self._ratio)
        proactive = bool(self._registry.web_root) and used >= min(
            limit, int(self._limits.compact_at / self._ratio)
        )
        if used <= limit and (not proactive or turn.summary_failed):
            return
        if proactive and not turn.summary_failed:
            if turn.last_compaction_call >= 0 and turn.model_calls <= turn.last_compaction_call + 1:
                turn.immediate_refills += 1
            else:
                turn.immediate_refills = 0
            if turn.refilling:
                return
            try:
                used = self._compact_request(turn, schemas, window * 3 // 10, used)
            except ModelCancelledError:
                turn.stopped = True
                return
            if used <= limit:
                turn.estimate = used
                return
        self._trim_to_fit(turn, schemas, limit, used)

    def _trim_to_fit(self, turn: TurnState, schemas: int, limit: int, used: int) -> None:
        """Recover from pressure that the summary could not resolve."""
        messages = turn.messages
        before_trim = used
        prior_compactions = turn.compactions
        tail = self._tail(turn, limit)
        used = self._drop_old_thinking(turn, tail, used)
        if used > limit:
            used = self._cut_old_arguments(turn, tail, used)
        if used > limit:  # with room for the next steps too (`CLEAR_ROOM_SHARE`)
            used = self._clear_results(turn, tail, used, int(limit * (1 - CLEAR_ROOM_SHARE)))
        if used > limit:
            try:
                used = self._compact_request(turn, schemas, limit, used)
            except ModelCancelledError:  # stopped while it waited for the model's turn
                turn.stopped = True
                return
        used = self._clear_results(turn, len(messages), used, limit)
        if self._registry.web_root and used > limit:
            used = self._refit_history(turn, used, limit)
        if (
            self._registry.web_root
            and used < before_trim
            and turn.hooks is not None
            and prior_compactions == turn.compactions
        ):
            self._tell(
                turn.hooks.compacted,
                {"before": before_trim, "after": used, "estimated": True, "trimmed": True},
            )
        turn.estimate = used

    @staticmethod
    def _release_read(turn: TurnState, message: dict[str, Any]) -> None:
        """Allow a look-up whose result left the context to be made once more. Never an action."""
        if digest := turn.given.pop(id(message), None):
            turn.freed.add(digest)
            turn.seen.discard(digest)

    def _clear_results(self, turn: TurnState, stop: int, used: int, limit: int) -> int:
        """Clear the oldest tool results before message `stop` until the call fits; return its size.

        Each keeps both ends, including the closing data tag and any final status. Already-cleared
        or already-persisted results are skipped so prefix caches and original paths stay intact.
        """
        for idx, message in enumerate(turn.messages[turn.first : stop]):
            if used <= limit:
                break
            if message.get("role") != "tool":
                continue
            text = message_text(message)
            replacement = clear_tool_result(
                text,
                web_root=self._registry.web_root or None,
                session=turn.session or self._memory.session or "session",
                call_id=str(message.get("tool_call_id") or f"tool-{idx}"),
            )
            if replacement is None:
                continue
            self._release_read(turn, message)
            message["content"] = replacement
            used -= tokens(text) - tokens(replacement)
            self._audit.record("result_cleared", chars=len(text))
        return used

    # --- checkpoints and resuming ---------------------------------------------------------

    def _provenance(self, turn: TurnState) -> dict[str, object]:
        """Return what the request read and where from, for a new process to hold the same marks.

        It holds the outside text the request read (what the owner's own words are compared with,
        ADR 0042), so a checkpoint is as private as the conversation: never logged.
        """
        request = turn.request
        structural = request is not None and not request.printed
        held = {
            "outside": sorted(request.outside) if request else [],
            "first_outside": list(request.first_outside) if request else [],
            "heard": [
                heard_row(h, structural=structural) for h in (request.heard_text if request else [])
            ],
            "printed": sorted(request.printed) if request else [],
            "before": request.before if request else {},
            "turn_outside": turn.outside,
            "private": turn.private,
        }
        if self._registry.web_root:
            held.update(switched=self._switched, tried=turn.tried)
            if turn.won:  # so a reply after a restart may say what was done
                held.update(won=sorted(turn.won), wins=turn.wins)
        if request and request.lost_sources:
            held["lost_sources"] = sorted(request.lost_sources)
        return copy.deepcopy(held)

    def _checkpoint(self, turn: TurnState, hooks: Hooks) -> None:
        """Hand the front end a snapshot of the running request (`Hooks.checkpoint`)."""
        turn.checkpointed = turn.model_calls
        if hooks.checkpoint is None:
            return
        snapshot: dict[str, object] = {
            "version": SNAPSHOT_VERSION,
            "words": turn.words,
            "steers": list(turn.steered),
            "summary": turn.summary,
            "ledger": list(turn.ledger),
            "todos": copy.deepcopy(turn.todo_rows),
            "mode": self._mode,
            "provenance": self._provenance(turn),
            "elapsed_s": float(self._clock() - turn.started),
            "thorough": turn.thorough,
        }
        if hooks.checkpoint_each_step:
            snapshot["budget"] = {
                "calls": turn.calls,
                "lookups": turn.lookups,
                "model_calls": turn.model_calls,
                "steps": turn.steps_used,
            }
        if self._registry.web_root and self._limits.memory_detail == "full":
            # What the request read so far, for the next one should this one be stopped.
            work = kept_work(turn.messages[turn.first + 1 :])
            snapshot["work"] = [m for m in work if m.get("content") != CARRY_ON]
        self._tell(hooks.checkpoint, snapshot)

    @staticmethod
    def _restore_marks(turn: TurnState, held: object) -> None:
        """Take back what the request had read, as a checkpoint kept it: marks are never dropped."""
        marks = obj(held)
        request = turn.request

        def texts(key: str) -> list[str]:
            return [str(v) for v in marks.get(key) or [] if isinstance(v, str)]

        turn.outside = turn.outside or str(marks.get("turn_outside") or "")
        turn.private = turn.private or bool(marks.get("private"))
        if request is None:
            return
        request.outside.update(texts("outside"))
        request.first_outside.extend(
            o for o in texts("first_outside") if o not in request.first_outside
        )
        request.heard_text.extend(heard_again(h) for h in objs(marks.get("heard")))
        request.lost_sources.update(texts("lost_sources"))
        request.printed.update(texts("printed"))
        for tool, calls in obj(marks.get("before")).items():
            request.before.setdefault(tool, []).extend(objs(calls))

    def _resume_request(self, turn: TurnState, snapshot: Mapping[str, object]) -> None:
        """Make the request the work a checkpoint left: its steers, marks, todo list and summary.

        The model then carries on from the summary and the calls made since (`ledger`) as it does
        after a condensing, with the todo list set again where the front end shows it.
        """
        if (
            turn.hooks
            and turn.hooks.checkpoint_each_step
            and isinstance(budget := snapshot.get("budget"), dict)
        ):
            turn.calls = int(budget["calls"])
            turn.lookups = int(budget["lookups"])
            turn.model_calls = int(budget["model_calls"])
            turn.steps_used = int(budget["steps"])
        label = STEERED.replace("owner", "user") if self._registry.web_root else STEERED
        for words in _strings(snapshot.get("steers")):
            if words.strip():
                turn.steered.append(words)
                if turn.request is not None:
                    turn.request.added(words)
                turn.messages.append(
                    {
                        "role": "user",
                        "content": f"{label} {words}",
                    }
                )
        self._restore_marks(turn, snapshot.get("provenance"))
        if self._registry.web_root:
            marks = obj(snapshot.get("provenance"))
            self._switched = marks.get("switched") is not False
            turn.tried = marks.get("tried") is not False
            turn.won.update(name for name in _strings(marks.get("won")))
            turn.succeeded = bool(turn.won)
            wins = marks.get("wins")
            turn.wins = wins if type(wins) is int else len(turn.won)
        turn.todo_rows = self._restored_rows(snapshot.get("todos"))
        turn.open_tasks = sum(
            1 for r in turn.todo_rows if r.get("status") != Status.COMPLETED.value
        )
        self._restore_todos(turn)
        if snapshot.get("thorough"):
            turn.thorough = True
            turn.limit_s += max(0.0, self._limits.thorough_seconds - self._limits.max_seconds)
        turn.summary = str(snapshot.get("summary") or "")
        ledger = _strings(snapshot.get("ledger"))
        turn.messages.append(self._work_note(turn, turn.summary, calls=ledger, resumed=RESUMED))
        turn.messages.append({"role": "user", "content": CARRY_ON})
        self._audit.record(
            "request_resumed",
            elapsed=round(float(snapshot.get("elapsed_s") or 0), 1),  # ty: ignore[invalid-argument-type]
            summary=bool(turn.summary),
            calls=len(ledger),
            todos=len(turn.todo_rows),
        )
        turn.used = turn.estimate = sum(message_cost(m) for m in turn.messages)
        self._tell_context(turn)

    @staticmethod
    def _restored_rows(rows: object) -> list[dict[str, object]]:
        return [
            {
                k: v
                for k, v in row.items()
                if k in {"content", "status", "activeForm"} and isinstance(v, str)
            }
            for row in objs(rows)
        ]

    def _restore_todos(self, turn: TurnState) -> None:
        """Set the todo list again, where the front end shows it, from the checkpoint's."""
        op = self._registry.get(TODO_WRITE)
        if op is None or not turn.todo_rows:
            return
        try:
            op.run({"todos": turn.todo_rows})
        except Exception:  # the list is a help; the run goes on
            log.exception("the todo list could not be restored")
