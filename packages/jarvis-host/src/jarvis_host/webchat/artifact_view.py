"""Read-only HTML viewer pages for shared workspace artifacts (markdown, HTML, code).

Every piece of user content is escaped; shared HTML artifacts render exclusively inside a
sandboxed `<iframe sandbox="" srcdoc="...">` so untrusted scripts or forms cannot run against
the Jarvis web origin or touch cookies.
"""

from __future__ import annotations

import html
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from jarvis_host.webchat.artifact_store import ArtifactShare, ViewerIdentity

# Both parts end early: a search that ran on to the text's end from each `[` would take minutes.
_LINK_RE = re.compile(r"\[([^\[\]]+)\]\((https?://[^)\s]{1,4096})\)")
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
    safe_title = html.escape(title or "Artifact")
    page = (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '  <meta name="color-scheme" content="light dark">\n'
        f"  <title>{safe_title} · Jarvis Artifact</title>\n"
        '  <link rel="icon" href="/mark.svg" type="image/svg+xml">\n'
        '  <script src="/theme.js"></script>\n'
        '  <link rel="stylesheet" href="/chat.css">\n'
        "</head>\n"
        "<body>\n"
        '  <div class="doc-shell">\n'
        '    <header class="doc-bar">\n'
        '      <span class="brand"><span class="wordmark" translate="no">Jarvis</span>'
        "Artifact</span>\n"
        f"      {header_right}\n"
        "    </header>\n"
        '    <main class="document" tabindex="-1">\n'
        f"{body}\n"
        "    </main>\n"
        "  </div>\n"
        "</body>\n"
        "</html>\n"
    )
    return page.encode("utf-8")


def render_artifact_page(
    share: ArtifactShare,
    *,
    kind: str,
    content: str,
    viewer: ViewerIdentity | None = None,
) -> bytes:
    """Render a read-only viewer page for markdown, sandboxed HTML, or code."""
    label = share.title or share.path.rsplit("/", 1)[-1]
    safe_title = html.escape(label)
    safe_path = html.escape(share.path)
    safe_kind = html.escape(kind)
    if kind == "markdown":
        rendered = f'<article class="artifact-markdown">{render_markdown_html(content)}</article>'
    elif kind == "html":
        escaped_doc = html.escape(content, quote=True)
        rendered = (
            f'<iframe title="{safe_title}" class="artifact-frame" '
            f'sandbox="" srcdoc="{escaped_doc}"></iframe>'
        )
    else:
        rendered = f'<pre class="artifact-code"><code>{html.escape(content)}</code></pre>'
    right = ""
    if viewer is not None:
        who = html.escape(viewer.email or viewer.discord_id or viewer.name)
        target = html.escape(share.id, quote=True)
        right = (
            f'<form method="post" action="/artifact-auth/logout?artifact={target}">'
            f'<span class="version-note">{who} · View only</span> '
            '<button type="submit" class="plain">Sign out</button></form>'
        )
    body = (
        f"<h1>{safe_title}</h1>\n"
        f'<p class="version-note">{safe_path} · {safe_kind} · Read-only view</p>\n'
        f"{rendered}"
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
    safe_id = html.escape(artifact_id, quote=True)
    buttons: list[str] = []
    if google:
        buttons.append(
            f'<a class="primary" href="/artifact-auth/google/start?artifact={safe_id}">'
            "Sign in with Google</a>"
        )
    if discord:
        buttons.append(
            f'<a class="primary" href="/artifact-auth/discord/start?artifact={safe_id}">'
            "Sign in with Discord</a>"
        )
    providers_available = bool(buttons)
    if viewer is not None:
        who = html.escape(viewer.email or viewer.discord_id or viewer.name)
        notice = (
            f'<p class="artifact-gate-notice">Signed in as <strong>{who}</strong>'
            ", which is not on this artifact's "
            "share list.</p>"
        )
        buttons.append(
            f'<form method="post" action="/artifact-auth/logout?artifact={safe_id}">'
            '<button type="submit" class="artifact-gate-switch">'
            "Sign out and try another account</button></form>"
        )
    else:
        notice = (
            "<p>This shared artifact is restricted to specific people. Sign in below to view it. "
            "This sign-in is view-only and separate from Jarvis chat access.</p>"
        )
    actions = " ".join(buttons)
    unavailable = "" if providers_available else "<p>No sign-in provider is configured.</p>"
    action_group = f'<div class="artifact-gate-actions">{actions}</div>' if actions else ""
    body = f"<h1>Sign in to view artifact</h1>\n{notice}\n{unavailable}{action_group}"
    return _page_shell("Sign in to view artifact", body)
