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
