"""Made-up conversations and what `jarvis.memory` does: `contracts/cases/conversation.json`.

`python tests/conversation_cases.py <file> <seed> <count>` writes others, for one comparison.
"""

import json
import random
import sys
import tempfile
from pathlib import Path
from typing import Any

from jarvis.memory import Conversation, conversation_file, fingerprint, saved_turn, view_of

CASES = Path(__file__).resolve().parent.parent / "contracts" / "cases" / "conversation.json"
WRITTEN = """# A *head*
```py
- **one** _two_
```
| a | b |
|---|:-:|
| c |  |

1. [Words](https://a.example/a) and `code`, ***both*** snake_case_name
> quoted:
  * last - of all"""
WORDS = [
    "Hello.",
    "",
    "Read <b>this</b> page",
    "\u05e9\u05dc\u05d5\u05dd",
    "a & b",
    "\U0001f600",
    "word " * 90,
    WRITTEN,
    "x" * 900,
]
ORIGINS = ["", "", "", "web", "process", "file", "memory", "No Name", "transcript"]
ADDS = [
    "(The owner adds, while you work on this request:) and louder",
    "(The user adds, while you work on this request:) and louder",
    "(Jarvis's note, not the owner's words, while you work on this request:) 2",
    "words of nobody",
]
# How much a conversation holds after each step, and what the model then reads.
type Case = dict[str, Any]


def _work(pick: random.Random) -> list[dict[str, Any]]:
    work: list[dict[str, Any]] = []
    for at in range(pick.choice([0, 0, 1, 2, 3])):
        names = [f"c{at}{part}" for part in range(pick.choice([1, 1, 2]))]
        calls = [
            {
                "id": name,
                "type": "function",
                "function": {"name": "web_read", "arguments": '{"a": "\u00e9"}'},
            }
            for name in names
        ]
        work.append({"role": "assistant", "content": pick.choice(WORDS), "tool_calls": calls})
        for name in names[: pick.choice([len(names)] * 5 + [0])]:
            origin = pick.choice(["web", "process", "file", "pc_audio"])
            words = pick.choice([f'<data origin="{origin}">{pick.choice(WORDS)}</data>', "Done."])
            work.append({"role": "tool", "tool_call_id": name, "content": words, "extra": 1})
        if not pick.randrange(3):
            work.append({"role": "user", "content": pick.choice(ADDS)})
    if not pick.randrange(10):
        foreign: list[Any] = [
            {"role": "system", "content": "x"},
            {"role": "tool", "content": "x"},
            3,
        ]
        work.insert(0, pick.choice(foreign))
    return work


def _turn(pick: random.Random) -> dict[str, Any]:
    return {
        "request": pick.choice(WORDS),
        "reply": pick.choice(WORDS),
        "actions": pick.choice(["", "", "web_read ok"]),
        "outside": pick.choice(ORIGINS),
        "at": 12.5,
        "private": pick.choice([False, False, True, "yes"]),
        "looked": pick.choice(["", "", "kettles; <a>"]),
        "work": _work(pick),
        "said": pick.choice(["", "voice", "chat", "scheduled", "nobody"]),
        "answered": pick.choice(["", "voice", "chat", "scheduled"]),
        "when": pick.choice([0, 1.5, 1_700_000_000, -3, True, 1e12]),
        "thought": pick.choice(["", "", "I think.", "t" * 1600]),
        "uid": pick.choice(["0123456789abcdef", "short", None]),
    }


def _held(memory: Conversation) -> dict[str, Any]:
    marks = [memory.summary_outside, memory.summary_private]
    marks += [memory.holds_outside_text_but("process"), memory.holds_private_text]
    return {"cost": memory.cost(), "marks": marks, "messages": memory.messages()}


def _saved(memory: Conversation, folder: Path) -> dict[str, Any]:
    memory.save(folder / "saved.json", at=0.0)
    return json.loads((folder / "saved.json").read_text(encoding="utf-8"))


def case(seed: str) -> Case:
    """One conversation, as a file has it, and what comes of it."""
    pick = random.Random(seed)
    file: dict[str, Any] = {
        "version": 1,
        "turns": [_turn(pick) for _ in range(pick.randint(0, 5))],
        "summary": pick.choice(["", "", "We spoke <of> tea."]),
        "summary_outside": pick.choice([False, True]),
        "summary_private": pick.choice([False, True]),
        "session": pick.choice(["", "not a session"]),
    }
    if file["turns"] and pick.randrange(2):
        upto = fingerprint(saved_turn(pick.choice(file["turns"])))
        view = {
            "summary": pick.choice(["", "Its <own>."]),
            "upto": pick.choice([upto, upto, "nowhere"]),
            "outside": pick.choice([False, True]),
            "private": pick.choice([False, True]),
        }
        file["views"] = {pick.choice(["voice", "voice", "chat"]): view}
    budget = pick.choice([0, 60, 200, 500, 1000, 5000])
    spare, given = pick.choice([False, True]), json.loads(json.dumps(file))
    with tempfile.TemporaryDirectory() as made:
        folder = Path(made)
        conversation_file(folder / "one.json").write(file, ensure_ascii=False)

        def read() -> tuple[Conversation, bool]:
            memory = Conversation(budget)
            is_read = memory.load(folder / "one.json")
            memory.views.clear()  # only the voice reads them, as below
            return memory, is_read

        memory, is_read = read()
        told: Case = {"is_read": is_read, "read": _held(memory), "over": memory.over_budget()}
        told["saved"] = _saved(memory, folder)
        shared = Conversation(budget, reader="voice")
        shared.load(folder / "one.json")
        told["voice"] = _held(view_of(shared, "voice", budget))
        folds = memory.oldest_to_fold()
        told["to_fold"] = len(folds)
        memory.fold(folds, " A summary. ")
        told["folded"] = _held(memory)
        memory, _ = read()
        told["shed"] = [memory.shed_work(budget * 3 // 4), _held(memory)]
        memory, _ = read()
        told["dropped"] = [memory.drop_to_fit(spare=spare), _held(memory)]
    return {"budget": budget, "spare": spare, "file": given, "then": told}


def write(path: Path, seed: str, count: int) -> None:
    """Write so many cases."""
    cases = [case(f"{seed}-{at}") for at in range(count)]
    lines = ",\n".join(json.dumps(one) for one in cases)
    path.write_text(f"[\n{lines}\n]\n", encoding="utf-8")


if __name__ == "__main__":
    write(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]))
