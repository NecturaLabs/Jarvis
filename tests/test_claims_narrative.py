"""A reply that tells what someone else did is not Jarvis claiming a deed (F4, 2026-12-09).

A history paragraph with a third-person subject ("the game had taken shape in England") was read
as Jarvis reporting an action and replaced with "That was not done.". Only Jarvis's own deeds
count: first person, or the subjectless report form ("Paused.", "Done - turned it off.").
"""

import re

import pytest
from test_agent import Clock, ScriptedModel

from jarvis.agent import UNDONE, Agent, Hooks, claimed_deeds, claims_action
from jarvis.agent.calls import web_stagnant_and_hint
from jarvis.agent.turn import Cues, TurnState
from jarvis.audit import AuditLog
from jarvis.operations import Registry, Result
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

NARRATIVE = [
    "The game had taken shape in England.",
    "By the 1700s, the game had taken shape in England as draughts.",
    "The Romans had built roads across Gaul.",
    "The band had recorded the album in Berlin.",
    "She had turned the lights off before leaving.",
    "He had turned it off before the storm.",
    "The brothers had set the record in 1903.",
    "The brothers had set it.",
    "The game had set.",
    "The Romans had taken Gaul.",
    "The Romans had taken it.",
    "Gutenberg had built a press.",
    "The game had spread across Europe.",
    "The company had launched the product in 1998.",
    "The engineers had fixed it.",
    "The monks had copied the books.",
    "The army had moved north.",
    "The city had been taken.",
    "The game was taken to America.",
    "Computer scientists had solved the game.",
    "The rebels had closed the port.",
    "Valve had opened the store.",
    "The team had sent the probe to Mars.",
    "She turned the lights off before leaving.",
    "The band recorded the album in Berlin.",
    "The Romans built roads across Gaul.",
    "They had paused the war in winter.",
    "She set the record in 1998.",
    "It had set a new record.",
    "The king had stopped the war.",
    "The players had started the game.",
    "The village had been paused by the snow.",
    "They had been sent to the front.",
    "We had been updated on the plan.",
]

STILL_CLAIMS = [
    "Paused.",
    "I paused it.",
    "I've set the volume to thirty.",
    "Set it to 30.",
    "Done - turned it off.",
    "Sure - I muted it.",
    "Screenshot taken.",
    "Reminder set for five.",
    "I've taken a screenshot.",
    "The file has been written.",
    "Your reminder is set for five.",
    "They are sent.",
    "They are removed from the list.",
    "We have been updated.",
]


def _sentences(text: str) -> list[str]:
    return re.split(r"(?<=[.!?])\s+", text)


@pytest.mark.parametrize("worked", [False, True])
def test_a_history_paragraph_claims_no_deed(worked: bool) -> None:
    assert claimed_deeds(CHECKERS, worked=worked) == 0
    assert not claims_action(CHECKERS, worked=worked)
    for sentence in _sentences(CHECKERS):
        assert claimed_deeds(sentence, worked=worked) == 0, sentence


@pytest.mark.parametrize("worked", [False, True])
@pytest.mark.parametrize("sentence", NARRATIVE)
def test_what_someone_else_did_is_not_a_claim(sentence: str, worked: bool) -> None:
    assert claimed_deeds(sentence, worked=worked) == 0
    assert not claims_action(sentence, worked=worked)


@pytest.mark.parametrize("worked", [False, True])
@pytest.mark.parametrize("reply", STILL_CLAIMS)
def test_jarvis_own_deeds_still_count(reply: str, worked: bool) -> None:
    assert claimed_deeds(reply, worked=worked) >= 1
    assert claims_action(reply, worked=worked)


def test_a_history_answer_after_no_action_is_not_replaced() -> None:
    model = ScriptedModel([{"role": "assistant", "content": CHECKERS}])
    audit = AuditLog(None)
    agent = Agent(model, Registry([no_action_operation()]), "system", audit, {}, clock=Clock())

    reply = agent.handle("tell me the history of checkers", Hooks())

    assert reply == CHECKERS
    assert reply != UNDONE
    events = [e["event"] for e in audit.events]
    assert "claimed_without_action" not in events
    assert "claim_replaced" not in events


def test_passive_general_verification_prose_is_not_a_claim() -> None:
    prose = "Yes, a password is a secret. How a password is stored and verified uses salted hashes."
    assert not claims_action(prose)
    assert claims_action("Found the typo and fixed it.")
    assert claims_action("I found it and verified it.")


def test_web_search_stagnation_and_unread_url_hint() -> None:
    turn = TurnState(messages=[], started=0.0, cues=Cues(Hooks(), 1.0))
    res1 = Result("Results for 'q1':\n1. Field News\n   https://example.org/news\n   Snippet.")
    res2 = Result("Results for 'q2':\n1. Field News\n   https://example.org/news\n   Snippet.")
    assert web_stagnant_and_hint(turn, "web_search", {"query": "q1"}, res1) == (False, "")
    stagnant, hint = web_stagnant_and_hint(turn, "web_search", {"query": "q2"}, res2)
    assert stagnant
    assert "web_read" in hint
    failed = Result("Could not open.", ok=False)
    stagnant, hint = web_stagnant_and_hint(
        turn, "web_read", {"url": "https://guessed.example/x"}, failed
    )
    assert not stagnant
    assert "search results" in hint
    stagnant, hint = web_stagnant_and_hint(
        turn, "web_read", {"url": "https://guessed.example/x"}, failed
    )
    assert stagnant
    assert "search results" in hint
    assert web_stagnant_and_hint(
        turn, "web_read", {"url": "https://example.org/news"}, Result("Body text.")
    ) == (False, "")
    assert web_stagnant_and_hint(turn, "web_search", {"query": "q3"}, res2) == (True, "")
