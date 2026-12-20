import * as Tabs from "@radix-ui/react-tabs";
import * as React from "react";
import {
  Check,
  ChevronLeft,
  ChevronRight,
  Code2,
  Copy,
  Download,
  GitBranch,
  Maximize2,
} from "lucide-react";
import { ChartCard, type ChartSpec } from "@/components/ChartCard";
import { downloadSvgAsPng, downloadSvgElement } from "@/lib/exportVisual";
import { cn } from "@/lib/utils";

/* --- Pure, CSP-safe Mermaid Diagram Parser & Native React SVG Renderer --------------- */

export type FlowDirection = "TD" | "LR" | "RL" | "BT";
export type FlowShape = "rect" | "round" | "stadium" | "diamond" | "circle" | "cylinder" | "hexagon" | "start" | "end";
export type EdgeStyle = "solid" | "dashed" | "thick" | "invisible";

export interface FlowNode {
  id: string;
  label: string;
  shape: FlowShape;
  subgraph?: string;
}

export interface FlowEdge {
  from: string;
  to: string;
  label?: string;
  style: EdgeStyle;
  arrow: boolean;
  /** An end drawn as a circle (`--o`) or a cross (`--x`) instead of an arrow. */
  head?: "circle" | "cross";
  bidirectional?: boolean;
}

export interface FlowSubgraph {
  id: string;
  title: string;
}

export interface FlowchartModel {
  kind: "flowchart";
  variant?: "state";
  direction: FlowDirection;
  nodes: FlowNode[];
  edges: FlowEdge[];
  subgraphs: FlowSubgraph[];
}

export interface SequenceParticipant {
  id: string;
  label: string;
  actor: boolean;
}

export type SequenceStep =
  | { kind: "message"; from: string; to: string; label: string; dashed: boolean; openArrow?: boolean }
  | { kind: "note"; position: "over" | "left" | "right"; participants: string[]; text: string }
  | { kind: "divider"; label: string };

export interface SequenceModel {
  kind: "sequence";
  participants: SequenceParticipant[];
  steps: SequenceStep[];
}

export interface TimelineEntry {
  period: string;
  events: string[];
  section?: string;
}

export interface TimelineModel {
  kind: "timeline";
  title?: string;
  entries: TimelineEntry[];
}

export type MermaidModel =
  | FlowchartModel
  | SequenceModel
  | TimelineModel
  | { kind: "pie"; spec: ChartSpec };

const MAX_NODES = 60;
const MAX_EDGES = 120;
const MAX_SEQ_STEPS = 48;

const ENTITIES: Record<string, string> = { quot: '"', amp: "&", lt: "<", gt: ">", apos: "'", nbsp: " " };

/** Mermaid writes characters its syntax would eat as `#quot;` or `#35;`; models also use `&amp;`. */
function decodeEntities(text: string): string {
  return text.replace(/[#&](?:(quot|amp|lt|gt|apos|nbsp)|#?(\d{2,6}));/g, (whole, name, code) => {
    if (name) return ENTITIES[name];
    return Number(code) <= 0x10ffff ? String.fromCodePoint(Number(code)) : whole;
  });
}

