import { Check, ChevronRight, Copy } from "lucide-react";
import { memo, useEffect, useState } from "react";
import { NOTE_ACTION, STEP_RESULT, stepName } from "@/lib/operationActivity";
import { formatDuration, languageDir, replyLabels, type ReplyLanguage } from "@/lib/replyLanguage";
import { MODEL_BUSY_AFTER_MS, MODEL_BUSY_NOTE, elapsedWords, waitingLine } from "@/lib/runWords";
import { RECENT_STEPS, foldCalls, groupLabel, type StepGroup } from "@/lib/stepFolding";
import { cn } from "@/lib/utils";
import type { StepItem } from "@/types";

const PEEK_LINES = 2;

/** Jarvis's mark without its tile: the ring, its centre and the orbiting dot. */
export function JarvisMark({ className, live = false }: { className?: string; live?: boolean }) {
  return (
    <svg aria-hidden="true" viewBox="12 12 28 28" fill="none" className={cn("step-mark", live && "step-mark-live", className)}>
      <circle cx="26" cy="26" r="11.75" stroke="currentColor" strokeWidth="2.6" />
      <circle cx="26" cy="26" r="3.9" fill="currentColor" />
      <circle className="step-mark-orbit" cx="34.3" cy="17.7" r="3.4" fill="currentColor" />
    </svg>
  );
}

function lines(text: string): string[] {
  return text.replace(/\n+$/u, "").split("\n");
}

function secondsText(value: number | undefined): string {
  if (value === undefined) return "";
  return value < 60 ? `${value.toFixed(1)}s` : `${Math.floor(value / 60)}m ${Math.round(value % 60)}s`;
}

function CopyButton({ text, label }: { text: string; label: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      aria-label={`Copy ${label.toLowerCase()}`}
      onClick={() => {
        if (!navigator.clipboard?.writeText) return;
        void navigator.clipboard.writeText(text).then(() => {
          setCopied(true);
          window.setTimeout(() => setCopied(false), 1500);
        }, () => undefined);
      }}
    >
      {copied ? <Check className="size-3.5" aria-hidden="true" /> : <Copy className="size-3.5" aria-hidden="true" />}
      {copied ? "Copied" : "Copy"}
    </button>
  );
}

function Panel({ title, meta, text, numbered = false }: {
  title: string; meta?: string; text: string; numbered?: boolean;
}) {
  return (
    <section className="step-panel" aria-label={title}>
      <header>
        <strong>{title}</strong>
        {meta ? <span className="step-panel-meta">{meta}</span> : null}
        <CopyButton text={text} label={title} />
      </header>
      {/* A long result scrolls inside its own box, so the conversation never jumps. */}
      <pre tabIndex={0} dir="auto">
        {numbered ? lines(text).map((line, i) => (
          <span key={i} className="step-line"><span className="step-ln">{i + 1}</span><span>{line}</span></span>
        )) : text}
      </pre>
    </section>
  );
}

/** All of a reply's thinking as one row: each thought in turn, for the time they took together. */
function Thought({ thoughts, lang, lazy = false }: { thoughts: StepItem[]; lang: ReplyLanguage; lazy?: boolean }) {
  const labels = replyLabels(lang);
  // Hundreds of thoughts are only drawn once the row is opened.
  const [open, setOpen] = useState(false);
  const seconds = thoughts.reduce((sum, step) => sum + (step.seconds ?? 0), 0);
  const took = seconds >= 0.1
    ? labels.thoughtFor(formatDuration(seconds, lang, { tenths: true }))
    : labels.thought;
  return (
    <details className="step step-thought" dir={languageDir(lang)} onToggle={lazy ? (event) => setOpen(event.currentTarget.open) : undefined}>
      <summary>
        <JarvisMark className="step-glyph" />
        <span className="step-head"><span className="step-call" lang={lang}>{took}<ChevronRight className="step-chev" aria-hidden="true" /></span></span>
      </summary>
      {!lazy || open ? (
        <div className="step-body">
          {thoughts.map((step, i) => <p key={step.step_id ?? i} dir="auto">{step.text}</p>)}
        </div>
      ) : null}
    </details>
  );
}

