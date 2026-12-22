import MarkdownIt from "markdown-it";
import type { StateBlock, StateInline, Token } from "markdown-it";
import { fenceLyrics } from "./lyrics";

/* Replies are parsed by markdown-it (CommonMark + GFM tables and strikethrough) into a small AST that
   the React renderer draws. Raw HTML is never rendered: only the tags named in SAFE_TAGS, <br>,
   <kbd> and <details> become nodes, everything else stays text. Remote images become link chips. */

export type InlineNode =
  | { type: "text"; value: string }
  | { type: "br" }
  | { type: "code"; value: string; color?: string }
  | { type: "kbd"; value: string }
  | { type: "math"; value: string }
  | { type: "strong"; children: InlineNode[] }
  | { type: "em"; children: InlineNode[] }
  | { type: "del"; children: InlineNode[] }
  | { type: "sup" | "sub" | "mark" | "ins"; children: InlineNode[] }
  | { type: "footnoteRef"; n: number }
  | { type: "link"; href: string; title?: string; isImageRef?: boolean; children: InlineNode[] };

export interface ListItemNode {
  task: boolean | null;
  /** The item's first paragraph, shown beside its marker (empty when the item opens with another block). */
  inlines: InlineNode[];
  /** Everything after that paragraph: more paragraphs, code, quotes, tables and nested lists. */
  blocks: BlockNode[];
}

export interface ListNode {
  type: "list";
  ordered: boolean;
  start: number;
  items: ListItemNode[];
}

export type CalloutTone = "info" | "tip" | "warn" | "danger";

export interface FootnoteItem {
  n: number;
  blocks: BlockNode[];
}

export type BlockNode =
  | { type: "heading"; level: 1 | 2 | 3 | 4 | 5 | 6; inlines: InlineNode[] }
  | { type: "paragraph"; inlines: InlineNode[] }
  | { type: "code"; lang: string; meta?: string; value: string }
  | {
      type: "table";
      headers: InlineNode[][];
      rawHeaders: string[];
      aligns: ("left" | "center" | "right")[];
      rows: InlineNode[][][];
      rawRows: string[][];
    }
  | { type: "callout"; tone: CalloutTone; title: string; blocks: BlockNode[] }
  | { type: "blockquote"; blocks: BlockNode[] }
  | { type: "details"; summary: InlineNode[]; blocks: BlockNode[]; open?: boolean }
  | ListNode
  | { type: "hr" }
  | { type: "math"; value: string }
  | { type: "footnotes"; items: FootnoteItem[] };

export interface ExtractedSource {
  href: string;
  host: string;
  /** A Markdown image reference: listed for completeness, not a cited source. */
  image?: boolean;
}

export interface ParsedReply {
  blocks: BlockNode[];
  sources: ExtractedSource[];
  completeTail: boolean;
}

interface ParseEnv {
  [key: string | symbol]: unknown;
  footnoteDefs?: Map<string, string>;
  footnoteOrder?: string[];
  unclosed?: boolean;
  depth?: number;
}

const HEX_COLOR_RE = /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/;

function detectInlineColor(code: string): string | undefined {
  const trimmed = code.trim();
  return HEX_COLOR_RE.test(trimmed) ? trimmed : undefined;
}

function safeHref(raw: string): string | null {
  try {
    const url = new URL(raw.trim());
    if (url.protocol === "https:" || url.protocol === "http:") return url.href;
  } catch {
    // Reject invalid or unsafe protocols (javascript:, data:, vbscript:, etc.)
  }
  return null;
}

function hostLabel(href: string): string {
  try {
    return new URL(href).hostname.replace(/^www\./, "");
  } catch {
    return href;
  }
}

