"""Redact supported Office XML parts without running Office or evaluating formulas."""

from __future__ import annotations

import re
import string
import zlib
from copy import deepcopy
from dataclasses import dataclass
from io import BytesIO
from typing import TYPE_CHECKING, Any, Protocol
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from lxml import etree  # ty: ignore[missing-module-member] - native extension

from jarvis import contract
from jarvis.client import documents, sought
from jarvis.client.document_create import NAMESPACES, SPACE
from jarvis.client.forms import MARKER
from jarvis.client.sought import Sought, beside_label

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from jarvis.operations import Operation

_W = "{" + NAMESPACES["w"] + "}"
_X = "{" + NAMESPACES["x"] + "}"
_MAX_PARTS = 256
_MAX_SPAN = 32768
_FORM_COLUMNS = 2
_MAX_ROWS = 1048576
_TALLEST = 1000
_MAX_MERGED = 100_000
_EXACT = 1e15
_PHRASE = 3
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
    "pict",
}
_STORY = r"word/(?:document|header\d+|footer\d+|footnotes|endnotes|comments)\.xml"
_FORMULAS = frozenset({"f", "formula", "formula1", "formula2", "definedName"})
# The codes for the place and font of a sheet's header.
_CODES = re.compile(r'&(?:[A-Za-z]|[0-9]{1,3}|"[^"]*")')
_TYPED_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]{0,13})(?:\.[0-9]+)?")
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


@dataclass
class _Piece:
    """A run's text, or what stands between two: a tab, line break or hyphen has its own element."""

    node: Any
    stands: str | None = None

    @property
    def text(self) -> str:
        """What a reader sees of it."""
        return self.stands if self.stands is not None else self.node.text or ""


_STANDS = {"tab": "\t", "ptab": "\t", "br": "\n", "cr": "\n", "noBreakHyphen": "-"}


def _pieces(node: Any) -> list[_Piece]:  # ruff: ignore[any-type] - lxml gives its nodes no type
    """Return the text below a node in order. Outside of a run, `w:tab` sets where tabs stop."""
    pieces = []
    for one in node.iter(_W + "t", *(_W + tag for tag in _STANDS)):
        name = one.tag.removeprefix(_W)
        if name == "t":
            pieces.append(_Piece(one))
        elif one.getparent().tag == _W + "r":
            pieces.append(_Piece(one, _STANDS[name]))
    return pieces


def _rewrite(pieces: list[_Piece], spans: list[sought.Span], value: str) -> None:
    """Put `value` in the first run of each span and keep the runs with their formatting."""
    offset = 0
    waiting: set[int] = set()  # spans that began where no text of its own is
    for piece in pieces:
        text, end = piece.text, offset + len(piece.text)
        for n, (start, stop) in reversed(list(enumerate(spans))):
            if start >= end or stop <= offset:
                continue
            if piece.stands is not None:
                if start >= offset:
                    waiting.add(n)
                continue
            begins = start >= offset or n in waiting
            waiting.discard(n)
            text = text[: max(0, start - offset)] + value * begins + text[max(0, stop - offset) :]
        if piece.stands is None and text != piece.text:
            piece.node.text = text
            if text != text.strip():
                piece.node.set(SPACE, "preserve")
        offset = end


def _mask(pieces: list[_Piece], fields: Sought, near: str = "") -> bool:
    text = "".join(piece.text for piece in pieces)
    if len(text) > _MAX_SPAN:
        raise ValueError("Text span too long.")
    spans = fields.spans(text, near)
    whole = len(spans) == 1 and not (text[: spans[0][0]] + text[spans[0][1] :]).strip()
    _rewrite(pieces, spans, "" if whole else MARKER)
    return bool(spans)


class _Hidden(Protocol):
    """A search in the places a reader does not see at once."""

    def __call__(self, text: str, *, written: bool) -> list[sought.Span]:
        """Return where it is; `written` tells that people write there."""
        ...


def _phrase(target: str) -> _Hidden:
    """Return the search for a phrase, only where people write."""

    def find(text: str, *, written: bool) -> list[sought.Span]:
        return sought.phrase(text, target) if written else []

    return find


def _masked(text: str, spans: list[sought.Span]) -> str:
    for start, end in reversed(spans):
        text = text[:start] + MARKER + text[end:]
    return text


def _quoted(text: str, spans: list[sought.Span], *, formulas: bool) -> list[sought.Span]:
    quoted = [span for span in spans if text.count('"', 0, span[0]) % 2]
    if quoted != spans and not formulas:
        raise ValueError("Formula.")
    return quoted


