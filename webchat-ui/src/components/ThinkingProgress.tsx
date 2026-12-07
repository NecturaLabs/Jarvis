import { Check, ChevronRight, CircleDashed } from "lucide-react";
import { useEffect, useId, useState } from "react";
import { cn } from "@/lib/utils";
import type { LiveProgress, StepItem } from "@/types";

type Phase = "considering" | "using-tools" | "reviewing" | "writing";

const COPY: Record<Phase, { title: string; detail: string }> = {
  considering: {
    title: "Considering the request",
    detail: "Jarvis is working out what’s needed to answer.",
  },
  "using-tools": {
    title: "Working with tools",
    detail: "Open Activity to see the operation that’s running.",
  },
  reviewing: {
    title: "Reviewing tool results",
    detail: "Jarvis is checking the results it has before responding.",
  },
  writing: {
    title: "Writing the reply",
    detail: "The answer will appear below as it’s written.",
  },
};

export function observedPhase(
  steps: StepItem[],
  progress: LiveProgress | null | undefined,
  hasReply: boolean,
): Phase {
  if (steps.some((step) => step.status === "running")) return "using-tools";
  if (hasReply) return "writing";
  if (progress?.label === "Thinking" && steps.some((step) => step.status === "done")) {
    return "reviewing";
  }
  return "considering";
}

export function ThinkingProgress({
  live,
  hasReply,
  steps,
  progress,
}: {
  live: boolean;
  hasReply: boolean;
  steps: StepItem[];
  progress?: LiveProgress | null;
}) {
  const phase = observedPhase(steps, progress, hasReply);
  const [seen, setSeen] = useState<Phase[]>([]);
  const [overridden, setOverridden] = useState<{ live: boolean; open: boolean }>();
  const id = useId();

  useEffect(() => {
    if (live) setSeen((old) => old.includes(phase) ? old : [...old, phase]);
  }, [live, phase]);

  // Initial status is always visible. Don't add an accordion to quick answers without activity.
  if (!live && !seen.some((entry) => entry !== "considering" && entry !== "writing")) return null;
  const open = overridden?.live === live ? overridden.open : live;
  const title = live ? "Thinking" : "Thinking summary";
  const stages = live && !seen.includes(phase) ? [...seen, phase] : seen;
  return (
    <div className="min-w-0 text-start">
      <span role="status" className="sr-only">{live ? COPY[phase].title : ""}</span>
      <button
        type="button"
        aria-expanded={open}
        aria-controls={id}
        onClick={() => setOverridden({ live, open: !open })}
        className="group flex min-h-11 w-full min-w-0 flex-wrap items-center gap-x-2 gap-y-0 rounded-lg px-2 py-1.5 text-start text-sm hover:bg-subtle focus-visible:outline-2 focus-visible:outline-primary"
      >
        <CircleDashed className={cn("size-4 shrink-0", live ? "text-info" : "text-muted-foreground")} aria-hidden="true" />
        <span className="font-semibold text-foreground">{title}</span>
        {live ? <span className="min-w-0 flex-1 text-muted-foreground">{COPY[phase].title}</span> : <span className="flex-1" />}
        <ChevronRight className={cn("size-4 shrink-0 text-muted-foreground motion-safe:transition-transform", open && "rotate-90")} aria-hidden="true" />
      </button>
      <ol id={id} hidden={!open} className="ms-4 mt-0.5 list-none border-s border-border-strong py-1 ps-4 pe-2">
        {stages.map((stage) => (
          <li key={stage} className="mb-1.5 flex items-start gap-2 last:mb-0">
            {live && phase === stage ? (
              <span className="mt-2 size-1.5 shrink-0 rounded-full bg-info" aria-hidden="true" />
            ) : (
              <Check className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
            )}
            <div className="min-w-0">
              <span className={cn("block text-sm leading-5", live && phase === stage ? "font-semibold" : "text-muted-foreground")}>
                {COPY[stage].title}
              </span>
              {live && phase === stage ? (
                <span className="block text-sm leading-5 text-muted-foreground">{COPY[stage].detail}</span>
              ) : null}
            </div>
          </li>
        ))}
      </ol>
    </div>
  );
}
