import type { SteerNote } from "@/types";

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

/** A snapshot replaces only the unread inbox. Accepted notes already belong to the request. */
export function pendingSteers(current: SteerNote[], items: {id: string; text: string}[]): SteerNote[] {
  const taken = current.filter(note => note.taken);
  const ids = new Set(taken.map(note => note.id));
  for (const item of items) {
    if (!item.id || ids.has(item.id)) continue;
    ids.add(item.id);
    taken.push({ id: item.id, text: item.text, taken: false });
  }
  return taken;
}