function shortUrl(href: string): string {
  const pretty = href.replace(/^https?:\/\//i, "").replace(/\/$/, "");
  return pretty.length > 52 ? `${pretty.slice(0, 49)}…` : pretty;
}

export function inlinePlainText(nodes: InlineNode[]): string {
  let out = "";
  for (const node of nodes) {
    switch (node.type) {
      case "text":
      case "code":
      case "kbd":
      case "math":
        out += node.value;
        break;
      case "br":
        out += " ";
        break;
      case "footnoteRef":
        out += `[${node.n}]`;
        break;
      default:
        out += inlinePlainText(node.children);
        break;
    }
  }
  return out.replace(/\s+/g, " ").trim();
}

/* --- Inline math ------------------------------------------------------------------- */

function looksLikeInlineMath(expr: string): boolean {
  if (!expr || expr.includes("\n")) return false;
  // Never misparse currency amounts ($5, $1,200.50, $50k) or price ranges ($5-$10).
  if (/^\d[\d,.\s]*(?:[kKmMbBtT]|bn|mn)?\s*[-–—]?$/.test(expr)) return false;
  if (/^\d[\d,.]*\s+(?:to|and|or|per|for|in|at|of|from)\b/i.test(expr)) return false;
  // Explicit LaTeX command or script operator is almost always math.
  if (/\\[a-zA-Z]+/.test(expr)) return true;
  if (/[_^]/.test(expr) && /[A-Za-z0-9]/.test(expr)) return true;
  // Reject prose sentences between two dollar signs (e.g. "$5 per month or $10").
  if (/\b[a-z]{3,}\s+[a-z]{3,}\b/i.test(expr)) return false;
  // Equations, inequalities, arithmetic expressions with variables, or function calls like f(x), O(n).
  if (/[=+\-*/<>≤≥≠≈±×·÷]/.test(expr) && /[A-Za-z0-9]/.test(expr)) return true;
  if (/^[A-Za-z]\([A-Za-z0-9,\s.+\-*/^_]+\)$/.test(expr)) return true;
  // A lone variable or a short term: $n$, $x'$, $2n$, $k_1$ (the subscript case is caught above).
  if (/^\d*[A-Za-z]'*$/.test(expr)) return true;
  return false;
}

/** `$…$`, `$$…$$` and `\(…\)` inside a line. A closing `$` needs a non-space before it and no digit
    after it (Pandoc's rule), so prices such as "$5 and $10" or "$50k-$80k" stay text. */
function mathInlineRule(state: StateInline, silent: boolean): boolean {
  const src = state.src;
  const pos = state.pos;
  const ch = src[pos];
  if (ch === "\\" && src[pos + 1] === "(") {
    const end = src.indexOf("\\)", pos + 2);
    if (end <= pos + 2) return false;
    const expr = src.slice(pos + 2, end).trim();
    if (!expr || expr.includes("\n")) return false;
    if (!silent) state.push("math_inline", "math", 0).content = expr;
    state.pos = end + 2;
    return true;
  }
  if (ch !== "$") return false;
  if (src[pos + 1] === "$") {
    const end = src.indexOf("$$", pos + 2);
    if (end <= pos + 2) return false;
    const expr = src.slice(pos + 2, end).trim();
    if (!expr || /\n\s*\n/.test(expr)) return false;
    if (!silent) state.push("math_inline", "math", 0).content = expr;
    state.pos = end + 2;
    return true;
  }
  const next = src[pos + 1];
  if (!next || /\s/.test(next)) return false;
  if (pos > 0 && /[\p{L}\p{N}]/u.test(src[pos - 1])) return false;
  let end = pos + 1;
  for (;;) {
    end = src.indexOf("$", end);
    if (end === -1) return false;
    if (src[end - 1] === "\\") {
      end++;
      continue;
    }
    if (!/\s/.test(src[end - 1]) && !/\d/.test(src[end + 1] ?? "")) break;
    end++;
  }
  const expr = src.slice(pos + 1, end);
  if (/(^|[^\\])\$/.test(expr) || !looksLikeInlineMath(expr)) return false;
  if (!silent) state.push("math_inline", "math", 0).content = expr;
  state.pos = end + 1;
  return true;
}

/** `2*3*4` is multiplication and `2**3` a power, never emphasis. */
function digitStarRule(state: StateInline, silent: boolean): boolean {
  const { pos, src } = state;
  const stars = /^\*{1,2}(?=\d)/.exec(src.slice(pos, pos + 3))?.[0];
  if (!stars || !/\d/.test(src[pos - 1] ?? "")) return false;
  if (!silent) state.pending += stars;
  state.pos += stars.length;
  return true;
}

/* --- The few HTML tags a reply may use ------------------------------------------- */

const SAFE_TAGS: Record<string, string> = {
  sup: "sup",
  sub: "sub",
  mark: "mark",
  u: "ins",
  ins: "ins",
  s: "del",
  del: "del",
  strike: "del",
  b: "strong",
  strong: "strong",
  i: "em",
  em: "em",
  small: "",
};

function safeHtmlRule(state: StateInline, silent: boolean): boolean {
  const src = state.src;
  const pos = state.pos;
  if (src[pos] !== "<") return false;
  const rest = src.slice(pos, pos + 96);
  const br = /^<br\s*\/?>/i.exec(rest);
  if (br) {
    if (!silent) state.push("hardbreak", "br", 0);
    state.pos += br[0].length;
    return true;
  }
  const kbd = /^<kbd>([^<>\n]{1,32})<\/kbd>/i.exec(rest);
  if (kbd && kbd[1].trim()) {
    if (!silent) state.push("kbd", "kbd", 0).content = kbd[1].trim();
    state.pos += kbd[0].length;
    return true;
  }
  const tag = /^<(\/?)([a-z]+)>/i.exec(rest);
  if (!tag) return false;
  const name = tag[2].toLowerCase();
  if (!(name in SAFE_TAGS)) return false;
  const open = ((state as unknown as { safeOpen?: Record<string, number> }).safeOpen ??= {});
  if (tag[1]) {
    if (!open[name]) return false;
    if (!silent) {
      open[name]--;
      state.push("safe_close", name, -1).info = SAFE_TAGS[name];
    }
  } else {
    if (!src.toLowerCase().includes(`</${name}>`, pos + tag[0].length)) return false;
    if (!silent) {
      open[name] = (open[name] ?? 0) + 1;
      state.push("safe_open", name, 1).info = SAFE_TAGS[name];
    }
  }
  state.pos += tag[0].length;
  return true;
}

/* --- Footnotes: `[^1]` references and `[^1]: text` definitions ------------------ */

function footnoteDefRule(state: StateBlock, startLine: number, endLine: number, silent: boolean): boolean {
  const start = state.bMarks[startLine] + state.tShift[startLine];
  const first = state.src.slice(start, state.eMarks[startLine]);
  const m = /^\[\^([^\]\s]+)\]:[ \t]*(.*)$/.exec(first);
  if (!m || state.sCount[startLine] - state.blkIndent >= 4) return false;
  if (silent) return true;
  const lines = [m[2]];
  let next = startLine + 1;
  for (; next < endLine; next++) {
    const text = state.src.slice(state.bMarks[next] + state.tShift[next], state.eMarks[next]);
    if (state.isEmpty(next)) {
      const after = state.skipEmptyLines(next);
      if (after < endLine && state.sCount[after] - state.blkIndent >= 2) {
        lines.push("");
        next = after - 1;
        continue;
      }
      break;
    }
    if (/^\[\^[^\]\s]+\]:/.test(text)) break;
    lines.push(text);
  }
  const env = state.env as ParseEnv;
  const defs = (env.footnoteDefs ??= new Map());
  const label = m[1].toLowerCase();
  if (!defs.has(label)) defs.set(label, lines.join("\n"));
  state.line = next;
  return true;
}

