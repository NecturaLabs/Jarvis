import * as Tabs from "@radix-ui/react-tabs";
import * as React from "react";
import {
  BarChart3,
  Check,
  Code2,
  Copy,
  Download,
  Maximize2,
  Table2,
} from "lucide-react";
import { downloadSvgAsPng, downloadSvgElement } from "@/lib/exportVisual";

/* --- Strictly validated JSON chart schema & parser ----------------------------------- */

export type ChartKind = "bar" | "hbar" | "line" | "area" | "donut" | "scatter";

export interface ChartSeries {
  name: string;
  values: (number | null)[];
}

export interface ScatterPoint {
  x: number;
  y: number;
  label?: string;
}

export interface ScatterSeries {
  name: string;
  points: ScatterPoint[];
}

export interface ChartSpec {
  type: ChartKind;
  title?: string;
  subtitle?: string;
  unit?: string;
  unitPosition: "prefix" | "suffix";
  xLabel?: string;
  yLabel?: string;
  labels: string[];
  series: ChartSeries[];
  scatterSeries?: ScatterSeries[];
}

const MAX_SERIES = 8;
const MAX_POINTS = 48;
const MAX_TITLE = 120;
const MAX_LABEL = 64;

const CHART_PALETTE = [
  "var(--chart-1)",
  "var(--chart-2)",
  "var(--chart-3)",
  "var(--chart-4)",
  "var(--chart-5)",
  "var(--chart-6)",
];

const TYPE_ALIASES: Record<string, ChartKind> = {
  bar: "bar",
  bars: "bar",
  column: "bar",
  columns: "bar",
  hbar: "hbar",
  "horizontal-bar": "hbar",
  horizontal_bar: "hbar",
  horizontalbar: "hbar",
  line: "line",
  lines: "line",
  area: "area",
  donut: "donut",
  doughnut: "donut",
  pie: "donut",
  scatter: "scatter",
  xy: "scatter",
};

/** A currency symbol, then what follows it: "$", "$k", "€M", "$/mo". */
const CURRENCY_UNIT = /^([$€£¥₪₹₩])\s*(.*)$/;

function cleanStr(raw: unknown, max: number): string {
  if (typeof raw !== "string") return "";
  return raw.replace(/[\r\n\t]+/g, " ").trim().slice(0, max);
}

function finiteNum(raw: unknown): number | null {
  if (typeof raw === "number" && Number.isFinite(raw)) return raw;
  if (typeof raw === "string" && raw.trim() !== "") {
    const n = Number(raw);
    if (Number.isFinite(n)) return n;
  }
  return null;
}

/**
 * Rewrites what models get wrong in JSON (comments, trailing commas, single quotes) as JSON,
 * or null where it would have to guess. The result still goes through `JSON.parse`.
 */
function relaxJson(raw: string): string | null {
  const tokens = raw.match(/"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\\n])*'|\/\/[^\n]*|\/\*[\s\S]*?\*\/|\s+|[^]/g) ?? [];
  const out: string[] = [];
  let closedSingle = false;
  for (const token of tokens) {
    if (/^(?:\s|\/\/|\/\*)/.test(token)) {
      out.push(" ");
      continue;
    }
    // `'Ann's'`: a single-quoted string must be followed by punctuation, or its end is unclear.
    if (closedSingle && !/^[,:}\]]$/.test(token)) return null;
    closedSingle = token.length > 1 && token.startsWith("'");
    if (token === "}" || token === "]") {
      let last = out.length - 1;
      while (out[last] === " ") last--;
      if (out[last] === ",") out[last] = " ";
    }
    out.push(
      closedSingle
        ? `"${token.slice(1, -1).replace(/\\(.)|"/g, (m, ch) => (m === '"' ? '\\"' : ch === "'" ? "'" : m))}"`
        : token,
    );
  }
  return out.join("");
}

function parseLooseJson(raw: string): unknown {
  try {
    return JSON.parse(raw);
  } catch {
    const relaxed = relaxJson(raw);
    if (relaxed === null) return null;
    try {
      return JSON.parse(relaxed);
    } catch {
      return null;
    }
  }
}

