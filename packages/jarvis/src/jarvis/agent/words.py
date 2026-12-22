"""The `Agent` layer that cuts a reply or call that is too long and words how a request ends."""

import json
import re
from typing import TYPE_CHECKING, Any

from jarvis.agent.claims import (
    asks_what_was_meant,
    claimed_deeds,
    claims_action,
    claims_verification,
    guessed_reading,
    own_words,
    partial_reply,
    report_of,
    tells_program_state,
)
from jarvis.agent.constants import (
    ASKED_FIRST_REMINDER,
    CUT_SHORT,
    FAILED_REMINDER,
    LOOKED_REMINDER,
    LOOPED,
    MAX_AUDIT_TEXT,
    MAX_CARRY_ON,
    MAYBE_DONE,
    MORE_THAN_DONE_REMINDER,
    NO_ACTION,
    NO_ACTION_REMINDER,
    NOT_ALL,
    OPEN_APP,
    OPEN_TASKS_REMINDER,
    PART_FAILED_REMINDER,
    QUIET_OVERRULED,
    STOPPED,
    UNCERTAIN_REMINDER,
    UNDONE,
    UNLOOKED_REMINDER,
    WHOLE_SHARE,
    WORDS_REMINDER,
)
from jarvis.agent.content import answer_chars, part_chars
from jarvis.agent.endings import (
    missed_actions,
    noted,
    nothing_said,
    too_many_steps,
    with_status,
)
from jarvis.agent.longrun import AgentLongRun
from jarvis.jsonutil import obj, objs
from jarvis.replyguard import Trimmed, trimmed
from jarvis.sentences import looped_at
from jarvis.speechlang import STATUS_LINES

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jarvis.agent.stream import ReplyStream
    from jarvis.agent.turn import TurnState
    from jarvis.operations import Result


_UNCONFIRMED = "I could not confirm that claim. Only the recorded checks establish what passed."


