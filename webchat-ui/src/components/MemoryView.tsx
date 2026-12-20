import * as React from "react";
import { RotateCw, Search, Trash2, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { MemoryListSkeleton } from "@/components/ui/skeleton";
import { numberFormat } from "@/lib/api";
import { cn, detectTextDir } from "@/lib/utils";
import type { MemoryItem, NoteItem } from "@/types";

const MEMORY_DAY = new Intl.DateTimeFormat(undefined, {
  day: "numeric",
  month: "short",
  year: "numeric",
});

function formatMeta(item: MemoryItem): string {
  const parts = [`Saved ${MEMORY_DAY.format(new Date(item.saved))}`];
  if (item.changed !== item.saved) {
    parts.push(`changed ${MEMORY_DAY.format(new Date(item.changed))}`);
  }
  parts.push(
    item.recalled
      ? `recalled on ${item.recalled} day${item.recalled === 1 ? "" : "s"}`
      : "not recalled yet",
  );
  return parts.join(" · ");
}

interface MemoryViewProps {
  items: MemoryItem[];
  notes: NoteItem[];
  count: number;
  more: boolean;
  query: string;
  loading: boolean;
  refreshing: boolean;
  errorText: string;
  stale?: boolean;
  selectedIds: Set<string>;
  onSearchChange: (q: string) => void;
  onSearchImmediate: (q: string) => void;
  onReload: () => void;
  onLoadMore: () => void;
  onToggleSelect: (id: string) => void;
  onToggleSelectAll: (checked: boolean) => void;
  onRequestForget: (items: MemoryItem[]) => void;
  onRequestForgetNote: (note: NoteItem) => void;
}

function InstructionList({
  notes,
  dimmed,
  onRequestForget,
}: {
  notes: NoteItem[];
  dimmed: boolean;
  onRequestForget: (note: NoteItem) => void;
}) {
  return (
    <section
      aria-labelledby="instructions-heading"
      className="overflow-hidden rounded-xl border border-border bg-surface"
    >
      <div className="flex flex-wrap items-baseline gap-x-2.5 gap-y-0.5 border-b border-border bg-subtle px-3 py-2 sm:px-3.5">
        <h2 id="instructions-heading" className="m-0 text-xs font-semibold text-foreground">
          Instructions
        </h2>
        <p className="m-0 text-xs text-muted-foreground">How you asked Jarvis to act, in every chat</p>
      </div>
      <ul
        aria-label="Instructions"
        className={cn(
          "m-0 grid list-none divide-y divide-border p-0 transition-opacity",
          dimmed && "opacity-60",
        )}
      >
        {notes.map((note) => (
          <li
            key={`${note.number}:${note.text}`}
            className="grid grid-cols-[minmax(0,1fr)_auto] items-start gap-3 px-3 py-2.5 hover:bg-subtle/70 sm:px-3.5 sm:py-3"
          >
            <p dir="auto" className="m-0 min-w-0 pt-1 text-[0.92rem] leading-relaxed text-foreground sm:text-[0.94rem]">
              {note.text}
            </p>
            <button
              type="button"
              title="Forget"
              aria-label={`Forget “${note.text.slice(0, 60)}”`}
              disabled={dimmed}
              onClick={() => onRequestForget(note)}
              className="hit-expand inline-grid size-8.5 shrink-0 place-items-center rounded-lg text-muted-foreground transition-colors hover:bg-hover hover:text-error-text"
            >
              <Trash2 className="size-4" aria-hidden="true" />
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}

export function MemoryView({
  items,
  notes,
  count,
  more,
  query,
  loading,
  refreshing,
  errorText,
  stale = false,
  selectedIds,
  onSearchChange,
  onSearchImmediate,
  onReload,
  onLoadMore,
  onToggleSelect,
  onToggleSelectAll,
  onRequestForget,
  onRequestForgetNote,
}: MemoryViewProps) {
  const [draftQuery, setDraftQuery] = React.useState(query);
  const inputRef = React.useRef<HTMLInputElement | null>(null);
  const searchDir = React.useMemo(() => detectTextDir(draftQuery), [draftQuery]);

  React.useEffect(() => {
    setDraftQuery(query);
  }, [query]);

  const replacing = refreshing || draftQuery.trim() !== query.trim();
  const pending = loading || replacing;
  const actionsDisabled = pending || stale;
  const selectedCount = items.filter((it) => selectedIds.has(it.id)).length;
  const allState: boolean | "indeterminate" =
    items.length > 0 && selectedCount === items.length
      ? true
      : selectedCount > 0
        ? "indeterminate"
        : false;

  const clearSearch = () => {
    setDraftQuery("");
    onSearchImmediate("");
    inputRef.current?.focus();
  };

  return (
    <section
      aria-label="Memory"
      className="flex min-h-0 flex-1 flex-col overflow-hidden"
    >
      <div className="flex items-center justify-between gap-2 border-b border-border bg-subtle px-3 py-1.5 md:px-5 md:py-2">
        <form
          role="search"
          dir={searchDir}
          onSubmit={(e) => {
            e.preventDefault();
            onSearchImmediate(draftQuery.trim());
          }}
          className="composer-field flex min-w-0 flex-1 items-center gap-2 rounded-xl border ps-3 pe-1.5 shadow-field sm:max-w-md"
        >
          <Search
            className="pointer-events-none size-4 shrink-0 text-muted-foreground"
            aria-hidden="true"
          />
          <label htmlFor="memory-search" className="sr-only">
            Search memories
          </label>
          <input
            ref={inputRef}
            id="memory-search"
            type="search"
            dir="auto"
            maxLength={200}
            autoComplete="off"
            spellCheck={false}
            placeholder="Search memories…"
            value={draftQuery}
            onChange={(e) => {
              setDraftQuery(e.target.value);
              onSearchChange(e.target.value);
            }}
            className="search-input min-h-9.5 min-w-0 flex-1 border-0 bg-transparent py-1 text-base text-foreground placeholder:text-muted-foreground focus:outline-none focus-visible:outline-none md:min-h-9 md:text-sm"
          />
          {draftQuery ? (
            <button
              type="button"
              onClick={clearSearch}
              aria-label="Clear search"
              className="hit-expand inline-grid size-7 shrink-0 place-items-center rounded-md text-muted-foreground transition-colors hover:bg-hover hover:text-foreground"
            >
              <X className="size-3.5" aria-hidden="true" />
            </button>
          ) : null}
        </form>

        <div className="flex shrink-0 items-center gap-1.5 sm:gap-2.5">
          {!replacing && count > 0 ? (
            <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
              {numberFormat.format(count)} kept
            </span>
          ) : null}
          <Button
            variant="ghost"
            size="sm"
            aria-label="Reload memories"
            title="Reload"
            disabled={pending}
            onClick={onReload}
            className="hit-expand size-8.5 p-0 sm:h-8 sm:w-auto sm:px-2.5"
          >
            <RotateCw
              className={cn("size-3.5", pending && "motion-safe:animate-spin")}
              aria-hidden="true"
            />
            <span className="hidden sm:inline">Reload</span>
          </Button>
        </div>
      </div>

      {errorText && !replacing ? (
        <p role="alert" className="border-b border-border px-4 py-2 text-sm text-error-text break-words">
          {errorText}{stale ? " Showing the last loaded results." : ""}
        </p>
      ) : null}

      <div aria-busy={pending} className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-3.5 py-4 pb-8 md:px-6">
        <div className="mx-auto grid max-w-[52rem] gap-3.5">
          <p className="text-[0.8125rem] leading-relaxed text-muted-foreground sm:text-sm">
            What Jarvis remembers about you across chats, and the instructions you gave it. Select
            any topic pill to filter. Forgetting a memory permanently wipes its words.
          </p>

          {notes.length > 0 ? (
            <InstructionList notes={notes} dimmed={actionsDisabled} onRequestForget={onRequestForgetNote} />
          ) : null}

          {replacing || (loading && items.length === 0) ? (
            <MemoryListSkeleton />
          ) : items.length > 0 ? (
            <div className="overflow-hidden rounded-xl border border-border bg-surface">
              <div className="flex flex-wrap items-center gap-2.5 border-b border-border bg-subtle px-3 py-1.5 sm:gap-3 sm:px-3.5 sm:py-2">
                <label className="flex min-h-8 cursor-pointer items-center gap-2.5 text-xs font-medium text-muted-foreground">
                  <Checkbox
                    checked={allState}
                    disabled={actionsDisabled}
                    onCheckedChange={(v) => onToggleSelectAll(v === true)}
                  />
                  <span>Select all shown</span>
                </label>
                <span className="flex-1 text-xs tabular-nums text-muted-foreground" role="status">
                  {selectedCount ? `${selectedCount} selected` : ""}
                </span>
                <Button
                  variant={selectedCount > 0 ? "destructive-outline" : "outline"}
                  size="sm"
                  disabled={actionsDisabled || selectedCount === 0}
                  onClick={() =>
                    onRequestForget(items.filter((it) => selectedIds.has(it.id)))
                  }
                  className="hit-expand-sm min-h-8"
                >
                  {selectedCount > 0 ? `Forget selected (${selectedCount})` : "Forget selected"}
                </Button>
              </div>

              <ul
                aria-label="Memories"
                className={cn(
                  "m-0 grid list-none divide-y divide-border p-0 transition-opacity",
                  loading && "opacity-60",
                )}
              >
                {items.map((item) => {
                  const picked = selectedIds.has(item.id);
                  return (
                    <li
                      key={item.id}
                      className={cn(
                        "grid grid-cols-[auto_minmax(0,1fr)] items-start gap-x-2.5 gap-y-2 px-3 py-3 transition-colors sm:grid-cols-[auto_minmax(0,1fr)_auto] sm:gap-3 sm:px-3.5 sm:py-3.5",
                        picked ? "bg-accent-tint" : "hover:bg-subtle/70",
                      )}
                    >
                      <div className="pt-0.5">
                        <Checkbox
                          checked={picked}
                          disabled={actionsDisabled}
                          onCheckedChange={() => onToggleSelect(item.id)}
                          aria-label={`Select “${item.text.slice(0, 60)}”`}
                        />
                      </div>

                      <div className="grid min-w-0 gap-1.5">
                        <div className="flex items-start justify-between gap-2">
                          <p dir="auto" className="min-w-0 flex-1 text-[0.92rem] leading-relaxed text-foreground sm:text-[0.94rem]">
                            {item.text}
                          </p>
                          <button
                            type="button"
                            title="Forget"
                            aria-label={`Forget “${item.text.slice(0, 60)}”`}
                            disabled={actionsDisabled}
                            onClick={() => onRequestForget([item])}
                            className="hit-expand -mt-0.5 -mr-1 inline-grid size-8 shrink-0 place-items-center rounded-lg text-muted-foreground transition-colors hover:bg-hover hover:text-error-text sm:hidden"
                          >
                            <Trash2 className="size-3.5" aria-hidden="true" />
                          </button>
                        </div>
                        <p className="text-[0.73rem] tabular-nums text-muted-foreground sm:text-xs">
                          {formatMeta(item)}
                        </p>
                        {item.topics.length > 0 || item.outside ? (
                          <ul
                            aria-label="Found by"
                            className="m-0 flex list-none flex-wrap items-center gap-1.5 p-0 pt-0.5"
                          >
                            {item.topics.map((topic) => (
                              <li key={topic}>
                                <button
                                  type="button"
                                  title={`Filter memories by “${topic}”`}
                                  onClick={() => {
                                    setDraftQuery(topic);
                                    onSearchImmediate(topic);
                                  }}
                                  className="hit-expand-sm inline-flex min-h-6.5 items-center justify-center rounded-full border border-border bg-subtle px-2.5 text-[11.5px] font-medium text-muted-foreground transition-colors hover:border-border-strong hover:bg-hover hover:text-foreground"
                                >
                                  {topic}
                                </button>
                              </li>
                            ))}
                            {item.outside ? (
                              <li>
                                <Badge
                                  variant="warn"
                                  title="A web page, a file or a command's output was in the request that saved it."
                                >
                                  Saved while reading outside text
                                </Badge>
                              </li>
                            ) : null}
                          </ul>
                        ) : null}
                      </div>

                      <button
                        type="button"
                        title="Forget"
                        aria-label={`Forget “${item.text.slice(0, 60)}”`}
                        disabled={actionsDisabled}
                        onClick={() => onRequestForget([item])}
                        className="hidden size-8.5 place-items-center rounded-lg text-muted-foreground transition-colors hover:bg-hover hover:text-error-text sm:inline-grid"
                      >
                        <Trash2 className="size-4" aria-hidden="true" />
                      </button>
                    </li>
                  );
                })}
              </ul>
            </div>
          ) : !pending && !errorText && (query || notes.length === 0) ? (
            <div className="flex flex-col items-center gap-3 rounded-xl border border-dashed border-border px-5 py-10 text-center text-sm text-muted-foreground">
              <p>
                {query
                  ? `No matching memories for “${query}”.`
                  : "Nothing kept yet. Ask Jarvis to remember something and it shows here."}
              </p>
              {query ? (
                <Button variant="secondary" size="sm" onClick={clearSearch}>
                  Clear search
                </Button>
              ) : null}
            </div>
          ) : null}

          {more && !replacing ? (
            <div className="flex justify-center">
              <Button variant="ghost" disabled={actionsDisabled} onClick={onLoadMore}>
                Show more
              </Button>
            </div>
          ) : null}
        </div>
      </div>
    </section>
  );
}
