import { picture_type } from "@contracts/choices.json";
import { createPortal } from "react-dom";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import type { FileLayout } from "@/lib/fileBrowser";
import { FileBrowser } from "@/components/FileBrowser";
import { useListReturn } from "@/lib/useListReturn";
import * as React from "react";
import {
  ArrowLeft,
  Check,
  Code2,
  Copy,
  Download,
  Eye,
  FileText,
  Maximize2,
  MessageSquarePlus,
  MoreHorizontal,
  Pencil,
  Save,
  SquarePen,
  Upload,
  WrapText,
  X,
} from "@/lib/icons";
import { WorkspaceActionDialog } from "@/components/WorkspaceActionDialog";
import { ReplyContent } from "@/components/ReplyContent";
import { LoadError } from "@/components/ui/load-error";
import { Button } from "@/components/ui/button";
import { ActionsSkeleton, Bar, DocumentSkeleton, FilesListSkeleton, Skeleton } from "@/components/ui/skeleton";
import { PendingFiles } from "@/components/Attachments";
import { dropped, NO_FOLDERS } from "@/lib/attachments";
import { failureText } from "@/lib/connection";
import { ALLOWED_IMAGE_TYPES, call, formatBytes, formatDiskQuota, MAX_IMAGE_BYTES } from "@/lib/api";
import { cn } from "@/lib/utils";
import {
  langFromPath,
  lineHighlighter,
  prettyLang,
  type HighlightToken,
} from "@/markdown/highlight";
import type {
  ExpandedVisualPayload,
  LightboxState,
  PendingFile,
  WorkspaceDirData,
  WorkspaceFileData,
} from "@/types";

const IMAGE_PREVIEW_EXTS = new Set(Object.values(picture_type).flat());

function isPreviewableImage(path: string, size: number): boolean {
  if (size <= 0 || size > MAX_IMAGE_BYTES) return false;
  const dot = path.lastIndexOf(".");
  if (dot <= 0) return false;
  return IMAGE_PREVIEW_EXTS.has(path.slice(dot + 1).toLowerCase());
}

interface FilesViewProps {
  actionHost?: HTMLDivElement | null;
  layout: FileLayout;
  onLayoutChange: (layout: FileLayout) => void;
  dirData: WorkspaceDirData | null;
  /** The storage used, once any folder has loaded. */
  disk?: Pick<WorkspaceDirData, "used" | "size"> | null;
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
  /** Files on their way into the workspace, and those that did not get there. */
  uploads: PendingFile[];
  /** What was uploaded last, for a moment. */
  uploaded?: string;
  onUpload: (files: File[]) => void;
  onRemoveUpload: (localId: string) => void;
  onRetryUpload: (localId: string) => void;
  onSaveFile: (file: WorkspaceFileData, content: string) => Promise<void>;
  onArtifacts: () => void;
  onAskJarvis: (path: string) => void;
  onOpenLightbox: (state: LightboxState) => void;
  onExpandVisual: (payload: ExpandedVisualPayload) => void;
  onDirtyChange?: (dirty: boolean) => void;
}

/** One line of the editor's coloured copy, drawn again only when its own tokens change. */
const CodeLine = React.memo(function CodeLine({ tokens, last }: { tokens: HighlightToken[]; last: boolean }) {
  return (
    <>
      {tokens.map((token, index) => token.cls
        ? <span key={index} className={`tok-${token.cls}`}>{token.text}</span>
        : <React.Fragment key={index}>{token.text}</React.Fragment>)}
      {last ? "\u200b" : "\n"}
    </>
  );
});

const LineNumber = React.memo(function LineNumber({ n, current }: { n: number; current: boolean }) {
  return <div className={current ? "min-w-[2ch] font-semibold text-foreground" : "min-w-[2ch] text-muted-foreground"}>{n}</div>;
});

const LineNumbers = React.memo(function LineNumbers({ count, current }: { count: number; current: number }) {
  return <>{Array.from({ length: count }, (_, index) => <LineNumber key={index} n={index + 1} current={current === index + 1} />)}</>;
});

