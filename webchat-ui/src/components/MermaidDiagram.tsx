import * as React from "react";
import {
  Check,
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
export type EdgeStyle = "solid" | "dashed" | "thick";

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
  bidirectional?: boolean;
}

export interface FlowSubgraph {
  id: string;
  title: string;
}

export interface FlowchartModel {
  kind: "flowchart";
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

function cleanText(raw: string, max = 120): string {
  return raw
    .replace(/<br\s*\/?>/gi, "\n")
    .replace(/^["']|["']$/g, "")
    .trim()
    .slice(0, max);
}

/* --- Flowchart / State Diagram Parser ------------------------------------------------ */

function parseNodeToken(raw: string): { id: string; label?: string; shape?: FlowShape } | null {
  const s = raw.trim();
  if (!s) return null;
  // Match id followed by optional shape delimiters
  const patterns: [RegExp, FlowShape][] = [
    [/^([A-Za-z0-9_.-]+)\s*\(\[([^\]]*)\]\)$/, "stadium"],
    [/^([A-Za-z0-9_.-]+)\s*\[\(([^)]*)\)\]$/, "cylinder"],
    [/^([A-Za-z0-9_.-]+)\s*\(\(([^)]*)\)\)$/, "circle"],
    [/^([A-Za-z0-9_.-]+)\s*\{\{([^}]*)\}\}$/, "hexagon"],
    [/^([A-Za-z0-9_.-]+)\s*\[\[([^\]]*)\]\]$/, "rect"],
    [/^([A-Za-z0-9_.-]+)\s*\[([^\]]*)\]$/, "rect"],
    [/^([A-Za-z0-9_.-]+)\s*\(([^)]*)\)$/, "round"],
    [/^([A-Za-z0-9_.-]+)\s*\{([^}]*)\}$/, "diamond"],
  ];
  for (const [rx, shape] of patterns) {
    const m = s.match(rx);
    if (m) {
      return { id: m[1], label: cleanText(m[2]), shape };
    }
  }
  const bare = s.match(/^([A-Za-z0-9_.-]+)$/);
  if (bare) return { id: bare[1] };
  return null;
}

const EDGE_RE =
  /(<-->|<==>|<-.->|-->|==>|-.->|---|===|-.-|--\s+[^-][^]*?\s+-->|==\s+[^=][^]*?\s+==>|-\.\s+[^.][^]*?\s+\.->)(?:\|([^|]*)\|)?/;

function splitEdgeChain(line: string): { nodes: string[]; connectors: { raw: string; pipeLabel?: string }[] } | null {
  const nodes: string[] = [];
  const connectors: { raw: string; pipeLabel?: string }[] = [];
  let rest = line;

  while (true) {
    const m = EDGE_RE.exec(rest);
    if (!m || m.index === undefined) break;
    const left = rest.slice(0, m.index).trim();
    if (!left) return null;
    nodes.push(left);
    connectors.push({ raw: m[1].trim(), pipeLabel: m[2]?.trim() });
    rest = rest.slice(m.index + m[0].length).trim();
  }
  if (!connectors.length || !rest) return null;
  nodes.push(rest);
  return { nodes, connectors };
}

function classifyConnector(raw: string, pipeLabel?: string): { style: EdgeStyle; arrow: boolean; bidirectional: boolean; label?: string } {
  let label = pipeLabel ? cleanText(pipeLabel, 64) : undefined;
  let style: EdgeStyle = "solid";
  let arrow = true;
  let bidirectional = false;

  if (raw.startsWith("<")) bidirectional = true;
  if (raw.includes("==") || raw.startsWith("==")) style = "thick";
  else if (raw.includes(".")) style = "dashed";
  if (raw === "---" || raw === "===" || raw === "-.-") arrow = false;

  if (!label) {
    const inlineSolid = raw.match(/^--\s+(.+?)\s+-->?$/);
    const inlineThick = raw.match(/^==\s+(.+?)\s+==>?$/);
    const inlineDash = raw.match(/^-\.\s+(.+?)\s+\.->?$/);
    const found = inlineSolid?.[1] || inlineThick?.[1] || inlineDash?.[1];
    if (found) label = cleanText(found, 64);
  }
  return { style, arrow, bidirectional, label };
}

