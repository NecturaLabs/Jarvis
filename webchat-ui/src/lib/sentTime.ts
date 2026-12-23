import * as React from "react";
import type { TimeFormat } from "@/types";

/** The clock the viewer chose in Settings; 12-hour unless they picked 24-hour. */
export const TimeFormatContext = React.createContext<TimeFormat>("12h");

/** A time of day in English: "6:45 AM", or "06:45" on a 24-hour clock. */
export function clockTime(at: Date, clock: TimeFormat): string {
  const day = clock === "24h";
  return at.toLocaleTimeString("en-US", {
    hour: day ? "2-digit" : "numeric", minute: "2-digit", hourCycle: day ? "h23" : "h12",
  });
}

/**
 * When a message was sent, in the viewer's own locale on the clock they chose: "6:45 AM" today,
 * "Yesterday 6:45 AM", then "Dec 7, 6:45 AM" (with the year once it is not this one). The clock is
 * always named, since a locale's own default ("4:54" in many) leaves morning and evening alike.
 */
export function sentTime(
  at: number,
  now: Date = new Date(),
  locale?: string,
  clock: TimeFormat = "12h",
): { short: string; full: string; iso: string } {
  const when = new Date(at);
  const hourCycle = clock === "24h" ? "h23" : "h12";
  const hour = clock === "24h" ? "2-digit" : "numeric";
  const time = new Intl.DateTimeFormat(locale, { hour, minute: "2-digit", hourCycle }).format(when);
  const yesterday = new Date(now);
  yesterday.setDate(now.getDate() - 1);
  let short: string;
  if (when.toDateString() === now.toDateString()) {
    short = time;
  } else if (when.toDateString() === yesterday.toDateString()) {
    const word = new Intl.RelativeTimeFormat(locale, { numeric: "auto" }).format(-1, "day");
    short = `${word.charAt(0).toLocaleUpperCase(locale)}${word.slice(1)} ${time}`;
  } else {
    short = new Intl.DateTimeFormat(locale, {
      month: "short",
      day: "numeric",
      ...(when.getFullYear() === now.getFullYear() ? {} : { year: "numeric" }),
      hour,
      minute: "2-digit",
      hourCycle,
    }).format(when);
  }
  const full = new Intl.DateTimeFormat(locale, { dateStyle: "full", timeStyle: "short", hourCycle }).format(when);
  return { short, full, iso: when.toISOString() };
}

/** When a message went out: also after a reload, when the page takes up a reply that is under way. */
export function messageSentAt(attach: { sent?: number; startedAt: number } | undefined, now = Date.now()): number {
  return attach ? attach.sent ?? attach.startedAt * 1000 : now;
}

/** One shared formatter per list, including compact views and refresh receipts. */
export function useWorkspaceTime(): { format: (at: number | Date) => string } {
  const clock = React.useContext(TimeFormatContext);
  return React.useMemo(() => ({ format: (at) => sentTime(Number(at), new Date(), undefined, clock).short }), [clock]);
}
