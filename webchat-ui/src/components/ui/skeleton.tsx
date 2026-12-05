import type * as React from "react";
import { cn } from "@/lib/utils";

export function Skeleton({ className, ...props }: React.HTMLAttributes<HTMLDivElement>) {
  return (
    <div
      aria-hidden="true"
      className={cn("skeleton-block rounded-md", className)}
      {...props}
    />
  );
}

export function AppBootSkeleton() {
  return (
    <div
      aria-busy="true"
      aria-label="Loading Jarvis Chat"
      className="grid h-dvh grid-cols-[minmax(0,1fr)] bg-background text-foreground md:grid-cols-[15.75rem_minmax(0,1fr)]"
    >
      <aside className="hidden flex-col gap-3 px-3 py-3 md:flex">
        <div className="flex items-center gap-2.5 px-1 py-1">
          <Skeleton className="size-7 rounded-lg" />
          <Skeleton className="h-4.5 w-16" />
        </div>
        <Skeleton className="h-10 w-full rounded-xl" />
        <div className="mt-2 grid gap-2 px-1">
          <Skeleton className="h-3 w-20" />
          <Skeleton className="h-8.5 w-full rounded-lg" />
          <Skeleton className="h-8.5 w-11/12 rounded-lg" />
          <Skeleton className="h-8.5 w-4/5 rounded-lg" />
          <Skeleton className="h-8.5 w-10/12 rounded-lg" />
        </div>
        <div className="mt-auto grid gap-2 border-t border-border pt-3">
          <Skeleton className="h-8 w-full rounded-lg" />
          <Skeleton className="h-8 w-4/5 rounded-lg" />
          <Skeleton className="h-8 w-3/4 rounded-lg" />
          <div className="mt-1 flex items-center gap-2.5 border-t border-border pt-2.5">
            <Skeleton className="size-8.5 rounded-lg" />
            <div className="grid flex-1 gap-1.5">
              <Skeleton className="h-3.5 w-24" />
              <Skeleton className="h-2.5 w-14" />
            </div>
          </div>
        </div>
      </aside>

      <main className="flex min-h-0 min-w-0 flex-col overflow-hidden bg-surface md:my-2 md:mr-2 md:rounded-2xl md:border md:border-border">
        <div className="flex min-h-13.5 items-center justify-between gap-3 border-b border-border px-4 py-2 md:grid md:grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)]">
          <Skeleton className="h-4.5 w-44" />
          <Skeleton className="hidden h-9 w-56 rounded-xl md:block" />
          <div className="flex items-center justify-end gap-2">
            <Skeleton className="h-8 w-16 rounded-full" />
            <Skeleton className="hidden h-8 w-24 rounded-lg md:block" />
          </div>
        </div>

        <div className="flex-1 overflow-hidden px-4 py-6 md:px-7">
          <ChatThreadSkeleton />
        </div>

        <div className="mx-auto w-full max-w-[48rem] px-3 pb-4 md:px-6">
          <Skeleton className="h-14 w-full rounded-2xl" />
        </div>
      </main>
    </div>
  );
}

export function ChatThreadSkeleton() {
  return (
    <div role="status" aria-label="Loading conversation" className="mx-auto grid w-full max-w-[46rem] gap-7 pt-2">
      <div className="justify-self-end w-[min(74%,24rem)] rounded-2xl border border-border bg-subtle p-4">
        <div className="grid gap-2">
          <Skeleton className="h-3.5 w-full" />
          <Skeleton className="h-3.5 w-3/4" />
        </div>
      </div>

      <div className="grid gap-3">
        <div className="flex items-center gap-2">
          <Skeleton className="size-5.5 rounded-md" />
          <Skeleton className="h-3.5 w-14" />
        </div>
        <Skeleton className="h-6 w-56" />
        <div className="grid gap-2">
          <Skeleton className="h-3.5 w-full" />
          <Skeleton className="h-3.5 w-11/12" />
          <Skeleton className="h-3.5 w-4/5" />
        </div>
        <div className="rounded-xl border border-border bg-subtle p-3.5">
          <div className="grid gap-2.5">
            <Skeleton className="h-4 w-32" />
            <Skeleton className="h-3.5 w-full" />
            <Skeleton className="h-3.5 w-5/6" />
            <Skeleton className="h-3.5 w-2/3" />
          </div>
        </div>
      </div>
    </div>
  );
}

export function FilesListSkeleton() {
  const widths = ["w-24", "w-32", "w-44", "w-28", "w-52", "w-36"];
  return (
    <div role="status" aria-label="Loading files" className="skeleton-fade grid gap-0.5">
      {widths.map((w, i) => (
        <div key={i} className="flex min-h-10 items-center gap-2.5 rounded-lg px-2.5 md:min-h-9">
          <Skeleton className="size-4 shrink-0 rounded" />
          <Skeleton className={cn("h-3.5", w)} />
          <Skeleton className="ml-auto h-3 w-10" />
        </div>
      ))}
    </div>
  );
}

