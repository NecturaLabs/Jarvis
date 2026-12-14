"""The best passages of a long page for a search (`jarvis_host.web.passages`, #163)."""

from jarvis_host.web.passages import GAP, best

FILLER = [
    f"Paragraph {n} talks about the history of the company and its founders." for n in range(40)
]


def _page(*inserted: tuple[int, str]) -> str:
    paragraphs = list(FILLER)
    for at, text in inserted:
        paragraphs.insert(at, text)
    return "\n\n".join(paragraphs)


def test_a_page_that_fits_is_left_whole() -> None:
    text = "Short page.\n\nAbout kettles."

    assert best(text, "kettle descaling", 500) is text


def test_the_paragraph_that_answers_is_kept_from_deep_in_the_page() -> None:
    answer = "To descale a kettle, boil equal parts vinegar and water, then rinse twice."
    text = _page((30, answer))

    cut = best(text, "how to descale kettle vinegar", 400)

    assert answer in cut
    assert len(cut) <= 400
    assert cut.startswith(FILLER[0])  # the lead stays
    assert GAP in cut


def test_kept_paragraphs_stay_in_page_order() -> None:
    first = "Kettle limescale builds up in hard water areas."
    second = "Descale the kettle monthly with citric acid."
    text = _page((10, first), (35, second))

    cut = best(text, "kettle limescale descale", 400)

    assert cut.index(first) < cut.index(second)


def test_a_search_sharing_no_word_with_the_page_leaves_it_to_the_usual_cut() -> None:
    text = _page()

    assert best(text, "zebra migration", 300) is text
    assert best(text, "", 300) is text


def test_one_long_paragraph_is_left_to_the_usual_cut() -> None:
    text = "kettle " * 500

    assert best(text, "kettle", 100) is text
