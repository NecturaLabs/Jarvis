import { describe, expect, test } from "bun:test";
import { initialRun, meterNow, reduceRun, type RunState } from "../src/lib/runState";
import type { StreamEvent } from "../src/types";

function play(events: StreamEvent[], from: RunState = initialRun(), at = 1000): RunState {
  return events.reduce((state, event) => reduceRun(state, event, at), from);
}

describe("waiting for a first model turn", () => {
  test("queued sets the place, and anything of the run itself clears it", () => {
    const queued = play([{ type: "queued", place: 3 }]);
    expect(queued.queuedPlace).toBe(3);
    for (const event of [
      { type: "started", id: "c1" },
      { type: "waiting" },
      { type: "step", kind: "progress", label: "Thinking" },
      { type: "text", text: "Hi" },
      { type: "context", used: 5, window: 10 },
    ] as StreamEvent[]) {
      expect(reduceRun(queued, event, 0).queuedPlace).toBeNull();
    }
  });

  test("a piece of speech leaves the run's own count alone", () => {
    const state = play([{ type: "text", accepted: true, seq: 3, text: "Hi" }, { type: "audio", seq: 9, data: "a" }]);
    expect(state.seq).toBe(3);
  });

  test("a later queued event moves the place", () => {
    expect(play([{ type: "queued", place: 3 }, { type: "queued", place: 1 }]).queuedPlace).toBe(1);
  });

  test("a place that is not a positive whole number counts as next", () => {
    expect(play([{ type: "queued" }]).queuedPlace).toBe(1);
    expect(play([{ type: "queued", place: 0 }]).queuedPlace).toBe(1);
  });

  test("ping and steered do not clear it", () => {
    const state = play([{ type: "queued", place: 2 }, { type: "ping" }, { type: "steered", count: 1 }]);
    expect(state.queuedPlace).toBe(2);
  });
});

describe("waiting for the model to load", () => {
  test("it lasts until the model is at work, and a run that ends without one ends it", () => {
    const loading = reduceRun(initialRun(), { type: "waiting" }, 5000);
    expect(loading.starting).toBe(true);
    // The chat's id comes while the model loads.
    expect(reduceRun(loading, { type: "started", id: "a" }, 5100).starting).toBe(true);
    expect(reduceRun(loading, { type: "step", kind: "progress", label: "Thinking", tokens: "12" }, 6000).starting).toBe(false);
    expect(reduceRun(loading, { type: "error" }, 6000).starting).toBe(false);
  });
});

describe("waiting between a run's own calls", () => {
  test("model_wait notes when the wait began and clears when it ends", () => {
    const waiting = reduceRun(initialRun(), { type: "model_wait", waiting: true, ahead: 2 }, 5000);
    expect(waiting.modelBusySince).toBe(5000);
    expect(waiting.queuedPlace).toBeNull();
    const over = reduceRun(waiting, { type: "model_wait", waiting: false, ahead: 0 }, 9000);
    expect(over.modelBusySince).toBeNull();
  });

  test("a repeated wait keeps its first time", () => {
    const first = reduceRun(initialRun(), { type: "model_wait", waiting: true, ahead: 2 }, 5000);
    expect(reduceRun(first, { type: "model_wait", waiting: true, ahead: 1 }, 7000).modelBusySince).toBe(5000);
  });

  test("the run's next work clears a wait that never said it was over", () => {
    const waiting = reduceRun(initialRun(), { type: "model_wait", waiting: true, ahead: 1 }, 5000);
    expect(reduceRun(waiting, { type: "step", kind: "progress", label: "Thinking", tokens: "12" }, 6000).modelBusySince)
      .toBeNull();
  });
});