class AgentWords(AgentLongRun):
    """Cutting a reply or a call that is too long, and the words a request ends on."""

    def _reminder(self, text: str) -> str:
        if not self._registry.web_root:
            return text
        return (
            text.replace("The owner has not seen your last reply, so give", "Give")
            .replace("The owner has not seen your last reply.", "Give a full answer in chat.")
            .replace("the owner", "the user")
            .replace("The owner", "The user")
        )

    def _carry_on(self, turn: TurnState, text: str, *, written: bool = False) -> bool:
        """Send the model back to its open tasks after words alone; True when it was.

        A model that writes what it will do next ("now the files") and calls nothing has ended
        the request with its todo list still open, as has one that answers with `no_action`
        ("say continue"), whose call is `written` into the conversation already. It is sent back
        once per stretch of work: an answer right after being sent back stands, as does the last
        step's.
        """
        if not turn.open_tasks or turn.last or turn.carrying_on or turn.carried_on >= MAX_CARRY_ON:
            return False
        if turn.client and turn.stuck:
            return False
        turn.carried_on += 1
        turn.carrying_on = True
        self._audit.record("carried_on", open_tasks=turn.open_tasks)
        count = turn.open_tasks
        reminder = OPEN_TASKS_REMINDER.format(count=count, s="" if count == 1 else "s")
        if turn.client:
            turn.repeated = 0
            reminder = (
                f"Open tasks remaining: {count}. Continue authorized work with the next tool "
                "call. Respect refusals. If blocked, report what remains and why. Ask only "
                "for a decision or information you need."
            )
        if not written:
            turn.messages.append({"role": "assistant", "content": text})
        turn.messages.append({"role": "user", "content": self._reminder(reminder)})
        return True

    def _unworded(self, turn: TurnState, reminder: str) -> str | None:
        """Return what to say for an answer with no words to speak, or None after asking once.

        That is a reply call without words (left alone, the forced reply after a repeat could
        come back empty until the step cap) or a tool call written as text. The model is asked
        once with `reminder`, even after an action that succeeded (a screenshot it was to
        describe), then the owner hears what `_wordless` says.
        """
        if turn.last or turn.wordless:
            return too_many_steps(turn) if turn.last else nothing_said(turn)
        turn.wordless = True
        turn.messages.append({"role": "user", "content": self._reminder(reminder)})
        return None

    @staticmethod
    def _salvage(calls: list[dict[str, Any]]) -> str | None:
        """Return the words of a no_action reply the length limit cut off mid-call, if any."""
        if len(calls) != 1:
            return None
        function = obj(calls[0].get("function"))
        if str(function.get("name")) != NO_ACTION:
            return None
        arguments = function.get("arguments")
        if not isinstance(arguments, str):
            return None
        try:
            json.loads(arguments)
        except ValueError:
            words = own_words((partial_reply(arguments) or "").strip()).strip()
            return words or None
        return None  # whole: the reply call runs as usual

    @classmethod
    def _whole(cls, call: dict[str, Any]) -> bool:
        """Whether a call's arguments arrived whole, as JSON the call can be read from.

        It is asked only of a message the length cap cut off, so a call with no arguments at all
        was cut before they came: it is not read as a call without any.
        """
        raw = obj(call.get("function")).get("arguments")
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return False
        try:
            cls._arguments(obj(call.get("function")))
        except ValueError, RecursionError:
            return False
        return True

    def _whole_part(self, call: dict[str, Any]) -> dict[str, Any] | None:
        """Return a cut call as one on the part of it that arrived whole (`Operation.cut_args`)."""
        function = obj(call.get("function"))
        op, raw = self._registry.get(str(function.get("name", ""))), function.get("arguments")
        if op is None or op.cut_args is None or not isinstance(raw, str):
            return None
        kept = op.cut_args(raw)
        if kept is None:
            return None
        return {**call, "function": {"name": op.name, "arguments": json.dumps(kept)}}

    def _part_note(self, name: str, *, used: bool) -> str:
        """Return what the model is told about a cut call that was run on its whole part.

        `used` says the part did what it was for; one refused or failed is not to be skipped.
        """
        op = self._registry.get(name)
        part = part_chars(self._limits.reply_tokens)
        how = f": {op.in_parts}" if op is not None and op.in_parts else ""
        cut = "This call was cut off at the length limit of one answer, so only its start arrived"
        size = f"each at most about {part} characters"
        if not used:
            return f"{cut}. Send a call this long as several{how}, {size}."
        return (
            f"{cut} and was used. Send the rest from there in further calls{how}, {size}. "
            "Do not send the start again."
        )

    def _silent(self, turn: TurnState, results: list[Result], *, after: int = 0) -> bool:
        """Return whether one message's calls end the request in silence (`stay_quiet`).

        Silence never hides a failure: beside a call that failed, a quiet call's result becomes
        `QUIET_OVERRULED` and the request goes on, so the owner hears what went wrong. The
        results' messages are the last ones of the conversation, but for `after` more.
        """
        if not any(result.quiet for result in results):
            return False
        if all(result.ok or result.quiet for result in results):
            return True
        end = len(turn.messages) - after
        for message, result in zip(turn.messages[end - len(results) : end], results, strict=True):
            if result.quiet:
                message["content"] = QUIET_OVERRULED
        self._audit.record("quiet_overruled")
        return False

    def _cut_note(self, name: str) -> str:
        """Return what the model is told about a call of `name` cut off at the length cap."""
        chars = answer_chars(self._limits.reply_tokens)
        op = self._registry.get(name)
        schema = op.tool_schema()["function"]["parameters"] if op else {}
        properties = obj(schema.get("properties"))
        part = part_chars(self._limits.reply_tokens)
        content_limit = obj(properties.get("content")).get("maxLength")
        if type(content_limit) is int:
            part = min(part, content_limit)
        note = (
            f"Not run: this call was cut off at the length limit of one answer (about {chars} "
            "characters), so it was not run."
        )
        for key, schema in properties.items():
            if "append" in (obj(schema).get("enum") or []):
                return (
                    f"{note} Send long text in parts, each in its own call and at most about "
                    f"{part} characters: the first part as usual, then each next one with "
                    f"{key} append."
                )
        if op is not None and op.in_parts:
            return (
                f"{note} Send it in parts: {op.in_parts}, each call at most about {part} "
                "characters."
            )
        whole = chars * WHOLE_SHARE // 100 // 100 * 100  # all of it must fit in the one answer
        if type(content_limit) is int:
            whole = min(whole, content_limit)  # the tool's own limit on its text, when smaller
        return (
            f"{note} Make it shorter, at most about {whole} characters in all, and call it again."
        )

    def _cut(self, stream: ReplyStream | None) -> None:
        """Stop a stream whose words turned out not to be the reply, and audit what was heard."""
        if stream is None:
            return
        stream.stop()
        if stream.cut and not stream.audited:
            stream.audited = True
            self._audit.record("spoken_before_tool_call", text=stream.spoken[:MAX_AUDIT_TEXT])

    @staticmethod
    def _no_action_reply(calls: list[dict[str, Any]], results: list[Result]) -> str | None:
        """Return the words a lone no_action call carried, or None when the model must answer.

        They are the model's own answer, so they get the same claim check as a reply in words.
        """
        if len(calls) != 1 or str(obj(calls[0].get("function")).get("name")) != NO_ACTION:
            return None
        (result,) = results
        answer = own_words(result.spoken.strip()).strip() if result.ok else ""
        return answer or None

    def _wordless(self, turn: TurnState) -> str | None:
        """Return what to say for an answer without words, or None after asking for words once.

        After an action whose result was `ok` it is "Done."; otherwise the model is asked once to
        answer in words, then the owner hears `nothing_said` (an action that ran but did not
        finish is never "Done.").
        """
        if turn.last:
            return too_many_steps(turn)
        if turn.clean and not turn.uncertain:
            return "Done."
        if turn.wordless:
            return nothing_said(turn)
        turn.wordless = True
        turn.messages.extend(
            (
                {"role": "assistant", "content": ""},
                {"role": "user", "content": self._reminder(WORDS_REMINDER)},
            )
        )
        return None

    def _ended_by_limit(self, reply: str, *, guard: bool) -> str:
        """Return a reply the reply limit ended, noted so, or cut where it looped (`looped_at`)."""
        if guard and (at := looped_at(reply)) is not None:
            self._audit.record("reply_repeated", text=reply[:MAX_AUDIT_TEXT])
            return noted(reply[:at], LOOPED)
        return noted(reply, CUT_SHORT)

    def _final(
        self, turn: TurnState, reply: str, *, guard: bool = True, cut: bool = False
    ) -> str | None:
        """Return the reply to speak, or None after asking the model to correct a false claim.

        A reply that says something was done when no tool succeeded is challenged once; if the
        model says it again, the owner hears that it was not done instead. With `guard`, a stock
        interjection before the answer and a closing offer of more help are dropped first
        (`replyguard`). `cut` says the reply limit ended the reply: it gets a note saying so, or,
        when it repeats itself right up to the cut, is cut where it starts to (`looped_at`) and
        says that instead. A reply the model ended itself never loops, however often its lines
        come back. Words the owner asked to hear a number of times are never cut, since the copies
        are made here, not by the model.
        """
        # Memory's mark of a stopped request is never the model's to say.
        reply = reply.replace(STOPPED, "").strip() or reply
        if cut:
            reply = self._ended_by_limit(reply, guard=guard)
        guarded = trimmed(reply) if guard else Trimmed(reply)
        if guarded.lead or guarded.offer:
            self._audit.record("reply_trimmed", lead=guarded.lead, offer=guarded.offer)
            reply = guarded.reply
        # The claim checks read English: a reply in another language passes them and gets
        # Jarvis's own word on what did not go through in that language instead (A-05).
        lines = STATUS_LINES.get(self._language())
        if self._sent_to_look(turn, reply):
            return None
        checked = self._claim_checked(turn, reply, lines)
        if (
            self._registry.web_root
            and checked
            and not cut
            and not turn.open_tasks
            and not (turn.uncertain or turn.stopped)
        ):
            self._audit.record("web_answer_complete")
        if (
            checked is not None
            and self._registry.client
            and turn.request
            and turn.request.served_ports
        ):
            return self._site_report(checked, turn.request.served_ports[-1]())
        return checked

    @staticmethod
    def _site_report(reply: str, port: int | None) -> str:
        """Keep the runner's checked URL when prose is missing, malformed or unverified."""
        if port is None:
            return "The local site stopped before I could share it."
        url = f"http://127.0.0.1:{port}/"
        links = re.findall(r"https?://(?:localhost|127[.]0[.]0[.]1):[^\s)>`]+", reply)
        if links and all(link.rstrip(".,!") == url for link in links):
            return reply
        receipt = f"Bun served the page at {url}\nKeep this chat open to use it."
        if links or reply == _UNCONFIRMED:
            return receipt + "\nI could only confirm that the page loaded."
        return f"{receipt}\n\n{reply}"

    def _claim_checked(
        self, turn: TurnState, reply: str, lines: Mapping[str, str] | None
    ) -> str | None:
        """Return the reply once its claims of deeds are checked, or None after challenging one."""
        if self._registry.client and turn.actions and claims_verification(reply):
            # Only scoped runner results confer verification. Model prose cannot expand them.
            return self._scope_report(turn, reply)
        if turn.succeeded and not turn.uncertain:
            return self._partial(turn, reply) if lines is None else with_status(reply, turn, lines)
        if not claims_action(report_of(reply), worked=turn.worked):
            return reply if lines is None else with_status(reply, turn, lines)
        if turn.nudged:
            self._audit.record("claim_replaced", text=reply[:MAX_AUDIT_TEXT])
            if lines is not None:
                return lines["maybe" if turn.uncertain else "undone"]
            return MAYBE_DONE if turn.uncertain else UNDONE
        turn.nudged = True
        self._audit.record("claimed_without_action", text=reply[:MAX_AUDIT_TEXT])
        if turn.uncertain:
            reminder = UNCERTAIN_REMINDER
        elif turn.tried:
            reminder = FAILED_REMINDER
        elif any(not action.startswith(NO_ACTION) for action in turn.actions):
            reminder = LOOKED_REMINDER
        else:
            reminder = NO_ACTION_REMINDER
        turn.messages.extend(
            (
                {"role": "assistant", "content": reply},
                {"role": "user", "content": self._reminder(reminder)},
            )
        )
        return None

    def _scope_report(self, turn: TurnState, reply: str) -> str | None:
        if turn.nudged or turn.last:
            return _UNCONFIRMED
        turn.nudged = True
        reminder = (
            "Lead with the checked URL and say when the server stops. Briefly state any "
            "real failure or unchecked behavior. Avoid a tool log or broad testing claims."
            if turn.request and turn.request.served_ports
            else "Report what the runner observed and what remains unchecked. "
            "Use exact measurements and exit codes. Avoid general verification claims."
        )
        turn.messages.extend(
            (
                {"role": "assistant", "content": reply},
                {"role": "user", "content": self._reminder(reminder)},
            )
        )
        return None

    def _sent_to_look(self, turn: TurnState, reply: str) -> bool:
        """Challenge a reply nothing stands behind (`_unlooked`); True when it was."""
        if tool := self._guessed(turn, reply):
            self._look_instead(turn, reply, tool)
            return True
        reminder = self._unlooked(turn, reply)
        if reminder is None:
            return False
        turn.unlooked = True
        self._audit.record("reply_unlooked", text=reply[:MAX_AUDIT_TEXT])
        turn.messages.extend(
            (
                {"role": "assistant", "content": reply},
                {"role": "user", "content": self._reminder(reminder)},
            )
        )
        return True

    def _guessed(self, turn: TurnState, reply: str) -> str:
        """Return the tool that would tell the time or temperature a reply made up, or ""."""
        if turn.unlooked or turn.last or turn.foreign or self._looked(turn):
            return ""
        own = turn.messages[turn.first :]
        calls = (obj(c.get("function")) for m in own for c in objs(m.get("tool_calls")))
        if turn.refused or any(call.get("name") != NO_ACTION for call in calls):
            return ""  # a look-up that was refused or failed is the reply's to tell
        asked = "\n".join(str(m["content"]) for m in turn.messages if m["role"] == "user")
        tool = guessed_reading(reply, asked)
        return tool if tool and self._registry.get(tool) is not None else ""

    def _look_instead(self, turn: TurnState, reply: str, tool: str) -> None:
        """Drop a made-up reading and have the same step run again with a tool call required.

        Told that it made the figure up, the model insists that it looked, so the draft is not
        shown to it. After a reply call, which is a tool call too, the look-up itself is named.
        """
        turn.unlooked = turn.must_look = True
        self._audit.record("reply_unlooked", text=reply[:MAX_AUDIT_TEXT])
        if turn.messages[-1]["role"] == "tool":
            turn.must_look = tool
            while turn.messages.pop()["role"] == "tool":
                pass

    @staticmethod
    def _looked(turn: TurnState) -> bool:
        return any(not action.startswith(NO_ACTION) for action in turn.actions)

    def _unlooked(self, turn: TurnState, reply: str) -> str | None:
        """Return what to tell the model of a reply no call of this request stands behind.

        That is a program said to be open or running, which an earlier turn cannot tell, when no
        tool was tried, or a question what the owner meant, when no action was. Once for the
        owner's words, and only where programs can be opened; said again, the reply stands.
        """
        if turn.unlooked or turn.last or turn.foreign or self._registry.get(OPEN_APP) is None:
            return None
        if not self._looked(turn) and tells_program_state(reply):
            return UNLOOKED_REMINDER
        if not turn.tried and self._said() == "voice" and asks_what_was_meant(reply):
            return ASKED_FIRST_REMINDER
        return None

    def _partial(self, turn: TurnState, reply: str) -> str | None:
        """Return the reply after some action succeeded, or None after challenging it once.

        It is challenged when it says more deeds were done than the actions that succeeded, or
        says anything was done after an action failed, since it may claim the one that failed.
        Said again, it stands, unless it still claims more than succeeded after a failure: then
        `NOT_ALL` follows it. With nothing failed it is said as it is, since a reply may tell one
        deed in two clauses.
        """
        missed = missed_actions(turn)
        deeds = claimed_deeds(reply, worked=self._registry.client and turn.worked and not turn.lost)
        if not deeds or (not missed and deeds <= turn.wins):
            return reply
        if turn.nudged:
            if deeds <= turn.wins:
                return reply
            self._audit.record(
                "claim_partly" if missed else "claim_kept", text=reply[:MAX_AUDIT_TEXT]
            )
            return f"{reply} {NOT_ALL}" if missed else reply
        turn.nudged = True
        self._audit.record("claimed_without_action", text=reply[:MAX_AUDIT_TEXT])
        reminder = (
            PART_FAILED_REMINDER.format(failed=", ".join(missed), done=", ".join(sorted(turn.won)))
            if missed
            else MORE_THAN_DONE_REMINDER.format(done=", ".join(sorted(turn.won)))
        )
        turn.messages.extend(
            (
                {"role": "assistant", "content": reply},
                {"role": "user", "content": self._reminder(reminder)},
            )
        )
        return None