function footnoteRefRule(state: StateInline, silent: boolean): boolean {
  if (state.src[state.pos] !== "[" || state.src[state.pos + 1] !== "^") return false;
  const m = /^\[\^([^\]\s]+)\]/.exec(state.src.slice(state.pos, state.pos + 64));
  const env = state.env as ParseEnv;
  const label = m?.[1].toLowerCase();
  if (!m || !label || !env.footnoteDefs?.has(label)) return false;
  if (!silent) {
    const order = (env.footnoteOrder ??= []);
    if (!order.includes(label)) order.push(label);
    state.push("footnote_ref", "sup", 0).content = label;
  }
  state.pos += m[0].length;
  return true;
}

/* --- Display math and <details> blocks -------------------------------------------- */

function lineAt(state: StateBlock, line: number): string {
  return state.src.slice(state.bMarks[line] + state.tShift[line], state.eMarks[line]);
}

function mathBlockRule(state: StateBlock, startLine: number, endLine: number, silent: boolean): boolean {
  if (state.sCount[startLine] - state.blkIndent >= 4) return false;
  const first = lineAt(state, startLine).trimEnd();
  const open = first.startsWith("$$") ? "$$" : first.startsWith("\\[") ? "\\[" : "";
  if (!open) return false;
  const close = open === "$$" ? "$$" : "\\]";
  const rest = first.slice(open.length);
  if (rest.endsWith(close) && rest.length > close.length) {
    const value = rest.slice(0, -close.length).trim();
    if (!value || value.includes(close)) return false;
    if (silent) return true;
    const token = state.push("math_block", "math", 0);
    token.content = value;
    token.map = [startLine, startLine + 1];
    state.line = startLine + 1;
    return true;
  }
  if (rest.includes(close)) return false; // `$$x$$ and more` is inline math inside a paragraph
  if (silent) return true;
  const parts = [rest];
  let next = startLine + 1;
  let closed = false;
  for (; next < endLine; next++) {
    if (state.sCount[next] < state.blkIndent && !state.isEmpty(next)) break;
    const text = lineAt(state, next).trimEnd();
    if (text.endsWith(close)) {
      parts.push(text.slice(0, -close.length));
      closed = true;
      next++;
      break;
    }
    parts.push(text);
  }
  if (!closed) (state.env as ParseEnv).unclosed = true;
  const token = state.push("math_block", "math", 0);
  token.content = parts.join("\n").trim();
  token.map = [startLine, next];
  state.line = next;
  return true;
}

