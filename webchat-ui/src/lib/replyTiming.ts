import type { StepItem } from "@/types";
import { formatDuration, replyLabels, type ReplyLanguage } from "@/lib/replyLanguage";

export function replyRate(tps?: number): string {
  if (tps === undefined || !Number.isFinite(tps) || tps <= 0) return "";
  return `${Math.max(1, Math.round(tps))}\u00a0TPS`;
}

/** How long a reply took, in whole seconds and at least one, as the terminal client counts it. */
export function replyDuration(seconds: number, lang: ReplyLanguage): string {
  return formatDuration(Math.max(1, Math.round(seconds)), lang);
}

export function formatReplyTiming(elapsed: number | undefined, tps?: number, lang: ReplyLanguage = "en"): string {
  if (elapsed === undefined || elapsed < 0) return "";
  if (!Number.isSafeInteger(Math.round(elapsed * 100))) return "";

  const duration = replyLabels(lang).doneIn(replyDuration(elapsed, lang));
  const rate = replyRate(tps);
  return rate ? `${duration} · ${rate}` : duration;
}

export function thoughtTiming(steps: StepItem[] | undefined, lang: ReplyLanguage): string {
  const seconds = steps?.reduce((sum, step) =>
    step.action === "thought" && step.seconds && step.seconds > 0 ? sum + step.seconds : sum, 0);
  if (!seconds || !Number.isFinite(seconds) || seconds < 0.1) return "";
  return replyLabels(lang).thoughtFor(formatDuration(seconds, lang, { tenths: true }));
}
