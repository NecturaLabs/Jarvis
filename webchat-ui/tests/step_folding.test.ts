import { describe, expect, test } from "bun:test";
import { applyOperationEvent, compactionNote, resumedNote } from "../src/lib/operationActivity";
import { foldCalls, groupLabel, GROUP_STEPS, RECENT_STEPS } from "../src/lib/stepFolding";
import type { StepItem } from "../src/types";

const call = (n: number, status: StepItem["status"] = "done"): StepItem => ({
  step_id: n, action: "read", label: `Reading file ${n}`, name: "Read", call: `f${n}.txt`, status,
});
const calls = (count: number) => Array.from({ length: count }, (_, i) => call(i + 1));

describe("folding a long step log", () => {
  test("a short log is not folded", () => {
    const folded = foldCalls(calls(RECENT_STEPS + GROUP_STEPS - 1));
    expect(folded.groups).toHaveLength(0);
    expect(folded.recent).toHaveLength(RECENT_STEPS + GROUP_STEPS - 1);
  });

  test("older steps fold into groups of a set size, the newest stay in view", () => {
    const folded = foldCalls(calls(RECENT_STEPS + GROUP_STEPS));
    expect(folded.groups).toHaveLength(1);
    expect(folded.groups[0]!.steps).toHaveLength(GROUP_STEPS);
    expect(folded.groups[0]!.steps[0]!.step_id).toBe(1);
    expect(folded.recent).toHaveLength(RECENT_STEPS);
    expect(folded.recent.at(-1)!.step_id).toBe(RECENT_STEPS + GROUP_STEPS);
  });

  test("a group's place never moves as steps are added, so its open state holds", () => {
    const before = foldCalls(calls(200));
    const after = foldCalls(calls(260));
    for (const group of before.groups) {
      const same = after.groups.find((other) => other.key === group.key);
      expect(same?.steps.map((s) => s.step_id)).toEqual(group.steps.map((s) => s.step_id));
    }
    expect(after.groups.length).toBeGreaterThan(before.groups.length);
  });

  test("hundreds of steps leave only a bounded number in view", () => {
    const folded = foldCalls(calls(900));
    const inView = folded.recent.length;
    expect(inView).toBeLessThan(RECENT_STEPS + GROUP_STEPS);
    expect(folded.groups.reduce((n, g) => n + g.steps.length, 0) + inView).toBe(900);
  });

  test("a step still running stays in view", () => {
    const rows = [...calls(150), call(151, "running")];
    expect(foldCalls(rows).recent.at(-1)!.status).toBe("running");
  });
});

describe("a group's label", () => {
  test("counts its steps and says how many failed", () => {
    const rows = calls(GROUP_STEPS).map((row, i) => (i < 2 ? { ...row, status: "failed" as const } : row));
    const [group] = foldCalls([...rows, ...calls(RECENT_STEPS)]).groups;
    expect(groupLabel(group!, 1)).toEqual({ title: `${GROUP_STEPS} earlier steps`, detail: "2 failed" });
  });

  test("names the range when there are several groups", () => {
    const { groups } = foldCalls(calls(RECENT_STEPS + 2 * GROUP_STEPS));
    expect(groupLabel(groups[1]!, 2)).toEqual({
      title: `${GROUP_STEPS} earlier steps`,
      detail: `steps ${GROUP_STEPS + 1}–${2 * GROUP_STEPS}`,
    });
  });

  test("notes are not counted as steps", () => {
    const rows = [compactionNote(1000, 500), ...calls(GROUP_STEPS - 1)];
    const [group] = foldCalls([...rows, ...calls(RECENT_STEPS)]).groups;
    expect(groupLabel(group!, 1).title).toBe(`${GROUP_STEPS - 1} earlier steps`);
  });
});

describe("the log's own lines", () => {
  test("a compaction says from what to what", () => {
    expect(compactionNote(118_000, 22_000)).toMatchObject({
      action: "note", label: "Compacted 118,000 to 22,000 tokens", status: "done",
    });
    expect(compactionNote(9_400, 950).label).toBe("Compacted 9,400 to 950 tokens");
  });

  test("a resume after a restart is a line too", () => {
    expect(resumedNote()).toMatchObject({ action: "note", label: "Resumed after a restart", status: "done" });
  });
});

describe("a run of hundreds of steps is not cut", () => {
  test("every step event is kept well past the old 96 rows", () => {
    let steps: StepItem[] = [];
    for (let i = 1; i <= 400; i++) {
      steps = applyOperationEvent(steps, { type: "step", kind: "tool", step_id: i, label: `Reading ${i}`, outcome: "done" });
      steps = applyOperationEvent(steps, { type: "step", kind: "tool_done", step_id: i, ok: true });
    }
    expect(steps).toHaveLength(400);
    expect(steps.at(-1)!.step_id).toBe(400);
    expect(steps.at(-1)!.status).toBe("done");
  });

  test("past a large bound the oldest rows go, never the newest", () => {
    let steps: StepItem[] = [];
    for (let i = 1; i <= 2105; i++) {
      steps = applyOperationEvent(steps, { type: "step", kind: "tool", step_id: i, label: `Reading ${i}` });
    }
    expect(steps).toHaveLength(2000);
    expect(steps[0]!.step_id).toBe(106);
    expect(steps.at(-1)!.step_id).toBe(2105);
  });
});

test("remember tool calls count as steps alongside synthetic notes", () => {
  const rows = calls(RECENT_STEPS + GROUP_STEPS);
  rows[0] = { ...call(1), action: "note", name: "Remember" };
  rows.unshift({ ...resumedNote(), step_id: -1 });
  expect(foldCalls(rows).groups).toHaveLength(1);
  expect(groupLabel(foldCalls(rows).groups[0]!, 1).title).toBe("39 earlier steps");
});