describe("the context meter while a run works", () => {
  const reported: StreamEvent = { type: "context", used: 10000, window: 32768, estimated: false };

  test("a context event sets the figure", () => {
    expect(meterNow(play([reported]))).toEqual({ used: 10000, window: 32768, estimated: false });
  });

  test("streamed tokens move it between reports, as the last figure plus the call's output", () => {
    const state = play([
      reported,
      { type: "step", kind: "progress", label: "Thinking", tokens: "400", step: 3 },
      { type: "step", kind: "progress", label: "Thinking", tokens: "1.2k", step: 3 },
    ]);
    expect(meterNow(state)).toEqual({ used: 11200, window: 32768, estimated: true });
  });

  test("a new model call starts its count again", () => {
    const state = play([
      reported,
      { type: "step", kind: "progress", label: "Thinking", tokens: "1.2k", step: 3 },
      { type: "step", kind: "progress", label: "Thinking", tokens: "30", step: 4 },
    ]);
    expect(meterNow(state)?.used).toBe(10030);
  });

  test("a call's own report replaces the streamed estimate", () => {
    const state = play([
      reported,
      { type: "step", kind: "progress", label: "Thinking", tokens: "1.2k", step: 3 },
      { type: "context", used: 11350, window: 32768, estimated: false },
    ]);
    expect(meterNow(state)).toEqual({ used: 11350, window: 32768, estimated: false });
  });

  test("a count that falls back inside one call is not a drop in the meter", () => {
    const state = play([
      reported,
      { type: "step", kind: "progress", label: "Thinking", tokens: "900", step: 3 },
      { type: "step", kind: "progress", label: "Preparing an action", tokens: "40", step: 3 },
    ]);
    expect(meterNow(state)?.used).toBe(10900);
  });

  test("progress before any figure is known shows nothing", () => {
    expect(meterNow(play([{ type: "step", kind: "progress", label: "Thinking", tokens: "400", step: 1 }]))).toBeNull();
  });

  test("a compaction drops the meter to the size after it", () => {
    const state = play([
      { type: "step", kind: "progress", label: "Thinking", tokens: "800", step: 3 },
      { type: "compacted", before: 118000, after: 22000 },
    ], play([{ type: "context", used: 118000, window: 131072, estimated: false }]));
    expect(meterNow(state)).toEqual({ used: 22000, window: 131072, estimated: false });
  });

  test("a finished reply's nested context sets it and the turns", () => {
    const state = play([{ type: "done", text: "ok", context: { used: 900, window: 4000, turns: 4 } }]);
    expect(meterNow(state)).toEqual({ used: 900, window: 4000, estimated: false });
    expect(state.turns).toBe(4);
  });
});

describe("the todo list", () => {
  test("a todos event replaces the list", () => {
    const first = play([{ type: "todos", todos: [{ content: "A", status: "pending" }] }]);
    expect(first.todos).toEqual([{ content: "A", status: "pending" }]);
    const second = reduceRun(first, { type: "todos", todos: [{ content: "A", status: "completed" }] }, 0);
    expect(second.todos).toEqual([{ content: "A", status: "completed" }]);
    expect(reduceRun(second, { type: "todos", todos: [] }, 0).todos).toEqual([]);
  });
});

describe("a run followed from the start", () => {
  test("the run event gives its start, chat and the request to stop it by", () => {
    const state = play([{ type: "run", chat: "c9", title: "Site", started_at: 1_700_000_000, request: "r1" }]);
    expect(state.run).toEqual({ chat: "c9", title: "Site", started_at: 1_700_000_000, request: "r1" });
  });

  test("resumed is noted", () => {
    expect(play([{ type: "resumed", after_s: 12 }]).resumed).toBe(1);
  });
});

describe("events seen twice", () => {
  test("an event at or before the last seq is ignored, and seq moves forward", () => {
    const first = play([{ type: "todos", seq: 4, todos: [{ content: "A", status: "pending" }] }]);
    expect(first.seq).toBe(4);
    const again = reduceRun(first, { type: "todos", seq: 4, todos: [] }, 0);
    expect(again).toBe(first);
    expect(reduceRun(first, { type: "todos", seq: 3, todos: [] }, 0)).toBe(first);
    expect(reduceRun(first, { type: "todos", seq: 5, todos: [] }, 0).todos).toEqual([]);
  });

  test("events with no seq are always applied", () => {
    const state = play([{ type: "queued", place: 2 }, { type: "queued", place: 1 }]);
    expect(state.queuedPlace).toBe(1);
    expect(state.seq).toBe(0);
  });
});

describe("a compaction while it runs", () => {
  test("a status step says what is compacting, and its end or the run going on clears it", () => {
    const started = play([{ type: "step", kind: "status", label: "Compacting the run's notes" }]);
    expect(started.compacting).toBe("Compacting the run's notes");
    for (const event of [
      { type: "compacted", before: 900, after: 300 },
      { type: "step", kind: "progress", label: "Thinking", step: 4 },
      { type: "step", kind: "tool", label: "Searching the web" },
      { type: "done", text: "Here" },
    ] as StreamEvent[]) {
      expect(reduceRun(started, event, 0).compacting).toBeNull();
    }
  });

  test("the meter, the todo list and a ping leave it showing", () => {
    const state = play([
      { type: "step", kind: "status", label: "Compacting the conversation" },
      { type: "context", used: 5, window: 10 },
      { type: "todos", todos: [] },
      { type: "ping" },
    ]);
    expect(state.compacting).toBe("Compacting the conversation");
  });
});

test("a compaction estimate stays approximate until a measured call", () => {
  const state = play([{type:"context", used:800, window:1000}, {type:"compacted",before:800,after:300,estimated:true,conversation:true}]);
  expect(meterNow(state)).toEqual({used:300,window:1000,estimated:true});
});
