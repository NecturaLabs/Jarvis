"""Speaking a reply while the model writes it: only words that will be the reply, never a claim
made before the action, nothing twice, and nothing after the owner speaks over Jarvis."""

import json
import random
from dataclasses import dataclass, field, replace
from itertools import pairwise
from typing import Any

import pytest
from test_agent import Clock, Counter, ScriptedModel, stream_pieces

from jarvis import agent as agent_module
from jarvis.agent import (
    CALL_AS_TEXT,
    MAX_STREAMED_CHARS,
    UNDONE,
    Agent,
    Hooks,
    claims_action,
    own_words,
    partial_reply,
)
from jarvis.agent.claims import streamed_words
from jarvis.agent.constants import LOOPED
from jarvis.audit import AuditLog
from jarvis.model import Delta
from jarvis.operations import (
    Lyric,
    Operation,
    OperationError,
    Registry,
    Result,
    Sound,
    UncertainOutcomeError,
)
from jarvis.replyguard import trimmed
from jarvis.sentences import (
    MAX_SAME_RUN,
    first_clause_end,
    sentence_end,
    split_sentences,
)
from jarvis.shortcuts import Reach, Shortcut
from jarvis_host import app
from jarvis_host.app import no_action_operation, quiet_operation


@dataclass
class Ear:
    """What the owner hears, and how far the model had written when each part was handed over."""

    model: ScriptedModel
    heard: list[str] = field(default_factory=list[str])
    when: list[int] = field(default_factory=list[int])
    hushes: int = 0
    quiets: int = 0
    hushed_at: list[int] = field(default_factory=list[int])
    stop_after: str = ""  # cancel the request once this has been heard
    cancelled: bool = False
    _pieces: int = 0

    def __post_init__(self) -> None:
        self.model.after_piece = self._piece

    def _piece(self, _number: int) -> None:
        self._pieces += 1  # pieces streamed so far, over every model call of the request

    def speak(self, text: str) -> None:
        self.heard.append(text)
        self.when.append(self._pieces)
        if self.stop_after and text == self.stop_after:
            self.cancelled = True

    def hush(self) -> None:
        self.hushes += 1
        self.hushed_at.append(self._pieces)

    def quiet(self) -> None:
        self.quiets += 1

    def hooks(self) -> Hooks:
        return Hooks(
            cancelled=lambda: self.cancelled,
            speak=self.speak,
            hush=self.hush,
            quiet=self.quiet,
        )


def _call(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    function = {"name": name, "arguments": json.dumps(args or {})}
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c1", "type": "function", "function": function}],
    }


