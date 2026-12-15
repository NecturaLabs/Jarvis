"""Redact supported Office XML parts without running Office or evaluating formulas."""

from __future__ import annotations

import re
import string
import zlib
from copy import deepcopy
from io import BytesIO
from typing import TYPE_CHECKING, Any
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from lxml import etree  # ty: ignore[missing-module-member] - native extension

from jarvis.client import documents
from jarvis.client.document_create import NAMESPACES, SPACE

if TYPE_CHECKING:
    from pathlib import Path

    from jarvis.client.gate import CommandGate
    from jarvis.operations import Operation

_W = "{" + NAMESPACES["w"] + "}"
_X = "{" + NAMESPACES["x"] + "}"
_MAX_PARTS = 256
_MAX_SPAN = 32768
_FORM_COLUMNS = 2
_MAX_ROWS = 1048576
_COMMON = r"\[Content_Types\]\.xml|_rels/\.rels|docProps/(?:core|app|custom)\.xml"
_WORD = (
    r"word/(?:_rels/document\.xml\.rels|(?:document|"
    r"styles(?:WithEffects)?|settings|webSettings|fontTable|"
    r"theme/theme\d+|numbering|header\d+|footer\d+|footnotes|endnotes|"
    r"comments)\.xml)"
)
_BOOK = (
    r"xl/(?:_rels/workbook\.xml\.rels|(?:workbook|styles|sharedStrings|"
    r"theme/theme\d+|worksheets/sheet\d+|comments\d+|"
    r"comments/comment\d+)\.xml)"
)
_BLOCKED = {
    "ins",
    "del",
    "delText",
    "instrText",
    "fldSimple",
    "object",
    "drawing",
    "altChunk",
    "moveFrom",
    "moveTo",
}
type Parts = dict[str, Any]


def _read_package(data: bytes, pattern: str) -> Parts:
    parts: Parts = {}
    with ZipFile(BytesIO(data)) as archive:
        files = archive.infolist()
        if len(files) > _MAX_PARTS or sum(f.file_size for f in files) > 16 * 1024 * 1024:
            raise ValueError("Office package too large.")
        for f in files:
            path = f.filename
            if f.is_dir():
                continue
            if path in parts or not re.fullmatch(_COMMON + "|" + pattern, path):
                raise ValueError("Unsupported Office part.")
            parser = etree.XMLParser(
                resolve_entities=False,
                no_network=True,
                load_dtd=False,
                remove_comments=True,
                remove_pis=True,
            )
            root = etree.fromstring(archive.read(f), parser)
            if root.getroottree().docinfo.doctype:
                raise ValueError("Unexpected DTD.")
            if path.startswith("docProps/"):
                root.clear()
            if path.endswith(".rels") and any(
                item.get("TargetMode") == "External" for item in root
            ):
                raise ValueError("External relationship.")
            parts[path] = root
    return parts


def _load(data: bytes, pattern: str) -> Parts:
    try:
        parts = _read_package(data, pattern)
    except (BadZipFile, etree.XMLSyntaxError, RuntimeError, zlib.error, EOFError) as exc:
        raise ValueError("Invalid Office package.") from exc
    if "[Content_Types].xml" not in parts:
        raise ValueError("Missing Office content types.")
    return parts


def _save(parts: Parts, counts: dict[str, int]) -> bytes:
    if not counts or not all(counts.values()):
        raise ValueError("Selected fields missing.")
    out = BytesIO()
    with ZipFile(out, "w", ZIP_DEFLATED) as archive:
        for name, root in parts.items():
            archive.writestr(name, etree.tostring(root, encoding="UTF-8", xml_declaration=True))
    with ZipFile(out) as check:
        if check.testzip() or set(check.namelist()) != parts.keys():
            raise ValueError("Output verification failed.")
    return out.getvalue()


def _label(text: str) -> str:
    return next(
        (k for k, pattern in documents.LABELS.items() if pattern.fullmatch(text.strip())), ""
    )


def _replace(nodes: list[Any], counts: dict[str, int], label: str = "") -> bool:
    text = "".join(n.text or "" for n in nodes)
    if len(text) > _MAX_SPAN:
        raise ValueError("Text span too long.")
    spans = []
    for field in counts:
        for start, end in documents.matches(text, field, labeled=field == label):
            spans.append((start, end))
            counts[field] += 1
    if not spans:
        return False
    # Keep runs and their formatting. Insert each marker in its first run only.
    offset = 0
    for node in nodes:
        value = node.text or ""
        size = len(value)
        for start, end in sorted(spans, reverse=True):
            if start < offset + size and end > offset:
                marker = (
                    "[REDACTED]"
                    if start >= offset and text[:start].strip() + text[end:].strip()
                    else ""
                )
                value = value[: max(0, start - offset)] + marker + value[end - offset :]
        node.text = value
        if value != value.strip():
            node.set(SPACE, "preserve")
        offset += size
    return True


