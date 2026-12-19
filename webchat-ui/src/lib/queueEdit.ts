import type { QueueItem } from "@/types";

export type EditTrigger = "enter" | "escape" | "blur";
export type EditOutcome = "save" | "cancel" | "stay";

/**
 * What happens to a queued message being edited in its row. Enter saves changed words (empty words
 * keep the field open: Remove is how a message goes); Esc cancels; leaving the field saves what was
 * typed, so typing is never lost, and reverts an empty or unchanged field.
 */
export function editOutcome(trigger: EditTrigger, draft: string, original: string): EditOutcome {
  if (trigger === "escape") return "cancel";
  const words = draft.trim();
  if (!words) return trigger === "enter" ? "stay" : "cancel";
  return words === original.trim() ? "cancel" : "save";
}

/**
 * Where focus goes once the row `gone` leaves the queue `ids`: the same button of the next row, else
 * of the previous one, else the composer.
 */
export function focusAfter(ids: readonly string[], gone: string): { id: string } | "composer" {
  const at = ids.indexOf(gone);
  if (at < 0) return "composer";
  const target = ids[at + 1] ?? ids[at - 1];
  return target === undefined ? "composer" : { id: target };
}

/** A queued message's words as a short quote. */
export function clipWords(text: string, max: number): string {
  const words = text.replace(/\s+/g, " ").trim();
  return words.length > max ? `${words.slice(0, max - 1).trimEnd()}…` : words;
}

export type QueueIntent = "" | "remove" | "send" | "edit";

/** A queued message's words as a quote that ends a sentence: no second full stop after its own. */
function quote(text: string): string {
  const words = clipWords(text, 60);
  return /[.!?…]$/.test(words) ? words : `${words}.`;
}

function count(n: number): string {
  return n ? `${n} waiting.` : "Nothing is waiting.";
}

/**
 * What the queue says to a screen reader when its messages change; "" when nothing did. A message
 * that left by itself (no Remove or Send now of ours) is said so by `leftLine`, unless a reply that
 * runs shows it was started (`startedLine`).
 */
export function queueAnnouncement(prev: readonly QueueItem[], next: readonly QueueItem[], intent: QueueIntent): string {
  const had = new Set(prev.map((item) => item.id));
  const has = new Set(next.map((item) => item.id));
  const added = next.find((item) => !had.has(item.id));
  if (added) return `Queued: ${quote(added.text)} ${count(next.length)}`;
  if (prev.some((item) => !has.has(item.id))) {
    if (intent === "send") return `Sent now. ${count(next.length)}`;
    if (intent === "remove") return `Removed. ${count(next.length)}`;
    return leftLine(next.length);
  }
  // A steer the reply could not take: the server puts the same message first in the queue again.
  if (intent === "send" && next.length === prev.length && next.some((item, i) => item.id !== prev[i]!.id)) {
    return `Moved to next. ${count(next.length)}`;
  }
  const edited = next.findIndex((item) => prev.find((old) => old.id === item.id)?.text !== item.text);
  if (edited >= 0 && next.length === prev.length) return `Message ${edited + 1} edited.`;
  return "";
}

/** The queue's front message when it left by itself: not removed or sent by us, and nothing took its place. */
export function leftAlone(prev: readonly QueueItem[], next: readonly QueueItem[], intent: QueueIntent): QueueItem | undefined {
  const front = prev[0];
  if (!front || intent !== "" || next.some((item) => item.id === front.id)) return undefined;
  const had = new Set(prev.map((item) => item.id));
  return next.some((item) => !had.has(item.id)) ? undefined : front;
}

/** What is said of a message that left the queue without our doing, `left` still waiting. */
export function leftLine(left: number): string {
  return `A waiting message was sent or removed. ${count(left)}`;
}

/** What is said once the reply that runs is that message: the server started it. */
export function startedLine(text: string, left: number): string {
  return `Sending: ${quote(text)} ${count(left)}`;
}
