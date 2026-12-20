import { describe, expect, test } from "bun:test";
import { createThrottle, meterOf, openedContext, parseTokens, readContext } from "../src/lib/contextMeter";

describe("the streamed token count", () => {
  test("reads whole numbers and the k form the progress events use", () => {
    expect(parseTokens("842")).toBe(842);
    expect(parseTokens("1.2k")).toBe(1200);
    expect(parseTokens("12k")).toBe(12000);
  });

  test("anything else is no figure", () => {
    for (const bad of [undefined, "", "lots", "-4", "1.2m", "NaN"]) expect(parseTokens(bad)).toBeUndefined();
  });
});

describe("the context a stream event reports", () => {
  test("is read from the event's own fields", () => {
    expect(readContext({ type: "context", used: 900, window: 4000, estimated: true })).toEqual({
      used: 900, window: 4000, estimated: true,
    });
  });

  test("is read from a nested context, as a finished reply sends it", () => {
    expect(readContext({ type: "done", context: { used: 1200, window: 4000, turns: 3 } })).toEqual({
      used: 1200, window: 4000, estimated: false, turns: 3,
    });
  });

  test("needs a window and a used figure that are whole, non-negative numbers", () => {
    expect(readContext({ type: "context", used: 5 })).toBeNull();
    expect(readContext({ type: "context", used: -1, window: 100 })).toBeNull();
    expect(readContext({ type: "context", used: 1.5, window: 100 })).toBeNull();
    expect(readContext({ type: "context", used: 5, window: 0 })).toBeNull();
  });
});

describe("the meter", () => {
  test("is the last reported figure plus what the call has streamed", () => {
    expect(meterOf({ used: 10000, window: 32768, estimated: false }, 2500)).toEqual({
      used: 12500, window: 32768, estimated: true,
    });
  });

  test("with nothing streamed it is the reported figure as reported", () => {
    expect(meterOf({ used: 10000, window: 32768, estimated: false }, 0)).toEqual({
      used: 10000, window: 32768, estimated: false,
    });
  });

  test("never passes the window", () => {
    expect(meterOf({ used: 32000, window: 32768, estimated: false }, 5000).used).toBe(32768);
  });

  test("is nothing before any figure is known", () => {
    expect(meterOf(null, 100)).toBeNull();
  });
});

describe("the throttle", () => {
  function clock() {
    let now = 0;
    const timers: { at: number; run: () => void; id: number }[] = [];
    let ids = 0;
    return {
      now: () => now,
      set: (run: () => void, ms: number) => {
        const id = ++ids;
        timers.push({ at: now + ms, run, id });
        return id;
      },
      clear: (id: number) => {
        const at = timers.findIndex((t) => t.id === id);
        if (at >= 0) timers.splice(at, 1);
      },
      advance: (ms: number) => {
        now += ms;
        for (const timer of timers.filter((t) => t.at <= now)) {
          timers.splice(timers.indexOf(timer), 1);
          timer.run();
        }
      },
    };
  }

  test("passes the first call at once, then at most one a second, the last value winning", () => {
    const time = clock();
    const seen: number[] = [];
    const throttled = createThrottle((n: number) => seen.push(n), 1000, time);
    throttled(1);
    throttled(2);
    throttled(3);
    expect(seen).toEqual([1]);
    time.advance(999);
    expect(seen).toEqual([1]);
    time.advance(1);
    expect(seen).toEqual([1, 3]);
    time.advance(5000);
    expect(seen).toEqual([1, 3]);
  });

  test("a call after a quiet second goes straight through", () => {
    const time = clock();
    const seen: number[] = [];
    const throttled = createThrottle((n: number) => seen.push(n), 1000, time);
    throttled(1);
    time.advance(2000);
    throttled(2);
    expect(seen).toEqual([1, 2]);
  });

  test("flush passes the waiting value now, cancel drops it", () => {
    const time = clock();
    const seen: number[] = [];
    const throttled = createThrottle((n: number) => seen.push(n), 1000, time);
    throttled(1);
    throttled(2);
    throttled.flush();
    expect(seen).toEqual([1, 2]);
    time.advance(1000);
    throttled(3);
    throttled(4);
    throttled.cancel();
    time.advance(5000);
    expect(seen).toEqual([1, 2, 3]);
  });
});

describe("the context an opened chat shows", () => {
  const words = [
    { role: "user", content: "Open the page." },
    { role: "assistant", content: "It is about the patch." },
  ];

  test("is the figure its last request measured, not a guess from its words", () => {
    expect(openedContext({ messages: words, context: { used: 16011, window: 66048 } }, 66048)).toEqual({
      used: 16011, window: 66048, turns: 1, estimated: false,
    });
  });

  test("stays inside the window served now", () => {
    expect(openedContext({ messages: words, context: { used: 50000, window: 66048 } }, 32768)?.used).toBe(32768);
  });

  test("falls back to an estimate from the words for a chat saved without one", () => {
    const shown = openedContext({ messages: words, context: { used: -1, window: 0 } }, 66048);
    expect(shown?.estimated).toBe(true);
    expect(shown?.used).toBeGreaterThan(0);
  });

  test("is empty for a new chat and absent without a window", () => {
    expect(openedContext(null, 66048)).toEqual({ used: 0, window: 66048, turns: 0, estimated: false });
    expect(openedContext({ messages: words }, undefined)).toBeNull();
  });
});

test("a restored estimate keeps the number of turns still in context", () => {
  const chat = {messages: Array(10).fill({role:"user",content:"example"}), context: {used:500,window:8000,estimated:true,turns:2}};
  expect(openedContext(chat,8000)).toEqual(chat.context);
});
