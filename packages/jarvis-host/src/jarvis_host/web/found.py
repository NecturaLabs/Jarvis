"""What a conversation's web look-ups found, shared by every mode of a channel (`Found`).

Moved out of `jarvis_host.web.ops`, which imports it from here: the numbered results, what each
search
said of them, the pages read and being read ahead, and the sites and pages that failed.
"""

from __future__ import annotations

import threading
from collections import OrderedDict, deque
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Final

from jarvis import contract
from jarvis.operations import OperationError
from jarvis.policy import Origin
from jarvis.web.page import NoTextError, Page, PageError, canonical, site_of
from jarvis_host.web.outgoing import MAX_GIVEN, Given
from jarvis_host.web.searxng import ImageHit

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence

    from jarvis_host.web.browser import View

LIMITS: Final[dict[str, Any]] = contract.WEB["answers"]  # what is told and remembered of look-ups
SAID: Final[dict[str, str]] = contract.WEB["said"]["answers"]
REMEMBERED: Final[int] = LIMITS["remembered"]


def one_site(url: str) -> str:
    """Return the site of an address as one is asked about: `www.` and the bare name are one."""
    return site_of(url).removeprefix("www.")


def on_one_of(url: str, sites: Collection[str]) -> bool:
    """Whether `url` is on one of `sites`, as `one_site` names them. No site is never one."""
    return bool(site := one_site(url)) and site in sites


class NotSentError(PageError):
    """Nothing was sent to an address, because `Found.leaves` gave a reason not to."""


class ChallengeError(NoTextError):
    """The server provided a verification screen in place of the requested source."""


CHALLENGE: Final[str] = SAID["challenge"]


def _challenge(page: Page | View) -> bool:
    """Require both an interstitial title and its verification instructions."""
    title = " ".join(page.title.casefold().split()).rstrip(".…")
    text = " ".join(page.text.casefold().split())
    if title == "client challenge":
        return "couldn't load" in text and "disable any ad blockers" in text
    if title in {"just a moment", "security verification", "verify you are human"}:
        return (
            "verifying you are human" in text or "enable javascript and cookies to continue" in text
        )
    return (
        title == "attention required! | cloudflare"
        and "you have been blocked" in text
        and "cloudflare ray id" in text
    )


@dataclass(eq=False, slots=True)
class Numbered:
    """What searches listed, each under a number no other result of the conversation has.

    A search goes on from the number the last one stopped at, so a number names one result for as
    long as it is kept, whichever search listed it, and is never given twice, not even after the
    results were forgotten: a resumed conversation's remembered work still shows them. Only the
    newest `REMEMBERED` are kept. The caller holds `Found.lock`.
    """

    items: dict[int, str] = field(default_factory=dict[int, str])
    last: int = 0

    def add(self, items: Sequence[str]) -> int:
        """Keep `items` under the next numbers, and return the number the first one got."""
        first = self.last + 1
        self.items.update(enumerate(items, first))
        self.last += len(items)
        while len(self.items) > REMEMBERED:
            del self.items[next(iter(self.items))]
        return first

    def clear(self) -> None:
        """Forget every result but not the numbers: a resumed conversation still shows them."""
        self.items.clear()


@dataclass(frozen=True, slots=True)
class Listing:
    """One result of a search as it was listed: someone else's title and snippet.

    `search` is the number its search's first result got, so results of one search share it.
    """

    search: int
    number: int
    url: str
    title: str
    snippet: str
    query: str = ""  # what the search that listed it asked for


@dataclass(eq=False, slots=True)
class Ahead:
    """A page being read ahead: `done` once it is read or failed, with the failure in `error`."""

    done: threading.Event = field(default_factory=threading.Event)
    error: PageError | None = None


# The lists of `Found` that a record holds as they are.
_LISTS: Final = (
    "urls",
    "posts",
    "blocked",
    "unreadable",
    "challenges",
    "browsed",
    "browser_blocked",
)


