"""The voice service's requests, answered by `jarvis-tools` as Python answers them."""

from pathlib import Path

import pytest
from ask_sides import Answer, built, calls, says, unlike
from voice_sides import Talk

pytestmark = pytest.mark.skipif(not built(), reason="needs the programs of host-rs")
CHECKOUT = Path(__file__).resolve().parents[1]
REPLY = "It is noon. The sun is high. Have a good day."

ASKS = {"words": "What time is it?"}
# Of this computer, so the tool refuses it before it reaches anyone.
PAGE: dict[str, object] = {"url": "http://127.0.0.1:9/"}
SUM = calls(("calculate", {"expression": "12 * 12"}))


def said(words: str) -> Answer:
    """An answer in the reply's own call."""
    return calls(("no_action", {"reply": words}))


TALKS = {
    "in words": Talk([ASKS], [says(REPLY)]),
    "as a call": Talk([ASKS], [said(REPLY)]),
    "with a tool": Talk(
        [{"words": "What is 12 times 12?", "recording": "a.wav", "echo": "none"}],
        [SUM, said("That makes 144.")],
    ),
    "said twice": Talk([ASKS], [calls(("no_action", {"reply": "Noon.", "repeat": 2}))]),
    "without a word": Talk([ASKS], [says("")]),
    "by a model that is down": Talk([ASKS], [b"no", b"no", b"no", b"no"]),
    "by a model that loads": Talk([ASKS], [says("Noon.")], loaded="unloaded"),
    "in silence": Talk([{"words": "Never mind."}], [calls(("stay_quiet", {}))]),
    "with a line about the work": Talk(
        [{**ASKS, "narrates": True}],
        [
            calls(("web_read", {**PAGE, "progress": "Let me look that up."})),
            said("Noon."),
        ],
    ),
    "with a slow tool": Talk([ASKS], [calls(("web_read", PAGE)), said("Noon.")]),
    "with a tool of the service": Talk(
        [{"words": "What do you watch?"}],
        [calls(("pc_watches", {})), calls(("pc_watch_stop", {"watch": 3})), said("Nothing.")],
    ),
    "with a watch nobody can set": Talk(
        [{"words": "Watch the screen for a cat."}],
        [
            calls(
                (
                    "pc_watch",
                    {
                        "of": "screen",
                        "condition": "a cat",
                        "every_s": 30,
                        "for_min": 5,
                        "repeat": False,
                    },
                )
            ),
            said("I cannot see."),
        ],
    ),
    "with a tool there is not": Talk([ASKS], [calls(("fly", {"to": "Mars"})), said("No.")]),
    "with wrong arguments": Talk([ASKS], [calls(("calculate", {"sum": 1})), said("No.")]),
    "with the same call again": Talk([ASKS], [SUM, SUM, said("144.")]),
    "stopped at its first sentence": Talk(
        [{**ASKS, "stops_at": ["say", 1], "heard": "It is"}],
        [{"slowly": ["It is noon. The", " sun is high. Have", " a good day."]}],
    ),
    "stopped before a tool": Talk(
        [{"words": "What is 12 times 12?", "stops_at": ["row", 2]}, ASKS],
        [SUM, said("Noon."), said("Later.")],
    ),
    "stopped by words that take long to make out": Talk(
        [{**ASKS, "stops_at": ["row", 1], "makes_out": [1.5, True]}, ASKS],
        [SUM, said("Noon.")],
    ),
    "over words that were no stop": Talk(
        [{**ASKS, "stops_at": ["row", 1], "makes_out": [1.5, False]}], [SUM, said("144.")]
    ),
    "just after PC audio": Talk(
        [{**ASKS, "overlap": True, "wake_gap_s": 2.5, "echo": "none"}],
        [calls(("pc_shell", {"command": "true"})), said("I will not.")],
        settings="[shell]\nenabled = true\n",
    ),
    "with PC audio silent": Talk([{**ASKS, "overlap": False}], [said("Noon.")]),
    "heard in part": Talk(
        [{**ASKS, "heard": "It is noon."}, {"words": "And then?"}], [says(REPLY), says("Dusk.")]
    ),
    "one after the other": Talk(
        [{"words": "What is 12 times 12?"}, {"words": "And that twice?"}, ASKS],
        [
            SUM,
            said("144."),
            calls(("calculate", {"expression": "144 * 2"})),
            said("288."),
            said("Noon."),
        ],
    ),
    "forgotten": Talk(
        [{"words": "Forget what we said."}, ASKS],
        [calls(("forget_conversation", {})), said("Forgotten."), said("Noon.")],
    ),
    "without transcripts": Talk(
        [ASKS, ASKS], [said("Noon."), said("Still noon.")], "[privacy]\ntranscripts = false\n"
    ),
    "with a digest in the log": Talk(
        [ASKS], [SUM, said("144.")], '[privacy]\naudit_text = "digest"\n'
    ),
}


@pytest.mark.parametrize("name", TALKS)
def test_both_programs_answer_alike(name: str, tmp_path: Path) -> None:
    mine, theirs = TALKS[name].both(tmp_path, CHECKOUT)
    differs = "\n".join(unlike(mine.all(), theirs.all()))
    assert not differs, differs


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("web_search", {"query": "noon"}),
        ("weather", {}),
        ("spotify_play", {}),
        ("web_read", {"url": "https://a.example/"}),
    ],
)
def test_no_talk_here_reaches_another_computer(tool: str, args: dict[str, object]) -> None:
    with pytest.raises(AssertionError, match="would leave this computer"):
        Talk([ASKS], [calls((tool, args))])
