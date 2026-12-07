import type { StepItem, StepStatus, StreamEvent } from "@/types";

const MAX_ROWS = 64;
const DONE_STATES = new Set<StepStatus>(["done", "failed", "blocked", "stopped", "unconfirmed"]);

const ACTIONS: Record<string, { single: string; plural: (count: number) => string }> = {
  search: { single: "Searched online", plural: (n) => `${n} online searches` },
  open_page: { single: "Opened 1 page", plural: (n) => `${n} page opens` },
  page: { single: "Read 1 page", plural: (n) => `${n} page reads` },
  read: { single: "Read 1 file", plural: (n) => `${n} file reads` },
  write: { single: "Wrote 1 file", plural: (n) => `${n} file writes` },
  file_search: { single: "Searched files", plural: (n) => `${n} file searches` },
  folder: { single: "Listed 1 folder", plural: (n) => `${n} folder listings` },
  command: { single: "Ran 1 command", plural: (n) => `Ran ${n} commands` },
  weather: { single: "Checked the weather", plural: (n) => `${n} weather checks` },
  time: { single: "Checked the time", plural: (n) => `${n} time checks` },
  other: { single: "1 action completed", plural: (n) => `${n} actions completed` },
};

export const STEP_RESULT: Record<StepStatus, string> = {
  running: "In progress",
  done: "Complete",
  failed: "Didn’t finish",
  blocked: "Not run",
  stopped: "Stopped",
  unconfirmed: "Not confirmed",
};

export function applyOperationEvent(steps: StepItem[], event: StreamEvent): StepItem[] {
  if (event.kind === "tool" && event.label) {
    if (steps.length >= MAX_ROWS || (event.step_id !== undefined &&
      steps.some((step) => step.step_id === event.step_id))) return steps;
    return [...steps, {
      step_id: event.step_id,
      action: event.action,
      label: event.label,
      // Old servers sent arbitrary first arguments; don't display those as operation metadata.
      detail: event.step_id !== undefined ? event.detail : undefined,
      status: event.outcome === "blocked" ? "blocked" : "running",
    }];
  }
  if (event.kind !== "tool_done") return steps;
  const index = steps.findLastIndex((row) => row.status === "running" &&
    (event.step_id === undefined ? row.step_id === undefined : row.step_id === event.step_id));
  if (index < 0) return steps;
  const status = event.outcome && DONE_STATES.has(event.outcome) ? event.outcome :
    event.ok === true ? "done" : event.ok === false ? "failed" : "unconfirmed";
  return steps.map((row, i) => i === index ? { ...row, status } : row);
}

export function settleOperations(steps: StepItem[], stopped = false): StepItem[] {
  return steps.map((row) => row.status === "running" ?
    { ...row, status: stopped ? "stopped" : "unconfirmed" } : row);
}

export function summarizeOperations(steps: StepItem[]): { parts: string[]; issues: number } {
  const counts = new Map<string, number>();
  let issues = 0;
  for (const row of steps) {
    if (row.status === "done") {
      const key = row.action && Object.hasOwn(ACTIONS, row.action) ? row.action : "other";
      counts.set(key, (counts.get(key) ?? 0) + 1);
    } else if (row.status !== "running") {
      issues += 1;
    }
  }
  const parts: string[] = [];
  let additional = 0;
  for (const [action, count] of counts) {
    const words = ACTIONS[action]!;
    if (parts.length < 2) parts.push(count === 1 ? words.single : words.plural(count));
    else additional += count;
  }
  if (additional) parts.push(`+${additional} more`);
  return { parts, issues };
}

// Only combine consecutive successful operations with the same exact label. Failures stay distinct.
export function groupOperations(steps: StepItem[]): StepItem[][] {
  const groups: StepItem[][] = [];
  for (const row of steps) {
    const last = groups.at(-1);
    const previous = last?.[0];
    if (last && row.status === "done" && previous?.status === "done" &&
      previous.action === row.action && previous.label === row.label) last.push(row);
    else groups.push([row]);
  }
  return groups;
}
