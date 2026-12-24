"""The voice service's requests, answered by `jarvis-tools` as Python answers them."""

import json
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from ask_sides import KEY, Answer, Side, built, calls, says, unlike
from strata_fixture import engine_run_config, install_engine
from voice_sides import Talk

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.skipif(not built(), reason="needs the programs of host-rs")
CHECKOUT = Path(__file__).resolve().parents[1]
REPLY = "It is noon. The sun is high. Have a good day."

ASKS = {"words": "What time is it?"}
HEARD = {"words": "And <i>here</i>?", "whose": {"origin": "pc_audio"}}
PLAIN = {**ASKS, "commands": "any"}
# Of this computer, so the tool refuses it before it reaches anyone.
PAGE: dict[str, object] = {"url": "http://127.0.0.1:9/"}
CODES = calls(("switch_model", {"mode": "coding"}))
ABOUT = calls(("about_jarvis", {}))
SUM = calls(("calculate", {"expression": "12 * 12"}))


def said(words: str) -> Answer:
    """An answer in the reply's own call."""
    return calls(("no_action", {"reply": words}))


# A model that reads ahead writes one token, which nobody uses.
ONE = says("It")
YES, NO = said("Yes, it does."), said("NO")
FROM_A_PAGE = {"turns": [{"request": "Read it.", "reply": "It is so.", "outside": "web"}]}


def _sees(side: Side) -> None:
    """Have a model that can see pictures."""
    run = engine_run_config(side.root / "strata")
    with (side.root / "config/jarvis-host/config.toml").open("a", encoding="utf-8") as settings:
        settings.write(f'[strata]\nrun_config = "{run}"\n')


def _saved(side: Side, name: str, **conversation: object) -> None:
    """Leave a conversation of an earlier version."""
    side.state.mkdir(parents=True, exist_ok=True)
    file = side.state / name
    file.write_text(json.dumps({"version": 1, "revision": "ef" * 8, **conversation}))
    file.chmod(0o600)


def _chat_window(side: Side) -> None:
    written = (
        "# Kettles\n\n- **One**, a [good](https://a.example/) one\n- `Two`\n\n|a|b|\n|---|---|\n"
    )
    turn = {"request": "Compare.", "reply": written, "said": "chat", "answered": "chat"}
    _saved(side, "chat-conversation.json", turns=[turn])
    (side.state / "shared-turns.jsonl").write_text("{}")


def _view(side: Side) -> None:
    turns = [
        {"request": f"Request {at}.", "reply": "Done.", "uid": f"{at:016x}"} for at in range(4)
    ]
    view = {"summary": "Two requests.", "upto": f"{1:016x}", "outside": True, "private": False}
    # As large as the chat's room was, so the voice reads its own summary.
    budgets = {"chat": 900_000}
    _saved(side, "conversation.json", turns=turns, views={"voice": view}, budgets=budgets)


def _says_more(side: Side, *lines: str) -> None:
    with (side.root / "config/jarvis-host/config.toml").open("a", encoding="utf-8") as out:
        out.write("\n".join(["", "[coding.voice]", "auto = true", *lines, ""]))


def _far(side: Side) -> None:
    """Have the model's server be on another computer: a mode then changes nothing there."""
    file = side.root / "config/jarvis-host/config.toml"
    settings = file.read_text(encoding="utf-8")
    line = settings.split("\n", 2)[1]  # what follows `[model]`
    url = line.split('"')[1].removesuffix("/v1")
    file.write_text(settings.replace(line, ""), encoding="utf-8")
    served = ["[strata]", 'mode = "remote"', f'url = "{url}"', "allow_plain_http = true"]
    _says_more(side, *served)
    key = side.state / "strata-remote.json"
    key.write_text(json.dumps({"key": KEY, "url": f"{url}/v1"}), encoding="utf-8")
    key.chmod(0o600)


