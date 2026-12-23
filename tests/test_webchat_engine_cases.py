"""What the web server's end of the engine must do, the same in Python as in Rust.

`contracts/cases/web_engine.json` holds what went in and what came of it. The Rust tests of the same
file are in `host-rs/web/src/engine/`.
"""

import json
from pathlib import Path

from jarvis_host.webchat.engine_receipts import Receipts

CASES = json.loads(
    (Path(__file__).parents[1] / "contracts/cases/web_engine.json").read_text(encoding="utf-8")
)


def test_a_reply_says_what_its_tools_came_to_as_the_shared_cases_say() -> None:
    for case in CASES["receipts"]:
        receipts = Receipts(acting=case["acting"])
        for name, args, code, exit_code in case["ended"]:
            receipts.ended(name, args, code, exit_code)
        again = Receipts(acting=case["acting"])
        again.restore(json.loads(json.dumps(receipts.kept())))
        for one in (receipts, again):  # a restart changes nothing
            told = one.told(case["reply"], case["beside"], checked=case["checked"])
            assert told == case["told"], case
