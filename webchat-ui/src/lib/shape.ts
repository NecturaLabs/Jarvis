import type { ActiveView, Profile } from "@/types";

/** What the app looked like last time, so a refresh can draw its frame before the server answers:
    which pages there are and how many rows each list had. No names, titles or other words are kept. */
export interface Shape extends Pick<Profile, "owner" | "local" | "sandbox" | "speech" | "hands_free" | "vision"> {
  installer?: boolean;
  chats?: number;
  rows?: Partial<Record<ActiveView, number>>;
}

const KEY = "jarvis.shape";
const count = (value: unknown, most: number) => typeof value === "number" && value >= 0 ? Math.min(Math.floor(value), most) : undefined;

export function readShape(): Shape | null {
  try {
    const kept = JSON.parse(localStorage.getItem(KEY) ?? "null") as Shape | null;
    if (!kept || typeof kept !== "object") return null;
    const rows = Object.fromEntries(Object.entries(kept.rows ?? {}).map(([view, n]) => [view, count(n, 12)]));
    return { owner: kept.owner === true, local: kept.local === true, sandbox: kept.sandbox === true, speech: kept.speech === true,
      hands_free: kept.hands_free === true, vision: kept.vision === true, installer: kept.installer === true, chats: count(kept.chats, 24), rows };
  } catch { return null; }
}

export function keepShape(change: Shape | null) {
  try {
    if (!change) localStorage.removeItem(KEY);
    else {
      const kept = readShape();
      localStorage.setItem(KEY, JSON.stringify({ ...kept, ...change, rows: { ...kept?.rows, ...change.rows } }));
    }
  } catch { /* Without storage a refresh draws a plain frame. */ }
}

/** How many placeholder rows a page's list gets: as many as it had, or a few. One that was empty gets none. */
export const rowsOf = (view: ActiveView, otherwise: number) => readShape()?.rows?.[view] ?? otherwise;