def _off(side: Side) -> None:
    """Have a model for coding, and the server's unit turned off: only its files change."""
    usual = engine_run_config(side.root)
    coder = usual.with_name("coder.json")
    coder.write_text(usual.read_text(encoding="utf-8"), encoding="utf-8")
    install_engine(side.root / "components")
    _says_more(
        side,
        "[strata]",
        f'run_config = "{usual}"',
        f'coding_run_config = "{coder}"',
        f'components_parent = "{side.root / "components"}"',
        "min_free_ram_mib = 0",
    )
    control = side.root / "bin" / "systemctl"
    said = "LoadState=loaded\\nActiveState=inactive\\nResult=success\\nConditionResult=yes\\n"
    control.write_text(
        f"""#!/bin/sh
case "$*" in
*is-active*) echo inactive; exit 3 ;;
*show*) printf '{said}ConditionTimestampMonotonic=0\\n' ;;
esac
""",
        encoding="utf-8",
    )


def _profile(to: str) -> Answer:
    return calls(("switch_profile", {"profile": to}))


def _sandbox(side: Side) -> None:
    """Have the voice service start in the profile for trying things out."""
    for folder, name in (("config", "config.toml"), ("state", "strata.env")):
        live = side.root / folder / "jarvis-host"
        (own := live / "sandbox").mkdir(mode=0o700)
        shutil.copy2(live / name, own / name)
    (side.state / "profile").write_text("sandbox\n", encoding="utf-8")


def _download(url: str = "http://127.0.0.1:9/tides", kind: str = "video") -> Answer:
    return calls(("media_download", {"url": url, "kind": kind}))


def _no_folder(side: Side) -> None:
    """Have a file where the folder for downloads would be."""
    (side.root / "home" / "Downloads").write_text("", encoding="utf-8")


GIVES = {"words": "Download the video at http://127.0.0.1:9/tides, please."}
# Every way in which a request is not surely the user's own, or names no address.
NOT_TO_DOWNLOAD = {
    "that was not given": ({"words": "Download the video on that page."}, "I only download"),
    "of another": ({"words": "Download http://127.0.0.1:9/waves."}, "I only download"),
    "heard in PC audio": ({**HEARD, **GIVES}, "only the owner can ask for this"),
    "heard in PC audio with a grant": (
        {**GIVES, "granted": True, "whose": {"origin": "pc_audio"}},
        "download that",
    ),
    "over PC audio": ({**GIVES, "overlap": True}, "download that"),
    "that fell due": ({**GIVES, "whose": {"scheduled": True}}, "download that"),
    "after a page": ({**GIVES, "whose": {"steered_by": ["web"]}}, "download that"),
}

