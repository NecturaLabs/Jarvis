import { expect, test } from "bun:test";
import { ServiceUnavailableError } from "../src/lib/connection";

// The API module reads the page's meta tags when it loads.
Object.defineProperty(globalThis, "document", { value: { querySelector: () => null }, configurable: true });
const { streamReplyAudio } = await import("../src/lib/replyAudio");
Reflect.deleteProperty(globalThis, "document");

function stream(lines: object[], dropAfter?: number): Response {
  const encoder = new TextEncoder();
  let sent = 0;
  return new Response(new ReadableStream<Uint8Array>({
    pull(controller) {
      // What Safari's fetch gives when the connection drops while the body downloads.
      if (dropAfter !== undefined && sent === dropAfter) return controller.error(new TypeError("Load failed"));
      if (sent === lines.length) return controller.close();
      controller.enqueue(encoder.encode(`${JSON.stringify(lines[sent++])}\n`));
    },
  }));
}

const piece = (seq: number) => ({ type: "audio", seq, mime: "audio/wav", data: `piece${seq}` });

test("each piece is handed on as it arrives, in order", async () => {
  const got: string[] = [];
  await streamReplyAudio(() => Promise.resolve(stream([piece(0), piece(1), { type: "done" }])), (d) => got.push(d));
  expect(got).toEqual(["piece0", "piece1"]);
});

test("a dropped stream is asked for once more, without the pieces already given", async () => {
  const got: string[] = [];
  const tries = [
    () => stream([piece(0), piece(1), piece(2)], 1),
    () => stream([piece(0), piece(1), piece(2), { type: "done" }]),
  ];
  await streamReplyAudio(() => Promise.resolve(tries.shift()!()), (d) => got.push(d));
  expect(got).toEqual(["piece0", "piece1", "piece2"]);
  expect(tries).toHaveLength(0);
});

test("a connection that stays down is reported plainly, never in the browser's words", async () => {
  const err = await streamReplyAudio(() => Promise.resolve(stream([piece(0)], 0)), () => {}).catch((e: unknown) => e);
  expect(err).toBeInstanceOf(ServiceUnavailableError);
  expect((err as Error).message).not.toContain("Load failed");
});

test("an error the server gave is shown as it is and not retried", async () => {
  let calls = 0;
  const err = await streamReplyAudio(() => {
    calls++;
    return Promise.resolve(stream([{ type: "error", error: "Wait for your previous reply audio to finish loading." }]));
  }, () => {}).catch((e: unknown) => e);
  expect((err as Error).message).toBe("Wait for your previous reply audio to finish loading.");
  expect(calls).toBe(1);
});
