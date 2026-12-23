"""The best passages of a long page for a search, through a whole read (#163)."""

import httpx
from looked_up import look_up, needs_program, ops_on, web_programs

from jarvis.config import Config, ResearchConfig
from jarvis.web.page import Page

__all__ = ["web_programs"]  # asks the program from here

pytestmark = needs_program

GAP = "[…]"  # stands where paragraphs were left out
ROOM = 1000
FILLER = [
    f"Paragraph {n} talks about the history of the company and its founders." for n in range(40)
]


def _page(*inserted: tuple[int, str]) -> str:
    paragraphs = list(FILLER)
    for at, text in inserted:
        paragraphs.insert(at, text)
    return "\n\n".join(paragraphs)


def _best(text: str, query: str) -> str:
    """Return what is told of a page with this text when `query` is looked for in it."""
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, text="x")))
    config = Config(research=ResearchConfig(page_chars=ROOM))
    page = Page("https://tides.example/", "", text)
    ops = ops_on(client, config, turn=lambda _: page)
    return look_up(ops, "web_read", url=page.url, find=query).text


def test_a_page_that_fits_is_left_whole() -> None:
    said = _best("Short page.\n\nAbout kettles.", "kettle descaling")

    assert "Short page.\n\nAbout kettles." in said
    assert GAP not in said


def test_the_paragraph_that_answers_is_kept_from_deep_in_the_page() -> None:
    answer = "To descale a kettle, boil equal parts vinegar and water, then rinse twice."

    cut = _best(_page((30, answer)), "how to descale kettle vinegar")

    assert answer in cut
    assert len(cut) <= ROOM + 200  # and the page's address before it
    assert FILLER[0] in cut  # the lead stays
    assert GAP in cut


def test_kept_paragraphs_stay_in_page_order() -> None:
    first = "Kettle limescale builds up in hard water areas."
    second = "Descale the kettle monthly with citric acid."

    cut = _best(_page((10, first), (35, second)), "kettle limescale descale")

    assert cut.index(first) < cut.index(second)


def test_a_search_sharing_no_word_with_the_page_leaves_it_to_the_usual_cut() -> None:
    cut = _best(_page(), "zebra migration")

    assert "\n\n".join(FILLER[:5]) in cut
    assert GAP not in cut


def test_one_long_paragraph_is_left_to_the_usual_cut() -> None:
    cut = _best("kettle " * 5000, "kettle")

    assert "kettle " * 50 in cut
    assert GAP not in cut
