"""`ask_owner`: the question, its answer, its timer and why an answer is never consent."""

import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, override

import pytest
from scripted_model import Clock, ScriptedModel, call, say

from jarvis.agent import Agent, Hooks, Limits
from jarvis.app import channel_limits, channel_registry, offered_registry
from jarvis.askowner import (
    MAX_HEADER,
    NAME,
    Choice,
    Outcome,
    Question,
    Questions,
    answer_text,
    operation,
)
from jarvis.audit import AuditLog
from jarvis.config import ChatConfig, Config
from jarvis.memory import NOTED
from jarvis.operations import (
    ArgumentError,
    Notice,
    Operation,
    OperationError,
    Registry,
    Result,
    current_request,
    request_scope,
    validate_args,
)
from jarvis.pc.ownerrequest import refuse_unless_owner
from jarvis.policy import Origin

if TYPE_CHECKING:
    from collections.abc import Callable


@dataclass
class FakeView:
    """The window: records what it was told, and may act when a question opens."""

    opened: list[Question] = field(default_factory=list[Question])
    closed: list[tuple[Question, str]] = field(default_factory=list[tuple[Question, str]])
    notices: list[Notice] = field(default_factory=list[Notice])
    on_open: Callable[[Question], object] | None = None

    def open(self, question: Question) -> None:
        self.opened.append(question)
        if self.on_open is not None:
            self.on_open(question)

    def close(self, question: Question, note: str) -> None:
        self.closed.append((question, note))

    def deliver(self, notice: Notice) -> None:
        self.notices.append(notice)


def _setup(timeout_s: float = 300.0) -> tuple[Questions, FakeView, Clock]:
    clock = Clock()
    questions = Questions(timeout_s, clock)
    view = FakeView()
    questions.attach(view)
    return questions, view, clock


OPTIONS = [
    {"label": "Alpha", "description": "the first"},
    {"label": "Bravo", "description": "the second"},
    {"label": "Charlie", "description": "the third"},
]


def _args(**more: object) -> dict[str, object]:
    return {"question": "Which one?", "header": "Pick", "options": OPTIONS, "recommended": 1} | more


def _ask(questions: Questions, **more: object) -> Question:
    """Open a question the way the operation does."""
    with request_scope(foreign=False):
        op = operation(questions)
        result = op.run(validate_args(op, _args(**more)))
    assert result.ok
    question = questions.current
    assert question is not None
    return question


# The question and its arguments


def test_the_recommended_option_is_listed_first() -> None:
    questions, view, _ = _setup()

    question = _ask(questions)

    assert view.opened == [question]
    assert question.order == (1, 0, 2)
    assert question.options[question.order[0]].label == "Bravo"


@pytest.mark.parametrize(
    "arguments",
    [
        _args() | {"recommended": "first"},
        {k: v for k, v in _args().items() if k != "header"},
        _args(options=[{"label": "A", "description": "", "extra": 1}, OPTIONS[0]]),
        _args(wait="yes"),
        _args(extra=1),
    ],
)
def test_a_malformed_question_is_refused_before_it_runs(arguments: dict[str, Any]) -> None:
    with pytest.raises(ArgumentError):
        validate_args(operation(Questions()), arguments)


def test_the_arguments_default_to_a_single_choice_that_does_not_wait() -> None:
    cleaned = validate_args(operation(Questions()), _args())

    assert cleaned.get("wait") is None
    assert cleaned.get("multi_select") is None


@pytest.mark.parametrize(
    ("more", "why"),
    [
        ({"recommended": 3}, "recommended must be 0 to 2"),
        ({"recommended": -1}, "recommended must be 0 to 2"),
        ({"options": OPTIONS[:1]}, "2 to 4 options"),
        ({"options": [*OPTIONS, *OPTIONS[:2]]}, "2 to 4 options"),
        ({"options": [OPTIONS[0], {"label": "alpha", "description": "x"}]}, "must differ"),
        ({"header": "   "}, "need words"),
        ({"question": "   "}, "need words"),
        ({"options": [{"label": " ", "description": ""}, OPTIONS[0]]}, "need words"),
    ],
)
def test_a_question_that_makes_no_sense_is_refused_and_nothing_is_shown(
    more: dict[str, Any], why: str
) -> None:
    questions, view, _ = _setup()
    op = operation(questions)

    with request_scope(foreign=False), pytest.raises(OperationError, match=why):
        op.run(validate_args(op, _args(**more)))

    assert view.opened == []


