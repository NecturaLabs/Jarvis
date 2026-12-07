import { ChevronRight } from "lucide-react";
import { ThinkingIcon } from "@/components/ThinkingIcon";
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
    title: "Tool results received",
    detail: "A tool finished. Jarvis hasn’t started showing the reply yet.",
  },
  writing: {
    title: "Writing the reply",
    detail: "The reply has started appearing below.",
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

  const stages = live && !seen.includes(phase) ? [...seen, phase] : seen;
  const hasSummary = stages.some((entry) => entry === "using-tools" || entry === "reviewing");
  if (!hasSummary) {
    return live ? (
      <div role="status" className="flex min-h-10 items-center gap-2 text-sm text-muted-foreground">
        <ThinkingIcon className="size-5 shrink-0" />
        <span>{phase === "writing" ? COPY.writing.title : "Thinking"}</span>
      </div>
    ) : null;
  }

  const open = overridden?.live === live ? overridden.open : live;
  const title = live ? "Thinking" : "Thinking summary";
  return (
    <div className="min-w-0 text-start">
      <span role="status" className="sr-only">{live ? COPY[phase].title : ""}</span>
      <button
        type="button"
        aria-expanded={open}
        aria-controls={id}
        onClick={() => setOverridden({ live, open: !open })}
        className="reply-disclosure flex min-h-10 w-fit max-w-full flex-wrap items-center gap-x-2 gap-y-0 rounded-md py-1 text-start text-sm hover:text-foreground"
      >
        <ThinkingIcon className="size-5 shrink-0 text-foreground" />
        <span className="font-semibold text-foreground">{title}</span>
        {live ? <span className="min-w-0 text-muted-foreground">{COPY[phase].title}</span> : null}
        <ChevronRight className={cn("size-3 shrink-0 text-muted-foreground motion-safe:transition-transform", open && "rotate-90")} aria-hidden="true" />
      </button>
      <ol id={id} hidden={!open} className="ms-2.5 mt-0.5 list-none border-s border-border-strong py-1 ps-4 pe-2">
        {stages.map((stage) => (
          <li key={stage} className="mb-1.5 flex items-start gap-2 last:mb-0">
            {live && phase === stage ? (
              <span className="mt-2 size-1.5 shrink-0 rounded-full bg-info" aria-hidden="true" />
            ) : (
              <span className="mt-2 size-1.5 shrink-0 rounded-full bg-border-strong" aria-hidden="true" />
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
