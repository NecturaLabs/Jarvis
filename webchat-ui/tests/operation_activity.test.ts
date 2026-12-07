import { describe, expect, test } from "bun:test";
import { applyOperationEvent, settleOperations, stepName } from "../src/lib/operationActivity";
import type { StepItem } from "../src/types";

describe("operation activity", () => {
  test("matches confirmations by ID even when results arrive out of order", () => {
    let rows = applyOperationEvent([], { type: "step", kind: "tool", step_id: 1, label: "Read", action: "read" });
    rows = applyOperationEvent(rows, { type: "step", kind: "tool", step_id: 2, label: "Read", action: "read" });
    rows = applyOperationEvent(rows, { type: "step", kind: "tool_done", step_id: 1, outcome: "done", seconds: 1.5 });
    expect(rows.map((row) => row.status)).toEqual(["done", "running"]);
    expect(rows[0]?.seconds).toBe(1.5);
    expect(settleOperations(rows).map((row) => row.status)).toEqual(["done", "unconfirmed"]);
    expect(settleOperations(rows, true).map((row) => row.status)).toEqual(["done", "stopped"]);
    expect(applyOperationEvent(rows, { type: "step", kind: "tool_done", step_id: 3, outcome: "done" })).toBe(rows);
  });

  test("a result fills its own step whether it comes before or after the outcome, once", () => {
    let rows = applyOperationEvent([], {
      type: "step", kind: "tool", step_id: 1, label: "Running a workspace command", action: "command",
      name: "Bash", call: "ls", input: "command: ls",
    });
    rows = applyOperationEvent(rows, { type: "step", kind: "tool_detail", step_id: 1, summary: "a.txt", output: "a.txt\nb.txt" });
    rows = applyOperationEvent(rows, { type: "step", kind: "tool_done", step_id: 1, outcome: "done" });
    expect(rows[0]).toMatchObject({ name: "Bash", call: "ls", summary: "a.txt", output: "a.txt\nb.txt", status: "done" });
    const again = applyOperationEvent(rows, { type: "step", kind: "tool_detail", step_id: 1, output: "other" });
    expect(again).toBe(rows);
    expect(applyOperationEvent(rows, { type: "step", kind: "tool_detail", step_id: 9, output: "x" })).toBe(rows);
  });

  test("thinking joins the steps in order and is never taken for a call", () => {
    let rows = applyOperationEvent([], { type: "step", kind: "thought", step_id: 1, text: "Search first.", seconds: 2 });
    rows = applyOperationEvent(rows, { type: "step", kind: "tool", step_id: 2, label: "Searching the web", action: "search" });
    expect(rows.map((row) => row.action)).toEqual(["thought", "search"]);
    expect(applyOperationEvent(rows, { type: "step", kind: "thought", step_id: 1, text: "again" })).toBe(rows);
    expect(applyOperationEvent(rows, { type: "step", kind: "thought", step_id: 3 })).toBe(rows);
    expect(applyOperationEvent(rows, { type: "step", kind: "tool_done", step_id: 1, outcome: "failed" })).toBe(rows);
  });

  test("older saved steps are named from their label", () => {
    const old: StepItem = { label: "Reading a web page", action: "page", status: "done" };
    expect(stepName(old)).toBe("Read a web page");
    expect(stepName({ ...old, name: "Fetch" })).toBe("Fetch");
  });

  test("memory steps and instruction changes saved before names were kept read in the past tense", () => {
    expect(stepName({ label: "Saving to memory", action: "memory", status: "done" })).toBe("Saved to memory");
    expect(stepName({ label: "Updating instructions", action: "note", status: "done" })).toBe("Updated instructions");
    expect(stepName({ label: "Forgetting a memory", action: "memory", status: "done" })).toBe("Forgot a memory");
  });

  test("renders old backend labels without leaking generic arguments", () => {
    const rows = applyOperationEvent([], { type: "step", kind: "tool", label: "Read", detail: "not safe" });
    expect(rows[0]?.detail).toBeUndefined();
    expect(applyOperationEvent(rows, { type: "step", kind: "tool_done", ok: true })[0]?.status).toBe("done");
  });
});
