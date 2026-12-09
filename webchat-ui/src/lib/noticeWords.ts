import { clipWords } from "@/lib/queueEdit";

/** Said when the reply could not take a steer (its answer had begun, or it was ending): it is queued. */
export const STEER_QUEUED = "This reply can't take it now. Your message goes next.";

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
