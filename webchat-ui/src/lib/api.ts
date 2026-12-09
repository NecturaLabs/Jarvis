import { isUnavailable, MAINTENANCE, ServiceUnavailableError } from "@/lib/connection";
import type { StreamEvent } from "@/types";

export const API =
  document.querySelector<HTMLMetaElement>('meta[name="jarvis-api"]')?.content || "";
export const PAGE_BUILD =
  document.querySelector<HTMLMetaElement>('meta[name="jarvis-build"]')?.content || "";

export const NBSP = "\u00a0";
export const MAX_RECORDING_S = 60;
export const MAX_MESSAGE_LEN = 10000;
export const MAX_PERSONALITY_LEN = 4000;
export const MAX_IMAGES = 4;
export const MAX_IMAGE_BYTES = 10 * 1024 * 1024;
export const ALLOWED_IMAGE_TYPES = new Set([
  "image/png",
  "image/jpeg",
  "image/webp",
  "image/gif",
  "image/bmp",
]);
const RATE = 16000;

export class SessionEndedError extends Error {}

export async function call(path: string, options: RequestInit = {}): Promise<Response> {
  try {
    return await fetch(API + path, { ...options, credentials: "include" });
  } catch (error) {
    // The browser could not reach the API at all: say so plainly, not the browser's words.
    if (error instanceof TypeError) throw new ServiceUnavailableError(MAINTENANCE, { cause: error });
    throw error;
  }
}

export async function apiFetch(
  path: string,
  body: unknown | undefined,
  onAuthReset: () => Promise<void>,
  signal?: AbortSignal,
): Promise<Response> {
  const options: RequestInit =
    body === undefined
      ? { signal }
      : {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
          signal,
        };
  const response = await call(path, options);
  if (response.status === 401) {
    await onAuthReset();
    throw new SessionEndedError("Sign in to Jarvis first.");
  }
  if (response.status === 403) {
    const err = (await response.clone().json().catch(() => ({}))) as { terms?: boolean };
    if (err.terms) {
      await onAuthReset();
      throw new SessionEndedError("Accept the terms of use first.");
    }
  }
  if (isUnavailable(response.status)) throw new ServiceUnavailableError(MAINTENANCE);
  if (!response.ok) {
    const err = (await response.json().catch(() => ({}))) as { error?: string };
    throw new Error(err.error || "Jarvis couldn’t complete the request. Try again.");
  }
  return response;
}

export async function readReplyStream(
  response: Response,
  onEvent: (event: StreamEvent) => void,
): Promise<void> {
  if (!response.body) throw new Error("This browser couldn’t open the reply.");
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let pending = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      pending += value;
      const lines = pending.split("\n");
      pending = lines.pop() ?? "";
      for (const line of lines) {
        if (line) onEvent(JSON.parse(line) as StreamEvent);
      }
    }
  } finally {
    await reader.cancel();
    reader.releaseLock();
  }
}

/* --- Formatting helpers -------------------------------------------------------------- */

export const numberFormat = new Intl.NumberFormat();

export function formatTokens(n: number): string {
  if (n < 1000) return String(n);
  if (n < 10000) return `${(n / 1000).toFixed(1)}k`;
  return `${Math.round(n / 1000)}k`;
}

export function formatRate(tps: number): string {
  return `${tps >= 100 ? Math.round(tps) : tps.toFixed(1)}${NBSP}tok/s`;
}

export function formatSeconds(value: number): string {
  return value < 10 ? `${value.toFixed(1)}${NBSP}s` : `${Math.round(value)}${NBSP}s`;
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes}${NBSP}B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)}${NBSP}KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)}${NBSP}MB`;
}

export function formatDiskSize(bytes: number): string {
  return bytes >= 1e9
    ? `${(bytes / 1e9).toFixed(1)}${NBSP}GB`
    : `${Math.round(bytes / 1e6)}${NBSP}MB`;
}

export function formatGiB(bytes: number): string {
  return `${(bytes / 1024 ** 3).toFixed(1)}${NBSP}GB`;
}

export function describeTimings(t: {
  waited_s: number;
  model_wait_s: number;
  reply_s: number;
  tps?: number;
}): string {
  const parts: string[] = [];
  if (t.waited_s >= 0.5) parts.push(`waited ${formatSeconds(t.waited_s)} in line`);
  if (t.model_wait_s >= 0.5) parts.push(`${formatSeconds(t.model_wait_s)} for the model`);
  parts.push(`answered in ${formatSeconds(t.reply_s)}`);
  if (typeof t.tps === "number" && t.tps > 0) parts.push(`at ${formatRate(t.tps)}`);
  return parts.join(", ").replace(/^./, (c) => c.toUpperCase()) + ".";
}

/* --- WAV Microphone Recorder --------------------------------------------------------- */

export function writeWav(samples: Float32Array): Blob {
  const view = new DataView(new ArrayBuffer(44 + samples.length * 2));
  const word = (at: number, value: string) => {
    for (let i = 0; i < 4; i++) view.setUint8(at + i, value.charCodeAt(i));
  };
  word(0, "RIFF");
  view.setUint32(4, 36 + samples.length * 2, true);
  word(8, "WAVE");
  word(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, RATE, true);
  view.setUint32(28, RATE * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  word(36, "data");
  view.setUint32(40, samples.length * 2, true);
  samples.forEach((value, i) => {
    view.setInt16(44 + i * 2, Math.max(-1, Math.min(1, value)) * 0x7fff, true);
  });
  return new Blob([view], { type: "audio/wav" });
}

export async function resampleChunks(chunks: Float32Array[], rate: number): Promise<Float32Array> {
  const length = chunks.reduce((sum, chunk) => sum + chunk.length, 0);
  const source = new Float32Array(length);
  let at = 0;
  for (const chunk of chunks) {
    source.set(chunk, at);
    at += chunk.length;
  }
  if (rate === RATE) return source;
  const offline = new OfflineAudioContext(1, Math.ceil((length * RATE) / rate), RATE);
  const buffer = offline.createBuffer(1, length, rate);
  buffer.copyToChannel(source, 0);
  const node = offline.createBufferSource();
  node.buffer = buffer;
  node.connect(offline.destination);
  node.start();
  return (await offline.startRendering()).getChannelData(0);
}
