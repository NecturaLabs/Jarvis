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

from jarvis.operations import OperationError, OperationRefusedError, Result
from jarvis.pictures import MAX_SIDE, Picture, PictureError, prepare
from jarvis.pictures import SUFFIXES as PICTURE_SUFFIXES
from jarvis.policy import Origin
from jarvis.web.page import Page, PageError
from jarvis.web.searxng import ImageHit

if TYPE_CHECKING:
    from collections.abc import Callable

    from jarvis.web.ops import Found
    from jarvis.web.page import PageReader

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
    """`see_pictures` over one `WebOps`'s findings, reader and checks."""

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
        """
        if PurePosixPath(urlsplit(url).path).suffix.lower() in PICTURE_SUFFIXES:
            return [ImageHit("", url, url, 0, 0)]
        try:
            page = self._page(url)
        except PageError:
            return [ImageHit("", url, url, 0, 0)]
        found = page_pictures(page, self._refused)
        if not found:
            msg = "that page shows no pictures Jarvis can see"
            raise OperationError(msg)
        return found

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
                data = self._pages.picture(candidate, refuse=self._refused)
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
            OperationRefusedError: an id or address came from no search, page or owner.
            OperationError: both or neither were given, or no picture could be fetched.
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
                msg = (
                    "an image_id came from neither a picture search nor a page read in this "
                    "conversation. Use the ids exactly as listed."
                )
                raise OperationRefusedError(msg)
            found = [hit for hit in hits if hit is not None]
        else:
            found = self._pictures_at(self._address(args))
        found = found[:MAX_SEEN_PICTURES]
        side = MAX_SIDE if len(found) <= FULL_SIZE_PICTURES else MANY_PICTURES_SIDE
        with ThreadPoolExecutor(max_workers=SEEN_TOGETHER) as pool:
            got = list(
                pool.map(lambda pair: self._see(pair[1], side, pair[0]), enumerate(found, 1))
            )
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
