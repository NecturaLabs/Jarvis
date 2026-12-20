import { describe, expect, test } from "bun:test";
import { ServiceUnavailableError } from "../src/lib/connection";
import { streamRun } from "../src/lib/runFollow";
import type { StreamEvent } from "../src/types";

const line = (event: StreamEvent) => `${JSON.stringify(event)}\n`;

/** A response whose body gives `chunks`, then ends, or fails with `fail` when it is set. */
function response(events: StreamEvent[], fail?: Error): Response {
  const chunks = events.map(line);
  let at = 0;
  return new Response(new ReadableStream<Uint8Array>({
    pull(controller) {
      if (at < chunks.length) controller.enqueue(new TextEncoder().encode(chunks[at++]));
      else if (fail) controller.error(fail);
      else controller.close();
    },
  }));
}

function harness(opens: (Response | Error)[]) {
  const seen: StreamEvent[] = [];
  const afters: number[] = [];
  const sleeps: number[] = [];
  const links: string[] = [];
  return {
    seen, afters, sleeps, links,
    options: {
      follow: async (after: number) => {
        afters.push(after);
        const next = opens.shift();
        if (!next) throw new Error("no more streams");
        if (next instanceof Error) throw next;
        return next;
      },
      onEvent: (event: StreamEvent) => void seen.push(event),
      sleep: async (ms: number) => void sleeps.push(ms),
      onLink: (state: "lost" | "back") => void links.push(state),
    },
  };
}

describe("following a run", () => {
  test("a stream that reaches its end needs no follow", async () => {
    const h = harness([]);
    await streamRun(response([
      { type: "started", seq: 1, id: "c" }, { type: "done", seq: 2, text: "ok" },
    ]), h.options);
    expect(h.seen.map((e) => e.type)).toEqual(["started", "done"]);
    expect(h.afters).toEqual([]);
  });

  test("a piece of speech keeps its own number, which is not the run's", async () => {
    const h = harness([response([{ type: "done", seq: 4, text: "ok" }])]);
    await streamRun(response([
      { type: "run", seq: 1 }, { type: "draft", seq: 2, text: "o" },
      { type: "audio", seq: 0, data: "a" }, { type: "audio", seq: 9, data: "b" }, { type: "text", seq: 3, text: "k" },
    ]), h.options);
    expect(h.seen.map((e) => e.type)).toEqual(["run", "draft", "audio", "audio", "text", "done"]);
    expect(h.afters).toEqual([3]);
  });

  test("a page that reloads follows from the start", async () => {
    const h = harness([response([{ type: "run", seq: 1, chat: "c" }, { type: "done", seq: 2, text: "ok" }])]);
    await streamRun(null, h.options);
    expect(h.afters).toEqual([0]);
    expect(h.seen.map((e) => e.type)).toEqual(["run", "done"]);
  });

  test("a stream that closes before the end is followed again from the last seq", async () => {
    const h = harness([response([
      { type: "step", seq: 3, kind: "progress", label: "Thinking" },
      { type: "done", seq: 4, text: "ok" },
    ])]);
    await streamRun(response([
      { type: "started", seq: 1, id: "c" }, { type: "step", seq: 2, kind: "tool", label: "Reading" },
    ]), h.options);
    expect(h.afters).toEqual([2]);
    expect(h.seen.map((e) => e.seq)).toEqual([1, 2, 3, 4]);
  });

  test("a connection that fails mid-stream is followed again too", async () => {
    const h = harness([response([{ type: "done", seq: 3, text: "ok" }])]);
    await streamRun(response([{ type: "started", seq: 1, id: "c" }, { type: "text", seq: 2, text: "Hi" }],
      new TypeError("network error")), h.options);
    expect(h.afters).toEqual([2]);
    expect(h.seen.at(-1)!.type).toBe("done");
  });

  test("events the follow sends again are not delivered twice", async () => {
    const h = harness([response([
      { type: "text", seq: 2, text: "Hi" }, { type: "text", seq: 3, text: " there" }, { type: "done", seq: 4, text: "Hi there" },
    ])]);
    await streamRun(response([{ type: "text", seq: 1, text: "x" }, { type: "text", seq: 2, text: "Hi" }]), h.options);
    expect(h.seen.map((e) => e.seq)).toEqual([1, 2, 3, 4]);
  });

  test("a follow that cannot connect is tried again, slower each time, until it does", async () => {
    const h = harness([
      new ServiceUnavailableError("down"), new TypeError("offline"), new ServiceUnavailableError("down"),
      response([{ type: "done", seq: 2, text: "ok" }]),
    ]);
    await streamRun(response([{ type: "started", seq: 1, id: "c" }]), h.options);
    expect(h.afters).toEqual([1, 1, 1, 1]);
    expect(h.sleeps).toEqual([1000, 2000, 4000, 8000]);
    expect(h.sleeps.length).toBe(4);
  });

  test("the wait grows to a ceiling", async () => {
    const downs = Array.from({ length: 9 }, () => new ServiceUnavailableError("down"));
    const h = harness([...downs, response([{ type: "done", seq: 2, text: "ok" }])]);
    await streamRun(response([{ type: "started", seq: 1, id: "c" }]), h.options);
    expect(Math.max(...h.sleeps)).toBe(15000);
    expect(h.sleeps.at(-1)).toBe(15000);
  });

  test("says when the link is lost and when it is back", async () => {
    const h = harness([response([{ type: "done", seq: 2, text: "ok" }])]);
    await streamRun(response([{ type: "started", seq: 1, id: "c" }]), h.options);
    expect(h.links).toEqual(["lost", "back"]);
  });

  test("an error event of the run ends it and is not followed", async () => {
    const h = harness([]);
    const run = streamRun(response([{ type: "started", seq: 1, id: "c" }, { type: "error", seq: 2, error: "No." }]), {
      ...h.options,
      onEvent: (event) => {
        if (event.type === "error") throw new Error(event.error);
      },
    });
    await expect(run).rejects.toThrow("No.");
    expect(h.afters).toEqual([]);
  });

  test("a follow the server refuses is not tried again", async () => {
    const h = harness([new Error("Sign in to Jarvis first.")]);
    const run = streamRun(response([{ type: "started", seq: 1, id: "c" }]), h.options);
    await expect(run).rejects.toThrow("Sign in to Jarvis first.");
  });

  test("a server with no seq on its events is not followed: a drop is today's error", async () => {
    const h = harness([]);
    await streamRun(response([{ type: "started", id: "c" }]), h.options);
    expect(h.afters).toEqual([]);
    const fail = streamRun(response([{ type: "started", id: "c" }], new TypeError("network error")), h.options);
    await expect(fail).rejects.toThrow("network error");
  });

  test("a run that is not there yet after a restart is looked for again before it is called gone", async () => {
    const gone: StreamEvent = { type: "error", error: "No run is going on in this chat." };
    const h = harness([
      response([gone]), response([gone]),
      response([{ type: "resumed", seq: 2, after_s: 4 }, { type: "done", seq: 3, text: "ok" }]),
    ]);
    await streamRun(response([{ type: "started", seq: 1, id: "c" }]), h.options);
    expect(h.seen.map((e) => e.type)).toEqual(["started", "resumed", "done"]);
    expect(h.sleeps).toEqual([1000, 3000, 3000]);
  });

  test("after enough tries a run that is still not there is reported", async () => {
    const gone: StreamEvent = { type: "error", error: "No run is going on in this chat." };
    const h = harness(Array.from({ length: 6 }, () => response([gone])));
    await streamRun(response([{ type: "started", seq: 1, id: "c" }]), h.options);
    expect(h.seen.at(-1)).toEqual(gone);
  });

  test("a page that follows a chat with no run is told so at once", async () => {
    const gone: StreamEvent = { type: "error", error: "No run is going on in this chat." };
    const h = harness([response([gone])]);
    await streamRun(null, h.options);
    expect(h.afters).toEqual([0]);
    expect(h.seen).toEqual([gone]);
  });

  test("a read can be cut from outside, and is followed again from the last seq", async () => {
    let cut: (() => void) | undefined;
    const open = new Response(new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode(line({ type: "started", seq: 1, id: "c" })));
      },
    }));
    const h = harness([response([{ type: "done", seq: 2, text: "ok" }])]);
    const run = streamRun(open, { ...h.options, onReader: (fn) => { cut = fn; } });
    await Bun.sleep(10);
    cut?.();
    await run;
    expect(h.afters).toEqual([1]);
    expect(h.seen.map((e) => e.type)).toEqual(["started", "done"]);
  });
});

