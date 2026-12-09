/** How long to wait before a running clock is redrawn: each second while it shows seconds, then every 15 s. */
export function tickDelay(ageSeconds: number): number {
  return Number.isFinite(ageSeconds) && ageSeconds >= 60 ? 15000 : 1000;
}