const Call = memo(function Call({ step }: { step: StepItem }) {
  const output = step.output ?? "";
  const outLines = output ? lines(output) : [];
  const peek = step.action === "command" && outLines.length > 0;
  const more = peek ? outLines.length - PEEK_LINES : 0;
  const result = step.status === "running" || step.status === "done"
    ? step.summary ?? STEP_RESULT[step.status]
    : step.summary && step.status === "failed" ? step.summary
    // A call that was not run says why: "Not run: unknown argument 'path' …".
    : step.summary && step.status === "blocked" ? `${STEP_RESULT.blocked}: ${step.summary}` : STEP_RESULT[step.status];
  const hasBody = Boolean(step.input || output);
  const args = step.call || step.detail;
  const status = STEP_RESULT[step.status];
  const name = [stepName(step), args, status,
    step.seconds === undefined ? undefined : secondsText(step.seconds),
    result === status ? undefined : result.startsWith(`${status}:`) ? result.slice(status.length + 1).trim() : result,
  ].filter(Boolean).join(", ");
  const chevron = hasBody ? <ChevronRight className="step-chev" aria-hidden="true" /> : null;
  const head = (
    <>
      <span className="step-dot" aria-hidden="true" />
      <span className="step-head">
        {/* The chevron is kept on the line of what ends the call, never wrapped onto one of its own. */}
        <span className="step-call" dir="auto">
          {args ? (
            <>
              <b>{stepName(step)}</b>
              <span className="step-args">({args}<span className="step-tail">){chevron}</span></span>
            </>
          ) : <span className="step-tail"><b>{stepName(step)}</b>{chevron}</span>}
        </span>
        {(peek || (result !== status && !result.startsWith(`${status}:`))) ? (
          <span className="sr-only">{status}</span>
        ) : null}
        {step.seconds !== undefined ? <span className="step-time">{secondsText(step.seconds)}</span> : null}
      </span>
      <span className="step-result">
        {peek ? (
          <>
            <pre className="step-peek" dir="auto">{outLines.slice(0, PEEK_LINES).join("\n")}</pre>
            {more > 0 ? <span className="step-more">… +{more} {more === 1 ? "line" : "lines"}</span> : null}
            <span className="step-when-open">{outLines.length} {outLines.length === 1 ? "line" : "lines"}</span>
          </>
        ) : <span className="step-summary" dir="auto">{result}</span>}
      </span>
    </>
  );
  if (!hasBody) return <div className="step step-static" data-status={step.status}>{head}</div>;
  return (
    <details className="step" data-status={step.status}>
      <summary aria-label={name}>{head}</summary>
      <div className="step-body">
        {step.input ? <Panel title="Arguments" text={step.input} /> : null}
        {output ? (
          <Panel
            title={step.status === "failed" ? "Error" : "Result"}
            meta={`${outLines.length.toLocaleString()} ${outLines.length === 1 ? "line" : "lines"}`}
            text={output}
            numbered
          />
        ) : null}
      </div>
    </details>
  );
});

/** One of the log's own lines between steps: Jarvis compacted its notes, or picked the work back up. */
function Note({ step }: { step: StepItem }) {
  return <div className="step-note" role="note">{step.label}</div>;
}

function StepRow({ step }: { step: StepItem }) {
  return step.action === NOTE_ACTION ? <Note step={step} /> : <Call step={step} />;
}

/**
 * Older steps of a long run, folded into one line that opens to them. Closed, it holds no rows at
 * all, so a run of hundreds of steps costs only what is in view.
 */
const FoldedGroup = memo(function FoldedGroup({ group, groups }: { group: StepGroup; groups: number }) {
  const [open, setOpen] = useState(false);
  const { title, detail } = groupLabel(group, groups);
  return (
    <details className="step-group" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>
        <ChevronRight className="step-chev" aria-hidden="true" />
        <span className="step-group-title">{title}</span>
        {detail ? <span className="step-group-detail">{detail}</span> : null}
      </summary>
      {open ? (
        <ol className="step-log step-log-nested" aria-label={title}>
          {group.steps.map((step, i) => (
            <li key={step.step_id ?? `row-${group.key + i}`} data-status={step.status}><StepRow step={step} /></li>
          ))}
        </ol>
      ) : null}
    </details>
  );
});

