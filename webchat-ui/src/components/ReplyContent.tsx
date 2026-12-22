import * as React from "react";
import {
  AlertCircle,
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  Check,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  Copy,
  ExternalLink,
  Image as ImageIcon,
  Info,
  Lightbulb,
  Music2,
  Search,
  Square,
  SquareCheck,
  Table2,
  WrapText,
} from "lucide-react";
import { ChartCard, parseChartSpec } from "@/components/ChartCard";
import {
  MermaidDiagramCard,
  MermaidSourceCard,
  mermaidSourceType,
  parseMermaid,
} from "@/components/MermaidDiagram";
import { Checkbox } from "@/components/ui/checkbox";
import { StepLog, ThinkingStatus } from "@/components/StepLog";
import { TodoList } from "@/components/TodoList";
import type { ReplyLanguage } from "@/lib/replyLanguage";
import { Skeleton } from "@/components/ui/skeleton";
import {
  highlightLines,
  isDiagramCodeBlock,
  prettyLang,
  shouldShowLineNumbers,
  type HighlightToken,
} from "@/markdown/highlight";
import { MathExpression } from "@/markdown/math";
import { isBackingLine, LYRIC_FENCES, parseLyrics } from "@/markdown/lyrics";
import {
  inlinePlainText,
  parseInlines,
  parseReply,
  type BlockNode,
  type CalloutTone,
  type InlineNode,
  type ListNode,
} from "@/markdown/parse";
import { copyLabel, useCopy } from "@/lib/useCopy";
import { cn, detectTextDir } from "@/lib/utils";
import { BidiPiece, isRtl, joinPlain, readBidi, type BidiPart, type Flow } from "@/components/BidiText";
import type {
  ExpandedVisualPayload,
  ResponseMode,
  StepItem,
  TodoItem,
} from "@/types";

/** The reply's own writing direction, from its first strong letter: tables and callouts follow it. */
const ReplyDirContext = React.createContext<"ltr" | "rtl">("ltr");

/* --- Inline renderer (supports subtle word-reveal animation while streaming) --------- */

function AnimatedText({ text, animate, flow }: { text: string; animate: boolean; flow?: Flow }) {
  const rtl = React.useContext(ReplyDirContext) === "rtl" || isRtl(text);
  if (!animate) return rtl ? <BidiPieces parts={joinPlain(readBidi(text, { flow }).parts)} /> : <>{text}</>;
  const parts = text.split(/(\s+)/);
  const cutoff = Math.max(0, parts.length - 8);
  if (rtl) {
    // One element a word, with the keys used below: a word that was shown never fades in again.
    const pieces = readBidi(text, { flow, growing: true }).parts;
    return (
      <>
        <BidiPieces parts={joinPlain(pieces.filter((piece) => piece.at < cutoff))} />
        {[...new Set(pieces.map((piece) => piece.at))].filter((at) => at >= cutoff).map((at) => {
          const word = <BidiPieces parts={pieces.filter((piece) => piece.at === at)} />;
          return at % 2 ? <React.Fragment key={at}>{word}</React.Fragment>
            : <span key={at} className="animate-word-reveal inline">{word}</span>;
        })}
      </>
    );
  }
  return (
    <>
      {cutoff > 0 ? parts.slice(0, cutoff).join("") : null}
      {parts.slice(cutoff).map((part, i) =>
        part.trim() ? (
          <span key={cutoff + i} className="animate-word-reveal inline">
            {part}
          </span>
        ) : (
          <React.Fragment key={cutoff + i}>{part}</React.Fragment>
        ),
      )}
    </>
  );
}

/** The direction `nodes` end in: code and links stand on their own, and a line break starts afresh. */
function flowAfter(nodes: InlineNode[], flow?: Flow): Flow | undefined {
  return nodes.reduce((now, node) => node.type === "text" ? readBidi(node.value, { flow: now }).flow
    : node.type === "br" ? undefined
      : "children" in node && node.type !== "link" ? flowAfter(node.children, now) : now, flow);
}

function BidiPieces({ parts }: { parts: BidiPart[] }) {
  return parts.map((part, i) => <React.Fragment key={i}><BidiPiece part={part} /></React.Fragment>);
}

