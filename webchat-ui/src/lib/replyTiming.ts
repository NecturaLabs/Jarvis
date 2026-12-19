import { formatDuration, replyLabels, type ReplyLanguage } from "@/lib/replyLanguage";

export function formatReplyTiming(elapsed: number | undefined, tps?: number, lang: ReplyLanguage = "en"): string {
  if (elapsed === undefined || elapsed < 0) return "";
  if (!Number.isSafeInteger(Math.round(elapsed * 100))) return "";

  const duration = replyLabels(lang).doneIn(formatDuration(elapsed, lang));
  if (tps === undefined || !Number.isFinite(tps) || tps <= 0) return duration;
  return `${duration} · ${tps >= 100 ? Math.round(tps) : tps.toFixed(1)}\u00a0TPS`;
}
