import { describe, expect, test } from "bun:test";
import { ServiceUnavailableError } from "../src/lib/connection";

// The API module reads the page's meta tags when it loads.
Object.defineProperty(globalThis, "document", { value: { querySelector: () => null }, configurable: true });
const { SpeechPieces, KEPT_AUDIO_REPLIES, keptAudioKey, rememberKeptAudio, resolveSpeakTarget, streamReplyAudio } = await import("../src/lib/replyAudio");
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

test("each piece is handed on with its type, WAV when the server named none", async () => {
  const got: string[] = [];
  const opus = { type: "audio", seq: 0, mime: "audio/ogg; codecs=opus", data: "a" };
  const unnamed = { type: "audio", seq: 1, data: "b" };
  await streamReplyAudio(() => Promise.resolve(stream([opus, unnamed, { type: "done" }])), (_d, _w, mime) => got.push(mime));
  expect(got).toEqual(["audio/ogg; codecs=opus", "audio/wav"]);
});

test("a page holds the newest kept replies' speech, the one played again counting as new", () => {
  const kept = new Map<string, Blob>();
  for (let turn = 0; turn < KEPT_AUDIO_REPLIES; turn++) rememberKeptAudio(kept, `c:${turn}`, new Blob([String(turn)]));
  rememberKeptAudio(kept, "c:0", new Blob(["again"]));
  rememberKeptAudio(kept, "c:new", new Blob(["new"]));
  expect(kept.size).toBe(KEPT_AUDIO_REPLIES);
  expect(kept.has("c:1")).toBe(false); // the oldest
  expect(kept.has("c:0")).toBe(true);
  expect(kept.has("c:new")).toBe(true);
});

test("a reply's speech is held by its words, and not at all when they are not known", () => {
  expect(keptAudioKey("c", 99, "Four.")).not.toBe(keptAudioKey("c", 99, "Five.")); // same turn, another reply
  expect(keptAudioKey("c", 0, "")).toBeNull();
});

describe("the pieces of a reply spoken as it runs", () => {
  test("pieces in order are all there", () => {
    const pieces = new SpeechPieces();
    expect([0, 1, 2].map((seq) => pieces.take(seq))).toEqual([true, true, true]);
    expect(pieces.missed).toBe(false);
  });

  test("a gap, or a start after the first piece, means some were missed", () => {
    for (const seqs of [[0, 2, 3], [4, 5]]) {
      const pieces = new SpeechPieces();
      expect(seqs.map((seq) => pieces.take(seq)).at(-1)).toBe(false);
      expect(pieces.missed).toBe(true);
    }
  });

  test("a lost connection may have missed the last ones, unless the next piece follows on", () => {
    const pieces = new SpeechPieces();
    pieces.take(0);
    pieces.lost();
    expect(pieces.missed).toBe(true);
    expect(pieces.take(1)).toBe(true);
    expect(pieces.missed).toBe(false);
  });

  test("a new answer is whole again, whatever its first piece's number", () => {
    const pieces = new SpeechPieces();
    pieces.take(3);
    pieces.restart();
    expect(pieces.take(4)).toBe(true);
    expect(pieces.missed).toBe(false);
  });
});

test("fallback playback keeps stable request ID and reply text before messages finish updating", () => {
  const pendingMessages = [{ role: "assistant", content: "Streaming..." }];
  const target = resolveSpeakTarget(pendingMessages, 100, {
    request: "req-100",
    reply: "Final answer text.",
  });
  expect(target).toEqual({ request: "req-100", reply: "Final answer text." });
  expect(keptAudioKey("chat-1", 100, target.reply)).toBe("chat-1:100:Final answer text.");
  const savedMessages = [{ role: "assistant", turn: 2, request: "req-2", content: "Saved reply." }];
  expect(resolveSpeakTarget(savedMessages, 2)).toEqual({ request: "req-2", reply: "Saved reply." });
});
