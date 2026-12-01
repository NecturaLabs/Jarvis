"""`partial_reply` reads the words of a `no_action` call while the model is still writing them.

The arguments arrive a few characters at a time and are read again at each step, so what the
reader says about a half-written string must be a start of what the whole one says, whatever the
words hold and wherever the cut falls: in an escape, between the halves of a UTF-16 pair, after
the closing quote.
"""

import json

from hypothesis import given, settings
from hypothesis import strategies as st

from jarvis.agent import partial_reply

# Letters, controls that JSON escapes, quotes and backslashes, an emoji (a surrogate pair when
# escaped): the characters a cut or an escape can go wrong on.
WORDS = st.text(
    alphabet=st.one_of(
        st.characters(codec="utf-8", exclude_categories=("Cs",)),
        st.sampled_from(['"', "\\", "\n", "\t", "/", "\U0001f600", "é"]),
    ),
    max_size=60,
)
# How json.dumps lays the call out: (indent, separators); the compact one is the usual one.
LAYOUTS = st.sampled_from([(None, None), (None, (",", ":")), (2, None)])


@settings(max_examples=500, derandomize=True, database=None, deadline=None)
@given(words=WORDS, ascii_only=st.booleans(), layout=LAYOUTS)
def test_every_start_of_the_arguments_reads_as_a_start_of_the_words(
    words: str, layout: tuple[int | None, tuple[str, str] | None], *, ascii_only: bool
) -> None:
    indent, separators = layout
    arguments = json.dumps(
        {"reply": words}, ensure_ascii=ascii_only, indent=indent, separators=separators
    )

    reads = [partial_reply(arguments[:end]) for end in range(len(arguments) + 1)]

    assert reads[-1] == words
    seen = ""
    for end, read in enumerate(reads):
        assert read is not None, arguments[:end]  # a start of a reply can still become one
        assert words.startswith(read), (arguments[:end], read)
        assert len(read) >= len(seen), (arguments[:end], read)
        read.encode("utf-8")  # half a UTF-16 pair would not encode
        seen = read


@settings(max_examples=500, derandomize=True, database=None, deadline=None)
@given(arguments=st.text(max_size=80))
def test_any_text_is_read_without_an_error(arguments: str) -> None:
    result = partial_reply(arguments)

    assert result is None or isinstance(result, str)


@settings(max_examples=500, derandomize=True, database=None, deadline=None)
@given(rest=st.text(alphabet=st.characters(codec="ascii"), max_size=60))
def test_text_after_the_opening_of_a_reply_is_read_without_an_error(rest: str) -> None:
    result = partial_reply('{"reply":"' + rest)

    assert result is None or isinstance(result, str)
