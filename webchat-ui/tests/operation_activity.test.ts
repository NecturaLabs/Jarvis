import { describe, expect, test } from "bun:test";
import { applyOperationEvent, groupOperations, settleOperations, summarizeOperations } from "../src/lib/operationActivity";
import type { StepItem } from "../src/types";

describe("operation activity", () => {
  test("matches confirmations by ID even when results arrive out of order", () => {
    let rows = applyOperationEvent([], { type: "step", kind: "tool", step_id: 1, label: "Read", action: "read" });
    rows = applyOperationEvent(rows, { type: "step", kind: "tool", step_id: 2, label: "Read", action: "read" });
    rows = applyOperationEvent(rows, { type: "step", kind: "tool_done", step_id: 1, outcome: "done" });
    expect(rows.map((row) => row.status)).toEqual(["done", "running"]);
    expect(settleOperations(rows).map((row) => row.status)).toEqual(["done", "unconfirmed"]);
    expect(settleOperations(rows, true).map((row) => row.status)).toEqual(["done", "stopped"]);
    expect(applyOperationEvent(rows, { type: "step", kind: "tool_done", step_id: 3, outcome: "done" })).toBe(rows);
  });

  test("keeps issues out of successful counts and out of successful groups", () => {
    const rows: StepItem[] = [
      { label: "Reading a web page", action: "page", status: "done" },
      { label: "Reading a web page", action: "page", status: "done" },
      { label: "Reading a web page", action: "page", status: "failed" },
      { label: "Searching the web", action: "search", status: "blocked" },
      { label: "Running a workspace command", action: "command", status: "done" },
    ];
    expect(groupOperations(rows).map((group) => group.length)).toEqual([2, 1, 1, 1]);
    expect(summarizeOperations(rows)).toEqual({ parts: ["2 page reads", "Ran 1 command"], issues: 2 });
  });

  test("renders old backend labels without leaking generic arguments", () => {
    const rows = applyOperationEvent([], { type: "step", kind: "tool", label: "Read", detail: "not safe" });
    expect(rows[0]?.detail).toBeUndefined();
    expect(applyOperationEvent(rows, { type: "step", kind: "tool_done", ok: true })[0]?.status).toBe("done");
  });
});
