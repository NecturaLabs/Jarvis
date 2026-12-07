import { Check, ChevronRight, Copy } from "lucide-react";
import { useEffect, useState } from "react";
import { STEP_RESULT, stepName } from "@/lib/operationActivity";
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

function Thought({ step }: { step: StepItem }) {
  const took = step.seconds !== undefined && step.seconds >= 0.1 ? `Thought for ${secondsText(step.seconds)}` : "Thought";
  return (
    <details className="step step-thought">
      <summary>
        <JarvisMark className="step-glyph" />
        <span className="step-head"><span className="step-call">{took}<ChevronRight className="step-chev" aria-hidden="true" /></span></span>
      </summary>
      <div className="step-body"><p dir="auto">{step.text}</p></div>
    </details>
  );
}

function Call({ step }: { step: StepItem }) {
  const output = step.output ?? "";
  const outLines = output ? lines(output) : [];
  const peek = step.action === "command" && outLines.length > 0;
  const more = peek ? outLines.length - PEEK_LINES : 0;
  const result = step.status === "running" || step.status === "done"
    ? step.summary ?? STEP_RESULT[step.status]
    : step.summary && step.status === "failed" ? step.summary : STEP_RESULT[step.status];
  const hasBody = Boolean(step.input || output);
  const head = (
    <>
      <span className="step-dot" aria-hidden="true" />
      <span className="step-head">
        <span className="step-call" dir="auto">
          <b>{stepName(step)}</b>
          {step.call || step.detail ? <span className="step-args">({step.call ?? step.detail})</span> : null}
          {hasBody ? <ChevronRight className="step-chev" aria-hidden="true" /> : null}
        </span>
        <span className="sr-only">{STEP_RESULT[step.status]}</span>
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
      <summary>{head}</summary>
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
}

/** Each step of a reply in order, as a coding agent's log shows its work; each one opens in full. */
export function StepLog({ steps }: { steps: StepItem[] }) {
  return (
    <ol className="step-log" aria-label="Steps">
      {steps.map((step, i) => (
        <li key={step.step_id ?? `row-${i}`} data-status={step.status}>
          {step.action === "thought" ? <Thought step={step} /> : <Call step={step} />}
        </li>
      ))}
    </ol>
  );
}

/** The working line while Jarvis thinks, with how long it has been thinking. */
export function ThinkingStatus() {
  const [began] = useState(() => performance.now());
  const [now, setNow] = useState(began);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(performance.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);
  const seconds = Math.floor((now - began) / 1000);
  return (
    <div role="status" className="step-status">
      <JarvisMark className="step-glyph" live />
      <span>Thinking…</span>
      {/* The time ticks every second: kept out of the status, so it is not read out each time. */}
      <span className="step-status-time" aria-hidden="true">
        {seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`}
      </span>
    </div>
  );
}