/* `<details>` alone on its line, or with its `<summary>…</summary>` on the same line. */
const DETAILS_OPEN = /^<details(\s+open)?\s*>\s*(<summary>.*<\/summary>)?$/i;
const DETAILS_CLOSE = /^<\/details>$/i;

function detailsRule(state: StateBlock, startLine: number, endLine: number, silent: boolean): boolean {
  if (state.sCount[startLine] - state.blkIndent >= 4) return false;
  const opener = DETAILS_OPEN.exec(lineAt(state, startLine).trim());
  const env = state.env as ParseEnv;
  if (!opener || (env.depth ?? 0) >= 3) return false;
  if (silent) return true;
  let next = startLine + 1;
  let nested = 0;
  let endIdx = -1;
  for (; next < endLine; next++) {
    const text = lineAt(state, next).trim();
    if (DETAILS_OPEN.test(text)) nested++;
    else if (DETAILS_CLOSE.test(text)) {
      if (nested === 0) {
        endIdx = next;
        break;
      }
      nested--;
    }
  }
  const contentEnd = endIdx === -1 ? endLine : endIdx;
  if (endIdx === -1) env.unclosed = true;
  let bodyStart = state.skipEmptyLines(startLine + 1);
  let summary = "Details";
  const summaryLine = opener[2] ?? (bodyStart < contentEnd ? lineAt(state, bodyStart).trim() : "");
  const summaryMatch = /^<summary>(.*?)<\/summary>$/i.exec(summaryLine);
  if (summaryMatch) {
    summary = summaryMatch[1].trim() || "Details";
    if (!opener[2]) bodyStart++;
  }
  const openToken = state.push("details_open", "details", 1);
  openToken.meta = { summary, open: Boolean(opener[1]) };
  openToken.map = [startLine, contentEnd];
  const oldParent = state.parentType;
  const oldMax = state.lineMax;
  state.parentType = "details";
  state.lineMax = contentEnd;
  env.depth = (env.depth ?? 0) + 1;
  state.md.block.tokenize(state, bodyStart, contentEnd);
  env.depth--;
  state.parentType = oldParent;
  state.lineMax = oldMax;
  state.push("details_close", "details", -1);
  state.line = endIdx === -1 ? contentEnd : endIdx + 1;
  return true;
}

/* --- The parser instance ----------------------------------------------------------- */

const md = new MarkdownIt({ html: false, linkify: true, breaks: true, typographer: false, maxNesting: 20 });
md.linkify.set({ fuzzyLink: false, fuzzyEmail: false, fuzzyIP: false });
md.disable("code"); // four-space indents are accidents in chat replies, not code blocks
md.block.ruler.before("fence", "math_block", mathBlockRule, {
  alt: ["paragraph", "reference", "blockquote", "list"],
});
md.block.ruler.before("fence", "details", detailsRule, {
  alt: ["paragraph", "reference", "blockquote", "list"],
});
md.block.ruler.before("reference", "footnote_def", footnoteDefRule, { alt: ["paragraph", "reference"] });
md.inline.ruler.before("escape", "math_inline", mathInlineRule);
md.inline.ruler.before("emphasis", "digit_star", digitStarRule);
md.inline.ruler.before("autolink", "safe_html", safeHtmlRule);
md.inline.ruler.before("link", "footnote_ref", footnoteRefRule);

/* --- Source clean-up the model commonly needs ----------------------------------- */

