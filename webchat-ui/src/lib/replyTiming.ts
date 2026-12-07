export function formatReplyTiming(elapsed: number | undefined, tps?: number): string {
  if (elapsed === undefined || elapsed < 0) return "";
  const total = Math.round(elapsed * 100);
  if (!Number.isSafeInteger(total)) return "";

  const minutes = Math.floor(total / 6000);
  const seconds = (total % 6000) / 100;
  const compact = minutes ? `${minutes}m ${seconds < 10 ? "0" : ""}${seconds}s` : `${seconds}s`;
  const duration = `Done in ${compact}`;
  if (tps === undefined || !Number.isFinite(tps) || tps <= 0) return duration;
  return `${duration} · ${tps >= 100 ? Math.round(tps) : tps.toFixed(1)}\u00a0TPS`;
}
