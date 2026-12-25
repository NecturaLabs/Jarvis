import * as React from "react";
import {
  ArrowUp, ArrowUpDown, Download, File, FileArchive, FileCode2, FileImage,
  FileSpreadsheet, FileText, Folder, FolderOpen, LayoutGrid, List, Search,
} from "@/lib/icons";
import { formatBytes } from "@/lib/api";
import { folderEntries, type FileLayout, type FileOrder } from "@/lib/fileBrowser";
import { useWorkspaceTime } from "@/lib/sentTime";
import { cn, keepUnits } from "@/lib/utils";
import { BidiText } from "@/components/BidiText";
import { langFromPath, prettyLang } from "@/markdown/highlight";
import type { WorkspaceEntry } from "@/types";

export function describe(entry: WorkspaceEntry) {
  if (entry.kind === "dir" && entry.path === "artifacts") return { icon: FolderOpen, type: "Saved work" };
  if (entry.kind === "dir") return { icon: Folder, type: "Folder" };
  const ext = entry.name.split(".").pop()?.toLowerCase();
  if (ext && ["jpg", "jpeg", "gif", "bmp", "png", "webp", "svg"].includes(ext)) {
    return { icon: FileImage, type: "Image" };
  }
  if (ext && ["csv", "tsv", "xlsx"].includes(ext)) return { icon: FileSpreadsheet, type: "Spreadsheet" };
  if (ext && ["zip", "gz", "tar"].includes(ext)) return { icon: FileArchive, type: "Archive" };
  if (ext && ["docx", "pdf", "md", "txt"].includes(ext)) {
    return { icon: FileText, type: ext === "md" ? "Markdown" : ext.toUpperCase() };
  }
  const lang = langFromPath(entry.path);
  return lang ? { icon: FileCode2, type: prettyLang(lang) } : { icon: File, type: "File" };
}

interface BrowserProps {
  layout: FileLayout;
  onLayoutChange: (layout: FileLayout) => void;
  folder: string;
  entries: WorkspaceEntry[];
  truncated?: boolean;
  selected: string;
  parent?: () => void;
  open: (entry: WorkspaceEntry, trigger: HTMLButtonElement) => void;
  download: (path: string, format: "raw" | "zip", filename: string) => void;
}

