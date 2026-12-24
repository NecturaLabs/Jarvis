"""What `jarvis.memory` does with the made-up conversations that Rust is tested with too."""

import json

import conversation_cases


def test_python_still_does_what_the_cases_say() -> None:
    cases = json.loads(conversation_cases.CASES.read_text(encoding="utf-8"))
    assert len(cases) == 12
    for at, case in enumerate(cases):
        assert json.loads(json.dumps(conversation_cases.case(f"kept-{at}"))) == case