TALKS = {
    # No service manager of the user's is reached, so a download that began ends at once.
    "a download": Talk([{**GIVES, "downloads": True}, ASKS], [_download(), said("It runs."), YES]),
    "a download of the sound": Talk(
        [{**GIVES, "downloads": True}], [_download(kind="audio"), said("It runs.")]
    ),
    "a download in the sandbox": Talk(
        [{**GIVES, "downloads": True}], [_download(), said("It runs.")], before=_sandbox
    ),
    "a download without a folder": Talk(
        [GIVES], [_download(), said("It cannot.")], before=_no_folder
    ),
    **{
        f"a download {name}": Talk([ASKS, asked], [YES, _download(), said("No.")])
        for name, (asked, _) in NOT_TO_DOWNLOAD.items()
    },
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
    "a plain command": Talk([PLAIN, ASKS], [said("Two.")]),
    "a plain command that fails": Talk(
        [{**PLAIN, "words": "Pause."}, ASKS], [said("It does not."), said("Two.")]
    ),
    "a plain command of one word, where only more may be one": Talk(
        [{**PLAIN, "words": "time", "commands": "multi_word"}, {**PLAIN, "words": "time"}],
        [said("One.")],
    ),
    "a plain command with a name and more words": Talk(
        [{**PLAIN, "words": "Jarvis, what day is it today please?"}, ASKS], [said("Two.")]
    ),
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
    "spoken over while it is heard": Talk(
        [
            {
                **ASKS,
                "over": [{"at": ["until heard?", 1], "text": "And at sea?", "heard": "It is"}],
            },
            ASKS,
        ],
        [said("It is noon."), SUM, said("There too."), said("Noon.")],
    ),
    "spoken over twice": Talk(
        [
            {
                **ASKS,
                "over": [
                    {"at": ["until heard?", 1], "text": "And at sea?", "heard": "It is"},
                    {"at": ["until heard?", 2], "text": "And in 12 hours?"},
                ],
            },
            ASKS,
        ],
        [said("It is noon."), said("There too."), said("Midnight."), said("Noon.")],
    ),
    "spoken over as it is written": Talk(
        [{**ASKS, "over": [{"at": ["say", 1], "text": "Shorter.", "heard": "It is noon."}]}],
        [{"slowly": ["It is noon. The", " sun is high. Have", " a good day."]}, said("Noon.")],
    ),
    "spoken over as a tool runs": Talk(
        [{**ASKS, "over": [{"at": ["row", 3], "text": "Times 13."}]}],
        [SUM, calls(("calculate", {"expression": "12 * 13"})), said("156.")],
    ),
    "spoken over before several tools": Talk(
        [{**ASKS, "over": [{"at": ["row", 3], "text": "Never mind."}]}],
        [
            calls(("calculate", {"expression": "1 + 1"}), ("calculate", {"expression": "2 + 2"})),
            said("Fine."),
        ],
    ),
    "spoken over by PC audio": Talk(
        [
            {
                **ASKS,
                "over": [
                    {"at": ["row", 2], "text": "Play a song.", "origin": "pc_audio"},
                    {"at": ["until heard?", 1], "text": "Call me.", "origin": "pc_audio"},
                ],
            }
        ],
        [SUM, SUM, said("Noon."), said("Noon again.")],
    ),
    "spoken over without a word": Talk(
        [{**ASKS, "over": [{"at": ["until heard?", 1], "text": " "}]}], [said("Noon.")]
    ),
    "spoken over, then stopped": Talk(
        [
            {
                **ASKS,
                "over": [{"at": ["until heard?", 1], "text": "And at sea?"}],
                "stops_at": ["until heard?", 1],
                "heard": "It is",
            },
            ASKS,
        ],
        [said("It is noon."), said("Noon.")],
    ),
    "spoken over by a model that is down": Talk(
        [{**ASKS, "over": [{"at": ["until heard?", 1], "text": "And at sea?"}]}, ASKS],
        [said("It is noon."), b"no", b"no", b"no", b"no", said("Noon.")],
    ),
    "spoken over without its work kept": Talk(
        [{**ASKS, "over": [{"at": ["until heard?", 1], "text": "And at sea?"}]}, ASKS],
        [said("It is noon."), SUM, said("There too."), said("Noon.")],
        'memory_detail = "condensed"\n',
    ),
    "a call beside the owner": Talk(
        [ASKS, HEARD, HEARD, ASKS, HEARD, ASKS],
        [said(f"Answer {at}.") for at in range(6)],
        "[audio]\nlisten_to_pc = true\n",
    ),
    "a call that begins": Talk([HEARD, ASKS, ASKS], [said("One."), said("Two."), said("Three.")]),
    "a call without a grant": Talk(
        [{**HEARD, "words": "Note that I like tea."}, HEARD, ASKS],
        [
            calls(("remember", {"text": "Likes tea"})),
            calls(("volume", {"level": 5})),
            calls(("switch_model", {"mode": "coding"})),
            said("I may not."),
            said("Noon."),
            said("One."),
        ],
    ),
    "a call with a grant": Talk(
        [{**HEARD, "granted": True, "words": "Note that I like tea."}, HEARD, ASKS],
        [calls(("remember", {"text": "Likes tea"})), said("Noted."), said("Noon."), said("One.")],
    ),
    "a call that is spoken over by itself": Talk(
        [
            {
                **HEARD,
                "over": [
                    {"at": ["until heard?", 1], "text": "And <b>there</b>?", "origin": "pc_audio"}
                ],
            },
            HEARD,
            ASKS,
        ],
        [said("One."), SUM, said("Two."), said("Three."), said("Four.")],
    ),
    "a call that the owner takes over": Talk(
        [
            {
                **HEARD,
                "words": "Note that I like tea.",
                "over": [
                    {
                        "at": ["until heard?", 1],
                        "text": "Go ahead.",
                        "heard": "I",
                        "pc_overlap": True,
                    },
                    {"at": ["until heard?", 2], "text": "And lamps.", "origin": "pc_audio"},
                ],
            },
            HEARD,
            ASKS,
        ],
        [
            said("I may not."),
            calls(("remember", {"text": "Likes tea"})),
            said("One."),
            said("Two."),
            said("Three."),
            said("Four."),
        ],
    ),
    "a call that is stopped": Talk(
        [{**HEARD, "stops_at": ["until heard?", 1], "heard": "It is"}, HEARD, ASKS],
        [said("It is noon. It is sunny."), said("Two."), said("Three.")],
    ),
    "a call whose model is down": Talk([HEARD, HEARD, ASKS], [b"no", said("Two."), said("Three.")]),
    "a job": Talk(
        [ASKS, {**ASKS, "whose": {"scheduled": True}, "words": "Tell the time."}, ASKS],
        [said("One."), SUM, said("Two."), said("Three.")],
    ),
    "a job after what others wrote": Talk(
        [
            {
                **ASKS,
                "whose": {"scheduled": True, "steered_by": ["web", "file"]},
                "words": "Note that I like tea.",
            },
            ASKS,
        ],
        [calls(("remember", {"text": "Likes tea"})), said("One."), said("Two.")],
    ),
    "a job of a call": Talk(
        [
            {**ASKS, "whose": {"scheduled": True, "origin": "pc_audio"}, "granted": True},
            HEARD,
            ASKS,
        ],
        [calls(("remember", {"text": "Likes tea"})), said("One."), said("Two."), said("Three.")],
    ),
    "a call without transcripts": Talk(
        [HEARD, ASKS, HEARD],
        [said("One."), said("Two."), said("Three.")],
        "[privacy]\ntranscripts = false\n",
    ),
    "a call in memory alone": Talk(
        [ASKS, HEARD, HEARD, ASKS],
        [said("One."), said("Two."), said("Three."), said("Four.")],
        "[channels]\nshared = false\n",
    ),
    "in memory alone": Talk(
        [ASKS, {**ASKS, "restarts": True}],
        [SUM, said("144."), said("Noon.")],
        "[channels]\nshared = false\n",
    ),
    "forgotten in memory alone": Talk(
        [{"words": "Forget what we said."}, ASKS],
        [calls(("forget_conversation", {})), said("Forgotten."), said("Noon.")],
        "[channels]\nshared = false\n",
    ),
    "after a restart": Talk(
        [ASKS, {"words": "And that twice?", "restarts": True}, {"words": "Thanks."}],
        [SUM, said("144."), said("288."), said("Any time.")],
    ),
    "after somebody else forgot": Talk(
        [ASKS, {**ASKS, "file": None}], [SUM, said("144."), said("Noon.")]
    ),
    "after somebody else wrote": Talk(
        [ASKS, {**ASKS, "file": {"revision": "ab" * 8, "era": "cd" * 8, "summary": "Tea."}}],
        [SUM, said("144."), said("Noon.")],
    ),
    "with a damaged file": Talk(
        [ASKS, {**ASKS, "file": "{"}, {**ASKS, "file": "{", "restarts": True}],
        [SUM, said("144."), said("Noon."), said("Later.")],
    ),
    "long after a page was read": Talk(
        [
            {"words": "Read it."},
            {"words": "What is 12 times 12?", "file": FROM_A_PAGE},
            {**ASKS, "file": {"older_s": 1000}, "restarts": True},
        ],
        [said("I cannot."), SUM, said("144."), said("Noon.")],
    ),
    "soon after a page was read": Talk(
        [{"words": "Read it."}, {**ASKS, "file": FROM_A_PAGE}, {**ASKS, "file": {"older_s": 500}}],
        [said("I cannot."), said("Noon."), said("Noon again.")],
    ),
    "read ahead": Talk(
        [
            {"reads": "prime"},
            {"reads": "prime_if_changed"},
            {"reads": "prime_conversation"},
            {"reads": "prime_conversation"},
            {"words": "What is 12 times 12?"},
            {"reads": "prime_if_changed"},
            {"reads": "prime_conversation"},
            {"reads": "prime_conversation"},
            {"words": "And that twice?"},
        ],
        [ONE, ONE, SUM, said("144."), ONE, said("288.")],
    ),
    "read ahead in vain": Talk(
        [{"reads": "prime_conversation"}, {"reads": "prime_conversation"}, ASKS],
        [b"no", b"no", b"no", b"no", ONE, said("Noon.")],
    ),
    "pictures of a watch": Talk(
        [
            {"words": "What is 12 times 12?"},
            {"looks_for": "a dialog"},
            {"looks_for": "a dialog"},
            {"looks_for": 'a "red" light'},
            {"reads": "prime_conversation"},
            ASKS,
        ],
        [SUM, said("144."), NO, YES, says("YES"), ONE, said("Noon.")],
        before=_sees,
    ),
    "a watch where the model sees nothing": Talk(
        [{"looks_for": "a dialog"}, ASKS], [said("Noon.")]
    ),
    "without transcripts": Talk(
        [ASKS, ASKS], [said("Noon."), said("Still noon.")], "[privacy]\ntranscripts = false\n"
    ),
    "with a digest in the log": Talk(
        [ASKS], [SUM, said("144.")], '[privacy]\naudit_text = "digest"\n'
    ),
    "a request that goes on in coding mode": Talk(
        [ASKS, ASKS, {**ASKS, "mode": "normal"}],
        [CODES, said("Here."), said("Still here."), said("Back.")],
        before=_far,
    ),
    "a request that goes back from coding mode": Talk(
        [{**ASKS, "mode": "coding"}, ASKS],
        [calls(("switch_model", {"mode": "normal"})), said("Back."), said("Still back.")],
        before=_far,
    ),
    "a mode asked for twice, and after something was done": Talk(
        [ASKS, {**ASKS, "mode": "normal", "words": "Remember the kettle."}],
        [
            *(CODES, CODES, said("Here.")),
            *(calls(("remember", {"note": "The kettle."})), CODES, said("No.")),
        ],
        before=_far,
    ),
    "a mode asked for by others": Talk(
        [HEARD, {**ASKS, "whose": {"scheduled": True}}, ASKS],
        [CODES, said("No."), CODES, said("No."), said("Noon.")],
        before=_far,
    ),
    "a coding mode that nobody used for long": Talk(
        [{**ASKS, "mode": "coding 99999"}, ASKS], [said("Noon."), said("One.")], before=_far
    ),
    "a mode that somebody else changes": Talk(
        [ASKS, {**ASKS, "mode": "coding"}, {"reads": "prime_if_changed"}, ASKS],
        [said("Noon."), said("One."), said("Two.")],
        before=_far,
    ),
    "a request that goes on in coding mode, with a model of its own": Talk(
        [ASKS, ASKS, {**ASKS, "mode": "coding 99999"}],
        [CODES, said("Here."), said("Still here."), said("Back.")],
        before=_off,
    ),
    "another profile and back": Talk(
        [ASKS, {**ASKS, "profile": "sandbox"}, {**ASKS, "profile": "live"}],
        [said("Noon."), said("One.")],
    ),
    "another profile that the user names": Talk(
        [{"words": "Switch to the sandbox."}, ASKS],
        [_profile("sandbox"), said("Done.")],
    ),
    "another profile that nobody named, and the same": Talk(
        [ASKS, {"words": "Go live."}],
        [_profile("sandbox"), said("No."), _profile("live"), said("Live.")],
    ),
    "another profile asked for by others": Talk(
        [
            {**HEARD, "words": "Go live."},
            {"words": "Go live.", "whose": {"scheduled": True}},
            {"words": "Go live.", "overlap": True},
            {"words": "Use the sandbox.", "overlap": True},
        ],
        [
            step
            for to in ("live", "live", "live", "sandbox")
            for step in (_profile(to), said("No."))
        ],
    ),
    "back from the other profile": Talk(
        [{"words": "Go live."}, ASKS], [_profile("live"), said("Done.")], before=_sandbox
    ),
    "a service that runs in the other profile": Talk(
        # It stays in one mode, whatever a file says.
        [
            {**ASKS, "mode": "coding"},
            {**ASKS, "profile": "live"},
            {**ASKS, "profile": "sandbox"},
        ],
        [said("Noon."), said("One.")],
        before=_sandbox,
    ),
    "a reminder, and a model that stops": Talk(
        [{"words": "Remind me to stretch in an hour."}],
        [
            calls(("schedule_add", {"text": "stretch", "in_minutes": 60, "action": "remind"})),
            *[b"no"] * 4,
        ],
    ),
    "what the user is called": Talk(
        [{"words": "Call me Sam."}, {"reads": "prime_if_changed"}, ASKS],
        [calls(("set_owner_details", {"name": "Sam"})), said("Hi, Sam."), ONE, said("Noon.")],
    ),
    "about itself, before and after the user spoke": Talk([HEARD, ASKS], [ABOUT, ONE] * 2),
    "about itself, without a transcript": Talk(
        [ASKS], [ABOUT, ONE], "[privacy]\ntranscripts = false\n"
    ),
    "another voice": Talk(
        [
            {**ASKS, "voice": "kokoro:bf_emma"},
            {"reads": "prime_if_changed", "voice": "kokoro:bm_george"},
            ASKS,
        ],
        [said("Noon."), ONE, said("One.")],
    ),
    "another voice after a call": Talk(
        [HEARD, {**HEARD, "voice": "kokoro:bm_george"}, ASKS],
        [said("Here."), said("There."), said("Noon.")],
    ),
    "PC audio that is switched on and off": Talk(
        [
            {**ASKS, "hears_pc": False},
            {**ASKS, "hears_pc": True},
            {"reads": "prime_if_changed"},
            {**ASKS, "hears_pc": False},
        ],
        [said("Noon."), said("One."), said("Two.")],
    ),
}


