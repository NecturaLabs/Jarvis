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

function count(n: number): string {
  return n ? `${n} waiting.` : "Nothing is waiting.";
}

/** What the queue says to a screen reader when its messages change; "" when nothing did. */
export function queueAnnouncement(prev: readonly QueueItem[], next: readonly QueueItem[], intent: QueueIntent): string {
  const had = new Set(prev.map((item) => item.id));
  const has = new Set(next.map((item) => item.id));
  const added = next.find((item) => !had.has(item.id));
  if (added) return `Queued: ${clipWords(added.text, 60)}. ${count(next.length)}`;
  if (prev.some((item) => !has.has(item.id))) {
    if (intent === "send") return `Sent now. ${count(next.length)}`;
    if (intent === "remove") return `Removed. ${count(next.length)}`;
    return `A waiting message was sent or removed. ${count(next.length)}`;
  }
  const edited = next.findIndex((item) => prev.find((old) => old.id === item.id)?.text !== item.text);
  if (edited >= 0 && next.length === prev.length) return `Message ${edited + 1} edited.`;
  return "";
}
