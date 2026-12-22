import * as React from "react";

export type CopyState = "copied" | "failed" | null;

const SHOWN_MS = 2000;

/** Put `text` on the clipboard; false when the browser refuses or has no clipboard. */
export async function writeClipboard(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

/** What a copy button says: its own words, or for a moment how the copy went. */
export function copyLabel(state: CopyState, idle = "Copy"): string {
  return state === "copied" ? "Copied" : state === "failed" ? "Couldn’t copy" : idle;
}

/** Copy text and show how it went for two seconds. */
export function useCopy() {
  const [state, setState] = React.useState<CopyState>(null);
  const timer = React.useRef<number | undefined>(undefined);
  React.useEffect(() => () => window.clearTimeout(timer.current), []);
  const copy = React.useCallback(async (text: string) => {
    const copied = await writeClipboard(text);
    window.clearTimeout(timer.current);
    setState(copied ? "copied" : "failed");
    timer.current = window.setTimeout(() => setState(null), SHOWN_MS);
  }, []);
  return { state, copied: state === "copied", copy };
}