function InlineNodes({
  nodes,
  animateTail = false,
  flow,
}: {
  nodes: InlineNode[];
  animateTail?: boolean;
  /** The direction the text before these nodes ended in. */
  flow?: Flow;
}) {
  const rtl = React.useContext(ReplyDirContext) === "rtl";
  const flows = React.useMemo(() => {
    let now = flow;
    return nodes.map((node) => {
      const before = now;
      if (rtl) now = flowAfter([node], now);
      return before;
    });
  }, [nodes, flow, rtl]);
  return (
    <>
      {nodes.map((node, idx) => {
        const isLast = animateTail && idx === nodes.length - 1;
        switch (node.type) {
          case "text":
            return (
              <React.Fragment key={idx}>
                <AnimatedText text={node.value} animate={isLast} flow={flows[idx]} />
              </React.Fragment>
            );
          case "br":
            return <br key={idx} />;
          case "code":
            return (
              <code
                key={idx}
                dir="ltr"
                translate="no"
                className={cn(
                  "rounded-[5px] border border-border bg-code-bg px-[0.38em] py-[0.1em] align-baseline font-mono text-[0.84em] text-foreground [box-decoration-break:clone] [unicode-bidi:isolate]",
                  node.color ? "inline-flex items-center gap-1.5" : "inline",
                )}
              >
                {node.color ? (
                  <span
                    aria-hidden="true"
                    className="inline-block size-2.5 shrink-0 rounded-xs border border-border-strong"
                    style={{ backgroundColor: node.color }}
                  />
                ) : null}
                <span>{node.value}</span>
              </code>
            );
          case "kbd":
            return (
              <kbd
                key={idx}
                dir="ltr"
                translate="no"
                className="inline-block rounded-[5px] border border-border-strong bg-subtle px-[0.42em] py-[0.08em] font-mono text-[0.78em] font-medium leading-[1.35] text-foreground shadow-[inset_0_-1px_0_var(--strong-rule)] [unicode-bidi:isolate]"
              >
                {node.value}
              </kbd>
            );
          case "math":
            return (
              <span
                key={idx}
                dir="ltr"
                translate="no"
                className="text-foreground [unicode-bidi:isolate]"
              >
                <MathExpression latex={node.value} />
              </span>
            );
          case "strong":
            return (
              <strong key={idx} className="font-semibold text-foreground">
                <InlineNodes nodes={node.children} animateTail={isLast} flow={flows[idx]} />
              </strong>
            );
          case "em":
            return (
              <em key={idx} className="italic">
                <InlineNodes nodes={node.children} animateTail={isLast} flow={flows[idx]} />
              </em>
            );
          case "del":
            return (
              <del key={idx} className="text-muted-foreground line-through">
                <InlineNodes nodes={node.children} animateTail={isLast} flow={flows[idx]} />
              </del>
            );
          case "sup":
          case "sub":
            return React.createElement(
              node.type,
              { key: idx, className: "text-[0.75em] leading-none" },
              <InlineNodes nodes={node.children} animateTail={isLast} flow={flows[idx]} />,
            );
          case "mark":
            return (
              <mark key={idx} className="rounded-[3px] bg-warn-tint px-0.5 text-foreground">
                <InlineNodes nodes={node.children} animateTail={isLast} flow={flows[idx]} />
              </mark>
            );
          case "ins":
            return (
              <ins key={idx} className="underline decoration-border-strong underline-offset-[3px]">
                <InlineNodes nodes={node.children} animateTail={isLast} flow={flows[idx]} />
              </ins>
            );
          case "footnoteRef":
            return (
              <sup key={idx} className="ms-0.5 text-[0.72em] leading-none">
                <a
                  href={`#note-${node.n}`}
                  onClick={(event) => {
                    event.preventDefault();
                    const target = event.currentTarget
                      .closest(".reply-prose")
                      ?.querySelector<HTMLElement>(`[data-footnote="${node.n}"]`);
                    target?.scrollIntoView({ block: "nearest", behavior: "smooth" });
                    target?.focus({ preventScroll: true });
                  }}
                  aria-label={`Note ${node.n}`}
                  className="font-semibold text-accent-text no-underline hover:underline"
                >
                  [{node.n}]
                </a>
              </sup>
            );
          case "link":
            if (node.isImageRef) {
              return (
                <a
                  key={idx}
                  href={node.href}
                  target="_blank"
                  rel="noopener noreferrer"
                  title={node.title || node.href}
                  className="inline-flex items-center gap-1.5 rounded-md fill border border-transparent bg-subtle px-2 py-0.5 align-baseline text-[0.84em] font-medium text-foreground no-underline transition-colors [unicode-bidi:isolate] hover:bg-hover"
                >
                  <ImageIcon className="size-3 shrink-0 text-muted-foreground" aria-hidden="true" />
                  <span>
                    <InlineNodes nodes={node.children} />
                  </span>
                  <ExternalLink
                    className="size-3 shrink-0 opacity-75 rtl:-scale-x-100"
                    aria-hidden="true"
                  />
                </a>
              );
            }
            return (
              <a
                key={idx}
                href={node.href}
                target="_blank"
                rel="noopener noreferrer"
                title={node.title || node.href}
                className="inline font-medium text-foreground underline decoration-border-strong underline-offset-[3px] transition-colors [unicode-bidi:isolate] hover:decoration-foreground"
              >
                <InlineNodes nodes={node.children} />
                <ExternalLink
                  className="ms-1.5 inline-block size-3 shrink-0 -translate-y-0.5 align-baseline opacity-80 rtl:-scale-x-100"
                  aria-hidden="true"
                />
              </a>
            );
        }
      })}
    </>
  );
}

/* --- Display Math Block Component ---------------------------------------------------- */

const DisplayMathCard = React.memo(function DisplayMathCard({
  latex,
  enterCls,
}: {
  latex: string;
  enterCls?: string;
}) {
  const { state: copyState, copied, copy } = useCopy();

  const handleCopy = () => copy(latex);

  return (
    <div
      className={cn(
        "group relative overflow-hidden rounded-xl border border-border-strong bg-code-bg sm:flex sm:items-start",
        enterCls,
      )}
    >
      <div
        dir="ltr"
        translate="no"
        className="overflow-x-auto overscroll-x-contain px-4 pt-12 pb-4 text-center text-[1.0625em] text-foreground sm:min-w-0 sm:flex-1 sm:ps-5 sm:pe-2 sm:pt-4"
      >
        <MathExpression latex={latex} display />
      </div>
      <button
        type="button"
        onClick={handleCopy}
        aria-label="Copy formula"
        className="hit-expand-sm absolute right-2 top-2 inline-flex min-h-8 shrink-0 items-center gap-1.5 rounded-md border border-border-strong bg-elevated px-2.5 text-xs font-medium text-foreground transition-colors hover:bg-active sm:static sm:m-2.5 sm:ms-0"
      >
        {copied ? (
          <Check className="size-3 text-ok" aria-hidden="true" />
        ) : (
          <Copy className="size-3" aria-hidden="true" />
        )}
        <span>{copyLabel(copyState)}</span>
      </button>
    </div>
  );
});

/* --- Interactive Code & ASCII Diagram Card Component --------------------------------- */

function extractMetaLabel(meta?: string): string {
  if (!meta) return "";
  const quoted = meta.match(/(?:title|file|filename)=["']([^"']+)["']/i);
  if (quoted) return quoted[1].trim().slice(0, 64);
  const plain = meta.match(/(?:title|file|filename)=(\S+)/i);
  if (plain) return plain[1].trim().slice(0, 64);
  const firstToken = meta.split(/\s+/)[0] || "";
  if (/[./_-]/.test(firstToken) && !firstToken.startsWith("{")) {
    return firstToken.slice(0, 64);
  }
  return "";
}

