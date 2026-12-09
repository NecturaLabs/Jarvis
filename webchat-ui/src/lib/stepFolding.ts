import { NOTE_ACTION } from "@/lib/operationActivity";
import type { StepItem } from "@/types";

/** How many of the newest steps stay in view, each on its own line. */
export const RECENT_STEPS = 30;
/** How many older steps fold into one group. */
export const GROUP_STEPS = 40;

export interface StepGroup {
  /** The index of its first row in the log: fixed as the log grows, so an open group stays open. */
  key: number;
  steps: StepItem[];
}

const isStep = (row: StepItem) => row.action !== NOTE_ACTION;

/**
 * Split a log's calls into folded groups of older steps and the newest ones in view. A group is
 * always a whole `size` of steps from the start, so adding steps never moves one.
 */
export function foldCalls(
  calls: StepItem[],
  recent = RECENT_STEPS,
  size = GROUP_STEPS,
): { groups: StepGroup[]; recent: StepItem[] } {
  const count = Math.max(0, Math.floor((calls.length - recent) / size));
  const groups: StepGroup[] = [];
  for (let i = 0; i < count; i++) groups.push({ key: i * size, steps: calls.slice(i * size, (i + 1) * size) });
  return { groups, recent: calls.slice(count * size) };
}

/** A group's title and a line of detail: how many steps, which ones, how many failed. */
export function groupLabel(group: StepGroup, groups: number, calls?: StepItem[]): { title: string; detail: string } {
  const steps = group.steps.filter(isStep);
  const before = calls ? calls.slice(0, group.key).filter(isStep).length : group.key;
  const failed = steps.filter((row) => row.status === "failed").length;
  const detail = [
    groups > 1 ? `steps ${before + 1}–${before + steps.length}` : "",
    failed ? `${failed} failed` : "",
  ].filter(Boolean).join(" · ");
  return { title: `${steps.length} earlier ${steps.length === 1 ? "step" : "steps"}`, detail };
}