function cleanText(raw: string, max = 120): string {
  const text = raw.replace(/<br\s*\/?>/gi, "\n").trim();
  // Quotes delimit a label only when they wrap all of it; others are words the writer meant.
  const wrapped = text.match(/^(["'])((?:(?!\1)[^])*)\1$/);
  return decodeEntities(wrapped ? wrapped[2] : text).trim().slice(0, max);
}

function stripComment(line: string): string {
  return line.replace(/(^|\s)%%.*$/, "").trim();
}

/* --- Flowchart Parser ---------------------------------------------------------------- */

interface NodeToken {
  id: string;
  label?: string;
  shape?: FlowShape;
}

type Link = Pick<FlowEdge, "style" | "arrow" | "head" | "bidirectional" | "label">;

/** `incomplete` is a line that stops mid-way, as the last one does while a reply streams. */
type Read<T> = { value: T; end: number } | "incomplete" | "invalid";

const SHAPES: [string, string[], FlowShape][] = [
  ["(((", [")))"], "circle"],
  ["([", ["])"], "stadium"],
  ["[(", [")]"], "cylinder"],
  ["((", ["))"], "circle"],
  ["{{", ["}}"], "hexagon"],
  ["[[", ["]]"], "rect"],
  ["[/", ["/]", "\\]"], "rect"],
  ["[\\", ["\\]", "/]"], "rect"],
  ["[", ["]"], "rect"],
  ["(", [")"], "round"],
  ["{", ["}"], "diamond"],
  [">", ["]"], "rect"],
];

const NODE_ID = /[\p{L}\p{N}_](?:[\p{L}\p{M}\p{N}_]|[-.](?=[\p{L}\p{N}_]))*/uy;
const FULL_LINK =
  /(<|[ox](?=--|-\.|==))?(?:(-{2,}>|-{2,}[ox](?![\p{L}\p{N}_])|-{3,})|(={2,}>|={2,}[ox](?![\p{L}\p{N}_])|={3,})|(-\.+->|-\.+-[ox](?![\p{L}\p{N}_])|-\.+-)|(~{3,}))/uy;
/** `-- text -->` and its dotted and thick forms: the opener, then where the label ends. */
const LABELLED_LINKS: { open: string; style: EdgeStyle; close: RegExp }[] = [
  { open: "-.", style: "dashed", close: /\.+->|\.+-[ox](?![\p{L}\p{N}_])|\.+-/gu },
  { open: "--", style: "solid", close: /-{2,}>|-{2,}[ox](?![\p{L}\p{N}_])|-{3,}/gu },
  { open: "==", style: "thick", close: /={2,}>|={2,}[ox](?![\p{L}\p{N}_])|={3,}/gu },
];
const IGNORED_STATEMENT =
  /^(?:(?:style|classDef|class|click|linkStyle)[ \t]+(?![-=.<~&]|[ox]-)|(?:accTitle|accDescr)\s*[:{]|direction[ \t]+(?:TB|TD|LR|RL|BT)\b)/;

function skipSpace(line: string, pos: number): number {
  while (line[pos] === " " || line[pos] === "\t") pos++;
  return pos;
}

/** The first position at or after `pos` where a label's own quoting has ended. */
function afterQuoted(line: string, pos: number): number {
  const start = skipSpace(line, pos);
  if (line[start] !== '"') return pos;
  const close = line.indexOf('"', start + 1);
  return close < 0 ? line.length : close + 1;
}

function findClose(line: string, pos: number, closers: string[]): { at: number; end: number } | null {
  const nested: string[] = [];
  for (let i = afterQuoted(line, pos); i < line.length; i++) {
    if (!nested.length) {
      const closer = closers.find((c) => line.startsWith(c, i));
      if (closer) return { at: i, end: i + closer.length };
    }
    const opener = "([{".indexOf(line[i]);
    if (opener >= 0) nested.push(")]}"[opener]);
    else if (line[i] === nested[nested.length - 1]) nested.pop();
  }
  return null;
}

function readNode(line: string, pos: number): Read<NodeToken> {
  NODE_ID.lastIndex = skipSpace(line, pos);
  if (NODE_ID.lastIndex >= line.length) return "incomplete";
  const id = NODE_ID.exec(line)?.[0];
  if (!id) return "invalid";
  let end = NODE_ID.lastIndex;
  const token: NodeToken = { id };

  const shapeAt = skipSpace(line, end);
  let opened = false;
  for (const [open, closers, shape] of SHAPES) {
    if (!line.startsWith(open, shapeAt) || (open === ">" && shapeAt !== end)) continue;
    opened = true;
    const close = findClose(line, shapeAt + open.length, closers);
    if (!close) continue;
    token.label = cleanText(line.slice(shapeAt + open.length, close.at));
    token.shape = shape;
    end = close.end;
    break;
  }
  if (opened && !token.shape) return "incomplete";

  if (line.startsWith(":::", end)) {
    const className = /[\w-]*/y;
    className.lastIndex = end + 3;
    if (!className.exec(line)?.[0]) return "incomplete";
    end = className.lastIndex;
  }
  return { value: token, end };
}

/** `A & B`: the nodes on one side of a link. */
function readGroup(line: string, pos: number): Read<NodeToken[]> {
  const tokens: NodeToken[] = [];
  for (;;) {
    const node = readNode(line, pos);
    if (typeof node === "string") return node;
    tokens.push(node.value);
    const next = skipSpace(line, node.end);
    if (line[next] !== "&") return { value: tokens, end: node.end };
    pos = next + 1;
  }
}

function linkEnds(start: string | undefined, tail: string): Pick<Link, "arrow" | "head" | "bidirectional"> {
  const last = tail[tail.length - 1];
  const head = last === "o" ? "circle" : last === "x" ? "cross" : undefined;
  return { arrow: last === ">", head, bidirectional: Boolean(start) && (last === ">" || Boolean(head)) };
}

function readLink(line: string, pos: number): Read<Link> {
  let link: Link | null = null;
  let end = pos;
  FULL_LINK.lastIndex = pos;
  const full = FULL_LINK.exec(line);
  if (full) {
    const [, start, solid, thick, dashed, hidden] = full;
    const style = thick ? "thick" : dashed ? "dashed" : hidden ? "invisible" : "solid";
    link = { style, ...linkEnds(start, solid || thick || dashed || hidden) };
    end = FULL_LINK.lastIndex;
  } else {
    const start = line[pos] === "<" ? "<" : undefined;
    const from = start ? pos + 1 : pos;
    const form = LABELLED_LINKS.find((f) => line.startsWith(f.open, from));
    if (!form) return /^[-=.<>~:|&ox\s]*$/.test(line.slice(pos)) ? "incomplete" : "invalid";
    form.close.lastIndex = afterQuoted(line, from + form.open.length);
    const close = form.close.exec(line);
    if (!close) return "incomplete";
    const label = cleanText(line.slice(from + form.open.length, close.index), 64);
    link = { style: form.style, ...linkEnds(start, close[0]), label: label || undefined };
    end = form.close.lastIndex;
  }

  const pipe = skipSpace(line, end);
  if (line[pipe] === "|") {
    const close = line.indexOf("|", afterQuoted(line, pipe + 1));
    if (close < 0) return "incomplete";
    link.label = cleanText(line.slice(pipe + 1, close), 64) || undefined;
    end = close + 1;
  }
  return { value: link, end };
}

/** One statement: node groups joined by links, such as `A & B --> C -- yes --> D`. */
function readStatement(line: string, pos: number): Read<{ groups: NodeToken[][]; links: Link[] }> {
  const first = readGroup(line, pos);
  if (typeof first === "string") return first;
  const groups = [first.value];
  const links: Link[] = [];
  let end = first.end;
  for (;;) {
    const next = skipSpace(line, end);
    if (next >= line.length || line[next] === ";" || line.startsWith("%%", next)) {
      return { value: { groups, links }, end: next };
    }
    const link = readLink(line, next);
    if (typeof link === "string") return link;
    const group = readGroup(line, link.end);
    if (typeof group === "string") return group;
    links.push(link.value);
    groups.push(group.value);
    end = group.end;
  }
}

function skipStatement(line: string, pos: number): number {
  let quoted = false;
  for (; pos < line.length; pos++) {
    if (line[pos] === '"') quoted = !quoted;
    else if (line[pos] === ";" && !quoted) break;
  }
  return pos;
}

function parseSubgraph(rest: string): FlowSubgraph {
  const named = rest.match(/^([^\s["]+)\s*\[(.*)\]$/);
  if (named) return { id: named[1], title: cleanText(named[2], 64) };
  const title = cleanText(rest, 64);
  return { id: title, title };
}

function parseFlowchart(lines: string[], header: string): FlowchartModel | null {
  const head = header.match(/^(?:flowchart(?:-elk)?|graph)(?:[ \t]+(TD|TB|LR|RL|BT)\b)?(.*)$/i);
  const rawDir = (head?.[1] || "TD").toUpperCase();
  const direction: FlowDirection = rawDir === "TB" ? "TD" : (rawDir as FlowDirection);
  // `graph TD; A-->B` puts statements on the header line.
  const onHeader = head?.[2]?.trim();
  const body = onHeader ? [onHeader, ...lines] : lines;

  const nodeMap = new Map<string, FlowNode>();
  const edges: FlowEdge[] = [];
  const subgraphs: FlowSubgraph[] = [];
  const subgraphStack: string[] = [];

  const ensureNode = (token: NodeToken): string | null => {
    const existing = nodeMap.get(token.id);
    if (existing) {
      if (token.label) existing.label = token.label;
      if (token.shape) existing.shape = token.shape;
      if (!existing.subgraph && subgraphStack.length) {
        existing.subgraph = subgraphStack[subgraphStack.length - 1];
      }
      return token.id;
    }
    if (nodeMap.size >= MAX_NODES) return null;
    nodeMap.set(token.id, {
      id: token.id,
      label: token.label || token.id,
      shape: token.shape || "rect",
      subgraph: subgraphStack[subgraphStack.length - 1],
    });
    return token.id;
  };

  for (const [lineIndex, line] of body.entries()) {
    let pos = 0;
    for (;;) {
      while (/[\s;]/.test(line[pos] ?? "")) pos++;
      if (pos >= line.length || line.startsWith("%%", pos)) break;
      const rest = line.slice(pos);
      if (IGNORED_STATEMENT.test(rest)) {
        pos = skipStatement(line, pos);
        continue;
      }
      const subgraph = rest.match(/^subgraph\s+([^;]+)/i);
      if (subgraph) {
        const parsed = parseSubgraph(stripComment(subgraph[1]));
        subgraphs.push(parsed);
        subgraphStack.push(parsed.id);
        pos += subgraph[0].length;
        continue;
      }
      if (/^end(?=\s*(?:;|$|%%))/i.test(rest)) {
        subgraphStack.pop();
        pos += 3;
        continue;
      }

      const statement = readStatement(line, pos);
      if (typeof statement === "string") {
        // A diagram with a line silently missing would mislead; its source does not.
        if (statement === "incomplete" && lineIndex === body.length - 1) break;
        return null;
      }
      const { groups, links } = statement.value;
      if (!links.length) groups[0].forEach(ensureNode);
      links.forEach((link, i) => {
        for (const fromToken of groups[i]) {
          const from = ensureNode(fromToken);
          for (const toToken of groups[i + 1]) {
            const to = ensureNode(toToken);
            if (from && to && edges.length < MAX_EDGES) edges.push({ from, to, ...link });
          }
        }
      });
      pos = statement.end;
    }
  }

  if (nodeMap.size === 0) return null;
  return {
    kind: "flowchart",
    direction,
    nodes: Array.from(nodeMap.values()),
    edges,
    subgraphs,
  };
}

/* --- State Diagram Parser ------------------------------------------------------------ */

const STATE_TRANSITION =
  /^(\[\*\]|[\p{L}\p{M}\p{N}_.-]+)\s*-->\s*(\[\*\]|[\p{L}\p{M}\p{N}_.-]+)(?:\s*:\s*(.+))?$/u;
const STATE_ALIAS = /^state\s+"([^"]+)"\s+as\s+([\p{L}\p{M}\p{N}_.-]+)/iu;
const STATE_DESCRIPTION = /^([\p{L}\p{M}\p{N}_.-]+)\s*:\s*(.+)$/u;

function parseStateDiagram(lines: string[]): FlowchartModel | null {
  const nodeMap = new Map<string, FlowNode>();
  const edges: FlowEdge[] = [];
  // `[*]` is one start and one end for the diagram, and one of each inside a composite state.
  const scopes: number[] = [0];
  let scopeCount = 0;
  let inNote = false;
  let direction: FlowDirection = "TD";

  const ensureState = (raw: string, isFrom: boolean): string | null => {
    const pseudo = raw === "[*]";
    const id = pseudo ? `__${isFrom ? "start" : "end"}_${scopes[scopes.length - 1]}` : raw;
    if (!nodeMap.has(id)) {
      if (nodeMap.size >= MAX_NODES) return null;
      const shape = pseudo ? (isFrom ? "start" : "end") : "round";
      nodeMap.set(id, { id, label: pseudo ? "" : id, shape });
    }
    return id;
  };

  for (const rawLine of lines) {
    const line = stripComment(rawLine).replace(/:::[\w-]+/g, "");
    if (inNote) {
      if (/^end note$/i.test(line)) inNote = false;
      continue;
    }
    if (!line || /^(?:classDef|class|style|accTitle|accDescr)\b(?!\s*(?:-->|:))/.test(line)) continue;
    if (/^note\s+(?:left|right)\s+of\b/i.test(line)) {
      inNote = !line.includes(":");
      continue;
    }
    const dir = line.match(/^direction\s+(LR|RL|TB|TD|BT)$/i);
    if (dir) {
      const d = dir[1].toUpperCase();
      direction = d === "TB" ? "TD" : (d as FlowDirection);
      continue;
    }
    if (line === "}") {
      if (scopes.length > 1) scopes.pop();
      continue;
    }
    const alias = line.match(STATE_ALIAS);
    if (alias) {
      const id = ensureState(alias[2], true);
      const node = id ? nodeMap.get(id) : undefined;
      if (node) node.label = cleanText(alias[1]);
    }
    if (/^state\b/i.test(line)) {
      if (line.endsWith("{")) scopes.push(++scopeCount);
      continue;
    }
    const trans = line.match(STATE_TRANSITION);
    if (trans) {
      const from = ensureState(trans[1], true);
      const to = ensureState(trans[2], false);
      if (from && to && edges.length < MAX_EDGES) {
        edges.push({
          from,
          to,
          label: trans[3] ? cleanText(trans[3], 64) : undefined,
          style: "solid",
          arrow: true,
        });
      }
      continue;
    }
    const desc = line.match(STATE_DESCRIPTION);
    if (desc) {
      const id = ensureState(desc[1], true);
      const node = id ? nodeMap.get(id) : undefined;
      if (node) node.label = `${node.id}\n${cleanText(desc[2], 64)}`;
    }
  }

  if (nodeMap.size === 0 || edges.length === 0) return null;
  return {
    kind: "flowchart",
    variant: "state",
    direction,
    nodes: Array.from(nodeMap.values()),
    edges,
    subgraphs: [],
  };
}

/* --- Sequence Diagram Parser --------------------------------------------------------- */

function parseSequence(lines: string[]): SequenceModel | null {
  const partMap = new Map<string, SequenceParticipant>();
  const steps: SequenceStep[] = [];

  const ensurePart = (id: string, label?: string, actor = false) => {
    const key = id.trim();
    if (!key) return;
    const existing = partMap.get(key);
    if (existing) {
      if (label) existing.label = label;
      if (actor) existing.actor = true;
      return;
    }
    if (partMap.size >= 12) return;
    partMap.set(key, { id: key, label: label || key, actor });
  };

  for (const rawLine of lines) {
    const line = stripComment(rawLine);
    if (!line) continue;
    if (/^(?:autonumber|activate|deactivate|destroy|create|box|title)(?=\s|$)/i.test(line)) continue;

    const decl = line.match(/^(participant|actor)\s+([^\s]+)(?:\s+as\s+(.+))?$/i);
    if (decl) {
      ensurePart(decl[2], decl[3] ? cleanText(decl[3], 48) : undefined, decl[1].toLowerCase() === "actor");
      continue;
    }

    const blockStart = line.match(/^(loop|alt|else|opt|par|and|critical|option|break)(?=\s|$)\s*(.*)$/i);
    if (blockStart && steps.length < MAX_SEQ_STEPS) {
      steps.push({
        kind: "divider",
        label: `${blockStart[1].toUpperCase()}${blockStart[2] ? `: ${cleanText(blockStart[2], 64)}` : ""}`,
      });
      continue;
    }
    if (/^end$/i.test(line)) continue;

    const note = line.match(/^Note\s+(over|left of|right of)\s+([^:]+):\s*(.+)$/i);
    if (note && steps.length < MAX_SEQ_STEPS) {
      const posRaw = note[1].toLowerCase();
      const position = posRaw === "over" ? "over" : posRaw.startsWith("left") ? "left" : "right";
      const ps = note[2].split(",").map((p) => p.trim()).filter(Boolean);
      ps.forEach((p) => ensurePart(p));
      steps.push({ kind: "note", position, participants: ps, text: cleanText(note[3], 80) });
      continue;
    }

    // The `>` arrows are tried first: a name such as `app-xy` also contains `-x`.
    const msg =
      line.match(/^([^:]+?)\s*(-->>|->>|-->|->)\s*[+-]?\s*([^:]+?)\s*:\s*(.*)$/) ??
      line.match(/^([^:]+?)\s*(--x|-x|--\)|-\))\s*[+-]?\s*([^:]+?)\s*:\s*(.*)$/);
    if (msg && steps.length < MAX_SEQ_STEPS) {
      const from = msg[1].trim();
      const arrow = msg[2];
      const to = msg[3].trim();
      ensurePart(from);
      ensurePart(to);
      steps.push({
        kind: "message",
        from,
        to,
        label: cleanText(msg[4], 80),
        dashed: arrow.startsWith("--"),
        openArrow: arrow.endsWith(")") || arrow === "->" || arrow === "-->",
      });
    }
  }

  if (partMap.size === 0 || steps.length === 0) return null;
  return { kind: "sequence", participants: Array.from(partMap.values()), steps };
}

/* --- Pie Chart Parser (delegates to ChartCard) --------------------------------------- */

function parsePie(lines: string[], header: string): ChartSpec | null {
  let title = header.match(/title\s+(.+)$/i)?.[1]?.trim();
  const labels: string[] = [];
  const values: number[] = [];

  for (const rawLine of lines) {
    const line = stripComment(rawLine);
    if (!line) continue;
    const tm = line.match(/^title\s+(.+)$/i);
    if (tm) {
      title = cleanText(tm[1], 100);
      continue;
    }
    const slice = line.match(/^"([^"]+)"\s*:\s*([0-9]+(?:\.[0-9]+)?)$/);
    if (slice) {
      const val = Number(slice[2]);
      if (Number.isFinite(val) && val > 0) {
        labels.push(cleanText(slice[1], 64));
        values.push(val);
      }
    }
  }
  if (!labels.length) return null;
  return {
    type: "donut",
    title: title || "Distribution",
    unitPosition: "suffix",
    labels,
    series: [{ name: title || "Share", values }],
  };
}

/* --- Timeline Parser ----------------------------------------------------------------- */

function parseTimeline(lines: string[]): TimelineModel | null {
  let title: string | undefined;
  let currentSection: string | undefined;
  const entries: TimelineEntry[] = [];

  for (const rawLine of lines) {
    const line = stripComment(rawLine);
    if (!line) continue;
    const tm = line.match(/^title\s+(.+)$/i);
    if (tm) {
      title = cleanText(tm[1], 100);
      continue;
    }
    const sec = line.match(/^section\s+(.+)$/i);
    if (sec) {
      currentSection = cleanText(sec[1], 64);
      continue;
    }
    if (line.startsWith(":") && entries.length > 0) {
      entries[entries.length - 1].events.push(cleanText(line.slice(1), 120));
      continue;
    }
    const parts = line.split(":").map((p) => cleanText(p, 120)).filter(Boolean);
    if (parts.length >= 2 && entries.length < 32) {
      entries.push({ period: parts[0], events: parts.slice(1), section: currentSection });
    }
  }

  if (!entries.length) return null;
  return { kind: "timeline", title, entries };
}

/** The diagram's lines, without blank lines, comment lines and a front matter block. */
function mermaidLines(raw: string): string[] {
  const lines = String(raw || "")
    .replace(/\r\n/g, "\n")
    .split("\n")
    .map((l) => l.trim())
    .filter((l) => l && !l.startsWith("%%"));
  const frontMatterEnd = lines[0] === "---" ? lines.indexOf("---", 1) : -1;
  return lines.slice(frontMatterEnd + 1);
}

const SOURCE_ONLY_TYPES: Record<string, string> = {
  classDiagram: "Class diagram",
  "classDiagram-v2": "Class diagram",
  erDiagram: "Entity relationship diagram",
  gantt: "Gantt chart",
  mindmap: "Mind map",
  journey: "User journey",
  gitGraph: "Git graph",
  quadrantChart: "Quadrant chart",
  requirementDiagram: "Requirement diagram",
  "xychart-beta": "XY chart",
  "sankey-beta": "Sankey diagram",
  "block-beta": "Block diagram",
  kanban: "Kanban board",
};

/** The name of a Mermaid diagram type this page does not draw, or null. */
export function mermaidSourceType(raw: string): string | null {
  const type = mermaidLines(raw)[0]?.split(/[\s:;]/)[0] ?? "";
  return Object.hasOwn(SOURCE_ONLY_TYPES, type) ? SOURCE_ONLY_TYPES[type] : null;
}

export function parseMermaid(raw: string): MermaidModel | null {
  const allLines = mermaidLines(raw);
  if (!allLines.length) return null;

  const header = allLines[0];
  const body = allLines.slice(1);

  if (/^(?:flowchart|graph)\b/i.test(header)) {
    return parseFlowchart(body, header);
  }
  if (/^sequenceDiagram\b/i.test(header)) {
    return parseSequence(body);
  }
  if (/^stateDiagram(?:-v2)?\b/i.test(header)) {
    return parseStateDiagram(body);
  }
  if (/^pie\b/i.test(header)) {
    const spec = parsePie(body, header);
    return spec ? { kind: "pie", spec } : null;
  }
  if (/^timeline\b/i.test(header)) {
    return parseTimeline(body);
  }
  return null;
}

/* --- Layered Flowchart Layout & SVG Renderer ----------------------------------------- */

interface PlacedNode {
  node: FlowNode;
  x: number;
  y: number;
  w: number;
  h: number;
  rank: number;
}

function measureNode(node: FlowNode): { w: number; h: number; lines: string[] } {
  if (node.shape === "start" || node.shape === "end") {
    return { w: 26, h: 26, lines: [] };
  }
  const rawLines = node.label.split("\n").flatMap((l) => {
    if (l.length <= 22) return [l];
    const words = l.split(/\s+/);
    const wrapped: string[] = [];
    let cur = "";
    for (const word of words) {
      if (cur && cur.length + 1 + word.length > 22) {
        wrapped.push(cur);
        cur = word;
      } else {
        cur = cur ? `${cur} ${word}` : word;
      }
    }
    if (cur) wrapped.push(cur);
    return wrapped;
  });
  const lines = rawLines.slice(0, 4);
  const maxChars = Math.max(4, ...lines.map((l) => l.length));
  let w = Math.min(220, Math.max(84, maxChars * 7.6 + 28));
  let h = Math.max(38, lines.length * 17 + 18);
  if (node.shape === "diamond") {
    w = Math.max(w + 26, 108);
    h = Math.max(h + 24, 62);
  } else if (node.shape === "circle") {
    const d = Math.max(w, h, 56);
    w = d;
    h = d;
  } else if (node.shape === "cylinder") {
    h += 12;
  }
  return { w: Math.round(w), h: Math.round(h), lines };
}

interface Point {
  x: number;
  y: number;
}

interface LabelBox {
  x: number;
  y: number;
  w: number;
  h: number;
  text: string;
}

export interface EdgeRoute {
  edge: FlowEdge;
  d: string;
  /** The path's corners; just its two ends where it runs straight from node to node. */
  points: Point[];
  label?: LabelBox;
}

const LABEL_H = 20;

function labelBox(edge: FlowEdge, cx: number, cy: number): LabelBox | undefined {
  if (!edge.label || edge.style === "invisible") return undefined;
  const text = edge.label.length > 22 ? `${edge.label.slice(0, 21)}…` : edge.label;
  const w = Math.min(176, Math.round(text.length * 7.2 + 16));
  return { x: cx - w / 2, y: cy - LABEL_H / 2, w, h: LABEL_H, text };
}

/** How far a node's outline reaches from its centre, `off` away from the middle of that side. */
function outline(shape: FlowShape, half: number, otherHalf: number, off: number): number {
  const t = Math.min(1, Math.abs(off) / otherHalf);
  if (shape === "diamond") return half * (1 - t);
  if (shape === "circle" || shape === "start" || shape === "end") return half * Math.sqrt(1 - t * t);
  return half;
}

/** A straight (curved) edge between the facing sides of two nodes. */
function directRoute(edge: FlowEdge, a: PlacedNode, b: PlacedNode, isHorizontal: boolean) {
  const forward = isHorizontal ? b.x >= a.x : b.y >= a.y;
  const start = isHorizontal
    ? { x: forward ? a.x + a.w : a.x, y: a.y + a.h / 2 }
    : { x: a.x + a.w / 2, y: forward ? a.y + a.h : a.y };
  const end = isHorizontal
    ? { x: forward ? b.x : b.x + b.w, y: b.y + b.h / 2 }
    : { x: b.x + b.w / 2, y: forward ? b.y : b.y + b.h };
  const reach = isHorizontal ? Math.abs(end.x - start.x) : Math.abs(end.y - start.y);
  const bend = Math.max(isHorizontal ? 24 : 22, reach * 0.45) * (forward ? 1 : -1);
  const c1 = isHorizontal ? { x: start.x + bend, y: start.y } : { x: start.x, y: start.y + bend };
  const c2 = isHorizontal ? { x: end.x - bend, y: end.y } : { x: end.x, y: end.y - bend };
  const at = (t: number): Point => {
    const u = 1 - t;
    const mix = (p: number, q: number, r: number, v: number) =>
      u * u * u * p + 3 * u * u * t * q + 3 * u * t * t * r + t * t * t * v;
    return { x: mix(start.x, c1.x, c2.x, end.x), y: mix(start.y, c1.y, c2.y, end.y) };
  };
  const route: EdgeRoute = {
    edge,
    d: `M${start.x},${start.y} C${c1.x},${c1.y} ${c2.x},${c2.y} ${end.x},${end.y}`,
    points: [start, end],
    label: labelBox(edge, (start.x + end.x) / 2, (start.y + end.y) / 2),
  };
  return { route, at };
}

/** How far a node's loop and its label reach past its right side; 0 without a loop. */
function loopReach(id: string, edges: FlowEdge[]): number {
  const loops = edges.filter((e) => e.from === id && e.to === id);
  return Math.max(0, ...loops.map((e) => Math.max(34, 28 + (labelBox(e, 0, 0)?.w ?? 0))));
}

function selfRoute(edge: FlowEdge, a: PlacedNode): EdgeRoute {
  const sx = a.x + a.w;
  const sy = a.y + a.h * 0.35;
  const ey = a.y + a.h * 0.7;
  const label = labelBox(edge, sx, (sy + ey) / 2);
  if (label) label.x = sx + 28;
  return {
    edge,
    d: `M${sx},${sy} C${sx + 34},${sy - 12} ${sx + 34},${ey + 12} ${sx},${ey}`,
    points: [{ x: sx, y: sy }, { x: sx + 34, y: (sy + ey) / 2 }, { x: sx, y: ey }],
    label,
  };
}

function roundedPath(points: Point[]): string {
  let d = `M${points[0].x},${points[0].y}`;
  for (let i = 1; i < points.length - 1; i++) {
    const corner = points[i];
    const toward = (p: Point) => {
      const length = Math.hypot(p.x - corner.x, p.y - corner.y) || 1;
      const r = Math.min(8, length / 2);
      return { x: corner.x + ((p.x - corner.x) / length) * r, y: corner.y + ((p.y - corner.y) / length) * r };
    };
    const before = toward(points[i - 1]);
    const after = toward(points[i + 1]);
    d += ` L${before.x},${before.y} Q${corner.x},${corner.y} ${after.x},${after.y}`;
  }
  const last = points[points.length - 1];
  return `${d} L${last.x},${last.y}`;
}

interface LaneEnd {
  node: PlacedNode;
  other: PlacedNode;
  lane: number;
  /** Leaves by the node's outer side; otherwise a sibling is in the way and it uses the gap. */
  open: boolean;
  point: Point[];
}

/**
 * Edges that run against the flow, or would cross a node, travel in lanes beside the diagram
 * (right of a top-down one, under a left-to-right one), so each is a path of its own.
 */
function laneRoutes(
  detours: FlowEdge[],
  placed: Map<string, PlacedNode>,
  layers: { start: number; end: number }[],
  from: number,
  isHorizontal: boolean,
  loops: FlowEdge[],
): EdgeRoute[] {
  // `main` runs along the flow and `cross` across it, so one routine serves both layouts.
  const main = (p: PlacedNode) => (isHorizontal ? p.x : p.y);
  const mainSize = (p: PlacedNode) => (isHorizontal ? p.w : p.h);
  const cross = (p: PlacedNode) => (isHorizontal ? p.y : p.x);
  const crossSize = (p: PlacedNode) => (isHorizontal ? p.h : p.w);
  const point = (m: number, c: number): Point => (isHorizontal ? { x: m, y: c } : { x: c, y: m });

  const items = detours.map((edge) => {
    const a = placed.get(edge.from)!;
    const b = placed.get(edge.to)!;
    const ends = [main(a) + mainSize(a) / 2, main(b) + mainSize(b) / 2];
    return { edge, a, b, lo: Math.min(...ends), hi: Math.max(...ends), lane: 0 };
  });

  const taken: { lo: number; hi: number }[][] = [];
  for (const item of [...items].sort((x, y) => x.hi - x.lo - (y.hi - y.lo))) {
    let lane = taken.findIndex((spans) => spans.every((s) => item.hi < s.lo || item.lo > s.hi));
    if (lane < 0) lane = taken.push([]) - 1;
    taken[lane].push(item);
    item.lane = lane;
  }

  let cursor = from;
  const lanes = taken.map((_, lane) => {
    const half = Math.max(
      0,
      ...items
        .filter((i) => i.lane === lane)
        .map((i) => labelBox(i.edge, 0, 0))
        .map((box) => (box ? (isHorizontal ? box.h : box.w) / 2 : 0)),
    );
    const at = cursor + 16 + half;
    cursor = at + half;
    return at;
  });

  const nodes = Array.from(placed.values());
  const looped = new Set(loops.map((e) => e.from));
  const end = (node: PlacedNode, other: PlacedNode, lane: number): LaneEnd => ({
    node,
    other,
    lane,
    open:
      !nodes.some((n) => n.rank === node.rank && cross(n) > cross(node)) &&
      // A top-down loop already uses the node's right side.
      (isHorizontal || !looped.has(node.node.id)),
    point: [],
  });
  const paired = items.map((item) => ({
    item,
    start: end(item.a, item.b, item.lane),
    finish: end(item.b, item.a, item.lane),
  }));

  // Ends sharing a node's side are spread along it, ordered so that their paths do not cross.
  const groups = new Map<string, LaneEnd[]>();
  for (const e of paired.flatMap((p) => [p.start, p.finish])) {
    const key = `${e.node.node.id} ${e.open ? "side" : main(e.other) < main(e.node) ? "before" : "after"}`;
    groups.set(key, [...(groups.get(key) ?? []), e]);
  }
  for (const group of groups.values()) {
    const order = (e: LaneEnd) => (main(e.other) < main(e.node) ? e.lane : 1000 - e.lane);
    group.sort((x, y) => order(x) - order(y));
    group.forEach((e, i) => {
      const { node } = e;
      const share = (i + 1) / (group.length + 1);
      const midMain = main(node) + mainSize(node) / 2;
      const midCross = cross(node) + crossSize(node) / 2;
      if (e.open) {
        const off = (share - 0.5) * mainSize(node);
        const reach = outline(node.node.shape, crossSize(node) / 2, mainSize(node) / 2, off);
        e.point = [point(midMain + off, midCross + reach)];
        return;
      }
      const off = share * 0.4 * crossSize(node);
      const reach = outline(node.node.shape, mainSize(node) / 2, crossSize(node) / 2, off);
      const before = main(e.other) < main(e.node);
      const gap = before ? layers[node.rank].start - 12 : layers[node.rank].end + 12;
      e.point = [point(midMain + (before ? -reach : reach), midCross + off), point(gap, midCross + off)];
    });
  }

  return paired.map(({ item, start, finish }) => {
    const at = lanes[item.lane];
    const along = (p: Point) => (isHorizontal ? p.x : p.y);
    const leave = start.point[start.point.length - 1];
    const arrive = finish.point[finish.point.length - 1];
    const points = [
      ...start.point,
      point(along(leave), at),
      point(along(arrive), at),
      ...[...finish.point].reverse(),
    ];
    const middle = point((along(leave) + along(arrive)) / 2, at);
    return { edge: item.edge, d: roundedPath(points), points, label: labelBox(item.edge, middle.x, middle.y) };
  });
}

export function layoutFlowchart(model: FlowchartModel) {
  const { nodes, edges, direction } = model;
  const isHorizontal = direction === "LR" || direction === "RL";
  const reverse = direction === "BT" || direction === "RL";

  // Build adjacency and detect back-edges via DFS so cycles never loop infinitely.
  const adj = new Map<string, string[]>();
  nodes.forEach((n) => adj.set(n.id, []));
  edges.forEach((e) => {
    if (e.from !== e.to) adj.get(e.from)?.push(e.to);
  });

  const state = new Map<string, 0 | 1 | 2>();
  const backEdges = new Set<string>();
  const dfs = (u: string) => {
    state.set(u, 1);
    for (const v of adj.get(u) ?? []) {
      const s = state.get(v) ?? 0;
      if (s === 1) backEdges.add(`${u}->${v}`);
      else if (s === 0) dfs(v);
    }
    state.set(u, 2);
  };
  nodes.forEach((n) => {
    if ((state.get(n.id) ?? 0) === 0) dfs(n.id);
  });

  // Longest-path rank assignment on the acyclic graph
  const rank = new Map<string, number>();
  nodes.forEach((n) => rank.set(n.id, 0));
  for (let pass = 0; pass < nodes.length; pass++) {
    let changed = false;
    for (const e of edges) {
      if (e.from === e.to || backEdges.has(`${e.from}->${e.to}`)) continue;
      const nextRank = (rank.get(e.from) ?? 0) + 1;
      if (nextRank > (rank.get(e.to) ?? 0)) {
        rank.set(e.to, nextRank);
        changed = true;
      }
    }
    if (!changed) break;
  }

  const maxRank = Math.max(0, ...rank.values());
  const depth = new Map(rank);
  if (reverse) {
    nodes.forEach((n) => rank.set(n.id, maxRank - (rank.get(n.id) ?? 0)));
  }

  const layers: FlowNode[][] = Array.from({ length: maxRank + 1 }, () => []);
  nodes.forEach((n) => layers[rank.get(n.id) ?? 0].push(n));

  // Simple barycenter pass to reduce edge crossings
  const orderIdx = new Map<string, number>();
  const refreshOrder = () => {
    layers.forEach((layer) => layer.forEach((n, idx) => orderIdx.set(n.id, idx)));
  };
  refreshOrder();
  for (let r = 1; r < layers.length; r++) {
    layers[r].sort((a, b) => {
      const parentsOf = (id: string) =>
        edges
          .filter((e) => e.to === id && (rank.get(e.from) ?? 0) < r)
          .map((e) => orderIdx.get(e.from) ?? 0);
      const pa = parentsOf(a.id);
      const pb = parentsOf(b.id);
      const avgA = pa.length ? pa.reduce((s, v) => s + v, 0) / pa.length : 0;
      const avgB = pb.length ? pb.reduce((s, v) => s + v, 0) / pb.length : 0;
      return avgA - avgB;
    });
    refreshOrder();
  }

  const measured = new Map<string, { w: number; h: number; lines: string[] }>();
  nodes.forEach((n) => measured.set(n.id, measureNode(n)));

  const pad = 28;
  const gapMain: number = isHorizontal ? 68 : 54;
  const gapCross = isHorizontal ? 32 : 36;

  // A label between neighbouring columns needs the room it takes.
  const gaps = layers.map(() => gapMain);
  if (isHorizontal) {
    for (const e of edges) {
      const a = rank.get(e.from) ?? 0;
      const b = rank.get(e.to) ?? 0;
      const box = Math.abs(a - b) === 1 ? labelBox(e, 0, 0) : undefined;
      if (box) gaps[Math.min(a, b)] = Math.max(gaps[Math.min(a, b)], box.w + 28);
    }
  }

  const reach = new Map(nodes.map((n) => [n.id, loopReach(n.id, edges)]));
  if (isHorizontal) {
    nodes.forEach((n) => {
      const r = rank.get(n.id) ?? 0;
      if (reach.get(n.id)) gaps[r] = Math.max(gaps[r], reach.get(n.id)! + 16);
    });
  }
  /** Room a loop needs before the next node of a row. */
  const beside = (n: FlowNode) => (isHorizontal ? 0 : reach.get(n.id)!);

  // Measure each layer's main & cross spans
  const layerSizes = layers.map((layer) => {
    const mainMax = Math.max(
      36,
      ...layer.map((n) => {
        const m = measured.get(n.id)!;
        return isHorizontal ? m.w : m.h;
      }),
    );
    const crossSum =
      layer.reduce((sum, n) => {
        const m = measured.get(n.id)!;
        return sum + (isHorizontal ? m.h : m.w) + beside(n);
      }, 0) +
      Math.max(0, layer.length - 1) * gapCross;
    return { mainMax, crossSum };
  });

  // The least cross span fills the least width or height below, so a small diagram is centred.
  const maxCross = Math.max(isHorizontal ? 64 : 224, ...layerSizes.map((s) => s.crossSum));
  const placed = new Map<string, PlacedNode>();

  let mainCursor = pad;
  const spans: { start: number; end: number }[] = [];
  layers.forEach((layer, r) => {
    const { mainMax, crossSum } = layerSizes[r];
    let crossCursor = pad + (maxCross - crossSum) / 2;
    for (const n of layer) {
      const m = measured.get(n.id)!;
      if (isHorizontal) {
        const x = mainCursor + (mainMax - m.w) / 2;
        const y = crossCursor;
        placed.set(n.id, { node: n, x, y, w: m.w, h: m.h, rank: r });
        crossCursor += m.h + gapCross;
      } else {
        const x = crossCursor;
        const y = mainCursor + (mainMax - m.h) / 2;
        placed.set(n.id, { node: n, x, y, w: m.w, h: m.h, rank: r });
        crossCursor += m.w + gapCross + beside(n);
      }
    }
    spans.push({ start: mainCursor, end: mainCursor + mainMax });
    mainCursor += mainMax + gaps[r];
  });

  // Compute subgraph bounding boxes
  const subgraphBoxes = model.subgraphs
    .map((sg) => {
      const members = Array.from(placed.values()).filter((p) => p.node.subgraph === sg.id);
      if (!members.length) return null;
      const minX = Math.min(...members.map((p) => p.x)) - 14;
      const minY = Math.min(...members.map((p) => p.y)) - 28;
      const maxX = Math.max(...members.map((p) => p.x + p.w)) + 14;
      const maxY = Math.max(...members.map((p) => p.y + p.h)) + 14;
      return { ...sg, x: minX, y: minY, w: maxX - minX, h: maxY - minY };
    })
    .filter((b): b is { id: string; title: string; x: number; y: number; w: number; h: number } => Boolean(b));

  const direct: EdgeRoute[] = [];
  const detours: FlowEdge[] = [];
  const others = Array.from(placed.values());
  for (const edge of edges) {
    const a = placed.get(edge.from);
    const b = placed.get(edge.to);
    if (!a || !b) continue;
    if (edge.from === edge.to) {
      direct.push(selfRoute(edge, a));
      continue;
    }
    const { route, at } = directRoute(edge, a, b, isHorizontal);
    const against = (depth.get(edge.to) ?? 0) <= (depth.get(edge.from) ?? 0);
    const crosses = () =>
      Array.from({ length: 23 }, (_, i) => at((i + 1) / 24)).some((p) =>
        others.some((n) => n !== a && n !== b && p.x > n.x && p.x < n.x + n.w && p.y > n.y && p.y < n.y + n.h),
      );
    if (against || crosses()) detours.push(edge);
    else direct.push(route);
  }

  const boxes = [...others, ...subgraphBoxes];
  const nodesEdge = Math.max(
    ...boxes.map((n) => (isHorizontal ? n.y + n.h : n.x + n.w)),
    ...direct
      .filter((r) => r.edge.from === r.edge.to)
      .map((r) => (isHorizontal ? 0 : Math.max(r.points[1].x, r.label ? r.label.x + r.label.w : 0))),
  );
  const routed = [...direct, ...laneRoutes(detours, placed, spans, nodesEdge, isHorizontal, edges.filter((e) => e.from === e.to))];
  const routes = edges.flatMap((edge) => routed.find((r) => r.edge === edge) ?? []);

  const labels = routes.flatMap((r) => r.label ?? []);
  const points = routes.flatMap((r) => r.points);
  const all = [...boxes, ...labels, ...points.map((p) => ({ ...p, w: 0, h: 0 }))];
  // A label near the left or top may reach past it: move everything back into view.
  const dx = Math.max(0, 4 - Math.min(...all.map((n) => n.x)));
  const dy = Math.max(0, 4 - Math.min(...all.map((n) => n.y)));
  const width = Math.round(Math.max(280, dx + Math.max(...all.map((n) => n.x + n.w)) + pad));
  const height = Math.round(Math.max(120, dy + Math.max(...all.map((n) => n.y + n.h)) + pad));

  return { placed, measured, subgraphBoxes, routes, width, height, dx, dy };
}

/** Diagram text stays readable: a wider diagram scrolls instead of shrinking past this. */
const MIN_SCALE = 0.9;

const diagramSize = (width: number): React.CSSProperties => ({
  maxWidth: `${width}px`,
  minWidth: `${Math.ceil(width * MIN_SCALE)}px`,
});

export function scrollCue(scrollLeft: number, clientWidth: number, scrollWidth: number) {
  return { left: scrollLeft > 1, right: scrollLeft + clientWidth < scrollWidth - 1 };
}

function SidewaysScroll({ children }: { children: React.ReactNode }) {
  const ref = React.useRef<HTMLDivElement | null>(null);
  const [cue, setCue] = React.useState({ left: false, right: false });

  const sync = React.useCallback(() => {
    const el = ref.current;
    if (!el) return;
    const next = scrollCue(el.scrollLeft, el.clientWidth, el.scrollWidth);
    setCue((prev) => (prev.left === next.left && prev.right === next.right ? prev : next));
  }, []);

  React.useEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(sync);
    observer.observe(el);
    if (el.firstElementChild) observer.observe(el.firstElementChild);
    return () => observer.disconnect();
  }, [sync]);

  const fade = "pointer-events-none absolute inset-y-0 flex w-10 items-center from-surface to-transparent";
  return (
    <div dir="ltr" className="relative">
      <div
        ref={ref}
        onScroll={sync}
        role={cue.left || cue.right ? "group" : undefined}
        aria-label={cue.left || cue.right ? "Diagram, scrolls sideways" : undefined}
        tabIndex={cue.left || cue.right ? 0 : undefined}
        className="overflow-x-auto overscroll-x-contain px-3 py-4"
      >
        {children}
      </div>
      {cue.left ? (
        <span aria-hidden="true" className={cn(fade, "left-0 justify-start bg-linear-to-r")}>
          <ChevronLeft className="size-4 text-muted-foreground" />
        </span>
      ) : null}
      {cue.right ? (
        <span aria-hidden="true" className={cn(fade, "right-0 justify-end bg-linear-to-l")}>
          <ChevronRight className="size-4 text-muted-foreground" />
        </span>
      ) : null}
    </div>
  );
}

function FlowchartSvg({
  model,
  svgRef,
}: {
  model: FlowchartModel;
  svgRef: React.RefObject<SVGSVGElement | null>;
}) {
  const markerId = React.useId().replace(/:/g, "");
  const layout = React.useMemo(() => layoutFlowchart(model), [model]);

  return (
    <svg
      ref={svgRef}
      viewBox={`0 0 ${layout.width} ${layout.height}`}
      role="img"
      aria-label={model.variant === "state" ? "State diagram" : "Flowchart diagram"}
      className="mx-auto block h-auto w-full select-none"
      style={diagramSize(layout.width)}
    >
      <defs>
        <marker
          id={`${markerId}-end`}
          viewBox="0 0 10 10"
          refX="8.5"
          refY="5"
          markerWidth="7"
          markerHeight="7"
          orient="auto-start-reverse"
        >
          <path d="M 0 1.2 L 9 5 L 0 8.8 z" fill="var(--muted)" />
        </marker>
        <marker id={`${markerId}-circle`} viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7">
          <circle cx="5" cy="5" r="3.6" fill="var(--muted)" />
        </marker>
        <marker
          id={`${markerId}-cross`}
          viewBox="0 0 10 10"
          refX="8"
          refY="5"
          markerWidth="8"
          markerHeight="8"
          orient="auto-start-reverse"
        >
          <path d="M 2 2 L 8 8 M 8 2 L 2 8" stroke="var(--muted)" strokeWidth="1.6" />
        </marker>
      </defs>

      <g transform={`translate(${layout.dx} ${layout.dy})`}>

      {/* Subgraphs */}
      {layout.subgraphBoxes.map((sg) => (
        <g key={sg.id}>
          <rect
            x={sg.x}
            y={sg.y}
            width={sg.w}
            height={sg.h}
            rx={12}
            fill="var(--subtle)"
            stroke="var(--strong-rule)"
            strokeDasharray="4 3"
            strokeWidth={1.2}
          />
          <text
            x={sg.x + 12}
            y={sg.y + 16}
            fill="var(--muted)"
            fontSize="11"
            fontWeight="600"
            fontFamily="var(--font-sans-stack)"
          >
            {sg.title}
          </text>
        </g>
      ))}

      {/* Edges */}
      {layout.routes.map(({ edge, d }, idx) => {
        if (edge.style === "invisible") return null;
        const marker = edge.head ?? (edge.arrow ? "end" : null);
        const end = marker ? `url(#${markerId}-${marker})` : undefined;
        return (
          <path
            key={idx}
            d={d}
            fill="none"
            stroke="var(--muted)"
            strokeWidth={edge.style === "thick" ? 2.6 : 1.5}
            strokeDasharray={edge.style === "dashed" ? "5 4" : undefined}
            markerEnd={end}
            markerStart={edge.bidirectional ? end : undefined}
          />
        );
      })}

      {/* Nodes */}
      {model.nodes.map((node) => {
        const p = layout.placed.get(node.id);
        const m = layout.measured.get(node.id);
        if (!p || !m) return null;
        const cx = p.x + p.w / 2;
        const cy = p.y + p.h / 2;

        return (
          <g key={node.id}>
            {node.shape === "start" ? (
              <circle cx={cx} cy={cy} r={9} fill="var(--ink)" />
            ) : node.shape === "end" ? (
              <>
                <circle cx={cx} cy={cy} r={11} fill="none" stroke="var(--ink)" strokeWidth={1.8} />
                <circle cx={cx} cy={cy} r={6} fill="var(--ink)" />
              </>
            ) : node.shape === "diamond" ? (
              <polygon
                points={`${cx},${p.y} ${p.x + p.w},${cy} ${cx},${p.y + p.h} ${p.x},${cy}`}
                fill="var(--elevated)"
                stroke="var(--chart-2)"
                strokeWidth={1.6}
              />
            ) : node.shape === "circle" ? (
              <circle
                cx={cx}
                cy={cy}
                r={p.w / 2}
                fill="var(--elevated)"
                stroke="var(--chart-1)"
                strokeWidth={1.6}
              />
            ) : node.shape === "hexagon" ? (
              <polygon
                points={`${p.x + 14},${p.y} ${p.x + p.w - 14},${p.y} ${p.x + p.w},${cy} ${p.x + p.w - 14},${p.y + p.h} ${p.x + 14},${p.y + p.h} ${p.x},${cy}`}
                fill="var(--elevated)"
                stroke="var(--chart-3)"
                strokeWidth={1.6}
              />
            ) : node.shape === "cylinder" ? (
              <>
                <path
                  d={`M${p.x},${p.y + 8} v${p.h - 16} a${p.w / 2},8 0 0,0 ${p.w},0 v-${p.h - 16}`}
                  fill="var(--elevated)"
                  stroke="var(--chart-4)"
                  strokeWidth={1.6}
                />
                <ellipse
                  cx={cx}
                  cy={p.y + 8}
                  rx={p.w / 2}
                  ry={8}
                  fill="var(--subtle)"
                  stroke="var(--chart-4)"
                  strokeWidth={1.6}
                />
              </>
            ) : (
              <rect
                x={p.x}
                y={p.y}
                width={p.w}
                height={p.h}
                rx={node.shape === "stadium" ? p.h / 2 : node.shape === "round" ? 12 : 8}
                fill="var(--elevated)"
                stroke="var(--strong-rule)"
                strokeWidth={1.5}
              />
            )}

            {m.lines.length > 0 ? (
              <text
                x={cx}
                y={cy - ((m.lines.length - 1) * 16) / 2 + (node.shape === "cylinder" ? 4 : 0)}
                textAnchor="middle"
                dominantBaseline="middle"
                fill="var(--ink)"
                fontSize="12.5"
                fontWeight="500"
                fontFamily="var(--font-sans-stack)"
              >
                {m.lines.map((line, li) => (
                  <tspan key={li} x={cx} dy={li === 0 ? 0 : 16}>
                    {line}
                  </tspan>
                ))}
              </text>
            ) : null}
          </g>
        );
      })}

      {/* Edge labels last, so no node or path hides one */}
      {layout.routes.map(({ label }, idx) =>
        label ? (
          <g key={idx}>
            <rect
              x={label.x}
              y={label.y}
              width={label.w}
              height={label.h}
              rx={6}
              fill="var(--surface)"
              stroke="var(--rule)"
              strokeWidth={1}
            />
            <text
              x={label.x + label.w / 2}
              y={label.y + label.h / 2}
              textAnchor="middle"
              dominantBaseline="middle"
              fill="var(--ink)"
              fontSize="11"
              fontFamily="var(--font-sans-stack)"
            >
              {label.text}
            </text>
          </g>
        ) : null,
      )}
      </g>
    </svg>
  );
}

/* --- Sequence Diagram SVG Renderer --------------------------------------------------- */

function SequenceSvg({
  model,
  svgRef,
}: {
  model: SequenceModel;
  svgRef: React.RefObject<SVGSVGElement | null>;
}) {
  const markerId = React.useId().replace(/:/g, "");
  const count = model.participants.length;
  const colW = Math.max(132, Math.min(180, Math.round(640 / Math.max(2, count))));
  const padX = 30;
  // A message to oneself writes its words to the right of the lifeline, past the last column.
  const selfRight = model.steps.map((step) =>
    step.kind === "message" && step.from === step.to
      ? padX * 2 + colW * (model.participants.findIndex((p) => p.id === step.from) + 0.5) + 42 + step.label.length * 6.4
      : 0,
  );
  const width = Math.round(Math.max(320, padX * 2 + count * colW, ...selfRight));
  const headY = 18;
  const headH = 34;
  const rowH = 42;
  const bodyTop = headY + headH + 22;
  const bodyBottom = bodyTop + model.steps.length * rowH + 14;
  const height = bodyBottom + headH + 20;

  const xOf = new Map<string, number>();
  model.participants.forEach((p, idx) => {
    xOf.set(p.id, padX + colW * (idx + 0.5));
  });

  return (
    <svg
      ref={svgRef}
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label="Sequence diagram"
      className="mx-auto block h-auto w-full select-none"
      style={diagramSize(width)}
    >
      <defs>
        <marker
          id={`${markerId}-seq`}
          viewBox="0 0 10 10"
          refX="8.5"
          refY="5"
          markerWidth="7"
          markerHeight="7"
          orient="auto"
        >
          <path d="M 0 1.2 L 9 5 L 0 8.8 z" fill="var(--ink)" />
        </marker>
      </defs>

      {/* Lifelines */}
      {model.participants.map((p) => {
        const cx = xOf.get(p.id)!;
        const boxW = Math.min(colW - 14, Math.max(76, p.label.length * 7.8 + 24));
        return (
          <g key={p.id}>
            <line
              x1={cx}
              x2={cx}
              y1={headY + headH}
              y2={bodyBottom}
              stroke="var(--strong-rule)"
              strokeDasharray="4 4"
              strokeWidth={1.2}
            />
            {[headY, bodyBottom].map((yPos, bi) => (
              <g key={bi}>
                <rect
                  x={cx - boxW / 2}
                  y={yPos}
                  width={boxW}
                  height={headH}
                  rx={p.actor ? headH / 2 : 8}
                  fill="var(--elevated)"
                  stroke="var(--strong-rule)"
                  strokeWidth={1.4}
                />
                <text
                  x={cx}
                  y={yPos + headH / 2}
                  textAnchor="middle"
                  dominantBaseline="middle"
                  fill="var(--ink)"
                  fontSize="12"
                  fontWeight="600"
                  fontFamily="var(--font-sans-stack)"
                >
                  {p.label.length > 18 ? `${p.label.slice(0, 17)}…` : p.label}
                </text>
              </g>
            ))}
          </g>
        );
      })}

      {/* Steps */}
      {model.steps.map((step, idx) => {
        const y = bodyTop + idx * rowH + rowH * 0.5;
        if (step.kind === "divider") {
          return (
            <g key={idx}>
              <line
                x1={padX}
                x2={width - padX}
                y1={y}
                y2={y}
                stroke="var(--rule)"
                strokeDasharray="3 3"
              />
              <rect
                x={padX + 6}
                y={y - 10}
                width={Math.min(260, step.label.length * 7.2 + 18)}
                height={20}
                rx={6}
                fill="var(--subtle)"
                stroke="var(--strong-rule)"
              />
              <text
                x={padX + 15}
                y={y}
                dominantBaseline="middle"
                fill="var(--muted)"
                fontSize="11"
                fontWeight="600"
                fontFamily="var(--font-sans-stack)"
              >
                {step.label}
              </text>
            </g>
          );
        }
        if (step.kind === "note") {
          const xs = step.participants.map((p) => xOf.get(p) ?? padX + colW / 2);
          const minX = Math.min(...xs);
          const maxX = Math.max(...xs);
          const noteW = Math.max(120, Math.min(260, step.text.length * 6.8 + 20));
          const nx =
            step.position === "right"
              ? Math.min(width - padX - noteW, maxX + 12)
              : step.position === "left"
                ? Math.max(padX, minX - noteW - 12)
                : Math.max(padX, Math.min(width - padX - noteW, (minX + maxX) / 2 - noteW / 2));
          return (
            <g key={idx}>
              <rect
                x={nx}
                y={y - 13}
                width={noteW}
                height={26}
                rx={7}
                fill="var(--info-tint)"
                stroke="var(--info-border)"
                strokeWidth={1.2}
              />
              <text
                x={nx + noteW / 2}
                y={y}
                textAnchor="middle"
                dominantBaseline="middle"
                fill="var(--ink)"
                fontSize="11.5"
                fontFamily="var(--font-sans-stack)"
              >
                {step.text.length > 34 ? `${step.text.slice(0, 33)}…` : step.text}
              </text>
            </g>
          );
        }

        const x1 = xOf.get(step.from);
        const x2 = xOf.get(step.to);
        if (x1 === undefined || x2 === undefined) return null;

        if (x1 === x2) {
          return (
            <g key={idx}>
              <path
                d={`M${x1},${y - 8} H${x1 + 36} V${y + 10} H${x1 + 2}`}
                fill="none"
                stroke="var(--ink)"
                strokeWidth={1.4}
                strokeDasharray={step.dashed ? "5 4" : undefined}
                markerEnd={`url(#${markerId}-seq)`}
              />
              <text
                x={x1 + 42}
                y={y + 1}
                dominantBaseline="middle"
                fill="var(--ink)"
                fontSize="11.5"
                fontFamily="var(--font-sans-stack)"
              >
                {step.label}
              </text>
            </g>
          );
        }

        const dir = x2 > x1 ? 1 : -1;
        return (
          <g key={idx}>
            <line
              x1={x1}
              y1={y + 4}
              x2={x2 - dir * 3}
              y2={y + 4}
              stroke="var(--ink)"
              strokeWidth={1.4}
              strokeDasharray={step.dashed ? "5 4" : undefined}
              markerEnd={`url(#${markerId}-seq)`}
            />
            <text
              x={(x1 + x2) / 2}
              y={y - 6}
              textAnchor="middle"
              dominantBaseline="middle"
              fill="var(--ink)"
              fontSize="11.5"
              fontFamily="var(--font-sans-stack)"
            >
              {step.label.length > 42 ? `${step.label.slice(0, 41)}…` : step.label}
            </text>
          </g>
        );
      })}
    </svg>
  );
}

/* --- Timeline Visual Renderer -------------------------------------------------------- */

function TimelineView({ model }: { model: TimelineModel }) {
  return (
    <div className="grid gap-3 px-4 py-4">
      {model.title ? (
        <h4 className="m-0 text-sm font-semibold text-foreground">{model.title}</h4>
      ) : null}
      <ol className="m-0 grid list-none gap-3 border-s-2 border-border-strong ps-4">
        {model.entries.map((entry, idx) => (
          <li key={idx} className="relative grid gap-1">
            <span
              aria-hidden="true"
              className="absolute -start-[1.34rem] top-1.5 size-2.5 rounded-full border-2 border-surface bg-primary"
            />
            <div className="flex flex-wrap items-baseline gap-2">
              <strong className="text-xs font-semibold text-foreground">{entry.period}</strong>
              {entry.section ? (
                <span className="rounded-full border border-border bg-subtle px-2 py-0.5 text-[0.7rem] text-muted-foreground">
                  {entry.section}
                </span>
              ) : null}
            </div>
            <ul className="m-0 grid list-none gap-1 p-0 text-sm text-muted-foreground">
              {entry.events.map((ev, ei) => (
                <li key={ei} className="text-foreground">
                  {ev}
                </li>
              ))}
            </ul>
          </li>
        ))}
      </ol>
    </div>
  );
}

/* --- Source view --------------------------------------------------------------------- */

function CopySourceButton({ source }: { source: string }) {
  const [copied, setCopied] = React.useState(false);
  const handleCopy = async () => {
    if (!navigator.clipboard?.writeText) return;
    try {
      await navigator.clipboard.writeText(source);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      // Clipboard blocked
    }
  };
  return (
    <button
      type="button"
      onClick={handleCopy}
      className="pointer-coarse:min-h-10 inline-flex min-h-7.5 items-center gap-1 whitespace-nowrap rounded-md px-2 text-xs font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground"
    >
      {copied ? (
        <Check className="size-3.5 shrink-0 text-ok" aria-hidden="true" />
      ) : (
        <Copy className="size-3.5 shrink-0" aria-hidden="true" />
      )}
      <span>{copied ? "Copied" : "Copy"}</span>
    </button>
  );
}

function SourceText({ source }: { source: string }) {
  return (
    <pre
      dir="ltr"
      className="m-0 overflow-x-auto bg-code-bg px-4 py-3 font-mono text-[0.8rem] leading-relaxed text-foreground"
    >
      <code>{source}</code>
    </pre>
  );
}

/** A diagram type this page does not draw: its source, and a line saying so. */
export function MermaidSourceCard({ type, rawSource }: { type: string; rawSource: string }) {
  return (
    <div className="min-w-0 overflow-hidden rounded-xl border border-border bg-surface [overflow-wrap:normal]">
      <div className="flex items-center justify-between gap-2 border-b border-border bg-code-head px-3 py-1.5">
        <div className="flex min-w-0 items-center gap-2">
          <GitBranch className="size-3.5 shrink-0 text-accent-text" aria-hidden="true" />
          <span className="truncate text-xs font-semibold text-foreground">{type}</span>
        </div>
        <CopySourceButton source={rawSource} />
      </div>
      <p className="m-0 border-b border-border px-4 py-2 text-xs text-muted-foreground">
        This diagram type is shown as its source.
      </p>
      <SourceText source={rawSource} />
    </div>
  );
}

/* --- Public MermaidDiagramCard Component --------------------------------------------- */

export const MermaidDiagramCard = React.memo(function MermaidDiagramCard({
  model,
  rawSource,
  onExpand,
}: {
  model: MermaidModel;
  rawSource: string;
  onExpand?: (payload: { title: string; svg: SVGSVGElement }) => void;
}) {
  const [view, setView] = React.useState("diagram");
  const svgRef = React.useRef<SVGSVGElement | null>(null);

  if (model.kind === "pie") {
    return <ChartCard spec={model.spec} rawSource={rawSource} onExpand={onExpand} />;
  }

  const label =
    model.kind === "sequence"
      ? "Sequence diagram"
      : model.kind === "timeline"
        ? model.title || "Timeline"
        : model.variant === "state"
          ? "State diagram"
          : "Flowchart";

  return (
    <Tabs.Root
      className="min-w-0 overflow-hidden rounded-xl border border-border bg-surface [overflow-wrap:normal]"
      value={view}
      onValueChange={setView}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-code-head px-3 py-1.5">
        <div className="flex min-w-0 items-center gap-2">
          <GitBranch className="size-3.5 shrink-0 text-accent-text" aria-hidden="true" />
          <span className="truncate text-xs font-semibold text-foreground">{label}</span>
        </div>

        <div className="flex w-full flex-wrap items-center justify-between gap-1 sm:w-auto sm:justify-end">
          <Tabs.List
            aria-label="Diagram view"
            className="inline-flex items-center rounded-lg border border-border bg-subtle p-0.5"
          >
            {(["diagram", "source"] as const).map((tab) => (
              <Tabs.Trigger
                key={tab}
                value={tab}
                className="inline-flex min-h-7.5 min-w-7.5 items-center gap-1 whitespace-nowrap rounded-md px-2 text-xs font-medium text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring data-[state=active]:bg-surface data-[state=active]:text-foreground data-[state=active]:shadow-xs pointer-coarse:min-h-10 pointer-coarse:min-w-10"
              >
                {tab === "diagram" ? (
                  <GitBranch className="size-3 shrink-0" aria-hidden="true" />
                ) : (
                  <Code2 className="size-3 shrink-0" aria-hidden="true" />
                )}
                <span className="capitalize">{tab}</span>
              </Tabs.Trigger>
            ))}
          </Tabs.List>

          <div className="flex items-center gap-0.5 sm:gap-1">
            {view === "diagram" && model.kind !== "timeline" ? (
              <>
                <button
                  type="button"
                  title="Download PNG"
                  aria-label="Download diagram as PNG"
                  onClick={() => svgRef.current && downloadSvgAsPng(svgRef.current, label, "diagram")}
                  className="pointer-coarse:min-h-10 pointer-coarse:min-w-10 inline-flex min-h-7.5 min-w-7.5 items-center justify-center gap-1 whitespace-nowrap rounded-md px-2 text-xs font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground"
                >
                  <Download className="size-3.5 shrink-0" aria-hidden="true" />
                  <span className="hidden sm:inline">PNG</span>
                </button>
                <button
                  type="button"
                  title="Download SVG"
                  aria-label="Download diagram as SVG"
                  onClick={() => svgRef.current && downloadSvgElement(svgRef.current, label, "diagram")}
                  className="pointer-coarse:min-h-10 pointer-coarse:min-w-10 inline-flex min-h-7.5 min-w-7.5 items-center justify-center whitespace-nowrap rounded-md px-2 text-xs font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground"
                >
                  <span>SVG</span>
                </button>
                {onExpand ? (
                  <button
                    type="button"
                    title="Expand diagram"
                    aria-label="Expand diagram"
                    onClick={() => svgRef.current && onExpand({ title: label, svg: svgRef.current })}
                    className="pointer-coarse:size-10 inline-grid size-7.5 place-items-center rounded-md text-muted-foreground transition-colors hover:bg-hover hover:text-foreground"
                  >
                    <Maximize2 className="size-3.5" aria-hidden="true" />
                  </button>
                ) : null}
              </>
            ) : (
              <CopySourceButton source={rawSource} />
            )}
          </div>
        </div>
      </div>

      <Tabs.Content value="diagram">
        {model.kind === "timeline" ? (
          <TimelineView model={model} />
        ) : (
          <SidewaysScroll>
            {model.kind === "sequence" ? (
              <SequenceSvg model={model} svgRef={svgRef} />
            ) : (
              <FlowchartSvg model={model} svgRef={svgRef} />
            )}
          </SidewaysScroll>
        )}
      </Tabs.Content>
      <Tabs.Content value="source">
        <SourceText source={rawSource} />
      </Tabs.Content>
    </Tabs.Root>
  );
});
