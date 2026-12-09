import { describe, expect, test } from "bun:test";
import { DEFAULT_EFFORT, EFFORT_LEVELS, chatEffort, isEffortLevel } from "../src/lib/effort";
import { markSteersTaken, nextBlocked, queueOf, queuedMessage, requeueFirst, settleSteers } from "../src/lib/followUps";

describe("steers typed into a running reply", () => {
  const steers = [
    { text: "Shorter.", taken: false },
    { text: "In French.", taken: false },
    { text: "Cite it.", taken: false },
  ];

  test("the server's count marks the first steers taken, in order", () => {
    expect(markSteersTaken(steers, 2).map((s) => s.taken)).toEqual([true, true, false]);
  });

  test("a count that is not a positive whole number changes nothing", () => {
    for (const count of [0, -1, 1.5, Number.NaN]) {
      expect(markSteersTaken(steers, count)).toBe(steers);
    }
  });

  test("an untaken steer keeps its identity, so a late answer for it can still find it", () => {
    const marked = markSteersTaken(steers, 1);
    expect(marked[1]).toBe(steers[1]);
    expect(marked[0]).not.toBe(steers[0]);
  });

  test("a finished request keeps the steers it took and returns the unread words", () => {
    const { taken, left } = settleSteers(markSteersTaken(steers, 1));
    expect(taken.map((s) => s.text)).toEqual(["Shorter."]);
    expect(left).toEqual(["In French.", "Cite it."]);
  });

  test("unread words go first in the queue, ahead of what was already queued, in order", () => {
    const queued = [queuedMessage("Next question.")];
    const next = requeueFirst(queued, ["In French.", "Cite it."]);
    expect(next.map((q) => q.text)).toEqual(["In French.", "Cite it.", "Next question."]);
    expect(new Set(next.map((q) => q.id)).size).toBe(3);
  });
});

describe("thinking effort", () => {
  test("a chat runs at its own saved effort", () => {
    for (const level of EFFORT_LEVELS) expect(chatEffort(level)).toBe(level);
  });

  test("a new chat, or one saved before efforts were kept, starts at the default", () => {
    for (const saved of [undefined, null, "", "auto", "extreme", 3]) {
      expect(chatEffort(saved)).toBe(DEFAULT_EFFORT);
    }
  });

  test("only the server's effort names are levels", () => {
    expect(isEffortLevel("medium")).toBe(true);
    expect(isEffortLevel("auto")).toBe(false);
  });
});

describe("the queue belongs to the chat it was typed in", () => {
  test("a message keeps its chat, and a new chat's has none", () => {
    expect(queuedMessage("hello", "c1").chat).toBe("c1");
    expect(queuedMessage("hello").chat).toBeUndefined();
  });

  test("a chat sees only its own messages, in order", () => {
    const queue = [queuedMessage("a", "c1"), queuedMessage("b", "c2"), queuedMessage("c", "c1"), queuedMessage("d")];
    expect(queueOf(queue, "c1").map((m) => m.text)).toEqual(["a", "c"]);
    expect(queueOf(queue, "c2").map((m) => m.text)).toEqual(["b"]);
    expect(queueOf(queue, undefined).map((m) => m.text)).toEqual(["d"]);
  });

  test("unread steers are queued first, in the chat they were typed for", () => {
    const queue = requeueFirst([queuedMessage("later", "c1")], ["one", "two"], "c1");
    expect(queue.map((m) => m.text)).toEqual(["one", "two", "later"]);
    expect(queue.every((m) => m.chat === "c1")).toBe(true);
  });

  test("a message held by another chat's run sends itself when it ends, only from its own chat", () => {
    const held = queuedMessage("wait for it", "c2", true);
    const queue = [queuedMessage("plain", "c2"), held, queuedMessage("elsewhere", "c3", true)];
    expect(nextBlocked(queue, "c2")).toBe(held);
    expect(nextBlocked(queue, "c1")).toBeUndefined();
    expect(nextBlocked([queuedMessage("plain", "c2")], "c2")).toBeUndefined();
  });
});