const FENCE_LINE = /^\s*(?:>\s*)*(`{3,}|~{3,})/;
const TABLE_DELIMITER = /^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$/;

/** Escape `|` inside inline code in table rows: models write `a | b` in a cell and mean one cell. */
function escapeCodePipes(row: string): string {
  let out = "";
  let i = 0;
  while (i < row.length) {
    if (row[i] === "`") {
      let ticks = 1;
      while (row[i + ticks] === "`") ticks++;
      const marker = "`".repeat(ticks);
      const end = row.indexOf(marker, i + ticks);
      if (end !== -1) {
        out += marker + row.slice(i + ticks, end).replace(/(^|[^\\])\|/g, "$1\\|") + marker;
        i = end + ticks;
        continue;
      }
    }
    if (row[i] === "\\" && i + 1 < row.length) {
      out += row.slice(i, i + 2);
      i += 2;
      continue;
    }
    out += row[i];
    i++;
  }
  return out;
}

function normalizeSource(text: string): string {
  const lines = text.split("\n");
  let fence: string | null = null;
  for (let i = 0; i < lines.length; i++) {
    const fenceMatch = FENCE_LINE.exec(lines[i]);
    if (fence) {
      if (fenceMatch && fenceMatch[1][0] === fence[0] && fenceMatch[1].length >= fence.length) fence = null;
      continue;
    }
    if (fenceMatch) {
      fence = fenceMatch[1];
      continue;
    }
    // "• item" lines are a list, as models mean them.
    lines[i] = lines[i].replace(/^(\s*)[•◦▪]\s+/, "$1- ");
    if (lines[i].includes("|") && i + 1 < lines.length && TABLE_DELIMITER.test(lines[i + 1]) && lines[i + 1].includes("|")) {
      lines[i] = escapeCodePipes(lines[i]);
      let row = i + 2;
      while (row < lines.length && lines[row].trim() && lines[row].includes("|")) {
        lines[row] = escapeCodePipes(lines[row]);
        row++;
      }
      i = row - 1;
    }
  }
  return outsideFences(lines, fenceLyrics).join("\n");
}

/** Apply `rewrite` to each run of lines outside code fences. */
function outsideFences(lines: string[], rewrite: (run: string[]) => string[]): string[] {
  const out: string[] = [];
  let run: string[] = [];
  let fence: string | null = null;
  for (const line of lines) {
    const fenceMatch = FENCE_LINE.exec(line);
    if (fence) {
      out.push(line);
      if (fenceMatch && fenceMatch[1][0] === fence[0] && fenceMatch[1].length >= fence.length) fence = null;
      continue;
    }
    if (fenceMatch) {
      out.push(...rewrite(run), line);
      run = [];
      fence = fenceMatch[1];
      continue;
    }
    run.push(line);
  }
  out.push(...rewrite(run));
  return out;
}

/* --- Tokens to AST ----------------------------------------------------------------- */

type SourceMap = Map<string, ExtractedSource>;

function addSource(sources: SourceMap | null, href: string, image = false) {
  if (!sources) return;
  const known = sources.get(href);
  if (!known) sources.set(href, image ? { href, host: hostLabel(href), image } : { href, host: hostLabel(href) });
  else if (known.image && !image) delete known.image;
}

interface InlineFrame {
  kind: "root" | "strong" | "em" | "del" | "sup" | "sub" | "mark" | "ins" | "link" | "unwrap";
  children: InlineNode[];
  href?: string | null;
  title?: string;
  short?: boolean;
  tag?: string;
}

function pushText(target: InlineNode[], value: string) {
  if (!value) return;
  const last = target[target.length - 1];
  if (last?.type === "text") last.value += value;
  else target.push({ type: "text", value });
}

function closeFrame(frame: InlineFrame, sources: SourceMap | null): InlineNode[] {
  switch (frame.kind) {
    case "strong":
    case "em":
    case "del":
    case "sup":
    case "sub":
    case "mark":
    case "ins":
      return frame.children.length ? [{ type: frame.kind, children: frame.children }] : [];
    case "link": {
      if (!frame.href) return frame.children;
      addSource(sources, frame.href);
      const children = frame.short ? [{ type: "text" as const, value: shortUrl(frame.href) }] : frame.children;
      return [{ type: "link", href: frame.href, ...(frame.title ? { title: frame.title } : {}), children }];
    }
    default:
      return frame.children;
  }
}

