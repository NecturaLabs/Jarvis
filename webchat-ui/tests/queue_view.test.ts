import { describe, expect, test } from "bun:test";
import {
  EMPTY_QUEUE,
  addAnswer,
  busyRoute,
  followNext,
  heldAfterError,
  queueFromEvent,
  queueTarget,
  readQueue,
  sameQueue,
  sendNowAnswer,
  steerAnswer,
  stopNote,
  waitsForRun,
} from "../src/lib/queueView";

const view = { items: [{ id: "a", text: "First" }, { id: "b", text: "Second" }], held: false };

describe("the server's queue view", () => {
  test("reads the items in order and whether the queue is held", () => {
    expect(readQueue({ items: view.items, held: true })).toEqual({ items: view.items, held: true });
  });

  test("anything that is not a view reads as an empty queue", () => {
    for (const raw of [undefined, null, 3, "x", [], {}, { items: "x" }]) expect(readQueue(raw)).toEqual(EMPTY_QUEUE);
  });

  test("drops items that lack an id or words, and keeps the rest", () => {
    const raw = { items: [{ id: "a", text: "ok" }, { id: 1, text: "bad" }, { id: "c" }, { id: "d", text: " " }], held: false };
    expect(readQueue(raw).items).toEqual([{ id: "a", text: "ok" }]);
  });

  test("a run's queue event carries the view", () => {
    expect(queueFromEvent({ type: "queue", items: view.items, held: false } as never)).toEqual(view);
  });

  test("the same view is recognised, so the page does not render it twice", () => {
    expect(sameQueue(view, { items: [...view.items], held: false })).toBe(true);
    expect(sameQueue(view, { ...view, held: true })).toBe(false);
    expect(sameQueue(view, { ...view, items: [view.items[0]!] })).toBe(false);
    expect(sameQueue(view, { items: [view.items[0]!, { id: "b", text: "Edited" }], held: false })).toBe(false);
  });

  test("a queue waits for a run when it has messages and is not held", () => {
    expect(waitsForRun(view)).toBe(true);
    expect(waitsForRun({ ...view, held: true })).toBe(false);
    expect(waitsForRun(EMPTY_QUEUE)).toBe(false);
  });

  test("after a failed reply a queue with messages is held, an empty one is not", () => {
    expect(heldAfterError(view).held).toBe(true);
    expect(heldAfterError(EMPTY_QUEUE).held).toBe(false);
  });
});

describe("following the next run when one ends", () => {
  test("a reply that is done or was stopped goes on to the queue's first message", () => {
    expect(followNext({ end: "done", queue: view, unreadSteers: 0 })).toBe(true);
    expect(followNext({ end: "stopped", queue: view, unreadSteers: 0 })).toBe(true);
  });

  test("steers the request never read are sent next by the server, so the page follows them too", () => {
    expect(followNext({ end: "done", queue: EMPTY_QUEUE, unreadSteers: 1 })).toBe(true);
  });

  test("a failed reply holds the queue: there is nothing to follow", () => {
    expect(followNext({ end: "error", queue: view, unreadSteers: 0 })).toBe(false);
    expect(followNext({ end: "", queue: view, unreadSteers: 0 })).toBe(false);
  });

  test("an empty or held queue with no unread steers follows nothing", () => {
    expect(followNext({ end: "done", queue: EMPTY_QUEUE, unreadSteers: 0 })).toBe(false);
    expect(followNext({ end: "done", queue: { ...view, held: true }, unreadSteers: 0 })).toBe(false);
  });
});

describe("what a message typed while a reply runs does", () => {
  test("a command runs at once, whatever the mode", () => {
    expect(busyRoute({ isCommand: true, elsewhere: true, mode: "queue" })).toBe("command");
    expect(busyRoute({ isCommand: true, elsewhere: false, mode: "steer" })).toBe("command");
  });

  test("a run in another chat can only be waited for", () => {
    expect(busyRoute({ isCommand: false, elsewhere: true, mode: "steer" })).toBe("queue");
  });

  test("otherwise the chosen action decides", () => {
    expect(busyRoute({ isCommand: false, elsewhere: false, mode: "steer" })).toBe("steer");
    expect(busyRoute({ isCommand: false, elsewhere: false, mode: "queue" })).toBe("queue");
  });

  test("a queued message names its chat, else the running request, else starts a new chat", () => {
    expect(queueTarget({ chat: "c1", request: "r1" })).toEqual({ chat: "c1" });
    expect(queueTarget({ chat: undefined, request: "r1" })).toEqual({ request: "r1" });
    expect(queueTarget({ chat: undefined, request: undefined })).toEqual({});
  });
});

describe("the server's answers", () => {
  test("a steer that joined the run", () => {
    expect(steerAnswer({ steered: true })).toEqual({ kind: "joined" });
  });

  test("a steer the run could not take is first in that chat's queue", () => {
    expect(steerAnswer({ steered: false, chat: "c1", queue: view })).toEqual({ kind: "queued", chat: "c1", queue: view });
  });

  test("a steer with no run at all is sent as a new message", () => {
    expect(steerAnswer({ steered: false })).toEqual({ kind: "send" });
    expect(steerAnswer(null)).toEqual({ kind: "send" });
  });

  test("a queued message's answer gives the chat, its queue and the run the server started", () => {
    expect(addAnswer({ chat: "c1", queue: view })).toEqual({ chat: "c1", queue: view, run: null });
    expect(addAnswer({ chat: "c1", queue: view, run: { chat: "c1", request: "r2" } }).run).toEqual({ chat: "c1", request: "r2" });
    expect(addAnswer({ queue: view })).toBeNull();
  });

  test("send now either steers, waits (still first in the queue) or starts the run", () => {
    expect(sendNowAnswer({ steered: true, queue: EMPTY_QUEUE })).toEqual({ kind: "steered", queue: EMPTY_QUEUE });
    expect(sendNowAnswer({ steered: false, queue: view })).toEqual({ kind: "waits", queue: view });
    expect(sendNowAnswer({ run: { chat: "c1", request: "r2" }, queue: EMPTY_QUEUE })).toEqual({
      kind: "run", run: { chat: "c1", request: "r2" }, queue: EMPTY_QUEUE,
    });
  });
});

describe("stopping", () => {
  test("a stop that stopped something says nothing", () => {
    expect(stopNote(true, false)).toBe("");
  });

  test("a stop of the page's own just-sent request says nothing: its stream ends with stopped", () => {
    expect(stopNote(false, true)).toBe("");
  });

  test("a stop of a run the page did not send says when nothing was running", () => {
    expect(stopNote(false, false)).toBe("Nothing was running.");
  });
});

test("a compaction has no live message to steer, so follow-ups wait", () => {
  expect(busyRoute({ isCommand: false, elsewhere: false, mode: "steer", canSteer: false })).toBe("queue");
  expect(busyRoute({ isCommand: true, elsewhere: false, mode: "steer", canSteer: false })).toBe("command");
});

test("identified steer acknowledgements keep their server identity", () => {
  expect(steerAnswer({ steered: true, id: "s2" })).toEqual({ kind: "joined", id: "s2" });
});

test("Send interrupts only this chat, never another chat or a local command", () => {
  expect(busyRoute({ isCommand: false, elsewhere: false, mode: "interrupt" })).toBe("interrupt");
  expect(busyRoute({ isCommand: false, elsewhere: true, mode: "interrupt" })).toBe("queue");
  expect(busyRoute({ isCommand: true, elsewhere: false, mode: "interrupt" })).toBe("command");
});