def _word_parts(parts: Parts, counts: dict[str, int]) -> int:
    units = 0
    for name, root in parts.items():
        if not re.fullmatch(
            r"word/(?:document|header\d+|footer\d+|footnotes|endnotes|comments)\.xml", name
        ):
            continue
        units += 1
        if any(n.tag in {_W + t for t in _BLOCKED} for n in root.iter()):
            raise ValueError("Unsupported Word revision, field or object.")
        labels = {}
        for row in root.iter(_W + "tr"):
            previous = ""
            for cell in row.findall(_W + "tc"):
                for p in cell.iter(_W + "p"):
                    labels[p] = previous
                previous = _label("".join(t.text or "" for t in cell.iter(_W + "t")))
        for p in root.iter(_W + "p"):
            _replace(list(p.iter(_W + "t")), counts, labels.get(p, ""))
        for comment in root.iter(_W + "comment"):
            comment.set(_W + "author", "Reviewer")
            comment.attrib.pop(_W + "initials", None)
    return units


def word(data: bytes, fields: set[str]) -> documents.Conversion:
    """Process all supported Word stories and verify the redacted text.

    Raises:
        ValueError: a package or selected field cannot be verified.
    """
    parts = _load(data, _WORD)
    if "word/document.xml" not in parts:
        raise ValueError("Missing document.")
    counts = dict.fromkeys(fields, 0)
    units = _word_parts(parts, counts)
    output = _save(parts, counts)
    check = dict.fromkeys(fields, 0)
    _word_parts(_load(output, _WORD), check)
    if any(check.values()):
        raise ValueError("Residual matches.")
    return output, units, counts


def _cells(
    root: etree._Element, shared: list[Any], used: set[int]
) -> dict[str, tuple[Any, list[Any]]]:
    result = {}
    for cell in root.iter(_X + "c"):
        addr = cell.get("r", "")
        if not re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]{0,6}", addr) or addr in result:
            raise ValueError("Missing or duplicate cell coordinate.")
        kind = cell.get("t")
        if kind == "s":
            index = int(cell.findtext(_X + "v", "-1"))
            if not 0 <= index < len(shared):
                raise ValueError("Invalid shared string.")
            used.add(index)
            nodes = list(shared[index].iter(_X + "t"))
        elif kind == "inlineStr":
            nodes = list(cell.iter(_X + "t"))
        else:
            nodes = cell.findall(_X + "v")
        result[addr] = (cell, nodes)
    return result


def _sheets(parts: Parts) -> list[Any]:
    sheets = [root for name, root in parts.items() if name.startswith("xl/worksheets/")]
    if (
        "xl/workbook.xml" not in parts
        or not sheets
        or len(sheets) != len(list(parts["xl/workbook.xml"].iter(_X + "sheet")))
    ):
        raise ValueError("Unsupported workbook.")
    return sheets


def _clear(cell: etree._Element) -> None:
    for child in list(cell):
        cell.remove(child)
    cell.attrib.pop("t", None)


def _shared(parts: Parts) -> list[Any]:
    table = parts.get("xl/sharedStrings.xml")
    return [] if table is None else table.findall(_X + "si")


def _prune(parts: Parts) -> None:
    shared = _shared(parts)
    used: set[int] = set()
    for sheet in _sheets(parts):
        _cells(sheet, shared, used)
    for i, item in enumerate(shared):
        if i not in used:
            item.clear()


def _inline(cell: etree._Element, value: str) -> None:
    _clear(cell)
    if value:
        cell.set("t", "inlineStr")
        etree.SubElement(etree.SubElement(cell, _X + "is"), _X + "t").text = value


def _formula(cell: etree._Element, nodes: list[Any], counts: dict[str, int], field: str) -> None:
    formula = cell.find(_X + "f")
    text = "".join(n.text or "" for n in nodes)
    expression = formula.text or ""
    if (
        '"' in expression
        or "[" in expression
        or any(documents.matches(expression, k) for k in counts)
    ):
        raise ValueError("Formula literal or external reference.")
    if cell.get("t") == "str" or any(documents.matches(text, k) for k in counts):
        for node in nodes:
            cell.remove(node)
    if field in counts:
        raise ValueError("Computed sensitive column.")