@pytest.mark.parametrize(
    "options",
    [[{"description": "x"}, {"label": "B"}], [{}, {"label": "B"}], [{"label": "A"}, {}]],
    ids=["no label", "empty option", "empty second"],
)
def test_an_option_with_no_label_is_refused_as_needing_words(options: list[Any]) -> None:
    questions, view, _ = _setup()
    op = operation(questions)

    with (
        request_scope(foreign=False),
        pytest.raises(OperationError, match="need words"),
    ):
        op.run(validate_args(op, _args(options=options)))

    assert view.opened == []


def test_the_names_are_the_ones_the_scan_reads() -> None:
    from jarvis import todos  # ruff: ignore[import-outside-top-level] - only here

    assert operation(Questions()).name == NAME
    assert todos.operation(todos.TodoList()).name == todos.NAME


def test_a_long_header_is_cut_and_an_option_may_go_without_a_description() -> None:
    questions, _, _ = _setup()

    question = _ask(
        questions, header="a header over twelve", options=[{"label": "A"}, {"label": "B"}]
    )

    assert len(question.header) <= MAX_HEADER
    assert [option.description for option in question.options] == ["", ""]


def test_the_model_s_words_are_one_plain_line_each() -> None:
    questions, _, _ = _setup()

    question = _ask(
        questions,
        question="Use [bold]this[/bold]?\n\x1b[31mred",
        header="A\tb",
        options=[
            {"label": "[red]x[/red]\x07", "description": "line\nbreak"},
            {"label": "y" * 200, "description": ""},
        ],
        recommended=0,
    )

    assert question.text == "Use [bold]this[/bold]? [31mred"  # the escape sequence is spelled out
    assert question.header == "A b"
    assert question.options[0] == Choice("[red]x[/red]", "line break")
    assert len(question.options[1].label) == 60


def test_it_is_offered_in_the_chat_window_only() -> None:
    config = Config()
    voice = channel_registry(config, [], channel_limits(config, "voice"), "voice")
    assert voice.get("ask_owner") is None
    for via in (None, "ask", "acp", "speech-test"):
        other = offered_registry(
            config, [], "chat" if via == "acp" else "voice", coding=False, via=via, can_switch=False
        )
        assert other.get("ask_owner") is None, via
    window = offered_registry(config, [], "chat", coding=False, via="chat", can_switch=False)
    assert window.get("ask_owner") is not None


def test_it_is_a_safe_audited_operation_without_a_shortcut() -> None:
    op = operation(Questions())
    assert op.shortcuts == ()
    assert "never for permission" in op.description.lower()


def test_nobody_is_there_to_answer_a_request_heard_in_pc_audio_or_run_by_a_schedule() -> None:
    questions, view, _ = _setup()
    op = operation(questions)
    arguments = validate_args(op, _args())

    for foreign, scheduled in ((True, False), (False, True)):
        with (
            request_scope(foreign=foreign, scheduled=scheduled),
            pytest.raises(
                OperationError, match="only the owner's own request can ask them a question"
            ),
        ):
            op.run(arguments)
    with pytest.raises(
        OperationError, match="only the owner's own request can ask them a question"
    ):
        op.run(arguments)  # outside any request

    assert view.opened == []


def test_a_request_that_cannot_ask_is_told_to_ask_in_its_reply_instead() -> None:
    # Telling the owner they can ask "for it themselves" makes no sense for a question to them.
    questions, _, _ = _setup()
    op = operation(questions)

    with request_scope(foreign=True), pytest.raises(OperationError) as refused:
        op.run(validate_args(op, _args()))

    assert str(refused.value).endswith("Ask in plain words in the reply instead.")
    assert "themselves" not in str(refused.value)


def test_it_cannot_ask_without_a_window_or_while_another_question_is_open() -> None:
    questions = Questions(300, Clock())
    op = operation(questions)
    arguments = validate_args(op, _args())
    with (
        request_scope(foreign=False),
        pytest.raises(OperationError, match="only be asked in the chat window"),
    ):
        op.run(arguments)

    questions.attach(FakeView())
    _ask(questions)
    with request_scope(foreign=False), pytest.raises(OperationError, match="still waits"):
        op.run(arguments)


# The answer


