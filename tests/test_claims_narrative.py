"""A reply that tells what someone else did is not Jarvis claiming a deed (F4, 2026-12-09).

A history paragraph with a third-person subject ("the game had taken shape in England") was read
as Jarvis reporting an action and replaced with "That was not done.". Only Jarvis's own deeds
count: first person, or the subjectless report form ("Paused.", "Done - turned it off.").
"""

from rust_agent import Agent
from test_agent import Clock, ScriptedModel

from jarvis.audit import AuditLog
from jarvis.hooks import Hooks
from jarvis.operations import Registry
from jarvis_host.app import no_action_operation

CHECKERS = (
    "Checkers descends from the ancient game of Alquerque, known across Egypt, the Middle East and "
    "Europe for centuries, evolving through medieval variations into the modern rules we know "
    'today. By the 1700s, the game had taken shape in England as "draughts," spreading across '
    "Europe and eventually to America, where it became known as checkers. The game gained "
    "popularity in saloons, parlors and schools, becoming a staple of casual competition. "
    "Strategically simple yet deceptively deep, checkers endured as a game of skill and "
    "foresight. In 2007, computer scientists solved the game, proving perfect play always leads "
    "to a draw—yet humans still play it for the tension, the blunders, and the quiet "
    "satisfaction of out-thinking an opponent across a red-and-black board."
)


def test_a_history_answer_after_no_action_is_not_replaced() -> None:
    model = ScriptedModel([{"role": "assistant", "content": CHECKERS}])
    audit = AuditLog(None)
    agent = Agent(model, Registry([no_action_operation()]), "system", audit, {}, clock=Clock())

    reply = agent.handle("tell me the history of checkers", Hooks())

    assert reply == CHECKERS
    assert len(model.seen) == 1  # and it was not asked again