function convertInline(tokens: Token[] | null, sources: SourceMap | null, env: ParseEnv): InlineNode[] {
  const stack: InlineFrame[] = [{ kind: "root", children: [] }];
  const top = () => stack[stack.length - 1];
  const append = (nodes: InlineNode[]) => {
    for (const node of nodes) {
      if (node.type === "text") pushText(top().children, node.value);
      else top().children.push(node);
    }
  };
  const close = (kind: InlineFrame["kind"], tag?: string) => {
    const idx = stack.findLastIndex((f) => f.kind === kind && (tag === undefined || f.tag === tag));
    if (idx <= 0) return;
    while (stack.length > idx) {
      const frame = stack.pop() as InlineFrame;
      append(closeFrame(frame, sources));
    }
  };
  for (const token of tokens ?? []) {
    switch (token.type) {
      case "text":
        pushText(top().children, token.content);
        break;
      case "softbreak":
      case "hardbreak":
        top().children.push({ type: "br" });
        break;
      case "code_inline": {
        const color = detectInlineColor(token.content);
        top().children.push(color ? { type: "code", value: token.content, color } : { type: "code", value: token.content });
        break;
      }
      case "math_inline":
        top().children.push({ type: "math", value: token.content });
        break;
      case "kbd":
        top().children.push({ type: "kbd", value: token.content });
        break;
      case "footnote_ref": {
        const n = (env.footnoteOrder ?? []).indexOf(token.content) + 1;
        top().children.push({ type: "footnoteRef", n });
        break;
      }
      case "strong_open":
      case "em_open":
      case "s_open":
        stack.push({ kind: token.type === "s_open" ? "del" : (token.type.slice(0, -5) as "strong" | "em"), children: [] });
        break;
      case "strong_close":
      case "em_close":
      case "s_close":
        close(token.type === "s_close" ? "del" : (token.type.slice(0, -6) as "strong" | "em"));
        break;
      case "safe_open": {
        const kind = (token.info || "unwrap") as InlineFrame["kind"];
        stack.push({ kind, tag: token.tag, children: [] });
        break;
      }
      case "safe_close":
        close((token.info || "unwrap") as InlineFrame["kind"], token.tag);
        break;
      case "link_open": {
        const raw = token.attrGet("href");
        const href = typeof raw === "string" ? safeHref(raw) : null;
        const title = token.attrGet("title");
        stack.push({
          kind: "link",
          href,
          title: typeof title === "string" && title ? title : undefined,
          short: token.markup === "linkify" || token.markup === "autolink",
          children: [],
        });
        break;
      }
      case "link_close":
        close("link");
        break;
      case "image": {
        const raw = token.attrGet("src");
        const href = typeof raw === "string" ? safeHref(raw) : null;
        const alt = inlinePlainText(convertInline(token.children, null, env)) || token.content;
        if (href) {
          addSource(sources, href, true);
          const title = token.attrGet("title");
          top().children.push({
            type: "link",
            href,
            ...(typeof title === "string" && title ? { title } : {}),
            isImageRef: true,
            children: [{ type: "text", value: alt || hostLabel(href) }],
          });
        } else if (alt) {
          pushText(top().children, alt);
        }
        break;
      }
      default:
        if (token.content) pushText(top().children, token.content);
        break;
    }
  }
  while (stack.length > 1) {
    const frame = stack.pop() as InlineFrame;
    // An unclosed frame (mid-stream) keeps its words without the half-finished wrapper.
    append(frame.kind === "link" ? frame.children : closeFrame(frame, sources));
  }
  return stack[0].children;
}

function matchingClose(tokens: Token[], openIdx: number): number {
  let depth = 0;
  for (let i = openIdx; i < tokens.length; i++) {
    depth += tokens[i].nesting;
    if (depth === 0) return i;
  }
  return tokens.length - 1;
}

const CALLOUT_TONES: Record<string, { title: string; tone: CalloutTone }> = {
  note: { title: "Note", tone: "info" },
  tip: { title: "Tip", tone: "tip" },
  important: { title: "Important", tone: "info" },
  warning: { title: "Warning", tone: "warn" },
  caution: { title: "Caution", tone: "danger" },
  "rule of thumb": { title: "Rule of thumb", tone: "tip" },
  summary: { title: "Summary", tone: "info" },
};

