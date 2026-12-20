import * as React from "react";
import {
  ArrowLeft,
  ArrowUp,
  Check,
  Code2,
  Copy,
  Download,
  Eye,
  FileCode2,
  FileText,
  Folder,
  Maximize2,
  MessageSquarePlus,
  Pencil,
  RotateCw,
  Save,
  SquarePen,
  Upload,
  WrapText,
  X,
} from "lucide-react";
import { ReplyContent } from "@/components/ReplyContent";
import { Button } from "@/components/ui/button";
import { FileCodeSkeleton, FilesListSkeleton } from "@/components/ui/skeleton";
import { documentUpload } from "@/lib/documentUpload";
import { failureText } from "@/lib/connection";
import { call, formatBytes, formatDiskSize, NBSP } from "@/lib/api";
import { cn } from "@/lib/utils";
import { highlightLines, langFromPath, prettyLang } from "@/markdown/highlight";
import type {
  ExpandedVisualPayload,
  LightboxState,
  WorkspaceDirData,
  WorkspaceEntry,
  WorkspaceFileData,
} from "@/types";

const IMAGE_PREVIEW_EXTS = new Set(["png", "jpg", "jpeg", "webp", "gif", "bmp"]);
const IMAGE_PREVIEW_MIMES = new Set([
  "image/png",
  "image/jpeg",
  "image/webp",
  "image/gif",
  "image/bmp",
]);
const MAX_WORKSPACE_IMAGE_BYTES = 10 * 1024 * 1024;

function isPreviewableImage(path: string, size: number): boolean {
  if (size <= 0 || size > MAX_WORKSPACE_IMAGE_BYTES) return false;
  const dot = path.lastIndexOf(".");
  if (dot <= 0) return false;
  return IMAGE_PREVIEW_EXTS.has(path.slice(dot + 1).toLowerCase());
}

interface FilesViewProps {
  dirData: WorkspaceDirData | null;
  loadingDir: boolean;
  currentPath: string;
  selectedFile: WorkspaceFileData | null;
  openingFilePath: string;
  loadingFile: boolean;
  fileError: string;
  errorText: string;
  /** How far a download has got, while one runs. */
  downloadNote?: string;
  canRename: boolean;
  canEdit: boolean;
  onLoadDir: (path: string) => void;
  onOpenFile: (path: string) => void;
  onClearMobileFile: () => void;
  mobileDetailOpen: boolean;
  onDownload: (path: string, format: "raw" | "zip", filename: string) => void;
  onRequestRename: (file: WorkspaceFileData) => void;
  onUploadDocument: (body: Awaited<ReturnType<typeof documentUpload>>) => Promise<void>;
  onSaveFile: (file: WorkspaceFileData, content: string) => Promise<void>;
  onHost?: (path: string) => void;
  onAskJarvis: (path: string) => void;
  onOpenLightbox: (state: LightboxState) => void;
  onExpandVisual: (payload: ExpandedVisualPayload) => void;
}