export function FilesView({
  actionHost,
  layout,
  onLayoutChange,
  dirData,
  disk,
  loadingDir,
  currentPath,
  selectedFile: savedFile,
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
  mobileDetailOpen: showingFile,
  onDownload,
  onRequestRename,
  uploads,
  uploaded = "",
  onUpload,
  onRemoveUpload,
  onRetryUpload,
  onSaveFile,
  onArtifacts,
  onAskJarvis,
  onOpenLightbox,
  onExpandVisual,
  onDirtyChange,
}: FilesViewProps) {
  const picker = React.useRef<HTMLInputElement>(null);
  const [uploadError, setUploadError] = React.useState("");
  const [dragOver, setDragOver] = React.useState(false);
  const takesFiles = canEdit && Boolean(dirData);
  const [more, setMore] = React.useState(false);
  const [copyError, setCopyError] = React.useState(false);
  const [wrapped, setWrapped] = React.useState(false);
  const [copied, setCopied] = React.useState(false);
  const [renderMarkdown, setMdPreview] = React.useState(true);
  const [editingFile, setEditingFile] = React.useState<WorkspaceFileData | null>(null);
  const editing = editingFile !== null;
  const selectedFile = editingFile ?? savedFile;
  const mobileDetailOpen = showingFile || editing;
  const [discardAction, setDiscardAction] = React.useState<{ run: () => void } | null>(null);
  const [draft, setDraft] = React.useState("");
  const [saving, setSaving] = React.useState(false);
  const [saveError, setSaveError] = React.useState("");
  const [savedPath, setSavedPath] = React.useState("");
  const [imagePreviewUrl, setImagePreviewUrl] = React.useState<string | null>(null);
  const [imagePreviewFailed, setImagePreviewFailed] = React.useState(false);
  const [cursorPos, setCursorPos] = React.useState<{
    line: number;
    col: number;
    selChars: number;
    selLines: number;
  }>({ line: 1, col: 1, selChars: 0, selLines: 0 });
  const lastTriggerRef = React.useRef<HTMLButtonElement | null>(null);
  const savingRef = React.useRef(false);
  const viewId = React.useId();
  const editorRef = React.useRef<HTMLTextAreaElement | null>(null);

  const selectedPath = selectedFile?.path ?? "";
  const selectedRevision = selectedFile?.revision ?? "";
  const activeListPath = openingFilePath || selectedPath;
  const fileLang = selectedFile ? langFromPath(selectedFile.path) : "";
  const isMarkdown = fileLang === "markdown" || fileLang === "mdx";
  const mdPreview = isMarkdown && renderMarkdown;
  const isDocument = /\.(pdf|docx|xlsx)$/i.test(selectedPath);
  const textPreview = selectedFile && !selectedFile.binary && !isDocument;
  const isWorkspaceImage = Boolean(
    selectedFile?.binary && isPreviewableImage(selectedFile.path, selectedFile.size),
  );
  const { list, remember } = useListReturn(Boolean(dirData), currentPath, mobileDetailOpen);
  const isDirty = editingFile !== null && draft !== editingFile.content;
  React.useEffect(() => {
    onDirtyChange?.(isDirty || saving);
  }, [isDirty, saving, onDirtyChange]);
  const isEditable = Boolean(
    canEdit && textPreview && !selectedFile.truncated && !fileError,
  );

  React.useEffect(() => {
    if (editing) return;
    setMdPreview(true);
    setMore(false);
    setCopyError(false);
    setCopied(false);
    setCursorPos({ line: 1, col: 1, selChars: 0, selLines: 0 });
  }, [selectedPath, selectedRevision, editing]);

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
        if (blob.size === 0 || blob.size > MAX_IMAGE_BYTES) {
          throw new Error("Image unavailable");
        }
        // Only render verified raster image types, never inline SVG or arbitrary blobs
        if (type && type !== "application/octet-stream" && !ALLOWED_IMAGE_TYPES.has(type)) {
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
    if (e.key === "Escape" && !saving && !discardAction) {
      e.preventDefault();
      guardUnsaved(() => {});
      return;
    }
    if (!saving && !e.nativeEvent.isComposing && e.key === "Enter" && !e.ctrlKey && !e.metaKey && !e.altKey) {
      e.preventDefault();
      const start = el.selectionStart;
      const end = el.selectionEnd;
      const value = el.value;
      const lineStart = value.lastIndexOf("\n", start - 1) + 1;
      const currentLine = value.slice(lineStart, start);
      const indent = currentLine.match(/^[ \t]*/)?.[0] ?? "";
      const insert = `\n${indent}`;
      // Typed through the browser, so Ctrl+Z still walks back over it; setting the value would end
      // the undo history here.
      if (document.execCommand("insertText", false, insert)) return;
      const next = `${value.slice(0, start)}${insert}${value.slice(end)}`;
      applyEditorChange(next, start + insert.length);
    }
  };

  const startEditing = () => {
    if (!selectedFile || !isEditable) return;
    setDraft(selectedFile.content);
    setSaveError("");
    setSavedPath("");
    setMdPreview(false);
    setEditingFile(selectedFile);
    window.setTimeout(() => editorRef.current?.focus(), 0);
  };

  const cancelEditing = () => {
    setEditingFile(null);
    setDraft(selectedFile?.content ?? "");
    setSaveError("");
  };

  const handleSave = async () => {
    if (!editingFile || !canEdit || savingRef.current || !isDirty) return;
    savingRef.current = true;
    setSaving(true);
    setSaveError("");
    try {
      await onSaveFile(editingFile, draft);
      setEditingFile(null);
      setSavedPath(editingFile.path);
      window.setTimeout(() => setSavedPath((current) => current === editingFile.path ? "" : current), 2200);
    } catch (err) {
      setSaveError(failureText(err, "Could not save file."));
      if (editorRef.current?.getClientRects().length && document.activeElement === document.body) {
        editorRef.current.focus();
      }
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  };

  const guardUnsaved = (action: () => void) => {
    if (savingRef.current) return;
    if (isDirty) {
      setDiscardAction({ run: action });
      return;
    }
    if (editing) cancelEditing();
    action();
  };

  const parts = currentPath ? currentPath.split("/").filter(Boolean) : [];
  const storageOf = dirData ?? disk;
  const used = storageOf?.used;
  const total = storageOf?.size;
  const usagePct =
    typeof used === "number" && typeof total === "number" && total > 0
      ? Math.min(100, Math.round((used / total) * 100))
      : null;

  const focusMarkdownView = (preview: boolean, group: HTMLDivElement) => {
    setMdPreview(preview);
    group.querySelectorAll<HTMLButtonElement>('[role="radio"]')[preview ? 1 : 0]?.focus();
  };

  const colour = React.useMemo(() => lineHighlighter(fileLang), [fileLang]);
  const highlighted = React.useMemo(() => {
    if (!textPreview || mdPreview) return [];
    const source = editing ? draft : selectedFile.content;
    return colour(source);
  }, [selectedFile, editing, draft, colour, mdPreview, textPreview]);

  const handleCopy = async () => {
    if (!selectedFile || selectedFile.binary) return;
    setCopyError(false);
    try {
      await navigator.clipboard.writeText(selectedFile.content);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopyError(true);
    }
  };

  const handleBack = () => {
    guardUnsaved(() => {
      onClearMobileFile();
      window.setTimeout(() => lastTriggerRef.current?.focus(), 0);
    });
  };

  const storage = usagePct !== null && typeof used === "number" && typeof total === "number" ? (
    <p className="flex items-center justify-between gap-2.5 whitespace-nowrap text-xs tabular-nums text-muted-foreground">
      <span><span className="sr-only">Storage: </span>{formatDiskQuota(used, total)} used</span>
      <span className="w-20 max-sm:w-28" aria-hidden="true"><span className="usage-track"><span style={{ width: `${usagePct}%` }} /></span></span>
    </p>
  ) : null;

  const actions = selectedFile ? (
    <>
      {canRename ? (
        <Button
          variant="ghost"
          size="sm"
          onClick={() => { setMore(false); onRequestRename(selectedFile); }}
          className="min-h-8 shrink-0 pointer-coarse:min-h-11"
        >
          <Pencil className="size-3.5" aria-hidden="true" />
          <span>Rename</span>
        </Button>
      ) : null}
      {textPreview ? (
        <>
          {!mdPreview ? (
            <Button
              variant={wrapped ? "outline" : "ghost"}
              size="sm"
              aria-pressed={wrapped}
              onClick={() => setWrapped((w) => !w)}
              className={cn(
                "min-h-8 shrink-0 pointer-coarse:min-h-11",
                wrapped && "border-accent-border bg-accent-tint text-accent-text",
              )}
            >
              <WrapText className="size-3.5" aria-hidden="true" />
              <span>Wrap</span>
            </Button>
          ) : null}
          <Button variant="ghost" size="sm" onClick={handleCopy} className="min-h-8 shrink-0 pointer-coarse:min-h-11">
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
        onClick={() => { setMore(false); onDownload(selectedFile.path, "raw", selectedFile.name || "file"); }}
        className="min-h-8 shrink-0 pointer-coarse:min-h-11"
      >
        <Download className="size-3.5" aria-hidden="true" />
        <span>Download</span>
      </Button>
    </>
  ) : null;

  return (
    <section aria-label="Workspace files" data-split={mobileDetailOpen || undefined} className="files-page flex min-h-0 flex-1 flex-col overflow-hidden">
      {actionHost && createPortal(
        !storageOf && !errorText ? <ActionsSkeleton view="files" className={mobileDetailOpen ? "max-md:hidden" : undefined} /> :
        <div className={cn("flex items-center gap-2", mobileDetailOpen && "max-md:hidden")}>
          <div className="me-2 max-sm:hidden">{storage}</div>
          {currentPath || dirData?.entries.length ? (
            <Button
              variant="secondary"
              size="sm"
              disabled={!dirData}
              title={currentPath ? "Download this folder as a zip" : "Download all your files as a zip"}
              aria-label={currentPath ? "Download this folder" : "Download all files"}
              onClick={() => onDownload(currentPath, "zip", `${parts.at(-1) ?? "workspace"}.zip`)}
              className="main-action min-h-9 px-3"
            >
              <Download className="size-4" aria-hidden="true" />
              <span>{currentPath ? "Download folder" : "Download all"}</span>
            </Button>
          ) : null}
          {canEdit ? (
            <>
              <input
                ref={picker}
                type="file"
                hidden
                multiple
                aria-label="Choose files to upload"
                onChange={(event) => {
                  const files = Array.from(event.currentTarget.files ?? []);
                  event.currentTarget.value = "";
                  setUploadError("");
                  onUpload(files);
                }}
              />
              <Button
                variant="default"
                type="button"
                size="sm"
                disabled={!takesFiles}
                title="Upload files of up to 50 MB into this folder"
                aria-label="Upload files"
                onClick={() => picker.current?.click()}
                className="main-action min-h-9 px-3"
              >
                <Upload className="size-4" aria-hidden="true" />
                <span>Upload</span>
              </Button>
            </>
          ) : null}
        </div>,
        actionHost,
      )}
      {parts.length > 0 && (
        <nav
          aria-label="Workspace path"
          className={cn("file-path flex min-w-0 shrink-0 items-center gap-0.5 overflow-x-auto text-sm", mobileDetailOpen && "max-md:hidden")}
        >
          <button
            type="button"
            aria-current={parts.length === 0 ? "location" : undefined}
            onClick={() => guardUnsaved(() => onLoadDir(""))}
            className={cn(
              "min-h-8 shrink-0 pointer-coarse:min-h-11 rounded-md px-2 py-1 transition-colors hover:bg-hover hover:text-foreground",
              parts.length === 0 ? "font-semibold text-foreground" : "text-muted-foreground",
            )}
          >
            My files
          </button>
          {parts.map((part, idx) => {
            const target = parts.slice(0, idx + 1).join("/");
            const isLast = idx === parts.length - 1;
            return (
              <React.Fragment key={target}>
                <span aria-hidden="true" className="shrink-0 select-none text-muted-foreground">
                  /
                </span>
                <button
                  type="button"
                  title={target}
                  aria-current={isLast ? "location" : undefined}
                  onClick={() => guardUnsaved(() => onLoadDir(target))}
                  className={cn(
                    "min-h-8 shrink-0 pointer-coarse:min-h-11 rounded-md px-2 py-1 transition-colors hover:bg-hover hover:text-foreground",
                    isLast ? "font-semibold text-foreground" : "text-muted-foreground",
                  )}
                >
                  {part}
                </button>
              </React.Fragment>
            );
          })}
        </nav>
      )}
      {uploadError ? (
        <p role="alert" className="border-b border-border px-4 py-2 text-sm text-error-text break-words">
          {uploadError}
        </p>
      ) : null}

      {errorText ? (
        <LoadError text={errorText} retrying={loadingDir} onRetry={() => onLoadDir(currentPath)} className="file-error" />
      ) : null}

      <PendingFiles files={uploads} label="Uploads" removes="Dismiss" onRemove={onRemoveUpload} onRetry={onRetryUpload}
        className="file-uploads max-h-[30dvh] overflow-y-auto" />

      <p role="status" className={cn("border-b border-border px-4 py-2 text-sm text-muted-foreground tabular-nums", !downloadNote && !uploaded && "sr-only")}>
        {downloadNote || uploaded}
      </p>

      <div className={cn("flex min-h-0 flex-1", mobileDetailOpen && "md:grid md:grid-cols-[minmax(17rem,34%)_minmax(0,1fr)]")}>
        <div ref={list} data-dragging={dragOver || undefined}
          onDragOver={(event) => {
            if (!takesFiles || !event.dataTransfer.types.includes("Files")) return;
            event.preventDefault();
            setDragOver(true);
          }}
          onDragLeave={(event) => {
            if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragOver(false);
          }}
          onDrop={(event) => {
            setDragOver(false);
            if (!takesFiles || !event.dataTransfer.types.includes("Files")) return;
            event.preventDefault();
            const { files, hasFolder } = dropped(event.dataTransfer);
            setUploadError(hasFolder ? NO_FOLDERS : "");
            onUpload(files);
          }}
          className={cn(
          "folder-pane min-h-0 min-w-0 flex-1 overflow-y-auto overscroll-contain",
          mobileDetailOpen && "hidden border-e border-border md:block",
        )}>
          {storage && !mobileDetailOpen ? <div className="px-4 pt-3 sm:hidden">{storage}</div> : null}
          {!dirData && !errorText ? <FilesListSkeleton inFolder={Boolean(currentPath)} /> : dirData ? (
            <FileBrowser key={currentPath}
              folder={currentPath}
              layout={layout}
              onLayoutChange={onLayoutChange}
              entries={dirData.entries}
              truncated={dirData.truncated}
              selected={mobileDetailOpen ? activeListPath : ""}
              parent={currentPath ? () => guardUnsaved(() => onLoadDir(parts.slice(0, -1).join("/"))) : undefined}
              open={(entry, trigger) => {
                if (entry.path === activeListPath && mobileDetailOpen) return;
                guardUnsaved(() => {
                  remember(trigger);
                  lastTriggerRef.current = trigger;
                  if (entry.kind === "dir" && entry.path === "artifacts") onArtifacts();
                  else if (entry.kind === "dir") onLoadDir(entry.path);
                  else onOpenFile(entry.path);
                });
              }}
              download={onDownload}
            />
          ) : null}
        </div>

        {/* File preview pane: compact master-detail on mobile, split pane on md+ */}
        <div
          className={cn(
            "file-detail min-h-0 min-w-0 flex-1 flex-col bg-surface",
            mobileDetailOpen ? "flex" : "hidden",
          )}
        >
          {mobileDetailOpen && (
            <div className="file-heading flex min-w-0 shrink-0 items-center gap-1.5 px-2 py-1.5">
                  <Button
                    variant="ghost"
                    size="icon"
                    onClick={handleBack}
                    aria-label="Back to files"
                    title="Back to files"
                    className="hit-expand shrink-0 text-accent-text"
                  >
                    <ArrowLeft className="size-4" aria-hidden="true" />
                  </Button>
                  <div className="min-w-0 flex-1 pr-2 md:pr-0">
                    <strong
                      translate="no"
                      title={activeListPath}
                      className="block truncate font-mono text-[0.84rem] font-medium text-foreground"
                    >
                      {activeListPath}
                    </strong>
                    {selectedFile && <small className="block truncate text-xs tabular-nums text-muted-foreground">
                      {editing
                        ? isDirty
                          ? `Unsaved changes · ${formatBytes(new TextEncoder().encode(draft).length)}`
                          : `Editing · ${formatBytes(selectedFile.size)}`
                        : savedPath === selectedFile.path
                          ? `Saved · ${formatBytes(selectedFile.size)}`
                          : selectedFile.truncated
                            ? `${formatBytes(selectedFile.size)} · showing only the start`
                            : formatBytes(selectedFile.size)}
                    </small>}
                    {!selectedFile && loadingFile ? <small className="block text-xs"><Bar className="w-14" /></small> : null}
                  </div>
                  {selectedFile && !editing && (
                    <Button variant="ghost" size="icon" className="file-more shrink-0" onClick={() => setMore(true)}
                      aria-haspopup="dialog" aria-label="More file actions" title="More file actions">
                      <MoreHorizontal aria-hidden="true" />
                    </Button>
                  )}
            </div>
          )}
          {selectedFile && (editing || !loadingFile) ? (
            <>
              <div className="file-toolbar flex min-w-0 shrink-0 flex-wrap items-center gap-1.5 border-b border-border px-2.5 pb-1.5">
                  {isMarkdown && !selectedFile.binary ? (
                    <div
                      role="radiogroup"
                      aria-label="Markdown view"
                      onKeyDown={(event) => {
                        if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) return;
                        event.preventDefault();
                        const preview = event.key === "End" || (event.key !== "Home" && !mdPreview);
                        focusMarkdownView(preview, event.currentTarget);
                      }}
                      className="relative grid shrink-0 grid-cols-2 rounded-lg fill border border-transparent bg-subtle p-0.5"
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
                        aria-controls={viewId}
                        tabIndex={!mdPreview ? 0 : -1}
                        onClick={() => setMdPreview(false)}
                        className={cn(
                          "relative z-10 inline-flex min-h-7.5 pointer-coarse:min-h-11 items-center justify-center gap-1 whitespace-nowrap rounded-md px-2 text-xs font-semibold transition-colors",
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
                        aria-controls={viewId}
                        tabIndex={mdPreview ? 0 : -1}
                        onClick={() => setMdPreview(true)}
                        className={cn(
                          "relative z-10 inline-flex min-h-7.5 pointer-coarse:min-h-11 items-center justify-center gap-1 whitespace-nowrap rounded-md px-2 text-xs font-semibold transition-colors",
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
                            "min-h-8 shrink-0 pointer-coarse:min-h-11",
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
                        onClick={() => guardUnsaved(() => {})}
                        className="min-h-8 shrink-0 pointer-coarse:min-h-11"
                      >
                        <X className="size-3.5" aria-hidden="true" />
                        <span>Cancel</span>
                      </Button>
                      <Button
                        variant="default"
                        size="sm"
                        disabled={!canEdit || !isDirty}
                        aria-disabled={saving}
                        onClick={() => void handleSave()}
                        className="min-h-8 shrink-0 pointer-coarse:min-h-11"
                      >
                        <Save className="size-3.5" aria-hidden="true" />
                        <span>{saving ? "Saving…" : "Save"}</span>
                      </Button>
                    </>
                  ) : (
                    <>
                      {isEditable ? (
                        <Button variant="ghost" size="sm" onClick={startEditing} className="min-h-8 shrink-0 pointer-coarse:min-h-11">
                          <SquarePen className="size-3.5" aria-hidden="true" />
                          <span>Edit</span>
                        </Button>
                      ) : null}
                      <Button
                        variant="secondary"
                        size="sm"
                        aria-label="Ask Jarvis" title="Ask Jarvis"
                        onClick={() => onAskJarvis(selectedFile.path)}
                        className="min-h-8 shrink-0 pointer-coarse:min-h-11"
                      >
                        <MessageSquarePlus className="size-3.5 text-accent-text" aria-hidden="true" />
                        <span className="file-ask-label">Ask Jarvis</span>
                      </Button>
                      <div className="file-secondary">{actions}</div>
                    </>
                  )}
              </div>
              {more && (
                <Dialog open onOpenChange={setMore}>
                  <DialogContent className="overflow-y-auto sm:max-w-sm">
                    <DialogHeader>
                      <DialogTitle>File actions</DialogTitle>
                      <DialogDescription className="wrap-anywhere">{selectedFile.path}</DialogDescription>
                    </DialogHeader>
                    <div className="grid grid-cols-2 gap-2 [&>button]:min-h-11">{actions}</div>
                    {copyError && <p role="alert" className="text-sm text-error-text">Clipboard unavailable. Select the text to copy it.</p>}
                  </DialogContent>
                </Dialog>
              )}
              {copyError && !more && <p role="alert" className="px-3 py-1 text-sm text-error-text">Clipboard unavailable. Select the text to copy it.</p>}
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
                        className="group relative overflow-hidden rounded-xl border border-border bg-surface p-2 transition-colors focus-visible:outline-2 focus-visible:outline-ring"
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
                    <Skeleton aria-hidden={undefined} role="img" aria-label="Loading image" className="h-64 w-full max-w-md rounded-xl" />
                  )}
                </div>
              ) : selectedFile.binary || isDocument ? (
                <div className="m-auto flex max-h-full min-w-0 max-w-sm flex-col items-center gap-3 overflow-y-auto p-5 text-center">
                  <FileText className="size-8 text-accent-text" aria-hidden="true" />
                  <strong translate="no" className="font-mono text-sm break-all text-foreground">
                    {selectedFile.name || selectedFile.path}
                  </strong>
                  <p className="text-sm text-muted-foreground">
                    {isDocument ? "Download this document to open it in its original format." : "Preview unavailable for this file type."}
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
              ) : mdPreview ? (
                <div id={viewId} className="min-h-0 flex-1 overflow-y-auto overscroll-contain bg-surface px-5 py-6 md:px-8">
                  <div className="mx-auto max-w-[46rem]">
                    <ReplyContent
                      content={editing ? draft : selectedFile.content}
                      onExpandVisual={onExpandVisual}
                    />
                  </div>
                </div>
              ) : editing ? (
                <div id={viewId} className="flex min-h-0 flex-1 flex-col bg-code-bg">
                  <div className="flex min-h-0 flex-1 overflow-auto overscroll-contain">
                    {!wrapped ? (
                      <div
                        aria-hidden="true"
                        className="sticky left-0 z-10 shrink-0 select-none border-r border-border bg-code-bg px-3 py-4 text-right font-mono text-base leading-[1.6] tabular-nums md:pointer-fine:text-[0.82rem]"
                      >
                        <LineNumbers count={highlighted.length} current={cursorPos.line} />
                      </div>
                    ) : null}

                    <div className="relative grid min-h-full min-w-0 flex-1">
                      <pre
                        aria-hidden="true"
                        className={cn(
                          "pointer-events-none col-start-1 row-start-1 m-0 px-4 py-4 font-mono text-base leading-[1.6] [tab-size:4] md:pointer-fine:text-[0.82rem]",
                          wrapped ? "whitespace-pre-wrap break-words" : "whitespace-pre",
                        )}
                      >
                        <code translate="no" className="block">
                          {highlighted.map((tokens, idx) => (
                            <CodeLine key={idx} tokens={tokens} last={idx === highlighted.length - 1} />
                          ))}
                        </code>
                      </pre>

                      <textarea
                        ref={editorRef}
                        aria-label={`Edit ${selectedFile.path}`}
                        value={draft}
                        readOnly={saving}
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
                          "file-editor-input col-start-1 row-start-1 min-h-full w-full resize-none overflow-hidden border-0 bg-transparent px-4 py-4 font-mono text-base leading-[1.6] text-transparent caret-foreground [tab-size:4] focus:outline-none md:pointer-fine:text-[0.82rem]",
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
                      <span className="hidden sm:inline">UTF-8</span>
                      <span aria-hidden="true" className="hidden text-border-strong md:inline">·</span>
                      <span className="hidden md:inline">
                        <kbd className="rounded border border-border bg-surface px-1 py-0.5 font-mono text-xs">
                          Ctrl+S
                        </kbd>{" "}
                        save
                      </span>
                    </div>
                  </div>
                </div>
              ) : (
                <pre
                  id={viewId}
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
            <DocumentSkeleton label="Opening file" />
          ) : fileError ? (
            <div className="m-auto grid max-h-full justify-items-center gap-3 overflow-y-auto p-4">
              <p role="alert" className="max-w-[34ch] wrap-anywhere text-center text-sm text-error-text">{fileError}</p>
              {openingFilePath && <Button variant="secondary" onClick={() => onOpenFile(openingFilePath)}>Try again</Button>}
            </div>
          ) : null}
        </div>
      </div>
      {discardAction ? (
        <WorkspaceActionDialog
          title="Discard file edits?"
          description={<>Your unsaved changes to <bdi>{editingFile?.path ?? "this file"}</bdi> will be lost.</>}
          confirmLabel="Discard edits"
          cancelLabel="Keep editing"
          destructive
          onCancel={() => setDiscardAction(null)}
          onConfirm={() => {
            setDiscardAction(null);
            cancelEditing();
            discardAction.run();
          }}
        />
      ) : null}
    </section>
  );
}