def _conceal_values(node: Any, ext: str, hidden: _Hidden, *, fixed: bool) -> bool:  # ruff: ignore[any-type] - lxml gives its nodes no type
    places = contract.DOCUMENT["written"][ext].get(etree.QName(node).localname, ())
    changed = False
    for key, value in node.attrib.items():
        if spans := hidden(value, written=etree.QName(key).localname in places):
            if fixed or node.tag == _X + "sheet":
                raise ValueError("It cannot be masked there.")
            node.set(key, _masked(value, spans))
            changed = True
    return changed


def _conceal(parts: Parts, ext: str, hidden: _Hidden, *, formulas: bool = False) -> bool:
    """Mask it in every attribute and in the text that belongs to no paragraph or cell.

    A sheet's name cannot hold the mask, and formulas go by it, so such a file is refused.
    `formulas`: a formula may hold it outside of quotes, where it is no phrase.

    Raises:
        ValueError: it cannot be taken out of there.
    """
    changed = False
    for path, root in parts.items():
        if hidden(path, written=False):
            raise ValueError("A part is called so.")
        fixed = path.endswith(".rels") or path == "[Content_Types].xml"
        shown = {_X + "v", _W + "t"} if re.fullmatch(_STORY, path) else {_X + "v"}
        for node in root.iter():
            if (node.tail or "").strip() or any(
                hidden(uri, written=False) for uri in node.nsmap.values()
            ):
                raise ValueError("Loose text or an unknown namespace.")
            changed |= _conceal_values(node, ext, hidden, fixed=fixed)
            if not node.text or node.tag in shown:
                continue
            spans = hidden(node.text, written=True)
            if etree.QName(node).localname in _FORMULAS:
                spans = _quoted(node.text, spans, formulas=formulas)
            if spans:
                node.text = _masked(node.text, spans)
                changed = True
    return changed


def _own(node: Any, name: str) -> Iterator[Any]:  # ruff: ignore[any-type] - lxml gives its nodes no type
    """Yield the rows or cells of a node, also those in a content control, not of a table in it."""
    for child in node:
        if child.tag == _W + name:
            yield child
        elif child.tag not in {_W + "tbl", _W + "p"}:
            yield from _own(child, name)


def _table(table: Any) -> dict[Any, str]:  # ruff: ignore[any-type] - lxml gives its nodes no type
    """Return the field that a label tells of each cell of a table."""
    nodes, cells = [], []
    above: dict[int, str] = {}
    for row, line in enumerate(_own(table, "tr")):
        column = 0
        for node in _own(line, "tc"):
            span = node.find(f"{_W}tcPr/{_W}gridSpan")
            wide = int(span.get(_W + "val", "1")) if span is not None else 1
            end = column + min(max(wide, 1), 1024)
            merge = node.find(f"{_W}tcPr/{_W}vMerge")
            goes_on = merge is not None and merge.get(_W + "val") != "restart"
            # A cell that goes on from the row above says what that one says.
            text = above.get(column, "") if goes_on else _text(node)
            above[column] = text
            nodes.append(node)
            cells.append(sought.Cell(row, column, end, text))
            column = end
    found = zip(nodes, sought.told(cells, serial=False), strict=True)
    return {node: one.name for node, one in found if one}


def _named(root: Any) -> dict[Any, str]:  # ruff: ignore[any-type] - lxml gives its nodes no type
    """Return the field that a label tells of each paragraph, in the cell or paragraph before it."""
    cells: dict[Any, str] = {}
    for table in root.iter(_W + "tbl"):
        cells |= _table(table)
    named = {}
    for p in root.iter(_W + "p"):
        texts = (_text(other) for other in p.itersiblings(_W + "p", preceding=True))
        before = sought.label(next((text for text in texts if text.strip()), ""))
        named[p] = cells.get(next(p.iterancestors(_W + "tc"), None), "") or before
    return named


def _unshown(root: Any, fields: Sought) -> None:  # ruff: ignore[any-type] - lxml gives its nodes no type
    """Take out the date behind a date picker, written otherwise than the one it shows.

    Raises:
        ValueError: a digit or `@` is written as the number of its sign in a font.
    """
    if "date_of_birth" in fields.counts:
        for node in root.iter(_W + "date"):
            node.attrib.pop(_W + "fullDate", None)
    for node in root.iter(_W + "sym"):
        font, code = node.get(_W + "font", "").lower(), node.get(_W + "char", "")
        # The fonts of pictures have others in these places.
        if re.fullmatch(r"(?i)[0-9a-f]*(?:3[0-9]|40)", code) and not re.search(r"dings|bats", font):
            raise ValueError("A sign that no search reads.")