test("a reconnect cannot attach the next request to the previous message", async () => {
  const h = harness([response([
    { type: "run", request: "second", chat: "same" },
    { type: "done", seq: 3, text: "second answer" },
  ])]);
  await expect(streamRun(response([{ type: "started", seq: 1, id: "same" }]), {
    ...h.options, request: "first",
  })).rejects.toThrow();
  expect(h.seen.map(e => e.type)).toEqual(["started"]);
});

test("an acknowledged send can reconnect before the first numbered event", async () => {
  const h = harness([response([{ type: "done", recovered: true, request: "r", text: "saved" }])]);
  await streamRun(response([{ type: "run", chat: "c", request: "r", started_at: 1 }]), h.options);
  expect(h.afters).toEqual([0]);
  expect(h.seen.at(-1)?.text).toBe("saved");
});

test("a stop ends the read even if a late result arrives in the same packet", async () => {
  const h = harness([]);
  const packet = line({ type: "stopped", seq: 1 }) + line({ type: "done", seq: 2, text: "late" });
  await streamRun(new Response(packet), h.options);
  expect(h.seen.map(e => e.type)).toEqual(["stopped"]);
  expect(h.afters).toEqual([]);
});

test("an out-of-order old stop cannot interrupt the current stream", async () => {
  const h = harness([]);
  await streamRun(response([
    { type: "started", seq: 4 }, { type: "stopped", seq: 3 }, { type: "done", seq: 5, text: "answer" },
  ]), h.options);
  expect(h.seen.map(e => e.type)).toEqual(["started", "done"]);
});