export function FileCodeSkeleton({ path }: { path?: string }) {
  const widths = ["w-2/5", "w-3/5", "w-1/4", "w-4/5", "w-2/3", "w-1/2", "w-3/4", "w-3/5", "w-1/3", "w-2/3"];
  return (
    <div role="status" aria-label="Loading file" className="skeleton-fade flex min-h-0 flex-1 flex-col">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4 py-2.5">
        <div className="min-w-0 flex-1">
          {path ? (
            <strong
              translate="no"
              title={path}
              className="block truncate font-mono text-sm font-semibold text-foreground"
            >
              {path}
            </strong>
          ) : (
            <Skeleton className="h-4.5 w-40" />
          )}
          <Skeleton className="mt-1 h-3 w-16" />
        </div>
        <div className="flex items-center gap-1.5">
          <Skeleton className="h-8 w-16 rounded-lg" />
          <Skeleton className="h-8 w-18 rounded-lg" />
          <Skeleton className="h-8 w-24 rounded-lg" />
        </div>
      </div>
      <div className="grid flex-1 content-start gap-2.5 bg-code-bg px-4 py-4">
        {widths.map((w, i) => (
          <div key={i} className="flex items-center gap-4">
            <Skeleton className="h-3 w-6 shrink-0" />
            <Skeleton className={cn("h-3.5", w)} />
          </div>
        ))}
      </div>
    </div>
  );
}

export function MemoryListSkeleton() {
  return (
    <div role="status" aria-label="Loading memories" className="overflow-hidden rounded-xl border border-border bg-surface">
      <div className="flex items-center justify-between border-b border-border bg-subtle px-3.5 py-2.5">
        <Skeleton className="h-4 w-28" />
        <Skeleton className="h-8 w-28 rounded-lg" />
      </div>
      <div className="divide-y divide-border">
        {[0, 1, 2].map((i) => (
          <div key={i} className="grid grid-cols-[auto_minmax(0,1fr)_auto] items-start gap-3 px-3.5 py-4">
            <Skeleton className="mt-0.5 size-4.5 rounded-[0.3rem]" />
            <div className="grid gap-2">
              <Skeleton className="h-4 w-11/12" />
              <Skeleton className="h-4 w-3/4" />
              <Skeleton className="h-3 w-52" />
              <div className="flex gap-1.5 pt-0.5">
                <Skeleton className="h-6 w-14 rounded-full" />
                <Skeleton className="h-6 w-16 rounded-full" />
                <Skeleton className="h-6 w-12 rounded-full" />
              </div>
            </div>
            <Skeleton className="size-8 rounded-lg" />
          </div>
        ))}
      </div>
    </div>
  );
}

export function ConnectionsSkeleton() {
  return (
    <div role="status" aria-label="Loading connections" className="grid gap-3.5 rounded-xl border border-border bg-subtle p-4">
      <div className="flex items-start gap-3">
        <Skeleton className="size-10 shrink-0 rounded-xl" />
        <div className="grid flex-1 gap-2">
          <div className="flex items-center gap-2">
            <Skeleton className="h-4 w-20" />
            <Skeleton className="h-5 w-20 rounded-full" />
          </div>
          <Skeleton className="h-3.5 w-full" />
          <Skeleton className="h-3.5 w-3/4" />
        </div>
      </div>
      <div className="flex justify-end">
        <Skeleton className="h-9 w-28 rounded-lg" />
      </div>
    </div>
  );
}

export function ProfileFormSkeleton() {
  return (
    <div role="status" aria-label="Loading profile settings" className="grid gap-4">
      <div className="grid gap-1.5">
        <Skeleton className="h-3.5 w-20" />
        <Skeleton className="h-24 w-full rounded-lg" />
      </div>
      <div className="grid gap-1.5">
        <Skeleton className="h-3.5 w-28" />
        <div className="grid gap-2 sm:grid-cols-2">
          <Skeleton className="h-24 w-full rounded-xl" />
          <Skeleton className="h-24 w-full rounded-xl" />
          <Skeleton className="h-24 w-full rounded-xl" />
          <Skeleton className="h-24 w-full rounded-xl" />
        </div>
      </div>
      <Skeleton className="mt-1 h-10 w-32 rounded-lg" />
    </div>
  );
}

export function WhitelistSkeleton() {
  return (
    <div role="status" aria-label="Loading whitelist" className="grid gap-3">
      <div className="grid gap-2 rounded-xl border border-border bg-subtle p-3.5">
        <Skeleton className="h-9 w-full rounded-lg" />
        <div className="flex gap-2">
          <Skeleton className="h-10 flex-1 rounded-lg" />
          <Skeleton className="h-10 w-20 rounded-lg" />
        </div>
      </div>
      <div className="overflow-hidden rounded-xl border border-border bg-subtle">
        <div className="border-b border-border px-3.5 py-2.5">
          <Skeleton className="h-3.5 w-32" />
        </div>
        <div className="divide-y divide-border">
          {[0, 1, 2].map((i) => (
            <div key={i} className="flex items-center justify-between gap-3 px-3.5 py-3">
              <div className="flex items-center gap-2.5">
                <Skeleton className="size-8 rounded-lg" />
                <div className="grid gap-1.5">
                  <Skeleton className="h-3.5 w-28" />
                  <Skeleton className="h-2.5 w-36" />
                </div>
              </div>
              <Skeleton className="h-8 w-18 rounded-lg" />
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}

export function DiagnosticsSkeleton() {
  return (
    <div role="status" aria-label="Loading diagnostics" className="divide-y divide-border border-t border-border">
      {[0, 1, 2, 3, 4, 5, 6].map((i) => (
        <div key={i} className="grid gap-1.5 py-2.5 sm:grid-cols-[10rem_minmax(0,1fr)] sm:items-center sm:gap-4">
          <Skeleton className="h-3.5 w-24" />
          <div className="grid gap-1.5">
            <Skeleton className="h-4 w-48" />
            {i >= 4 ? <Skeleton className="h-1.5 w-full rounded-full" /> : null}
          </div>
        </div>
      ))}
    </div>
  );
}
