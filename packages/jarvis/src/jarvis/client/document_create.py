"""Build small editable forms locally from explicit titles and name/value pairs."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

from lxml import etree  # ty: ignore[missing-module-member] - native extension
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from jarvis.client import forms

# Standard XML namespace identifiers. They are never fetched.
_SCHEMAS = etree.fromstring(Path(__file__).with_name("office_namespaces.xml").read_bytes())
NAMESPACES = _SCHEMAS.nsmap
SPACE = next(iter(_SCHEMAS.attrib))
_REL = NAMESPACES["r"]
_PACKAGE = NAMESPACES["pkg"]
_W = NAMESPACES["w"]
_X = NAMESPACES["x"]


def _pdf(title: str, fields: list[dict[str, str]]) -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=612, height=792)
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/Helv"): forms.font()})}
    )
    labels = [(title, 720, 18)]
    changes = []
    for n, item in enumerate(fields):
        y = 654 - 42 * n
        labels.append((item["name"], y + 7, 11))
        changes.append(
            {
                "action": "add",
                "target": item["name"],
                "value": item.get("value", ""),
                "x": 230,
                "y": y,
                "width": 316,
            }
        )
    lines = []
    for text, y, size in labels:
        value = text.encode("cp1252").hex()
        lines.append(f"BT /Helv {size} Tf 54 {y} Td <{value}> Tj ET")
    stream = DecodedStreamObject()
    stream.set_data("\n".join(lines).encode())
    page.replace_contents(stream.flate_encode())
    buf = BytesIO()
    writer.write(buf)
    return forms.edit(buf.getvalue(), changes)


def _paragraph(parent: etree._Element, text: str, *, heading: bool = False) -> None:
    w = "{" + _W + "}"
    p = etree.SubElement(parent, w + "p")
    run = etree.SubElement(p, w + "r")
    if heading:
        props = etree.SubElement(run, w + "rPr")
        etree.SubElement(props, w + "b")
        etree.SubElement(props, w + "sz", {w + "val": "32"})
    etree.SubElement(run, w + "t").text = text


def _word(title: str, fields: list[dict[str, str]]) -> etree._Element:
    w = "{" + _W + "}"
    doc = etree.Element(w + "document", nsmap={"w": _W})
    body = etree.SubElement(doc, w + "body")
    _paragraph(body, title, heading=True)
    table = etree.SubElement(body, w + "tbl")
    grid = etree.SubElement(table, w + "tblGrid")
    for width in ("3400", "5600"):
        etree.SubElement(grid, w + "gridCol", {w + "w": width})
    for item in fields:
        row = etree.SubElement(table, w + "tr")
        for value in (item["name"], item.get("value", "")):
            _paragraph(etree.SubElement(row, w + "tc"), value)
    return doc


def _relationships(kind: str, target: str) -> etree._Element:
    root = etree.Element("Relationships", xmlns=_PACKAGE + "relationships")
    etree.SubElement(root, "Relationship", Id="rId1", Type=_REL + "/" + kind, Target=target)
    return root


def _workbook(title: str, fields: list[dict[str, str]]) -> Parts:
    x = "{" + _X + "}"
    book = etree.Element(x + "workbook", nsmap={None: _X, "r": _REL})
    sheets = etree.SubElement(book, x + "sheets")
    etree.SubElement(sheets, x + "sheet", {"{" + _REL + "}id": "rId1"}, name="Sheet1", sheetId="1")
    sheet = etree.Element(x + "worksheet", nsmap={None: _X})
    cols = etree.SubElement(sheet, x + "cols")
    etree.SubElement(cols, x + "col", min="1", max="2", width="38", customWidth="1")
    data = etree.SubElement(sheet, x + "sheetData")
    for i, item in enumerate([{"name": title}, *fields], 1):
        row = etree.SubElement(data, x + "row", r=str(i))
        for col, key in (("A", "name"), ("B", "value")):
            if key in item:
                cell = etree.SubElement(row, x + "c", r=col + str(i), t="inlineStr")
                etree.SubElement(etree.SubElement(cell, x + "is"), x + "t").text = item[key]
    return {
        "xl/workbook.xml": book,
        "xl/worksheets/sheet1.xml": sheet,
        "xl/_rels/workbook.xml.rels": _relationships("worksheet", "worksheets/sheet1.xml"),
    }


type Parts = dict[str, Any]


def create(ext: str, args: dict[str, Any]) -> bytes:
    """Create a standalone document without templates or external resources.

    Raises:
        ValueError: field names repeat or the format is unsupported.
    """
    title = args["title"]
    fields = args["fields"]
    if len({f["name"] for f in fields}) != len(fields):
        raise ValueError("Duplicate names.")
    if ext == "pdf":
        return _pdf(title, fields)
    if ext == "docx":
        parts = {"word/document.xml": _word(title, fields)}
        main = "word/document.xml"
        types = {main: "wordprocessingml.document.main"}
    elif ext == "xlsx":
        parts = _workbook(title, fields)
        main = "xl/workbook.xml"
        types = {
            main: "spreadsheetml.sheet.main",
            "xl/worksheets/sheet1.xml": "spreadsheetml.worksheet",
        }
    else:
        raise ValueError("Unsupported format.")
    meta = etree.Element("Types", xmlns=_PACKAGE + "content-types")
    etree.SubElement(
        meta,
        "Default",
        Extension="rels",
        ContentType="application/vnd.openxmlformats-package.relationships+xml",
    )
    for name, kind in types.items():
        etree.SubElement(
            meta,
            "Override",
            PartName="/" + name,
            ContentType="application/vnd.openxmlformats-officedocument." + kind + "+xml",
        )
    parts["[Content_Types].xml"] = meta
    parts["_rels/.rels"] = _relationships("officeDocument", main)
    buf = BytesIO()
    with ZipFile(buf, "w", ZIP_DEFLATED) as archive:
        for name, node in parts.items():
            archive.writestr(name, etree.tostring(node, encoding="UTF-8", xml_declaration=True))
    return buf.getvalue()
