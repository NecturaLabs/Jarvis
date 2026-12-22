import * as React from "react";
import { PageLoading, useBooting, useContinues } from "@/components/ui/page-loading";
import { cn } from "@/lib/utils";
import { VIEW_NAMES, readDestination } from "@/lib/workspaceState";
import type { ActiveView } from "@/types";

/** One placeholder bar, for a conversation and its pictures. Every page says it loads with `PageLoading`. */
export function Skeleton({ className, ...props }: React.HTMLAttributes<HTMLDivElement>) {
  return <div aria-hidden="true" className={cn("skeleton-block h-3 rounded-full", className)} {...props} />;
}

export function ChatThreadSkeleton() {
  const continues = useContinues();
  return (
    <div role="status" aria-label="Loading conversation" className={cn(!continues && "skeleton-fade", "mx-auto grid w-full max-w-[46rem] gap-8 pt-2")}>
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

/** What the page being opened is about to load, in its own words. */
const LOADING: Partial<Record<ActiveView, string>> = {
  files: "Loading files…", artifacts: "Loading artifacts…", sites: "Loading your sites…", memory: "Loading memories…",
  voices: "Loading voices…", usage: "Loading usage…", whitelist: "Loading the whitelist…",
};

/** The page being opened, before it is known whose it is: its real frame and name. */
export function AppBootSkeleton({ sidebarHidden = false }: { sidebarHidden?: boolean }) {
  const url = new URL(location.href);
  const { view } = readDestination(url);
  const chat = view === "chat";
  useBooting();
  return (
    <div aria-busy="true" aria-label="Loading Jarvis Chat" data-alone={sidebarHidden || undefined}
      className="grid h-dvh grid-cols-[minmax(0,1fr)] bg-background text-foreground lg:grid-cols-[15.75rem_minmax(0,1fr)] lg:data-alone:grid-cols-[minmax(0,1fr)]">
      <aside className={cn("hidden min-h-0 px-3 py-3 lg:block", sidebarHidden && "lg:hidden")}>
        <div className="flex min-h-10 items-center px-1">
          <span className="wordmark" translate="no">Jarvis</span>
        </div>
      </aside>
      <main className="relative flex min-h-0 min-w-0 flex-col overflow-clip bg-surface lg:not-in-data-alone:border-s lg:not-in-data-alone:border-border">
        <header className="app-header" data-chat={chat || undefined} data-alone={sidebarHidden || undefined}>
          <span className="app-bar-button" />
          <h1>{chat ? "" : VIEW_NAMES[view]}</h1>
        </header>
        {chat ? (
          <div className="min-h-0 flex-1 overflow-hidden px-3.5 py-4 md:px-7 md:py-5">
            {url.searchParams.get("chat") ? <ChatThreadSkeleton /> : null}
          </div>
        ) : LOADING[view] ? <PageLoading page label={LOADING[view]} /> : null}
      </main>
    </div>
  );
}
