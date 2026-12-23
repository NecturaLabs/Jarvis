"""What must not be left in a document, as `contracts/cases/document.json` says.

The program makes each file, and another library reads it here. The Rust tests of the same cases
are in `cli-rs/documents`.
"""

from __future__ import annotations

import json
import re
from io import BytesIO
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from zipfile import ZipFile

import pytest
from made_documents import Documents, made_documents, needs_program
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    PdfObject,
    RectangleObject,
    StreamObject,
    TextStringObject,
)

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = needs_program
__all__ = ["made_documents"]

CASES: Final[dict[str, Any]] = json.loads(
    Path("contracts/cases/document.json").read_text(encoding="utf-8")
)
NAMES: Final = {
    "{w}": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "{x}": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "{r}": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}


def package(parts: dict[str, str]) -> bytes:
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        for name, text in parts.items():
            for short, long in NAMES.items():
                text = text.replace(short, long)  # ruff: ignore[redefined-for-or-with-target] - filled in
            archive.writestr(name, text)
    return stream.getvalue()


@pytest.mark.parametrize("case", CASES["documents"], ids=itemgetter("name"))
def test_nothing_that_was_taken_out_is_left_in_the_file(
    made: Documents, case: dict[str, Any]
) -> None:
    data = package(case["parts"])
    ext = "docx" if case["name"].startswith("docx") else "xlsx"

    def convert() -> bytes:
        if "fields" in case:
            return made.redact(ext, data, set(case["fields"]))[0]
        return made.edit(ext, data, case["changes"])

    if case.get("refused"):
        with pytest.raises(ValueError, match=r"."):
            convert()
        return
    with ZipFile(BytesIO(convert())) as archive:
        text = "".join(archive.read(name).decode() for name in archive.namelist())
    bare = re.sub(r"<[^>]*>", "", text)
    assert not [value for value in case["gone"] if value in text or value in bare]
    assert not [value for value in case.get("kept", ()) if value not in text and value not in bare]


def dictionary(**items: Any) -> DictionaryObject:  # ruff: ignore[any-type] - any object of a PDF
    return DictionaryObject({NameObject("/" + key): value for key, value in items.items()})


def font() -> DictionaryObject:
    return dictionary(
        Type=NameObject("/Font"),
        Subtype=NameObject("/Type1"),
        BaseFont=NameObject("/Helvetica"),
        Encoding=NameObject("/WinAnsiEncoding"),
    )


def stream(kind: str) -> DecodedStreamObject:
    found = DecodedStreamObject()
    found.set_data(b"Bluebird")
    found[NameObject("/Type")] = NameObject(kind)
    return found


SECRET: Final = "BT /Helv 12 Tf 54 700 Td (The secret is Bluebird) Tj ET"
SAID: Final = TextStringObject("a Bluebird")
NOTE: Final = dictionary(
    Subtype=NameObject("/Text"),
    Contents=TextStringObject("Größe Bluebird"),
    Rect=RectangleObject((9, 9, 20, 20)),
)


def _kept(stream: StreamObject, writer: PdfWriter) -> PdfObject | None:
    """Store a stream in the file as an object of its own, and return the reference to it."""
    stream.indirect_reference = None  # so that `clone` gives it one
    return stream.clone(writer).indirect_reference


