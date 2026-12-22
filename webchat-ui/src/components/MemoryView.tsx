import * as React from "react";
import { Search, Trash2, X } from "lucide-react";
import { useReloadOnReturn } from "@/lib/refreshable";
import { LoadError } from "@/components/ui/load-error";
import { PageActions } from "@/components/ui/page-actions";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { EmptyState, MemoryArt } from "@/components/ui/empty-state";
import { ActionsSkeleton, MemoryListSkeleton } from "@/components/ui/skeleton";
import { numberFormat } from "@/lib/api";
import { detectTextDir } from "@/lib/utils";
import { BidiText } from "@/components/BidiText";
import type { MemoryItem, NoteItem } from "@/types";

const MEMORY_DAY = new Intl.DateTimeFormat(undefined, {
  day: "numeric",
  month: "short",
  year: "numeric",
});

/** When it was saved and how often it has helped: "Dec 13, 2026, used on 2 days". */
function formatMeta(item: MemoryItem): string {
  const day = MEMORY_DAY.format(new Date(item.changed));
  return item.recalled ? `${day}, used on ${item.recalled} day${item.recalled === 1 ? "" : "s"}` : day;
}

function ForgetButton({ text, disabled, onForget }: { text: string; disabled: boolean; onForget: () => void }) {
  return (
    <button type="button" title="Forget" aria-label={`Forget “${text.slice(0, 60)}”`} disabled={disabled}
      onClick={onForget} className="memory-forget">
      <Trash2 className="size-4" aria-hidden="true" />
    </button>
  );
}