@dataclass(eq=False, slots=True)
class Found:
    """What a conversation's searches found and its pages read, shared by every mode of a channel.

    A mode switch keeps the conversation, so the next mode's operations must reach the same
    results: one `Found` per channel, handed to each mode's `WebOps`. Resetting any of them
    forgets it for all.
    """

    # Pages read in this conversation, so a follow-up that reads one again needs no network.
    read: OrderedDict[str, tuple[float, Page]] = field(
        default_factory=OrderedDict[str, tuple[float, Page]]
    )
    # Addresses named so far, the model's own too. `given` are the ones it did not put together.
    urls: deque[str] = field(default_factory=lambda: deque(maxlen=REMEMBERED))
    given: Given = field(default_factory=Given)
    posts: deque[str] = field(default_factory=lambda: deque(maxlen=REMEMBERED))
    # What a search listed for each post: "r/<subreddit>: <title>", for a read the archive's
    # post look-up refuses while its comments still come.
    post_heads: dict[str, str] = field(default_factory=dict[str, str])
    # The addresses `web_search` and the post ids `reddit_search` listed, by number, so a read may
    # name a result by its number instead of writing the address.
    listed: Numbered = field(default_factory=Numbered)
    listed_posts: Numbered = field(default_factory=Numbered)
    # What each listed result's search said of it, by its number, for a page that cannot be read.
    listings: dict[int, Listing] = field(default_factory=dict[int, Listing])
    # Sites that answered 403 to a read, and the addresses that gave a 403 or no text: neither is
    # tried again in the conversation, and a page that failed is not offered in place of another.
    blocked: deque[str] = field(default_factory=lambda: deque(maxlen=REMEMBERED))
    challenges: deque[str] = field(default_factory=lambda: deque(maxlen=REMEMBERED))
    unreadable: deque[str] = field(default_factory=lambda: deque(maxlen=REMEMBERED))
    # Addresses the headless browser was asked to read after a plain read failed (no text, 403),
    # and the sites that refused the browser too: not browsed again in the conversation.
    browsed: deque[str] = field(default_factory=lambda: deque(maxlen=REMEMBERED))
    browser_blocked: deque[str] = field(default_factory=lambda: deque(maxlen=REMEMBERED))
    images: dict[str, ImageHit] = field(default_factory=dict[str, ImageHit])
    image_number: int = 0
    # The ids of pictures an image search listed. A page that was read names any address it likes.
    searched: set[str] = field(default_factory=set[str])
    # Asked before addresses are reached that no question named, such as where a redirect or a
    # link leads: gives for each why not, or "". Only Jarvis Web sets it (ADR 0079).
    leaves: Callable[[Sequence[str]], Sequence[str]] | None = None
    # Pages being read ahead of a read (`WebOps._read_ahead`), by address, the newest `REMEMBERED`.
    ahead: dict[str, Ahead] = field(default_factory=dict[str, Ahead])
    # What the Rust program has of it, when that answers (`rustanswers.Links`).
    links: object | None = None
    # Look-ups of one request may run side by side; this guards what they remember.
    lock: threading.Lock = field(default_factory=threading.Lock)
    conversation: int = 0  # counts forgettings, so a page read meanwhile is not kept

    def record(self) -> dict[str, Any]:
        """Return all but the pages' words, for the Rust program (`tools-web/src/found.rs`)."""
        with self.lock:
            return {
                "given": self.given.newest(MAX_GIVEN),
                "web": self.given.web,
                "listed": {"last": self.listed.last, "items": list(self.listed.items.items())},
                "listed_posts": {
                    "last": self.listed_posts.last,
                    "items": list(self.listed_posts.items.items()),
                },
                "listings": [asdict(listing) for listing in self.listings.values()],
                "post_heads": list(self.post_heads.items()),
                "images": [(name, asdict(image)) for name, image in self.images.items()],
                "image_number": self.image_number,
                "searched": [name for name in self.images if name in self.searched],
                **{name: list(getattr(self, name)) for name in _LISTS},
            }

    def load(self, record: dict[str, Any]) -> None:
        """Take over what `record` holds. Pages that were read stay; the caller holds the lock."""
        self.given.replace(record["given"], web=record["web"])
        for kept, new in (
            (self.listed, record["listed"]),
            (self.listed_posts, record["listed_posts"]),
        ):
            kept.last, kept.items = new["last"], dict(new["items"])
        self.listings = {listing["number"]: Listing(**listing) for listing in record["listings"]}
        self.post_heads = dict(record["post_heads"])
        self.images = {name: ImageHit(**image) for name, image in record["images"]}
        self.image_number = record["image_number"]
        self.searched = set(record["searched"])
        for name in _LISTS:
            seen: deque[str] = getattr(self, name)
            seen.clear()
            seen.extend(record[name])

    def take(self, conversation: int, *texts: str) -> None:
        """Remember the addresses in texts of a search or a page, unless forgotten meanwhile."""
        if conversation == self.conversation:
            self.given.from_web(*texts)

    def was_given(self, address: str) -> bool:
        """Whether the conversation gave this very address, and the model did not make it up."""
        if address in self.given:
            return True
        with self.lock:
            return address in self.listed.items.values()

    def why_not(self, *addresses: str) -> str:
        """Return why one of `addresses`, which no call named, may not be reached, or ""."""
        if self.leaves is None or not addresses:
            return ""
        return next((why for why in self.leaves(addresses) if why), "")

    def remember_image(self, hit: ImageHit, *, searched: bool = False) -> str:
        """Return the id a picture is shown by; the oldest are forgotten past `REMEMBERED`.

        `searched`: an image search listed it, so its address was allowed with the search.
        """
        with self.lock:
            self.image_number += 1
            image_id = f"i{self.image_number}"
            self.images[image_id] = hit
            if searched:
                self.searched.add(image_id)
            while len(self.images) > REMEMBERED:
                oldest = next(iter(self.images))
                del self.images[oldest]
                self.searched.discard(oldest)
        return image_id

    def followed(self, start: str, refused: Callable[[str], bool]) -> Callable[[str], bool]:
        """Return `refused` for one read of `start`, which also asks when a redirect changes site.

        It raises `NotSentError` when the other site may not be reached.
        """
        sites = {one_site(start)}

        def refuse(url: str) -> bool:
            if refused(url):
                return True
            if not on_one_of(url, sites):
                if why := self.why_not(url):
                    raise NotSentError(why)
                sites.add(one_site(url))
            return False

        return refuse

    @staticmethod
    def source(page: Page, *, check: bool) -> Page:
        """Validate before retaining text, citations or images.

        Raises:
            ChallengeError: a verification screen replaced the source.
        """
        if check and _challenge(page):
            raise ChallengeError(CHALLENGE, url=page.url)
        return page

    def challenge(self, *urls: str) -> None:
        """Record the request and redirect destination under the conversation lock."""
        for url in urls:
            if url and (address := canonical(url)) not in self.challenges:
                self.challenges.append(address)

    def check_address(self, url: str) -> None:
        """Reject known interstitials under the conversation lock.

        Raises:
            ChallengeError: the site requested browser verification.
        """
        if canonical(url) in self.challenges:
            raise ChallengeError(CHALLENGE, url=url)

    def admit(self, url: str) -> None:
        """Reject a known challenge before opening it.

        Raises:
            OperationError: the site requested browser verification.
        """
        try:
            with self.lock:
                self.check_address(url)
        except ChallengeError as exc:
            raise OperationError(CHALLENGE, origin=Origin.WEB) from exc

    def check_page(self, view: View, requested: str) -> None:
        """Check the browser's final URL and content before any part is displayed.

        Raises:
            OperationError: the browser returned an interstitial, even without a URL.
        """
        if _challenge(view):
            with self.lock:
                self.challenge(requested, view.url)
            raise OperationError(CHALLENGE, origin=Origin.WEB)
        self.admit(view.url)