export function parseChartSpec(raw: string): ChartSpec | null {
  const parsed = parseLooseJson(raw);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null;
  const obj = parsed as Record<string, unknown>;

  const rawType = cleanStr(obj.type ?? obj.kind, 32).toLowerCase();
  const type = TYPE_ALIASES[rawType];
  if (!type) return null;

  const title = cleanStr(obj.title, MAX_TITLE) || undefined;
  const subtitle = cleanStr(obj.subtitle, 180) || undefined;
  const unit = cleanStr(obj.unit, 16) || undefined;
  const rawPos = cleanStr(obj.unitPosition ?? obj.unit_position, 12).toLowerCase();
  const unitPosition: "prefix" | "suffix" =
    rawPos === "prefix" || rawPos === "suffix"
      ? rawPos
      : unit && CURRENCY_UNIT.test(unit)
        ? "prefix"
        : "suffix";
  const xLabel = cleanStr(obj.xLabel ?? obj.x_label, MAX_LABEL) || undefined;
  const yLabel = cleanStr(obj.yLabel ?? obj.y_label, MAX_LABEL) || undefined;

  if (type === "scatter") {
    const rawSeries = Array.isArray(obj.series)
      ? obj.series
      : Array.isArray(obj.data)
        ? [{ name: title || "Points", points: obj.data }]
        : null;
    if (!rawSeries || rawSeries.length === 0) return null;
    const scatterSeries: ScatterSeries[] = [];
    for (const s of rawSeries.slice(0, MAX_SERIES)) {
      if (!s || typeof s !== "object") continue;
      const so = s as Record<string, unknown>;
      const rawPts = Array.isArray(so.points) ? so.points : Array.isArray(so.data) ? so.data : null;
      if (!rawPts) continue;
      const points: ScatterPoint[] = [];
      for (const p of rawPts.slice(0, MAX_POINTS)) {
        if (!p || typeof p !== "object") continue;
        const po = p as Record<string, unknown>;
        const x = finiteNum(po.x);
        const y = finiteNum(po.y);
        if (x === null || y === null) continue;
        const label = cleanStr(po.label ?? po.name, MAX_LABEL) || undefined;
        points.push({ x, y, label });
      }
      if (points.length > 0) {
        scatterSeries.push({
          name: cleanStr(so.name ?? so.label, MAX_LABEL) || `Series ${scatterSeries.length + 1}`,
          points,
        });
      }
    }
    if (!scatterSeries.length) return null;
    return {
      type,
      title,
      subtitle,
      unit,
      unitPosition,
      xLabel,
      yLabel,
      labels: [],
      series: [],
      scatterSeries,
    };
  }

  let labels: string[] = [];
  const series: ChartSeries[] = [];

  if (Array.isArray(obj.labels)) {
    labels = obj.labels.slice(0, MAX_POINTS).map((l) => cleanStr(String(l ?? ""), MAX_LABEL));
  }

  if (Array.isArray(obj.series)) {
    for (const s of obj.series.slice(0, MAX_SERIES)) {
      if (!s || typeof s !== "object") continue;
      const so = s as Record<string, unknown>;
      const vals = Array.isArray(so.values) ? so.values : Array.isArray(so.data) ? so.data : null;
      if (!vals || vals.length === 0) continue;
      const nums = vals.slice(0, MAX_POINTS).map((v) => (v === null ? null : finiteNum(v)));
      if (!nums.some((n) => n !== null)) continue;
      series.push({
        name: cleanStr(so.name ?? so.label, MAX_LABEL) || `Series ${series.length + 1}`,
        values: nums,
      });
    }
  } else if (Array.isArray(obj.values)) {
    const nums = obj.values.slice(0, MAX_POINTS).map((v) => (v === null ? null : finiteNum(v)));
    if (nums.some((n) => n !== null)) {
      series.push({ name: cleanStr(obj.seriesName, MAX_LABEL) || title || "Value", values: nums });
    }
  } else if (Array.isArray(obj.data)) {
    const items = obj.data.slice(0, MAX_POINTS);
    const derivedLabels: string[] = [];
    const derivedValues: (number | null)[] = [];
    for (const item of items) {
      if (!item || typeof item !== "object") continue;
      const io = item as Record<string, unknown>;
      const lbl = cleanStr(io.label ?? io.name ?? io.x, MAX_LABEL);
      const val = finiteNum(io.value ?? io.y);
      if (!lbl && val === null) continue;
      derivedLabels.push(lbl || String(derivedLabels.length + 1));
      derivedValues.push(val);
    }
    if (derivedValues.some((n) => n !== null)) {
      if (!labels.length) labels = derivedLabels;
      series.push({ name: title || "Value", values: derivedValues });
    }
  }

  if (!series.length) return null;
  const maxLen = Math.max(labels.length, ...series.map((s) => s.values.length));
  if (maxLen === 0) return null;
  while (labels.length < maxLen) labels.push(String(labels.length + 1));
  if (type === "donut") {
    // Donut/pie needs positive values
    const positive = series[0].values.some((v) => typeof v === "number" && v > 0);
    if (!positive) return null;
  }

  return { type, title, subtitle, unit, unitPosition, xLabel, yLabel, labels, series };
}

/* --- Numeric formatting & nice axis ticks -------------------------------------------- */

const numFmt = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });

function formatMetric(value: number, unit?: string, unitPos: "prefix" | "suffix" = "suffix"): string {
  const currency = unitPos === "prefix" ? unit?.match(CURRENCY_UNIT) : undefined;
  const after = currency?.[2] ?? "";
  // A unit that already names a magnitude ("$k") is not given a second one.
  const scaled = /^(?:k|m|mn|b|bn|t|thousands?|millions?|billions?)\b/i.test(after);
  const size = currency ? Math.abs(value) : value;
  const abs = Math.abs(value);
  let numStr: string;
  if (!scaled && abs >= 1_000_000_000) numStr = `${numFmt.format(size / 1_000_000_000)}B`;
  else if (!scaled && abs >= 1_000_000) numStr = `${numFmt.format(size / 1_000_000)}M`;
  else numStr = numFmt.format(size);
  if (!unit) return numStr;
  if (currency) {
    const joined = /^(?:$|\/|(?:k|m|mn|b|bn|t)\b)/i.test(after) ? after : ` ${after}`;
    return `${value < 0 ? "-" : ""}${currency[1]}${numStr}${joined}`;
  }
  if (unitPos === "prefix") return `${unit}${numStr}`;
  if (unit === "%" || unit.startsWith("°")) return `${numStr}${unit}`;
  return `${numStr} ${unit}`;
}

function niceTicks(minVal: number, maxVal: number, count = 4): { min: number; max: number; ticks: number[] } {
  let lo = minVal;
  let hi = maxVal;
  if (lo === hi) {
    if (lo === 0) {
      hi = 1;
    } else {
      const pad = Math.abs(lo) * 0.2;
      lo = lo > 0 ? 0 : lo - pad;
      hi = hi < 0 ? 0 : hi + pad;
    }
  }
  const range = hi - lo;
  const roughStep = range / Math.max(1, count);
  const mag = 10 ** Math.floor(Math.log10(roughStep));
  const norm = roughStep / mag;
  const step = (norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 5 ? 5 : 10) * mag;
  const niceMin = Math.floor(lo / step) * step;
  const niceMax = Math.ceil(hi / step) * step;
  const ticks: number[] = [];
  for (let t = niceMin; t <= niceMax + step * 0.001; t += step) {
    ticks.push(Math.abs(t) < step * 1e-9 ? 0 : Number(t.toPrecision(10)));
    if (ticks.length > 10) break;
  }
  return { min: niceMin, max: niceMax, ticks };
}

function truncateLabel(text: string, maxChars: number): string {
  return text.length > maxChars ? `${text.slice(0, Math.max(1, maxChars - 1))}…` : text;
}

/* --- SVG Chart Renderers ------------------------------------------------------------- */

const CHART_W = 640;

/**
 * The width a chart is laid out at in a card this wide (0: not measured yet). A narrow card gets
 * a narrow drawing, so its text keeps its size instead of shrinking with a wide one.
 */
export function chartWidth(cardWidth: number): number {
  return cardWidth > 0 ? Math.max(260, Math.min(CHART_W, Math.floor(cardWidth) - 24)) : CHART_W;
}

/** Room for axis text of the 11px monospace face. */
const textRoom = (texts: string[]) => Math.ceil(Math.max(0, ...texts.map((t) => t.length)) * 6.6) + 12;

interface TooltipState {
  label: string;
  entries: { name: string; value: string; color: string }[];
}

interface PlotProps {
  spec: ChartSpec;
  width: number;
  svgRef: React.RefObject<SVGSVGElement | null>;
  onHover: (tip: TooltipState | null) => void;
}

