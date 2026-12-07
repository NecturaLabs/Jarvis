import { AlertTriangle, Check, ChevronRight, Circle, FileSearch, Globe2, Terminal, Wrench } from "lucide-react";
import { useState } from "react";
import { groupOperations, STEP_RESULT, summarizeOperations } from "@/lib/operationActivity";
import { cn } from "@/lib/utils";
import type { StepItem } from "@/types";

function categoryIcon(action?: string) {
  if (action === "search" || action === "page" || action === "open_page") return Globe2;
  if (action === "command") return Terminal;
  if (["read", "write", "folder", "file_search"].includes(action ?? "")) return FileSearch;
  return Wrench;
}

function ActivityRows({ steps }: { steps: StepItem[] }) {
  return (
    <ol className="m-0 grid list-none divide-y divide-border/75 px-3.5 py-0.5">
      {groupOperations(steps).map((group, i) => {
        const first = group[0]!;
        const Icon = categoryIcon(first.action);
        const targets = [...new Set(group.flatMap((row) => row.detail ? [row.detail] : []))];
        const issue = first.status !== "done" && first.status !== "running";
        return (
          <li key={first.step_id ?? i} className="grid grid-cols-[auto_minmax(0,1fr)_auto] items-start gap-2.5 py-2.5">
            <span className="inline-grid size-6 place-items-center rounded-md bg-hover text-muted-foreground">
              <Icon aria-hidden="true" className="size-3.5" />
            </span>
            <div className="min-w-0">
              <div className="text-[0.8125rem] font-medium leading-6 text-foreground">
                {first.label}{group.length > 1 ? ` ×${group.length}` : ""}
              </div>
              {targets.length ? (
                <p dir="auto" className="m-0 break-words font-mono text-xs leading-5 text-muted-foreground">
                  {targets.join(" · ")}
                </p>
              ) : null}
            </div>
            <span className={cn(
              "inline-flex min-h-6 items-center gap-1.5 text-xs leading-4",
              issue ? "text-warn" : "text-muted-foreground",
            )}>
              {issue ? <AlertTriangle className="size-3.5 shrink-0" aria-hidden="true" /> :
                first.status === "done" ? <Check className="size-3.5 shrink-0 text-ok" aria-hidden="true" /> :
                  <Circle className="size-3.5 shrink-0 text-primary motion-safe:animate-pulse" aria-hidden="true" />}
              {STEP_RESULT[first.status]}
            </span>
          </li>
        );
      })}
    </ol>
  );
}

export function OperationActivity({ steps, live }: { steps: StepItem[]; live: boolean }) {
  const [override, setOverride] = useState<boolean>();
  const open = override ?? live;
  const { parts, issues } = summarizeOperations(steps);
  const active = live ? steps.findLast((row) => row.status === "running") : undefined;
  const text = active ? `${active.label}…` : live ? "Working…" : parts.join(" · ") || "Activity";
  return (
    <section className="max-w-2xl rounded-xl border border-border bg-subtle/55 text-start">
      {live ? <span className="sr-only" role="status">{active?.label ?? "Working"}</span> : null}
      <button
        type="button"
        onClick={() => setOverride(!open)}
        aria-expanded={open}
        aria-label={`Activity: ${text}${issues ? `, ${issues} ${issues === 1 ? "issue" : "issues"}` : ""}`}
        className="flex min-h-11 w-full flex-wrap items-center gap-x-2.5 gap-y-1 rounded-xl px-3.5 py-2 text-start text-[0.8125rem] focus-visible:outline focus-visible:outline-2 focus-visible:outline-primary"
      >
        <ChevronRight className={cn("size-4 shrink-0 text-muted-foreground", open && "rotate-90")} aria-hidden="true" />
        <span className={cn("min-w-0 flex-1 break-words font-medium", live ? "text-foreground" : "text-muted-foreground")}>
          {text}
        </span>
        {issues ? (
          <span className="inline-flex shrink-0 items-center gap-1.5 text-xs font-medium text-warn">
            <AlertTriangle className="size-3.5" aria-hidden="true" />
            {issues} {issues === 1 ? "issue" : "issues"}
          </span>
        ) : null}
      </button>
      {open ? (
        <div className="border-t border-border">
          <ActivityRows steps={steps} />
        </div>
      ) : null}
    </section>
  );
}
