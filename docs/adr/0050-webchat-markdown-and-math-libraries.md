# ADR: Parse web chat replies with markdown-it and typeset their math with KaTeX

**Status:** accepted
**Date:** 2026-12-09

## Context and problem statement

The web chat drew replies with a hand-written Markdown parser and a hand-written LaTeX renderer
(`webchat-ui/src/markdown/`). An audit of real replies and fixtures on 2026-12-09 found 17 parser
defects and 3 math defects. Among them:

- a code block inside a numbered step ended the list, and copying it gave indented code that would
  not run;
- `## Learning C#` lost its `#`;
- `$50k-$80k` was read as math;
- `$n$` was not;
- footnotes, entities and `<sub>`/`<sup>` showed raw;
- `\binom`, `\vec`, aligned equations and stretchy brackets drew wrong.

Each fix to a hand-written parser meets the next corner of CommonMark. The page runs under a strict
Content-Security-Policy (`default-src 'self'`): no inline script, no injected HTML, no `data:` fonts.

## Considered options

1. markdown-it (MIT) for parsing, with the chat's own rules added as plugins, its tokens turned into the
   existing reply tree; KaTeX (MIT) for math, rendering DOM nodes itself.
2. Keep fixing the hand-written parser and renderer.
3. A Markdown-to-HTML library with a sanitiser, the HTML injected into the page.

## Decision outcome

Chosen option: 1, because both libraries follow the standards the model writes to (CommonMark, GitHub
tables, LaTeX). They also keep the renderer's safety: markdown-it runs with raw HTML off, and its tokens
become React nodes, never an HTML string. KaTeX runs with `trust: false`, so `\href` and
`\includegraphics` stay off, and it builds DOM nodes, which the CSP allows.

What changes:

- `parse.ts` keeps its exports and reply tree.
- The chat's own rules are plugins: money is never math, a few HTML tags are allowed, footnotes,
  `<details>`, lyric sections, and pipes inside code in tables.
- KaTeX is its own script, `chat-katex.js`. It is fetched the first time a reply holds math; until it
  arrives, the formula shows as its source.
- KaTeX's fonts ship as woff2 files beside the page. Both the backend's asset list (`server.py`) and the
  static site's list (`tools/webchat_site.py`) name them.

## Consequences

- **Good:** list items keep their code, paragraphs and nested lists; escapes, entities, footnotes and
  `1)` lists work as in CommonMark; math is typeset properly. Tests pin every defect the audit found.
- **Bad:** the main script grows by 47 KB gzipped (241 to 289 KB). KaTeX adds 87 KB gzipped of script
  and up to 260 KB of fonts, but only for replies with math. Two more dependencies (and their small
  dependencies: entities, linkify-it, mdurl, punycode.js, uc.micro) are to be kept up to date.

## Related

- ADR [0046](0046-browser-chat-profiles.md): the browser chat this renders for
- `webchat-ui/src/markdown/parse.ts`, `webchat-ui/src/markdown/math.tsx`, `webchat-ui/src/markdown/lyrics.ts`
- `packages/jarvis-host/src/jarvis_host/webchat/server.py`, `tools/webchat_site.py`, `docs/web-chat.md`
