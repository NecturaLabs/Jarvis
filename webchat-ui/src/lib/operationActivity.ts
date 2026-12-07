import type { StepItem, StepStatus, StreamEvent } from "@/types";

const MAX_ROWS = 96;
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

export function applyOperationEvent(steps: StepItem[], event: StreamEvent): StepItem[] {
  if (event.kind === "thought") {
    if (!event.text || steps.length >= MAX_ROWS || steps.some((row) => row.step_id === event.step_id)) return steps;
    return [...steps, {
      step_id: event.step_id, action: "thought", label: "Thinking", status: "done",
      text: event.text, seconds: seconds(event.seconds),
    }];
  }
  if (event.kind === "tool" && event.label) {
    if (steps.length >= MAX_ROWS || (event.step_id !== undefined &&
      steps.some((step) => step.step_id === event.step_id))) return steps;
    return [...steps, {
      step_id: event.step_id,
      action: event.action,
      label: event.label,
      // Old servers sent arbitrary first arguments; don't display those as operation metadata.
      detail: event.step_id !== undefined ? event.detail : undefined,
      name: event.name,
      call: event.call,
      input: event.input,
      status: event.outcome === "blocked" ? "blocked" : "running",
    }];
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