function onInspectKey(event: React.KeyboardEvent<SVGElement>, inspect: () => void) {
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    inspect();
  }
}

function categoryName(spec: ChartSpec, idx: number): string {
  const values = spec.series.map(({ name, values }) => {
    const value = values[idx];
    return `${name} ${value == null ? "n/a" : formatMetric(value, spec.unit, spec.unitPosition)}`;
  });
  return `${spec.labels[idx]}: ${values.join(", ")}`;
}

function VerticalBarOrLineSvg({ spec, width, svgRef, onHover }: PlotProps) {
  const [activeIdx, setActiveIdx] = React.useState<number | null>(null);
  const n = spec.labels.length;
  const seriesCount = spec.series.length;

  const allVals = spec.series.flatMap((s) => s.values.filter((v): v is number => v !== null));
  const rawMin = spec.type === "bar" ? Math.min(0, ...allVals) : Math.min(...allVals);
  const rawMax = spec.type === "bar" ? Math.max(0, ...allVals) : Math.max(...allVals);
  const { min, max, ticks } = niceTicks(rawMin, rawMax, 4);

  const narrow = width < CHART_W;
  const padLeft = narrow ? textRoom(ticks.map((t) => formatMetric(t, spec.unit, spec.unitPosition))) : 64;
  const padRight = 22;
  const plotW = width - padLeft - padRight;
  const slotW = plotW / Math.max(1, n);
  const showBarValues = spec.type === "bar" && seriesCount === 1 && n <= 6 &&
    textRoom(allVals.map((val) => formatMetric(val, spec.unit, spec.unitPosition))) <= slotW;
  const valueLabelSpace = showBarValues && rawMin < 0 ? 16 : 0;
  const padTop = showBarValues ? 24 : 20;
  const rotatedLabels =
    n > 7 ||
    spec.labels.some((l) => l.length > 10) ||
    (narrow && textRoom(spec.labels) > (width - padLeft - padRight) / Math.max(1, n));
  const padBottom = (rotatedLabels ? 62 : 42) + valueLabelSpace;
  const height = (rotatedLabels ? 300 : 276) + valueLabelSpace;
  const plotH = height - padTop - padBottom;
  const span = max - min || 1;
  const yOf = (v: number) => padTop + plotH - ((v - min) / span) * plotH;
  const zeroY = yOf(Math.min(max, Math.max(min, 0)));

  const handleSelect = (idx: number | null) => {
    setActiveIdx(idx);
    if (idx === null) {
      onHover(null);
      return;
    }
    const entries = spec.series
      .map((s, si) => {
        const val = s.values[idx];
        if (val === null || val === undefined) return null;
        return {
          name: s.name,
          value: formatMetric(val, spec.unit, spec.unitPosition),
          color: CHART_PALETTE[si % CHART_PALETTE.length],
        };
      })
      .filter((e): e is { name: string; value: string; color: string } => Boolean(e));
    onHover({ label: spec.labels[idx] || String(idx + 1), entries });
  };

  const xCenter = (idx: number) =>
    spec.type === "bar" || n === 1
      ? padLeft + slotW * (idx + 0.5)
      : padLeft + (plotW * idx) / (n - 1);

  return (
    <svg
      ref={svgRef}
      viewBox={`0 0 ${width} ${height}`}
      role="group"
      aria-label={spec.title ? `${spec.title} (${spec.type} chart)` : `${spec.type} chart`}
      className="block h-auto w-full select-none"
      onMouseLeave={() => handleSelect(null)}
    >
      {/* Gridlines and Y ticks */}
      {ticks.map((tick, ti) => {
        const y = yOf(tick);
        const isZero = tick === 0;
        return (
          <g key={ti}>
            <line
              x1={padLeft}
              x2={width - padRight}
              y1={y}
              y2={y}
              stroke={isZero ? "var(--strong-rule)" : "var(--rule)"}
              strokeWidth={isZero ? 1.2 : 1}
              strokeDasharray={isZero ? undefined : "3 4"}
            />
            <text
              x={padLeft - 8}
              y={y}
              textAnchor="end"
              dominantBaseline="middle"
              fill="var(--muted)"
              fontSize="11"
              fontFamily="var(--font-mono-stack)"
            >
              {formatMetric(tick, spec.unit, spec.unitPosition)}
            </text>
          </g>
        );
      })}

      {/* Hover column highlight */}
      {activeIdx !== null ? (
        spec.type === "bar" ? (
          <rect
            x={padLeft + slotW * activeIdx + 2}
            y={padTop}
            width={Math.max(4, slotW - 4)}
            height={plotH}
            rx={6}
            fill="var(--accent-tint)"
          />
        ) : (
          <line
            x1={xCenter(activeIdx)}
            x2={xCenter(activeIdx)}
            y1={padTop}
            y2={padTop + plotH}
            stroke="var(--strong-rule)"
            strokeWidth={1.25}
            strokeDasharray="3 3"
          />
        )
      ) : null}

      {/* Bars */}
      {spec.type === "bar" ? (
        spec.series.map((s, si) => {
          const color = CHART_PALETTE[si % CHART_PALETTE.length];
          const groupW = Math.min(slotW * 0.74, seriesCount * 36);
          const barGap = seriesCount > 1 ? 3 : 0;
          const barW = Math.max(4, (groupW - barGap * (seriesCount - 1)) / seriesCount);
          return (
            <g key={si}>
              {s.values.map((val, idx) => {
                if (val === null || val === undefined) return null;
                const gx = padLeft + slotW * (idx + 0.5) - groupW / 2 + si * (barW + barGap);
                const vy = yOf(val);
                const top = Math.min(vy, zeroY);
                const barH = Math.max(2, Math.abs(vy - zeroY));
                return (
                  <g key={idx}>
                    <rect
                      x={gx}
                      y={top}
                      width={barW}
                      height={barH}
                      rx={Math.min(4, barW / 2)}
                      fill={color}
                      opacity={activeIdx === null || activeIdx === idx ? 0.94 : 0.45}
                    />
                    {showBarValues ? (
                      <text
                        x={xCenter(idx)}
                        y={val < 0 ? vy + 13 : vy - 6}
                        textAnchor="middle"
                        fill="var(--ink)"
                        fontSize="12"
                        fontFamily="var(--font-sans-stack)"
                        style={{ fontVariantNumeric: "tabular-nums" }}
                        aria-hidden="true"
                      >
                        {formatMetric(val, spec.unit, spec.unitPosition)}
                      </text>
                    ) : null}
                  </g>
                );
              })}
            </g>
          );
        })
      ) : (
        /* Line / Area */
        <>
          {spec.series.map((s, si) => {
            const color = CHART_PALETTE[si % CHART_PALETTE.length];
            const pts: { x: number; y: number; idx: number; val: number }[] = [];
            s.values.forEach((val, idx) => {
              if (val !== null && val !== undefined) {
                pts.push({ x: xCenter(idx), y: yOf(val), idx, val });
              }
            });
            if (!pts.length) return null;
            const linePath = pts.map((p, i) => `${i === 0 ? "M" : "L"}${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
            const areaPath =
              spec.type === "area" && pts.length >= 2
                ? `${linePath} L${pts[pts.length - 1].x.toFixed(1)},${zeroY.toFixed(1)} L${pts[0].x.toFixed(1)},${zeroY.toFixed(1)} Z`
                : null;
            return (
              <g key={si}>
                {areaPath ? <path d={areaPath} fill={color} opacity={0.16} /> : null}
                <path
                  d={linePath}
                  fill="none"
                  stroke={color}
                  strokeWidth={2.4}
                  strokeLinecap="round"
                  strokeLinejoin="round"
                />
                {pts.map((p) => (
                  <circle
                    key={p.idx}
                    cx={p.x}
                    cy={p.y}
                    r={activeIdx === p.idx ? 5 : n <= 16 ? 3.3 : 2.2}
                    fill="var(--surface)"
                    stroke={color}
                    strokeWidth={2.2}
                  />
                ))}
              </g>
            );
          })}
        </>
      )}

      {/* X axis labels */}
      {spec.labels.map((lbl, idx) => {
        const fits = Math.max(1, Math.floor(plotW / (rotatedLabels ? 22 : 40)));
        const step = Math.max(n > 14 ? Math.ceil(n / 10) : 1, Math.ceil(n / fits));
        if (idx % step !== 0 && idx !== n - 1) return null;
        const cx = xCenter(idx);
        const y = padTop + plotH + valueLabelSpace + 14;
        return (
          <text
            key={idx}
            x={cx}
            y={y}
            textAnchor={rotatedLabels ? "end" : "middle"}
            dominantBaseline="hanging"
            transform={rotatedLabels ? `rotate(-32 ${cx} ${y})` : undefined}
            fill={activeIdx === idx ? "var(--ink)" : "var(--muted)"}
            fontSize="11"
            fontFamily="var(--font-sans-stack)"
          >
            {truncateLabel(lbl, rotatedLabels ? 14 : 12)}
          </text>
        );
      })}

      {/* Invisible interactive hit bands */}
      {spec.labels.map((_, idx) => {
        const x = spec.type === "bar" ? padLeft + slotW * idx : Math.max(padLeft, xCenter(idx) - slotW / 2);
        const w = spec.type === "bar" ? slotW : Math.min(slotW, width - padRight - x);
        return (
          <rect
            key={`hit-${idx}`}
            x={x}
            y={padTop}
            width={Math.max(10, w)}
            height={plotH}
            fill="transparent"
            tabIndex={0}
            role="button"
            aria-label={categoryName(spec, idx)}
            onClick={() => handleSelect(activeIdx === idx ? null : idx)}
            onKeyDown={(event) => onInspectKey(event, () => handleSelect(idx))}
            onMouseEnter={() => handleSelect(idx)}
            onFocus={() => handleSelect(idx)}
            onBlur={() => handleSelect(null)}
            className="cursor-pointer focus-visible:outline-2 focus-visible:outline-ring"
          />
        );
      })}
    </svg>
  );
}

function HorizontalBarSvg({ spec, width, svgRef, onHover }: PlotProps) {
  const [activeIdx, setActiveIdx] = React.useState<number | null>(null);
  const n = spec.labels.length;
  const seriesCount = spec.series.length;
  const allVals = spec.series.flatMap((s) => s.values.filter((v): v is number => v !== null));
  const { min, max, ticks } = niceTicks(Math.min(0, ...allVals), Math.max(0, ...allVals), 4);

  const maxLabelChars = Math.min(22, Math.max(8, ...spec.labels.map((l) => l.length)));
  const padLeft = Math.min(176, Math.max(86, maxLabelChars * 7.2 + 16), Math.round(width * 0.4));
  const labelChars = Math.min(22, Math.floor((padLeft - 12) / 6.6));
  // The value written after the longest bar, and the last tick's right half.
  const padRight = Math.max(
    width < CHART_W ? textRoom([formatMetric(max, spec.unit, spec.unitPosition)]) : 64,
    textRoom(allVals.map((v) => formatMetric(v, spec.unit, spec.unitPosition))),
  );
  const padTop = 14;
  const padBottom = 34;
  const rowH = Math.max(30, seriesCount * 16 + 14);
  const plotH = n * rowH;
  const height = padTop + plotH + padBottom;
  const plotW = width - padLeft - padRight;
  const span = max - min || 1;
  const xOf = (v: number) => padLeft + ((v - min) / span) * plotW;
  const zeroX = xOf(Math.min(max, Math.max(min, 0)));

  const handleSelect = (idx: number | null) => {
    setActiveIdx(idx);
    if (idx === null) {
      onHover(null);
      return;
    }
    const entries = spec.series
      .map((s, si) => {
        const val = s.values[idx];
        if (val === null || val === undefined) return null;
        return {
          name: s.name,
          value: formatMetric(val, spec.unit, spec.unitPosition),
          color: CHART_PALETTE[si % CHART_PALETTE.length],
        };
      })
      .filter((e): e is { name: string; value: string; color: string } => Boolean(e));
    onHover({ label: spec.labels[idx] || String(idx + 1), entries });
  };

  return (
    <svg
      ref={svgRef}
      viewBox={`0 0 ${width} ${height}`}
      role="group"
      aria-label={spec.title ? `${spec.title} (horizontal bar chart)` : "Horizontal bar chart"}
      className="block h-auto w-full select-none"
      onMouseLeave={() => handleSelect(null)}
    >
      {ticks.map((tick, ti) => {
        const x = xOf(tick);
        // On a narrow chart the numbers would run together, so every other one is written.
        const written = width >= 480 || ti % 2 === 0;
        const isZero = tick === 0;
        return (
          <g key={ti}>
            <line
              x1={x}
              x2={x}
              y1={padTop}
              y2={padTop + plotH}
              stroke={isZero ? "var(--strong-rule)" : "var(--rule)"}
              strokeWidth={isZero ? 1.2 : 1}
              strokeDasharray={isZero ? undefined : "3 4"}
            />
            {written ? (
              <text
                x={x}
                y={padTop + plotH + 14}
                textAnchor="middle"
                dominantBaseline="hanging"
                fill="var(--muted)"
                fontSize="11"
                fontFamily="var(--font-mono-stack)"
              >
                {formatMetric(tick, spec.unit, spec.unitPosition)}
              </text>
            ) : null}
          </g>
        );
      })}

      {spec.labels.map((lbl, idx) => {
        const y0 = padTop + idx * rowH;
        const barArea = rowH - 10;
        const barH = Math.max(7, (barArea - (seriesCount - 1) * 3) / seriesCount);
        return (
          <g
            key={idx}
            tabIndex={0}
            role="button"
            aria-label={categoryName(spec, idx)}
            onClick={() => handleSelect(activeIdx === idx ? null : idx)}
            onKeyDown={(event) => onInspectKey(event, () => handleSelect(idx))}
            onMouseEnter={() => handleSelect(idx)}
            onFocus={() => handleSelect(idx)}
            onBlur={() => handleSelect(null)}
            className="cursor-pointer focus-visible:outline-2 focus-visible:outline-ring"
          >
            {activeIdx === idx ? (
              <rect
                x={4}
                y={y0 + 1}
                width={width - 8}
                height={rowH - 2}
                rx={6}
                fill="var(--accent-tint)"
              />
            ) : null}
            <text
              x={padLeft - 10}
              y={y0 + rowH / 2}
              textAnchor="end"
              dominantBaseline="middle"
              fill={activeIdx === idx ? "var(--ink)" : "var(--muted)"}
              fontSize="11.5"
              fontWeight={activeIdx === idx ? "600" : "500"}
              fontFamily="var(--font-sans-stack)"
            >
              {truncateLabel(lbl, labelChars)}
            </text>
            {spec.series.map((s, si) => {
              const val = s.values[idx];
              if (val === null || val === undefined) return null;
              const vx = xOf(val);
              const left = Math.min(vx, zeroX);
              const barW = Math.max(2, Math.abs(vx - zeroX));
              const by = y0 + 5 + si * (barH + 3);
              const color = CHART_PALETTE[si % CHART_PALETTE.length];
              return (
                <g key={si}>
                  <rect
                    x={left}
                    y={by}
                    width={barW}
                    height={barH}
                    rx={Math.min(4, barH / 2)}
                    fill={color}
                    opacity={activeIdx === null || activeIdx === idx ? 0.94 : 0.45}
                  />
                  {seriesCount === 1 ? (
                    <text
                      x={Math.max(vx, zeroX) + 6}
                      y={by + barH / 2}
                      textAnchor="start"
                      dominantBaseline="middle"
                      fill="var(--muted)"
                      fontSize="11"
                      fontFamily="var(--font-mono-stack)"
                    >
                      {formatMetric(val, spec.unit, spec.unitPosition)}
                    </text>
                  ) : null}
                </g>
              );
            })}
          </g>
        );
      })}
    </svg>
  );
}

function DonutSvg({
  spec,
  svgRef,
  compact,
  onHover,
}: {
  spec: ChartSpec;
  svgRef: React.RefObject<SVGSVGElement | null>;
  compact: boolean;
  onHover: (tip: TooltipState | null) => void;
}) {
  const [activeIdx, setActiveIdx] = React.useState<number | null>(null);
  const series = spec.series[0];
  const slices = spec.labels
    .map((label, idx) => ({
      label,
      value: Math.max(0, series.values[idx] ?? 0),
      color: CHART_PALETTE[idx % CHART_PALETTE.length],
    }))
    .filter((s) => s.value > 0);
  const total = slices.reduce((sum, s) => sum + s.value, 0) || 1;
  // Percentages are already shares: repeating the share, or totting them up to 100, says nothing.
  const isPercent = spec.unit === "%";
  const isWhole = isPercent && Math.abs(total - 100) < 1;
  const shareOf = (value: number) => `${((value / total) * 100).toFixed(1)}%`;

  const cx = compact ? 160 : 148;
  const cy = compact ? 104 : 128;
  const outerR = compact ? 84 : 96;
  const innerR = compact ? 52 : 58;
  const width = compact ? 320 : 560;
  const legendTop = compact ? 214 : 28;
  const legendStep = compact ? 28 : 26;
  const height = compact
    ? legendTop + slices.length * legendStep + 8
    : Math.max(256, 34 + slices.length * legendStep);

  const handleSelect = (idx: number | null) => {
    setActiveIdx(idx);
    if (idx === null || !slices[idx]) {
      onHover(null);
      return;
    }
    const s = slices[idx];
    onHover({
      label: s.label,
      entries: [
        {
          name: isPercent ? series.name : shareOf(s.value),
          value: formatMetric(s.value, spec.unit, spec.unitPosition),
          color: s.color,
        },
      ],
    });
  };

  let angle = -Math.PI / 2;
  const arcs = slices.map((s, idx) => {
    const sweep = (s.value / total) * Math.PI * 2;
    const start = angle;
    const end = angle + sweep;
    angle = end;
    if (slices.length === 1) {
      return { idx, s, full: true, d: "" };
    }
    const largeArc = sweep > Math.PI ? 1 : 0;
    const x1 = cx + outerR * Math.cos(start);
    const y1 = cy + outerR * Math.sin(start);
    const x2 = cx + outerR * Math.cos(end);
    const y2 = cy + outerR * Math.sin(end);
    const x3 = cx + innerR * Math.cos(end);
    const y3 = cy + innerR * Math.sin(end);
    const x4 = cx + innerR * Math.cos(start);
    const y4 = cy + innerR * Math.sin(start);
    const d = `M${x1.toFixed(2)},${y1.toFixed(2)} A${outerR},${outerR} 0 ${largeArc} 1 ${x2.toFixed(2)},${y2.toFixed(2)} L${x3.toFixed(2)},${y3.toFixed(2)} A${innerR},${innerR} 0 ${largeArc} 0 ${x4.toFixed(2)},${y4.toFixed(2)} Z`;
    return { idx, s, full: false, d };
  });

  const focused = activeIdx !== null ? slices[activeIdx] : null;

  return (
    <svg
      ref={svgRef}
      viewBox={`0 0 ${width} ${height}`}
      role="group"
      aria-label={spec.title ? `${spec.title} (donut chart)` : "Donut chart"}
      className="mx-auto block h-auto w-full select-none"
      onMouseLeave={() => handleSelect(null)}
    >
      {arcs.map(({ idx, s, full, d }) =>
        full ? (
          <circle
            key={idx}
            cx={cx}
            cy={cy}
            r={(outerR + innerR) / 2}
            fill="none"
            stroke={s.color}
            strokeWidth={outerR - innerR}
          />
        ) : (
          <path
            key={idx}
            d={d}
            fill={s.color}
            stroke="var(--surface)"
            strokeWidth={1.8}
            opacity={activeIdx === null || activeIdx === idx ? 0.95 : 0.4}
            aria-hidden="true"
            onClick={() => handleSelect(activeIdx === idx ? null : idx)}
            onMouseEnter={() => handleSelect(idx)}
            className="cursor-pointer"
          />
        ),
      )}

      {/* Center total / focused slice */}
      <text
        x={cx}
        y={cy - 6}
        textAnchor="middle"
        dominantBaseline="middle"
        fill="var(--ink)"
        fontSize="16"
        fontWeight="600"
        fontFamily="var(--font-mono-stack)"
      >
        {focused
          ? isPercent
            ? formatMetric(focused.value, spec.unit, spec.unitPosition)
            : shareOf(focused.value)
          : isWhole
            ? ""
            : formatMetric(total, spec.unit, spec.unitPosition)}
      </text>
      <text
        x={cx}
        y={cy + 14}
        textAnchor="middle"
        dominantBaseline="middle"
        fill="var(--muted)"
        fontSize="11"
        fontFamily="var(--font-sans-stack)"
      >
        {focused ? truncateLabel(focused.label, 14) : isWhole ? "" : "Total"}
      </text>

      {/* Legend (stacked cleanly below on narrow phones, side-by-side on wider viewports) */}
      {slices.map((s, idx) => {
        const ly = legendTop + idx * legendStep;
        const value = formatMetric(s.value, spec.unit, spec.unitPosition);
        const swatchX = compact ? 10 : 276;
        const labelX = compact ? 28 : 294;
        const valX = compact ? width - 10 : width - 14;
        return (
          <g
            key={idx}
            tabIndex={0}
            role="button"
            aria-label={`${s.label}: ${value}`}
            onClick={() => handleSelect(activeIdx === idx ? null : idx)}
            onKeyDown={(event) => onInspectKey(event, () => handleSelect(idx))}
            onMouseEnter={() => handleSelect(idx)}
            onFocus={() => handleSelect(idx)}
            onBlur={() => handleSelect(null)}
            className="cursor-pointer focus-visible:outline-2 focus-visible:outline-ring"
          >
            <rect
              x={swatchX}
              y={ly - 5}
              width={10}
              height={10}
              rx={3}
              fill={s.color}
              opacity={activeIdx === null || activeIdx === idx ? 1 : 0.45}
            />
            <text
              x={labelX}
              y={ly}
              dominantBaseline="middle"
              fill={activeIdx === idx ? "var(--ink)" : "var(--muted)"}
              fontSize={compact ? "12.5" : "12"}
              fontWeight={activeIdx === idx ? "600" : "500"}
              fontFamily="var(--font-sans-stack)"
            >
              {truncateLabel(s.label, compact ? 20 : 22)}
            </text>
            <text
              x={valX}
              y={ly}
              textAnchor="end"
              dominantBaseline="middle"
              fill="var(--ink)"
              fontSize={compact ? "12" : "11.5"}
              fontFamily="var(--font-mono-stack)"
            >
              {isPercent ? value : `${value} (${shareOf(s.value)})`}
            </text>
          </g>
        );
      })}
    </svg>
  );
}

function ScatterSvg({ spec, width, svgRef, onHover }: PlotProps) {
  const series = spec.scatterSeries ?? [];
  const allPts = series.flatMap((s) => s.points);
  const xs = allPts.map((p) => p.x);
  const ys = allPts.map((p) => p.y);
  const xAxis = niceTicks(Math.min(...xs), Math.max(...xs), width < 480 ? 3 : 5);
  const yAxis = niceTicks(Math.min(...ys), Math.max(...ys), 4);

  const height = 280;
  const padLeft = width < CHART_W ? textRoom(yAxis.ticks.map((t) => formatMetric(t, spec.unit, spec.unitPosition))) : 64;
  const padRight = Math.max(24, textRoom([numFmt.format(xAxis.max)]) / 2);
  const padTop = 20;
  const padBottom = 42;
  const plotW = width - padLeft - padRight;
  const plotH = height - padTop - padBottom;
  const xSpan = xAxis.max - xAxis.min || 1;
  const ySpan = yAxis.max - yAxis.min || 1;
  const xOf = (x: number) => padLeft + ((x - xAxis.min) / xSpan) * plotW;
  const yOf = (y: number) => padTop + plotH - ((y - yAxis.min) / ySpan) * plotH;

  return (
    <svg
      ref={svgRef}
      viewBox={`0 0 ${width} ${height}`}
      role="group"
      aria-label={spec.title ? `${spec.title} (scatter plot)` : "Scatter plot"}
      className="block h-auto w-full select-none"
      onMouseLeave={() => onHover(null)}
    >
      {yAxis.ticks.map((t, i) => (
        <g key={`y-${i}`}>
          <line
            x1={padLeft}
            x2={width - padRight}
            y1={yOf(t)}
            y2={yOf(t)}
            stroke="var(--rule)"
            strokeDasharray="3 4"
          />
          <text
            x={padLeft - 8}
            y={yOf(t)}
            textAnchor="end"
            dominantBaseline="middle"
            fill="var(--muted)"
            fontSize="11"
            fontFamily="var(--font-mono-stack)"
          >
            {formatMetric(t, spec.unit, spec.unitPosition)}
          </text>
        </g>
      ))}
      {xAxis.ticks.map((t, i) => (
        <g key={`x-${i}`}>
          <line
            x1={xOf(t)}
            x2={xOf(t)}
            y1={padTop}
            y2={padTop + plotH}
            stroke="var(--rule)"
            strokeDasharray="3 4"
          />
          <text
            x={xOf(t)}
            y={padTop + plotH + 14}
            textAnchor="middle"
            dominantBaseline="hanging"
            fill="var(--muted)"
            fontSize="11"
            fontFamily="var(--font-mono-stack)"
          >
            {numFmt.format(t)}
          </text>
        </g>
      ))}
      {series.map((s, si) => {
        const color = CHART_PALETTE[si % CHART_PALETTE.length];
        return (
          <g key={si}>
            {s.points.map((p, pi) => {
              const label = p.label || s.name;
              const value = `(${numFmt.format(p.x)}, ${formatMetric(p.y, spec.unit, spec.unitPosition)})`;
              const inspect = () => onHover({ label, entries: [{ name: s.name, value, color }] });
              return (
                <circle
                  key={pi}
                  cx={xOf(p.x)}
                  cy={yOf(p.y)}
                  r={5}
                  fill={color}
                  stroke="var(--surface)"
                  strokeWidth={1.5}
                  opacity={0.9}
                  tabIndex={0}
                  role="button"
                  aria-label={`${label}: ${value}`}
                  onClick={inspect}
                  onKeyDown={(event) => onInspectKey(event, inspect)}
                  onMouseEnter={inspect}
                  onFocus={inspect}
                  onBlur={() => onHover(null)}
                  className="cursor-pointer focus-visible:outline-2 focus-visible:outline-ring"
                />
              );
            })}
          </g>
        );
      })}
    </svg>
  );
}

/** The drawing for a chart's type, other than a donut, which stacks its own legend. */
export function ChartPlot(props: PlotProps) {
  if (props.spec.type === "hbar") return <HorizontalBarSvg {...props} />;
  if (props.spec.type === "scatter") return <ScatterSvg {...props} />;
  return <VerticalBarOrLineSvg {...props} />;
}

/* --- ChartCard Wrapper Component ----------------------------------------------------- */

export const ChartCard = React.memo(function ChartCard({
  spec,
  rawSource,
  onExpand,
}: {
  spec: ChartSpec;
  rawSource: string;
  onExpand?: (payload: { title: string; svg: SVGSVGElement }) => void;
}) {
  const [view, setView] = React.useState("chart");
  const [tooltip, setTooltip] = React.useState<TooltipState | null>(null);
  const [copied, setCopied] = React.useState(false);
  const [cardWidth, setCardWidth] = React.useState(0);
  const cardRef = React.useRef<HTMLDivElement | null>(null);
  const svgRef = React.useRef<SVGSVGElement | null>(null);

  React.useEffect(() => {
    const el = cardRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const sync = () => setCardWidth(el.clientWidth);
    sync();
    const ro = new ResizeObserver(sync);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const legendItems =
    spec.type === "scatter"
      ? (spec.scatterSeries ?? []).map((s, i) => ({
          name: s.name,
          color: CHART_PALETTE[i % CHART_PALETTE.length],
        }))
      : spec.type === "donut"
        ? []
        : spec.series.length > 1
          ? spec.series.map((s, i) => ({
              name: s.name,
              color: CHART_PALETTE[i % CHART_PALETTE.length],
            }))
          : [];

  const csvText = React.useMemo(() => {
    const esc = (v: string) => (/[",\n]/.test(v) ? `"${v.replace(/"/g, '""')}"` : v);
    if (spec.type === "scatter") {
      const header = ["Series", "Label", spec.xLabel || "X", spec.yLabel || "Y"].map(esc).join(",");
      const rows = (spec.scatterSeries ?? []).flatMap((s) =>
        s.points.map((p) => [s.name, p.label || "", String(p.x), String(p.y)].map(esc).join(",")),
      );
      return [header, ...rows].join("\n");
    }
    const header = [spec.xLabel || "Label", ...spec.series.map((s) => s.name)].map(esc).join(",");
    const rows = spec.labels.map((lbl, idx) =>
      [lbl, ...spec.series.map((s) => (s.values[idx] === null || s.values[idx] === undefined ? "" : String(s.values[idx])))].map(esc).join(","),
    );
    return [header, ...rows].join("\n");
  }, [spec]);

  const handleCopy = async () => {
    if (!navigator.clipboard?.writeText) return;
    try {
      await navigator.clipboard.writeText(view === "source" ? rawSource : csvText);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      // Clipboard blocked
    }
  };

  return (
    <Tabs.Root
      ref={cardRef}
      className="min-w-0 overflow-hidden rounded-xl border border-border bg-surface [overflow-wrap:normal]"
      value={view}
      onValueChange={setView}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-code-head px-3 py-2">
        <div className="flex min-w-0 items-center gap-2">
          <BarChart3 className="size-3.5 shrink-0 text-accent-text" aria-hidden="true" />
          <div className="min-w-0">
            <span className="block truncate text-xs font-semibold text-foreground">
              {spec.title || "Chart"}
            </span>
            {spec.subtitle ? (
              <span className="block truncate text-[0.72rem] text-muted-foreground">
                {spec.subtitle}
              </span>
            ) : null}
          </div>
        </div>

        <div className="flex w-full flex-wrap items-center justify-between gap-1 sm:w-auto sm:justify-end">
          <Tabs.List
            aria-label="Chart view"
            className="inline-flex items-center rounded-lg border border-border bg-subtle p-0.5"
          >
            {(["chart", "data", "source"] as const).map((tab) => (
              <Tabs.Trigger
                key={tab}
                value={tab}
                className="inline-flex min-h-7.5 min-w-7.5 items-center gap-1 whitespace-nowrap rounded-md px-2 text-xs font-medium text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring data-[state=active]:bg-surface data-[state=active]:text-foreground data-[state=active]:shadow-xs pointer-coarse:min-h-10 pointer-coarse:min-w-10"
              >
                {tab === "chart" ? (
                  <BarChart3 className="size-3 shrink-0" aria-hidden="true" />
                ) : tab === "data" ? (
                  <Table2 className="size-3 shrink-0" aria-hidden="true" />
                ) : (
                  <Code2 className="size-3 shrink-0" aria-hidden="true" />
                )}
                <span className="capitalize">{tab}</span>
              </Tabs.Trigger>
            ))}
          </Tabs.List>

          <div className="flex items-center gap-0.5 sm:gap-1">
            {view === "chart" ? (
              <>
                <button
                  type="button"
                  title="Download PNG"
                  aria-label="Download chart as PNG"
                  onClick={() => svgRef.current && downloadSvgAsPng(svgRef.current, spec.title || "chart", "chart")}
                  className="pointer-coarse:min-h-10 pointer-coarse:min-w-10 inline-flex min-h-7.5 min-w-7.5 items-center justify-center gap-1 whitespace-nowrap rounded-md px-2 text-xs font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground"
                >
                  <Download className="size-3.5 shrink-0" aria-hidden="true" />
                  <span className="hidden sm:inline">PNG</span>
                </button>
                <button
                  type="button"
                  title="Download SVG"
                  aria-label="Download chart as SVG"
                  onClick={() => svgRef.current && downloadSvgElement(svgRef.current, spec.title || "chart", "chart")}
                  className="pointer-coarse:min-h-10 pointer-coarse:min-w-10 inline-flex min-h-7.5 min-w-7.5 items-center justify-center whitespace-nowrap rounded-md px-2 text-xs font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground"
                >
                  <span>SVG</span>
                </button>
                {onExpand ? (
                  <button
                    type="button"
                    title="Expand chart"
                    aria-label="Expand chart"
                    onClick={() =>
                      svgRef.current && onExpand({ title: spec.title || "Chart", svg: svgRef.current })
                    }
                    className="pointer-coarse:size-10 inline-grid size-7.5 place-items-center rounded-md text-muted-foreground transition-colors hover:bg-hover hover:text-foreground"
                  >
                    <Maximize2 className="size-3.5" aria-hidden="true" />
                  </button>
                ) : null}
              </>
            ) : (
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
                <span>{copied ? "Copied" : view === "data" ? "Copy CSV" : "Copy"}</span>
              </button>
            )}
          </div>
        </div>
      </div>

      <Tabs.Content value="chart" dir="ltr" className="grid grid-cols-[minmax(0,1fr)] gap-2 px-3 py-3 data-[state=inactive]:hidden">
        {legendItems.length ? (
          <div className="flex flex-wrap items-center gap-3">
            {legendItems.map((item) => (
              <span key={item.name} className="inline-flex items-center gap-1.5 text-muted-foreground">
                <span
                  aria-hidden="true"
                  className="size-2.5 shrink-0 rounded-xs"
                  style={{ backgroundColor: item.color }}
                />
                <span>{item.name}</span>
              </span>
            ))}
          </div>
        ) : null}

        <div className="overflow-x-auto overscroll-x-contain">
          {spec.type === "donut" ? (
            <DonutSvg
              spec={spec}
              svgRef={svgRef}
              compact={cardWidth > 0 && cardWidth < 460}
              onHover={setTooltip}
            />
          ) : (
            <ChartPlot spec={spec} width={chartWidth(cardWidth)} svgRef={svgRef} onHover={setTooltip} />
          )}
        </div>

        <div role="status" className="min-h-6 text-xs">
          {tooltip ? (
            <div
              className="inline-flex flex-wrap items-center gap-2 rounded-md border border-border bg-subtle px-2 py-0.5 text-xs tabular-nums text-foreground"
            >
              <strong className="font-semibold">{tooltip.label}</strong>
              {tooltip.entries.map((e, i) => (
                <span key={i} className="inline-flex items-center gap-1">
                  <span
                    aria-hidden="true"
                    className="size-2 rounded-full"
                    style={{ backgroundColor: e.color }}
                  />
                  <span className="text-muted-foreground">{e.name}:</span>
                  <span className="font-mono font-medium">{e.value}</span>
                </span>
              ))}
            </div>
          ) : (
            <span className="text-[0.72rem] text-muted-foreground">Focus, hover or tap a point to inspect</span>
          )}
        </div>

        {spec.xLabel || spec.yLabel ? (
          <div className="flex flex-wrap items-center justify-between gap-2 text-[0.72rem] text-muted-foreground">
            <span>{spec.yLabel ? `Y: ${spec.yLabel}` : ""}</span>
            <span>{spec.xLabel ? `X: ${spec.xLabel}` : ""}</span>
          </div>
        ) : null}
      </Tabs.Content>
      <Tabs.Content value="data" className="max-w-full overflow-x-auto">
          <table className="w-full border-collapse text-start text-xs">
            <thead>
              <tr className="border-b border-border bg-subtle">
                {spec.type === "scatter" ? (
                  <>
                    <th className="px-3 py-2 text-start font-semibold text-foreground">Series</th>
                    <th className="px-3 py-2 text-start font-semibold text-foreground">Label</th>
                    <th className="px-3 py-2 text-end font-semibold text-foreground">{spec.xLabel || "X"}</th>
                    <th className="px-3 py-2 text-end font-semibold text-foreground">{spec.yLabel || "Y"}</th>
                  </>
                ) : (
                  <>
                    <th className="px-3 py-2 text-start font-semibold text-foreground">
                      {spec.xLabel || "Item"}
                    </th>
                    {spec.series.map((s, si) => (
                      <th key={si} className="px-3 py-2 text-end font-semibold text-foreground">
                        {s.name}
                      </th>
                    ))}
                  </>
                )}
              </tr>
            </thead>
            <tbody>
              {spec.type === "scatter"
                ? (spec.scatterSeries ?? []).flatMap((s, si) =>
                    s.points.map((p, pi) => (
                      <tr key={`${si}-${pi}`} className="border-b border-border last:border-b-0">
                        <td className="px-3 py-2 text-foreground">{s.name}</td>
                        <td className="px-3 py-2 text-muted-foreground">{p.label || "—"}</td>
                        <td className="px-3 py-2 text-end font-mono tabular-nums text-foreground">
                          {numFmt.format(p.x)}
                        </td>
                        <td className="px-3 py-2 text-end font-mono tabular-nums text-foreground">
                          {formatMetric(p.y, spec.unit, spec.unitPosition)}
                        </td>
                      </tr>
                    )),
                  )
                : spec.labels.map((lbl, idx) => (
                    <tr key={idx} className="border-b border-border last:border-b-0">
                      <td className="px-3 py-2 text-foreground">{lbl}</td>
                      {spec.series.map((s, si) => (
                        <td key={si} className="px-3 py-2 text-end font-mono tabular-nums text-foreground">
                          {s.values[idx] !== null && s.values[idx] !== undefined
                            ? formatMetric(s.values[idx]!, spec.unit, spec.unitPosition)
                            : "—"}
                        </td>
                      ))}
                    </tr>
                  ))}
            </tbody>
          </table>
      </Tabs.Content>
      <Tabs.Content value="source">
        <pre
          dir="ltr"
          className="m-0 overflow-x-auto bg-code-bg px-4 py-3 font-mono text-[0.8rem] leading-relaxed text-foreground"
        >
          <code>{rawSource}</code>
        </pre>
      </Tabs.Content>
    </Tabs.Root>
  );
});
