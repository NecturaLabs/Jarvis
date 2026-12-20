import type { WorkspaceEntry, WorkspaceFileData } from "@/types";

export type FileOrder = "name" | "size" | "recent";
export interface FileLayout { grid: boolean; order: FileOrder }
const names = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

export function folderEntries(rows: readonly WorkspaceEntry[], query: string, order: FileOrder, root = false) {
  const term = query.trim().toLocaleLowerCase();
  const pinned = (row: WorkspaceEntry) => root && row.kind === "dir" && row.path === "artifacts";
  const entries = rows.filter(row => !pinned(row) && row.name.toLocaleLowerCase().includes(term));
  entries.sort((a, b) => {
    if (a.kind !== b.kind) return a.kind === "dir" ? -1 : 1;
    const difference = order === "size" && a.kind === "file" ? b.size - a.size
      : order === "recent" ? (b.mtime ?? 0) - (a.mtime ?? 0) : 0;
    return difference || names.compare(a.name, b.name);
  });
  if (root && "artifacts".includes(term)) {
    const backing = rows.find(pinned);
    entries.unshift({ ...backing, name: "Artifacts", kind: "dir", path: "artifacts", size: 0 });
  }
  return entries;
}

/** Retain at most eight bounded previews in this tab, never keyed by name alone. */
export class PreviewCache {
  private files = new Map<string, WorkspaceFileData>();

  get(path: string, revision?: string) {
    const file = this.files.get(path);
    return revision && file?.revision === revision ? file : undefined;
  }

  put(file: WorkspaceFileData) {
    if (!file.revision) return;
    this.files.delete(file.path);
    if (this.files.size >= 8) this.files.delete(this.files.keys().next().value!);
    this.files.set(file.path, file);
  }

  clear() {
    this.files.clear();
  }
}