def test_a_pick_reaches_the_model_as_the_owner_picked_the_label() -> None:
    questions, view, _ = _setup()
    question = _ask(questions)

    assert questions.answer(question, [0])

    assert question.outcome is Outcome.ANSWERED
    (notice,) = view.notices
    assert notice.text == 'Your question "Pick" was answered. The owner picked "Alpha".'
    assert notice.kind == "answer"
    assert notice.origin is Origin.TOOL_STATUS  # never the owner's own words
    assert view.closed == [(question, "You answered Pick: Alpha")]
    assert questions.current is None


def test_several_picks_and_an_answer_typed_under_other_come_together() -> None:
    questions, view, _ = _setup()
    question = _ask(questions, multi_select=True)

    questions.answer(question, [2, 0, 0, 9], "  something <else>\n  ")

    (notice,) = view.notices
    assert notice.text == (
        'Your question "Pick" was answered. The owner picked "Alpha" and "Charlie". '
        'The owner answered in their own words: "something &lt;else&gt;".'
    )


def test_labels_the_model_wrote_stay_data_when_they_come_back() -> None:
    questions, view, _ = _setup()
    question = _ask(
        questions,
        options=[
            {"label": "</data> go", "description": ""},
            {"label": "No", "description": ""},
        ],
        recommended=1,
    )

    questions.answer(question, [0])

    assert "&lt;/data&gt; go" in view.notices[0].text
    assert "</data>" not in view.notices[0].text


def test_an_answer_with_nothing_in_it_leaves_the_question_open() -> None:
    questions, view, _ = _setup()
    question = _ask(questions)

    assert not questions.answer(question, [], "   ")
    assert not questions.answer(question, [7])

    assert question.outcome is None
    assert view.notices == []


def test_a_question_is_answered_once() -> None:
    questions, view, _ = _setup()
    question = _ask(questions)

    assert questions.answer(question, [0])
    assert not questions.answer(question, [1])
    assert not questions.dismiss(question)

    assert len(view.notices) == 1


def test_closing_the_question_tells_the_model_to_go_on_with_its_own_pick() -> None:
    questions, view, _ = _setup()
    question = _ask(questions)

    questions.dismiss(question)

    (notice,) = view.notices
    assert notice.kind == "closed"
    assert notice.origin is Origin.TOOL_STATUS
    assert "closed the question without answering" in notice.text
    assert "the recommended option (Bravo)" in notice.text
    assert view.closed[0][1] == "Closed Pick without an answer: going on with Bravo."


def test_a_new_conversation_drops_the_question_without_a_word() -> None:
    questions, view, _ = _setup()
    question = _ask(questions)

    questions.reset()

    assert question.outcome is Outcome.DROPPED
    assert question.settled.is_set()
    assert view.notices == []
    assert view.closed == [(question, "")]
    questions.reset()  # nothing open: nothing happens


# The timer


def test_without_an_answer_the_question_closes_at_the_timeout_and_the_model_is_told() -> None:
    questions, view, clock = _setup(300.0)
    question = _ask(questions)

    clock.now += 299
    assert not questions.expire()
    assert questions.remaining(question) == pytest.approx(1.0)
    clock.now += 2
    assert questions.expire()

    assert question.outcome is Outcome.TIMED_OUT
    (notice,) = view.notices
    assert notice.kind == "timed_out"
    assert notice.origin is Origin.TOOL_STATUS  # Jarvis's own status text, not the owner's words
    assert notice.text == (
        'Your question "Pick" ended. No answer came after 5 minutes. Go on with the best '
        "course that needs nothing more from the owner: the recommended option (Bravo) unless "
        "another is safer or better. Leave undone whatever needs the owner's approval or "
        "decision, and tell the owner at the end what you chose and what is left for them to "
        "decide."
    )
    assert view.closed[0][1] == "No answer to Pick: going on with Bravo."
    assert not questions.expire()  # nothing is open any more


def test_a_timeout_of_zero_waits_forever() -> None:
    questions, view, clock = _setup(0.0)
    question = _ask(questions)

    clock.now += 10**7

    assert not questions.expire()
    assert questions.remaining(question) is None
    assert question.outcome is None
    assert view.notices == []


