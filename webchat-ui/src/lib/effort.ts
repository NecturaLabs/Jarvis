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

export const EFFORT_ABOUT: Record<EffortLevel, string> = {
  none: "Answers at once. Jarvis may still think harder on a hard request.",
  low: "Thinks briefly before each answer.",
  medium: "Thinks before each answer. Slower, steadier on harder requests.",
  high: "Thinks the longest before each answer. Slowest.",
};

export function isEffortLevel(value: unknown): value is EffortLevel {
  return typeof value === "string" && (EFFORT_LEVELS as readonly string[]).includes(value);
}

/** The effort a chat runs at: its own saved choice, else where new chats start. */
export function chatEffort(saved: unknown): EffortLevel {
  return isEffortLevel(saved) ? saved : DEFAULT_EFFORT;
}