export function FileBrowser({ layout, onLayoutChange, folder, entries, truncated, selected, parent, open, download }: BrowserProps) {
  const { order, grid } = layout;
  const modified = useWorkspaceTime();
  const [query, setQuery] = React.useState<string>(() => {
    const saved = typeof history !== "undefined" && history.state?.listReturn;
    return saved?.folder === folder && typeof saved.query === "string" ? saved.query : "";
  });
  const items = React.useMemo(() => folderEntries(entries, query, order, !folder, truncated), [entries, query, order, folder, truncated]);
  const search = React.useRef<HTMLInputElement>(null);

  return (
    <div className="file-browser">
      <div className="file-filter">
        {parent && <button type="button" aria-label="Parent folder" title="Parent folder" onClick={parent}>
          <ArrowUp aria-hidden="true" />
        </button>}
        <label className="relative flex min-w-0 flex-1 items-center">
          <Search aria-hidden="true" className="pointer-events-none absolute start-2.5 text-muted-foreground" />
          <input ref={search} type="search" value={query} onChange={e => setQuery(e.target.value)}
            aria-label="Search this folder" placeholder="Search" autoComplete="off" spellCheck={false}
            className="jarvis-field min-h-9 w-full rounded-lg border pe-2 ps-8 text-base sm:text-sm pointer-coarse:min-h-11" />
        </label>
        <label className="file-order relative flex items-center">
          <ArrowUpDown aria-hidden="true" className="pointer-events-none absolute start-2.5" />
          <select value={order} aria-label="Sort files" title="Sort files" onChange={e => onLayoutChange({ grid, order: e.currentTarget.value as FileOrder })}>
            <option value="name">Name</option>
            <option value="recent">Newest</option>
            <option value="size">Largest</option>
          </select>
        </label>
        <button type="button" onClick={() => onLayoutChange({ grid: !grid, order })} title={grid ? "List view" : "Grid view"}
          aria-label={grid ? "List view" : "Grid view"}>
          {grid ? <List aria-hidden="true" /> : <LayoutGrid aria-hidden="true" />}
        </button>
      </div>
      {truncated && <p role="status" className="px-3 text-xs text-muted-foreground">Showing the first {entries.length} entries. Search covers these items.</p>}
      {!grid && items.length > 0 && (
        <div className="file-columns text-xs font-medium text-muted-foreground" aria-hidden="true">
          <span>Name</span><span>Contents</span><span>Modified</span><span>Size</span>
        </div>
      )}
      <ul aria-label="Workspace files" className={grid ? "file-tiles" : "file-rows"}>
        {items.map(entry => {
          const folder = entry.kind === "dir";
          const permanent = folder && entry.path === "artifacts";
          const { icon: Icon, type } = describe(entry);
          const total = entry.totals;
          const count = total ? `${total.files.toLocaleString()} ${total.files === 1 ? "file" : "files"}` : "";
          const size = folder ? total ? formatBytes(total.bytes) : "—" : formatBytes(entry.size);
          const when = entry.mtime ? new Date(entry.mtime * 1000) : null;
          const filename = folder ? entry.name + ".zip" : entry.name;
          return (
            <li key={entry.kind + entry.path} className={cn("file-entry", selected === entry.path && "bg-active")}>
              <button type="button" data-entry={entry.path} title={entry.name} aria-label={permanent ? "Artifacts" : undefined} aria-description={folder && count ? `${count}, ${size}` : undefined} aria-current={selected === entry.path || undefined}
                className="file-open" onClick={event => open(entry, event.currentTarget)}
                onKeyDown={event => {
                  if (!["ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) return;
                  event.preventDefault();
                  const rows = Array.from(event.currentTarget.closest("ul")!.querySelectorAll<HTMLButtonElement>("[data-entry]"));
                  const index = rows.indexOf(event.currentTarget);
                  const next = event.key === "Home" ? 0 : event.key === "End" ? rows.length - 1
                    : index + (event.key === "ArrowUp" ? -1 : 1);
                  rows[next]?.focus();
                }}>
                <span className="file-name">
                  <Icon aria-hidden="true" className={cn("shrink-0", folder ? "fill-accent-tint text-accent-text" : "text-muted-foreground")} />
                  <span dir="auto" className="line-clamp-2 min-w-0 wrap-anywhere"><BidiText text={entry.name} /></span>
                </span>
                <span className="file-type">{count || type}</span>
                <span className="file-date">{when ? (
                  <time dateTime={when.toISOString()}>{keepUnits(modified.format(when))}</time>
                ) : permanent ? "" : "—"}</span>
                <span className="file-size tabular-nums">
                  {count && <span className="compact-count">{count}</span>}
                  <span>{size}</span>
                </span>
              </button>
              <div className="file-actions">
                {(!permanent || entries.some(item => item.kind === "dir" && item.path === "artifacts")) && (
                <button type="button" title={`Download ${filename}`} aria-label={`Download ${filename}`}
                  onClick={() => download(entry.path, folder ? "zip" : "raw", filename)}>
                  <Download aria-hidden="true" />
                </button>
                )}
              </div>
            </li>
          );
        })}
      </ul>
      {items.length === 0 && (
        <div className="grid justify-items-center gap-2 px-4 py-10 text-center text-sm text-muted-foreground">
          <p role="status">{query ? "No matching items in this folder." : "This folder is empty."}</p>
          {query && <button type="button" className="min-h-10 text-accent-text underline" onClick={() => {
            setQuery("");
            search.current?.focus();
          }}>Clear search</button>}
        </div>
      )}
    </div>
  );
}
