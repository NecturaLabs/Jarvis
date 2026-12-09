import type { EffortLevel } from "@/types";

/** Least to most thinking, as the server's `chat.thinking` takes them. */
export const EFFORT_LEVELS: readonly EffortLevel[] = ["none", "low", "medium", "high"];

/**
 * Where a new chat starts. Chosen by measurement on the running model (docs/models.md, "Thinking
 * in the web chat", 2026-12-08); each chat then keeps its own choice.
 */
export const DEFAULT_EFFORT: EffortLevel = "low";

export const EFFORT_LABELS: Record<EffortLevel, string> = {
  none: "Off",
  low: "Low",
  medium: "Medium",
  high: "High",
};

/** One line each in the effort panel, so its height stays put as the level changes. */
export const EFFORT_ABOUT: Record<EffortLevel, string> = {
  none: "Answers at once, thinks only if needed.",
  low: "Thinks briefly before each answer.",
  medium: "Thinks longer, steadier on hard requests.",
  high: "Thinks the longest. Slowest to answer.",
};

export function isEffortLevel(value: unknown): value is EffortLevel {
  return typeof value === "string" && (EFFORT_LEVELS as readonly string[]).includes(value);
}

/** The effort a chat runs at: its own saved choice, else where new chats start. */
export function chatEffort(saved: unknown): EffortLevel {
  return isEffortLevel(saved) ? saved : DEFAULT_EFFORT;
}

/**
 * Keep each chat's effort with at most one save in flight per chat. Dragging the slider passes
 * through several levels; a save per step could land out of order and keep one the owner moved
 * past, so steps made while a save runs collapse into the latest, sent when it ends.
 */
export function latestEffortSaver(
  save: (chat: string, level: EffortLevel) => Promise<void>,
  onError: (err: unknown) => void = () => {},
): (chat: string, level: EffortLevel) => void {
  const running = new Set<string>();
  const waiting = new Map<string, EffortLevel>();
  const send = (chat: string, level: EffortLevel) => {
    running.add(chat);
    save(chat, level)
      .catch(onError)
      .finally(() => {
        running.delete(chat);
        const next = waiting.get(chat);
        if (next === undefined) return;
        waiting.delete(chat);
        send(chat, next);
      });
  };
  return (chat, level) => {
    if (running.has(chat)) waiting.set(chat, level);
    else send(chat, level);
  };
}
