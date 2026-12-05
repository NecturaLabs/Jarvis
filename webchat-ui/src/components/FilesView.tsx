import * as React from "react";
import {
  ArrowLeft,
  ArrowUp,
  Check,
  Copy,
  Download,
  FileCode2,
  FileText,
  Folder,
  MessageSquarePlus,
  Pencil,
  RotateCw,
  WrapText,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { FileCodeSkeleton, FilesListSkeleton } from "@/components/ui/skeleton";
import { formatBytes, formatDiskSize, NBSP } from "@/lib/api";
import { cn } from "@/lib/utils";
import { highlightLines, langFromPath } from "@/markdown/highlight";
import type { WorkspaceDirData, WorkspaceEntry, WorkspaceFileData } from "@/types";

interface FilesViewProps {
  dirData: WorkspaceDirData | null;
  currentPath: string;
  selectedFile: WorkspaceFileData | null;
  loadingFile: boolean;
  fileError: string;
  errorText: string;
  canRename: boolean;
  onLoadDir: (path: string) => void;
  onOpenFile: (path: string) => void;
  onClearMobileFile: () => void;
  mobileDetailOpen: boolean;
  onDownload: (path: string, format: "raw" | "zip", filename: string) => void;
  onRequestRename: (file: WorkspaceFileData) => void;
  onAskJarvis: (path: string) => void;
}

export function FilesView({
  dirData,
  currentPath,
  selectedFile,
  loadingFile,
  fileError,
  errorText,
  canRename,
  onLoadDir,
  onOpenFile,
  onClearMobileFile,
  mobileDetailOpen,
  onDownload,
  onRequestRename,
  onAskJarvis,
}: FilesViewProps) {
  const [wrapped, setWrapped] = React.useState(false);
  const [copied, setCopied] = React.useState(false);
  const lastTriggerRef = React.useRef<HTMLButtonElement | null>(null);

  const parts = currentPath ? currentPath.split("/").filter(Boolean) : [];
  const used = dirData?.used;
  const total = dirData?.size;
  const usagePct =
    typeof used === "number" && typeof total === "number" && total > 0
      ? Math.min(100, Math.round((used / total) * 100))
      : null;

  const highlighted = React.useMemo(() => {
    if (!selectedFile || selectedFile.binary) return [];
    return highlightLines(selectedFile.content, langFromPath(selectedFile.path));
  }, [selectedFile]);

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
    onClearMobileFile();
    window.setTimeout(() => lastTriggerRef.current?.focus(), 0);
  };

  return (
    <section aria-label="Workspace files" className="flex min-h-0 flex-1 flex-col overflow-hidden">
      <div
        className={cn(
          "flex flex-wrap items-center justify-between gap-2 border-b border-border bg-subtle px-3 py-2 md:flex md:px-5",
          mobileDetailOpen && "hidden",
        )}
      >
        <nav
          aria-label="Workspace path"
          className="flex min-w-0 items-center gap-0.5 overflow-x-auto font-mono text-xs [scrollbar-width:none]"
        >
          <button
            type="button"
            aria-current={parts.length === 0 ? "location" : undefined}
            onClick={() => onLoadDir("")}
            className={cn(
              "min-h-7.5 shrink-0 rounded-md px-2 py-1 transition-colors hover:bg-hover hover:text-foreground",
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
                  onClick={() => onLoadDir(target)}
                  className={cn(
                    "min-h-7.5 shrink-0 rounded-md px-2 py-1 transition-colors hover:bg-hover hover:text-foreground",
                    isLast ? "font-semibold text-foreground" : "text-muted-foreground",
                  )}
                >
                  {part}
                </button>
              </React.Fragment>
            );
          })}
        </nav>

        <div className="ml-auto flex flex-wrap items-center gap-1.5 sm:gap-2.5">
          {usagePct !== null && typeof used === "number" && typeof total === "number" ? (
            <span className="inline-flex items-center gap-2 text-xs tabular-nums text-muted-foreground">
              <span className="hidden h-1.5 w-12 overflow-hidden rounded-full bg-track sm:inline-block" aria-hidden="true">
                <span className="block h-full rounded-full bg-primary" style={{ width: `${usagePct}%` }} />
              </span>
              <span>
                {formatDiskSize(used)} / {formatDiskSize(total)}
              </span>
            </span>
          ) : null}

          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              const folder = currentPath ? currentPath.split("/").pop() || "workspace" : "workspace";
              onDownload(currentPath, "zip", `${folder}.zip`);
            }}
          >
            <Download className="size-3.5" aria-hidden="true" />
            <span>Download zip</span>
          </Button>
          <Button
            variant="ghost"
            size="sm"
            aria-label="Reload workspace files"
            onClick={() => {
              onLoadDir(currentPath);
              if (selectedFile?.path) onOpenFile(selectedFile.path);
            }}
          >
            <RotateCw className="size-3.5" aria-hidden="true" />
            <span>Reload</span>
          </Button>
        </div>
      </div>

      {errorText ? (
        <p role="alert" className="border-b border-border px-4 py-2 text-sm text-error-text break-words">
          {errorText}
        </p>
      ) : null}

      <div className="flex min-h-0 flex-1 flex-col md:grid md:grid-cols-[minmax(13.5rem,min(19rem,34%))_minmax(0,1fr)]">
        {/* File list pane: hidden on mobile when viewing file detail */}
        <div
          className={cn(
            "min-h-0 flex-1 overflow-y-auto overscroll-contain bg-subtle p-2 md:block md:border-r md:border-border",
            mobileDetailOpen ? "hidden" : "block",
          )}
        >
          {!dirData && !errorText ? (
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
                      onLoadDir(parent);
                    }}
                    className="flex min-h-10 w-full items-center gap-2.5 rounded-lg px-2.5 text-left font-mono text-xs text-foreground transition-colors hover:bg-hover md:min-h-9"
                  >
                    <ArrowUp className="size-4 text-accent-text" aria-hidden="true" />
                    <span>..</span>
                  </button>
                </li>
              ) : null}

              {(dirData?.entries || []).map((entry: WorkspaceEntry) => {
                const isSelected = selectedFile?.path === entry.path;
                const isDir = entry.kind === "dir";
                const isCode = !isDir && Boolean(langFromPath(entry.path));
                return (
                  <li key={entry.path} className="flex min-w-0 items-center gap-1">
                    <button
                      type="button"
                      aria-current={isSelected ? "true" : undefined}
                      onClick={(e) => {
                        if (isDir) {
                          onLoadDir(entry.path);
                        } else {
                          lastTriggerRef.current = e.currentTarget;
                          onOpenFile(entry.path);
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
                        <span className="shrink-0 text-[0.72rem] tabular-nums text-muted-foreground">
                          {formatBytes(entry.size)}
                        </span>
                      ) : null}
                    </button>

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
                      className="inline-grid size-11 shrink-0 place-items-center rounded-lg text-muted-foreground transition-colors hover:bg-hover hover:text-foreground md:size-8"
                    >
                      <Download className="size-3.5" aria-hidden="true" />
                    </button>
                  </li>
                );
              })}
            </ul>
          )}

          {dirData && dirData.entries.length === 0 ? (
            <div className="grid gap-1 px-4 py-10 text-center text-sm text-muted-foreground">
              <p className="m-0 font-medium text-foreground">This folder is empty.</p>
              <small className="text-xs">
                Ask Jarvis in Coding mode to create or edit workspace files.
              </small>
            </div>
          ) : null}
        </div>

        {/* File preview pane: full-screen master-detail on mobile */}
        <div
          className={cn(
            "min-h-0 min-w-0 flex-1 flex-col bg-surface md:flex",
            mobileDetailOpen ? "flex" : "hidden",
          )}
        >
          <div className="flex items-center border-b border-border bg-subtle px-2 py-1 md:hidden">
            <Button
              variant="ghost"
              onClick={handleBack}
              className="min-h-11 gap-1.5 text-accent-text"
            >
              <ArrowLeft className="size-4" aria-hidden="true" />
              <span>Back to files</span>
            </Button>
          </div>

          {selectedFile && !loadingFile ? (
            <>
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4 py-2.5">
                <div className="min-w-0 flex-1">
                  <strong
                    translate="no"
                    title={selectedFile.path}
                    className="block truncate font-mono text-sm font-semibold text-foreground"
                  >
                    {selectedFile.path}
                  </strong>
                  <small className="block text-xs tabular-nums text-muted-foreground">
                    {selectedFile.truncated
                      ? `${formatBytes(selectedFile.size)} · showing first 128${NBSP}KB`
                      : formatBytes(selectedFile.size)}
                  </small>
                </div>

                <div className="flex flex-wrap items-center gap-1.5">
                  {canRename ? (
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => onRequestRename(selectedFile)}
                    >
                      <Pencil className="size-3.5" aria-hidden="true" />
                      <span>Rename</span>
                    </Button>
                  ) : null}
                  {!selectedFile.binary ? (
                    <>
                      <Button
                        variant={wrapped ? "outline" : "ghost"}
                        size="sm"
                        aria-pressed={wrapped}
                        onClick={() => setWrapped((w) => !w)}
                        className={cn(
                          wrapped && "border-accent-border bg-accent-tint text-accent-text",
                        )}
                      >
                        <WrapText className="size-3.5" aria-hidden="true" />
                        <span>Wrap</span>
                      </Button>
                      <Button variant="ghost" size="sm" onClick={handleCopy}>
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
                  >
                    <Download className="size-3.5" aria-hidden="true" />
                    <span>Download</span>
                  </Button>
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => onAskJarvis(selectedFile.path)}
                  >
                    <MessageSquarePlus className="size-3.5 text-accent-text" aria-hidden="true" />
                    <span>Ask Jarvis</span>
                  </Button>
                </div>
              </div>

              {selectedFile.binary ? (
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
            <FileCodeSkeleton />
          ) : (
            <p className="m-auto max-w-[34ch] px-6 py-10 text-center text-sm text-muted-foreground">
              {fileError || "Select a file from your workspace to preview its contents."}
            </p>
          )}
        </div>
      </div>
    </section>
  );
}
