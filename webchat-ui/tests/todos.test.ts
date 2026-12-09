import { describe, expect, test } from "bun:test";
import { currentTask, normalizeTodos, todoProgress } from "../src/lib/todos";

describe("a run's todo list from the stream", () => {
  test("keeps the rows as todo_write gave them", () => {
    expect(normalizeTodos([
      { content: "Read the code", status: "completed" },
      { content: "Write the fix", status: "in_progress", activeForm: "Writing the fix" },
      { content: "Run the tests", status: "pending" },
    ])).toEqual([
      { content: "Read the code", status: "completed" },
      { content: "Write the fix", status: "in_progress", activeForm: "Writing the fix" },
      { content: "Run the tests", status: "pending" },
    ]);
  });

  test("drops rows with no words or an unknown status, and anything that is not a list", () => {
    expect(normalizeTodos([
      { content: "  ", status: "pending" },
      { content: "Fine", status: "someday" },
      { content: 4, status: "pending" },
      null,
      { content: "Kept", status: "pending", activeForm: 7 },
    ])).toEqual([{ content: "Kept", status: "pending" }]);
    expect(normalizeTodos(undefined)).toEqual([]);
    expect(normalizeTodos("x")).toEqual([]);
  });

  test("keeps the list to a size a phone can show", () => {
    const many = Array.from({ length: 80 }, (_, i) => ({ content: `Task ${i}`, status: "pending" }));
    expect(normalizeTodos(many)).toHaveLength(50);
  });
});

describe("where the list stands", () => {
  const list = normalizeTodos([
    { content: "A", status: "completed" },
    { content: "B", status: "completed" },
    { content: "C", status: "in_progress", activeForm: "Doing C" },
    { content: "D", status: "pending" },
  ]);

  test("counts done and total", () => {
    expect(todoProgress(list)).toEqual({ done: 2, total: 4 });
  });

  test("the current task is the one in progress, else the first not done", () => {
    expect(currentTask(list)?.content).toBe("C");
    expect(currentTask([
      { content: "A", status: "completed" },
      { content: "B", status: "pending" },
    ])?.content).toBe("B");
    expect(currentTask([{ content: "A", status: "completed" }])).toBeUndefined();
  });
});