export const CodeCard = React.memo(function CodeCard({
  lang,
  meta,
  code,
  streaming = false,
}: {
  lang: string;
  meta?: string;
  code: string;
  streaming?: boolean;
}) {
  const [wrapped, setWrapped] = React.useState(false);
  const { state: copyState, copied, copy } = useCopy();
  const isDiagram = React.useMemo(() => isDiagramCodeBlock(lang, code), [lang, code]);
  const lines = React.useMemo<HighlightToken[][]>(
    () => (isDiagram ? code.split("\n").map((text) => [{ text }]) : highlightLines(code, lang)),
    [code, lang, isDiagram],
  );
  // Only default-collapse long blocks loaded from history; never yank a live-streamed block shut.
  const startedStreamingRef = React.useRef(streaming);
  const isLong = !streaming && lines.length > 28;
  const [collapsed, setCollapsed] = React.useState(() => !startedStreamingRef.current && isLong);
  const showLineNumbers = shouldShowLineNumbers(lang, lines.length, isDiagram);
  const metaLabel = extractMetaLabel(meta);
  const langLabel = isDiagram && !lang ? "Diagram" : prettyLang(lang);

  const handleCopy = () => copy(code);

  return (
    <div className="min-w-0 overflow-hidden rounded-xl border border-border bg-code-bg [overflow-wrap:normal]">
      <div className="flex items-center justify-between gap-2 border-b border-border bg-code-head px-3 py-1.5">
        <div className="flex min-w-0 items-center gap-2">
          <span translate="no" className="shrink-0 whitespace-nowrap text-xs font-semibold text-foreground">
            {langLabel}
          </span>
          {metaLabel ? (
            <span
              translate="no"
              title={metaLabel}
              className="min-w-0 truncate rounded fill border border-transparent bg-subtle px-1.5 py-0.5 font-mono text-xs text-muted-foreground"
            >
              {metaLabel}
            </span>
          ) : null}
          {!isDiagram && lines.length >= 5 ? (
            <span dir="ltr" className="hidden shrink-0 whitespace-nowrap text-xs tabular-nums text-muted-foreground sm:inline">
              {lines.length} lines
            </span>
          ) : null}
        </div>
        <div className="flex shrink-0 items-center gap-1">
          {!isDiagram ? (
            <button
              type="button"
              aria-pressed={wrapped}
              aria-label="Toggle line wrap"
              title="Toggle line wrap"
              onClick={() => setWrapped((w) => !w)}
              className={cn(
                "hit-expand-sm inline-flex min-h-7.5 min-w-7.5 shrink-0 items-center justify-center gap-1 whitespace-nowrap rounded-md border px-2 text-xs font-medium transition-colors",
                wrapped
                  ? "border-accent-border bg-accent-tint text-accent-text"
                  : "border-transparent text-muted-foreground hover:bg-hover hover:text-foreground",
              )}
            >
              <WrapText className="size-3.5 shrink-0" aria-hidden="true" />
              <span className="hidden sm:inline">Wrap</span>
            </button>
          ) : null}
          <button
            type="button"
            onClick={handleCopy}
            className="hit-expand-sm inline-flex min-h-7.5 shrink-0 items-center gap-1 whitespace-nowrap rounded-md border border-transparent px-2 text-xs font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground"
          >
            {copied ? (
              <Check className="size-3.5 shrink-0 text-ok" aria-hidden="true" />
            ) : (
              <Copy className="size-3.5 shrink-0" aria-hidden="true" />
            )}
            <span>{copyLabel(copyState)}</span>
          </button>
        </div>
      </div>

      <pre
        dir="ltr"
        // Long lines scroll sideways, and the arrow keys need a stop to do it from.
        tabIndex={!wrapped && code.split("\n").some((line) => line.length > 40) ? 0 : undefined}
        className={cn(
          "m-0 overflow-x-auto overscroll-x-contain px-4 py-3.5 font-mono text-[0.83rem] [tab-size:4]",
          isDiagram ? "text-diagram leading-[1.32] whitespace-pre" : "leading-[1.6]",
          !isDiagram && (wrapped ? "whitespace-pre-wrap break-words" : "whitespace-pre"),
          collapsed && isLong ? "max-h-80 overflow-y-hidden code-fade-mask" : "",
        )}
      >
        <code translate="no" className={cn("block", showLineNumbers && "has-line-nums")}>
          {lines.map((tokens, idx) => (
            <span key={idx} className="code-line">
              {showLineNumbers ? (
                <span className="code-ln" aria-hidden="true">
                  {idx + 1}
                </span>
              ) : null}
              <span className="min-w-0">
                {tokens.map((t, ti) =>
                  t.cls ? (
                    <span key={ti} className={`tok-${t.cls}`}>
                      {t.text}
                    </span>
                  ) : (
                    <React.Fragment key={ti}>{t.text}</React.Fragment>
                  ),
                )}
              </span>
              {idx < lines.length - 1 ? "\n" : null}
            </span>
          ))}
        </code>
      </pre>

      {isLong ? (
        <button
          type="button"
          onClick={() => setCollapsed((c) => !c)}
          className="flex min-h-9 w-full items-center justify-center gap-1.5 border-t border-border bg-code-head px-3 py-1.5 text-xs font-semibold text-accent-text transition-colors hover:bg-hover"
        >
          {collapsed ? (
            <>
              <ChevronDown className="size-3.5" aria-hidden="true" />
              <span dir="ltr">Show all {lines.length} lines</span>
            </>
          ) : (
            <>
              <ChevronUp className="size-3.5" aria-hidden="true" />
              <span>Collapse code</span>
            </>
          )}
        </button>
      ) : null}
    </div>
  );
});

/* --- Visual Block Dispatcher (Chart, Mermaid, or CodeCard) --------------------------- */

/* --- Lyrics and poems --------------------------------------------------------------- */

