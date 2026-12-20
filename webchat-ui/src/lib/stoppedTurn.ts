/** What the page does with a reply that did not finish. */
export type Ending = "keep-saved" | "keep" | "restore";

/**
 * A stopped turn the server saved stays on screen with its chat (`keep-saved`). A stop before any
 * output gives the words back to the box (`restore`). A reply that failed after steps keeps its
 * activity on screen (`keep`).
 */
export function endingOf({ stopped, saved, acted }: { stopped: boolean; saved: boolean; acted: boolean }): Ending {
  if (stopped) return saved ? "keep-saved" : "restore";
  return acted ? "keep" : "restore";
}


/** The committed text may include output that never reached a disconnected tab. */
export function stoppedText(draft: string, event: { recovered?: boolean; text?: string }): string {
  return event.recovered && typeof event.text === "string" ? event.text : draft;
}