def _say(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def _agent(
    model: ScriptedModel, ops: list[Operation], overrides: dict[str, str] | None = None
) -> tuple[Agent, AuditLog]:
    audit = AuditLog(None)
    registry = Registry([*ops, no_action_operation()])
    return Agent(model, registry, "system", audit, overrides or {}, clock=Clock()), audit


def _events(audit: AuditLog) -> list[object]:
    return [e["event"] for e in audit.events]


def test_a_spoken_answer_starts_before_the_model_has_finished_writing_it() -> None:
    reply = "Owls can turn their heads a long way. They hear very well. Goodnight."
    model = ScriptedModel([_call("no_action", {"reply": reply})])
    ear = Ear(model)
    agent, _ = _agent(model, [])

    assert agent.handle("tell me about owls", ear.hooks()) == reply

    assert ear.heard == [
        "Owls can turn their heads a long way.",
        "They hear very well.",
        "Goodnight.",
    ]
    assert ear.when[0] < ear.when[-1]  # the first sentence was handed over mid-stream
    assert model.streamed == [True]


def test_an_answer_after_a_tool_streams_and_may_report_what_was_done() -> None:
    counter = Counter()
    model = ScriptedModel([_call("pause"), _say("Paused it for you. It was at the chorus.")])
    ear = Ear(model)
    agent, _ = _agent(model, [counter.op("pause")])

    agent.handle("pause", ear.hooks())

    assert ear.heard == ["Paused it for you.", "It was at the chorus."]
    assert ear.when[0] < ear.when[-1]


def test_a_claim_before_any_action_is_never_spoken_while_streaming() -> None:
    counter = Counter()
    model = ScriptedModel(
        [
            _call("no_action", {"reply": "Sure thing. Paused it for you. Anything else?"}),
            _call("no_action", {"reply": "Paused it for you. Anything else?"}),
        ]
    )
    ear = Ear(model)
    agent, _ = _agent(model, [counter.op("pause")])

    assert agent.handle("pause", ear.hooks()) == UNDONE

    assert "Paused it for you." not in " ".join(ear.heard)
    assert ear.heard[-1] == UNDONE
    assert counter.runs == []


def test_a_claim_past_the_actions_that_succeeded_waits_for_the_check_while_streaming() -> None:
    counter = Counter()
    model = ScriptedModel(
        [
            _call("pause"),
            _call("no_action", {"reply": "Paused it. I also muted it. Anything else?"}),
            _call("no_action", {"reply": "Paused it. Nothing else was changed."}),
        ]
    )
    ear = Ear(model)
    agent, _ = _agent(model, [counter.op("pause"), counter.op("mute")])

    assert agent.handle("pause it and mute it", ear.hooks()) == (
        "Paused it. Nothing else was changed."
    )
    assert "I also muted it." not in " ".join(ear.heard)


def test_a_claim_after_an_ok_action_then_an_unsure_try_of_it_waits_for_the_check() -> None:
    counter = Counter()

    def unsure_the_second_time() -> None:
        if len(counter.runs) > 1:
            raise UncertainOutcomeError("timeout")

    model = ScriptedModel(
        [
            _call("send", {"q": "a"}),
            _call("send", {"q": "b"}),
            _call("no_action", {"reply": "Sent it. Anything else?"}),
            _call("no_action", {"reply": "The first went; the second may not have."}),
        ]
    )
    ear = Ear(model)
    agent, _ = _agent(model, [counter.op("send", then=unsure_the_second_time)])

    assert agent.handle("send a and b", ear.hooks()) == "The first went; the second may not have."
    assert "Sent it." not in " ".join(ear.heard)


def test_an_answer_opening_with_done_after_a_look_up_is_spoken_while_it_is_written() -> None:
    counter = Counter()
    reply = "Done - owls hunt at night. They hear very well. Their wings are quiet."
    model = ScriptedModel([_call("search", {"q": "owls"}), _call("no_action", {"reply": reply})])
    ear = Ear(model)
    agent, _ = _agent(model, [counter.op("search", side_effect=False)])

    assert agent.handle("look up owls", ear.hooks()) == reply

    # "Done -" before an answer claims nothing once a look-up worked: it is not held to the end.
    assert ear.heard[0].startswith("Done - owls hunt at night")
    assert ear.when[0] < ear.when[-1]


def test_an_answer_opening_with_done_when_nothing_worked_waits_for_the_check() -> None:
    counter = Counter()
    model = ScriptedModel(
        [
            _call("search", {"q": "owls"}),
            _call("no_action", {"reply": "Done - I saved it for you. Anything else?"}),
            _call("no_action", {"reply": "The search failed, so nothing was saved."}),
        ]
    )
    ear = Ear(model)
    failing = counter.op("search", side_effect=False, error=OperationError("down"))
    agent, _ = _agent(model, [failing])

    assert agent.handle("look up owls", ear.hooks()) == "The search failed, so nothing was saved."
    assert "saved it" not in " ".join(ear.heard)


_CALL_TEXT = (
    "<tool_call>\n<function=pc_watch>\n<parameter=window>\n9\n</parameter>\n"
    "<parameter=condition>\na chat line saying an item sold\n</parameter>\n</function>\n"
    "</tool_call>"
)


def test_a_tool_call_written_as_text_is_never_spoken_and_the_model_is_asked_again() -> None:
    # Regression: the model wrote a pc_watch call as text, and the voice read the markup out.
    model = ScriptedModel([_say(_CALL_TEXT), _say("No shop is open right now.")])
    ear = Ear(model)
    agent, audit = _agent(model, [])

    assert agent.handle("is a shop open?", ear.hooks()) == "No shop is open right now."

    assert not any("<" in heard for heard in ear.heard)
    assert model.seen[1][-1]["content"] == CALL_AS_TEXT
    assert "call_in_text" in [e["event"] for e in audit.events]


def test_words_before_a_tool_call_written_as_text_are_the_reply() -> None:
    model = ScriptedModel([_say(f"I'll keep watch for a sale. {_CALL_TEXT}")])
    ear = Ear(model)
    agent, _ = _agent(model, [])

    assert agent.handle("watch for a sale", ear.hooks()) == "I'll keep watch for a sale."
    assert not any("<" in heard for heard in ear.heard)


def test_tool_call_markup_shown_as_code_is_part_of_the_reply() -> None:
    reply = "Qwen writes a call as `<tool_call>` with `<function=name>` inside it."
    model = ScriptedModel([_say(reply)])
    agent, audit = _agent(model, [])

    assert agent.handle("how does qwen write a call?", Ear(model).hooks()) == reply
    assert "call_in_text" not in [e["event"] for e in audit.events]


def test_words_before_a_tool_call_stop_but_what_was_said_plays_to_its_end() -> None:
    counter = Counter()
    first = _call("pause")
    first["content"] = "Let me look. One moment."
    model = ScriptedModel([first, _say("Paused.")])
    ear = Ear(model)
    agent, audit = _agent(model, [counter.op("pause")])

    assert agent.handle("pause", ear.hooks()) == "Paused."
    assert ear.quiets == 0  # a reply is no request for silence

    # "One moment." was not finished when the call began, so it is never said; "Let me look."
    # passed the claim check, so it is heard to its end rather than cut off mid-word.
    assert ear.heard == ["Let me look.", "Paused."]
    assert ear.hushes == 0
    assert counter.runs == [{"op": "pause"}]
    assert "spoken_before_tool_call" in _events(audit)


def test_once_a_song_plays_words_written_before_the_next_verse_are_not_said() -> None:
    # A long song goes a verse to a sing call: a line said between verses breaks the song.
    song = Sound(b"\x01\x00" * 2400, 24000, (Lyric(0.0, 0.1, "la"),))
    played: list[object] = []
    sing = Operation(
        "sing",
        "Sing.",
        {
            "type": "object",
            "properties": {"verse": {"type": "integer"}},
            "additionalProperties": False,
        },
        lambda _args: Result("Sung.", sound=song),
    )
    first = _call("sing", {"verse": 1})
    first["content"] = "Here it comes. Listen."
    second = _call("sing", {"verse": 2})
    second["content"] = "And now the second verse. Here we go."
    model = ScriptedModel([first, second, _say("That was it.")])
    ear = Ear(model)
    agent, _ = _agent(model, [sing])
    hooks = ear.hooks()

    def play(sound: object) -> None:
        played.append(sound)
        ear.heard.append("<song>")

    reply = agent.handle("sing me a long song", replace(hooks, play=play))

    assert reply == "That was it."
    # The line before the first verse is heard; nothing between the verses is.
    assert ear.heard == ["Here it comes.", "<song>", "<song>", "That was it."], ear.heard


def test_a_window_draft_gets_the_first_clause_while_the_sentence_is_written() -> None:
    reply = "Here is what I found about the owls in the garden, and they sleep by day."
    model = ScriptedModel([_say(reply)])
    drafts: list[str] = []
    agent, _ = _agent(model, [])

    hooks = Hooks(draft=drafts.append)  # a window: no `speak`
    assert agent.handle("owls", hooks) == reply

    # The rest of the sentence reaches the window as the whole reply `handle` returns.
    assert drafts == ["Here is what I found about the owls in the garden,"]


def test_a_long_first_sentence_is_spoken_from_a_dash_and_nothing_is_lost_or_said_twice() -> None:
    reply = (
        "Tides come mainly from the pull of the Moon — the water bulges toward it on "
        "one side of the Earth. Most coasts see two high tides a day."
    )
    model = ScriptedModel([_call("no_action", {"reply": reply})])
    ear = Ear(model)
    agent, _ = _agent(model, [])

    assert agent.handle("how do tides work", ear.hooks()) == reply

    assert ear.heard == [
        "Tides come mainly from the pull of the Moon —",
        "the water bulges toward it on one side of the Earth.",
        "Most coasts see two high tides a day.",
    ]
    assert " ".join(ear.heard) == reply
    assert ear.when[0] < ear.when[1] < ear.when[2]


def test_the_channel_is_told_once_as_the_answer_s_words_begin() -> None:
    counter = Counter()
    reply = "Paused it for you. It was at the chorus."
    model = ScriptedModel([_call("pause"), _say(reply)])
    ear = Ear(model)
    told: list[int] = []  # how many pieces had been heard each time it was told
    agent, _ = _agent(model, [counter.op("pause")])

    hooks = replace(ear.hooks(), answering=lambda: told.append(len(ear.heard)))
    assert agent.handle("pause", hooks) == reply

    # Not for the tool call; once for the answer, before its first sentence was whole.
    assert told == [0]
    assert ear.heard == ["Paused it for you.", "It was at the chorus."]


def test_a_no_action_reply_tells_the_channel_as_its_words_begin() -> None:
    model = ScriptedModel([_call("no_action", {"reply": "It is sunny. Enjoy it."})])
    ear = Ear(model)
    told: list[int] = []
    agent, _ = _agent(model, [])

    agent.handle("weather", replace(ear.hooks(), answering=lambda: told.append(len(ear.heard))))

    assert told == [0]


def test_a_first_clause_before_a_tool_call_is_heard_and_nothing_more_of_the_message() -> None:
    counter = Counter()
    first = _call("pause")
    first["content"] = "Let me look into that for you, one moment while I do"
    model = ScriptedModel([first, _say("Paused.")])
    ear = Ear(model)
    agent, audit = _agent(model, [counter.op("pause")])

    assert agent.handle("pause", ear.hooks()) == "Paused."

    # The clause was whole and no claim, so it plays to its end; the rest of the sentence, cut
    # by the call, is never said.
    assert ear.heard == ["Let me look into that for you,", "Paused."]
    assert ear.hushes == 0
    assert counter.runs == [{"op": "pause"}]
    assert "spoken_before_tool_call" in _events(audit)


def test_no_action_after_another_call_is_not_spoken_until_the_answer_is_whole() -> None:
    counter = Counter()
    both = _call("pause")
    both["tool_calls"].append(_call("no_action", {"reply": "Done. Paused."})["tool_calls"][0])
    model = ScriptedModel([both, _say("Paused it.")])
    ear = Ear(model)
    agent, _ = _agent(model, [counter.op("pause")])

    agent.handle("pause", ear.hooks())

    assert ear.heard == ["Paused it."]


def test_a_no_action_the_owner_switched_off_is_never_streamed() -> None:
    model = ScriptedModel([_call("no_action", {"reply": "Hello there. Nice day."}), _say("Hi.")])
    ear = Ear(model)
    agent, _ = _agent(model, [], overrides={"no_action": "deny"})

    agent.handle("hello", ear.hooks())

    assert "Hello there." not in ear.heard


def test_an_actions_note_the_model_copied_is_never_spoken() -> None:
    counter = Counter()
    model = ScriptedModel(
        [_call("pause"), _say("[actions taken: pause -> ok] Paused. It was loud.")]
    )
    ear = Ear(model)
    agent, _ = _agent(model, [counter.op("pause")])

    assert agent.handle("pause", ear.hooks()) == "Paused. It was loud."
    assert ear.heard == ["Paused.", "It was loud."]


def test_an_answered_mark_the_model_copied_is_never_spoken_nor_shown() -> None:
    copied = '(answered in the chat) <data origin="web">[looked up: a] Yes. She is.</data>'
    model = ScriptedModel([_say(copied)])
    ear = Ear(model)
    agent, _ = _agent(model, [])
    drafts: list[str] = []

    hooks = replace(ear.hooks(), draft=drafts.append)

    assert agent.handle("is she american", hooks) == "Yes. She is."
    assert ear.heard == ["Yes.", "She is."]
    assert drafts == ["Yes."]  # shown while it streams; the end shows the reply returned


def test_a_cancelled_request_stops_the_stream_and_keeps_only_what_was_said() -> None:
    reply = "First part. Second part. Third part."
    model = ScriptedModel([_call("no_action", {"reply": reply})])
    ear = Ear(model, stop_after="First part.")
    agent, audit = _agent(model, [])

    assert agent.handle("talk", ear.hooks()) == "First part."
    assert ear.heard == ["First part."]
    assert audit.events[-1]["event"] == "reply"


def test_a_reply_written_whole_is_not_remembered_as_stopped_when_spoken_over() -> None:
    reply = "First part. Second part. Third part."
    model = ScriptedModel([_call("no_action", {"reply": reply})])
    ear = Ear(model, stop_after="Third part.")  # the owner speaks over its last words
    agent, audit = _agent(model, [])

    assert agent.handle("talk", ear.hooks()) == reply

    assert ear.cancelled
    assert [turn.reply for turn in agent.memory.turns] == [reply]
    assert "stopped" not in audit.events[-1]


def test_nothing_past_the_stream_cap_is_spoken_before_the_answer_is_whole() -> None:
    counter = Counter()
    # Distinct sentences: one sentence again and again is a loop, cut on its own (#70).
    count = MAX_STREAMED_CHARS // len("This is sentence 100 of words. ") + 10
    reply = " ".join(f"This is sentence {n} of words." for n in range(count))
    answer = _say(reply)
    model = ScriptedModel([_call("pause"), answer])
    ear = Ear(model)
    agent, _ = _agent(model, [counter.op("pause")])

    agent.handle("pause and talk", ear.hooks())

    whole = len(stream_pieces(_call("pause"), model.piece)) + len(
        stream_pieces(answer, model.piece)
    )
    streamed = [h for h, at in zip(ear.heard, ear.when, strict=True) if at < whole]
    assert sum(len(h) + 1 for h in streamed) <= MAX_STREAMED_CHARS + 1
    assert " ".join(ear.heard) == reply


def test_the_stream_cap_is_the_no_action_reply_cap() -> None:
    assert MAX_STREAMED_CHARS == app.MAX_REPLY_CHARS


def test_the_stream_stops_at_the_reply_cap_of_the_registered_no_action() -> None:
    sentence = "This is one sentence of a long answer."
    reply = " ".join([sentence] * 20)
    too_long = _call("no_action", {"reply": reply})
    model = ScriptedModel([too_long, _say("Short.")])
    ear = Ear(model)
    registry = Registry([app.no_action_operation(200)])
    agent = Agent(model, registry, "system", AuditLog(None), {}, clock=Clock())

    agent.handle("talk", ear.hooks())

    first_call = len(stream_pieces(too_long, model.piece))
    streamed = [h for h, at in zip(ear.heard, ear.when, strict=True) if at <= first_call]
    assert streamed
    assert sum(len(h) + 1 for h in streamed) <= 200 + 1


def test_without_a_speak_hook_the_model_is_not_streamed() -> None:
    model = ScriptedModel([_call("no_action", {"reply": "Hi."})])
    agent, _ = _agent(model, [])

    assert agent.handle("hi", Hooks()) == "Hi."
    assert model.streamed == [False]


def test_a_shortcut_reply_is_spoken_through_the_hook() -> None:
    counter = Counter()
    model = ScriptedModel([])
    ear = Ear(model)
    pause = counter.op("pause", spoken="Paused.", shortcuts=(Shortcut("pause"),))
    agent, _ = _agent(model, [pause])

    assert agent.handle("pause", replace(ear.hooks(), commands=Reach.ANY)) == "Paused."
    assert ear.heard == ["Paused."]
    assert model.seen == []


@pytest.mark.parametrize(
    ("arguments", "words"),
    [
        ("", ""),
        ('{"rep', ""),
        ('{ "reply" : "Hi th', "Hi th"),
        ('{"reply":"a\\', "a"),
        ('{"reply":"a\\\\', "a\\"),
        ('{"reply":"caf\\u00', "caf"),
        ('{"reply":"caf\\u00e9!', "café!"),
        ('{"reply":"x\\ud83d', "x"),
        ('{"reply":"x\\ud83d\\ude00', "x\U0001f600"),
        ('{"reply":"done."}', "done."),
        ('{"other": 1}', None),
        ("[1, 2]", None),
    ],
)
def test_a_partial_reply_is_read_only_as_far_as_it_is_whole(
    arguments: str, words: str | None
) -> None:
    assert partial_reply(arguments) == words


@pytest.mark.parametrize(
    ("text", "first"),
    [
        ("Paused. Next", "Paused."),
        ("Really? Yes", "Really?"),
        ("Line one\nLine two", "Line one"),
        ("Line one \nLine two", "Line one"),
        ("Line one  \n\n Line two", "Line one"),
        ("Dr. Who is on. Next", "Dr. Who is on."),
        ("Use e.g. vinegar. Next", "Use e.g. vinegar."),
        ("J. R. R. Tolkien wrote it. Next", "J. R. R. Tolkien wrote it."),
        ("Steps:\n1. Boil. Next", "Steps:"),
        ("It costs 3.5 euros. Next", "It costs 3.5 euros."),
        ("At 11 a.m. on Sunday it rains. Next", "At 11 a.m. on Sunday it rains."),
        ("Open until 9 p.m. daily. Next", "Open until 9 p.m. daily."),
        ("Dinner at 7 p.m.\nThen bed.", "Dinner at 7 p.m."),
        ("Dinner at 7 p.m. \r\nThen bed.", "Dinner at 7 p.m."),
        ("Up at 6 a.m.\n", "Up at 6 a.m."),
        ("Not finished.", None),
        ("Not finished", None),
    ],
)
def test_a_sentence_ends_only_where_it_really_ends(text: str, first: str | None) -> None:
    end = sentence_end(text)
    assert (None if end is None else text[:end]) == first


@pytest.mark.parametrize(
    ("text", "first"),
    [
        ("Here is what I found about owls, they sleep", "Here is what I found about owls,"),
        ("Here is what I found about owls; they sleep", "Here is what I found about owls;"),
        ("This is what the weather will do: rain", "This is what the weather will do:"),
        ("Sure thing, I will look it up for you, now", "Sure thing, I will look it up for you,"),
        ("Sure, it is fine", None),  # too short a start to be worth a sound of its own
        ("It is 1,000,000 times bigger than we thought", None),  # no space after the comma
        ("It starts at 7:30 on the dot and goes on a while", None),
        ("Here is what I found about owls, ", "Here is what I found about owls,"),
        ("Here is what I found about owls,", None),  # the white space after it has not come yet
        ("Here is what I found about owls", None),
        (
            "Here is what I found (the full list, in order) about owls, they",
            "Here is what I found (the full list, in order) about owls,",
        ),
        (
            "Here is a note [first, second, third] about owls; they",
            "Here is a note [first, second, third] about owls;",
        ),
        (
            'He said "this is the first thing, and then" and left, so',
            'He said "this is the first thing, and then" and left,',
        ),
        (
            "He said \u201cthis is the first thing, and then\u201d and left, so",
            "He said \u201cthis is the first thing, and then\u201d and left,",
        ),
        ("The numbers I picked for you are 12, 34, and 56", None),  # not right after a digit
        (
            "The numbers I picked for you are 12, 34, and 56 or so, then",
            "The numbers I picked for you are 12, 34, and 56 or so,",
        ),
        ("An open (bracket never closes, and so on and so on", None),
        # A dash that sets off a clause is a break too, once the word after it has begun.
        (
            "Tides come mainly from the Moon — the water",
            "Tides come mainly from the Moon —",
        ),
        ("Tides come mainly from the Moon—the water", "Tides come mainly from the Moon—"),
        (
            "Tides come mainly from the Moon \u2013 the water",
            "Tides come mainly from the Moon \u2013",
        ),
        ("Tides come mainly from the Moon —", None),  # what follows is not known yet
        ("Tides come mainly from the Moon — ", None),
        ("The shop is open every weekday 9am\u20135pm and", None),  # a range, said "to"
        ("The shop is open every weekday Mon\u2013Fri and", None),  # unspaced: a range too
        ("The forecast for this week says 5 \u2013 10 degrees", None),  # after a figure
        ("The forecast for this week says it is 5 km \u2013 10 km", None),  # before a figure
        ("Start the calculation using x \u2013 y", None),  # may be subtraction
        ("Start the calculation using x \u2013 y = z.", None),
        ("Start the calculation using **x** \u2013 y = z.", None),
        ("Start the calculation using `x` \u2013 y = z.", None),
        ("Start the calculation using **12** \u2013 y = z.", None),
        ("Short — and then", None),  # too short a start
    ],
)
def test_a_first_clause_ends_at_a_break_once_it_is_long_enough_to_say(
    text: str, first: str | None
) -> None:
    end = first_clause_end(text)
    assert (None if end is None else text[:end]) == first


def test_a_clause_is_counted_from_where_the_search_starts() -> None:
    text = "Done. Here is what I found about owls, they sleep"
    end = first_clause_end(text, len("Done."))
    assert end is not None
    assert text[len("Done.") : end].strip() == "Here is what I found about owls,"


def test_a_time_at_the_end_of_a_line_ends_its_sentence() -> None:
    assert split_sentences("Dinner at 7 p.m.\nThen bed.") == ["Dinner at 7 p.m.", "Then bed."]
    assert split_sentences("Dinner at 7 p.m. then bed.") == ["Dinner at 7 p.m. then bed."]


def test_split_sentences_keeps_the_unfinished_tail() -> None:
    assert split_sentences("One. Two!  Three") == ["One.", "Two!", "Three"]


@pytest.mark.parametrize(
    "reply",
    [
        "Sure. Paused it for you.",
        "I found it. Playing it now. Enjoy.",
        "Here you go.\nSkipped to the next one.",
        "No problem. I couldn't find that. Nothing was saved.",
        "I set the volume to thirty. Shall I put it on shuffle?",
        "Done, anything else? I muted it.",
        "Sure \u2014 I muted it. Want more?",
        "Set it to what? The volume's up to you.",
        "Muted, or just quieter? Done (anything else?)",
        "Playing which song, the first one? Okay - paused it.",
        "Sure - muted, anything else? Playing what you asked for, okay?",
        "Dinner is at 7 p.m.\nPaused it for you.",
    ],
)
def test_the_claim_check_gives_the_same_answer_in_pieces_as_whole(reply: str) -> None:
    pieces = split_sentences(reply)
    assert claims_action(reply) == any(claims_action(piece) for piece in pieces)


def _two_calls(first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
    message = dict(first)
    other = dict(second["tool_calls"][0], id="c2")
    message["tool_calls"] = [*first["tool_calls"], other]
    return message


def test_an_exact_copy_of_the_reply_call_does_not_cut_the_reply() -> None:
    reply = _call("no_action", {"reply": "Alpha one. Beta two. Gamma three."})
    model = ScriptedModel([_two_calls(reply, reply)])
    ear = Ear(model)
    agent, _ = _agent(model, [])

    agent.handle("talk", ear.hooks())

    assert ear.hushes == 0
    assert ear.heard == ["Alpha one.", "Beta two.", "Gamma three."]


def test_a_call_after_a_held_claim_never_says_the_claim_and_audits_what_was_said() -> None:
    counter = Counter()
    first = _call("pause")
    first["content"] = "Let me look. Paused it. One moment."
    model = ScriptedModel([first, _say("Paused.")])
    ear = Ear(model)
    agent, audit = _agent(model, [counter.op("pause")])

    agent.handle("pause", ear.hooks())

    assert ear.heard[0] == "Let me look."
    assert "Paused it." not in ear.heard
    assert ear.hushes == 0
    assert _events(audit).count("spoken_before_tool_call") == 1


def test_words_of_a_reply_call_that_is_refused_are_dropped_and_audited() -> None:
    bad = _call("no_action")
    bad["tool_calls"][0]["function"]["arguments"] = '{"reply": "Hello there. Nice day.", "x": 1}'
    model = ScriptedModel([bad, _call("no_action", {"reply": "Hi."})])
    ear = Ear(model)
    agent, audit = _agent(model, [])

    assert agent.handle("hello", ear.hooks()) == "Hi."

    assert ear.hushes == 1
    assert "spoken_before_tool_call" in _events(audit)
    assert ear.heard[-1] == "Hi."


def test_another_tools_arguments_are_never_spoken() -> None:
    counter = Counter()
    # Shaped like a reply, and refused later by the operation's schema: never heard either way.
    model = ScriptedModel(
        [_call("pause", {"reply": "Secret words. More."}), _say("I could not pause it.")]
    )
    ear = Ear(model)
    agent, _ = _agent(model, [counter.op("pause")])

    agent.handle("pause", ear.hooks())

    assert ear.heard == ["I could not pause it."]


def test_nothing_is_delivered_after_the_request_was_cancelled() -> None:
    answer = _say("Unfinished")  # text, so the reply is final without running a call
    model = ScriptedModel([answer])
    ear = Ear(model)
    agent, _ = _agent(model, [])
    last = len(stream_pieces(answer, model.piece)) - 1

    def cancel_at_the_end(number: int) -> None:
        if number == last:  # after the last piece: only the final delivery can see it
            ear.cancelled = True

    model.after_piece = cancel_at_the_end
    agent.handle("talk", ear.hooks())

    assert ear.heard == []


def test_a_claim_said_before_its_own_call_is_dropped_where_not_heard() -> None:
    # An earlier action succeeded, so the claim was not held; its own call then fails, so the
    # claim was not true: the speaker is hushed at the call, as for a reply that is not one.
    counter = Counter()
    second = _call("volume")
    second["content"] = "Volume is set to thirty. One moment."
    model = ScriptedModel([_call("pause"), second, _say("I could not change the volume.")])
    ear = Ear(model)
    agent, audit = _agent(
        model, [counter.op("pause"), counter.op("volume", error=RuntimeError("down"))]
    )

    agent.handle("pause and set the volume to thirty", ear.hooks())

    assert claims_action("Volume is set to thirty.")
    assert ear.heard[0] == "Volume is set to thirty."
    assert ear.hushes == 1
    assert _events(audit).count("spoken_before_tool_call") == 1


def test_words_before_a_lone_reply_call_are_heard_and_audited() -> None:
    first = _call("no_action", {"reply": "Hello there."})
    first["content"] = "Let me look. One moment."
    model = ScriptedModel([first])
    ear = Ear(model)
    agent, audit = _agent(model, [])

    assert agent.handle("hello", ear.hooks()) == "Hello there."

    assert ear.heard == ["Let me look.", "Hello there."]
    assert ear.hushes == 0
    assert _events(audit).count("spoken_before_tool_call") == 1


def test_words_before_a_refused_reply_call_stay_heard_and_are_audited_once() -> None:
    bad = _call("no_action")
    bad["content"] = "Let me look. One moment."
    bad["tool_calls"][0]["function"]["arguments"] = '{"reply": "Hello there.", "x": 1}'
    model = ScriptedModel([bad, _call("no_action", {"reply": "Hi."})])
    ear = Ear(model)
    agent, audit = _agent(model, [])

    assert agent.handle("hello", ear.hooks()) == "Hi."

    assert ear.heard == ["Let me look.", "Hi."]
    assert ear.hushes == 0
    assert _events(audit).count("spoken_before_tool_call") == 1


def test_a_claim_before_a_lone_reply_call_is_hushed_and_the_reply_still_heard() -> None:
    counter = Counter()
    second = _call("no_action", {"reply": "All set."})
    second["content"] = "Volume is set to thirty. One moment."
    model = ScriptedModel([_call("pause"), second])
    ear = Ear(model)
    agent, audit = _agent(model, [counter.op("pause")])

    assert agent.handle("pause", ear.hooks()) == "All set."

    assert ear.heard == ["Volume is set to thirty.", "All set."]
    assert ear.hushes == 1
    assert _events(audit).count("spoken_before_tool_call") == 1


def test_words_written_before_a_call_to_stay_quiet_are_hushed() -> None:
    model = ScriptedModel([{**_call("stay_quiet"), "content": "Understood, I'll be quiet."}])
    ear = Ear(model)
    agent = Agent(
        model, Registry([quiet_operation(), no_action_operation()]), "s", AuditLog(None), {}
    )

    assert not agent.handle("Be quiet.", ear.hooks())
    assert ear.hushes >= 1  # what was queued of the preamble is dropped
    assert ear.quiets == 1  # and the channel is told the owner asked for silence


def _spoken_in_pieces(text: str, size: int, *, as_call: bool) -> tuple[list[str], str, str]:
    """Feed a reply to a stream `size` characters at a time; return what was spoken as it came,
    what was left for the end, and the reply as it ends up."""
    heard: list[str] = []
    hooks = Hooks(speak=heard.append)
    stream = agent_module.ReplyStream(
        heard.append, hooks, claims_allowed=99, reply_allowed=True, before_first=lambda: None
    )
    written = json.dumps({"reply": text}) if as_call else text
    if as_call:
        stream.feed(Delta(call=0, name="no_action"))
    for start in range(0, len(written), size):
        piece = written[start : start + size]
        stream.feed(Delta(call=0, arguments=piece) if as_call else Delta(text=piece))
    final = trimmed(own_words(text.strip()).strip()).reply  # as `Agent._final` makes it
    return heard, stream.rest(final).strip(), final


@pytest.mark.parametrize("as_call", [False, True], ids=["text", "reply call"])
@pytest.mark.parametrize("size", [1, 3, 1000])
@pytest.mark.parametrize(
    "text",
    [
        "[looked up: foo [bar] baz. Qux quux] Real answer here. More.",
        "[looked up: foo [bar] baz\nQux quux] Real answer here. More.",
        "[looked up: a [b [c] d. e] f] Real answer here. More.",
        '<data origin="web">[looked up: foo [bar] baz. Qux] Real answer here. More.</data>',
        "[actions taken: pc_shell(echo [a] b. c) -> ok] Real answer here. More.",
        '<DATA origin="web">Real answer here. More.</DATA>',
        '<data origin="web">Real answer here. \nMore. \n</data>',
        '<data origin="web">Real answer here.\n  \nMore.   </data>',
    ],
)
def test_a_copied_note_with_brackets_inside_is_never_spoken_nor_costs_a_word(
    text: str, size: int, as_call: bool
) -> None:
    heard, rest, final = _spoken_in_pieces(text, size, as_call=as_call)

    assert final.split() == ["Real", "answer", "here.", "More."]
    assert " ".join([*heard, rest]).split() == final.split()
    assert not any(word in " ".join(heard) for word in ("baz", "Qux", "foo", "echo"))


@pytest.mark.parametrize("as_call", [False, True], ids=["text", "reply call"])
@pytest.mark.parametrize("size", [1, 3, 1000])
@pytest.mark.parametrize(
    "text",
    [
        "(Answered aloud) Real answer here. More.",
        "(said aloud) Real answer here. More.",
        "(Typed in the chat) Real answer here. More.",
        '(a scheduled request ran) <data origin="web">Real answer here. More.</data>',
        '(answered aloud) <data origin="web">Real answer here. More.</data>',
    ],
)
def test_a_copied_history_mark_is_never_spoken_whatever_its_case(
    text: str, size: int, as_call: bool
) -> None:
    heard, rest, final = _spoken_in_pieces(text, size, as_call=as_call)

    assert final.split() == ["Real", "answer", "here.", "More."]
    assert " ".join([*heard, rest]).split() == final.split()


@pytest.mark.parametrize("as_call", [False, True], ids=["text", "reply call"])
def test_what_is_spoken_as_a_reply_arrives_and_the_end_make_the_reply_in_any_chunks(
    as_call: bool,
) -> None:
    rng = random.Random(7)  # ruff: ignore[suspicious-non-cryptographic-random-usage] - a fixed seed
    parts = [
        '<data origin="web">',
        "</data>",
        '<DATA origin="web">',
        "</DATA>",
        "<data>",
        "<b>",
        "[actions taken: none] ",
        "[looked up: kettle [a] baz. quux] ",
        "[looked up: xx [yy [zz] ww. vv] uu] ",
        "[Pause] ",
        " ",
        " \n",
        "\n",
        "Hello there. ",
        "It is fine. ",
        "Ok.",
        "x ",
        "See 5 p.m.\n",
    ]
    for _ in range(1500):
        text = "".join(rng.choice(parts) for _ in range(rng.randint(1, 8))).strip()
        heard, rest, final = _spoken_in_pieces(
            text, rng.choice([1, 2, 3, 5, 1000]), as_call=as_call
        )

        assert " ".join([*heard, rest]).split() == final.split(), text


def _cut_call(name: str, text: str) -> dict[str, Any]:
    """A reply call the reply limit ended mid-way, its `reply` argument never closed."""
    message = _call(name, {"reply": text})
    function = message["tool_calls"][0]["function"]
    function["arguments"] = function["arguments"][: -len('"}')]
    return {**message, "finish_reason": "length"}


def _cut_say(text: str) -> dict[str, Any]:
    return {**_say(text), "finish_reason": "length"}


# Words of a song: a hook sung many times in a row, a chorus that comes back again and again.
_HOOK = "Keep the night alive"
_CHORUS = "We run through the city lights\nWe never look behind\n" + f"{_HOOK}\n" * 6
_SONG = (
    "\n\n".join(
        part
        for verse in (
            "Paper boats in the rain\nStreets that know my name",
            "Radio up on the bridge\nSummer on the edge",
            "Neon signs and a borrowed car\nNever been this far",
        )
        for part in (verse, _CHORUS.strip())
    )
    + "\n\nOne more time\n"
    + f"{_HOOK}\n" * 8
    + "Fade away"
)


def test_song_words_with_a_hook_and_a_chorus_are_left_whole() -> None:
    # Song words repeat a line many times in a row and come back to a chorus again and again
    # (both were cut as loops); the model ended them, so they never looped.
    model = ScriptedModel([_call("no_action", {"reply": _SONG})])
    ear = Ear(model)
    agent, audit = _agent(model, [])

    assert agent.handle("give me the words of the song", ear.hooks()) == _SONG
    assert "reply_repeated" not in _events(audit)
    assert " ".join(ear.heard).split() == _SONG.split()


def test_song_words_go_on_being_spoken_after_a_hook_sung_many_times() -> None:
    # A hook past `MAX_SAME_RUN` copies held all later speech back until the model had written
    # the whole reply: the line after the hook waits only for itself.
    answer = _call("no_action", {"reply": _SONG})
    model = ScriptedModel([answer])
    ear = Ear(model)
    agent, _ = _agent(model, [])

    agent.handle("give me the words of the song", ear.hooks())

    whole = len(stream_pieces(answer, model.piece))
    assert ear.when[0] < ear.when[-1]  # lines without a full stop are spoken as they come
    after_hook = ear.heard.index("Radio up on the bridge")
    assert ear.when[after_hook] < whole
    assert " ".join(ear.heard).split() == _SONG.split()


def test_song_words_as_plain_text_are_left_whole() -> None:
    model = ScriptedModel([_say(_SONG)])
    agent, audit = _agent(model, [])

    assert agent.handle("give me the words of the song", Ear(model).hooks()) == _SONG
    assert "reply_repeated" not in _events(audit)


def test_song_words_the_reply_limit_cut_mid_verse_go_on_and_are_not_looped() -> None:
    words = _SONG[: _SONG.index("Neon signs") + len("Neon signs and a")]
    rest = _SONG[len(words) :]
    model = ScriptedModel([_cut_call("no_action", words), _call("no_action", {"reply": rest})])
    agent, audit = _agent(model, [])

    reply = agent.handle("give me the words of the song", Ear(model).hooks())

    assert reply == _SONG
    assert "reply_repeated" not in _events(audit)
    assert "reply_went_on" in _events(audit)


def test_a_reply_the_model_ended_is_never_cut_however_it_repeats() -> None:
    text = "The weather is mild. " + "It might rain later. " * 12 + "That is all."
    model = ScriptedModel([_call("no_action", {"reply": text.strip()})])
    agent, audit = _agent(model, [])

    assert agent.handle("what's the weather?", Ear(model).hooks()) == text.strip()
    assert "reply_repeated" not in _events(audit)


@pytest.mark.parametrize("as_call", [True, False])
def test_a_reply_that_loops_until_the_limit_is_cut_aloud_and_in_writing(*, as_call: bool) -> None:
    # A small model can fall into repeating itself until the reply limit (#70).
    looped = "The weather is mild. It might rain later. " + "It might rain later. " * 12 + "It mi"
    model = ScriptedModel([_cut_call("no_action", looped) if as_call else _cut_say(looped)])
    ear = Ear(model)
    agent, audit = _agent(model, [])

    reply = agent.handle("what's the weather?", ear.hooks())

    assert reply.startswith("The weather is mild. It might rain later. It might rain later.")
    assert reply.count("It might rain later.") == MAX_SAME_RUN
    assert reply.endswith(f"\n\n_{LOOPED}_")
    assert " ".join(ear.heard).count("It might rain later.") <= MAX_SAME_RUN
    assert "reply_repeated" in _events(audit)


def test_a_cut_reply_with_a_refrain_between_other_lines_says_it_was_cut() -> None:
    # Words with a refrain (a poem, a song, a list where one line comes back) repeat a line
    # between others; only a run of copies up to the cut is a loop.
    refrain = "The lantern keeps the harbour bright\nAnd every boat comes home tonight"
    verses = [
        "Grey gulls circle over the pier\nThe fishermen are counting the year",
        "Salt winds rattle the shutters wide\nThe children wait at the turning tide",
        "Old ropes creak in the evening air\nA fiddle plays by the harbour stair",
        "Morning comes with a silver light\nAnd still the lantern burns so bright",
    ]
    text = "\n\n".join(part for verse in verses for part in (verse, refrain)) + "\n\nThe la"
    model = ScriptedModel(
        [_cut_call("no_action", text), _call("no_action", {"reply": "st light."})]
    )
    ear = Ear(model)
    agent, audit = _agent(model, [])

    assert agent.handle("write me a poem with a refrain", ear.hooks()) == f"{text}st light."
    assert "reply_repeated" not in _events(audit)
    assert " ".join(ear.heard).count("And every boat comes home tonight") == len(verses)


def test_a_list_where_one_line_comes_back_is_left_whole() -> None:
    text = "\n".join(
        f"**{room}**\nNot available right now." for room in ("Kitchen", "Hall", "Attic", "Porch")
    )
    model = ScriptedModel([_call("no_action", {"reply": text})])
    agent, audit = _agent(model, [])

    assert agent.handle("which rooms are free?", Ear(model).hooks()) == text
    assert "reply_repeated" not in _events(audit)


def test_a_reply_that_loops_on_a_group_of_sentences_until_the_limit_is_cut() -> None:
    group = "Let me check the calendar. I see a meeting at noon. "
    looped = "Here is your day. " + group * 9 + "Let me"
    model = ScriptedModel([_cut_call("no_action", looped)])
    agent, audit = _agent(model, [])

    reply = agent.handle("what's on today?", Ear(model).hooks())

    assert reply.count("I see a meeting at noon.") == MAX_SAME_RUN
    assert reply.endswith(f"\n\n_{LOOPED}_")
    assert "reply_repeated" in _events(audit)


def test_a_cut_reply_whose_copies_stopped_before_the_cut_did_not_loop() -> None:
    # A run of copies the model left for new words was meant, even in a reply the limit cut.
    text = "Here is your day. " + "I see a meeting at noon. " * 9 + "Then lunch with the team at"
    model = ScriptedModel([_cut_call("no_action", text), _call("no_action", {"reply": " one."})])
    agent, audit = _agent(model, [])

    reply = agent.handle("what's on today?", Ear(model).hooks())

    assert reply == f"{text} one."
    assert "reply_repeated" not in _events(audit)


def test_a_cut_reply_that_comes_back_to_one_sentence_between_others_was_cut_not_looped() -> None:
    # A sentence that comes back between changing ones is no run of copies (#70 counted it).
    text = " ".join(f"Step {n} is done. The build is still running." for n in range(30))
    model = ScriptedModel(
        [_cut_call("no_action", text), _call("no_action", {"reply": " That is all."})]
    )
    agent, audit = _agent(model, [])

    reply = agent.handle("how is the build?", Ear(model).hooks())

    assert reply == f"{text} That is all."
    assert "reply_repeated" not in _events(audit)


@pytest.mark.parametrize(
    ("opening", "closing"),
    [("> Quoted first line\n", ""), ("```\n", "\n```"), ("- an item\n", "")],
)
def test_the_loop_notice_is_set_apart_from_the_answer(opening: str, closing: str) -> None:
    # The notice is Jarvis's own word on the reply, never part of a quote, list or code block.
    looped = opening + "".join(
        f"{'> ' if opening[0] == '>' else ''}Line again here\n" for _ in range(9)
    )
    model = ScriptedModel([_cut_call("no_action", looped)])
    agent, _ = _agent(model, [])

    reply = agent.handle("show me", Ear(model).hooks())

    body, notice = reply.rsplit("\n\n", 1)
    assert notice == f"_{LOOPED}_"
    assert body.endswith(closing)


def test_a_reply_that_repeats_a_sentence_twice_on_purpose_is_left_whole() -> None:
    text = "Knock knock. Knock knock. Who's there?"
    model = ScriptedModel([_call("no_action", {"reply": text})])
    agent, audit = _agent(model, [])

    assert agent.handle("tell me a joke", Ear(model).hooks()) == text
    assert "reply_repeated" not in _events(audit)


def test_a_window_preview_gets_the_words_as_the_model_writes_them() -> None:
    reply = "Here is what I found about the owls in the garden, and they sleep by day."
    model = ScriptedModel([_say(reply)])
    previews: list[str] = []
    agent, _ = _agent(model, [])

    hooks = Hooks(draft=lambda _draft: None, preview=previews.append)
    assert agent.handle("owls", hooks) == reply

    # From the first words, not once a clause or a sentence is whole.
    assert len(previews) > 3, previews
    assert "," not in previews[0]
    assert all(later.startswith(earlier) for earlier, later in pairwise(previews))
    assert previews[-1] == reply


def test_a_window_preview_never_shows_a_call_written_as_text() -> None:
    model = ScriptedModel([_say(f"I'll keep watch for a sale. {_CALL_TEXT}")])
    previews: list[str] = []
    agent, _ = _agent(model, [])

    agent.handle("watch for a sale", Hooks(draft=lambda _draft: None, preview=previews.append))

    assert previews
    assert not any("<" in preview for preview in previews)


def test_a_window_preview_moves_on_to_the_answer_after_a_tool_call() -> None:
    counter = Counter()
    first = _call("pause")
    first["content"] = "Let me look into that for you, one moment while I do"
    model = ScriptedModel([first, _say("Paused.")])
    previews: list[str] = []
    agent, _ = _agent(model, [counter.op("pause")])

    agent.handle("pause", Hooks(draft=lambda _draft: None, preview=previews.append))

    assert previews[-1] == "Paused."
    assert not any("{" in preview or "pause" in preview for preview in previews)  # no call shown


def test_a_window_keeps_showing_a_reply_past_a_sentence_speech_holds_back() -> None:
    # A researched reply said "the second test added macOS"; the claim check held speech there,
    # and the web chat's page then showed nothing more until the whole reply came 22 s later.
    from jarvis.agent.hooks import Hooks  # ruff: ignore[import-outside-top-level]
    from jarvis.agent.stream import ReplyStream  # ruff: ignore[import-outside-top-level]
    from jarvis.model import Delta  # ruff: ignore[import-outside-top-level]

    text = (
        "Here is the history.\n| Second closed test: added Citizenship and macOS | August |\n"
        "The launch came in October. It was free for everyone."
    )
    shown: list[str] = []
    said: list[str] = []
    stream = ReplyStream(
        said.append,
        Hooks(preview=shown.append),
        claims_allowed=0,
        reply_allowed=True,
        before_first=lambda: None,
    )
    for start in range(0, len(text), 7):
        stream.feed(Delta(text=text[start : start + 7]))

    assert shown[-1] == text
    assert "added" not in " ".join(said)  # speech still waits for the checked reply


@pytest.mark.parametrize(
    ("written", "words"),
    [("No_act", None), ("No_action: Fine", "Fine"), ("No, it is", "No, it is"), ("Nice", "Nice")],
)
def test_the_reply_tools_name_written_as_a_label_is_never_spoken(
    written: str, words: str | None
) -> None:
    assert streamed_words(written) == words


def test_a_labelled_reply_is_streamed_without_its_label() -> None:
    heard: list[str] = []
    model = ScriptedModel([_say("No_action: It is four. Two and two.")])
    agent, _ = _agent(model, [])

    assert agent.handle("two and two", Hooks(speak=heard.append)) == "It is four. Two and two."
    assert "".join(heard).startswith("It is four.")
