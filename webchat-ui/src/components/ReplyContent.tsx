import * as React from "react";
import {
  AlertCircle,
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  Check,
  ChevronDown,
  ChevronUp,
  Copy,
  ExternalLink,
  Info,
  Lightbulb,
  Search,
  Table2,
  WrapText,
} from "lucide-react";
import { Checkbox } from "@/components/ui/checkbox";
import { Skeleton } from "@/components/ui/skeleton";
import { highlightLines, prettyLang } from "@/markdown/highlight";
import {
  parseInlines,
  parseReply,
  type BlockNode,
  type CalloutTone,
  type InlineNode,
  type ListNode,
} from "@/markdown/parse";
import { cn, detectTextDir } from "@/lib/utils";
import type { ResponseMode } from "@/types";

/* --- Clean Unicode math formatting (no external runtime or innerHTML) ---------------- */

const MATH_SYMBOLS: [RegExp, string][] = [
  [/\\Theta\b/g, "Θ"],
  [/\\Omega\b/g, "Ω"],
  [/\\Delta\b/g, "Δ"],
  [/\\Sigma\b/g, "Σ"],
  [/\\Pi\b/g, "Π"],
  [/\\Lambda\b/g, "Λ"],
  [/\\Phi\b/g, "Φ"],
  [/\\Psi\b/g, "Ψ"],
  [/\\alpha\b/g, "α"],
  [/\\beta\b/g, "β"],
  [/\\gamma\b/g, "γ"],
  [/\\delta\b/g, "δ"],
  [/\\epsilon\b/g, "ε"],
  [/\\theta\b/g, "θ"],
  [/\\lambda\b/g, "λ"],
  [/\\mu\b/g, "μ"],
  [/\\pi\b/g, "π"],
  [/\\sigma\b/g, "σ"],
  [/\\tau\b/g, "τ"],
  [/\\phi\b/g, "φ"],
  [/\\omega\b/g, "ω"],
  [/\\infty\b/g, "∞"],
  [/\\times\b/g, "×"],
  [/\\cdot\b/g, "·"],
  [/\\pm\b/g, "±"],
  [/\\leq?\b/g, "≤"],
  [/\\geq?\b/g, "≥"],
  [/\\neq?\b/g, "≠"],
  [/\\approx\b/g, "≈"],
  [/\\equiv\b/g, "≡"],
  [/\\rightarrow\b|\\to\b/g, "→"],
  [/\\leftarrow\b/g, "←"],
  [/\\Rightarrow\b/g, "⇒"],
  [/\\sum\b/g, "∑"],
  [/\\prod\b/g, "∏"],
  [/\\int\b/g, "∫"],
  [/\\partial\b/g, "∂"],
  [/\\in\b/g, "∈"],
  [/\\notin\b/g, "∉"],
  [/\\subset\b/g, "⊂"],
  [/\\cup\b/g, "∪"],
  [/\\cap\b/g, "∩"],
  [/\\forall\b/g, "∀"],
  [/\\exists\b/g, "∃"],
  [/\\sqrt\{([^}]+)\}/g, "√($1)"],
  [/\\frac\{([^}]+)\}\{([^}]+)\}/g, "($1) / ($2)"],
  [/\\(log|ln|sin|cos|tan|min|max|lim|exp)\b/g, "$1"],
];

function formatMathDisplay(raw: string): string {
  let out = raw;
  for (const [pattern, replacement] of MATH_SYMBOLS) {
    out = out.replace(pattern, replacement);
  }
  return out;
}

/* --- Inline renderer (supports subtle word-reveal animation while streaming) --------- */