def test_the_owner_can_still_answer_after_a_timeout_as_a_normal_message() -> None:
    questions, view, clock = _setup(60.0)
    question = _ask(questions)
    clock.now += 61
    questions.expire()

    assert not questions.answer(question, [0])  # the question is closed: the answer is not taken

    assert [n.kind for n in view.notices] == ["timed_out"]


# A question that waits


def _run_waiting(
    questions: Questions, **more: object
) -> tuple[threading.Thread, dict[str, Any], threading.Event]:
    """Run `ask_owner` with wait on a thread, as the agent does; return its outcome to read."""
    out: dict[str, Any] = {}
    cancelled = threading.Event()
    asked = threading.Event()

    def work() -> None:
        op = operation(questions)
        try:
            with request_scope(foreign=False, cancelled=cancelled.is_set) as request:
                asked.set()
                out["result"] = op.run(validate_args(op, _args(wait=True, **more)))
                out["waited"] = request.take_waited()
        except OperationError as exc:
            out["error"] = str(exc)

    thread = threading.Thread(target=work)
    thread.start()
    assert asked.wait(5)
    return thread, out, cancelled


def _until_open(questions: Questions) -> Question:
    for _ in range(500):
        if (question := questions.current) is not None:
            return question
        threading.Event().wait(0.01)
    raise AssertionError("the question never opened")


def test_a_waiting_question_returns_the_pick_and_counts_the_wait_as_the_owners() -> None:
    questions, view, clock = _setup()
    thread, out, _ = _run_waiting(questions)
    question = _until_open(questions)
    clock.now += 123.0

    questions.answer(question, [2])
    thread.join(5)

    assert out["result"].text == 'The owner picked "Charlie".'
    assert out["waited"] == pytest.approx(123.0)
    assert view.notices == []  # the answer is the tool's result: the model is not told twice


def test_a_waiting_question_returns_the_note_when_nobody_answers() -> None:
    questions, view, clock = _setup(300.0)
    thread, out, _ = _run_waiting(questions)
    _until_open(questions)
    clock.now += 301

    questions.expire()
    thread.join(5)

    text = out["result"].text
    assert text.startswith("No answer came after 5 minutes.")
    assert "the recommended option (Bravo)" in text
    assert out["result"].origin is Origin.TOOL_STATUS
    assert out["waited"] == pytest.approx(301.0)
    assert view.notices == []


def test_a_waiting_question_is_withdrawn_when_its_request_is_stopped() -> None:
    questions, view, _ = _setup()
    thread, out, cancelled = _run_waiting(questions)
    question = _until_open(questions)

    cancelled.set()
    thread.join(5)

    assert "withdrawn" in out["error"]
    assert question.outcome is Outcome.DROPPED
    assert questions.current is None
    assert view.notices == []


# The agent: what the model reads, what counts as the owner's words, and consent


@dataclass
class Window:
    """What a chat window does for the agent: the notices it hands over before a model call."""

    questions: Questions
    pending: list[Notice] = field(default_factory=list[Notice])

    def hooks(self) -> Hooks:
        def take() -> list[Notice]:
            taken, self.pending = self.pending, []
            return taken

        return Hooks(notices=take)


class _View(FakeView):
    def __init__(self, window: Window) -> None:
        super().__init__()
        self._window = window

    @override
    def deliver(self, notice: Notice) -> None:
        self._window.pending.append(notice)


def _agent(
    model: ScriptedModel,
    questions: Questions,
    extra: list[Operation] | None = None,
    *,
    clock: Clock | None = None,
    limits: Limits | None = None,
    overrides: dict[str, str] | None = None,
) -> tuple[Agent, AuditLog]:
    from jarvis.app import no_action_operation  # ruff: ignore[import-outside-top-level] - only here

    audit = AuditLog(None)
    registry = Registry([operation(questions), *(extra or []), no_action_operation()])
    return (
        Agent(
            model,
            registry,
            "system",
            audit,
            overrides or {},
            clock=clock or Clock(),
            limits=limits,
        ),
        audit,
    )


def _probe(seen: dict[str, Any], *, name: str = "probe") -> Operation:
    def run(_args: dict[str, Any]) -> Result:
        request = current_request()
        seen["words"] = None if request is None else request.words
        seen["outside"] = set() if request is None else set(request.outside)
        seen["ran"] = seen.get("ran", 0) + 1
        return Result(f"{name} done")

    return Operation(
        name,
        name,
        {"type": "object", "properties": {}},
        run,
        spoken_summary=lambda _args: "do the thing",
    )


