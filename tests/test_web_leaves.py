"""Addresses no call named are asked about before anything is sent there (`Found.leaves`)."""

import io
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest
from PIL import Image

from jarvis.config import Config
from jarvis.operations import (
    OperationError,
    OperationRefusedError,
    request_scope,
    validate_args,
)
from jarvis.pictures import PictureCache
from jarvis.web import guard
from jarvis.web.page import Page, PageReader
from jarvis_host.web.arctic import ArcticShift
from jarvis_host.web.browser import Shot
from jarvis_host.web.browserops import BrowserOps
from jarvis_host.web.found import Found, NotSentError
from jarvis_host.web.openmeteo import OpenMeteo
from jarvis_host.web.ops import Clients, WebOps
from jarvis_host.web.searxng import Searxng
from jarvis_host.webchat import download

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from jarvis.operations import Result
    from jarvis_host.web.browser import Browser

WHY = "Not looked up."
START = "https://tides.example/birds"
AWAY = "https://away.example/?q=herons"
TEXT = "Herons live near water. " * 60


def _picture() -> bytes:
    made = io.BytesIO()
    Image.new("RGB", (300, 300), "red").save(made, "PNG")
    return made.getvalue()


@dataclass
class Net:
    """A web of its own: what was asked for, and what `leaves` was asked and said."""

    refused: str = AWAY
    sent: list[str] = field(default_factory=list)
    asked: list[str] = field(default_factory=list)
    onward: dict[str, str] = field(default_factory=dict)  # where an address sends on to
    page: str = f"<html><title>Birds</title><body><article><p>{TEXT}</p></article></body></html>"
    found: Found = field(default_factory=Found)

    def __post_init__(self) -> None:
        """Ask here before an address is reached that no call named."""
        self.found.leaves = self.leaves

    def leaves(self, addresses: Sequence[str]) -> list[str]:
        """Refuse one address."""
        self.asked += addresses
        return [WHY if address == self.refused else "" for address in addresses]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Answer with a page, a picture, a list of pictures or a redirect."""
        url = str(request.url)
        self.sent.append(url)
        if url in self.onward:
            return httpx.Response(302, headers={"location": self.onward[url]})
        if request.url.host == "127.0.0.1":
            hit = {"title": "Heron", "img_src": "https://found.example/h.png", "url": START}
            return httpx.Response(200, json={"results": [hit]})
        kind, data = ("image/png", _picture()) if url.endswith(".png") else ("text/html", None)
        body = httpx.ByteStream(data or self.page.encode())
        return httpx.Response(200, headers={"content-type": kind}, stream=body)

    def ops(self, folder: Path) -> WebOps:
        """The web tools over this web."""
        client = httpx.Client(transport=httpx.MockTransport(self))
        clients = Clients(
            Searxng("http://127.0.0.1:8888", client),
            OpenMeteo(client),
            ArcticShift(client, gap=0.0),
            PageReader(client),
        )
        shown = PictureCache(folder / "pictures")
        return WebOps(Config(), clients, shown=shown, found=self.found)


def _run(ops: WebOps, name: str, **args: object) -> Result:
    op = next(op for op in ops.operations() if op.name == name)
    with request_scope(foreign=False, words="Show me herons."):
        return op.run(validate_args(op, args))


def test_a_page_that_sends_on_to_another_site_is_asked_about_first(tmp_path: Path) -> None:
    here = f"{START}/more"
    net = Net(onward={START: here, here: AWAY})
    with pytest.raises(OperationRefusedError, match=WHY) as told:
        _run(net.ops(tmp_path), "web_read", url=START)
    assert told.value.category == "blocked"
    assert net.sent == [START, here]  # the same site was asked about with the call
    assert net.asked == [AWAY]


def test_a_site_that_is_allowed_is_asked_about_once_a_read(tmp_path: Path) -> None:
    other = "https://other.example/"
    net = Net(onward={START: other, other: f"{other}a"})
    assert "Herons" in _run(net.ops(tmp_path), "web_read", url=START).text
    assert net.sent == [START, other, f"{other}a"]
    assert net.asked == [other]


@pytest.mark.parametrize("tool", ["show_image", "see_pictures"])
def test_a_picture_only_a_page_named_is_asked_about_first(tmp_path: Path, tool: str) -> None:
    away = "https://away.example/herons.png"
    net = Net(refused=away)
    net.page = net.page.replace("</article>", f'<img src="{away}" width=600 height=400></article>')
    ops = net.ops(tmp_path)
    _run(ops, "web_read", url=START)
    (image,) = net.found.images
    args = {"image_id": image} if tool == "show_image" else {"image_ids": [image]}
    with pytest.raises(OperationRefusedError, match=WHY):
        _run(ops, tool, **args)
    if tool == "see_pictures":
        with pytest.raises(OperationRefusedError, match=WHY):
            _run(ops, tool, url=START)
    assert net.sent == [START]
    assert set(net.asked) == {away}
    net.refused = ""
    assert _run(ops, tool, **args).ok
    assert net.sent == [START, away]


@pytest.mark.parametrize("tool", ["show_image", "see_pictures"])
def test_a_picture_a_search_listed_is_free_but_not_where_it_sends_on(
    tmp_path: Path, tool: str
) -> None:
    net = Net()
    ops = net.ops(tmp_path)
    _run(ops, "image_search", query="herons")
    (image,) = net.found.images
    args = {"image_id": image} if tool == "show_image" else {"image_ids": [image]}
    assert _run(ops, tool, **args).ok
    assert not net.asked
    net.onward["https://found.example/h.png"] = AWAY
    net.sent.clear()
    with pytest.raises(OperationError, match=WHY):
        _run(ops, tool, **args)
    assert net.sent == ["https://found.example/h.png"]
    assert net.asked == [AWAY]


def test_a_download_that_sends_on_is_asked_about_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    net = Net(onward={START: AWAY})
    client = httpx.Client(transport=httpx.MockTransport(net))
    monkeypatch.setattr(guard, "public_client", lambda: client)
    op = download.operation(tmp_path, net.found)
    with (
        request_scope(foreign=False, words=f"Keep {START} for me."),
        pytest.raises(OperationRefusedError, match=WHY),
    ):
        op.run(validate_args(op, {"url": START, "path": "birds.html"}))
    assert not list(tmp_path.iterdir())
    assert (net.sent, net.asked) == ([START], [AWAY])


class Tab:
    """A browser whose pages lead away."""

    def __init__(self, ends: str = "") -> None:
        """Every address ends at `ends`, or at itself."""
        self.opened: list[str] = []
        self.ends, self.closed, self.leads = ends, 0, AWAY
        self.preview_build = None
        self.shot = (START, START)
        self.view = self._view(START)

    @staticmethod
    def _view(url: str) -> SimpleNamespace:
        host = httpx.URL(url).host
        return SimpleNamespace(
            url=url, host=host, title="Birds", text=TEXT, elements=(), withheld=False
        )

    def link(self, _ref: str) -> str:
        """Every link leads to one address."""
        return self.leads

    def open(self, address: str) -> SimpleNamespace:
        """Go there."""
        self.opened.append(address)
        self.view = self._view(self.ends or address)
        return self.view

    def screenshot(self, _part: int) -> Shot:
        """Take a picture, with the page at `shot` before and after it."""
        return Shot(_picture(), "Birds", self.shot)

    def close(self) -> None:
        """Close it."""
        self.closed += 1


def _browser(tab: Tab, net: Net, shown: PictureCache | None = None) -> BrowserOps:
    return BrowserOps(
        cast("Browser", tab),
        lambda url: url,
        page_chars=4000,
        shown=shown,
        why_not=net.found.why_not,
    )


@pytest.mark.parametrize(
    ("args", "opened"), [({"link": "e1"}, []), ({"url": f"{START}/a"}, [f"{START}/a"])]
)
def test_the_browser_shows_nothing_of_a_site_that_may_not_be_reached(
    args: dict[str, Any], opened: list[str]
) -> None:
    net, tab = Net(), Tab(ends=AWAY)
    browser = _browser(tab, net)
    with pytest.raises(OperationRefusedError, match=WHY):
        browser.open(args)
    assert tab.opened == opened
    assert net.asked == [AWAY]
    assert tab.closed


OTHER = "https://other.example/more"
# Names a browser opens and httpx cannot decode: a snowman, and an i with a heart.
SNOWMAN, HEART = "https://xn--n3h.example/", "https://xn--i-7iq.example/"


@pytest.mark.parametrize("shot", [(START, AWAY), (AWAY, START), (AWAY, AWAY)])
def test_a_picture_shows_nothing_of_a_site_the_page_moved_on_to(
    tmp_path: Path, shot: tuple[str, str]
) -> None:
    net, tab = Net(), Tab()
    browser = _browser(tab, net, shown=PictureCache(tmp_path))
    browser.open({"url": START})
    assert not net.asked
    tab.shot = shot
    with pytest.raises(OperationRefusedError, match=WHY):
        browser.screenshot({})
    assert net.asked == [AWAY]
    assert tab.closed
    assert not list(tmp_path.iterdir())


def test_a_picture_carries_the_address_the_page_has_now(tmp_path: Path) -> None:
    net, tab = Net(), Tab()
    browser = _browser(tab, net, shown=PictureCache(tmp_path))
    browser.open({"url": START})
    tab.shot = (START, OTHER)
    for _ in range(2):  # and its site is asked about once
        shown = browser.screenshot({})
        assert shown.caption == "Birds · other.example"
        assert "other.example" in shown.text
    assert net.asked == [OTHER]
    browser.reset()  # a forgotten conversation keeps no yes
    browser.screenshot({})
    assert net.asked == [OTHER, START, OTHER]


def test_a_yes_for_a_name_nobody_can_decode_is_no_yes_for_another(tmp_path: Path) -> None:
    net, tab = Net(refused=HEART), Tab()
    browser = _browser(tab, net, shown=PictureCache(tmp_path))
    browser.open({"url": START})
    tab.shot = (SNOWMAN, SNOWMAN)
    for _ in range(2):
        assert browser.screenshot({}).caption == "Birds · xn--n3h.example"
    assert net.asked == [SNOWMAN]
    tab.shot = (SNOWMAN, HEART)
    with pytest.raises(OperationRefusedError, match=WHY):
        browser.screenshot({})
    assert net.asked == [SNOWMAN, HEART]
    assert tab.closed


def test_a_redirect_between_two_such_names_is_asked_about() -> None:
    net = Net(refused=HEART)
    refuse = net.found.followed(SNOWMAN, lambda _url: False)
    assert not refuse(f"{SNOWMAN}more")
    assert not net.asked
    with pytest.raises(NotSentError, match=WHY):
        refuse(HEART)
    assert net.asked == [HEART]


@pytest.mark.parametrize("nowhere", ["blob:https://away.example/1", "about:blank", ""])
def test_an_address_without_a_site_is_never_known(tmp_path: Path, nowhere: str) -> None:
    net, tab = Net(), Tab()
    browser = _browser(tab, net, shown=PictureCache(tmp_path))
    browser.open({"url": START})
    tab.shot = (nowhere, START)
    for _ in range(2):
        browser.screenshot({})
    assert net.asked == [nowhere] * 2
    refuse = net.found.followed(nowhere, lambda _url: False)
    refuse(nowhere)
    assert net.asked == [nowhere] * 3


def test_what_is_read_on_is_asked_about_when_it_is_another_sites() -> None:
    net, tab = Net(), Tab()
    browser = _browser(tab, net)
    browser.open({"url": START})
    assert browser.open({"part": 2}).ok
    tab.view = Tab(AWAY).open(AWAY)
    with pytest.raises(OperationRefusedError, match=WHY):
        browser.open({"part": 2})
    assert net.asked == [AWAY]


def test_each_link_is_asked_about_also_within_an_allowed_site() -> None:
    net, tab = Net(), Tab()
    browser = _browser(tab, net)
    browser.open({"url": START})
    for page in ("nests", "eggs"):
        tab.leads = f"{START}/{page}"
        assert browser.open({"link": "e1"}).ok
    assert net.asked == [f"{START}/nests", f"{START}/eggs"]


def test_a_site_with_and_without_its_www_is_one(tmp_path: Path) -> None:
    net = Net(onward={START: "https://www.tides.example/birds"})
    assert _run(net.ops(tmp_path), "web_read", url=START).ok
    browser = _browser(Tab(ends="https://www.tides.example/"), net)
    assert browser.open({"url": START}).ok
    assert not net.asked


def test_a_link_within_a_preview_is_no_new_address() -> None:
    build = "http://preview.example"
    net, tab = Net(), Tab()
    tab.leads = f"{build}/next.html"
    browser = BrowserOps(
        cast("Browser", Tab()),
        lambda url: url,
        page_chars=4000,
        preview=lambda _path: (cast("Browser", tab), f"{build}/"),
        why_not=net.found.why_not,
    )
    browser.preview({"path": "site"})
    assert browser.open({"link": "e1"}).ok
    assert tab.opened == [f"{build}/", f"{build}/next.html"]
    assert not net.asked


def test_a_page_the_browser_reads_for_web_read_is_asked_about_too(tmp_path: Path) -> None:
    net = Net(page="<html><body><script>1</script></body></html>")
    ops = net.ops(tmp_path)
    read: list[str] = []

    def browse(url: str) -> Page:
        read.append(url)
        return Page(AWAY, "Birds", TEXT)

    ops.browse = browse
    with pytest.raises(OperationRefusedError, match=WHY):
        _run(ops, "web_read", url=START)
    assert (read, net.asked) == ([START], [AWAY])
    net.onward[f"{START}/a"] = AWAY
    with pytest.raises(OperationRefusedError, match=WHY):
        _run(ops, "web_read", url=f"{START}/a")
    assert read == [START]  # the browser is no second way there
