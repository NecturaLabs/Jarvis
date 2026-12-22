import { usage_tier } from "@contracts/choices.json";
import { valuesOf } from "@/lib/choices";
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

const tokens = new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 });

/** "320K", "1.2M" tokens. */
export function tokenWords(count: number): string {
  return tokens.format(count);
}

/** "512 MB", "1.5 GB": bytes as the transfer bars show them. */
export function byteWords(count: number): string {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = count;
  let unit = 0;
  while (value >= 1000 && unit < units.length - 1) {
    value /= 1000;
    unit += 1;
  }
  return `${unit === 0 ? value : value.toFixed(value < 10 ? 1 : 0)} ${units[unit]}`;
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

/** "Resets at 18:40, in 1 h 12 min", with the day first when it is not today; "" before it starts. */
export function resetWords(resets: number | null, nowSeconds: number, locale?: string, clock: TimeFormat = "12h"): string {
  if (resets === null || resets <= nowSeconds) return "";
  const at = new Date(resets * 1000);
  const today = new Date(nowSeconds * 1000).toDateString() === at.toDateString();
  const time = at.toLocaleTimeString(locale, {
    hour: clock === "24h" ? "2-digit" : "numeric", minute: "2-digit", hourCycle: clock === "24h" ? "h23" : "h12",
  });
  const day = today ? "" : `${at.toLocaleDateString(locale, { weekday: "short" })} `;
  return `Resets ${day}at ${time}, in ${waitWords(resets - nowSeconds)}`;
}

/** The words under a bar: "320K of 1M tokens" or "320K tokens, no limit". */
export function amountWords(window: UsageWindow, unit: "tokens" | "bytes"): string {
  const words = unit === "bytes" ? byteWords : (n: number) => `${tokenWords(n)}`;
  const suffix = unit === "tokens" ? " tokens" : "";
  if (window.limit === null) return `${words(window.used)}${suffix}, no limit`;
  return `${words(window.used)} of ${words(window.limit)}${suffix}`;
}