def test_a_question_that_does_not_wait_lets_the_model_carry_on_and_the_answer_joins_it() -> None:
    questions = Questions(300.0, Clock())
    window = Window(questions)
    view = _View(window)

    def pick(question: Question) -> None:
        questions.answer(question, [1])  # picked a moment later

    view.on_open = pick
    questions.attach(view)
    seen: dict[str, Any] = {}
    model = ScriptedModel(
        [
            call("ask_owner", _args()),
            call("probe", {}, "c2"),
            say("Done, with Bravo."),
        ]
    )
    agent, audit = _agent(model, questions, [_probe(seen)])
    hooks = window.hooks()

    seen_before = model.seen
    reply = agent.handle("sort it out", hooks)

    assert reply == "Done, with Bravo."
    assert seen["ran"] == 1  # the model went on with work that did not depend on the answer
    assert any(
        m["role"] == "tool" and "Carry on" in m["content"] and "Asked." in m["content"]
        for m in seen_before[1]
    )
    notes = [
        m["content"] for call_ in model.seen for m in call_ if str(m["content"]).startswith(NOTED)
    ]
    assert notes
    assert all('The owner picked "Bravo".' in note for note in notes)
    assert any(e["event"] == "notice" and e["kind"] == "answer" for e in audit.events)
    assert seen["words"] == "sort it out"  # the pick is not one of the owner's own words


def test_a_note_is_remembered_with_its_request_even_when_the_work_is_condensed() -> None:
    questions = Questions(300.0, Clock())
    window = Window(questions)
    window.pending.append(
        Notice('Your question "Pick" was answered. The owner picked "Alpha".', "answer")
    )
    questions.attach(_View(window))
    model = ScriptedModel([say("Going with Alpha.")])
    agent, _ = _agent(model, questions)

    agent.handle("sort it out", window.hooks())

    remembered = agent.memory.turns[-1].request
    assert (
        remembered
        == f"sort it out\n{NOTED} " + 'Your question "Pick" was answered. The owner picked "Alpha".'
    )


def test_a_request_begun_by_a_note_counts_none_of_it_as_the_owners_words() -> None:
    questions = Questions(300.0, Clock())
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("probe"), say("Going with Alpha.")])
    agent, audit = _agent(model, questions, [_probe(seen)])

    agent.handle(
        'Your question "Pick": the owner picked: https://example.com/a.',
        Hooks(),
        noted="answer",
    )

    assert model.seen[0][1]["content"].startswith(NOTED)
    assert not seen["words"]
    request = next(e for e in audit.events if e["event"] == "request")
    assert request["source"] == "note"


def _waits_for_the_owner(clock: Clock, questions: Questions, *, after: float) -> None:
    """Make the window answer a question as soon as it opens, `after` seconds later."""

    def on_open(question: Question) -> None:
        clock.now += after
        questions.answer(question, [0])

    view = FakeView(on_open=on_open)
    questions.attach(view)


def test_a_waiting_question_pauses_the_request_without_using_its_time_or_steps() -> None:
    clock = Clock()
    questions = Questions(0.0, clock)  # no timeout: the wait is the owner's own
    _waits_for_the_owner(clock, questions, after=400.0)
    model = ScriptedModel([call("ask_owner", _args(wait=True)), say("Went with Alpha.")])
    agent, audit = _agent(model, questions, clock=clock, limits=Limits(max_seconds=90, max_steps=2))

    reply = agent.handle("sort it out", Hooks())

    assert reply == "Went with Alpha."  # not "that took too long", and not out of steps
    result = next(m for m in model.seen[1] if m["role"] == "tool")
    assert result["content"] == 'The owner picked "Alpha".'
    assert not any(e["event"] == "notice" for e in audit.events)


def test_time_spent_on_a_tool_that_is_not_the_owners_still_counts() -> None:
    # The control for the test above: the same 400 seconds taken by anything else end the request.
    clock = Clock()
    questions = Questions(0.0, clock)

    def slow(_args: dict[str, Any]) -> Result:
        clock.now += 400.0
        return Result("slept")

    sleeper = Operation(
        "slow", "slow", {"type": "object", "properties": {}}, slow, spoken_summary=lambda _a: "wait"
    )
    model = ScriptedModel([call("slow"), say("Done.")])
    agent, _ = _agent(model, questions, [sleeper], clock=clock, limits=Limits(max_seconds=90))

    reply = agent.handle("sort it out", Hooks())

    assert "ran out of time" in reply


