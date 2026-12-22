import * as React from "react";
import { cn } from "@/lib/utils";
import { VIEW_NAMES, readDestination } from "@/lib/workspaceState";

/** One placeholder bar. Each page's skeleton stands on that page's own layout, so nothing moves when the data comes. */
export function Skeleton({ className, ...props }: React.HTMLAttributes<HTMLDivElement>) {
  return <div aria-hidden="true" className={cn("skeleton-block h-3 rounded-full", className)} {...props} />;
}

/* A placeholder waits a moment before it shows, so a quick load shows none. One that takes over from the first
   screen's placeholder is there at once: waiting again would blank the page between the two. */
let booting = false;
function useFade() {
  const [taking] = React.useState(booting);
  return taking ? undefined : "skeleton-fade";
}

const NAMES = ["w-28", "w-44", "w-36", "w-52", "w-32", "w-40"];

function Rows({ label, count, className, children }: {
  label: string;
  count: number;
  className?: string;
  children: (index: number) => React.ReactNode;
}) {
  const fade = useFade();
  return (
    <div role="status" aria-label={label} className={cn(fade, className)}>
      {Array.from({ length: count }, (_, index) => <div key={index}>{children(index)}</div>)}
    </div>
  );
}

export function ChatThreadSkeleton() {
  const fade = useFade();
  return (
    <div role="status" aria-label="Loading conversation" className={cn(fade, "mx-auto grid w-full max-w-[46rem] gap-8 pt-2")}>
      {[0, 1].map((index) => (
        <div key={index} className="grid gap-6">
          <Skeleton className={cn("h-10 justify-self-end rounded-3xl", index ? "w-40" : "w-64 max-w-[74%]")} />
          <div className="grid max-w-[34.5rem] gap-3.5">
            <Skeleton /><Skeleton className="w-11/12" /><Skeleton className="w-3/5" />
          </div>
        </div>
      ))}
    </div>
  );
}

export function FilesListSkeleton() {
  return (
    <Rows label="Loading files" count={7} className="file-browser file-skeleton">
      {(i) => (
        <div className="flex h-12 items-center gap-3 border-t border-border px-3">
          <Skeleton className="size-5 shrink-0 rounded-md" /><Skeleton className={NAMES[i % 6]} />
          <Skeleton className="ms-auto w-16 max-sm:hidden" /><Skeleton className="w-12 max-sm:ms-auto" />
        </div>
      )}
    </Rows>
  );
}

export function ArtifactListSkeleton() {
  return (
    <Rows label="Loading artifacts" count={4}>
      {(i) => <div className="grid gap-2.5 px-2 py-3"><Skeleton className={cn("max-w-full", NAMES[i])} /><Skeleton className="w-20" /></div>}
    </Rows>
  );
}

export function FileCodeSkeleton({ path }: { path?: string }) {
  const widths = ["w-2/5", "w-3/5", "w-1/4", "w-4/5", "w-2/3", "w-1/2", "w-3/4", "w-3/5", "w-1/3", "w-2/3"];
  return (
    <div role="status" aria-label={path ? `Loading ${path}` : "Loading file"} className="skeleton-fade flex min-h-0 flex-1 flex-col">
      <div className="flex gap-2 border-b border-border px-2.5 pb-1.5">
        {["w-16", "w-24", "w-20"].map((w) => <Skeleton key={w} className={cn("h-8 rounded-lg", w)} />)}
      </div>
      <div className="grid flex-1 content-start gap-3 bg-code-bg px-4 py-4">
        {widths.map((w, i) => (
          <div key={i} className="flex items-center gap-4"><Skeleton className="w-5 shrink-0" /><Skeleton className={w} /></div>
        ))}
      </div>
    </div>
  );
}

export function SitesSkeleton() {
  return (
    <Rows label="Loading your sites…" count={3} className="site-list">
      {(i) => (
        <div className="site-row">
          <div className="site-head">
            <div className="grid gap-3 py-1.5"><Skeleton className={cn("h-3.5", NAMES[i])} /><Skeleton className="w-56" /></div>
            <div className="site-actions gap-6"><Skeleton className="w-12" /><Skeleton className="w-16" /></div>
          </div>
        </div>
      )}
    </Rows>
  );
}

export function MemoryListSkeleton() {
  return (
    <Rows label="Loading memories" count={5} className="memory-list memory-skeleton">
      {(i) => <div className="grid gap-3 py-4"><Skeleton className={i % 2 ? "w-3/5" : "w-4/5"} /><Skeleton className="w-40" /></div>}
    </Rows>
  );
}

export function WhitelistSkeleton() {
  return (
    <Rows label="Loading whitelist" count={5}>
      {(i) => (
        <div className="directory-row border-t border-border">
          <Skeleton className="size-8 rounded-full" /><Skeleton className={cn("max-w-full", NAMES[i])} /><Skeleton className="w-16 justify-self-end" /><span />
        </div>
      )}
    </Rows>
  );
}