/** The title a model gives a lyrics block: `lyrics Rainy Monday`, `lyrics "Rainy Monday"` or `title="…"`. */
function lyricsTitle(meta?: string): string {
  const raw = extractMetaLabel(meta) || (meta ?? "");
  return raw.trim().replace(/^title=/i, "").replace(/^["'“‘]+|["'”’]+$/g, "").trim().slice(0, 80);
}

/* Lyrics read like a lyric sheet, not like code: the reply's own typeface, one sung line per line,
   a gap between stanzas, each section's name as a small label, and the chorus marked by a rule at
   its start so it is easy to find again. A line that is only a sung aside, "(oh-oh)", is muted. */
const LyricsCard = React.memo(function LyricsCard({
  kind,
  meta,
  text,
}: {
  kind: string;
  meta?: string;
  text: string;
}) {
  const { state: copyState, copied, copy } = useCopy();
  const stanzas = React.useMemo(() => parseLyrics(text), [text]);
  const dir = React.useMemo(() => detectTextDir(text.replace(/\[[^\]\n]*\]|[*_>#]/g, " ")), [text]);
  const heading = lyricsTitle(meta) || (kind === "poem" ? "Poem" : "Lyrics");

  const handleCopy = () => {
    const sheet = stanzas
      .map((stanza) =>
        [stanza.label ? `[${stanza.label}]` : "", ...stanza.lines.map((line) => inlinePlainText(parseInlines(line)))]
          .filter(Boolean)
          .join("\n"),
      )
      .join("\n\n");
    void copy(sheet);
  };

  return (
    <figure dir={dir} className="m-0 min-w-0 overflow-hidden rounded-xl border border-border bg-surface">
      <figcaption className="flex items-center justify-between gap-2 border-b border-border bg-code-head px-3 py-1.5">
        <span className="flex min-w-0 items-center gap-2">
          <Music2 className="size-3.5 shrink-0 text-accent-text" aria-hidden="true" />
          <span dir="auto" title={heading} className="min-w-0 truncate text-xs font-semibold text-foreground">
            {heading}
          </span>
        </span>
        <button
          type="button"
          onClick={handleCopy}
          aria-label={`Copy ${kind === "poem" ? "poem" : "lyrics"}`}
          className="hit-expand-sm inline-flex min-h-7.5 shrink-0 items-center gap-1 whitespace-nowrap rounded-md border border-transparent px-2 text-xs font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground"
        >
          {copied ? (
            <Check className="size-3.5 shrink-0 text-ok" aria-hidden="true" />
          ) : (
            <Copy className="size-3.5 shrink-0" aria-hidden="true" />
          )}
          <span>{copyLabel(copyState)}</span>
        </button>
      </figcaption>
      <div className="grid grid-cols-[minmax(0,1fr)] gap-5 px-5 py-4 text-start">
        {stanzas.map((stanza, idx) => (
          <section
            key={idx}
            aria-label={stanza.label || undefined}
            className={cn("grid gap-1", stanza.chorus && "border-s border-border-strong ps-3.5")}
          >
            {stanza.label ? (
              <p dir="auto" className="m-0 text-xs font-semibold uppercase tracking-[0.08em] text-muted-foreground">
                {stanza.label}
              </p>
            ) : null}
            <div>
              {stanza.lines.map((line, lineIdx) => (
                <p
                  key={lineIdx}
                  dir="auto"
                  className={cn(
                    "m-0 text-start text-[0.975rem] leading-[1.7] text-foreground",
                    isBackingLine(line) && "italic text-muted-foreground",
                  )}
                >
                  <InlineNodes nodes={parseInlines(line)} />
                </p>
              ))}
            </div>
          </section>
        ))}
      </div>
    </figure>
  );
});

function FencedBlock({
  lang,
  meta,
  value,
  streaming,
  onExpandVisual,
}: {
  lang: string;
  meta?: string;
  value: string;
  streaming?: boolean;
  onExpandVisual?: (payload: ExpandedVisualPayload) => void;
}) {
  const key = lang.trim().toLowerCase();

  if (LYRIC_FENCES.has(key)) {
    return <LyricsCard kind={key} meta={meta} text={value} />;
  }

  if (key === "chart") {
    const spec = parseChartSpec(value);
    if (spec) {
      return <ChartCard spec={spec} rawSource={value} onExpand={onExpandVisual} />;
    }
    if (streaming) {
      return (
        <div
          role="status"
          aria-label="Drafting chart"
          className="grid gap-2.5 rounded-xl fill border border-transparent bg-subtle p-4"
        >
          <span className="text-xs font-medium text-muted-foreground">Drafting chart…</span>
          <Skeleton className="h-44 w-full rounded-lg" />
        </div>
      );
    }
  }

  if (key === "mermaid") {
    const model = parseMermaid(value);
    if (model) {
      return <MermaidDiagramCard model={model} rawSource={value} onExpand={onExpandVisual} />;
    }
    const sourceType = mermaidSourceType(value);
    if (sourceType) {
      return <MermaidSourceCard type={sourceType} rawSource={value} />;
    }
    if (streaming) {
      return (
        <div
          role="status"
          aria-label="Drafting diagram"
          className="grid gap-2.5 rounded-xl fill border border-transparent bg-subtle p-4"
        >
          <span className="text-xs font-medium text-muted-foreground">Drafting diagram…</span>
          <Skeleton className="h-40 w-full rounded-lg" />
        </div>
      );
    }
  }

  return <CodeCard lang={lang} meta={meta} code={value} streaming={streaming} />;
}

/* --- Interactive Sortable & Filterable Data Table Component -------------------------- */

const UNIT_MULTIPLIERS: Record<string, number> = {
  b: 1,
  kb: 1e3,
  kib: 1024,
  mb: 1e6,
  mib: 1024 ** 2,
  gb: 1e9,
  gib: 1024 ** 3,
  tb: 1e12,
  tib: 1024 ** 4,
  us: 1e-6,
  µs: 1e-6,
  ms: 1e-3,
  s: 1,
  sec: 1,
  m: 60,
  min: 60,
  h: 3600,
  hr: 3600,
  hz: 1,
  khz: 1e3,
  mhz: 1e6,
  ghz: 1e9,
};

function cellSortValue(plain: string) {
  const clean = plain.trim();
  const stripped = clean.replace(/^[~≈$€£¥₪₹+\s]+/, "").replace(/,/g, "");
  const m = stripped.match(/^(-?\d+(?:\.\d+)?)\s*([%a-zA-Zµ/]*)$/);
  if (m) {
    const base = Number(m[1]);
    if (Number.isFinite(base)) {
      const unit = (m[2] || "").toLowerCase();
      const mult = UNIT_MULTIPLIERS[unit] ?? 1;
      return { isNum: true, num: base * mult, str: clean.toLowerCase() };
    }
  }
  return { isNum: false, num: 0, str: clean.toLowerCase() };
}

function looksNumericCell(plain: string): boolean {
  const clean = plain.trim();
  return /^[~≈$€£¥₪₹+-]?\d[\d.,\s–-]*([%°a-zA-Zµ/]+)?$/.test(clean);
}

function tableToCsv(headers: string[], rows: string[][]): string {
  const esc = (v: string) => {
    const clean = v.trim();
    return /[",\n]/.test(clean) ? `"${clean.replace(/"/g, '""')}"` : clean;
  };
  return [headers.map(esc).join(","), ...rows.map((r) => r.map(esc).join(","))].join("\n");
}

/** Whether a horizontally scrolling box has more to show before or after what is in view. */
function useScrollEdges(ref: React.RefObject<HTMLElement | null>) {
  const [edges, setEdges] = React.useState({ before: false, after: false });
  React.useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const measure = () => {
      const max = el.scrollWidth - el.clientWidth;
      const pos = Math.abs(el.scrollLeft); // negative in right-to-left boxes
      const next = { before: max > 1 && pos > 1, after: max > 1 && pos < max - 1 };
      setEdges((prev) => (prev.before === next.before && prev.after === next.after ? prev : next));
    };
    measure();
    el.addEventListener("scroll", measure, { passive: true });
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    if (el.firstElementChild) observer.observe(el.firstElementChild);
    return () => {
      el.removeEventListener("scroll", measure);
      observer.disconnect();
    };
  }, [ref]);
  return edges;
}

/** Soft fades at the ends of a sideways-scrolling box, shown only while there is more to that side. */
function ScrollFades({ before, after }: { before: boolean; after: boolean }) {
  return (
    <>
      <span
        aria-hidden="true"
        className={cn(
          "pointer-events-none absolute inset-y-0 start-0 w-8 bg-linear-to-r from-surface to-transparent transition-opacity duration-150 rtl:bg-linear-to-l",
          before ? "opacity-100" : "opacity-0",
        )}
      />
      <span
        aria-hidden="true"
        className={cn(
          "pointer-events-none absolute inset-y-0 end-0 w-8 bg-linear-to-l from-surface to-transparent transition-opacity duration-150 rtl:bg-linear-to-r",
          after ? "opacity-100" : "opacity-0",
        )}
      />
    </>
  );
}

const DataTableCard = React.memo(function DataTableCard({
  headers,
  aligns,
  rows,
  dir = "ltr",
}: {
  dir?: "ltr" | "rtl";
  headers: InlineNode[][];
  aligns: ("left" | "center" | "right")[];
  rows: InlineNode[][][];
}) {
  const [sortCol, setSortCol] = React.useState<number>(-1);
  const [sortDir, setSortDir] = React.useState<"ascending" | "descending" | "none">("none");
  const [filter, setFilter] = React.useState("");
  const { state: copyState, copied, copy } = useCopy();
  const scrollRef = React.useRef<HTMLDivElement>(null);
  const edges = useScrollEdges(scrollRef);

  const plainHeaders = React.useMemo(() => headers.map(inlinePlainText), [headers]);
  const plainRows = React.useMemo(
    () => rows.map((row) => row.map(inlinePlainText)),
    [rows],
  );

  const visibleRows = React.useMemo(() => {
    const q = filter.trim().toLowerCase();
    const indexed = rows.map((cells, origIdx) => ({
      cells,
      plain: plainRows[origIdx] ?? [],
      origIdx,
    }));
    let list = q
      ? indexed.filter((r) => r.plain.some((text) => text.toLowerCase().includes(q)))
      : indexed;
    if (sortCol >= 0 && sortDir !== "none") {
      list = list.slice().sort((a, b) => {
        const av = cellSortValue(a.plain[sortCol] ?? "");
        const bv = cellSortValue(b.plain[sortCol] ?? "");
        const cmp =
          av.isNum && bv.isNum
            ? av.num - bv.num
            : av.str.localeCompare(bv.str, undefined, { numeric: true });
        return sortDir === "ascending" ? cmp : -cmp;
      });
    }
    return list;
  }, [rows, plainRows, filter, sortCol, sortDir]);

  const handleSort = (idx: number) => {
    if (sortCol === idx) {
      if (sortDir === "ascending") {
        setSortDir("descending");
      } else if (sortDir === "descending") {
        setSortCol(-1);
        setSortDir("none");
      } else {
        setSortDir("ascending");
      }
    } else {
      setSortCol(idx);
      setSortDir("ascending");
    }
  };

  const handleCopyCsv = () => copy(tableToCsv(plainHeaders, visibleRows.map((r) => r.plain)));

  return (
    <div className="min-w-0 overflow-hidden rounded-xl border border-border bg-surface [overflow-wrap:normal]">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-code-head px-3 py-1.5">
        <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap text-xs font-semibold tabular-nums text-muted-foreground">
          <Table2 className="size-3.5 shrink-0 text-accent-text" aria-hidden="true" />
          <span dir="ltr">
            {visibleRows.length} {visibleRows.length === 1 ? "row" : "rows"} · {headers.length} {headers.length === 1 ? "col" : "cols"}
          </span>
        </span>
        {rows.length >= 6 ? (
          <label
            dir={detectTextDir(filter)}
            className="composer-field order-last flex basis-full items-center gap-1.5 rounded-lg border ps-2.5 pe-2 sm:order-none sm:ms-auto sm:w-40 sm:basis-auto"
          >
            <Search className="pointer-events-none size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
            <input
              type="search"
              dir="auto"
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
              placeholder="Filter rows…"
              aria-label="Filter table rows"
              className="search-input min-h-8 w-full min-w-0 border-0 bg-transparent text-base text-foreground placeholder:text-muted-foreground focus:outline-none focus-visible:outline-none md:text-xs"
            />
          </label>
        ) : null}
        <button
          type="button"
          onClick={handleCopyCsv}
          className="hit-expand-sm inline-flex min-h-7.5 shrink-0 items-center gap-1 whitespace-nowrap rounded-md px-2 text-xs font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground"
        >
          {copied ? (
            <Check className="size-3.5 shrink-0 text-ok" aria-hidden="true" />
          ) : (
            <Copy className="size-3.5 shrink-0" aria-hidden="true" />
          )}
          <span>{copyLabel(copyState, "Copy CSV")}</span>
        </button>
      </div>

      <div className="relative" dir={dir}>
      <div
        ref={scrollRef}
        className="max-w-full overflow-x-auto overscroll-x-contain"
        tabIndex={0}
        role="region"
        aria-label="Data table"
      >
        <table className="w-full border-collapse text-start text-[0.865rem] leading-snug">
          <thead>
            <tr className="border-b border-border bg-subtle">
              {headers.map((hNodes, colIdx) => {
                const align = aligns[colIdx] || "left";
                const isSorted = sortCol === colIdx && sortDir !== "none";
                return (
                  <th
                    key={colIdx}
                    scope="col"
                    aria-sort={isSorted ? sortDir : "none"}
                    className={cn(
                      "whitespace-nowrap text-xs font-semibold text-foreground",
                      rows.length < 2 && "px-3.5 py-2.5",
                      align === "center" ? "text-center" : align === "right" ? "text-right" : "text-start",
                    )}
                  >
                    {rows.length >= 2 ? (
                      <button
                        type="button"
                        onClick={() => handleSort(colIdx)}
                        className={cn(
                          "inline-flex min-h-9 w-full items-center gap-1 whitespace-nowrap px-3.5 py-2 text-inherit transition-colors hover:bg-hover/60 hover:text-accent-text",
                          align === "center" && "justify-center",
                          align === "right" && "justify-end",
                        )}
                      >
                        <span dir="auto">
                          <InlineNodes nodes={hNodes} />
                        </span>
                        {isSorted ? (
                          sortDir === "ascending" ? (
                            <ArrowUp className="size-3 shrink-0 text-accent-text" aria-hidden="true" />
                          ) : (
                            <ArrowDown className="size-3 shrink-0 text-accent-text" aria-hidden="true" />
                          )
                        ) : (
                          <ArrowUpDown className="size-3 shrink-0 text-muted-foreground opacity-75" aria-hidden="true" />
                        )}
                      </button>
                    ) : (
                      <span dir="auto">
                        <InlineNodes nodes={hNodes} />
                      </span>
                    )}
                  </th>
                );
              })}
            </tr>
          </thead>
          <tbody>
            {visibleRows.length === 0 ? (
              <tr>
                <td
                  colSpan={headers.length}
                  className="px-3.5 py-6 text-center text-xs text-muted-foreground"
                >
                  No rows match “<bdi>{filter.trim()}</bdi>”.
                </td>
              </tr>
            ) : (
              visibleRows.map((row) => (
                <tr
                  key={row.origIdx}
                  className="border-b border-border last:border-b-0 transition-colors hover:bg-subtle/80"
                >
                  {headers.map((_, cIdx) => {
                    const cellNodes = row.cells[cIdx] ?? [];
                    const plain = row.plain[cIdx] ?? "";
                    const align = aligns[cIdx] || "left";
                    const num = looksNumericCell(plain);
                    return (
                      <td
                        key={cIdx}
                        className={cn(
                          "px-3.5 py-2.5 align-top text-foreground [overflow-wrap:break-word]",
                          align === "center" ? "text-center" : align === "right" ? "text-right" : "text-start",
                          num && "tabular-nums",
                          // A short name stays on one line; the table scrolls sideways instead.
                          num || plain.length <= 14 ? "whitespace-nowrap" : "min-w-[9rem]",
                        )}
                      >
                        <span dir="auto">
                          <InlineNodes nodes={cellNodes} />
                        </span>
                      </td>
                    );
                  })}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
      <ScrollFades {...edges} />
      </div>
    </div>
  );
});

/* --- Semantic Callout Card Component ------------------------------------------------- */

const CALLOUT_STYLES: Record<
  CalloutTone,
  { wrap: string; head: string; Icon: React.ComponentType<{ className?: string }> }
> = {
  tip: { wrap: "border-ok-border bg-ok-tint", head: "text-ok", Icon: Lightbulb },
  info: { wrap: "border-info-border bg-info-tint", head: "text-info", Icon: Info },
  warn: { wrap: "border-warn-border bg-warn-tint", head: "text-warn", Icon: AlertTriangle },
  danger: { wrap: "border-error-border bg-error-tint", head: "text-error-text", Icon: AlertCircle },
};

function CalloutCard({
  tone,
  title,
  blocks,
  streaming,
  animateBlock,
  onExpandVisual,
}: {
  tone: CalloutTone;
  title: string;
  blocks: BlockNode[];
  streaming?: boolean;
  animateBlock?: boolean;
  onExpandVisual?: (payload: ExpandedVisualPayload) => void;
}) {
  const { wrap, head, Icon } = CALLOUT_STYLES[tone];
  const dir = React.useContext(ReplyDirContext);
  return (
    <aside
      dir={dir}
      className={cn(
        "grid gap-1.5 rounded-xl border px-4 py-3",
        wrap,
        animateBlock && "animate-block-reveal",
      )}
    >
      <div className={cn("inline-flex items-center gap-1.5 text-xs font-semibold tracking-wide", head)}>
        <Icon className="size-4 shrink-0" aria-hidden="true" />
        <span>{title}</span>
      </div>
      <div className="grid grid-cols-[minmax(0,1fr)] gap-2 text-[0.9375rem] text-foreground">
        <BlockList blocks={blocks} streaming={streaming} onExpandVisual={onExpandVisual} />
      </div>
    </aside>
  );
}

/* --- Collapsible Details Block Component --------------------------------------------- */

function DetailsCard({
  summary,
  blocks,
  defaultOpen = false,
  streaming,
  enterCls,
  onExpandVisual,
}: {
  summary: InlineNode[];
  blocks: BlockNode[];
  defaultOpen?: boolean;
  streaming?: boolean;
  enterCls?: string;
  onExpandVisual?: (payload: ExpandedVisualPayload) => void;
}) {
  return (
    <details
      open={defaultOpen || undefined}
      className={cn(
        "group overflow-hidden rounded-xl fill border border-transparent bg-subtle",
        enterCls,
      )}
    >
      <summary
        dir="auto"
        className="flex min-h-11 cursor-pointer list-none items-center gap-2 px-3.5 py-2.5 text-start text-sm font-semibold text-foreground transition-colors hover:bg-hover/60 [&::-webkit-details-marker]:hidden md:min-h-10"
      >
        <ChevronRight
          className="size-4 shrink-0 text-muted-foreground transition-transform duration-150 group-open:rotate-90 rtl:rotate-180"
          aria-hidden="true"
        />
        <span className="min-w-0 flex-1">
          <InlineNodes nodes={summary} />
        </span>
      </summary>
      <div className="grid grid-cols-[minmax(0,1fr)] gap-2.5 border-t border-border bg-surface/50 px-4 py-3">
        <BlockList blocks={blocks} streaming={streaming} onExpandVisual={onExpandVisual} />
      </div>
    </details>
  );
}

/* --- Interactive Checklist & Nested List Components ---------------------------------- */

function InteractiveChecklistCard({ list, animateBlock }: { list: ListNode; animateBlock?: boolean }) {
  const listId = React.useId();
  const taskSig = list.items.map((it) => (it.task ? "1" : "0")).join("");
  const [checked, setChecked] = React.useState<boolean[]>(() =>
    list.items.map((it) => Boolean(it.task)),
  );
  const prevSigRef = React.useRef(taskSig);

  React.useEffect(() => {
    if (prevSigRef.current !== taskSig) {
      prevSigRef.current = taskSig;
      setChecked((prev) =>
        list.items.map((it, idx) => (idx < prev.length ? prev[idx] : Boolean(it.task))),
      );
    }
  }, [taskSig, list.items]);

  const doneCount = checked.filter(Boolean).length;
  const pct = list.items.length ? Math.round((doneCount / list.items.length) * 100) : 0;

  return (
    <div
      className={cn(
        "overflow-hidden rounded-xl fill border border-transparent bg-subtle",
        animateBlock && "animate-block-reveal",
      )}
    >
      <div className="flex items-center justify-between gap-3 border-b border-border bg-code-head px-3.5 py-2">
        <span dir="ltr" className="text-xs font-semibold tabular-nums text-muted-foreground">
          {doneCount} of {list.items.length} completed
        </span>
        <span
          className="h-1.5 w-24 overflow-hidden rounded-full bg-track"
          aria-hidden="true"
        >
          <span
            className="block h-full rounded-full bg-primary transition-[width] duration-200"
            style={{ width: `${pct}%` }}
          />
        </span>
      </div>
      <ul className="grid list-none gap-1 p-2">
        {list.items.map((item, idx) => {
          const isChecked = checked[idx] ?? Boolean(item.task);
          const itemId = `${listId}-item-${idx}`;
          return (
            <li key={idx} className="min-w-0 rounded-lg transition-colors hover:bg-hover/40">
              <label
                htmlFor={itemId}
                className="grid min-h-9 cursor-pointer grid-cols-[auto_minmax(0,1fr)] items-start gap-x-2.5 px-2 py-1.5"
              >
                <Checkbox
                  id={itemId}
                  checked={isChecked}
                  onCheckedChange={(v) =>
                    setChecked((prev) => prev.map((val, i) => (i === idx ? v === true : val)))
                  }
                  className="mt-0.5"
                />
                <span
                  dir="auto"
                  className={cn(
                    "min-w-0 text-start",
                    isChecked && "text-muted-foreground line-through decoration-muted-foreground/60",
                  )}
                >
                  <InlineNodes nodes={item.inlines} />
                </span>
              </label>
              {item.blocks.length > 0 ? (
                <div className="grid grid-cols-[minmax(0,1fr)] gap-2 pb-1.5 pe-2 ps-9">
                  <BlockList blocks={item.blocks} nested />
                </div>
              ) : null}
            </li>
          );
        })}
      </ul>
    </div>
  );
}

function ListBlock({
  list,
  nested = false,
  animateTail = false,
  animateBlock = false,
  streaming = false,
  onExpandVisual,
}: {
  list: ListNode;
  nested?: boolean;
  animateTail?: boolean;
  animateBlock?: boolean;
  streaming?: boolean;
  onExpandVisual?: (payload: ExpandedVisualPayload) => void;
}) {
  const replyDir = React.useContext(ReplyDirContext);
  const isChecklist =
    !nested &&
    !list.ordered &&
    list.items.length >= 2 &&
    list.items.every((it) => it.task !== null && it.blocks.length === 0);

  if (isChecklist) {
    return <InteractiveChecklistCard list={list} animateBlock={animateBlock} />;
  }

  const Tag = list.ordered ? "ol" : "ul";
  const lastNumber = list.start + list.items.length - 1;
  // The list takes the reply's direction, so its markers sit on the side its padding makes room on.
  return (
    <Tag
      dir={replyDir}
      start={list.ordered && list.start !== 1 ? list.start : undefined}
      className={cn(
        "m-0 grid grid-cols-[minmax(0,1fr)] gap-1.5 text-start",
        !list.ordered ? "ps-5.5" : lastNumber >= 100 ? "ps-9" : lastNumber >= 10 ? "ps-7" : "ps-5.5",
        list.ordered ? "list-decimal" : nested ? "list-[circle]" : "list-disc",
        nested && "mt-1.5",
        animateBlock && "animate-block-reveal",
      )}
    >
      {list.items.map((item, idx) => {
        const isLastItem = animateTail && idx === list.items.length - 1;
        const onlySublist = item.blocks.length > 0 && item.blocks.every((b) => b.type === "list");
        return (
          <li key={idx} className="min-w-0 text-start">
            {item.task !== null ? (
              <span
                role="img"
                aria-label={item.task ? "Done" : "Not done"}
                className="me-1.5 inline-flex translate-y-0.5 text-muted-foreground"
              >
                {item.task ? (
                  <SquareCheck className="size-4" aria-hidden="true" />
                ) : (
                  <Square className="size-4" aria-hidden="true" />
                )}
              </span>
            ) : null}
            <InlineNodes nodes={item.inlines} animateTail={isLastItem && item.blocks.length === 0} />
            {item.blocks.length > 0 ? (
              <div className={cn("grid grid-cols-[minmax(0,1fr)] gap-2.5", onlySublist ? "" : item.inlines.length ? "mt-2" : "")}>
                <BlockList
                  blocks={item.blocks}
                  nested
                  streaming={streaming && isLastItem}
                  animateWords={isLastItem}
                  onExpandVisual={onExpandVisual}
                />
              </div>
            ) : null}
          </li>
        );
      })}
    </Tag>
  );
}

/* --- Block List Renderer ------------------------------------------------------------- */

function BlockList({
  blocks,
  streaming = false,
  animateWords = false,
  animateBlocks = false,
  nested = false,
  onExpandVisual,
}: {
  blocks: BlockNode[];
  nested?: boolean;
  streaming?: boolean;
  animateWords?: boolean;
  animateBlocks?: boolean;
  onExpandVisual?: (payload: ExpandedVisualPayload) => void;
}) {
  const replyDir = React.useContext(ReplyDirContext);
  const headingLevels: number[] = [];
  return (
    <>
      {blocks.map((block, idx) => {
        const isLast = idx === blocks.length - 1;
        const tailWords = animateWords && isLast;
        const enterCls = animateBlocks ? "animate-block-reveal" : undefined;

        switch (block.type) {
          case "heading": {
            const cls = cn(
              "text-foreground leading-snug",
              idx > 0 ? (block.level <= 2 ? "mt-4" : "mt-3") : "mt-0.5",
              block.level === 1 && "font-display text-[1.4rem] font-semibold tracking-[-0.025em]",
              block.level === 2 && "font-display text-[1.25rem] font-semibold tracking-[-0.02em]",
              block.level === 3 && "font-display text-[1.01rem] font-semibold tracking-[-0.014em]",
              block.level === 4 && "text-[0.94rem] font-semibold text-foreground",
              block.level === 5 && "text-[0.875rem] font-semibold text-muted-foreground",
              block.level >= 6 && "text-xs font-semibold text-muted-foreground",
              enterCls,
            );
            while (headingLevels.length && headingLevels.at(-1)! >= block.level) {
              headingLevels.pop();
            }
            headingLevels.push(block.level);
            const Tag = `h${Math.min(6, headingLevels.length + 1)}` as "h2" | "h3" | "h4" | "h5" | "h6";
            return (
              <Tag key={idx} dir="auto" className={cn(cls, "text-start")}>
                <InlineNodes nodes={block.inlines} animateTail={tailWords} />
              </Tag>
            );
          }
          case "paragraph":
            return (
              <p key={idx} dir="auto" className={cn("m-0 text-start", enterCls)}>
                <InlineNodes nodes={block.inlines} animateTail={tailWords} />
                {streaming && isLast && animateWords ? (
                  <span
                    aria-hidden="true"
                    className="animate-stream-cursor ms-1 inline-block h-[1em] w-1.5 translate-y-[0.14em] rounded-xs bg-primary align-baseline"
                  />
                ) : null}
              </p>
            );
          case "code":
            return (
              <div key={idx} className={enterCls}>
                <FencedBlock
                  lang={block.lang}
                  meta={block.meta}
                  value={block.value}
                  streaming={streaming && isLast}
                  onExpandVisual={onExpandVisual}
                />
              </div>
            );
          case "table":
            return (
              <div key={idx} className={enterCls}>
                <DataTableCard headers={block.headers} aligns={block.aligns} rows={block.rows} dir={replyDir} />
              </div>
            );
          case "callout":
            return (
              <CalloutCard
                key={idx}
                tone={block.tone}
                title={block.title}
                blocks={block.blocks}
                streaming={streaming}
                animateBlock={animateBlocks}
                onExpandVisual={onExpandVisual}
              />
            );
          case "blockquote":
            return (
              <blockquote
                key={idx}
                dir="auto"
                className={cn(
                  "m-0 grid grid-cols-[minmax(0,1fr)] gap-2 rounded-xl fill border border-transparent bg-subtle px-4 py-3 text-start text-muted-foreground",
                  enterCls,
                )}
              >
                <BlockList
                  blocks={block.blocks}
                  streaming={streaming}
                  animateWords={tailWords}
                  onExpandVisual={onExpandVisual}
                />
              </blockquote>
            );
          case "details":
            return (
              <DetailsCard
                key={idx}
                summary={block.summary}
                blocks={block.blocks}
                defaultOpen={block.open}
                streaming={streaming}
                enterCls={enterCls}
                onExpandVisual={onExpandVisual}
              />
            );
          case "list":
            return (
              <ListBlock
                key={idx}
                list={block}
                nested={nested}
                animateTail={tailWords}
                animateBlock={animateBlocks}
                streaming={streaming}
                onExpandVisual={onExpandVisual}
              />
            );
          case "hr":
            return <hr key={idx} className={cn("my-1.5 border-0 border-t border-border", enterCls)} />;
          case "math":
            return <DisplayMathCard key={idx} latex={block.value} enterCls={enterCls} />;
          case "footnotes":
            return (
              <ol
                key={idx}
                aria-label="Notes"
                className={cn(
                  "m-0 grid grid-cols-[minmax(0,1fr)] gap-1 border-t border-border pt-2.5 ps-5.5 text-[0.84rem] text-muted-foreground list-decimal",
                  enterCls,
                )}
              >
                {block.items.map((item) => (
                  <li key={item.n} value={item.n} data-footnote={item.n} tabIndex={-1} className="min-w-0 outline-none">
                    <div className="grid grid-cols-[minmax(0,1fr)] gap-1.5">
                      <BlockList blocks={item.blocks} nested onExpandVisual={onExpandVisual} />
                    </div>
                  </li>
                ))}
              </ol>
            );
        }
      })}
    </>
  );
}

/* --- Public ReplyContent Component --------------------------------------------------- */

export const ReplyContent = React.memo(function ReplyContent({
  speaker,
  content,
  streaming = false,
  responseMode = "streamed",
  reduceMotion = false,
  steps,
  todos,
  activityDocked,
  lang = "en",
  onExpandVisual,
}: {
  speaker?: string;
  content: string;
  streaming?: boolean;
  responseMode?: ResponseMode;
  reduceMotion?: boolean;
  steps?: StepItem[];
  /** The run's todo list as it stands. */
  todos?: TodoItem[];
  activityDocked?: boolean;
  /** The reply's language, for the step log's own words. */
  lang?: ReplyLanguage;
  onExpandVisual?: (payload: ExpandedVisualPayload) => void;
}) {
  const parsed = React.useMemo(() => parseReply(content), [content]);
  const replyDir = React.useMemo(() => detectTextDir(content.replace(/```[\s\S]*?(?:```|$)|`[^`\n]*`|[#>*_|[\]()-]/g, " ")), [content]);
  const citedSources = React.useMemo(() => {
    const seen = new Set<string>();
    return parsed.sources.filter((src) => {
      if (src.image || seen.has(src.host)) return false;
      seen.add(src.host);
      return true;
    });
  }, [parsed.sources]);
  const [live] = React.useState(streaming);
  const [revealed, setRevealed] = React.useState(0);
  const isBlockModeStreaming = streaming && responseMode === "blocks";
  const available = parsed.blocks.length - (
    isBlockModeStreaming && !parsed.completeTail && parsed.blocks.length ? 1 : 0
  );
  const paceBlocks = live && responseMode === "blocks" && !reduceMotion;
  const visibleCount = paceBlocks ? Math.min(available, revealed) : available;

  React.useEffect(() => {
    if (!paceBlocks || available === revealed) return;
    if (available < revealed) {
      setRevealed(available);
      return;
    }
    const timer = window.setTimeout(() => {
      setRevealed(revealed + Math.max(1, Math.ceil((available - revealed) / 8)));
    }, revealed === 0 ? 0 : 95);
    return () => window.clearTimeout(timer);
  }, [available, paceBlocks, revealed]);

  const visibleBlocks = parsed.blocks.slice(0, visibleCount);
  const waitingForBlocks = isBlockModeStreaming || (paceBlocks && visibleCount < available);
  const lastBlockIsPara = visibleBlocks.at(-1)?.type === "paragraph";

  const answer = visibleBlocks.length ? (
    <BlockList
      blocks={visibleBlocks}
      streaming={streaming && !isBlockModeStreaming}
      animateWords={streaming && responseMode === "streamed" && !reduceMotion}
      animateBlocks={paceBlocks}
      onExpandVisual={onExpandVisual}
    />
  ) : null;

  return (
    <ReplyDirContext.Provider value={replyDir}>
    <div className="reply-prose grid min-w-0 grid-cols-[minmax(0,1fr)] gap-3" dir={speaker ? undefined : replyDir}>
      <div className="grid min-w-0 gap-1 empty:hidden">
        {todos?.length ? <TodoList todos={todos} live={streaming} /> : null}
        {steps?.length ? <StepLog steps={steps} /> : null}
        {streaming && !activityDocked && visibleBlocks.length === 0 && !steps?.some((step) => step.action !== "thought" && step.status === "running")
          ? <ThinkingStatus lang={lang} /> : null}
      </div>
      {speaker && answer ? (
        <div className="min-w-0">
          <span className="sr-only" translate="no">{speaker}</span>
          <div className="reply-body" dir={replyDir}>{answer}</div>
        </div>
      ) : answer}

      {content && waitingForBlocks ? (
        <div
          role="status"
          aria-label="Drafting next section"
          className="grid gap-2 rounded-xl fill border border-transparent bg-subtle/70 p-3.5"
        >
          <div className="inline-flex items-center gap-2 text-xs font-medium text-muted-foreground">
            <span className="inline-flex items-center gap-1" aria-hidden="true">
              <span className="animate-dot-1 size-1.5 rounded-full bg-primary" />
              <span className="animate-dot-2 size-1.5 rounded-full bg-primary" />
              <span className="animate-dot-3 size-1.5 rounded-full bg-primary" />
            </span>
            <span>{visibleBlocks.length > 0 ? "Drafting next block…" : "Drafting response…"}</span>
          </div>
          <Skeleton className="h-3.5 w-11/12" />
          <Skeleton className="h-3.5 w-4/5" />
        </div>
      ) : null}

      {!streaming && !waitingForBlocks && citedSources.length >= 2 ? (
        <div className="flex flex-wrap items-center gap-2 border-t border-border pt-2.5">
          <span className="text-xs font-semibold text-muted-foreground">Sources</span>
          <div className="flex flex-wrap gap-1.5">
            {citedSources.map((src) => (
              <a
                key={src.href}
                href={src.href}
                target="_blank"
                rel="noopener noreferrer"
                title={src.href}
                className="hit-expand-sm inline-flex min-h-7 items-center gap-1.5 rounded-full fill border border-transparent bg-subtle px-2.5 py-0.5 text-xs font-medium text-foreground no-underline transition-colors hover:bg-hover"
              >
                <span>{src.host}</span>
                <ExternalLink className="size-3 shrink-0 text-accent-text rtl:-scale-x-100" aria-hidden="true" />
              </a>
            ))}
          </div>
        </div>
      ) : null}

      {/* Before any text, the working line shows instead: a cursor after nothing reads as noise. */}
      {streaming && responseMode === "streamed" && visibleBlocks.length > 0 && (!lastBlockIsPara || reduceMotion) ? (
        <span
          aria-hidden="true"
          className="animate-stream-cursor inline-block h-4 w-1.5 rounded-xs bg-primary"
        />
      ) : null}
    </div>
    </ReplyDirContext.Provider>
  );
});
