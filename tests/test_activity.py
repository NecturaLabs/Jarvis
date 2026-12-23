"""What Jarvis is doing now, as the voice says it."""

import pytest

from jarvis_host.activity import research_topic, spoken_working, working_label


@pytest.mark.parametrize(
    ("entry", "label"),
    [
        ({"event": "tool_call", "op": "web_search"}, "Searching the web"),
        ({"event": "tool_call", "op": "spotify_play"}, "Talking to Spotify"),
        ({"event": "tool_call", "op": "brand_new_op"}, "Running Brand new op"),
        ({"event": "tool_call", "op": "time_now"}, "Checking the time"),
        ({"event": "tool_call", "op": "think_harder"}, "Thinking harder"),
        ({"event": "model_call"}, "Thinking"),
        ({"event": "request", "text": "hi"}, None),
    ],
)
def test_the_working_line_follows_what_jarvis_does(
    entry: dict[str, object], label: str | None
) -> None:
    assert working_label(entry) == label


@pytest.mark.parametrize(
    ("label", "line"),
    [
        (None, "Still thinking."),
        ("Thinking", "Still thinking."),
        ("Thinking harder", "Still thinking."),
        ("Writing", "Still thinking."),
        ("Searching the web", "Searching the web."),
        ("Reading a page", "Researching it."),
        ("Reading a Reddit thread", "Researching it."),
        ("Talking to Spotify", "Talking to Spotify."),
        ("Running Brand new op", "Working on it."),
    ],
)
def test_the_working_line_is_said_as_a_short_line_of_speech(label: str | None, line: str) -> None:
    assert spoken_working(label) == line


@pytest.mark.parametrize(
    ("label", "line"),
    [
        ("Searching the web", "Searching the web for icy tower scoring."),
        ("Searching Reddit", "Searching Reddit for icy tower scoring."),
        ("Reading a page", "Researching icy tower scoring."),
        ("Reading a Reddit thread", "Researching icy tower scoring."),
        ("Thinking", "Still thinking."),
        ("Talking to Spotify", "Talking to Spotify."),
    ],
)
def test_a_research_line_says_what_is_being_researched(label: str, line: str) -> None:
    # The owner (2026-12-02): say what it is researching, not that it reads a page.
    assert spoken_working(label, "icy tower scoring") == line


def test_the_topic_said_is_the_start_of_the_search_in_a_few_words() -> None:
    entry: dict[str, object] = {
        "event": "tool_call",
        "op": "web_search",
        "args": {"query": "how do you score points in Icy Tower game play description jump floors"},
    }
    assert research_topic(entry) == "how do you score points in Icy Tower"
    assert not research_topic({"event": "tool_call", "op": "web_read", "args": {"result": 2}})
    assert not research_topic({"event": "tool_call", "op": "weather", "args": {"query": "x"}})


@pytest.mark.parametrize(
    ("event", "label"),
    [
        ("request_compacting", "Compacting the run's notes"),
        ("memory_summarizing", "Compacting the conversation"),
        ("request_compacted", "Thinking"),
        ("memory_summarized", "Thinking"),
    ],
)
def test_the_working_line_says_while_a_compaction_runs(event: str, label: str) -> None:
    assert working_label({"event": event}) == label