export function UsageSkeleton() {
  return (
    <Rows label="Loading usage" count={5} className="usage-table">
      {(i) => (
        <div className="usage-row">
          <div className="usage-person">
            <Skeleton className="size-8 shrink-0 rounded-full" />
            <div className="grid gap-2.5"><Skeleton className={cn("max-w-full", NAMES[i])} /><Skeleton className="w-20" /></div>
          </div>
          {["five", "week"].map((area) => (
            <div key={area} data-area={area} className="grid gap-2.5"><Skeleton className="w-20" /><Skeleton className="h-1" /></div>
          ))}
          <div data-area="moved"><Skeleton className="w-24" /></div>
          <div data-area="tier"><Skeleton className="w-8" /></div>
        </div>
      )}
    </Rows>
  );
}

export function VoicesSkeleton() {
  const fade = useFade();
  return (
    <div role="status" aria-label="Loading voices" className={cn(fade, "grid gap-4")}>
      <div className="grid grid-cols-2 gap-2.5"><Skeleton className="h-16 rounded-xl" /><Skeleton className="h-16 rounded-xl" /></div>
      <Skeleton className="h-10 rounded-lg" />
      <div>{[0, 1, 2, 3, 4].map((i) => (
        <div key={i} className="flex h-14 items-center gap-3 border-t border-border">
          <Skeleton className="size-9 rounded-full" /><Skeleton className={NAMES[i]} /><Skeleton className="ms-auto w-16" />
        </div>
      ))}</div>
    </div>
  );
}

/** Rows of settings. */
export function SettingsRowsSkeleton({ label, count = 2 }: { label: string; count?: number }) {
  return (
    <Rows label={label} count={count} className="divide-y divide-border">
      {(i) => <div className="flex h-14 items-center justify-between gap-4"><Skeleton className={NAMES[i % 6]} /><Skeleton className="w-14" /></div>}
    </Rows>
  );
}

export function DiagnosticsSkeleton() {
  return <div className="grid gap-6"><SettingsRowsSkeleton label="Loading diagnostics" count={5} /></div>;
}

function PageSkeleton({ view }: { view: keyof typeof VIEW_NAMES }) {
  if (view === "files" || view === "artifacts") return <FilesListSkeleton />;
  return (
    <div className={cn("page-column", view === "whitelist" && "people-view")}>
      {view === "usage" ? <UsageSkeleton /> : view === "sites" ? <SitesSkeleton /> : view === "whitelist" ? <WhitelistSkeleton />
        : view === "voices" ? <VoicesSkeleton /> : view === "memory" ? <MemoryListSkeleton /> : null}
    </div>
  );
}

/** The page being opened, before it is known whose it is: its real frame and name, and bars where its data goes. */
export function AppBootSkeleton({ sidebarHidden = false }: { sidebarHidden?: boolean }) {
  const url = new URL(location.href);
  const { view } = readDestination(url);
  const chat = view === "chat";
  React.useLayoutEffect(() => {
    booting = true;
    return () => { booting = false; };
  }, []);
  return (
    <div aria-busy="true" aria-label="Loading Jarvis Chat" data-alone={sidebarHidden || undefined}
      className="grid h-dvh grid-cols-[minmax(0,1fr)] bg-background text-foreground lg:grid-cols-[15.75rem_minmax(0,1fr)] lg:data-alone:grid-cols-[minmax(0,1fr)]">
      <aside className={cn("hidden min-h-0 flex-col gap-2.5 overflow-hidden px-3 py-3 lg:flex", sidebarHidden && "lg:hidden")}>
        <div className="flex min-h-10 shrink-0 items-center gap-2 px-1 font-display text-[0.98rem] font-semibold tracking-[-0.02em]">
          <img src="/mark.svg" alt="" width={24} height={24} /><span translate="no">Jarvis</span>
        </div>
        <Skeleton className="h-9.5 shrink-0 rounded-xl" />
        <div className="skeleton-fade grid gap-px">
          {["w-10", "w-10", "w-20", "w-14", "w-16"].map((w, i) => (
            <div key={i} className="flex h-8.5 items-center gap-2.5 px-3"><Skeleton className="size-4 rounded" /><Skeleton className={w} /></div>
          ))}
        </div>
        <div className="skeleton-fade grid content-start gap-px pt-8">
          {NAMES.map((w) => <div key={w} className="flex h-8.5 items-center px-3"><Skeleton className={w} /></div>)}
        </div>
      </aside>
      <main className="flex min-h-0 min-w-0 flex-col overflow-clip bg-surface lg:not-in-data-alone:border-s lg:not-in-data-alone:border-border">
        <header className="app-header" data-chat={chat || undefined} data-alone={sidebarHidden || undefined}>
          <span className="app-bar-button" />
          <h1>{chat ? "" : VIEW_NAMES[view]}</h1>
        </header>
        {chat ? (
          <div className="min-h-0 flex-1 overflow-hidden px-3.5 py-4 md:px-7 md:py-5">
            {url.searchParams.get("chat") ? <ChatThreadSkeleton /> : null}
          </div>
        ) : <PageSkeleton view={view} />}
      </main>
    </div>
  );
}