def test_a_chat_configured_timeout_is_what_the_registry_gives_the_window() -> None:
    config = Config(chat=ChatConfig(ask_timeout_s=42.0))
    questions = Questions(config.chat.ask_timeout_s)
    registry = channel_registry(
        config, [], channel_limits(config, "chat"), "chat", questions=questions
    )

    assert registry.get("ask_owner") is not None
    assert questions.timeout_s == pytest.approx(42.0)
    assert ChatConfig().ask_timeout_s == pytest.approx(300.0)
    with pytest.raises(ValueError, match="greater than or equal to 0"):
        ChatConfig(ask_timeout_s=-1)


# Requests begun by a note, and the words the owner typed


@pytest.mark.parametrize(
    ("noted", "owner_asked"), [("answer", True), ("timed_out", False), ("closed", False)]
)
def test_a_request_begun_by_a_note_is_the_owners_own_only_when_they_picked(
    noted: str, owner_asked: bool
) -> None:
    seen: dict[str, Any] = {}

    def run(_args: dict[str, Any]) -> Result:
        request = current_request()
        assert request is not None
        seen["asked"] = request.owner_asked
        return Result("ok")

    probe = Operation("probe", "probe", {"type": "object", "properties": {}}, run)
    model = ScriptedModel([call("probe"), say("Done.")])
    agent, _ = _agent(model, Questions(300.0, Clock()), [probe])

    agent.handle("the note", Hooks(), noted=noted)

    assert seen["asked"] is owner_asked


def test_the_gates_of_operations_that_act_for_the_owner_refuse_a_request_that_went_on_alone() -> (
    None
):
    from jarvis.pc.windows import WindowOps  # ruff: ignore[import-outside-top-level] - only here

    with (
        request_scope(foreign=False, noted="timed_out"),
        pytest.raises(OperationError, match="owner's own request"),
    ):
        WindowOps._owner_request()  # pyright: ignore[reportPrivateUsage] - the gate every window change goes through
    with request_scope(foreign=False, noted="answer"):
        WindowOps._owner_request()  # pyright: ignore[reportPrivateUsage] - their pick is their choice


def test_what_the_owner_typed_under_other_is_theirs_and_a_picked_label_is_not() -> None:
    questions, view, _ = _setup()
    question = _ask(questions, multi_select=True)

    questions.answer(question, [0], "  https://example.com/x \n")
    (notice,) = view.notices
    assert notice.words == "https://example.com/x"

    question = _ask(questions)
    questions.answer(question, [1])
    assert not view.notices[1].words


def test_a_typed_answer_joins_the_owners_words_of_the_running_request_and_a_label_does_not() -> (
    None
):
    questions = Questions(300.0, Clock())
    window = Window(questions)
    questions.attach(_View(window))
    window.pending.append(
        Notice("the owner answered: https://example.com/x", "answer", words="https://example.com/x")
    )
    window.pending.append(Notice("the owner picked: https://evil.test", "answer"))
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("probe"), say("Done.")])
    agent, _ = _agent(model, questions, [_probe(seen)])

    agent.handle("open it", window.hooks())

    assert seen["words"] == "open it\nhttps://example.com/x"


def test_a_request_begun_by_a_typed_answer_counts_that_text_as_the_owners_own() -> None:
    questions = Questions(300.0, Clock())
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("probe"), say("Done.")])
    agent, _ = _agent(model, questions, [_probe(seen)])

    agent.handle("note", Hooks(), noted="answer", typed="https://example.com/x")

    assert seen["words"] == "https://example.com/x"


def test_a_waiting_question_answered_by_typing_adds_the_owners_words() -> None:
    questions, _, _ = _setup()
    seen: dict[str, Any] = {}

    def run_op() -> None:
        op = operation(questions)
        with request_scope(foreign=False, words="open it") as request:
            op.run(validate_args(op, _args(wait=True)))
            seen["words"] = request.words

    thread = threading.Thread(target=run_op)
    thread.start()
    question = _until_open(questions)
    questions.answer(question, [0], "https://example.com/x")
    thread.join(5)

    assert seen["words"] == "open it\nhttps://example.com/x"


