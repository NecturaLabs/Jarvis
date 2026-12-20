import { describe, expect, test } from "bun:test";
import { DEFAULT_EFFORT, EFFORT_LEVELS, chatEffort, isEffortLevel } from "../src/lib/effort";
import { markSteersTaken, settleSteers } from "../src/lib/followUps";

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
});

describe("thinking effort", () => {
  test("a chat runs at its own saved effort", () => {
    for (const level of EFFORT_LEVELS) expect(chatEffort(level)).toBe(level);
  });

  test("a new chat, or one saved before efforts were kept, starts at the default", () => {
    expect(DEFAULT_EFFORT).toBe("high");
    for (const saved of [undefined, null, "", "auto", "extreme", 3]) {
      expect(chatEffort(saved)).toBe(DEFAULT_EFFORT);
    }
  });

  test("only the server's effort names are levels", () => {
    expect(isEffortLevel("medium")).toBe(true);
    expect(isEffortLevel("auto")).toBe(false);
  });
});

test("replayed steer IDs replace optimistic notes without losing accepted words", async () => {
  const { pendingSteers } = await import("../src/lib/followUps");
  const taken = { id: "s0", text: "kept", taken: true };
  const items = [{ id: "s1", text: "same" }, { id: "s2", text: "same" }];
  const first = pendingSteers([taken, { text: "same", taken: false }], items);
  expect(first.map(s => s.id)).toEqual(["s0", "s1", "s2"]);
  expect(pendingSteers(first, items.slice(1))).toEqual([taken, { ...items[1], taken: false }]);
});
