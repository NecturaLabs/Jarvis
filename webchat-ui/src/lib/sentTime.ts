/**
 * When a message was sent, in the viewer's own locale and clock: "6:45 AM" today,
 * "Yesterday 6:45 AM", then "Dec 7, 6:45 AM" (with the year once it is not this one).
 */
export function sentTime(at: number, now: Date = new Date(), locale?: string): { short: string; full: string; iso: string } {
  const when = new Date(at);
  const time = new Intl.DateTimeFormat(locale, { hour: "numeric", minute: "2-digit" }).format(when);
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
      hour: "numeric",
      minute: "2-digit",
    }).format(when);
  }
  const full = new Intl.DateTimeFormat(locale, { dateStyle: "full", timeStyle: "short" }).format(when);
  return { short, full, iso: when.toISOString() };
}
