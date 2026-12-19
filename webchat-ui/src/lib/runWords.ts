/**
 * The words the page uses for a run: what it waits for, how long it has worked, what waits in the
 * composer. Plain functions, so the wording is tested and the server's line and the composer's
 * queue never share a phrase.
 */

/** How long a run has worked, as a person would say it: "35 s", "42 min", "1 h 5 min". */
export function elapsedWords(seconds: number): string {
  const total = Number.isFinite(seconds) && seconds > 0 ? Math.floor(seconds) : 0;
  if (total < 60) return `${total} s`;
  const minutes = Math.floor(total / 60);
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return rest ? `${hours} h ${rest} min` : `${hours} h`;
}

/**
 * What a request that has not had its first model turn waits for. `place` is 1 for next in line;
 * the extra words come only when more than one request is ahead.
 */
export function waitingLine(place: number): string {
  const ahead = Number.isInteger(place) && place > 1 ? place - 1 : 0;
  const base = "Waiting for the model: Jarvis is finishing a step for someone else";
  return ahead > 1 ? `${base}. ${ahead} requests ahead, each waits one step` : base;
}

/** The note on a working line while the model is busy between a running request's own calls. */
export const MODEL_BUSY_NOTE = "(model busy, a moment)";

/** How long the wait must last before the working line says the model is busy. */
export const MODEL_BUSY_AFTER_MS = 2000;

export function queueHeading(): string {
  return "Your next messages";
}

/** The composer queue's line: when its messages send. */
export function queueLine({ workedSeconds, elsewhere }: { workedSeconds?: number; elsewhere?: string }): string {
  if (elsewhere !== undefined) return `Sends when Jarvis finishes in ${elsewhere || "the other chat"}`;
  return workedSeconds !== undefined && workedSeconds >= 60
    ? `Sends when Jarvis finishes, working ${elapsedWords(workedSeconds)}`
    : "Sends when Jarvis finishes";
}

/** The queue's line after a reply failed: the server holds the messages until one is sent. */
export function pausedLine(): string {
  return "Paused: the last reply failed";
}

/** What another chat of the profile is doing, said before anything is sent from this one. */
export function otherRunLine(title: string, workedSeconds: number): string {
  return `Jarvis is working in ${title.trim() || "another chat"}, ${elapsedWords(workedSeconds)}`;
}

/** The meter's share of the window, and how close to full it is. */
export function contextFigure(state: { used: number; window: number }): { pct: number; level: "" | "warn" | "high" } {
  const pct = state.window > 0 ? Math.min(100, Math.round((state.used / state.window) * 100)) : 0;
  return { pct, level: pct >= 90 ? "high" : pct >= 75 ? "warn" : "" };
}

export type Unread = "" | "replied" | "stopped" | "failed";

const ENDED: Record<Exclude<Unread, "">, string> = { replied: "Done", stopped: "Stopped", failed: "Ended" };

/** The browser tab's title: the stage while a run works, and how it ended when nobody was looking. */
export function tabTitle({ base, stage, busy, unread }: {
  base: string; stage: string; busy: boolean; unread: Unread;
}): string {
  if (busy) return `${stage} · ${base}`;
  if (unread) return `● ${ENDED[unread]} · ${base}`;
  return base;
}

/** A token count short enough for a line: "950", "9.4k", "118k". */
export function shortTokens(count: number): string {
  if (count < 1000) return String(count);
  return count < 10000 ? `${(count / 1000).toFixed(1)}k` : `${Math.round(count / 1000)}k`;
}
