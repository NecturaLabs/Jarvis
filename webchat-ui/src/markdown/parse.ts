export type InlineNode =
  | { type: "text"; value: string }
  | { type: "br" }
  | { type: "code"; value: string; color?: string }
  | { type: "kbd"; value: string }
  | { type: "math"; value: string }
  | { type: "strong"; children: InlineNode[] }
  | { type: "em"; children: InlineNode[] }
  | { type: "del"; children: InlineNode[] }
  | { type: "link"; href: string; title?: string; isImageRef?: boolean; children: InlineNode[] };

export interface ListItemNode {
  task: boolean | null;
  inlines: InlineNode[];
  children: ListNode[];
}

export interface ListNode {
  type: "list";
  ordered: boolean;
  start: number;
  items: ListItemNode[];
}

export type CalloutTone = "info" | "tip" | "warn" | "danger";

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
  | { type: "math"; value: string };

export interface ExtractedSource {
  href: string;
  host: string;
}

export interface ParsedReply {
  blocks: BlockNode[];
  sources: ExtractedSource[];
  completeTail: boolean;
}

const HEX_COLOR_RE = /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/;

function detectInlineColor(code: string): string | undefined {
  const trimmed = code.trim();
  if (HEX_COLOR_RE.test(trimmed)) return trimmed;
  return undefined;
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

function parseLinkDestination(rawInner: string): { href: string | null; title?: string } {
  const trimmed = rawInner.trim();
  if (!trimmed) return { href: null };

  let urlPart = trimmed;
  let title: string | undefined;

  if (trimmed.startsWith("<")) {
    const closeAngle = trimmed.indexOf(">");
    if (closeAngle !== -1) {
      urlPart = trimmed.slice(1, closeAngle).trim();
      const rest = trimmed.slice(closeAngle + 1).trim();
      const tm = rest.match(/^(?:"([^"]*)"|'([^']*)'|\(([^)]*)\))$/);
      if (tm) title = (tm[1] ?? tm[2] ?? tm[3] ?? "").trim() || undefined;
    }
  } else {
    const titleMatch = trimmed.match(/^(\S+)\s+(?:"([^"]*)"|'([^']*)'|\(([^)]*)\))$/);
    if (titleMatch) {
      urlPart = titleMatch[1];
      title = (titleMatch[2] ?? titleMatch[3] ?? titleMatch[4] ?? "").trim() || undefined;
    }
  }

  return { href: safeHref(urlPart), title };
}

function hostLabel(href: string): string {
  try {
    return new URL(href).hostname.replace(/^www\./, "");
  } catch {
    return href;
  }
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
      case "strong":
      case "em":
      case "del":
      case "link":
        out += inlinePlainText(node.children);
        break;
    }
  }
  return out.replace(/\s+/g, " ").trim();
}

function findBalancedParen(str: string, openIdx: number): number {
  let depth = 0;
  let quote: string | null = null;
  for (let i = openIdx; i < str.length; i++) {
    const ch = str[i];
    if (ch === "\\") {
      i++;
      continue;
    }
    if (quote) {
      if (ch === quote) quote = null;
      else if (ch === "\n") return -1;
      continue;
    }
    if ((ch === '"' || ch === "'") && i > openIdx && /\s/.test(str[i - 1])) {
      quote = ch;
      continue;
    }
    if (ch === "(") depth++;
    else if (ch === ")") {
      depth--;
      if (depth === 0) return i;
    } else if (ch === "\n") {
      return -1;
    }
  }
  return -1;
}

function findBalancedBracket(str: string, openIdx: number): number {
  let bDepth = 0;
  for (let j = openIdx; j < str.length; j++) {
    if (str[j] === "\\") {
      j++;
      continue;
    }
    if (str[j] === "[") bDepth++;
    else if (str[j] === "]") {
      bDepth--;
      if (bDepth === 0) return j;
    } else if (str[j] === "\n") break;
  }
  return -1;
}

function findMatchingDelim(str: string, start: number, delim: string): number {
  let i = start;
  while (i <= str.length - delim.length) {
    if (str[i] === "\\") {
      i += 2;
      continue;
    }
    if (str[i] === "`") {
      let ticks = 1;
      while (str[i + ticks] === "`") ticks++;
      const closeTick = str.indexOf("`".repeat(ticks), i + ticks);
      if (closeTick !== -1) {
        i = closeTick + ticks;
        continue;
      }
    }
    if (str.startsWith(delim, i) && i > start && !/\s/.test(str[i - 1])) {
      return i;
    }
    i++;
  }
  return -1;
}

