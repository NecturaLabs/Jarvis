export type InlineNode =
  | { type: "text"; value: string }
  | { type: "br" }
  | { type: "code"; value: string }
  | { type: "math"; value: string }
  | { type: "strong"; children: InlineNode[] }
  | { type: "em"; children: InlineNode[] }
  | { type: "del"; children: InlineNode[] }
  | { type: "link"; href: string; children: InlineNode[] };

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
  | { type: "code"; lang: string; value: string }
  | { type: "table"; headers: string[]; aligns: ("left" | "center" | "right")[]; rows: string[][] }
  | { type: "callout"; tone: CalloutTone; title: string; blocks: BlockNode[] }
  | { type: "blockquote"; blocks: BlockNode[] }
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

function findBalancedParen(str: string, openIdx: number): number {
  let depth = 0;
  for (let i = openIdx; i < str.length; i++) {
    const ch = str[i];
    if (ch === "\\") { i++; continue; }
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

function findMatchingDelim(str: string, start: number, delim: string): number {
  let i = start;
  while (i <= str.length - delim.length) {
    if (str[i] === "\\") { i += 2; continue; }
    if (str[i] === "`") {
      const closeTick = str.indexOf("`", i + 1);
      if (closeTick !== -1) { i = closeTick + 1; continue; }
    }
    if (str.startsWith(delim, i) && i > start && !/\s/.test(str[i - 1])) {
      return i;
    }
    i++;
  }
  return -1;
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
        out.push({ type: "code", value: inner });
        i = end + ticks;
        continue;
      }
    }

    if (ch === "[") {
      let closeBracket = -1;
      let bDepth = 0;
      for (let j = i; j < str.length; j++) {
        if (str[j] === "\\") { j++; continue; }
        if (str[j] === "[") bDepth++;
        else if (str[j] === "]") {
          bDepth--;
          if (bDepth === 0) { closeBracket = j; break; }
        } else if (str[j] === "\n") break;
      }
      if (closeBracket !== -1 && str[closeBracket + 1] === "(") {
        const closeParen = findBalancedParen(str, closeBracket + 1);
        if (closeParen !== -1) {
          const label = str.slice(i + 1, closeBracket);
          const rawUrl = str.slice(closeBracket + 2, closeParen).trim().replace(/^<|>$/g, "");
          const safe = safeHref(rawUrl);
          flush();
          if (safe) {
            if (sources && !sources.has(safe)) {
              sources.set(safe, { href: safe, host: hostLabel(safe) });
            }
            out.push({ type: "link", href: safe, children: parseInlines(label, null, depth + 1) });
          } else {
            out.push(...parseInlines(label, sources, depth + 1));
          }
          i = closeParen + 1;
          continue;
        }
      }
    }

    if ((ch === "h" || ch === "H") && (str.startsWith("https://", i) || str.startsWith("http://", i))) {
      const prev = i > 0 ? str[i - 1] : " ";
      if (/[\s([{"']/.test(prev) || i === 0) {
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
          const pretty = raw.replace(/^https?:\/\//, "").replace(/\/$/, "");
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
        out.push({ type: "del", children: parseInlines(str.slice(i + 2, end), sources, depth + 1) });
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
          children: [{ type: "em", children: parseInlines(str.slice(i + 3, end), sources, depth + 1) }],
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
          out.push({ type: "strong", children: parseInlines(str.slice(i + 2, end), sources, depth + 1) });
          i = end + 2;
          continue;
        }
      }
    }

    if (ch === "*" || (ch === "_" && (i === 0 || !/\w/.test(str[i - 1])))) {
      if (str[i + 1] && str[i + 1] !== ch && !/\s/.test(str[i + 1])) {
        const end = findMatchingDelim(str, i + 1, ch);
        if (end !== -1 && (ch === "*" || end + 1 >= str.length || !/\w/.test(str[end + 1]))) {
          flush();
          out.push({ type: "em", children: parseInlines(str.slice(i + 1, end), sources, depth + 1) });
          i = end + 1;
          continue;
        }
      }
    }

    if (ch === "$" && str[i + 1] && str[i + 1] !== "$" && !/\s/.test(str[i + 1])) {
      const prev = i > 0 ? str[i - 1] : " ";
      if (/[\s([{"']/.test(prev) || i === 0) {
        const end = str.indexOf("$", i + 1);
        if (end !== -1 && end > i + 1 && !/\s/.test(str[end - 1]) && str[end + 1] !== "$") {
          const expr = str.slice(i + 1, end);
          const looksMath =
            !expr.includes("\n") &&
            /[\\^_=+\-*/<>]/.test(expr) &&
            !/^\d[\d,.\s]*$/.test(expr);
          if (looksMath) {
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
  for (let i = 0; i < trimmed.length; i++) {
    if (trimmed[i] === "\\" && trimmed[i + 1] === "|") {
      cur += "|";
      i++;
    } else if (trimmed[i] === "|") {
      cells.push(cur.trim());
      cur = "";
    } else {
      cur += trimmed[i];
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
    if (!/^:?-{2,}:?$/.test(c)) return null;
    if (c.startsWith(":") && c.endsWith(":")) aligns.push("center");
    else if (c.endsWith(":")) aligns.push("right");
    else aligns.push("left");
  }
  return aligns;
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
      if (nextItem && nextItem.indent >= baseIndent && (nextItem.indent > baseIndent || nextItem.ordered === ordered)) {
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

    const node: ListItemNode = {
      task: item.task,
      inlines: parseInlines(item.content, sources),
      children: [],
    };
    items.push(node);
    i++;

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

function isBlockStarter(lines: string[], idx: number): boolean {
  const line = lines[idx];
  if (!line || !line.trim()) return true;
  if (/^#{1,6}\s+/.test(line)) return true;
  if (/^>\s?/.test(line)) return true;
  if (/^\s*(?:[-*_]\s*){3,}$/.test(line)) return true;
  if (/^\s*\$\$\s*$/.test(line)) return true;
  if (matchListLine(line)) return true;
  if (line.includes("|") && idx + 1 < lines.length && parseTableSeparator(lines[idx + 1])) return true;
  return false;
}

function parseBlocksSegment(segment: string, sources: Map<string, ExtractedSource>): BlockNode[] {
  const lines = segment.replace(/\r\n/g, "\n").replace(/^\n+|\n+$/g, "").split("\n");
  if (!lines.length || (lines.length === 1 && !lines[0])) return [];
  const blocks: BlockNode[] = [];

  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i++; continue; }

    if (/^\s*\$\$\s*$/.test(line)) {
      const mLines: string[] = [];
      i++;
      while (i < lines.length && !/^\s*\$\$\s*$/.test(lines[i])) {
        mLines.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      blocks.push({ type: "math", value: mLines.join("\n").trim() });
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
        const headers = splitTableRow(line);
        while (headers.length < aligns.length) headers.push("");
        const rows: string[][] = [];
        i += 2;
        while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
          if (parseTableSeparator(lines[i])) break;
          rows.push(splitTableRow(lines[i]));
          i++;
        }
        blocks.push({ type: "table", headers, aligns, rows });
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
      const bold = first.match(/^\*\*(Note|Tip|Important|Warning|Caution|Rule of thumb|Summary):?\*\*:?\s+(.+)$/i);
      if (gh) {
        const spec = CALLOUT_TONES[gh[1].toLowerCase()] || CALLOUT_TONES.note;
        const body = [gh[2], ...qLines.slice(1)].filter((l, idx) => idx > 0 || l.trim()).join("\n");
        blocks.push({ type: "callout", tone: spec.tone, title: spec.title, blocks: parseBlocksSegment(body, sources) });
      } else if (bold) {
        const spec = CALLOUT_TONES[bold[1].toLowerCase()] || CALLOUT_TONES.note;
        const body = [bold[2], ...qLines.slice(1)].join("\n");
        blocks.push({ type: "callout", tone: spec.tone, title: bold[1], blocks: parseBlocksSegment(body, sources) });
      } else {
        blocks.push({ type: "blockquote", blocks: parseBlocksSegment(qLines.join("\n"), sources) });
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
  return blocks;
}

export function parseReply(content: string): ParsedReply {
  const sources = new Map<string, ExtractedSource>();
  const normalized = String(content || "").replace(/\r\n/g, "\n");
  const lines = normalized.split("\n");
  const blocks: BlockNode[] = [];
  let textBuf: string[] = [];
  let inFence: { char: string; len: number; lang: string; lines: string[] } | null = null;

  const flushText = () => {
    if (!textBuf.length) return;
    blocks.push(...parseBlocksSegment(textBuf.join("\n"), sources));
    textBuf = [];
  };

  for (const line of lines) {
    if (!inFence) {
      const open = line.match(/^\s*(`{3,}|~{3,})\s*([a-zA-Z0-9_+#.-]*)\s*$/);
      if (open) {
        flushText();
        inFence = { char: open[1][0], len: open[1].length, lang: open[2] || "", lines: [] };
        continue;
      }
      textBuf.push(line);
    } else {
      const closeRe = new RegExp(`^\\s*${inFence.char}{${inFence.len},}\\s*$`);
      if (closeRe.test(line)) {
        blocks.push({ type: "code", lang: inFence.lang, value: inFence.lines.join("\n") });
        inFence = null;
      } else {
        inFence.lines.push(line);
      }
    }
  }
  flushText();
  if (inFence) {
    blocks.push({ type: "code", lang: inFence.lang, value: inFence.lines.join("\n") });
  }

  const completeTail = !inFence &&
    (/\n[ \t]*\n[ \t]*$/.test(normalized) || blocks.at(-1)?.type === "code");
  return { blocks, sources: Array.from(sources.values()), completeTail };
}
