"""Read-only HTML viewer pages for shared workspace artifacts (markdown, HTML, code).

The pages are written in `contracts/pages.json`, for this server and the Rust program.
Every piece of user content is escaped; shared HTML artifacts render exclusively inside a
sandboxed `<iframe sandbox="" srcdoc="...">` so untrusted scripts or forms cannot run against
the Jarvis web origin or touch cookies.
"""

from __future__ import annotations

import html
import re
from typing import TYPE_CHECKING, Final

from jarvis import contract
from jarvis_host.webchat.artifact_document import RIGHTS

if TYPE_CHECKING:
    from jarvis_host.webchat.artifact_store import ArtifactShare, ViewerIdentity

_PAGES: Final = {name: "\n".join(lines) for name, lines in contract.PAGES["artifact"].items()}
# Both parts end early: a search that ran on to the text's end from each `[` would take minutes.
_LINK_RE = re.compile(r"\[([^\[\]]+)\]\((https?://[^)\s]{1,2048}+)\)")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_NUMBER_STARS_RE = re.compile(r"(?<=[0-9])\*{1,2}(?=[0-9])")  # `2*3` and `2**3`, not emphasis
_ITALIC_RE = re.compile(r"(?<!\*)\*([^*]+)\*(?!\*)")


def _inline_markdown(raw: str) -> str:
    """Render safe inline markdown after HTML-escaping `raw`."""
    escaped = html.escape(raw, quote=True)
    escaped = _INLINE_CODE_RE.sub(lambda m: f"<code>{m.group(1)}</code>", escaped)
    escaped = _NUMBER_STARS_RE.sub(lambda m: "&#42;" * len(m.group()), escaped)
    escaped = _BOLD_RE.sub(lambda m: f"<strong>{m.group(1)}</strong>", escaped)
    escaped = _ITALIC_RE.sub(lambda m: f"<em>{m.group(1)}</em>", escaped)
    return _LINK_RE.sub(
        lambda m: f'<a href="{m.group(2)}" rel="noopener noreferrer">{m.group(1)}</a>',
        escaped,
    )