function parseInlineSource(text: string, sources: SourceMap | null, env: ParseEnv): InlineNode[] {
  const tokens = md.parseInline(text, env);
  return convertInline(tokens[0]?.children ?? null, sources, env);
}

/** A quote opening with `[!NOTE]` or `**Tip:**` is a callout. */
function asCallout(tokens: Token[], start: number, end: number, ctx: Ctx): BlockNode | null {
  if (tokens[start]?.type !== "paragraph_open") return null;
  const raw = tokens[start + 1]?.content ?? "";
  const gh = /^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\][ \t]*([\s\S]*)$/i.exec(raw);
  const bold = gh
    ? null
    : /^\*\*(Note|Tip|Important|Warning|Caution|Rule of thumb|Summary):?\*\*:?[ \t]+([\s\S]+)$/i.exec(raw);
  const match = gh ?? bold;
  if (!match) return null;
  const spec = CALLOUT_TONES[match[1].toLowerCase()] ?? CALLOUT_TONES.note;
  const body = match[2].replace(/^\n+/, "");
  const lead: BlockNode[] = body.trim() ? [{ type: "paragraph", inlines: parseInlineSource(body, ctx.sources, ctx.env) }] : [];
  const rest = convertBlocks(tokens, matchingClose(tokens, start) + 1, end, ctx);
  return { type: "callout", tone: spec.tone, title: gh ? spec.title : match[1], blocks: [...lead, ...rest] };
}

interface Ctx {
  sources: SourceMap;
  env: ParseEnv;
  lines: string[];
}

function fenceClosed(token: Token, ctx: Ctx): boolean {
  const map = token.map;
  if (!map || map[1] - map[0] < 2) return false;
  const last = (ctx.lines[map[1] - 1] ?? "").replace(/^(?:\s*>)*/, "").trim();
  const char = token.markup[0];
  return last.length >= token.markup.length && [...last].every((c) => c === char);
}

function convertListItem(tokens: Token[], start: number, end: number, ctx: Ctx): ListItemNode {
  let inlines: InlineNode[] = [];
  let from = start;
  if (tokens[start]?.type === "paragraph_open") {
    inlines = convertInline(tokens[start + 1]?.children ?? null, ctx.sources, ctx.env);
    from = matchingClose(tokens, start) + 1;
  }
  let task: boolean | null = null;
  const first = inlines[0];
  if (first?.type === "text") {
    const m = /^\[([ xX])\](?:\s+|$)/.exec(first.value);
    if (m) {
      task = m[1].toLowerCase() === "x";
      first.value = first.value.slice(m[0].length);
      if (!first.value) inlines.shift();
    }
  }
  return { task, inlines, blocks: convertBlocks(tokens, from, end, ctx) };
}

function cellAlign(token: Token): "left" | "center" | "right" {
  const style = String(token.attrGet("style") ?? "");
  if (style.includes("center")) return "center";
  if (style.includes("right")) return "right";
  return "left";
}

function convertTable(tokens: Token[], start: number, end: number, ctx: Ctx): BlockNode {
  const headers: InlineNode[][] = [];
  const rawHeaders: string[] = [];
  const aligns: ("left" | "center" | "right")[] = [];
  const rows: InlineNode[][][] = [];
  const rawRows: string[][] = [];
  let row: InlineNode[][] | null = null;
  let rawRow: string[] | null = null;
  for (let i = start; i < end; i++) {
    const token = tokens[i];
    if (token.type === "tr_open") {
      row = [];
      rawRow = [];
    } else if (token.type === "th_open" || token.type === "td_open") {
      const inline = tokens[i + 1];
      const cell = inline?.type === "inline" ? convertInline(inline.children, ctx.sources, ctx.env) : [];
      const raw = inline?.type === "inline" ? inline.content : "";
      if (token.type === "th_open") {
        headers.push(cell);
        rawHeaders.push(raw);
        aligns.push(cellAlign(token));
      } else {
        row?.push(cell);
        rawRow?.push(raw);
      }
    } else if (token.type === "tr_close" && row && rawRow && row.length) {
      rows.push(row);
      rawRows.push(rawRow);
      row = null;
      rawRow = null;
    }
  }
  return { type: "table", headers, rawHeaders, aligns, rows, rawRows };
}