def _word_parts(parts: Parts, fields: Sought, *, labels: bool = False) -> int:
    """Take the fields out of what a reader sees.

    `labels` also reads the tables, which can only be done before anything is taken out of them.

    Raises:
        ValueError: it holds something that would have to be read otherwise.
    """
    stories = [root for name, root in parts.items() if re.fullmatch(_STORY, name)]
    for root in stories:
        if any(n.tag in {_W + t for t in _BLOCKED} for n in root.iter()):
            raise ValueError("Unsupported Word revision, field or object.")
        if any(next(t.iterancestors(_W + "p"), None) is None for t in root.iter(_W + "t")):
            raise ValueError("Text outside of a paragraph.")
        named = _named(root) if labels else {}
        for p in root.iter(_W + "p"):
            _mask(_pieces(p), fields, named.get(p, ""))
        if fields.counts:
            _unshown(root, fields)
        # Whoever made a change or a comment is told by name.
        for node in root.iter():
            if _W + "author" in node.attrib:
                node.set(_W + "author", "Reviewer")
                node.attrib.pop(_W + "initials", None)
    return len(stories)


def word(data: bytes, fields: set[str]) -> documents.Conversion:
    """Process all supported Word stories and verify the redacted text.

    Raises:
        ValueError: a package or selected field cannot be verified.
    """
    parts = _load(data, _WORD)
    if "word/document.xml" not in parts:
        raise ValueError("Missing document.")
    return _redact(parts, _word_parts, "docx", _WORD, fields)


def _redact(
    parts: Parts, process: Callable[..., int], ext: str, pattern: str, fields: set[str]
) -> documents.Conversion:
    found = Sought(dict.fromkeys(fields, 0))
    units = process(parts, found, labels=True)
    process(parts, found)  # what a label told, where nothing names it
    _conceal(parts, ext, found.unseen)
    output = _save(parts, found.counts)
    saved, check = _load(output, pattern), found.again()
    process(saved, check)
    left = _conceal(saved, ext, check.unseen)
    if left or any(check.counts.values()):
        raise ValueError("Residual matches.")
    return output, units, found.counts


def _cells(
    root: etree._Element, shared: list[Any], used: set[int]
) -> dict[str, tuple[Any, list[Any]]]:
    result = {}
    for cell in root.iter(_X + "c"):
        addr = cell.get("r", "")
        if not re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]{0,6}", addr) or addr in result:
            raise ValueError("Missing or duplicate cell coordinate.")
        kind = cell.get("t")
        if cell.find(_X + "is") is not None and kind != "inlineStr":
            raise ValueError("Two values in a cell.")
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


def _number(column: str) -> int:
    number = 0
    for letter in column:
        number = number * 26 + ord(letter) - ord("A") + 1
    return number


def _said(cell: etree._Element, nodes: list[Any]) -> str:
    text = "".join(n.text or "" for n in nodes)
    # A long number may be written with an exponent or a point.
    if cell.get("t", "n") == "n" and {*text.upper()} & {"E", "."}:
        value = float(text)
        if value.is_integer() and abs(value) < _EXACT:
            return str(int(value))
    return text


def _sheet_labels(root: etree._Element, cells: dict[str, Any]) -> dict[str, sought.Told]:
    """Return what the labels of a sheet tell of its cells.

    Raises:
        ValueError: they are merged over too many rows.
    """
    merges = {}
    for merge in root.iter(_X + "mergeCell"):
        first, _, last = merge.get("ref", "").partition(":")
        column = last.rstrip(string.digits)
        merges[first] = int(last[len(column) :]), _number(column) + 1
    listed, more = [], []
    for addr, (cell, nodes) in cells.items():
        column = addr.rstrip(string.digits)
        row, start = int(addr[len(column) :]), _number(column)
        text = "=" if cell.find(_X + "f") is not None else _said(cell, nodes)
        bottom, end = merges.get(addr, (row, start + 1))
        listed.append(sought.Cell(row, start, end, text))
        if bottom > row and sought.label(text):  # it stands beside each of its rows
            if len(more) > _MAX_MERGED:
                raise ValueError("Table too large.")
            lines = range(row + 1, min(bottom, row + _TALLEST) + 1)
            more.extend(sought.Cell(line, start, end, text) for line in lines)
    told = sought.told([*listed, *more], serial=True)
    return {addr: one for addr, one in zip(cells, told, strict=False) if one}


def _formula(
    cell: etree._Element, nodes: list[Any], fields: Sought, near: sought.Told | None
) -> None:
    formula = cell.find(_X + "f")
    expression = formula.text or ""
    if '"' in expression or "[" in expression or fields.unseen(expression, written=True):
        raise ValueError("Formula literal or external reference.")
    if near and near.below and near.name in fields.counts:
        raise ValueError("Computed sensitive column.")
    said = _said(cell, nodes)
    if cell.get("t") == "str" or fields.is_day(said) or fields.unseen(said, written=True):
        for node in nodes:
            cell.remove(node)


