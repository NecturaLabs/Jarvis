"""Pictures from the web that the model sees itself (`see_pictures`).

A picture is named by the id an image search or a read page gave it (`Found.images`), or by an
address `WebOps.address` allows: a picture's own, or a page's, whose pictures are taken. Each is
fetched through `PageReader.picture` under the refused-site check, read and re-encoded like any
picture (`pictures.prepare`, metadata dropped), and handed to the model as outside pictures
(`Result.looks`): what they show was made by anyone.
"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from jarvis import logfiles
from jarvis.operations import OperationError, OperationRefusedError, Result
from jarvis.pictures import MAX_SIDE, SHOWN_SIDE, Picture, PictureError, prepare
from jarvis.pictures import SUFFIXES as PICTURE_SUFFIXES
from jarvis.policy import Origin
from jarvis.web.page import Page, PageError
from jarvis_host.web.found import NotSentError
from jarvis_host.web.searxng import ImageHit

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.pictures import PictureCache
    from jarvis.web.page import PageReader
    from jarvis_host.web.ops import Found

MAX_SEEN_PICTURES = 8  # pictures one see_pictures call shows the model
FULL_SIZE_PICTURES = 2  # up to this many are seen at full size; more are seen smaller
MANY_PICTURES_SIDE = 1280  # so eight pictures fit the context: about 900 tokens each
SEEN_TOGETHER = 4  # pictures fetched at once
MAX_LISTED_PICTURES = 12  # of a page's pictures, listed with web_read


def page_pictures(page: Page, refused: Callable[[str], bool]) -> list[ImageHit]:
    """Return the pictures a page read shows, its own first, none from a refused site."""
    host = urlsplit(page.url).hostname or ""
    own = [(page.image, page.title or host)] if page.image else []
    seen: dict[str, ImageHit] = {}
    for address, alt in [*own, *page.images]:
        if address not in seen and not refused(address):
            seen[address] = ImageHit(alt, address, page.url, 0, 0)
    return list(seen.values())


class Seeing:
    """`see_pictures` and `show_image` over one `WebOps`'s findings, reader and checks."""

    def __init__(
        self,
        found: Found,
        pages: PageReader,
        *,
        refused: Callable[[str], bool],
        page: Callable[[str], Page],
        address: Callable[[dict[str, Any]], str],
    ) -> None:
        """Use `WebOps`'s findings, page reader, site check, page read and address check."""
        super().__init__()
        self._found = found
        self._pages = pages
        self._refused = refused
        self._page = page
        self._address = address

    def _pictures_at(self, url: str) -> list[ImageHit]:
        """Return the picture at `url`, or the pictures of the page there.

        An address whose name ends like a picture's is taken as a picture. Any other is read as
        a page; one that is no page (a picture whose address does not say so) is taken as a
        picture, and fetching it says whether it is one.

        Raises:
            OperationError: it is a page that shows no pictures Jarvis can see.
            OperationRefusedError: the page sends on to a site that may not be reached.
        """
        if PurePosixPath(urlsplit(url).path).suffix.lower() in PICTURE_SUFFIXES:
            return [ImageHit("", url, url, 0, 0)]
        try:
            page = self._page(url)
        except NotSentError as exc:
            raise OperationRefusedError(str(exc), category="blocked") from exc
        except PageError:
            return [ImageHit("", url, url, 0, 0)]
        found = page_pictures(page, self._refused)
        if not found:
            msg = "that page shows no pictures Jarvis can see"
            raise OperationError(msg)
        found = found[:MAX_SEEN_PICTURES]
        self._ask(found)
        return found

    def _ask(self, hits: list[ImageHit]) -> None:
        """Ask before pictures are fetched whose addresses a page named.

        Raises:
            OperationRefusedError: one of them may not be.
        """
        found = [url for hit in hits for url in (hit.image_url, hit.thumbnail_url) if url]
        if why := self._found.why_not(*dict.fromkeys(found)):
            raise OperationRefusedError(why, category="blocked")

    def _see(self, hit: ImageHit, side: int, number: int) -> Picture | str:
        """Return the picture `hit` names, ready for the model, or why it could not be.

        It is named by its number and site only: its title is a page's words, which go in the
        wrapped result, never in a note or a message of Jarvis's own.
        """
        candidates = [hit.image_url]
        if hit.thumbnail_url and hit.thumbnail_url != hit.image_url:
            candidates.append(hit.thumbnail_url)
        why = "it could not be fetched"
        for candidate in candidates:
            try:
                follow = self._found.followed(candidate, self._refused)
                data = self._pages.picture(candidate, refuse=follow)
            except PageError as exc:
                why = str(exc) or why
                continue
            try:
                host = urlsplit(hit.page_url or hit.image_url).hostname or "the web"
                name = f"picture {number} from {host}"
                return prepare(data, name, max_side=side, drop_metadata=True)
            except PictureError as exc:
                why = str(exc)
        return why

    def see(self, args: dict[str, Any]) -> Result:
        """Fetch pictures from the web for the model to see itself.

        By `image_ids` an image search or a read page listed, or at an address (`url`, or a
        search `result`): a picture's own, or a page's, whose pictures are taken.

        Raises:
            OperationError: both or neither were given, an id is not one a search or page
                listed, or no picture could be fetched.
        """
        ids = [str(i).strip().lower() for i in args.get("image_ids") or []]
        named = args.get("url") is not None or args.get("result") is not None
        if bool(ids) == named:
            msg = "give image_ids, or one address (url or result), not both."
            raise OperationError(msg)
        if ids:
            with self._found.lock:
                hits = [self._found.images.get(i) for i in ids]
            if any(hit is None for hit in hits):
                msg = "an image_id is not one listed in this conversation; use the ids as listed"
                raise OperationError(msg)
            found = [hit for hit in hits if hit is not None]
            pairs = list(zip(ids, found, strict=True))[:MAX_SEEN_PICTURES]
            self._ask([hit for key, hit in pairs if key not in self._found.searched])
        else:
            found = self._pictures_at(self._address(args))
        found = found[:MAX_SEEN_PICTURES]
        side = MAX_SIDE if len(found) <= FULL_SIZE_PICTURES else MANY_PICTURES_SIDE
        with ThreadPoolExecutor(max_workers=SEEN_TOGETHER) as pool:
            see = logfiles.carrying(self._see)
            got = list(pool.map(lambda pair: see(pair[1], side, pair[0]), enumerate(found, 1)))
        seen = [picture for picture in got if isinstance(picture, Picture)]
        if not seen:
            reasons = "; ".join(dict.fromkeys(str(why) for why in got))
            msg = f"no picture could be seen: {reasons}"
            raise OperationError(msg, origin=Origin.WEB)  # a reason may hold a page's address
        lines = []
        for number, (hit, picture) in enumerate(zip(found, got, strict=True), start=1):
            where = urlsplit(hit.page_url or hit.image_url).hostname or ""
            title = f" {hit.title}" if hit.title else ""
            said = (
                f"{picture.width} by {picture.height}"
                if isinstance(picture, Picture)
                else f"not seen: {picture}"
            )
            lines.append(f"{number}.{title} ({where}), {said}")
        return Result(
            "Pictures, in the order they follow:\n" + "\n".join(lines),
            Origin.WEB,
            looks=tuple(seen),
        )

    def show(self, args: dict[str, Any], shown: PictureCache | None) -> Result:
        """Fetch a picture a recent image search or read page returned and show it in the chat.

        Raises:
            OperationError: the chat cannot show pictures, no search or page listed that id, or
                the picture could not be fetched, read or kept.
            OperationRefusedError: only a page named its address, and it may not be reached.
        """
        image_id = str(args["image_id"]).strip().lower()
        with self._found.lock:
            found = self._found.images.get(image_id)
            searched = image_id in self._found.searched
        if shown is None:
            msg = "pictures can only be shown in the chat window"
            raise OperationError(msg)
        if found is None:
            msg = "no picture has that image_id in this conversation; use an id as it was listed"
            raise OperationError(msg)
        candidates = [found.image_url]
        if found.thumbnail_url and found.thumbnail_url != found.image_url:
            candidates.append(found.thumbnail_url)
        if not searched and (why := self._found.why_not(*candidates)):
            raise OperationRefusedError(why, category="blocked")
        picture = None
        last_error = ""
        last_exc: Exception | None = None
        for candidate in candidates:
            try:
                follow = self._found.followed(candidate, self._refused)
                data = self._pages.picture(candidate, refuse=follow)
            except PageError as exc:
                last_error = f"the picture could not be fetched: {exc}"
                last_exc = exc
                continue
            try:
                picture = prepare(data, found.title, max_side=SHOWN_SIDE)
                break
            except PictureError as exc:
                last_error = f"the picture could not be shown: {exc}"
                last_exc = exc
        if picture is None:
            msg = f"{last_error}; try another image_id from the search results"
            raise OperationError(msg) from last_exc
        try:
            path = shown.keep(picture)
        except OSError as exc:
            msg = f"the picture could not be kept to show: {exc.strerror or type(exc).__name__}"
            raise OperationError(msg) from exc
        host = urlsplit(found.page_url or found.image_url).hostname or ""
        return Result(
            f"{found.title} ({host}), {picture.width} by {picture.height} pixels",
            Origin.WEB,
            picture=str(path),
            caption=f"{found.title} · {host}",
            note=(
                "That picture is displayed in the chat. You can't see it, so say no "
                "more about it than its title does."
            ),
        )
