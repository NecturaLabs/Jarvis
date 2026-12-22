import { todo as limits } from "@contracts/limits.json";
import { describe, expect, test } from "bun:test";
import { currentTask, normalizeTodos, pinnedTodos, todoListKey, todoProgress } from "../src/lib/todos";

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
    expect(normalizeTodos(many)).toHaveLength(limits.items);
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

describe("the list pinned above the message box", () => {
  const open = normalizeTodos([{ content: "A", status: "completed" }, { content: "B", status: "pending" }]);
  const done = normalizeTodos([{ content: "A", status: "completed" }]);
  const ask = { id: "u", role: "user" };

  test("is the newest one of the chat", () => {
    const old = { id: "1", role: "assistant", todos: open };
    const latest = { id: "2", role: "assistant", todos: open };
    expect(pinnedTodos([ask, old, ask, latest, ask])).toBe(latest);
    expect(pinnedTodos([ask, { id: "3", role: "assistant", todos: [] }])).toBeUndefined();
    expect(pinnedTodos([])).toBeUndefined();
  });

  test("a list Jarvis cleared leaves, and no older one takes its place", () => {
    const old = { id: "1", role: "assistant", todos: open };
    expect(pinnedTodos([ask, old, ask, { id: "2", role: "assistant", todos: [] }])).toBeUndefined();
  });

  test("stays while tasks are open, whatever is said next", () => {
    const reply = { id: "1", role: "assistant", todos: open };
    expect(pinnedTodos([ask, reply, ask, { id: "2", role: "assistant" }])).toBe(reply);
  });

  test("goes once it is finished and another message is sent", () => {
    const reply = { id: "1", role: "assistant", todos: done };
    expect(pinnedTodos([ask, reply])).toBe(reply);
    expect(pinnedTodos([ask, reply, ask])).toBeUndefined();
  });
});

test("a list keeps one name while it is written and after the chat is loaded again, and no other chat's list has it", () => {
  expect(todoListKey({ id: "a-r1" })).toBe("r1");
  expect(todoListKey({ id: "m-1-assistant", request: "r1" }, "a")).toBe("r1");
  // A chat saved before replies named their request.
  expect(todoListKey({ id: "m-1-assistant" }, "a")).not.toBe(todoListKey({ id: "m-1-assistant" }, "b"));
});