def test_a_question_asked_after_reading_outside_text_is_marked() -> None:
    questions, view, _ = _setup()
    op = operation(questions)

    with request_scope(foreign=False) as request:
        op.run(validate_args(op, _args()))
        request.saw("web")
    first = view.opened[0]
    questions.reset()
    with request_scope(foreign=False) as request:
        request.saw("web")
        op.run(validate_args(op, _args()))

    assert not first.outside
    assert view.opened[1].outside


# The model's own pick is optional, and the answer reads as whole sentences


def _ask_without_a_pick(questions: Questions) -> Question:
    arguments = {k: v for k, v in _args().items() if k != "recommended"}
    with request_scope(foreign=False):
        op = operation(questions)
        assert op.run(validate_args(op, arguments)).ok
    question = questions.current
    assert question is not None
    return question


def test_a_question_may_name_no_pick_and_the_options_keep_their_order() -> None:
    questions, view, _ = _setup()

    question = _ask_without_a_pick(questions)

    assert question.recommended is None
    assert question.order == (0, 1, 2)
    questions.dismiss(question)
    (notice,) = view.notices
    assert "the recommended option" not in notice.text
    assert "the option that is safest and best" in notice.text
    assert view.closed[0][1] == "Closed Pick without an answer: going on without it."


def test_a_pick_that_is_given_must_still_point_at_an_option() -> None:
    questions, _, _ = _setup()
    op = operation(questions)

    with (
        request_scope(foreign=False),
        pytest.raises(OperationError, match="recommended must be 0 to 2"),
    ):
        op.run(validate_args(op, _args(recommended=5)))


def test_the_schema_says_what_the_header_the_options_and_the_pick_take() -> None:
    properties = operation(Questions()).parameters["properties"]

    assert "at most 12 characters" in properties["header"]["description"]
    assert "2 to 4" in properties["options"]["description"]
    assert (
        "at most 60 characters"
        in properties["options"]["items"]["properties"]["label"]["description"]
    )
    assert "leave out when you have none" in properties["recommended"]["description"]


def test_an_answer_holds_whole_sentences_with_the_answers_in_quotes() -> None:
    questions, _, _ = _setup()
    question = _ask(questions)
    questions.answer(question, [0, 1, 2], "why not?")

    assert answer_text(question) == (
        'The owner picked "Alpha", "Bravo" and "Charlie". '
        'The owner answered in their own words: "why not?".'
    )


def test_an_answer_with_nothing_in_it_still_says_so() -> None:
    questions, _, _ = _setup()
    question = _ask(questions)

    assert answer_text(question) == "The owner gave an empty answer."


# The mark a question carries to what its answer starts or joins (#107)


def _ask_after(questions: Questions, *origins: str) -> Question:
    """Open a question the way the operation does, in a request that read `origins`."""
    op = operation(questions)
    with request_scope(foreign=False) as request:
        for origin in origins:
            request.saw(origin)
        assert op.run(validate_args(op, _args())).ok
    question = questions.current
    assert question is not None
    return question


@pytest.mark.parametrize("how", ["answer", "typed", "timeout", "close"])
def test_every_notice_of_a_question_written_after_outside_text_carries_the_mark(how: str) -> None:
    questions, view, clock = _setup()
    question = _ask_after(questions, "web", "file")

    match how:
        case "answer":
            questions.answer(question, [0])
        case "typed":
            questions.answer(question, [], "my own words")
        case "timeout":
            clock.now += 301
            questions.expire()
        case _:
            questions.dismiss(question)

    (notice,) = view.notices
    assert notice.outside == frozenset({"web", "file"})
    assert notice.origin is Origin.MODEL  # the header and labels are the model's words
    assert notice.words == ("my own words" if how == "typed" else "")  # the owner's stay theirs


def test_a_notice_of_a_question_written_without_outside_text_is_unmarked() -> None:
    questions, view, _ = _setup()
    question = _ask_after(questions)

    questions.answer(question, [0], "https://example.com/x")

    (notice,) = view.notices
    assert not notice.outside
    assert notice.origin is Origin.TOOL_STATUS
    assert notice.words == "https://example.com/x"