def _sheet(root: etree._Element, shared: list[Any], counts: dict[str, int]) -> None:
    headers: dict[str, str] = {}
    for addr, (cell, nodes) in _cells(root, shared, set()).items():
        column = addr.rstrip(string.digits)
        text = "".join(n.text or "" for n in nodes)
        label = _label(text)
        if label:
            headers[column] = label
            continue
        field = headers.get(column, "")
        formula = cell.find(_X + "f")
        if formula is not None:
            _formula(cell, nodes, counts, field)
            continue
        if not text:
            continue
        if field in counts:
            _clear(cell)
            counts[field] += 1
        else:
            # Change a single reference without changing every use of a shared string.
            copy = etree.Element("value")
            copy.text = text
            if _replace([copy], counts):
                _inline(cell, copy.text or "")
    for tag in ("oddHeader", "oddFooter", "evenHeader", "evenFooter", "firstHeader", "firstFooter"):
        for node in root.iter(_X + tag):
            _replace([node], counts)


def _excel_parts(parts: Parts, counts: dict[str, int]) -> int:
    sheets = _sheets(parts)
    shared = _shared(parts)
    for root in sheets:
        _sheet(root, shared, counts)
    for name, root in parts.items():
        if name.startswith("xl/comments"):
            for comment in root.iter(_X + "comment"):
                _replace(list(comment.iter(_X + "t")), counts)
            for author in root.iter(_X + "author"):
                author.text = "Reviewer"
    _prune(parts)
    return len(sheets)


def excel(data: bytes, fields: set[str]) -> documents.Conversion:
    """Preserve simple formulas and cell styles, including on hidden sheets.

    Raises:
        ValueError: the workbook or the result cannot be verified.
    """
    parts = _load(data, _BOOK)
    counts = dict.fromkeys(fields, 0)
    units = _excel_parts(parts, counts)
    output = _save(parts, counts)
    check = dict.fromkeys(fields, 0)
    _excel_parts(_load(output, _BOOK), check)
    if any(check.values()):
        raise ValueError("Residual matches.")
    return output, units, counts


def operations(root: Path, access: CommandGate) -> list[Operation]:
    """Expose two independent permission classes."""
    return [
        documents.operation(
            root,
            access,
            "xlsx",
            "Remove selected fields locally from all simple XLSX sheets, including hidden"
            " sheets. Write a verified copy.",
            convert=excel,
            report="sheets including hidden ones. Checked stored matches.",
        ),
        documents.operation(
            root,
            access,
            "docx",
            "Remove selected fields locally from a simple DOCX including tables, headers,"
            " footers and notes. Write a verified copy.",
            convert=word,
            report="Word text parts. Checked stored matches.",
        ),
    ]


def _text(node: etree._Element) -> str:
    return "".join(t.text or "" for t in node.iter(_W + "t"))


def _write(node: etree._Element, value: str) -> None:
    runs = list(node.iter(_W + "t"))
    if not runs:
        p = node.find(_W + "p")
        if p is None:
            raise ValueError("Missing paragraph.")
        runs = [etree.SubElement(etree.SubElement(p, _W + "r"), _W + "t")]
    runs[0].text = value
    for run in runs[1:]:
        run.text = ""


def _replace_word(parts: Parts, target: str, value: str) -> None:
    seen = 0
    for root in parts.values():
        for p in root.iter(_W + "p"):
            old = _text(p)
            if target not in old:
                continue
            seen += old.count(target)
            start = old.index(target)
            end = start + len(target)
            i = 0
            for t in p.iter(_W + "t"):
                v = t.text or ""
                if i < end and i + len(v) > start:
                    t.text = v[: max(0, start - i)] + (value if i <= start else "") + v[end - i :]
                    t.set(SPACE, "preserve")
                i += len(v)
    if seen != 1:
        raise ValueError("Need one exact text match.")


def _field(root: etree._Element, action: str, target: str, value: str) -> None:
    rows = [row for row in root.iter(_W + "tr") if len(row.findall(_W + "tc")) == _FORM_COLUMNS]
    found = [row for row in rows if _text(row.findall(_W + "tc")[0]).strip() == target]
    if action == "add":
        if found or not rows or len({r.getparent() for r in rows}) != 1:
            raise ValueError("Need one simple form table.")
        row = deepcopy(rows[-1])
        if any(t.tag in {_W + "sdt", _W + "bookmarkStart", _W + "hyperlink"} for t in row.iter()):
            raise ValueError("Unsupported row.")
        _write(row.findall(_W + "tc")[0], target)
        rows[-1].addnext(row)
    elif len(found) == 1:
        row = found[0]
    else:
        raise ValueError("Need one field.")
    if action == "remove":
        row.getparent().remove(row)
    else:
        _write(row.findall(_W + "tc")[1], value)


