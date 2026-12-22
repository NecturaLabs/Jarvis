"""Read-only presentation of workspace artifacts and their sign-in gate."""

import json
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
