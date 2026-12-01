"""Session transcripts: records in Claude Code's shape, written as they happen, read back."""

import itertools
import json
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jarvis.operations import request_scope, validate_args
from jarvis.policy import Origin
from jarvis.transcript import (
    CUT,
    MAX_BLOCK_CHARS,
    SESSION_ID,
    Picture,
    Transcript,
    TranscriptSearch,
    new_session_id,
    search,
    sessions,
)

NOW = datetime(2026, 12, 1, 14, 6, 23, 650000, tzinfo=UTC)
SESSION = "20261201-140446-b4766b"


def _lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _transcript(folder: Path, channel: str = "chat") -> Transcript:
    return Transcript(folder, channel, clock=lambda: NOW)


def test_a_new_session_id_sorts_by_when_it_started() -> None:
    made = new_session_id(NOW)

    assert SESSION_ID.fullmatch(made)
    assert made.startswith("20261201-140623-")


def test_a_request_its_steps_its_results_and_its_reply_are_kept_whole_in_order(
    tmp_path: Path,
) -> None:
    kept = _transcript(tmp_path)
    page = "word " * 20_000  # longer than any audit line
    message = {
        "role": "assistant",
        "content": "",
        "reasoning_content": "The owner wants the song.",
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "web_search", "arguments": '{"query": "x"}'},
            }
        ],
        "finish_reason": "tool_calls",
        "usage": {"prompt_tokens": 11207, "completion_tokens": 41},
        "timings": {"cache_n": 11093},
    }

    kept.user(SESSION, "find this song", origin="owner_speech")
    kept.assistant(SESSION, message, step=0, seconds=0.76, mode="normal")
    kept.tool_result(SESSION, "c1", "web_search", page, ok=True, origin="web")
    kept.reply(SESSION, "It's Love Is A Weapon.", seconds=6.15)

    lines = _lines(tmp_path / f"{SESSION}.jsonl")
    assert [line["type"] for line in lines] == ["user", "assistant", "user", "system"]
    assert lines[0]["parentUuid"] is None
    assert all(b["parentUuid"] == a["uuid"] for a, b in itertools.pairwise(lines))
    assert {line["sessionId"] for line in lines} == {SESSION}
    assert lines[0]["timestamp"] == "2026-12-01T14:06:23.650Z"
    assistant = lines[1]["message"]
    assert isinstance(assistant, dict)
    assert assistant["content"] == [
        {"type": "thinking", "thinking": "The owner wants the song."},
        {"type": "tool_use", "id": "c1", "name": "web_search", "input": {"query": "x"}},
    ]
    assert assistant["usage"] == {
        "input_tokens": 11207,
        "output_tokens": 41,
        "cache_read_input_tokens": 11093,
    }
    result = lines[2]["message"]
    assert isinstance(result, dict)
    assert result["content"][0]["content"] == page
    assert lines[3]["content"] == "It's Love Is A Weapon."


def test_voice_and_chat_write_one_session_file_as_one_chain(tmp_path: Path) -> None:
    voice, chat = _transcript(tmp_path, "voice"), _transcript(tmp_path, "chat")

    voice.user(SESSION, "pause", origin="owner_speech")
    chat.user(SESSION, "play it again", origin="owner_speech")

    first, second = _lines(tmp_path / f"{SESSION}.jsonl")
    assert (first["channel"], second["channel"]) == ("voice", "chat")
    assert second["parentUuid"] == first["uuid"]


def test_the_files_are_the_owners_only(tmp_path: Path) -> None:
    folder = tmp_path / "transcripts"
    kept = _transcript(folder)

    kept.user(SESSION, "hi", origin="owner_speech", pictures=[Picture("a.png", "image/png", b"x")])

    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE((folder / f"{SESSION}.jsonl").stat().st_mode) == 0o600
    (picture,) = (folder / "pictures").iterdir()
    assert stat.S_IMODE(picture.stat().st_mode) == 0o600


def test_a_picture_is_kept_once_and_named_by_the_record(tmp_path: Path) -> None:
    kept = _transcript(tmp_path)
    picture = Picture("shot.png", "image/png", b"\x89PNG same bytes")

    kept.user(SESSION, "look", origin="owner_speech", pictures=[picture])
    kept.user(SESSION, "again", origin="owner_speech", pictures=[picture])

    first: Any = _lines(tmp_path / f"{SESSION}.jsonl")[0]["message"]
    block: dict[str, Any] = first["content"][1]
    assert block["type"] == "image"
    assert block["name"] == "shot.png"
    assert (tmp_path / block["source"]["path"]).read_bytes() == picture.data
    assert len(list((tmp_path / "pictures").iterdir())) == 1


