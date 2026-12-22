import { speech_burst, speech_detector } from "@contracts/limits.json";
import { afterEach, beforeEach, expect, spyOn, test } from "bun:test";
import { vadSetup } from "../src/lib/wakeFiles";

// The page runs the speech detector it was built for and no other one, whoever sends it.

const bytes = (words: string) => new TextEncoder().encode(words).buffer as ArrayBuffer;
const words = (data: ArrayBuffer) => new TextDecoder().decode(data);
const real = { fetch: globalThis.fetch, caches: globalThis.caches, digest: crypto.subtle.digest };
const kept = new Map<string, Response>();
let served = "";
let headers: Record<string, string> = {};
let asked: string[] = [];

beforeEach(() => {
  kept.clear();
  asked = [];
  headers = {};
  globalThis.fetch = (async (input: string) => {
    asked.push(input.replace(/^https?:\/\/[^/]+/, ""));
    return new Response(bytes(input.endsWith(".gz") ? "engine" : served), { headers });
  }) as unknown as typeof fetch;
  globalThis.caches = {
    open: async () => ({
      match: async (key: string) => kept.get(key)?.clone(),
      put: async (key: string, value: Response) => void kept.set(key, value),
    }),
  } as unknown as CacheStorage;
  // Only the words "the detector" have the digest of the real one.
  spyOn(crypto.subtle, "digest").mockImplementation((async (name: string, data: ArrayBuffer) =>
    words(data) === "the detector" ? Uint8Array.from(Buffer.from(speech_detector.sha256, "hex")).buffer
      : real.digest.call(crypto.subtle, name, data)) as never);
});
afterEach(() => {
  globalThis.fetch = real.fetch;
  globalThis.caches = real.caches;
  crypto.subtle.digest = real.digest;
});

const setup = async () => words((await vadSetup(speech_burst, () => {})).vadModel);

test("the known detector is used and kept, with no word from the server about it", async () => {
  served = "the detector";
  expect(await setup()).toBe("the detector");
  expect(await setup()).toBe("the detector");
  expect(asked.filter((path) => path === "/api/vad/model")).toHaveLength(1);
});

test("another detector is refused, also when the server vouches for it", async () => {
  served = "another";
  await expect(setup()).rejects.toThrow();
  headers = { "X-Content-SHA256": Buffer.from(await real.digest.call(crypto.subtle, "SHA-256", bytes(served))).toString("hex") };
  await expect(setup()).rejects.toThrow();
  expect(kept.size).toBe(0);
});

test("a kept detector of an earlier version is replaced", async () => {
  served = "the detector";
  kept.set("/vad/silero_vad.onnx", new Response(bytes("an old one")));
  expect(await setup()).toBe("the detector");
  expect(words(await kept.get("/vad/silero_vad.onnx")!.arrayBuffer())).toBe("the detector");
});
