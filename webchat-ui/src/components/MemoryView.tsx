import * as React from "react";
import { RotateCw, Search, Trash2, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { MemoryListSkeleton } from "@/components/ui/skeleton";
import { numberFormat } from "@/lib/api";
import { cn, detectTextDir } from "@/lib/utils";
import type { MemoryItem } from "@/types";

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
  count: number;
  more: boolean;
  query: string;
  loading: boolean;
  refreshing: boolean;
  errorText: string;
  selectedIds: Set<string>;
  onSearchChange: (q: string) => void;
  onSearchImmediate: (q: string) => void;
  onReload: () => void;
  onLoadMore: () => void;
  onToggleSelect: (id: string) => void;
  onToggleSelectAll: (checked: boolean) => void;
  onRequestForget: (items: MemoryItem[]) => void;
}

export function MemoryView({
  items,
  count,
  more,
  query,
  loading,
  refreshing,
  errorText,
  selectedIds,
  onSearchChange,
  onSearchImmediate,
  onReload,
  onLoadMore,
  onToggleSelect,
  onToggleSelectAll,
  onRequestForget,
}: MemoryViewProps) {
  const [draftQuery, setDraftQuery] = React.useState(query);
  const inputRef = React.useRef<HTMLInputElement | null>(null);
  const searchDir = React.useMemo(() => detectTextDir(draftQuery), [draftQuery]);

  React.useEffect(() => {
    setDraftQuery(query);
  }, [query]);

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
      aria-label="Memories"
      aria-busy={loading}
      className="flex min-h-0 flex-1 flex-col overflow-hidden"
    >
      <div className="flex items-center justify-between gap-2 border-b border-border bg-subtle px-3 py-2 md:px-5">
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
            className="search-input min-h-11 min-w-0 flex-1 border-0 bg-transparent py-1.5 text-sm text-foreground placeholder:text-muted-foreground focus:outline-none focus-visible:outline-none md:min-h-9"
          />
          {draftQuery ? (
            <button
              type="button"
              onClick={clearSearch}
              aria-label="Clear search"
              className="inline-grid size-10 shrink-0 place-items-center rounded-md text-muted-foreground transition-colors hover:bg-hover hover:text-foreground md:size-7"
            >
              <X className="size-3.5" aria-hidden="true" />
            </button>
          ) : null}
        </form>

        <div className="flex shrink-0 items-center gap-1.5 sm:gap-2.5">
          {count > 0 ? (
            <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
              {numberFormat.format(count)} kept
            </span>
          ) : null}
          <Button
            variant="ghost"
            size="sm"
            aria-label="Reload memories"
            title="Reload"
            disabled={loading}
            onClick={onReload}
            className="min-h-11 min-w-11 px-2.5 sm:min-h-8 sm:min-w-0"
          >
            <RotateCw
              className={cn("size-4 sm:size-3.5", loading && "motion-safe:animate-spin")}
              aria-hidden="true"
            />
            <span className="hidden sm:inline">Reload</span>
          </Button>
        </div>
      </div>

      {errorText ? (
        <p role="alert" className="border-b border-border px-4 py-2 text-sm text-error-text break-words">
          {errorText}
        </p>
      ) : null}

      <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-3.5 py-4 pb-8 md:px-6">
        <div className="mx-auto grid max-w-[52rem] gap-3.5">
          <p className="text-sm leading-relaxed text-muted-foreground">
            What Jarvis remembers about you across chats. Select any topic pill to filter. Forgetting
            a memory permanently wipes its words.
          </p>

          {refreshing || (loading && items.length === 0) ? (
            <MemoryListSkeleton />
          ) : items.length > 0 ? (
            <div className="overflow-hidden rounded-xl border border-border bg-surface">
              <div className="flex flex-wrap items-center gap-3 border-b border-border bg-subtle px-3.5 py-2">
                <label className="flex min-h-11 cursor-pointer items-center gap-2.5 text-xs font-medium text-muted-foreground md:min-h-8">
                  <Checkbox
                    checked={allState}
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
                  disabled={selectedCount === 0}
                  onClick={() =>
                    onRequestForget(items.filter((it) => selectedIds.has(it.id)))
                  }
                  className="min-h-11 md:min-h-8"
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
                        "grid grid-cols-[auto_minmax(0,1fr)_auto] items-start gap-3 px-3.5 py-3.5 transition-colors",
                        picked ? "bg-accent-tint" : "hover:bg-subtle/70",
                      )}
                    >
                      <div className="pt-0.5">
                        <Checkbox
                          checked={picked}
                          onCheckedChange={() => onToggleSelect(item.id)}
                          aria-label={`Select “${item.text.slice(0, 60)}”`}
                        />
                      </div>

                      <div className="grid min-w-0 gap-1.5">
                        <p dir="auto" className="text-[0.94rem] leading-relaxed text-foreground">
                          {item.text}
                        </p>
                        <p className="text-xs tabular-nums text-muted-foreground">
                          {formatMeta(item)}
                        </p>
                        {item.topics.length > 0 || item.outside ? (
                          <ul
                            aria-label="Found by"
                            className="m-0 flex list-none flex-wrap gap-1.5 p-0 pt-0.5"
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
                                  className="inline-flex min-h-10 min-w-11 items-center justify-center rounded-full border border-border bg-subtle px-3 text-xs text-muted-foreground transition-colors hover:border-border-strong hover:bg-hover hover:text-foreground md:min-h-7 md:min-w-0 md:px-2.5"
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
                        onClick={() => onRequestForget([item])}
                        className="inline-grid size-11 place-items-center rounded-lg text-muted-foreground transition-colors hover:bg-hover hover:text-error-text md:size-8.5"
                      >
                        <Trash2 className="size-4" aria-hidden="true" />
                      </button>
                    </li>
                  );
                })}
              </ul>
            </div>
          ) : !loading ? (
            <div className="flex flex-col items-center gap-3 rounded-xl border border-dashed border-border px-5 py-10 text-center text-sm text-muted-foreground">
              <p>
                {query
                  ? `No memory shares a word with “${query}”.`
                  : "Nothing kept yet. Ask Jarvis to remember something and it shows here."}
              </p>
              {query ? (
                <Button variant="secondary" size="sm" onClick={clearSearch}>
                  Clear search
                </Button>
              ) : null}
            </div>
          ) : null}

          {more ? (
            <div className="flex justify-center">
              <Button variant="ghost" onClick={onLoadMore}>
                Show more
              </Button>
            </div>
          ) : null}
        </div>
      </div>
    </section>
  );
}