def test_a_block_too_long_is_cut_and_says_so(tmp_path: Path) -> None:
    kept = _transcript(tmp_path)

    kept.reply(SESSION, "x" * (MAX_BLOCK_CHARS + 5), seconds=1)

    content = _lines(tmp_path / f"{SESSION}.jsonl")[0]["content"]
    assert isinstance(content, str)
    assert content.endswith(CUT)


def test_nothing_is_written_without_a_session_or_through_a_link(tmp_path: Path) -> None:
    kept = _transcript(tmp_path)
    target = tmp_path / "elsewhere"
    target.write_text("")
    Path(tmp_path / f"{SESSION}.jsonl").symlink_to(target)

    kept.user("", "hi", origin="owner_speech")
    kept.user("../escape", "hi", origin="owner_speech")
    kept.user(SESSION, "hi", origin="owner_speech")  # refused by O_NOFOLLOW, logged

    assert not target.read_text()
    assert {p.name for p in tmp_path.iterdir()} == {"elsewhere", f"{SESSION}.jsonl"}


def test_search_finds_requests_replies_and_results_newest_first(tmp_path: Path) -> None:
    older, newer = "20261130-090000-aaaaaa", "20261201-090000-bbbbbb"
    kept = _transcript(tmp_path)
    kept.user(older, "what was the kettle descaling tip", origin="owner_speech")
    kept.reply(older, "Use citric acid every month.", seconds=1)
    kept.tool_result(newer, "c1", "web_read", "Citric acid dissolves scale.", ok=True, origin="web")
    kept.user(newer, "unrelated", origin="owner_speech")

    hits = search(tmp_path, "CITRIC acid")

    assert [(h.session, h.kind) for h in hits] == [(newer, "web_read result"), (older, "reply")]
    assert hits[1].text == "Use citric acid every month."
    assert search(tmp_path, "citric", skip=newer)[0].session == older
    assert search(tmp_path, "   ") == []
    assert [p.stem for p in sessions(tmp_path)] == [newer, older]


def test_search_skips_a_damaged_line(tmp_path: Path) -> None:
    (tmp_path / f"{SESSION}.jsonl").write_text(
        'not json\n{"type": "system", "subtype": "reply", "content": "kettle"}\n'
    )

    assert [h.text for h in search(tmp_path, "kettle")] == ["kettle"]


def test_without_a_folder_records_are_kept_for_tests() -> None:
    kept = Transcript(None, "voice", clock=lambda: NOW)

    kept.user(SESSION, "hi", origin="owner_speech")
    kept.cleared(SESSION)

    assert [r.get("subtype") for r in kept.records] == [None, "cleared"]
    assert kept.records[1]["parentUuid"] == kept.records[0]["uuid"]


def test_the_search_tool_leaves_out_the_session_in_progress_and_marks_its_text_as_a_transcripts(
    tmp_path: Path,
) -> None:
    kept = _transcript(tmp_path)
    kept.reply("20261130-090000-aaaaaa", "The trail is called Ridge Loop.", seconds=1)
    kept.user(SESSION, "what was that trail called", origin="owner_speech")
    finder = TranscriptSearch(tmp_path)
    finder.attach(lambda: SESSION)
    op = finder.operation()

    with request_scope(foreign=False, words="what was that trail called"):
        result = op.run(validate_args(op, {"query": "trail"}))
        missing = op.run(validate_args(op, {"query": "kettle"}))

    assert result.origin is Origin.TRANSCRIPT
    assert "Ridge Loop" in result.text
    assert "what was that trail called" not in result.text
    assert "No earlier session" in missing.text


def test_the_index_names_earlier_sessions_by_their_first_request_as_data(tmp_path: Path) -> None:
    kept = _transcript(tmp_path)
    trip = "plan a <b>trip</b> to the coast"
    kept.user("20261130-090000-aaaaaa", trip, origin="owner_speech", words=trip)
    kept.user("20261130-090000-aaaaaa", "and the hotel", origin="owner_speech", words="the hotel")
    kept.user("20261201-090000-bbbbbb", "heard on a call", origin="pc_audio")
    kept.user("20261201-090000-cccccc", "made before words were kept", origin="owner_speech")
    kept.user(SESSION, "what is happening now", origin="owner_speech", words="happening now")
    finder = TranscriptSearch(tmp_path)

    index = finder.index(SESSION)

    assert index.text.count("- ") == 1
    assert "Dec 1: plan a &lt;b&gt;trip&lt;/b&gt; to the coast" in index.text
    assert '<data origin="transcript">' in index.text
    assert "now" not in index.text
    assert index.sessions == {"20261130-090000-aaaaaa"}
    assert not TranscriptSearch(tmp_path / "none").index("").text
