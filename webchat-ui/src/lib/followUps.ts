import type { QueuedMessage, SteerNote } from "@/types";

/** Mark the first `count` steers as taken by the running request (they are taken in order). */
export function markSteersTaken(steers: SteerNote[], count: number): SteerNote[] {
  if (!Number.isInteger(count) || count <= 0) return steers;
  return steers.map((steer, i) => (i < count && !steer.taken ? { ...steer, taken: true } : steer));
}

/** Split a finished request's steers into the ones it took and the words it never read. */
export function settleSteers(steers: SteerNote[]): { taken: SteerNote[]; left: string[] } {
  return {
    taken: steers.filter((steer) => steer.taken),
    left: steers.filter((steer) => !steer.taken).map((steer) => steer.text),
  };
}

let nextQueued = 0;

/** A message to wait in the queue: it belongs to `chat` (none: a new chat), where it will send. */
export function queuedMessage(text: string, chat?: string, blocked = false): QueuedMessage {
  nextQueued += 1;
  return {
    id: `q-${Date.now().toString(36)}-${nextQueued}`,
    text,
    ...(chat ? { chat } : {}),
    ...(blocked ? { blocked: true } : {}),
  };
}

/** Put words the running request never read at the front of the queue, keeping their order. */
export function requeueFirst(queue: QueuedMessage[], texts: string[], chat?: string): QueuedMessage[] {
  return [...texts.map((text) => queuedMessage(text, chat)), ...queue];
}

/** The messages queued for `chat`, in order: the queue shows and sends only these in a chat. */
export function queueOf(queue: QueuedMessage[], chat: string | undefined): QueuedMessage[] {
  return queue.filter((item) => (item.chat ?? "") === (chat ?? ""));
}

/**
 * The message that sends when a run ends while `chat` is open and no run is left: the first one
 * queued there because another chat's run held it.
 */
export function nextBlocked(queue: QueuedMessage[], chat: string | undefined): QueuedMessage | undefined {
  return queueOf(queue, chat).find((item) => item.blocked);
}