function looksLikeInlineMath(expr: string): boolean {
  if (!expr || expr.includes("\n")) return false;
  // Never misparse currency amounts ($5, $1,200.50) or price ranges ($5-$10, $5–$10).
  if (/^\d[\d,.\s]*[-–—]?$/.test(expr)) return false;
  if (/^\d[\d,.]*\s+(?:to|and|or|per|for|in|at|of|from)\b/i.test(expr)) return false;
  // Explicit LaTeX command or script operator is almost always math.
  if (/\\[a-zA-Z]+/.test(expr)) return true;
  if (/[_^]/.test(expr) && /[A-Za-z0-9]/.test(expr)) return true;
  // Reject prose sentences between two dollar signs (e.g. "$5 per month or $10").
  if (/\b[a-z]{3,}\s+[a-z]{3,}\b/i.test(expr)) return false;
  // Equations, inequalities, arithmetic expressions with variables, or function calls like f(x), O(n).
  if (/[=+\-*/<>≤≥≠≈±×·÷]/.test(expr) && /[A-Za-z0-9]/.test(expr)) return true;
  if (/^[A-Za-z]\([A-Za-z0-9,\s.+\-*/^_]+\)$/.test(expr)) return true;
  return false;
}

export function parseInlines(
  input: string,
  sources: Map<string, ExtractedSource> | null = null,
  depth = 0,
): InlineNode[] {
  const str = String(input || "");
  if (depth > 6) return [{ type: "text", value: str }];
  const out: InlineNode[] = [];
  let buf = "";
  const flush = () => {
    if (buf) {
      out.push({ type: "text", value: buf });
      buf = "";
    }
  };

  let i = 0;
  while (i < str.length) {
    const ch = str[i];

    if (ch === "\n") {
      flush();
      out.push({ type: "br" });
      i++;
      continue;
    }

    // Inline LaTeX math: \( ... \) — checked before backslash-escape handling.
    if (ch === "\\" && str[i + 1] === "(") {
      const end = str.indexOf("\\)", i + 2);
      if (end !== -1 && end > i + 2) {
        const expr = str.slice(i + 2, end).trim();
        if (expr && !expr.includes("\n")) {
          flush();
          out.push({ type: "math", value: expr });
          i = end + 2;
          continue;
        }
      }
    }

    if (ch === "\\" && i + 1 < str.length && /[\\`*_{}[\]()#+\-.!~|>]/.test(str[i + 1])) {
      buf += str[i + 1];
      i += 2;
      continue;
    }

    if (ch === "`") {
      let ticks = 1;
      while (str[i + ticks] === "`") ticks++;
      const marker = "`".repeat(ticks);
      const end = str.indexOf(marker, i + ticks);
      if (end !== -1 && !str.slice(i + ticks, end).includes("\n")) {
        flush();
        let inner = str.slice(i + ticks, end);
        if (ticks > 1 && inner.startsWith(" ") && inner.endsWith(" ") && inner.trim()) {
          inner = inner.slice(1, -1);
        }
        const color = detectInlineColor(inner);
        out.push(color ? { type: "code", value: inner, color } : { type: "code", value: inner });
        i = end + ticks;
        continue;
      }
    }

    // Safe inline HTML micro-syntax: <br>, <kbd>...</kbd>, and <https://...> autolinks (never raw HTML).
    if (ch === "<") {
      const brMatch = str.slice(i).match(/^<br\s*\/?>/i);
      if (brMatch) {
        flush();
        out.push({ type: "br" });
        i += brMatch[0].length;
        continue;
      }

      const kbdMatch = str.slice(i).match(/^<kbd>([^<>\n]{1,32})<\/kbd>/i);
      if (kbdMatch) {
        const val = kbdMatch[1].trim();
        if (val) {
          flush();
          out.push({ type: "kbd", value: val });
          i += kbdMatch[0].length;
          continue;
        }
      }

      const autoMatch = str.slice(i).match(/^<(https?:\/\/[^\s<>]+)>/i);
      if (autoMatch) {
        const safe = safeHref(autoMatch[1]);
        if (safe) {
          flush();
          if (sources && !sources.has(safe)) {
            sources.set(safe, { href: safe, host: hostLabel(safe) });
          }
          const pretty = safe.replace(/^https?:\/\//, "").replace(/\/$/, "");
          const short = pretty.length > 52 ? `${pretty.slice(0, 49)}…` : pretty;
          out.push({ type: "link", href: safe, children: [{ type: "text", value: short }] });
          i += autoMatch[0].length;
          continue;
        }
      }
    }

    // Markdown image syntax: ![alt](url) — never fetch remote images; render cleanly without stray '!'.
    if (ch === "!" && str[i + 1] === "[") {
      const closeBracket = findBalancedBracket(str, i + 1);
      if (closeBracket !== -1 && str[closeBracket + 1] === "(") {
        const closeParen = findBalancedParen(str, closeBracket + 1);
        if (closeParen !== -1) {
          const alt = str.slice(i + 2, closeBracket).trim();
          const { href, title } = parseLinkDestination(str.slice(closeBracket + 2, closeParen));
          flush();
          if (href) {
            if (sources && !sources.has(href)) {
              sources.set(href, { href, host: hostLabel(href) });
            }
            const label = alt || hostLabel(href);
            out.push({
              type: "link",
              href,
              title,
              isImageRef: true,
              children: [{ type: "text", value: label }],
            });
          } else if (alt) {
            out.push({ type: "text", value: alt });
          }
          i = closeParen + 1;
          continue;
        }
      }
    }

    if (ch === "[") {
      const closeBracket = findBalancedBracket(str, i);
      if (closeBracket !== -1 && str[closeBracket + 1] === "(") {
        const closeParen = findBalancedParen(str, closeBracket + 1);
        if (closeParen !== -1) {
          const label = str.slice(i + 1, closeBracket);
          const { href, title } = parseLinkDestination(str.slice(closeBracket + 2, closeParen));
          flush();
          if (href) {
            if (sources && !sources.has(href)) {
              sources.set(href, { href, host: hostLabel(href) });
            }
            out.push({
              type: "link",
              href,
              title,
              children: parseInlines(label, null, depth + 1),
            });
          } else {
            out.push(...parseInlines(label, sources, depth + 1));
          }
          i = closeParen + 1;
          continue;
        }
      }
    }

    if ((ch === "h" || ch === "H") && /^https?:\/\//i.test(str.slice(i, i + 8))) {
      const prev = i > 0 ? str[i - 1] : " ";
      if (/[\s([{"':—–]/.test(prev) || i === 0) {
        let end = i;
        let parens = 0;
        while (end < str.length && !/[\s<>"{}|\\^`\]]/.test(str[end])) {
          if (str[end] === "(") parens++;
          else if (str[end] === ")") {
            if (parens === 0) break;
            parens--;
          }
          end++;
        }
        let raw = str.slice(i, end);
        while (/[.,;:!?]$/.test(raw)) {
          raw = raw.slice(0, -1);
          end--;
        }
        const safe = safeHref(raw);
        if (safe) {
          flush();
          if (sources && !sources.has(safe)) {
            sources.set(safe, { href: safe, host: hostLabel(safe) });
          }
          const pretty = raw.replace(/^https?:\/\//i, "").replace(/\/$/, "");
          const short = pretty.length > 52 ? `${pretty.slice(0, 49)}…` : pretty;
          out.push({ type: "link", href: safe, children: [{ type: "text", value: short }] });
          i = end;
          continue;
        }
      }
    }

    if (ch === "~" && str[i + 1] === "~" && !/\s/.test(str[i + 2] || "")) {
      const end = findMatchingDelim(str, i + 2, "~~");
      if (end !== -1) {
        flush();
        out.push({
          type: "del",
          children: parseInlines(str.slice(i + 2, end), sources, depth + 1),
        });
        i = end + 2;
        continue;
      }
    }

    if (ch === "*" && str.startsWith("***", i) && !/\s/.test(str[i + 3] || "")) {
      const end = findMatchingDelim(str, i + 3, "***");
      if (end !== -1) {
        flush();
        out.push({
          type: "strong",
          children: [
            { type: "em", children: parseInlines(str.slice(i + 3, end), sources, depth + 1) },
          ],
        });
        i = end + 3;
        continue;
      }
    }

    if (
      (ch === "*" && str[i + 1] === "*") ||
      (ch === "_" && str[i + 1] === "_" && (i === 0 || !/\w/.test(str[i - 1])))
    ) {
      const delim = ch + ch;
      if (!/\s/.test(str[i + 2] || "")) {
        const end = findMatchingDelim(str, i + 2, delim);
        if (end !== -1 && (ch === "*" || end + 2 >= str.length || !/\w/.test(str[end + 2]))) {
          flush();
          out.push({
            type: "strong",
            children: parseInlines(str.slice(i + 2, end), sources, depth + 1),
          });
          i = end + 2;
          continue;
        }
      }
    }

    if (ch === "*" || (ch === "_" && (i === 0 || !/\w/.test(str[i - 1])))) {
      const isMultiplication =
        ch === "*" && i > 0 && /\d/.test(str[i - 1]) && /\d/.test(str[i + 1] || "");
      if (!isMultiplication && str[i + 1] && str[i + 1] !== ch && !/\s/.test(str[i + 1])) {
        const end = findMatchingDelim(str, i + 1, ch);
        if (end !== -1 && (ch === "*" || end + 1 >= str.length || !/\w/.test(str[end + 1]))) {
          flush();
          out.push({
            type: "em",
            children: parseInlines(str.slice(i + 1, end), sources, depth + 1),
          });
          i = end + 1;
          continue;
        }
      }
    }

    if (ch === "$" && str[i + 1] && str[i + 1] !== "$" && !/\s/.test(str[i + 1])) {
      const prev = i > 0 ? str[i - 1] : " ";
      if (/[\s([{"'—–:]/.test(prev) || i === 0) {
        const end = str.indexOf("$", i + 1);
        if (end !== -1 && end > i + 1 && !/\s/.test(str[end - 1]) && str[end + 1] !== "$") {
          const expr = str.slice(i + 1, end);
          if (looksLikeInlineMath(expr)) {
            flush();
            out.push({ type: "math", value: expr });
            i = end + 1;
            continue;
          }
        }
      }
    }

    buf += ch;
    i++;
  }
  flush();
  return out;
}

function splitTableRow(line: string): string[] {
  let trimmed = line.trim();
  if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
  if (trimmed.endsWith("|") && !trimmed.endsWith("\\|")) trimmed = trimmed.slice(0, -1);
  const cells: string[] = [];
  let cur = "";
  let inCodeTicks = 0;
  for (let i = 0; i < trimmed.length; i++) {
    const ch = trimmed[i];
    if (ch === "\\" && trimmed[i + 1] === "|" && inCodeTicks === 0) {
      cur += "|";
      i++;
      continue;
    }
    if (ch === "`") {
      let ticks = 1;
      while (trimmed[i + ticks] === "`") ticks++;
      cur += "`".repeat(ticks);
      if (inCodeTicks === 0) inCodeTicks = ticks;
      else if (inCodeTicks === ticks) inCodeTicks = 0;
      i += ticks - 1;
      continue;
    }
    if (ch === "|" && inCodeTicks === 0) {
      cells.push(cur.trim());
      cur = "";
    } else {
      cur += ch;
    }
  }
  cells.push(cur.trim());
  return cells;
}

function parseTableSeparator(line: string): ("left" | "center" | "right")[] | null {
  const cells = splitTableRow(line);
  if (cells.length < 2) return null;
  const aligns: ("left" | "center" | "right")[] = [];
  for (const cell of cells) {
    const c = cell.trim();
    if (!/^:?-{1,}:?$/.test(c)) return null;
    if (c.startsWith(":") && c.endsWith(":")) aligns.push("center");
    else if (c.endsWith(":")) aligns.push("right");
    else aligns.push("left");
  }
  return aligns;
}

interface FenceOpen {
  char: string;
  len: number;
  lang: string;
  meta?: string;
}

function matchFenceOpen(line: string): FenceOpen | null {
  const m = line.match(/^\s*(`{3,}|~{3,})\s*([^\s`]*)(?:\s+(.*))?$/);
  if (!m) return null;
  const fence = m[1];
  const char = fence[0];
  const lang = m[2] || "";
  const rest = (m[3] || "").trim();
  // CommonMark: backtick fence info strings cannot contain backtick characters.
  if (char === "`" && (lang.includes("`") || rest.includes("`"))) return null;
  return { char, len: fence.length, lang, meta: rest || undefined };
}

function isFenceClose(line: string, fence: FenceOpen): boolean {
  const trimmed = line.trim();
  if (trimmed.length < fence.len) return false;
  for (let i = 0; i < trimmed.length; i++) {
    if (trimmed[i] !== fence.char) return false;
  }
  return true;
}

interface ListLineMatch {
  indent: number;
  ordered: boolean;
  start: number;
  task: boolean | null;
  content: string;
}

function matchListLine(line: string): ListLineMatch | null {
  const m = line.match(/^(\s*)(?:([-*+])|(\d+)\.)\s+(.*)$/);
  if (!m) return null;
  const indent = m[1].replace(/\t/g, "  ").length;
  const ordered = Boolean(m[3]);
  const start = ordered ? Number(m[3]) : 1;
  let content = m[4];
  let task: boolean | null = null;
  if (!ordered) {
    const tm = content.match(/^\[([ xX])\]\s+(.*)$/);
    if (tm) {
      task = tm[1].toLowerCase() === "x";
      content = tm[2];
    }
  }
  return { indent, ordered, start, task, content };
}

function lineIndent(line: string): number {
  const m = line.match(/^(\s*)/);
  return (m ? m[1] : "").replace(/\t/g, "  ").length;
}

function parseList(
  lines: string[],
  startIdx: number,
  baseIndent: number,
  ordered: boolean,
  sources: Map<string, ExtractedSource>,
): { node: ListNode; nextIndex: number } {
  const firstMatch = matchListLine(lines[startIdx]);
  const items: ListItemNode[] = [];
  let i = startIdx;

  while (i < lines.length) {
    if (!lines[i].trim()) {
      let peek = i + 1;
      while (peek < lines.length && !lines[peek].trim()) peek++;
      const nextItem = peek < lines.length ? matchListLine(lines[peek]) : null;
      if (
        nextItem &&
        nextItem.indent >= baseIndent &&
        (nextItem.indent > baseIndent || nextItem.ordered === ordered)
      ) {
        i = peek;
        continue;
      }
      break;
    }

    const item = matchListLine(lines[i]);
    if (!item || item.indent < baseIndent) break;
    if (item.indent === baseIndent && item.ordered !== ordered) break;

    if (item.indent > baseIndent) {
      const sub = parseList(lines, i, item.indent, item.ordered, sources);
      const prev = items[items.length - 1];
      if (prev) prev.children.push(sub.node);
      i = sub.nextIndex;
      continue;
    }

    const itemLines: string[] = [item.content];
    i++;

    // Absorb indented continuation lines before any nested sub-list starts.
    while (i < lines.length) {
      const cur = lines[i];
      if (!cur.trim()) break;
      if (matchListLine(cur)) break;
      if (matchFenceOpen(cur)) break;
      if (lineIndent(cur) > baseIndent) {
        itemLines.push(cur.trim());
        i++;
      } else {
        break;
      }
    }

    const node: ListItemNode = {
      task: item.task,
      inlines: parseInlines(itemLines.join("\n"), sources),
      children: [],
    };
    items.push(node);

    while (i < lines.length) {
      const next = matchListLine(lines[i]);
      if (next && next.indent > baseIndent) {
        const sub = parseList(lines, i, next.indent, next.ordered, sources);
        node.children.push(sub.node);
        i = sub.nextIndex;
      } else {
        break;
      }
    }
  }

  return {
    node: { type: "list", ordered, start: firstMatch?.start ?? 1, items },
    nextIndex: i,
  };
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

function isDisplayMathOpen(line: string): boolean {
  if (/^\s*\$\$/.test(line)) return true;
  if (/^\s*\\\[/.test(line)) return true;
  return false;
}

function isBlockStarter(lines: string[], idx: number): boolean {
  const line = lines[idx];
  if (!line || !line.trim()) return true;
  if (matchFenceOpen(line)) return true;
  if (/^#{1,6}\s+/.test(line)) return true;
  if (/^>\s?/.test(line)) return true;
  if (/^\s*(?:[-*_]\s*){3,}$/.test(line)) return true;
  if (isDisplayMathOpen(line)) return true;
  if (/^\s*<details(?:\s+open)?\s*>\s*$/i.test(line)) return true;
  if (matchListLine(line)) return true;
  if (line.includes("|") && idx + 1 < lines.length && parseTableSeparator(lines[idx + 1])) return true;
  return false;
}

interface ParseBlocksResult {
  blocks: BlockNode[];
  unclosedContainer: boolean;
}

function parseBlocksSegment(
  segment: string,
  sources: Map<string, ExtractedSource>,
  depth = 0,
): ParseBlocksResult {
  const lines = segment.replace(/\r\n/g, "\n").replace(/^\n+|\n+$/g, "").split("\n");
  if (!lines.length || (lines.length === 1 && !lines[0])) {
    return { blocks: [], unclosedContainer: false };
  }
  const blocks: BlockNode[] = [];
  let unclosedContainer = false;

  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i++;
      continue;
    }

    // Fenced code blocks (top-level AND inside blockquotes/callouts/details).
    const fence = matchFenceOpen(line);
    if (fence) {
      const codeLines: string[] = [];
      i++;
      let closed = false;
      while (i < lines.length) {
        if (isFenceClose(lines[i], fence)) {
          closed = true;
          i++;
          break;
        }
        codeLines.push(lines[i]);
        i++;
      }
      if (!closed) unclosedContainer = true;
      blocks.push({
        type: "code",
        lang: fence.lang,
        ...(fence.meta ? { meta: fence.meta } : {}),
        value: codeLines.join("\n"),
      });
      continue;
    }

    // Display math: single-line $$ ... $$ or multi-line $$\n...\n$$
    const singleDollarMath = line.match(/^\s*\$\$(.+?)\$\$\s*$/);
    if (singleDollarMath && singleDollarMath[1].trim()) {
      blocks.push({ type: "math", value: singleDollarMath[1].trim() });
      i++;
      continue;
    }
    if (/^\s*\$\$\s*$/.test(line)) {
      const mLines: string[] = [];
      i++;
      let closed = false;
      while (i < lines.length) {
        if (/^\s*\$\$\s*$/.test(lines[i])) {
          closed = true;
          i++;
          break;
        }
        mLines.push(lines[i]);
        i++;
      }
      if (!closed) unclosedContainer = true;
      blocks.push({ type: "math", value: mLines.join("\n").trim() });
      continue;
    }

    // Display math: single-line \[ ... \] or multi-line \[\n...\n\]
    const singleBracketMath = line.match(/^\s*\\\[(.+?)\\\]\s*$/);
    if (singleBracketMath && singleBracketMath[1].trim()) {
      blocks.push({ type: "math", value: singleBracketMath[1].trim() });
      i++;
      continue;
    }
    if (/^\s*\\\[\s*$/.test(line)) {
      const mLines: string[] = [];
      i++;
      let closed = false;
      while (i < lines.length) {
        if (/^\s*\\\]\s*$/.test(lines[i])) {
          closed = true;
          i++;
          break;
        }
        mLines.push(lines[i]);
        i++;
      }
      if (!closed) unclosedContainer = true;
      blocks.push({ type: "math", value: mLines.join("\n").trim() });
      continue;
    }

    // Safe collapsible <details><summary>...</summary>...</details>
    const detailsOpen = depth < 3 ? line.match(/^\s*<details(\s+open)?\s*>\s*$/i) : null;
    if (detailsOpen) {
      const openByDefault = Boolean(detailsOpen[1]);
      const innerLines: string[] = [];
      i++;
      let closed = false;
      let nestedDepth = 0;
      while (i < lines.length) {
        if (/^\s*<details(?:\s+open)?\s*>\s*$/i.test(lines[i])) {
          nestedDepth++;
          innerLines.push(lines[i]);
          i++;
          continue;
        }
        if (/^\s*<\/details>\s*$/i.test(lines[i])) {
          if (nestedDepth === 0) {
            closed = true;
            i++;
            break;
          }
          nestedDepth--;
        }
        innerLines.push(lines[i]);
        i++;
      }
      if (!closed) unclosedContainer = true;
      let summaryText = "Details";
      const bodyLines: string[] = [];
      let foundSummary = false;
      for (const inner of innerLines) {
        if (!foundSummary) {
          const sm = inner.match(/^\s*<summary>(.*?)<\/summary>\s*$/i);
          if (sm) {
            summaryText = sm[1].trim() || "Details";
            foundSummary = true;
            continue;
          }
        }
        bodyLines.push(inner);
      }
      const parsedBody = parseBlocksSegment(bodyLines.join("\n"), sources, depth + 1);
      blocks.push({
        type: "details",
        summary: parseInlines(summaryText, sources),
        blocks: parsedBody.blocks,
        open: openByDefault,
      });
      continue;
    }

    if (/^\s*(?:[-*_]\s*){3,}$/.test(line)) {
      blocks.push({ type: "hr" });
      i++;
      continue;
    }

    const heading = line.match(/^(#{1,6})\s+(.+?)\s*#*$/);
    if (heading) {
      const level = Math.min(6, heading[1].length) as 1 | 2 | 3 | 4 | 5 | 6;
      blocks.push({ type: "heading", level, inlines: parseInlines(heading[2].trim(), sources) });
      i++;
      continue;
    }

    if (line.includes("|") && i + 1 < lines.length) {
      const aligns = parseTableSeparator(lines[i + 1]);
      if (aligns) {
        const rawHeaders = splitTableRow(line);
        while (rawHeaders.length < aligns.length) rawHeaders.push("");
        const headers = rawHeaders.map((h) => parseInlines(h, sources));
        const rawRows: string[][] = [];
        const rows: InlineNode[][][] = [];
        i += 2;
        while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
          if (parseTableSeparator(lines[i])) break;
          const cells = splitTableRow(lines[i]);
          rawRows.push(cells);
          rows.push(
            rawHeaders.map((_, cIdx) => parseInlines(cells[cIdx] ?? "", sources)),
          );
          i++;
        }
        blocks.push({ type: "table", headers, rawHeaders, aligns, rows, rawRows });
        continue;
      }
    }

    if (/^>\s?/.test(line)) {
      const qLines: string[] = [];
      while (i < lines.length && /^>\s?/.test(lines[i])) {
        qLines.push(lines[i].replace(/^>\s?/, ""));
        i++;
      }
      const first = qLines[0] || "";
      const gh = first.match(/^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$/i);
      const bold = first.match(
        /^\*\*(Note|Tip|Important|Warning|Caution|Rule of thumb|Summary):?\*\*:?\s+(.+)$/i,
      );
      if (gh) {
        const spec = CALLOUT_TONES[gh[1].toLowerCase()] || CALLOUT_TONES.note;
        const body = [gh[2], ...qLines.slice(1)]
          .filter((l, idx) => idx > 0 || l.trim())
          .join("\n");
        blocks.push({
          type: "callout",
          tone: spec.tone,
          title: spec.title,
          blocks: parseBlocksSegment(body, sources, depth + 1).blocks,
        });
      } else if (bold) {
        const spec = CALLOUT_TONES[bold[1].toLowerCase()] || CALLOUT_TONES.note;
        const body = [bold[2], ...qLines.slice(1)].join("\n");
        blocks.push({
          type: "callout",
          tone: spec.tone,
          title: bold[1],
          blocks: parseBlocksSegment(body, sources, depth + 1).blocks,
        });
      } else {
        blocks.push({
          type: "blockquote",
          blocks: parseBlocksSegment(qLines.join("\n"), sources, depth + 1).blocks,
        });
      }
      continue;
    }

    const listStart = matchListLine(line);
    if (listStart) {
      const built = parseList(lines, i, listStart.indent, listStart.ordered, sources);
      blocks.push(built.node);
      i = built.nextIndex;
      continue;
    }

    const para: string[] = [];
    while (i < lines.length && !isBlockStarter(lines, i)) {
      para.push(lines[i]);
      i++;
    }
    if (para.length) {
      blocks.push({ type: "paragraph", inlines: parseInlines(para.join("\n"), sources) });
    } else {
      i++;
    }
  }
  return { blocks, unclosedContainer };
}

export function parseReply(content: string): ParsedReply {
  const sources = new Map<string, ExtractedSource>();
  const normalized = String(content || "").replace(/\r\n/g, "\n");
  const { blocks, unclosedContainer } = parseBlocksSegment(normalized, sources, 0);
  const lastType = blocks.at(-1)?.type;
  const completeTail =
    !unclosedContainer &&
    (/\n[ \t]*\n[ \t]*$/.test(normalized) ||
      lastType === "code" ||
      lastType === "math" ||
      lastType === "details");
  return { blocks, sources: Array.from(sources.values()), completeTail };
}
