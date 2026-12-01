"""Atheris harness for `jarvis.pc.serious`: the check that decides which shell commands always ask.

Usage: uv run python fuzz/fuzz_serious.py [-max_total_time=SECONDS] [libFuzzer options]

Two things must hold for any text: judging it never raises, and a serious command on a line of its
own after it is still caught, whatever the text opened (a quote, a block, a comment, a wrapper).
A failure is printed with the input that caused it.
"""

import sys

import atheris

with atheris.instrument_imports(include=["jarvis"]):
    from jarvis.pc.serious import serious_command

SERIOUS = ("sudo reboot", "rm -rf ~", "git push", "systemctl poweroff", "kill -9 1")
MAX_TEXT = 300


def test_one_input(data: bytes) -> None:
    """Judge the fuzzer's text and the same text with a serious command after it.

    Raises:
        AssertionError: the serious command after the text was not caught.
    """
    provider = atheris.FuzzedDataProvider(data)
    text = provider.ConsumeUnicodeNoSurrogates(provider.ConsumeIntInRange(0, MAX_TEXT))
    serious_command(text)
    command = SERIOUS[provider.ConsumeIntInRange(0, len(SERIOUS) - 1)]
    # A blank line first, so a trailing backslash cannot join the command to the text.
    if not serious_command(f"{text}\n\n{command}"):
        msg = f"not caught after {text!r}: {command}"
        raise AssertionError(msg)


def main() -> None:
    """Run the fuzzer with the command line's libFuzzer options."""
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
