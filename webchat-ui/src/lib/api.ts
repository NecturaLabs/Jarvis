import { picture_type } from "@contracts/choices.json";
import { service } from "@contracts/texts.json";
import { audio, message, personality, picture } from "@contracts/limits.json";
import { BusyChatError, isUnavailable, MAINTENANCE, ServiceUnavailableError } from "@/lib/connection";

export const API =
  (typeof document !== "undefined"
    ? document.querySelector<HTMLMetaElement>('meta[name="jarvis-api"]')?.content
    : "") || "";
export const PAGE_BUILD =
  (typeof document !== "undefined"
    ? document.querySelector<HTMLMetaElement>('meta[name="jarvis-build"]')?.content
    : "") || "";

export const NBSP = "\u00a0";
export const MAX_RECORDING_S = audio.recording_s;
export const MAX_MESSAGE_LEN = message.characters;
export const MAX_PERSONALITY_LEN = personality.characters;
export const MAX_IMAGES = picture.per_message;
export const MAX_IMAGE_BYTES = picture.bytes;
export const ALLOWED_IMAGE_TYPES = new Set(Object.keys(picture_type));

export class SessionEndedError extends Error {}

/** The server has no such thing (404): a chat link to a deleted or unknown chat, for one. */
export class NotFoundError extends Error {}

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
      throw new SessionEndedError(service.terms_first);
    }
  }
  if (isUnavailable(response.status)) throw new ServiceUnavailableError(MAINTENANCE);
  if (!response.ok) {
    const err = (await response.json().catch(() => ({}))) as { error?: string; busy_chat?: unknown };
    const message = err.error || "Jarvis couldn’t complete the request. Try again.";
    if (typeof err.busy_chat === "string" && err.busy_chat) throw new BusyChatError(message, err.busy_chat);
    if (response.status === 404) throw new NotFoundError(message);
    throw new Error(message);
  }
  return response;
}

export { readReplyStream } from "@/lib/replyStream";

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

const diskUnits = [
  { scale: 1, unit: "B" },
  { scale: 1e3, unit: "KB" },
  { scale: 1e6, unit: "MB" },
  { scale: 1e9, unit: "GB" },
] as const;

function diskUnit(bytes: number) {
  return diskUnits.findLast(({ scale }) => bytes >= scale) ?? diskUnits[0];
}

function diskAmount(bytes: number, { scale, unit }: (typeof diskUnits)[number]): string {
  const value = bytes / scale;
  const rounded = value > 0 && value < 0.1 ? "<0.1" : (Number(value.toFixed(scale === 1 ? 0 : 1))).toString();
  return `${rounded}${NBSP}${unit}`;
}

export function formatDiskSize(bytes: number): string {
  return diskAmount(bytes, diskUnit(bytes));
}

export function formatDiskQuota(used: number, total: number, separator = " / "): string {
  const unit = diskUnit(Math.max(used, total));
  return `${diskAmount(used, unit)}${separator}${diskAmount(total, unit)}`;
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
