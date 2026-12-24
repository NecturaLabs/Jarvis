"""`jarvis.cliout`: one look for command lines, colour only on a terminal, JSON for agents."""

import io
import json
import os

from jarvis import cliout


def test_json_is_one_line_with_its_words_as_written() -> None:
    out = io.StringIO()

    cliout.emit({"what": "Spotify\N{RIGHT SINGLE QUOTATION MARK}s login", "ok": True}, out)

    text = out.getvalue()
    assert text.count("\n") == 1
    assert json.loads(text) == {"what": "Spotify\N{RIGHT SINGLE QUOTATION MARK}s login", "ok": True}
    assert "\N{RIGHT SINGLE QUOTATION MARK}" in text  # not escaped, so a person can read it too


def test_captured_holds_what_a_child_program_writes_to_the_file_descriptors() -> None:
    out, err = io.StringIO(), io.StringIO()

    with cliout.captured(out, err):
        print("from python")
        os.write(1, b"from a child\n")
        os.write(2, b"a child's error\n")

    assert out.getvalue().splitlines() == ["from python", "from a child"]
    assert err.getvalue() == "a child's error\n"