function parseFlowchart(lines: string[], header: string): FlowchartModel | null {
  const dirMatch = header.match(/^(?:flowchart|graph)\s+(TD|TB|LR|RL|BT)\b/i);
  const rawDir = (dirMatch?.[1] || "TD").toUpperCase();
  const direction: FlowDirection = rawDir === "TB" ? "TD" : (rawDir as FlowDirection);

  const nodeMap = new Map<string, FlowNode>();
  const edges: FlowEdge[] = [];
  const subgraphs: FlowSubgraph[] = [];
  const subgraphStack: string[] = [];

  const ensureNode = (token: string): string | null => {
    const parsed = parseNodeToken(token);
    if (!parsed) return null;
    const existing = nodeMap.get(parsed.id);
    if (existing) {
      if (parsed.label) existing.label = parsed.label;
      if (parsed.shape) existing.shape = parsed.shape;
      if (!existing.subgraph && subgraphStack.length) {
        existing.subgraph = subgraphStack[subgraphStack.length - 1];
      }
      return parsed.id;
    }
    if (nodeMap.size >= MAX_NODES) return null;
    nodeMap.set(parsed.id, {
      id: parsed.id,
      label: parsed.label || parsed.id,
      shape: parsed.shape || "rect",
      subgraph: subgraphStack[subgraphStack.length - 1],
    });
    return parsed.id;
  };

  for (const rawLine of lines) {
    const line = rawLine.replace(/%%.*$/, "").trim();
    if (!line) continue;
    if (/^(?:style|classDef|class|click|linkStyle|direction)\b/i.test(line)) continue;

    const sg = line.match(/^subgraph\s+([^\s[\]]+)(?:\s*\[([^\]]+)\])?(?:\s+(.+))?$/i);
    if (sg) {
      const id = sg[1].replace(/^["']|["']$/g, "");
      const title = cleanText(sg[2] || sg[3] || sg[1], 64);
      subgraphs.push({ id, title });
      subgraphStack.push(id);
      continue;
    }
    if (/^end$/i.test(line)) {
      subgraphStack.pop();
      continue;
    }

    const statements = line.split(";").map((s) => s.trim()).filter(Boolean);
    for (const stmt of statements) {
      const chain = splitEdgeChain(stmt);
      if (chain) {
        for (let i = 0; i < chain.connectors.length; i++) {
          const fromParts = chain.nodes[i].split(/\s*&\s*/).map((p) => p.trim()).filter(Boolean);
          const toParts = chain.nodes[i + 1].split(/\s*&\s*/).map((p) => p.trim()).filter(Boolean);
          const conn = classifyConnector(chain.connectors[i].raw, chain.connectors[i].pipeLabel);
          for (const fp of fromParts) {
            const fromId = ensureNode(fp);
            if (!fromId) continue;
            for (const tp of toParts) {
              const toId = ensureNode(tp);
              if (!toId || edges.length >= MAX_EDGES) continue;
              edges.push({
                from: fromId,
                to: toId,
                label: conn.label,
                style: conn.style,
                arrow: conn.arrow,
                bidirectional: conn.bidirectional,
              });
            }
          }
        }
      } else {
        ensureNode(stmt);
      }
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

function parseStateDiagram(lines: string[]): FlowchartModel | null {
  const nodeMap = new Map<string, FlowNode>();
  const edges: FlowEdge[] = [];
  let startCount = 0;
  let endCount = 0;
  let direction: FlowDirection = "TD";

  const ensureState = (raw: string, isFrom: boolean): string | null => {
    const trimmed = raw.trim();
    if (trimmed === "[*]") {
      const id = isFrom ? `__start_${startCount++}` : `__end_${endCount++}`;
      nodeMap.set(id, { id, label: "", shape: isFrom ? "start" : "end" });
      return id;
    }
    if (!/^[A-Za-z0-9_.-]+$/.test(trimmed)) return null;
    if (!nodeMap.has(trimmed)) {
      if (nodeMap.size >= MAX_NODES) return null;
      nodeMap.set(trimmed, { id: trimmed, label: trimmed, shape: "round" });
    }
    return trimmed;
  };

  for (const rawLine of lines) {
    const line = rawLine.replace(/%%.*$/, "").trim();
    if (!line) continue;
    const dir = line.match(/^direction\s+(LR|RL|TB|TD|BT)$/i);
    if (dir) {
      const d = dir[1].toUpperCase();
      direction = d === "TB" ? "TD" : (d as FlowDirection);
      continue;
    }
    const alias = line.match(/^state\s+"([^"]+)"\s+as\s+([A-Za-z0-9_.-]+)$/i);
    if (alias) {
      if (nodeMap.size < MAX_NODES) {
        nodeMap.set(alias[2], { id: alias[2], label: cleanText(alias[1]), shape: "round" });
      }
      continue;
    }
    const trans = line.match(/^(\[\*\]|[A-Za-z0-9_.-]+)\s*-->\s*(\[\*\]|[A-Za-z0-9_.-]+)(?:\s*:\s*(.+))?$/);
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
    const desc = line.match(/^([A-Za-z0-9_.-]+)\s*:\s*(.+)$/);
    if (desc) {
      const id = ensureState(desc[1], true);
      if (id) {
        const node = nodeMap.get(id);
        if (node) node.label = `${node.id}\n${cleanText(desc[2], 64)}`;
      }
    }
  }

  if (nodeMap.size === 0 || edges.length === 0) return null;
  return { kind: "flowchart", direction, nodes: Array.from(nodeMap.values()), edges, subgraphs: [] };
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
    const line = rawLine.replace(/%%.*$/, "").trim();
    if (!line) continue;
    if (/^(?:autonumber|activate|deactivate|destroy|create|box)\b/i.test(line)) continue;

    const decl = line.match(/^(participant|actor)\s+([^\s]+)(?:\s+as\s+(.+))?$/i);
    if (decl) {
      ensurePart(decl[2], decl[3] ? cleanText(decl[3], 48) : undefined, decl[1].toLowerCase() === "actor");
      continue;
    }

    const blockStart = line.match(/^(loop|alt|else|opt|par|and|critical|break)\s*(.*)$/i);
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

    const msg = line.match(/^([^-\s:]+)\s*(-->>|->>|-->|->|--x|-x|--\)|-\))\s*[+-]?([^:\s]+)\s*:\s*(.*)$/);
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
    const line = rawLine.replace(/%%.*$/, "").trim();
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
    const line = rawLine.replace(/%%.*$/, "").trim();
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

export function parseMermaid(raw: string): MermaidModel | null {
  const allLines = String(raw || "")
    .replace(/\r\n/g, "\n")
    .split("\n")
    .map((l) => l.trim())
    .filter((l) => l && !l.startsWith("%%"));
  if (allLines.length < 2) return null;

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

function layoutFlowchart(model: FlowchartModel) {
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
  const gapMain = isHorizontal ? 68 : 54;
  const gapCross = isHorizontal ? 32 : 36;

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
        return sum + (isHorizontal ? m.h : m.w);
      }, 0) +
      Math.max(0, layer.length - 1) * gapCross;
    return { mainMax, crossSum };
  });

  const maxCross = Math.max(120, ...layerSizes.map((s) => s.crossSum));
  const placed = new Map<string, PlacedNode>();

  let mainCursor = pad;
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
        crossCursor += m.w + gapCross;
      }
    }
    mainCursor += mainMax + gapMain;
  });

  const totalMain = mainCursor - gapMain + pad;
  const totalCross = maxCross + pad * 2;
  const width = Math.max(280, Math.round(isHorizontal ? totalMain : totalCross));
  const height = Math.max(120, Math.round(isHorizontal ? totalCross : totalMain));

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

  return { placed, measured, subgraphBoxes, width, height, isHorizontal };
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
      aria-label="Flowchart diagram"
      className="mx-auto block h-auto w-full select-none"
      style={{
        maxHeight: "32rem",
        maxWidth: `${layout.width}px`,
        minWidth: layout.width > 420 ? `${Math.min(layout.width, 480)}px` : undefined,
      }}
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
      </defs>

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
      {model.edges.map((edge, idx) => {
        const a = layout.placed.get(edge.from);
        const b = layout.placed.get(edge.to);
        if (!a || !b) return null;

        let pathD = "";
        let midX = 0;
        let midY = 0;

        if (edge.from === edge.to) {
          const sx = a.x + a.w;
          const sy = a.y + a.h * 0.35;
          const ey = a.y + a.h * 0.7;
          pathD = `M${sx},${sy} C${sx + 34},${sy - 12} ${sx + 34},${ey + 12} ${sx},${ey}`;
          midX = sx + 26;
          midY = (sy + ey) / 2;
        } else if (layout.isHorizontal) {
          const forward = b.x >= a.x;
          const x1 = forward ? a.x + a.w : a.x;
          const y1 = a.y + a.h / 2;
          const x2 = forward ? b.x : b.x + b.w;
          const y2 = b.y + b.h / 2;
          const dx = Math.max(24, Math.abs(x2 - x1) * 0.45);
          const c1x = forward ? x1 + dx : x1 - dx;
          const c2x = forward ? x2 - dx : x2 + dx;
          pathD = `M${x1},${y1} C${c1x},${y1} ${c2x},${y2} ${x2},${y2}`;
          midX = (x1 + x2) / 2;
          midY = (y1 + y2) / 2 - (forward ? 0 : 14);
        } else {
          const forward = b.y >= a.y;
          const x1 = a.x + a.w / 2;
          const y1 = forward ? a.y + a.h : a.y;
          const x2 = b.x + b.w / 2;
          const y2 = forward ? b.y : b.y + b.h;
          const dy = Math.max(22, Math.abs(y2 - y1) * 0.45);
          const c1y = forward ? y1 + dy : y1 - dy;
          const c2y = forward ? y2 - dy : y2 + dy;
          pathD = `M${x1},${y1} C${x1},${c1y} ${x2},${c2y} ${x2},${y2}`;
          midX = (x1 + x2) / 2 + (forward ? 0 : 18);
          midY = (y1 + y2) / 2;
        }

        return (
          <g key={idx}>
            <path
              d={pathD}
              fill="none"
              stroke="var(--muted)"
              strokeWidth={edge.style === "thick" ? 2.6 : 1.5}
              strokeDasharray={edge.style === "dashed" ? "5 4" : undefined}
              markerEnd={edge.arrow ? `url(#${markerId}-end)` : undefined}
              markerStart={edge.bidirectional ? `url(#${markerId}-end)` : undefined}
            />
            {edge.label ? (
              <g>
                <rect
                  x={midX - Math.min(80, edge.label.length * 3.8 + 8)}
                  y={midY - 10}
                  width={Math.min(160, edge.label.length * 7.6 + 16)}
                  height={20}
                  rx={6}
                  fill="var(--surface)"
                  stroke="var(--rule)"
                  strokeWidth={1}
                />
                <text
                  x={midX}
                  y={midY}
                  textAnchor="middle"
                  dominantBaseline="middle"
                  fill="var(--ink)"
                  fontSize="11"
                  fontFamily="var(--font-sans-stack)"
                >
                  {edge.label.length > 22 ? `${edge.label.slice(0, 21)}…` : edge.label}
                </text>
              </g>
            ) : null}
          </g>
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
  const width = Math.max(320, padX * 2 + count * colW);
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
      style={{
        maxWidth: `${width}px`,
        minWidth: width > 420 ? `${Math.min(width, 480)}px` : undefined,
      }}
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
  const [view, setView] = React.useState<"diagram" | "source">("diagram");
  const [copied, setCopied] = React.useState(false);
  const svgRef = React.useRef<SVGSVGElement | null>(null);

  if (model.kind === "pie") {
    return <ChartCard spec={model.spec} rawSource={rawSource} onExpand={onExpand} />;
  }

  const label =
    model.kind === "sequence"
      ? "Sequence diagram"
      : model.kind === "timeline"
        ? model.title || "Timeline"
        : "Flowchart";

  const handleCopy = async () => {
    if (!navigator.clipboard?.writeText) return;
    try {
      await navigator.clipboard.writeText(rawSource);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      // Clipboard blocked
    }
  };

  return (
    <div className="min-w-0 overflow-hidden rounded-xl border border-border bg-surface [overflow-wrap:normal]">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-code-head px-3 py-1.5">
        <div className="flex min-w-0 items-center gap-2">
          <GitBranch className="size-3.5 shrink-0 text-accent-text" aria-hidden="true" />
          <span className="truncate text-xs font-semibold text-foreground">{label}</span>
        </div>

        <div className="flex w-full flex-wrap items-center justify-between gap-1 sm:w-auto sm:justify-end">
          <div
            role="tablist"
            aria-label="Diagram view"
            className="inline-flex items-center rounded-lg border border-border bg-subtle p-0.5"
          >
            {(["diagram", "source"] as const).map((tab) => (
              <button
                key={tab}
                type="button"
                role="tab"
                aria-selected={view === tab}
                onClick={() => setView(tab)}
                className={cn(
                  "inline-flex min-h-10 items-center gap-1 whitespace-nowrap rounded-md px-2 text-xs font-medium transition-colors md:min-h-7",
                  view === tab
                    ? "bg-surface text-foreground shadow-xs"
                    : "text-muted-foreground hover:text-foreground",
                )}
              >
                {tab === "diagram" ? (
                  <GitBranch className="size-3 shrink-0" aria-hidden="true" />
                ) : (
                  <Code2 className="size-3 shrink-0" aria-hidden="true" />
                )}
                <span className="capitalize">{tab}</span>
              </button>
            ))}
          </div>

          <div className="flex items-center gap-0.5 sm:gap-1">
          {view === "diagram" && model.kind !== "timeline" ? (
            <>
              <button
                type="button"
                title="Download PNG"
                aria-label="Download diagram as PNG"
                onClick={() => svgRef.current && downloadSvgAsPng(svgRef.current, label, "diagram")}
                className="inline-flex min-h-10 min-w-10 items-center justify-center gap-1 whitespace-nowrap rounded-md px-2 text-xs font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground md:min-h-8 md:min-w-0"
              >
                <Download className="size-3.5 shrink-0" aria-hidden="true" />
                <span className="hidden sm:inline">PNG</span>
              </button>
              <button
                type="button"
                title="Download SVG"
                aria-label="Download diagram as SVG"
                onClick={() => svgRef.current && downloadSvgElement(svgRef.current, label, "diagram")}
                className="inline-flex min-h-10 min-w-10 items-center justify-center whitespace-nowrap rounded-md px-2 text-xs font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground md:min-h-8 md:min-w-0"
              >
                <span>SVG</span>
              </button>
              {onExpand ? (
                <button
                  type="button"
                  title="Expand diagram"
                  aria-label="Expand diagram"
                  onClick={() => svgRef.current && onExpand({ title: label, svg: svgRef.current })}
                  className="inline-grid size-10 place-items-center rounded-md text-muted-foreground transition-colors hover:bg-hover hover:text-foreground md:size-8"
                >
                  <Maximize2 className="size-3.5" aria-hidden="true" />
                </button>
              ) : null}
            </>
          ) : (
            <button
              type="button"
              onClick={handleCopy}
              className="inline-flex min-h-10 items-center gap-1 whitespace-nowrap rounded-md px-2.5 text-xs font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground md:min-h-8 md:px-2"
            >
              {copied ? (
                <Check className="size-3.5 shrink-0 text-ok" aria-hidden="true" />
              ) : (
                <Copy className="size-3.5 shrink-0" aria-hidden="true" />
              )}
              <span>{copied ? "Copied" : "Copy"}</span>
            </button>
          )}
          </div>
        </div>
      </div>

      {view === "diagram" ? (
        model.kind === "timeline" ? (
          <TimelineView model={model} />
        ) : (
          <div dir="ltr" className="overflow-x-auto overscroll-x-contain px-3 py-4">
            {model.kind === "sequence" ? (
              <SequenceSvg model={model} svgRef={svgRef} />
            ) : (
              <FlowchartSvg model={model} svgRef={svgRef} />
            )}
          </div>
        )
      ) : (
        <pre
          dir="ltr"
          className="m-0 overflow-x-auto bg-code-bg px-4 py-3 font-mono text-[0.8rem] leading-relaxed text-foreground"
        >
          <code>{rawSource}</code>
        </pre>
      )}
    </div>
  );
});