_LIST_ITEM_RE = re.compile(r"^(?:(\d{1,9})[.)]|[-+*])\s+(.*)$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_TABLE_SEPARATOR_RE = re.compile(r":?-+:?")
_TABLE_PIPE_RE = re.compile(r"(?<!\\)\|")


def _table_cells(line: str) -> list[str]:
    cells = _TABLE_PIPE_RE.split(line.removeprefix("|"))
    if not cells[-1].strip():
        cells.pop()
    return [cell.strip().replace(r"\|", "|") for cell in cells]


def _table_row(cells: list[str], aligns: list[str], *, header: bool = False) -> str:
    tag = "th" if header else "td"
    scope = ' scope="col"' if header else ""
    fields = []
    # Only the cells a row has: one for every column would let a small text fill the memory.
    for cell, align in zip(cells, aligns, strict=False):
        alignment = f' class="text-{align}"' if align else ""
        fields.append(f"<{tag}{scope}{alignment}>{_inline_markdown(cell)}</{tag}>")
    return f"<tr>{''.join(fields)}</tr>"


def _table_alignment(separator: str) -> str:
    if separator.startswith(":"):
        return "center" if separator.endswith(":") else "start"
    return "end" if separator.endswith(":") else ""


def _render_paragraph_or_table(line: str, lines: list[str], index: int, out: list[str]) -> int:
    headers = _table_cells(line) if _TABLE_PIPE_RE.search(line) else []
    delimiters = _table_cells(lines[index].strip()) if headers and index < len(lines) else []
    if (
        not delimiters
        or len(headers) != len(delimiters)
        or not all(_TABLE_SEPARATOR_RE.fullmatch(cell) for cell in delimiters)
    ):
        out.append(f"<p>{_inline_markdown(line)}</p>")
        return index

    aligns = [_table_alignment(cell) for cell in delimiters]
    out.extend(
        (
            '<div class="artifact-table"><table>',
            "<thead>",
            _table_row(headers, aligns, header=True),
            "</thead><tbody>",
        )
    )
    index += 1
    while index < len(lines):
        row = lines[index].strip()
        if (
            not _TABLE_PIPE_RE.search(row)
            or row.startswith(("#", "```"))
            or _LIST_ITEM_RE.match(row)
        ):
            break
        out.append(_table_row(_table_cells(row), aligns))
        index += 1
    out.append("</tbody></table></div>")
    return index


def _render_code_block(lines: list[str], index: int, out: list[str]) -> int:
    start = index
    while index < len(lines) and not lines[index].strip().startswith("```"):
        index += 1
    code = "\n".join(lines[start:index])
    out.append(f"<pre><code>{html.escape(code)}</code></pre>")
    return index + 1


def render_markdown_html(text: str) -> str:
    """Render headings, flat lists, pipe tables, fenced code and inline Markdown as safe HTML."""
    out: list[str] = []
    lines = text.splitlines()
    index = 0
    list_tag = ""
    while index < len(lines):
        stripped = lines[index].strip()
        index += 1
        item = _LIST_ITEM_RE.fullmatch(stripped)
        if item:
            tag = "ol" if item[1] else "ul"
            if tag != list_tag:
                if list_tag:
                    out.append(f"</{list_tag}>")
                start = f' start="{int(item[1])}"' if item[1] and int(item[1]) != 1 else ""
                out.append(f"<{tag}{start}>")
                list_tag = tag
            out.append(f"<li>{_inline_markdown(item[2])}</li>")
            continue
        if list_tag:
            out.append(f"</{list_tag}>")
            list_tag = ""
        if not stripped:
            continue
        if stripped.startswith("```"):
            index = _render_code_block(lines, index, out)
        elif heading := _HEADING_RE.fullmatch(stripped):
            level = min(6, len(heading[1]) + 1)
            out.append(f"<h{level}>{_inline_markdown(heading[2])}</h{level}>")
        else:
            index = _render_paragraph_or_table(stripped, lines, index, out)
    if list_tag:
        out.append(f"</{list_tag}>")
    return "\n".join(out)


def _page_shell(title: str, body: str, *, header_right: str = "") -> bytes:
    safe_title = html.escape(title or _PAGES["untitled"])
    page = _PAGES["page"].format(title=safe_title, body=body, right=header_right)
    return page.encode("utf-8")


def document_address(share: ArtifactShare) -> str:
    """Give the address of a shared HTML artifact's own document."""
    return f"/a/{share.id}/document"


def _who(viewer: ViewerIdentity) -> str:
    return html.escape(viewer.email or viewer.discord_id or viewer.name)


def render_artifact_page(
    share: ArtifactShare,
    *,
    kind: str,
    content: str,
    viewer: ViewerIdentity | None = None,
) -> bytes:
    """Render a read-only viewer page for markdown, code, or HTML in a frame of its own address."""
    label = share.title or share.path.rsplit("/", 1)[-1]
    title = html.escape(label)
    shown = render_markdown_html(content) if kind == "markdown" else html.escape(content)
    right = ""
    if viewer is not None:
        right = _PAGES["visitor"].format(who=_who(viewer), id=html.escape(share.id))
    body = _PAGES["artifact"].format(
        title=title,
        path=html.escape(share.path),
        kind=html.escape(kind),
        content=_PAGES.get(kind, _PAGES["code"]).format(
            title=title, content=shown, rights=RIGHTS, address=document_address(share)
        ),
    )
    return _page_shell(label, body, header_right=right)


def render_signin_gate(
    artifact_id: str,
    *,
    google: bool,
    discord: bool,
    viewer: ViewerIdentity | None = None,
) -> bytes:
    """Render the isolated view-only sign-in gate for a whitelisted artifact."""
    safe_id = html.escape(artifact_id)
    names = [name for name, has in (("google", google), ("discord", discord)) if has]
    unavailable = "" if names else _PAGES["unavailable"]
    notice = _PAGES["signed_out"]
    if viewer is not None:
        names.append("switch")
        notice = _PAGES["signed_in"].format(who=_who(viewer))
    actions = " ".join(_PAGES[name].format(id=safe_id) for name in names)
    body = _PAGES["gate"].format(
        notice=notice,
        unavailable=unavailable,
        actions=_PAGES["actions"].format(actions=actions) if actions else "",
    )
    return _page_shell(_PAGES["gate_title"], body)