def _headers(root: etree._Element, fields: Sought) -> None:
    for tag in ("oddHeader", "oddFooter", "evenHeader", "evenFooter", "firstHeader", "firstFooter"):
        for node in root.iter(_X + tag):
            said, start = "", 0
            text = node.text or ""
            for begin, end in [*(m.span() for m in _CODES.finditer(text)), (len(text),) * 2]:
                words = etree.Element("value")
                words.text = text[start:begin]
                _mask([_Piece(words)], fields)
                said += (words.text or "") + text[begin:end]
                start = end
            node.text = said


def _sheet(root: etree._Element, shared: list[Any], fields: Sought, *, labels: bool) -> None:
    cells = _cells(root, shared, set())
    told = _sheet_labels(root, cells) if labels else {}
    for addr, (cell, nodes) in cells.items():
        near = told.get(addr)
        if cell.find(_X + "f") is not None:
            _formula(cell, nodes, fields, near)
            continue
        text = _said(cell, nodes)
        if not text:
            continue
        numeric = cell.get("t", "n") in {"n", "b", "e"}
        if near is None and numeric and fields.is_day(text):
            near = sought.Told("date_of_birth", below=True)
        name = near.name if near and near.name in fields.counts else ""
        if near and name and (near.below or numeric or beside_label(name, text)[0]):
            fields.cleared(name, text)
            _clear(cell)
        elif not numeric or (text.isascii() and text.isdigit()):  # not the digits behind a point
            # Change a single reference without changing every use of a shared string.
            copy = etree.Element("value")
            copy.text = text
            if _mask([_Piece(copy)], fields, name):
                _inline(cell, copy.text or "")
    _headers(root, fields)


def _excel_parts(parts: Parts, fields: Sought, *, labels: bool = False) -> int:
    sheets = _sheets(parts)
    shared = _shared(parts)
    for root in sheets:
        _sheet(root, shared, fields, labels=labels)
    for name, root in parts.items():
        if name.startswith("xl/comments"):
            for comment in root.iter(_X + "comment"):
                _mask([_Piece(t) for t in comment.iter(_X + "t")], fields)
            for author in root.iter(_X + "author"):
                author.text = "Reviewer"
    _prune(parts)
    return len(sheets)


def excel(data: bytes, fields: set[str]) -> documents.Conversion:
    """Preserve simple formulas and cell styles, including on hidden sheets."""
    return _redact(_load(data, _BOOK), _excel_parts, "xlsx", _BOOK, fields)


def operations(root: Path, access: documents.Workspace) -> list[Operation]:
    """Expose two independent permission classes."""
    return [
        documents.operation(
            root,
            access,
            "xlsx",
            "Remove selected fields locally from all simple XLSX sheets, including hidden"
            " sheets. Write a verified copy.",
            convert=excel,
            report=contract.TEXTS["document"]["excel"],
        ),
        documents.operation(
            root,
            access,
            "docx",
            "Remove selected fields locally from a simple DOCX including tables, headers,"
            " footers and notes. Write a verified copy.",
            convert=word,
            report=contract.TEXTS["document"]["word"],
        ),
    ]


def _text(node: Any) -> str:  # ruff: ignore[any-type] - lxml gives its nodes no type
    return "".join(piece.text for piece in _pieces(node))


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
            _rewrite(_pieces(p), [(start, start + len(target))], value)
    if seen != 1:
        raise ValueError("Need one exact text match.")


def _still(parts: Parts, target: str) -> bool:
    """Tell whether it stands there once more, with other spaces or marks without width."""
    paragraphs = (p for root in parts.values() for p in root.iter(_W + "p"))
    return any(sought.phrase(_text(p), target) for p in paragraphs)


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
    _word_parts(parts, Sought({}))
    for change in changes:
        action = change["action"]
        target = change["target"]
        value = change.get("value", "")
        if action in {"replace", "redact"}:
            _replace_word(parts, target, MARKER if action == "redact" else value)
            if action == "redact":
                if _still(parts, target):
                    raise ValueError("Need one exact text match.")
                _conceal(parts, "docx", _phrase(target), formulas=True)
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


def _hide(parts: Parts, old: str) -> None:
    """Take what a cell said out of filters, lists of choices and the like, if no cell says it."""
    if len(old) < _PHRASE or _TYPED_NUMBER.fullmatch(old):
        return
    shared = _shared(parts)
    cells = (one for sheet in _sheets(parts) for one in _cells(sheet, shared, set()).values())
    if not any(old in _said(*one) for one in cells):
        _prune(parts)
        _conceal(parts, "xlsx", _phrase(old), formulas=True)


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
        old = _said(*item) if item else ""
        _inline(cell, MARKER)
        _hide(parts, old)
    elif _TYPED_NUMBER.fullmatch(value) and cell.get("t", "n") == "n":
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
