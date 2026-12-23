import * as React from "react";
import { ArrowUp, ArrowUpDown, FolderOpen, LayoutGrid, ListFilter, Search } from "@/lib/icons";
import { rowsOf } from "@/lib/shape";
import { cn } from "@/lib/utils";
import type { ActiveView } from "@/types";

/* The app starts on its first screen, whose placeholders are there from the first paint. The page it turns into
   draws the same ones, so those are there at once too: fading in again would blink between the two. */
let bootEnded = Infinity;
const HAND_OVER_MS = 500;
export function useBooting() {
  React.useLayoutEffect(() => {
    bootEnded = Infinity;
    return () => { bootEnded = performance.now(); };
  }, []);
}
const SWEEP_MS = 1800;
/** A short wait shows nothing. All placeholders share one sweep of light, also across the first screen's hand-over. */
function usePlaceholder() {
  const [continues] = React.useState(() => performance.now() - bootEnded < HAND_OVER_MS);
  const [at] = React.useState(() => -Math.round(performance.now() % SWEEP_MS));
  return { className: continues ? undefined : "skeleton-fade", style: { "--sweep-at": `${at}ms` } as React.CSSProperties };
}

export function Skeleton({ className, ...props }: React.HTMLAttributes<HTMLDivElement>) {
  return <div aria-hidden="true" className={cn("skeleton-block h-3 rounded", className)} {...props} />;
}

/** A line of text that is on its way. It stands in the text's own element, and its wrapper keeps a line's height
    in a flex row too, so the line is as high as the words will be. */
export function Bar({ className }: { className?: string }) {
  return <span aria-hidden="true" className="min-w-0"><span className={cn("skeleton-block skeleton-line", className)} /></span>;
}

const WIDTHS = ["w-40", "w-56", "w-32", "w-48", "w-36", "w-52"];
const width = (index: number) => WIDTHS[index % WIDTHS.length];

function Loading({ label, className, children }: { label: string; className?: string; children: React.ReactNode }) {
  const own = usePlaceholder();
  return (
    <div role="status" style={own.style} className={cn(own.className, className)}>
      <span className="sr-only">{label}</span>
      <div aria-hidden="true" inert className="contents">{children}</div>
    </div>
  );
}
const times = (count: number, row: (index: number) => React.ReactNode) =>
  Array.from({ length: count }, (_, index) => <React.Fragment key={index}>{row(index)}</React.Fragment>);

export function ChatThreadSkeleton() {
  return (
    <Loading label="Loading conversation" className="mx-auto w-full max-w-[46rem]">
      <div className="grid gap-8 pt-2">
        {[0, 1].map((index) => (
          <div key={index} className="grid gap-6">
            <Skeleton className={cn("h-10 justify-self-end rounded-3xl", index ? "w-40" : "w-64 max-w-[74%]")} />
            <div className="grid max-w-[34.5rem] gap-3.5">
              <Skeleton /><Skeleton className="w-11/12" /><Skeleton className="w-3/5" />
            </div>
          </div>
        ))}
      </div>
    </Loading>
  );
}

const StorageSkeleton = () => (
  <p className="flex items-center justify-between gap-2.5 text-xs"><Bar className="w-26" /><span className="w-20 max-sm:w-28"><span className="usage-track" /></span></p>
);

/** The buttons beside the page's name, until the page knows which it has. */
export function ActionsSkeleton({ view, className }: { view: ActiveView; className?: string }) {
  const own = usePlaceholder();
  const widths = ({ files: ["w-[7.75rem]", "w-[5.75rem]"], artifacts: ["w-[7.1875rem]"], sites: ["w-[5.9375rem]"], whitelist: ["w-[6.875rem]"],
    usage: ["w-28"], memory: ["w-14"] } as Partial<Record<ActiveView, string[]>>)[view];
  return widths && (view === "files" || rowsOf(view, 1)) ? (
    <div aria-hidden="true" style={own.style} className={cn("flex items-center gap-2", own.className, className)}>
      {view === "files" ? <div className="me-2 max-sm:hidden"><StorageSkeleton /></div> : null}
      {widths.map((w) => <Skeleton key={w} className={cn("h-9 rounded-lg", w, view !== "memory" && view !== "usage" && "max-[479px]:w-10")} />)}
    </div>
  ) : null;
}

