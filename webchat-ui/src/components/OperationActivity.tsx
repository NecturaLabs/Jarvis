import { Activity, AlertTriangle, Check, ChevronRight, Circle, FileSearch, Globe2, Terminal, Wrench } from "lucide-react";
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

function completedLabel(label: string): string {
  const actions: Record<string, string> = { Searching: "Searched", Reading: "Read", Opening: "Opened",
    Listing: "Listed", Writing: "Wrote", Running: "Ran", Checking: "Checked", Using: "Used" };
  return label.replace(/^\S+/u, (word) => Object.hasOwn(actions, word) ? actions[word]! : word);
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
            <span className="inline-grid size-6 place-items-center text-muted-foreground">
              <Icon aria-hidden="true" className="size-3.5" />
            </span>
            <div className="min-w-0">
              <div className="text-[0.8125rem] font-medium leading-6 text-foreground">
                {first.status === "done" ? completedLabel(first.label) : first.label}{group.length > 1 ? ` ×${group.length}` : ""}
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
  const open = override ?? false;
  const { parts, issues } = summarizeOperations(steps);
  const active = live ? steps.findLast((row) => row.status === "running") : undefined;
  const text = active ? active.label : parts.join(" · ") || (live && !issues ? "In progress" : "");
  return (
    <section className="min-w-0 border-t border-border text-start">
      <button
        type="button"
        onClick={() => setOverride(!open)}
        aria-expanded={open}
        aria-label={`Activity${text ? `: ${text}` : ""}${issues ? `, ${issues} ${issues === 1 ? "issue" : "issues"}` : ""}`}
        className="flex min-h-11 w-full min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5 rounded-lg px-2 py-2 text-start text-sm hover:bg-subtle focus-visible:outline-2 focus-visible:outline-primary"
      >
        <Activity className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
        <span className="font-semibold text-foreground">Activity</span>
        <span className="min-w-0 flex-1 break-words text-muted-foreground">{text}</span>
        {issues ? (
          <span className="inline-flex shrink-0 items-center gap-1.5 text-xs font-medium text-warn">
            <AlertTriangle className="size-3.5" aria-hidden="true" />
            {issues} {issues === 1 ? "issue" : "issues"}
          </span>
        ) : null}
        <ChevronRight className={cn("size-4 shrink-0 text-muted-foreground motion-safe:transition-transform", open && "rotate-90")} aria-hidden="true" />
      </button>
      {open ? (
        <div className="ms-4 border-s border-border-strong">
          <ActivityRows steps={steps} />
        </div>
      ) : null}
    </section>
  );
}