function convertBlocks(tokens: Token[], start: number, end: number, ctx: Ctx): BlockNode[] {
  const blocks: BlockNode[] = [];
  let i = start;
  while (i < end) {
    const token = tokens[i];
    const close = token.nesting === 1 ? matchingClose(tokens, i) : i;
    switch (token.type) {
      case "paragraph_open":
        blocks.push({
          type: "paragraph",
          inlines: convertInline(tokens[i + 1]?.children ?? null, ctx.sources, ctx.env),
        });
        break;
      case "heading_open": {
        const level = Math.min(6, Math.max(1, Number(token.tag.slice(1)) || 1)) as 1 | 2 | 3 | 4 | 5 | 6;
        blocks.push({ type: "heading", level, inlines: convertInline(tokens[i + 1]?.children ?? null, ctx.sources, ctx.env) });
        break;
      }
      case "fence": {
        const info = token.info.trim();
        const space = info.search(/\s/);
        const lang = space === -1 ? info : info.slice(0, space);
        const meta = space === -1 ? "" : info.slice(space).trim();
        if (!fenceClosed(token, ctx)) ctx.env.unclosed = true;
        blocks.push({
          type: "code",
          lang,
          ...(meta ? { meta } : {}),
          value: token.content.replace(/\n$/, ""),
        });
        break;
      }
      case "math_block":
        blocks.push({ type: "math", value: token.content });
        break;
      case "hr":
        blocks.push({ type: "hr" });
        break;
      case "bullet_list_open":
      case "ordered_list_open": {
        const items: ListItemNode[] = [];
        for (let j = i + 1; j < close; j++) {
          if (tokens[j].type !== "list_item_open") continue;
          const itemClose = matchingClose(tokens, j);
          items.push(convertListItem(tokens, j + 1, itemClose, ctx));
          j = itemClose;
        }
        const startAttr = Number(token.attrGet("start") ?? 1);
        blocks.push({
          type: "list",
          ordered: token.type === "ordered_list_open",
          start: Number.isFinite(startAttr) ? startAttr : 1,
          items,
        });
        break;
      }
      case "blockquote_open": {
        const callout = asCallout(tokens, i + 1, close, ctx);
        blocks.push(callout ?? { type: "blockquote", blocks: convertBlocks(tokens, i + 1, close, ctx) });
        break;
      }
      case "table_open":
        blocks.push(convertTable(tokens, i + 1, close, ctx));
        break;
      case "details_open": {
        const meta = (token.meta ?? {}) as { summary?: string; open?: boolean };
        blocks.push({
          type: "details",
          summary: parseInlineSource(meta.summary ?? "Details", ctx.sources, ctx.env),
          blocks: convertBlocks(tokens, i + 1, close, ctx),
          open: Boolean(meta.open),
        });
        break;
      }
      default:
        break;
    }
    i = close + 1;
  }
  return blocks;
}

function footnoteBlock(ctx: Ctx): BlockNode | null {
  const defs = ctx.env.footnoteDefs;
  if (!defs?.size) return null;
  const order = [...(ctx.env.footnoteOrder ?? [])];
  for (const label of defs.keys()) if (!order.includes(label)) order.push(label);
  const items = order.map((label, idx) => {
    const tokens = md.parse(defs.get(label) ?? "", { ...ctx.env, footnoteDefs: undefined });
    return { n: idx + 1, blocks: convertBlocks(tokens, 0, tokens.length, ctx) };
  });
  return { type: "footnotes", items };
}

export function parseInlines(input: string, sources: Map<string, ExtractedSource> | null = null): InlineNode[] {
  return parseInlineSource(String(input || ""), sources, {});
}

export function parseReply(content: string): ParsedReply {
  const sources: SourceMap = new Map();
  const normalized = normalizeSource(String(content || "").replace(/\r\n?/g, "\n"));
  const env: ParseEnv = {};
  const tokens = md.parse(normalized, env);
  const ctx: Ctx = { sources, env, lines: normalized.split("\n") };
  const blocks = convertBlocks(tokens, 0, tokens.length, ctx);
  const notes = footnoteBlock(ctx);
  if (notes) blocks.push(notes);
  const lastType = blocks.at(-1)?.type;
  const completeTail =
    !env.unclosed &&
    (/\n[ \t]*\n[ \t]*$/.test(normalized) ||
      lastType === "code" ||
      lastType === "math" ||
      lastType === "details");
  return { blocks, sources: Array.from(sources.values()), completeTail };
}