@pytest.mark.parametrize(
    ("more", "on_page", "top", "refused"),
    [
        ("", {}, {"Outlines": lambda: dictionary(First=dictionary(Title=SAID))}, False),
        ("", {"Annots": lambda: ArrayObject([NOTE])}, {}, False),
        ("", {}, {"StructTreeRoot": lambda: dictionary(K=dictionary(Alt=SAID))}, False),
        ("", {"Metadata": lambda: stream("/Metadata")}, {}, False),
        ("", {"PieceInfo": lambda: dictionary(App=dictionary(Private=SAID))}, {}, False),
        ("/Span <</ActualText (Bluebird)>> BDC EMC", {}, {}, False),
        ("", {}, {"AF": lambda: ArrayObject([stream("/EmbeddedFile")])}, True),
        ("BT /Helv 9 Tf 9 9 Td [(Blue) -10 (bird)] TJ ET", {}, {}, True),
        ("BT /Helv 9 Tf 9 TL 9 9 Td (Blue) Tj (bird) ' ET", {}, {}, True),
    ],
)
def test_a_phrase_is_taken_out_of_what_a_pdf_says_beside_its_pages(
    made: Documents,
    more: str,
    on_page: dict[str, Callable[[], Any]],
    top: dict[str, Callable[[], Any]],
    refused: bool,
) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    page[NameObject("/Resources")] = dictionary(Font=dictionary(Helv=font()))
    content = DecodedStreamObject()
    content.set_data(f"{SECRET} {more}".encode())
    page[NameObject("/Contents")] = _kept(content, writer)
    for place, given in ((page, on_page), (writer.root_object, top)):
        for key, value in given.items():
            one = value()
            holds = one[0] if isinstance(one, ArrayObject) else one
            if isinstance(holds, StreamObject):  # which never lies in another object
                kept = _kept(holds, writer)
                one = ArrayObject([kept]) if isinstance(one, ArrayObject) else kept
            place[NameObject("/" + key)] = one
    source = BytesIO()
    writer.write(source)
    change = [{"action": "redact", "target": "Bluebird"}]
    if refused:
        with pytest.raises(ValueError, match=r"."):
            made.edit("pdf", source.getvalue(), change)
        return
    result = PdfReader(BytesIO(made.edit("pdf", source.getvalue(), change)))
    size = result.trailer["/Size"]
    assert isinstance(size, int)
    objects = [result.get_object(n) for n in range(1, size)]
    held = [one.get_data().decode("latin-1") for one in objects if isinstance(one, StreamObject)]
    everything = f"{objects}{held}"
    assert "Bluebird" not in everything
    assert "The secret is [REDACTED]" in result.pages[0].extract_text()


def coded(*, known: bool) -> DictionaryObject:
    """Return a font that writes its glyphs by number, and with `known` what they say."""
    font = dictionary(
        Type=NameObject("/Font"), Subtype=NameObject("/Type0"), Encoding=NameObject("/Identity-H")
    )
    if known:
        letters = "".join(f"<{n:04x}> <{ord(c):04x}>\n" for n, c in enumerate("Mira Stern", 1))
        says = DecodedStreamObject()
        says.set_data(
            b"/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n/CMapName /X def\n"
            b"1 begincodespacerange\n<0000> <ffff>\nendcodespacerange\n"
            + f"10 beginbfchar\n{letters}endbfchar\nendcmap\n".encode()
            + b"CMapName currentdict /CMap defineresource pop\nend\nend"
        )
        font[NameObject("/ToUnicode")] = says
    return font


CODED: Final = f"BT /G 12 Tf 54 600 Td <{''.join(f'{n:04x}' for n in range(1, 11))}> Tj ET"


@pytest.mark.parametrize(
    ("more", "known", "place", "refused"),
    [
        (CODED, True, "", True),
        (CODED, False, "", True),
        ("BT /G 12 Tf 9 9 Td <00010002> Tj ET", True, "", False),
        ("", True, "/Subtype /Form", True),
        ("", True, "/PatternType 1", True),
        ("/Mira#20Stern BMC EMC", True, "", True),
        ("/Span <</Alt (Mira\\302\\240Stern)>> BDC EMC", True, "", False),
        ("/Span <</Alt (x?q=Mira%20Stern)>> BDC EMC", True, "", False),
    ],
)
def test_a_phrase_in_the_numbers_of_a_font_or_in_a_name_is_not_passed_over(
    made: Documents, more: str, place: str, *, known: bool, refused: bool
) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    numbered = coded(known=known)
    if known:
        letters = numbered["/ToUnicode"]
        assert isinstance(letters, StreamObject)
        kept = _kept(letters, writer)
        assert kept is not None
        numbered[NameObject("/ToUnicode")] = kept
    resources = dictionary(Font=dictionary(Helv=font(), G=numbered))
    page[NameObject("/Resources")] = resources
    content = DecodedStreamObject()
    content.set_data(f"BT /Helv 12 Tf 54 700 Td (Here is Mira Stern) Tj ET {more}".encode())
    page[NameObject("/Contents")] = _kept(content, writer)
    if place:
        key, value = place.split()
        part = DecodedStreamObject()
        part.set_data(CODED.encode())
        part[NameObject(key)] = NameObject(value) if value.startswith("/") else NumberObject(value)
        part[NameObject("/Resources")] = resources
        page[NameObject("/Some")] = _kept(part, writer)
    source = BytesIO()
    writer.write(source)
    change = [{"action": "redact", "target": "Mira Stern"}]
    if refused:
        with pytest.raises(ValueError, match=r"."):
            made.edit("pdf", source.getvalue(), change)
        return
    result = PdfReader(BytesIO(made.edit("pdf", source.getvalue(), change)))
    left = result.pages[0].get_contents()
    assert left is not None
    assert b"Stern" not in left.get_data()
