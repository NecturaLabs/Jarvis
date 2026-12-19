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

_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^*]+)\*(?!\*)")


def _inline_markdown(raw: str) -> str:
    """Render safe inline markdown after HTML-escaping `raw`."""
    escaped = html.escape(raw, quote=True)
    escaped = _INLINE_CODE_RE.sub(lambda m: f"<code>{m.group(1)}</code>", escaped)
    escaped = _BOLD_RE.sub(lambda m: f"<strong>{m.group(1)}</strong>", escaped)
    escaped = _ITALIC_RE.sub(lambda m: f"<em>{m.group(1)}</em>", escaped)
    return _LINK_RE.sub(
        lambda m: f'<a href="{m.group(2)}" rel="noopener noreferrer">{m.group(1)}</a>',
        escaped,
    )


def _render_block_line(stripped: str, out: list[str], *, in_list: bool) -> bool:
    """Render one non-code markdown line; return updated `in_list` state."""
    if not stripped:
        if in_list:
            out.append("</ul>")
        return False
    if heading := re.match(r"^(#{1,6})\s+(.*)$", stripped):
        if in_list:
            out.append("</ul>")
        level = len(heading.group(1))
        out.append(f"<h{level}>{_inline_markdown(heading.group(2))}</h{level}>")
        return False
    if stripped.startswith(("- ", "* ")):
        if not in_list:
            out.append("<ul>")
        out.append(f"<li>{_inline_markdown(stripped[2:])}</li>")
        return True
    if in_list:
        out.append("</ul>")
    out.append(f"<p>{_inline_markdown(stripped)}</p>")
    return False


def render_markdown_html(text: str) -> str:
    """Convert Markdown `text` to escaped, script-free HTML for the read-only viewer."""
    out: list[str] = []
    in_code = False
    code_lines: list[str] = []
    in_list = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            if in_list:
                out.append("</ul>")
                in_list = False
            if in_code:
                out.append(f"<pre><code>{html.escape(chr(10).join(code_lines))}</code></pre>")
                code_lines = []
            in_code = not in_code
        elif in_code:
            code_lines.append(line)
        else:
            in_list = _render_block_line(line.strip(), out, in_list=in_list)
    if in_code:
        out.append(f"<pre><code>{html.escape(chr(10).join(code_lines))}</code></pre>")
    if in_list:
        out.append("</ul>")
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
        '      <span class="brand"><img src="/mark.svg" alt="" width="28" height="28">'
        '<span translate="no">Jarvis Artifact</span></span>\n'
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
    if viewer is not None:
        who = html.escape(viewer.email or viewer.discord_id or viewer.name)
        notice = (
            f"<p>Signed in as <strong>{who}</strong>, which is not on this artifact's "
            "share list.</p>"
            f'<form method="post" action="/artifact-auth/logout?artifact={safe_id}">'
            '<button type="submit" class="plain">Sign out and try another account</button></form>'
        )
    else:
        notice = (
            "<p>This shared artifact is restricted to specific people. Sign in below to view it. "
            "This sign-in is view-only and separate from Jarvis chat access.</p>"
        )
    actions = " ".join(buttons) if buttons else "<p>No sign-in provider is configured.</p>"
    body = f'<h1>Sign in to view artifact</h1>\n{notice}\n<p class="doc-foot">{actions}</p>'
    return _page_shell("Sign in to view artifact", body)