def edit_word(data: bytes, changes: list[dict[str, Any]]) -> bytes:
    """Edit exact phrases or two-column form rows, keeping the surrounding styles.

    Raises:
        ValueError: the file lacks a Word body.
    """
    parts = _load(data, _WORD)
    if "word/document.xml" not in parts:
        raise ValueError("Missing document.")
    _word_parts(parts, {})
    for change in changes:
        action = change["action"]
        target = change["target"]
        value = change.get("value", "")
        if action in {"replace", "redact"}:
            _replace_word(parts, target, "[REDACTED]" if action == "redact" else value)
        else:
            _field(parts["word/document.xml"], action, target, value)
    result = _save(parts, {"changes": len(changes)})
    _load(result, _WORD)
    return result


def _select(parts: Parts, name: str) -> etree._Element:
    sheets = _sheets(parts)
    rels = parts.get("xl/_rels/workbook.xml.rels", [])
    targets = {e.get("Id"): e.get("Target") for e in rels}
    for node in parts["xl/workbook.xml"].iter(_X + "sheet"):
        if node.get("name") != name:
            continue
        if not targets and len(sheets) == 1:
            return sheets[0]
        path = targets.get(node.get("{" + NAMESPACES["r"] + "}id"), "")
        part = parts.get(path.lstrip("/") if path.startswith("/") else "xl/" + path)
        if part in sheets:
            return part
    raise ValueError("Missing sheet.")


def _new_cell(sheet: etree._Element, addr: str) -> etree._Element:
    if not re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]{0,6}", addr):
        raise ValueError("Invalid address.")
    col = addr.rstrip(string.digits)
    row = int(addr[len(col) :])
    if (len(col), col) > (3, "XFD") or row > _MAX_ROWS:
        raise ValueError("Outside worksheet.")
    data = sheet.find(_X + "sheetData")
    if data is None:
        raise ValueError("Missing worksheet data.")
    parent = data.find(f"{_X}row[@r='{row}']")
    if parent is None:
        parent = etree.Element(_X + "row", r=str(row))
        data.insert(sum(int(r.get("r")) < row for r in data), parent)
    cell = etree.Element(_X + "c", r=addr)
    parent.insert(
        sum(
            (len(c), c) < (len(col), col)
            for c in (item.get("r").rstrip(string.digits) for item in parent.findall(_X + "c"))
        ),
        cell,
    )
    dim = sheet.find(_X + "dimension")
    if dim is not None:
        sheet.remove(dim)
    return cell


def _change_cell(parts: Parts, change: dict[str, Any]) -> None:
    name, _, addr = change["target"].rpartition("!")
    sheet = _select(parts, name)
    item = _cells(sheet, _shared(parts), set()).get(addr)
    action = change["action"]
    value = change.get("value", "")
    if not item:
        if action != "add":
            raise ValueError("Missing cell.")
        cell = _new_cell(sheet, addr)
    else:
        cell, nodes = item
        if action == "add" and (nodes or cell.find(_X + "f") is not None):
            raise ValueError("Occupied cell.")
    if action == "remove":
        cell.getparent().remove(cell)
    elif action == "clear":
        _clear(cell)
    elif action == "redact":
        _inline(cell, "[REDACTED]")
    elif re.fullmatch(r"-?(?:0|[1-9]\d{0,13})(?:\.\d+)?", value) and cell.get("t", "n") == "n":
        _clear(cell)
        etree.SubElement(cell, _X + "v").text = value
    else:
        _inline(cell, value)


def edit_excel(data: bytes, changes: list[dict[str, Any]]) -> bytes:
    """Edit addressed cells without evaluating user input as formulas."""
    parts = _load(data, _BOOK)
    for change in changes:
        _change_cell(parts, change)
    _prune(parts)
    for sheet in _sheets(parts):
        for f in sheet.iter(_X + "f"):
            for node in f.getparent().findall(_X + "v"):
                f.getparent().remove(node)
    calc = parts["xl/workbook.xml"].find(_X + "calcPr")
    if calc is not None:
        calc.set("fullCalcOnLoad", "1")
    result = _save(parts, {"changes": len(changes)})
    _sheets(_load(result, _BOOK))
    return result
