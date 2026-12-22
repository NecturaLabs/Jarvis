import { numberFormat } from "@/lib/api";
import { shortTokens } from "@/lib/runWords";
import type { StepItem, StepStatus, StreamEvent } from "@/types";

/**
 * The most rows a log keeps. A run of hours takes hundreds of steps, which the page folds
 * (`stepFolding`); past this the oldest go, never the newest.
 */
export const MAX_ROWS = 2000;

/** The action of the log's own lines (a compaction, a resume), which are not steps. */
export const NOTE_ACTION = "note";
export const isActivityNote = (step: StepItem) =>
  step.action === NOTE_ACTION && (step.step_id === undefined || step.step_id < 0);
const DONE_STATES = new Set<StepStatus>(["done", "failed", "blocked", "stopped", "unconfirmed"]);

export const STEP_RESULT: Record<StepStatus, string> = {
  running: "Running…",
  done: "Done",
  failed: "Failed",
  blocked: "Not run",
  stopped: "Stopped",
  unconfirmed: "Not confirmed",
};

const PAST: Record<string, string> = {
  Searching: "Searched", Reading: "Read", Opening: "Opened", Listing: "Listed",
  Writing: "Wrote", Running: "Ran", Checking: "Checked", Using: "Used",
  Saving: "Saved", Updating: "Updated", Forgetting: "Forgot",
};

/** The tool's name shown for a step; older saved steps carry only their label. */
export function stepName(step: StepItem): string {
  if (step.name) return step.name;
  return step.label.replace(/^\S+/u, (word) => Object.hasOwn(PAST, word) ? PAST[word]! : word);
}

function seconds(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : undefined;
}

function update(steps: StepItem[], id: number | undefined, change: (row: StepItem) => StepItem | null): StepItem[] {
  const index = steps.findLastIndex((row) => row.step_id === id && row.action !== "thought");
  const next = index < 0 ? null : change(steps[index]!);
  return next ? steps.map((row, i) => i === index ? next : row) : steps;
}

/** Add a row, letting the oldest go when the log is full. */
function append(steps: StepItem[], row: StepItem): StepItem[] {
  return steps.length >= MAX_ROWS ? [...steps.slice(steps.length - MAX_ROWS + 1), row] : [...steps, row];
}

/** The log's line for a compaction: from what to what. */
export function compactionNote(before: number, after: number, event?: StreamEvent): StepItem {
  if (event?.failed) return { action: NOTE_ACTION, status: "failed", label: "Summary failed. Kept the previous context." };
  return {
    action: NOTE_ACTION, status: "done",
    label: `${event?.trimmed ? "Trimmed" : "Compacted"}${event?.conversation ? " conversation" : event?.estimated ? " work" : ""} ${shortTokens(before)} to ${shortTokens(after)} tokens`,
  };
}

/** The log's line for a run that was cut by a restart and went on by itself. */
export function resumedNote(): StepItem {
  return { action: NOTE_ACTION, status: "done", label: "Resumed after a restart" };
}

/** Add one of the log's own lines. */
export function addNote(steps: StepItem[], note: StepItem): StepItem[] {
  return append(steps, note);
}

export function applyOperationEvent(steps: StepItem[], event: StreamEvent): StepItem[] {
  if (event.kind === "thought") {
    if (!event.text || steps.some((row) => row.step_id === event.step_id)) return steps;
    return append(steps, {
      step_id: event.step_id, action: "thought", label: "Thinking", status: "done",
      text: event.text, seconds: seconds(event.seconds),
    });
  }
  if (event.kind === "tool" && event.label) {
    if (event.step_id !== undefined && steps.some((step) => step.step_id === event.step_id)) return steps;
    return append(steps, {
      step_id: event.step_id,
      action: event.action,
      label: event.label,
      // Old servers sent arbitrary first arguments; don't display those as operation metadata.
      detail: event.step_id !== undefined ? event.detail : undefined,
      name: event.name,
      call: event.call,
      input: event.input,
      // A call that was not run says why, where a run call shows its result.
      ...(event.outcome === "blocked" && event.summary ? { summary: event.summary } : {}),
      status: event.outcome === "blocked" ? "blocked" : "running",
    });
  }
  if (event.kind === "tool_detail") {
    return update(steps, event.step_id, (row) => row.output !== undefined || row.summary !== undefined ? null :
      { ...row, summary: event.summary, output: event.output });
  }
  if (event.kind !== "tool_done") return steps;
  const index = steps.findLastIndex((row) => row.status === "running" && row.action !== "thought" &&
    (event.step_id === undefined ? row.step_id === undefined : row.step_id === event.step_id));
  if (index < 0) return steps;
  const status = event.outcome && DONE_STATES.has(event.outcome) ? event.outcome :
    event.ok === true ? "done" : event.ok === false ? "failed" : "unconfirmed";
  return steps.map((row, i) => i === index ? { ...row, status, seconds: seconds(event.seconds) } : row);
}

export function settleOperations(steps: StepItem[], stopped = false): StepItem[] {
  return steps.map((row) => row.status === "running" ?
    { ...row, status: stopped ? "stopped" : "unconfirmed" } : row);
}

/** Keep only figures for the visible chat. A summary can contain private text. */
export function compactionFacts(event: Partial<StreamEvent>): string {
  const kind = event.failed ? "Summary failed" : event.trimmed ? "Trim" :
    event.compacted ? "Manual summary" : event.conversation ? "Conversation summary" : "Work summary";
  const facts = [kind];
  if (event.before != null && event.after != null)
    facts.push(`about ${numberFormat.format(event.before)} to ${numberFormat.format(event.after)} tokens`);
  if (event.summary_tokens != null) facts.push(`${event.compacted ? "" : "~"}${numberFormat.format(event.summary_tokens)} summary tokens`);
  if (event.elapsed_ms != null) facts.push(`${(event.elapsed_ms / 1000).toFixed(1)} s`);
  if (event.fixed_tokens != null) facts.push(`~${numberFormat.format(event.fixed_tokens)} retained input tokens`);
  return facts.join(", ");
}
