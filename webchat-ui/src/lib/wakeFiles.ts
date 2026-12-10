import { call } from "@/lib/api";
import type { WakeSetup } from "@/wakeWorker";

/** A wake word the page can listen for (`GET /api/wake`). */
export interface WakeWord {
  phrase: string;
  threshold: number;
  sha256: string;
  bytes: number;
  parts: number;
}

const KEPT = "jarvis-wake-words";
const AT_ONCE = 6; // a slow connection carries several parts faster than one

/** The wake words this Jarvis listens for. */
export async function wakeWords(): Promise<WakeWord[]> {
  const answer = await call("/api/wake");
  if (!answer.ok) throw new Error("wake words");
  return ((await answer.json()) as { models: WakeWord[] }).models;
}

/**
 * Everything the wake word's worker needs. Models are fetched once and kept by their hash; `onShare`
 * is told how much of it is here, from 0 to 1.
 */
export async function wakeSetup(words: WakeWord[], onShare: (share: number) => void): Promise<WakeSetup> {
  const kept = await caches.open(KEPT).catch(() => null); // private windows may refuse it
  const keyOf = ({ sha256 }: WakeWord) => `/wake/${sha256}`;
  for (const old of (await kept?.keys()) ?? []) {
    if (!words.some((word) => old.url.endsWith(keyOf(word)))) await kept?.delete(old);
  }
  const jobs: (() => Promise<void>)[] = [];
  let done = 0;
  const models = await Promise.all(words.map(async (word) => {
    const stored = await (await kept?.match(keyOf(word)))?.arrayBuffer();
    const parts: ArrayBuffer[] = stored ? [stored] : [];
    for (let number = 0; number < (stored ? 0 : word.parts); number++) {
      jobs.push(async () => {
        parts[number] = await bytes(call(`/api/wake/model?id=${word.sha256}&part=${number}`));
      });
    }
    return { word, parts, stored: Boolean(stored) };
  }));
  let engine = new ArrayBuffer(0);
  jobs.push(async () => {
    engine = await bytes(fetch("/wake-engine.wasm.gz"));
  });
  const all = jobs.length;
  await Promise.all(Array.from({ length: AT_ONCE }, async () => {
    for (let job = jobs.shift(); job; job = jobs.shift()) {
      await job();
      onShare(++done / all);
    }
  }));
  return {
    engine,
    models: await Promise.all(models.map(async ({ word, parts, stored }) => {
      const data = await new Blob(parts).arrayBuffer();
      if (!stored) {
        if ((await hashOf(data)) !== word.sha256) throw new Error("wake word changed on the way");
        await kept?.put(keyOf(word), new Response(data)).catch(() => {}); // no room: fetched again next time
      }
      return { threshold: word.threshold, data };
    })),
  };
}

async function bytes(answer: Promise<Response>): Promise<ArrayBuffer> {
  const response = await answer;
  if (!response.ok) throw new Error(`wake word file: ${response.status}`);
  return response.arrayBuffer();
}

async function hashOf(data: ArrayBuffer): Promise<string> {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", data));
  return Array.from(digest, (byte) => byte.toString(16).padStart(2, "0")).join("");
}
