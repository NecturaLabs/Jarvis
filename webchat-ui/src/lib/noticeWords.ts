import { clipWords } from "@/lib/queueEdit";

/** Said when the reply could not take a steer (its answer had begun, or it was ending): it is queued. */
export const STEER_QUEUED = "Jarvis is finishing its reply. Your message goes next.";

/** Said when a steer reached a reply that was ending and its words went back to the box. */
export const STEER_BACK = "Jarvis is finishing its reply. Your message is back in the box.";

/**
 * Whether a stop's notice takes the line. One with words always does; an empty one only clears an
 * earlier stop's words, never another notice (a removed message's Undo).
 */
export function stopTakesLine(current: string | undefined, next: string): boolean {
  return next !== "" || (current ?? "").startsWith("Stopped");
}

/** Said when a stop never reached the server: the reply goes on. */
export const STOP_FAILED = "Could not stop the reply. It is still running: press Stop again.";

/** Said when words could not leave the page (queue, steer): they are still in the box. */
export const NO_CONNECTION_WORDS = "No connection. Your message is still in the box.";

/** Said when the reply a message started was cut off by the connection. */
export const CONNECTION_LOST = "The connection to Jarvis was lost. Try again.";

/** Said when a change to the waiting messages (remove, edit, send now) did not reach the server. */
export const NO_CONNECTION_QUEUE = "No connection. Your waiting messages are unchanged.";

/** How long the notice line stays, unless a control in it has the pointer or focus. */
export const NOTICE_MS = 6000;

export type StopNext = "none" | "same" | { title: string };

/**
 * The notice after a stop. A stop starts the chat's next queued message, or another chat's (ADR 0055),
 * so the line says so; one that stopped before any output says the message is back in the box. A plain
 * stop with nothing next says nothing: the conversation shows "Stopped".
 */
export function stoppedNotice({ restored, next }: { restored: boolean; next: StopNext }): string {
  const lead = restored ? "Stopped before Jarvis wrote anything. Your message is back in the box." : "Stopped.";
  if (next === "same") return `${lead} Sending your next message.`;
  if (next !== "none") return `${lead} Jarvis is now working in ${next.title.trim() || "another chat"}.`;
  return restored ? lead : "";
}

/**
 * What a stop that started no message in its own chat handed over to, once the server runs something
 * else: another chat's message (named), or the open chat's own, which is simply the next one sent.
 * `null` when no other run began.
 */
export function handoffNext({ run, ended, open, title }: {
  run: string | undefined; ended: string; open: string | undefined; title: string;
}): StopNext | null {
  if (run === undefined || run === ended) return null;
  return run === open ? "same" : { title };
}

/** The notice after Remove, which offers Undo. */
export function removedNotice(text: string): string {
  return `Removed: ${clipWords(text, 40)}`;
}

export interface ComposerSend {
  label: string;
  aria: string;
  hint: string;
  /** Whether the words wait in the queue: Jarvis works in another chat, so nothing can join its reply. */
  queues: boolean;
}

/** What the composer's send control and hint say: "Queue" while Jarvis works in another chat. */
export function composerSend(elsewhere: string | undefined): ComposerSend {
  if (elsewhere === undefined) return { label: "Send", aria: "Send message", hint: "send", queues: false };
  return {
    label: "Queue",
    aria: `Queue message for after Jarvis finishes in ${elsewhere.trim() || "the other chat"}`,
    hint: "queue",
    queues: true,
  };
}