/** Files and Artifacts: the real bar and column names, with rows on their way. */
export function FilesListSkeleton({ artifacts = false, inFolder }: { artifacts?: boolean; inFolder?: boolean }) {
  return (
    <Loading label={artifacts ? "Loading artifacts" : "Loading files"} className={cn("file-browser", artifacts && "artifact-browser")}>
      {artifacts ? null : <div className="px-2.5 pt-3 sm:hidden"><StorageSkeleton /></div>}
      <div className="file-filter">
        {inFolder ? <button type="button" tabIndex={-1}><ArrowUp /></button> : null}
        <label className="relative flex min-w-0 flex-1 items-center">
          <Search className="pointer-events-none absolute start-2.5 text-muted-foreground" />
          <input type="search" readOnly tabIndex={-1} placeholder="Search"
            className="jarvis-field min-h-9 w-full rounded-lg border pe-2 ps-8 text-base sm:text-sm pointer-coarse:min-h-11" />
        </label>
        {artifacts ? <span className="file-order relative flex items-center"><ListFilter className="absolute start-2.5" /><select tabIndex={-1}><option>All types</option></select></span> : null}
        <span className="file-order relative flex items-center"><ArrowUpDown className="absolute start-2.5" />
          <select tabIndex={-1}><option>{artifacts ? "Newest" : "Name"}</option></select></span>
        <button type="button" tabIndex={-1}>{artifacts ? <FolderOpen /> : <LayoutGrid />}</button>
      </div>
      <div className="file-columns text-xs font-medium text-muted-foreground">
        <span>Name</span><span>{artifacts ? "Type" : "Contents"}</span><span>Modified</span><span>Size</span>
      </div>
      <ul className="file-rows">
        {times(inFolder ? 4 : rowsOf(artifacts ? "artifacts" : "files", 6), (i) => (
          <li className="file-entry">
            <div className="file-open">
              <span className="file-name"><Skeleton className="size-5 shrink-0 rounded-md" /><Bar className={cn("max-w-full", width(i))} /></span>
              <span className="file-type"><Bar className="w-14" /></span>
              <span className="file-date"><Bar className="w-24" /></span>
              <span className="file-size"><Bar className="w-12" /></span>
            </div>
            {artifacts ? null : <div className="file-actions"><button type="button" tabIndex={-1} /></div>}
          </li>
        ))}
      </ul>
    </Loading>
  );
}

/** An open file or artifact: its toolbar and its first lines. */
export function DocumentSkeleton({ label }: { label: string }) {
  return (
    <Loading label={label} className="flex min-h-0 flex-1 flex-col">
      <div className="file-toolbar flex shrink-0 gap-1.5 border-b border-border px-2.5 pb-1.5">
        {["w-14", "w-16", "w-20"].map((w) => <Skeleton key={w} className={cn("h-8 rounded-lg pointer-coarse:h-11", w)} />)}
      </div>
      <div className="px-5 py-6 md:px-8"><TextLines /></div>
    </Loading>
  );
}

function TextLines() {
  return (
    <div className="mx-auto grid max-w-[46rem] gap-3.5">
      <Skeleton className="mb-2 h-5 w-3/5" />
      {["w-full", "w-11/12", "w-4/5", "w-full", "w-2/3"].map((w, i) => <Skeleton key={i} className={w} />)}
    </div>
  );
}

/** The text of a document alone, for one that loads below a toolbar that is there already. */
export function DocumentTextSkeleton({ label }: { label: string }) {
  return <Loading label={label}><TextLines /></Loading>;
}

export function SitesSkeleton() {
  return (
    <Loading label="Loading your sites" className="site-list">
      {times(rowsOf("sites", 3), (i) => (
        <div className="site-row">
          <div className="site-head">
            <div className="min-w-0 max-w-full">
              <p className="site-title"><Bar className={width(i)} /></p>
              <p className="setting-about"><Bar className="w-60 max-w-full" /></p>
              <p className="site-link no-underline"><Bar className="w-64 max-w-full" /></p>
            </div>
            <div className="site-actions">
              {["w-[4.5rem]", "w-[5.75rem]", "w-[5.5rem]"].map((w) => <Skeleton key={w} className={cn("h-8 rounded-lg max-sm:flex-1 pointer-coarse:h-11", w)} />)}
            </div>
          </div>
        </div>
      ))}
    </Loading>
  );
}

