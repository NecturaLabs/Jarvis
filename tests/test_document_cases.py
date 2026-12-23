"""What must not be left in a document, as `contracts/cases/document.json` says for both languages.

The Rust tests of the same file are in `cli-rs/documents`.
"""

from __future__ import annotations

import json
import re
import time
from io import BytesIO
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from zipfile import ZipFile

import pytest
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

from jarvis.client import document_create, forms, office, pdf
from jarvis.client.sought import Sought

if TYPE_CHECKING:
    from collections.abc import Callable

CASES: Final[dict[str, Any]] = json.loads(
    Path("contracts/cases/document.json").read_text(encoding="utf-8")
)
NAMES: Final = {
    "{w}": document_create.NAMESPACES["w"],
    "{x}": document_create.NAMESPACES["x"],
    "{r}": document_create.NAMESPACES["r"],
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


@pytest.mark.parametrize("case", CASES["found"], ids=lambda case: case["text"][:40])
def test_values_are_found_as_a_reader_sees_them(case: dict[str, str]) -> None:
    left = case["text"]
    for start, end in reversed(Sought({case["field"]: 0}).spans(left)):
        left = left[:start] + "[]" + left[end:]
    assert left == case["left"]


@pytest.mark.parametrize("case", CASES["documents"], ids=itemgetter("name"))
def test_nothing_that_was_taken_out_is_left_in_the_file(case: dict[str, Any]) -> None:
    data = package(case["parts"])
    word = case["name"].startswith("docx")

    def convert() -> bytes:
        if "fields" in case:
            return (office.word if word else office.excel)(data, set(case["fields"]))[0]
        return (office.edit_word if word else office.edit_excel)(data, case["changes"])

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
    more: str,
    on_page: dict[str, Callable[[], Any]],
    top: dict[str, Callable[[], Any]],
    refused: bool,
) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    page[NameObject("/Resources")] = dictionary(Font=dictionary(Helv=forms.font()))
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
            forms.edit(source.getvalue(), change)
        return
    result = PdfReader(BytesIO(forms.edit(source.getvalue(), change)))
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
    more: str, place: str, *, known: bool, refused: bool
) -> None:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    font = coded(known=known)
    if known:
        letters = font["/ToUnicode"]
        assert isinstance(letters, StreamObject)
        kept = _kept(letters, writer)
        assert kept is not None
        font[NameObject("/ToUnicode")] = kept
    resources = dictionary(Font=dictionary(Helv=forms.font(), G=font))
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
            forms.edit(source.getvalue(), change)
        return
    result = PdfReader(BytesIO(forms.edit(source.getvalue(), change)))
    left = result.pages[0].get_contents()
    assert left is not None
    assert b"Stern" not in left.get_data()


def test_a_long_text_without_a_space_takes_no_time_of_its_square() -> None:
    begun = time.process_time()
    fields = Sought(dict.fromkeys(("email", "record_number"), 0), {("record_number", "ab-72612")})
    for text in ("a" * 200_000, "a." * 100_000, "1" * 200_000, "a" * 199_990 + " AB-72612"):
        fields.spans(text)
        fields.spans(text, "record_number")
    assert time.process_time() - begun < 10  # of about 1; the square of it would be an hour


def covered(rows: list[tuple[int, int, str]], name: str) -> list[str]:
    """Return the words that are covered, in the order they stand."""
    lines = ["1\t1\t0\t0\t0\t0\t0\t0\t300\t400\t-1\t###PAGE###"]
    words = []
    for x, y, text in rows:
        lines.append(f"4\t1\t0\t0\t0\t0\t{x}\t{y}\t100\t10\t-1\t###LINE###")
        left = x
        for word in text.split():
            wide = 5 * len(word)
            lines.append(f"5\t1\t0\t0\t0\t0\t{left}\t{y}\t{wide}\t10\t100\t{word}")
            words.append((left, y, left + wide, word))
            left += wide + 3
    pages, _ = pdf.plan("\n".join(lines).encode(), {name})
    return [
        word
        for left, y, right, word in words
        if any(a <= left and right <= c and b <= y < d for a, b, c, d in pages[0].masks)
    ]


@pytest.mark.parametrize(
    ("rows", "name", "words"),
    [
        (
            [(10, 10, "Call (212) 555-"), (10, 22, "0147 or +44 20"), (10, 34, "7946 0958 today")],
            "phone",
            ["(212)", "555-", "0147", "+44", "20", "7946", "0958"],
        ),
        (
            [(10, 10, "x@example.org or second-name@"), (10, 22, "example.com today.")],
            "email",
            ["x@example.org", "second-name@", "example.com"],
        ),
        ([(10, 10, "s e c @ e x a m p l e . o r g now")], "email", list("sec@example.org")),
        (
            [
                (10, 10, "MRN"),
                (100, 10, "Visit"),
                (10, 30, "AB-1001"),
                (100, 30, "Room 12"),
                (10, 60, "AB-1002"),
                (100, 60, "Room 13"),
                (100, 90, "File AB-1001 closed"),
            ],
            "record_number",
            ["AB-1001", "AB-1002", "AB-1001"],
        ),
        (
            [(10, 10, "Date of birth"), (240, 10, "1/2/1950"), (10, 60, "3/4/2026")],
            "date_of_birth",
            ["1/2/1950"],
        ),
        (
            [(10, 10, "Born on 12 Mar"), (10, 22, "1986 in Haifa")],
            "date_of_birth",
            ["12", "Mar", "1986"],
        ),
    ],
)
def test_a_pdf_value_over_two_lines_spread_out_or_far_from_its_label_is_covered(
    rows: list[tuple[int, int, str]], name: str, words: list[str]
) -> None:
    assert covered(rows, name) == words
