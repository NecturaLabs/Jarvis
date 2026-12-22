"""Read-only presentation of workspace artifacts and their sign-in gate."""

import json
import time
from pathlib import Path

import pytest

from jarvis_host.webchat.artifact_store import ViewerIdentity
from jarvis_host.webchat.artifact_view import render_markdown_html, render_signin_gate

CASES = Path(__file__).parent.parent / "contracts/cases/artifact_page.json"


def test_a_text_becomes_the_page_that_the_rust_program_makes() -> None:
    for words, page in json.loads(CASES.read_text(encoding="utf-8")):
        assert render_markdown_html(words) == page, words


def test_shared_markdown_keeps_tables_and_ordered_lists() -> None:
    result = render_markdown_html(
        "| Name | Value |\n| --- | ---: |\n| A\\|B | **2** |\n\n"
        "3. First\n4. Second\n\n"
        "```text\n" + "<long line>" * 40 + "\n```\n"
    )
    assert "<table>" in result
    assert '<th scope="col">Name</th>' in result
    assert "<td>A|B</td>" in result
    assert '<td class="text-end"><strong>2</strong></td>' in result
    assert '<ol start="3">' in result
    assert "<li>First</li>" in result
    assert "<li>Second</li>" in result
    assert f"<pre><code>{'&lt;long line&gt;' * 40}</code></pre>" in result


def test_shared_table_cells_li_and_code_escape_html() -> None:
    result = render_markdown_html("Item | Marker\n--- | ---\nA | <b>Item</b>\n\n1. <b>Step</b>")
    assert "<td>&lt;b&gt;Item&lt;/b&gt;</td>" in result
    assert "<li>&lt;b&gt;Step&lt;/b&gt;</li>" in result
    assert "<b>" not in result


@pytest.mark.parametrize(
    "viewer",
    [None, ViewerIdentity("google", email="long" * 20 + "@example.com")],
    ids=["signed-out", "signed-in"],
)
def test_shared_gate_has_an_action_group_and_valid_nesting(viewer: ViewerIdentity | None) -> None:
    page = render_signin_gate("sample", google=True, discord=True, viewer=viewer).decode()
    group_start = '<div class="artifact-gate-actions">'
    assert group_start in page
    group = page.split(group_start, 1)[1].split("</div>", 1)[0]
    assert 'href="/artifact-auth/google/start?artifact=sample"' in group
    assert 'href="/artifact-auth/discord/start?artifact=sample"' in group
    if viewer:
        assert 'action="/artifact-auth/logout?artifact=sample"' in group
        assert 'class="artifact-gate-switch"' in group
        # Under the site's "no-referrer" a browser sends this form with "Origin: null": refused.
        assert '<meta name="referrer" content="same-origin">' in page.split("</head>")[0]


def test_a_shared_table_is_no_larger_than_its_text_allows() -> None:
    """Whoever has the link asks for the page, so a row without cells must not cost one a column."""
    text = "|a" * 1024 + "|\n" + "|-" * 1024 + "|\n" + "|\n" * 2048

    result = render_markdown_html(text)

    assert len(result) < 40 * len(text)
    assert result.count('<th scope="col">a</th>') == 1024


def test_a_short_row_of_a_shared_table_keeps_its_cells() -> None:
    result = render_markdown_html("| A | B |\n|---|--:|\n| 1 |\n| 1 | 2 | 3 |\n")

    assert "<tr><td>1</td></tr>" in result
    assert '<tr><td>1</td><td class="text-end">2</td></tr>' in result


@pytest.mark.parametrize(
    "part", ["[", "[a", "[a](https://b", "[a](https://b.example)", "`", "**a", "*a"]
)
def test_no_run_of_marks_in_a_shared_document_keeps_the_server_busy(part: str) -> None:
    """A search that began anew at each mark and ran to the text's end took minutes."""
    text = part * (256 * 1024 // len(part))
    began = time.process_time()

    render_markdown_html(text)

    assert time.process_time() - began < 5


def test_a_link_begins_at_the_bracket_next_to_its_words() -> None:
    result = render_markdown_html("[see [here](https://a.example/b)")

    assert '<p>[see <a href="https://a.example/b" rel="noopener noreferrer">here</a></p>' in result