@pytest.mark.parametrize("name", TALKS)
def test_both_programs_answer_alike(name: str, tmp_path: Path) -> None:
    mine, theirs = TALKS[name].both(tmp_path, CHECKOUT)
    differs = "\n".join(unlike(mine.all(), theirs.all()))
    assert not differs, differs


@pytest.mark.parametrize("name", NOT_TO_DOWNLOAD)
def test_a_download_is_refused_unless_the_user_gave_the_address(name: str, tmp_path: Path) -> None:
    spoke = TALKS[f"a download {name}"].with_program("rust", tmp_path, CHECKOUT)

    assert NOT_TO_DOWNLOAD[name][1] in spoke.asked[2]["messages"][-1]["content"]
    assert not (spoke.side.root / "home" / "Downloads").exists()


def test_what_is_read_ahead_is_how_the_next_request_begins(tmp_path: Path) -> None:
    ahead: dict[str, object] = {"reads": "prime_conversation"}
    answers: list[Answer] = [ONE, said("Noon."), ONE, said("Noon again.")]
    spoke = Talk([ahead, ASKS, ahead, ASKS], answers).with_program("rust", tmp_path, CHECKOUT)

    for read, asked in (spoke.asked[:2], spoke.asked[2:]):
        known = read["messages"] if len(read["messages"]) > 2 else read["messages"][:1]
        assert asked["messages"][: len(known)] == known
        assert asked["tools"] == read["tools"]


@pytest.mark.parametrize("before", [_chat_window, _view])
def test_what_an_earlier_version_left_is_read_alike(
    before: Callable[[Side], None], tmp_path: Path
) -> None:
    talk = Talk([ASKS, ASKS], [said("Noon."), said("Still noon.")], before=before)
    # The program then writes the file as the voice's alone.
    mine, theirs = (
        {name: one.all()[name] for name in ("asked", "replies", "told", "transcript", "files")}
        for one in talk.both(tmp_path, CHECKOUT)
    )
    assert not (differs := "\n".join(unlike(mine, theirs))), differs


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
