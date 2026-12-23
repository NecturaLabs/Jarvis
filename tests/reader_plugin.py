"""Runs the tests of pages and of the browser with the pages read in `jarvis-reader`'s sandbox.

`pytest -p reader_plugin tests/test_web.py`: every page a test reads, and every page whose hidden
parts a browser asks for, goes through `jarvis_host.reader.pages`, as in a look-up.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import pytest

from jarvis.web import page
from jarvis_host.reader.pages import Pages
from jarvis_host.web.browser import Browser

if TYPE_CHECKING:
    from collections.abc import Generator

    from jarvis.web.page import Body, Hidden, Page

USED: list[str] = []
# These change a limit or a library in the test's own process, where no page is read then.
ELSEWHERE = {
    "test_a_page_with_too_many_elements_is_read_from_its_start",
    "test_a_listing_page_is_read_when_no_one_main_text_stands_out",
    "test_a_page_with_too_many_elements_to_check_is_withheld_and_says_so",
    "test_a_block_over_the_cap_is_not_parsed",
    "test_the_work_on_a_block_stops_at_the_node_limit",
    "test_a_page_too_big_to_check_tells_the_model_why_nothing_is_shown",
}


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Skip the tests of `ELSEWHERE`."""
    for item in items:
        if item.name in ELSEWHERE:
            item.add_marker(pytest.mark.skip(reason="changes the test's own process"))


def _never() -> bool:
    return False


@pytest.fixture(autouse=True, scope="session")  # ruff: ignore[pytest-fixture-autouse] - that is what the plugin is for
def _apart() -> Generator[None]:
    pages = Pages()

    def turned(body: Body) -> Page:
        USED.append("page")
        return pages.page(body, _never)

    def hidden(html: str, name_chars: int) -> Hidden:
        USED.append("hidden")
        return pages.hidden(html, name_chars, _never)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(page, "page_of", turned)
        patched.setitem(cast("Any", Browser.__init__).__kwdefaults__, "hidden", hidden)
        yield
    pages.close()


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say how much went through the sandbox: none would prove nothing."""
    told = {what: USED.count(what) for what in ("page", "hidden")}
    terminalreporter.write_line(f"read in the reader's sandbox: {told}")