/**
 * A reply's steps as a coding agent's log shows its work, each opening in full: its thinking first,
 * as one row that later thoughts add to, then each call in order. A long run folds its older steps
 * into groups that open on demand, so the newest stay in view.
 */
export function StepLog({ steps, lang = "en" }: { steps: StepItem[]; lang?: ReplyLanguage }) {
  const thoughts = steps.filter((step) => step.action === "thought");
  const calls = steps.filter((step) => step.action !== "thought");
  const { groups, recent } = foldCalls(calls);
  return (
    <ol className="step-log" aria-label="Steps">
      {thoughts.length ? (
        <li key="thinking" data-status="done">
          <Thought thoughts={thoughts} lang={lang} lazy={thoughts.length > RECENT_STEPS} />
        </li>
      ) : null}
      {groups.map((group) => (
        <li key={`group-${group.key}`} data-status="done"><FoldedGroup group={group} groups={groups.length} /></li>
      ))}
      {recent.map((step, i) => (
        <li key={step.step_id ?? `row-${groups.length * 1000 + i}`} data-status={step.status}><StepRow step={step} /></li>
      ))}
    </ol>
  );
}

/** The working line while Jarvis thinks, with how long it has been thinking. */
export function ThinkingStatus({ lang = "en" }: { lang?: ReplyLanguage }) {
  const [began] = useState(() => performance.now());
  const [now, setNow] = useState(began);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(performance.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);
  const seconds = Math.floor((now - began) / 1000);
  return (
    <div role="status" className="step-status" dir={languageDir(lang)}>
      <JarvisMark className="step-glyph" live />
      <span lang={lang}>{replyLabels(lang).thinking}</span>
      {/* The time ticks every second: kept out of the status, so it is not read out each time. */}
      <span className="step-status-time" lang={lang} aria-hidden="true">{formatDuration(seconds, lang)}</span>
    </div>
  );
}

/** Re-render every `ms`, with the time now. */
function useNow(ms: number): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), ms);
    return () => window.clearInterval(timer);
  }, [ms]);
  return now;
}

/** A run is long once it has worked this many seconds: its line then counts time in minutes. */
const LONG_RUN_S = 60;

export interface LiveRun {
  /** When the run began (ms). */
  startedAt: number;
  /** In line for its first model turn: 1 is next. */
  queuedPlace: number | null;
  /** When it began to wait for the model between its own calls (ms). */
  modelBusySince: number | null;
  /** What it is compacting while it does, else null. */
  compacting?: string | null;
}

/**
 * The line that says what the run is doing while it has no words yet. In line for a model turn it
 * says what it waits for. A short run says it is thinking, as before. A long one says it is
 * working and for how long, and notes when the model is busy for more than a moment. While a step
 * runs, a short run shows nothing here: the step is its own line.
 */
export function RunStatus({ live, stepRunning, lang = "en" }: { live: LiveRun; stepRunning: boolean; lang?: ReplyLanguage }) {
  const now = useNow(1000);
  const worked = Math.max(0, Math.floor((now - live.startedAt) / 1000));
  if (live.queuedPlace !== null) {
    return (
      <div role="status" className="step-status step-status-wait" lang="en" dir="ltr">
        <JarvisMark className="step-glyph" live />
        <span>{waitingLine(live.queuedPlace)}</span>
      </div>
    );
  }
  if (live.compacting) {
    return (
      <div role="status" className="step-status" lang="en" dir="ltr">
        <JarvisMark className="step-glyph" live />
        <span>{live.compacting}…</span>
        {worked >= LONG_RUN_S ? <span className="step-status-time" aria-hidden="true">{elapsedWords(worked)}</span> : null}
      </div>
    );
  }
  const busy = live.modelBusySince !== null && now - live.modelBusySince >= MODEL_BUSY_AFTER_MS;
  if (worked < LONG_RUN_S && !busy) return stepRunning ? null : <ThinkingStatus lang={lang} />;
  return (
    <div role="status" className="step-status" lang="en" dir="ltr">
      <JarvisMark className="step-glyph" live />
      <span>Working{busy ? ` ${MODEL_BUSY_NOTE}` : ""}</span>
      {/* The time ticks: kept out of the status, so it is not read out each time. */}
      <span className="step-status-time" aria-hidden="true">{elapsedWords(worked)}</span>
    </div>
  );
}