export function FilesView({
  dirData,
  loadingDir,
  currentPath,
  selectedFile,
  openingFilePath,
  loadingFile,
  fileError,
  errorText,
  downloadNote = "",
  canRename,
  canEdit,
  onLoadDir,
  onOpenFile,
  onClearMobileFile,
  mobileDetailOpen,
  onDownload,
  onRequestRename,
  onUploadDocument,
  onSaveFile,
  onHost,
  onAskJarvis,
  onOpenLightbox,
  onExpandVisual,
}: FilesViewProps) {
  const picker = React.useRef<HTMLInputElement>(null);
  const [uploading, setUploading] = React.useState(false);
  const [uploadMessage, setUploadMessage] = React.useState("");
  const [uploadError, setUploadError] = React.useState("");
  const upload = async (file: File) => {
    setUploading(true);
    setUploadError("");
    setUploadMessage("Uploading document…");
    try {
      const body = await documentUpload(file, currentPath);
      await onUploadDocument(body);
      setUploadMessage("Uploaded " + body.path);
    } catch (error) {
      setUploadMessage("");
      setUploadError(failureText(error, "Could not upload the document."));
    } finally {
      setUploading(false);
    }
  };
  const [wrapped, setWrapped] = React.useState(false);
  const [copied, setCopied] = React.useState(false);
  const [mdPreview, setMdPreview] = React.useState(false);
  const [editing, setEditing] = React.useState(false);
  const [draft, setDraft] = React.useState("");
  const [saving, setSaving] = React.useState(false);
  const [saveError, setSaveError] = React.useState("");
  const [savedFlash, setSavedFlash] = React.useState(false);
  const [imagePreviewUrl, setImagePreviewUrl] = React.useState<string | null>(null);
  const [imagePreviewFailed, setImagePreviewFailed] = React.useState(false);
  const [cursorPos, setCursorPos] = React.useState<{
    line: number;
    col: number;
    selChars: number;
    selLines: number;
  }>({ line: 1, col: 1, selChars: 0, selLines: 0 });
  const lastTriggerRef = React.useRef<HTMLButtonElement | null>(null);
  const editorRef = React.useRef<HTMLTextAreaElement | null>(null);

  const selectedPath = selectedFile?.path ?? "";
  const selectedRevision = selectedFile?.revision ?? "";
  const activeListPath = openingFilePath || selectedPath;
  const fileLang = selectedFile ? langFromPath(selectedFile.path) : "";
  const isMarkdown = fileLang === "markdown" || fileLang === "mdx";
  const isWorkspaceImage = Boolean(
    selectedFile?.binary && isPreviewableImage(selectedFile.path, selectedFile.size),
  );
  const isDirty = editing && selectedFile !== null && draft !== selectedFile.content;
  const isEditable = Boolean(
    canEdit && selectedFile && !selectedFile.binary && !selectedFile.truncated && !fileError,
  );

  React.useEffect(() => {
    setEditing(false);
    setMdPreview(false);
    setDraft(selectedFile?.content ?? "");
    setSaveError("");
    setSavedFlash(false);
    setCursorPos({ line: 1, col: 1, selChars: 0, selLines: 0 });
  }, [selectedPath, selectedRevision]);

  React.useEffect(() => {
    if (!isWorkspaceImage || !selectedPath) {
      setImagePreviewUrl(null);
      setImagePreviewFailed(false);
      return;
    }
    const abort = new AbortController();
    let blobUrl: string | undefined;
    setImagePreviewUrl(null);
    setImagePreviewFailed(false);
    void (async () => {
      try {
        const res = await call(`/api/download?path=${encodeURIComponent(selectedPath)}`, {
          signal: abort.signal,
        });
        const mime = (res.headers.get("Content-Type") || "").split(";", 1)[0].trim().toLowerCase();
        if (!res.ok) throw new Error("Image unavailable");
        const blob = await res.blob();
        if (abort.signal.aborted) return;
        const type = (blob.type || mime).toLowerCase();
        if (blob.size === 0 || blob.size > MAX_WORKSPACE_IMAGE_BYTES) {
          throw new Error("Image unavailable");
        }
        // Only render verified raster image types, never inline SVG or arbitrary blobs
        if (type && type !== "application/octet-stream" && !IMAGE_PREVIEW_MIMES.has(type)) {
          throw new Error("Unsupported image type");
        }
        blobUrl = URL.createObjectURL(blob);
        setImagePreviewUrl(blobUrl);
      } catch {
        if (!abort.signal.aborted) setImagePreviewFailed(true);
      }
    })();
    return () => {
      abort.abort();
      if (blobUrl) URL.revokeObjectURL(blobUrl);
    };
  }, [isWorkspaceImage, selectedPath, selectedRevision]);

  const updateCursorFromElement = React.useCallback((el: HTMLTextAreaElement | null) => {
    if (!el) return;
    const start = el.selectionStart ?? 0;
    const end = el.selectionEnd ?? start;
    const caret = el.selectionDirection === "backward" ? start : end;
    const before = el.value.slice(0, caret);
    const lines = before.split("\n");
    const selChars = Math.max(0, end - start);
    const selLines = selChars > 0 ? el.value.slice(start, end).split("\n").length : 0;
    setCursorPos({
      line: lines.length,
      col: (lines[lines.length - 1]?.length ?? 0) + 1,
      selChars,
      selLines,
    });
  }, []);

  React.useEffect(() => {
    if (!editing) return;
    const onSelectionChange = () => {
      const el = editorRef.current;
      if (el && document.activeElement === el) {
        updateCursorFromElement(el);
      }
    };
    document.addEventListener("selectionchange", onSelectionChange);
    return () => document.removeEventListener("selectionchange", onSelectionChange);
  }, [editing, updateCursorFromElement]);

  const applyEditorChange = React.useCallback(
    (nextValue: string, nextStart: number, nextEnd: number = nextStart) => {
      setDraft(nextValue);
      if (saveError) setSaveError("");
      window.requestAnimationFrame(() => {
        const el = editorRef.current;
        if (!el) return;
        el.selectionStart = nextStart;
        el.selectionEnd = nextEnd;
        updateCursorFromElement(el);
      });
    },
    [saveError, updateCursorFromElement],
  );

  const handleEditorKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    const el = e.currentTarget;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
      e.preventDefault();
      void handleSave();
      return;
    }
    if (e.key === "Escape" && !isDirty && !saving) {
      e.preventDefault();
      cancelEditing();
      return;
    }
    if (e.key === "Tab") {
      e.preventDefault();
      const start = el.selectionStart;
      const end = el.selectionEnd;
      const value = el.value;
      if (start === end && !e.shiftKey) {
        const next = `${value.slice(0, start)}  ${value.slice(end)}`;
        applyEditorChange(next, start + 2);
        return;
      }
      const lineStart = value.lastIndexOf("\n", start - 1) + 1;
      const lineEndIdx = value.indexOf("\n", end);
      const blockEnd = lineEndIdx === -1 ? value.length : lineEndIdx;
      const block = value.slice(lineStart, blockEnd);
      const lines = block.split("\n");
      let firstDelta = 0;
      let totalDelta = 0;
      const updated = lines.map((line, i) => {
        if (e.shiftKey) {
          if (line.startsWith("  ")) {
            if (i === 0) firstDelta = -2;
            totalDelta -= 2;
            return line.slice(2);
          }
          if (line.startsWith("\t") || line.startsWith(" ")) {
            if (i === 0) firstDelta = -1;
            totalDelta -= 1;
            return line.slice(1);
          }
          return line;
        }
        if (i === 0) firstDelta = 2;
        totalDelta += 2;
        return `  ${line}`;
      });
      const next = `${value.slice(0, lineStart)}${updated.join("\n")}${value.slice(blockEnd)}`;
      const nextStart = Math.max(lineStart, start + firstDelta);
      const nextEnd = Math.max(nextStart, end + totalDelta);
      applyEditorChange(next, nextStart, nextEnd);
      return;
    }
    if (e.key === "Enter" && !e.ctrlKey && !e.metaKey && !e.altKey) {
      e.preventDefault();
      const start = el.selectionStart;
      const end = el.selectionEnd;
      const value = el.value;
      const lineStart = value.lastIndexOf("\n", start - 1) + 1;
      const currentLine = value.slice(lineStart, start);
      const indent = currentLine.match(/^[ \t]*/)?.[0] ?? "";
      const insert = `\n${indent}`;
      const next = `${value.slice(0, start)}${insert}${value.slice(end)}`;
      applyEditorChange(next, start + insert.length);
    }
  };

  const startEditing = () => {
    if (!selectedFile || !isEditable) return;
    setDraft(selectedFile.content);
    setSaveError("");
    setSavedFlash(false);
    setMdPreview(false);
    setEditing(true);
    window.setTimeout(() => editorRef.current?.focus(), 0);
  };

  const cancelEditing = () => {
    setEditing(false);
    setDraft(selectedFile?.content ?? "");
    setSaveError("");
  };

  const handleSave = async () => {
    if (!selectedFile || !editing || saving || !isDirty) return;
    setSaving(true);
    setSaveError("");
    try {
      await onSaveFile(selectedFile, draft);
      setEditing(false);
      setSavedFlash(true);
      window.setTimeout(() => setSavedFlash(false), 2200);
    } catch (err) {
      setSaveError(failureText(err, "Could not save file."));
    } finally {
      setSaving(false);
    }
  };

  const guardUnsaved = (action: () => void) => {
    if (isDirty) {
      setSaveError("Save or cancel your edits before leaving this file.");
      return;
    }
    if (editing) cancelEditing();
    action();
  };

  const parts = currentPath ? currentPath.split("/").filter(Boolean) : [];
  const used = dirData?.used;
  const total = dirData?.size;
  const usagePct =
    typeof used === "number" && typeof total === "number" && total > 0
      ? Math.min(100, Math.round((used / total) * 100))
      : null;

  const highlighted = React.useMemo(() => {
    if (!selectedFile || selectedFile.binary) return [];
    const source = editing ? draft : selectedFile.content;
    return highlightLines(source, fileLang);
  }, [selectedFile, editing, draft, fileLang]);

  const handleCopy = async () => {
    if (!selectedFile || selectedFile.binary || !navigator.clipboard?.writeText) return;
    try {
      await navigator.clipboard.writeText(selectedFile.content);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      // Clipboard blocked
    }
  };

  const handleBack = () => {
    guardUnsaved(() => {
      onClearMobileFile();
      window.setTimeout(() => lastTriggerRef.current?.focus(), 0);
    });
  };

  return (
    <section aria-label="Workspace files" className="flex min-h-0 flex-1 flex-col overflow-hidden">
      <div
        className={cn(
          "flex items-center justify-between gap-2 border-b border-border bg-subtle px-2.5 py-1 sm:px-3 md:flex md:px-5 md:py-2",
          mobileDetailOpen && "hidden",
        )}
      >
        <nav
          aria-label="Workspace path"
          className="no-scrollbar flex min-w-0 flex-1 items-center gap-0.5 overflow-x-auto font-mono text-xs"
        >
          <button
            type="button"
            aria-current={parts.length === 0 ? "location" : undefined}
            onClick={() => guardUnsaved(() => onLoadDir(""))}
            className={cn(
              "hit-expand-sm min-h-8 shrink-0 rounded-md px-2 py-1 transition-colors hover:bg-hover hover:text-foreground",
              parts.length === 0 ? "font-semibold text-foreground" : "text-muted-foreground",
            )}
          >
            workspace
          </button>
          {parts.map((part, idx) => {
            const target = parts.slice(0, idx + 1).join("/");
            const isLast = idx === parts.length - 1;
            return (
              <React.Fragment key={target}>
                <span aria-hidden="true" className="shrink-0 select-none text-border-strong">
                  /
                </span>
                <button
                  type="button"
                  title={target}
                  aria-current={isLast ? "location" : undefined}
                  onClick={() => guardUnsaved(() => onLoadDir(target))}
                  className={cn(
                    "hit-expand-sm min-h-8 shrink-0 rounded-md px-2 py-1 transition-colors hover:bg-hover hover:text-foreground",
                    isLast ? "font-semibold text-foreground" : "text-muted-foreground",
                  )}
                >
                  {part}
                </button>
              </React.Fragment>
            );
          })}
        </nav>

        <div className="flex shrink-0 items-center gap-1 sm:gap-2">
          {usagePct !== null && typeof used === "number" && typeof total === "number" ? (
            <span className="hidden items-center gap-2 whitespace-nowrap text-xs tabular-nums text-muted-foreground sm:inline-flex">
              <span className="hidden h-1.5 w-12 overflow-hidden rounded-full bg-track md:inline-block" aria-hidden="true">
                <span className="block h-full rounded-full bg-primary" style={{ width: `${usagePct}%` }} />
              </span>
              <span>
                {formatDiskSize(used)} / {formatDiskSize(total)}
              </span>
            </span>
          ) : null}

          {canEdit ? (
            <>
              <input
                ref={picker}
                type="file"
                hidden
                accept=".pdf,.xlsx,.docx"
                aria-label="Choose a PDF, Word or Excel document"
                onChange={(event) => {
                  const file = event.currentTarget.files?.[0];
                  event.currentTarget.value = "";
                  if (file && !uploading) void upload(file);
                }}
              />
              <Button
                variant="ghost"
                type="button"
                size="sm"
                disabled={uploading || loadingDir}
                title="Upload a PDF, Word or Excel document up to 16 MB"
                aria-label="Upload document"
                onClick={() => picker.current?.click()}
                className="hit-expand size-8.5 p-0 sm:h-8 sm:w-auto sm:px-2.5"
              >
                <Upload className="size-3.5" aria-hidden="true" />
                <span className="hidden sm:inline">Upload</span>
              </Button>
            </>
          ) : null}
          <Button
            variant="ghost"
            size="sm"
            aria-label="Download folder as zip"
            title="Download zip"
            onClick={() => {
              const folder = currentPath ? currentPath.split("/").pop() || "workspace" : "workspace";
              onDownload(currentPath, "zip", `${folder}.zip`);
            }}
            className="hit-expand size-8.5 p-0 sm:h-8 sm:w-auto sm:px-2.5"
          >
            <Download className="size-3.5" aria-hidden="true" />
            <span className="hidden sm:inline">Download zip</span>
          </Button>
          <Button
            variant="ghost"
            size="sm"
            aria-label="Reload workspace files"
            title="Reload"
            disabled={loadingDir}
            onClick={() =>
              guardUnsaved(() => {
                onLoadDir(currentPath);
                if (selectedFile?.path) onOpenFile(selectedFile.path);
              })
            }
            className="hit-expand size-8.5 p-0 sm:h-8 sm:w-auto sm:px-2.5"
          >
            <RotateCw
              className={cn("size-3.5", (loadingDir || loadingFile) && "motion-safe:animate-spin")}
              aria-hidden="true"
            />
            <span className="hidden sm:inline">Reload</span>
          </Button>
        </div>
      </div>

      {usagePct !== null && typeof used === "number" && typeof total === "number" && !mobileDetailOpen ? (
        <div className="flex items-center justify-between gap-2 border-b border-border bg-subtle/60 px-3 py-1 text-[11px] tabular-nums text-muted-foreground sm:hidden">
          <span>Storage</span>
          <span className="inline-flex items-center gap-2">
            <span className="h-1 w-14 overflow-hidden rounded-full bg-track" aria-hidden="true">
              <span className="block h-full rounded-full bg-primary" style={{ width: `${usagePct}%` }} />
            </span>
            <span>
              {formatDiskSize(used)} / {formatDiskSize(total)}
            </span>
          </span>
        </div>
      ) : null}

      {uploadError ? (
        <p role="alert" className="border-b border-border px-4 py-2 text-sm text-error-text break-words">
          {uploadError}
        </p>
      ) : null}

      {errorText ? (
        <p role="alert" className="border-b border-border px-4 py-2 text-sm text-error-text break-words">
          {errorText}
        </p>
      ) : null}

      <p role="status" className={cn("border-b border-border px-4 py-2 text-sm text-muted-foreground tabular-nums", !downloadNote && !uploadMessage && "sr-only")}>
        {downloadNote || uploadMessage}
      </p>

      <div className="flex min-h-0 flex-1 flex-col md:grid md:grid-cols-[minmax(14rem,min(19rem,34%))_minmax(0,1fr)]">
        {/* File list pane: hidden on mobile when viewing file detail */}
        <div
          className={cn(
            "min-h-0 flex-1 overflow-y-auto overscroll-contain bg-subtle p-2 md:block md:border-r md:border-border",
            mobileDetailOpen ? "hidden" : "block",
          )}
        >
          {loadingDir || (!dirData && !errorText) ? (
            <FilesListSkeleton />
          ) : (
            <ul aria-label="Workspace files" className="grid list-none gap-0.5 p-0">
              {currentPath ? (
                <li>
                  <button
                    type="button"
                    title="Parent folder"
                    aria-label="Parent folder"
                    onClick={() => {
                      const parent = currentPath.includes("/")
                        ? currentPath.slice(0, currentPath.lastIndexOf("/"))
                        : "";
                      guardUnsaved(() => onLoadDir(parent));
                    }}
                    className="flex min-h-10 w-full items-center gap-2.5 rounded-lg px-2.5 text-left font-mono text-xs text-foreground transition-colors hover:bg-hover md:min-h-9"
                  >
                    <ArrowUp className="size-4 text-accent-text" aria-hidden="true" />
                    <span>..</span>
                  </button>
                </li>
              ) : null}

              {(dirData?.entries || []).map((entry: WorkspaceEntry) => {
                const isSelected = activeListPath === entry.path;
                const isDir = entry.kind === "dir";
                const isCode = !isDir && Boolean(langFromPath(entry.path));
                return (
                  <li key={entry.path} className="flex min-w-0 items-center gap-1">
                    <button
                      type="button"
                      aria-current={isSelected ? "true" : undefined}
                      onClick={(e) => {
                        if (isDir) {
                          guardUnsaved(() => onLoadDir(entry.path));
                        } else {
                          lastTriggerRef.current = e.currentTarget;
                          guardUnsaved(() => onOpenFile(entry.path));
                        }
                      }}
                      className={cn(
                        "flex min-h-10 min-w-0 flex-1 items-center gap-2.5 rounded-lg border px-2.5 text-left transition-colors md:min-h-9",
                        isSelected
                          ? "border-accent-border bg-accent-tint font-semibold text-accent-text"
                          : "border-transparent text-foreground hover:bg-hover",
                      )}
                    >
                      {isDir ? (
                        <Folder className="size-4 shrink-0 text-accent-text" aria-hidden="true" />
                      ) : isCode ? (
                        <FileCode2 className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                      ) : (
                        <FileText className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                      )}
                      <span
                        title={entry.path}
                        className="min-w-0 flex-1 truncate font-mono text-xs"
                      >
                        {isDir ? `${entry.name}/` : entry.name}
                      </span>
                      {!isDir ? (
                        <span className="shrink-0 text-xs tabular-nums text-muted-foreground">
                          {formatBytes(entry.size)}
                        </span>
                      ) : null}
                    </button>

                    {isDir && onHost && <button type="button" className="min-h-11 min-w-11 px-2 text-sm hover:bg-hover" onClick={() => guardUnsaved(() => onHost(entry.path))}>Host</button>}
                    <button
                      type="button"
                      title={isDir ? `Download ${entry.name}.zip` : `Download ${entry.name}`}
                      aria-label={isDir ? `Download ${entry.name}.zip` : `Download ${entry.name}`}
                      onClick={() =>
                        onDownload(
                          entry.path,
                          isDir ? "zip" : "raw",
                          isDir ? `${entry.name}.zip` : entry.name,
                        )
                      }
                      className="hit-expand inline-grid size-8.5 shrink-0 place-items-center rounded-lg text-muted-foreground transition-colors hover:bg-hover hover:text-foreground md:size-8"
                    >
                      <Download className="size-3.5" aria-hidden="true" />
                    </button>
                  </li>
                );
              })}
            </ul>
          )}

          {!loadingDir && dirData && dirData.entries.length === 0 ? (
            <div className="grid gap-1 px-4 py-10 text-center text-sm text-muted-foreground">
              <p className="m-0 font-medium text-foreground">This folder is empty.</p>
              <small className="text-xs">
                Ask Jarvis to create or edit workspace files.
              </small>
            </div>
          ) : null}
        </div>

        {/* File preview pane: compact master-detail on mobile, split pane on md+ */}
        <div
          className={cn(
            "min-h-0 min-w-0 flex-1 flex-col bg-surface md:flex",
            mobileDetailOpen ? "flex" : "hidden",
          )}
        >
          {selectedFile && !loadingFile ? (
            <>
              <div className="flex flex-col border-b border-border md:flex-row md:flex-wrap md:items-center md:justify-between md:gap-2 md:px-4 md:py-2.5">
                <div className="flex min-w-0 items-center gap-1.5 px-2 py-1.5 md:flex-1 md:p-0">
                  <Button
                    variant="ghost"
                    size="icon"
                    onClick={handleBack}
                    aria-label="Back to files"
                    title="Back to files"
                    className="hit-expand shrink-0 text-accent-text md:hidden"
                  >
                    <ArrowLeft className="size-4" aria-hidden="true" />
                  </Button>
                  <div className="min-w-0 flex-1 pr-2 md:pr-0">
                    <strong
                      translate="no"
                      title={selectedFile.path}
                      className="block truncate font-mono text-[0.84rem] font-medium text-foreground"
                    >
                      {selectedFile.path}
                    </strong>
                    <small className="block truncate text-[11px] tabular-nums text-muted-foreground">
                      {editing
                        ? isDirty
                          ? `Unsaved changes · ${formatBytes(new TextEncoder().encode(draft).length)}`
                          : `Editing · ${formatBytes(selectedFile.size)}`
                        : savedFlash
                          ? `Saved · ${formatBytes(selectedFile.size)}`
                          : selectedFile.truncated
                            ? `${formatBytes(selectedFile.size)} · showing first 128${NBSP}KB`
                            : formatBytes(selectedFile.size)}
                    </small>
                  </div>
                </div>

                <div className="no-scrollbar flex flex-nowrap items-center gap-1 overflow-x-auto overscroll-x-contain border-t border-border bg-subtle/60 px-2.5 py-1.5 md:flex-wrap md:gap-1.5 md:overflow-visible md:border-t-0 md:bg-transparent md:p-0">
                  {isMarkdown && !selectedFile.binary ? (
                    <div
                      role="radiogroup"
                      aria-label="Markdown view"
                      className="relative grid shrink-0 grid-cols-2 rounded-lg border border-border bg-subtle p-0.5"
                    >
                      <span
                        aria-hidden="true"
                        style={{
                          width: "calc((100% - 4px) / 2)",
                          transform: `translate3d(${mdPreview ? 100 : 0}%, 0, 0)`,
                        }}
                        className="pointer-events-none absolute inset-y-0.5 left-0 z-0 ml-0.5 rounded-md bg-elevated ring-1 ring-inset ring-border shadow-xs transition-transform duration-200 ease-[cubic-bezier(0.22,1,0.36,1)] motion-reduce:transition-none"
                      />
                      <button
                        type="button"
                        role="radio"
                        aria-checked={!mdPreview}
                        onClick={() => setMdPreview(false)}
                        className={cn(
                          "hit-expand-sm relative z-10 inline-flex min-h-7.5 items-center justify-center gap-1 whitespace-nowrap rounded-md px-2 text-xs font-semibold transition-colors",
                          !mdPreview ? "text-foreground" : "text-muted-foreground hover:text-foreground",
                        )}
                      >
                        <Code2 className="size-3 shrink-0" aria-hidden="true" />
                        <span>Source</span>
                      </button>
                      <button
                        type="button"
                        role="radio"
                        aria-checked={mdPreview}
                        onClick={() => setMdPreview(true)}
                        className={cn(
                          "hit-expand-sm relative z-10 inline-flex min-h-7.5 items-center justify-center gap-1 whitespace-nowrap rounded-md px-2 text-xs font-semibold transition-colors",
                          mdPreview ? "text-foreground" : "text-muted-foreground hover:text-foreground",
                        )}
                      >
                        <Eye className="size-3 shrink-0" aria-hidden="true" />
                        <span>Preview</span>
                      </button>
                    </div>
                  ) : null}
                  {editing ? (
                    <>
                      {!mdPreview ? (
                        <Button
                          variant={wrapped ? "outline" : "ghost"}
                          size="sm"
                          aria-pressed={wrapped}
                          onClick={() => setWrapped((w) => !w)}
                          className={cn(
                            "hit-expand-sm min-h-8 shrink-0",
                            wrapped && "border-accent-border bg-accent-tint text-accent-text",
                          )}
                        >
                          <WrapText className="size-3.5" aria-hidden="true" />
                          <span>Wrap</span>
                        </Button>
                      ) : null}
                      <Button
                        variant="ghost"
                        size="sm"
                        disabled={saving}
                        onClick={cancelEditing}
                        className="hit-expand-sm min-h-8 shrink-0"
                      >
                        <X className="size-3.5" aria-hidden="true" />
                        <span>Cancel</span>
                      </Button>
                      <Button
                        variant="default"
                        size="sm"
                        disabled={saving || !isDirty}
                        onClick={() => void handleSave()}
                        className="hit-expand-sm min-h-8 shrink-0"
                      >
                        <Save className="size-3.5" aria-hidden="true" />
                        <span>{saving ? "Saving…" : "Save"}</span>
                      </Button>
                    </>
                  ) : (
                    <>
                      {isEditable ? (
                        <Button variant="ghost" size="sm" onClick={startEditing} className="hit-expand-sm min-h-8 shrink-0">
                          <SquarePen className="size-3.5" aria-hidden="true" />
                          <span>Edit</span>
                        </Button>
                      ) : null}
                      {canRename ? (
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() => onRequestRename(selectedFile)}
                          className="hit-expand-sm min-h-8 shrink-0"
                        >
                          <Pencil className="size-3.5" aria-hidden="true" />
                          <span>Rename</span>
                        </Button>
                      ) : null}
                      {!selectedFile.binary ? (
                        <>
                          {!mdPreview ? (
                            <Button
                              variant={wrapped ? "outline" : "ghost"}
                              size="sm"
                              aria-pressed={wrapped}
                              onClick={() => setWrapped((w) => !w)}
                              className={cn(
                                "hit-expand-sm min-h-8 shrink-0",
                                wrapped && "border-accent-border bg-accent-tint text-accent-text",
                              )}
                            >
                              <WrapText className="size-3.5" aria-hidden="true" />
                              <span>Wrap</span>
                            </Button>
                          ) : null}
                          <Button variant="ghost" size="sm" onClick={handleCopy} className="hit-expand-sm min-h-8 shrink-0">
                            {copied ? (
                              <Check className="size-3.5 text-ok" aria-hidden="true" />
                            ) : (
                              <Copy className="size-3.5" aria-hidden="true" />
                            )}
                            <span>{copied ? "Copied" : "Copy"}</span>
                          </Button>
                        </>
                      ) : null}
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={() =>
                          onDownload(selectedFile.path, "raw", selectedFile.name || "file")
                        }
                        className="hit-expand-sm min-h-8 shrink-0"
                      >
                        <Download className="size-3.5" aria-hidden="true" />
                        <span>Download</span>
                      </Button>
                      <Button
                        variant="secondary"
                        size="sm"
                        onClick={() => onAskJarvis(selectedFile.path)}
                        className="hit-expand-sm min-h-8 shrink-0"
                      >
                        <MessageSquarePlus className="size-3.5 text-accent-text" aria-hidden="true" />
                        <span>Ask Jarvis</span>
                      </Button>
                    </>
                  )}
                </div>
              </div>

              {saveError ? (
                <p
                  role="alert"
                  className="border-b border-error-border bg-error-tint px-4 py-2 text-xs font-medium text-error-text"
                >
                  {saveError}
                </p>
              ) : null}

              {selectedFile.binary && isWorkspaceImage && !imagePreviewFailed ? (
                <div className="flex min-h-0 flex-1 flex-col items-center justify-center overflow-auto bg-code-bg p-6">
                  {imagePreviewUrl ? (
                    <figure className="m-0 flex max-w-full flex-col items-center gap-3">
                      <button
                        type="button"
                        onClick={() =>
                          onOpenLightbox({
                            items: [
                              {
                                src: imagePreviewUrl,
                                caption: selectedFile.path,
                                alt: selectedFile.name || selectedFile.path,
                                filename: selectedFile.name || "image.png",
                              },
                            ],
                            index: 0,
                          })
                        }
                        aria-label={`Enlarge ${selectedFile.name || selectedFile.path}`}
                        className="group relative overflow-hidden rounded-xl border border-border bg-surface p-2 transition-colors hover:border-border-strong focus-visible:outline-2 focus-visible:outline-ring"
                      >
                        <img
                          src={imagePreviewUrl}
                          alt={selectedFile.name || selectedFile.path}
                          onError={() => setImagePreviewFailed(true)}
                          className="block max-h-[65dvh] max-w-full rounded-lg object-contain"
                        />
                        <span
                          aria-hidden="true"
                          className="pointer-events-none absolute right-3 top-3 inline-grid size-8 place-items-center rounded-lg border border-border bg-surface/85 text-foreground opacity-0 shadow-xs transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100"
                        >
                          <Maximize2 className="size-4" />
                        </span>
                      </button>
                      <figcaption className="font-mono text-xs text-muted-foreground">
                        {selectedFile.name || selectedFile.path} · {formatBytes(selectedFile.size)}
                      </figcaption>
                    </figure>
                  ) : (
                    <span className="text-xs text-muted-foreground">Loading image preview…</span>
                  )}
                </div>
              ) : selectedFile.binary ? (
                <div className="m-auto flex max-w-sm flex-col items-center gap-3 rounded-2xl border border-border bg-subtle p-7 text-center">
                  <FileText className="size-8 text-accent-text" aria-hidden="true" />
                  <strong translate="no" className="font-mono text-sm break-all text-foreground">
                    {selectedFile.name || selectedFile.path}
                  </strong>
                  <p className="text-sm text-muted-foreground">
                    Binary file preview isn’t shown in the browser. Download it to inspect locally.
                  </p>
                  <Button
                    variant="secondary"
                    onClick={() =>
                      onDownload(selectedFile.path, "raw", selectedFile.name || "file")
                    }
                  >
                    <Download className="size-4" aria-hidden="true" />
                    <span>Download file</span>
                  </Button>
                </div>
              ) : isMarkdown && mdPreview ? (
                <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain bg-surface px-5 py-6 md:px-8">
                  <div className="mx-auto max-w-[46rem]">
                    <ReplyContent
                      content={editing ? draft : selectedFile.content}
                      onExpandVisual={onExpandVisual}
                    />
                  </div>
                </div>
              ) : editing ? (
                <div className="flex min-h-0 flex-1 flex-col bg-code-bg">
                  <div className="flex min-h-0 flex-1 overflow-auto overscroll-contain">
                    {!wrapped ? (
                      <div
                        aria-hidden="true"
                        className="sticky left-0 z-10 shrink-0 select-none border-r border-border bg-code-bg px-3 py-4 text-right font-mono text-base leading-[1.6] tabular-nums md:text-[0.82rem]"
                      >
                        {highlighted.map((_, idx) => (
                          <div
                            key={idx}
                            className={cn(
                              "min-w-[2ch]",
                              cursorPos.line === idx + 1
                                ? "font-semibold text-foreground"
                                : "text-muted-foreground/65",
                            )}
                          >
                            {idx + 1}
                          </div>
                        ))}
                      </div>
                    ) : null}

                    <div className="relative grid min-h-full min-w-0 flex-1">
                      <pre
                        aria-hidden="true"
                        className={cn(
                          "pointer-events-none col-start-1 row-start-1 m-0 px-4 py-4 font-mono text-base leading-[1.6] [tab-size:4] md:text-[0.82rem]",
                          wrapped ? "whitespace-pre-wrap break-words" : "whitespace-pre",
                        )}
                      >
                        <code translate="no" className="block">
                          {highlighted.map((tokens, idx) => (
                            <React.Fragment key={idx}>
                              {tokens.map((t, ti) =>
                                t.cls ? (
                                  <span key={ti} className={`tok-${t.cls}`}>
                                    {t.text}
                                  </span>
                                ) : (
                                  <React.Fragment key={ti}>{t.text}</React.Fragment>
                                ),
                              )}
                              {idx < highlighted.length - 1 ? "\n" : "\u200b"}
                            </React.Fragment>
                          ))}
                        </code>
                      </pre>

                      <textarea
                        ref={editorRef}
                        aria-label={`Edit ${selectedFile.path}`}
                        value={draft}
                        disabled={saving}
                        spellCheck={false}
                        autoCapitalize="off"
                        autoCorrect="off"
                        wrap={wrapped ? "soft" : "off"}
                        onChange={(e) => {
                          setDraft(e.target.value);
                          if (saveError) setSaveError("");
                          updateCursorFromElement(e.currentTarget);
                        }}
                        onSelect={(e) => updateCursorFromElement(e.currentTarget)}
                        onKeyUp={(e) => updateCursorFromElement(e.currentTarget)}
                        onClick={(e) => updateCursorFromElement(e.currentTarget)}
                        onKeyDown={handleEditorKeyDown}
                        className={cn(
                          "file-editor-input col-start-1 row-start-1 min-h-full w-full resize-none overflow-hidden border-0 bg-transparent px-4 py-4 font-mono text-base leading-[1.6] text-transparent caret-foreground [tab-size:4] focus:outline-none md:text-[0.82rem]",
                          wrapped ? "whitespace-pre-wrap break-words" : "whitespace-pre",
                        )}
                      />
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border bg-subtle px-4 py-1.5 text-xs tabular-nums text-muted-foreground">
                    <div className="flex items-center gap-3">
                      <span>
                        Ln {cursorPos.line}, Col {cursorPos.col}
                        {cursorPos.selChars > 0
                          ? cursorPos.selLines > 1
                            ? ` (${cursorPos.selChars.toLocaleString()} selected, ${cursorPos.selLines} lines)`
                            : ` (${cursorPos.selChars.toLocaleString()} selected)`
                          : ""}
                      </span>
                      <span aria-hidden="true" className="text-border-strong">·</span>
                      <span>{highlighted.length} {highlighted.length === 1 ? "line" : "lines"}</span>
                    </div>
                    <div className="flex items-center gap-3">
                      <span>{fileLang ? prettyLang(fileLang) : "Plain text"}</span>
                      <span aria-hidden="true" className="hidden text-border-strong sm:inline">·</span>
                      <span className="hidden sm:inline">Spaces: 2</span>
                      <span aria-hidden="true" className="hidden text-border-strong sm:inline">·</span>
                      <span className="hidden sm:inline">UTF-8</span>
                      <span aria-hidden="true" className="hidden text-border-strong md:inline">·</span>
                      <span className="hidden md:inline">
                        <kbd className="rounded border border-border bg-surface px-1 py-0.5 font-mono text-[0.7rem]">
                          Ctrl+S
                        </kbd>{" "}
                        save
                      </span>
                    </div>
                  </div>
                </div>
              ) : (
                <pre
                  className={cn(
                    "m-0 min-h-0 flex-1 overflow-auto overscroll-contain bg-code-bg px-4 py-4 font-mono text-[0.82rem] leading-[1.6] [tab-size:4]",
                    wrapped ? "whitespace-pre-wrap break-words" : "whitespace-pre",
                  )}
                >
                  <code translate="no" className="has-line-nums block">
                    {highlighted.map((tokens, idx) => (
                      <span key={idx} className="code-line">
                        <span className="code-ln" aria-hidden="true">
                          {idx + 1}
                        </span>
                        <span className="min-w-0">
                          {tokens.map((t, ti) =>
                            t.cls ? (
                              <span key={ti} className={`tok-${t.cls}`}>
                                {t.text}
                              </span>
                            ) : (
                              <React.Fragment key={ti}>{t.text}</React.Fragment>
                            ),
                          )}
                        </span>
                        {idx < highlighted.length - 1 ? "\n" : null}
                      </span>
                    ))}
                  </code>
                </pre>
              )}
            </>
          ) : loadingFile ? (
            <>
              <div className="flex items-center border-b border-border bg-subtle px-2 py-1 md:hidden">
                <Button variant="ghost" onClick={handleBack} className="hit-expand-sm min-h-9 gap-1.5 text-accent-text">
                  <ArrowLeft className="size-4" aria-hidden="true" />
                  <span>Back to files</span>
                </Button>
              </div>
              <FileCodeSkeleton path={openingFilePath || selectedFile?.path} />
            </>
          ) : (
            <>
              {mobileDetailOpen ? (
                <div className="flex items-center border-b border-border bg-subtle px-2 py-1 md:hidden">
                  <Button variant="ghost" onClick={handleBack} className="hit-expand-sm min-h-9 gap-1.5 text-accent-text">
                    <ArrowLeft className="size-4" aria-hidden="true" />
                    <span>Back to files</span>
                  </Button>
                </div>
              ) : null}
              <p className="m-auto max-w-[34ch] px-6 py-10 text-center text-sm text-muted-foreground">
                {fileError || "Select a file from your workspace to preview its contents."}
              </p>
            </>
          )}
        </div>
      </div>
    </section>
  );
}
