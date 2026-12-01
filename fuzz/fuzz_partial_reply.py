"""Atheris harness for `jarvis.agent.partial_reply`: the half-written reply the voice speaks from.

Usage: uv run python fuzz/fuzz_partial_reply.py [-max_total_time=SECONDS] [libFuzzer options]

Reading any text never raises, and every start of a whole `{"reply": …}` call reads as a start of
its words, never shorter than the start before it, with the whole call reading as all of them.
A failure is printed with the input that caused it.
"""

import json
import sys

import atheris

with atheris.instrument_imports(include=["jarvis"]):
    from jarvis.agent import partial_reply

MAX_TEXT = 120


def test_one_input(data: bytes) -> None:
    """Read the fuzzer's text as arguments, then the call it makes of the text as the words.

    Raises:
        AssertionError: a start of the call read as something that is not a start of the words.
    """
    provider = atheris.FuzzedDataProvider(data)
    words = provider.ConsumeUnicodeNoSurrogates(provider.ConsumeIntInRange(0, MAX_TEXT))
    partial_reply(words)
    partial_reply('{"reply":"' + words)
    call = json.dumps({"reply": words}, ensure_ascii=provider.ConsumeBool())
    seen = ""
    for end in range(len(call) + 1):
        read = partial_reply(call[:end])
        if read is None or not words.startswith(read) or len(read) < len(seen):
            msg = f"{call[:end]!r} read as {read!r}, words {words!r}"
            raise AssertionError(msg)
        seen = read
    if seen != words:
        msg = f"{call!r} read as {seen!r}, words {words!r}"
        raise AssertionError(msg)


def main() -> None:
    """Run the fuzzer with the command line's libFuzzer options."""
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