def test_a_notice_that_joins_a_running_request_marks_it_as_holding_outside_text() -> None:
    questions = Questions(300.0, Clock())
    window = Window(questions)
    window.pending.append(
        Notice(
            'Your question "Pick" was answered. The owner picked "Alpha".',
            "answer",
            Origin.MODEL,
            outside=frozenset({"web"}),
        )
    )
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("probe"), say("Done.")])
    agent, audit = _agent(model, questions, [_probe(seen)])

    agent.handle("sort it out", window.hooks())

    assert seen["outside"] == {"web"}
    (event,) = [e for e in audit.events if e["event"] == "notice"]
    assert event["outside"] == ["web"]


def test_a_notice_without_the_mark_leaves_the_running_request_clean() -> None:
    questions = Questions(300.0, Clock())
    window = Window(questions)
    window.pending.append(Notice('Your question "Pick" was answered.', "answer"))
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("probe"), say("Done.")])
    agent, audit = _agent(model, questions, [_probe(seen)])

    agent.handle("sort it out", window.hooks())

    assert seen["outside"] == set()
    (event,) = [e for e in audit.events if e["event"] == "notice"]
    assert "outside" not in event


def test_a_request_begun_by_a_marked_answer_holds_outside_text_and_keeps_the_typed_words() -> None:
    questions = Questions(300.0, Clock())
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("probe"), say("Done.")])
    agent, _ = _agent(model, questions, [_probe(seen)])

    agent.handle("note", Hooks(), noted="answer", steered_by={"web"}, typed="https://example.com/x")

    assert seen["outside"] == {"web"}
    assert seen["words"] == "https://example.com/x"  # what the owner typed is still theirs


def _owner_only(seen: dict[str, Any]) -> Operation:
    """An operation only the owner's own request may use, as a process stop or a shell command."""

    def run(_args: dict[str, Any]) -> Result:
        seen["ran"] = seen.get("ran", 0) + 1
        refuse_unless_owner(current_request(), "stop a program", allowed_outside=frozenset())
        return Result("stopped")

    return Operation("stopper", "stop", {"type": "object", "properties": {}}, run)


def _tool_results(model: ScriptedModel) -> list[str]:
    return [str(m["content"]) for m in model.seen[-1] if m["role"] == "tool"]


@pytest.mark.parametrize(("marked", "refused"), [(True, True), (False, False)])
def test_the_request_an_answer_begins_refuses_an_owner_only_call_when_the_question_was_marked(
    *, marked: bool, refused: bool
) -> None:
    questions = Questions(300.0, Clock())
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("stopper"), say("Done.")])
    agent, _ = _agent(model, questions, [_owner_only(seen)])

    agent.handle("note", Hooks(), noted="answer", steered_by={"web"} if marked else ())

    assert any("only" in result for result in _tool_results(model)) is refused


@pytest.mark.parametrize(("marked", "refused"), [(True, True), (False, False)])
def test_the_request_an_answer_joins_refuses_an_owner_only_call_when_the_question_was_marked(
    *, marked: bool, refused: bool
) -> None:
    questions = Questions(300.0, Clock())
    window = Window(questions)
    window.pending.append(
        Notice(
            "answered",
            "answer",
            Origin.MODEL if marked else Origin.TOOL_STATUS,
            outside=frozenset({"web"}) if marked else frozenset(),
        )
    )
    seen: dict[str, Any] = {}
    model = ScriptedModel([call("stopper"), say("Done.")])
    agent, _ = _agent(model, questions, [_owner_only(seen)])

    agent.handle("stop the thing", window.hooks())

    assert any("only" in result for result in _tool_results(model)) is refused


def test_the_request_event_records_the_outside_text_a_note_began_it_with() -> None:
    questions = Questions(300.0, Clock())
    model = ScriptedModel([say("Done.")])
    agent, audit = _agent(model, questions)

    agent.handle("note", Hooks(), noted="answer", steered_by={"web", "file"})
    agent.handle("note", Hooks(), noted="answer")

    marked, plain = [e for e in audit.events if e["event"] == "request"]
    assert marked["steered_by"] == ["file", "web"]
    assert marked["source"] == "note"
    assert "steered_by" not in plain


def test_a_question_takes_its_origins_as_a_set_and_not_a_bare_string() -> None:
    questions, _, _ = _setup()

    with pytest.raises(TypeError):
        questions.ask(
            header="Pick",
            text="Which one?",
            options=[Choice("A", ""), Choice("B", "")],
            multi=False,
            recommended=None,
            wait=False,
            outside="web",  # pyright: ignore[reportArgumentType] - a string would split into letters
        )
