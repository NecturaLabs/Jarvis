import { usage_tier } from "@contracts/choices.json";
import { valuesOf } from "@/lib/choices";
import { clockTime } from "@/lib/sentTime";
import type { TimeFormat } from "@/types";
/** An account's usage limits (ADR 0060): the bars on the Usage section and the owner's Accounts page. */

export type UsageWindow = { used: number; limit: number | null; resets: number | null };

export type Usage = {
  tier: string;
  paused: boolean;
  five_hours: UsageWindow;
  week: UsageWindow;
  /** Bytes moved this hour, when the server counts them: into the workspace, and out of it. */
  upload?: UsageWindow;
  download?: UsageWindow;
};

export type AccountRow = {
  profile: string;
  label: string;
  provider: string;
  avatar: string;
  owner: boolean;
  usage: Usage;
  last_active: number | null;
  computers: { id: string; name: string; system: string; version: string; seen: number }[];
};

export type Change = { at: number; profile: string; actor: string; what: string };

export const TIERS = valuesOf(usage_tier);

/** A number with that many decimals. An exact half goes to the even digit, as in the terminal client. */
function rounded(value: number, digits: number): string {
  const scaled = value * 10 ** digits;
  const half = scaled % 1 === 0.5 && Number.isInteger(value * 2 ** (digits + 1));
  return half ? ((2 * Math.round(scaled / 2)) / 10 ** digits).toFixed(digits) : value.toFixed(digits);
}

/** A count of tokens, as the terminal client words it: "842", "12.3k", "1.20M". */
export function tokenWords(count: number): string {
  if (count >= 1e6) return `${rounded(count / 1e6, 2)}M`;
  return count >= 1e3 ? `${rounded(count / 1e3, 1)}k` : String(count);
}

/** A number of bytes, as the terminal client words it: "512 B", "16.8 MB", "5.37 GB". */
export function byteWords(count: number): string {
  if (count >= 1e9) return `${rounded(count / 1e9, 2)} GB`;
  if (count >= 1e6) return `${rounded(count / 1e6, 1)} MB`;
  return count >= 1e3 ? `${rounded(count / 1e3, 1)} KB` : `${count} B`;
}

/** How much of a window's limit is used: "<1%", "33%", "120%". */
export function usedWords({ used, limit }: Pick<UsageWindow, "used" | "limit">): string {
  const percent = limit ? 100 * (used / limit) : 0;
  return percent > 0 && percent < 1 ? "<1%" : `${rounded(percent, 0)}%`;
}

/** How full a window is, 0 to 1; 0 with no limit. */
export function share(window: UsageWindow): number {
  if (window.limit === null || window.limit <= 0) return 0;
  return Math.min(1, window.used / window.limit);
}

/** A wait as "3 d 4 h", "1 h 12 min" or "5 min", as the server words it. */
export function waitWords(seconds: number): string {
  let minutes = Math.max(1, Math.ceil(seconds / 60));
  const days = Math.floor(minutes / 1440);
  minutes -= days * 1440;
  const hours = Math.floor(minutes / 60);
  minutes -= hours * 60;
  if (days) return hours ? `${days} d ${hours} h` : `${days} d`;
  if (hours) return minutes ? `${hours} h ${minutes} min` : `${hours} h`;
  return `${minutes} min`;
}

/** When a window starts again: "18:40", "Tue 6:40 PM" within a week, "2026-12-08 12:00 PM" later. */
export function resetTime(resets: number, nowSeconds: number, clock: TimeFormat = "12h"): string {
  const at = new Date(resets * 1000);
  const now = new Date(nowSeconds * 1000);
  const time = clockTime(at, clock);
  const day = (date: Date) => Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()) / 86_400_000;
  const days = day(at) - day(now);
  if (days === 0) return time;
  if (days > 0 && days < 7) return `${at.toLocaleDateString("en-US", { weekday: "short" })} ${time}`;
  return `${new Date(day(at) * 86_400_000).toISOString().slice(0, 10)} ${time}`;
}

/** "Resets 18:40, in 1 h 12 min", with the day first when it is not today; "" before it starts. */
export function resetWords(resets: number | null, nowSeconds: number, clock: TimeFormat = "12h"): string {
  if (resets === null || resets <= nowSeconds) return "";
  return `Resets ${resetTime(resets, nowSeconds, clock)}, in ${waitWords(resets - nowSeconds)}`;
}

/** The words under a bar: "320.0k of 1.00M tokens" or "320.0k tokens, no limit". */
export function amountWords(window: UsageWindow, unit: "tokens" | "bytes"): string {
  const words = unit === "bytes" ? byteWords : tokenWords;
  const suffix = unit === "tokens" ? " tokens" : "";
  if (window.limit === null) return `${words(window.used)}${suffix}, no limit`;
  return `${words(window.used)} of ${words(window.limit)}${suffix}`;
}