interface MemoryViewProps {
  actionHost?: HTMLElement | null;
  items: MemoryItem[];
  notes: NoteItem[];
  count: number;
  more: boolean;
  query: string;
  loading: boolean;
  /** Something was loaded before, so what is on screen can stay while it loads again. */
  loaded: boolean;
  /** The list on screen still answers the search before this one. */
  searching: boolean;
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

export function MemoryView({
  items,
  notes,
  count,
  more,
  query,
  loading,
  loaded,
  searching,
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
  actionHost,
}: MemoryViewProps) {
  const [draftQuery, setDraftQuery] = React.useState(query);
  const inputRef = React.useRef<HTMLInputElement | null>(null);
  const [picking, setPicking] = React.useState(false);
  const searchDir = React.useMemo(() => detectTextDir(draftQuery), [draftQuery]);

  React.useEffect(() => {
    setDraftQuery(query);
  }, [query]);

  const replacing = searching || draftQuery.trim() !== query.trim();
  const pending = loading || replacing;
  const actionsDisabled = pending || stale;
  // The server searches what Jarvis remembers; the instructions, all loaded, are searched here.
  const words = query.trim().toLocaleLowerCase();
  const shownNotes = words ? notes.filter((note) => note.text.toLocaleLowerCase().includes(words)) : notes;
  const selectedCount = items.filter((it) => selectedIds.has(it.id)).length;
  // Coming back to a selection made before shows it, still ready to act on.
  const selecting = picking || selectedCount > 0;
  const allState: boolean | "indeterminate" =
    items.length > 0 && selectedCount === items.length
      ? true
      : selectedCount > 0
        ? "indeterminate"
        : false;

  useReloadOnReturn(() => { if (!selectedCount) onReload(); });
  const stopSelecting = () => { setPicking(false); onToggleSelectAll(false); };

  const clearSearch = () => {
    setDraftQuery("");
    onSearchImmediate("");
    inputRef.current?.focus();
  };

  const settled = loaded && !replacing && !errorText;
  const nothingKept = settled && !query && !draftQuery && !items.length && !notes.length;

  return (
    <section
      aria-label="Memories"
      className="flex min-h-0 flex-1 flex-col overflow-hidden"
    >
      <PageActions host={actionHost}>
        {items.length ? (
          <Button variant="secondary" size="sm" disabled={replacing && !selecting} onClick={() => selecting ? stopSelecting() : setPicking(true)}>
            {selecting ? "Done" : "Select"}
          </Button>
        ) : loaded || errorText ? null : <ActionsSkeleton view="memory" />}
      </PageActions>
      <div className="page-column shrink-0 pb-0" hidden={nothingKept}>
        <form
          role="search"
          dir={searchDir}
          onSubmit={(e) => {
            e.preventDefault();
            onSearchImmediate(draftQuery.trim());
          }}
          className="composer-field flex min-w-0 flex-1 items-center gap-2 rounded-lg border ps-3 pe-1.5"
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
            className="search-input min-h-9.5 pointer-coarse:min-h-11 min-w-0 flex-1 border-0 bg-transparent py-1 text-base text-foreground placeholder:text-muted-foreground focus:outline-none focus-visible:outline-none md:pointer-fine:min-h-9 md:text-sm"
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

      </div>

      {errorText && !replacing ? (
        <div className="page-column shrink-0 pb-0">
          <LoadError text={errorText + (stale ? " Showing the last loaded results." : "")} onRetry={onReload} />
        </div>
      ) : null}

      <div aria-busy={pending} className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
        <div className="page-column grid min-w-0 gap-6 pt-4 pb-8">
          {shownNotes.length > 0 ? (
            <section aria-labelledby="instructions-heading">
              <h2 id="instructions-heading" className="setting-group">Instructions for every chat</h2>
              <ul className="memory-list">
                {shownNotes.map((note) => (
                  <li key={`${note.number}:${note.text}`}>
                    <p dir="auto" className="memory-text"><BidiText text={note.text} /></p>
                    <ForgetButton text={note.text} disabled={actionsDisabled} onForget={() => onRequestForgetNote(note)} />
                  </li>
                ))}
              </ul>
            </section>
          ) : null}

          {!items.length && (loaded ? replacing : loading) ? (
            <MemoryListSkeleton />
          ) : items.length > 0 ? (
            <section aria-labelledby="memories-heading" className="list-refresh" data-old={replacing || undefined}>
              <h2 id="memories-heading" className="setting-group">
                {query ? "Results" : "What Jarvis remembers"}{replacing ? null : <span className="ms-2 font-normal tabular-nums">{numberFormat.format(count)}</span>}
              </h2>
              {selecting ? (
                <div className="memory-selecting">
                  <label className="flex min-h-9 cursor-pointer items-center gap-2.5 text-sm pointer-coarse:min-h-11">
                    <Checkbox checked={allState} disabled={actionsDisabled} onCheckedChange={(v) => onToggleSelectAll(v === true)} />
                    Select all shown
                  </label>
                  <Button variant="destructive-outline" size="sm" disabled={actionsDisabled || !selectedCount}
                    onClick={() => onRequestForget(items.filter((it) => selectedIds.has(it.id)))}>
                    {selectedCount ? `Forget ${selectedCount}` : "Forget"}
                  </Button>
                </div>
              ) : null}
              <ul aria-label="Memories" className="memory-list">
                {items.map((item) => (
                  <li key={item.id} data-picked={selectedIds.has(item.id) || undefined}>
                    {selecting ? (
                      <Checkbox className="mt-1" checked={selectedIds.has(item.id)} disabled={actionsDisabled}
                        onCheckedChange={() => onToggleSelect(item.id)} aria-label={`Select “${item.text.slice(0, 60)}”`} />
                    ) : null}
                    <div className="min-w-0 flex-1">
                      <p dir="auto" className="memory-text" onClick={selecting && !actionsDisabled ? () => onToggleSelect(item.id) : undefined}><BidiText text={item.text} /></p>
                      <p className="memory-meta">
                        <span>{formatMeta(item)}</span>
                        {item.topics.map((topic) => (
                          <button key={topic} type="button" title={`Show memories about “${topic}”`} onClick={() => {
                            setDraftQuery(topic);
                            onSearchImmediate(topic);
                          }}>{topic}</button>
                        ))}
                        {item.outside ? (
                          <span className="text-warn" title="A web page, a file or a command's output was in the request that saved it.">
                            Saved while reading outside text
                          </span>
                        ) : null}
                      </p>
                    </div>
                    {selecting ? null : <ForgetButton text={item.text} disabled={actionsDisabled} onForget={() => onRequestForget([item])} />}
                  </li>
                ))}
              </ul>
            </section>
          ) : nothingKept ? (
            <EmptyState art={<MemoryArt />} title="No memories yet">
              Tell Jarvis something worth keeping and it will use it when it helps. You can read or forget any memory here.
            </EmptyState>
          ) : settled && shownNotes.length === 0 ? (
            <div className="flex flex-col items-center gap-3 px-5 py-12 text-center text-sm text-muted-foreground">
              <p>Nothing about “<bdi>{query}</bdi>”.</p>
              <Button variant="secondary" size="sm" onClick={clearSearch}>Clear search</Button>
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