function AnimatedText({ text, animate }: { text: string; animate: boolean }) {
  if (!animate) return <>{text}</>;
  const parts = text.split(/(\s+)/);
  // Only animate the last few trailing words so earlier text never re-animates,
  // keying by stable token index so long words growing across frames never flicker.
  const cutoff = Math.max(0, parts.length - 8);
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

function InlineNodes({
  nodes,
  animateTail = false,
}: {
  nodes: InlineNode[];
  animateTail?: boolean;
}) {
  return (
    <>
      {nodes.map((node, idx) => {
        const isLast = animateTail && idx === nodes.length - 1;
        switch (node.type) {
          case "text":
            return (
              <React.Fragment key={idx}>
                <AnimatedText text={node.value} animate={isLast} />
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
                className="rounded-md border border-border bg-code-bg px-1.5 py-0.5 font-mono text-[0.84em] text-foreground [box-decoration-break:clone] [unicode-bidi:isolate]"
              >
                {node.value}
              </code>
            );
          case "math": {
            const formatted = formatMathDisplay(node.value);
            return (
              <span
                key={idx}
                dir="ltr"
                translate="no"
                className={cn(
                  "rounded-md border border-border bg-subtle px-1.5 py-0.5 font-mono text-[0.88em] text-foreground [box-decoration-break:clone] [unicode-bidi:isolate]",
                  formatted.length <= 24 && "whitespace-nowrap",
                )}
              >
                {formatted}
              </span>
            );
          }
          case "strong":
            return (
              <strong key={idx} className="font-semibold text-foreground">
                <InlineNodes nodes={node.children} animateTail={isLast} />
              </strong>
            );
          case "em":
            return (
              <em key={idx} className="italic">
                <InlineNodes nodes={node.children} animateTail={isLast} />
              </em>
            );
          case "del":
            return (
              <del key={idx} className="text-muted-foreground line-through">
                <InlineNodes nodes={node.children} animateTail={isLast} />
              </del>
            );
          case "link":
            return (
              <a
                key={idx}
                href={node.href}
                target="_blank"
                rel="noopener noreferrer"
                title={node.href}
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

/* --- Interactive Code Card React Component ------------------------------------------- */

export const CodeCard = React.memo(function CodeCard({
  lang,
  code,
  streaming = false,
}: {
  lang: string;
  code: string;
  streaming?: boolean;
}) {
  const [wrapped, setWrapped] = React.useState(false);
  const [copied, setCopied] = React.useState(false);
  const lines = React.useMemo(() => highlightLines(code, lang), [code, lang]);
  const isLong = !streaming && lines.length > 26;
  const [collapsed, setCollapsed] = React.useState(isLong);
  const showLineNumbers = lang.toLowerCase() !== "ascii" && lines.length >= 3;

  React.useEffect(() => {
    if (!streaming && lines.length > 26) setCollapsed(true);
  }, [streaming, lines.length]);

  const handleCopy = React.useCallback(async () => {
    if (!navigator.clipboard?.writeText) return;
    try {
      await navigator.clipboard.writeText(code);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      // Clipboard blocked
    }
  }, [code]);

  return (
    <div className="min-w-0 overflow-hidden rounded-xl border border-border bg-code-bg">
      <div className="flex items-center justify-between gap-2 border-b border-border bg-code-head px-3 py-1.5">
        <div className="flex min-w-0 items-center gap-2">
          <span translate="no" className="text-xs font-semibold text-foreground">
            {prettyLang(lang)}
          </span>
          {lines.length >= 5 ? (
            <span className="text-xs tabular-nums text-muted-foreground">
              {lines.length} lines
            </span>
          ) : null}
        </div>
        <div className="flex items-center gap-1">
          <button
            type="button"
            aria-pressed={wrapped}
            aria-label="Toggle line wrap"
            title="Toggle line wrap"
            onClick={() => setWrapped((w) => !w)}
            className={cn(
              "inline-flex min-h-10 min-w-10 items-center justify-center gap-1 rounded-md border px-2 text-xs font-medium transition-colors md:min-h-7 md:min-w-0",
              wrapped
                ? "border-accent-border bg-accent-tint text-accent-text"
                : "border-transparent text-muted-foreground hover:bg-hover hover:text-foreground",
            )}
          >
            <WrapText className="size-3.5" aria-hidden="true" />
            <span className="max-[24rem]:hidden">Wrap</span>
          </button>
          <button
            type="button"
            onClick={handleCopy}
            className="inline-flex min-h-10 items-center gap-1 rounded-md border border-transparent px-2 text-xs font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground md:min-h-7"
          >
            {copied ? (
              <Check className="size-3.5 text-ok" aria-hidden="true" />
            ) : (
              <Copy className="size-3.5" aria-hidden="true" />
            )}
            <span>{copied ? "Copied" : "Copy"}</span>
          </button>
        </div>
      </div>

      <pre
        dir="ltr"
        className={cn(
          "m-0 overflow-x-auto overscroll-x-contain px-4 py-3.5 font-mono text-[0.83rem] leading-[1.6] [tab-size:4]",
          wrapped ? "whitespace-pre-wrap break-words" : "whitespace-pre",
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
              <span>Show all {lines.length} lines</span>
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

/* --- Interactive Sortable & Filterable Data Table Component -------------------------- */

function cellSortValue(raw: string) {
  const clean = String(raw || "").replace(/[`*_~]/g, "").trim();
  const num = clean.replace(/^[~≈$€£+\s]+/, "").replace(/[,%\s]+/g, "");
  if (/^-?\d+(?:\.\d+)?$/.test(num)) return { isNum: true, num: Number(num), str: clean.toLowerCase() };
  return { isNum: false, num: 0, str: clean.toLowerCase() };
}

function looksNumericCell(raw: string): boolean {
  const clean = String(raw || "").replace(/[`*_~]/g, "").trim();
  return /^[~≈$€£+-]?\d[\d.,\s–-]*([%a-zA-Z/]+)?$/.test(clean);
}

function tableToCsv(headers: string[], rows: string[][]): string {
  const esc = (v: string) => {
    const clean = String(v || "").replace(/[`*_~]/g, "").trim();
    return /[",\n]/.test(clean) ? `"${clean.replace(/"/g, '""')}"` : clean;
  };
  return [headers.map(esc).join(","), ...rows.map((r) => r.map(esc).join(","))].join("\n");
}

const DataTableCard = React.memo(function DataTableCard({
  headers,
  aligns,
  rows,
}: {
  headers: string[];
  aligns: ("left" | "center" | "right")[];
  rows: string[][];
}) {
  const [sortCol, setSortCol] = React.useState<number>(-1);
  const [sortDir, setSortDir] = React.useState<"ascending" | "descending" | "none">("none");
  const [filter, setFilter] = React.useState("");
  const [copied, setCopied] = React.useState(false);

  const visibleRows = React.useMemo(() => {
    const q = filter.trim().toLowerCase();
    const indexed = rows.map((cells, origIdx) => ({ cells, origIdx }));
    let list = q
      ? indexed.filter((r) => r.cells.some((cell) => cell.toLowerCase().includes(q)))
      : indexed;
    if (sortCol >= 0 && sortDir !== "none") {
      list = list.slice().sort((a, b) => {
        const av = cellSortValue(a.cells[sortCol] ?? "");
        const bv = cellSortValue(b.cells[sortCol] ?? "");
        const cmp =
          av.isNum && bv.isNum
            ? av.num - bv.num
            : av.str.localeCompare(bv.str, undefined, { numeric: true });
        return sortDir === "ascending" ? cmp : -cmp;
      });
    }
    return list;
  }, [rows, filter, sortCol, sortDir]);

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

  const handleCopyCsv = async () => {
    if (!navigator.clipboard?.writeText) return;
    try {
      await navigator.clipboard.writeText(
        tableToCsv(
          headers,
          visibleRows.map((r) => r.cells),
        ),
      );
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      // Clipboard blocked
    }
  };

  return (
    <div className="min-w-0 overflow-hidden rounded-xl border border-border bg-surface">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-code-head px-3 py-1.5">
        <span className="inline-flex items-center gap-1.5 text-xs font-semibold tabular-nums text-muted-foreground">
          <Table2 className="size-3.5 text-accent-text" aria-hidden="true" />
          <span>
            {visibleRows.length} {visibleRows.length === 1 ? "row" : "rows"} · {headers.length} columns
          </span>
        </span>
        <div className="flex items-center gap-2">
          {rows.length >= 6 ? (
            <label
              dir={detectTextDir(filter)}
              className="composer-field flex items-center gap-1.5 rounded-lg border ps-2 pe-2"
            >
              <Search className="pointer-events-none size-3 shrink-0 text-muted-foreground" aria-hidden="true" />
              <input
                type="search"
                dir="auto"
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
                placeholder="Filter rows…"
                aria-label="Filter table rows"
                className="search-input min-h-8 w-28 border-0 bg-transparent text-xs text-foreground placeholder:text-muted-foreground focus:outline-none focus-visible:outline-none"
              />
            </label>
          ) : null}
          <button
            type="button"
            onClick={handleCopyCsv}
            className="inline-flex min-h-10 items-center gap-1 rounded-md px-2 text-xs font-medium text-muted-foreground transition-colors hover:bg-hover hover:text-foreground md:min-h-7"
          >
            {copied ? (
              <Check className="size-3.5 text-ok" aria-hidden="true" />
            ) : (
              <Copy className="size-3.5" aria-hidden="true" />
            )}
            <span>{copied ? "Copied" : "Copy CSV"}</span>
          </button>
        </div>
      </div>

      <div
        className="max-w-full overflow-x-auto overscroll-x-contain"
        tabIndex={0}
        role="region"
        aria-label="Data table"
      >
        <table className="w-full border-collapse text-left text-[0.865rem] leading-snug">
          <thead>
            <tr className="border-b border-border bg-subtle">
              {headers.map((hText, colIdx) => {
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
                      align === "center" && "text-center",
                      align === "right" && "text-right",
                    )}
                  >
                    {rows.length >= 2 ? (
                      <button
                        type="button"
                        onClick={() => handleSort(colIdx)}
                        className={cn(
                          "inline-flex min-h-11 w-full items-center gap-1 px-3.5 py-2.5 text-inherit transition-colors hover:bg-hover/60 hover:text-accent-text md:min-h-9",
                          align === "center" && "justify-center",
                          align === "right" && "justify-end",
                        )}
                      >
                        <InlineNodes nodes={parseInlines(hText)} />
                        {isSorted ? (
                          sortDir === "ascending" ? (
                            <ArrowUp className="size-3 text-accent-text" aria-hidden="true" />
                          ) : (
                            <ArrowDown className="size-3 text-accent-text" aria-hidden="true" />
                          )
                        ) : (
                          <ArrowUpDown className="size-3 text-muted-foreground opacity-75" aria-hidden="true" />
                        )}
                      </button>
                    ) : (
                      <InlineNodes nodes={parseInlines(hText)} />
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
                  No rows match “{filter.trim()}”.
                </td>
              </tr>
            ) : (
              visibleRows.map((row) => (
                <tr
                  key={row.origIdx}
                  className="border-b border-border last:border-b-0 transition-colors hover:bg-subtle/80"
                >
                  {headers.map((_, cIdx) => {
                    const val = row.cells[cIdx] ?? "";
                    const align = aligns[cIdx] || "left";
                    const num = looksNumericCell(val);
                    return (
                      <td
                        key={cIdx}
                        className={cn(
                          "px-3.5 py-2.5 align-top text-foreground",
                          align === "center" && "text-center",
                          align === "right" && "text-right",
                          num && "whitespace-nowrap tabular-nums",
                        )}
                      >
                        <InlineNodes nodes={parseInlines(val)} />
                      </td>
                    );
                  })}
                </tr>
              ))
            )}
          </tbody>
        </table>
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
}: {
  tone: CalloutTone;
  title: string;
  blocks: BlockNode[];
  streaming?: boolean;
  animateBlock?: boolean;
}) {
  const { wrap, head, Icon } = CALLOUT_STYLES[tone];
  return (
    <aside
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
      <div className="grid gap-2 text-[0.9375rem] text-foreground">
        <BlockList blocks={blocks} streaming={streaming} />
      </div>
    </aside>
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
        "overflow-hidden rounded-xl border border-border bg-subtle",
        animateBlock && "animate-block-reveal",
      )}
    >
      <div className="flex items-center justify-between gap-3 border-b border-border bg-code-head px-3.5 py-2">
        <span className="text-xs font-semibold tabular-nums text-muted-foreground">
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
                className="grid min-h-11 cursor-pointer grid-cols-[auto_minmax(0,1fr)] items-start gap-x-2.5 px-2 py-2 md:min-h-9 md:py-1.5"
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
              {item.children.length > 0 ? (
                <div className="pb-1.5 pe-2 ps-9">
                  {item.children.map((sub, si) => (
                    <ListBlock key={si} list={sub} nested />
                  ))}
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
}: {
  list: ListNode;
  nested?: boolean;
  animateTail?: boolean;
  animateBlock?: boolean;
}) {
  const isChecklist =
    !nested &&
    !list.ordered &&
    list.items.length >= 2 &&
    list.items.every((it) => it.task !== null);

  if (isChecklist) {
    return <InteractiveChecklistCard list={list} animateBlock={animateBlock} />;
  }

  const Tag = list.ordered ? "ol" : "ul";
  return (
    <Tag
      dir="auto"
      start={list.ordered && list.start !== 1 ? list.start : undefined}
      className={cn(
        "m-0 grid gap-1.5 ps-5.5 text-start",
        list.ordered ? "list-decimal" : "list-disc",
        nested && "mt-1.5",
        animateBlock && "animate-block-reveal",
      )}
    >
      {list.items.map((item, idx) => {
        const isLastItem = animateTail && idx === list.items.length - 1;
        return (
          <li key={idx} dir="auto" className="min-w-0 text-start">
            <InlineNodes nodes={item.inlines} animateTail={isLastItem && item.children.length === 0} />
            {item.children.map((sub, si) => (
              <ListBlock
                key={si}
                list={sub}
                nested
                animateTail={isLastItem && si === item.children.length - 1}
              />
            ))}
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
}: {
  blocks: BlockNode[];
  streaming?: boolean;
  animateWords?: boolean;
  animateBlocks?: boolean;
}) {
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
              block.level === 1 && "font-display text-[1.45rem] font-semibold tracking-[-0.025em]",
              block.level === 2 && "border-b border-border pb-1.5 font-display text-[1.18rem] font-semibold tracking-[-0.02em]",
              block.level === 3 && "text-[1.02rem] font-semibold tracking-[-0.014em]",
              block.level === 4 && "text-[0.94rem] font-semibold text-foreground",
              block.level === 5 && "text-[0.875rem] font-semibold text-muted-foreground",
              block.level >= 6 && "text-xs font-semibold text-muted-foreground",
              enterCls,
            );
            const Tag = `h${Math.min(6, block.level + 1)}` as "h2" | "h3" | "h4" | "h5" | "h6";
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
              </p>
            );
          case "code":
            return (
              <div key={idx} className={enterCls}>
                <CodeCard lang={block.lang} code={block.value} streaming={streaming} />
              </div>
            );
          case "table":
            return (
              <div key={idx} className={enterCls}>
                <DataTableCard headers={block.headers} aligns={block.aligns} rows={block.rows} />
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
              />
            );
          case "blockquote":
            return (
              <blockquote
                key={idx}
                dir="auto"
                className={cn(
                  "m-0 grid gap-2 rounded-xl border border-border bg-subtle px-4 py-3 text-start text-muted-foreground",
                  enterCls,
                )}
              >
                <BlockList blocks={block.blocks} streaming={streaming} animateWords={tailWords} />
              </blockquote>
            );
          case "list":
            return (
              <ListBlock
                key={idx}
                list={block}
                animateTail={tailWords}
                animateBlock={animateBlocks}
              />
            );
          case "hr":
            return <hr key={idx} className={cn("my-1.5 border-0 border-t border-border", enterCls)} />;
          case "math":
            return (
              <div
                key={idx}
                translate="no"
                className={cn(
                  "overflow-x-auto overscroll-x-contain rounded-xl border border-border bg-subtle px-4 py-3 text-center font-mono text-sm text-foreground",
                  enterCls,
                )}
              >
                {formatMathDisplay(block.value)}
              </div>
            );
        }
      })}
    </>
  );
}

/* --- Public ReplyContent Component --------------------------------------------------- */

export const ReplyContent = React.memo(function ReplyContent({
  content,
  streaming = false,
  responseMode = "streamed",
  reduceMotion = false,
}: {
  content: string;
  streaming?: boolean;
  responseMode?: ResponseMode;
  reduceMotion?: boolean;
}) {
  const parsed = React.useMemo(() => parseReply(content), [content]);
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
    // Reveal completed blocks even when several arrive together, including with done.
    const timer = window.setTimeout(() => {
      setRevealed(revealed + Math.max(1, Math.ceil((available - revealed) / 8)));
    }, revealed === 0 ? 0 : 95);
    return () => window.clearTimeout(timer);
  }, [available, paceBlocks, revealed]);

  if (!content) {
    return (
      <div className="grid gap-2.5 py-1" role="status" aria-label="Jarvis is thinking">
        <div className="inline-flex items-center gap-2.5 text-sm text-muted-foreground">
          <span className="inline-flex items-center gap-1" aria-hidden="true">
            <span className="animate-dot-1 size-1.5 rounded-full bg-primary" />
            <span className="animate-dot-2 size-1.5 rounded-full bg-primary" />
            <span className="animate-dot-3 size-1.5 rounded-full bg-primary" />
          </span>
          <span>Thinking…</span>
        </div>
        <div className="grid max-w-md gap-2">
          <Skeleton className="h-3.5 w-11/12" />
          <Skeleton className="h-3.5 w-3/4" />
        </div>
      </div>
    );
  }

  const visibleBlocks = parsed.blocks.slice(0, visibleCount);
  const waitingForBlocks = isBlockModeStreaming || (paceBlocks && visibleCount < available);

  return (
    <div className="reply-prose grid min-w-0 grid-cols-[minmax(0,1fr)] gap-3">
      {visibleBlocks.length > 0 ? (
        <BlockList
          blocks={visibleBlocks}
          streaming={streaming && !isBlockModeStreaming}
          animateWords={streaming && responseMode === "streamed" && !reduceMotion}
          animateBlocks={paceBlocks}
        />
      ) : null}

      {waitingForBlocks ? (
        <div
          role="status"
          aria-label="Drafting next section"
          className="grid gap-2 rounded-xl border border-border bg-subtle/70 p-3.5"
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

      {!streaming && !waitingForBlocks && parsed.sources.length >= 2 ? (
        <div className="flex flex-wrap items-center gap-2 border-t border-border pt-2.5">
          <span className="text-xs font-semibold text-muted-foreground">Sources</span>
          <div className="flex flex-wrap gap-1.5">
            {parsed.sources.map((src) => (
              <a
                key={src.href}
                href={src.href}
                target="_blank"
                rel="noopener noreferrer"
                title={src.href}
                className="inline-flex min-h-7 items-center gap-1.5 rounded-full border border-border bg-subtle px-2.5 py-0.5 text-xs font-medium text-foreground no-underline transition-colors hover:border-border-strong hover:bg-hover"
              >
                <span>{src.host}</span>
                <ExternalLink className="size-3 shrink-0 text-accent-text rtl:-scale-x-100" aria-hidden="true" />
              </a>
            ))}
          </div>
        </div>
      ) : null}

      {streaming && responseMode === "streamed" ? (
        <span
          aria-hidden="true"
          className="animate-stream-cursor inline-block h-4 w-1.5 rounded-xs bg-primary"
        />
      ) : null}
    </div>
  );
});