export function MemoryListSkeleton() {
  return (
    <Loading label="Loading memories">
      <h2 className="setting-group"><Bar className="w-32" /></h2>
      <ul className="memory-list">
        {times(rowsOf("memory", 5), (i) => (
          <li><div className="min-w-0 flex-1">
            <p className="memory-text"><Bar className={["w-4/5", "w-3/5", "w-2/3", "w-1/2"][i % 4]} /></p>
            <p className="memory-meta"><Bar className="w-32" /></p>
          </div></li>
        ))}
      </ul>
    </Loading>
  );
}

export function WhitelistSkeleton() {
  return (
    <Loading label="Loading the whitelist">
      <div className="directory-heading"><h2 className="setting-group mb-0">Members</h2><span className="text-xs text-muted-foreground">Last seen</span></div>
      {times(rowsOf("whitelist", 4), (i) => (
        <div className="directory-row">
          <Skeleton className="size-8 rounded-full" /><span><Bar className={cn("max-w-full", width(i))} /></span><span className="justify-self-end"><Bar className="w-14" /></span><span />
        </div>
      ))}
    </Loading>
  );
}

export function UsageSkeleton() {
  return (
    <Loading label="Loading usage" className="usage-table">
      <div className="usage-row usage-columns"><span>Person</span><span>Current 5 hours</span><span>This week</span><span>Files this hour</span><span>Tier</span></div>
      <ul>{times(rowsOf("usage", 4), (i) => (
        <li className="usage-row">
          <div className="usage-person"><Skeleton className="size-8 shrink-0 rounded-full" />
            <div className="min-w-0"><p className="text-sm leading-5"><Bar className={cn("max-w-full", width(i))} /></p><p className="usage-meta"><Bar className="w-20" /></p></div>
          </div>
          {[["five", "Current 5 hours"], ["week", "This week"]].map(([area, name]) => (
            <div key={area} className="usage-reading" data-area={area}>
              <span className="usage-label">{name}</span>
              <p className="usage-amount"><Bar className="w-24" /></p><div className="usage-track" /><p className="usage-meta"><Bar className="w-20" /></p>
            </div>
          ))}
          <div className="usage-reading" data-area="moved"><span className="usage-label">Files this hour</span><p className="usage-moved"><Bar className="w-24" /></p></div>
          <div data-area="tier"><Bar className="w-8" /></div>
        </li>
      ))}</ul>
    </Loading>
  );
}

export function VoicesSkeleton() {
  return (
    <Loading label="Loading voices">
      <div className="flex flex-col gap-4 sm:gap-5">
        <div className="grid grid-cols-2 gap-2.5">{[0, 1].map((i) => (
          <div key={i} className="grid min-h-14 content-center gap-2 rounded-xl bg-hover px-2.5 sm:min-h-16 sm:px-4"><Skeleton className="w-14" /><Skeleton className="w-20" /></div>
        ))}</div>
        <div className="flex gap-2"><Skeleton className="h-9 w-32 rounded-lg max-sm:flex-1" /><Skeleton className="h-9 w-32 rounded-lg max-sm:flex-1" /></div>
        <div className="py-1"><Skeleton className="w-32" /></div>
        <div className="grid gap-2 md:grid-cols-2">{times(8, (i) => (
          <div className="flex h-16 items-center gap-3 rounded-xl px-3"><Skeleton className="size-9 shrink-0 rounded-full" />
            <div className="grid flex-1 gap-2"><Skeleton className={cn("max-w-full", width(i))} /><Skeleton className="w-24" /></div></div>
        ))}</div>
      </div>
    </Loading>
  );
}

/** Rows of settings. */
export function SettingsRowsSkeleton({ label, count = 3 }: { label: string; count?: number }) {
  return (
    <Loading label={label}>
      {times(count, (i) => (
        <div className="setting-row"><div className="min-w-0">
          <p className="setting-name"><Bar className={width(i)} /></p><p className="setting-about"><Bar className="w-44 max-w-full" /></p>
        </div><Bar className="w-14" /></div>
      ))}
    </Loading>
  );
}

/** The chats in the sidebar. */
export function ChatRowsSkeleton({ count }: { count: number }) {
  const own = usePlaceholder();
  return (
    <div aria-hidden="true" style={own.style} className="grid gap-0.5">
      {times(count, (i) => <div className="flex min-h-9.5 items-center px-[0.8125rem] py-1 text-[0.84rem] lg:min-h-8.5"><Bar className={cn("max-w-full", width(i))} /></div>)}
    </div>
  );
}
